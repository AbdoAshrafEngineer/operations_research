"""Pure-Python wrappers around OR-Tools linear solvers.

These functions take plain Python data (no ORM) so they can be unit tested
in isolation and reused by any template module.
"""
import logging
import math
import time

_logger = logging.getLogger(__name__)

try:
    from ortools.linear_solver import pywraplp
except ImportError:  # pragma: no cover - checked at install via external_dependencies
    pywraplp = None

EPS = 1e-7
# a MIP stopped at the accepted gap is reported "optimal" by the solver; above this real gap we
# say "feasible (not proven best)" and show the gap instead
GAP_TOLERANCE = 1e-6


def ortools_version():
    """Installed OR-Tools version, stored on each run for reproducibility."""
    try:
        import ortools
    except ImportError:  # pragma: no cover
        return False
    return getattr(ortools, '__version__', False)

# Solver statuses stored on or.run.solver_status
OPTIMAL = 'optimal'
FEASIBLE = 'feasible'
INFEASIBLE = 'infeasible'
UNBOUNDED = 'unbounded'
ABNORMAL = 'abnormal'
MODEL_INVALID = 'model_invalid'
NOT_SOLVED = 'not_solved'
SOLUTION_STATUSES = (OPTIMAL, FEASIBLE)


def map_mp_status(status):
    """Map a pywraplp result status to our status keys."""
    mapping = {
        pywraplp.Solver.OPTIMAL: OPTIMAL,
        pywraplp.Solver.FEASIBLE: FEASIBLE,
        pywraplp.Solver.INFEASIBLE: INFEASIBLE,
        pywraplp.Solver.UNBOUNDED: UNBOUNDED,
        pywraplp.Solver.ABNORMAL: ABNORMAL,
        pywraplp.Solver.MODEL_INVALID: MODEL_INVALID,
        pywraplp.Solver.NOT_SOLVED: NOT_SOLVED,
    }
    return mapping.get(status, ABNORMAL)


def _create_solver(is_mip):
    names = ('SCIP', 'CBC') if is_mip else ('GLOP', 'PDLP')
    for name in names:
        solver = pywraplp.Solver.CreateSolver(name)
        if solver:
            return solver, name
    raise RuntimeError("No OR-Tools %s solver available" % ('MIP' if is_mip else 'LP'))


def _finite(value):
    return value is not None and not (isinstance(value, float) and math.isinf(value))


