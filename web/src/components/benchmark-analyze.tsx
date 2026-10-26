"use client";

import { useMutation, useQueries, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useId, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { GEAnalysisResults } from "@/components/ge-analysis-results";
import { RunObservabilityDashboard } from "@/components/run-observability-dashboard";
import { buildExport } from "@/data/analysis-export";
import { DEFAULT_PASS_LINE, parsePassLine } from "@/data/analysis-stats";
import { PassLineField } from "./observability-charts";
import { zipStore } from "@/data/zip";
import { fetchRunObservability, fetchTrialSetObservability, snapshotReport, ObservabilitySizeError } from "@/data/run-observability";
import { runTracesQuery } from "@/data/run-traces-query";
import { AnalyzeControl } from "@/components/analyze-control";
import { FourRowScroll } from "@/components/four-row-scroll";
import { Button } from "@/components/ui/button";
import { analyzedTarget, fetchAnalyses, fetchAnalysis, fetchAnalysisFile, fetchAnalysisLaunchOptions, launchAnalysis, launchComparison, type Analysis, type AnalysisTarget } from "@/data/analyses-client";
import { fetchAllDatasetLeaderboard } from "@/data/dataset-client";
import { fetchRunGroup, fetchRunGroups, type RunGroup, type BenchmarkSource } from "@/data/run-groups-client";
import { analyzeReportKey } from "@/lib/comparison-query-keys";
import { ComparisonScope, useLeaderboardComparison } from "@/components/leaderboard-group-bar";
import type { BenchmarkLeaderboardPage } from "@/data/custom-benchmark-leaderboard";
import { configurationKey, configurationName, matchedTasks, metricMaximum, metricSummary, metricTotal, metricsReportSchema, scoredMean, type ExecutionMetrics, type MetricsReport } from "@/data/observability";
import { configurationLabels } from "@/data/observability-labels";
import { useIdentity } from "@/lib/identity";
import { AnalysisDeleteMenu } from "./analysis-delete";
import { formatSeconds } from "@/lib/utils";
import { displayModelName } from "@/lib/self-hosted";
import { rememberQaAnalyzeSelection } from "@/data/task-qa-analyze";
import { analysesQuery, analysisQuery } from "@/data/analysis-queries";
import { runGroupsQuery } from "@/data/run-groups-hooks";

const MAX_METRICS_RUNS = 8;
const SELECTION_FIELDS = ["compare", "baseline", "baseline_configuration", "analysis"] as const;

interface Candidate {
  id: string;
  launchable: boolean;
  /** The run, round or jobs GE Analyze reads. */
  target?: AnalysisTarget;
  /** The exact trials whose metrics are shown, when narrower than the whole target. */
  trialIds?: string[];
  /** The model row these metrics are compared under, ahead of each run's own settings. */
  comparison?: Record<string, unknown>;
  /** A model row's contributing runs, each selectable on its own. */
  children?: Candidate[];
  /** The run and job each listed trial belongs to, which a trial-set snapshot does not return. */
  trialRuns?: Readonly<Record<string, { run_group_id: string; job_id: string }>>;
  label: string;
  configurationLabel: string;
  groupingKey: string;
  tasks: string[];
  completion: string;
  date: string;
  configuration: unknown;
}

/** Admit only finished groups whose planned attempts all have scored results. */
function completedGroup(group: RunGroup): boolean {
  const p = group.progress, a = group.attempts;
  return a.totalCount > 0 && a.scoredCount === a.totalCount
    && p.queuedCount === 0 && p.runningCount === 0 && p.failedCount === 0 && p.cancelledCount === 0;
}

/** Name the immutable task version, distinguishing a recorded draft run from its base. */
function taskLabel(child: RunGroup["children"][number]): string {
  const version = child.taskVersion == null ? "version unavailable" : `v${child.taskVersion}`;
  return `${child.taskName ?? "Task name unavailable"} · ${version}${child.draftRevisionSequence == null ? "" : ` · draft r${child.draftRevisionSequence}`}`;
}

/** Read completed groups and public rounds with their recorded task and configuration labels. */
async function candidates(source: BenchmarkSource, signal: AbortSignal, userId: string, isAdmin: boolean): Promise<Candidate[]> {
  const rows: Candidate[] = [];
  let offset = 0;
  for (;;) {
    const page = await fetchRunGroups(source, { limit: 200, offset }, signal);
    rows.push(...page.items.filter(completedGroup).map((g) => {
      const tasks = g.children.map(taskLabel);
      const configurationLabel = g.targets.map((t) => `${displayModelName(t.modelName) ?? "unresolved model"} · ${t.modelProvider ?? "unknown provider"} · ${t.harness}@${t.harnessVersion ?? "unresolved version"} · ${t.reasoningEffort ?? "default effort"}`).join("; ");
      const taskSummary = tasks.length > 2 ? `${tasks.slice(0, 2).join("; ")} +${tasks.length - 2} tasks` : tasks.join("; ");
      return {
        id: g.groupId, launchable: g.submittedBy === userId || isAdmin, target: { kind: "run_group" as const, groupId: g.groupId },
        label: `${taskSummary} · ${configurationLabel}`, configurationLabel, tasks,
        // Attempt count changes sample size, not identity; funding source is not model configuration.
        // Keep judge settings separate because they change how those samples are scored.
        groupingKey: JSON.stringify([g.targets.map((t) => [t.harness, t.harnessVersion ?? null, t.modelName, t.modelProvider, t.reasoningEffort, t.judge ?? null]), g.environment, g.skillOverlay, g.children.map((child) => [child.taskId, child.taskVersion ?? null, child.draftRevisionSequence ?? null]).sort((a, b) => String(a[0]).localeCompare(String(b[0])))]),
        completion: `${g.attempts.scoredCount}/${g.attempts.totalCount} graded attempts`,
        date: g.createdAt,
        configuration: { targets: g.targets, environment: g.environment, skillOverlay: g.skillOverlay, taskSetDigest: g.taskSetDigest },
      };
    }));
    offset += page.items.length;
    if (!page.items.length || offset >= page.total) break;
  }
  if (source.kind === "dataset") {
    const page = await fetchAllDatasetLeaderboard(source.id, signal);
    rows.push(...(page?.items ?? []).flatMap((r) => {
      const label = `${configurationName({ model: r.configuration.modelName, harness: r.configuration.harness, harness_version: r.configuration.harnessVersion, reasoning_effort: r.configuration.reasoningEffort })} · Round ${r.roundNumber}`;
      return r.roundId ? [{
        id: r.roundId, launchable: true, target: { kind: "round" as const, roundId: r.roundId },
        label, configurationLabel: label, groupingKey: r.roundId, tasks: [], completion: `${r.taskCount} completed tasks`,
        date: r.completedAt, configuration: r.configuration,
      }] : [];
    }));
  }
  return rows.sort((a, b) => b.date.localeCompare(a.date));
}

/** One candidate per model row of the selected leaderboard group, each holding the runs it pools.
 *  Evidence the leaderboard marks `included: false` stays in on purpose: Analyze pools every graded
 *  attempt, not only complete rounds (the principal's call, okf/datasets/custom-benchmarks.md). */
function rowCandidates(page: BenchmarkLeaderboardPage): Candidate[] {
  const rows = [...page.items, ...page.incomplete].map((row) => {
    const c = row.configuration;
    return { row, comparison: { model: c.modelName, model_provider: c.modelProvider, reasoning_effort: c.reasoningEffort, harness: c.harness, harness_version: c.harnessVersion } };
  });
  const names = rows.map(({ comparison }) => configurationName(comparison));
  // Runs are counted across the whole group only when this page holds every row; otherwise no row claims a whole run.
  const wholeGroup = page.offset === 0 && page.items.length >= page.total;
  const rowsPerRun = new Map<string, number>();
  for (const { row } of rows) for (const id of new Set(row.evidence.map((item) => item.group_id))) rowsPerRun.set(id, (rowsPerRun.get(id) ?? 0) + 1);
  // Rows are keyed by provider too, so a name two rows share gains the provider that tells them apart.
  return rows.map(({ row, comparison }, index) => {
    const label = names.indexOf(names[index]) === names.lastIndexOf(names[index]) ? names[index] : `${names[index]} · ${comparison.model_provider}`;
    const trialRuns = Object.fromEntries(row.evidence.map((item) => [item.trial_id, { run_group_id: item.group_id, job_id: item.job_id }]));
    const runs = new Map<string, typeof row.evidence>();
    for (const item of row.evidence) {
      const evidence = runs.get(item.group_id);
      if (evidence) evidence.push(item); else runs.set(item.group_id, [item]);
    }
    // A row that is a whole run targets it, so its earlier reports show; any other row analyzes the jobs behind its attempts.
    const only = wholeGroup && runs.size === 1 && rowsPerRun.get([...runs.keys()][0]) === 1 ? [...runs.keys()][0] : undefined;
    const target: AnalysisTarget = only ? { kind: "run_group", groupId: only } : { kind: "jobs", jobIds: [...new Set(row.evidence.map((item) => item.job_id))], trialIds: [...new Set(row.evidence.map((item) => item.trial_id))].sort() };
    // A run that launched several targets pools into several rows, so its id is scoped to the row.
    const children = [...runs].map(([groupId, evidence]): Candidate => ({
      id: `row:${row.configuration_id}/run:${groupId}`, launchable: false, target: { kind: "run_group", groupId }, trialIds: evidence.map((item) => item.trial_id), comparison, trialRuns,
      label: `${label} · run ${groupId.slice(0, 8)}`, configurationLabel: label, groupingKey: groupId,
      tasks: [...new Set(evidence.map((item) => item.task_name))], completion: `${evidence.length} graded attempts`, date: "", configuration: null,
    }));
    return {
      id: `row:${row.configuration_id}`, launchable: false, target, trialIds: row.evidence.map((item) => item.trial_id), comparison, children, trialRuns,
      label, configurationLabel: label, groupingKey: row.configuration_id, tasks: [...new Set(row.evidence.map((item) => item.task_name))],
      completion: `${row.evidence.length} graded attempts · ${row.covered_tasks}/${row.task_count} tasks`, date: "",
      configuration: { configurationId: row.configuration_id, originalConfigurations: row.original_configurations },
    };
  });
}

interface ComparisonReport {
  newest?: Analysis;
  ready?: Analysis;
  analyses: Analysis[];
  metrics: MetricsReport | null;
  metricsRevision?: number | string;
  comparable: boolean;
}

interface ReportOptions {
  mode?: "metrics" | "analysis" | "saved";
  picked?: string;
  freshAfter?: number;
  sourceVersion?: number;
}

/** Load live metrics or saved analysis; explicit size refusals never use stale fallback.
    It shows the *picked* analysis when that is a ready one of this target, else the newest ready. */
async function report(candidate: Candidate, signal: AbortSignal, client: QueryClient, userId: string | null, { mode = "analysis", picked, freshAfter = 0, sourceVersion }: ReportOptions = {}): Promise<ComparisonReport> {
  const target = candidate.target;
  if (mode === "metrics" && candidate.trialIds) {
    const query = trialObservability(userId, candidate, freshAfter, sourceVersion);
    const metrics = await client.fetchQuery(query);
    return { newest: undefined, ready: undefined, analyses: [] as Analysis[], metrics, metricsRevision: client.getQueryState(query.queryKey)?.dataUpdatedAt, comparable: false };
  }
  if (!target) return { newest: undefined, ready: undefined, analyses: [] as Analysis[], metrics: null, metricsRevision: undefined, comparable: false };
  if (mode === "metrics" && (target.kind === "run_group" || target.kind === "round")) {
    const query = indexedObservability(userId, target, freshAfter);
    let metrics: MetricsReport;
    try { metrics = await client.fetchQuery(query); }
    catch (error) { if (signal.aborted || error instanceof ObservabilitySizeError) throw error; return report(candidate, signal, client, userId, { mode: "saved", picked, freshAfter }); }
    return { newest: undefined, ready: undefined, analyses: [] as Analysis[], metrics, metricsRevision: client.getQueryState(query.queryKey)?.dataUpdatedAt, comparable: false };
  }
  const analyses = (await client.fetchQuery(analysesQuery(userId ?? undefined, target))).filter((a) => analyzedTarget(a, target) && a.agent != null && a.targetKind !== "comparison" && a.producer.startsWith("run-analysis@"));
  const ready = analyses.find((a) => a.status === "ready" && a.analysisId === picked) ?? analyses.find((a) => a.status === "ready");
  const detail = ready ? await client.fetchQuery(analysisQuery(userId ?? undefined, ready.analysisId)) : null;
  const hasMetrics = detail?.files.some((file) => file.path === "metrics.json") ?? false;
  if (mode === "analysis") return { newest: analyses[0], ready, analyses, metrics: null, metricsRevision: ready?.analysisId, comparable: hasMetrics && analyses[0]?.status !== "queued" };
  const saved = ready && hasMetrics ? await client.fetchQuery({
    queryKey: ["analysis-metric-file", userId, ready.analysisId], staleTime: Infinity,
    queryFn: async ({ signal }) => {
      return metricsReportSchema.parse(JSON.parse((await fetchAnalysisFile(ready.analysisId, "metrics.json", signal)).content));
    },
  }) : null;
  return { newest: analyses[0], ready, analyses, metrics: saved, metricsRevision: ready?.analysisId, comparable: Boolean(saved) && analyses[0]?.status !== "queued" };
}

/** Format a measurement without conflating missing and zero. */
function value(n: number | null): string {
  return n == null ? "Unknown" : n.toLocaleString(undefined, { maximumFractionDigits: 3 });
}

/** Show a subtotal and how many executions supplied complete measurements; a time
    subtotal reads as a duration. */
function total(executions: readonly ExecutionMetrics[], key: string): string {
  const m = metricSummary(executions, key);
  const shown = key === "agent_execution_seconds" && m.value != null ? formatSeconds(m.value) : value(m.value);
  return `${shown} (${m.covered}/${m.eligible} complete)`;
}

/** Deterministic task comparisons and usage, split by harness and model. */
function Measurements({ executions, baseline }: { executions: ExecutionMetrics[]; baseline?: ExecutionMetrics[] }) {
  const models = [...new Set(executions.map((e) => configurationKey(e)))];
  const baseModels = [...new Set(baseline?.map((e) => configurationKey(e)))];
  const labels = configurationLabels({ executions: [...executions, ...(baseline ?? [])] });
  const params = useSearchParams();
  const baselineConfiguration = params.get("baseline_configuration") ?? "";
  return <>{baseModels.length > 1 ? <label className="block text-sm">Baseline configuration<select className="block w-full rounded border border-border-soft bg-panel p-2" value={baselineConfiguration} onChange={(e) => {
    const url = new URL(window.location.href);
    if (e.target.value) url.searchParams.set("baseline_configuration", e.target.value);
    else url.searchParams.delete("baseline_configuration");
    replaceAnalyzeUrl(`${url.pathname}${url.search}`);
  }}><option value="">Choose the baseline model and configuration</option>{baseModels.map((model) => <option key={model} value={model}>{labels.get(model)}</option>)}</select></label> : null}{models.map((model) => {
    const own = executions.filter((e) => configurationKey(e) === model);
    const base = baseline?.filter((e) => baseModels.length === 1 || configurationKey(e) === baselineConfiguration) ?? [];
    const pairs = matchedTasks(base, own);
    return <div key={model} className="space-y-3 border-t border-border-soft pt-3">
      <h4 className="break-words text-sm">{labels.get(model)}</h4><details className="text-xs"><summary>Measured configuration · {own.length} executions</summary><pre className="overflow-auto">{JSON.stringify(JSON.parse(model), null, 2)}</pre></details>
      <div className="grid gap-3 text-sm md:grid-cols-3">
        <div>Mean scored reward: {value(scoredMean(own))}</div>
        <div>Full marks: {own.filter((e) => e.outcome === "scored" && e.reward != null && e.reward >= 1).length}/{own.filter((e) => e.outcome === "scored" && e.reward != null).length} scored attempts</div>
        <div>Execution failures: {own.filter((e) => e.outcome === "failed").length}/{own.length}</div>
        {([ ["cost_usd", "Reported cost subtotal ($)"], ["input_tokens", "Input tokens (includes cache)"], ["cached_tokens", "Cached tokens"], ["output_tokens", "Output tokens"], ["agent_execution_seconds", "Agent time"], ["tool_calls", "Tool calls"], ["llm_calls", "LLM calls"], ["repeated_tool_calls", "Repeated calls (heuristic)"] ] as const).map(([key, label]) => <div key={key}>{label}: {total(own, key)}</div>)}
      </div>
      <p className="text-xs text-muted">Coverage counts executions with complete measurements. Reported costs can be harness estimates; they do not establish self-hosted infrastructure spend.</p>
      {baseline && (baseModels.length === 1 || baseModels.includes(baselineConfiguration)) ? <>
        <p className="text-sm">{pairs.length} matched tasks · {pairs.filter((p) => p.delta > 0).length} improved · {pairs.filter((p) => p.delta < 0).length} regressed · {pairs.filter((p) => p.delta === 0).length} unchanged.</p>
        <p className="text-sm">Mean paired reward change: {value(pairs.length ? pairs.reduce((sum, p) => sum + p.delta, 0) / pairs.length : null)}. Only tasks with scored attempts on both sides contribute.</p>
        <p className="text-xs text-muted">Matches use immutable task IDs or recorded draft lineage, never task names. Draft changes are marked; configuration changes can confound prompt improvement.</p>
        {pairs.length ? <table className="w-full text-left text-sm"><thead><tr><th>Task</th><th>Capability</th><th>Baseline mean</th><th>Candidate mean</th><th>Delta</th></tr></thead><tbody>{pairs.map((p) => <tr key={p.taskId}><td>{p.name}{p.draftChanged ? " · draft changed" : ""}</td><td>{p.capability}</td><td>{value(p.before)}</td><td>{value(p.after)}</td><td className={p.delta < 0 ? "text-err" : "text-accent"}>{p.delta > 0 ? "+" : ""}{value(p.delta)}</td></tr>)}</tbody></table> : null}
      </> : baseline ? <p className="text-sm text-muted">Choose a baseline configuration to calculate task changes.</p> : null}
      <details><summary>Capabilities, tools and metric coverage</summary><div className="space-y-4 py-3 text-sm">
        {own.some((e) => !e.capability) ? <p>Capability metadata unavailable for {own.filter((e) => !e.capability).length} executions.</p> : null}
        <table className="w-full text-left"><thead><tr><th>Capability</th><th>Scored attempts</th><th>Mean reward</th></tr></thead><tbody>{[...new Set(own.flatMap((e) => e.capability ? [e.capability] : []))].sort().map((capability) => {
          const rows = own.filter((e) => e.capability === capability);
          return <tr key={capability}><td>{capability}</td><td>{rows.filter((e) => e.outcome === "scored" && e.reward != null).length}/{rows.length}</td><td>{value(scoredMean(rows))}</td></tr>;
        })}</tbody></table>
        <table className="w-full text-left"><thead><tr><th>Tool</th><th>Recorded calls</th></tr></thead><tbody>{Object.entries(own.reduce<Record<string, number>>((tools, e) => {
          Object.entries(e.tools).forEach(([name, count]) => { tools[name] = (tools[name] ?? 0) + count; });
          return tools;
        }, {})).sort((a, b) => b[1] - a[1]).map(([name, count]) => <tr key={name}><td>{name}</td><td>{value(count)}</td></tr>)}</tbody></table>
        <table className="w-full text-left"><thead><tr><th>Metric</th><th>Observed total / coverage</th><th>Recorded sources</th></tr></thead><tbody>{[...new Set(own.flatMap((e) => Object.keys(e.metrics)))].sort().map((key) => <tr key={key}><td>{key.replaceAll("_", " ")}</td><td>{key === "peak_prompt_tokens" ? `${value(metricMaximum(own, key))} peak (${metricTotal(own, key).covered}/${own.length} complete)` : total(own, key)}</td><td>{[...new Set(own.flatMap((e) => e.metrics[key]?.value != null ? [e.metrics[key].source] : []))].join(", ") || "Unavailable"}</td></tr>)}</tbody></table>
      </div></details>
      <details><summary>Execution evidence and weaknesses</summary><ul className="space-y-2 text-sm">{own.map((e) => <li key={e.execution_id}>{e.task_name ?? e.task_id} · {e.outcome} · reward {value(e.reward)} · {e.findings.weaknesses?.join("; ") || "No classified weaknesses"} <span className="font-mono text-xs">{e.trial_id}</span></li>)}</ul></details>
    </div>;
  })}</>;
}

interface ReportState {
  data?: Awaited<ReturnType<typeof report>>;
  isPending: boolean;
  error: Error | null;
}

interface WorkspaceProps {
  chosen: Candidate[];
  reports: ReportState[];
}

/** The Select header, with a muted selected/limit counter while a Metrics cap applies. */
function SelectHeader({ selectedCount, limit }: { selectedCount: number; limit?: number }) {
  return <th className="pr-3">Select{limit === undefined ? null : <span className="ml-1 text-xs font-normal text-muted" title={`Metrics compares up to ${limit} at a time`}>{selectedCount}/{limit}</span>}</th>;
}

/** Hold a selection checkbox that *over* extra picks would push past the Metrics cap, saying how many to clear. */
function Capped({ over, limit, many = false, children }: { over: number; limit?: number; many?: boolean; children: (describedBy?: string) => ReactNode }) {
  const id = useId();
  const hint = limit !== undefined && over > 0 ? `Metrics compares up to ${limit} at a time. Clear ${over === 1 ? "one" : over} to pick ${many ? "these" : "this"}.` : undefined;
  return <span title={hint}>{children(hint ? id : undefined)}{hint ? <span id={id} className="sr-only">{hint}</span> : null}</span>;
}

/** Render run selection and baseline controls without owning their URL state. */
function RunSelector({ items, selected, selectedCount, baseline, filter, select, limit }: {
  items: Candidate[];
  selected: string[];
  selectedCount: number;
  limit?: number;
  baseline: string | undefined;
  filter: string;
  select: (ids: string[], baseline?: string) => void;
}) {
  const batches = new Map<string, Candidate[]>();
  for (const item of items) {
    const batch = batches.get(item.groupingKey) ?? [];
    batch.push(item);
    batches.set(item.groupingKey, batch);
  }
  /** Keep individual round selection and baseline controls available inside each batch. */
  function roundRow(c: Candidate) {
    const over = !selected.includes(c.id) && limit !== undefined ? selectedCount + 1 - limit : 0;
    return <tr key={c.id} className="border-t border-border-soft">
        <td><Capped over={over} limit={limit}>{(describedBy) => <input type="checkbox" aria-label={`Select ${c.tasks.join("; ") || c.label} (${c.id})`} aria-describedby={describedBy} checked={selected.includes(c.id)} disabled={over > 0} onChange={(e) => select(e.target.checked ? [...selected, c.id] : selected.filter((id) => id !== c.id))} />}</Capped></td>
        <td><input type="radio" name="analysis-baseline" aria-label={`Baseline ${c.tasks.join("; ") || c.label} (${c.id})`} checked={baseline === c.id} disabled={!selected.includes(c.id)} onChange={() => select(selected, c.id)} /></td>
        <td className="min-w-52 max-w-sm py-3 pr-4">{c.tasks.slice(0, 2).map((task, index) => <div key={index}>{task}</div>)}{c.tasks.length > 2 ? <details className="text-xs text-muted"><summary>{c.tasks.length - 2} more tasks</summary>{c.tasks.slice(2).map((task, index) => <div key={index}>{task}</div>)}</details> : null}{!c.tasks.length ? "Completed public round" : null}</td><td className="max-w-xl py-3"><div className="break-words">{c.configurationLabel}</div><details className="text-xs text-muted"><summary>Configuration and identifiers</summary><pre className="overflow-auto">{JSON.stringify({ id: c.id, configuration: c.configuration }, null, 2)}</pre></details></td><td className="whitespace-nowrap px-2">{c.completion}</td>
        <td className="whitespace-nowrap px-2"><time dateTime={c.date}>{new Date(c.date).toLocaleDateString()}<span className="block text-xs text-muted">{new Date(c.date).toLocaleTimeString()}</span></time></td><td>{selected.includes(c.id) && c.target ? <AnalyzeControl target={c.target} launchable={c.launchable} /> : "Select to view"}</td>
      </tr>;
  }
  const matching = [...batches.values()].filter((batch) => filter.toLowerCase().trim().split(/\s+/).every((term) => batch.some((c) => `${c.label} ${c.tasks.join(" ")} ${c.date}`.toLowerCase().includes(term))));
  return <details className="rounded-lg border border-border-soft p-3"><summary className="cursor-pointer text-sm">Choose runs and baseline · {selectedCount} selected</summary><p className="mt-2 text-xs text-muted">Only completed, graded rounds are shown. Matching model, harness, configuration and task versions share one row. Expand rounds to choose a baseline or individual rounds.</p><div className="mt-3"><FourRowScroll label="Runs"><table className="w-full text-left text-sm">
    <thead className="sticky top-0 z-10 bg-bg"><tr><SelectHeader selectedCount={selectedCount} limit={limit} /><th className="pr-3">Baseline</th><th className="pr-3">Tasks / versions</th><th>Configuration</th><th>Completed</th><th>Date</th><th>Analysis</th></tr></thead>
    <tbody>{matching.map((batch) => {
      if (batch.length === 1) return roundRow(batch[0]);
      const first = batch[0], ids = batch.map((c) => c.id);
      const count = ids.filter((id) => selected.includes(id)).length;
      const union = [...new Set([...selected, ...ids])];
      const over = count < ids.length && limit !== undefined ? union.length - limit : 0;
      return <tr key={first.groupingKey} className="border-t border-border-soft"><td colSpan={7} className="py-3">
        <div className="flex items-start gap-4">
          <Capped over={over} limit={limit} many>{(describedBy) => <input type="checkbox" aria-label={`Select all ${batch.length} rounds of ${first.label}`} aria-describedby={describedBy} aria-checked={count > 0 && count < ids.length ? "mixed" : count === ids.length} ref={(node) => { if (node) node.indeterminate = count > 0 && count < ids.length; }} checked={count === ids.length} disabled={over > 0} onChange={(event) => select(event.target.checked ? union : selected.filter((id) => !ids.includes(id)))} />}</Capped>
          <div className="min-w-0 flex-1"><div>{first.configurationLabel}</div><div className="text-xs text-muted">{first.tasks.slice(0, 2).join("; ")}{first.tasks.length > 2 ? ` · +${first.tasks.length - 2} tasks` : ""}</div>
            <details className="mt-2"><summary className="cursor-pointer">{batch.length} rounds</summary><p className="py-2 text-xs text-muted">{count} selected{baseline && ids.includes(baseline) ? ` · Baseline: ${new Date(batch.find((c) => c.id === baseline)!.date).toLocaleString()}` : ""}</p><table className="w-full text-left text-sm"><tbody>{batch.map(roundRow)}</tbody></table></details>
          </div>
        </div>
      </td></tr>;
    })}</tbody>
  </table></FourRowScroll></div></details>;

}

/** One row per model and reasoning setting of the selected group; each row expands to the runs it pools,
 *  or, for GE Analyze, carries its own analysis status, report and launch with nothing to select. */
function ModelRowSelector({ rows, selected, selectedCount, baseline, filter, select, limit, launchable, analyze = false, viewing, onView, onLaunched, picks = {}, onPick }: {
  rows: Candidate[];
  /** Rows and runs whose every run the viewer submitted, or any for an admin. */
  launchable: ReadonlySet<string>;
  analyze?: boolean;
  /** The row whose report shows below the table, marked in it. */
  viewing?: string | null;
  /** Shows a row's report below the table. */
  onView?: (id: string) => void;
  /** Hears that a row launched an analysis, so the report below the table reloads. */
  onLaunched?: () => void;
  /** The analysis each row shows when not its newest, by row id. */
  picks?: Readonly<Record<string, string | undefined>>;
  /** Shows the chosen one of a row's analyses below the table. */
  onPick?: (id: string, analysisId: string) => void;
  selected: string[];
  selectedCount: number;
  limit?: number;
  baseline: string | undefined;
  filter: string;
  select: (ids: string[], baseline?: string) => void;
}) {
  const terms = filter.toLowerCase().trim().split(/\s+/).filter(Boolean);
  const matching = rows.filter((row) => terms.every((term) => `${row.label} ${row.tasks.join(" ")}`.toLowerCase().includes(term)));
  /** Selection and baseline controls shared by a row and each of its runs. */
  function controls(c: Candidate, name: string) {
    const checked = selected.includes(c.id);
    const over = !checked && limit !== undefined ? selectedCount + 1 - limit : 0;
    return <>
      <td className="py-2 pr-3"><Capped over={over} limit={limit}>{(describedBy) => <input type="checkbox" aria-label={`Select ${name}`} aria-describedby={describedBy} checked={checked} disabled={over > 0} onChange={(e) => select(e.target.checked ? [...selected, c.id] : selected.filter((id) => id !== c.id))} />}</Capped></td>
      <td className="py-2 pr-3"><input type="radio" name="analysis-baseline" aria-label={`Baseline ${name}`} checked={baseline === c.id} disabled={!checked} onChange={() => select(selected, c.id)} /></td>
    </>;
  }
  /** The model, harness, reasoning and graded cells a row shows in either workspace. */
  function settings(row: Candidate) {
    return <>
      <td className="py-2 pr-3">{String(displayModelName(row.comparison?.model) ?? "")}<span className="block text-xs text-muted">{String(row.comparison?.model_provider ?? "")}</span></td>
      <td className="py-2 pr-3">{String(row.comparison?.harness ?? "")} / {String(row.comparison?.harness_version ?? "")}</td>
      <td className="py-2 pr-3">{String(row.comparison?.reasoning_effort ?? "")}</td>
      <td className="whitespace-nowrap py-2 pr-3">{row.completion}</td>
    </>;
  }
  if (analyze) return <div className="overflow-x-auto rounded-lg border border-border-soft p-3">
    <p className="text-xs text-muted">Rows follow the selected leaderboard group: one per model and reasoning setting. GE analyze reads every graded attempt a row pools.</p>
    <div className="mt-2"><FourRowScroll label="Model rows"><table aria-label="Model rows" className="w-full text-left text-sm">
      <thead className="sticky top-0 z-10 bg-bg"><tr><th className="pr-3">Model</th><th className="pr-3">Harness / version</th><th className="pr-3">Reasoning</th><th className="pr-3">Graded</th><th>Analysis</th></tr></thead>
      <tbody>{matching.map((row) => <tr key={row.id} aria-current={row.id === viewing ? "true" : undefined} className={`border-t border-border-soft align-top ${row.id === viewing ? "bg-elev" : ""}`}>
        {settings(row)}
        <td className="py-2">{row.target ? <AnalyzeControl target={row.target} launchable={launchable.has(row.id)} onView={() => onView?.(row.id)} onLaunched={onLaunched} picked={picks[row.id]} onPick={(analysisId) => onPick?.(row.id, analysisId)} /> : null}</td>
      </tr>)}</tbody>
    </table></FourRowScroll></div>
  </div>;
  return <div className="overflow-x-auto rounded-lg border border-border-soft p-3">
    <p className="text-xs text-muted">Rows follow the selected leaderboard group: one per model and reasoning setting, pooling every graded attempt it admits. Expand a row to compare one of its runs; each row&apos;s GE Analyze reports are on the GE Analyze tab.</p>
    <div className="mt-2"><FourRowScroll label="Model rows"><table aria-label="Model rows" className="w-full text-left text-sm">
      <thead className="sticky top-0 z-10 bg-bg"><tr><SelectHeader selectedCount={selectedCount} limit={limit} /><th className="pr-3">Baseline</th><th className="pr-3">Model</th><th className="pr-3">Harness / version</th><th className="pr-3">Reasoning</th><th className="pr-3">Graded</th><th>Runs</th></tr></thead>
      <tbody>{matching.map((row) => <tr key={row.id} className="border-t border-border-soft align-top">
        {controls(row, row.label)}
        {settings(row)}
        <td className="py-2"><details><summary className="cursor-pointer">{row.children?.length ?? 0} runs</summary>
          <table className="mt-2 w-full text-left text-xs"><tbody>{(row.children ?? []).map((run) => <tr key={run.id} className="border-t border-border-soft">
            {controls(run, run.label)}
            <td className="py-2 pr-3 font-mono">{run.groupingKey.slice(0, 8)}</td><td className="py-2 pr-3">{run.completion}</td>
            <td className="py-2">{selected.includes(run.id) && run.target ? <AnalyzeControl target={run.target} launchable={launchable.has(run.id)} /> : null}</td>
          </tr>)}</tbody></table>
        </details></td>
      </tr>)}</tbody>
    </table></FourRowScroll></div>
  </div>;
}

/** Page through a group with more model rows than one leaderboard page holds, as the Leaderboard tab does. */
function RowPages({ page, offset, setOffset }: { page: BenchmarkLeaderboardPage; offset: number; setOffset: (offset: number) => void }) {
  if (page.total <= page.limit && offset === 0) return null;
  return <nav aria-label="Model row pages" className="text-sm text-muted">
    <button disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - page.limit))}>Previous</button>
    {" "}<span>{page.items.length ? `${offset + 1}–${Math.min(offset + page.limit, page.total)} of ${page.total}` : `No results on this page · ${page.total} total`}</span>{" "}
    <button disabled={offset + page.limit >= page.total} onClick={() => setOffset(offset + page.limit)}>Next</button>
  </nav>;
}

