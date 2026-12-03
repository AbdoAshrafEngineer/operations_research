"""Regression tests for the review fixes: closed delivery windows, skipped stops, one company per
problem, jobs whose duration Odoo computes from their dates, and the assignment cost factor."""
import json
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests import tagged

from ..tools import scheduler
from .common import OrCase, T0


@tagged('post_install', '-at_install', 'operations_research')
class TestReviewFixes(OrCase):

    # ------------------------------------------------------------------ routing
    def routing_problem(self, items, **vals):
        depot = self.env['res.partner'].create({'name': 'Depot', 'partner_latitude': 24.63,
                                                'partner_longitude': 46.71})
        values = {
            'name': 'Routes', 'problem_type': 'routing', 'model_id': self.item_model.id,
            'domain': "[('id', 'in', %s)]" % items.ids, 'route_partner_field_id': self.field('x_partner_id').id,
            'route_depot_id': depot.id, 'route_sequence_field_id': self.field('x_seq').id,
            'route_eta_field_id': self.field('x_eta').id,
            'route_tw_end_field_id': self.field('x_deadline').id,
            'route_departure_mode': 'fixed', 'route_departure_date': T0, 'time_limit': 1,
            'route_vehicle_ids': [(0, 0, {'name': 'Van A'})]}
        values.update(vals)
        return self.env['or.problem'].create(values)

    def stops(self):
        customers = self.env['res.partner'].create([
            {'name': 'C%s' % i, 'partner_latitude': 24.63 + 0.02 * i, 'partner_longitude': 46.71}
            for i in (1, 2)])
        late_eta = T0 - timedelta(days=1)
        return self.Item.create([
            {'x_name': 'Open', 'x_partner_id': customers[0].id},
            # its window closed one hour before departure
            {'x_name': 'Closed', 'x_partner_id': customers[1].id, 'x_deadline': T0 - timedelta(hours=1),
             'x_eta': late_eta, 'x_seq': 7},
        ])

    def test_closed_window_is_explained_not_crashing(self):
        items = self.stops()
        problem = self.routing_problem(items)
        run = self.solve(problem)
        self.assertEqual(run.state, 'failed')
        self.assertIn('already closed at departure', run.error_message)
        self.assertNotIn('Unexpected error', run.error_message)
        levels = [level for level, _msg in problem._or_setup_checks()]
        self.assertIn('blocker', levels)

    def test_closed_window_is_skipped_and_keeps_its_date(self):
        items = self.stops()
        closed = items[1]
        before_eta = closed.x_eta
        problem = self.routing_problem(items, route_allow_drop=True)
        run = self.solve(problem)
        self.assertIn(run.solver_status, ('optimal', 'feasible'))
        self.assertEqual(run.line_ids.filtered('route_dropped').mapped('res_name'), ['Closed'])
        run.action_apply()
        # the skipped stop keeps its date and stop number; the served stop gets its plan
        self.assertEqual(closed.x_eta, before_eta)
        self.assertEqual(closed.x_seq, 7)
        self.assertEqual(items[0].x_seq, 1)
        self.assertTrue(items[0].x_eta)

    # ------------------------------------------------------------------ companies
    def test_records_and_resources_of_the_problem_company_only(self):
        company_a = self.env.company
        company_b = self.env['res.company'].create({'name': 'OR Company B'})
        Partner = self.env['res.partner']
        mine = Partner.create({'name': 'Mine', 'company_id': company_a.id})
        shared = Partner.create({'name': 'Shared', 'company_id': False})
        other = Partner.create({'name': 'Other', 'company_id': company_b.id})
        partners = mine | shared | other
        problem = self.env['or.problem'].create({
            'name': 'Partners', 'problem_type': 'assignment', 'company_id': company_a.id,
            'model_id': self.env['ir.model']._get_id('res.partner'),
            'domain': "[('id', 'in', %s)]" % partners.ids,
            'assign_field_id': self.env['ir.model.fields']._get('res.partner', 'user_id').id,
            'assign_cost_mode': 'constant', 'assign_all': False})
        user_b = self.env['res.users'].create({
            'name': 'B user', 'login': 'or_b_user', 'company_id': company_b.id,
            'company_ids': [(6, 0, company_b.ids)]})
        problem.assign_domain = "[('id', 'in', %s)]" % (self.manager | user_b).ids
        both = problem.with_context(allowed_company_ids=[company_a.id, company_b.id])
        self.assertEqual(both._or_get_records(), mine | shared)
        self.assertEqual(both._or_get_resources(), self.manager)

    # ------------------------------------------------------------------ scheduling
    def span_problem(self, items):
        return self.env['or.problem'].create({
            'name': 'Spans', 'problem_type': 'scheduling', 'model_id': self.item_model.id,
            'domain': "[('id', 'in', %s)]" % items.ids, 'sched_duration_field_id': self.field('x_span').id,
            'sched_duration_unit': 'hours', 'sched_resource_field_id': self.field('x_machine_id').id,
            'sched_start_field_id': self.field('x_start').id, 'sched_end_field_id': self.field('x_end').id,
            'sched_time_mode': 'calendar', 'sched_calendar_id': self.make_calendar().id,
            'sched_start_mode': 'fixed', 'sched_start_date': T0})

    def test_computed_duration_never_grows_after_apply(self):
        base = T0 - timedelta(days=30)
        items = self.Item.create([
            {'x_name': 'Job %s' % i, 'x_machine_id': self.m1.id, 'x_start': base, 'x_end': base + timedelta(hours=3)}
            for i in (1, 2)])
        self.assertEqual(items.mapped('x_span'), [3.0, 3.0])
        problem = self.span_problem(items)
        self.assertTrue(problem._or_sched_duration_follows_dates())
        run = self.solve(problem)
        self.assertIn(run.solver_status, ('optimal', 'feasible'))
        self.assertIn('one working period', run.log)
        run.action_apply()
        # 08:00-11:00, then 13:00-16:00: the second job does not pause over lunch
        self.assertEqual(sorted(items.mapped('x_start')), [T0, T0.replace(hour=13)])
        self.assertEqual(items.mapped('x_span'), [3.0, 3.0], "Odoo keeps the same duration")
        # a second run reads the same durations: nothing drifts
        self.assertEqual(self.solve(problem).objective_value, run.objective_value)

    def test_job_longer_than_a_working_period_is_explained(self):
        base = T0 - timedelta(days=30)
        items = self.Item.create({'x_name': 'Long', 'x_machine_id': self.m1.id, 'x_start': base,
                                  'x_end': base + timedelta(hours=5)})
        run = self.solve(self.span_problem(items))
        self.assertEqual(run.state, 'failed')
        self.assertIn('longest working period', run.error_message)

    def test_independent_duration_may_still_pause(self):
        items = self.Item.create({'x_name': 'Job', 'x_duration': 5, 'x_machine_id': self.m1.id})
        problem = self.span_problem(items)
        problem.sched_duration_field_id = self.field('x_duration')
        self.assertFalse(problem._or_sched_duration_follows_dates())
        run = self.solve(problem)
        run.action_apply()
        self.assertEqual((items.x_start, items.x_end), (T0, T0.replace(hour=14)))

    def test_solver_keeps_whole_tasks_inside_one_period(self):
        tasks = [dict(key=k, duration=3, release=0, deadline=None, resource='M', weight=1.0,
                      predecessors=[], whole=True) for k in ('a', 'b')]
        result = scheduler.solve_schedule(tasks, time_limit=5, segments=[(0, 4), (4, 8)])
        self.assertEqual(result['status'], 'optimal')
        self.assertEqual(sorted(result['starts'].values()), [0, 4])
        self.assertEqual(result['objective'], 7)

    # ------------------------------------------------------------------ assignment
    def test_cost_factor_converts_minutes_to_hours(self):
        task = self.Item.create({'x_name': 'Job', 'x_hours': 120})  # 120 minutes
        problem = self.env['or.problem'].create({
            'name': 'Assign', 'problem_type': 'assignment', 'model_id': self.item_model.id,
            'domain': "[('id', '=', %s)]" % task.id, 'assign_field_id': self.field('x_assigned_id').id,
            'assign_domain': "[('id', '=', %s)]" % self.m1.id, 'objective_sense': 'min',
            'assign_cost_mode': 'product', 'assign_task_weight_field_id': self.field('x_hours').id,
            'assign_resource_cost_field_id': self.field('x_rate', 'x_or_machine').id,
            'assign_cost_factor': 1 / 60.0})
        run = self.solve(problem)
        self.assertAlmostEqual(run.objective_value, 10.0, places=4)  # 2 h x 5 per hour