def solve_linear(variables, objective, constraints, maximize=True, time_limit=30,
                 num_threads=1, mip_gap=None):
    """Solve a linear / mixed-integer program.

    :param variables: list of dicts ``{'key', 'lb', 'ub', 'type'}`` where type is
        ``continuous``, ``integer`` or ``binary``. ``lb``/``ub`` may be ``None``
        for -inf/+inf.
    :param objective: dict ``{var_key: coefficient}``
    :param constraints: list of dicts ``{'key', 'coefs': {var_key: coef},
        'op': '<=' | '>=' | '=', 'rhs': float}``
    :return: dict with ``status``, ``objective``, ``bound``, ``gap``, ``values``,
        ``reduced_costs``, ``constraints`` (key -> activity/slack/dual),
        ``has_sensitivity``, ``solver``, ``wall_time``.
    """
    if pywraplp is None:
        raise RuntimeError("Google OR-Tools is not installed (pip install ortools)")
    is_mip = any(v['type'] in ('integer', 'binary') for v in variables)
    solver, solver_name = _create_solver(is_mip)
    inf = solver.infinity()

    mp_vars = {}
    for index, var in enumerate(variables):
        if var['type'] == 'binary':
            lb, ub = 0.0, 1.0
        else:
            lb = var.get('lb') if _finite(var.get('lb')) else -inf
            ub = var.get('ub') if _finite(var.get('ub')) else inf
        name = 'x%d' % index
        if var['type'] in ('integer', 'binary'):
            mp_vars[var['key']] = solver.IntVar(lb, ub, name)
        else:
            mp_vars[var['key']] = solver.NumVar(lb, ub, name)

    mp_cons = {}
    for index, cons in enumerate(constraints):
        rhs = float(cons['rhs'])
        if cons['op'] == '<=':
            lb, ub = -inf, rhs
        elif cons['op'] == '>=':
            lb, ub = rhs, inf
        else:
            lb, ub = rhs, rhs
        ct = solver.Constraint(lb, ub, 'c%d' % index)
        for var_key, coef in cons['coefs'].items():
            if coef:
                ct.SetCoefficient(mp_vars[var_key], float(coef))
        mp_cons[cons['key']] = ct

    obj = solver.Objective()
    for var_key, coef in objective.items():
        if coef:
            obj.SetCoefficient(mp_vars[var_key], float(coef))
    if maximize:
        obj.SetMaximization()
    else:
        obj.SetMinimization()

    if time_limit:
        solver.SetTimeLimit(int(max(time_limit, 0.1) * 1000))
    if num_threads and num_threads > 1:
        solver.SetNumThreads(int(num_threads))  # ignored by solvers without threading
    params = pywraplp.MPSolverParameters()
    if is_mip and mip_gap:
        params.SetDoubleParam(pywraplp.MPSolverParameters.RELATIVE_MIP_GAP, float(mip_gap))

    start = time.monotonic()
    status = map_mp_status(solver.Solve(params))
    wall = time.monotonic() - start
    remaining = (time_limit - wall) if time_limit else None

    result = {
        'status': status,
        'solver': solver_name,
        'wall_time': wall,
        'num_variables': solver.NumVariables(),
        'num_constraints': solver.NumConstraints(),
        'objective': 0.0,
        'bound': 0.0,
        'gap': 0.0,
        'values': {},
        'reduced_costs': {},
        'constraints': {},
        'has_sensitivity': False,
    }
    if status == INFEASIBLE and any(objective.values()) and (remaining is None or remaining >= 0.5):
        # GLOP/SCIP may report a dual-infeasible (unbounded) model as INFEASIBLE.
        # Re-solve as a pure feasibility problem to tell the two apart, within what is left
        # of the time limit: the whole call never runs longer than ``time_limit``.
        feasibility = solve_linear(variables, {}, constraints, maximize=maximize,
                                   time_limit=remaining, num_threads=num_threads)
        if feasibility['status'] in SOLUTION_STATUSES:
            result['status'] = status = UNBOUNDED
        result['wall_time'] = time.monotonic() - start
    if status not in SOLUTION_STATUSES:
        return result

    result['objective'] = obj.Value()
    if is_mip:
        result['bound'] = obj.BestBound()
        denom = max(abs(result['objective']), EPS)
        gap = abs(result['bound'] - result['objective']) / denom
        if status == OPTIMAL and mip_gap and gap > GAP_TOLERANCE:
            # the search stopped at the accepted gap: good enough, but not proven best
            result['status'] = status = FEASIBLE
        result['gap'] = gap if status == FEASIBLE else 0.0
    else:
        result['bound'] = result['objective']

    for key, var in mp_vars.items():
        value = var.solution_value()
        if var.integer():
            value = float(round(value))
        result['values'][key] = value

    sensitivity = not is_mip and status == OPTIMAL
    result['has_sensitivity'] = sensitivity
    activities = solver.ComputeConstraintActivities() if mp_cons else []
    for (key, ct), activity in zip(mp_cons.items(), activities):
        lb, ub = ct.lb(), ct.ub()
        if ub < inf and lb > -inf:
            slack = abs(ub - activity) if lb == ub else min(ub - activity, activity - lb)
        elif ub < inf:
            slack = ub - activity
        else:
            slack = activity - lb
        if abs(slack) < 1e-9:
            slack = 0.0
        result['constraints'][key] = {
            'activity': activity,
            'slack': slack,
            'dual': ct.dual_value() if sensitivity else 0.0,
        }
    if sensitivity:
        for key, var in mp_vars.items():
            result['reduced_costs'][key] = var.reduced_cost()
        result['degenerate'] = is_degenerate(variables, result['values'], result['constraints'])
    return result


def is_degenerate(variables, values, constraints):
    """True when more limits and bounds are tight than there are variables.

    Then the plan sits on a corner where several sets of shadow prices are equally valid, so the
    ones shown are one valid set, not the only one.
    """
    tight = 0
    for var in variables:
        value = values.get(var['key'], 0.0)
        lb, ub = (0.0, 1.0) if var['type'] == 'binary' else (var.get('lb'), var.get('ub'))
        if (_finite(lb) and abs(value - lb) <= 1e-7 * max(1.0, abs(lb))) or (
                _finite(ub) and abs(value - ub) <= 1e-7 * max(1.0, abs(ub))):
            tight += 1
    tight += sum(1 for info in constraints.values() if abs(info['slack']) <= 1e-7)
    return tight > len(variables)


