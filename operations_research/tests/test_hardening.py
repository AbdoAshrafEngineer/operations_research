import os
from datetime import datetime as D, timedelta
from unittest.mock import patch

from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged

from ..models.res_config_settings import default_solver_threads
from ..tools import linear
from .common import OrCase

MONDAY_8 = D(2026, 1, 5, 8, 0)
PAST = D(2020, 1, 1)


def bodies(record):
    return ' | '.join(str(body) for body in record.message_ids.mapped('body'))


class HardeningCase(OrCase):

    def routes(self, count, capacities=(0,), **vals):
        depot = self.env['res.partner'].create({'name': 'Depot', 'partner_latitude': 24.63,
                                                'partner_longitude': 46.71})
        customers = self.env['res.partner'].create([
            {'name': 'C%s' % i, 'partner_latitude': 24.63 + 0.01 * i, 'partner_longitude': 46.71}
            for i in range(1, count + 1)])
        items = self.Item.create([{'x_name': c.name, 'x_partner_id': c.id, 'x_load': 1} for c in customers])
        values = {
            'name': 'Routes', 'problem_type': 'routing', 'model_id': self.item_model.id,
            'domain': "[('id', 'in', %s)]" % items.ids, 'route_partner_field_id': self.field('x_partner_id').id,
            'route_depot_id': depot.id, 'route_demand_field_id': self.field('x_load').id,
            'route_sequence_field_id': self.field('x_seq').id, 'time_limit': 1,
            'route_vehicle_ids': [(0, 0, {'name': 'Van %s' % i, 'capacity': cap})
                                  for i, cap in enumerate(capacities)]}
        values.update(vals)
        return items, self.env['or.problem'].create(values)

    def assignment(self, tasks, **vals):
        values = {
            'name': 'Assign', 'problem_type': 'assignment', 'model_id': self.item_model.id,
            'domain': "[('id', 'in', %s)]" % tasks.ids, 'assign_field_id': self.field('x_assigned_id').id,
            'assign_domain': "[('id', 'in', %s)]" % (self.m1 | self.m2).ids, 'objective_sense': 'min',
            'assign_cost_mode': 'resource', 'assign_resource_cost_field_id': self.field('x_rate', 'x_or_machine').id,
            'assign_capacity_field_id': self.field('x_capacity', 'x_or_machine').id}
        values.update(vals)
        return self.env['or.problem'].create(values)

    def schedule_as_manager(self, problem, auto_apply=True):
        problem.write({'schedule_active': True, 'schedule_next_date': PAST,
                       'schedule_user_id': self.manager.id, 'schedule_auto_apply': auto_apply})
        runs = self.env['or.problem']._cron_run_scheduled()
        self.env['or.run']._cron_process_queue()
        return runs.filtered(lambda run: run.problem_id == problem)


@tagged('post_install', '-at_install', 'operations_research')
class TestFilterSafety(HardeningCase):
    """Filters are typed by Designers: they must not reach any record or ORM method."""

    def test_filter_cannot_call_orm_methods(self):
        _items, problem = self.wyndor()
        designer = problem.with_user(self.designer)
        attacks = [
            "[('id', '=', user.sudo().write({'name': 'pwned'}) and 0)]",
            "[('id', 'in', user.sudo().env['res.users'].search([]).ids)]",
            "[('id', '=', user.id)]",
        ]
        for domain in attacks:
            with self.assertRaises(ValidationError, msg=domain):
                designer.write({'domain': domain})
            with self.assertRaises(ValidationError, msg=domain):
                designer.constraint_ids[0].write({'domain': domain})
        self.assertNotEqual(self.designer.name, 'pwned')
        self.assertFalse(self.designer.has_group('base.group_system'))
        with self.assertRaisesRegex(ValueError, "name .user. is not defined"):
            problem._or_eval_domain("[('id', '=', user.id)]")

    def test_plain_values_still_work(self):
        items, problem = self.wyndor()
        problem.write({'domain': "[('id', 'in', %s), ('create_uid', '=', uid), "
                                 "('create_date', '>=', (context_today() - relativedelta(days=1)).strftime('%%Y-%%m-%%d'))]"
                                 % items.ids})
        self.assertEqual(problem.record_count, 2)
        self.assertEqual(self.solve(problem).solver_status, 'optimal')
        self.assertEqual(problem._or_eval_domain("[('company_id', 'in', company_ids)]"),
                         [('company_id', 'in', self.env.companies.ids)])


