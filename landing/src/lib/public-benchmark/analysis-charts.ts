// ECharts with only what the Analysis section draws: a pie, bars, their hover cards, and the label layout that drops an
// overlapping share. The section imports this file once it nears the screen, so the page's first paint has no chart code.
import { BarChart, PieChart } from "echarts/charts";
import { GridComponent, TooltipComponent } from "echarts/components";
import { init, use } from "echarts/core";
import { LabelLayout } from "echarts/features";
import { CanvasRenderer } from "echarts/renderers";

// `echarts/core` installs the label layout itself (its `core.js`), so overlap hiding holds even without this entry; it is
// listed to name what the ring's shares rely on, and a test draws the ring through this module.
use([BarChart, PieChart, GridComponent, TooltipComponent, LabelLayout, CanvasRenderer]);

export { init };