/** Render measured dashboards and source reports for the selected runs. */
function MetricsWorkspace({ chosen, reports, baseline }: WorkspaceProps & {
  baseline: string | undefined;
}) {
  const baseReport = reports[chosen.findIndex((c) => c.id === baseline)]?.data?.metrics;
  return <>
    <RunObservabilityDashboard baselineId={baseline ?? ""} runs={chosen.map((c, i) => ({ id: c.id, label: c.label, date: c.date, loading: reports[i].isPending, error: reports[i].error?.message, revision: reports[i].data?.metricsRevision, report: reports[i].data?.metrics ?? { schema: 1 as const, extractor_version: 1 as const, scope: "Loading indexed metrics", executions: [] } }))} />
    <details><summary className="cursor-pointer text-sm text-muted">Detailed measurements and report sources</summary><div className="mt-4 space-y-4">{chosen.map((c, i) => {
      const result = reports[i], data = result.data;
      return <article key={c.id} className="space-y-3 rounded border border-border-soft p-4">
        <h3 className="font-medium">{c.id === baseline ? "Baseline" : "Candidate"} · {c.label}</h3>
        {data?.ready ? <Link className="text-accent underline" href={`/benchmarks/analyses/${data.ready.analysisId}`}>Master analysis · {new Date(data.ready.createdAt).toLocaleString()}</Link> : null}
        {data?.newest && data.newest.status !== "ready" ? <p>Latest analysis: {data.newest.status} {data.newest.error}</p> : null}
        {data?.ready?.stale ? <p className="text-warn">This report predates the current round revision.</p> : null}
        {result.isPending ? <p>Loading analysis…</p> : result.error ? <p role="alert">{result.error.message}</p> : !data?.metrics ? <p>{data?.ready ? "This older report has no structured metrics. Run Analyze to extract them." : "Run Analyze to extract trace metrics and findings."}</p> : <>
          <p className="text-xs text-muted">{data.metrics.scope}. Means include all scored attempts; leaderboard attempt selection may differ.</p>
          <p className="text-sm">{data.metrics.executions.length} executions · {data.metrics.executions.filter((e) => e.outcome === "scored" && e.reward != null).length} scored · {data.metrics.executions.filter((e) => e.outcome === "failed").length} execution failures across all recorded configurations.</p>
          <Measurements executions={data.metrics.executions} baseline={c.id === baseline ? undefined : baseReport?.executions} />
        </>}
      </article>;
    })}</div></details>
  </>;
}

