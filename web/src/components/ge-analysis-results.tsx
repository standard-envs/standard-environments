"use client";

import { useQuery } from "@tanstack/react-query";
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
  return <div className="space-y-5">
    <div className="flex flex-wrap justify-between gap-3 text-sm"><Link href={reportHref} className="text-accent underline">Open complete GE Analyze report</Link><span className="text-muted">{detail.producer} · {new Date(detail.createdAt).toLocaleString()}{detail.stale ? " · stale source revision" : ""}</span></div>
    <p className="text-xs text-muted">Saved analysis findings. Categories reflect the analyst’s judgment; execution failures and measured usage remain in Metrics. Pattern charts use this report’s results.csv; recommendations and follow-up verdicts use its recommendations.json.</p>
    {rows.length ? <>
      <div className="grid gap-3 sm:grid-cols-3">{[["Analyzed executions", rows.length], ["Recorded passes", `${passed}/${recordedPasses}`], ["Classified error causes", `${classified}/${rows.length}`]].map(([label, value]) => <div key={label} className="rounded-lg border border-border-soft bg-panel p-4"><p className="text-xs text-muted">{label}</p><p className="mt-2 font-mono text-2xl">{value}</p></div>)}</div>
      <section className="rounded-lg border border-border-soft bg-panel p-5"><div className="mb-4 flex flex-wrap items-center justify-between gap-3"><h4 className="font-medium">Patterns found by GE Analyze</h4><select aria-label="Analysis finding" className="rounded border border-border-soft bg-panel p-2 text-sm" value={field} onChange={(e) => setField(e.target.value)}>{[["error_type", "Error causes"], ["failure_mode", "Failure modes"], ["weaknesses", "Weaknesses"], ["strengths", "Strengths"], ["observations", "Behavior observations"]].map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></div><p className="mb-4 text-xs text-muted">Executions with each exact recorded label · top 12 · an execution may have multiple strengths or weaknesses. Similar wording is not automatically merged.</p><div className="space-y-3">{counts.slice(0, 12).map(([label, count]) => <div key={label}><div className="flex justify-between gap-4 text-sm"><span>{label.replaceAll("_", " ")}</span><span>{count}/{rows.length}</span></div><div className="mt-1 h-2 rounded bg-background"><div className="h-full rounded bg-accent" style={{ width: `${count / rows.length * 100}%` }} /></div></div>)}{!counts.length ? <p className="text-sm text-muted">No labels recorded for this category.</p> : null}</div></section>
      <details className="rounded-lg border border-border-soft p-4"><summary className="cursor-pointer text-sm">Task findings and improvement recommendations</summary><div className="mt-3 max-h-96 space-y-3 overflow-y-auto">{rows.map((row, index) => <article key={`${row.trial_id}-${index}`} className="border-t border-border-soft pt-3 text-sm"><p className="font-medium">{row.task_name} · {row.capability_label}</p><p>{row.failure_mode || row.strengths || "No narrative classification recorded"}</p><p className="mt-1 text-muted">{row.improvement}</p>{observations(row).map((o, n) => <p key={n} className="mt-2 text-xs"><strong>{o.kind} · {o.basis}</strong>: {o.finding}<span className="block text-muted">{o.evidence.map((ref) => `${ref.path} · ${ref.locator}`).join("; ")}</span></p>)}<Link href={reportHref} className="text-xs text-accent underline">Read task evidence in full report</Link></article>)}</div></details>
    </> : <p className="text-sm text-muted">This report has no results.csv. Its narrative remains available below.</p>}
    {recommendations ? <details className="rounded-lg border border-border-soft p-4"><summary className="cursor-pointer font-medium">Recommendations · {recommendations.suggestions.length} changes · {recommendations.verdicts.length} follow-up verdicts</summary><div className="mt-3 max-h-96 space-y-4 overflow-y-auto">{recommendations.suggestions.map((suggestion) => <article key={suggestion.id} className="border-t border-border-soft pt-3 text-sm"><p className="font-medium">{suggestion.task} · {suggestion.where.replaceAll("_", " ")}</p><p>{suggestion.change}</p><p className="text-muted">Expected next run: {suggestion.expect}</p></article>)}{recommendations.verdicts.map((verdict) => <article key={`${verdict.task}-${verdict.id}`} className="border-t border-border-soft pt-3 text-sm"><p className="font-medium">{verdict.task} · {verdict.verdict.replaceAll("_", " ")}</p><p>{verdict.evidence}</p></article>)}</div></details> : null}
    {prose ? <details open className="rounded-lg border border-border-soft bg-panel p-5"><summary className="mb-4 cursor-pointer font-medium">Master analysis</summary><Markdown images={false}>{prose}</Markdown></details> : null}
  </div>;
}
