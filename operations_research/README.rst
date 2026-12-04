===================================
Operations Research for Odoo
===================================

Find the best plan on your own Odoo records with Google OR-Tools, review what would
change, then apply it.

Every plan has three parts:

* **Decide** - the field the solver chooses (a quantity, a person, a date, a vehicle).
* **Goal** - what to maximise or minimise (revenue, cost, kilometres, finish time).
* **Limits** - what cannot be exceeded (budget, space, capacity, one job at a time).

Video: https://www.youtube.com/watch?v=mnAzq0grUt8

Before you build (planning guide, PDF): https://abdoashrafengineer.github.io/operations_research/before-you-build-guide.pdf

Problem types
=============

* Linear / integer programs (GLOP, SCIP, CBC) with sensitivity analysis and
  "why not?" explanations for infeasible problems.
* Assignment (who does what).
* Scheduling with CP-SAT (resources, predecessors, deadlines, working hours, each
  resource's time off and own hours) and a Gantt view.
* Vehicle routing (capacity, time windows, end of shift, shortest or balanced) and a map
  view; optional real road distances from an OSRM server.

Installation
============

1. ``pip install "ortools>=9.10,<10"`` on the Odoo server (see ``requirements.txt``).
2. Add the module to the addons path, update the Apps list, install
   **Operations Research**.
3. Give users one of the roles: *User* (solve, review), *Designer* (build problems),
   *Manager* (apply, configure, schedule).
4. Open *Operations Research > Tutorials*: one narrated video and 7 guided tours.

Configuration
=============

*Settings > Operations Research*: default time limit, size limits for interactive
solving, number of solver workers, "stuck run" timeout, routing speed (km/h), road factor
(straight-line distance multiplier) and an optional road distances server (OSRM). When a
server is set, stop coordinates are sent to it while solving; if it cannot be reached,
straight lines x road factor are used.

Usage
=====

1. *Problems > New*: pick the type and the model, filter the records with a domain.
2. Fill in Decide / Goal / Limits with the field pickers. Values can follow links,
   e.g. ``product_id.standard_price``.
3. *Solve* (or *Solve in Background*). Review current vs proposed values, the Gantt
   or the map.
4. *Apply*. If a record changed since the solve, the run stops with a conflict list;
   *Force Apply* is reserved to managers.

Runs are executed with the access rights of the user who launched them.

Security and limits
===================

* Users see only their own runs and results; Optimization Managers see every run of their
  companies.
* Filters accept plain values only: ``uid``, ``company_id``, ``company_ids``,
  ``context_today()``, ``relativedelta``, ``datetime``, ``dateutil`` and ``time``.
  Records such as ``user`` are not available in filters.
* When a non-manager changes a scheduled problem (or one of its limits or vehicles),
  *Apply Automatically* is turned off and *Run As* becomes that person.
* *Apply Automatically* applies a plan proven best, a plan within the *Accepted Gap*, or any
  delivery-route plan (the route search never proves optimality). Otherwise the run's chatter
  says why it was not applied.
* A solve takes at most twice its time limit: the search, then, only when no plan exists, the
  analysis explaining why. Problems that cannot finish within the web request limit, and
  routing problems with more than 10 stops, are solved in the background.
* Scheduling within working hours uses the problem's calendar. When the resource field points
  to employees, work centers or users with an employee, their time off and their own working
  hours are kept free too (read with administrator rights: only dates, never the reason).

Extending (developer plugins)
=============================

A new problem type is a small addon::

    class OrProblem(models.Model):
        _inherit = 'or.problem'

        problem_type = fields.Selection(selection_add=[('my_type', 'My Type')],
                                        ondelete={'my_type': 'cascade'})

        def _or_check_my_type(self): ...
        def _or_solve_my_type(self, run): ...          # fill run.line_ids
        def _or_apply_my_type(self, run, lines): ...   # write the proposal
        def _or_snapshot_my_type(self, records): ...   # values used for conflicts
        def _or_written_fields_my_type(self): ...      # fields Apply writes (kept for Undo)
        def _or_setup_checks_my_type(self, records): ...  # optional: Check Setup messages

The queue, review/apply workflow, scenarios, schedules, security and dashboard
work unchanged.

Tests
=====

``odoo-bin -d <db> -i operations_research --test-tags /operations_research --stop-after-init``

Changelog
=========

1.4.0
-----

* Routing: a stop whose delivery window closed before departure is explained (or skipped when
  skipping is allowed) instead of failing silently; a skipped stop keeps its planned date. New
  *Back Within (h)* per vehicle (end of shift). The skip penalty must be above 0 km. Optional
  road distances server (OSRM).
* Scheduling: when Odoo computes the duration from the start and end dates, a job never pauses
  over a break, so Apply cannot make it longer. Each resource's time off and own working hours
  are respected.
* Data: only records of the problem's company are used; amounts in other currencies are
  converted to the company currency, quantities in other units to each record's unit. New
  *Cost Factor* for assignment (e.g. minutes x cost per hour). Template fixes: work center
  capacity in minutes, blocked work orders, stock limit per product.
* Honest results: a plan stopped at the accepted gap is shown as feasible, not optimal;
  several equally valid sets of shadow prices and multi-thread runs are noted in the log. Each
  run keeps the data it read (*Input Data*, debug mode).
* Screens: plain words that match the guided tours (*Kind of Number*, *Odoo Fills In*, *Value of
  One Unit*, *Limits*, *Goal Value*); a next-step hint on new problems and solved runs; Check
  Setup only blocks a maximization without limits; written results are grouped for speed.
* Store page redesigned.

1.3.1
-----

* Security: filters can no longer reach records (a Designer could call ORM methods from a
  filter); a non-manager who changes a scheduled problem, a limit or a vehicle now makes
  scheduled runs use their own rights; users see only their own runs.
* Assignment with one record per slot is solved as a min-cost flow, exact and much faster
  (2,000 records x 100 resources: from about 24 s to under 1 s). Other assignments build their
  model without repeated scans.
* Unassigned Penalty 0 (new default) means automatic: records are left out only when no
  resource can take them. A penalty lower than the costs is flagged in the log.
* Infeasible plans: the log shows the smallest change of the limits that makes the plan
  possible (``Plant 3: 18 → 24 h``); impossible hard deadlines name the jobs and how late
  they would be. The analysis shares one time limit.
* Apply Automatically works for delivery routes and for plans within the accepted gap, and
  explains in the chatter when it does not apply.
* A whole-number decision field requires whole-number variables; older problems are solved in
  whole numbers.
* Default solver threads: up to 4 (CP-SAT schedules search much better with several threads).
* Routing with more than 10 stops is solved in the background.

1.2.1
-----

* Problem Builder stepper: the current step is white on the brand purple, finished steps are
  green with a check, upcoming steps are grey; every coloured label meets 4.5:1 contrast and
  the layout mirrors correctly in Arabic (right to left). Arabic translation completed.

1.2.0
-----

* Build a Problem: a six-screen guided builder (question, records, decide, goal, limits,
  review). Odoo pre-fills every answer from the model's own field names, shows only the
  fields that fit each answer, and sums up the problem in plain words before creating it.
* Working hours follow the user's time zone on Odoo 20 (calendars there have no time zone).

1.1.0
-----

* Security: runs can no longer be edited directly; only the module changes their state,
  "Run As" and "Auto Apply". Only managers can make a scheduled problem run as another
  user, and a non-manager edit turns automatic apply off.
* Scheduling can plan inside working hours and public holidays (``resource.calendar``);
  jobs not finished today continue the next working day. Tasks off the critical path now
  start as early as possible. Priority weights keep their ratios at any size.
* Routing counts decimal loads (0.4 m3, 2.5 pallets) exactly and explains, before solving,
  stops bigger than any vehicle, total load above the fleet, negative loads and reversed
  delivery windows; when no plan fits it names the stops that cannot fit.
* Long solves always run in the background, and the time limit is kept under the server's
  worker limit so a run is never killed half-way.
* 19 templates built on standard Odoo fields; missing apps, fields or filters are reported,
  never fatal.
* Check Setup: blockers, warnings and tips in plain words before solving.
* Benefit: the same measure for the current plan and the proposal (goal value, cost,
  hours, lateness, kilometres). A current plan that breaks a limit is reported instead of
  compared.
* Apply only selected result lines; Undo Apply puts back the previous values and protects
  later edits (Force Undo to override).
* The OR-Tools version is stored on each run.

License
=======

LGPL-3. Author: Abdelrahman Ashraf - https://edu-abdelrahman-ashraf.odoo.com