/** The analysis a `run:analysis` pick in *picks* shows for *runId*, if one names that run. */
function pickedFor(picks: readonly string[], runId: string): string | undefined {
  return picks.find((p) => p.startsWith(`${runId}:`))?.slice(runId.length + 1);
}

/** Thousands of tokens, or a dash when the run reported none. */
function tokensIn(a: Analysis): string {
  return a.tokens == null ? "—" : `${Math.round(a.tokens.input / 1000).toLocaleString()}k`;
}

/** Every analysis of one run: choose the one shown, open it, or delete it. */
function AnalysisList({ analyses, shown, pick, open, setOpen, onDeleted }: { analyses: readonly Analysis[]; shown: string | undefined; pick: (id: string) => void; open: boolean; setOpen: (open: boolean) => void; onDeleted: (ids: readonly string[]) => void }) {
  if (!analyses.length) return null;
  const ids = analyses.map((a) => a.analysisId);
  return <details open={open} onToggle={(e) => setOpen(e.currentTarget.open)} className="rounded-lg border border-border-soft p-3">
    <summary className="cursor-pointer text-sm text-faint">All analyses of this run · {analyses.length}</summary>
    <div className="mt-2 overflow-x-auto"><table className="w-full text-left text-sm">
      <thead><tr className="text-xs text-muted"><th className="pr-3">Shown</th><th className="pr-3">Started</th><th className="pr-3">Plugin</th><th className="pr-3">Model</th><th className="pr-3">Tokens in</th><th className="pr-3">Status</th><th /></tr></thead>
      <tbody>{analyses.map((a) => <tr key={a.analysisId} className="border-t border-border-soft">
        <td className="py-2 pr-3"><input type="radio" name={`analysis-shown-${ids[0]}`} aria-label={`Show the analysis from ${new Date(a.createdAt).toLocaleString()}`} checked={a.analysisId === shown} disabled={a.status !== "ready"} onChange={() => pick(a.analysisId)} /></td>
        <td className="whitespace-nowrap pr-3"><time dateTime={a.createdAt}>{new Date(a.createdAt).toLocaleString()}</time>{a.analysisId === shown ? <span className="ml-2 text-xs font-semibold text-accent">Viewing</span> : null}</td>
        <td className="whitespace-nowrap pr-3">{a.producer.replace("run-analysis@", "v")}</td>
        <td className="pr-3">{displayModelName(a.model ?? a.agent ?? "")}</td>
        <td className="pr-3">{tokensIn(a)}</td>
        <td className={`pr-3 ${a.status === "failed" ? "text-err" : a.status === "ready" ? "" : "text-muted"}`}>{a.status}</td>
        <td className="whitespace-nowrap"><Link className="text-accent underline" href={`/benchmarks/analyses/${a.analysisId}`}>Open</Link> <AnalysisDeleteMenu analysis={a} onDeleted={onDeleted} /></td>
      </tr>)}</tbody>
    </table></div>
  </details>;
}

