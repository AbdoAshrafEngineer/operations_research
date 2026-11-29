import { _t } from "@web/core/l10n/translation";
import { findVisible, guideRegistry } from "./or_guide_service";

/*
 * Guided tours. Every problem type follows the same path, so users learn it once:
 *   1. the question   2. set it up   3. Check Setup   4. Solve
 *   5. read the answer   6. apply or undo   7. the picture (Gantt / map)
 * The tours only point and explain: they never solve or apply on the user's data.
 */

const field = (name) => `.o_field_widget[name=${name}]`;
const tab = (name) => `.o_notebook .nav-link[name=${name}]`;
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** Open a notebook tab when it is there (hidden tabs are simply skipped). */
const openTab = (name) => async () => {
    const el = findVisible(tab(name));
    if (el) {
        el.click();
        await sleep(350);
    }
};

const PROBLEM_ACTION = "operations_research.or_problem_action";
const NEW_LP = { default_problem_type: "lp" };
const hasRun = (ctx) => !ctx.noRun;
const runDomain = (type) => [
    ["problem_type", "=", type],
    ["has_solution", "=", true],
];

/** First step of a problem-type tour: open the latest problem of that type (or a new one). */
function intro(type, title, text) {
    return {
        before: async (h) => {
            await h.openRecord("or.problem", [["problem_type", "=", type]], {
                newContext: { default_problem_type: type },
            });
            const runs = await h.orm.search("or.run", runDomain(type), { limit: 1 });
            h.ctx.noRun = !runs.length;
        },
        title,
        text,
    };
}

/** Check, solve, read the answer, apply: the same for every problem type. */
function checkSolveReview(type, { results, extra = [], picture = [], done }) {
    return [
        {
            target: "button[name=action_check_setup]",
            title: _t("Check Setup"),
            text: _t("Always press Check Setup before solving. Odoo reads your records and tells you, in plain words, what is missing (an empty field, a limit with no value) and how to fix it."),
        },
        {
            target: "button[name=action_run]",
            title: _t("Solve"),
            text: _t("Press Solve. Small problems answer in seconds. For big ones use Solve in Background: keep working, a message tells you when the answer is ready.\nSolving never changes your records."),
        },
        {
            when: (ctx) => ctx.noRun,
            title: _t("Solve it once, then come back"),
            text: _t("This kind of problem has no answer yet. Press Solve, then start this tour again: it will continue with how to read the answer and apply it."),
        },
        {
            when: hasRun,
            before: (h) => h.openRecord("or.run", runDomain(type)),
            target: field("solver_status"),
            title: _t("The answer: is it the best?"),
            text: _t("Every Solve is saved as a run like this one.\nOptimal = the best possible plan.\nFeasible = a good plan, not proven best (give it more time).\nInfeasible = your limits cannot all be met.\nUnbounded = a limit is missing."),
        },
        {
            when: hasRun,
            before: openTab("benefit"),
            target: field("kpi_ids"),
            optional: true,
            title: _t("What you gain"),
            text: _t("Your current plan next to the proposal, measured the same way: cost, profit, kilometres, hours late. Green lines are better than today."),
        },
        {
            when: hasRun,
            before: openTab("results"),
            target: field("line_ids"),
            optional: true,
            title: _t("What changes, record by record"),
            text: results,
        },
        ...extra.map((step) => ({ when: hasRun, ...step })),
        {
            when: hasRun,
            target: "button[name=action_view_apply_choice] || button[name=action_apply] || button[name=action_undo_apply]",
            optional: true,
            title: _t("Apply all, or only some lines"),
            text: _t("Choose What to Apply lets you tick only the lines you agree with. Apply writes everything.\nIf someone changed a record after solving, Odoo warns you instead of overwriting their work. Applying needs the Manager role."),
        },
        {
            when: hasRun,
            target: "button[name=action_undo_apply] || .o_statusbar_status",
            optional: true,
            title: _t("Undo at any time"),
            text: _t("After applying, Undo Apply puts every old value back. The chatter keeps who solved, who applied and when."),
        },
        ...picture.map((step) => ({ when: hasRun, ...step })),
        {
            when: hasRun,
            title: _t("Done"),
            text: done,
        },
    ];
}

