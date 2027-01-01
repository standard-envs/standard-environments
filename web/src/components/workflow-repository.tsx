"use client";

import { useQuery, useQueryClient, type QueryClient, type QueryKey } from "@tanstack/react-query";
import { BookMarked, Unlink } from "lucide-react";
import Link from "next/link";
import { useCallback, useId, useLayoutEffect, useMemo, useRef, useState } from "react";

import { SettingFailure } from "@/components/loop-settings-alert";
import { useRepoSources } from "@/components/repo-imports";
import { SourcePaths } from "@/components/source-browser";
import { Button } from "@/components/ui/button";
import { accessErrorStatus, useActiveFolderViewer } from "@/components/workflow-setting-field";
import { DatasetRequestError } from "@/data/dataset-client";
import { fetchRepoTree } from "@/data/repo-sources-client";
import { traceKeys, type LinkedRepository } from "@/data/traces-client";
import { linkWorkflowRepository, unlinkWorkflowRepository } from "@/data/workflow-runs-client";
import { onAccountChange } from "@/lib/early-mint";
import { isViewerClientRetired } from "@/lib/viewer-cache";
import { recordWriteRefusal, useKeyRefusal } from "@/lib/zero-revocation-gate";

/** A connected repository and the folder picked in it, "" for the whole repository. */
interface Pick {
  readonly sourceId: string;
  readonly folder: string;
}

/** Ephemeral cross-client outcome awaiting one-time handoff to a live mounted view. */
type PendingScopeOutcome =
  | { readonly kind: "committed"; readonly generation: number }
  | { readonly kind: "accessLost"; readonly error: DatasetRequestError; readonly generation: number };

/** Listener registered by a mounted view; returns true only when a live client accepted the outcome. */
type ScopeListener = (event: PendingScopeOutcome) => boolean;

/** Per-scope write queue and cross-client handoff state keyed by `(userId, workflowId, lane)`. */
interface RepositoryScope {
  chain: Promise<void>;
  generation: number;
  pending: number;
  reconciling: number;
  unreconciled: boolean;
  pendingOutcome: PendingScopeOutcome | null;
  lastClientRef: WeakRef<QueryClient> | null;
  readonly views: Set<ScopeListener>;
}

/** Mounted component callbacks held behind one `WeakRef` so in-flight writes never retain Fibers or clients. */
interface OriginViewState {
  mounted: boolean;
  saving: boolean;
  stillActive: () => boolean;
  onAccessLost?: (error: DatasetRequestError) => void;
  setPicking: (value: boolean) => void;
  setSaving: (value: boolean) => void;
  setError: (value: string | null) => void;
}

/** Per-scope write queues and cross-client delivery handles (never strongly retaining a `QueryClient`). */
const REPO_SCOPES = new Map<string, RepositoryScope>();
/** Active `onAccountChange` unsubscribe while at least one scope buffers a pending outcome. */
let stopPendingAccountWatch: (() => void) | null = null;

/** Drop any retired or collected client weak-ref on *scope*. */
function releaseRetiredClientRef(scope: RepositoryScope): void {
  const prev = scope.lastClientRef?.deref();
  if (!prev || isViewerClientRetired(prev)) scope.lastClientRef = null;
}

/** Keep one `onAccountChange` listener only while any scope holds a buffered pending outcome. */
function syncPendingAccountWatch(): void {
  const hasBuffered = Array.from(REPO_SCOPES.values()).some((scope) => scope.pendingOutcome !== null);
  if (hasBuffered && !stopPendingAccountWatch) {
    stopPendingAccountWatch = onAccountChange(() => {
      for (const [key, scope] of Array.from(REPO_SCOPES.entries())) {
        scope.pendingOutcome = null;
        pruneScope(key, scope);
      }
      syncPendingAccountWatch();
    });
  } else if (!hasBuffered && stopPendingAccountWatch) {
    stopPendingAccountWatch();
    stopPendingAccountWatch = null;
  }
}