/** Render completed GE Analyze findings alongside pending and failed report states. */
function AnalysisWorkspace({ chosen, reports, hasPrompts, openRecommendations, pick, listsOpen, setListOpen, onDeleted }: WorkspaceProps & {
  hasPrompts: boolean;
  openRecommendations: (analysisId: string) => void;
  pick: (runId: string, id: string) => void;
  listsOpen: ReadonlySet<string>;
  setListOpen: (id: string, open: boolean) => void;
  onDeleted: (ids: readonly string[]) => void;
}) {
  return <div className="space-y-5">{chosen.map((c, i) => {
    const { data, isPending, error } = reports[i];
    return <article key={c.id} className="space-y-4">
      <h3 className="font-medium">{c.label}</h3>
      {isPending ? <p>Loading report status…</p> : error ? <p role="alert">{error.message}</p> : null}
      {data?.newest?.status && data.newest.status !== "ready" ? <p>Latest GE Analyze: {data.newest.status} {data.newest.error}</p> : null}
      {data ? <AnalysisList analyses={data.analyses} shown={data.ready?.analysisId} pick={(id) => pick(c.id, id)} open={listsOpen.has(c.id)} setOpen={(open) => setListOpen(c.id, open)} onDeleted={onDeleted} /> : null}
      {data?.ready ? <>
        {hasPrompts ? <Button onClick={() => openRecommendations(data.ready!.analysisId)}>Use recommendations</Button> : null}
        <GEAnalysisResults analysisId={data.ready.analysisId} place={{ index: data.analyses.findIndex((a) => a.analysisId === data.ready!.analysisId) + 1, total: data.analyses.length }} />
      </> : !isPending && !error ? <p className="text-sm text-muted">No completed GE Analyze report yet. Use GE analyze to make one; metrics alone do not produce analyst findings.</p> : null}
    </article>;
  })}</div>;
}

