"use client";

import { useQueries, useQueryClient } from "@tanstack/react-query";
import { compare, DEFAULT_PASS_LINE, judgeMeans, parsePassLine, selfPreference, summarize, type Difference } from "@/data/analysis-stats";
import { useJudgeCatalog } from "@/data/hooks";
import { runTracesQuery } from "@/data/run-traces-query";
import { useIdentity } from "@/lib/identity";
import { formatSeconds } from "@/lib/utils";
import { displayModelName } from "@/lib/self-hosted";
import { runColors, runLabel, configurationLabels, submittedAt } from "@/data/observability-labels";
import { useState } from "react";
import Link from "next/link";
import { cacheHitRate, completeValue, configurationKey, quantile, executionTokens, matchedTasks, meanTurns, metricMean, metricSummary, metricTotal, scoredMean, tokenMix, type ExecutionMetrics, type MetricsReport } from "@/data/observability";
import { Bars, COLORS, Method, Panel, PassLineField, Scatter, format, type Group } from "./observability-charts";
import { ObservabilityLabel } from "./observability-label";
import { ResourcePanels } from "./observability-resources";

export interface ObservedRun { loading?: boolean; error?: string; traceLoading?: boolean; color?: string; id: string; label: string; date: string; revision?: string | number; report: MetricsReport }
type LabeledRun = ObservedRun & { displayLabel: string };

/** Numeric quantiles ignore absent telemetry without turning it into zero. */
function percentile(rows: ExecutionMetrics[], key: string, q: number): number | null {
  return quantile(rows.flatMap((e) => e.metrics[key]?.value != null ? [e.metrics[key].value!] : []), q);
}

/** Metrics a run group can be plotted by, with the calculation shown on the panel. */
const RUN_GROUP_METRICS = [
  ["reward", "Mean reward", "Mean of scored rewards in each run group; failed and ungraded attempts are excluded and appear under execution outcomes."],
  ["cost_usd", "Reported cost", "Sum of recorded trial cost in each run group; missing costs are excluded, not zero."],
  ["input_tokens", "Input tokens", "Sum of recorded input tokens in each run group, all attempts included."],
  ["output_tokens", "Output tokens", "Sum of recorded output tokens in each run group, all attempts included."],
  ["cached_tokens", "Cached input tokens", "Sum of recorded cached input tokens in each run group; cached input is a subset of input."],
  ["tool_calls", "Tool calls", "Sum of recorded tool calls in each run group, all attempts included."],
  ["agent_execution_seconds", "Agent time", "Sum of Harbor's agent_execution phase in each run group; excludes environment setup and grading."],
  ["wall_seconds", "Total duration", "Sum of whole-trial durations in each run group, all attempts included."],
] as const;

/** One labelled bar per run group in the given order; a group pools runs, so no date axis applies. */
function RunGroupBars({ runs, metric }: { runs: LabeledRun[]; metric: string }) {
  const seconds = metric === "agent_execution_seconds" || metric === "wall_seconds";
  return <Bars signed={metric === "reward"} maximum={metric === "reward" ? 1 : undefined} rows={runs.map((r) => {
    const e = r.report.executions;
    const total = metricTotal(e, metric);
    const value = metric === "reward" ? scoredMean(e) : metricSummary(e, metric).value;
    const coverage = metric === "reward" ? `${e.filter((x) => x.outcome === "scored" && x.reward != null).length}/${e.length} scored` : `${total.covered}/${total.eligible} complete`;
    return { id: r.id, label: r.displayLabel, value: value ?? 0, color: r.color, detail: value == null ? `${r.displayLabel}: no data` : undefined, display: value == null ? "No data" : `${seconds ? formatSeconds(value) : format(value, metric === "cost_usd")} · ${coverage}` };
  })} />;
}