/** Drop an idle scope once no writes, reconciliations, views, unreconciled commits or pending outcomes remain. */
function pruneScope(scopeKey: string, scope: RepositoryScope): void {
  releaseRetiredClientRef(scope);
  if (
    scope.pending === 0 &&
    scope.reconciling === 0 &&
    !scope.unreconciled &&
    scope.pendingOutcome === null &&
    scope.views.size === 0 &&
    REPO_SCOPES.get(scopeKey) === scope
  ) {
    REPO_SCOPES.delete(scopeKey);
  }
  syncPendingAccountWatch();
}

/** Return the durable scope for *(client, scopeKey)*, chaining across retired or collected clients. */
function scopeFor(client: QueryClient, scopeKey: string): RepositoryScope {
  const existing = REPO_SCOPES.get(scopeKey);
  if (existing) {
    releaseRetiredClientRef(existing);
    const prev = existing.lastClientRef?.deref();
    if (prev === undefined || prev === client) {
      existing.lastClientRef = new WeakRef(client);
      return existing;
    }
  }
  const scope: RepositoryScope = {
    chain: Promise.resolve(),
    generation: 0,
    pending: 0,
    reconciling: 0,
    unreconciled: false,
    pendingOutcome: null,
    lastClientRef: new WeakRef(client),
    views: new Set(),
  };
  REPO_SCOPES.set(scopeKey, scope);
  return scope;
}

/** Merge *outcome* into *current*, prioritizing `accessLost` over `committed` within the same generation. */
function mergePendingOutcome(current: PendingScopeOutcome | null, outcome: PendingScopeOutcome): PendingScopeOutcome {
  if (!current || outcome.generation > current.generation) return outcome;
  if (outcome.generation < current.generation) return current;
  return current.kind === "accessLost" && outcome.kind === "committed" ? current : outcome;
}

/** Deliver *outcome* to live views on *scope*, or buffer it until a compatible view mounts. */
function deliverScopeOutcome(scopeKey: string, scope: RepositoryScope, outcome: PendingScopeOutcome): void {
  let delivered = false;
  for (const listener of Array.from(scope.views)) {
    if (listener(outcome)) delivered = true;
  }
  if (delivered) {
    if (scope.pendingOutcome && scope.pendingOutcome.generation <= outcome.generation) scope.pendingOutcome = null;
  } else {
    scope.pendingOutcome = mergePendingOutcome(scope.pendingOutcome, outcome);
  }
  pruneScope(scopeKey, scope);
}

/** Register *listener* on *scopeKey* and drain any buffered outcome into the live client's cache. */
function registerScopeView(client: QueryClient, scopeKey: string, listener: ScopeListener): () => void {
  const scope = scopeFor(client, scopeKey);
  scope.views.add(listener);
  if (scope.pendingOutcome !== null) {
    const pending = scope.pendingOutcome;
    scope.pendingOutcome = null;
    if (!listener(pending)) scope.pendingOutcome = mergePendingOutcome(scope.pendingOutcome, pending);
    syncPendingAccountWatch();
  }
  return /** Unregister *listener* and prune an idle scope. */ () => {
    scope.views.delete(listener);
    pruneScope(scopeKey, scope);
  };
}

/** Return the typed error when a write refusal indicates lost workflow access rather than a missing source. */
function workflowAccessLoss(error: unknown, isDelete: boolean): DatasetRequestError | null {
  const status = accessErrorStatus(error);
  if (!(error instanceof DatasetRequestError) || status === null) return null;
  if (status === 401 || status === 403) return error;
  return isDelete || error.message === "Workflow not found" ? error : null;
}

/** Persist a workflow write refusal on *client*'s folder read and any embedded settings read. */
function persistRepositoryRefusal(
  client: QueryClient,
  folderKey: QueryKey,
  settingsKey: QueryKey | undefined,
  error: DatasetRequestError,
): void {
  recordWriteRefusal(client, folderKey, error, { persistWhenAbsent: true });
  if (settingsKey) recordWriteRefusal(client, settingsKey, error, { persistWhenAbsent: true });
}

/** Return an account-change flag and stop handle whose closure captures no component or client scope. */
function watchAccountFlag(): { readonly changed: () => boolean; readonly stop: () => void } {
  let dirty = false;
  const stop = onAccountChange(() => { dirty = true; });
  return { changed: () => dirty, stop };
}