/** Key authorized run-group or round snapshots by user and target for shared chart/export reads. */
function indexedObservability(userId: string | null, target: Extract<AnalysisTarget, { kind: "run_group" | "round" }>, freshAfter = 0) {
  const kind = target.kind, groupId = kind === "run_group" ? target.groupId : target.roundId;
  return { queryKey: ["indexed-observability", userId, groupId, kind, freshAfter], staleTime: 300_000,
    // Another judge's grading still queued or running lands without any other refetch.
    refetchInterval: (query: { state: { data?: { gradings_active?: number } } }) => (query.state.data?.gradings_active ? 10_000 : false),
    queryFn: ({ signal }: { signal: AbortSignal }) => fetchRunObservability(groupId, signal, kind) };
}

/** Refresh exact trial Metrics when source changes regrade or update the same evidence. */
function trialObservability(userId: string | null, candidate: Candidate, freshAfter = 0, sourceVersion?: number) {
  const trialIds = [...(candidate.trialIds ?? [])].sort();
  return { queryKey: ["indexed-observability", userId, "trials", candidate.id, trialIds.join(","), freshAfter, sourceVersion], staleTime: Infinity,
    queryFn: async ({ signal }: { signal: AbortSignal }) => {
      const metrics = await fetchTrialSetObservability(candidate.id, trialIds, signal);
      return candidateMetrics(candidate, metrics);
    } };
}

/** Preserve the selected model grouping and run lineage for REST and replica metrics alike. */
function candidateMetrics(candidate: Candidate, metrics: MetricsReport): MetricsReport {
  return { ...metrics, executions: metrics.executions.map((entry) => {
    const run = entry.trial_id ? candidate.trialRuns?.[entry.trial_id] : undefined;
    return { ...entry, ...(candidate.comparison ? { comparison: candidate.comparison } : {}), ...(run ? { lineage: { ...entry.lineage, ...run } } : {}) };
  }) };
}

/** Download the ticked runs as one zip of CSV files, built from the same live data the dashboard shows. */
function ExportControl({ chosen, filter, userId }: { chosen: Candidate[]; filter: string; userId: string | null }) {
  const client = useQueryClient();
  const [includeText, setIncludeText] = useState(false);
  const [passLine, setPassLine] = useState(String(DEFAULT_PASS_LINE));
  const exporter = useMutation({
    mutationFn: async () => {
      // A run whose model row is also ticked is already in that row's trials.
      const covered = new Set(chosen.flatMap((c) => (c.children ?? []).map((run) => run.id)));
      const exported = chosen.filter((c) => (c.trialIds || c.target?.kind === "run_group") && !covered.has(c.id));
      // The manifest and row order name run groups, so a model row contributes the runs it pools.
      const ids = [...new Set(exported.flatMap((c) => (c.children ?? [c]).flatMap((run) => run.target?.kind === "run_group" ? [run.target.groupId] : [])))];
      const reports = await Promise.all(exported.map(async (c) => {
        const query = c.trialIds ? trialObservability(userId, c) : indexedObservability(userId, c.target as Extract<AnalysisTarget, { kind: "run_group" }>);
        const report = await client.fetchQuery<MetricsReport>(query);
        // The revision the dashboard keys this live report by, so both read one trace load.
        const revision = client.getQueryState(query.queryKey)?.dataUpdatedAt;
        return client.fetchQuery(runTracesQuery(userId, c.id, revision, report));
      }));
      const now = new Date();
      const bytes = zipStore(buildExport(reports, { exportedAt: now.toISOString(), runIds: ids, filter, includeCriterionText: includeText, passLine: parsePassLine(passLine) }), now);
      const link = document.createElement("a");
      link.href = URL.createObjectURL(new Blob([bytes as BlobPart], { type: "application/zip" }));
      link.download = `analysis-export-${now.toISOString().replace(/\D/g, "").slice(0, 14)}.zip`;
      link.click();
      // Some browsers start the download after click() returns; revoking at once can cancel it.
      setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    },
  });
  return <>
    <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={includeText} onChange={(e) => setIncludeText(e.target.checked)} />Include criterion text</label>
    <PassLineField value={passLine} onChange={setPassLine} className="text-sm" />
    <Button disabled={!chosen.length || exporter.isPending} onClick={() => exporter.mutate()}>{exporter.isPending ? "Exporting…" : `Export CSV (${chosen.length})`}</Button>
    {exporter.error ? <span role="alert" className="text-sm text-err">{exporter.error.message}</span> : null}
  </>;
}

