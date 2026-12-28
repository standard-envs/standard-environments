"use client";

import { useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { createContext, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { LoopSettingsAlerts } from "@/components/loop-settings-alert";
import { REFINEMENT_ROLES, WorkflowAgentRows } from "@/components/workflow-credential-field";
import { WorkflowDatabase } from "@/components/workflow-database";
import { useModelScopeHandoff } from "@/components/workflow-models-row";
import { Failure, refusalOf, UNAVAILABLE } from "@/components/workflow-refinement";
import { WorkflowRepository } from "@/components/workflow-repository";
import {
  accessErrorStatus,
  AgentSettingsRows,
  choiceLabel,
  SettingRow,
  StagedLeftNotice,
  useActiveFolderViewer,
  type AgentTarget,
  type LocalAgent,
  type RoleWrite,
  type SettingPlace,
  type SettingSaver,
} from "@/components/workflow-setting-field";
import { DatasetRequestError } from "@/data/dataset-client";
import { DEFAULT_LOOP_SETTINGS } from "@/data/loop-settings-defaults";
import {
  agentSettingOf,
  fetchRefinementSettings,
  fetchStagedSettings,
  handoffStagedSettings,
  overlayStagedSettings,
  refinementKeys,
  saveRefinementCredential,
  saveRefinementSetting,
  saveStagedSetting,
  type AgentPick,
  type SettingChoice,
  type StagedLeft,
} from "@/data/refinement-client";
import { repositoryForLane, traceKeys, workflowLinks, type LinkedRepository, type TraceFolderDetail } from "@/data/traces-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { SITE_NAME } from "@/lib/site";
import { isViewerClientRetired } from "@/lib/viewer-cache";
import { keyRefusal, recordWriteRefusal, useKeyRefusal, useObserveQueryRefusals } from "@/lib/zero-revocation-gate";

/** Per-scope save coordinator shared across remounts of the same viewer, workflow and lane. */
interface ScopeCoordinator {
  inflight: number;
  agentInflight: number;
  pendingAgent: LocalAgent;
  // Review (PR 4857, __proto__): keys come from trace-to-skill setting_records.SETTINGS (service/actions.py rejects unknown).
  readonly failed: Record<string, string>;
  readonly versions: Record<string, number>;
  readonly dirty: Set<string | object>;
  readonly listeners: Set<(savedNow: boolean) => void>;
}

/** Non-secret outcome and target handle for one in-flight agent batch, shared across QueryClient replacements. */
interface PendingAgentBatch {
  readonly uncompleted: Set<string>;
  readonly targetCli: string;
  readonly targetModel?: string;
  interrupted: boolean;
}

/** Ephemeral outcome of a settled retired-client batch, delivered once to active same-scope views. */
interface LateBatchOutcome {
  readonly committed: boolean;
  readonly interrupted: boolean;
  readonly refusal: { field: string; message: string; accessError?: DatasetRequestError } | null;
}

/** Minimal non-secret save lifecycle shared across QueryClient replacements for one viewer scope. */
interface ScopeLifecycle {
  readonly chains: Map<string, Promise<void>>;
  pendingCli: PendingAgentBatch | null;
  pendingModel: PendingAgentBatch | null;
  pendingAgentBatches: number;
  suppressedRepair: boolean;
  interrupted: boolean;
  readonly views: Set<(outcome: LateBatchOutcome) => void>;
}

/** Per-QueryClient map of scope coordinators, isolated by viewer, workflow and lane. */
const SCOPE_COORDINATORS = new WeakMap<QueryClient, Map<string, ScopeCoordinator>>();
/** Per-scope lifecycle surviving QueryClient replacement (viewer/workflow/lane key; no values or secrets). */
const SCOPE_LIFECYCLES = new Map<string, ScopeLifecycle>();
const INTERRUPTED_NOTICE = "Account changed during a save; review the current settings and choose again.";
const DEPENDENCY_SKIPPED_NOTICE = "Earlier agent change did not save; choose again.";
const DEPENDENCY_ERROR_KEY = "__agent_dependency__";

/** Pick the card's access-loss message, preferring settings refusal over workflow folder refusal. */
function accessLossMessage(settingsErr: 401 | 403 | 404 | null, folderErr: 401 | 403 | 404 | null): string | null {
  if (settingsErr !== null) {
    return settingsErr === 404 ? "Loop settings were not found." : "You don't have access to these settings.";
  }
  if (folderErr !== null) {
    return folderErr === 404 ? "This workflow was not found." : "You don't have access to this workflow.";
  }
  return null;
}

/** Return the coordinator map for *client*, creating one on first use. */
function scopesFor(client: QueryClient): Map<string, ScopeCoordinator> {
  let map = SCOPE_COORDINATORS.get(client);
  if (!map) {
    map = new Map<string, ScopeCoordinator>();
    SCOPE_COORDINATORS.set(client, map);
  }
  return map;
}

/** Return the cross-client lifecycle for *scopeKey*, creating one on first use. */
function lifecycleFor(scopeKey: string): ScopeLifecycle {
  let life = SCOPE_LIFECYCLES.get(scopeKey);
  if (!life) {
    life = { chains: new Map(), pendingCli: null, pendingModel: null, pendingAgentBatches: 0, suppressedRepair: false, interrupted: false, views: new Set() };
    SCOPE_LIFECYCLES.set(scopeKey, life);
  }
  return life;
}

/** Drop an idle lifecycle once no active chains, pending parents, flags or mounted views remain. */
function pruneLifecycle(scopeKey: string): void {
  const life = SCOPE_LIFECYCLES.get(scopeKey);
  // Review (PR 4857, lifecycle retention): interrupted/suppressedRepair stay until active recovery (no cap, Code 12).
  if (life && !life.chains.size && !life.pendingAgentBatches && !life.pendingCli && !life.pendingModel && !life.suppressedRepair && !life.interrupted && !life.views.size) {
    SCOPE_LIFECYCLES.delete(scopeKey);
  }
}

/** Return the shared coordinator for *(client, scopeKey)*, creating one on first use. */
function coordinatorFor(client: QueryClient, scopeKey: string): ScopeCoordinator {
  const map = scopesFor(client);
  let scope = map.get(scopeKey);
  if (!scope) {
    scope = { inflight: 0, agentInflight: 0, pendingAgent: {}, failed: {}, versions: {}, dirty: new Set(), listeners: new Set() };
    map.set(scopeKey, scope);
  }
  return scope;
}

/** Drop an idle coordinator once no in-flight saves, listeners, refusals or dirty drafts remain. */
function pruneCoordinator(client: QueryClient, scopeKey: string, scope: ScopeCoordinator): void {
  if (!scope.inflight && !scope.listeners.size && !Object.keys(scope.failed).length && !scope.dirty.size) {
    scopesFor(client).delete(scopeKey);
  }
}

/** Compute the single bottom status line from *scope*, or null to keep the existing idle message. */
function statusOf(scope: ScopeCoordinator, savedNow: boolean): string | null {
  if (scope.inflight > 0) return "Saving…";
  const errors = Object.values(scope.failed);
  if (errors.length > 0) return `Not saved: ${errors.join(" · ")}`;
  if (scope.dirty.size > 0) return "";
  return savedNow ? "Saved." : null;
}

/** Notify every mounted view of *scope* to recompute its bottom status line. */
function notifyScope(scope: ScopeCoordinator, savedNow: boolean): void {
  for (const listener of scope.listeners) listener(savedNow);
}

/** Whether a setting is drawn elsewhere: `hide_off` and lane `group` live on level 2. */
function drawnElsewhere(name: string, lane: string | undefined): boolean {
  return name === "hide_off" || (name === "group" && lane !== undefined);
}

/** Format the target phrase of the card's summary line from the app's linked repository only. */
function targetSummary(repository: LinkedRepository | null): string {
  if (!repository) return "No target: runs wait";
  return repository.folder ? `Target ${repository.full_name} / ${repository.folder}` : `Target ${repository.full_name}`;
}

/** No-op saver used while refinement is not switched on yet. */
const NOOP_SAVER: SettingSaver = {
  save: () => {},
  saveAgent: () => {},
  /** Ignore credential changes while refinement is off. */
  saveRole: async () => {},
  agentState: () => ({ hasPendingParent: false, suppressedRepair: false, pendingAgent: {} }),
  markDirty: () => {},
};

/** Share the owner's lane choices with the runs below the card, without saved values or a settings writer. */
export const LaneAgentCatalog = createContext<{
  userId: string;
  workflowId: string;
  lane: string;
  cli: string;
  model: string;
  effort: string;
  choices: readonly SettingChoice[];
} | null>(null);

/** Reusable collapsible Loop settings card for a workflow or one of its lanes. */
export function LoopSettingsCard({ folder, userId, lane, credentialMode = "edit", defaultOpen, children }: {
  folder: TraceFolderDetail;
  userId: string;
  lane?: string;
  children?: ReactNode;
  /** `"summary"` on mounted workflow/lane pages; `"edit"` (default) on standalone `/settings`. */
  credentialMode?: "edit" | "summary";
  /** Override the initial open state when refinement is on (used by standalone `/settings`). */
  defaultOpen?: boolean;
}) {
  const owned = folder.owner_id === userId;
  const serviceOn = Boolean(folder.refinement);
  // Updated in layout effect (before child passive unmount cleanup) so a viewer switch, ownership loss
  // or switch-off never flushes stale debounced edits or sends unsent batch continuations.
  const activeContextRef = useRef({ userId, owned, serviceOn });
  useLayoutEffect(() => {
    activeContextRef.current = { userId, owned, serviceOn };
  }, [userId, owned, serviceOn]);
  /** Return whether the mounted viewer still owns the workflow in the same mode, allowing writes and flush. */
  const canKeepWriting = useCallback((expectedUserId: string) => {
    const now = activeContextRef.current;
    return now.userId === expectedUserId && now.owned && now.serviceOn === serviceOn;
  }, [serviceOn]);
  return (
    <LoopSettingsScope
      key={`${userId}\n${folder.folder_id}\n${lane ?? ""}\n${owned ? "owner" : "shared"}\n${serviceOn ? "on" : "off"}`}
      folder={folder}
      userId={userId}
      lane={lane}
      serviceOn={serviceOn}
      credentialMode={credentialMode}
      defaultOpen={defaultOpen}
      canKeepWriting={canKeepWriting}
    >
      {children}
    </LoopSettingsScope>
  );
}

/** One workflow-or-lane scope of the Loop settings card, holding its own debounced save queue. */
function LoopSettingsScope({ folder, userId, lane, serviceOn, credentialMode, defaultOpen, canKeepWriting, children }: {
  folder: TraceFolderDetail;
  userId: string;
  lane?: string;
  serviceOn: boolean;
  credentialMode: "edit" | "summary";
  defaultOpen?: boolean;
  canKeepWriting: (expectedUserId: string) => boolean;
  children?: ReactNode;
}) {
  const workflowId = folder.folder_id;
  const owned = folder.owner_id === userId;
  const canEdit = owned;
  useObserveQueryRefusals();
  const client = useQueryClient();
  const scopeKey = `${userId}\n${workflowId}\n${lane ?? ""}\n${serviceOn ? "on" : "off"}`;
  const key = serviceOn ? refinementKeys.settings(userId, workflowId) : refinementKeys.stagedSettings(userId, workflowId);
  const settingsKey = useMemo(() => [...refinementKeys.settings(userId, workflowId), lane ?? ""], [userId, workflowId, lane]);
  const stagedKey = useMemo(
    () => (
      lane !== undefined
        ? refinementKeys.stagedSettingsLane(userId, workflowId, lane)
        : refinementKeys.stagedSettingsAll(userId, workflowId)
    ),
    [userId, workflowId, lane],
  );
  const activeSettingsKey = serviceOn ? settingsKey : stagedKey;
  const folderKey = useMemo(() => traceKeys.folder(userId, workflowId), [userId, workflowId]);
  const settingsRefused = useKeyRefusal(settingsKey, serviceOn);
  const stagedRefused = useKeyRefusal(stagedKey, !serviceOn && owned);
  const folderRefused = useKeyRefusal(folderKey, serviceOn || owned);
  const settings = useQuery({
    queryKey: settingsKey,
    queryFn: ({ signal }) => fetchRefinementSettings(workflowId, lane, signal),
    enabled: serviceOn,
    refetchOnMount: owned ? "always" : undefined,
    // A successful read lifts a latched refusal even when it repeats cached data.
    notifyOnChangeProps: settingsRefused ? "all" : undefined,
  });
  const staged = useQuery({
    queryKey: stagedKey,
    queryFn: ({ signal }) =>
      fetchStagedSettings(workflowId, lane !== undefined ? { lane, signal } : { allLanes: true, signal }),
    enabled: !serviceOn && owned,
    refetchOnMount: "always",
    notifyOnChangeProps: stagedRefused ? "all" : undefined,
  });
  useLiveSubjects(
    [
      (serviceOn || owned) && liveSubject.refinement(workflowId),
      serviceOn && owned && liveSubject.refinementModels(userId),
    ],
    key,
  );

  let settingsAccessErr: 401 | 403 | 404 | null = null;
  if (serviceOn) settingsAccessErr = accessErrorStatus(settings.error) ?? accessErrorStatus(settingsRefused);
  else if (owned) settingsAccessErr = accessErrorStatus(staged.error) ?? accessErrorStatus(stagedRefused);
  const folderAccessErr = serviceOn || owned ? accessErrorStatus(folderRefused) : null;
  const accessLost = settingsAccessErr !== null || folderAccessErr !== null;
  const accessLostRef = useRef(accessLost);
  const openingRepairHandled = useRef(false);
  const handoffAttemptedRef = useRef(false);
  const openingReadSucceeded = settings.isSuccess && settings.isFetchedAfterMount;
  /** Claim the scope's one automatic repair check after its opening settings read. */
  const claimOpeningRepair = useCallback(() => {
    if (!openingReadSucceeded || openingRepairHandled.current) return false;
    openingRepairHandled.current = true;
    return true;
  }, [openingReadSucceeded]);

  const timersRef = useRef<Record<string, { timer: ReturnType<typeof setTimeout>; flush: () => void }>>({});
  const mountedRef = useRef(true);
  const folderViewerActive = useActiveFolderViewer(userId, workflowId, client);
  const [status, setStatus] = useState<string>(() => (canEdit ? (statusOf(coordinatorFor(client, scopeKey), false) ?? "") : ""));
  const [, setPendingAgent] = useState<LocalAgent>(() => (canEdit ? coordinatorFor(client, scopeKey).pendingAgent : {}));
  const [interrupted, setInterrupted] = useState<boolean>(
    () => canEdit && Boolean(SCOPE_LIFECYCLES.get(scopeKey)?.interrupted),
  );
  const [clearingStaged, setClearingStaged] = useState<ReadonlySet<string>>(() => new Set());
  const [clearStagedErrors, setClearStagedErrors] = useState<Readonly<Record<string, string>>>({});
  // Target uses app-owned repository links strictly at the requested scope (never falling back to workflow).
  const scopeLinks = workflowLinks(folder);
  const scopeRepository = lane !== undefined ? repositoryForLane(scopeLinks, lane) : (scopeLinks?.repository ?? null);
  const [outlet, setOutlet] = useState<HTMLDivElement | null>(null);
  const [open, setOpen] = useState(() => {
    if (defaultOpen !== undefined) return defaultOpen;
    if (!serviceOn) return false;
    return !scopeRepository || interrupted;
  });

  /** Cancel every pending debounced timer on this scope without sending it. */
  const dropPendingTimers = useCallback(() => {
    const scope = coordinatorFor(client, scopeKey);
    const pending = Object.entries(timersRef.current);
    timersRef.current = {};
    for (const [field, entry] of pending) {
      clearTimeout(entry.timer);
      scope.dirty.delete(field);
    }
    pruneCoordinator(client, scopeKey, scope);
  }, [client, scopeKey]);

  useLayoutEffect(() => {
    accessLostRef.current = accessLost;
    if (accessLost) dropPendingTimers();
  }, [accessLost, dropPendingTimers]);

  /** On access loss, stop pending saves and keep the refusal across remounts of this scope. */
  const refuseSettings = useCallback((error: unknown) => {
    if (!(error instanceof DatasetRequestError) || accessErrorStatus(error) === null) return;
    accessLostRef.current = true;
    dropPendingTimers();
    recordWriteRefusal(client, activeSettingsKey, error, { persistWhenAbsent: true });
    return error;
  }, [activeSettingsKey, client, dropPendingTimers]);

  /** Whether this scope's viewer still owns an editable, accessible workflow on a live query client. */
  const viewerStillActive = useCallback(() => {
    return (
      canEdit &&
      !accessLostRef.current &&
      !keyRefusal(client, activeSettingsKey) &&
      canKeepWriting(userId) &&
      folderViewerActive()
    );
  }, [activeSettingsKey, canEdit, canKeepWriting, client, folderViewerActive, userId]);

  useModelScopeHandoff(serviceOn && owned && !lane, userId, workflowId, settingsKey, refuseSettings, viewerStillActive);

  const stagedLeft = useMemo(
    () => (serviceOn && owned && !accessLost ? (settings.data?.stagedLeft ?? []) : []),
    [accessLost, owned, serviceOn, settings.data?.stagedLeft],
  );

  const handoff = useMutation({
    mutationFn: () => handoffStagedSettings(workflowId),
    onSuccess: () => {
      if (viewerStillActive()) {
        void client.invalidateQueries({ queryKey: refinementKeys.settings(userId, workflowId) });
        void client.invalidateQueries({ queryKey: refinementKeys.workflow(userId, workflowId) });
        void client.invalidateQueries({ queryKey: refinementKeys.list(userId) });
      }
    },
    onError: (error) => {
      refuseSettings(error);
    },
  });
  const triggerHandoff = handoff.mutate;

  // Run staged handoff at most once per mount after the opening settings read when waiting rows exist;
  // never re-trigger on live-event refetches, which would loop on 503 or persistent waiting rows.
  useEffect(() => {
    if (!serviceOn || !owned || accessLost || !openingReadSucceeded) return;
    if (handoffAttemptedRef.current) return;
    handoffAttemptedRef.current = true;
    if (!stagedLeft.some((item) => item.reason === null)) return;
    triggerHandoff();
  }, [accessLost, openingReadSucceeded, owned, serviceOn, stagedLeft, triggerHandoff]);

  /** Clear one leftover staged setting by saving an empty value, then refresh settings. */
  const clearStagedItem = useCallback((item: StagedLeft) => {
    if (!viewerStillActive()) return;
    const itemKey = `${item.lane}\0${item.name}`;
    setClearingStaged((prev) => new Set(prev).add(itemKey));
    setClearStagedErrors((prev) => {
      if (!(itemKey in prev)) return prev;
      const next = { ...prev };
      delete next[itemKey];
      return next;
    });
    void saveStagedSetting(workflowId, item.name, "", item.lane || undefined).then(
      () => {
        if (viewerStillActive()) {
          void client.invalidateQueries({ queryKey: refinementKeys.settings(userId, workflowId) });
        }
      },
      (error) => {
        const accessError = refuseSettings(error);
        if (!accessError && mountedRef.current) {
          setClearStagedErrors((prev) => ({ ...prev, [itemKey]: refusalOf(error) }));
        }
      },
    ).finally(() => {
      if (!mountedRef.current) return;
      setClearingStaged((prev) => {
        const next = new Set(prev);
        next.delete(itemKey);
        return next;
      });
    });
  }, [client, refuseSettings, userId, viewerStillActive, workflowId]);

  /** Recompute the in-card status line, optimistic agent pick and outer interruption banner. */
  const refreshStatus = useCallback((savedNow: boolean) => {
    if (!mountedRef.current) return;
    const scope = coordinatorFor(client, scopeKey);
    const next = statusOf(scope, savedNow);
    setStatus((prev) => next ?? (prev === "Saved." ? prev : ""));
    setPendingAgent(scope.pendingAgent);
    setInterrupted(Boolean(SCOPE_LIFECYCLES.get(scopeKey)?.interrupted));
  }, [client, scopeKey]);

  useEffect(() => {
    mountedRef.current = true;
    const scope = coordinatorFor(client, scopeKey);
    scope.listeners.add(refreshStatus);
    const life = lifecycleFor(scopeKey);
    /** Apply one retired-client batch outcome (refusal, interruption banner, and/or reread) to the active scope. */
    const onLateOutcome = (outcome: LateBatchOutcome) => {
      if (!viewerStillActive()) return;
      if (outcome.refusal) {
        const activeScope = coordinatorFor(client, scopeKey);
        activeScope.failed[outcome.refusal.field] = outcome.refusal.message;
        notifyScope(activeScope, false);
      }
      if (outcome.interrupted) {
        setInterrupted(true);
        setOpen(true);
      }
      if (outcome.refusal?.accessError) {
        refuseSettings(outcome.refusal.accessError);
      } else if (outcome.committed) {
        const rereadKey = serviceOn ? refinementKeys.settings(userId, workflowId) : refinementKeys.stagedSettings(userId, workflowId);
        void client.invalidateQueries({ queryKey: refinementKeys.credentials(userId, workflowId) });
        // Cancel even a cold initial GET (`data === undefined`) before invalidating so a pre-commit GET cannot win.
        void client
          .cancelQueries({ queryKey: rereadKey }, { silent: true })
          .then(() => {
            if (viewerStillActive()) {
              void client.invalidateQueries({ queryKey: rereadKey });
            }
          });
      }
    };
    life.views.add(onLateOutcome);
    return () => {
      mountedRef.current = false;
      scope.listeners.delete(refreshStatus);
      life.views.delete(onLateOutcome);
      pruneLifecycle(scopeKey);
      const allowFlush = viewerStillActive();
      const pending = Object.entries(timersRef.current);
      timersRef.current = {};
      for (const [field, entry] of pending) {
        clearTimeout(entry.timer);
        if (allowFlush) entry.flush();
        else scope.dirty.delete(field);
      }
      pruneCoordinator(client, scopeKey, scope);
    };
  }, [client, refreshStatus, refuseSettings, scopeKey, serviceOn, userId, viewerStillActive, workflowId]);

  /** Post one field value and update refusal/dirty state; caller handles queue serialization and reread. */
  const postField = useCallback(async (
    scope: ScopeCoordinator,
    field: string,
    value: string | AgentPick | RoleWrite,
  ): Promise<LateBatchOutcome["refusal"]> => {
    const version = (scope.versions[field] ?? 0) + 1;
    scope.versions[field] = version;
    const role = typeof value === "object" && "credential_id" in value;
    try {
      if (role) {
        await saveRefinementCredential(workflowId, field, value);
      } else if (serviceOn) {
        await saveRefinementSetting(workflowId, field, value, lane);
      } else if (typeof value === "string") {
        await saveStagedSetting(workflowId, field, value, lane);
      } else {
        return null;
      }
      delete scope.failed[field];
      if (!timersRef.current[field] && scope.versions[field] === version) scope.dirty.delete(field);
      if (serviceOn && (field === "group" || field === "master_start") && !isViewerClientRetired(client)) {
        const refetchType = viewerStillActive() ? "active" : "none";
        void client.invalidateQueries({ queryKey: refinementKeys.workflow(userId, workflowId), refetchType });
        void client.invalidateQueries({ queryKey: refinementKeys.list(userId), refetchType });
      }
      return null;
    } catch (error) {
      const accessError = refuseSettings(error);
      if (accessError) {
        scope.failed[field] = accessError.status === 404 ? "Loop settings were not found." : "You don't have access to these settings.";
        return { field, message: scope.failed[field], accessError };
      }
      const label = role && REFINEMENT_ROLES.find(([name]) => name === field)?.[1];
      scope.failed[field] = label ? `${label}: ${refusalOf(error)}` : refusalOf(error);
      return { field, message: scope.failed[field] };
    }
  }, [client, lane, refuseSettings, serviceOn, userId, viewerStillActive, workflowId]);

  /** Serialize manual sign-in changes and model batches across remounts and client replacements. */
  const serialize = useCallback((key: string, write: () => Promise<void>) => {
    const life = lifecycleFor(scopeKey);
    const scope = coordinatorFor(client, scopeKey);
    const previous = life.chains.get(key) ?? Promise.resolve();
    const tracked = previous.catch(() => {}).then(write).finally(() => {
      if (life.chains.get(key) === tracked) life.chains.delete(key);
      pruneLifecycle(scopeKey);
      pruneCoordinator(client, scopeKey, scope);
    });
    life.chains.set(key, tracked);
    return tracked;
  }, [client, scopeKey]);

  /** Serialize one field or agent batch on *queueKey*, enforcing parent dependencies for agent writes. */
  const enqueue = useCallback((
    queueKey: string,
    entries: readonly (readonly [string, string | AgentPick | RoleWrite])[],
    onSettled?: (ok: boolean) => void,
    expected?: AgentTarget,
  ): void => {
    const scope = coordinatorFor(client, scopeKey);
    const life = lifecycleFor(scopeKey);
    const writesRoles = entries.some(([, value]) => typeof value === "object" && "credential_id" in value);
    const isAgent = expected !== undefined;
    const writesCli = isAgent && entries.some(([field]) => field === "cli");
    const writesModel = isAgent && entries.some(([field]) => field === "model");
    const batch: PendingAgentBatch | null = isAgent
      ? { uncompleted: new Set(entries.map(([field]) => field)), targetCli: expected.cli, targetModel: expected.model, interrupted: false }
      : null;

    let parent: { readonly batch: PendingAgentBatch; readonly field: string } | null = null;
    if (batch) {
      // Record pending synchronously before dispatch so a fresh remount cannot auto-repair before response.
      life.pendingAgentBatches += 1;
      scope.agentInflight += 1;
      const nextPending: Record<string, string | undefined> = writesCli ? {} : { ...scope.pendingAgent };
      for (const [field, value] of entries) {
        if (typeof value === "string") nextPending[field] = value;
      }
      scope.pendingAgent = nextPending;
      if (writesCli) parent = null;
      else if (writesModel && life.pendingCli) parent = { batch: life.pendingCli, field: "cli" };
      else if (!writesModel && life.pendingModel) parent = { batch: life.pendingModel, field: "model" };
      else if (!writesModel && life.pendingCli) parent = { batch: life.pendingCli, field: "cli" };

      if (writesCli) {
        life.pendingCli = batch;
        life.pendingModel = writesModel ? batch : null;
      } else if (writesModel) {
        life.pendingModel = batch;
      }
    }

    scope.inflight += 1;
    notifyScope(scope, false);
    void serialize(queueKey,
      async () => {
        let ok = true;
        let anySucceeded = false;
        let refused: LateBatchOutcome["refusal"] = null;
        let viewerSwitched = false;
        try {
          if (!viewerStillActive()) {
            viewerSwitched = true;
            ok = false;
            if (batch) batch.interrupted = true;
            return;
          }
          const targetMismatch = Boolean(
            parent && expected && (
              parent.batch.targetCli !== expected.cli
              || (!writesModel && parent.batch.targetModel !== undefined && expected.model !== undefined && parent.batch.targetModel !== expected.model)
            ),
          );
          if (parent && (parent.batch.interrupted || parent.batch.uncompleted.has(parent.field) || targetMismatch)) {
            ok = false;
            if (batch) batch.interrupted = parent.batch.interrupted;
            if (!scope.failed.cli && !scope.failed.model && !scope.failed.effort && !life.interrupted) {
              scope.failed[DEPENDENCY_ERROR_KEY] = DEPENDENCY_SKIPPED_NOTICE;
            }
            return;
          }
          for (const [field, value] of entries) {
            if (!viewerStillActive()) {
              viewerSwitched = true;
              ok = false;
              if (batch) batch.interrupted = true;
              break;
            }
            refused = await postField(scope, field, value);
            if (!refused) {
              anySucceeded = true;
              batch?.uncompleted.delete(field);
            } else {
              ok = false;
              break;
            }
          }
          const viewerInactive = viewerSwitched || !viewerStillActive();
          const uncompleted = Boolean(batch && batch.uncompleted.size > 0);
          const partialSwitch = isAgent && anySucceeded && viewerInactive && uncompleted;
          if (batch && partialSwitch) batch.interrupted = true;
          if (isAgent && anySucceeded && !viewerInactive && !uncompleted) {
            delete scope.failed[DEPENDENCY_ERROR_KEY];
            life.interrupted = false;
          }
          if (partialSwitch) life.interrupted = true;
          const rereadKey = serviceOn ? refinementKeys.settings(userId, workflowId) : refinementKeys.stagedSettings(userId, workflowId);
          if (!viewerInactive) {
            if (writesRoles) await client.invalidateQueries({ queryKey: refinementKeys.credentials(userId, workflowId) });
            if (anySucceeded && viewerStillActive()) {
              await client.invalidateQueries({ queryKey: rereadKey });
            }
          } else if (life.views.size > 0 && (anySucceeded || refused)) {
            const outcome: LateBatchOutcome = { committed: anySucceeded, interrupted: partialSwitch, refusal: refused };
            for (const notify of life.views) notify(outcome);
          } else if (anySucceeded && !isViewerClientRetired(client)) {
            await client.invalidateQueries({ queryKey: rereadKey, refetchType: "none" });
          }
        } finally {
          const viewerInactive = viewerSwitched || !viewerStillActive();
          if (batch) {
            if (life.pendingCli === batch) life.pendingCli = null;
            if (life.pendingModel === batch) life.pendingModel = null;
            if (refused && (batch.uncompleted.has("cli") || batch.uncompleted.has("model"))) {
              life.suppressedRepair = true;
            } else if (!viewerInactive && !batch.uncompleted.size && (writesModel || writesCli)) {
              life.suppressedRepair = false;
            }
            scope.agentInflight = Math.max(0, scope.agentInflight - 1);
            if (scope.agentInflight === 0) scope.pendingAgent = {};
            life.pendingAgentBatches = Math.max(0, life.pendingAgentBatches - 1);
            pruneLifecycle(scopeKey);
          }
          scope.inflight = Math.max(0, scope.inflight - 1);
          notifyScope(scope, anySucceeded && !viewerInactive);
          if (mountedRef.current) onSettled?.(ok);
        }
      });
  }, [client, postField, serialize, scopeKey, serviceOn, userId, viewerStillActive, workflowId]);

  const saver = useMemo<SettingSaver>(() => (!canEdit ? NOOP_SAVER : {
    save: (field, value, wait = 600, onSettled) => {
      if (timersRef.current[field]) {
        clearTimeout(timersRef.current[field].timer);
        delete timersRef.current[field];
      }
      if (!viewerStillActive()) return;
      if (wait === 0) {
        enqueue(field, [[field, value]], onSettled);
        return;
      }
      /** Dispatch this debounced save on its queue and inform the field when settled. */
      const fire = () => {
        if (!viewerStillActive()) return;
        enqueue(field, [[field, value]], onSettled);
      };
      const timer = setTimeout(() => { delete timersRef.current[field]; fire(); }, wait);
      timersRef.current[field] = { timer, flush: fire };
    },
    /** Queue a manual role change alongside model and effort changes. */
    saveRole: (role, choice) => serialize("agent", async () => {
      if (!viewerStillActive()) throw new Error(INTERRUPTED_NOTICE);
      try {
        await saveRefinementCredential(workflowId, role, choice);
      } catch (error) {
        refuseSettings(error);
        throw error;
      }
      const scope = coordinatorFor(client, scopeKey);
      if (scope.failed[role]) {
        delete scope.failed[role];
        notifyScope(scope, false);
      }
    }),
    saveAgent: (entries, expected) => {
      if (entries.length === 0 || !viewerStillActive()) return;
      openingRepairHandled.current = true;
      for (const [field] of entries) {
        if (timersRef.current[field]) {
          clearTimeout(timersRef.current[field].timer);
          delete timersRef.current[field];
        }
      }
      enqueue("agent", entries, undefined, expected);
    },
    agentState: () => {
      const scope = coordinatorFor(client, scopeKey);
      const life = SCOPE_LIFECYCLES.get(scopeKey);
      return {
        hasPendingParent: Boolean(life && (life.pendingCli || life.pendingModel || life.pendingAgentBatches > 0)),
        suppressedRepair: Boolean(life && (life.suppressedRepair || life.interrupted)),
        pendingAgent: scope.pendingAgent,
      };
    },
    markDirty: (field, dirty, owner) => {
      const scope = coordinatorFor(client, scopeKey);
      scope.versions[field] = (scope.versions[field] ?? 0) + 1;
      const key = owner ?? field;
      if (dirty) scope.dirty.add(key);
      else scope.dirty.delete(key);
      notifyScope(scope, false);
      if (!dirty) pruneCoordinator(client, scopeKey, scope);
    },
  }), [canEdit, client, enqueue, refuseSettings, scopeKey, serialize, viewerStillActive, workflowId]);

  // Never substitute DEFAULT_LOOP_SETTINGS when serviceOn is true (including during outages or access loss).
  const source = useMemo(() => {
    if (accessLost) return undefined;
    if (serviceOn) return settings.data;
    if (owned) return overlayStagedSettings(DEFAULT_LOOP_SETTINGS, staged.data ?? [], lane);
    return DEFAULT_LOOP_SETTINGS;
  }, [accessLost, lane, owned, serviceOn, settings.data, staged.data]);
  const workflowRows = source?.workflow ?? [];
  const rows = (lane ? source?.lane : source?.workflow) ?? [];
  const place: SettingPlace = { workflowId, userId, workflowName: folder.name, lane, owned, serviceOn, canEdit, credentialMode };

  const stopAtRecord = rows.find((each) => each.name === "stop_at");
  const groupRecord = workflowRows.find((each) => each.name === "group");
  const cliRecord = rows.find((each) => each.name === "cli");
  const modelRecord = rows.find((each) => each.name === "model");
  const effortRecord = rows.find((each) => each.name === "effort");
  const catalog = useMemo(() => {
    if (!owned || !serviceOn || !lane || accessLost) return null;
    const liveLane = settings.data?.lane;
    const agent = agentSettingOf(liveLane);
    const choices = agent?.choices.filter((choice) => choice.models);
    if (!agent || !choices?.length) return null;
    const modelLabel = liveLane?.find((each) => each.name === "model")?.label ?? "Model";
    const effortLabel = liveLane?.find((each) => each.name === "effort")?.label ?? "Effort";
    // Legacy combined Agent records have no separate field labels.
    return { userId, workflowId, lane, cli: agent.label, model: modelLabel, effort: effortLabel, choices };
  }, [accessLost, owned, serviceOn, lane, settings.data, userId, workflowId]);
  const wfCli = lane ? workflowRows.find((each) => each.name === "cli") : undefined;
  const wfModel = lane ? workflowRows.find((each) => each.name === "model") : undefined;
  const wfEffort = lane ? workflowRows.find((each) => each.name === "effort") : undefined;

  useLayoutEffect(() => {
    if (openingReadSucceeded && !(cliRecord && modelRecord && effortRecord)) openingRepairHandled.current = true;
  }, [openingReadSucceeded, cliRecord, modelRecord, effortRecord]);

  const heading = lane ? `Loop settings for ${lane}` : "Loop settings";
  const summaryParts = [
    !accessLost ? targetSummary(scopeRepository) : null,
    stopAtRecord ? `stops at ${choiceLabel(stopAtRecord, stopAtRecord.value)}` : null,
    !lane && groupRecord ? `new lanes: ${choiceLabel(groupRecord, groupRecord.value)}` : null,
  ].filter(Boolean);

  const visibleRows = rows.filter((setting) => !drawnElsewhere(setting.name, lane));
  const targetSetting = visibleRows.find((setting) => setting.name === "target");
  const visibleFieldNames = new Set(visibleRows.filter((setting) => setting.name !== "target").map((setting) => setting.name));
  const currentScopeLane = lane ?? "";
  const inlineStagedLeft: Record<string, StagedLeft> = {};
  const unmatchedStagedLeft: StagedLeft[] = [];
  for (const item of stagedLeft) {
    if (item.lane === currentScopeLane && visibleFieldNames.has(item.name)) {
      inlineStagedLeft[item.name] = item;
    } else {
      unmatchedStagedLeft.push(item);
    }
  }
  const collapsedRefusedStaged = !open ? stagedLeft.filter((item) => item.reason !== null) : [];
  const footerStagedLeft = open ? unmatchedStagedLeft : collapsedRefusedStaged;

  // Keep Target and Database as direct keyed siblings in one flat list so pending/503 -> loaded
  // transitions never remount an open repository picker or half-typed database form.
  const targetRow = (
    <div key="target" role="group" aria-label={targetSetting?.label ?? "Target"} className="grid gap-1 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3">
      <span className="self-start text-[12px] text-muted">{targetSetting?.label ?? "Target"}</span>
      <div className="min-w-0 space-y-1">
        <WorkflowRepository
          workflowId={workflowId}
          userId={userId}
          lane={lane}
          repository={scopeRepository}
          owned={owned}
          embedded
          canWrite={viewerStillActive}
          embeddedSettingsKey={activeSettingsKey}
          onAccessLost={refuseSettings}
        />
        {targetSetting?.help ? <p className="text-[11px] text-muted">{targetSetting.help}</p> : null}
      </div>
    </div>
  );
  const databaseRow = <WorkflowDatabase key="database" place={place} embedded />;
  const flatRows: ReactNode[] = [];
  let databasePlaced = false;
  if (!accessLost && !targetSetting) flatRows.push(targetRow);
  for (const setting of accessLost ? [] : visibleRows) {
    if (setting.name === "target") {
      flatRows.push(targetRow);
      continue;
    }
    if (setting.name === "cli" && cliRecord && modelRecord && effortRecord) {
      flatRows.push(
        <AgentSettingsRows
          key="agent-trio"
          cliRecord={cliRecord}
          modelRecord={modelRecord}
          effortRecord={effortRecord}
          wfCli={wfCli}
          wfModel={wfModel}
          wfEffort={wfEffort}
          serviceEfforts={source?.efforts}
          place={place}
          saver={saver}
          claimOpeningRepair={claimOpeningRepair}
          onAccessLost={refuseSettings}
          canKeepWriting={viewerStillActive}
          scopeManaged
          stagedLeftByField={inlineStagedLeft}
          clearingStagedKeys={clearingStaged}
          clearStagedErrors={clearStagedErrors}
          onClearStaged={clearStagedItem}
        />,
      );
      continue;
    }
    if ((setting.name === "model" || setting.name === "effort") && cliRecord && modelRecord && effortRecord) continue;
    const inherited = lane ? workflowRows.find((each) => each.name === setting.name) : undefined;
    if (setting.type === "agent") {
      flatRows.push(<WorkflowAgentRows key={setting.name} setting={setting} inherited={inherited} place={place} saver={saver} />);
      continue;
    }
    const item = inlineStagedLeft[setting.name];
    const itemKey = item ? `${item.lane}\0${item.name}` : "";
    flatRows.push(
      <SettingRow
        key={setting.name}
        setting={setting}
        inherited={inherited}
        place={place}
        saver={saver}
        stagedLeft={item}
        clearingStaged={item ? clearingStaged.has(itemKey) : false}
        stagedClearError={item ? clearStagedErrors[itemKey] : undefined}
        onClearStaged={clearStagedItem}
      />,
    );
    if (setting.name === "linear") {
      flatRows.push(databaseRow);
      databasePlaced = true;
    }
  }
  if (!accessLost && !databasePlaced) flatRows.push(databaseRow);

  const accessLostMessage = accessLossMessage(settingsAccessErr, folderAccessErr);
  let cardFailure: ReactNode = null;
  if (accessLostMessage !== null) {
    cardFailure = <Failure text={accessLostMessage} />;
  } else if (serviceOn && settings.isError) {
    cardFailure = <Failure text={UNAVAILABLE} onRetry={() => void settings.refetch()} />;
  } else if (!serviceOn && owned && staged.isError) {
    cardFailure = <Failure text="Could not load saved settings." onRetry={() => void staged.refetch()} />;
  }

  const offStatusText = owned
    ? "Refinement is not switched on yet. Edits are saved and apply automatically when it is."
    : "Refinement is not switched on yet.";
  const hasWaitingStaged = stagedLeft.some((item) => item.reason === null);
  const handoff409 = handoff.isError && handoff.error instanceof DatasetRequestError && handoff.error.status === 409;
  const handoffAccessErr = handoff.isError && accessErrorStatus(handoff.error) !== null;
  const refreshedAfter409 = handoff409 && settings.dataUpdatedAt > handoff.submittedAt;
  let handoffNotice: ReactNode = null;
  if (handoff.isPending) {
    handoffNotice = <p role="status" className="text-[11.5px] text-muted">Sending saved settings to Refinement…</p>;
  } else if (handoff409 && hasWaitingStaged && !refreshedAfter409) {
    handoffNotice = (
      <p role="status" className="text-[11.5px] text-muted">
        Saved settings are being sent to Refinement. This page will update when done.
      </p>
    );
  } else if (handoff409 && hasWaitingStaged && refreshedAfter409) {
    handoffNotice = (
      <div role="status" className="flex flex-wrap items-center gap-2 text-[11.5px] text-warn">
        <span>Some saved settings are still waiting to be applied.</span>
        <button type="button" className="button-secondary" onClick={() => handoff.mutate()}>
          Send saved settings
        </button>
      </div>
    );
  } else if (handoff.isError && !handoff409 && !handoffAccessErr) {
    const handoffMsg = handoff.error instanceof DatasetRequestError && handoff.error.status === 503
      ? UNAVAILABLE
      : refusalOf(handoff.error);
    handoffNotice = <Failure text={handoffMsg} onRetry={() => handoff.mutate()} />;
  }

  let statusClass = "text-muted";
  let statusRole: "alert" | "status" = "status";
  if (status.startsWith("Not saved:")) {
    statusClass = "text-err";
    statusRole = "alert";
  } else if (status === "Saved.") {
    statusClass = "text-ok";
  }

  const summaryMeta = (
    <span className="text-[11px] font-normal text-muted">
      {!serviceOn ? <span role="status">{offStatusText}</span> : null}
      {!serviceOn && summaryParts.length > 0 ? " · " : null}
      {summaryParts.join(" · ")}
    </span>
  );

  const card = (
    <section aria-label={heading} className="surface-card">
      <details className="group" open={open} onToggle={(event) => setOpen(event.currentTarget.open)}>
        <summary className="cursor-pointer rounded-[inherit] bg-elev/65 px-4 py-2.5 group-open:rounded-b-none group-open:border-b group-open:border-border-soft">
          <h2 className="inline-block max-w-[calc(100%-1.5rem)] break-words align-top font-mono text-[12px] font-medium">
            <span>{heading}</span>
            {!serviceOn || summaryParts.length > 0 ? <> {summaryMeta}</> : null}
          </h2>
        </summary>
        <div className="px-4 py-3">
          <p className="mb-1 text-[11.5px] text-muted">
            {lane
              ? `Empty fields inherit from ${folder.name}, except Target.`
              : "Lanes inherit these except Target."}
          </p>
          {serviceOn && !accessLost && !settings.data && !settings.isError ? <p role="status" className="py-2 font-mono text-[11px] text-faint">Loading settings…</p> : null}
          {serviceOn && source && !settings.isError && visibleRows.length === 0 ? (
            <p role="status" className="py-2 font-mono text-[11px] text-faint">No settings returned for this scope.</p>
          ) : null}
          <LoopSettingsAlerts.Provider value={open ? null : outlet}>
            {flatRows.length > 0 ? <div className="divide-y divide-border-soft">{flatRows}</div> : null}
          </LoopSettingsAlerts.Provider>
          {owned && !accessLost ? (
            <p className="mt-3 border-t border-border-soft pt-2.5 text-[11.5px] text-muted">
              When your workflow is refined or an eval is made for it, the agents&apos; sessions can also be kept for the
              admins of {SITE_NAME}, who use them to improve refinement. They can hold parts of your traces and your
              repository, and are deleted together with your workflow.
            </p>
          ) : null}
        </div>
      </details>
      <div ref={setOutlet} className="space-y-2 px-4 py-2 empty:hidden" />
      <div className="space-y-2 px-4 py-2 empty:hidden">
        {cardFailure}
        {!accessLost ? handoffNotice : null}
        {!accessLost && footerStagedLeft.length > 0 ? (
          <div className="space-y-1.5">
            {footerStagedLeft.map((item) => {
              const itemKey = `${item.lane}\0${item.name}`;
              const label = item.lane ? `Lane ${item.lane} · ${item.name}` : item.name;
              return (
                <StagedLeftNotice
                  key={itemKey}
                  item={item}
                  label={label}
                  clearing={clearingStaged.has(itemKey)}
                  error={clearStagedErrors[itemKey]}
                  onClear={() => clearStagedItem(item)}
                />
              );
            })}
          </div>
        ) : null}
        {status && !accessLost ? (
          <p role={statusRole} className={`text-[11.5px] ${statusClass}`}>
            {status}
          </p>
        ) : null}
        {interrupted && !accessLost ? (
          <p role="alert" className="text-[11.5px] text-err">
            Not saved: {INTERRUPTED_NOTICE}
          </p>
        ) : null}
      </div>
    </section>
  );
  return children ? (
    <>
      {card}
      <LaneAgentCatalog.Provider value={catalog}>{children}</LaneAgentCatalog.Provider>
    </>
  ) : card;
}
