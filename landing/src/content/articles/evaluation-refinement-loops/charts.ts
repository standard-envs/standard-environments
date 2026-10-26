// Observable Plot specs for this post's figures (Parts 2 and 3); PlotFigure parses each CSV and passes the rows in.
import type { PlotSpec } from "../../../components/PlotFigure.astro";
import type { Row } from "../../../lib/csv";
import { fixed } from "../../../lib/csv";

const ACCENT = "var(--series-1)";
const SECOND = "var(--series-2)";
const MUTED = "var(--mark-context)";
const INK = "var(--fg)";
const SURFACE = "var(--bg)";

/** A direct label's offset from its point: [dx, dy, text-anchor]. */
type Place = [number, number, "start" | "end" | "middle"];

/** Dollars to the cent, as the article's tables print them. */
const dollars = (v: number) => `$${fixed(v)}`;

/** Tooltip text for one configuration row, read by the hover layer (name first, then values). */
function configTip(r: Row, metric: string): string {
  const band = r.low !== "" ? ` (95% CI ${fixed(Number(r.low))}–${fixed(Number(r.high))})` : "";
  const per = r.per_point !== "" ? ` · ${dollars(Number(r.per_point))} per 0.1 ${metric}` : "";
  return `${r.config} · ${metric} ${fixed(Number(r.reward))}${band} · ${dollars(Number(r.cost))} a trial, ${r.trials} trials${per} · ${r.minutes} min median trial`;
}

/** Color by the job the point does here: the cost-efficient frontier in the accent, everything else as context. */
const tone = (r: Row) => (r.frontier === 1 ? ACCENT : MUTED);

/** Interval whiskers recede more for context points than for the frontier. */
const whiskerOpacity = (r: Row) => (r.frontier === 1 ? 0.5 : 0.22);

/** Direct labels: Plot's dx, dy, textAnchor and fontWeight are per mark, not per row, so each placement and weight gets its own text mark. */
function placedLabels(Plot: Parameters<PlotSpec>[1], rows: Row[], places: Record<string, Place>, x: string, y: string) {
  const groups = new Map<string, Row[]>();
  for (const r of rows) {
    const key = [...places[String(r.config)], r.frontier === 1 ? 600 : 400].join("|");
    groups.set(key, [...(groups.get(key) ?? []), r]);
  }
  return [...groups.entries()].map(([key, group]) => {
    const [dx, dy, anchor, weight] = key.split("|");
    return Plot.text(group, { x, y, text: "config", fill: INK, fontWeight: Number(weight), dx: Number(dx), dy: Number(dy), textAnchor: anchor as Place[2], stroke: SURFACE, strokeWidth: 3, paintOrder: "stroke" });
  });
}

/** A log x axis whose tick labels are drawn as text: Plot's log tick format blanks the 2.5s and 5s even for explicit ticks. */
function logAxisX(Plot: Parameters<PlotSpec>[1], ticks: number[], label: string, grid = false) {
  return [
    ...(grid ? [Plot.gridX({ ticks })] : []),
    Plot.axisX({ ticks, tickFormat: () => "", label }),
    Plot.text(ticks, { x: (d: number) => d, text: (d: number) => `$${d}`, frameAnchor: "bottom", dy: 15, fill: "currentColor" }),
  ];
}

/** Score against cost per trial on a log axis, with each configuration's 95% interval and the frontier line.
 * `yDomain` need not start at 0: a scatter has no bars, so it can zoom to where the points are. */