@tagged('post_install', '-at_install', 'operations_research')
class TestRunAsCannotBeBorrowed(HardeningCase):
    """A Designer must never get a Manager's rights by editing a problem that runs as the Manager."""

    def setUp(self):
        super().setUp()
        self.items, self.problem = self.wyndor()
        self.problem.write({'schedule_user_id': self.manager.id})

    def assertTakenBack(self):
        self.assertEqual(self.problem.schedule_user_id, self.designer)
        self.assertIn('Scheduled runs now use the access rights of', bodies(self.problem))
        self.problem.schedule_user_id = self.manager  # put back for the next check

    def test_editing_the_problem(self):
        self.problem.with_user(self.designer).write({'domain': "[('id', 'in', %s)]" % self.items[:1].ids})
        self.assertTakenBack()

    def test_editing_limits(self):
        line = self.problem.constraint_ids[0].with_user(self.designer)
        line.write({'rhs_value': 5})
        self.assertTakenBack()
        self.env['or.problem.constraint'].with_user(self.designer).create({
            'problem_id': self.problem.id, 'name': 'New', 'coef_mode': 'one', 'rhs_value': 9})
        self.assertTakenBack()
        line.unlink()
        self.assertTakenBack()

    def test_editing_vehicles(self):
        _items, routes = self.routes(2)
        routes.schedule_user_id = self.manager
        routes.route_vehicle_ids.with_user(self.designer).write({'capacity': 7})
        self.assertEqual(routes.schedule_user_id, self.designer)
        routes.schedule_user_id = self.manager
        self.env['or.routing.vehicle'].with_user(self.designer).create({'problem_id': routes.id, 'name': 'Van X'})
        self.assertEqual(routes.schedule_user_id, self.designer)

    def test_manager_edits_and_comments_keep_it(self):
        self.problem.with_user(self.manager).write({'time_limit': 9})
        self.problem.constraint_ids[0].with_user(self.manager).rhs_value = 5
        self.problem.with_user(self.designer).message_post(body="Looks good")
        self.assertEqual(self.problem.schedule_user_id, self.manager)

    def test_own_problem_unchanged(self):
        self.problem.schedule_user_id = self.designer
        self.problem.with_user(self.designer).write({'time_limit': 9})
        self.assertNotIn('Scheduled runs now use', bodies(self.problem))

    def test_scheduled_run_uses_the_editor_rights(self):
        self.problem.with_user(self.designer).write({'time_limit': 5})
        self.problem.write({'schedule_active': True, 'schedule_next_date': PAST})
        runs = self.env['or.problem']._cron_run_scheduled()
        self.assertEqual(runs.user_id, self.designer)


@tagged('post_install', '-at_install', 'operations_research')
class TestRunVisibility(HardeningCase):

    def test_users_see_only_their_runs(self):
        _items, problem = self.wyndor()
        run = self.solve(problem, self.user)
        Run = self.env['or.run']
        self.assertEqual(Run.with_user(self.user).search([('id', '=', run.id)]), run)
        self.assertFalse(Run.with_user(self.designer).search([('id', '=', run.id)]))
        self.assertEqual(Run.with_user(self.manager).search([('id', '=', run.id)]), run)
        for records in (run, run.line_ids, run.kpi_ids, run.constraint_result_ids):
            self.assertTrue(records)
            records.with_user(self.user).read(['id'])
            records.with_user(self.manager).read(['id'])
            with self.assertRaises(AccessError, msg=records._name):
                records.with_user(self.designer).read(['id'])
        self.assertEqual(Run.with_user(self.designer).get_or_dashboard_data()['kpis']['runs'], 0)
        self.assertEqual(Run.with_user(self.user).get_or_dashboard_data()['kpis']['runs'], 1)
        self.assertEqual(problem.with_user(self.designer).run_count, 0)

    def test_owner_can_still_open_views(self):
        _items, problem = self.plan_problem()
        run = self.solve(problem, self.user)
        self.assertTrue(run.with_user(self.user).get_gantt_data()['rows'])
        with self.assertRaises(AccessError):
            run.with_user(self.designer).get_gantt_data()

    def plan_problem(self):
        items = self.Item.create([{'x_name': 'Job', 'x_duration': 1, 'x_machine_id': self.m1.id}])
        return items, self.env['or.problem'].create({
            'name': 'Plan', 'problem_type': 'scheduling', 'model_id': self.item_model.id,
            'domain': "[('id', 'in', %s)]" % items.ids, 'sched_duration_field_id': self.field('x_duration').id,
            'sched_resource_field_id': self.field('x_machine_id').id,
            'sched_start_field_id': self.field('x_start').id, 'sched_start_mode': 'fixed',
            'sched_start_date': MONDAY_8, 'time_limit': 2})


