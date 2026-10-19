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

const recommendationsSchema = z.object({
  suggestions: z.array(z.object({ id: z.string(), task: z.string(), where: z.string(), change: z.string(), expect: z.string() })),
  verdicts: z.array(z.object({ id: z.string(), task: z.string(), verdict: z.string(), evidence: z.string() })).default([]),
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

/** One task's own report: loading, unreadable, or its Markdown with citations opened in the report files panel. */
function TaskReport({ report, path, paths, onOpen }: { report: UseQueryResult<string>; path: string; paths: ReadonlySet<string>; onOpen: (next: OpenedFile) => void }) {
  const citations = useCitations(path, paths, onOpen);
  if (report.isPending) return <p role="status" className="text-faint">Loading the task report…</p>;
  if (report.error) return <p role="alert" className="text-err">The task report could not be read.</p>;
  return <div className="max-h-[min(28rem,55vh)] max-w-[75ch] overflow-y-auto border-t border-border-soft pt-3 pr-2"><Markdown images={false} components={citations}>{withoutComments(report.data)}</Markdown></div>;
}

/** One task's row: its outcome and cause at a glance, its full task report on demand. */
function TaskAnalysis({ analysisId, row, reportHref, paths, onOpen }: { analysisId: string; row: Record<string, string>; reportHref: string; paths: ReadonlySet<string>; onOpen: (next: OpenedFile) => void }) {
  const { identity } = useIdentity();
  const [open, setOpen] = useState(false);
  const path = row.analysis_path?.trim();
  const report = useQuery({
    queryKey: ["ge-analysis-task", identity.userId, analysisId, path],
    queryFn: async ({ signal }) => (await fetchAnalysisFile(analysisId, path!, signal)).content,
    enabled: open && Boolean(path),
  });
  const passed = row.passed?.toLowerCase();
  const cause = row.error_type?.trim() || row.failure_mode?.trim();
  return <li>
    <button type="button" aria-expanded={open} onClick={() => setOpen(!open)} className="grid w-full grid-cols-[auto_minmax(0,1fr)_auto] items-baseline gap-x-3 px-4 py-2.5 text-left text-sm hover:bg-elev2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent">
      <span className={`inline-block h-2 w-2 rounded-full ${passed === "true" ? "bg-ok" : passed === "false" ? "bg-err" : "bg-faint"}`} aria-hidden />
      <span className="min-w-0"><span className="font-medium text-text">{row.task_name}</span>{cause ? <span className="ml-2 text-muted">{cause.replaceAll("_", " ")}</span> : null}</span>
      <span className="tabular-nums text-muted">{passed === "true" ? "passed" : passed === "false" ? "missed" : "not recorded"}{Number.isFinite(Number.parseFloat(row.reward)) ? ` · ${Number.parseFloat(row.reward).toFixed(2)}` : ""}</span>
    </button>
    {open ? <div className="space-y-3 border-t border-border bg-panel px-4 py-4 text-sm">
      {row.weaknesses ? <p className="max-w-[75ch] text-text"><span className="text-err">Weaknesses: </span>{row.weaknesses}</p> : null}
      {row.strengths ? <p className="max-w-[75ch] text-text"><span className="text-ok">Strengths: </span>{row.strengths}</p> : null}
      {row.improvement ? <p className="max-w-[75ch] text-text"><span className="text-faint">Improvement: </span>{row.improvement}</p> : null}
      {path ? <TaskReport report={report} path={path} paths={paths} onOpen={onOpen} /> : <Link href={reportHref} className="text-accent underline-offset-4 hover:underline">Read this task in the full report</Link>}
    </div> : null}
  </li>;
}

/** Read existing GE Analyze outputs without rerunning the analyst or altering the master report. */
export function GEAnalysisResults({ analysisId, place }: { analysisId: string; place?: { index: number; total: number } }) {
  const client = useQueryClient();
  const { identity } = useIdentity();
  const [field, setField] = useState("error_type");
  const uid = useId();
  // The open report file belongs to one analysis; another analysis opens on its summary.
  const [opened, setOpened] = useState<OpenedFile & { analysisId: string } | null>(null);
  // The panel reads no file until it is expanded or a citation opens it.
  const [expanded, setExpanded] = useState<string | null>(null);
  const panel = useRef<HTMLElement>(null);
  /** Show *next* in the report files panel and bring the panel into view. */
  const open = (next: OpenedFile) => {
    setOpened({ analysisId, ...next });
    setExpanded(analysisId);
    panel.current?.scrollIntoView({ block: "start" });
  };
  const filesShown = expanded === analysisId;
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
  if (query.isPending) return <p role="status">Loading GE Analyze results…</p>;
  if (query.error) return <p role="alert">Could not read GE Analyze results: {query.error.message}</p>;
  const { detail, summary, rows, recommendations } = query.data!;
  const counts = findingCounts(rows, field);
  const classified = rows.filter((r) => r.error_type?.trim()).length;
  const recordedPasses = rows.filter((r) => ["true", "false"].includes(r.passed?.toLowerCase())).length;
  const passed = rows.filter((r) => r.passed?.toLowerCase() === "true").length;
  const reportHref = `/benchmarks/analyses/${analysisId}`;
  const prose = summary ? withoutComments(summary) : undefined;
  const topCause = findingCounts(rows, "error_type")[0];
  return <div className="space-y-4">
    <header className="sticky top-0 z-10 flex flex-wrap items-baseline justify-between gap-x-6 gap-y-2 border-b border-border-soft bg-bg py-3">
      <div className="min-w-0">
        {place && place.total > 1 ? <p className="mb-1 text-xs font-semibold text-accent">Viewing analysis {place.index} of {place.total}</p> : null}
        <h4 className="text-base font-semibold text-text">Analysis from {new Date(detail.createdAt).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })}</h4>
        <p className="mt-1 text-sm text-muted">{detail.producer}{detail.model ? ` · ${detail.model}` : ""}{detail.stale ? <span className="text-warn"> · reads an older revision of its source</span> : null}</p>
      </div>
      <Link href={reportHref} className="text-sm text-accent underline-offset-4 hover:underline">Open complete GE Analyze report</Link>
    </header>
    <article className="paper paper-report report space-y-6 rounded-xl border px-6 py-6">
      {rows.length ? <>
        <p className="text-[15px] leading-relaxed text-text">{passed} of {recordedPasses} executions passed.{" "}
          {topCause ? <>The most common error cause is <strong className="font-semibold">{topCause[0].replaceAll("_", " ")}</strong>, recorded on {topCause[1]} of {rows.length} executions.</> : "No error causes were recorded."}</p>
        <dl className="grid grid-cols-1 divide-y divide-border overflow-hidden rounded-lg border border-border bg-elev sm:grid-cols-3 sm:divide-x sm:divide-y-0">
          <Figure label="Passed" value={`${passed}/${recordedPasses}`} />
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
        <ReportSection id={`${uid}-tasks`} title={<>Task analyses <span className="font-normal text-muted">· {rows.length}</span></>}>
          <ul className="report-rows max-h-[min(32rem,60vh)] overflow-y-auto rounded-lg border border-border">{rows.map((row, index) => <TaskAnalysis key={`${row.trial_id}-${index}`} analysisId={analysisId} row={row} reportHref={reportHref} paths={paths} onOpen={open} />)}</ul>
        </ReportSection>
      </> : <p className="text-sm text-muted">This report has no results.csv. Its narrative remains available below.</p>}
      {recommendations ? <ReportSection id={`${uid}-recommendations`} title={<>Recommendations <span className="font-normal text-muted">· {recommendations.suggestions.length} changes · {recommendations.verdicts.length} follow-up verdicts</span></>}>
        <ol className="report-rows overflow-hidden rounded-lg border border-border">{recommendations.suggestions.map((suggestion) => <li key={suggestion.id} className="space-y-1.5 px-4 py-3 text-sm">
          <p className="flex flex-wrap items-center gap-2"><span className="font-medium text-text">{suggestion.task}</span><span className="rounded bg-elev2 px-1.5 py-0.5 text-xs text-muted">{suggestion.where.replaceAll("_", " ")}</span></p>
          <p className="max-w-[75ch] text-text">{suggestion.change}</p>
          <p className="max-w-[75ch] text-muted">Expected next run: {suggestion.expect}</p>
        </li>)}{recommendations.verdicts.map((verdict) => <li key={`${verdict.task}-${verdict.id}`} className="space-y-1.5 px-4 py-3 text-sm">
          <p className="font-medium text-text">{verdict.task} · {verdict.verdict.replaceAll("_", " ")}</p>
          <p className="max-w-[75ch] text-muted">{verdict.evidence}</p>
        </li>)}</ol>
      </ReportSection> : null}
      {prose ? <ReportSection id={`${uid}-master`} title="Master analysis"><div className="report-prose max-w-[85ch]"><Markdown images={false} components={proseCitations}>{prose}</Markdown></div></ReportSection> : null}
      <p className="border-t border-border pt-4 text-xs text-muted">Categories are the analyst’s judgment; execution failures and measured usage are in Metrics.</p>
    </article>
    <section ref={panel} aria-labelledby={`${uid}-files`} className="scroll-mt-24 space-y-3">
      <h4 id={`${uid}-files`}><button type="button" aria-expanded={filesShown} onClick={() => setExpanded(filesShown ? null : analysisId)} className="text-base font-semibold text-text hover:text-accent">
        {filesShown ? "▾" : "▸"} Report files <span className="font-normal text-muted">· summary, results table and every section and task report</span>
      </button></h4>
      {filesShown ? <AnalysisReport analysisId={analysisId} detail={detail} opened={opened?.analysisId === analysisId ? opened : null} onOpen={open} /> : null}
    </section>
  </div>;
}
