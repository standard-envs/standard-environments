// Calls `astro check` must refuse: each would type-check while handing the page wrong data.
import type { mountAnalysis } from "../src/lib/public-benchmark/analysis.ts";

declare const view: ReturnType<typeof mountAnalysis>;
// @ts-expect-error A part handed over without its leaderboard rows would empty See more's charts.
view.set(null);
