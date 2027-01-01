"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { SlidersHorizontal } from "lucide-react";
import Link from "next/link";
import { useEffect, useRef, useState, type ReactNode } from "react";

import { workflowHref } from "@/app/(app)/tasks/workflows/workflow-addresses";
import { Button } from "@/components/ui/button";
import { Chip, type ChipProps } from "@/components/ui/chip";
import { useApiKeys, useCreateApiKey } from "@/data/api-keys-hooks";
import { useFollowPlugins } from "@/data/plugin-cards-hooks";
import {
  createTraceFolder,
  fetchTraceFolder,
  fetchTraceFolders,
  traceKeys,
  type TraceFolder,
  type TraceGroup,
  type TraceStatus,
} from "@/data/traces-client";
import { capabilitiesFor, useIdentity } from "@/lib/identity";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { MAX_TIMEOUT_MS } from "@/lib/timers";
import { cn, formatRelative } from "@/lib/utils";
import { keyRefusal, useObserveQueryRefusals } from "@/lib/zero-revocation-gate";

import { TraceDropZone } from "./trace-drop-zone";
import { useWorkflowDeletion, WorkflowManage } from "./workflow-manage";
import {
  CreateWorkflowForm,
  MAX_KEY_LABEL_LENGTH,
  OneTimeKeyNotice,
  WorkflowSetupPanel,
  type ShownWorkflowKey,
} from "./workflow-keys";
import { useWorkflowLanes } from "./use-workflow-lanes";
import { WorkflowProxyLine } from "./workflow-proxy-line";
import { counted, RefinementNotice, useWorkflowRefinement, WorkflowRefinementLine, WorkflowStatus } from "./workflow-refinement";
import { WorkflowRepository } from "./workflow-repository";
import { accessErrorStatus } from "./workflow-setting-field";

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

/** The section's heading, with the workflow count once it is known. */
function TracesSection({ count, action, children }: { count?: number; action?: ReactNode; children: ReactNode }) {
  return (
    <section data-docs-target="tasks-agent-traces" tabIndex={-1} aria-label="Workflows list" className="mb-4 min-w-0 space-y-5">
      <div className="flex flex-wrap items-center gap-3">
        <h2 className="text-[22px] font-semibold">Workflows</h2>
        {count === undefined ? null : <span className="font-mono text-sm tabular-nums text-muted">{count}</span>}
        {action ? <div className="ml-auto min-w-0">{action}</div> : null}
      </div>
      {children}
    </section>
  );
}

/** The section's one key slot: free, held by a request, or holding a secret until it is copied.
 * `workflowId` is null for a new workflow's request; `newWorkflowId` names it once it exists. */
type KeySlot =
  | { readonly step: "idle" }
  | { readonly step: "creating"; readonly workflowId: string | null; readonly newWorkflowId?: string }
  | { readonly step: "shown"; readonly secret: ShownWorkflowKey };