def elastic_repair(variables, constraints, time_limit=30, num_threads=1):
    """Smallest change of the limits that makes an infeasible program feasible.

    Every row gets a slack: ``a.x - s <= b`` (at most), ``a.x + s >= b`` (at least),
    ``a.x - s_up + s_down = b`` (exactly), ``s >= 0``. Minimising the relative slacks
    ``sum s / max(1, |b|)`` gives one repair in business terms ("raise this limit by 6").
    Variable bounds stay hard: if this model is infeasible too, the bounds are the cause.

    :return: dict with ``status`` and ``changes`` ``{row key: signed change of the limit}``
        (only rows that must change).
    """
    elastic_vars = list(variables)
    rows = []
    objective = {}
    for index, cons in enumerate(constraints):
        coefs = dict(cons['coefs'])
        weight = 1.0 / max(1.0, abs(float(cons['rhs'])))
        up, down = ('slack_up', index), ('slack_down', index)
        if cons['op'] in ('<=', '='):
            elastic_vars.append({'key': up, 'lb': 0.0, 'ub': None, 'type': 'continuous'})
            coefs[up] = -1.0
            objective[up] = weight
        if cons['op'] in ('>=', '='):
            elastic_vars.append({'key': down, 'lb': 0.0, 'ub': None, 'type': 'continuous'})
            coefs[down] = 1.0
            objective[down] = weight
        rows.append({'key': cons['key'], 'coefs': coefs, 'op': cons['op'], 'rhs': cons['rhs']})
    result = solve_linear(elastic_vars, objective, rows, maximize=False,
                          time_limit=time_limit, num_threads=num_threads)
    changes = {}
    if result['status'] in SOLUTION_STATUSES:
        for index, cons in enumerate(constraints):
            change = (result['values'].get(('slack_up', index), 0.0)
                      - result['values'].get(('slack_down', index), 0.0))
            if abs(change) > 1e-6 * max(1.0, abs(float(cons['rhs']))):
                changes[cons['key']] = change
    return {'status': result['status'], 'changes': changes, 'wall_time': result['wall_time']}


def solve_assignment(tasks, resources, costs, loads, capacities, allowed=None,
                     assign_all=True, unassigned_penalty=0.0, maximize=False,
                     time_limit=30, num_threads=1):
    """Generalised assignment problem (each task to at most/exactly one resource).

    When every task has load 1 and no capacity is negative, the problem is a transportation
    problem: its LP relaxation has integral optima, so it is solved exactly as a min-cost flow,
    orders of magnitude faster than a MIP. Otherwise it is solved as a MIP.

    :param tasks: list of task keys
    :param resources: list of resource keys
    :param costs: dict ``(task, resource) -> cost`` (or value when maximizing)
    :param loads: dict ``task -> load`` consumed on the resource
    :param capacities: dict ``resource -> capacity``
    :param allowed: optional set of allowed ``(task, resource)`` pairs
    :return: dict like :func:`solve_linear` plus ``assignment`` ``{task: resource|None}``
        and ``capacity_usage`` ``{resource: {activity, slack, dual}}``
    """
    pairs = []
    by_task = {task: [] for task in tasks}
    by_res = {res: [] for res in resources}
    for task in tasks:
        for res in resources:
            if allowed is not None and (task, res) not in allowed:
                continue
            key = (task, res)
            pairs.append(key)
            by_task[task].append(key)
            by_res[res].append(key)
    if is_unit_assignment(tasks, resources, loads, capacities):
        return _solve_assignment_flow(tasks, resources, costs, capacities, pairs, assign_all,
                                      unassigned_penalty, maximize)

    variables = [{'key': key, 'type': 'binary'} for key in pairs]
    objective = {key: costs.get(key, 0.0) for key in pairs}
    constraints = []
    for task in tasks:
        coefs = dict.fromkeys(by_task[task], 1.0)
        if not assign_all:
            # slack variable u_t = 1 when task stays unassigned
            u_key = ('unassigned', task)
            variables.append({'key': u_key, 'type': 'binary'})
            if not maximize:
                objective[u_key] = unassigned_penalty
            coefs[u_key] = 1.0
        constraints.append({'key': ('task', task), 'coefs': coefs, 'op': '=', 'rhs': 1.0})
    for res in resources:
        if not by_res[res]:
            continue
        constraints.append({'key': ('res', res),
                            'coefs': {p: loads.get(p[0], 1.0) for p in by_res[res]},
                            'op': '<=', 'rhs': capacities.get(res, 1.0)})
    result = solve_linear(variables, objective, constraints, maximize=maximize,
                          time_limit=time_limit, num_threads=num_threads)
    assignment = dict.fromkeys(tasks)
    if result['status'] in SOLUTION_STATUSES:
        for key in pairs:
            if result['values'].get(key, 0.0) > 0.5:
                assignment[key[0]] = key[1]
    result['assignment'] = assignment
    result['capacity_usage'] = {
        key[1]: info for key, info in result['constraints'].items() if key[0] == 'res'
    }
    return result