@tagged('post_install', '-at_install', 'operations_research')
class TestAutoApplyRules(HardeningCase):

    def test_routing_plan_is_applied(self):
        items, problem = self.routes(3)
        run = self.schedule_as_manager(problem)
        self.assertIn(run.solver_status, ('optimal', 'feasible'))
        self.assertEqual(run.state, 'applied')
        self.assertEqual(sorted(items.mapped('x_seq')), [1, 2, 3])

    def test_plan_within_accepted_gap(self):
        _items, problem = self.wyndor()
        run = self.solve(problem)
        run.sudo().write({'solver_status': 'feasible', 'gap': 4.0})
        self.assertIn('gap 4.0%', problem._or_auto_apply_refusal(run))
        problem.mip_gap = 5
        self.assertFalse(problem._or_auto_apply_refusal(run))
        run.sudo().write({'solver_status': 'not_solved'})
        self.assertIn('no plan to apply', problem._or_auto_apply_refusal(run))
        run.sudo().write({'solver_status': 'optimal', 'gap': 0})
        self.assertFalse(problem._or_auto_apply_refusal(run))

    def test_refusal_is_explained(self):
        items = self.Item.create([{'x_name': 'a', 'x_price': 1, 'x_load': 1}])
        problem = self.lp(items, [
            {'name': 'At least 5', 'coef_field_id': 'x_load', 'operator': '>=', 'rhs_value': 5},
            {'name': 'At most 3', 'coef_field_id': 'x_load', 'rhs_value': 3}], time_limit=5)
        run = self.schedule_as_manager(problem)
        self.assertEqual((run.state, run.solver_status), ('done', 'infeasible'))
        self.assertIn('Not applied automatically: the solver found no plan to apply', bodies(run))

    def test_no_auto_apply_no_message(self):
        _items, problem = self.wyndor()
        run = self.schedule_as_manager(problem, auto_apply=False)
        self.assertEqual(run.state, 'done')
        self.assertNotIn('Not applied automatically', bodies(run))


@tagged('post_install', '-at_install', 'operations_research')
class TestAssignmentInOdoo(HardeningCase):

    def test_unit_loads_use_flow(self):
        tasks = self.Item.create([{'x_name': 'T%s' % i} for i in range(5)])
        run = self.solve(self.assignment(tasks))
        self.assertEqual((run.solver_status, run.solver_name), ('optimal', 'OR-Tools Min-Cost Flow'))
        # M2 is cheaper (3) but takes 6, so all five go to M2
        self.assertEqual(set(run.line_ids.mapped('assigned_name')), {'M2'})
        self.assertAlmostEqual(run.objective_value, 15.0)
        usage = {line.name: line.activity for line in run.constraint_result_ids}
        self.assertEqual(usage, {'Capacity of M1': 0.0, 'Capacity of M2': 5.0})
        run.action_apply()
        self.assertEqual(set(tasks.mapped('x_assigned_id.x_name')), {'M2'})

    def test_uneven_loads_use_mip(self):
        tasks = self.Item.create([{'x_name': 'T%s' % i, 'x_load': 4} for i in range(3)])
        run = self.solve(self.assignment(tasks, assign_task_load_field_id=self.field('x_load').id))
        self.assertEqual(run.solver_status, 'optimal')
        self.assertNotEqual(run.solver_name, 'OR-Tools Min-Cost Flow')
        per_machine = {}
        for line in run.line_ids:
            per_machine[line.assigned_name] = per_machine.get(line.assigned_name, 0) + 4
        self.assertEqual(per_machine, {'M1': 8, 'M2': 4})

    def test_automatic_unassigned_penalty(self):
        (self.m1 | self.m2).write({'x_rate': 5000})
        tasks = self.Item.create([{'x_name': 'T%s' % i} for i in range(3)])
        problem = self.assignment(tasks, assign_all=False)
        self.assertEqual(problem.assign_unassigned_penalty, 0.0, "new problems use the automatic penalty")
        run = self.solve(problem)
        self.assertEqual(len(run.line_ids.filtered('assigned_res_id')), 3)
        problem.assign_unassigned_penalty = 100
        run = self.solve(problem)
        self.assertFalse(run.line_ids.filtered('assigned_res_id'))
        self.assertIn('records may be left out on purpose', run.log)
        problem.assign_unassigned_penalty = 6000
        self.assertNotIn('left out on purpose', self.solve(problem).log or '')