/** Enqueue one repository write at module scope so its promise chain never retains a retired `QueryClient`. */
function enqueueRepositoryWrite(
  queue: RepositoryScope,
  scopeKey: string,
  workflowId: string,
  lane: string | undefined,
  pick: Pick | null,
  folderKey: QueryKey,
  settingsKey: QueryKey | undefined,
  originClientRef: WeakRef<QueryClient>,
  originStateRef: WeakRef<{ current: OriginViewState }>,
): void {
  const generation = ++queue.generation;
  queue.pending += 1;
  const account = watchAccountFlag();
  /** Return the originating `QueryClient` only while it is still live and on the same account. */
  const liveOrigin = () => {
    if (account.changed()) return null;
    const origin = originClientRef.deref();
    return origin && !isViewerClientRetired(origin) ? origin : null;
  };
  /** Whether this write's originating viewer is still active on the same account and client. */
  const writeViewerActive = () => Boolean(liveOrigin() && originStateRef.deref()?.current.stillActive());
  /** Cancel pre-commit folder reads and re-read on the live client, or hand off to a replacement client. */
  const reconcileFolder = async () => {
    if (account.changed()) return;
    const outcome: PendingScopeOutcome = { kind: "committed", generation };
    const origin = liveOrigin();
    if (origin && writeViewerActive()) {
      await origin.cancelQueries({ queryKey: folderKey });
      if (account.changed() || queue.generation !== generation) return;
      const stillLive = liveOrigin();
      if (stillLive && writeViewerActive()) await stillLive.invalidateQueries({ queryKey: folderKey });
      else deliverScopeOutcome(scopeKey, queue, outcome);
    } else {
      deliverScopeOutcome(scopeKey, queue, outcome);
    }
  };

  const run = queue.chain
    .catch(() => {})
    .then(async () => {
      if (!writeViewerActive()) {
        if (!account.changed() && queue.generation === generation && queue.unreconciled) {
          queue.unreconciled = false;
          deliverScopeOutcome(scopeKey, queue, { kind: "committed", generation });
        }
        return;
      }
      try {
        if (pick) await linkWorkflowRepository(workflowId, pick.sourceId, pick.folder, lane);
        else await unlinkWorkflowRepository(workflowId, lane);
        if (queue.generation !== generation) {
          if (!account.changed()) queue.unreconciled = true;
          return;
        }
        queue.unreconciled = false;
        await reconcileFolder();
        const state = originStateRef.deref()?.current;
        if (state?.mounted && queue.generation === generation && writeViewerActive()) state.setPicking(false);
      } catch (cause) {
        const err = cause instanceof Error ? cause : new Error("Repository request failed.");
        const lost = workflowAccessLoss(err, pick === null);
        if (lost !== null) {
          queue.unreconciled = false;
          if (account.changed()) return;
          const origin = liveOrigin();
          if (origin) {
            const state = originStateRef.deref()?.current;
            if (state?.mounted) {
              state.setPicking(false);
              state.setError(null);
            }
            persistRepositoryRefusal(origin, folderKey, settingsKey, lost);
            state?.onAccessLost?.(lost);
          } else {
            deliverScopeOutcome(scopeKey, queue, { kind: "accessLost", error: lost, generation });
          }
          return;
        }
        const state = originStateRef.deref()?.current;
        if (state?.mounted && queue.generation === generation && writeViewerActive()) state.setError(err.message);
        if (queue.generation === generation && queue.unreconciled) {
          queue.unreconciled = false;
          await reconcileFolder();
        }
      }
    })
    .finally(() => {
      account.stop();
      queue.pending = Math.max(0, queue.pending - 1);
      if (queue.pending === 0) queue.chain = Promise.resolve();
      const state = originStateRef.deref()?.current;
      if (state) {
        state.saving = false;
        if (state.mounted) state.setSaving(false);
      }
      pruneScope(scopeKey, queue);
    });
  queue.chain = run;
}

/** Return *sourceId* while *sources* is loading/empty or still includes it, else "". */
function activeSourceId(
  sourceId: string,
  sources: readonly { readonly source_id: string }[] | undefined,
): string {
  if (!sources?.length) return sourceId;
  return sources.some((source) => source.source_id === sourceId) ? sourceId : "";
}