guideRegistry.add("welcome", {
    sequence: 1,
    name: _t("Welcome: find your way"),
    description: _t("A 2-minute walk through the app: dashboard, problems, runs and who can do what."),
    icon: "fa-compass",
    video: "operations_research_for_odoo.mp4",
    steps: () => [
        {
            before: (h) => h.openAction("operations_research.or_dashboard_action"),
            title: _t("Welcome to Operations Research"),
            text: _t("This app finds the best answer to everyday planning questions: how much to make, who does what, when to do it, and which route to drive.\nYou describe the question once, press Solve, check the answer and apply it."),
        },
        {
            target: ".o_or_dashboard .o_or_kpis",
            title: _t("The dashboard"),
            text: _t("Your numbers at a glance: how many problems you have, how many times they were solved, and how many answers are waiting."),
        },
        {
            target: ".o_or_kpi_to_apply",
            title: _t("Answers waiting for you"),
            text: _t("'To Apply' counts answers that are ready but not yet written into your records. Click it to see them."),
        },
        {
            target: ".o_or_recent",
            title: _t("Recent runs"),
            text: _t("Every time someone presses Solve, a run is saved here with its result. Click a line to open it."),
        },
        {
            target: ".o_main_navbar [data-menu-xmlid='operations_research.or_menu_problems']",
            title: _t("Problems"),
            text: _t("A problem is a saved question, for example 'How much glass should we produce this week?'. You build it once and solve it again whenever your data changes."),
        },
        {
            target: ".o_main_navbar [data-menu-xmlid='operations_research.or_menu_runs']",
            title: _t("Runs"),
            text: _t("The history of all answers: when, by whom, and whether they were applied."),
        },
        {
            target: ".o_or_tutorials_button",
            optional: true,
            title: _t("Tutorials"),
            text: _t("Come back here any time for videos and guided tours like this one."),
        },
        {
            title: _t("Who can do what"),
            text: _t("Users solve problems and look at the answers.\nDesigners also create and change problems.\nManagers also apply answers to the records.\nSet this per person in Settings > Users."),
        },
        {
            title: _t("Next: one tour per kind of question"),
            text: _t("How much? Who does what? When? Which route?\nEach tour goes the same way: set it up, check, solve, read the answer, apply. Pick the one closest to your work."),
        },
    ],
});

guideRegistry.add("how_much", {
    sequence: 2,
    name: _t("How much? (quantities)"),
    video: "operations_research_for_odoo.mp4#t=19",
    description: _t("Production mix, purchase budget, which projects to fund: set it up, solve, find the bottleneck and apply."),
    icon: "fa-sliders",
    steps: () => [
        intro(
            "lp",
            _t("The question: how much?"),
            _t("Example: how many tables and chairs should we make this week to earn the most, without using more wood or painting hours than we have?\nWe will set it up, check it, solve it, read the answer and apply it.")
        ),
        {
            target: field("name"),
            title: _t("A clear name"),
            text: _t("Use a name everyone understands, e.g. 'Weekly production plan'."),
        },
        {
            target: field("problem_type"),
            title: _t("Kind of question"),
            text: _t("'Linear / Integer Program' answers 'how much?'. The other kinds have their own tours."),
        },
        {
            target: field("model_id"),
            title: _t("Which records"),
            text: _t("The records that each get a number, e.g. Manufacturing Orders or Products. Any model works, including your own."),
        },
        {
            target: field("domain"),
            optional: true,
            title: _t("Only some of them"),
            text: _t("Optional filter, e.g. only orders that are not done yet. The counter shows how many records take part."),
        },
        {
            before: openTab("lp_decision"),
            target: field("var_field_id"),
            title: _t("Decide: the field Odoo fills in"),
            text: _t("The number the solver chooses for every record, e.g. 'Quantity To Produce'. Nothing is written until you apply."),
        },
        {
            target: field("var_type"),
            title: _t("Whole or decimal"),
            text: _t("Integer = whole pieces (tables). Continuous = decimals (kilos, hours). Yes / No = pick or skip each record."),
        },
        {
            target: field("objective_sense"),
            title: _t("Goal: more or less?"),
            text: _t("Maximize profit or output, or Minimize cost or waste."),
        },
        {
            target: field("objective_path"),
            title: _t("Goal: the value of one unit"),
            text: _t("For example 'Unit Margin': 300 per table, 200 per chair. Odoo adds it up over all records: margin x quantity."),
        },
        {
            target: `${field("ub_field_id")} || ${field("ub_value")} || ${field("lb_field_id")}`,
            optional: true,
            title: _t("Smallest and largest per record"),
            text: _t("Optional, from a field or a fixed number. Example: never make more than the customer ordered."),
        },
        {
            before: openTab("lp_constraints"),
            target: field("constraint_ids"),
            title: _t("Limits: what you cannot exceed"),
            text: _t("One line per limit, e.g. 'wood used must be at most 120 m'. Each line is summarized in plain words under it. Untick a line to try without it."),
        },
        ...checkSolveReview("lp", {
            results: _t("For every record: today's value, the proposed value and the difference. Click the arrow at the end of a line to open the record."),
            extra: [
                {
                    before: openTab("constraints"),
                    target: field("constraint_result_ids"),
                    optional: true,
                    title: _t("The bottleneck"),
                    text: _t("How much of each limit the plan uses. 'Bottleneck' = fully used: this is what stops you doing more.\nShadow Price = what one more unit of that limit is worth, e.g. one more painting hour adds 100 to the profit."),
                },
                {
                    before: openTab("conflicts"),
                    target: field("conflict_ids"),
                    optional: true,
                    title: _t("No plan possible? Read why"),
                    text: _t("When the limits cannot all be met, this tab shows the smallest change that makes a plan possible, e.g. 'customer order: 35 to 30 tables'."),
                },
            ],
            done: _t("That is the whole path for 'How much?': records, decide, goal, limits, Check Setup, Solve, read the gain and the bottleneck, apply.\nTry 'What-if scenarios' next to compare options."),
        }),
    ],
});