export function costScatter(metric: string, yDomain: [number, number], places: Record<string, Place>, narrowLabels: string[]): PlotSpec {
  return (rows, Plot, { narrow }) => {
    const paid = rows.filter((r) => Number(r.cost) > 0);
    const frontier = paid.filter((r) => r.frontier === 1).sort((a, b) => Number(a.cost) - Number(b.cost));
    const labelled = paid.filter((r) => String(r.config) in places && (!narrow || narrowLabels.includes(String(r.config))));
    return {
      height: narrow ? 320 : 400,
      marginLeft: 40,
      marginRight: narrow ? 12 : 28,
      marginBottom: 40,
      x: { type: "log", domain: [0.15, 60], label: "Cost per trial, log scale →" },
      y: { domain: yDomain, grid: true, ticks: 5, tickFormat: (d: number) => d.toFixed(1), label: `↑ Mean ${metric}` },
      marks: [
        ...logAxisX(Plot, narrow ? [0.25, 1, 5, 20] : [0.25, 0.5, 1, 2, 5, 10, 20, 40], "Cost per trial, log scale →"),
        Plot.ruleY([yDomain[0]], { stroke: "var(--frame)" }),
        Plot.ruleX(paid.filter((r) => r.low !== ""), { x: "cost", y1: "low", y2: "high", stroke: tone, strokeOpacity: whiskerOpacity, strokeWidth: 2 }),
        Plot.line(frontier, { x: "cost", y: "reward", stroke: ACCENT, strokeWidth: 2, strokeOpacity: 0.6, curve: "step-after" }),
        Plot.dot(paid, { x: "cost", y: "reward", r: 5, fill: tone, stroke: SURFACE, strokeWidth: 2 }),
        ...placedLabels(Plot, labelled, places, "cost", "reward"),
        Plot.dot(paid, { x: "cost", y: "reward", r: 12, fill: INK, fillOpacity: 0, ariaLabel: (r: Row) => configTip(r, metric) }),
      ],
    };
  };
}

/** Score against median minutes per trial: the same configurations, now priced in waiting time. */
export function timeScatter(metric: string, yMax: number, places: Record<string, Place>, narrowLabels: string[]): PlotSpec {
  return (rows, Plot, { narrow }) => {
    const labelled = rows.filter((r) => String(r.config) in places && (!narrow || narrowLabels.includes(String(r.config))));
    return {
      height: narrow ? 320 : 400,
      marginLeft: 40,
      marginRight: narrow ? 12 : 28,
      marginBottom: 40,
      x: { domain: [0, 130], ticks: narrow ? [0, 30, 60, 90, 120] : [0, 15, 30, 45, 60, 75, 90, 105, 120], tickFormat: (d: number) => `${d}m`, label: "Median minutes per trial →" },
      y: { domain: [0, yMax], grid: true, ticks: 5, tickFormat: (d: number) => d.toFixed(1), label: `↑ Mean ${metric}` },
      marks: [
        Plot.ruleY([0], { stroke: "var(--frame)" }),
        Plot.ruleX(rows.filter((r) => r.low !== ""), { x: "minutes", y1: "low", y2: "high", stroke: tone, strokeOpacity: whiskerOpacity, strokeWidth: 2 }),
        Plot.dot(rows, { x: "minutes", y: "reward", r: 5, fill: tone, stroke: SURFACE, strokeWidth: 2 }),
        ...placedLabels(Plot, labelled, places, "minutes", "reward"),
        Plot.dot(rows, { x: "minutes", y: "reward", r: 12, fill: INK, fillOpacity: 0, ariaLabel: (r: Row) => configTip(r, metric) }),
      ],
    };
  };
}

/** Dollars per 0.1 of score, cheapest first, as dots on a log axis (bars on a log axis would misstate the ratio). */
export function perPoint(metric: string): PlotSpec {
  return (rows, Plot, { narrow }) => {
    const priced = rows.filter((r) => r.per_point !== "").sort((a, b) => Number(a.per_point) - Number(b.per_point));
    return {
      height: priced.length * (narrow ? 24 : 26) + 50,
      marginLeft: narrow ? 118 : 150,
      marginRight: 48,
      marginBottom: 34,
      x: { type: "log", domain: [0.04, 40], label: `Dollars per 0.1 ${metric}, log scale →` },
      y: { domain: priced.map((r) => r.config), label: null, tickSize: 0 },
      marks: [
        ...logAxisX(Plot, narrow ? [0.1, 1, 10] : [0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 25], `Dollars per 0.1 ${metric}, log scale →`, true),
        Plot.ruleY(priced, { y: "config", x1: 0.04, x2: "per_point", stroke: "var(--grid)", strokeWidth: 1 }),
        Plot.dot(priced, { y: "config", x: "per_point", r: 5, fill: tone, stroke: SURFACE, strokeWidth: 2 }),
        Plot.text(priced, { y: "config", x: "per_point", text: (r: Row) => `$${fixed(Number(r.per_point))}`, dx: 10, textAnchor: "start", fill: INK }),
        Plot.dot(priced, { y: "config", x: "per_point", r: 12, fill: INK, fillOpacity: 0, ariaLabel: (r: Row) => configTip(r, metric) }),
      ],
    };
  };
}