/** Show the effective target and let the owner edit the selected scope. */
export function WorkflowRepository({
  workflowId,
  userId,
  lane,
  repository,
  inherited = false,
  owned,
  embedded = false,
  canWrite,
  embeddedSettingsKey,
  onAccessLost,
}: {
  workflowId: string;
  userId: string;
  /** Explicit lane name for lane-scoped controls; undefined for workflow-wide scope. */
  lane?: string;
  repository: LinkedRepository | null;
  inherited?: boolean;
  owned: boolean;
  /** Use the setting row’s label and offer Retry on failed repository reads inside the card. */
  embedded?: boolean;
  /** Optional parent write-eligibility guard (e.g. `LoopSettingsScope.viewerStillActive`). */
  canWrite?: () => boolean;
  /** Optional exact settings query key to refuse alongside the folder key when embedded. */
  embeddedSettingsKey?: QueryKey;
  /** Optional parent handler invoked when a live mounted view records workflow access loss. */
  onAccessLost?: (error: DatasetRequestError) => void;
}) {
  return (
    <WorkflowRepositoryScope
      key={`${userId}\n${workflowId}\n${lane ?? ""}\n${owned ? "owner" : "shared"}`}
      workflowId={workflowId}
      userId={userId}
      lane={lane}
      repository={repository}
      inherited={inherited}
      owned={owned}
      embedded={embedded}
      canWrite={canWrite}
      embeddedSettingsKey={embeddedSettingsKey}
      onAccessLost={onAccessLost}
    />
  );
}