/** The caller's own and shared workflows, re-read when one changes. */
export function AgentTraces() {
  const { identity } = useIdentity();
  const { canWrite } = capabilitiesFor(identity);
  const queryClient = useQueryClient();
  const key = traceKeys.folders(identity.userId);
  const folders = useQuery({ queryKey: key, queryFn: ({ signal }) => fetchTraceFolders(signal) });
  const apiKeys = useApiKeys(identity.userId);
  const createKey = useCreateApiKey(identity.userId, apiKeys.data);
  useLiveSubjects([liveSubject.traceFolders(identity.userId)], key);
  useFollowPlugins(folders.data?.some((folder) => folder.owner_id === identity.userId) ?? false);
  useMarkContent(queryView(folders, { keepsData: true }) === "content");
  const [createdWorkflow, setCreatedWorkflow] = useState<TraceFolder | null>(null);
  const [slot, setSlot] = useState<KeySlot>({ step: "idle" });
  // The slot's synchronous side: two clicks before a re-render both read the old `slot`.
  const slotHeld = useRef(false);
  const [keyError, setKeyError] = useState<{ workflowId: string; message: string } | null>(null);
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

  /** Take the key slot before any request is sent; false when another request or secret holds it. */
  function takeSlot(workflowId: string | null): boolean {
    if (slotHeld.current) return false;
    slotHeld.current = true;
    setSlot({ step: "creating", workflowId });
    setKeyError(null);
    return true;
  }

  /** Free the key slot once its request ends without a secret or the owner has copied it. */
  function freeSlot() {
    slotHeld.current = false;
    setSlot({ step: "idle" });
  }

  /** Mint a key in the slot already taken: its secret stays there, or its error frees it. */
  async function mintKey(workflow: TraceFolder, label: string): Promise<boolean> {
    try {
      const created = await createKey.mutateAsync({ label, expiresInDays: null, workflowId: workflow.folder_id });
      // Review note (#4291): leaving Workflows before this runs drops the secret, as leaving Settings,
      // API keys mid-create does. Only the mounted section holds a one-time secret, so the owner makes
      // another key and revokes the unused one.
      setSlot({
        step: "shown",
        secret: {
          workflowName: workflow.name,
          key: created.key,
          reachesModels: created.reachesModels,
          gatewayBaseUrl: created.gatewayBaseUrl,
        },
      });
      return true;
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : "Could not create an API key for this workflow.";
      setKeyError({ workflowId: workflow.folder_id, message });
      freeSlot();
      return false;
    }
  }

  /** Create a workflow, open its setup, and mint its first key when the account can write. */
  async function createWorkflow(name: string): Promise<boolean> {
    if (!takeSlot(null)) return false;
    let workflow: TraceFolder;
    try {
      workflow = await createTraceFolder(name);
    } catch (cause) {
      freeSlot();
      throw cause;
    }
    void queryClient.invalidateQueries({ queryKey: key });
    setCreatedWorkflow(workflow);
    if (canWrite) {
      setSlot({ step: "creating", workflowId: null, newWorkflowId: workflow.folder_id });
      await mintKey(workflow, Array.from(workflow.name.trim()).slice(0, MAX_KEY_LABEL_LENGTH).join("") || "workflow");
    } else freeSlot();
    return true;
  }

  /** One owned workflow's setup panel, the same after a create and behind its row's Setup. */
  function setupPanel(workflow: TraceFolder, onClose?: () => void) {
    const { folder_id: workflowId } = workflow;
    return (
      <WorkflowSetupPanel
        key={workflowId}
        workflow={workflow}
        apiKeys={apiKeys}
        canWrite={canWrite}
        now={now}
        keyBusy={slot.step !== "idle"}
        keyPending={slot.step === "creating" && (slot.workflowId ?? slot.newWorkflowId) === workflowId}
        keyError={keyError?.workflowId === workflowId ? keyError.message : null}
        onCreateKey={async (label) => takeSlot(workflowId) && mintKey(workflow, label)}
        onClose={onClose}
      />
    );
  }

  return (
    <TracesSection
      count={folders.data?.length}
      action={
        <CreateWorkflowForm
          pending={slot.step === "creating" && slot.workflowId === null}
          keyBusy={slot.step !== "idle"}
          onCreate={createWorkflow}
        />
      }
    >
      <div className="-mt-3 empty:hidden"><WorkflowProxyLine /></div>
      {/* Drawn here, not in a panel: a panel can close, and a row can go on a 404. */}
      {slot.step === "shown" ? <OneTimeKeyNotice shownKey={slot.secret} onDismiss={() => { createKey.reset(); freeSlot(); }} /> : null}
      {createdWorkflow ? (
        <div className="surface-card p-4">
          {setupPanel(createdWorkflow, () => setCreatedWorkflow(null))}
        </div>
      ) : null}
      {/* A failed re-read keeps the workflows it showed, as My tasks' other lists do. */}
      {folders.isError ? (
        <p role="alert" className="flex flex-wrap items-center gap-2 px-4 py-3 text-sm text-err">
          Could not load your workflows.
          <button type="button" className="button-secondary" onClick={() => void folders.refetch()}>
            Retry
          </button>
        </p>
      ) : null}
      {folders.data ? <TraceDropZone folders={folders.data} userId={identity.userId} /> : null}
      <RefinementNotice userId={identity.userId} />
      {folders.data?.length === 0 ? (
        <p className="px-4 py-3 text-sm text-faint">No workflows yet.</p>
      ) : null}
      {folders.data?.length ? (
        <ul className="surface-card divide-y divide-border-soft">
          {folders.data.map((folder) => (
            <TraceFolderRow
              key={folder.folder_id}
              folder={folder}
              userId={identity.userId}
              setup={folder.owner_id === identity.userId ? setupPanel(folder) : null}
              onWorkflowRenamed={(workflow) =>
                setCreatedWorkflow((current) =>
                  current?.folder_id === workflow.folder_id ? workflow : current,
                )
              }
              onWorkflowDeleting={(folderId) =>
                setCreatedWorkflow((current) =>
                  current?.folder_id === folderId ? null : current,
                )
              }
            />
          ))}
        </ul>
      ) : null}
    </TracesSection>
  );
}

