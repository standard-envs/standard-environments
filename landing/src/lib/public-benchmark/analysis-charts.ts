// ECharts with only what the Analysis section draws: a pie, bars on a grid, and their hover cards.
// The section imports this file once it nears the screen, so the page's first paint carries no chart code.
import { BarChart, PieChart } from "echarts/charts";
import { GridComponent, TooltipComponent } from "echarts/components";
import { init, use } from "echarts/core";
import { CanvasRenderer } from "echarts/renderers";

use([BarChart, PieChart, GridComponent, TooltipComponent, CanvasRenderer]);

export { init };
