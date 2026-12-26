"use client";

import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { WorkflowAgentRows } from "@/components/workflow-credential-field";
import { WorkflowDatabase } from "@/components/workflow-database";
import { Failure, refusalOf, UNAVAILABLE } from "@/components/workflow-refinement";
import { WorkflowRepository } from "@/components/workflow-repository";
import {
  AgentSettingsRows,
  choiceLabel,
  SettingRow,
  type SaveDependency,
  type SettingPlace,
  type SettingSaver,
} from "@/components/workflow-setting-field";
import {
  fetchRefinementSettings,
  refinementKeys,
  saveRefinementSetting,
  type AgentPick,
} from "@/data/refinement-client";
import type { LinkedRepository, TraceFolderDetail } from "@/data/traces-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { SITE_NAME } from "@/lib/site";

/** Per-scope save coordinator shared across remounts of the same viewer, workflow and lane. */
interface ScopeCoordinator {
  readonly chains: Map<string, Promise<void>>;
  nextBatchId: number;
  pendingCliBatchId: number | null;
  pendingModelBatchId: number | null;
  readonly failedBatchFields: Map<number, Set<string>>;
  suppressedRepair: boolean;
  inflight: number;
  readonly failed: Record<string, string>;
  readonly versions: Record<string, number>;
  readonly dirty: Set<string>;
  readonly listeners: Set<(savedNow: boolean) => void>;
}

/** Per-QueryClient map of scope coordinators, isolated by viewer, workflow and lane. */
const SCOPE_COORDINATORS = new WeakMap<QueryClient, Map<string, ScopeCoordinator>>();

/** Return the coordinator map for *client*, creating one on first use. */
function scopesFor(client: QueryClient): Map<string, ScopeCoordinator> {
  let map = SCOPE_COORDINATORS.get(client);
  if (!map) {
    map = new Map<string, ScopeCoordinator>();
    SCOPE_COORDINATORS.set(client, map);
  }
  return map;
}

/** Return the shared coordinator for *(client, scopeKey)*, creating one on first use. */
function coordinatorFor(client: QueryClient, scopeKey: string): ScopeCoordinator {
  const map = scopesFor(client);
  let scope = map.get(scopeKey);
  if (!scope) {
    scope = {
      chains: new Map<string, Promise<void>>(),
      nextBatchId: 0,
      pendingCliBatchId: null,
      pendingModelBatchId: null,
      failedBatchFields: new Map<number, Set<string>>(),
      suppressedRepair: false,
      inflight: 0,
      failed: {},
      versions: {},
      dirty: new Set<string>(),
      listeners: new Set<(savedNow: boolean) => void>(),
    };
    map.set(scopeKey, scope);
  }
  return scope;
}