@tagged('post_install', '-at_install', 'operations_research')
class TestInfeasibilityExplained(HardeningCase):

    def conflicting(self, specs, **vals):
        items = self.Item.create([{'x_name': 'a', 'x_price': 1, 'x_load': 1}])
        lines = [{'name': name, 'coef_field_id': 'x_load', 'operator': op, 'rhs_value': rhs, 'rhs_unit': 'h'}
                 for name, op, rhs in specs]
        return self.lp(items, lines, **vals)

    def test_smallest_repair_is_shown(self):
        run = self.solve(self.conflicting([('At least 5', '>=', 5), ('At most 3', '<=', 3)]))
        self.assertEqual(run.solver_status, 'infeasible')
        self.assertIn('One way to make the plan possible', run.log)
        self.assertIn('At least 5: 5 → 3 h', run.log)
        self.assertCountEqual(run.conflict_ids.mapped('name'), ['At least 5', 'At most 3'])

    def test_no_single_culprit(self):
        problem = self.conflicting([('Min A', '>=', 5), ('Min B', '>=', 5), ('Max A', '<=', 3), ('Max B', '<=', 3)])
        run = self.solve(problem)
        self.assertIn('Several constraints conflict together', run.log)
        self.assertTrue(run.conflict_ids, "the limits of the repair are marked")
        self.assertLessEqual(set(run.conflict_ids.mapped('name')), {'Min A', 'Min B', 'Max A', 'Max B'})

    def test_bounds_are_the_cause(self):
        items = self.Item.create([{'x_name': 'a', 'x_price': 1, 'x_load': 1}])
        problem = self.lp(items, [{'name': 'Cap', 'coef_field_id': 'x_load', 'rhs_value': 10}],
                          var_field_id=self.field('x_qty_int').id, var_type='integer',
                          lb_value=0.2, ub_infinite=False, ub_value=0.8)
        run = self.solve(problem)
        self.assertEqual(run.solver_status, 'infeasible')
        self.assertIn('variable bounds', run.log)

    def test_analysis_stays_within_the_time_limit(self):
        problem = self.conflicting([('At least 5', '>=', 5), ('At most 3', '<=', 3)], time_limit=3)
        limits = []
        real_solve, real_repair = linear.solve_linear, linear.elastic_repair

        def solve_spy(*args, **kwargs):
            limits.append(kwargs.get('time_limit'))
            return real_solve(*args, **kwargs)

        def repair_spy(*args, **kwargs):
            limits.append(kwargs.get('time_limit'))
            return real_repair(*args, **kwargs)

        with patch.object(linear, 'solve_linear', solve_spy), patch.object(linear, 'elastic_repair', repair_spy):
            run = self.solve(problem)
        self.assertEqual(run.solver_status, 'infeasible')
        self.assertTrue(limits and all(limit <= 3 for limit in limits), limits)