guideRegistry.add("assignment", {
    sequence: 3,
    name: _t("Who does what? (assignment)"),
    description: _t("Give each lead, job, order or student to the best person, machine or class, within capacity."),
    icon: "fa-users",
    requires: "assignment",
    steps: () => [
        intro(
            "assignment",
            _t("The question: who does what?"),
            _t("Example: put each job on the cheapest machine that can do it, without giving any machine more work than it can take.\nEvery record gets exactly one resource.")
        ),
        {
            target: field("model_id"),
            title: _t("Which records"),
            text: _t("The things to hand out: leads, work orders, tasks, deliveries..."),
        },
        {
            before: openTab("assignment"),
            target: field("assign_field_id"),
            title: _t("Decide: who gets it"),
            text: _t("The field that receives the answer, e.g. 'Salesperson' or 'Work Center'. Its records are the resources Odoo chooses from."),
        },
        {
            target: field("assign_domain"),
            optional: true,
            title: _t("Which resources"),
            text: _t("Optional filter on the resources, e.g. only active machines or only one sales team."),
        },
        {
            target: field("assign_cost_mode"),
            title: _t("Goal: the cost of each choice"),
            text: _t("The same for everyone, a value on the resource (e.g. hourly rate), or record x resource (e.g. hours x rate). Odoo picks the cheapest total, or the highest if you maximize."),
        },
        {
            target: `${field("assign_capacity_field_id")} || ${field("assign_task_load_field_id")}`,
            title: _t("Limit: capacity"),
            text: _t("How much each resource can take, and how much each record needs. Leave it empty for one record per resource."),
        },
        {
            target: `${field("assign_task_match_field_id")} || ${field("assign_mismatch_policy")}`,
            optional: true,
            title: _t("Limit: the right skill"),
            text: _t("Optional: the record's needed skill must equal the resource's skill. A mismatch can be forbidden or just cost extra."),
        },
        {
            target: field("assign_all"),
            title: _t("Must every record be assigned?"),
            text: _t("If capacity may be short, untick it: some records stay unassigned at a penalty, instead of 'no plan possible'."),
        },
        ...checkSolveReview("assignment", {
            results: _t("For every record: today's resource next to the proposed one. Bold lines will change."),
            done: _t("That is the whole path for 'Who does what?': records, who gets it, cost, capacity and skills, Check Setup, Solve, compare, apply only the lines you want."),
        }),
    ],
});

