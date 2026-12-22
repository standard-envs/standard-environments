"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useCallback, useEffect, useState, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { Chip, type ChipProps } from "@/components/ui/chip";
import type { ApiKey, CreatedApiKey } from "@/data/api-keys-client";
import { useApiKeys } from "@/data/api-keys-hooks";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  fetchTraceFolder,
  fetchTraceFolders,
  traceKeys,
  type TraceFolder,
  type TraceGroup,
  type TraceStatus,
} from "@/data/traces-client";
import { capabilitiesFor, useIdentity } from "@/lib/identity";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { MAX_TIMEOUT_MS } from "@/lib/timers";
import { formatRelative } from "@/lib/utils";

import { TraceDropZone } from "./trace-drop-zone";
import {
  CreateWorkflowForm,
  toShownWorkflowKey,
  WorkflowSetupPanel,
  type ShownWorkflowKey,
} from "./workflow-keys";
import { WorkflowRepository } from "./workflow-repository";
import { WorkflowRuns } from "./workflow-runs";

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

/** The section's card and heading, with the workflow count once it is known. */
function TracesSection({ count, action, children }: { count?: number; action?: ReactNode; children: ReactNode }) {
  return (
    <section data-docs-target="tasks-agent-traces" tabIndex={-1} aria-label="Agent traces" className="surface-card mb-4 overflow-hidden">
      <div className="flex flex-wrap items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
        <span className="section-label">Agent traces</span>
        {count === undefined ? null : <span className="font-mono text-[10.5px] text-faint">{count}</span>}
        {action ? <div className="ml-auto">{action}</div> : null}
      </div>
      {children}
    </section>
  );
}

/** The caller's own and shared workflows, re-read when one changes. */
export function AgentTraces() {
  const { identity } = useIdentity();
  const { canWrite } = capabilitiesFor(identity);
  const key = traceKeys.folders(identity.userId);
  const folders = useQuery({ queryKey: key, queryFn: ({ signal }) => fetchTraceFolders(signal) });
  const apiKeys = useApiKeys(identity.userId);
  useLiveSubjects([liveSubject.traceFolders(identity.userId)], key);
  const [createdBanner, setCreatedBanner] = useState<{ workflow: TraceFolder; keyError: string | null } | null>(null);
  const [shownKeys, setShownKeys] = useState<Readonly<Record<string, ShownWorkflowKey>>>({});
  const [openSetup, setOpenSetup] = useState<ReadonlySet<string>>(new Set());
  const [now, setNow] = useState(() => Date.now());

  // One wait at the nearest live key expiry, matching Settings -> API keys (Code rule 11).
  useEffect(() => {
    const current = Date.now();
    const deadlines = (apiKeys.data ?? [])
      .flatMap((row) => (row.revokedAt === null && row.expiresAt !== null ? [Date.parse(row.expiresAt)] : []))
      .filter((at) => at > now);
    if (deadlines.length === 0) return;
    const delay = Math.min(...deadlines) - current;
    const timer = setTimeout(() => setNow(Date.now()), Math.max(0, Math.min(delay, MAX_TIMEOUT_MS)));
    return () => clearTimeout(timer);
  }, [apiKeys.data, now]);

  /** Save a one-time secret in local state for *workflowId*. */
  function rememberKey(workflowId: string, created: CreatedApiKey) {
    setShownKeys((current) => ({ ...current, [workflowId]: toShownWorkflowKey(created) }));
  }

  /** Clear the one-time secret for *workflowId* once the owner confirms copying it. */
  function dismissKey(workflowId: string) {
    setShownKeys((current) => {
      const next = { ...current };
      delete next[workflowId];
      return next;
    });
  }

  /** Toggle the inline Setup panel on an owned workflow row. */
  function toggleSetup(workflowId: string) {
    setOpenSetup((current) => {
      const next = new Set(current);
      if (next.has(workflowId)) next.delete(workflowId); else next.add(workflowId);
      return next;
    });
  }

  return (
    <TracesSection
      count={folders.data?.length}
      action={
        <CreateWorkflowForm
          userId={identity.userId}
          canWrite={canWrite}
          existingKeys={apiKeys.data}
          onCreated={(workflow, createdKey, keyError) => {
            if (createdKey) rememberKey(workflow.folder_id, createdKey);
            setCreatedBanner({ workflow, keyError });
          }}
        />
      }
    >
      {createdBanner ? (
        <div className="border-b border-border-soft px-4 pb-3 pt-1">
          <WorkflowSetupPanel
            userId={identity.userId}
            workflow={createdBanner.workflow}
            allKeys={apiKeys.data}
            keysLoading={apiKeys.isLoading}
            keysError={apiKeys.isError}
            canWrite={canWrite}
            now={now}
            shownKey={shownKeys[createdBanner.workflow.folder_id] ?? null}
            keyError={createdBanner.keyError}
            onKeyCreated={(created) => {
              rememberKey(createdBanner.workflow.folder_id, created);
              setCreatedBanner((current) => (current ? { ...current, keyError: null } : current));
            }}
            onDismissKey={() => dismissKey(createdBanner.workflow.folder_id)}
            onClose={() => setCreatedBanner(null)}
          />
        </div>
      ) : null}
      {/* A failed re-read keeps the workflows it showed, as My tasks' other lists do. */}
      {folders.isError ? (
        <p role="alert" className="flex flex-wrap items-center gap-2 px-4 py-3 font-mono text-[11.5px] text-err">
          Could not load your workflows.
          <button type="button" className="button-secondary" onClick={() => void folders.refetch()}>
            Retry
          </button>
        </p>
      ) : null}
      {folders.data ? <TraceDropZone folders={folders.data} userId={identity.userId} /> : null}
      {folders.data?.length === 0 ? (
        <p className="px-4 py-3 font-mono text-[11px] text-faint">No workflows yet.</p>
      ) : null}
      {folders.data?.length ? (
        <ul className="divide-y divide-border-soft">
          {folders.data.map((folder) => (
            <TraceFolderRow
              key={folder.folder_id}
              folder={folder}
              userId={identity.userId}
              allKeys={apiKeys.data}
              keysLoading={apiKeys.isLoading}
              keysError={apiKeys.isError}
              canWrite={canWrite}
              now={now}
              setupOpen={openSetup.has(folder.folder_id)}
              shownKey={shownKeys[folder.folder_id] ?? null}
              onToggleSetup={() => toggleSetup(folder.folder_id)}
              onKeyCreated={(created) => rememberKey(folder.folder_id, created)}
              onDismissKey={() => dismissKey(folder.folder_id)}
            />
          ))}
        </ul>
      ) : null}
    </TracesSection>
  );
}