/** Observe preferences changed in another tab without sharing selections across benchmarks. */
function subscribeSelection(listener: () => void) {
  window.addEventListener("storage", listener);
  window.addEventListener("ge-analyze-selection", listener);
  return () => {
    window.removeEventListener("storage", listener);
    window.removeEventListener("ge-analyze-selection", listener);
  };
}

/** Preserve entry metadata while letting Next refresh its URL state. */
function replaceAnalyzeUrl(url: string) {
  const state = { ...window.history.state };
  delete state.__NA;
  delete state._N;
  window.history.replaceState(state, "", url);
}

/** Defer browser preferences until hydration. */
function serverSelection(): null { return null; }

/** Copy the shareable selection (comparison fields and each run's analysis pick) into a URL or stored preference. */
function copySelection(from: Pick<URLSearchParams, "getAll">, to: URLSearchParams) {
  for (const field of SELECTION_FIELDS) from.getAll(field).forEach((value) => to.append(field, value));
}

/** Keep only the selection fields (comparison and analysis picks) in browser preferences. */
function rememberSelection(key: string, params: URLSearchParams) {
  const saved = new URLSearchParams();
  copySelection(params, saved);
  try {
    if (localStorage.getItem(key) === saved.toString()) return;
    localStorage.setItem(key, saved.toString());
    window.dispatchEvent(new Event("ge-analyze-selection"));
  } catch { /* Selection still works when browser storage is unavailable. */ }
}

