"use client";

import { useQueries } from "@tanstack/react-query";
import { loadRunTraces } from "@/data/run-observability";
import { JUDGE_RATES } from "@/data/judge-metrics";
import { useIdentity } from "@/lib/identity";
import { useState, type ReactNode } from "react";
import Link from "next/link";
import { configurationKey, matchedTasks, metricSummary, metricTotal, scoredMean, totalTokens, type ExecutionMetrics, type MetricsReport } from "@/data/observability";

export interface ObservedRun { id: string; label: string; date: string; revision?: string | number; report: MetricsReport }
const COLORS = ["var(--accent)", "var(--warn)", "#b69cef", "#62c5a0", "#ed8cac"];

/** Compact labels retain the exact measurement in chart tooltips and tables. */
function format(n: number | null, money = false): string {
  if (n == null) return "—";
  return money ? `$${n !== 0 && Math.abs(n) < .01 ? n.toPrecision(3) : n.toFixed(Math.abs(n) < 1 && n !== 0 ? 4 : 2)}` : Intl.NumberFormat(undefined, { notation: Math.abs(n) >= 10000 ? "compact" : "standard", maximumFractionDigits: 2 }).format(n);
}

/** Numeric quantiles ignore absent telemetry without turning it into zero. */
function percentile(rows: ExecutionMetrics[], key: string, q: number): number | null {
  const values = rows.flatMap((e) => e.metrics[key]?.value != null ? [e.metrics[key].value!] : []).sort((a, b) => a - b);
  if (!values.length) return null;
  const index = (values.length - 1) * q, lower = Math.floor(index);
  return values[lower] + (values[Math.ceil(index)] - values[lower]) * (index - lower);
}

/** Explain a calculation on pointer hover and keyboard focus. */
function Method({ text }: { text: string }) {
  return <span className="group relative ml-2 inline-flex"><button type="button" aria-label={`Calculation: ${text}`} className="rounded-full border border-border-soft px-1.5 text-xs font-normal text-muted">i</button><span role="tooltip" className="pointer-events-none absolute left-0 top-6 z-30 hidden w-72 rounded-lg border border-border-soft bg-panel p-3 text-left text-xs font-normal leading-relaxed shadow-xl group-hover:block group-focus-within:block">{text}</span></span>;
}

/** One dashboard panel with consistent chart headings and denominators. */
function Panel({ title, detail, method, children }: { title: string; detail: string; method?: string; children: ReactNode }) {
  return <section className="min-w-0 rounded-xl border border-border-soft bg-panel p-5"><h3 className="text-sm font-semibold">{title}<Method text={method ?? detail} /></h3><p className="mb-5 mt-1 text-xs text-muted">{detail}</p>{children}</section>;
}

/** Selectable horizontal bars retain labels, numbers and keyboard access. */
function Bars({ rows, maximum, onSelect, money = false, signed = false }: { money?: boolean; signed?: boolean; rows: { label: string; value: number; color?: string; detail?: string }[]; maximum?: number; onSelect?: (label: string) => void }) {
  const max = signed ? Math.max(maximum ?? 0, ...rows.map((r) => r.value)) : maximum ?? Math.max(.000001, ...rows.map((r) => r.value));
  const min = signed ? Math.min(0, ...rows.map((r) => r.value)) : 0;
  const span = max - min || 1;
  const zero = -min / span * 100;
  if (!rows.length) return <p className="flex min-h-40 items-center justify-center text-sm text-muted">No recorded observations for this chart.</p>;
  return <div className="space-y-3">{rows.map((r) => <button key={r.label} type="button" aria-label={`${r.label} ${format(r.value, money)}`} disabled={!onSelect} onClick={() => onSelect?.(r.label)} className="block w-full text-left disabled:cursor-default" title={r.detail ?? `${r.label}: ${r.value}`}>
    <span className="mb-1 flex justify-between gap-3 text-xs"><span className="truncate">{r.label}</span><span className="font-mono tabular-nums">{format(r.value, money)}</span></span>
    <span className="relative block h-2.5 overflow-hidden rounded-sm bg-background">{signed ? <span aria-hidden="true" className="absolute inset-y-0 w-px bg-border" style={{ left: `${zero}%` }} /> : null}<span className="block h-full rounded-sm transition-all" style={{ ...(signed ? { position: "absolute", left: `${Math.min(zero, (r.value - min) / span * 100)}%`, width: `${Math.abs(r.value) / span * 100}%` } : { width: `${max ? Math.max(0, r.value / max * 100) : 0}%` }), background: r.color ?? COLORS[0] }} /></span>
  </button>)}</div>;
}