/** Scope-isolated owner controls and read-only display for one workflow or lane repository link. */
function WorkflowRepositoryScope({
  workflowId,
  userId,
  lane,
  repository,
  inherited,
  owned,
  embedded,
  canWrite,
  embeddedSettingsKey,
  onAccessLost,
}: {
  workflowId: string;
  userId: string;
  lane?: string;
  repository: LinkedRepository | null;
  inherited: boolean;
  owned: boolean;
  embedded: boolean;
  canWrite?: () => boolean;
  embeddedSettingsKey?: QueryKey;
  onAccessLost?: (error: DatasetRequestError) => void;
}) {
  const [picking, setPicking] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const client = useQueryClient();
  const folderKey = useMemo(() => traceKeys.folder(userId, workflowId), [userId, workflowId]);
  const folderRefused = useKeyRefusal(folderKey);
  const scopeKey = `${userId}\n${workflowId}\n${lane ?? ""}`;
  const folderViewerActive = useActiveFolderViewer(userId, workflowId, client);
  const folderViewerActiveRef = useRef(folderViewerActive);
  const ownedRef = useRef(owned);
  const stillActive = useCallback(
    () => ownedRef.current && folderViewerActive() && (canWrite ? canWrite() : true),
    [canWrite, folderViewerActive],
  );
  const originRef = useRef<OriginViewState>({
    mounted: true,
    saving: false,
    stillActive,
    onAccessLost,
    setPicking,
    setSaving,
    setError,
  });
  useLayoutEffect(() => {
    ownedRef.current = owned;
    folderViewerActiveRef.current = folderViewerActive;
    originRef.current.stillActive = stillActive;
    originRef.current.onAccessLost = onAccessLost;
    originRef.current.setPicking = setPicking;
    originRef.current.setSaving = setSaving;
    originRef.current.setError = setError;
  }, [folderViewerActive, onAccessLost, owned, stillActive]);

  useLayoutEffect(() => {
    const origin = originRef.current;
    origin.mounted = true;
    const clientRef = new WeakRef(client);
    /** Cancel any pre-commit folder read and re-read on this live client, handing off if retired. */
    const reconcileCommitted = (scope: RepositoryScope, outcome: PendingScopeOutcome) => {
      const account = watchAccountFlag();
      scope.reconciling += 1;
      const current = clientRef.deref();
      if (!current || isViewerClientRetired(current)) {
        account.stop();
        scope.reconciling = Math.max(0, scope.reconciling - 1);
        deliverScopeOutcome(scopeKey, scope, outcome);
        return;
      }
      void current.cancelQueries({ queryKey: folderKey })
        .then(() => {
          if (account.changed() || scope.generation !== outcome.generation) return;
          const live = clientRef.deref();
          if (!live || isViewerClientRetired(live)) {
            deliverScopeOutcome(scopeKey, scope, outcome);
            return;
          }
          if (folderViewerActiveRef.current()) void live.invalidateQueries({ queryKey: folderKey });
        })
        .catch(() => {})
        .finally(() => {
          account.stop();
          scope.reconciling = Math.max(0, scope.reconciling - 1);
          pruneScope(scopeKey, scope);
        });
    };

    /** Accept a cross-client handoff and persist any refusal into this client's refusal cache. */
    const onScopeEvent: ScopeListener = (event) => {
      const live = clientRef.deref();
      if (!origin.mounted || !live || isViewerClientRetired(live)) return false;
      if (event.kind === "accessLost") {
        setPicking(false);
        setError(null);
        persistRepositoryRefusal(live, folderKey, embeddedSettingsKey, event.error);
        origin.onAccessLost?.(event.error);
        return true;
      }
      if (!folderViewerActiveRef.current()) return true;
      const scope = REPO_SCOPES.get(scopeKey);
      if (scope) reconcileCommitted(scope, event);
      return true;
    };
    const unregisterView = registerScopeView(client, scopeKey, onScopeEvent);
    return () => {
      origin.mounted = false;
      unregisterView();
    };
  }, [client, embeddedSettingsKey, folderKey, scopeKey]);

  /** Enqueue one link or unlink write on this scope's serialized queue without retaining retired clients. */
  const submit = useCallback((pick: Pick | null) => {
    if (originRef.current.saving || !stillActive()) return;
    originRef.current.saving = true;
    setSaving(true);
    setError(null);
    enqueueRepositoryWrite(
      scopeFor(client, scopeKey),
      scopeKey,
      workflowId,
      lane,
      pick,
      folderKey,
      embeddedSettingsKey,
      new WeakRef(client),
      new WeakRef(originRef),
    );
  }, [client, embeddedSettingsKey, folderKey, lane, scopeKey, stillActive, workflowId]);

  /** Open or close the picker, dropping what a failed save said. */
  const togglePicker = () => {
    setPicking(!picking);
    if (error) setError(null);
  };

  const folderAccessErr = accessErrorStatus(folderRefused);
  if (folderAccessErr !== null) {
    return (
      <div className={embedded ? "space-y-2" : "mb-2 space-y-2"}>
        <SettingFailure
          field="Target"
          text={folderAccessErr === 404 ? "This workflow was not found." : "You don't have access to this workflow."}
        />
      </div>
    );
  }

  return (
    <div className={embedded ? "space-y-2" : "mb-2 space-y-2"}>
      <div className="flex flex-wrap items-center gap-2 text-[13px]">
        {embedded ? null : (
          <span className="inline-flex items-center gap-2 font-medium">
            <BookMarked aria-hidden size={15} className="text-muted" /> Repository
          </span>
        )}
        {repository ? (
          <span className="min-w-0 wrap-anywhere font-mono text-xs tabular-nums">
            {repository.full_name} · {repository.folder || "whole repository"}
          </span>
        ) : (
          <span className="text-xs text-faint">
            {lane !== undefined ? "None linked for this lane." : "None linked."}
          </span>
        )}
        {lane !== undefined && repository ? (
          <span className="text-[11px] text-accent">{inherited ? "Inherited from workflow" : "Lane override"}</span>
        ) : null}
        {owned ? (
          <Button type="button" variant={picking ? "ghost" : "default"} className="ml-auto" aria-expanded={picking} onClick={togglePicker}>
            {/* Review finding declined: nested ternaries are this code base's idiom and no repo rule bars them. */}
            {picking ? "Cancel" : inherited ? "Override" : repository ? "Change" : "Link a repository"}
          </Button>
        ) : null}
        {owned && repository && !inherited ? (
          <Button type="button" variant="danger-soft" disabled={saving} onClick={/** Remove the link. */ () => submit(null)}>
            <Unlink aria-hidden size={14} /> Unlink
          </Button>
        ) : null}
      </div>
      {lane === undefined && owned ? (
        <p className="text-xs text-muted">
          Lanes use this repository and folder unless they have an override.
        </p>
      ) : null}
      {lane !== undefined && owned && repository && !inherited ? (
        <p className="text-xs text-muted">Unlink restores the workflow target if set. Otherwise this lane has no target.</p>
      ) : null}
      {error ? <SettingFailure field="Target" text={error} /> : null}
      {picking ? (
        <RepositoryPicker
          userId={userId}
          linkedSourceId={repository?.source_id ?? ""}
          embedded={embedded}
          saving={saving}
          onPick={submit}
        />
      ) : null}
    </div>
  );
}