/** Drop an idle coordinator once no listeners, chains, refusals or suppressed repair remain. */
function pruneCoordinator(client: QueryClient, scopeKey: string, scope: ScopeCoordinator): void {
  if (
    scope.chains.size === 0 &&
    scope.listeners.size === 0 &&
    !scope.suppressedRepair &&
    Object.keys(scope.failed).length === 0 &&
    scope.dirty.size === 0
  ) {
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
  if (repository) {
    return repository.folder ? `Target ${repository.full_name} / ${repository.folder}` : `Target ${repository.full_name}`;
  }
  return "No target: runs wait";
}

/** Dev's collapsible Loop settings card for a workflow or one of its lanes. */
export function LoopSettingsCard({ folder, userId, lane }: {
  folder: TraceFolderDetail;
  userId: string;
  lane?: string;
}) {
  // Updated in layout effect (before child passive unmount cleanup) so a viewer switch never flushes
  // the previous viewer's debounced edits under the next viewer's session.
  const activeViewerRef = useRef(userId);
  useLayoutEffect(() => {
    activeViewerRef.current = userId;
  }, [userId]);
  /** Return the viewer currently mounted in this card so unmount cleanup detects viewer switches. */
  const currentViewer = useCallback(() => activeViewerRef.current, []);
  // Scoping by viewer, workflow and lane resets open/closed state, drafts and errors on any scope or viewer change.
  return (
    <LoopSettingsScope
      key={`${userId}\n${folder.folder_id}\n${lane ?? ""}`}
      folder={folder}
      userId={userId}
      lane={lane}
      currentViewer={currentViewer}
    />
  );
}

/** One workflow-or-lane scope of the Loop settings card, holding its own debounced save queue. */
function LoopSettingsScope({ folder, userId, lane, currentViewer }: {
  folder: TraceFolderDetail;
  userId: string;
  lane?: string;
  currentViewer: () => string;
}) {
  const workflowId = folder.folder_id;
  const owned = folder.owner_id === userId;
  // Repository links apply strictly at their own scope; a lane never falls back to the workflow's repository.
  const workflowRepository = folder.refinement?.repository ?? null;
  const client = useQueryClient();
  const scopeKey = `${userId}\n${workflowId}\n${lane ?? ""}`;
  const key = refinementKeys.settings(userId, workflowId);
  const settings = useQuery({
    queryKey: [...key, lane ?? ""],
    queryFn: ({ signal }) => fetchRefinementSettings(workflowId, lane, signal),
  });
  useLiveSubjects([liveSubject.refinement(workflowId), owned && liveSubject.refinementModels(userId)], key);

  const timersRef = useRef<Record<string, { timer: ReturnType<typeof setTimeout>; flush: () => void }>>({});
  const mountedRef = useRef(true);
  const [status, setStatus] = useState<string>(() => statusOf(coordinatorFor(client, scopeKey), false) ?? "");

  /** Recompute the single bottom status line from this scope's in-flight, failed and dirty fields. */
  const refreshStatus = useCallback((savedNow: boolean) => {
    if (!mountedRef.current) return;
    const next = statusOf(coordinatorFor(client, scopeKey), savedNow);
    if (next !== null) setStatus(next);
  }, [client, scopeKey]);

  useEffect(() => {
    mountedRef.current = true;
    const scope = coordinatorFor(client, scopeKey);
    scope.listeners.add(refreshStatus);
    return () => {
      mountedRef.current = false;
      scope.listeners.delete(refreshStatus);
      const viewerChanged = currentViewer() !== userId;
      const pending = Object.entries(timersRef.current);
      timersRef.current = {};
      for (const [field, entry] of pending) {
        clearTimeout(entry.timer);
        if (viewerChanged) scope.dirty.delete(field);
        else entry.flush();
      }
      pruneCoordinator(client, scopeKey, scope);
    };
  }, [client, currentViewer, refreshStatus, scopeKey, userId]);

  /** Post one field value and update refusal/dirty state; caller handles queue serialization and reread. */
  const postField = useCallback(async (
    scope: ScopeCoordinator,
    field: string,
    value: string | AgentPick,
  ): Promise<boolean> => {
    const version = (scope.versions[field] ?? 0) + 1;
    scope.versions[field] = version;
    try {
      await saveRefinementSetting(workflowId, field, value, lane);
      delete scope.failed[field];
      if (!timersRef.current[field] && scope.versions[field] === version) {
        scope.dirty.delete(field);
      }
      if (field === "group" || field === "master_start") {
        void client.invalidateQueries({ queryKey: refinementKeys.workflow(userId, workflowId) });
        void client.invalidateQueries({ queryKey: refinementKeys.list(userId) });
      }
      return true;
    } catch (error) {
      scope.failed[field] = refusalOf(error);
      return false;
    }
  }, [client, lane, userId, workflowId]);

  /** Serialize one field or agent batch on *queueKey*, enforcing parent dependencies for agent writes. */
  const enqueue = useCallback((
    queueKey: string,
    entries: readonly (readonly [string, string | AgentPick])[],
    onSettled?: (ok: boolean) => void,
    isAgent = false,
  ): number => {
    const scope = coordinatorFor(client, scopeKey);
    const id = ++scope.nextBatchId;
    const writesCli = isAgent && entries.some(([field]) => field === "cli");
    const writesModel = isAgent && entries.some(([field]) => field === "model");

    let dependsOn: SaveDependency | undefined;
    if (isAgent) {
      if (writesCli) {
        // A fresh CLI change is a root batch and supersedes any older pending model parent.
        dependsOn = undefined;
      } else if (writesModel) {
        if (scope.pendingCliBatchId !== null) {
          dependsOn = { batchId: scope.pendingCliBatchId, field: "cli" };
        }
      } else if (scope.pendingModelBatchId !== null) {
        dependsOn = { batchId: scope.pendingModelBatchId, field: "model" };
      } else if (scope.pendingCliBatchId !== null) {
        dependsOn = { batchId: scope.pendingCliBatchId, field: "cli" };
      }

      if (writesCli) {
        scope.pendingCliBatchId = id;
        scope.pendingModelBatchId = writesModel ? id : null;
      } else if (writesModel) {
        scope.pendingModelBatchId = id;
      }
    }

    scope.inflight += 1;
    notifyScope(scope, false);
    const prev = scope.chains.get(queueKey) ?? Promise.resolve();
    const run = prev
      .catch(() => {})
      .then(async () => {
        let ok = true;
        let anySucceeded = false;
        let viewerSwitched = false;
        const failedFields = new Set<string>();
        try {
          if (currentViewer() !== userId) {
            viewerSwitched = true;
            ok = false;
            return;
          }
          if (dependsOn && scope.failedBatchFields.get(dependsOn.batchId)?.has(dependsOn.field)) {
            ok = false;
            for (const [field] of entries) failedFields.add(field);
            scope.failedBatchFields.set(id, failedFields);
            return;
          }
          for (let i = 0; i < entries.length; i += 1) {
            if (currentViewer() !== userId) {
              viewerSwitched = true;
              ok = false;
              break;
            }
            const [field, value] = entries[i];
            const passed = await postField(scope, field, value);
            if (passed) {
              anySucceeded = true;
            } else {
              ok = false;
              for (const [name] of entries.slice(i)) failedFields.add(name);
              scope.failedBatchFields.set(id, failedFields);
              break;
            }
          }
          if (anySucceeded && currentViewer() === userId) {
            await client.invalidateQueries({ queryKey: refinementKeys.settings(userId, workflowId) });
          }
        } finally {
          if (isAgent) {
            if (scope.pendingCliBatchId === id) scope.pendingCliBatchId = null;
            if (scope.pendingModelBatchId === id) scope.pendingModelBatchId = null;
            if (!viewerSwitched) {
              if (failedFields.has("cli") || failedFields.has("model")) {
                scope.suppressedRepair = true;
              } else if (writesModel || (writesCli && !writesModel)) {
                scope.suppressedRepair = false;
              }
            }
          }
          scope.inflight = Math.max(0, scope.inflight - 1);
          notifyScope(scope, anySucceeded);
          if (mountedRef.current) onSettled?.(ok);
        }
      });
    const tracked = run.finally(() => {
      if (scope.chains.get(queueKey) === tracked) {
        scope.chains.delete(queueKey);
        if (queueKey === "agent") scope.failedBatchFields.clear();
      }
      pruneCoordinator(client, scopeKey, scope);
    });
    scope.chains.set(queueKey, tracked);
    return id;
  }, [client, currentViewer, postField, scopeKey, userId, workflowId]);

  const saver = useMemo<SettingSaver>(() => ({
    save: (field, value, wait = 600, onSettled) => {
      if (timersRef.current[field]) {
        clearTimeout(timersRef.current[field].timer);
        delete timersRef.current[field];
      }
      if (wait === 0) {
        return enqueue(field, [[field, value]], onSettled, false);
      }
      /** Dispatch this debounced save on its queue and inform the field when settled. */
      const fire = () => {
        enqueue(field, [[field, value]], onSettled, false);
      };
      const timer = setTimeout(() => {
        delete timersRef.current[field];
        fire();
      }, wait);
      timersRef.current[field] = { timer, flush: fire };
      return 0;
    },
    saveAgent: (entries, onSettled) => {
      if (entries.length === 0) return 0;
      for (const [field] of entries) {
        if (timersRef.current[field]) {
          clearTimeout(timersRef.current[field].timer);
          delete timersRef.current[field];
        }
      }
      return enqueue("agent", entries, onSettled, true);
    },
    agentState: () => {
      const scope = coordinatorFor(client, scopeKey);
      return {
        hasPendingParent: scope.pendingCliBatchId !== null || scope.pendingModelBatchId !== null,
        suppressedRepair: scope.suppressedRepair,
      };
    },
    markDirty: (field, dirty) => {
      const scope = coordinatorFor(client, scopeKey);
      scope.versions[field] = (scope.versions[field] ?? 0) + 1;
      if (dirty) scope.dirty.add(field);
      else scope.dirty.delete(field);
      notifyScope(scope, false);
    },
  }), [client, enqueue, scopeKey]);

  const workflowRows = settings.data?.workflow ?? [];
  const rows = (lane ? settings.data?.lane : settings.data?.workflow) ?? [];
  const place: SettingPlace = { workflowId, userId, workflowName: folder.name, lane, owned };

  const stopAtRecord = rows.find((each) => each.name === "stop_at");
  const groupRecord = workflowRows.find((each) => each.name === "group");
  const cliRecord = rows.find((each) => each.name === "cli");
  const modelRecord = rows.find((each) => each.name === "model");
  const effortRecord = rows.find((each) => each.name === "effort");
  const wfCli = lane ? workflowRows.find((each) => each.name === "cli") : undefined;
  const wfModel = lane ? workflowRows.find((each) => each.name === "model") : undefined;
  const wfEffort = lane ? workflowRows.find((each) => each.name === "effort") : undefined;

  // Target uses app-owned repository links only; no lane app repository source exists until STA-1639.
  const scopeRepository = lane ? null : workflowRepository;
  const heading = lane ? `Loop settings for ${lane}` : "Loop settings";
  const summaryParts = [
    targetSummary(scopeRepository),
    stopAtRecord ? `stops at ${choiceLabel(stopAtRecord, stopAtRecord.value)}` : null,
    !lane && groupRecord ? `new lanes: ${choiceLabel(groupRecord, groupRecord.value)}` : null,
  ].filter(Boolean);
  const [open, setOpen] = useState(() => !scopeRepository);

  const visibleRows = rows.filter((setting) => !drawnElsewhere(setting.name, lane));
  const targetSetting = visibleRows.find((setting) => setting.name === "target");

  /** Target control for this scope: workflow repository picker at workflow scope, unlinked state on a lane. */
  const renderTargetControl = () => {
    if (!lane) {
      return (
        <WorkflowRepository
          workflowId={workflowId}
          userId={userId}
          repository={workflowRepository}
          owned={owned}
          embedded
        />
      );
    }
    return <span className="font-mono text-[11px] text-faint">None linked for this lane.</span>;
  };

  // Keep Target and Database as direct keyed siblings in one flat list so pending/503 -> loaded
  // transitions never remount an open repository picker or half-typed database form.
  const targetRow = (
    <div
      key="target"
      role="group"
      aria-label={targetSetting?.label ?? "Target"}
      className="grid gap-1 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3"
    >
      <span className="self-start text-[12px] text-muted">{targetSetting?.label ?? "Target"}</span>
      <div className="min-w-0 space-y-1">
        {renderTargetControl()}
        {targetSetting?.help ? <p className="text-[11px] text-muted">{targetSetting.help}</p> : null}
      </div>
    </div>
  );
  const databaseRow = <WorkflowDatabase key="database" place={place} embedded />;
  const flatRows: ReactNode[] = [];
  let databasePlaced = false;
  if (!targetSetting) flatRows.push(targetRow);
  for (const setting of visibleRows) {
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
          place={place}
          saver={saver}
        />,
      );
      continue;
    }
    if ((setting.name === "model" || setting.name === "effort") && cliRecord && modelRecord && effortRecord) {
      continue;
    }
    const inherited = lane ? workflowRows.find((each) => each.name === setting.name) : undefined;
    if (setting.type === "agent") {
      flatRows.push(
        <WorkflowAgentRows
          key={setting.name}
          setting={setting}
          inherited={inherited}
          place={place}
          saver={saver}
        />,
      );
      continue;
    }
    flatRows.push(
      <SettingRow
        key={setting.name}
        setting={setting}
        inherited={inherited}
        place={place}
        saver={saver}
      />,
    );
    if (setting.name === "linear") {
      flatRows.push(databaseRow);
      databasePlaced = true;
    }
  }
  if (!databasePlaced) flatRows.push(databaseRow);

  return (
    <div className="space-y-2">
      <details open={open} onToggle={(event) => setOpen(event.currentTarget.open)} aria-label={heading} className="surface-card">
        <summary className="cursor-pointer rounded-[inherit] border-b border-border-soft bg-elev/65 px-4 py-2.5">
          <div className="inline-flex flex-col gap-0.5 align-top">
            <h2 className="min-w-0 break-words font-mono text-[12px] font-medium">{heading}</h2>
            {summaryParts.length > 0 ? (
              <span className="text-[11px] text-muted">{summaryParts.join(" · ")}</span>
            ) : null}
          </div>
        </summary>
        <div className="px-4 py-3">
          <p className="mb-1 text-[11.5px] text-muted">
            {lane
              ? `Empty fields use ${folder.name}'s settings, except Target (each lane links its own repository).`
              : "Every lane uses these unless it sets its own on its page, except Target (each scope links its own repository)."}
          </p>
          {settings.isError ? (
            <Failure text={UNAVAILABLE} onRetry={() => void settings.refetch()} />
          ) : null}
          {!settings.data && !settings.isError ? (
            <p role="status" className="py-2 font-mono text-[11px] text-faint">Loading settings…</p>
          ) : null}
          <div className="divide-y divide-border-soft">{flatRows}</div>
          {status ? (
            <p
              role={status.startsWith("Not saved:") ? "alert" : "status"}
              className={`mt-2 text-[11.5px] ${
                status.startsWith("Not saved:") ? "text-err" : status === "Saved." ? "text-ok" : "text-muted"
              }`}
            >
              {status}
            </p>
          ) : null}
        </div>
      </details>
      {owned ? (
        <p className="px-1 text-xs text-muted">
          When your workflow is refined or an eval is made for it, the agents&apos; sessions can also be kept for the
          admins of {SITE_NAME}, who use them to improve refinement. They can hold parts of your traces and your
          repository, and are deleted together with your workflow.
        </p>
      ) : null}
    </div>
  );
}
