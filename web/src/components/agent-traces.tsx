"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import type { ReactNode } from "react";

import { Chip, type ChipProps } from "@/components/ui/chip";
import { type ChatAccess, useChatAccess } from "@/data/chat-access";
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

import { TraceDropZone } from "./trace-drop-zone";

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

/** What the switch alone says for every trace surface: saved conversations keep a kept-out caller's
 *  chat readable but open no trace data, so their read neither opens nor fails a trace surface. */
export function traceAccess(access: ChatAccess): "open" | "shut" | "failed" | "pending" {
  if (access.keptOut) return "shut";
  if (access.failed) return "failed";
  if (access.shown) return "open";
  return access.known ? "shut" : "pending";
}

/** My tasks' Agent traces section, shown only to a caller the trace-to-skill switch lets in. */
export function AgentTraces() {
  const access = traceAccess(useChatAccess(TRACE_TO_SKILL));
  if (access === "failed") {
    return (
      <TracesSection>
        <p role="alert" className="px-4 py-3 font-mono text-[11.5px] text-err">
          Could not check whether agent traces are open to your account. Reload the page to try again.
        </p>
      </TracesSection>
    );
  }
  return access === "open" ? <AgentTraceFolders /> : null;
}

/** The section's card and heading, with the folder count once it is known. */
function TracesSection({ count, children }: { count?: number; children: ReactNode }) {
  return (
    <section data-docs-target="tasks-agent-traces" tabIndex={-1} aria-label="Agent traces" className="surface-card mb-4 overflow-hidden">
      <div className="flex items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
        <span className="section-label">Agent traces</span>
        {count === undefined ? null : <span className="font-mono text-[10.5px] text-faint">{count}</span>}
      </div>
      {children}
    </section>
  );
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
    <TracesSection count={folders.data?.length}>
      {/* A failed re-read keeps the folders it showed, as My tasks' other lists do. */}
      {folders.isError ? (
        <p role="alert" className="flex flex-wrap items-center gap-2 px-4 py-3 font-mono text-[11.5px] text-err">
          Could not load your trace folders.
          <button type="button" className="button-secondary" onClick={() => void folders.refetch()}>
            Retry
          </button>
        </p>
      ) : null}
      {folders.data ? <TraceDropZone folders={folders.data} userId={identity.userId} /> : null}
      {folders.data?.length === 0 ? (
        <p className="px-4 py-3 font-mono text-[11px] text-faint">No trace folders yet.</p>
      ) : null}
      {folders.data?.length ? (
        <ul className="divide-y divide-border-soft">
          {folders.data.map((folder) => (
            <TraceFolderRow key={folder.folder_id} folder={folder} userId={identity.userId} />
          ))}
        </ul>
      ) : null}
    </TracesSection>
  );
}

/** One folder and its groups, re-read when its own `trace_folder` subject changes. */
function TraceFolderRow({ folder, userId }: { folder: TraceFolder; userId: string }) {
  const key = traceKeys.folder(userId, folder.folder_id);
  // Review note: one read per folder, kept without a measured cost (CLAUDE.md Code 12, Evidence 4):
  // a folder's notice re-reads only that folder, and no incident has shown a caller with many folders.
  const detail = useQuery({ queryKey: key, queryFn: ({ signal }) => fetchTraceFolder(folder.folder_id, signal) });
  useLiveSubjects([liveSubject.traceFolder(folder.folder_id)], key);
  // A deleted or unshared folder answers 404 before the list's re-read drops its row.
  if (detail.error instanceof DatasetRequestError && detail.error.status === 404) return null;
  return (
    <li aria-label={folder.name} className="px-4 py-3">
      <h3 className="mb-1.5 text-[13px] font-medium">{folder.name}</h3>
      {detail.isError ? (
        <p role="alert" className="flex flex-wrap items-center gap-2 font-mono text-[11.5px] text-err">
          Could not load this folder.
          <button type="button" className="button-secondary" onClick={() => void detail.refetch()}>
            Retry
          </button>
        </p>
      ) : null}
      {detail.data?.groups.length === 0 ? <p className="font-mono text-[11px] text-faint">No uploads yet.</p> : null}
      {detail.data?.groups.length ? (
        <ul className="space-y-1.5">
          {detail.data.groups.map((group) => <TraceGroupRow key={group.group_id} group={group} />)}
        </ul>
      ) : null}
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