/** One workflow and its groups, re-read when its own `trace_folder` subject changes. */
function TraceFolderRow({
  folder,
  userId,
  allKeys,
  keysLoading,
  keysError,
  canWrite,
  now,
  setupOpen,
  shownKey,
  onToggleSetup,
  onKeyCreated,
  onDismissKey,
}: {
  folder: TraceFolder;
  userId: string;
  allKeys: readonly ApiKey[] | undefined;
  keysLoading: boolean;
  keysError: boolean;
  canWrite: boolean;
  now: number;
  setupOpen: boolean;
  shownKey: ShownWorkflowKey | null;
  onToggleSetup: () => void;
  onKeyCreated: (created: CreatedApiKey) => void;
  onDismissKey: () => void;
}) {
  const owned = folder.owner_id === userId;
  const [runsShown, setRunsShown] = useState(false);
  const reportRuns = useCallback((count: number) => setRunsShown(count > 0), []);
  const key = traceKeys.folder(userId, folder.folder_id);
  // Review note: one read per folder, kept without a measured cost (CLAUDE.md Code 12, Evidence 4):
  // a folder's notice re-reads only that folder, and no incident has shown a caller with many folders.
  const detail = useQuery({ queryKey: key, queryFn: ({ signal }) => fetchTraceFolder(folder.folder_id, signal) });
  useLiveSubjects([liveSubject.traceFolder(folder.folder_id)], key);
  // A deleted or unshared workflow answers 404 before the list's re-read drops its row.
  if (detail.error instanceof DatasetRequestError && detail.error.status === 404) return null;
  return (
    <li aria-label={folder.name} className="px-4 py-3">
      <div className="mb-1.5 flex flex-wrap items-center gap-2">
        <h3 className="text-[13px] font-medium">{folder.name}</h3>
        {owned ? (
          <Button
            type="button"
            size="sm"
            aria-expanded={setupOpen}
            className="ml-auto"
            onClick={onToggleSetup}
          >
            Setup
          </Button>
        ) : null}
      </div>
      {owned && setupOpen ? (
        <div className="mb-2">
          <WorkflowSetupPanel
            userId={userId}
            workflow={folder}
            allKeys={allKeys}
            keysLoading={keysLoading}
            keysError={keysError}
            canWrite={canWrite}
            now={now}
            shownKey={shownKey}
            keyError={null}
            onKeyCreated={onKeyCreated}
            onDismissKey={onDismissKey}
          />
        </div>
      ) : null}
      {detail.isError ? (
        <p role="alert" className="flex flex-wrap items-center gap-2 font-mono text-[11.5px] text-err">
          Could not load this workflow.
          <button type="button" className="button-secondary" onClick={() => void detail.refetch()}>
            Retry
          </button>
        </p>
      ) : null}
      {detail.data?.refinement ? (
        <WorkflowRepository
          workflowId={folder.folder_id}
          userId={userId}
          repository={detail.data.refinement.repository}
          owned={folder.owner_id === userId}
        />
      ) : null}
      {detail.data?.groups.length === 0 && !runsShown ? (
        <p className="font-mono text-[11px] text-faint">No uploads yet.</p>
      ) : null}
      {detail.data ? (
        <WorkflowRuns
          workflowId={folder.folder_id}
          userId={userId}
          owned={owned}
          onRuns={reportRuns}
        />
      ) : null}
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
