import random
from unittest.mock import patch

from odoo.tests import BaseCase, tagged

from ..tools import linear


def var(key, lb=0.0, ub=None, vtype='continuous'):
    return {'key': key, 'lb': lb, 'ub': ub, 'type': vtype}


def row(key, coefs, op, rhs):
    return {'key': key, 'coefs': coefs, 'op': op, 'rhs': rhs}


@tagged('post_install', '-at_install', 'operations_research')
class TestAssignmentFlow(BaseCase):
    """Unit-load assignment is solved as a min-cost flow and must match the MIP exactly."""

    def _both(self, *args, **kwargs):
        flow = linear.solve_assignment(*args, **kwargs)
        with patch.object(linear, 'is_unit_assignment', lambda *a: False):
            mip = linear.solve_assignment(*args, **kwargs)
        return flow, mip

    def test_flow_is_used_for_unit_loads_only(self):
        costs = {(1, 'a'): 3, (1, 'b'): 1, (2, 'a'): 2, (2, 'b'): 5}
        res = linear.solve_assignment([1, 2], ['a', 'b'], costs, {}, {})
        self.assertEqual(res['solver'], 'OR-Tools Min-Cost Flow')
        self.assertEqual(res['assignment'], {1: 'b', 2: 'a'})
        self.assertAlmostEqual(res['objective'], 3.0)
        res = linear.solve_assignment([1, 2], ['a', 'b'], costs, {1: 2.0, 2: 1.0}, {'a': 2, 'b': 2})
        self.assertNotEqual(res['solver'], 'OR-Tools Min-Cost Flow', "uneven loads need the MIP")
        res = linear.solve_assignment([1], ['a'], {(1, 'a'): 1}, {}, {'a': -1})
        self.assertNotEqual(res['solver'], 'OR-Tools Min-Cost Flow', "a negative capacity keeps the MIP")
        self.assertEqual(res['status'], linear.INFEASIBLE)

    def test_flow_matches_mip_on_random_instances(self):
        rng = random.Random(42)
        for case in range(120):
            tasks = list(range(rng.randint(0, 6)))
            resources = ['r%d' % i for i in range(rng.randint(0, 4))]
            decimals = rng.choice([0, 2, 6])
            costs = {(t, r): round(rng.uniform(-20, 60), decimals) for t in tasks for r in resources}
            allowed = {key for key in costs if rng.random() < 0.7} if rng.random() < 0.5 else None
            capacities = {r: rng.choice([0, 1, 2, 2.5, 3, 10]) for r in resources}
            kwargs = dict(allowed=allowed, assign_all=rng.random() < 0.5,
                          unassigned_penalty=rng.choice([0, 5, 30, 1000]), maximize=rng.random() < 0.5)
            flow, mip = self._both(tasks, resources, costs, {}, capacities, **kwargs)
            msg = 'case %s: %s' % (case, kwargs)
            self.assertEqual(flow['status'], mip['status'], msg)
            if flow['status'] != linear.OPTIMAL:
                continue
            self.assertAlmostEqual(flow['objective'], mip['objective'], places=4, msg=msg)
            self.assertEqual(set(flow['capacity_usage']), set(mip['capacity_usage']), msg)
            for res in resources:
                used = sum(1 for t in tasks if flow['assignment'][t] == res)
                self.assertLessEqual(used, capacities[res], msg)
            for task, res in flow['assignment'].items():
                if res is not None and allowed is not None:
                    self.assertIn((task, res), allowed, msg)
                if kwargs['assign_all']:
                    self.assertIsNotNone(res, msg)

    def test_fractional_and_zero_capacity(self):
        costs = {(t, r): 1 for t in (1, 2, 3) for r in ('a', 'b')}
        res = linear.solve_assignment([1, 2, 3], ['a', 'b'], costs, {}, {'a': 2.5, 'b': 0},
                                      assign_all=False, unassigned_penalty=10)
        self.assertEqual(sorted(filter(None, res['assignment'].values())), ['a', 'a'])
        self.assertAlmostEqual(res['capacity_usage']['a']['slack'], 0.5)
        self.assertAlmostEqual(res['capacity_usage']['b']['slack'], 0.0)

    def test_empty_inputs(self):
        res = linear.solve_assignment([], ['a'], {}, {}, {'a': 1})
        self.assertEqual((res['status'], res['assignment']), (linear.OPTIMAL, {}))
        res = linear.solve_assignment([1], [], {}, {}, {})
        self.assertEqual(res['status'], linear.INFEASIBLE)
        res = linear.solve_assignment([1], [], {}, {}, {}, assign_all=False, unassigned_penalty=4)
        self.assertEqual((res['status'], res['assignment']), (linear.OPTIMAL, {1: None}))
        self.assertAlmostEqual(res['objective'], 4.0)

    def test_maximize_leaves_unprofitable_records(self):
        costs = {(1, 'a'): 5, (2, 'a'): -3}
        res = linear.solve_assignment([1, 2], ['a'], costs, {}, {'a': 2}, assign_all=False, maximize=True)
        self.assertEqual(res['assignment'], {1: 'a', 2: None})
        self.assertAlmostEqual(res['objective'], 5.0)

    def test_cost_scaling(self):
        self.assertEqual(linear._cost_scale([1, 2, 3]), (1, True))
        self.assertEqual(linear._cost_scale([1.25, 0.5]), (100, True))
        scale, exact = linear._cost_scale([1 / 3])
        self.assertFalse(exact)
        self.assertEqual(linear._cost_scale([4e10, 0.5]), (10, True))
        scale, exact = linear._cost_scale([5e11, 0.05])
        self.assertFalse(exact, "huge costs keep fewer decimals")
        self.assertLessEqual(scale * 5e11, linear.FLOW_MAX_COST)
        res = linear.solve_assignment([1, 2], ['a', 'b'], {(1, 'a'): 1 / 3, (1, 'b'): 0.5,
                                                          (2, 'a'): 0.5, (2, 'b'): 1 / 3}, {}, {})
        self.assertFalse(res['exact_costs'])
        self.assertAlmostEqual(res['objective'], 2 / 3, places=9, msg="objective uses the real costs")

    def test_large_instance_is_fast(self):
        rng = random.Random(0)
        tasks, resources = list(range(600)), list(range(40))
        costs = {(t, r): rng.randint(1, 100) for t in tasks for r in resources}
        res = linear.solve_assignment(tasks, resources, costs, {}, dict.fromkeys(resources, 15))
        self.assertEqual(res['status'], linear.OPTIMAL)
        self.assertLess(res['wall_time'], 5.0)
        self.assertEqual(len([t for t, r in res['assignment'].items() if r is not None]), 600)


