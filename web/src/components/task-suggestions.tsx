"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";

import { Markdown } from "@/components/ui/markdown";
import { analysesKey, fetchAnalyses, fetchAnalysis, fetchAnalysisFile } from "@/data/analyses-client";
import type { ManifestEntry } from "@/data/dataset-client";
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

/** The task's report as the analysis's own `run.json` files it: under its capability
 *  group, by the slug the plugin gave it; null when the index does not name the task. */
export function indexedReportPath(index: string, files: readonly ManifestEntry[], taskId: string): string | null {
  let task: { slug?: unknown; capability_key?: unknown } | undefined;
  try {
    task = (JSON.parse(index) as { tasks?: Record<string, typeof task> }).tasks?.[taskId];
  } catch {
    return null;
  }
  if (typeof task?.slug !== "string" || typeof task.capability_key !== "string") return null;
  const path = `sections/${task.capability_key}/tasks/${task.slug}.md`;
  return files.some((file) => !file.directory && file.path === path) ? path : null;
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
  const hasIndex = detail.data?.files.some((file) => file.path === "run.json") ?? false;
  const index = useQuery({
    queryKey: ["analyses", identity.userId, newest?.analysisId, "file", "run.json"],
    queryFn: ({ signal }) => fetchAnalysisFile(newest!.analysisId, "run.json", signal),
    enabled: hasIndex,
  });
  // The index names the task's file exactly; the name match is for a report without one.
  const settled = detail.data !== undefined && (!hasIndex || !index.isPending);
  const path =
    detail.data && settled
      ? (index.data ? indexedReportPath(index.data.content, detail.data.files, taskId) : null) ??
        taskReportPath(detail.data.files, taskName, taskId) ??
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
        <Markdown images={false}>{file.data.content.replace(/<!--[\s\S]*?-->\s*/g, "")}</Markdown>
        <Link href={`/benchmarks/analyses/${newest.analysisId}`} className="font-mono text-[11px] text-accent underline">
          Open the full analysis
        </Link>
      </div>
    </details>
  );
}