guideRegistry.add("scheduling", {
    sequence: 4,
    name: _t("When? (scheduling and Gantt)"),
    video: "operations_research_for_odoo.mp4#t=353",
    description: _t("Give jobs start and end times: one job at a time per machine, in the right order, on time."),
    icon: "fa-tasks",
    requires: "scheduling",
    steps: () => [
        intro(
            "scheduling",
            _t("The question: when?"),
            _t("Example: plan this week's work orders so a machine never does two at once, painting waits for cutting, and orders are on time.\nOdoo writes a start and end on every record.")
        ),
        {
            target: field("model_id"),
            title: _t("Which records"),
            text: _t("The jobs to plan: work orders, project tasks, maintenance requests..."),
        },
        {
            before: openTab("scheduling"),
            target: `${field("sched_duration_field_id")} || ${field("sched_duration_unit")}`,
            title: _t("How long each job takes"),
            text: _t("A field with the duration, in minutes, hours or days."),
        },
        {
            target: field("sched_resource_field_id"),
            title: _t("Limit: one job at a time"),
            text: _t("The machine or person doing the job. Jobs on the same one never overlap."),
        },
        {
            target: field("sched_predecessor_field_id"),
            optional: true,
            title: _t("Limit: the order of work"),
            text: _t("Jobs listed here must finish first, e.g. cutting before painting."),
        },
        {
            target: `${field("sched_time_mode")} || ${field("sched_calendar_id")}`,
            optional: true,
            title: _t("Working hours"),
            text: _t("Plan around the clock, or only in working hours with public holidays from a calendar."),
        },
        {
            target: `${field("sched_start_mode")} || ${field("sched_start_date")}`,
            optional: true,
            title: _t("When work can begin"),
            text: _t("From now, from a fixed date, or from a 'not before' date on each job."),
        },
        {
            target: `${field("sched_deadline_field_id")} || ${field("sched_deadline_mode")}`,
            optional: true,
            title: _t("Deadlines"),
            text: _t("Soft = try to be on time, being late costs more for important jobs. Hard = must be on time, otherwise there is no plan."),
        },
        {
            target: field("sched_objective"),
            title: _t("Goal"),
            text: _t("Finish everything as early as possible, be late as little as possible, or finish important jobs first."),
        },
        {
            target: `${field("sched_start_field_id")} || ${field("sched_end_field_id")}`,
            title: _t("Decide: where the dates go"),
            text: _t("The start and end date fields that receive the plan when you apply."),
        },
        ...checkSolveReview("scheduling", {
            results: _t("For every job: today's start, the new start and end, and the minutes late (red)."),
            picture: [
                {
                    target: "button[name=action_open_gantt]",
                    optional: true,
                    title: _t("See it on a Gantt"),
                    text: _t("The Gantt button draws the plan. We open it now."),
                },
                {
                    before: async (h) => {
                        if (findVisible("button[name=action_open_gantt]")) {
                            await h.click("button[name=action_open_gantt]");
                        }
                    },
                    target: ".o_or_gantt_grid || .o_or_gantt",
                    optional: true,
                    title: _t("Reading the Gantt"),
                    text: _t("One row per machine or person. Purple = new times, gray = unchanged, red = late. Click a bar to open the job."),
                },
            ],
            done: _t("That is the whole path for 'When?': jobs, duration, who does them, order of work, working hours, deadlines, goal, Check Setup, Solve, read the Gantt, apply."),
        }),
    ],
});

