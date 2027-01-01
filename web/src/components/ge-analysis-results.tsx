"use client";

import { useQuery, useQueryClient, type UseQueryResult } from "@tanstack/react-query";
import Link from "next/link";
import { z } from "zod";
import { useId, useMemo, useRef, useState } from "react";
import { AnalysisReport, readablePaths, useCitations, withoutComments, type OpenedFile } from "@/components/analysis-report";
import { fetchAnalysisFile } from "@/data/analyses-client";
import { analysisQuery } from "@/data/analysis-queries";
import { csvRecords } from "@/lib/csv";
import { useIdentity } from "@/lib/identity";
import { Markdown } from "@/components/ui/markdown";
import { CHART_COLORS } from "@/data/observability-labels";
import { ANALYZE_NAME } from "@/lib/site";
import { displayModelName } from "@/lib/self-hosted";

const recommendationsSchema = z.object({
  suggestions: z.array(z.object({ id: z.string(), task: z.string(), configuration: z.string().optional(), where: z.string(), change: z.string(), expect: z.string() })),
  verdicts: z.array(z.object({ id: z.string(), task: z.string(), configuration: z.string().optional(), verdict: z.string(), evidence: z.string() })).default([]),
});
const observationsSchema = z.array(z.object({ kind: z.string(), finding: z.string(), basis: z.enum(["observed", "inferred"]), evidence: z.array(z.object({ path: z.string(), locator: z.string() })) }));

/** Parse optional new metadata while leaving legacy reports readable. */
function observations(row: Record<string, string>) {
  try { return observationsSchema.parse(JSON.parse(row.observations ?? "[]")); } catch { return []; }
}

/** Count recorded analyst labels once per execution; blank classifications stay absent. */
export function findingCounts(rows: Record<string, string>[], field: string) {
  const counts = new Map<string, number>();
  for (const row of rows) {
    const labels = field === "observations" ? observations(row).map((o) => o.kind) : field === "weaknesses" || field === "strengths" ? (row[field] ?? "").split(";") : [row[field] ?? ""];
    for (const label of new Set(labels.map((s) => s.trim()).filter(Boolean))) counts.set(label, (counts.get(label) ?? 0) + 1);
  }
  return [...counts].sort((a, b) => b[1] - a[1]);
}

const PATTERN_FIELDS = [["error_type", "Error causes"], ["failure_mode", "Failure modes"], ["weaknesses", "Weaknesses"], ["strengths", "Strengths"], ["observations", "Behavior observations"]] as const;

/** One key figure in the report's summary band. */
function Figure({ label, value }: { label: string; value: string }) {
  return <div className="min-w-0 px-4 py-3"><dt className="text-xs text-muted">{label}</dt><dd className="mt-1 truncate font-mono text-xl tabular-nums text-text" title={value}>{value}</dd></div>;
}

/** A report section: a ruled heading over its content, no box of its own. */
function ReportSection({ id, title, aside, children }: { id: string; title: React.ReactNode; aside?: React.ReactNode; children: React.ReactNode }) {
  return <section aria-labelledby={id} className="space-y-3 border-t border-border pt-5">
    <div className="flex flex-wrap items-center justify-between gap-3"><h5 id={id} className="text-[15px] font-semibold text-text">{title}</h5>{aside}</div>
    {children}
  </section>;
}

/** One task's or group's own report: loading, unreadable, or its Markdown with citations opened in the report files panel. */
function TaskReport({ report, path, paths, onOpen, what = "task report" }: { report: UseQueryResult<string>; path: string; paths: ReadonlySet<string>; onOpen: (next: OpenedFile) => void; what?: string }) {
  const citations = useCitations(path, paths, onOpen);
  if (report.isPending) return <p role="status" className="text-faint">Loading the {what}…</p>;
  if (report.error) return <p role="alert" className="text-err">The {what} could not be read.</p>;
  return <div className="max-h-[min(28rem,55vh)] max-w-[75ch] overflow-y-auto border-t border-border-soft pt-3 pr-2"><Markdown images={false} components={citations}>{withoutComments(report.data)}</Markdown></div>;
}

/** A recommendation's task, and the configuration it came from when the record names one. */
export const withConfiguration = ({ task, configuration }: { task: string; configuration?: string }) => (configuration ? `${task} · ${configuration}` : task);