/** Compare token totals and turn-level usage with explicit, changing sample counts. */
function TokenComparison({ runs }: { runs: LabeledRun[] }) {
  const [metric, setMetric] = useState("input_tokens");
  const [relative, setRelative] = useState(false);
  const series = runs.map((run) => {
    const traces = run.report.executions.flatMap((e) => e.trace_steps ? [e.trace_steps] : []);
    const count = Math.max(0, ...traces.map((steps) => steps.length));
    const points = Array.from({ length: count }, (_, i) => {
      const values = traces.flatMap((steps) => {
        const step = steps[i];
        const value = step?.[metric as "input_tokens" | "output_tokens" | "cached_tokens"];
        return value != null ? [value] : [];
      });
      return { turn: i + 1, n: values.length, value: values.length ? values.reduce((a, b) => a + b, 0) / values.length : null };
    });
    const peak = Math.max(1, ...points.flatMap((p) => p.value == null ? [] : [p.value]));
    return { run, color: run.color, points: points.map((p) => ({ ...p, plotted: p.value == null ? null : relative ? p.value / peak * 100 : p.value })) };
  });
  const maxTurn = Math.max(2, ...series.map((s) => s.points.length));
  const maxY = Math.max(1, ...series.flatMap((s) => s.points.flatMap((p) => p.plotted == null ? [] : [p.plotted])));
  /** Map an agent-turn ordinal to the chart. */
  const x = (turn: number) => 60 + (turn - 1) / (maxTurn - 1) * 730;
  /** Map a measured token value to the chart. */
  const y = (value: number) => 225 - value / maxY * 195;
  return <>
    <Panel title="Token usage across agent turns" detail="Mean tokens per agent turn · one line per run · hover points for sample counts." method="Each line is one run: mean recorded tokens at the same agent-turn ordinal across readable primary traces. The sample count changes as trials finish; hover a point for its count. Missing values break the line. This is per-turn usage, not elapsed time or cumulative usage; multi-call steps remain grouped.">
      <div className="mb-4 flex flex-wrap gap-4 text-xs"><label>Token metric <select aria-label="Token metric" className="ml-2 rounded border border-border-soft bg-panel p-2" value={metric} onChange={(e) => setMetric(e.target.value)}><option value="input_tokens">Input tokens / turn</option><option value="output_tokens">Output tokens / turn</option><option value="cached_tokens">Cached input / turn</option></select></label><label className="flex items-center gap-2"><input type="checkbox" checked={relative} onChange={(e) => setRelative(e.target.checked)} />Relative to each run’s peak (%)<Method text="Divide each run’s per-turn mean by its largest per-turn mean and multiply by 100. Useful for comparing shapes at different token scales; absolute usage differs." /></label></div>
      {series.some((s) => s.points.some((p) => p.value != null)) ? <svg viewBox="0 0 830 270" role="img" aria-label={`${metric} by agent turn for selected runs`} className="w-full text-muted">
        {[0, .25, .5, .75, 1].map((v) => <g key={v}><line x1="60" x2="790" y1={y(v * maxY)} y2={y(v * maxY)} stroke="var(--border-soft)" /><text x="50" y={y(v * maxY) + 4} textAnchor="end" fill="currentColor" fontSize="11">{format(v * maxY)}{relative ? "%" : ""}</text></g>)}
        {[1, Math.ceil(maxTurn / 2), maxTurn].filter((v, i, a) => a.indexOf(v) === i).map((turn) => <text key={turn} x={x(turn)} y="245" textAnchor="middle" fill="currentColor" fontSize="11">{turn}</text>)}
        <text x="425" y="265" textAnchor="middle" fill="currentColor" fontSize="11">Agent turn</text>
        {series.map((s) => <g key={s.run.id}><path fill="none" stroke={s.color} strokeWidth="2" d={s.points.map((p, i) => p.plotted == null ? "" : `${i === 0 || s.points[i - 1].plotted == null ? "M" : "L"}${x(p.turn)},${y(p.plotted)}`).join(" ")} />{s.points.map((p, i) => p.plotted == null ? null : <g key={p.turn}><circle tabIndex={0} aria-label={`${s.run.displayLabel}, turn ${p.turn}: ${p.value} tokens, ${p.n} trials`} cx={x(p.turn)} cy={y(p.plotted)} r="5" className={s.points[i - 1]?.plotted == null && s.points[i + 1]?.plotted == null ? "opacity-100" : "opacity-0 hover:opacity-100 focus:opacity-100"} fill={s.color}><title>{`${s.run.displayLabel}\nTurn ${p.turn}: ${p.value?.toLocaleString()} tokens\n${p.n} measured trials`}</title></circle></g>)}</g>)}
      </svg> : <p className="py-16 text-center text-sm text-muted">{runs.some((r) => r.loading || r.traceLoading) ? "Loading per-turn metrics… Indexed totals are available below." : "No per-turn token measurements recorded for these runs."}</p>}
      <div className="mt-4 grid gap-4 text-xs sm:grid-cols-2">{series.map((s) => <div key={s.run.id} className="flex min-w-0 items-start gap-2"><span className="mt-1 h-2 w-4 shrink-0 rounded" style={{ background: s.color }} /><div className="min-w-0 flex-1"><ObservabilityLabel label={s.run.displayLabel} /><p className="mt-1 text-muted">{s.run.loading || s.run.traceLoading ? "Loading · " : s.run.error ? "Failed · " : ""}{s.run.report.executions.filter((e) => e.trace_steps?.some((p) => p[metric as "input_tokens"] != null)).length}/{s.run.report.executions.length} traces with this metric</p></div></div>)}</div>
    </Panel>
    <Panel title="Token spend versus evaluation outcome" detail="Share of measured total tokens (input + output) spent on scored-zero attempts, and on execution failures, separately. Includes only attempts with complete input and output counts. These signals describe this evaluation; they do not establish that every token was wasted."><div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead><tr><th>Run</th><th>Tokens on scored zero</th><th>Tokens on failed executions</th><th>Token coverage</th></tr></thead><tbody>{runs.map((run) => {
      const measured = run.report.executions.filter((e) => executionTokens(e) != null);
      const total = measured.reduce((sum, e) => sum + e.metrics.input_tokens.value! + e.metrics.output_tokens.value!, 0);
      /** Share of measured tokens for the specified outcome. */
      const share = (kind: "zero" | "failed") => total ? measured.filter((e) => kind === "zero" ? e.outcome === "scored" && e.reward === 0 : e.outcome === "failed").reduce((sum, e) => sum + e.metrics.input_tokens.value! + e.metrics.output_tokens.value!, 0) / total * 100 : null;
      return <tr key={run.id} className="border-t border-border-soft"><td className="py-3">{run.displayLabel}</td><td>{format(share("zero"))}%</td><td>{format(share("failed"))}%</td><td>{measured.length}/{run.report.executions.length} attempts</td></tr>;
    })}</tbody></table></div></Panel>
  </>;
}