/** Two values per row joined by a rule: `a` and `b` are column names, colors follow the legend, `label` names each row. */
export function dumbbell(
  a: { col: string; name: string; color: string },
  b: { col: string; name: string; color: string },
  metric: string,
  { label = "case", xLabel = `${metric} on the case →`, xMax = 1, wideMargin = 72 } = {},
): PlotSpec {
  return (rows, Plot, { narrow }) => {
    const both = rows.filter((r) => r[a.col] !== "" && r[b.col] !== "");
    const tip = (r: Row) => `${r[label]} · ${a.name} ${fixed(Number(r[a.col]))} · ${b.name} ${fixed(Number(r[b.col]))}`;
    return {
      height: both.length * (narrow ? 28 : 30) + 50,
      marginLeft: narrow ? Math.min(wideMargin, 118) : wideMargin,
      marginRight: 16,
      marginBottom: 34,
      x: { domain: [0, xMax], ticks: 5, grid: true, tickFormat: (d: number) => d.toFixed(1), label: xLabel },
      y: { domain: both.map((r) => r[label]), label: null, tickSize: 0 },
      marks: [
        Plot.ruleY(both, { y: label, x1: a.col, x2: b.col, stroke: MUTED, strokeWidth: 2 }),
        Plot.dot(both, { y: label, x: b.col, r: 5, fill: b.color, stroke: SURFACE, strokeWidth: 2 }),
        Plot.dot(both, { y: label, x: a.col, r: 5, fill: a.color, stroke: SURFACE, strokeWidth: 2 }),
        Plot.dot(both, { y: label, x: a.col, r: 12, fill: INK, fillOpacity: 0, ariaLabel: tip }),
        Plot.dot(both, { y: label, x: b.col, r: 12, fill: INK, fillOpacity: 0, ariaLabel: tip }),
      ],
    };
  };
}

/** Judge reward against answer-key recall for each run group, with the line where the two agree. */
export function judgeVsKey(places: Record<string, Place>, narrowLabels: string[]): PlotSpec {
  return (rows, Plot, { narrow }) => {
    const labelled = rows.filter((r) => String(r.config) in places && (!narrow || narrowLabels.includes(String(r.config))));
    return {
      height: narrow ? 340 : 420,
      marginLeft: 40,
      marginRight: narrow ? 12 : 28,
      marginBottom: 40,
      x: { domain: [0, 0.7], ticks: 7, grid: true, tickFormat: (d: number) => d.toFixed(1), label: "Answer-key recall, Group 1 →" },
      y: { domain: [0, 0.7], ticks: 7, grid: true, tickFormat: (d: number) => d.toFixed(1), label: "↑ Judge reward, Group 2" },
      marks: [
        Plot.line([[0, 0], [0.7, 0.7]], { stroke: "var(--frame)", strokeWidth: 1 }),
        Plot.text([[0.6, 0.6]], { text: ["judge and key agree"], fill: "var(--muted)", dy: 12, dx: 6, rotate: narrow ? 0 : -38, textAnchor: "start" }),
        Plot.link(rows, { x1: "key", y1: "key", x2: "key", y2: "judge", stroke: ACCENT, strokeOpacity: 0.3, strokeWidth: 2 }),
        Plot.dot(rows, { x: "key", y: "judge", r: 5, fill: ACCENT, stroke: SURFACE, strokeWidth: 2 }),
        ...placedLabels(Plot, labelled, places, "key", "judge"),
        Plot.dot(rows, { x: "key", y: "judge", r: 12, fill: INK, fillOpacity: 0, ariaLabel: (r: Row) => `${r.config} · judge ${fixed(Number(r.judge))} · key ${fixed(Number(r.key))} · judge − key ${fixed(Number(r.judge) - Number(r.key))}` }),
      ],
    };
  };
}