guideRegistry.add("routing", {
    sequence: 5,
    name: _t("Which route? (delivery routing)"),
    video: "operations_research_for_odoo.mp4#t=204",
    description: _t("Which van visits which customer, in which order: fewest kilometres, within capacity and time windows."),
    icon: "fa-truck",
    requires: "routing",
    steps: () => [
        intro(
            "routing",
            _t("The question: which route?"),
            _t("Example: two vans, seven deliveries. Which van goes where, in which order, driving as little as possible?\nOdoo writes the van, the stop number and the arrival time on every delivery.")
        ),
        {
            target: field("model_id"),
            title: _t("Which records"),
            text: _t("The stops to visit: deliveries, sales orders, service calls..."),
        },
        {
            before: openTab("routing"),
            target: `${field("route_location_mode")} || ${field("route_partner_field_id")}`,
            title: _t("Where each stop is"),
            text: _t("From the customer on the record (its latitude and longitude), or from two fields. Check Setup lists customers with no location."),
        },
        {
            target: field("route_demand_field_id"),
            optional: true,
            title: _t("How much each stop needs"),
            text: _t("Pallets, boxes or kilos. A van never carries more than its capacity."),
        },
        {
            target: `${field("route_tw_start_field_id")} || ${field("route_service_field_id")}`,
            optional: true,
            title: _t("Time at the stop and opening hours"),
            text: _t("Optional: minutes spent at each stop, and the earliest and latest arrival time."),
        },
        {
            target: `${field("route_depot_id")} || ${field("route_departure_mode")}`,
            title: _t("Depot and departure"),
            text: _t("Where vans start and end, and when they leave. Speed and road factor turn straight-line distance into driving time."),
        },
        {
            target: field("route_vehicle_ids"),
            title: _t("Your vans"),
            text: _t("One line per van: capacity, maximum km, and the record written on its deliveries (e.g. the driver)."),
        },
        {
            target: field("route_balance"),
            optional: true,
            title: _t("Goal: total km or fair routes"),
            text: _t("Off = fewest kilometres in total. On = make the longest route as short as possible first, so no driver gets all the work."),
        },
        {
            target: field("route_allow_drop"),
            optional: true,
            title: _t("Too many stops for today?"),
            text: _t("Tick 'Allow Skipping Stops' to get the best partial plan instead of 'no plan possible'. Skipped stops are listed."),
        },
        {
            target: `${field("route_vehicle_field_id")} || ${field("route_sequence_field_id")} || ${field("route_eta_field_id")}`,
            optional: true,
            title: _t("Decide: what is written"),
            text: _t("The fields that receive the van, the stop number and the arrival time when you apply."),
        },
        ...checkSolveReview("routing", {
            results: _t("For every stop: the van, the stop number and the arrival time."),
            picture: [
                {
                    target: "button[name=action_open_route_map]",
                    optional: true,
                    title: _t("See it on a map"),
                    text: _t("The Map button draws the routes. We open it now."),
                },
                {
                    before: async (h) => {
                        if (findVisible("button[name=action_open_route_map]")) {
                            await h.click("button[name=action_open_route_map]");
                        }
                    },
                    target: ".o_or_route_canvas || .o_or_route_map",
                    optional: true,
                    title: _t("Reading the map"),
                    text: _t("One colour per van, numbers show the visiting order, D is the depot. Click a van on the side to highlight its route."),
                },
            ],
            done: _t("That is the whole path for 'Which route?': stops, location, load, depot, vans, goal, Check Setup, Solve, read the map, apply."),
        }),
    ],
});

guideRegistry.add("whatif_automation", {
    sequence: 6,
    name: _t("What-if scenarios and automatic runs"),
    description: _t("Compare options side by side, and let problems solve themselves on a schedule."),
    icon: "fa-code-fork",
    steps: () => [
        {
            before: async (h) => {
                if (!(await h.openRecord("or.problem", [["parent_id", "=", false]]))) {
                    await h.openRecord("or.problem", [["id", "=", 0]], { newContext: NEW_LP });
                }
            },
            target: "button[name=action_create_scenario]",
            optional: true,
            title: _t("What if...?"),
            text: _t("'New Scenario' copies the problem so you can change a limit (e.g. add an extra shift) without touching the original."),
        },
        {
            target: "button[name=action_compare_scenarios] || button[name=action_view_runs]",
            optional: true,
            title: _t("Compare"),
            text: _t("Solve each scenario, then 'Compare Scenarios' lists their results side by side so you can choose."),
        },
        {
            target: "button[name=action_queue]",
            optional: true,
            title: _t("Solve in Background"),
            text: _t("For big problems: keep working while it solves. You get a message in Discuss when the answer is ready."),
        },
        {
            before: openTab("schedule"),
            target: field("schedule_active"),
            optional: true,
            title: _t("Run automatically"),
            text: _t("Solve every hour, day, week or month, e.g. plan tomorrow's routes every night."),
        },
        {
            target: `${field("schedule_auto_apply")} || ${field("schedule_user_id")}`,
            optional: true,
            title: _t("Apply automatically (Managers)"),
            text: _t("Optional: write the answer automatically when it is the best possible one and nothing changed since solving."),
        },
        {
            before: (h) => h.openAction(PROBLEM_ACTION),
            title: _t("You're ready"),
            text: _t("Settings (Configuration menu) let a manager change the default time limit and the size limits. Happy optimizing!"),
        },
    ],
});
