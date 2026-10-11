"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";

import { Markdown } from "@/components/ui/markdown";
import { fetchAnalyses, fetchAnalysis, fetchAnalysisFile } from "@/data/analyses-client";
import type { ManifestEntry } from "@/data/dataset-client";
import { analysesKey } from "@/components/analyze-control";
import { useIdentity } from "@/lib/identity";
import { formatViewerDate } from "@/lib/utils";

/** The plugin's folder-safe task name (ra_common.slug), so its report is found by name. */
export function taskSlug(name: string): string {
  return name.replace(/[^A-Za-z0-9._-]+/g, "-").replace(/^[-.]+|[-.]+$/g, "") || "unnamed";
}

/** The task's own report in an analysis tree, or null; on a slug clash the plugin
 *  suffixes the later task's file with its id's first 8 characters (ra_fetch.file_tasks). */
export function taskReportPath(files: readonly ManifestEntry[], name: string, taskId: string): string | null {
  const slug = taskSlug(name);
  const find = (leaf: string) => files.find((file) => !file.directory && file.path.endsWith(`/tasks/${leaf}`));
  return (find(`${slug}-${taskId.slice(0, 8)}.md`) ?? find(`${slug}.md`))?.path ?? null;
}

/** The newest ready analysis of *jobId*: this task's suggestions, or its summary. */
export function TaskSuggestions({ jobId, taskId, taskName }: { jobId: string; taskId: string; taskName: string }) {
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
  const path = detail.data ? taskReportPath(detail.data.files, taskName, taskId) ?? detail.data.entryFile : null;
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
        <Markdown images={false}>{file.data.content.replace(/<!--[\s\S]*?-->\s*/g, "")}</Markdown>
        <Link href={`/benchmarks/analyses/${newest.analysisId}`} className="font-mono text-[11px] text-accent underline">
          Open the full analysis
        </Link>
      </div>
    </details>
  );
}
