"use client";

import { cacheHitRate, completeValue, executionTokens, metricMean, metricTotal, meanTurns, tokenMix, type ExecutionMetrics } from "@/data/observability";
import { formatSeconds } from "@/lib/utils";
import { Bars, COLORS, Distribution, Stacked, Tabbed, XY, format, type Group } from "./observability-charts";

const TOKEN_SEGMENTS = [{ label: "Input (not cached)", color: COLORS[0] }, { label: "Cached input", color: COLORS[2] }, { label: "Input (cache split not reported)", color: "var(--border)" }, { label: "Output", color: COLORS[3] }];

/** Coverage suffix shared by every per-group bar. */
function covered(m: { covered: number; eligible: number }): string {
  return `${m.covered}/${m.eligible} measured`;
}

/** How a bar shows its value: dollars, a scaled number with a unit, or `show`'s own text. */
type BarFormat = { money?: boolean; scale?: number; unit?: string; show?: (value: number) => string };

/** Bars of one per-group statistic, omitting groups with no measurement; `show` replaces the
    number-plus-unit label, and the tooltip keeps the exact value beside it. */
function statBars(groups: Group[], stat: (rows: ExecutionMetrics[]) => { value: number | null; covered: number; eligible: number }, { money = false, scale = 1, unit = "", show }: BarFormat = {}) {
  return <Bars money={money} maximum={scale === 100 ? 100 : undefined} rows={groups.flatMap((g) => { const m = stat(g.executions); if (m.value == null) return []; const v = m.value * scale; return [{
    id: g.id, label: g.label, value: v, color: g.color ?? COLORS[0],
    display: `${show ? show(v) : `${format(v, money)}${unit}`} · ${covered(m)}`, detail: `${g.label}: ${show ? `${show(v)} (${v}${unit})` : `${v}${unit}`} · ${covered(m)}`,
  }]; })} />;
}

/**
 * Cost, time and token views in the layout Artificial Analysis uses for coding agents,
 * grouped per task on a run overview and per run · configuration when comparing.
 */
export function ResourcePanels({ groups, unit }: { groups: Group[]; unit: "task" | "run" }) {
  const per = unit === "task" ? "per task" : "per run · configuration";
  const mean = "Mean over executions that recorded the measurement; missing values are excluded, never zero. n/N shows coverage.";
  return <div className="grid min-w-0 grid-cols-1 gap-5 lg:grid-cols-2 2xl:grid-cols-3">
    <Tabbed title={`Cost ${per}`} tabs={[
      { key: "run", label: "Cost to run", detail: `Mean reported cost per execution, ${per}.`, method: `${mean} Uses the recorded cost source (often a harness estimate); excludes analyst and infrastructure cost.`, render: () => statBars(groups, (rows) => metricMean(rows, "cost_usd"), { money: true }) },
      { key: "distribution", label: "Cost distribution", detail: "Box spans p25–p75 with the median marked; whiskers reach min and max. Each dot is one execution.", render: () => <Distribution groups={groups} value={(e) => completeValue(e, "cost_usd")} label="Cost" money /> },
      { key: "total", label: "Total cost", detail: `Summed reported cost, ${per}.`, method: "Sum of recorded execution costs. Coverage counts executions whose cost is complete; one with cost on only some steps adds its known subtotal but is not counted as measured.", render: () => statBars(groups, (rows) => metricTotal(rows, "cost_usd"), { money: true }) },
    ]} />
    <Tabbed title={`Time ${per}`} tabs={[
      { key: "time", label: "Execution time", detail: `Mean agent time per execution (m:ss, h:mm:ss past an hour), ${per}.`, method: `${mean} Agent time is Harbor's agent_execution phase (summed over steps for multi-step tasks); it excludes environment setup and grading.`, render: () => statBars(groups, (rows) => metricMean(rows, "agent_execution_seconds"), { unit: " s", show: formatSeconds }) },
      { key: "turns", label: "Turns", detail: `Mean agent turns per execution, ${per}.`, method: "Agent turns are model steps in the readable primary trace, excluding copied context. Coverage counts executions with a readable trace.", render: () => statBars(groups, meanTurns) },
    ]} />
    <div className="min-w-0 lg:col-span-2 2xl:col-span-1"><Tabbed title={`Tokens ${per}`} tabs={[
      { key: "usage", label: "Token usage", detail: `Mean input (not cached), cached input and output tokens per execution, ${per}.`, method: "Input includes cached tokens, so not-cached input = input − cached. Means use executions that recorded input and output; the cached split appears only when every one of them also recorded cached tokens.", render: () => <Stacked segments={TOKEN_SEGMENTS} rows={groups.map((g) => { const m = tokenMix(g.executions); return {
        id: g.id, label: g.label, values: m.cachedInput == null ? [null, null, m.input, m.output] : [m.uncachedInput, m.cachedInput, null, m.output],
        detail: `${g.label}: ${format(m.total)} tokens per execution · ${covered(m)}${m.cachedInput == null && m.input != null ? " · cached split not reported" : ""}`,
      }; })} /> },
      { key: "distribution", label: "Token distribution", detail: "Total tokens (input + output) per execution: box spans p25–p75, whiskers reach min and max, dots are executions.", render: () => <Distribution groups={groups} value={executionTokens} label="Total tokens" /> },
      { key: "cache", label: "Cache hit rate", detail: `Cached input as a share of all input, ${per}.`, method: "Sum of cached tokens divided by sum of input tokens over executions that recorded both. Depends on the provider's prompt caching.", render: () => statBars(groups, cacheHitRate, { scale: 100, unit: "%" }) },
      { key: "io", label: "Input vs. output", detail: "Each dot is one execution: input tokens across, output tokens up.", method: "Hover a dot for its task; click to open the trial.", render: () => <XY groups={groups} x={(e) => completeValue(e, "input_tokens")} y={(e) => completeValue(e, "output_tokens")} xLabel="Input tokens" yLabel="Output tokens" /> },
    ]} /></div>
  </div>;
}
