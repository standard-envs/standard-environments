"use client";

import Link from "next/link";
import { useState } from "react";

import { Chip, type ChipProps } from "@/components/ui/chip";
import type { RunGroup } from "@/data/run-groups-client";
import { useRunGroups } from "@/data/run-groups-hooks";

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
              <GroupRow key={group.groupId} group={group} />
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

function GroupRow({ group }: { group: RunGroup }) {
  const summary = groupSummary(group);
  return (
    <tr className="border-b border-border-soft align-top">
      <td className="px-3.5 py-2.5">
        <Chip tone={summary.tone}>{summary.label}</Chip>
      </td>
      <td className="px-3.5 py-2.5 font-mono text-[11.5px]">
        <span>
          {group.progress.terminalCount} of {group.selectedTaskCount} tasks terminal
        </span>
        <details className="mt-1 text-faint">
          <summary className="cursor-pointer">{group.groupId.slice(0, 8)}</summary>
          <ul className="mt-1 grid gap-1">
            {group.children.map((child) => (
              <li key={child.jobId}>
                <Link href={`/tasks/${child.taskId}`} className="hover:underline">
                  {child.taskId.slice(0, 8)} · {child.status}
                </Link>
              </li>
            ))}
          </ul>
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
