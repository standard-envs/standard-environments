"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";

import { Chip, type ChipProps } from "@/components/ui/chip";
import { useChatAccess } from "@/data/chat-access";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  fetchTraceFolder,
  fetchTraceFolders,
  traceKeys,
  type TraceFolder,
  type TraceGroup,
  type TraceStatus,
} from "@/data/traces-client";
import { useIdentity } from "@/lib/identity";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { formatRelative } from "@/lib/utils";

/** The conversational plugin whose launch switch gates every trace page and section. */
export const TRACE_TO_SKILL = "trace-to-skill";

/** One tone per group status, the tones a run's stage uses: waiting grey, working blue, done green, failed red. */
const STATUS_TONE: Readonly<Record<TraceStatus, ChipProps["tone"]>> = {
  uploaded: "neutral",
  converting: "accent",
  ready: "ok",
  failed: "err",
};

/** A trace group's conversion status in its own color. */
export function TraceStatusChip({ status }: { status: TraceStatus }) {
  return <Chip tone={STATUS_TONE[status]}>{status}</Chip>;
}

/** My tasks' Agent traces section, shown only to a caller the trace-to-skill switch lets in. */
export function AgentTraces() {
  const access = useChatAccess(TRACE_TO_SKILL);
  return access.shown ? <AgentTraceFolders /> : null;
}

/** The caller's own and shared folders, re-read when one is created, renamed, deleted, shared or unshared. */
function AgentTraceFolders() {
  const { identity } = useIdentity();
  const key = traceKeys.folders(identity.userId);
  const folders = useQuery({ queryKey: key, queryFn: ({ signal }) => fetchTraceFolders(signal) });
  useLiveSubjects([liveSubject.traceFolders(identity.userId)], key);
  // The trace API refuses operators with 404 (`_require_reader`), so they get no section.
  if (folders.error instanceof DatasetRequestError && folders.error.status === 404) return null;
  return (
    <section data-docs-target="tasks-agent-traces" tabIndex={-1} aria-label="Agent traces" className="surface-card mb-4 overflow-hidden">
      <div className="flex items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
        <span className="section-label">Agent traces</span>
        {folders.data ? <span className="font-mono text-[10.5px] text-faint">{folders.data.length}</span> : null}
      </div>
      {folders.isError ? (
        <p role="alert" className="px-4 py-3 font-mono text-[11.5px] text-err">
          Could not load your trace folders.{" "}
          <button type="button" className="underline" onClick={() => void folders.refetch()}>
            Retry
          </button>
        </p>
      ) : folders.data?.length === 0 ? (
        <p className="px-4 py-3 font-mono text-[11px] text-faint">No trace folders yet.</p>
      ) : (
        <ul className="divide-y divide-border-soft">
          {folders.data?.map((folder) => (
            <TraceFolderRow key={folder.folder_id} folder={folder} userId={identity.userId} />
          ))}
        </ul>
      )}
    </section>
  );
}

/** One folder and its groups, re-read when its own `trace_folder` subject changes. */
function TraceFolderRow({ folder, userId }: { folder: TraceFolder; userId: string }) {
  const key = traceKeys.folder(userId, folder.folder_id);
  const detail = useQuery({ queryKey: key, queryFn: ({ signal }) => fetchTraceFolder(folder.folder_id, signal) });
  useLiveSubjects([liveSubject.traceFolder(folder.folder_id)], key);
  // A deleted or unshared folder answers 404 before the list's re-read drops its row.
  if (detail.error instanceof DatasetRequestError && detail.error.status === 404) return null;
  return (
    <li aria-label={folder.name} className="px-4 py-3">
      <h3 className="mb-1.5 text-[13px] font-medium">{folder.name}</h3>
      {detail.isError ? (
        <p role="alert" className="font-mono text-[11.5px] text-err">
          Could not load this folder.{" "}
          <button type="button" className="underline" onClick={() => void detail.refetch()}>
            Retry
          </button>
        </p>
      ) : detail.data?.groups.length === 0 ? (
        <p className="font-mono text-[11px] text-faint">No uploads yet.</p>
      ) : (
        <ul className="space-y-1.5">
          {detail.data?.groups.map((group) => <TraceGroupRow key={group.group_id} group={group} />)}
        </ul>
      )}
    </li>
  );
}

/** A group's label, source, lane count, upload time and status, with a button to its lanes. */
function TraceGroupRow({ group }: { group: TraceGroup }) {
  return (
    <li aria-label={group.label} className="flex flex-wrap items-center gap-2">
      <span className="text-[12.5px] font-medium">{group.label}</span>
      <span className="font-mono text-[10.5px] text-muted">{group.source}</span>
      <span className="font-mono text-[10.5px] text-faint">
        {group.lane_count === 1 ? "1 lane" : `${group.lane_count} lanes`} · {formatRelative(group.uploaded_at)}
      </span>
      <TraceStatusChip status={group.status} />
      {group.status === "failed" && group.failure ? (
        <span className="text-[11px] text-err">{group.failure}</span>
      ) : null}
      <Link className="button-secondary ml-auto" href={`/tasks/traces/${group.group_id}`} aria-label={`Open ${group.label}`}>
        Open
      </Link>
    </li>
  );
}