/** The id a row's task goes by: its task id, or its name in older reports. */
const taskKey = (row: Record<string, string>) => row.task_id?.trim() || row.task_name;

/** The results rows grouped by the analysis that covers them, in first-seen order: one page per problem
 *  and configuration since run-analysis 0.10.0, one per task and configuration before it or unanalyzed. */
function byTask(rows: Record<string, string>[]) {
  const tasks = new Map<string, Record<string, string>[]>();
  for (const row of rows) {
    const key = row.analysis_path?.trim() || `${taskKey(row)}\n${row.configuration?.trim() ?? ""}`, executions = tasks.get(key);
    if (executions) executions.push(row);
    else tasks.set(key, [row]);
  }
  return [...tasks.values()];
}

/** An execution's outcome word and reward, as a task row shows it. */
function outcome(row: Record<string, string>) {
  const passed = row.passed?.toLowerCase(), reward = Number.parseFloat(row.reward);
  const word = passed === "true" ? "passed" : passed === "false" ? "missed" : "not recorded";
  return { passed, word, reward: Number.isFinite(reward) ? reward.toFixed(2) : "–", label: Number.isFinite(reward) ? `${word} · ${reward.toFixed(2)}` : word };
}

/** One analysis's row: its executions' outcomes and commonest cause at a glance, its report on demand;
 *  a page covering several tasks names each, and each execution's task. */
function TaskAnalysis({ analysisId, executions, reportHref, paths, onOpen, showConfiguration }: { analysisId: string; executions: Record<string, string>[]; reportHref: string; paths: ReadonlySet<string>; onOpen: (next: OpenedFile) => void; showConfiguration: boolean }) {
  const { identity } = useIdentity();
  const [open, setOpen] = useState(false);
  const path = executions.find((row) => row.analysis_path?.trim())?.analysis_path.trim();
  const report = useQuery({
    queryKey: ["ge-analysis-task", identity.userId, analysisId, path],
    queryFn: async ({ signal }) => (await fetchAnalysisFile(analysisId, path!, signal)).content,
    enabled: open && Boolean(path),
  });
  const outcomes = executions.map(outcome);
  const passes = outcomes.filter((o) => o.passed === "true").length;
  const recorded = outcomes.filter((o) => o.passed === "true" || o.passed === "false").length;
  const cause = (findingCounts(executions, "error_type")[0] ?? findingCounts(executions, "failure_mode")[0])?.[0];
  const dot = !recorded ? "bg-faint" : passes === recorded ? "bg-ok" : passes ? "bg-warn" : "bg-err";
  const unrecorded = executions.length - recorded;
  const summary = executions.length === 1 ? outcomes[0].label : `${passes} of ${recorded} passed${unrecorded ? ` · ${unrecorded} not recorded` : ""} · ${outcomes.map((o) => o.reward).join(" · ")}`;
  const names = [...new Set(executions.map((row) => row.task_name))];
  return <li>
    <button type="button" aria-expanded={open} onClick={() => setOpen(!open)} className="grid w-full grid-cols-[auto_minmax(0,1fr)_auto] items-baseline gap-x-3 px-4 py-2.5 text-left text-sm hover:bg-elev2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent">
      <span className={`inline-block h-2 w-2 rounded-full ${dot}`} aria-hidden />
      <span className="min-w-0"><span className="font-medium text-text">{names.join(", ")}</span>{showConfiguration ? <span className="ml-2 text-faint">{executions[0].configuration}</span> : null}{cause ? <span className="ml-2 text-muted">{cause.replaceAll("_", " ")}</span> : null}</span>
      <span className="tabular-nums text-muted">{summary}</span>
    </button>
    {open ? <div className="space-y-3 border-t border-border bg-panel px-4 py-4 text-sm">
      {executions.map((row, index) => executions.length > 1 || row.weaknesses || row.strengths || row.improvement ? <div key={`${row.trial_id}-${index}`} className="space-y-1.5">
        {executions.length > 1 ? <p className="text-xs font-semibold text-muted">Execution {index + 1}{names.length > 1 ? ` · ${row.task_name}` : ""} · {outcomes[index].label}</p> : null}
        {row.weaknesses ? <p className="max-w-[75ch] text-text"><span className="text-err">Weaknesses: </span>{row.weaknesses}</p> : null}
        {row.strengths ? <p className="max-w-[75ch] text-text"><span className="text-ok">Strengths: </span>{row.strengths}</p> : null}
        {row.improvement ? <p className="max-w-[75ch] text-text"><span className="text-faint">Improvement: </span>{row.improvement}</p> : null}
      </div> : null)}
      {path ? <TaskReport report={report} path={path} paths={paths} onOpen={onOpen} /> : <Link href={reportHref} className="text-accent underline-offset-4 hover:underline">Read this task in the full report</Link>}
    </div> : null}
  </li>;
}

