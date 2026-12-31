"use client";

import { hashKey, useInfiniteQuery, useMutation, useQueries, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { useZeroLeaderboardEvidence } from "@/lib/zero-leaderboard-evidence";
import { hiddenResult, pageReadResult, useLeaderboardRestEnabled, useReadRefusedAgain, useRestFollowsStoredRow, useZeroLeaderboardPage } from "@/lib/zero-leaderboard-page";
import { isQueryAccessRefused, isQueryScopeAccessRefused, maskRefusedQueryResult, useObserveQueryRefusals, useQueryScopeAccessRefused } from "@/lib/zero-revocation-gate";
import { BUILDING_PAGE } from "@/data/custom-benchmark-leaderboard";
import { CustomBenchmarkRequestError } from "@/data/custom-benchmarks-client";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { CreditRefusalText } from "@/components/credit-refusal-text";
import { GEAnalysisResults, type AnalysisFilePanelState } from "@/components/ge-analysis-results";
import { AnalyzeBoard, boardNotFound, refusal, rowsBuild, useAnalyzeBoardStatus } from "@/components/analyze-board/analyze-board";
import { CardChoices } from "@/components/analyze-board/card-choices";
import { boardRowId, distinguish } from "@/components/analyze-board/board-model";
import { GroupingControl, ModelGroupControls, modelDefinitionSubject, useGroupingChoice, useModelGroupSummary } from "@/components/leaderboard-model-groups";
import { GROUPING_ROWS } from "@/lib/leaderboard-grouping";
import { fetchEveryModelGroup, modelGroupKey, modelGroupScopes, type ModelGroupPage } from "@/data/leaderboard-model-groups";
import { analyzeBoardKey, boardSourceKey, type BoardConfiguration, type BoardSource } from "@/data/analyze-board";
import { buildExport } from "@/data/analysis-export";
import { DEFAULT_PASS_LINE, parsePassLine } from "@/data/analysis-stats";
import { zipStore } from "@/data/zip";
import { boundedMap, fetchTrialSetObservability } from "@/data/run-observability";
import { exportRead } from "@/data/export-reads";
import { runTracesQuery } from "@/data/run-traces-query";
import { ANALYSIS_TONE, AnalyzeControl } from "@/components/analyze-control";
import { PickYourOwnLink } from "@/components/pick-your-own-link";
import { FourRowScroll } from "@/components/four-row-scroll";
import { Chip } from "@/components/ui/chip";
import { Button, buttonVariants } from "@/components/ui/button";
import { analysisCursor, analyzedTarget, benchmarkAnalysesKey, fetchAnalyses, fetchAnalysis, fetchBenchmarkAnalyses, launchAnalysis, launchComparison, type Analysis, type AnalysisTarget } from "@/data/analyses-client";
import type { DatasetLeaderboardPage } from "@/data/dataset-client";
import { useDatasetLeaderboardSnapshot } from "@/data/hooks";
import { fetchRunGroups, type RunGroup, type BenchmarkSource } from "@/data/run-groups-client";
import { analyzeReportKey } from "@/lib/comparison-query-keys";
import { ComparisonScope, useLeaderboardComparison } from "@/components/leaderboard-group-bar";
import type { BenchmarkLeaderboardPage, BenchmarkLeaderboardRow } from "@/data/custom-benchmark-leaderboard";
import { configurationName, type MetricsReport } from "@/data/observability";
import { WorthAnalyzing } from "@/components/analyze-board/worth-analyzing";
import { AnalyzeIssues } from "@/components/analyze-issues";
import { ComparisonVerdicts } from "@/components/measured-verdicts";
import { useIdentity } from "@/lib/identity";
import { useZeroListChange, useZeroReadRevokedAt } from "@/lib/zero-reads";
import { useMarkContent } from "@/lib/page-reads";
import { AnalysisDeleteMenu } from "./analysis-delete";
import { displayModelName } from "@/lib/self-hosted";
import { modelOrFallback } from "@/lib/team-run";
import { replaceUrl } from "@/lib/url-view";
import { deferQaAnalyzeSelection, rememberQaAnalyzeSelection, trialsForRows } from "@/data/task-qa-analyze";
import { analysesQuery, analysisQuery, launchOptionsQuery } from "@/data/analysis-queries";
import { useAnalyzeRunOwnership } from "@/data/analyze-run-ownership";
import { ANALYZE_NAME, SITE_SHORT_NAME } from "@/lib/site";
import { effortLabel, PROVIDER_DEFAULT } from "@/lib/effort-label";

/** A saved run selects its whole row in Metrics. Keep the first distinct rows up to the board's lineup limit. */
function boardRows(ids: readonly string[]) {
  return [...new Set(ids.map(id => id.replace(/\/run:.*$/, "")))].slice(0, BOARD_LINEUP);
}

/** Standard comparison reads run when grouping applies and Model groups is neither deciding nor shown. */
export function standardComparisonEnabled(followsGrouping: boolean, modelDeciding: boolean, modelRows: boolean) {
  return followsGrouping && !modelDeciding && !modelRows;
}

// Metrics is the stored Analyze board on both kinds, which compares up to this many run groups.
const BOARD_LINEUP = 20;
// Page size for benchmark-wide analysis history; +1 lookahead stays within list_analyses's 50-row batch.
const BENCHMARK_ANALYSES_PAGE = 25;
// A public board's lineup is `lineup`: GE Analyze there picks runs in `compare`, not run groups.
// A model setup's board keeps its own lineup of model groups, `model_lineup`, on benchmarks and datasets alike.
const SELECTION_FIELDS = ["compare", "lineup", "model_lineup", "baseline", "analysis"] as const;

interface Candidate {
  id: string;
  launchable: boolean;
  /** The run, round or jobs GE Analyze reads. */
  target?: AnalysisTarget;
  /** The exact trials whose metrics are shown, when narrower than the whole target. */
  trialIds?: string[];
  /** The model row these metrics are compared under, ahead of each run's own settings. */
  comparison?: Record<string, unknown>;
  /** The effort to show for that row; `comparison` keeps the request it is matched on. */
  effort?: string;
  /** A model row's contributing runs, each selectable on its own. */
  children?: Candidate[];
  /** A saved model group's name, on a Model groups row. */
  groupName?: string;
  /** The row's trials are still being read, so it has no report or launch yet. */
  loading?: boolean;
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

/** Read completed run groups with their recorded task and configuration labels. */
async function runGroupCandidates(source: BenchmarkSource, signal: AbortSignal, userId: string, isAdmin: boolean): Promise<Candidate[]> {
  const rows: Candidate[] = [];
  let offset = 0;
  for (;;) {
    const page = await fetchRunGroups(source, { limit: 200, offset }, signal);
    rows.push(...page.items.filter(completedGroup).map((g) => {
      const tasks = g.children.map(taskLabel);
      const configurationLabel = g.targets.map((t) => [modelOrFallback(t.harness, displayModelName(t.modelName), "unresolved model"), t.modelProvider ?? "unknown provider", `${t.harness}@${t.harnessVersion ?? "unresolved version"}`, t.reasoningEffort ?? "default effort"].filter(Boolean).join(" · ")).join("; ");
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
  return rows;
}

/** Map published dataset rounds with registry ids into selectable Analyze candidates. */
function roundCandidates(page: DatasetLeaderboardPage | null | undefined): Candidate[] {
  return (page?.items ?? []).flatMap((r) => {
    const label = `${configurationName({ model: r.configuration.modelName, harness: r.configuration.harness, harness_version: r.configuration.harnessVersion, reasoning_effort: effortLabel(r.configuration) })} · Round ${r.roundNumber}`;
    return r.roundId ? [{
      id: r.roundId, launchable: true, target: { kind: "round" as const, roundId: r.roundId },
      label, configurationLabel: label, groupingKey: r.roundId, tasks: [], completion: `${r.taskCount} completed tasks`,
      date: r.completedAt, configuration: r.configuration,
    }] : [];
  });
}

/** Read a Model groups lineup id saved before rows carried their group's id (`group:c` plus a prefix of
 *  that id without dashes, the board key `_config_keys` writes) as the one saved group it names. */
function savedGroupRowId(id: string, rows: readonly string[]) {
  const prefix = /^group:c([0-9a-f]{8,})$/.exec(id)?.[1];
  if (!prefix) return id;
  const named = rows.filter((row) => row.replace(/^group:/, "").replaceAll("-", "").startsWith(prefix));
  return named.length === 1 ? named[0] : id;
}

/** Resolve a Model lineup against the entire setup before requesting trial details. */
function modelPicks(page: ModelGroupPage, params: URLSearchParams) {
  const { field, rowId } = GROUPING_ROWS.models;
  if (!params.has(field)) {
    const first = page.items.find(row => row.evidence_count ?? row.evidence.length);
    return first ? [rowId(first.model_group_id)] : [];
  }
  const ids = page.items.map(row => rowId(row.model_group_id));
  return boardRows(params.getAll(field).filter(Boolean).map(id => savedGroupRowId(id, ids)));
}

/** *named* as the baseline of the ticked *ids* when it is one of them, else *fallback*. */
function baselineOf(named: string | null | undefined, ids: readonly string[], fallback: string | undefined) {
  return named && ids.includes(named) ? named : fallback;
}

/** One candidate per model row of the selected leaderboard group (or per saved model group), each holding the runs it pools.
 *  Evidence the leaderboard marks `included: false` stays in on purpose: Analyze pools every graded
 *  attempt, not only complete rounds (the principal's call, okf/datasets/custom-benchmarks.md). */
export function rowCandidates(source: { grouping: "standard"; page: BenchmarkLeaderboardPage } | { grouping: "models"; page: ModelGroupPage }): Candidate[] {
  const { page } = source;
  // A Model groups page lists every group in `items`; its unfinished ones repeat in `incomplete`.
  const listed: { row: BenchmarkLeaderboardRow; group?: { id: string; key: string; name: string } }[] = source.grouping === "models"
    ? source.page.items.map((row) => ({ row, group: { id: GROUPING_ROWS.models.rowId(row.model_group_id), key: row.model_group_id, name: row.model_group_name } }))
    : [...source.page.items, ...source.page.incomplete].map((row) => ({ row }));
  const rows = listed.map(({ row, group }) => {
    const c = row.configuration;
    return { row, group, effort: effortLabel(c), comparison: { model: c.modelName, model_provider: c.modelProvider, reasoning_effort: c.reasoningEffort, harness: c.harness, harness_version: c.harnessVersion } };
  });
  // Rows are keyed by provider and by whether the level was asked for, so a name two rows share gains what tells them apart.
  const named = distinguish(rows, ({ comparison, effort }) => configurationName(comparison, effort), [
    ({ comparison }) => comparison.model_provider,
    ({ comparison }) => (comparison.reasoning_effort === PROVIDER_DEFAULT ? "not requested" : "requested"),
  ]);
  // Runs are counted across the whole group only when this page holds every row; otherwise no row claims a whole run.
  const wholeGroup = page.offset === 0 && page.items.length >= page.total;
  const rowsPerRun = new Map<string, number>();
  for (const { row } of rows) for (const id of new Set(row.evidence.map((item) => item.group_id))) rowsPerRun.set(id, (rowsPerRun.get(id) ?? 0) + 1);
  return rows.map(({ row, group, comparison, effort }, index) => {
    const label = group ? group.name : named.get(rows[index])!;
    const id = group?.id ?? GROUPING_ROWS.standard.rowId(row.configuration_id);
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
      id: `${id}/run:${groupId}`, launchable: false, target: { kind: "run_group", groupId }, trialIds: evidence.map((item) => item.trial_id), comparison, effort,
      label: `${label} · run ${groupId.slice(0, 8)}`, configurationLabel: label, groupingKey: groupId,
      tasks: [...new Set(evidence.map((item) => item.task_name))], completion: `${evidence.length} graded attempts`, date: "", configuration: null,
    }));
    return {
      id, launchable: false, target, trialIds: row.evidence.map((item) => item.trial_id), comparison, effort, children, ...(group ? { groupName: group.name } : {}),
      label, configurationLabel: label, groupingKey: group?.key ?? row.configuration_id, tasks: [...new Set(row.evidence.map((item) => item.task_name))],
      completion: `${row.evidence_count ?? row.evidence.length} graded attempts · ${row.covered_tasks}/${row.task_count} tasks`, date: "",
      configuration: { configurationId: row.configuration_id, originalConfigurations: row.original_configurations },
    };
  });
}

interface ComparisonReport {
  newest?: Analysis;
  ready?: Analysis;
  analyses: Analysis[];
  comparable: boolean;
}

/** A target's GE Analyze reports: the *picked* one when it is a ready one of this target, else the
    newest ready, and whether it carries metrics a comparison can use. */
async function report(candidate: Candidate, client: QueryClient, userId: string | null, picked?: string): Promise<ComparisonReport> {
  const target = candidate.target;
  if (!target) return { newest: undefined, ready: undefined, analyses: [] as Analysis[], comparable: false };
  const analyses = (await client.fetchQuery(analysesQuery(userId ?? undefined, target))).filter((a) => analyzedTarget(a, target) && a.agent != null && a.targetKind !== "comparison" && a.producer.startsWith("run-analysis@"));
  const ready = analyses.find((a) => a.status === "ready" && a.analysisId === picked) ?? analyses.find((a) => a.status === "ready");
  const detail = ready ? await client.fetchQuery(analysisQuery(userId ?? undefined, ready.analysisId)) : null;
  const hasMetrics = detail?.files.some((file) => file.path === "metrics.json") ?? false;
  return { newest: analyses[0], ready, analyses, comparable: hasMetrics && analyses[0]?.status !== "queued" };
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

const PANEL = "@container surface-card min-h-0 min-w-0 overflow-clip";
const SUMMARY = "cursor-pointer border-b border-transparent bg-elev/65 px-4 py-2.5 text-sm font-semibold tabular-nums text-text marker:text-muted hover:bg-elev focus-visible:-outline-offset-2 group-open:border-border-soft";
const TABLE = [
  "w-full text-left text-sm [&_th]:px-4 [&_th]:py-2 [&_th]:text-xs [&_th]:font-medium [&_th]:text-muted",
  "@3xl:[&_td]:px-4 @3xl:[&_td]:py-2 @max-3xl:block @max-3xl:[&_tbody]:block",
  "@max-3xl:[&_tbody_tr]:grid @max-3xl:[&_tbody_tr]:grid-cols-2 @max-3xl:[&_tbody_tr]:items-center",
  "@max-3xl:[&_tbody_tr]:gap-2 @max-3xl:[&_tbody_tr]:px-4 @max-3xl:[&_tbody_tr]:py-3",
  "@max-3xl:[&_td]:min-w-0 @max-3xl:[&_td]:max-w-full @max-3xl:[&_td]:whitespace-normal",
].join(" ");
const HEAD = "sticky top-0 z-10 bg-elev @max-3xl:sr-only";
const MEASURE = "whitespace-nowrap font-mono text-xs tabular-nums text-muted";

/** Keep the visible field name beside a stacked value while its table header stays available to screen readers. */
function column(name: string) {
  return {
    name,
    label: <span aria-hidden className="block font-sans text-[11px] font-medium text-muted @3xl:hidden">{name}</span>,
  };
}

const fields = {
  tasks: column("Tasks / versions"),
  configuration: column("Configuration"),
  completed: column("Completed"),
  date: column("Date"),
  analysis: column("Analysis"),
  model: column("Model"),
  harness: column("Harness / version"),
  reasoning: column("Reasoning"),
  graded: column("Graded"),
  started: column("Started"),
  target: column("Target"),
  plugin: column("Plugin"),
  status: column("Status"),
  tokens: column("Tokens in"),
};

/** Render run selection and baseline controls without owning their URL state. */
function RunSelector({ items, selected, standing, selectedCount, baseline, filter, select }: {
  items: Candidate[];
  selected: string[];
  standing: () => string[];
  selectedCount: number;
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
  /** Tick or untick *ids* among the runs ticked now, which may be ahead of the drawn ticks. */
  function tick(ids: string[], on: boolean) {
    const now = standing();
    select(on ? [...new Set([...now, ...ids])] : now.filter((id) => !ids.includes(id)));
  }
  /** Keep individual round selection and baseline controls available inside each batch. */
  function roundRow(c: Candidate) {
    // Review (PR 4653): the radio stays disabled until its tick is drawn, when a click changes nothing.
    // Enabling it sooner needs a second copy of the selection; an unticked run's radio does nothing.
    return <tr key={c.id} className="border-t border-border-soft">
        <td><input type="checkbox" aria-label={`Select ${c.tasks.join("; ") || c.label} (${c.id})`} checked={selected.includes(c.id)} onChange={(e) => tick([c.id], e.target.checked)} /> <span aria-hidden className="@3xl:hidden">Select</span></td>
        <td><input type="radio" name="analysis-baseline" aria-label={`Baseline ${c.tasks.join("; ") || c.label} (${c.id})`} checked={baseline === c.id} disabled={!selected.includes(c.id)} onChange={() => { const now = standing(); if (now.includes(c.id)) select(now, c.id); }} /> <span aria-hidden className="@3xl:hidden">Baseline</span></td>
        <td className="col-span-full @3xl:min-w-52 @3xl:max-w-sm [overflow-wrap:anywhere]">{fields.tasks.label}{c.tasks.slice(0, 2).map((task, index) => <div key={index}>{task}</div>)}{c.tasks.length > 2 ? <details className="text-xs text-muted"><summary>{c.tasks.length - 2} more tasks</summary>{c.tasks.slice(2).map((task, index) => <div key={index}>{task}</div>)}</details> : null}{!c.tasks.length ? "Completed public round" : null}</td>
        <td className="col-span-full @3xl:max-w-xl [overflow-wrap:anywhere]">{fields.configuration.label}<div className="break-words">{c.configurationLabel}</div><details className="text-xs text-muted"><summary>Configuration and identifiers</summary><pre className="overflow-auto">{JSON.stringify({ id: c.id, configuration: c.configuration }, null, 2)}</pre></details></td>
        <td className={MEASURE}>{fields.completed.label}{c.completion}</td>
        <td className={MEASURE}>{fields.date.label}<time dateTime={c.date}>{new Date(c.date).toLocaleDateString()}<span className="block text-xs text-muted">{new Date(c.date).toLocaleTimeString()}</span></time></td>
        <td className="col-span-full text-right">{fields.analysis.label}{selected.includes(c.id) && c.target ? <AnalyzeControl target={c.target} launchable={c.launchable} /> : "Select to view"}</td>
      </tr>;
  }
  const matching = [...batches.values()].filter((batch) => filter.toLowerCase().trim().split(/\s+/).every((term) => batch.some((c) => `${c.label} ${c.tasks.join(" ")} ${c.date}`.toLowerCase().includes(term))));
  return <details className={`group ${PANEL}`}>
    <summary className={SUMMARY}>Choose runs and baseline · {selectedCount} selected</summary>
    <p className="px-4 py-2.5 text-xs text-muted">Only completed, graded rounds are shown. Matching model, harness, configuration and task versions share one row. Expand rounds to choose a baseline or individual rounds.</p>
    <FourRowScroll label="Runs"><table className={TABLE}>
    <thead className={HEAD}><tr><th>Select</th><th>Baseline</th><th>{fields.tasks.name}</th><th>{fields.configuration.name}</th><th>{fields.completed.name}</th><th>{fields.date.name}</th><th className="text-right">{fields.analysis.name}</th></tr></thead>
    <tbody>{matching.map((batch) => {
      if (batch.length === 1) return roundRow(batch[0]);
      const first = batch[0], ids = batch.map((c) => c.id);
      const count = ids.filter((id) => selected.includes(id)).length;
      return <tr key={first.groupingKey} className="border-t border-border-soft"><td colSpan={7} className="col-span-full">
        <div className="flex items-start gap-4 [overflow-wrap:anywhere]">
          <input type="checkbox" aria-label={`Select all ${batch.length} rounds of ${first.label}`} aria-checked={count > 0 && count < ids.length ? "mixed" : count === ids.length} ref={(node) => { if (node) node.indeterminate = count > 0 && count < ids.length; }} checked={count === ids.length} onChange={(event) => tick(ids, event.target.checked)} />
          <div className="min-w-0 flex-1"><div>{fields.configuration.label}{first.configurationLabel}</div><div className="text-xs text-muted">{fields.tasks.label}{first.tasks.slice(0, 2).join("; ")}{first.tasks.length > 2 ? ` · +${first.tasks.length - 2} tasks` : ""}</div>
            <details className="mt-2"><summary className="cursor-pointer font-mono text-xs tabular-nums">{batch.length} rounds</summary><p className="py-2 font-mono text-xs tabular-nums text-muted">{count} selected{baseline && ids.includes(baseline) ? ` · Baseline: ${new Date(batch.find((c) => c.id === baseline)!.date).toLocaleString()}` : ""}</p><table className="w-full text-left text-sm @max-3xl:block"><tbody>{batch.map(roundRow)}</tbody></table></details>
          </div>
        </div>
      </td></tr>;
    })}</tbody>
    </table></FourRowScroll>
  </details>;

}

/** One row per model and reasoning setting of the selected group, each carrying its own GE Analyze
 *  status, report and launch with nothing to select. */
function ModelRowSelector({ rows, groups = false, filter, launchable, viewing, onView, onLaunched, picks = {}, onPick }: {
  rows: Candidate[];
  /** Whether the rows are saved model groups rather than a leaderboard group's model rows. */
  groups?: boolean;
  /** Rows and runs whose every run the viewer submitted, or any for an admin. */
  launchable: ReadonlySet<string>;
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
  filter: string;
}) {
  const terms = filter.toLowerCase().trim().split(/\s+/).filter(Boolean);
  const matching = rows.filter((row) => terms.every((term) => `${row.label} ${row.tasks.join(" ")}`.toLowerCase().includes(term)));
  /** The model, harness, reasoning and graded cells a row shows. */
  function settings(row: Candidate) {
    return <>
      <td className="col-span-full [overflow-wrap:anywhere]">{fields.model.label}{row.groupName ? <span className="block font-medium">{row.groupName}</span> : null}{String(displayModelName(row.comparison?.model) ?? "")}<span className="block text-xs text-muted">{String(row.comparison?.model_provider ?? "")}</span></td>
      <td className="[overflow-wrap:anywhere]">{fields.harness.label}{String(row.comparison?.harness ?? "")} / {String(row.comparison?.harness_version ?? "")}</td>
      <td>{fields.reasoning.label}{row.effort ?? String(row.comparison?.reasoning_effort ?? "")}</td>
      <td className={`col-span-full ${MEASURE}`}>{fields.graded.label}{row.completion}</td>
    </>;
  }
  return <div className={PANEL}>
    <p className="border-b border-border-soft bg-elev/65 px-4 py-2.5 text-xs text-muted">{groups ? "Rows follow the saved model groups: one per group." : "Rows follow the selected leaderboard group: one per model and reasoning setting."} {ANALYZE_NAME} reads every graded attempt a row pools.</p>
    <FourRowScroll label="Model rows"><table aria-label="Model rows" className={TABLE}>
      <thead className={HEAD}><tr><th>{fields.model.name}</th><th>{fields.harness.name}</th><th>{fields.reasoning.name}</th><th>{fields.graded.name}</th><th className="text-right">{fields.analysis.name}</th></tr></thead>
      <tbody>{matching.map((row) => <tr key={row.id} aria-current={row.id === viewing ? "true" : undefined} className={`border-t border-border-soft ${row.id === viewing ? "bg-elev" : ""}`}>
        {settings(row)}
        <td className="col-span-full text-right">{fields.analysis.label}{row.loading ? <span className="text-muted">Loading…</span> : null}{row.target ? <AnalyzeControl target={row.target} launchable={launchable.has(row.id)} onView={() => onView?.(row.id)} onLaunched={onLaunched} picked={picks[row.id]} onPick={(analysisId) => onPick?.(row.id, analysisId)} /> : null}</td>
      </tr>)}</tbody>
    </table></FourRowScroll>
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

/** The analysis a `run:analysis` pick in *picks* shows for *runId*, if one names that run. */
function pickedFor(picks: readonly string[], runId: string): string | undefined {
  return picks.find((p) => p.startsWith(`${runId}:`))?.slice(runId.length + 1);
}

/** Thousands of tokens, or a dash when the run reported none. */
function tokensIn(a: Analysis): string {
  return a.tokens == null ? "—" : `${Math.round(a.tokens.input / 1000).toLocaleString()}k`;
}

/** Human label for a benchmark history row's target kind. */
function targetKindLabel(kind: Analysis["targetKind"]): string {
  if (kind === "round") return "Round";
  if (kind === "run_group") return "Run group";
  return "Jobs";
}

/** All round, run-group and jobs analyses of this benchmark, newest first, with button-styled links and no count. */
function BenchmarkAnalysesList({ source, userId, onDeleted }: {
  source: BenchmarkSource;
  userId: string | undefined;
  onDeleted: (ids: readonly string[]) => void;
}) {
  const [open, setOpen] = useState(false);
  const client = useQueryClient();
  const queryKey = benchmarkAnalysesKey(userId, source);
  const key = hashKey(queryKey);
  const subjects = useMemo(/** Follow reports by this viewer and other benchmark authors. */ () =>
    [liveSubject.user(userId), liveSubject.benchmarkAnalyses(source.id)].filter((s): s is string => !!s), [userId, source.id]);
  const enabled = useLeaderboardRestEnabled({ key, scope: key, subject: subjects, enabled: open, eligible: true, hasRow: false });
  const query = useInfiniteQuery({
    queryKey,
    initialPageParam: undefined as string | undefined,
    queryFn: /** Fetch one extra report to detect another page. */ ({ pageParam, signal }) => fetchBenchmarkAnalyses(source, { limit: BENCHMARK_ANALYSES_PAGE + 1, cursor: pageParam }, signal),
    getNextPageParam: /** Resume after the last displayed report. */ (lastPage) => lastPage.length > BENCHMARK_ANALYSES_PAGE ? analysisCursor(lastPage[BENCHMARK_ANALYSES_PAGE - 1]) : undefined,
    enabled,
  });
  const history = maskRefusedQueryResult(client, queryKey, query);
  const analyses = useMemo(/** Keep the first occurrence across page boundaries. */ () => {
    const seen = new Set<string>();
    const items: Analysis[] = [];
    for (const page of history.data?.pages ?? []) {
      for (const entry of page.slice(0, BENCHMARK_ANALYSES_PAGE)) {
        if (seen.has(entry.analysisId)) continue;
        seen.add(entry.analysisId);
        items.push(entry);
      }
    }
    return items;
  }, [history.data]);
  useLiveSubjects([
    ...subjects,
    ...analyses.filter((entry) => entry.status === "queued").map((entry) => liveSubject.analysis(entry.analysisId)),
  ], queryKey);
  return <details className={`group ${PANEL}`} onToggle={/** Read history only while expanded. */ (event) => setOpen(event.currentTarget.open)}>
    <summary className={SUMMARY}>All analyses of this benchmark</summary>
    {history.error ? <p role="alert" className="px-4 py-2 text-sm text-err [overflow-wrap:anywhere]">{history.error.message}</p> : null}
    {open && history.isPending ? <p role="status" className="px-4 py-2 text-sm text-muted">Loading analyses…</p> : null}
    {open && history.isSuccess && history.data && !analyses.length ? <p className="px-4 py-2 text-sm text-warn">No analyses yet.</p> : null}
    {open && analyses.length > 0 ? <div className="overflow-x-auto"><table className={TABLE}>
      <thead className={HEAD}><tr><th>{fields.started.name}</th><th>{fields.target.name}</th><th>{fields.plugin.name}</th><th>{fields.model.name}</th><th>{fields.status.name}</th><th /></tr></thead>
      <tbody>{analyses.map((a) => <tr key={a.analysisId} className="border-t border-border-soft">
        <td className={`col-span-full ${MEASURE}`}>{fields.started.label}<time dateTime={a.createdAt}>{new Date(a.createdAt).toLocaleString()}</time></td>
        <td className="whitespace-nowrap">{fields.target.label}{targetKindLabel(a.targetKind)}</td>
        <td className="whitespace-nowrap">{fields.plugin.label}{a.producer.replace("run-analysis@", "v")}</td>
        <td className="col-span-full [overflow-wrap:anywhere]">{fields.model.label}{displayModelName(a.model ?? a.agent ?? "")}</td>
        <td>{fields.status.label}<Chip tone={ANALYSIS_TONE[a.status]}>{a.status}</Chip></td>
        <td className="text-right">
          <span className="inline-flex flex-wrap items-center justify-end gap-2">
            <Link className={buttonVariants({ size: "sm" })} href={`/benchmarks/analyses/${a.analysisId}`}>Open</Link>
            <span className="min-w-8"><AnalysisDeleteMenu analysis={a} onDeleted={onDeleted} /></span>
          </span>
        </td>
      </tr>)}</tbody>
    </table></div> : null}
    {open && history.data && history.hasNextPage ? <div className="border-t border-border-soft px-4 py-2"><Button size="sm" disabled={history.isFetchingNextPage} onClick={/** Append the next page of reports. */ () => void history.fetchNextPage()}>{history.isFetchingNextPage ? "Loading…" : "Load more"}</Button></div> : null}
  </details>;
}

/** Every analysis of one run: choose the one shown, open it, or delete it. */
function AnalysisList({ analyses, shown, pick, open, setOpen, onDeleted }: { analyses: readonly Analysis[]; shown: string | undefined; pick: (id: string) => void; open: boolean; setOpen: (open: boolean) => void; onDeleted: (ids: readonly string[]) => void }) {
  if (!analyses.length) return null;
  const ids = analyses.map((a) => a.analysisId);
  return <details open={open} onToggle={(e) => setOpen(e.currentTarget.open)} className={`group ${PANEL}`}>
    <summary className={SUMMARY}>All analyses of this run · {analyses.length}</summary>
    <div className="overflow-x-auto"><table className={TABLE}>
      <thead className={HEAD}><tr><th>Shown</th><th>{fields.started.name}</th><th>{fields.plugin.name}</th><th>{fields.model.name}</th><th>{fields.tokens.name}</th><th>{fields.status.name}</th><th /></tr></thead>
      <tbody>{analyses.map((a) => <tr key={a.analysisId} className="border-t border-border-soft">
        <td className="col-span-full"><input type="radio" name={`analysis-shown-${ids[0]}`} aria-label={`Show the analysis from ${new Date(a.createdAt).toLocaleString()}`} checked={a.analysisId === shown} disabled={a.status !== "ready"} onChange={() => pick(a.analysisId)} /> <span aria-hidden className="@3xl:hidden">Shown</span></td>
        <td className={`col-span-full ${MEASURE}`}>{fields.started.label}<time dateTime={a.createdAt}>{new Date(a.createdAt).toLocaleString()}</time>{a.analysisId === shown ? <span className="ml-2 font-sans font-semibold text-text">Viewing</span> : null}</td>
        <td className="whitespace-nowrap">{fields.plugin.label}{a.producer.replace("run-analysis@", "v")}</td>
        <td className="col-span-full [overflow-wrap:anywhere]">{fields.model.label}{displayModelName(a.model ?? a.agent ?? "")}</td>
        <td className={`col-span-full ${MEASURE}`}>{fields.tokens.label}{tokensIn(a)}</td>
        <td>{fields.status.label}<Chip tone={ANALYSIS_TONE[a.status]}>{a.status}</Chip></td>
        <td className="text-right">
          <span className="inline-flex flex-wrap items-center justify-end gap-2">
            <Link className={buttonVariants({ size: "sm" })} href={`/benchmarks/analyses/${a.analysisId}`}>Open</Link>
            <span className="min-w-8"><AnalysisDeleteMenu analysis={a} onDeleted={onDeleted} /></span>
          </span>
        </td>
      </tr>)}</tbody>
    </table></div>
  </details>;
}

/** Render completed GE Analyze findings alongside pending and failed report states. */
function AnalysisWorkspace({ chosen, reports, hasPrompts, openRecommendations, pick, listsOpen, setListOpen, onDeleted, retainModelFiles }: WorkspaceProps & {
  hasPrompts: boolean;
  openRecommendations: (analysisId: string) => void;
  pick: (runId: string, id: string) => void;
  listsOpen: ReadonlySet<string>;
  setListOpen: (id: string, open: boolean) => void;
  onDeleted: (ids: readonly string[]) => void;
  retainModelFiles: boolean;
}) {
  const [savedFiles, setSavedFiles] = useState<{ key: string; state: AnalysisFilePanelState } | null>(null);
  const modelRow = retainModelFiles ? chosen[0] : undefined;
  const readyReport = modelRow ? reports[0]?.data?.ready : undefined;
  const target = modelRow?.target;
  const fileTarget = target?.kind === "jobs" ? { ...target, jobIds: target.jobIds.slice().sort() } : target;
  const filesKey = modelRow && readyReport ? hashKey([modelRow.id, fileTarget, modelRow.trialIds?.slice().sort(), readyReport.analysisId]) : null;
  // A Building page can hide the viewer before it learns which report is current.
  if (filesKey && savedFiles && savedFiles.key !== filesKey) setSavedFiles(null);
  const filePanel = filesKey ? {
    state: savedFiles?.key === filesKey ? savedFiles.state : undefined,
    onChange: /** Save only this report's panel and file selection. */ (state: AnalysisFilePanelState) => setSavedFiles({ key: filesKey, state }),
  } : undefined;
  return <div className="space-y-5">{chosen.map((c, i) => {
    const { data, isPending, error } = reports[i];
    return <article key={c.id} className="space-y-4">
      <h3 className="text-sm font-semibold text-text [overflow-wrap:anywhere]">{c.label}</h3>
      {isPending ? <p className="text-sm text-muted">Loading report status…</p> : error ? <p role="alert" className="text-sm text-err [overflow-wrap:anywhere]">{error.message}</p> : null}
      {data?.newest?.status && data.newest.status !== "ready" ? (
        <p className="flex flex-wrap items-center gap-2 text-sm text-muted [overflow-wrap:anywhere]">
          Latest {ANALYZE_NAME}: <Chip tone={ANALYSIS_TONE[data.newest.status]}>{data.newest.status}</Chip>
          {data.newest.error ? <span className="text-err">{data.newest.error}</span> : null}
        </p>
      ) : null}
      {data ? <AnalysisList analyses={data.analyses} shown={data.ready?.analysisId} pick={(id) => pick(c.id, id)} open={listsOpen.has(c.id)} setOpen={(open) => setListOpen(c.id, open)} onDeleted={onDeleted} /> : null}
      {data?.ready ? <>
        {hasPrompts ? <Button onClick={() => openRecommendations(data.ready!.analysisId)}>Use recommendations</Button> : null}
        <GEAnalysisResults analysisId={data.ready.analysisId} filePanel={filePanel} place={{ index: data.analyses.findIndex((a) => a.analysisId === data.ready!.analysisId) + 1, total: data.analyses.length }} />
      </> : !isPending && !error ? <p className="text-sm text-muted">No completed {ANALYZE_NAME} report yet. Use {SITE_SHORT_NAME} analyze to make one; metrics alone do not produce analyst findings.</p> : null}
    </article>;
  })}</div>;
}

/** Why Metrics shows Standard though Model groups is chosen, or null while the setup's board shows;
    *owner* names the page's benchmark or dataset. */
function modelFallbackReason(settings: { error: Error | null; data?: { groups: unknown[]; unavailable: boolean } }, statusError: Error | null, owner: "benchmark" | "dataset"): string | null {
  /** The note for a setup this page cannot draw, naming why. */
  const unavailable = (why: string) => `Model group statistics are unavailable here (${why}); showing Standard groups.`;
  // A failed refetch keeps the last answer (an access failure purges it), so only no answer falls back.
  if (!settings.data) return settings.error ? unavailable(settings.error.message) : null;
  if (!settings.data.groups.length) return `No model groups are saved for this ${owner} yet; showing Standard groups.`;
  if (settings.data.unavailable) return unavailable("its saved tasks include unavailable ones");
  return statusError && boardNotFound(statusError) ? unavailable(statusError.message) : null;
}

/** A board run group's counted trials as Export reads them, under its model row, with a custom board's run
    and job and a mark on each a retry or a new launch replaced; *computedAt* re-reads them after a recalculation. */
function boardTrials(userId: string | null, c: BoardConfiguration, computedAt: string) {
  const id = boardRowId(c), trialIds = [...(c.trial_ids ?? [])].sort(), replaced = new Set([...(c.replaced ?? []), ...(c.relaunched ?? [])]);
  // Two groups of one model share every other field, so a model group's name keeps them apart.
  const comparison = { model: c.model, model_provider: c.provider, reasoning_effort: c.effort, harness: c.harness, harness_version: c.harness_version, ...(c.name ? { model_group: c.name } : {}) };
  // Review (2026-10-27), no board kind in the key: a custom and a public row alias only with one
  // configuration id, trial set and computed_at, and the production copy's 76 custom and 84 public
  // board rows share no configuration id.
  return { queryKey: ["indexed-observability", userId, "trials", id, trialIds.join(","), computedAt], staleTime: Infinity,
    queryFn: async ({ signal }: { signal: AbortSignal }): Promise<MetricsReport> => {
      const metrics = await exportRead(() => fetchTrialSetObservability(id, trialIds, signal));
      return { ...metrics, executions: metrics.executions.map((entry) => {
        const run = entry.trial_id ? c.trial_runs?.[entry.trial_id] : undefined, retried = !!entry.trial_id && replaced.has(entry.trial_id);
        // A public board names no run, so its replaced attempt carries the mark under empty ids. Review
        // finding (this drops the entry's own ids) does not hold: a trial-set read sets no lineage.
        const [run_group_id, job_id] = run ?? ["", ""];
        return { ...entry, comparison, ...(run || retried ? { lineage: { ...entry.lineage, run_group_id, job_id, ...(retried ? { is_current: false } : {}) } } : {}) };
      }) };
    } };
}

/** The reward at or above which an attempt passes; kept as text so the field can be cleared and retyped. */
function PassLineField({ value, onChange, className = "" }: { value: string; onChange: (text: string) => void; className?: string }) {
  return <label className={`flex items-center gap-2 ${className}`} title="An attempt passes at or above this reward, for pass rates, pass@k and pass^k">Pass line
    <input aria-label="Pass line" type="number" min={0} max={1} step={0.05} className="w-20 rounded border border-border-soft bg-panel p-1" value={value} onChange={(e) => onChange(e.target.value)} /></label>;
}

/** Download the lineup's run groups as one zip of CSV files: the trials the stored board counts for
    each, read from those trials, and on a custom board the runs they came from. */
function ExportControl({ lineup, userId, computedAt }: { lineup: BoardConfiguration[]; userId: string | null; computedAt: string }) {
  const client = useQueryClient();
  const [includeText, setIncludeText] = useState(false);
  const [passLine, setPassLine] = useState(String(DEFAULT_PASS_LINE));
  const exported = lineup.filter((c) => c.trial_ids?.length);
  const selection = JSON.stringify([computedAt, exported.map((c) => [boardRowId(c), c.trial_ids])]);
  const exporter = useMutation({
    mutationFn: async () => {
      // The manifest and row order name the runs; a public board lists none, so it names trials only.
      const ids = [...new Set(exported.flatMap((c) => Object.values(c.trial_runs ?? {}).map(([run]) => run)))];
      // A failed list starts no further ones.
      const lists = await boundedMap(exported, async (c) => {
        const query = boardTrials(userId, c, computedAt);
        const report = await client.fetchQuery(query);
        // Review finding (read the revision later) does not hold: it would file this report's traces under a newer list.
        return { id: boardRowId(c), report, revision: client.getQueryState(query.queryKey)?.dataUpdatedAt };
      });
      const reports: MetricsReport[] = [];
      for (const { id, report, revision } of lists) reports.push(await client.fetchQuery(runTracesQuery(userId, id, revision, report)));
      const now = new Date();
      const bytes = zipStore(buildExport(reports, { exportedAt: now.toISOString(), runIds: ids, filter: "", includeCriterionText: includeText, passLine: parsePassLine(passLine) }), now);
      const link = document.createElement("a");
      link.href = URL.createObjectURL(new Blob([bytes as BlobPart], { type: "application/zip" }));
      link.download = `analysis-export-${now.toISOString().replace(/\D/g, "").slice(0, 14)}.zip`;
      link.click();
      // Some browsers start the download after click() returns; revoking at once can cancel it.
      setTimeout(() => URL.revokeObjectURL(link.href), 1000);
      // The trials whose trace figures the file lacks because the read failed.
      return { selection, unread: new Set(reports.flatMap((r) => r.executions.filter((e) => e.trace_failed).map((e) => e.trial_id))).size };
    },
  });
  const unread = exporter.data?.selection === selection ? exporter.data.unread : 0;
  return <>
    <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={includeText} onChange={(e) => setIncludeText(e.target.checked)} />Include criterion text</label>
    <PassLineField value={passLine} onChange={setPassLine} className="text-sm" />
    <Button disabled={!exported.length || exporter.isPending} onClick={() => exporter.mutate()}>{exporter.isPending ? "Exporting…" : `Export CSV (${exported.length})`}</Button>
    {exporter.error ? <span role="alert" className="text-sm text-err">{exporter.error.message}</span> : null}
    {unread ? <span role="alert" className="text-sm text-warn">{unread === 1 ? "1 trace could not be read. Export again to try it." : `${unread} traces could not be read. Export again to try them.`}</span> : null}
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

/** Defer browser preferences until hydration. */
function serverSelection(): null { return null; }

/** Copy the shareable selection (comparison fields and each run's analysis pick) into a URL or stored preference. */
function copySelection(from: Pick<URLSearchParams, "getAll">, to: URLSearchParams) {
  for (const field of SELECTION_FIELDS) from.getAll(field).forEach((value) => to.append(field, value));
}

/** Whether *params* hold an explicit selection, which a saved one must not overwrite. */
function hasSelection(params: Pick<URLSearchParams, "has">): boolean {
  return params.has("compare") || params.has("lineup") || params.has("model_lineup") || params.has("baseline");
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

/** How often *scope*'s list lost a run group or an attempt, or Zero withdrew it. This reader may have lost it, so the board starts over at each. */
function useRowLosses(scope: string, page: BenchmarkLeaderboardPage | ModelGroupPage | undefined, withdrawnAt = 0) {
  const attempts = useMemo(/** Each listed row's attempts. */ () => new Map([...page?.items ?? [], ...page?.incomplete ?? []]
    .map(/** One row's id and attempts. */ (row) => ["model_group_id" in row ? row.model_group_id : row.configuration_id, row.evidence_count ?? row.evidence.length])), [page]);
  const [listed, setListed] = useState({ scope, attempts, losses: 0, withdrawnAt: 0 });
  // Review finding (a withdrawal and the page after it count one loss twice, so the board starts over twice) shown invalid: no board is
  // drawn while no page is listed, so it starts over once. Dropping the earlier list here would let a board drawn on a building page
  // outlive a run group the finished page lost.
  if (Number.isFinite(withdrawnAt) && withdrawnAt > listed.withdrawnAt) setListed({ ...listed, losses: listed.losses + 1, withdrawnAt });
  // A page still building lists nothing, so the finished one is compared with the list before it.
  // Review finding (a REST page after Zero's reads as a loss) shown invalid: both list incomplete rows, and skipping the pair would hide a real loss.
  else if (page && !page.building && !page.source_unavailable && (listed.scope !== scope || listed.attempts !== attempts)) {
    const lost = listed.scope === scope && [...listed.attempts].some(/** Whether a row went or has fewer attempts. */ ([id, count]) => (attempts.get(id) ?? 0) < count);
    setListed({ ...listed, scope, attempts, losses: listed.losses + Number(lost) });
  }
  return listed.losses;
}

/** SE Analyze's rows while a rebuilt page's trials load: *stored*'s rows, each keeping its trials only while its evidence is the same.
 *  A new *key* or a *failed* read forgets the last full *page*, so a row or trial this reader lost is never drawn from it. */
function useKeptRows(key: string, page: BenchmarkLeaderboardPage | undefined, stored: BenchmarkLeaderboardPage | undefined, failed: boolean) {
  const [last, setLast] = useState({ key, page });
  if (last.key !== key || (failed ? last.page : page && last.page !== page)) setLast({ key, page: failed ? undefined : page });
  return useMemo(() => {
    if (page || !stored || !last.page) return undefined;
    const before = new Map([...last.page.items, ...last.page.incomplete].map((row) => [row.configuration_id, row]));
    /** *row* with its earlier trials when its digest says they are the same, else as stored. */
    const filled = (row: BenchmarkLeaderboardRow) => row.evidence_digest && before.get(row.configuration_id)?.evidence_digest === row.evidence_digest ? { ...row, evidence: before.get(row.configuration_id)!.evidence } : row;
    const next = { ...stored, items: stored.items.map(filled), incomplete: stored.incomplete.map(filled) };
    const rows = [...next.items, ...next.incomplete], unread = new Set([...stored.items, ...stored.incomplete]);
    const targets = new Map(rowCandidates({ grouping: "standard", page: last.page }).map((c) => [c.id, c.target]));
    // While the page loads, a kept row's target may get narrower than on the last full page, never wider: rows with no trials yet may share its run.
    return rowCandidates({ grouping: "standard", page: next }).map(/** A row still as stored has no trials to report on yet. */ (c, i): Candidate => {
      if (unread.has(rows[i])) return { ...c, target: undefined, trialIds: undefined, children: undefined, loading: true };
      return c.target?.kind === "run_group" ? { ...c, target: targets.get(c.id) } : c;
    });
  }, [page, stored, last]);
}

/** Shareable selection, individual master analyses, and baseline comparisons for both benchmark kinds. */
export function BenchmarkAnalyze({ source, hasPrompts = false, canEdit = false, canRefine = false, keepComparisonFocus = false, shared = false }: { source: BenchmarkSource; hasPrompts?: boolean; canEdit?: boolean; canRefine?: boolean; keepComparisonFocus?: boolean;
  /** The custom benchmark is published and live, so its boards may be served from one answer stored for every signed-in reader. */
  shared?: boolean }) {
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
    if (!hasSelection(restored) && savedSelection) {
      const saved = new URLSearchParams(savedSelection);
      copySelection(saved, restored);
    }
    return restored;
  }, [urlParams, savedSelection]);
  useEffect(() => {
    if (savedSelection === null) return;
    const url = new URL(window.location.href);
    if (!hasSelection(url.searchParams) && savedSelection) {
      const saved = new URLSearchParams(savedSelection);
      copySelection(saved, url.searchParams);
      replaceUrl(`${url.pathname}${url.search}${url.hash}`);
    }
  }, [storageKey, savedSelection]);
  const explicitSelection = new URLSearchParams();
  copySelection(urlParams, explicitSelection);
  const explicitSelectionText = explicitSelection.toString();
  useEffect(() => {
    const explicit = new URLSearchParams(explicitSelectionText);
    if (explicit.has("compare") || explicit.has("lineup") || explicit.has("model_lineup")) rememberSelection(storageKey, explicit);
  }, [storageKey, explicitSelectionText]);
  const requested = useMemo(() => params.getAll("compare").filter(Boolean), [params]);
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
  const listChange = useZeroListChange();
  const revokedAt = useZeroReadRevokedAt();
  const custom = source.kind === "custom";
  // Metrics shares the viewer's grouping choice with Leaderboard.
  const ownerKind = custom ? "custom" : "dataset";
  const grouping = useGroupingChoice({ benchmarkId: source.id, devUserId: identity.userId ?? "", ownerKind, isAdmin: capabilities.isAdmin });
  // Both custom benchmark tabs follow the grouping. Dataset SE Analyze lists runs.
  const followsGrouping = custom || workspace === "metrics";
  const modelView = followsGrouping && grouping.models === true;
  // A signed-in dataset reader can edit personal groups. Public groups still require admin access.
  const canEditGroups = !custom || canEdit;
  const modelMetrics = workspace === "metrics" && modelView;
  const modelSubjects = modelView && !grouping.waiting;
  const modelSummary = useModelGroupSummary(ownerKind, source.id, identity.userId ?? "", grouping.audience, modelSubjects, keepComparisonFocus);
  const shownSetup = modelSummary.data?.groups.length && !modelSummary.data.unavailable ? modelSummary.data : null;
  const settingsId = shownSetup?.settings_id ?? null;
  const modelSource: BoardSource = { kind: ownerKind, id: source.id, settingsId: settingsId ?? "", ...(custom && shared ? { shared } : {}) };
  // The saved model groups' rows, read once from the page every other Model groups surface reads.
  const modelOwnerKey = useMemo(() => modelGroupKey(ownerKind, identity.userId ?? "", source.id, grouping.audience),
    [ownerKind, identity.userId, source.id, grouping.audience]);
  const modelScope = hashKey([...modelOwnerKey, identity.role, settingsId]);
  // Status decides whether the page is shown. Feed its loss check the page chosen below before committing the render.
  const [listed, setListed] = useState<{ scope: string; page?: ModelGroupPage; lostAt: number }>();
  const priorModel = listed?.scope === modelScope ? listed : undefined;
  const modelLosses = useRowLosses(modelScope, priorModel?.page, priorModel?.lostAt);
  const modelStatus = useAnalyzeBoardStatus(modelSource, identity.userId ?? "", modelLosses || undefined, undefined, modelMetrics && !!settingsId);
  const modelFallback = !modelView || modelSummary.isPending ? null : modelFallbackReason(modelSummary, modelMetrics ? modelStatus.error : null, custom ? "benchmark" : "dataset");
  // Ask for a refused setup's status again each time one of this owner's boards is stored: its own board is off the page, so nothing else asks.
  // Review finding (it asks again as it subscribes) shown invalid: the page hears this subject already while Model groups is
  // chosen, and a new subscription re-reads only on a subject new to the stream or a change it missed (`onReady`, `add`).
  useLiveSubjects([!!modelFallback && !!settingsId && liveSubject.leaderboard(source.id)], modelStatus.queryKey);
  const modelDeciding = followsGrouping && (grouping.waiting || (modelView && modelSummary.isPending));
  const modelRows = modelView && !!settingsId && !modelFallback && !modelDeciding;
  const customBoard = custom && workspace === "metrics";
  const evidence = useMemo(() => !custom ? undefined : !customBoard ? "all"
    : params.has("compare") ? boardRows(requested) : "first", [custom, customBoard, params, requested]);
  // Standard reads start once Model groups is neither deciding nor on screen.
  const group = useLeaderboardComparison({ benchmarkId: source.id, ownerKind, isAdmin: capabilities.isAdmin, devUserId: identity.userId,
    canEdit: canEditGroups, showEditing: !modelView, enabled: standardComparisonEnabled(followsGrouping, modelDeciding, modelRows), evidence, keepComparisonFocus, openOnResults: true, onCreateModelGroup: grouping.createModelGroup });
  const modelBoardShown = modelMetrics && modelRows;
  const pageScope = modelGroupScopes.page(modelOwnerKey);
  const storedRefused = useQueryScopeAccessRefused(pageScope);
  const setupRefused = useQueryScopeAccessRefused(modelGroupScopes.summary(modelOwnerKey));
  const syncModels = custom && modelRows && !!process.env.NEXT_PUBLIC_GE_ZERO_URL;
  const liveModel = useZeroLeaderboardPage({ settingsId: settingsId ?? "", owner: "benchmark", benchmarkId: source.id, limit: Infinity }, syncModels);
  // A 409 means a saved task is unavailable. A pending retry has no error of its own.
  const [unavailableScope, setUnavailableScope] = useState<string>();
  const unavailableRows = unavailableScope === modelScope;
  const storedModel = useMemo(() => {
    const page: ModelGroupPage | undefined = liveModel.page;
    if (!page || storedRefused || setupRefused || unavailableRows || page.building || page.source_unavailable || !page.revision
      || page.items.length !== page.total || new Set(page.items.map(row => row.model_group_id)).size !== page.total) return;
    return { ...page, limit: Math.max(1, page.total) };
  }, [liveModel.page, storedRefused, setupRefused, unavailableRows]);
  const modelDemand = useMemo(() => storedModel && (modelMetrics ? modelPicks(storedModel, params) : "all"), [storedModel, modelMetrics, params]);
  const parts = useZeroLeaderboardEvidence(storedModel, modelDemand, liveModel.row);
  const selectedModels = Array.isArray(modelDemand) && parts.selected?.length === modelDemand.length ? parts.selected : undefined;
  const servingModel = !!(parts.pending || parts.complete || selectedModels);
  // A same-client reconnect retains its delivered page and the last finite withdrawal boundary.
  const offline = !Number.isFinite(liveModel.freshAfter);
  const [boundary, setBoundary] = useState({ scope: modelScope, at: 0, pageId: liveModel.row?.pageId });
  const modelFresh = Math.max(boundary.scope === modelScope ? boundary.at : 0, parts.lostAt ?? 0, offline ? 0 : liveModel.freshAfter);
  // A returning row asks for the refused page again. Keep its query key so it joins a retry already in flight.
  const sameBoundary = boundary.scope === modelScope && boundary.at === modelFresh;
  const pageId = storedRefused && sameBoundary ? boundary.pageId : liveModel.row?.pageId;
  if (!sameBoundary || boundary.pageId !== pageId) setBoundary({ scope: modelScope, at: modelFresh, pageId });
  const modelPageKey = custom
    ? [...pageScope, { settingsId, role: identity.role, pageId, freshAfter: modelFresh }, settingsId ? "analyze-rows" : "no-setup"]
    : [...modelOwnerKey, "analyze-rows"];
  const restScope = hashKey(modelPageKey);
  const [offlineRead, setOfflineRead] = useState("");
  const answering = liveModel.fallbackReady || !!liveModel.row;
  const fallback = !servingModel && !setupRefused && answering && (!offline || (!!storedModel && offlineRead !== restScope));
  // A summary cached by the Leaderboard tab enables this read at mount, so it too waits for the stream (ADR-0049).
  const readModelRows = useLeaderboardRestEnabled({ key: restScope, subject: liveSubject.leaderboard(source.id),
    scope: modelScope, selection: settingsId, enabled: modelRows && (!custom || fallback),
    eligible: !storedRefused, hasRow: !!liveModel.row });
  const restModel = maskRefusedQueryResult(client, modelPageKey, useQuery({
    queryKey: modelPageKey,
    queryFn: ({ signal }) => fetchEveryModelGroup(ownerKind, source.id, grouping.audience, signal),
    enabled: readModelRows, refetchOnWindowFocus: false, ...(offline ? { retry: false } : {}),
  }));
  if (restModel.error instanceof CustomBenchmarkRequestError && restModel.error.status === 409) {
    if (!unavailableRows) setUnavailableScope(modelScope);
  } else if (unavailableRows && restModel.isSuccess && !restModel.isFetching) setUnavailableScope(undefined);
  useEffect(/** Count an offline read after its observer starts, including one already in flight. */ () => {
    let active = true;
    queueMicrotask(/** Leave a replacement scope to its own read. */ () => {
      if (!active) return;
      if (!offline) setOfflineRead("");
      else if (restModel.isFetching || restModel.data || restModel.error) setOfflineRead(restScope);
    });
    return /** Cancel a stale transition. */ () => { active = false; };
  }, [offline, restScope, restModel.isFetching, restModel.data, restModel.error]);
  useReadRefusedAgain(custom && readModelRows && storedRefused && !offline, restModel, liveModel.row);
  useRestFollowsStoredRow(modelPageKey, { ...liveModel, page: undefined }, null, custom && readModelRows && !storedRefused && !offline);
  let modelPage = restModel;
  if (custom) {
    if ((offline && !liveModel.row) || setupRefused || parts.pending || selectedModels) modelPage = hiddenResult<ModelGroupPage>(modelSummary);
    else modelPage = pageReadResult<ModelGroupPage>(restModel, parts.complete, modelFresh, liveModel.updatedAt, storedRefused || unavailableRows);
  }
  // Datasets keep their temporary page while REST gathers the setup. Custom Metrics can finish from selected parts.
  const showStored = modelBoardShown && modelPage.isPending && !parts.lostAt && !storedRefused && (servingModel || !restModel.errorUpdateCount);
  const datasetSplit = useZeroLeaderboardPage({ settingsId: settingsId ?? "", owner: "dataset", limit: Infinity }, !custom && showStored).page;
  const modelSplit = showStored ? storedModel ?? datasetSplit : undefined;
  const namedPage = modelPage.data ?? modelSplit;
  if (listed?.scope !== modelScope || listed.page !== namedPage || listed.lostAt !== modelFresh) {
    setListed({ scope: modelScope, page: namedPage, lostAt: modelFresh });
  }
  // Subscribed with the summary, so the ready that releases the summary already covers this page.
  // Completion can arrive before the definition read's Building response.
  // Review finding shown invalid: AnalyzeBoard refetches status when its delivered
  // parts change or its built board first arrives while status still says Building.
  // Without Zero, either grouping needs this subject. Listen during setup so a linked Standard
  // page can start immediately under coverage if the stream is ready first.
  const awaitingSetup = custom && grouping.waiting && !process.env.NEXT_PUBLIC_GE_ZERO_URL;
  useLiveSubjects([
    modelSubjects && modelDefinitionSubject(ownerKind, source.id, identity.userId ?? "", grouping.audience),
    (modelSubjects || awaitingSetup) && liveSubject.leaderboard(source.id),
  ], modelPageKey);
  // Review (PR 1446, groups past the first page): both reads hold every saved group, however many pages REST takes.
  // Task QA and GE Analyze name a model group by its id; the stored board names one by a short key, its saved name and `group_id`.
  // Review (PR 1446, duplicate names): a name maps to one id because validate_model_settings refuses
  // case-folded repeats in a setup at every save route; production held 5 groups, 0 repeats, on 2026-11-03.
  // A board stored before `group_id` is matched by name through the model page, so the board draws once that page has loaded, from Zero or REST.
  const modelBoard = modelBoardShown && (modelPage.isSuccess || !!modelSplit);
  const modelBuild = rowsBuild({ data: namedPage, dataUpdatedAt: modelPage.dataUpdatedAt });
  const groupIds = useMemo(() => new Map((namedPage?.items ?? []).map((row) => [row.model_group_name, row.model_group_id])), [namedPage]);
  const modelRowId = useCallback(/** The id a board row carries in the URL: its saved group's, else the board's own. */ (c: BoardConfiguration) => { const id = c.group_id ?? (c.name ? groupIds.get(c.name) : undefined); return id ? GROUPING_ROWS.models.rowId(id) : boardRowId(c); }, [groupIds]);
  const rowsRead = modelRows ? modelPage : group.query;
  const rowsPage = rowsRead.data;
  // The split page supplies Metrics metadata. Only complete pages supply report candidates.
  const split = workspace === "metrics" && !modelRows && !modelDeciding ? group.metricsPage : undefined;
  const standardPage = split ?? group.query.data;
  const standardGroup = (split && group.metricsGroupId) ?? group.effectiveGroupId;
  // Zero holds the whole list and REST one page of it.
  const losses = useRowLosses(JSON.stringify([source.id, standardGroup, standardPage?.partition_id, standardPage?.offset]), group.live.row?.page ?? standardPage, group.live.freshAfter);
  useEffect(/** Drop the board answers read before a loss, so no later visit draws one. */ () => {
    if (losses || modelLosses) client.removeQueries({ queryKey: analyzeBoardKey(identity.userId ?? "", source.id), type: "inactive" });
  }, [losses, modelLosses, client, identity.userId, source.id]);
  const datasetAnalyze = !custom && workspace === "analysis";
  const runListKey = ["analyze-candidates", identity.userId, source, capabilities.isAdmin] as const;
  const runList = useQuery({ queryKey: runListKey, queryFn: ({ signal }) => runGroupCandidates(source, signal, identity.userId, capabilities.isAdmin), enabled: datasetAnalyze });
  useLiveSubjects([datasetAnalyze && liveSubject.leaderboard(source.id)], runListKey);
  const datasetRounds = useDatasetLeaderboardSnapshot(source.id, identity.userId ?? "", datasetAnalyze);
  const roundsPage = datasetAnalyze ? datasetRounds.data : undefined;
  const roundsPending = datasetAnalyze && datasetRounds.isPending;
  const roundsError = datasetAnalyze ? datasetRounds.error : null;
  const datasetCandidatesPending = datasetAnalyze && (runList.isPending || roundsPending);
  const datasetCandidatesIncomplete = !custom && (!datasetAnalyze || datasetCandidatesPending || Boolean(runList.error) || Boolean(roundsError));
  const datasetRows = useMemo(/** Compose current run groups and dataset rounds in descending date order without caching them together. */ () => {
    const roundRows = roundsPage === undefined ? undefined : roundCandidates(roundsPage);
    if (runList.data === undefined && roundRows === undefined) return undefined;
    const combined = [...(runList.data ?? []), ...(roundRows ?? [])].sort((a, b) => b.date.localeCompare(a.date));
    return combined.length === 0 && datasetCandidatesIncomplete ? undefined : combined;
  }, [runList.data, roundsPage, datasetCandidatesIncomplete]);
  // A Building page's rows are not stored yet, so the list says Building instead of "No graded attempts".
  const rowsBuilding = custom ? !!rowsPage?.building : Boolean(roundsPage?.building);
  const groupRows = useMemo(() => modelRows ? modelPage.data && rowCandidates({ grouping: "models", page: modelPage.data })
    : group.query.data && rowCandidates({ grouping: "standard", page: group.query.data }), [modelRows, modelPage.data, group.query.data]);
  // Stored rows name the lineup only: they hold no trials for Task QA or a launch.
  const lineupRows = useMemo(() => groupRows ?? (modelSplit && rowCandidates({ grouping: "models", page: modelSplit })), [groupRows, modelSplit]);
  const [refreshes, setRefreshes] = useState(0);
  const reportFresh = modelRows ? modelFresh : group.live.freshAfter;
  const comparisonKey = JSON.stringify([identity.userId, modelRows && modelScope, reportFresh, group.effectiveGroupId, group.partitionId, group.revision, group.selectedGroup, modelRows ? modelPage.data?.revision ?? null : null, refreshes]);
  const keptStored = custom && workspace === "analysis" && !modelRows && !modelDeciding ? group.metricsPage : undefined;
  const keptRows = useKeptRows(JSON.stringify([source.id, identity.role, group.offset, comparisonKey]), modelRows ? undefined : group.query.data, keptStored,
    group.query.isError || group.pageRefused || group.summaryRefused);
  const list = custom ? { data: groupRows ?? keptRows, isPending: rowsRead.isPending, error: rowsRead.error, refetch: rowsRead.refetch }
    : { data: datasetRows, isPending: runList.isPending || roundsPending, error: runList.error ?? roundsError, refetch: /** Refresh run groups and, during REST fallback, the dataset snapshot. */ () => Promise.all([runList.refetch(), datasetRounds.refetch()]) };
  useMarkContent(!modelDeciding && (split !== undefined || modelSplit !== undefined || rowsPage !== undefined || list.data !== undefined));
  const shown = useMemo(() => (list.data ?? []).flatMap((c) => [c, ...(c.children ?? [])]), [list.data]);
  // Rows from pages already read stay selectable after paging away; each fetch replaces its own page,
  // and a source change, edited group or Refresh starts over so dropped rows are not kept.
  const modelViewKey = JSON.stringify(["models", modelOwnerKey, identity.role, modelFresh, modelSummary.data?.settings_id ?? null]);
  const viewKey = modelRows ? modelViewKey : comparisonKey;
  // Review finding (PR 1260, live pages keep one pagesKey) does not apply: pages accumulate only
  // past one 50-row page, and production's largest group holds 20 run groups (2026-10-26).
  const pagesKey = JSON.stringify([comparisonKey, rowsPage?.computed_at ?? null, group.live.row?.pageId]);
  const viewedId = viewed?.key === viewKey ? viewed.id : null;
  const viewedReport = useRef<HTMLDivElement>(null);
  // The report renders below the table, often off screen, so each View analysis click brings it into view;
  // its box keeps at least a screen's height while a row is viewed, so that scroll can reach it.
  useEffect(() => { if (viewed) viewedReport.current?.scrollIntoView({ block: "start", behavior: "smooth" }); }, [viewed]);
  const [paged, setPaged] = useState<{ key: string; shown: Candidate[]; pages: ReadonlyMap<number, Candidate[]> }>({ key: "", shown: [], pages: new Map() });
  // A placeholder may keep the table visible, but only the current page supplies comparison evidence; pages from another calculation never mix (pagesKey).
  const currentPage = !rowsRead.isPlaceholderData;
  if (custom && currentPage && groupRows && rowsPage && (paged.key !== pagesKey || paged.shown !== shown)) {
    const pages = new Map(paged.key === pagesKey ? paged.pages : []);
    pages.set(rowsPage.offset, shown);
    setPaged({ key: pagesKey, shown, pages });
  }
  const keepPages = !modelRows && !keptRows && paged.key === pagesKey && (groupRows || (rowsRead.isPending && !paged.pages.has(group.offset)));
  const flat = custom ? [...new Map([...(keepPages ? paged.pages.values() : []), currentPage ? shown : []].flat().map((c) => [c.id, c] as const)).values()] : shown;
  const analyzeRows = custom && workspace === "analysis";
  // Metrics is the stored board on both kinds; a custom board's lineup is its group's rows.
  const boardWorkspace = workspace === "metrics";
  const showsStandardComparison = (custom || boardWorkspace) && !modelRows && !modelDeciding;
  const missingDatasetPage = !custom && showsStandardComparison && !!group.selectedGroup && !group.summaryRefused && group.query.data === undefined;
  const pageFailed = missingDatasetPage && group.query.isError && group.query.fetchStatus === "idle";
  // A retry with no data returns to pending. Keep a second click off the candidate list until that read settles.
  const retryingPage = missingDatasetPage && group.query.fetchStatus !== "idle" && group.query.errorUpdateCount > 0;
  // The candidate list shows on custom (its group's rows) and on public GE Analyze (its runs).
  const showsList = custom || !boardWorkspace;
  // The hidden Standard group's loading, empty and error lines describe rows a model board does not show.
  const standardShown = !modelBoardShown && !modelDeciding, standardList = showsList && standardShown, listError = standardShown ? list.error : null;
  // Each grouping keeps its ticked rows in its own field; Task QA and launches default to the first row.
  const rowField = GROUPING_ROWS[modelRows ? "models" : "standard"].field;
  const savedRows = params.getAll(rowField).filter(Boolean);
  /** A Model groups lineup's old ids as their groups' ids. */
  const readRows = (ids: string[]) => {
    if (!modelRows || !lineupRows) return ids;
    const known = lineupRows.map(row => row.id);
    return ids.map(id => savedGroupRowId(id, known));
  };
  /** The selection a lineup field's *ids* make, for the drawn page and a click alike. */
  const rowsNamed = (ids: string[]) => customBoard ? boardRows(readRows(ids)) : readRows(ids);
  const splitRows = split && [...split.items, ...split.incomplete].map((row) => GROUPING_ROWS.standard.rowId(row.configuration_id));
  // A saved group not run yet has no attempts to hand over, so the default skips it.
  const candidates = modelRows ? groupRows?.filter((c) => c.trialIds?.length) : list.data;
  let asked: string[];
  if (params.has(rowField)) asked = savedRows;
  else if (splitRows) asked = splitRows.slice(0, 1);
  else if (modelSplit) asked = modelPicks(modelSplit, params);
  else if (datasetCandidatesPending) asked = [];
  else asked = (candidates ?? []).slice(0, 1).map((c) => c.id);
  const selected = rowsNamed(asked);
  /** Read *field* from the address now, which a click writes before the page redraws; *drawn* while it names none. */
  const standing = (field: string, drawn: string[]) => () => {
    const now = new URLSearchParams(window.location.search);
    return now.has(field) ? rowsNamed(now.getAll(field).filter(Boolean)) : drawn;
  };
  // With nothing chosen the board opens on every row the group holds (STA-1233); `selected` stays for the rest.
  const boardLineup = params.has(rowField) ? selected : splitRows ?? (lineupRows ?? []).map((c) => c.id);
  const runId = (c: Candidate) => c.target?.kind === "run_group" ? c.target.groupId : undefined;
  /** The run ids a run candidate names, or every run a model row pools. */
  const runsOf = (c: Candidate) => c.children ? c.children.flatMap((run) => runId(run) ?? []) : runId(c) ? [runId(c)!] : [];
  const pooledRunIds = new Set(analyzeRows && !capabilities.isAdmin ? flat.flatMap(runsOf) : []);
  const ownership = useAnalyzeRunOwnership(identity, source, pooledRunIds);
  // A run, or a row of runs, may be launched only by the submitter of every run in it or an admin, as on the run list.
  /** *c* with launch authority from the admin role or its known run submitters. */
  const withOwner = (c: Candidate) => { const runs = runsOf(c); return custom && runs.length ? { ...c, launchable: capabilities.isAdmin || runs.every((id) => ownership.owned?.has(id)) } : c; };
  const available = flat.filter((c) => selected.includes(c.id)).map(withOwner);
  // Excluded or unavailable runs cannot remain the comparison baseline.
  // Only a public dataset's Compare needs an anchor; each row of a private benchmark states its own score.
  const requestedBaseline = params.get("baseline") ?? selected[0];
  const baseline = custom ? undefined : baselineOf(requestedBaseline, available.map((c) => c.id), available[0]?.id);
  const page = rowsPage;
  const allPagesLoaded = page && paged.key === pagesKey && Array.from({ length: Math.ceil(page.total / page.limit) }, (_, index) => index * page.limit).every((offset) => paged.pages.has(offset));
  const metricsIds = split && group.selectedRows?.map(row => GROUPING_ROWS.standard.rowId(row.configuration_id));
  const unresolvedSelection = metricsIds ? !group.covered && metricsIds.length !== selected.length
    : custom && selected.some((id) => !available.some((candidate) => candidate.id === id)) && !allPagesLoaded;
  // The stored page may lack a saved lineup's group; then the status line stays until REST answers.
  const storedLineup = !!modelSplit && selected.every((id) => lineupRows?.some((row) => row.id === id));
  // Rows ticked on pages not loaded yet still count as selected.
  const selectionCount = unresolvedSelection ? selected.length : available.length;
  const options = useQuery(launchOptionsQuery(identity.userId, identity.role));

  // Custom GE Analyze shows only the row whose View analysis was clicked; the selection stays Metrics' and Task QA's.
  const chosen = analyzeRows ? flat.filter((c) => c.id === viewedId).map(withOwner)
    : available.sort((a, b) => a.id === baseline ? -1 : b.id === baseline ? 1 : 0);
  const noSavedModelGroups = modelView && viewed?.key === modelViewKey && modelSummary.isSuccess
    && !modelSummary.isFetching && modelSummary.data.groups.length === 0;
  // A Building page can be empty, so dismissal needs a settled page or an empty saved setup.
  const removedModelRow = modelRows && viewedId && chosen.length === 0 && modelPage.isSuccess
    && !modelPage.isFetching && !modelPage.data.building;
  if (analyzeRows && (noSavedModelGroups || removedModelRow)) {
    setViewed(null);
  }
  useEffect(() => {
    // Remove unavailable saved selections together with their baseline configuration.
    if ((!list.data && !metricsIds) || savedSelection === null || unresolvedSelection || modelRows || rowsBuilding || datasetCandidatesIncomplete) return;
    const ids = metricsIds ?? available.map((c) => c.id);
    // Metrics shows a saved run pick as its row; the pick stays for GE Analyze until the lineup changes.
    const held = (id: string) => ids.includes(customBoard ? id.replace(/\/run:.*$/, "") : id);
    const selectionChanged = params.has("compare") && requested.some((id) => !held(id));
    const baselineChanged = params.has("baseline") && params.get("baseline") !== baseline;
    if (!selectionChanged && !baselineChanged) return;
    const url = new URL(window.location.href);
    if (selectionChanged) {
      // A saved selection with no row left falls back to the page's default; only a user clearing every row saves an empty pick.
      url.searchParams.delete("compare");
      ids.forEach((id) => url.searchParams.append("compare", id));
    }
    if (baseline) url.searchParams.set("baseline", baseline);
    else url.searchParams.delete("baseline");
    replaceUrl(`${url.pathname}${url.search}`);
    rememberSelection(storageKey, url.searchParams);
  }, [list.data, metricsIds, params, baseline, available, requested, savedSelection, storageKey, unresolvedSelection, customBoard, modelRows, rowsBuilding, datasetCandidatesIncomplete]);
  const savedLineup = savedRows.join("\n"), readLineup = readRows(savedRows).join("\n");
  useEffect(() => {
    // A lineup saved with board keys is rewritten once with the saved groups' ids, in the URL and the remembered selection.
    if (!modelRows || savedLineup === readLineup) return;
    const url = new URL(window.location.href);
    url.searchParams.delete(GROUPING_ROWS.models.field);
    readLineup.split("\n").forEach((id) => url.searchParams.append(GROUPING_ROWS.models.field, id));
    replaceUrl(`${url.pathname}${url.search}${url.hash}`);
    rememberSelection(storageKey, url.searchParams);
  }, [modelRows, savedLineup, readLineup, storageKey]);
  useObserveQueryRefusals();
  /** The report query for *c* in the open workspace, shared by what is shown and what Task QA reads. */
  const reportQuery = (c: Candidate) => ({
    queryKey: analyzeReportKey(identity.userId, c.target ?? c.id, workspace, { picked: pickedFor(picked, c.id), trialIds: c.trialIds?.join(","), freshAfter: reportFresh, comparisonScope: comparisonKey }),
    queryFn: () => report(c, client, identity.userId, pickedFor(picked, c.id)),
    // The stored board reads no per-row report, and a row whose trials are loading has none to name yet.
    enabled: !boardWorkspace && !c.loading,
    // A new pick keeps this run's cached report only while no matching report for the run was refused.
    placeholderData: /** Retain the latest cached report unless this run's report scope was access-refused. */ () => {
      const prefix = analyzeReportKey(identity.userId, c.target ?? c.id, workspace, { trialIds: c.trialIds?.join(","), freshAfter: reportFresh, comparisonScope: comparisonKey });
      if (isQueryScopeAccessRefused(client, { queryKey: prefix })) {
        return undefined;
      }
      return client
        .getQueryCache()
        .findAll({ queryKey: prefix })
        .findLast(/** Select latest non-refused cached report with data. */ (entry) => entry.state.data !== undefined && !isQueryAccessRefused(entry))?.state.data as ComparisonReport | undefined;
    },
  });
  /** Load the rows' report histories before recomputing their reports. */
  const rereadReports = useCallback(async () => { await client.invalidateQueries({ queryKey: ["analyses", identity.userId, "target"] }); void client.invalidateQueries({ queryKey: ["analyze-metrics", identity.userId] }); }, [client, identity.userId]);
  const keptPageId = keptRows && group.live.row?.pageId;
  useEffect(/** Kept rows read their reports again, as rows that left the screen do on return, so an unshared or deleted one goes. */ () => { if (keptPageId) void rereadReports(); }, [keptPageId, rereadReports]);
  const chosenQueries = chosen.map(reportQuery);
  const selectionQueries = (analyzeRows ? available : []).map(reportQuery);
  const reports = useQueries({ queries: chosenQueries }).map(/** Mask refused report data on same-key refetch. */ (r, i) => maskRefusedQueryResult(client, chosenQueries[i].queryKey, r));
  const selectionReports = useQueries({ queries: selectionQueries }).map(/** Mask refused selection report data on same-key refetch. */ (r, i) => maskRefusedQueryResult(client, selectionQueries[i].queryKey, r));
  // A queued report re-reads when its analysis is filed; that write notifies its `analysis:` subject.
  useLiveSubjects([...reports, ...selectionReports].map((result) => result.data?.newest?.status === "queued"
    && liveSubject.analysis(result.data.newest.analysisId)), ["analyze-metrics", identity.userId]);
  const handoffReports = analyzeRows ? selectionReports : reports;
  const ticked = { candidate_ids: available.map((c) => c.id), analysis_ids: handoffReports.flatMap((result) => result.data?.ready ? [result.data.ready.analysisId] : []) };
  // Metrics keeps an older run pick in the URL for SE Analyze while handing over the whole row.
  const urlRows = customBoard && !modelRows && asked.some(id => id.includes("/run:")) ? asked : undefined;
  const opened = group.groupNamed ? undefined : true;
  const handoffRows = custom && !unresolvedSelection && !modelDeciding && rowsPage && (modelRows || !rowsBuilding) ? modelRows
    ? { grouping: "models", group_id: null, partition_id: null, revision: rowsPage.revision, ...ticked }
    : group.effectiveGroupId ? { grouping: "standard", group_id: group.effectiveGroupId, partition_id: rowsPage.partition_id ?? null, revision: rowsPage.revision, urlRows, opened, ...ticked } : null : null;
  const preference = grouping.models ? "models" : "standard";
  // Paging can leave a first-page pick selected. Only ranked rows move between cuts.
  const metricsOffset = split?.offset && split.items.some(row => selected.includes(GROUPING_ROWS.standard.rowId(row.configuration_id)))
    ? split.offset : undefined;
  const standardPicks = split ? { grouping: "standard", group_id: standardGroup,
    partition_id: split.partition_id ?? null, revision: split.revision, candidate_ids: selected, analysis_ids: [], urlRows, opened, metricsPage: group.live.row?.pageId, metricsOffset } : null;
  const metricsPicks = custom && modelSplit ? { grouping: "models", group_id: null, partition_id: null,
    revision: modelSplit.revision, candidate_ids: selected, analysis_ids: [] } : standardPicks;
  const metricsRows = modelRows ? selectedModels : group.selectedRows;
  const metricsTrials = metricsPicks && metricsRows ? trialsForRows(metricsRows, selected, modelRows) : undefined;
  const confirmed = metricsTrials ? metricsPicks : handoffRows;
  const handoff = confirmed ? JSON.stringify(confirmed) : null;
  const handoffTrials = JSON.stringify([...new Set(metricsTrials ?? available.flatMap((c) => c.trialIds ?? []))].sort());
  const draft = metricsPicks && !metricsTrials ? JSON.stringify(metricsPicks) : null;
  const reserved = useRef<{key: string; value?: string} | null>(null);
  useEffect(/** Reserve early picks for Task QA, then publish attempts only if this selection still owns the handoff. */ () => {
    if (draft) {
      const rows = JSON.parse(draft);
      if (rows.candidate_ids.length) {
        reserved.current = {key: storageKey, value: deferQaAnalyzeSelection(identity.userId, source.id, rows, preference)};
      } else {
        reserved.current = {key: storageKey, value: ""};
        void rememberQaAnalyzeSelection(identity.userId, source.id, rows, [], preference);
      }
      return;
    }
    if (handoff === null) return;
    const expected = reserved.current?.key === storageKey ? reserved.current.value : undefined;
    reserved.current = null;
    void rememberQaAnalyzeSelection(identity.userId, source.id, JSON.parse(handoff), JSON.parse(handoffTrials), preference, expected);
  }, [draft, handoff, handoffTrials, identity.userId, source.id, preference, storageKey]);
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
      replaceUrl(`${url.pathname}${url.search}`);
    },
  });

  /** Update shareable selection without remounting the benchmark's prompt editors. */
  function select(ids: string[], base?: string) {
    const url = new URL(window.location.href);
    // The address's baseline may be ahead of the drawn one.
    base ??= baselineOf(url.searchParams.get("baseline"), ids, baseline);
    url.searchParams.delete("compare");
    ids.forEach((id) => url.searchParams.append("compare", id));
    if (!ids.length) url.searchParams.set("compare", "");
    const nextBase = custom ? undefined : baselineOf(base, ids, ids[0]);
    if (nextBase) url.searchParams.set("baseline", nextBase);
    else url.searchParams.delete("baseline");
    replaceUrl(`${url.pathname}${url.search}`);
    rememberSelection(storageKey, url.searchParams);
  }

  /** Make *ids* a board's lineup (the public board's, or a model setup's in `model_lineup`), saved like the other selection fields. */
  function selectLineup(ids: string[], field: "lineup" | "model_lineup" = "lineup") {
    const url = new URL(window.location.href);
    url.searchParams.delete(field);
    ids.forEach((id) => url.searchParams.append(field, id));
    if (!ids.length) url.searchParams.set(field, "");
    replaceUrl(`${url.pathname}${url.search}`);
    rememberSelection(storageKey, url.searchParams);
  }

  /** Show analysis *id* for run *runId*, replacing that run's earlier pick. */
  function pick(runId: string, id: string) {
    const url = new URL(window.location.href);
    const kept = url.searchParams.getAll("analysis").filter((other) => !other.startsWith(`${runId}:`));
    url.searchParams.delete("analysis");
    [...kept, `${runId}:${id}`].forEach((value) => url.searchParams.append("analysis", value));
    replaceUrl(`${url.pathname}${url.search}`);
    rememberSelection(storageKey, url.searchParams);
  }

  /** Open the existing prompt editor with this report as explicit follow-up context. */
  function openRecommendations(analysisId: string) {
    const url = new URL(window.location.href);
    url.searchParams.set("previous_analysis", analysisId);
    url.searchParams.set("view", "prompts");
    url.searchParams.delete("group");
    replaceUrl(`${url.pathname}${url.search}`);
  }

  /** Remove the analysis picks *drop* matches from the URL and saved selection, unless the page has gone. */
  function dropPicks(drop: (pick: string) => boolean) {
    if (!mounted.current) return;
    const url = new URL(window.location.href);
    const picks = url.searchParams.getAll("analysis");
    if (!picks.some(drop)) return;
    url.searchParams.delete("analysis");
    picks.filter((id) => !drop(id)).forEach((id) => url.searchParams.append("analysis", id));
    replaceUrl(`${url.pathname}${url.search}${url.hash}`);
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
    replaceUrl(`${url.pathname}${url.search}${url.hash}`);
  }

  // A public board's lineup; an old public selection names runs or rounds in `compare`, not run groups.
  const lineup = params.getAll("lineup").filter(Boolean);
  // The board Metrics draws: the group the bar shows, once its page names the partition; none before a group is saved.
  const boardSource: BoardSource | null = standardGroup && standardPage ? { kind: custom ? "custom" : "dataset", id: source.id, groupId: standardGroup, partitionId: standardPage.partition_id ?? group.partitionId, ...(custom && shared ? { shared } : {}) } : null;
  // Losses join the board's read keys, so an answer read before one is not read again.
  let boardRevision: number | string | undefined = losses || undefined;
  if (custom) boardRevision = losses ? `${group.changedAt}:${losses}` : group.changedAt;
  // The cards' controls outlive a board that unmounts and returns for this viewer, access and comparison only.
  const choiceScope = JSON.stringify([identity.userId, identity.role, listChange ?? null, revokedAt ?? null, source.kind, source.id, workspace,
    modelBoardShown ? ["models", grouping.audience, settingsId] : ["groups", standardGroup, group.partitionId]]);
  // Only the drawn board's reads refuse its cards' choices: the model setup's, or the Standard group's.
  // A model setup's rows settled on 409 refuse them too: its saved tasks are unavailable (ADR-0052).
  const modelRefused = (custom && (storedRefused || setupRefused)) || refusal(modelSummary.error) || refusal(modelPage.error) || unavailableRows;
  const choicesRefused = modelBoardShown ? modelRefused : group.summaryRefused || group.pageRefused || refusal(group.query.error);
  const comparisonId = params.get("comparison");
  const comparisonQueryKey = ["analyses", identity.userId, "comparison", comparisonId];
  const comparison = useQuery({
    queryKey: comparisonQueryKey,
    queryFn: ({ signal }) => fetchAnalysis(comparisonId!, signal),
    enabled: Boolean(comparisonId),
  });
  useLiveSubjects([comparison.data?.status === "queued" && liveSubject.analysis(comparisonId)], comparisonQueryKey);
  return <section className="min-w-0 space-y-5 p-4" aria-label="Benchmark analysis">
    <div role="tablist" aria-label="Analyze workspace" className="flex gap-2 border-b border-border-soft">{[["metrics", "Metrics"], ["analysis", ANALYZE_NAME]].map(([key, label]) => <button key={key} role="tab" aria-selected={workspace === key} onClick={/** Recheck histories when reopening GE Analyze before selecting its reports. */ () => { if (key === "analysis") void client.invalidateQueries({ queryKey: ["analyses", identity.userId, "target"], refetchType: "none" }); setWorkspace(key); setViewed(null); }} className={`border-b-2 px-4 py-3 text-sm ${workspace === key ? "border-accent text-accent" : "border-transparent text-muted"}`}>{label}</button>)}</div>
    {followsGrouping ? <GroupingControl models={grouping.models} chooseGrouping={grouping.chooseGrouping} /> : null}
    {modelSubjects && <ModelGroupControls benchmarkId={source.id} devUserId={identity.userId ?? ""} ownerKind={ownerKind}
      audience={grouping.audience} canEdit={canEditGroups} isAdmin={capabilities.isAdmin} keepComparisonFocus={keepComparisonFocus}
      summary={refusal(modelSummary.error) ? undefined : modelSummary.data} refetchSummary={modelSummary.refetch}
      scopeUnavailable={!!modelSummary.data?.unavailable || modelRefused}
      pageScope={restScope} storedAt={liveModel.updatedAt} page={modelRows ? namedPage : undefined}
      createRequest={grouping.createRequest} onCreateTaken={grouping.takeCreateRequest} />}
    <p className="text-sm text-muted">{boardWorkspace ? `Every statistic below was calculated and stored when this ${modelBoardShown ? "setup's" : "group's"} scores last changed.` : `Run ${ANALYZE_NAME} to examine retained execution evidence, analyze each task, and produce capability reports, a master summary and recommendations.`}</p>
    {workspace === "analysis" && !custom && launchable.length < chosen.length ? <p className="text-sm text-muted">Analysis can be launched for {launchable.length} of {chosen.length} selected runs; shared reports remain available.</p> : null}
    <div className="flex min-w-0 flex-wrap items-center gap-2">
      {boardWorkspace ? null : <input aria-label="Filter runs by task, version, model, harness or date" placeholder="Filter task, version, model or date…" className={`input mr-auto h-8 w-full min-w-0 text-xs sm:w-72 ${custom ? "max-sm:flex-1" : ""}`} value={filter} onChange={(e) => setFilter(e.target.value)} />}
      {workspace === "analysis" && !custom ? <><Button variant="primary" className="h-8 max-sm:w-full" disabled={!launchable.length || launch.isPending || !options.data || options.data.refusal !== null} onClick={() => launch.mutate()}>{launch.isPending ? "Launching…" : `Run ${ANALYZE_NAME} (${launchable.length})`}</Button>
      <Button variant="default" className="h-8 max-sm:flex-1" disabled={chosen.length < 2 || chosen.length > 20 || reports.some((r) => !r.data?.ready || !r.data?.comparable) || synthesize.isPending || options.data?.refusal !== null} onClick={() => synthesize.mutate()}>Compare {ANALYZE_NAME} reports</Button></> : null}

      <Button variant={boardWorkspace ? "ghost" : "default"} className={boardWorkspace ? undefined : "h-8"} onClick={/** Refresh histories and retry the failed Standard list or dataset page. */ async () => {
        setRefreshes((n) => n + 1);
        if (showsStandardComparison && group.summaryRefused) void group.retry();
        else if (pageFailed) {
          if (group.query.isEnabled) void group.retry({ cancelRefetch: false });
        } else if (!retryingPage && (!custom || (!modelRows && group.readRest))) void list.refetch();
        if (showsStandardComparison && !group.summaryRefused) void group.refreshList();
        void ownership.refresh?.();
        void client.invalidateQueries({ queryKey: ["indexed-observability", identity.userId] });
        if (group.live.row || modelBoardShown) void client.invalidateQueries({ queryKey: analyzeBoardKey(identity.userId ?? "", source.id) });
        else if (modelMetrics) void client.invalidateQueries({ queryKey: [...analyzeBoardKey(identity.userId ?? "", source.id), ...boardSourceKey(modelSource)] });
        if (modelView) void client.invalidateQueries({ queryKey: modelGroupKey(ownerKind, identity.userId ?? "", source.id, grouping.audience) });
        await client.invalidateQueries({ queryKey: ["analyses", identity.userId] });
        void client.invalidateQueries({ queryKey: ["analyze-metrics", identity.userId] });
      }}>Refresh</Button>
    </div>
    {comparisonId ? <div className="surface-card space-y-2 px-4 py-2.5">
      <Link className="inline-flex items-center gap-2 text-sm font-semibold text-text hover:underline" href={`/benchmarks/analyses/${comparisonId}`}>
        Comparison synthesis · <Chip tone={comparison.data ? ANALYSIS_TONE[comparison.data.status] : "neutral"}>{comparison.data?.status ?? "loading"}</Chip>
      </Link>
      {comparison.data?.error ? <p role="alert" className="text-sm text-err [overflow-wrap:anywhere]">{comparison.data.error}</p> : null}
      {comparison.error ? <p role="alert" className="text-sm text-err [overflow-wrap:anywhere]">{comparison.error.message}</p> : null}
      <p className="text-xs text-muted">This saved comparison keeps its original source reports and baseline. Selection changes above do not alter it.</p>
    </div> : null}
    {workspace === "analysis" ? <ComparisonVerdicts groupIds={chosen.flatMap((c) => c.target?.kind === "run_group" ? [c.target.groupId] : [])} /> : null}
    {workspace === "analysis" ? <BenchmarkAnalysesList key={hashKey(benchmarkAnalysesKey(identity.userId, source))} source={source} userId={identity.userId} onDeleted={dismissDeletedAnalyses} /> : null}
    {workspace === "analysis" && savedComparisons.length ? <details className={`group ${PANEL}`}>
      <summary className={SUMMARY}>Saved comparisons ({savedComparisons.length})</summary>
      <ul className="divide-y divide-border-soft">{savedComparisons.map((a) => (
        <li key={a.analysisId} className="flex flex-wrap items-center justify-between gap-2 px-4 py-2">
          <Link className="flex min-w-0 flex-wrap items-center gap-2 font-mono text-xs tabular-nums text-text hover:underline" href={`/benchmarks/analyses/${a.analysisId}`}>
            <time dateTime={a.createdAt}>{new Date(a.createdAt).toLocaleString()}</time> · <Chip tone={ANALYSIS_TONE[a.status]}>{a.status}</Chip> · {a.analysisId.slice(0, 8)}
          </Link>
          <AnalysisDeleteMenu analysis={a} onDeleted={dismissDeletedComparison} />
        </li>
      ))}</ul>
    </details> : null}
    {options.data?.refusal === "not_picked" ? <p className="text-sm text-muted"><PickYourOwnLink label="analysis" plugin={options.data.plugin} />. Existing reports remain readable.</p> : options.data?.refusal ? <p className="text-sm text-muted">Analysis launch: {options.data.refusal.replaceAll("_", " ")}. Existing reports remain readable.</p> : null}
    {modelFallback ? <p role="status" className="text-sm text-muted">{modelFallback}</p> : null}
    {modelDeciding ? <p role="status">Loading stored statistics…</p> : null}
    {showsStandardComparison ? group.settings : null}
    {pageFailed ? <p role="alert" className="text-sm text-err">Could not load this comparison.{group.query.isEnabled ? " Select Refresh to try again." : null}</p> : null}
    {showsStandardComparison && standardPage ? <ComparisonScope data={standardPage} partitionId={group.partitionId} effectiveGroupId={standardGroup} chooseComparison={group.chooseComparison} /> : null}
    {standardList && list.isPending && !split && !keptRows ? <p>{custom ? "Loading model rows…" : "Loading runs…"}</p> : null}
    {listError || launch.error || synthesize.error ? (
      <p role="alert" className="text-sm text-err [overflow-wrap:anywhere]">
        <CreditRefusalText text={listError?.message ?? launch.error?.message ?? synthesize.error?.message ?? ""} />
      </p>
    ) : null}
    {ownership.error ? <p role="alert" className="text-sm text-err [overflow-wrap:anywhere]">Could not check run ownership. {ownership.error.message}</p> : null}
    {standardList && list.data?.length === 0 ? rowsBuilding ? <p role="status">{BUILDING_PAGE}</p>
      : <p>{custom ? "No graded attempts in this group yet." : "No fully completed, graded runs available to compare yet."}</p> : null}
    {unresolvedSelection && (!split || metricsIds) && !storedLineup ? <p role="status">Load the remaining pages to resolve selected rows before updating the Task QA selection.</p> : null}

    {custom && !boardWorkspace ? <ModelRowSelector groups={modelRows} viewing={viewedId}
      onView={/** Open this row's report in the current setup. */ (id) => setViewed({ id, key: viewKey })}
      onLaunched={rereadReports}
      picks={Object.fromEntries(flat.map((c) => [c.id, pickedFor(picked, c.id)]))}
      onPick={/** Open the selected analysis in this row's report. */ (id, analysisId) => { setViewed({ id, key: viewKey }); pick(id, analysisId); }}
      launchable={new Set((analyzeRows ? flat.filter((c) => c.children !== undefined).map(withOwner) : available).filter((c) => c.launchable).map((c) => c.id))} rows={list.data ?? []} filter={filter} />
      : null}
    {/* Review finding (PR 1175, pager left active on the board) does not apply: it shows only past one
        50-row page, and production's largest group holds 20 run groups (2026-10-26). */}
    {custom && !modelRows && !modelDeciding && standardPage && (group.query.data || group.selectedRows) ? <RowPages page={standardPage} offset={group.offset} setOffset={group.setOffset} /> : null}
    {custom || boardWorkspace ? null : <RunSelector items={list.data ?? []} selected={selected} standing={standing("compare", selected)} selectedCount={selectionCount} baseline={baseline} filter={filter} select={select} />}

    {/* The page names the partition the leaderboard shows; reading before it would read twice. */}
    {/* Review finding (PR 1175, export omits a selected row on an unread page) does not apply: that needs a
        group over one 50-row page, and production's largest holds 20 run groups (2026-10-26). */}
    {/* Review finding (a dataset board drawn from Zero's `split` misses its rebuild) shown invalid: only a custom benchmark has a `split`. */}
    <CardChoices scope={choiceScope} refused={choicesRefused}>{modelBoard ? <AnalyzeBoard key={`models:${modelLosses}`} source={modelSource} revision={modelLosses || undefined} rows={modelBuild} userId={identity.userId ?? ""}
      rowIdOf={modelRowId} selected={boardLineup} select={(ids) => selectLineup(ids, GROUPING_ROWS.models.field)} standing={standing(GROUPING_ROWS.models.field, boardLineup)} limit={BOARD_LINEUP}
      actions={(runGroups, computedAt) => <ExportControl lineup={runGroups} userId={identity.userId} computedAt={computedAt} />}
      attention={(model, computedAt) => <WorthAnalyzing model={model} board={modelSource} source={source} computedAt={computedAt} userId={identity.userId ?? ""} />} />
    : modelBoardShown ? modelPage.error ? <p role="alert">{modelPage.error.message}</p> : <p role="status">Loading stored statistics…</p>
    : boardWorkspace && !modelDeciding && boardSource ? <AnalyzeBoard key={losses} source={boardSource} splitPage={!!split} revision={boardRevision} scores={custom ? standardPage : undefined} rows={custom ? undefined : rowsBuild(group.query)} userId={identity.userId ?? ""}
      selected={custom ? boardLineup : lineup} select={custom ? select : selectLineup} standing={custom ? standing("compare", boardLineup) : standing("lineup", lineup)} limit={BOARD_LINEUP}
      actions={(runGroups, computedAt) => <ExportControl lineup={runGroups} userId={identity.userId} computedAt={computedAt} />}
      attention={(model, computedAt) => <WorthAnalyzing model={model} board={boardSource} source={source} computedAt={computedAt} userId={identity.userId ?? ""} />} /> : null}</CardChoices>
    {workspace === "analysis" ? <AnalyzeIssues source={source} canRefine={canRefine} reports={reports.map((found) => ({ analysisId: found.data?.newest?.analysisId, status: found.data?.newest?.status }))} /> : null}
    {workspace === "analysis" ? <div ref={viewedReport} className={`scroll-mt-24 ${viewedId ? "min-h-screen" : ""}`}><AnalysisWorkspace key={modelRows ? hashKey([viewKey, viewedId]) : undefined} retainModelFiles={modelRows} chosen={chosen} reports={reports} hasPrompts={hasPrompts} openRecommendations={openRecommendations} pick={pick} listsOpen={listsOpen} setListOpen={(id, open) => setListsOpen((prev) => { const next = new Set(prev); if (open) next.add(id); else next.delete(id); return next; })} onDeleted={dismissDeletedAnalyses} /></div> : null}
  </section>;
}