/** Shareable selection, individual master analyses, and baseline comparisons for both benchmark kinds. */
export function BenchmarkAnalyze({ source, hasPrompts = false, canEdit = false }: { source: BenchmarkSource; hasPrompts?: boolean; canEdit?: boolean }) {
  const router = useRouter();
  const { identity, capabilities } = useIdentity();
  const urlParams = useSearchParams();
  const storageKey = `ge.analyze-selection:${identity.userId}:${source.kind}:${source.id}`;
  /** Read this identity and benchmark only; an unavailable store has no preference. */
  const readSaved = useCallback(() => {
    try { return localStorage.getItem(storageKey) ?? ""; } catch { return ""; }
  }, [storageKey]);
  const savedSelection = useSyncExternalStore(subscribeSelection, readSaved, serverSelection);
  const params = useMemo(() => {
    const restored = new URLSearchParams(urlParams.toString());
    if (!restored.has("compare") && !restored.has("baseline") && savedSelection) {
      const saved = new URLSearchParams(savedSelection);
      copySelection(saved, restored);
    }
    return restored;
  }, [urlParams, savedSelection]);
  useEffect(() => {
    if (savedSelection === null) return;
    const url = new URL(window.location.href);
    if (!url.searchParams.has("compare") && !url.searchParams.has("baseline") && savedSelection) {
      const saved = new URLSearchParams(savedSelection);
      copySelection(saved, url.searchParams);
      replaceAnalyzeUrl(`${url.pathname}${url.search}${url.hash}`);
    }
  }, [storageKey, savedSelection]);
  const explicitSelection = new URLSearchParams();
  copySelection(urlParams, explicitSelection);
  const explicitSelectionText = explicitSelection.toString();
  useEffect(() => {
    const explicit = new URLSearchParams(explicitSelectionText);
    if (explicit.has("compare")) rememberSelection(storageKey, explicit);
  }, [storageKey, explicitSelectionText]);
  const requested = params.getAll("compare").filter(Boolean);
  const picked = params.getAll("analysis").filter(Boolean);
  const [filter, setFilter] = useState("");
  const [workspace, setWorkspace] = useState("metrics");
  // The row whose report GE Analyze shows below its table, set by its View analysis and scoped to one comparison.
  const [viewed, setViewed] = useState<{ id: string; key: string } | null>(null);
  // Launch and delete finish after awaits; once the page has gone, their URL cleanup must not touch the next page.
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  // Kept here so a pick, which reloads the run's report, leaves its list open.
  const [listsOpen, setListsOpen] = useState<ReadonlySet<string>>(new Set());
  const client = useQueryClient();
  const custom = source.kind === "custom";
  // A custom benchmark compares its leaderboard group's model rows; a public dataset keeps its runs and rounds.
  const group = useLeaderboardComparison({ benchmarkId: source.id, devUserId: identity.userId, canEdit, enabled: custom, poll: false, candidateIds: params.has("compare") ? [...new Set(requested)].slice(0, MAX_METRICS_RUNS) : null });
  const runList = useQuery({ queryKey: ["analyze-candidates", identity.userId, source, capabilities.isAdmin], queryFn: ({ signal }) => candidates(source, signal, identity.userId, capabilities.isAdmin), enabled: !custom });
  const groupRows = useMemo(() => group.query.data ? rowCandidates(group.query.data) : undefined, [group.query.data]);
  const list = custom ? { data: groupRows, isPending: group.query.isPending, error: group.query.error, refetch: group.query.refetch } : runList;
  const shown = useMemo(() => (list.data ?? []).flatMap((c) => [c, ...(c.children ?? [])]), [list.data]);
  // Rows from pages already read stay selectable after paging away; each fetch replaces its own page,
  // and a source change, edited group or Refresh starts over so dropped rows are not kept.
  const [refreshes, setRefreshes] = useState(0);
  const comparisonKey = JSON.stringify([identity.userId, group.live.freshAfter, group.effectiveGroupId, group.partitionId, group.revision, group.selectedGroup, refreshes]);
  const pagesKey = JSON.stringify([comparisonKey, group.live.sourceVersion]);
  const viewedId = viewed?.key === comparisonKey ? viewed.id : null;
  const viewedReport = useRef<HTMLDivElement>(null);
  // The report renders below the table, often off screen, so each View analysis click brings it into view;
  // its box keeps at least a screen's height while a row is viewed, so that scroll can reach it.
  useEffect(() => { if (viewed) viewedReport.current?.scrollIntoView({ block: "start", behavior: "smooth" }); }, [viewed]);
  const [paged, setPaged] = useState<{ key: string; shown: Candidate[]; pages: ReadonlyMap<number, Candidate[]> }>({ key: "", shown: [], pages: new Map() });
  // A placeholder may keep the table visible, but only current source pages supply comparison evidence.
  const currentPage = !group.query.isPlaceholderData && (!group.live.document || group.live.document.source_version === group.live.sourceVersion);
  if (custom && currentPage && groupRows && group.query.data && (paged.key !== pagesKey || paged.shown !== shown)) {
    const pages = new Map(paged.key === pagesKey ? paged.pages : []);
    pages.set(group.query.data.offset, shown);
    setPaged({ key: pagesKey, shown, pages });
  }
  const flat = custom ? [...new Map([...(paged.key === pagesKey ? paged.pages.values() : []), currentPage ? shown : []].flat().map((c) => [c.id, c] as const)).values()] : shown;
  const selected = params.has("compare") ? requested : (list.data ?? []).slice(0, 1).map((c) => c.id);
  const runId = (c: Candidate) => c.target?.kind === "run_group" ? c.target.groupId : undefined;
  /** The run ids a run candidate names, or every run a model row pools. */
  const runsOf = (c: Candidate) => c.children ? c.children.flatMap((run) => runId(run) ?? []) : runId(c) ? [runId(c)!] : [];
  const analyzeRows = custom && workspace === "analysis";
  const knownRuns = useQuery({ ...runGroupsQuery(identity.userId, source, { limit: 50, offset: 0 }), enabled: false });
  const owners = new Map(custom ? knownRuns.data?.items.map((run) => [run.groupId, run.submittedBy] as const) : []);
  const ownerReads = useQueries({ queries: [...new Set(flat.filter((c) => custom && !capabilities.isAdmin && (analyzeRows ? c.children !== undefined : selected.includes(c.id))).flatMap(runsOf))].filter((id) => !owners.has(id)).map((groupId) => ({
    queryKey: ["run-group", identity.userId, groupId], staleTime: Infinity,
    queryFn: ({ signal }: { signal: AbortSignal }) => fetchRunGroup(groupId, signal),
  })) });
  for (const read of ownerReads) if (read.data) owners.set(read.data.groupId, read.data.submittedBy);
  // A run, or a row of runs, may be launched only by the submitter of every run in it or an admin, as on the run list.
  /** *c* with launch authority from the admin role or its known run submitters. */
  const withOwner = (c: Candidate) => { const runs = runsOf(c); return custom && runs.length ? { ...c, launchable: capabilities.isAdmin || runs.every((id) => owners.get(id) === identity.userId) } : c; };
  const available = flat.filter((c) => selected.includes(c.id)).map(withOwner);
  // Excluded or unavailable runs cannot remain the comparison baseline.
  const requestedBaseline = params.get("baseline") ?? selected[0];
  const baseline = available.some((c) => c.id === requestedBaseline) ? requestedBaseline : available[0]?.id;
  const page = group.query.data;
  const allPagesLoaded = page && paged.key === pagesKey && Array.from({ length: Math.ceil(page.total / page.limit) }, (_, index) => index * page.limit).every((offset) => paged.pages.has(offset));
  const unresolvedSelection = custom && selected.some((id) => !available.some((candidate) => candidate.id === id)) && !allPagesLoaded;
  // Rows ticked on pages not loaded yet still count toward the Metrics cap.
  const selectionCount = unresolvedSelection ? selected.length : available.length;
  const options = useQuery({ queryKey: ["analyze-launch-options", identity.userId], queryFn: ({ signal }) => fetchAnalysisLaunchOptions(signal) });
  const metricsSelectionTooLarge = workspace === "metrics" && available.length > MAX_METRICS_RUNS;
  // Custom GE Analyze shows only the row whose View analysis was clicked; the selection stays Metrics' and Task QA's.
  const chosen = analyzeRows ? flat.filter((c) => c.id === viewedId).map(withOwner)
    : (metricsSelectionTooLarge ? [] : available).sort((a, b) => a.id === baseline ? -1 : b.id === baseline ? 1 : 0);
  useEffect(() => {
    // Remove unavailable saved selections together with their baseline configuration.
    if (!list.data || savedSelection === null || unresolvedSelection) return;
    const ids = available.map((c) => c.id);
    const selectionChanged = params.has("compare") && requested.some((id) => !ids.includes(id));
    const baselineChanged = params.has("baseline") && params.get("baseline") !== baseline;
    if (!selectionChanged && !baselineChanged) return;
    const url = new URL(window.location.href);
    if (selectionChanged) {
      url.searchParams.delete("compare");
      if (ids.length) ids.forEach((id) => url.searchParams.append("compare", id));
      else url.searchParams.set("compare", "");
    }
    if (baseline) url.searchParams.set("baseline", baseline);
    else url.searchParams.delete("baseline");
    if (baselineChanged) url.searchParams.delete("baseline_configuration");
    replaceAnalyzeUrl(`${url.pathname}${url.search}`);
    rememberSelection(storageKey, url.searchParams);
  }, [list.data, params, baseline, available, requested, savedSelection, storageKey, unresolvedSelection]);
  /** The report query for *c* in the open workspace, shared by what is shown and what Task QA reads. */
  const reportQuery = (c: Candidate) => ({
    queryKey: analyzeReportKey(identity.userId, c.target ?? c.id, workspace, { picked: pickedFor(picked, c.id), trialIds: c.trialIds?.join(","), freshAfter: group.live.freshAfter, liveRevision: workspace === "metrics" ? (group.live.document?.metrics[c.id] !== undefined ? group.live.revision : group.live.sourceVersion?.toString()) : null, comparisonScope: comparisonKey }),
    queryFn: async ({ signal }: { signal: AbortSignal }) => {
      const raw = workspace === "metrics" ? group.live.document?.metrics[c.id] : undefined;
      if (raw !== undefined) {
        const metrics = candidateMetrics(c, await snapshotReport(raw, c.id, "round", signal));
        return { newest: undefined, ready: undefined, analyses: [] as Analysis[], metrics, metricsRevision: group.live.revision, comparable: false };
      }
      return report(c, signal, client, identity.userId, { mode: workspace === "metrics" ? "metrics" : "analysis", picked: pickedFor(picked, c.id), freshAfter: group.live.freshAfter, sourceVersion: group.live.sourceVersion });
    },
    enabled: workspace !== "metrics" || group.live.document?.metrics[c.id] !== undefined || group.live.fallbackReady || group.live.metricsReady,
    // Source versions refresh fixed trial sets after regrades; analyses also change when a launch adds one.
    staleTime: workspace === "metrics" && c.trialIds ? Infinity : undefined,
    // A new pick keeps this run's current report on screen until the picked one loads.
    placeholderData: () => client.getQueriesData<ComparisonReport>({ queryKey: analyzeReportKey(identity.userId, c.target ?? c.id, workspace, { trialIds: c.trialIds?.join(","), freshAfter: group.live.freshAfter, comparisonScope: comparisonKey }) })
      .findLast(([, data]) => data !== undefined)?.[1],
    refetchInterval: (query: { state: { data: Awaited<ReturnType<typeof report>> | undefined } }) => query.state.data?.newest?.status === "queued" ? 5000 : false as const,
  });
  const reports = useQueries({ queries: chosen.map(reportQuery) });
  const selectionReports = useQueries({ queries: (analyzeRows ? available : []).map(reportQuery) });
  const handoffReports = analyzeRows ? selectionReports : reports;
  const handoff = custom && !unresolvedSelection && group.query.data && group.effectiveGroupId ? JSON.stringify({
    group_id: group.effectiveGroupId, partition_id: group.query.data.partition_id ?? null,
    revision: group.query.data.revision, candidate_ids: available.map((c) => c.id), baseline_id: baseline ?? "",
    analysis_ids: handoffReports.flatMap((result) => result.data?.ready ? [result.data.ready.analysisId] : []),
  }) : null;
  const handoffTrials = JSON.stringify([...new Set(available.flatMap((c) => c.trialIds ?? []))].sort());
  useEffect(() => {
    if (handoff === null) return;
    void rememberQaAnalyzeSelection(identity.userId, source.id, JSON.parse(handoff), JSON.parse(handoffTrials));
  }, [handoff, handoffTrials, identity.userId, source.id]);
  const histories = useQueries({ queries: chosen.map((c) => ({
    queryKey: ["comparison-history", identity.userId, c.target ?? c.id],
    queryFn: ({ signal }: { signal: AbortSignal }) => fetchAnalyses(c.target!, signal, true),
    enabled: workspace === "analysis" && c.target !== undefined,
  })) });
  const savedComparisons = [...new Map(histories.flatMap((h) => (h.data ?? []).filter((a) => a.targetKind === "comparison").map((a) => [a.analysisId, a] as const))).values()].sort((a, b) => b.createdAt.localeCompare(a.createdAt));
  const launchable = chosen.filter((candidate): candidate is Candidate & { target: AnalysisTarget } => candidate.launchable && candidate.target !== undefined);
  const launch = useMutation({
    mutationFn: async () => {
      const previousId = params.get("previous_analysis");
      const previous = previousId ? await fetchAnalysis(previousId) : null;
      const results = await Promise.allSettled(launchable.map((c) => launchAnalysis(c.target,
        previous && c.target.kind === "run_group" && previous.groupId === c.target.groupId ? undefined : previousId ?? undefined)));
      const failed = results.filter((r) => r.status === "rejected");
      // Each run that launched a new analysis stops pinning its older pick; every other pick stays.
      const relaunched = results.flatMap((r, i) => r.status === "fulfilled" ? [`${launchable[i].id}:`] : []);
      dropPicks((p) => relaunched.some((run) => p.startsWith(run)));
      await client.invalidateQueries({ queryKey: ["analyses", identity.userId] });
      await client.invalidateQueries({ queryKey: ["analyze-metrics", identity.userId] });
      if (failed.length) throw new Error(`${failed.length} analysis launch(es) failed: ${failed.map((r) => String(r.reason)).join("; ")}`);

    },
  });

  const synthesize = useMutation({
    mutationFn: async () => {
      const sources = reports.map((r) => r.data?.ready);
      if (sources.some((s) => !s)) throw new Error("Every selected target needs a ready analysis.");
      const baselineSource = sources[chosen.findIndex((c) => c.id === baseline)];
      if (!baselineSource) throw new Error("Select a baseline.");
      const saved = await launchComparison(sources.map((s) => s!.analysisId), baselineSource.analysisId);
      const url = new URL(window.location.href);
      url.searchParams.set("comparison", saved.analysisId);
      await client.invalidateQueries({ queryKey: ["comparison-history", identity.userId] });
      replaceAnalyzeUrl(`${url.pathname}${url.search}`);
    },
  });

  /** Update shareable selection without remounting the benchmark's prompt editors. */
  function select(ids: string[], base: string | undefined = baseline) {
    const url = new URL(window.location.href);
    url.searchParams.delete("compare");
    ids.forEach((id) => url.searchParams.append("compare", id));
    if (!ids.length) url.searchParams.set("compare", "");
    const nextBase = base && ids.includes(base) ? base : ids[0];
    if (nextBase !== baseline) url.searchParams.delete("baseline_configuration");
    if (nextBase) url.searchParams.set("baseline", nextBase);
    else url.searchParams.delete("baseline");
    replaceAnalyzeUrl(`${url.pathname}${url.search}`);
    rememberSelection(storageKey, url.searchParams);
  }

  /** Show analysis *id* for run *runId*, replacing that run's earlier pick. */
  function pick(runId: string, id: string) {
    const url = new URL(window.location.href);
    const kept = url.searchParams.getAll("analysis").filter((other) => !other.startsWith(`${runId}:`));
    url.searchParams.delete("analysis");
    [...kept, `${runId}:${id}`].forEach((value) => url.searchParams.append("analysis", value));
    router.replace(`${url.pathname}${url.search}`, { scroll: false });
    rememberSelection(storageKey, url.searchParams);
  }

  /** Open the existing prompt editor with this report as explicit follow-up context. */
  function openRecommendations(analysisId: string) {
    const url = new URL(window.location.href);
    url.searchParams.set("previous_analysis", analysisId);
    url.searchParams.set("view", "prompts");
    url.searchParams.delete("group");
    router.replace(`${url.pathname}${url.search}`, { scroll: false });
  }

  /** Remove the analysis picks *drop* matches from the URL and saved selection, unless the page has gone. */
  function dropPicks(drop: (pick: string) => boolean) {
    if (!mounted.current) return;
    const url = new URL(window.location.href);
    const picks = url.searchParams.getAll("analysis");
    if (!picks.some(drop)) return;
    url.searchParams.delete("analysis");
    picks.filter((id) => !drop(id)).forEach((id) => url.searchParams.append("analysis", id));
    router.replace(`${url.pathname}${url.search}${url.hash}`, { scroll: false });
    rememberSelection(storageKey, url.searchParams);
  }

  /** Forget a deleted run analysis and any comparison its delete took with it. */
  function dismissDeletedAnalyses(deletedIds: readonly string[]) {
    dismissDeletedComparison(deletedIds);
    dropPicks((p) => deletedIds.some((id) => p.endsWith(`:${id}`)));
  }

  /** Clear a selected report removed directly or through a dependent comparison. */
  function dismissDeletedComparison(deletedIds: readonly string[]) {
    const url = new URL(window.location.href);
    const selectedId = url.searchParams.get("comparison");
    if (!selectedId || !deletedIds.includes(selectedId)) return;
    url.searchParams.delete("comparison");
    replaceAnalyzeUrl(`${url.pathname}${url.search}${url.hash}`);
  }

  const comparisonId = params.get("comparison");
  const comparison = useQuery({
    queryKey: ["analyses", identity.userId, "comparison", comparisonId],
    queryFn: ({ signal }) => fetchAnalysis(comparisonId!, signal),
    enabled: Boolean(comparisonId),
    refetchInterval: (q) => q.state.data?.status === "queued" ? 5000 : false,
  });
  return <section className="space-y-5 p-4" aria-label="Benchmark analysis">
    <div role="tablist" aria-label="Analyze workspace" className="flex gap-2 border-b border-border-soft">{[["metrics", "Metrics"], ["analysis", "GE Analyze"]].map(([key, label]) => <button key={key} role="tab" aria-selected={workspace === key} onClick={/** Recheck histories when reopening GE Analyze before selecting its reports. */ () => { if (key === "analysis") void client.invalidateQueries({ queryKey: ["analyses", identity.userId, "target"], refetchType: "none" }); setWorkspace(key); setViewed(null); }} className={`border-b-2 px-4 py-3 text-sm ${workspace === key ? "border-accent text-accent" : "border-transparent text-muted"}`}>{label}</button>)}</div>
    <p className="text-sm text-muted">{workspace === "metrics" ? "Measured usage, timings, outcomes and trace behavior load automatically. Compare selected runs below." : "Run GE Analyze to examine retained execution evidence, analyze each task, and produce capability reports, a master summary and recommendations."}</p>
    {workspace === "analysis" && !custom && launchable.length < chosen.length ? <p className="text-sm text-muted">Analysis can be launched for {launchable.length} of {chosen.length} selected runs; shared reports remain available.</p> : null}
    <div className="flex flex-wrap items-center gap-3">
      <input aria-label="Filter runs by task, version, model, harness or date" placeholder="Filter task, version, model or date…" className="rounded border border-border-soft bg-panel px-3 py-2 text-sm" value={filter} onChange={(e) => setFilter(e.target.value)} />
      {workspace === "analysis" && !custom ? <><Button disabled={!launchable.length || launch.isPending || !options.data || options.data.refusal !== null} onClick={() => launch.mutate()}>{launch.isPending ? "Launching…" : `Run GE Analyze (${launchable.length})`}</Button>
      <Button disabled={chosen.length < 2 || chosen.length > 20 || reports.some((r) => !r.data?.ready || !r.data?.comparable) || synthesize.isPending || options.data?.refusal !== null} onClick={() => synthesize.mutate()}>Compare GE Analyze reports</Button></> : null}
      {source.kind === "custom" && workspace === "metrics" ? <ExportControl chosen={chosen} filter={filter} userId={identity.userId} /> : null}
      <Button variant="ghost" onClick={/** Refresh histories before recomputing report metrics. */ async () => { setRefreshes((n) => n + 1); void list.refetch(); void client.invalidateQueries({ queryKey: ["indexed-observability", identity.userId] }); await client.invalidateQueries({ queryKey: ["analyses", identity.userId] }); void client.invalidateQueries({ queryKey: ["analyze-metrics", identity.userId] }); }}>Refresh</Button>
    </div>
    {comparisonId ? <div className="rounded border border-border-soft p-3">
      <Link className="text-accent underline" href={`/benchmarks/analyses/${comparisonId}`}>Comparison synthesis · {comparison.data?.status ?? "loading"}</Link>
      {comparison.data?.error ? <p role="alert">{comparison.data.error}</p> : null}
      {comparison.error ? <p role="alert">{comparison.error.message}</p> : null}
      <p className="text-xs text-muted">This saved comparison keeps its original source reports and baseline. Selection changes above do not alter it.</p>
    </div> : null}
    {workspace === "analysis" && savedComparisons.length ? <details><summary>Saved comparisons ({savedComparisons.length})</summary><ul>{savedComparisons.map((a) => <li key={a.analysisId} className="flex flex-wrap items-center gap-2"><Link className="text-accent underline" href={`/benchmarks/analyses/${a.analysisId}`}>{new Date(a.createdAt).toLocaleString()} · {a.status} · {a.analysisId.slice(0, 8)}</Link><AnalysisDeleteMenu analysis={a} onDeleted={dismissDeletedComparison} /></li>)}</ul></details> : null}
    {options.data?.refusal ? <p className="text-sm text-muted">Analysis launch: {options.data.refusal.replaceAll("_", " ")}. Existing reports remain readable.</p> : null}
    {custom ? group.settings : null}
    {custom && group.query.data ? <ComparisonScope data={group.query.data} partitionId={group.partitionId} effectiveGroupId={group.effectiveGroupId} chooseComparison={group.chooseComparison} /> : null}
    {list.isPending ? <p>{custom ? "Loading model rows…" : "Loading runs…"}</p> : null}
    {list.error || launch.error || synthesize.error ? <p role="alert">{list.error?.message ?? launch.error?.message ?? synthesize.error?.message}</p> : null}
    {list.data?.length === 0 ? <p>{custom ? "No graded attempts in this group yet." : "No fully completed, graded runs available to compare yet."}</p> : null}
    {custom && workspace === "metrics" && group.live.document && chosen.some((candidate) => group.live.document?.metrics[candidate.id] === undefined) ? <p className="text-xs text-muted">Selected rows outside this synced page load Metrics separately.</p> : null}
    {unresolvedSelection ? <p role="status">Load the remaining pages to resolve selected rows before updating the Task QA selection.</p> : null}
    {metricsSelectionTooLarge ? <p role="alert" className="text-sm text-err">Select {MAX_METRICS_RUNS} or fewer to load Metrics. Your {available.length} selections are kept below; remove some to continue.</p> : null}
    {custom ? <ModelRowSelector analyze={analyzeRows} viewing={viewedId} onView={(id) => setViewed({ id, key: comparisonKey })} onLaunched={/** Load the launched history before recomputing row reports. */ async () => { await client.invalidateQueries({ queryKey: ["analyses", identity.userId, "target"] }); void client.invalidateQueries({ queryKey: ["analyze-metrics", identity.userId] }); }} picks={Object.fromEntries(flat.map((c) => [c.id, pickedFor(picked, c.id)]))} onPick={(id, analysisId) => { setViewed({ id, key: comparisonKey }); pick(id, analysisId); }} launchable={new Set((analyzeRows ? flat.filter((c) => c.children !== undefined).map(withOwner) : available).filter((c) => c.launchable).map((c) => c.id))} rows={list.data ?? []} selected={selected} selectedCount={selectionCount} baseline={baseline} filter={filter} select={select} limit={workspace === "metrics" ? MAX_METRICS_RUNS : undefined} />
      : null}
    {custom && group.query.data ? <RowPages page={group.query.data} offset={group.offset} setOffset={group.setOffset} /> : null}
    {custom ? null : <RunSelector items={list.data ?? []} selected={selected} selectedCount={selectionCount} baseline={baseline} filter={filter} select={select} limit={workspace === "metrics" ? MAX_METRICS_RUNS : undefined} />}
    {workspace === "metrics" ? <MetricsWorkspace chosen={chosen} reports={reports} baseline={baseline} /> : null}
    {workspace === "analysis" ? <div ref={viewedReport} className={`scroll-mt-24 ${viewedId ? "min-h-screen" : ""}`}><AnalysisWorkspace chosen={chosen} reports={reports} hasPrompts={hasPrompts} openRecommendations={openRecommendations} pick={pick} listsOpen={listsOpen} setListOpen={(id, open) => setListsOpen((prev) => { const next = new Set(prev); if (open) next.add(id); else next.delete(id); return next; })} onDeleted={dismissDeletedAnalyses} /></div> : null}
  </section>;
}