/** Level 1 lane, run, and upload counts from `useWorkflowLanes`, with no running total inferred from newest. */
function WorkflowSummary({
  workflowId,
  userId,
  groupCount,
  withRefinement,
}: {
  workflowId: string;
  userId: string;
  groupCount: number;
  withRefinement: boolean;
}) {
  const lanes = useWorkflowLanes(workflowId, userId);
  if (lanes.isError && !lanes.data) {
    return (
      <p role="alert" className="flex flex-wrap items-center gap-2 text-sm text-err">
        Could not load this workflow&apos;s lanes.
        <button type="button" className="button-secondary" onClick={() => void lanes.refetch()}>
          Retry
        </button>
      </p>
    );
  }
  if (!lanes.data) return <p className="text-sm text-faint">Loading lanes…</p>;
  const totalRuns = lanes.data.reduce((sum, lane) => sum + lane.runs, 0);
  const parts: string[] = [];
  if (lanes.data.length > 0) {
    parts.push(counted(lanes.data.length, "lane"), counted(totalRuns, "run"));
  }
  if (groupCount > 0) parts.push(counted(groupCount, "uploaded group"));
  const body = parts.length > 0 ? parts.join(" · ") : "No runs yet.";
  const text = withRefinement && parts.length > 0 ? `Stored: ${body}` : body;
  return (
    <div className="space-y-1">
      <p className={cn("text-xs text-faint", parts.length > 0 && "font-mono tabular-nums")}>{text}</p>
      {lanes.isError ? (
        <p role="alert" className="flex flex-wrap items-center gap-2 text-sm text-err">
          Could not refresh this workflow&apos;s lanes.
          <button type="button" className="button-secondary" onClick={() => void lanes.refetch()}>
            Retry
          </button>
        </p>
      ) : null}
    </div>
  );
}