/** An estimate as "mean (95% CI low to high)", or the mean alone when there are too few rounds for an interval. */
function withInterval(value: { mean: number | null; low: number | null; high: number | null }): string {
  if (value.mean == null) return "—";
  return value.low == null ? `${format(value.mean)} · needs 2+ rounds` : `${format(value.mean)} (${format(value.low)} to ${format(value.high)})`;
}

/** A Welch difference in words: the delta, its interval, and whether the interval rules out no change. */
function differenceText(label: string, d: Difference): string {
  if (d.delta == null) return `${label}: —`;
  const sign = d.delta > 0 ? "+" : "";
  if (d.low == null) return `${label}: ${sign}${format(d.delta)} · needs 2+ rounds on each side for an interval`;
  return `${label}: ${sign}${format(d.delta)} (95% CI ${format(d.low)} to ${format(d.high)}) · ${d.excludesZero ? "beyond round-to-round noise" : "not distinguishable from noise"}`;
}

const RELIABILITY_METHOD = "Each round (the run's repeat ordinal, else attempt order per task) is one observation: its pass rate and mean reward. Intervals are 95% Student's t over rounds. "
  + "pass@k and pass^k (Chen et al. 2021; Yao et al. 2025) use one k per configuration, its fewest counted runs on any task. "
  + "Judge flip rate: of agent outputs judged two or more times (an original, its regrades and other judges' gradings), the share given more than one verdict. "
  + "Agent failures count as reward 0; system failures (infrastructure, setup, task), ungraded attempts and regrades are counted but left out of rates.";

/** Mean reward and pass rate with 95% intervals, pass@k and pass^k, and failures split by class, per run and configuration. */
function Reliability({ runs, passLine, setPassLine }: { runs: LabeledRun[]; passLine: string; setPassLine: (text: string) => void }) {
  const rows = runs.flatMap((run) => { const s = summarize(run.report.executions, parsePassLine(passLine), configurationLabels(run.report), run.report.gradings);
    return s.configurations.map((c, at) => ({ run, c, judge: s.judge[at] })); });
  return <Panel title="Reliability across rounds" detail="How stable each configuration's score is from round to round, and whether it passes consistently or only sometimes." method={RELIABILITY_METHOD}>
    <PassLineField value={passLine} onChange={setPassLine} className="mb-3 text-xs" />
    <div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead><tr className="text-xs text-muted"><th>Run · configuration</th><th>Rounds</th><th>Mean reward (95% CI)</th><th>Pass rate (95% CI)</th><th>pass@k · pass^k</th><th>Failures: agent · system</th><th>Judge flip rate</th></tr></thead>
      <tbody>{rows.map(({ run, c, judge }) => <tr key={`${run.id}:${c.configuration}`} className="border-t border-border-soft"><td className="py-3">{run.displayLabel}<p className="text-xs text-muted">{c.configuration}</p></td>
        <td>{c.passRate.n}</td><td>{withInterval(c.reward)}</td><td>{withInterval(c.passRate)}</td>
        <td>{c.k ? `${format(c.passAtK)} · ${format(c.passHatK)} (k=${c.k})` : "—"}</td>
        <td>{c.agentFailures} · <span className="text-muted">{c.systemFailures}</span></td>
        <td>{judge.examples ? `${format(judge.flipRate)} · ${judge.examples} outputs` : <span className="text-muted">needs repeat judgings</span>}</td></tr>)}</tbody></table></div>
  </Panel>;
}

const JUDGES_METHOD = "Each row is one judge's grades of a configuration's runs: the launch judge's own and every judge added later with Add a judge. "
  + "Other judges' grades are stored beside the counted score and never change it. "
  + "Self-preference: over runs by agents of the judge's own model family that at least one other judge also scored, the judge's mean reward minus the other judges' mean on the same runs. "
  + "A judge's family is its row's account provider in the judge registry; an agent's is its model's provider segment. "
  + "Gateway routes (OpenRouter, Antigravity) compare by gateway, not by the model vendor behind it.";

