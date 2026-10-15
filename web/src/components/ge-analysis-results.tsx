"use client";

import { useQuery, type UseQueryResult } from "@tanstack/react-query";
import Link from "next/link";
import { z } from "zod";
import { useState } from "react";
import { fetchAnalysis, fetchAnalysisFile } from "@/data/analyses-client";
import { csvRecords } from "@/lib/csv";
import { useIdentity } from "@/lib/identity";
import { Markdown } from "@/components/ui/markdown";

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

/** Bar color for a pattern: problems read red, strengths green, neutral observations gray. */
function patternTone(field: string): string {
  if (field === "strengths") return "bg-ok";
  if (field === "observations") return "bg-faint";
  return "bg-err";
}

/** One task's row: its outcome and cause at a glance, its full task report on demand. */
/** One task's own report: loading, unreadable, or its Markdown with relative links sent to the full report. */
function TaskReport({ report, reportHref }: { report: UseQueryResult<string>; reportHref: string }) {
  if (report.isPending) return <p role="status" className="text-faint">Loading the task report…</p>;
  if (report.error) return <p role="alert" className="text-err">The task report could not be read.</p>;
  const markdown = report.data.replace(/<!--[\s\S]*?-->\s*/g, "").replace(/\]\((?!https?:|\/|#)([^)]+)\)/g, `](${reportHref})`);
  return <div className="max-h-[min(28rem,55vh)] max-w-[80ch] overflow-y-auto border-t border-border-soft pt-3 pr-2"><Markdown images={false}>{markdown}</Markdown></div>;
}

function TaskAnalysis({ analysisId, row, reportHref }: { analysisId: string; row: Record<string, string>; reportHref: string }) {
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
    <button type="button" aria-expanded={open} onClick={() => setOpen(!open)} className="grid w-full grid-cols-[auto_minmax(0,1fr)_auto] items-baseline gap-x-3 px-4 py-2.5 text-left text-sm hover:bg-border-soft/30 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent">
      <span className={`inline-block h-2 w-2 rounded-full ${passed === "true" ? "bg-ok" : passed === "false" ? "bg-err" : "bg-faint"}`} aria-hidden />
      <span className="min-w-0"><span className="font-medium text-text">{row.task_name}</span>{cause ? <span className="ml-2 text-faint">{cause.replaceAll("_", " ")}</span> : null}</span>
      <span className="tabular-nums text-faint">{passed === "true" ? "passed" : passed === "false" ? "missed" : "not recorded"}{Number.isFinite(Number.parseFloat(row.reward)) ? ` · ${Number.parseFloat(row.reward).toFixed(2)}` : ""}</span>
    </button>
    {open ? <div className="space-y-3 border-t border-border-soft bg-background/40 px-4 py-4 text-sm">
      {row.weaknesses ? <p className="max-w-[75ch] text-text"><span className="text-err">Weaknesses: </span>{row.weaknesses}</p> : null}
      {row.strengths ? <p className="max-w-[75ch] text-text"><span className="text-ok">Strengths: </span>{row.strengths}</p> : null}
      {row.improvement ? <p className="max-w-[75ch] text-text"><span className="text-faint">Improvement: </span>{row.improvement}</p> : null}
      {path ? <TaskReport report={report} reportHref={reportHref} /> : <Link href={reportHref} className="text-accent underline-offset-4 hover:underline">Read this task in the full report</Link>}
    </div> : null}
  </li>;
}

/** Read existing GE Analyze outputs without rerunning the analyst or altering the master report. */
export function GEAnalysisResults({ analysisId }: { analysisId: string }) {
  const { identity } = useIdentity();
  const [field, setField] = useState("error_type");
  const query = useQuery({
    queryKey: ["ge-analysis-results", identity.userId, analysisId],
    queryFn: async ({ signal }) => {
      const detail = await fetchAnalysis(analysisId, signal);
      const paths = [detail.entryFile, "results.csv", "recommendations.json"].filter((path) => detail.files.some((f) => f.path === path));
      const files = await Promise.all(paths.map(async (path) => (await fetchAnalysisFile(analysisId, path, signal))));
      const recommendationFile = files.find((f) => f.path === "recommendations.json");
      const recommendations = recommendationFile ? recommendationsSchema.parse(JSON.parse(recommendationFile.content)) : null;
      return { detail, recommendations, summary: files.find((f) => f.path === detail.entryFile)?.content, rows: csvRecords(files.find((f) => f.path === "results.csv")?.content ?? "") };
    },
  });
  if (query.isPending) return <p role="status">Loading GE Analyze results…</p>;
  if (query.error) return <p role="alert">Could not read GE Analyze results: {query.error.message}</p>;
  const { detail, summary, rows, recommendations } = query.data!;
  const counts = findingCounts(rows, field);
  const classified = rows.filter((r) => r.error_type?.trim()).length;
  const recordedPasses = rows.filter((r) => ["true", "false"].includes(r.passed?.toLowerCase())).length;
  const passed = rows.filter((r) => r.passed?.toLowerCase() === "true").length;
  const reportHref = `/benchmarks/analyses/${analysisId}`;
  // Report-relative links belong to the full report viewer rather than the benchmark route.
  const prose = summary?.replace(/<!--[\s\S]*?-->\s*/g, "").replace(/\]\((sections\/[^)]+)\)/g, `](${reportHref})`);
  return <div className="space-y-6">
    <header className="flex flex-wrap items-baseline justify-between gap-x-6 gap-y-2 border-b border-border-soft pb-4">
      <div className="min-w-0">
        <h4 className="text-base font-semibold text-text">Analysis from {new Date(detail.createdAt).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })}</h4>
        <p className="mt-1 text-sm text-faint">{detail.producer}{detail.model ? ` · ${detail.model}` : ""}{detail.stale ? <span className="text-warn"> · reads an older revision of its source</span> : null}</p>
      </div>
      <Link href={reportHref} className="text-sm text-accent underline-offset-4 hover:underline">Open complete GE Analyze report</Link>
    </header>
    {rows.length ? <>
      <dl className="flex flex-wrap gap-x-10 gap-y-3 text-sm">
        <div><dt className="text-faint">Executions analyzed</dt><dd className="mt-1 text-2xl font-semibold tabular-nums text-text">{rows.length}</dd></div>
        <div><dt className="text-faint">Passed</dt><dd className="mt-1 text-2xl font-semibold tabular-nums text-ok">{`${passed}/${recordedPasses}`}</dd></div>
        <div><dt className="text-faint">Error cause classified</dt><dd className={`mt-1 text-2xl font-semibold tabular-nums ${classified ? "text-err" : "text-text"}`}>{`${classified}/${rows.length}`}</dd></div>
      </dl>
      <section aria-labelledby="ge-patterns" className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h5 id="ge-patterns" className="text-sm font-semibold text-text">Patterns</h5>
          <select aria-label="Analysis finding" className="rounded-md border border-border-soft bg-panel px-2 py-1.5 text-sm text-text" value={field} onChange={(e) => setField(e.target.value)}>{PATTERN_FIELDS.map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select>
        </div>
        <ul className="space-y-2.5">{counts.slice(0, 12).map(([label, count]) => <li key={label} className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-4 gap-y-1 text-sm">
          <span className="truncate text-text" title={label}>{label.replaceAll("_", " ")}</span>
          <span className="tabular-nums text-faint">{count} of {rows.length}</span>
          <span className="col-span-2 h-1.5 overflow-hidden rounded-full bg-border-soft/60"><span className={`block h-full rounded-full ${patternTone(field)}`} style={{ width: `${count / rows.length * 100}%` }} /></span>
        </li>)}</ul>
        {!counts.length ? <p className="text-sm text-faint">No labels recorded for this category.</p> : null}
      </section>
      <details open className="group rounded-lg border border-border-soft">
        <summary className="cursor-pointer select-none px-4 py-3 text-sm font-semibold text-text">Task analyses <span className="font-normal text-faint">· {rows.length}</span></summary>
        <ul className="max-h-[min(32rem,60vh)] divide-y divide-border-soft overflow-y-auto border-t border-border-soft">{rows.map((row, index) => <TaskAnalysis key={`${row.trial_id}-${index}`} analysisId={analysisId} row={row} reportHref={reportHref} />)}</ul>
      </details>
    </> : <p className="text-sm text-faint">This report has no results.csv. Its narrative remains available below.</p>}
    {recommendations ? <details className="rounded-lg border border-border-soft">
      <summary className="cursor-pointer select-none px-4 py-3 text-sm font-semibold text-text">Recommendations <span className="font-normal text-faint">· {recommendations.suggestions.length} changes · {recommendations.verdicts.length} follow-up verdicts</span></summary>
      <ol className="divide-y divide-border-soft border-t border-border-soft">{recommendations.suggestions.map((suggestion) => <li key={suggestion.id} className="space-y-1.5 px-4 py-3 text-sm">
        <p className="flex flex-wrap items-center gap-2"><span className="font-medium text-text">{suggestion.task}</span><span className="rounded bg-border-soft/60 px-1.5 py-0.5 text-xs text-faint">{suggestion.where.replaceAll("_", " ")}</span></p>
        <p className="max-w-[75ch] text-text">{suggestion.change}</p>
        <p className="max-w-[75ch] text-faint">Expected next run: {suggestion.expect}</p>
      </li>)}{recommendations.verdicts.map((verdict) => <li key={`${verdict.task}-${verdict.id}`} className="space-y-1.5 px-4 py-3 text-sm">
        <p className="font-medium text-text">{verdict.task} · {verdict.verdict.replaceAll("_", " ")}</p>
        <p className="max-w-[75ch] text-faint">{verdict.evidence}</p>
      </li>)}</ol>
    </details> : null}
    {prose ? <details open className="rounded-lg border border-border-soft">
      <summary className="cursor-pointer select-none px-4 py-3 text-sm font-semibold text-text">Master analysis</summary>
      <div className="max-w-[80ch] border-t border-border-soft px-5 py-4"><Markdown images={false}>{prose}</Markdown></div>
    </details> : null}
    <p className="text-xs text-faint">Categories are the analyst’s judgment; execution failures and measured usage are in Metrics.</p>
  </div>;
}