/** One workflow row on level 1: links to level 2, keeps Setup and owner menu, and summarizes its lanes. */
function TraceFolderRow({
  folder,
  userId,
  setup,
  onWorkflowRenamed,
  onWorkflowDeleting,
}: {
  folder: TraceFolder;
  userId: string;
  setup: ReactNode;
  onWorkflowRenamed?: (workflow: TraceFolder) => void;
  onWorkflowDeleting?: (folderId: string) => void;
}) {
  const deletion = useWorkflowDeletion(userId, folder.folder_id, () =>
    onWorkflowDeleting?.(folder.folder_id),
  );
  const [setupOpen, setSetupOpen] = useState(false);
  useObserveQueryRefusals();
  const client = useQueryClient();
  const key = traceKeys.folder(userId, folder.folder_id);
  const refused = keyRefusal(client, key);
  // Review note: one read per folder, kept without a measured cost (CLAUDE.md Code 12, Evidence 4):
  // a folder's notice re-reads only that folder, and no incident has shown a caller with many folders.
  const detail = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => fetchTraceFolder(folder.folder_id, signal),
    enabled: !deletion.deleting,
    notifyOnChangeProps: refused ? "all" : undefined,
  });
  useLiveSubjects([liveSubject.traceFolder(deletion.deleting ? null : folder.folder_id)], key);
  const data = refused ? undefined : detail.data;
  // keyRefusal excludes 401/403/404, including a hidden 404 row. Keep listening through a retryable folder error.
  const pending = !data && !refused && !detail.isSuccess;
  const refinement = useWorkflowRefinement(
    folder.folder_id, userId, !deletion.deleting && Boolean(data?.refinement), !deletion.deleting && pending,
  );
  const accessStatus = accessErrorStatus(detail.error) ?? accessErrorStatus(refused);
  // A deleted or unshared workflow answers 404 before the list's re-read drops its row.
  if (!deletion.deleting && accessStatus === 404) return null;
  let folderAlert: ReactNode = null;
  if (accessStatus === 401 || accessStatus === 403) {
    folderAlert = (
      <p role="alert" className="text-sm text-err">
        You don&apos;t have access to this workflow.
      </p>
    );
  } else if (detail.isError) {
    folderAlert = (
      <p role="alert" className="flex flex-wrap items-center gap-2 text-sm text-err">
        Could not load this workflow.
        <button type="button" className="button-secondary" onClick={() => void detail.refetch()}>
          Retry
        </button>
      </p>
    );
  }
  return (
    <li aria-label={folder.name} className="min-w-0 p-4 sm:p-5">
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <div className="mr-auto flex min-w-0 flex-wrap items-center gap-3">
          <h3 className="min-w-0 wrap-anywhere text-base font-semibold">
            <Link className="text-accent hover:underline" href={workflowHref(folder.folder_id)}>
              {folder.name}
            </Link>
          </h3>
          {!deletion.deleting && refinement?.records.workflow ? <WorkflowStatus workflow={refinement.records.workflow} /> : null}
        </div>
        {setup && !deletion.deleting ? (
          <Button
            type="button"
            variant="secondary"
            aria-expanded={setupOpen}
            onClick={() => setSetupOpen((open) => !open)}
          >
            <SlidersHorizontal aria-hidden size={14} /> Setup
          </Button>
        ) : null}
        <WorkflowManage
          folder={folder}
          userId={userId}
          deletion={deletion}
          onRenamed={onWorkflowRenamed}
        />
      </div>
      {setup && setupOpen && !deletion.deleting ? <div className="mb-2">{setup}</div> : null}
      {deletion.deleting ? null : (
        <>
          {refinement ? <WorkflowRefinementLine refinement={refinement} statusInHeading /> : null}
          {folderAlert}
          {data?.refinement ? (
            <WorkflowRepository
              workflowId={folder.folder_id}
              userId={userId}
              repository={data.refinement.repository}
              owned={folder.owner_id === userId}
            />
          ) : null}
          {data ? (
            <WorkflowSummary
              workflowId={folder.folder_id}
              userId={userId}
              groupCount={data.groups.length}
              withRefinement={Boolean(refinement)}
            />
          ) : null}
        </>
      )}
    </li>
  );
}

/** A group's label, source, lane count, upload time and status, with a button to its lanes. */
export function TraceGroupRow({ group }: { group: TraceGroup }) {
  return (
    <li aria-label={group.label} className="flex flex-wrap items-center gap-2">
      <span className="text-[12.5px] font-medium">{group.label}</span>
      <span className="text-xs text-muted">{group.source}</span>
      <span className="font-mono text-xs tabular-nums text-faint">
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