/** Plot each scored trial against a measured resource, with direct evidence links. */
function Scatter({ rows, metric, label }: { rows: ExecutionMetrics[]; metric: string; label: string }) {
  const points = rows.filter((e) => e.outcome === "scored" && e.reward != null && e.metrics[metric]?.value != null);
  if (!points.length) return <p className="flex min-h-52 items-center justify-center text-sm text-muted">Score and {label.toLowerCase()} must both be recorded.</p>;
  const maxX = Math.max(1e-6, ...points.map((e) => e.metrics[metric].value!));
  const minY = Math.min(0, ...points.map((e) => e.reward!));
  const maxY = Math.max(0, ...points.map((e) => e.reward!));
  const spanY = maxY - minY || 1;
  return <svg viewBox="0 0 560 240" role="img" aria-label={`Score versus ${label}`} className="w-full text-muted">
    {[0, .25, .5, .75, 1].map((v) => <g key={v}><line x1="42" x2="538" y1={200 - v * 175} y2={200 - v * 175} stroke="var(--border-soft)" /><text x="32" y={204 - v * 175} textAnchor="end" fill="currentColor" fontSize="10">{format(minY + v * spanY)}</text></g>)}
    {[0, .25, .5, .75, 1].map((v) => <text key={v} x={42 + v * 496} y="219" textAnchor="middle" fill="currentColor" fontSize="10">{format(v * maxX, metric === "cost_usd")}</text>)}
    <text x="290" y="239" textAnchor="middle" fill="currentColor" fontSize="11">{label}</text>
    {points.map((e) => <a key={e.execution_id} href={e.trial_id ? `/trials/${e.trial_id}` : undefined} aria-label={`${e.task_name ?? e.task_id}: score ${e.reward}, ${label} ${e.metrics[metric].value}`}><circle cx={42 + e.metrics[metric].value! / maxX * 496} cy={200 - (e.reward! - minY) / spanY * 175} r="5.5" fill={COLORS[0]} fillOpacity=".7" stroke="var(--panel)"><title>{`${e.task_name ?? e.task_id}\nScore: ${e.reward}\n${label}: ${e.metrics[metric].value}`}</title></circle></a>)}
  </svg>;
}

/** Compare chronologically ordered runs without implying their task sets are identical. */
function Trend({ runs, metric }: { runs: ObservedRun[]; metric: string }) {
  const ordered = [...runs].sort((a, b) => a.date.localeCompare(b.date));
  const values = ordered.map((r) => metric === "reward" ? scoredMean(r.report.executions) : metricSummary(r.report.executions, metric).value);
  const measured = values.filter((n): n is number => n != null);
  const min = metric === "reward" ? Math.min(0, ...measured) : 0;
  const max = Math.max(metric === "reward" ? 0 : metric in JUDGE_RATES ? 1 : .001, ...measured);
  const span = max - min || 1;
  /** Position selected runs in submission order. */
  const x = (i: number) => 50 + i * 465 / Math.max(1, ordered.length - 1);
  /** Map measured values onto the full signed reward range. */
  const y = (value: number) => 185 - (value - min) / span * 150;
  return <svg viewBox="0 0 560 240" role="img" aria-label={`${metric} across selected runs`} className="w-full text-muted">
    {[0, .5, 1].map((v) => <g key={v}><line x1="45" x2="530" y1={185 - v * 150} y2={185 - v * 150} stroke="var(--border-soft)" /><text x="35" y={189 - v * 150} textAnchor="end" fill="currentColor" fontSize="10">{format((min + v * span) * (metric in JUDGE_RATES ? 100 : 1), metric === "cost_usd")}{metric in JUDGE_RATES ? "%" : ""}</text></g>)}
    {values.map((v, i) => v != null ? <g key={ordered[i].id}>{i > 0 && values[i - 1] != null ? <line x1={x(i - 1)} y1={y(values[i - 1]!)} x2={x(i)} y2={y(v)} stroke={COLORS[0]} strokeWidth="2" /> : null}<circle cx={x(i)} cy={y(v)} r="5" fill={COLORS[i % COLORS.length]}><title>{`${ordered[i].label}: ${v} · ${metric === "reward" ? `${ordered[i].report.executions.filter((e) => e.outcome === "scored" && e.reward != null).length}/${ordered[i].report.executions.length} scored` : `${metricTotal(ordered[i].report.executions, metric).covered}/${metricTotal(ordered[i].report.executions, metric).eligible} complete`}`}</title></circle><text x={x(i)} y="210" textAnchor="middle" fill="currentColor" fontSize="11">{ordered[i].id.slice(0, 8)}</text><text x={x(i)} y="226" textAnchor="middle" fill="currentColor" fontSize="10">{new Date(ordered[i].date).toLocaleDateString()}</text></g> : <text key={ordered[i].id} x={x(i)} y="210" textAnchor="middle" fill="currentColor" fontSize="10">No data</text>)}
  </svg>;
}