@tagged('post_install', '-at_install', 'operations_research')
class TestWholeNumberField(HardeningCase):

    def test_integer_field_needs_integer_variables(self):
        items = self.Item.create([{'x_name': 'a', 'x_price': 1, 'x_load': 1}])
        with self.assertRaisesRegex(ValidationError, 'whole numbers'):
            self.lp(items, var_field_id=self.field('x_qty_int').id, var_type='continuous')
        problem = self.lp(items, var_field_id=self.field('x_qty_int').id, var_type='integer')
        problem._onchange_var_field_id()
        self.assertEqual(problem.var_type, 'integer')

    def test_older_problems_are_solved_in_whole_numbers(self):
        items = self.Item.create([{'x_name': 'a', 'x_price': 1, 'x_load': 2}, {'x_name': 'b', 'x_price': 1, 'x_load': 2}])
        problem = self.lp(items, [{'name': 'Cap', 'coef_field_id': 'x_load', 'rhs_value': 7}],
                          var_field_id=self.field('x_qty_int').id, var_type='integer')
        self.env.cr.execute("UPDATE or_problem SET var_type = 'continuous' WHERE id = %s", [problem.id])
        problem.invalidate_recordset(['var_type'])
        run = self.solve(problem)
        self.assertIn('solved in whole numbers', run.log)
        self.assertAlmostEqual(run.objective_value, 3.0, msg="2x + 2y <= 7 in whole numbers: 3")
        self.assertTrue(all(line.value == int(line.value) for line in run.line_ids))


@tagged('post_install', '-at_install', 'operations_research')
class TestSolveInRequestOrBackground(HardeningCase):

    def test_twice_the_time_limit_must_fit(self):
        _items, problem = self.wyndor()
        with patch.dict('odoo.addons.operations_research.models.or_problem.config.options', {'workers': 0}):
            problem.time_limit = 30
            self.assertTrue(problem._or_can_solve_now())
            problem.time_limit = 31
            self.assertFalse(problem._or_can_solve_now())

    def test_big_routing_goes_to_background(self):
        _items, small = self.routes(10)
        self.assertEqual(self.solve(small).state, 'done')
        _items, big = self.routes(11)
        self.assertEqual(self.solve(big).state, 'queued')
        self.env['or.run']._cron_process_queue()
        self.assertEqual(big.last_run_id.state, 'done')


@tagged('post_install', '-at_install', 'operations_research')
class TestDeadlinesExplained(HardeningCase):

    def test_missed_hard_deadlines_are_named(self):
        items = self.Item.create([{'x_name': name, 'x_duration': 4, 'x_machine_id': self.m1.id,
                                   'x_deadline': MONDAY_8 + timedelta(hours=5)} for name in ('Cut A', 'Cut B')])
        problem = self.env['or.problem'].create({
            'name': 'Plan', 'problem_type': 'scheduling', 'model_id': self.item_model.id,
            'domain': "[('id', 'in', %s)]" % items.ids, 'sched_duration_field_id': self.field('x_duration').id,
            'sched_resource_field_id': self.field('x_machine_id').id,
            'sched_deadline_field_id': self.field('x_deadline').id, 'sched_deadline_mode': 'hard',
            'sched_start_field_id': self.field('x_start').id, 'sched_start_mode': 'fixed',
            'sched_start_date': MONDAY_8, 'time_limit': 5})
        run = self.solve(problem)
        self.assertEqual(run.solver_status, 'infeasible')
        self.assertIn('Even the best plan misses these deadlines', run.log)
        self.assertIn('(+3.0 hours)', run.log)
        problem.sched_deadline_mode = 'soft'
        self.assertNotIn('Even the best plan', self.solve(problem).log or '')


@tagged('post_install', '-at_install', 'operations_research')
class TestSmallFixes(HardeningCase):

    def test_default_threads(self):
        expected = max(1, min(4, os.cpu_count() or 1))
        self.assertEqual(default_solver_threads(), expected)
        _items, problem = self.wyndor()
        self.assertEqual(problem.num_workers, expected)
        self.env['ir.config_parameter'].set_param('operations_research.num_workers', 1)
        self.assertEqual(self.wyndor()[1].num_workers, 1, "the Settings value wins")

    def test_usage_of_a_negative_limit(self):
        _items, problem = self.wyndor()
        run = self.solve(problem)
        line = self.env['or.run.constraint'].sudo().create({
            'run_id': run.id, 'name': 'Negative', 'operator': '<=', 'rhs': -5, 'activity': -5, 'slack': 0})
        self.assertEqual(line.usage_percent, 0.0)
        self.assertTrue(line.is_binding)

    def test_builder_labels_are_distinct(self):
        Builder = self.env['or.problem.builder']
        labels = [Builder._fields[name].string for name in ('goal_sense', 'assign_goal', 'sched_goal')]
        self.assertEqual(len(set(labels)), 3, labels)

    def test_auto_apply_help(self):
        self.assertIn('delivery routes', self.env['or.problem']._fields['schedule_auto_apply'].help)
