import { Component, onWillStart, proxy, t, useProps } from "@odoo/owl";
import { standardActionServiceProps } from "@web/webclient/actions/action_plugin";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { guideRegistry } from "../guide/or_guide_service";

const VIDEO_URL = "https://www.youtube.com/watch?v=mnAzq0grUt8";

export class OrTutorials extends Component {
    static template = "operations_research.Tutorials";
    props = useProps(standardActionServiceProps);

    setup() {
        this.orm = useService("orm");
        this.guide = useService("or_guide");
        this.state = proxy({ tutorials: [] });
        onWillStart(async () => {
            const fields = await this.orm.call("or.problem", "fields_get", [["problem_type"]], {
                attributes: ["selection"],
            });
            const types = fields.problem_type.selection.map(([value]) => value);
            this.state.tutorials = guideRegistry
                .getEntries()
                .map(([key, guide]) => ({ key, ...guide }))
                .filter((guide) => !guide.requires || types.includes(guide.requires))
                .sort((a, b) => (a.sequence || 99) - (b.sequence || 99));
        });
    }

    /** The tutorial video on YouTube, from the moment this tutorial starts ("file.mp4#t=19"). */
    videoUrl(tutorial) {
        const start = /#t=(\d+)/.exec(tutorial.video);
        return `${VIDEO_URL}${start ? `&t=${start[1]}s` : ""}`;
    }

    watch(tutorial) {
        window.open(this.videoUrl(tutorial), "_blank", "noopener");
    }

    startTour(tutorial, autoplay = false) {
        this.guide.start(tutorial.key, { autoplay });
    }
}

registry.category("actions").add("operations_research.tutorials", OrTutorials);
