"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";

import { pluginSettingsHref } from "@/app/(app)/settings/settings-sections";
import { AnalysisDeleteMenu } from "@/components/analysis-delete";
import { AnalysisReport } from "@/components/analysis-report";
import { Button, buttonVariants } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { WorkspaceHeader } from "@/components/workspace-header";
import {
  cancelAnalysis,
  analyzedTarget,
  type AnalysisDetail,
  type AnalysisTarget,
} from "@/data/analyses-client";
import { useIdentity } from "@/lib/identity";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { useAnalysisFiles } from "@/data/analysis-files-hooks";
import { analysesQuery, analysisSummaryQuery } from "@/data/analysis-queries";
import { displayModelName } from "@/lib/self-hosted";
import { taskPageHref } from "@/lib/task-links";
import { formatViewerDate } from "@/lib/utils";

/** The target an analysis read, as the list routes name it. */
// Review (CI, PR 819), shown invalid: the table's checks `round_target` and
// `run_group_target` make each kind carry its id, so these assertions cannot fail on a
// row the API returns; a union type would restate that constraint, not enforce it.
function targetOf(detail: AnalysisDetail): AnalysisTarget | null {
  if (detail.targetKind === "comparison" || detail.targetKind === "refinement" || detail.targetKind === "event") return null;
  if (detail.targetKind === "round") return { kind: "round", roundId: detail.roundId! };
  if (detail.targetKind === "run_group") return { kind: "run_group", groupId: detail.groupId! };
  return { kind: "jobs", jobIds: detail.jobIds, trialIds: detail.trialIds };
}

/** The evaluated harness and model label for a jobs analysis, when uniform across runs. */
function targetConfigLabel(detail: AnalysisDetail): string | null {
  const parts = [detail.targetAgent, detail.targetModel ? displayModelName(detail.targetModel) : null].filter(Boolean);
  return parts.length > 0 ? parts.join(" · ") : null;
}

/** Label for `analyses.model`: the analyst on analysis targets, else the plugin model. */
function modelRoleLabel(targetKind: AnalysisDetail["targetKind"]): string {
  return targetKind === "event" || targetKind === "refinement" ? "model" : "analyst";
}

/** Link back to the evaluated task (and exact job for single-job analyses), or /tasks. */
function taskBackHref(detail: AnalysisDetail): string {
  if (!detail.taskId) return "/tasks";
  return detail.jobIds.length === 1
    ? taskPageHref(detail.taskId, { job: detail.jobIds[0] })
    : taskPageHref(detail.taskId);
}

/** The header's link back, title and what the analysis read, per target kind. */
function heading(detail: AnalysisDetail): { href: string; eyebrow: string; title: string } {
  // Event and refinement analyses are plugin runs, stored as `name@version` (plugin_runs.py).
  if (detail.targetKind === "event") return {
    href: pluginSettingsHref(detail.producer.split("@")[0]), eyebrow: "plugins / event run", title: "Event run",
  };
  if (detail.targetKind === "refinement") return {
    href: pluginSettingsHref(detail.producer.split("@")[0]), eyebrow: "plugins / skill refinement", title: "Skill refinement",
  };
  if (detail.targetKind === "comparison") return {
    href: detail.customBenchmarkId ? `/benchmarks/custom/${detail.customBenchmarkId}?view=analyze&comparison=${detail.analysisId}` : detail.datasetId ? `/benchmarks/${detail.datasetId}?view=analyze&comparison=${detail.analysisId}` : "/tasks",
    eyebrow: "benchmark / comparison", title: "Comparison analysis",
  };
  if (detail.targetKind === "round") {
    return {
      href: `/benchmarks/${detail.datasetId}`,
      eyebrow: "benchmark / round analysis",
      title: `Round #${detail.roundNumber} analysis`,
    };
  }
  if (detail.targetKind === "run_group") {
    return {
      href: detail.customBenchmarkId
        ? `/benchmarks/custom/${detail.customBenchmarkId}`
        : `/benchmarks/${detail.datasetId}`,
      eyebrow: "benchmark / run analysis",
      title: "Run group analysis",
    };
  }
  const count = detail.jobIds.length;
  const config = targetConfigLabel(detail);
  const href = taskBackHref(detail);
  const eyebrow = detail.taskId ? "task / analysis" : "evaluations / analysis";
  if (detail.taskName) {
    const base = config ? `${detail.taskName} · ${config}` : detail.taskName;
    return { href, eyebrow, title: count > 1 ? `${base} (${count} runs)` : base };
  }
  const base = `Analysis of ${count} task run${count === 1 ? "" : "s"}`;
  return { href, eyebrow, title: config ? `${base} · ${config}` : base };
}

