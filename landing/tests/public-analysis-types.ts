// Calls `astro check` must refuse: each would type-check while handing the page wrong data.
import type { mountAnalysis } from "../src/lib/public-benchmark/analysis.ts";

declare const view: ReturnType<typeof mountAnalysis>;
declare const rows: Parameters<typeof view.set>[1];
// @ts-expect-error A part handed over without its leaderboard rows would empty See more's charts.
view.set(null);
// @ts-expect-error A part with no model groups is not an analysis part, so the tile could not draw it.
view.set({ terms: { domain: {}, capability: {} }, domains: [], unlabelled: 0, pairs: [] }, rows);