/** Mean reward per configuration and judge, and each judge's self-preference, over every judge that graded the runs. */
function Judges({ runs }: { runs: LabeledRun[] }) {
  const { identity } = useIdentity();
  const catalog = useJudgeCatalog(identity.userId);
  /** A grading judge's family: the registry row for its backend, or for its provider-route prefix. */
  const familyOf = (e: ExecutionMetrics): string | null => {
    const backend = (e.configuration?.judge as { backend?: unknown } | undefined)?.backend;
    if (typeof backend !== "string") return null;
    const row = catalog.data?.find((source) => source.id === backend || (source.judgeRoutePrefix && backend.startsWith(`${source.judgeRoutePrefix}/`)));
    return row?.credentialProvider || null;
  };
  const means = runs.flatMap((run) => judgeMeans(run.report.executions, run.report.gradings, configurationLabels(run.report)).map((row) => ({ run, row })));
  const preference = runs.flatMap((run) => selfPreference(run.report.executions, run.report.gradings ?? [], familyOf).map((row) => ({ run, row })));
  return <Panel title="By judge" detail="Mean reward per configuration under each judge that graded the same runs." method={JUDGES_METHOD}>
    <div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead><tr className="text-xs text-muted"><th>Run · configuration</th><th>Judge</th><th>Grades</th><th>Mean reward</th></tr></thead>
      <tbody>{means.map(({ run, row }) => <tr key={`${run.id}:${row.configuration}:${row.judge}`} className="border-t border-border-soft"><td className="py-3">{run.displayLabel}<p className="text-xs text-muted">{row.configuration}</p></td><td>{row.judge}</td><td>{row.gradings}</td><td>{format(row.meanReward)}</td></tr>)}</tbody></table></div>
    <h4 className="mb-2 mt-5 text-xs font-semibold">Self-preference</h4>
    {catalog.isError ? <p className="text-xs text-err">The judge registry could not be read, so judge families are unknown.</p>
      : preference.length ? <div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead><tr className="text-xs text-muted"><th>Run</th><th>Judge</th><th>Family</th><th>Runs</th><th>Own mean</th><th>Other judges</th><th>Difference</th></tr></thead>
        <tbody>{preference.map(({ run, row }) => <tr key={`${run.id}:${row.judge}`} className="border-t border-border-soft"><td className="py-3">{run.displayLabel}</td><td>{row.judge}</td><td>{row.family}</td><td>{row.outputs}</td><td>{format(row.ownMean)}</td><td>{format(row.othersMean)}</td><td className={row.delta != null && row.delta > 0 ? "text-warn" : undefined}>{row.delta != null && row.delta > 0 ? "+" : ""}{format(row.delta)}</td></tr>)}</tbody></table></div>
      : <p className="text-xs text-muted">{catalog.isPending ? "Reading the judge registry…" : "No judge graded runs by agents of its own family that another judge also graded."}</p>}
  </Panel>;
}

/** Pair immutable tasks only within explicitly identified run configurations. */
function PairedComparison({ base, candidate, passLine }: { base: LabeledRun; candidate: LabeledRun; passLine: number }) {
  const [baseKey, setBaseKey] = useState("");
  const [candidateKey, setCandidateKey] = useState("");
  const baseKeys = [...new Set(base.report.executions.map(configurationKey))];
  const candidateKeys = [...new Set(candidate.report.executions.map(configurationKey))];
  const selectedBase = baseKeys.includes(baseKey) ? baseKey : baseKeys.length === 1 ? baseKeys[0] : "";
  const selectedCandidate = candidateKeys.includes(candidateKey) ? candidateKey : candidateKeys.length === 1 ? candidateKeys[0] : "";
  const [baseRows, candidateRows] = [base.report.executions.filter((e) => configurationKey(e) === selectedBase), candidate.report.executions.filter((e) => configurationKey(e) === selectedCandidate)];
  const pairs = selectedBase && selectedCandidate ? matchedTasks(baseRows, candidateRows) : [];
  const welch = selectedBase && selectedCandidate ? compare(baseRows, candidateRows, passLine) : null;
  const max = Math.max(.01, ...pairs.map((p) => Math.abs(p.delta)));
  return <Panel title={`${base.displayLabel} → ${candidate.displayLabel}`} detail={!selectedBase || !selectedCandidate ? "Choose a configuration from each run to calculate paired changes." : `${pairs.length} shared scored tasks · ${pairs.filter((p) => p.delta > 0).length} improved · ${pairs.filter((p) => p.delta < 0).length} regressed · mean paired change ${format(pairs.length ? pairs.reduce((s, p) => s + p.delta, 0) / pairs.length : null)}`}>
    <div className="mb-4 grid gap-3 text-xs md:grid-cols-2">{[
      { label: "Baseline configuration", keys: baseKeys, labels: configurationLabels(base.report), value: selectedBase, select: setBaseKey },
      { label: "Candidate configuration", keys: candidateKeys, labels: configurationLabels(candidate.report), value: selectedCandidate, select: setCandidateKey },
    ].map((choice) => <div key={choice.label}><label>{choice.label}<select aria-label={`${choice.label} for ${candidate.id}`} className="mt-1 block w-full rounded border border-border-soft bg-panel p-2" value={choice.value} onChange={(event) => choice.select(event.target.value)}><option value="">Choose configuration</option>{choice.keys.map((key) => <option key={key} value={key} title={key}>{choice.labels.get(key)}</option>)}</select></label>{choice.value && <details className="mt-2 text-muted"><summary className="cursor-pointer">Measured configuration</summary><pre className="mt-2 overflow-auto whitespace-pre-wrap break-words">{JSON.stringify(JSON.parse(choice.value), null, 2)}</pre></details>}</div>)}</div>
    {welch?.sharedTasks ? <div className="mb-4 space-y-1 text-xs"><p>{differenceText("Mean reward change", welch.reward)}</p><p>{differenceText(`Pass rate change (pass line ${format(passLine)})`, welch.passRate)}</p>
      <Method text={`Welch's t over rounds on the ${welch.sharedTasks} task${welch.sharedTasks === 1 ? "" : "s"} both configurations ran in every round. A change counts only when its 95% interval excludes zero.`} /></div> : null}
    {!selectedBase || !selectedCandidate ? null : !pairs.length ? <p className="text-sm text-muted">No shared scored task versions. Overall run means are not a paired improvement estimate.</p> : <div className="space-y-3">{pairs.map((p) => <div key={p.taskId} className="grid grid-cols-[minmax(120px,1fr)_2fr_80px] items-center gap-4 text-xs"><span className="truncate" title={p.name}>{p.name}{p.draftChanged ? " · draft changed" : ""}</span><div className="relative h-5"><span className="absolute inset-y-0 left-1/2 w-px bg-border" /><span className="absolute top-1 h-3 rounded-sm" style={{ left: `${p.delta < 0 ? 50 - Math.abs(p.delta) / max * 50 : 50}%`, width: `${Math.abs(p.delta) / max * 50}%`, background: p.delta < 0 ? "var(--err)" : COLORS[0] }} title={`${p.before} → ${p.after}`} /></div><span className={`text-right font-mono ${p.delta < 0 ? "text-err" : "text-accent"}`}>{p.delta > 0 ? "+" : ""}{format(p.delta)}</span></div>)}</div>}
  </Panel>;
}