/** Compare token totals and turn-level usage with explicit, changing sample counts. */
function TokenComparison({ runs }: { runs: ObservedRun[] }) {
  const [metric, setMetric] = useState("input_tokens");
  const [relative, setRelative] = useState(false);
  const series = runs.map((run, index) => {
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
    return { run, color: COLORS[index % COLORS.length], points: points.map((p) => ({ ...p, plotted: p.value == null ? null : relative ? p.value / peak * 100 : p.value })) };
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
        {series.map((s) => <g key={s.run.id}>{s.points.map((p, i) => p.plotted == null ? null : <g key={p.turn}>{i > 0 && s.points[i - 1].plotted != null ? <line x1={x(p.turn - 1)} x2={x(p.turn)} y1={y(s.points[i - 1].plotted!)} y2={y(p.plotted)} stroke={s.color} strokeWidth="2" /> : null}<circle tabIndex={0} aria-label={`${s.run.id.slice(0, 8)}, turn ${p.turn}: ${p.value} tokens, ${p.n} trials`} cx={x(p.turn)} cy={y(p.plotted)} r="3.5" fill={s.color}><title>{`${s.run.label}\nTurn ${p.turn}: ${p.value?.toLocaleString()} tokens\n${p.n} measured trials`}</title></circle></g>)}</g>)}
      </svg> : <p className="py-16 text-center text-sm text-muted">No per-turn token measurements available yet. Run totals below come from indexed trial records.</p>}
      <div className="mt-3 flex flex-wrap gap-4 text-xs">{series.map((s) => <span key={s.run.id} className="flex items-center gap-2"><span className="h-2 w-5 rounded" style={{ background: s.color }} />{s.run.id.slice(0, 8)} · {s.run.label.split(" · ")[0]} · {s.run.report.executions.filter((e) => e.trace_steps?.some((p) => p[metric as "input_tokens"] != null)).length}/{s.run.report.executions.length} traces with this metric</span>)}</div>
    </Panel>
    <div className="grid gap-5 lg:grid-cols-3">{[["input_tokens", "Input token history"], ["output_tokens", "Output token history"], ["cached_tokens", "Cached input history"]].map(([key, title]) => <Panel key={key} title={title} detail="Total recorded tokens · ordered by run date" method="Sum of recorded trial tokens per run, ordered by submission date; all attempts included. Cached input is a subset of input. Missing totals break the line."><Trend runs={runs} metric={key} /></Panel>)}</div>
    <Panel title="Token spend versus evaluation outcome" detail="Share of measured total tokens (input + output) spent on scored-zero attempts, and on execution failures, separately. Includes only attempts with both token counts. These signals describe this evaluation; they do not establish that every token was wasted."><div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead><tr><th>Run</th><th>Tokens on scored zero</th><th>Tokens on failed executions</th><th>Token coverage</th></tr></thead><tbody>{runs.map((run) => {
      const measured = run.report.executions.filter((e) => e.metrics.input_tokens?.value != null && e.metrics.output_tokens?.value != null);
      const total = measured.reduce((sum, e) => sum + e.metrics.input_tokens.value! + e.metrics.output_tokens.value!, 0);
      /** Share of measured tokens for the specified outcome. */
      const share = (kind: "zero" | "failed") => total ? measured.filter((e) => kind === "zero" ? e.outcome === "scored" && e.reward === 0 : e.outcome === "failed").reduce((sum, e) => sum + e.metrics.input_tokens.value! + e.metrics.output_tokens.value!, 0) / total * 100 : null;
      return <tr key={run.id} className="border-t border-border-soft"><td className="py-3">{run.id.slice(0, 8)}</td><td>{format(share("zero"))}%</td><td>{format(share("failed"))}%</td><td>{measured.length}/{run.report.executions.length} attempts</td></tr>;
    })}</tbody></table></div></Panel>
  </>;
}

/** Compare judge-derived quality only where the retained rubric supplies its denominators. */
function JudgeQuality({ runs, trend = false }: { runs: ObservedRun[]; trend?: boolean }) {
  const available = runs.some((r) => Object.keys(JUDGE_RATES).some((key) => metricSummary(r.report.executions, key).value != null));
  return <Panel title="Judge quality · answer-key metrics" detail="Per-trial rates, averaged across measured trials. Rubric and structured LLM judgments use the same formulas; an overall judge score alone cannot supply precision or recall.">
    {!available ? <p className="text-sm text-muted">No complete recall/findings evidence is recorded for these runs yet. Judge errors and missing matches stay unavailable.</p> : <div className="grid gap-5 md:grid-cols-2">{Object.entries(JUDGE_RATES).map(([key, spec]) => <div key={key}><h4 className="text-sm">{spec.label}<Method text={`${spec.method} Run summaries are macro averages of per-trial rates, not pooled counts or F1 recomputed from averages.`} /></h4>{trend ? <Trend runs={runs} metric={key} /> : <Bars maximum={100} rows={runs.flatMap((run) => { const m = metricSummary(run.report.executions, key); return m.value == null ? [] : [{ label: `${run.id.slice(0, 8)} · ${m.covered}/${m.eligible} complete`, value: m.value * 100, detail: `${spec.label}: ${m.value * 100}% · ${m.covered}/${m.eligible} measured trials` }]; })} />}</div>)}</div>}
  </Panel>;
}

/** Name configurations while retaining their full measured fields in the selector disclosure. */
function pairedConfigurationLabel(key: string): string {
  const configuration = JSON.parse(key) as Record<string, unknown>;
  return `${configuration.model ?? "Unresolved model"} · ${configuration.harness ?? "Unknown harness"}@${configuration.reported_agent_version ?? configuration.agent_version ?? "unknown version"} · ${configuration.reasoning_effort ?? "unknown effort"}`;
}

/** Pair immutable tasks only within explicitly identified run configurations. */
function PairedComparison({ base, candidate }: { base: ObservedRun; candidate: ObservedRun }) {
  const [baseKey, setBaseKey] = useState("");
  const [candidateKey, setCandidateKey] = useState("");
  const baseKeys = [...new Set(base.report.executions.map(configurationKey))];
  const candidateKeys = [...new Set(candidate.report.executions.map(configurationKey))];
  const selectedBase = baseKeys.includes(baseKey) ? baseKey : baseKeys.length === 1 ? baseKeys[0] : "";
  const selectedCandidate = candidateKeys.includes(candidateKey) ? candidateKey : candidateKeys.length === 1 ? candidateKeys[0] : "";
  const pairs = selectedBase && selectedCandidate ? matchedTasks(base.report.executions.filter((e) => configurationKey(e) === selectedBase), candidate.report.executions.filter((e) => configurationKey(e) === selectedCandidate)) : [];
  const max = Math.max(.01, ...pairs.map((p) => Math.abs(p.delta)));
  return <Panel title={`${base.id.slice(0, 8)} → ${candidate.id.slice(0, 8)}`} detail={!selectedBase || !selectedCandidate ? "Choose a configuration from each run to calculate paired changes." : `${pairs.length} shared scored tasks · ${pairs.filter((p) => p.delta > 0).length} improved · ${pairs.filter((p) => p.delta < 0).length} regressed · mean paired change ${format(pairs.length ? pairs.reduce((s, p) => s + p.delta, 0) / pairs.length : null)}`}>
    <div className="mb-4 grid gap-3 text-xs md:grid-cols-2">{[
      { label: "Baseline configuration", keys: baseKeys, value: selectedBase, select: setBaseKey },
      { label: "Candidate configuration", keys: candidateKeys, value: selectedCandidate, select: setCandidateKey },
    ].map((choice) => <div key={choice.label}><label>{choice.label}<select aria-label={`${choice.label} for ${candidate.id}`} className="mt-1 block w-full rounded border border-border-soft bg-panel p-2" value={choice.value} onChange={(event) => choice.select(event.target.value)}><option value="">Choose configuration</option>{choice.keys.map((key) => <option key={key} value={key} title={key}>{pairedConfigurationLabel(key)}</option>)}</select></label>{choice.value && <details className="mt-2 text-muted"><summary className="cursor-pointer">Measured configuration</summary><pre className="mt-2 overflow-auto whitespace-pre-wrap break-words">{JSON.stringify(JSON.parse(choice.value), null, 2)}</pre></details>}</div>)}</div>
    {!selectedBase || !selectedCandidate ? null : !pairs.length ? <p className="text-sm text-muted">No shared scored task versions. Overall run means are not a paired improvement estimate.</p> : <div className="space-y-3">{pairs.map((p) => <div key={p.taskId} className="grid grid-cols-[minmax(120px,1fr)_2fr_80px] items-center gap-4 text-xs"><span className="truncate" title={p.name}>{p.name}{p.draftChanged ? " · draft changed" : ""}</span><div className="relative h-5"><span className="absolute inset-y-0 left-1/2 w-px bg-border" /><span className="absolute top-1 h-3 rounded-sm" style={{ left: `${p.delta < 0 ? 50 - Math.abs(p.delta) / max * 50 : 50}%`, width: `${Math.abs(p.delta) / max * 50}%`, background: p.delta < 0 ? "var(--err)" : COLORS[0] }} title={`${p.before} → ${p.after}`} /></div><span className={`text-right font-mono ${p.delta < 0 ? "text-err" : "text-accent"}`}>{p.delta > 0 ? "+" : ""}{format(p.delta)}</span></div>)}</div>}
  </Panel>;
}

/** Visual run overview and paired comparison, with raw evidence available on demand. */
export function RunObservabilityDashboard({ runs: sourceRuns, baselineId }: { runs: ObservedRun[]; baselineId: string }) {
  const [view, setView] = useState("overview");
  const [activeId, setActiveId] = useState("");
  const [filter, setFilter] = useState("");
  const [trendMetric, setTrendMetric] = useState("reward");
  const { identity } = useIdentity();
  // Selected traces load automatically by request; cancellation stops further reads after the bounded in-flight batch.
  const traceQueries = useQueries({ queries: sourceRuns.map((run) => ({
    queryKey: ["observability-traces", identity.userId, run.id, run.revision ?? run.report],
    queryFn: ({ signal }: { signal: AbortSignal }) => loadRunTraces(run.report, signal), staleTime: 300_000,
  })) });
  const runs = sourceRuns.map((run, index) => ({ ...run, report: traceQueries[index].data ?? run.report }));
  const active = runs.find((r) => r.id === activeId) ?? runs.find((r) => r.id === baselineId) ?? runs[0];
  if (!active) return null;
  const traces = traceQueries[runs.findIndex((r) => r.id === active.id)];
  const own = active.report.executions;
  const scored = own.filter((e) => e.outcome === "scored" && e.reward != null);
  const cost = metricTotal(own, "cost_usd"), input = metricTotal(own, "input_tokens"), output = metricTotal(own, "output_tokens"), cached = metricTotal(own, "cached_tokens");
  const tools = Object.entries(own.reduce<Record<string, number>>((all, e) => { Object.entries(e.tools).forEach(([k, n]) => { all[k] = (all[k] ?? 0) + n; }); return all; }, {})).sort((a, b) => b[1] - a[1]);
  const outcomes = [...new Set(own.map((e) => e.outcome))].map((label) => ({ label, value: own.filter((e) => e.outcome === label).length, color: label === "scored" ? COLORS[0] : label === "failed" ? "var(--err)" : COLORS[1] }));
  const errors = [...new Set(own.flatMap((e) => e.findings.error_type ? [e.findings.error_type] : []))].map((label) => ({ label, value: own.filter((e) => e.findings.error_type === label).length, color: "var(--err)" }));
  const recordedCriteria = own.flatMap((e) => e.criteria);
  const unidentifiedCriteria = recordedCriteria.filter((c) => !c.dimension || !c.criterion_id).length;
  const identifiedCriteria = recordedCriteria.filter((c) => c.dimension && c.criterion_id && c.score != null);
  const criterionGroups = new Map<string, typeof identifiedCriteria>();
  for (const criterion of identifiedCriteria) {
    const key = JSON.stringify([criterion.dimension, criterion.criterion_id]);
    const values = criterionGroups.get(key);
    if (values) values.push(criterion);
    else criterionGroups.set(key, [criterion]);
  }
  const criteria = [...criterionGroups.values()].map((values) => {
    const criterion = values[0];
    return { label: `${criterion.name} · ${criterion.dimension} / ${criterion.criterion_id}`,
      value: values.reduce((sum, c) => sum + c.score!, 0) / values.length, detail: `${values.length} recorded criterion scores` };
  });
  const unitDistribution = Array.from({ length: 5 }, (_, i) => ({ label: `${(i * .2).toFixed(1)}–${((i + 1) * .2).toFixed(1)}`, value: scored.filter((e) => e.reward! >= i * .2 && (i === 4 ? e.reward! <= 1 : e.reward! < (i + 1) * .2)).length }));
  const distribution = [
    { label: "Below 0", value: scored.filter((e) => e.reward! < 0).length },
    ...unitDistribution,
    { label: "Above 1", value: scored.filter((e) => e.reward! > 1).length },
  ];
  const base = runs.find((r) => r.id === baselineId) ?? runs[0];
  return <section aria-label="Run observability dashboard" className="space-y-5">
    <div className="flex flex-wrap items-end justify-between gap-4"><div><p className="text-xs uppercase tracking-widest text-accent">Run observability</p><h2 className="mt-1 text-2xl font-semibold">Performance, cost & behavior</h2><p className="mt-1 text-sm text-muted">Explore each run, then measure what changed.</p></div><label className="text-xs text-muted">Inspect run<select aria-label="Inspect run" className="mt-1 block max-w-xl rounded-lg border border-border-soft bg-panel p-2 text-sm" value={active.id} onChange={(e) => { setActiveId(e.target.value); setFilter(""); }}>{runs.map((r) => <option key={r.id} value={r.id}>{r.id.slice(0, 8)} · {r.label.split(" · ")[0]} · {new Date(r.date).toLocaleString()}</option>)}</select></label></div>
    <div role="tablist" aria-label="Observability views" className="flex gap-1 border-b border-border-soft">{[["overview", "Overview"], ["compare", "Compare runs"], ["trials", "Trial explorer"]].map(([key, title]) => <button key={key} role="tab" aria-selected={view === key} onClick={() => setView(key)} className={`border-b-2 px-4 py-3 text-sm ${view === key ? "border-accent text-accent" : "border-transparent text-muted"}`}>{title}</button>)}</div>
    <p role="status" className="text-xs text-muted">{traceQueries.some((q) => q.isFetching) ? "Loading traces automatically for selected runs…" : `Trace loading complete · ${runs.reduce((n, r) => n + r.report.executions.filter((e) => e.trace_status === "available").length, 0)} / ${runs.reduce((n, r) => n + r.report.executions.length, 0)} executions have readable traces. Indexed trial totals are available independently of traces.`}</p>
    {view === "overview" ? <>
      <JudgeQuality runs={[active]} />
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">{[
        ["Mean reward", format(scoredMean(own)), `${scored.length} scored / ${own.length} executions`],
        ["Reported cost", format(cost.value, true), `${cost.covered}/${own.length} complete · excludes analyst`],
        ["Total tokens", format(totalTokens(own).value), `${totalTokens(own).covered}/${own.length} complete · input + output`],
        ["Median trial duration", format(percentile(own, "wall_seconds", .5)), `seconds · p95 ${format(percentile(own, "wall_seconds", .95))}`],
      ].map(([label, value, hint]) => <div key={label} className="rounded-xl border border-border-soft bg-panel p-5"><p className="text-xs text-muted">{label}<Method text={label === "Mean reward" ? "Arithmetic mean of scored rewards; failed and ungraded attempts are excluded." : label === "Reported cost" ? "Sum of recorded trial cost_usd across all attempts. Missing costs are excluded, not zero. Uses the recorded cost source; no current price-list estimate, analyst or infrastructure cost is added." : label === "Total tokens" ? "Sum input plus output on attempts with both counts recorded; incomplete attempts are excluded. Cached input is already included in input and is not added again. Coverage is shown below." : "Median (p50) and p95 of finished_at minus started_at in seconds, using linear interpolation over measured durations; includes setup and grading."} /></p><p className="my-2 font-mono text-3xl tracking-tight tabular-nums">{value}</p><p className="text-xs text-muted">{hint}</p></div>)}</div>
      <div className="grid gap-5 lg:grid-cols-2">
        <Panel title="Reward distribution" detail={`${scored.length} scored executions · raw reward bins include values below 0 and above 1`}><Bars rows={distribution} /></Panel>
        <Panel title="Execution outcomes" detail="Count of executions grouped by recorded outcome. Click to inspect trials." method="Counts recorded trials and failed launch slots. Jobs with no trial are otherwise excluded, including cancelled jobs that never started; their status remains in run history. Indexed and saved analysis metrics use the same execution denominator."><Bars rows={outcomes} onSelect={(label) => { setFilter(label); setView("trials"); }} /></Panel>
        <Panel title="Task performance" detail="Mean scored reward per immutable task · click to inspect trials."><Bars signed rows={[...new Set(own.map((e) => e.task_id))].flatMap((id) => { const rows = own.filter((e) => e.task_id === id); const score = scoredMean(rows); return score == null ? [] : [{ label: rows[0].task_name ?? id, value: score }]; }).sort((a, b) => a.value - b.value)} maximum={Math.max(1, ...scored.map((e) => e.reward!))} onSelect={(name) => { setFilter(name); setView("trials"); }} /></Panel>
        <Panel title="Token composition" detail={`Input includes cached tokens · input ${input.covered}/${own.length}, cache ${cached.covered}/${own.length}, output ${output.covered}/${own.length} complete`}><Bars rows={[{ label: "Input", value: input.value, color: COLORS[0] }, { label: "Cached input (subset)", value: cached.value, color: COLORS[2] }, { label: "Output", value: output.value, color: COLORS[1] }].flatMap((r) => r.value == null ? [] : [{ ...r, value: r.value }])} /></Panel>
        <Panel title="Cost versus quality" detail="Each point is a scored trial with recorded cost. Click a point for evidence."><Scatter rows={own} metric="cost_usd" label="Reported cost ($)" /></Panel>
        <Panel title="Duration versus quality" detail="Wall duration covers the recorded trial, including setup and grading."><Scatter rows={own} metric="wall_seconds" label="Trial duration (seconds)" /></Panel>
        <Panel title="Criterion performance" detail="Mean by recorded dimension and criterion ID · absent grading details are not zero."><Bars rows={criteria} maximum={Math.max(1, ...criteria.map((r) => r.value))} />{unidentifiedCriteria ? <p className="mt-3 text-xs text-muted">{unidentifiedCriteria} criterion scores lack dimension or criterion ID and are unavailable for aggregation.</p> : null}</Panel>
        <Panel title="Failure patterns" detail="Recorded failure codes or saved analyst classifications, separate from numeric grade."><Bars rows={errors} onSelect={(label) => { setFilter(label); setView("trials"); }} /></Panel>
        <Panel title="Tool activity" detail={`${own.filter((e) => e.trace_status === "available").length}/${own.length} traces available · recorded tool-call frequency`}><button className="mb-4 rounded border border-border-soft px-3 py-2 text-xs text-accent disabled:opacity-50" disabled={traces.isFetching} onClick={() => void traces.refetch()}>{traces.isFetching ? "Reading primary traces…" : "Refresh trace metrics"}</button><Bars rows={tools.slice(0, 12).map(([label, value]) => ({ label, value }))} /><p className="mt-3 text-xs text-muted">{traces.data?.scope}</p></Panel>
        <Panel title="Telemetry coverage" detail="Executions with complete measurements; bars show percent coverage."><Bars rows={["input_tokens", "output_tokens", "cached_tokens", "cost_usd", "wall_seconds", "tool_calls"].map((key) => ({ label: key.replaceAll("_", " "), value: own.length ? metricTotal(own, key).covered / own.length * 100 : 0 }))} maximum={100} /></Panel>
      </div>
    </> : null}
    {view === "compare" ? <>
      <div className="rounded-lg border border-border-soft p-4 text-sm">Baseline: <strong>{base.id.slice(0, 8)}</strong> · Select other runs in the run picker above. Paired score changes use shared task IDs or recorded draft lineage. Different models, graders and task sets remain visible; trends alone do not prove improvement.</div>
      <TokenComparison runs={runs} />
      <JudgeQuality runs={runs} trend />
      <div className="grid gap-5 lg:grid-cols-2"><Panel title="Run history" detail="Selected runs in submission order. Overall means can differ because task sets differ."><label className="text-xs">Plot <select className="mb-3 ml-2 rounded border border-border-soft bg-panel p-1" value={trendMetric} onChange={(e) => setTrendMetric(e.target.value)}><option value="reward">Mean reward</option><option value="cost_usd">Reported cost</option><option value="input_tokens">Input tokens</option><option value="output_tokens">Output tokens</option><option value="cached_tokens">Cached input tokens</option><option value="tool_calls">Tool calls</option><option value="wall_seconds">Total duration</option></select></label><Trend runs={runs} metric={trendMetric} /></Panel><Panel title="Mean reward by run" detail="Scored executions only; execution failures are shown separately."><Bars signed rows={runs.flatMap((r, i) => { const n = scoredMean(r.report.executions); return n == null ? [] : [{ label: `${r.id.slice(0, 8)} · ${r.label.split(" · ")[0]}`, value: n, color: COLORS[i % COLORS.length] }]; })} maximum={1} /></Panel></div>
      <div className="grid gap-5 lg:grid-cols-3">{[["cost_usd", "Reported cost by run"], ["input_tokens", "Input tokens by run"], ["wall_seconds", "Total trial duration by run"]].map(([key, title]) => <Panel key={key} title={title} detail="All observed attempts, including failures · compare coverage below." method="Sum of available recorded values across selected run attempts. Missing values are omitted, not zero-filled; complete/eligible counts show coverage. Cost is in USD; duration in seconds."><Bars money={key === "cost_usd"} rows={runs.flatMap((r, i) => { const m = metricTotal(r.report.executions, key); return m.value == null ? [] : [{ label: `${r.id.slice(0, 8)} · ${m.covered}/${m.eligible} complete`, value: m.value, color: COLORS[i % COLORS.length] }]; })} /></Panel>)}</div>
      <Panel title="Run-to-run summary" detail="Resource totals include all attempts. Reward means use scored attempts only."><div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead><tr className="text-xs text-muted"><th>Run</th><th>Scored / total</th><th>Mean reward</th><th>Cost</th><th>Median duration</th><th>Failures</th></tr></thead><tbody>{runs.map((r) => <tr key={r.id} className="border-t border-border-soft"><td className="py-3">{r.id.slice(0, 8)}{r.id === base.id ? " · baseline" : ""}</td><td>{r.report.executions.filter((e) => e.outcome === "scored").length}/{r.report.executions.length}</td><td>{format(scoredMean(r.report.executions))}</td><td>{format(metricTotal(r.report.executions, "cost_usd").value, true)} <span className="text-xs text-muted">({metricTotal(r.report.executions, "cost_usd").covered}/{r.report.executions.length} complete)</span></td><td>{format(percentile(r.report.executions, "wall_seconds", .5))} s</td><td>{r.report.executions.filter((e) => e.outcome === "failed").length}</td></tr>)}</tbody></table></div></Panel>
      {runs.filter((r) => r.id !== base.id).map((candidate) => <PairedComparison key={`${base.id}:${candidate.id}`} base={base} candidate={candidate} />)}
    </> : null}
    {view === "trials" ? <Panel title="Trial explorer" detail="Inspect the score, resource use and failure evidence behind every point."><input aria-label="Filter trials" placeholder="Filter task, outcome or failure…" className="mb-4 w-full rounded-lg border border-border-soft bg-background p-2 text-sm" value={filter} onChange={(e) => setFilter(e.target.value)} /><div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead><tr className="border-b border-border-soft text-xs text-muted"><th className="py-3">Task / evidence</th><th>Outcome</th><th>Reward</th><th>Cost</th><th>Input</th><th>Output</th><th>Duration</th></tr></thead><tbody>{own.filter((e) => `${e.task_name} ${e.outcome} ${e.findings.error_type}`.toLowerCase().includes(filter.toLowerCase())).map((e) => <tr key={e.execution_id} className="border-b border-border-soft"><td className="max-w-md py-3">{e.trial_id ? <Link className="text-accent" href={`/trials/${e.trial_id}`}>{e.task_name ?? e.task_id}</Link> : e.task_name ?? e.task_id}<p className="text-xs text-muted">{e.findings.error_type}</p></td><td>{e.outcome}</td><td>{format(e.reward)}</td><td>{format(e.metrics.cost_usd?.value ?? null, true)}</td><td>{format(e.metrics.input_tokens?.value ?? null)}</td><td>{format(e.metrics.output_tokens?.value ?? null)}</td><td>{format(e.metrics.wall_seconds?.value ?? null)} s</td></tr>)}</tbody></table></div></Panel> : null}
    <details className="rounded-lg border border-border-soft p-4 text-sm"><summary className="cursor-pointer">Cost sources & Harbor metadata</summary><p className="my-3 text-xs text-muted">Indexed cost is the dashboard total. Primary trace cost is shown separately for reconciliation; it is never added again. Missing trace cost does not mean free execution.</p><div className="overflow-x-auto"><table className="w-full text-left text-xs"><thead><tr><th>Trial</th><th>Indexed cost / source</th><th>Primary trace cost</th><th>Trace metadata</th></tr></thead><tbody>{own.map((e) => <tr key={e.execution_id} className="border-t border-border-soft"><td className="py-2">{e.trial_id ? <Link href={`/trials/${e.trial_id}`} className="text-accent">{e.trial_id.slice(0, 8)}</Link> : "No trial"}</td><td title={String(e.metrics.cost_usd?.value)}>{(e.metrics.cost_usd?.value != null ? `$${e.metrics.cost_usd.value}` : "—")} · {e.metrics.cost_usd?.source ?? "unknown"}</td><td title={String(e.metrics.trace_cost_usd?.value)}>{format(e.metrics.trace_cost_usd?.value ?? null, true)}</td><td>{e.trace_metadata ? `${e.trace_metadata.schema_version} · ${e.trace_metadata.agent}@${e.trace_metadata.version ?? "unknown"} · ${e.trace_metadata.model ?? "unknown model"}` : "Trace unavailable"}</td></tr>)}</tbody></table></div></details>
    <p className="text-xs text-muted">{active.report.scope}. Missing measurements stay unknown. Reported cost may be a harness estimate; it excludes analyst usage and does not establish infrastructure spend.</p>
  </section>;
}