def is_unit_assignment(tasks, resources, loads, capacities):
    """True when every task loads its resource by exactly 1 and no capacity is negative."""
    return (all(abs(loads.get(task, 1.0) - 1.0) <= EPS for task in tasks)
            and all(capacities.get(res, 1.0) >= 0 for res in resources))


# Integer costs for the flow solver: costs with up to 6 decimals stay exact, and the
# largest cost is kept below 1e12 so sums of many costs stay far from the int64 limit.
FLOW_MAX_DECIMALS = 6
FLOW_MAX_COST = 10 ** 12


def _cost_scale(values):
    """(scale, exact): smallest power of ten turning every value into an integer."""
    biggest = max((abs(v) for v in values), default=0.0)
    for decimals in range(FLOW_MAX_DECIMALS + 1):
        scale = 10 ** decimals
        if biggest * scale > FLOW_MAX_COST:
            return (10 ** max(decimals - 1, 0)), False
        if all(abs(v * scale - round(v * scale)) <= 1e-9 * max(1.0, abs(v * scale)) for v in values):
            return scale, True
    return 10 ** FLOW_MAX_DECIMALS, False


def _solve_assignment_flow(tasks, resources, costs, capacities, pairs, assign_all,
                           unassigned_penalty, maximize):
    """Unit-load assignment as a min-cost flow: source -> task -> resource -> sink.

    A record left unassigned flows directly source -> sink at the unassigned cost
    (the penalty when minimizing, 0 when maximizing, as in the MIP).
    """
    from ortools.graph.python import min_cost_flow

    start = time.monotonic()
    sign = -1.0 if maximize else 1.0
    raw = [sign * costs.get(key, 0.0) for key in pairs]
    bypass_cost = 0.0 if maximize else float(unassigned_penalty or 0.0)
    scale, exact = _cost_scale(raw + ([bypass_cost] if not assign_all else []))

    task_node = {task: i for i, task in enumerate(tasks)}
    res_node = {res: len(tasks) + i for i, res in enumerate(resources)}
    source, sink = len(tasks) + len(resources), len(tasks) + len(resources) + 1
    flow = min_cost_flow.SimpleMinCostFlow()
    for task in tasks:
        flow.add_arc_with_capacity_and_unit_cost(source, task_node[task], 1, 0)
    pair_arcs = []
    for key, cost in zip(pairs, raw):
        pair_arcs.append(flow.add_arc_with_capacity_and_unit_cost(
            task_node[key[0]], res_node[key[1]], 1, int(round(cost * scale))))
    for res in resources:
        # whole tasks only: a capacity of 2.5 takes 2 tasks, exactly like the MIP
        cap = int(math.floor(capacities.get(res, 1.0) + EPS))
        flow.add_arc_with_capacity_and_unit_cost(res_node[res], sink, max(0, min(cap, len(tasks))), 0)
    if not assign_all and tasks:
        flow.add_arc_with_capacity_and_unit_cost(source, sink, len(tasks), int(round(bypass_cost * scale)))
    flow.set_node_supply(source, len(tasks))
    flow.set_node_supply(sink, -len(tasks))
    status = flow.solve() if tasks else flow.OPTIMAL

    result = {
        'status': OPTIMAL if status == flow.OPTIMAL else (
            INFEASIBLE if status in (flow.INFEASIBLE, flow.UNBALANCED) else ABNORMAL),
        'solver': 'OR-Tools Min-Cost Flow',
        'wall_time': 0.0,
        'num_variables': flow.num_arcs(),
        'num_constraints': flow.num_nodes(),
        'objective': 0.0, 'bound': 0.0, 'gap': 0.0,
        'values': {}, 'reduced_costs': {}, 'constraints': {}, 'has_sensitivity': False,
        'exact_costs': exact,
    }
    assignment = dict.fromkeys(tasks)
    usage = {}
    if result['status'] == OPTIMAL:
        total = 0.0
        for key, arc in zip(pairs, pair_arcs):
            if flow.flow(arc) > 0:
                assignment[key[0]] = key[1]
                total += costs.get(key, 0.0)
                result['values'][key] = 1.0
        if not assign_all and not maximize:
            total += float(unassigned_penalty or 0.0) * sum(1 for t in tasks if assignment[t] is None)
        result['objective'] = result['bound'] = total
        for res in resources:
            used = float(sum(1 for t in tasks if assignment[t] == res))
            usage[res] = {'activity': used, 'slack': capacities.get(res, 1.0) - used, 'dual': 0.0}
    result['assignment'] = assignment
    # like the MIP: a resource no task may use has no capacity row
    with_pairs = {key[1] for key in pairs}
    result['capacity_usage'] = {res: info for res, info in usage.items() if res in with_pairs}
    result['wall_time'] = time.monotonic() - start
    return result