/** One analysis of a round, run group or chosen jobs: its summary, sections and results. */
export function AnalysisView({ analysisId }: { analysisId: string }) {
  const { identity } = useIdentity();
  const summary = analysisSummaryQuery(identity.userId, analysisId);
  const analysis = useQuery(summary);
  // A launched analysis fills when its run is filed; that write notifies its `analysis:` subject.
  useLiveSubjects([analysis.data?.status === "queued" && liveSubject.analysis(analysisId)], summary.queryKey);
  const queryClient = useQueryClient();
  const cancel = useMutation({
    mutationFn: () => cancelAnalysis(analysisId),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ["analyses", identity.userId, analysisId] }),
  });
  // The open file belongs to one analysis; navigating to another opens its entry file.
  const [opened, setOpened] = useState<{ analysisId: string; path: string; fragment?: string } | null>(null);
  const ready = analysis.data?.status === "ready";
  const detail = analysis.data;
  // A ready analysis's files come from the replica when one is mounted, else from REST.
  const files = useAnalysisFiles(identity.userId, analysisId, ready);
  const target = detail ? targetOf(detail) : null;
  const others = useQuery({
    ...analysesQuery(identity.userId, target!),
    enabled: target !== null,
  });
  // A jobs list holds every analysis naming any of these jobs; only the same set is this target's.
  const earlier = (others.data ?? []).filter(
    (entry) =>
      entry.analysisId !== analysisId && target !== null && analyzedTarget(entry, target),
  );
  const head = detail ? heading(detail) : null;
  const router = useRouter();

  /** Return to the source without selecting the comparison that was just deleted. */
  function leaveDeletedAnalysis() {
    const url = new URL(head?.href ?? "/benchmarks", window.location.origin);
    url.searchParams.delete("comparison");
    router.replace(`${url.pathname}${url.search}${url.hash}`);
  }
  // Reachable whatever this analysis's status, so a queued or failed one still links its others.
  const othersNav =
    earlier.length > 0 ? (
      <nav aria-label="Other analyses of this target" className="mb-3 flex flex-wrap gap-x-3 font-mono text-[11px] text-faint">
        <span>Other analyses:</span>
        {earlier.map((entry) => (
          <Link key={entry.analysisId} href={`/benchmarks/analyses/${entry.analysisId}`} className="text-muted hover:text-text">
            {formatViewerDate(entry.createdAt)} · {entry.producer}
            {entry.roundRevision ? ` · revision ${entry.roundRevision}` : ""}
            {entry.status !== "ready" ? ` · ${entry.status}` : ""}
          </Link>
        ))}
      </nav>
    ) : null;

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        eyebrow={
          head ? (
            <Link
              href={head.href}
              className={buttonVariants({ variant: "default", size: "sm" })}
            >
              {head.eyebrow}
            </Link>
          ) : "analysis"
        }
        title={head ? head.title : "Analysis"}
        actions={detail ? <AnalysisDeleteMenu analysis={detail} onDeleted={leaveDeletedAnalysis} /> : null}
        description={
          detail
            ? `${detail.producer}${detail.model ? ` · ${modelRoleLabel(detail.targetKind)}: ${displayModelName(detail.model)}` : ""} · by ${detail.author} · ${formatViewerDate(detail.createdAt)}`
            : "An analysis of a round, a run group or chosen task runs."
        }
        meta={
          detail ? (
            <>
              {detail.sourceAnalysisIds?.map((id) => <Link key={id} href={`/benchmarks/analyses/${id}`} className="text-accent underline">{id === detail.baselineAnalysisId ? "Baseline" : "Source"} {id.slice(0, 8)}</Link>)}
              {detail.targetKind === "round" ? (
                <Chip title={detail.configDigest ?? undefined}>revision {detail.roundRevision}</Chip>
              ) : null}
              {detail.tokens ? (
                <Chip title={`Analysis usage: ${detail.tokens.cachedInput.toLocaleString()} input tokens were cached`}>
                  Analysis: {detail.tokens.input.toLocaleString()} in · {detail.tokens.output.toLocaleString()} out tokens
                </Chip>
              ) : null}
              {detail.stale ? (
                <Chip tone="warn" title="A source round changed after this analysis read it">
                  {detail.currentRevision ? `round now at revision ${detail.currentRevision}` : "source report is stale"}
                </Chip>
              ) : null}
              {detail.status === "queued" ? <Chip tone="accent">running on {detail.agent}</Chip> : null}
              {detail.status === "failed" ? <Chip tone="err">failed</Chip> : null}
              {detail.status === "cancelled" ? <Chip tone="warn">cancelled</Chip> : null}
            </>
          ) : null
        }
      />
      {analysis.isError ? (
        <p role="alert" className="px-4 py-3 text-sm text-err">This analysis could not be loaded.</p>
      ) : null}
      {detail?.status === "queued" ? (
        <div className="flex items-center gap-3 px-4 py-3">
          <p role="status" className="font-mono text-[12px] text-muted">
            The analysis is running on {detail.agent}; this page fills in when its report is filed.
          </p>
          {detail.canCancel ? (
            <Button variant="ghost" disabled={cancel.isPending || cancel.isSuccess} onClick={() => cancel.mutate()}>
              {cancel.isSuccess ? "Cancelling…" : "Cancel"}
            </Button>
          ) : null}
          {cancel.error ? <span role="alert" className="font-mono text-[11px] text-err">{cancel.error.message}</span> : null}
        </div>
      ) : null}
      {detail?.status === "cancelled" ? (
        <p role="status" className="px-4 py-3 font-mono text-[12px] text-muted">
          This analysis was cancelled before its report was filed.
        </p>
      ) : null}
      {detail?.status === "failed" ? (
        <p role="alert" className="px-4 py-3 text-sm text-err">
          The analysis ended without a report: {detail.error ?? "no reason was recorded"}.
        </p>
      ) : null}
      {detail && !ready && othersNav ? <div className="px-4">{othersNav}</div> : null}
      {detail && ready && files.files ? (
        <div className="px-4 py-3">
          <AnalysisReport
            analysisId={analysisId}
            detail={{ ...detail, files: files.files }}
            opened={opened?.analysisId === analysisId ? opened : null}
            onOpen={(next) => setOpened({ analysisId, ...next })}
            lead={othersNav}
          />
        </div>
      ) : null}
      {detail && ready && !files.files ? (
        files.error ? (
          <p role="alert" className="px-4 py-3 text-sm text-err">The analysis files could not be read: {files.error.message}</p>
        ) : (
          <p role="status" className="px-4 py-3 font-mono text-[12px] text-muted">Loading the analysis files…</p>
        )
      ) : null}
    </div>
  );
}