@tagged('post_install', '-at_install', 'operations_research')
class TestElasticRepair(BaseCase):

    def test_at_least_against_at_most(self):
        res = linear.elastic_repair([var('x')], [row('min', {'x': 1}, '>=', 5), row('max', {'x': 1}, '<=', 3)])
        self.assertEqual(res['status'], linear.OPTIMAL)
        # relative change: lowering 5 to 3 (40%) is cheaper than raising 3 to 5 (67%)
        self.assertEqual(set(res['changes']), {'min'})
        self.assertAlmostEqual(res['changes']['min'], -2.0)

    def test_exactly(self):
        res = linear.elastic_repair([var('x', 0, 2, 'integer')], [row('eq', {'x': 1}, '=', 7)])
        self.assertAlmostEqual(res['changes']['eq'], -5.0)
        res = linear.elastic_repair([var('x', 9, None)], [row('eq', {'x': 1}, '=', 7)])
        self.assertAlmostEqual(res['changes']['eq'], 2.0)

    def test_feasible_needs_no_change(self):
        res = linear.elastic_repair([var('x')], [row('max', {'x': 1}, '<=', 3)])
        self.assertEqual((res['status'], res['changes']), (linear.OPTIMAL, {}))

    def test_bounds_are_the_cause(self):
        res = linear.elastic_repair([var('x', 0.2, 0.8, 'integer')], [row('max', {'x': 1}, '<=', 3)])
        self.assertEqual(res['status'], linear.INFEASIBLE)
        self.assertEqual(res['changes'], {})


@tagged('post_install', '-at_install', 'operations_research')
class TestTimeBudget(BaseCase):

    def test_unbounded_check_uses_what_is_left(self):
        limits = []
        real = linear.solve_linear

        def spy(*args, **kwargs):
            limits.append(kwargs.get('time_limit'))
            return real(*args, **kwargs)

        with patch.object(linear, 'solve_linear', spy):
            res = linear.solve_linear([var('x', 0, None, 'integer')], {'x': 1},
                                      [row('a', {'x': 1}, '>=', 3), row('b', {'x': 1}, '<=', 2)],
                                      time_limit=4)
        self.assertEqual(res['status'], linear.INFEASIBLE)
        self.assertEqual(len(limits), 2)
        self.assertLessEqual(limits[1], 4)
        self.assertLessEqual(res['wall_time'], 4.5)