@tagged('post_install', '-at_install', 'operations_research')
class TestReviewFixesMore(OrCase):

    # M1 ------------------------------------------------------------------
    def test_run_keeps_its_input_data(self):
        _items, problem = self.wyndor()
        run = self.solve(problem)
        data = json.loads(run.input_data)
        self.assertEqual(sorted(rec['name'] for rec in data['records']), ['A', 'B'])
        self.assertEqual(sorted(limit['name'] for limit in data['limits']), ['Plant 1', 'Plant 2', 'Plant 3'])
        self.assertEqual({rec['name']: rec['goal_value'] for rec in data['records']}, {'A': 3.0, 'B': 5.0})

    # M2 ------------------------------------------------------------------
    def staff_problem(self, items, calendar):
        return self.env['or.problem'].create({
            'name': 'Staff plan', 'problem_type': 'scheduling', 'model_id': self.item_model.id,
            'domain': "[('id', 'in', %s)]" % items.ids, 'sched_duration_field_id': self.field('x_duration').id,
            'sched_resource_field_id': self.field('x_staff_id').id,
            'sched_start_field_id': self.field('x_start').id, 'sched_end_field_id': self.field('x_end').id,
            'sched_time_mode': 'calendar', 'sched_calendar_id': calendar.id,
            'sched_start_mode': 'fixed', 'sched_start_date': T0})

    def test_time_off_of_a_person_is_respected(self):
        calendar = self.make_calendar()
        resource = self.env['resource.resource'].create({
            'name': 'Sara', 'user_id': self.designer.id, 'calendar_id': calendar.id, 'tz': 'UTC'})
        self.env['resource.calendar.leaves'].create({
            'name': 'Doctor', 'calendar_id': calendar.id, 'resource_id': resource.id,
            'date_from': T0, 'date_to': T0.replace(hour=12)})
        item = self.Item.create({'x_name': 'Job', 'x_duration': 2, 'x_staff_id': self.designer.id})
        run = self.solve(self.staff_problem(item, calendar))
        self.assertIn('Time off and working hours', run.log)
        run.action_apply()
        self.assertEqual((item.x_start, item.x_end), (T0.replace(hour=13), T0.replace(hour=15)))

    def test_own_working_hours_of_a_person_are_respected(self):
        company_hours = self.make_calendar()
        afternoons = self.env['resource.calendar'].create({
            'name': 'Afternoons', 'tz': 'UTC', 'attendance_ids': [(5, 0, 0)] + [
                (0, 0, {'name': 'PM', 'dayofweek': str(day), 'hour_from': 13, 'hour_to': 17,
                        'day_period': 'afternoon'}) for day in range(5)]})
        self.env['resource.resource'].create({
            'name': 'Omar', 'user_id': self.designer.id, 'calendar_id': afternoons.id, 'tz': 'UTC'})
        items = self.Item.create([{'x_name': 'Staff job', 'x_duration': 2, 'x_staff_id': self.designer.id},
                                  {'x_name': 'Free job', 'x_duration': 2}])
        run = self.solve(self.staff_problem(items, company_hours))
        run.action_apply()
        self.assertEqual(items[0].x_start, T0.replace(hour=13), "Omar works afternoons only")
        self.assertEqual(items[1].x_start, T0, "a job without a person is not limited")

    # M3 ------------------------------------------------------------------
    def test_money_in_another_currency_is_converted(self):
        company = self.env.company
        other = self.env['res.currency'].with_context(active_test=False).search(
            [('id', '!=', company.currency_id.id)], limit=1)
        other.active = True
        self.env['res.currency.rate'].create({'currency_id': other.id, 'rate': 4.0, 'company_id': company.id,
                                              'name': '2000-01-01'})
        item = self.Item.create({'x_name': 'Foreign', 'x_fee': 100.0, 'x_fee_currency_id': other.id})
        problem = self.lp(item, objective_field_id=False, objective_path='x_fee')
        expected = other._convert(100.0, company.currency_id, company, fields.Date.today(), round=False)
        self.assertAlmostEqual(problem._or_value(item, 'x_fee', {}), expected, places=6)
        self.assertNotAlmostEqual(expected, 100.0)
        self.assertEqual(problem._or_qty_ratio(item, {}), 1.0, "no product: nothing to convert")

    # M4 ------------------------------------------------------------------
    def test_template_limit_read_on_grouped_record(self):
        template = self.env['or.template'].create({
            'name': 'Per machine', 'problem_type': 'lp', 'model_name': 'x_or_item',
            'config': json.dumps({
                'values': {'objective_sense': 'max', 'ub_infinite': True},
                'fields': {'var_field_id': ['x_qty']},
                'constraints': [{'name': 'Machine hours', 'coef_path': 'x_hours', 'operator': '<=',
                                 'group_by': ['x_machine_id'], 'rhs_field': 'x_or_machine/x_capacity'}]})})
        problem = self.env['or.problem'].browse(template.action_use()['res_id'])
        line = problem.constraint_ids
        self.assertEqual((line.rhs_mode, line.rhs_field_id.name, line.group_by_field_id.name),
                         ('group_field', 'x_capacity', 'x_machine_id'))

    # M5 ------------------------------------------------------------------
    def test_skip_penalty_must_be_positive(self):
        with self.assertRaises(ValidationError):
            self.env['or.problem'].create({
                'name': 'Routes', 'problem_type': 'routing', 'model_id': self.item_model.id,
                'route_allow_drop': True, 'route_drop_penalty_km': 0})

    # M6 ------------------------------------------------------------------
    def route_problem(self, **vals):
        depot = self.env['res.partner'].create({'name': 'Depot', 'partner_latitude': 24.63,
                                                'partner_longitude': 46.71})
        customers = self.env['res.partner'].create([
            {'name': 'C%s' % i, 'partner_latitude': 24.63 + 0.05 * i, 'partner_longitude': 46.71} for i in (1, 2)])
        items = self.Item.create([{'x_name': c.name, 'x_partner_id': c.id} for c in customers])
        values = {'name': 'Routes', 'problem_type': 'routing', 'model_id': self.item_model.id,
                  'domain': "[('id', 'in', %s)]" % items.ids,
                  'route_partner_field_id': self.field('x_partner_id').id, 'route_depot_id': depot.id,
                  'route_sequence_field_id': self.field('x_seq').id, 'route_departure_mode': 'fixed',
                  'route_departure_date': T0, 'time_limit': 1,
                  'route_vehicle_ids': [(0, 0, {'name': 'Van'})]}
        values.update(vals)
        return items, self.env['or.problem'].create(values)

    def test_end_of_shift(self):
        # C2 is 11 km away at 40 km/h x 1.3: about 43 minutes there and back, more than 30 minutes
        _items, problem = self.route_problem(route_allow_drop=True)
        problem.route_vehicle_ids.max_hours = 0.5
        run = self.solve(problem)
        self.assertIn('C2', run.line_ids.filtered('route_dropped').mapped('res_name'))

    def test_road_distances_server(self):
        _items, problem = self.route_problem()
        self.env['ir.config_parameter'].sudo().set_param('operations_research.osrm_url', 'https://osrm.test')
        table = {'code': 'Ok', 'distances': [[0, 1000, 2000], [1000, 0, 1000], [2000, 1000, 0]],
                 'durations': [[0, 60, 120], [60, 0, 60], [120, 60, 0]]}
        with patch('requests.get') as get:
            get.return_value.json.return_value = table
            get.return_value.raise_for_status.return_value = None
            run = self.solve(problem)
        self.assertIn('road distances server', run.log)
        self.assertAlmostEqual(run.objective_value, 4.0)  # depot -> C1 -> C2 -> depot: 1 + 1 + 2 km
        with patch('requests.get', side_effect=OSError('offline')):
            run = self.solve(problem)
        self.assertIn('could not be used', run.log)
        self.assertIn(run.solver_status, ('optimal', 'feasible'))

    # L1 ------------------------------------------------------------------
    def test_minimizing_without_limits_is_not_blocked(self):
        items = self.Item.create([{'x_name': 'A', 'x_price': 3}])
        problem = self.lp(items, objective_sense='min')
        self.assertNotIn('blocker', [level for level, _msg in problem._or_setup_checks()])
        problem.objective_sense = 'max'
        self.assertIn('blocker', [level for level, _msg in problem._or_setup_checks()])

    # L3 ------------------------------------------------------------------
    def test_degenerate_shadow_prices_are_explained(self):
        items = self.Item.create([{'x_name': 'x', 'x_price': 3, 'x_load': 1, 'x_weight': 1, 'x_max': 3},
                                  {'x_name': 'y', 'x_price': 2, 'x_load': 1, 'x_weight': 3}])
        problem = self.lp(items, [{'name': 'a', 'coef_field_id': 'x_load', 'rhs_value': 4},
                                  {'name': 'b', 'coef_field_id': 'x_weight', 'rhs_value': 6}],
                          ub_infinite=False, ub_field_id=self.field('x_max').id)
        items[1].x_max = 100
        run = self.solve(problem)
        self.assertAlmostEqual(run.objective_value, 11.0)
        self.assertIn('Several sets of shadow prices', run.log)

    # L4 ------------------------------------------------------------------
    def test_limit_filter_uses_the_database(self):
        items = self.Item.create([{'x_name': 'Alpha', 'x_price': 1, 'x_load': 1},
                                  {'x_name': 'Beta', 'x_price': 1, 'x_load': 1}])
        problem = self.lp(items, [{'name': 'A only', 'coef_field_id': 'x_load', 'rhs_value': 2,
                                   'domain': "[('x_name', '=ilike', 'alpha')]"}])
        self.assertEqual(problem.constraint_ids._or_subset(items), items[0])

    # Result names -------------------------------------------------------
    def test_result_line_has_a_name_when_the_record_has_none(self):
        # like purchase lines without a description, whose display name is empty
        items = self.Item.create([{'x_price': 3, 'x_load': 1}, {'x_name': 'Named', 'x_price': 1, 'x_load': 1}])
        run = self.solve(self.lp(items, [{'name': 'Cap', 'coef_field_id': 'x_load', 'rhs_value': 1}]))
        names = run.line_ids.sorted('res_id').mapped('res_name')
        self.assertEqual(names, ['OR Item #%s' % items[0].id, 'Named'])