/** One capability group's own analysis, read once it is open; a report with one group opens it at once. */
function GroupAnalysis({ analysisId, path, initiallyOpen, paths, onOpen }: { analysisId: string; path: string; initiallyOpen: boolean; paths: ReadonlySet<string>; onOpen: (next: OpenedFile) => void }) {
  const { identity } = useIdentity();
  const [open, setOpen] = useState(initiallyOpen);
  const report = useQuery({
    queryKey: ["ge-analysis-task", identity.userId, analysisId, path],
    queryFn: async ({ signal }) => (await fetchAnalysisFile(analysisId, path, signal)).content,
    enabled: open,
  });
  const name = path.split("/")[1].replaceAll(/[-_]/g, " ");
  return <li>
    <button type="button" aria-expanded={open} onClick={() => setOpen(!open)} className="w-full px-4 py-2.5 text-left text-sm font-medium text-text hover:bg-elev2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent">
      {open ? "▾" : "▸"} {name.charAt(0).toUpperCase() + name.slice(1)}
    </button>
    {open ? <div className="border-t border-border bg-panel px-4 py-4 text-sm"><TaskReport report={report} path={path} paths={paths} onOpen={onOpen} what="group analysis" /></div> : null}
  </li>;
}

/** The expansion and file selected for an analysis. */
export interface AnalysisFilePanelState {
  readonly expanded: string | null;
  readonly opened: (OpenedFile & { analysisId: string }) | null;
}

