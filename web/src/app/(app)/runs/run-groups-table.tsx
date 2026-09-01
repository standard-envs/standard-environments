"use client";

import Link from "next/link";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { Chip, type ChipProps } from "@/components/ui/chip";
import { cancelRunGroup, type RunGroup } from "@/data/run-groups-client";
import { useRunGroupLineage, useRunGroups } from "@/data/run-groups-hooks";
import { isActiveRunStatus } from "@/data/runs-client";

export function RunGroupsTable({
  devUserId,
  datasetId,
}: {
  devUserId: string;
  datasetId: string;
}) {
  const [offset, setOffset] = useState(0);
  const page = { limit: 50, offset } as const;
  const groups = useRunGroups(devUserId, datasetId, page);

  return (
    <section className="surface-card m-4 overflow-hidden sm:m-5">
      <div className="flex items-center justify-between px-3.5 py-2">
        <span className="section-label">run groups</span>
        <span className="font-mono text-[11px] text-faint">
          {groups.data ? groups.data.total : "—"}
        </span>
      </div>
      {groups.error ? (
        <p role="alert" className="p-4 font-mono text-[11.5px] text-err">
          {groups.error.message}
        </p>
      ) : groups.data === undefined ? (
        <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>
      ) : groups.data.items.length === 0 ? (
        <p className="p-4 font-mono text-[11.5px] text-faint">
          No run groups yet. Choose tasks and rounds to launch one.
        </p>
      ) : (
        <>
          <table className="w-full border-collapse text-[12.5px]">
          <thead>
            <tr className="border-b border-border-soft text-left">
              {[
                "Status",
                "Tasks",
                "Target",
                "Rounds",
                "Progress",
                "Owner",
                "Environment",
                "Submitted",
              ].map((label) => (
                <th
                  key={label}
                  className="section-label px-3.5 py-2 font-semibold"
                >
                  {label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {groups.data.items.map((group) => (
              <GroupRow
                key={group.groupId}
                group={group}
                devUserId={devUserId}
                datasetId={datasetId}
              />
            ))}
          </tbody>
          </table>
          {groups.data.total > groups.data.limit ? (
            <div className="flex items-center justify-end gap-2 px-3.5 py-2 font-mono text-[11px] text-faint">
              <span>
                {groups.data.offset + 1}–
                {Math.min(groups.data.offset + groups.data.items.length, groups.data.total)} of {groups.data.total}
              </span>
              <button
                type="button"
                disabled={groups.data.offset === 0}
                onClick={() => setOffset(Math.max(0, offset - groups.data.limit))}
                className="rounded border border-border px-2 py-1 disabled:opacity-40"
              >
                Previous
              </button>
              <button
                type="button"
                disabled={groups.data.offset + groups.data.items.length >= groups.data.total}
                onClick={() => setOffset(offset + groups.data.limit)}
                className="rounded border border-border px-2 py-1 disabled:opacity-40"
              >
                Next
              </button>
            </div>
          ) : null}
        </>
      )}
    </section>
  );
}

function GroupRow({
  group,
  devUserId,
  datasetId,
}: {
  group: RunGroup;
  devUserId: string;
  datasetId: string;
}) {
  const queryClient = useQueryClient();
  const [expanded, setExpanded] = useState(false);
  const [lineageCursors, setLineageCursors] = useState<(string | null)[]>([
    null,
  ]);
  const [lineagePageIndex, setLineagePageIndex] = useState(0);
  const lineage = useRunGroupLineage(
    devUserId,
    group.groupId,
    { limit: 50, cursor: lineageCursors[lineagePageIndex] ?? null },
    expanded,
  );
  const cancellation = useMutation({
    mutationFn: () => cancelRunGroup(group.groupId, devUserId),
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: ["run-group", devUserId, group.groupId],
          exact: true,
        }),
        queryClient.invalidateQueries({
          queryKey: ["run-groups", devUserId, datasetId],
        }),
      ]);
    },
  });
  const summary = groupSummary(group);
  const hasNonterminalChild = group.children.some((child) =>
    isActiveRunStatus(child.status),
  );
  return (
    <tr className="border-b border-border-soft align-top">
      <td className="px-3.5 py-2.5">
        <Chip tone={summary.tone}>{summary.label}</Chip>
      </td>
      <td className="px-3.5 py-2.5 font-mono text-[11.5px]">
        <span>
          {group.progress.terminalCount} of {group.selectedTaskCount} tasks terminal
        </span>
        <details
          className="mt-1 text-faint"
          onToggle={(event) => setExpanded(event.currentTarget.open)}
        >
          <summary className="cursor-pointer">{group.groupId.slice(0, 8)}</summary>
          <div className="mt-2 grid gap-1.5">
            <span>
              {group.totalTaskCount === null
                ? `${group.selectedTaskCount} selected tasks · historical total not retained`
                : `${group.selectedTaskCount} of ${group.totalTaskCount} selected tasks`}
            </span>
            <span>
              {group.attempts.completeCount} of {group.attempts.totalCount} attempts complete
            </span>
            <div className="flex flex-wrap gap-1">
              <Chip tone="ok">{group.attempts.scoredCount} scored</Chip>
              {group.progress.failedCount > 0 ? (
                <Chip tone="err">{group.progress.failedCount} failed</Chip>
              ) : null}
              <Chip tone="warn">{group.attempts.voidCount} void</Chip>
              <Chip>{group.attempts.unscoredCount} unscored</Chip>
            </div>
            <div className="flex flex-wrap gap-2">
              {group.elapsedSeconds === null ? null : (
                <span>{formatElapsed(group.elapsedSeconds)} elapsed</span>
              )}
              {group.costUsd === null ? null : (
                <span>${group.costUsd.toFixed(2)} retained cost</span>
              )}
            </div>
            {group.harborAggregates.length === 0 ? (
              <span>
                {hasNonterminalChild
                  ? "Harbor metrics available when every task is terminal"
                  : "Harbor metrics not available"}
              </span>
            ) : (
              group.harborAggregates.map((aggregate) => (
                <div key={`${aggregate.jobId}:${aggregate.evalName}`}>
                  <div
                    className="flex flex-wrap gap-2 text-muted"
                    aria-label={`Harbor aggregate for task ${aggregate.taskId.slice(0, 8)}, eval ${aggregate.evalName}, job ${aggregate.jobId.slice(0, 8)}`}
                  >
                    <Link
                      href={`/tasks/${aggregate.taskId}`}
                      className="hover:underline"
                    >
                      task {aggregate.taskId.slice(0, 8)}
                    </Link>
                    <span>{aggregate.evalName}</span>
                    <span>job {aggregate.jobId.slice(0, 8)}</span>
                  </div>
                  {aggregate.metrics.map((metrics, index) => (
                    <div key={index} className="flex flex-wrap gap-2">
                      {Object.entries(metrics).map(([dimension, value]) => (
                        <span key={dimension}>{dimension} {value}</span>
                      ))}
                    </div>
                  ))}
                  {Object.keys(aggregate.passAtK).length === 0 ? (
                    <span>pass@k not available</span>
                  ) : (
                    <div className="flex flex-wrap gap-2">
                      {Object.entries(aggregate.passAtK).map(([k, value]) => (
                        <span key={k}>pass@{k} {value}</span>
                      ))}
                    </div>
                  )}
                </div>
              ))
            )}
            {hasNonterminalChild ? (
              <button
                type="button"
                disabled={cancellation.isPending}
                onClick={() => cancellation.mutate()}
                className="w-fit rounded border border-warn px-2 py-1 text-warn disabled:opacity-40"
              >
                {cancellation.isPending ? "Cancelling…" : "Cancel group"}
              </button>
            ) : null}
            {cancellation.error ? (
              <span role="alert" className="text-err">
                {cancellation.error.message}
              </span>
            ) : null}
          </div>
          <ul className="mt-1 grid gap-1">
            {group.children.map((child) => (
              <li key={child.jobId}>
                <Link href={`/tasks/${child.taskId}`} className="hover:underline">
                  {child.taskId.slice(0, 8)} · {child.status}
                </Link>
              </li>
            ))}
          </ul>
          <div className="mt-3 border-t border-border-soft pt-2">
            <span className="section-label">execution lineage</span>
            {lineage.error ? (
              <p role="alert" className="mt-1 text-err">
                {lineage.error.message}
              </p>
            ) : !expanded || lineage.data === undefined ? (
              <p className="mt-1">loading lineage…</p>
            ) : lineage.data.items.length === 0 ? (
              <p className="mt-1">No retained execution lineage.</p>
            ) : (
              <>
                <ul className="mt-1 grid gap-1.5">
                  {lineage.data.items.map((execution) => (
                    <li
                      key={`${execution.slotId}:${execution.attemptNumber}`}
                      className="rounded border border-border-soft px-2 py-1.5"
                    >
                      <div className="flex flex-wrap items-center gap-2">
                        <Chip tone={execution.isCurrent ? "ok" : "neutral"}>
                          {execution.isCurrent ? "current" : "replaced"} · {execution.status}
                        </Chip>
                        <span>
                          task {execution.taskOrdinal + 1} · target {execution.targetOrdinal + 1} · round {execution.sampleOrdinal + 1}
                        </span>
                        <Link
                          href={`/runs?q=${encodeURIComponent(execution.jobId)}`}
                          className="hover:underline"
                        >
                          job {execution.jobId.slice(0, 8)}
                        </Link>
                      </div>
                      <div className="mt-1 flex flex-wrap gap-2 text-[10.5px]">
                        <span>attempt {execution.attemptNumber}</span>
                        {execution.reasonCode === null ? null : (
                          <span>{execution.reasonCode.replaceAll("_", " ")}</span>
                        )}
                        {execution.predecessorJobId === null ? null : (
                          <span>
                            replaces {execution.predecessorJobId.slice(0, 8)}
                          </span>
                        )}
                      </div>
                      <div className="mt-1 grid gap-1 text-[10.5px] text-faint">
                        {execution.nextAttemptAt === null ? null : (
                          <span>
                            next attempt{" "}
                            <time
                              dateTime={execution.nextAttemptAt}
                              suppressHydrationWarning
                            >
                              {new Date(execution.nextAttemptAt).toLocaleString()}
                            </time>
                          </span>
                        )}
                        {execution.automaticRetryDecision === null ? null : (
                          <span>
                            automatic retry decision:{" "}
                            {execution.automaticRetryDecision}
                          </span>
                        )}
                        {execution.automaticRetryEvaluatedAt === null ? null : (
                          <span>
                            automatic retry evaluated{" "}
                            <time
                              dateTime={execution.automaticRetryEvaluatedAt}
                              suppressHydrationWarning
                            >
                              {new Date(
                                execution.automaticRetryEvaluatedAt,
                              ).toLocaleString()}
                            </time>
                          </span>
                        )}
                        {execution.automaticRetryError === null ? null : (
                          <span className="text-err">
                            automatic retry error:{" "}
                            {execution.automaticRetryError}
                          </span>
                        )}
                      </div>
                    </li>
                  ))}
                </ul>
                {lineage.data.total > lineage.data.limit ? (
                  <div className="mt-2 flex items-center justify-end gap-2 text-[10.5px]">
                    <span>
                      page {lineagePageIndex + 1} · {lineage.data.total} retained executions
                    </span>
                    <button
                      type="button"
                      disabled={lineagePageIndex === 0}
                      onClick={() => setLineagePageIndex(lineagePageIndex - 1)}
                      className="rounded border border-border px-2 py-1 disabled:opacity-40"
                    >
                      Previous lineage
                    </button>
                    <button
                      type="button"
                      disabled={lineage.data.nextCursor === null}
                      onClick={() => {
                        const nextCursor = lineage.data?.nextCursor;
                        if (nextCursor === undefined || nextCursor === null) return;
                        setLineageCursors([
                          ...lineageCursors.slice(0, lineagePageIndex + 1),
                          nextCursor,
                        ]);
                        setLineagePageIndex(lineagePageIndex + 1);
                      }}
                      className="rounded border border-border px-2 py-1 disabled:opacity-40"
                    >
                      Next lineage
                    </button>
                  </div>
                ) : null}
              </>
            )}
          </div>
        </details>
      </td>
      <td className="px-3.5 py-2.5 font-mono text-[11.5px]">
        {group.targets.length === 0 ? (
          <span>—</span>
        ) : (
          <div className="grid gap-1.5">
            {group.targets.map((target) => (
              <span key={`${target.harness}:${target.modelName ?? ""}`}>
                <span>{target.harness}</span>
                <span className="block text-[10.5px] text-faint">
                  {target.modelName ?? "runtime default"}
                </span>
              </span>
            ))}
          </div>
        )}
      </td>
      <td className="px-3.5 py-2.5 font-mono text-[11.5px]">
        <span>
          {group.nAttempts} rounds · pass@{group.nAttempts} enabled
        </span>
        <span className="block text-[10.5px] text-faint">
          {group.plannedTrialCount} planned trials
        </span>
      </td>
      <td className="px-3.5 py-2.5">
        <div className="flex flex-wrap gap-1">
          <Chip>{group.progress.queuedCount} queued</Chip>
          <Chip tone="accent">{group.progress.runningCount} running</Chip>
          <Chip tone="ok">{group.progress.succeededCount} succeeded</Chip>
          {group.progress.failedCount > 0 ? (
            <Chip tone="err">{group.progress.failedCount} failed</Chip>
          ) : null}
          {group.progress.cancelledCount > 0 ? (
            <Chip tone="warn">{group.progress.cancelledCount} cancelled</Chip>
          ) : null}
        </div>
      </td>
      <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
        {group.submittedBy}
      </td>
      <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
        {group.environment}
      </td>
      <td className="px-3.5 py-2.5 font-mono text-[11px] text-faint">
        <time dateTime={group.createdAt} suppressHydrationWarning>
          {new Date(group.createdAt).toLocaleString()}
        </time>
      </td>
    </tr>
  );
}

function formatElapsed(seconds: number): string {
  if (seconds < 60) return `${seconds}s`;
  if (seconds % 60 === 0) return `${seconds / 60}m`;
  return `${Math.floor(seconds / 60)}m ${Math.round(seconds % 60)}s`;
}

function groupSummary(group: RunGroup): {
  label: string;
  tone: ChipProps["tone"];
} {
  if (group.progress.runningCount > 0) return { label: "running", tone: "accent" };
  if (group.progress.queuedCount > 0) return { label: "queued", tone: "neutral" };
  if (group.progress.failedCount > 0) return { label: "failed", tone: "err" };
  if (group.progress.cancelledCount > 0) return { label: "cancelled", tone: "warn" };
  return { label: "complete", tone: "ok" };
}
