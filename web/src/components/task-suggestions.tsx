"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";

import { withoutComments } from "@/components/analysis-report-layout";
import { Markdown } from "@/components/ui/markdown";
import { analysesKey, fetchAnalyses, fetchAnalysis, fetchAnalysisFile } from "@/data/analyses-client";
import type { ManifestEntry } from "@/data/dataset-client";
import { useIdentity } from "@/lib/identity";
import { formatViewerDate } from "@/lib/utils";

/** The task's report path as the analysis's `run.json` names it, or null when the index
 *  names none or the tree lacks that file. */
export function indexedReportPath(index: string, files: readonly ManifestEntry[], taskId: string): string | null {
  let report: unknown;
  try {
    report = (JSON.parse(index) as { tasks?: Record<string, { report?: unknown }> }).tasks?.[taskId]?.report;
  } catch {
    return null;
  }
  if (typeof report !== "string") return null;
  return files.some((file) => !file.directory && file.path === report) ? report : null;
}

/** The newest ready analysis of *jobId*: this task's suggestions, or its summary. */
export function TaskSuggestions({ jobId, taskId }: { jobId: string; taskId: string }) {
  const { identity } = useIdentity();
  const list = useQuery({
    queryKey: analysesKey(identity.userId, { kind: "jobs", jobIds: [jobId] }),
    queryFn: ({ signal }) => fetchAnalyses({ kind: "jobs", jobIds: [jobId] }, signal),
  });
  const newest = list.data?.find((analysis) => analysis.status === "ready");
  const detail = useQuery({
    queryKey: ["analyses", identity.userId, newest?.analysisId],
    queryFn: ({ signal }) => fetchAnalysis(newest!.analysisId, signal),
    enabled: newest !== undefined,
  });
  const hasIndex = detail.data?.files.some((file) => file.path === "run.json") ?? false;
  const index = useQuery({
    queryKey: ["analyses", identity.userId, newest?.analysisId, "file", "run.json"],
    queryFn: ({ signal }) => fetchAnalysisFile(newest!.analysisId, "run.json", signal),
    enabled: hasIndex,
  });
  // The index names the task's file; a report whose index names none shows its summary.
  const settled = detail.data !== undefined && (!hasIndex || !index.isPending);
  const path =
    detail.data && settled
      ? (index.data ? indexedReportPath(index.data.content, detail.data.files, taskId) : null) ??
        detail.data.entryFile
      : null;
  const file = useQuery({
    queryKey: ["analyses", identity.userId, newest?.analysisId, "file", path],
    queryFn: ({ signal }) => fetchAnalysisFile(newest!.analysisId, path!, signal),
    enabled: path !== null,
  });

  if (!newest || !file.data) return null;
  return (
    <details className="border-b border-border-soft px-3 py-2" aria-label="Analysis suggestions">
      <summary className="cursor-pointer font-mono text-[11px] text-muted">
        Suggestions from the {formatViewerDate(newest.createdAt)} analysis
        {path === detail.data?.entryFile ? " (summary)" : ""}
      </summary>
      <div className="mt-2 text-[12.5px]">
        <Markdown images={false}>{withoutComments(file.data.content)}</Markdown>
        <Link href={`/benchmarks/analyses/${newest.analysisId}`} className="font-mono text-[11px] text-accent underline">
          Open the full analysis
        </Link>
      </div>
    </details>
  );
}