/** Read existing GE Analyze outputs without rerunning the analyst or altering the master report. */
export function GEAnalysisResults({ analysisId, place, filePanel }: {
  analysisId: string;
  place?: { index: number; total: number };
  filePanel?: { state?: AnalysisFilePanelState; onChange: (state: AnalysisFilePanelState) => void };
}) {
  const client = useQueryClient();
  const { identity } = useIdentity();
  const [field, setField] = useState("error_type");
  const uid = useId();
  const [localFiles, setLocalFiles] = useState<AnalysisFilePanelState>({ opened: null, expanded: null });
  const filesState = filePanel?.state ?? localFiles;
  const setFilesState = filePanel?.onChange ?? setLocalFiles;
  const panel = useRef<HTMLElement>(null);
  /** Show *next* in the report files panel and bring the panel into view. */
  const open = (next: OpenedFile) => {
    setFilesState({ opened: { analysisId, ...next }, expanded: analysisId });
    panel.current?.scrollIntoView({ block: "start" });
  };
  const filesShown = filesState.expanded === analysisId;
  const query = useQuery({
    queryKey: ["ge-analysis-results", identity.userId, analysisId],
    queryFn: async ({ signal }) => {
      const detail = await client.fetchQuery(analysisQuery(identity.userId, analysisId));
      const paths = [detail.entryFile, "results.csv", "recommendations.json"].filter((path) => detail.files.some((f) => f.path === path));
      const files = await Promise.all(paths.map(async (path) => (await fetchAnalysisFile(analysisId, path, signal))));
      const recommendationFile = files.find((f) => f.path === "recommendations.json");
      const recommendations = recommendationFile ? recommendationsSchema.parse(JSON.parse(recommendationFile.content)) : null;
      return { detail, recommendations, summary: files.find((f) => f.path === detail.entryFile)?.content, rows: csvRecords(files.find((f) => f.path === "results.csv")?.content ?? "") };
    },
  });
  const files = query.data?.detail.files;
  const paths = useMemo(() => readablePaths(files ?? []), [files]);
  const proseCitations = useCitations(query.data?.detail.entryFile, paths, open);
  if (query.isPending) return <p role="status">Loading {ANALYZE_NAME} results…</p>;
  if (query.error) return <p role="alert">Could not read {ANALYZE_NAME} results: {query.error.message}</p>;
  const { detail, summary, rows, recommendations } = query.data!;
  const counts = findingCounts(rows, field);
  const classified = rows.filter((r) => r.error_type?.trim()).length;
  const recordedPasses = rows.filter((r) => ["true", "false"].includes(r.passed?.toLowerCase())).length;
  const passed = rows.filter((r) => r.passed?.toLowerCase() === "true").length;
  // Since run-analysis 0.10.0 each row names what "passed" counted; an older report names nothing.
  const passRule = rows.find((r) => r.pass_rule?.trim())?.pass_rule.trim();
  const reportHref = `/benchmarks/analyses/${analysisId}`;
  const prose = summary ? withoutComments(summary) : undefined;
  const tasks = byTask(rows);
  /** The distinct tasks one page's executions ran; a page shared by grader variants holds several. */
  const tasksOf = (executions: Record<string, string>[]) => [...new Set(executions.map(taskKey))];
  // A task run on several configurations has a row, and an analysis, for each one.
  const perTask = new Map<string, number>();
  for (const executions of tasks) for (const key of tasksOf(executions)) perTask.set(key, (perTask.get(key) ?? 0) + 1);
  // The sheet already shows the master summary, so the files panel opens on the results table.
  const panelStart = detail.files.some((f) => f.path === "results.csv") ? { path: "results.csv" } : null;
  const groups = detail.files.map((f) => f.path).filter((path) => /^sections\/[^/]+\/analysis\.md$/.test(path));
  const topCause = findingCounts(rows, "error_type")[0];
  return <div className="space-y-4">
    <header className="sticky top-0 z-10 flex flex-wrap items-baseline justify-between gap-x-6 gap-y-2 border-b border-border-soft bg-bg py-3">
      <div className="min-w-0">
        {place && place.total > 1 ? <p className="mb-1 text-xs font-semibold text-accent">Viewing analysis {place.index} of {place.total}</p> : null}
        <h4 className="text-base font-semibold text-text">Analysis from {new Date(detail.createdAt).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })}</h4>
        <p className="mt-1 text-sm text-muted">{detail.producer}{detail.model ? ` · analyst: ${displayModelName(detail.model)}` : ""}{detail.stale ? <span className="text-warn"> · reads an older revision of its source</span> : null}</p>
      </div>
      <Link href={reportHref} className="text-sm text-accent underline-offset-4 hover:underline">Open complete {ANALYZE_NAME} report</Link>
    </header>
    <article data-theme="light" className="paper paper-report report space-y-6 rounded-xl border px-6 py-6">
      {rows.length ? <>
        <p className="text-[15px] leading-relaxed text-text">{passed} of {recordedPasses} executions passed{passRule ? ` (${passRule})` : ""}.{" "}
          {topCause ? <>The most common error cause is <strong className="font-semibold">{topCause[0].replaceAll("_", " ")}</strong>, recorded on {topCause[1]} of {rows.length} executions.</> : "No error causes were recorded."}</p>
        <dl className="grid grid-cols-1 divide-y divide-border overflow-hidden rounded-lg border border-border bg-elev sm:grid-cols-3 sm:divide-x sm:divide-y-0">
          <Figure label={passRule ? `Passed (${passRule})` : "Passed"} value={`${passed}/${recordedPasses}`} />
          <Figure label="Error cause classified" value={`${classified}/${rows.length}`} />
          <Figure label="Executions analyzed" value={String(rows.length)} />
        </dl>
        <ReportSection id={`${uid}-patterns`} title="Patterns" aside={<select aria-label="Analysis finding" className="rounded-md border border-border bg-panel px-2 py-1.5 text-sm text-text" value={field} onChange={(e) => setField(e.target.value)}>{PATTERN_FIELDS.map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select>}>
          <ul className="space-y-2.5">{counts.slice(0, 12).map(([label, count], index) => <li key={label} className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-4 gap-y-1 text-sm">
            <span className="truncate text-text" title={label}>{label.replaceAll("_", " ")}</span>
            <span className="tabular-nums text-muted">{count} of {rows.length}</span>
            <span className="col-span-2 h-2 overflow-hidden rounded-full bg-elev2"><span className="block h-full rounded-full" style={{ width: `${count / rows.length * 100}%`, background: CHART_COLORS[index % CHART_COLORS.length] }} /></span>
          </li>)}</ul>
          {!counts.length ? <p className="text-sm text-muted">No labels recorded for this category.</p> : null}
        </ReportSection>
        <ReportSection id={`${uid}-tasks`} title={<>Task analyses <span className="font-normal text-muted">· {perTask.size} tasks · {rows.length} executions</span></>}>
          <ul className="report-rows max-h-[min(32rem,60vh)] overflow-y-auto rounded-lg border border-border">{tasks.map((executions) => <TaskAnalysis key={`${analysisId}-${tasksOf(executions).join(",")}-${executions[0].configuration ?? ""}`} analysisId={analysisId} executions={executions} reportHref={reportHref} paths={paths} onOpen={open} showConfiguration={tasksOf(executions).some((key) => (perTask.get(key) ?? 0) > 1)} />)}</ul>
        </ReportSection>
      </> : <p className="text-sm text-muted">This report has no results.csv. Its narrative remains available below.</p>}
      {recommendations ? <ReportSection id={`${uid}-recommendations`} title={<>Recommendations <span className="font-normal text-muted">· {recommendations.suggestions.length} changes · {recommendations.verdicts.length} follow-up verdicts</span></>}>
        <ol className="report-rows overflow-hidden rounded-lg border border-border">{recommendations.suggestions.map((suggestion) => <li key={suggestion.id} className="space-y-1.5 px-4 py-3 text-sm">
          <p className="flex flex-wrap items-center gap-2"><span className="font-medium text-text">{withConfiguration(suggestion)}</span><span className="rounded bg-elev2 px-1.5 py-0.5 text-xs text-muted">{suggestion.where.replaceAll("_", " ")}</span></p>
          <p className="max-w-[75ch] text-text">{suggestion.change}</p>
          <p className="max-w-[75ch] text-muted">Expected next run: {suggestion.expect}</p>
        </li>)}{recommendations.verdicts.map((verdict) => <li key={`${verdict.task}-${verdict.configuration ?? ""}-${verdict.id}`} className="space-y-1.5 px-4 py-3 text-sm">
          <p className="font-medium text-text">{withConfiguration(verdict)} · {verdict.verdict.replaceAll("_", " ")}</p>
          <p className="max-w-[75ch] text-muted">{verdict.evidence}</p>
        </li>)}</ol>
      </ReportSection> : null}
      {prose ? <ReportSection id={`${uid}-master`} title="Master analysis"><div className="report-prose max-w-[85ch]"><Markdown images={false} components={proseCitations}>{prose}</Markdown></div></ReportSection> : null}
      {groups.length ? <ReportSection id={`${uid}-groups`} title={<>Capability group analysis{groups.length > 1 ? <span className="font-normal text-muted"> · {groups.length}</span> : null}</>}>
        <ul className="report-rows overflow-hidden rounded-lg border border-border">{groups.map((path) => <GroupAnalysis key={`${analysisId}-${path}`} analysisId={analysisId} path={path} initiallyOpen={groups.length === 1} paths={paths} onOpen={open} />)}</ul>
      </ReportSection> : null}
      <p className="border-t border-border pt-4 text-xs text-muted">Categories are the analyst’s judgment; execution failures and measured usage are in Metrics.</p>
    </article>
    <section ref={panel} aria-labelledby={`${uid}-files`} className="scroll-mt-24 space-y-3">
      <h4 id={`${uid}-files`}><button type="button" aria-expanded={filesShown} onClick={/** Toggle this report's files without changing the selected file. */ () => setFilesState({ ...filesState, expanded: filesShown ? null : analysisId })} className="text-base font-semibold text-text hover:text-accent">
        {filesShown ? "▾" : "▸"} Report files <span className="font-normal text-muted">· summary, results table and every section and task report</span>
      </button></h4>
      {filesShown ? <AnalysisReport analysisId={analysisId} detail={detail} opened={filesState.opened?.analysisId === analysisId ? filesState.opened : panelStart} onOpen={open} /> : null}
    </section>
  </div>;
}
