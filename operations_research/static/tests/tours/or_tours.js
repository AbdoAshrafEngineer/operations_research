import { registry } from "@web/core/registry";

const next = (counter) => [
    { content: `bubble ${counter}`, trigger: `.o_or_guide_counter:contains("${counter}")` },
    { content: "next", trigger: ".o_or_guide_next:enabled", run: "click" },
];

registry.category("web_tour.tours").add("or_tutorials_tour", {
    steps: () => [
        { content: "tutorial cards", trigger: ".o_or_tutorial_how_much .o_or_tutorial_start" },
        { content: "video available", trigger: ".o_or_tutorial_routing .o_or_tutorial_video" },
        { content: "start guided tour", trigger: ".o_or_tutorial_how_much .o_or_tutorial_start", run: "click" },
        ...next("1 / 22"),
        ...next("2 / 22"),
        ...next("3 / 22"),
        { content: "spotlight on a real field", trigger: ".o_or_guide_hole" },
        { content: "auto-play", trigger: ".o_or_guide_play", run: "click" },
        { content: "progress bar", trigger: ".o_or_guide_progress" },
        { content: "close", trigger: ".o_or_guide_close", run: "click" },
        { content: "closed", trigger: "body:not(:has(.o_or_guide))" },
    ],
});

registry.category("web_tour.tours").add("or_gantt_map_tour", {
    steps: () => [
        { trigger: "button[name=action_open_gantt]", run: "click" },
        { trigger: ".o_or_gantt .o_or_gantt_bar" },
        { trigger: ".o_or_gantt button.btn-secondary", run: "click" },
        { trigger: "button[name=action_open_gantt]" },
    ],
});

registry.category("web_tour.tours").add("or_map_tour", {
    steps: () => [
        { trigger: "button[name=action_open_route_map]", run: "click" },
        { trigger: ".o_or_route_map svg polyline" },
        { trigger: ".o_or_route_card", run: "click" },
        { trigger: ".o_or_route_card.border-primary" },
    ],
});

registry.category("web_tour.tours").add("or_dashboard_tour", {
    steps: () => [
        { trigger: ".o_or_dashboard .o_or_kpi_problems .o_or_kpi_value" },
        { trigger: ".o_or_dashboard .o_or_tutorials_button", run: "click" },
        { trigger: ".o_or_tutorials .o_or_tutorial" },
    ],
});

/**
 * Walk a guided tour from the first step to Finish, as a user pressing Next would.
 * Fails when a step stays loading, or when one of the expected titles was never shown.
 */
function walkGuide(key, mustSee, mustSpotlight) {
    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
    const walk = { seen: [], lit: [] };
    /** Press Next up to `count` times (each chunk is one tour step, under the 60 s step limit). */
    const chunk = (count) => ({
        content: "walk the steps",
        trigger: "body",
        timeout: 60000,
        run: async () => {
            for (let n = 0; n < count; n++) {
                let waited = 0;
                while (document.querySelector(".o_or_guide .fa-circle-o-notch") && waited < 15000) {
                    await sleep(100);
                    waited += 100;
                }
                if (!document.querySelector(".o_or_guide")) {
                    return;
                }
                // the spotlight is placed on the next animation frames: give it a moment
                for (let t = 0; t < 15 && !document.querySelector(".o_or_guide_hole"); t++) {
                    await sleep(100);
                }
                const title = document.querySelector(".o_or_guide_title").textContent.trim();
                walk.seen.push(title);
                if (document.querySelector(".o_or_guide_hole")) {
                    walk.lit.push(title);
                }
                const next = document.querySelector(".o_or_guide_next:enabled, .o_or_guide_finish");
                if (!next) {
                    throw new Error(`stuck on "${title}"`);
                }
                next.click();
                await sleep(250);
            }
        },
    });
    return {
        steps: () => [
            { content: "open the tour", trigger: `.o_or_tutorial_${key} .o_or_tutorial_start`, run: "click" },
            { content: "first bubble", trigger: ".o_or_guide .o_or_guide_title" },
            ...[1, 2, 3, 4, 5, 6].map(() => chunk(5)),
            {
                content: "every key step was shown",
                trigger: "body:not(:has(.o_or_guide))",
                run: () => {
                    const { seen, lit } = walk;
                    console.info(`${key}: ${seen.length} steps: ${seen.join(" | ")}`);
                    for (const title of mustSee) {
                        if (!seen.includes(title)) {
                            throw new Error(`${key}: "${title}" not shown. Seen: ${seen.join(" | ")}`);
                        }
                    }
                    for (const title of mustSpotlight) {
                        if (!lit.includes(title)) {
                            throw new Error(`${key}: "${title}" has no spotlight. Lit: ${lit.join(" | ")}`);
                        }
                    }
                },
            },
        ],
    };
}

const REVIEW = ["Check Setup", "Solve", "The answer: is it the best?", "What changes, record by record", "Done"];
registry.category("web_tour.tours").add("or_guide_walk_how_much", walkGuide(
    "how_much",
    ["The question: how much?", "Limits: what you cannot exceed", "The bottleneck", ...REVIEW],
    ["Decide: the field Odoo fills in", "Goal: the value of one unit", "Limits: what you cannot exceed",
     "Check Setup", "The answer: is it the best?", "What changes, record by record", "The bottleneck",
     "Apply all, or only some lines"]
));
registry.category("web_tour.tours").add("or_guide_walk_assignment", walkGuide(
    "assignment",
    ["The question: who does what?", "Limit: capacity", ...REVIEW],
    ["Decide: who gets it", "Goal: the cost of each choice", "Must every record be assigned?", "Solve",
     "What changes, record by record", "Apply all, or only some lines"]
));
registry.category("web_tour.tours").add("or_guide_walk_scheduling", walkGuide(
    "scheduling",
    ["The question: when?", "Reading the Gantt", ...REVIEW],
    ["How long each job takes", "Limit: one job at a time", "Goal", "Check Setup", "What changes, record by record",
     "Reading the Gantt"]
));
registry.category("web_tour.tours").add("or_guide_walk_routing", walkGuide(
    "routing",
    ["The question: which route?", "Reading the map", ...REVIEW],
    ["Where each stop is", "Your vans", "Check Setup", "What changes, record by record", "Reading the map"]
));
registry.category("web_tour.tours").add("or_guide_walk_no_answer_yet", walkGuide(
    "routing",
    ["The question: which route?", "Check Setup", "Solve", "Solve it once, then come back"],
    ["Your vans", "Solve"]
));