/** Agent time for one trial; a partial step sum carries its step coverage so it never reads as the full time. */
function agentTimeCell(e: ExecutionMetrics): string {
  const m = e.metrics.agent_execution_seconds;
  if (m?.value == null) return "—";
  return m.covered === m.eligible ? formatSeconds(m.value) : `${formatSeconds(m.value)} · ${m.covered}/${m.eligible} steps`;
}

/** The recorded task name, with an explicit unavailable state. */
function taskLabel(rows: readonly ExecutionMetrics[]): string {
  return rows.find((e) => e.task_name)?.task_name ?? "Task name unavailable";
}

/** Executions grouped by immutable task, labelled by task name. */
function byTask(executions: ExecutionMetrics[]): Group[] {
  const tasks = new Map<string, ExecutionMetrics[]>();
  for (const e of executions) { const rows = tasks.get(e.task_id); if (rows) rows.push(e); else tasks.set(e.task_id, [e]); }
  return [...tasks].map(([id, rows]) => ({ id, label: taskLabel(rows), executions: rows })).sort((a, b) => a.label.localeCompare(b.label));
}

/** Executions grouped per run and, where a run mixes them, per recorded configuration. */
function byRunConfiguration(runs: ObservedRun[], labels: ReadonlyMap<string, string>): Group[] {
  return runs.flatMap((run) => {
    const configurations = new Map<string, ExecutionMetrics[]>();
    for (const execution of run.report.executions) {
      const key = configurationKey(execution);
      const rows = configurations.get(key);
      if (rows) rows.push(execution); else configurations.set(key, [execution]);
    }
    return [...configurations].map(([key, executions]) => ({
      id: `${run.id}:${key}`, label: [labels.get(key), submittedAt(run.date)].filter(Boolean).join(" · "),
      executions, color: run.color,
    }));
  });
}