/** pass@k (solid) and pass^k (dashed) against k for the named configurations, one color each. */
export function passCurve(series: { config: string; color: string }[]): PlotSpec {
  return (rows, Plot, { narrow }) => {
    const color = new Map(series.map((s) => [s.config, s.color]));
    const kept = rows.filter((r) => color.has(String(r.config)));
    const marks = series.flatMap((s) => {
      const own = kept.filter((r) => r.config === s.config);
      const tip = (r: Row) => `${r.config} · k = ${r.k} · pass@k ${fixed(Number(r.pass_at))} · pass^k ${fixed(Number(r.pass_hat))}`;
      return [
        Plot.line(own, { x: "k", y: "pass_at", stroke: s.color, strokeWidth: 2 }),
        Plot.line(own, { x: "k", y: "pass_hat", stroke: s.color, strokeWidth: 2, strokeDasharray: "4 3" }),
        Plot.dot(own, { x: "k", y: "pass_at", r: 4, fill: s.color, stroke: SURFACE, strokeWidth: 2 }),
        Plot.dot(own, { x: "k", y: "pass_at", r: 12, fill: INK, fillOpacity: 0, ariaLabel: tip }),
      ];
    });
    return {
      height: narrow ? 240 : 280,
      marginLeft: 44,
      marginRight: 16,
      marginBottom: 38,
      x: { domain: [1, 5], ticks: [1, 2, 3, 4, 5], tickFormat: (d: number) => String(d), label: "Attempts, k →" },
      y: { domain: [0, 0.5], ticks: 5, grid: true, tickFormat: (d: number) => `${Math.round(d * 100)}%`, label: "↑ Share of tasks at full marks" },
      marks,
    };
  };
}

/** Answer-key score with its 95% interval against output tokens per trial (log x); `narrowPlaces` moves crowded labels at phone width. */
export function effortCurve(series: { model: string; color: string }[], narrowPlaces: Record<string, Place> = {}): PlotSpec {
  return (rows, Plot, { narrow }) => {
    /** The label offset for one point: its `narrowPlaces` entry at phone width, else up-right of the point. */
    const place = (r: Row): Place => (narrow && narrowPlaces[String(r.config)]) || [7, -9, "start"];
    const marks = series.flatMap((s) => {
      const own = rows.filter((r) => r.model === s.model);
      /** The hover text for one run group: score, interval and output tokens a trial. */
      const tip = (r: Row) => `${r.config} · ${fixed(Number(r.mean))} (${fixed(Number(r.low))}–${fixed(Number(r.high))}) · ${r.out_tok_k}k output tokens a trial`;
      return [
        Plot.ruleX(own, { x: "out_tok_k", y1: "low", y2: "high", stroke: s.color, strokeOpacity: 0.45, strokeWidth: 2 }),
        Plot.line(own, { x: "out_tok_k", y: "mean", stroke: s.color, strokeWidth: 2 }),
        Plot.dot(own, { x: "out_tok_k", y: "mean", r: 4, fill: s.color, stroke: SURFACE, strokeWidth: 2 }),
        ...[...new Set(own.map((r) => place(r).join("|")))].map((key) => {
          const group = own.filter((r) => place(r).join("|") === key);
          const [dx, dy, anchor] = place(group[0]);
          return Plot.text(group, { x: "out_tok_k", y: "mean", text: "effort", dx, dy, textAnchor: anchor, fill: INK, fontSize: narrow ? 10 : 11 });
        }),
        Plot.dot(own, { x: "out_tok_k", y: "mean", r: 12, fill: INK, fillOpacity: 0, ariaLabel: tip }),
      ];
    });
    return {
      height: narrow ? 260 : 300,
      marginLeft: 44,
      marginRight: 40,
      marginBottom: 38,
      x: { type: "log", domain: [40, 400], ticks: [50, 100, 200, 400], tickFormat: (d: number) => `${d}k`, label: "Output tokens a trial, log scale →" },
      y: { domain: [0.2, 0.7], ticks: 5, grid: true, tickFormat: (d: number) => fixed(d, 1), label: "↑ Answer key, mean of five rounds" },
      marks,
    };
  };
}

export const colors = { ACCENT, SECOND, MUTED };