/** One of the caller's connected repositories, then a folder from its newest commit or all of it. */
function RepositoryPicker({ userId, linkedSourceId, embedded, saving, onPick }: {
  embedded: boolean;
  userId: string;
  linkedSourceId: string;
  saving: boolean;
  onPick: (pick: Pick) => void;
}) {
  const selectId = useId();
  const [sourceId, setSourceId] = useState(linkedSourceId);
  const sources = useRepoSources();
  const selectedSourceId = activeSourceId(sourceId, sources.data);
  const tree = useQuery({
    queryKey: ["repo-source-tree", userId, selectedSourceId],
    /** Read the files at the default branch's newest commit. */
    queryFn: ({ signal }) => fetchRepoTree(selectedSourceId, signal),
    enabled: selectedSourceId !== "" && (sources.data === undefined || sources.data.length > 0),
  });
  const sourceError = sources.isError && (embedded || !sources.data) ? (
    <SettingFailure text="Could not load your repositories." onRetry={embedded ? () => void sources.refetch() : undefined} />
  ) : null;
  const treeError = tree.isError ? (
    <SettingFailure field="Target" text={tree.error.message} onRetry={embedded ? () => void tree.refetch() : undefined} />
  ) : null;
  if (!sources.data?.length) {
    return (
      <>
        {sourceError}
        {embedded ? treeError : null}
        {!sources.data && !sources.isError ? <p className="text-xs text-faint">Loading repositories…</p> : null}
        {sources.data ? (
          <p className="text-[12px] text-muted">
            You have no connected repositories.{" "}
            <Link href="/settings?section=repositories" className="underline">Connect one in Settings</Link>
          </p>
        ) : null}
      </>
    );
  }
  return (
    <div className="space-y-2 rounded-lg bg-elev p-3 text-[13px]">
      {sourceError}
      <div className="flex flex-wrap items-center gap-2">
        <label htmlFor={selectId}>Connected repository</label>
        <select
          id={selectId}
          value={selectedSourceId}
          onChange={/** Show the folders of the chosen repository. */ (event) => setSourceId(event.target.value)}
          className="max-w-full rounded border border-field-border bg-panel px-2 py-1"
        >
          <option value="" disabled>Choose a repository</option>
          {sources.data.map(/** Offer one connected repository. */ (source) => (
            <option key={source.source_id} value={source.source_id}>{source.full_name}</option>
          ))}
        </select>
        <button
          type="button"
          className="button-secondary"
          disabled={selectedSourceId === "" || saving}
          onClick={/** Link all of the repository. */ () => onPick({ sourceId: selectedSourceId, folder: "" })}
        >
          Use the whole repository
        </button>
      </div>
      {treeError}
      {tree.isLoading ? <p className="text-xs text-faint">Loading folders…</p> : null}
      {/* Review finding declined: nested ternaries are this code base's idiom and no repo rule bars them. */}
      {tree.data?.truncated ? (
        <p className="text-muted">
          GitHub lists only part of a repository this large, so no folder can be picked. You can use the whole repository.
        </p>
      ) : tree.data ? (
        <SourcePaths key={selectedSourceId} tree={tree.data} onSelectFolder={/** Link this folder, unless a link is already being saved. */ (folder) => saving || onPick({ sourceId: selectedSourceId, folder })} />
      ) : null}
    </div>
  );
}