/** Visual run overview and paired comparison, with raw evidence available on demand. */
export function RunObservabilityDashboard({ runs: sourceRuns, baselineId }: { runs: ObservedRun[]; baselineId: string }) {
  const [view, setView] = useState("overview");
  const [activeId, setActiveId] = useState("");
  const [filter, setFilter] = useState("");
  const [runGroupMetric, setRunGroupMetric] = useState("reward");
  const [passLine, setPassLine] = useState(String(DEFAULT_PASS_LINE));
  const { identity } = useIdentity();
  const client = useQueryClient();
  // Selected traces load automatically by request; cancellation stops further reads after the bounded in-flight batch.
  const traceQueries = useQueries({ queries: sourceRuns.map((run) => ({ ...runTracesQuery(identity.userId, run.id, run.revision, run.report, client), enabled: !run.loading && !run.error })) });
  const progress = useQueries({ queries: sourceRuns.map((run) => ({ queryKey: runTracesQuery(identity.userId, run.id, run.revision, run.report).progressKey, queryFn: () => run.report, enabled: false })) });
  const colors = runColors(sourceRuns.map((run) => run.id));
  const observedRuns = sourceRuns.map((run, index) => ({ ...run, color: colors.get(run.id), traceLoading: traceQueries[index].isFetching, report: (traceQueries[index].isFetching ? progress[index].data : traceQueries[index].data) ?? run.report }));
  const sharedLabels = configurationLabels({ executions: observedRuns.flatMap((run) => run.report.executions) });
  const runs = observedRuns.map((run) => ({ ...run, displayLabel: runLabel(run, sharedLabels) }));
  const active = runs.find((r) => r.id === activeId) ?? runs.find((r) => r.id === baselineId) ?? runs[0];
  if (!active) return null;
  const traces = traceQueries[runs.findIndex((r) => r.id === active.id)];
  const own = active.report.executions;
  const scored = own.filter((e) => e.outcome === "scored" && e.reward != null);
  const cost = metricMean(own, "cost_usd"), agentTime = metricMean(own, "agent_execution_seconds"), mix = tokenMix(own);
  /** Sum recorded counts across executions into one tally; no prototype, so a tool named `toString` sums like any other. */
  const tally = (pick: (e: ExecutionMetrics) => Record<string, number> | undefined) => Object.entries(own.reduce<Record<string, number>>((all, e) => { Object.entries(pick(e) ?? {}).forEach(([k, n]) => { all[k] = (all[k] ?? 0) + n; }); return all; }, Object.create(null))).sort((a, b) => b[1] - a[1]);
  const tools = tally((e) => e.inner_tools ?? e.tools), commands = tally((e) => e.commands);
  const outcomes = [...new Set(own.map((e) => e.outcome))].map((label) => ({ label, value: own.filter((e) => e.outcome === label).length, color: label === "scored" ? undefined : label === "failed" ? "var(--err)" : "var(--warn)" }));
  /** Aggregate recorded criterion scores within each task, preserving unknown identities. */
  const criterionTasks = byTask(own).map((task) => {
    const recorded = task.executions.flatMap((e) => e.criteria);
    const unidentified = recorded.filter((c) => !c.dimension || !c.criterion_id).length;
    const groups = new Map<string, typeof recorded>();
    for (const criterion of recorded) {
      if (!criterion.dimension || !criterion.criterion_id || criterion.score == null) continue;
      const key = JSON.stringify([criterion.dimension, criterion.criterion_id]);
      const values = groups.get(key);
      if (values) values.push(criterion);
      else groups.set(key, [criterion]);
    }
    /** Average repeated scores for one task-local dimension and criterion. */
    const rows = [...groups.entries()].map(([id, values]) => {
      const criterion = values[0];
      const name = criterion.name === criterion.criterion_id && criterion.description ? criterion.description : criterion.name;
      return { id, label: `${name} · ${criterion.dimension} / ${criterion.criterion_id}`,
        value: values.reduce((sum, c) => sum + c.score!, 0) / values.length,
        detail: `${task.label}: ${values.length} recorded criterion scores across ${task.executions.length} executions` };
    });
    return { ...task, rows, unidentified };
  }).filter((task) => task.rows.length || task.unidentified);
  const unitDistribution = Array.from({ length: 5 }, (_, i) => ({ label: `${(i * .2).toFixed(1)}–${((i + 1) * .2).toFixed(1)}`, value: scored.filter((e) => e.reward! >= i * .2 && (i === 4 ? e.reward! <= 1 : e.reward! < (i + 1) * .2)).length }));
  const distribution = [
    { label: "Below 0", value: scored.filter((e) => e.reward! < 0).length },
    ...unitDistribution,
    { label: "Above 1", value: scored.filter((e) => e.reward! > 1).length },
  ];
  const base = runs.find((r) => r.id === baselineId) ?? runs[0];
  return <section aria-label="Run observability dashboard" className="space-y-5">
    <div className="flex flex-wrap items-end justify-between gap-4"><div><h2 className="mt-1 text-2xl font-semibold">Performance, cost & behavior</h2><p className="mt-1 text-sm text-muted">Explore each run, then measure what changed.</p></div><label className="min-w-0 w-full text-xs text-muted sm:max-w-xl">Inspect run<select aria-label="Inspect run" className="mt-1 block w-full min-w-0 rounded-lg border border-border-soft bg-panel p-2 text-sm" value={active.id} onChange={(e) => { setActiveId(e.target.value); setFilter(""); }}>{runs.map((r) => <option key={r.id} value={r.id}>{r.displayLabel}</option>)}</select></label></div>
    <div role="tablist" aria-label="Observability views" className="flex gap-1 border-b border-border-soft">{[["overview", "Overview"], ["compare", "Compare runs"], ["trials", "Trial explorer"]].map(([key, title]) => <button key={key} role="tab" aria-selected={view === key} onClick={() => setView(key)} className={`border-b-2 px-4 py-3 text-sm ${view === key ? "border-accent text-accent" : "border-transparent text-muted"}`}>{title}</button>)}</div>
    <p role="status" className="text-xs text-muted">{runs.some((run) => run.loading || run.traceLoading) ? "Loading trace metrics for selected runs…" : `Trace metrics loaded · ${runs.reduce((n, r) => n + r.report.executions.filter((e) => e.trace_status === "available").length, 0)} / ${runs.reduce((n, r) => n + r.report.executions.length, 0)} executions have readable traces. Indexed trial totals are available independently of traces.`}</p>
    {runs.some((r) => r.error || r.report.executions.some((e) => e.trace_error)) && <div role="alert" className="flex items-center justify-between gap-3 text-sm"><div><p>Some metrics could not be loaded. Available measurements remain visible.</p>{[...new Set(runs.flatMap((r) => [r.error, ...r.report.executions.map((e) => e.trace_error)]).filter((message): message is string => Boolean(message)))].map((message) => <p key={message} className="mt-1 text-muted">{message}</p>)}</div><button type="button" className="text-accent underline" onClick={() => { void client.invalidateQueries({ queryKey: ["indexed-observability", identity.userId] }); void client.invalidateQueries({ queryKey: ["analyze-metrics", identity.userId] }); traceQueries.forEach((query) => void query.refetch()); }}>Retry metrics</button></div>}
    {view === "overview" ? <>
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">{[
        ["Mean reward", format(scoredMean(own)), `${scored.length} scored / ${own.length} executions`, "Arithmetic mean of scored rewards; failed and ungraded attempts are excluded."],
        ["Cost per execution", format(cost.value, true), `${cost.covered}/${own.length} measured · total ${format(metricTotal(own, "cost_usd").value, true)} · excludes analyst`, "Mean recorded cost_usd per execution; missing costs are excluded, not zero. Uses the recorded cost source; no price-list estimate, analyst or infrastructure cost is added."],
        ["Tokens per execution", format(mix.total), `in ${format(mix.input)} · cached ${format(mix.cachedInput)} · out ${format(mix.output)} · ${mix.covered}/${own.length} measured`, "Mean input plus output per execution, over executions with both counts. Cached input is part of input and is not added again."],
        ["Agent time per execution", formatSeconds(agentTime.value), `${agentTime.covered}/${own.length} measured · trial median ${formatSeconds(percentile(own, "wall_seconds", .5))}, p95 ${formatSeconds(percentile(own, "wall_seconds", .95))}`, "Mean of Harbor's agent_execution phase per execution (summed over steps for multi-step tasks); excludes environment setup and grading. Trial time below covers the whole trial, using linear interpolation over measured durations."],
      ].map(([label, value, hint, method]) => <div key={label} className="paper rounded-xl border border-border-soft p-5"><p className="text-xs text-muted">{label}<Method text={method} /></p><p className="my-2 font-mono text-3xl tracking-tight tabular-nums">{value}</p><p className="text-xs text-muted">{hint}</p></div>)}</div>
      <div className="grid gap-5 lg:grid-cols-2">
        <Panel title="Reward distribution" detail={`${scored.length} scored executions · raw reward bins include values below 0 and above 1`}><Bars rows={distribution} /></Panel>
        <Panel title="Execution outcomes" detail="Count of executions grouped by recorded outcome. Click to inspect trials." method="Counts recorded trials and failed launch slots. Jobs with no trial are otherwise excluded, including cancelled jobs that never started; their status remains in run history. Indexed and saved analysis metrics use the same execution denominator."><Bars rows={outcomes} onSelect={(label) => { setFilter(label); setView("trials"); }} /></Panel>
        {criterionTasks.length ? <Panel scroll title="Criterion performance" detail="Mean recorded criterion score within each task; criterion IDs are not shared across tasks."><div className="space-y-5">{criterionTasks.map((task) => <div key={task.id}><h4 className="mb-3 text-xs font-semibold">{task.label}</h4><Bars signed rows={task.rows} maximum={1} />{task.unidentified ? <p className="mt-3 text-xs text-muted">{task.unidentified} criterion scores lack dimension or criterion ID and are unavailable for aggregation.</p> : null}</div>)}</div></Panel> : null}
        <Panel scroll title="Tool activity" detail={`${own.filter((e) => e.trace_status === "available").length}/${own.length} traces available · recorded tool calls and the shell programs they ran`} method="Counts tool calls in readable primary traces. Codex code-mode exec calls count as the tools they invoke (for example exec_command). Shell programs are the first command each shell call runs, after cd, environment assignments and sudo."><button className="mb-4 rounded border border-border-soft px-3 py-2 text-xs text-accent disabled:opacity-50" disabled={traces.isFetching} onClick={() => void traces.refetch()}>{traces.isFetching ? "Reading primary traces…" : "Refresh trace metrics"}</button><h4 className="mb-2 text-xs font-semibold">Tools</h4><Bars rows={tools.slice(0, 12).map(([label, value]) => ({ label, value }))} />{commands.length ? <><h4 className="mb-2 mt-5 text-xs font-semibold">Shell programs</h4><Bars rows={commands.slice(0, 12).map(([label, value]) => ({ label, value, color: COLORS[1] }))} /></> : null}<p className="mt-3 text-xs text-muted">{traces.data?.scope}</p></Panel>
      </div>
      <ResourcePanels groups={byTask(own)} unit="task" />
      <div className="grid gap-5 lg:grid-cols-3">
        <Panel title="Cost versus quality" detail="Each point is a scored trial with recorded cost. Click a point for evidence."><Scatter rows={own} x={(e) => completeValue(e, "cost_usd")} label="Reported cost ($)" money /></Panel>
        <Panel title="Tokens versus quality" detail="Each point is a scored trial with recorded input and output tokens."><Scatter rows={own} x={executionTokens} label="Total tokens" /></Panel>
        <Panel title="Agent time versus quality" detail="Agent time excludes environment setup and grading."><Scatter rows={own} x={(e) => completeValue(e, "agent_execution_seconds")} label="Agent time (seconds)" /></Panel>
      </div>
    </> : null}
    {view === "compare" ? <>
      <div className="rounded-lg border border-border-soft p-4 text-sm">Baseline: <strong>{base.displayLabel}</strong> · Select other runs in the run picker above. Paired score changes use shared task IDs or recorded draft lineage. Different models, graders and task sets remain visible; trends alone do not prove improvement.</div>
      <TokenComparison runs={runs} />
      <Panel title="By run group" detail="One bar per selected run group, baseline first. Overall values can differ because task sets differ." method={RUN_GROUP_METRICS.find(([key]) => key === runGroupMetric)![2]}><label className="text-xs">Plot <select className="mb-3 ml-2 rounded border border-border-soft bg-panel p-1" value={runGroupMetric} onChange={(e) => setRunGroupMetric(e.target.value)}>{RUN_GROUP_METRICS.map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></label><RunGroupBars runs={[base, ...runs.filter((r) => r.id !== base.id)]} metric={runGroupMetric} /></Panel>
      <ResourcePanels groups={byRunConfiguration(runs, sharedLabels)} unit="run" />
      <Panel title="Run-to-run summary" detail="Resource means use executions with complete measurements. Reward means use scored attempts only."><div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead><tr className="text-xs text-muted"><th>Run</th><th>Scored / total</th><th>Mean reward</th><th>Cost / execution</th><th>Total cost</th><th>Tokens / execution</th><th>Cache hit</th><th>Agent time / execution</th><th>Turns / execution</th><th>Failures</th></tr></thead><tbody>{runs.map((r) => { const e = r.report.executions, hit = cacheHitRate(e).value, time = metricMean(e, "agent_execution_seconds").value; return <tr key={r.id} className="border-t border-border-soft"><td className="py-3">{r.displayLabel}{r.id === base.id ? " · baseline" : ""}</td><td>{e.filter((x) => x.outcome === "scored").length}/{e.length}</td><td>{format(scoredMean(e))}</td><td>{format(metricMean(e, "cost_usd").value, true)}</td><td>{format(metricTotal(e, "cost_usd").value, true)} <span className="text-xs text-muted">({metricTotal(e, "cost_usd").covered}/{e.length} complete)</span></td><td>{format(tokenMix(e).total)}</td><td>{hit == null ? "—" : `${format(hit * 100)}%`}</td><td>{formatSeconds(time)}</td><td>{format(meanTurns(e).value)}</td><td>{e.filter((x) => x.outcome === "failed").length}</td></tr>; })}</tbody></table></div></Panel>
      <Reliability runs={runs} passLine={passLine} setPassLine={setPassLine} />
      {runs.some((run) => run.report.gradings?.length) ? <Judges runs={runs} /> : null}
      {runs.filter((r) => r.id !== base.id).map((candidate) => <PairedComparison key={`${base.id}:${candidate.id}`} base={base} candidate={candidate} passLine={parsePassLine(passLine)} />)}
    </> : null}
    {view === "trials" ? <Panel title="Trial explorer" detail="Inspect the score, resource use and failure evidence behind every point."><input aria-label="Filter trials" placeholder="Filter task, outcome or failure…" className="mb-4 w-full rounded-lg border border-border-soft bg-background p-2 text-sm" value={filter} onChange={(e) => setFilter(e.target.value)} /><div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead><tr className="border-b border-border-soft text-xs text-muted"><th className="py-3">Task / evidence</th><th>Outcome</th><th>Reward</th><th>Cost</th><th>Input</th><th>Output</th><th>Agent time</th></tr></thead><tbody>{own.filter((e) => `${e.task_name} ${e.outcome} ${e.findings.error_type}`.toLowerCase().includes(filter.toLowerCase())).map((e) => <tr key={e.execution_id} className="border-b border-border-soft"><td className="max-w-md py-3">{e.trial_id ? <Link className="text-accent" href={`/trials/${e.trial_id}`}>{e.task_name ?? "Task name unavailable"}</Link> : e.task_name ?? "Task name unavailable"}<p className="text-xs text-muted">{e.findings.error_type}</p></td><td>{e.outcome}</td><td>{format(e.reward)}</td><td>{format(e.metrics.cost_usd?.value ?? null, true)}</td><td>{format(e.metrics.input_tokens?.value ?? null)}</td><td>{format(e.metrics.output_tokens?.value ?? null)}</td><td>{agentTimeCell(e)}</td></tr>)}</tbody></table></div></Panel> : null}
    <details className="rounded-lg border border-border-soft p-4 text-sm"><summary className="cursor-pointer">Cost sources & Harbor metadata</summary><p className="my-3 text-xs text-muted">Indexed cost is the dashboard total. Primary trace cost is shown separately for reconciliation; it is never added again. Missing trace cost does not mean free execution.</p><div className="overflow-x-auto"><table className="w-full text-left text-xs"><thead><tr><th>Trial</th><th>Indexed cost / source</th><th>Primary trace cost</th><th>Trace metadata</th></tr></thead><tbody>{own.map((e) => <tr key={e.execution_id} className="border-t border-border-soft"><td className="py-2">{e.trial_id ? <Link href={`/trials/${e.trial_id}`} className="text-accent">{e.trial_id.slice(0, 8)}</Link> : "No trial"}</td><td title={String(e.metrics.cost_usd?.value)}>{(e.metrics.cost_usd?.value != null ? `$${e.metrics.cost_usd.value}` : "—")} · {e.metrics.cost_usd?.source ?? "unknown"}</td><td title={String(e.metrics.trace_cost_usd?.value)}>{format(e.metrics.trace_cost_usd?.value ?? null, true)}</td><td>{e.trace_metadata ? `${e.trace_metadata.schema_version} · ${e.trace_metadata.agent}@${e.trace_metadata.version ?? "unknown"} · ${displayModelName(e.trace_metadata.model) ?? "unknown model"}` : "Trace unavailable"}</td></tr>)}</tbody></table></div></details>
    <details className="rounded-lg border border-border-soft p-4 text-sm"><summary className="cursor-pointer">Observability · telemetry coverage</summary><div className="paper mt-4 rounded-xl border p-5"><h3 className="text-sm font-semibold">Telemetry coverage</h3><p className="mb-5 mt-1 text-xs text-muted">Complete measurements for the inspected run. Coverage describes available evidence, not agent performance.</p><Bars rows={(own.length ? ["input_tokens", "output_tokens", "cached_tokens", "cost_usd", "agent_execution_seconds", "wall_seconds", "tool_calls"] : []).map(/** Express complete execution coverage as both a count and a percentage. */ (key) => {
      const covered = metricTotal(own, key).covered;
      const value = covered / own.length * 100;
      return { label: key.replaceAll("_", " "), value, display: `${format(value)}% · ${covered}/${own.length} complete` };
    })} maximum={100} /></div></details>
    <p className="text-xs text-muted">{active.report.scope}. Missing measurements stay unknown. Reported cost may be a harness estimate; it excludes analyst usage and does not establish infrastructure spend.</p>
  </section>;
}
