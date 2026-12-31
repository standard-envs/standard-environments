"use client";

import { useQueryClient, type QueryClient, type QueryKey } from "@tanstack/react-query";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type Dispatch, type RefObject, type SetStateAction } from "react";

import { SettingFailure } from "@/components/loop-settings-alert";
import { refusalOf } from "@/components/workflow-refinement";
import { accessErrorStatus, useActiveFolderViewer } from "@/components/workflow-setting-field";
import { DatasetRequestError } from "@/data/dataset-client";
import { cliEfforts } from "@/data/loop-settings-defaults";
import {
  refinementKeys,
  saveRefinementModel,
  type RefinementModelChange,
  type RefinementSetting,
  type SettingModel,
} from "@/data/refinement-client";
import { onAccountChange } from "@/lib/early-mint";
import { useIdentity } from "@/lib/identity";
import * as identityStore from "@/lib/identity-store";
import { isViewerClientRetired } from "@/lib/viewer-cache";
import { recordWriteRefusal } from "@/lib/zero-revocation-gate";

const EMPTY_EFFORTS: ReadonlySet<string> = new Set();

interface ModelDraft {
  readonly cli: string;
  readonly name: string;
  readonly checked: ReadonlySet<string>;
}

/** Ephemeral cross-client outcome awaiting one-time handoff to a live mounted workflow view. */
type PendingModelOutcome =
  | { readonly kind: "committed"; readonly generation: number; readonly devUserId: string | null }
  | { readonly kind: "accessLost"; readonly error: DatasetRequestError; readonly generation: number; readonly devUserId: string | null };

/** Listener registered by a mounted workflow scope; returns true only when a live client accepted it. */
type ModelScopeListener = (event: PendingModelOutcome) => boolean;

/** Per-workflow model-catalog write queue and cross-client handoff state keyed by `(userId, workflowId)`. */
interface ModelScope {
  chain: Promise<void>;
  generation: number;
  pending: number;
  reconciling: number;
  unreconciled: boolean;
  pendingOutcome: PendingModelOutcome | null;
  lastClientRef: WeakRef<QueryClient> | null;
  readonly views: Set<ModelScopeListener>;
}

/** Mounted component callbacks held behind one `WeakRef` so in-flight writes never retain Fibers or clients. */
interface ModelOriginState {
  mounted: boolean;
  saving: boolean;
  cli: string;
  stillActive: () => boolean;
  onAccessLost?: (error: DatasetRequestError) => void;
  setDraft: Dispatch<SetStateAction<ModelDraft>>;
  setSaving: (value: boolean) => void;
  setError: (value: { readonly cli: string; readonly error: unknown } | null) => void;
}

/** Per-workflow write queues and cross-client delivery handles (never strongly retaining a `QueryClient`). */
const MODEL_SCOPES = new Map<string, ModelScope>();
/** Active `onAccountChange` unsubscribe while at least one scope buffers a pending outcome. */
let stopPendingAccountWatch: (() => void) | null = null;

/** Drop any retired or collected client weak-ref on *scope*. */
function releaseRetiredClientRef(scope: ModelScope): void {
  const prev = scope.lastClientRef?.deref();
  if (!prev || isViewerClientRetired(prev)) scope.lastClientRef = null;
}

/** Keep one `onAccountChange` listener only while any scope holds a buffered pending outcome. */
function syncPendingAccountWatch(): void {
  const hasBuffered = Array.from(MODEL_SCOPES.values()).some((scope) => scope.pendingOutcome !== null);
  if (hasBuffered && !stopPendingAccountWatch) {
    stopPendingAccountWatch = onAccountChange(() => {
      for (const [key, scope] of Array.from(MODEL_SCOPES.entries())) {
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

/** Drop an idle scope once no writes, reconciliations, views, unreconciled commits or buffered outcomes remain. */
function pruneScope(scopeKey: string, scope: ModelScope): void {
  releaseRetiredClientRef(scope);
  if (
    scope.pending === 0 &&
    scope.reconciling === 0 &&
    !scope.unreconciled &&
    scope.pendingOutcome === null &&
    scope.views.size === 0 &&
    MODEL_SCOPES.get(scopeKey) === scope
  ) {
    MODEL_SCOPES.delete(scopeKey);
  }
  syncPendingAccountWatch();
}

/** Return the durable scope for *(client, scopeKey)*, chaining across retired or collected clients. */
function scopeFor(client: QueryClient, scopeKey: string): ModelScope {
  const existing = MODEL_SCOPES.get(scopeKey);
  if (existing) {
    releaseRetiredClientRef(existing);
    const prev = existing.lastClientRef?.deref();
    if (prev === undefined || prev === client) {
      existing.lastClientRef = new WeakRef(client);
      return existing;
    }
  }
  const scope: ModelScope = {
    chain: Promise.resolve(),
    generation: 0,
    pending: 0,
    reconciling: 0,
    unreconciled: false,
    pendingOutcome: null,
    lastClientRef: new WeakRef(client),
    views: new Set(),
  };
  MODEL_SCOPES.set(scopeKey, scope);
  return scope;
}

/** Merge *outcome* into *current*, prioritizing `accessLost` over `committed` within the same generation. */
function mergePendingOutcome(current: PendingModelOutcome | null, outcome: PendingModelOutcome): PendingModelOutcome {
  if (!current || outcome.generation > current.generation) return outcome;
  if (outcome.generation < current.generation) return current;
  return current.kind === "accessLost" && outcome.kind === "committed" ? current : outcome;
}

/** Deliver *outcome* to live views on *scope*, or buffer it until a compatible workflow view mounts. */
function deliverModelOutcome(scopeKey: string, scope: ModelScope, outcome: PendingModelOutcome): void {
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
function registerModelScopeView(client: QueryClient, scopeKey: string, listener: ModelScopeListener): () => void {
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

/** Return an account-change flag and stop handle capturing no component or client scope. */
function watchAccountFlag(isDevelopment: boolean): {
  readonly devUserId: string | null;
  readonly changed: () => boolean;
  readonly stop: () => void;
} {
  const devUserId = isDevelopment ? identityStore.getSnapshot().userId : null;
  let dirty = false;
  const stop = onAccountChange(() => { dirty = true; });
  return {
    devUserId,
    changed: () => dirty || (devUserId !== null && identityStore.getSnapshot().userId !== devUserId),
    stop,
  };
}

/** Enqueue one model-list write at module scope so its promise chain never retains a retired `QueryClient`. */
function enqueueModelWrite(
  queue: ModelScope,
  scopeKey: string,
  workflowId: string,
  body: RefinementModelChange,
  prefixKey: QueryKey,
  settingsKey: QueryKey,
  isDevelopment: boolean,
  originClientRef: WeakRef<QueryClient>,
  originStateRef: WeakRef<{ current: ModelOriginState }>,
): void {
  const generation = ++queue.generation;
  queue.pending += 1;
  const account = watchAccountFlag(isDevelopment);
  /** Return the originating `QueryClient` only while it is still live and on the same account. */
  const liveOrigin = () => {
    if (account.changed()) return null;
    const origin = originClientRef.deref();
    return origin && !isViewerClientRetired(origin) ? origin : null;
  };
  /** Whether this write's originating viewer is still active on the same account and client. */
  const writeViewerActive = () => Boolean(liveOrigin() && originStateRef.deref()?.current.stillActive());
  /** Cancel pre-commit settings reads and re-read on the live client, or hand off to a replacement client. */
  const reconcileSettings = async () => {
    if (account.changed()) return;
    const outcome: PendingModelOutcome = { kind: "committed", generation, devUserId: account.devUserId };
    const origin = liveOrigin();
    if (origin && writeViewerActive()) {
      await origin.cancelQueries({ queryKey: prefixKey });
      if (account.changed() || queue.generation !== generation) return;
      const stillLive = liveOrigin();
      // POST returns workflow settings only; refetch scoped queries rather than replacing lane caches.
      if (stillLive && writeViewerActive()) await stillLive.invalidateQueries({ queryKey: prefixKey });
      else if (!stillLive) deliverModelOutcome(scopeKey, queue, outcome);
    } else if (!origin) {
      deliverModelOutcome(scopeKey, queue, outcome);
    }
  };

  const run = queue.chain
    .catch(() => {})
    .then(async () => {
      if (!writeViewerActive()) {
        if (!account.changed() && queue.generation === generation && queue.unreconciled) {
          queue.unreconciled = false;
          deliverModelOutcome(scopeKey, queue, { kind: "committed", generation, devUserId: account.devUserId });
        }
        return;
      }
      try {
        await saveRefinementModel(workflowId, body);
        if (queue.generation !== generation) {
          if (!account.changed()) queue.unreconciled = true;
          return;
        }
        queue.unreconciled = false;
        const state = originStateRef.deref()?.current;
        if (!body.remove && state?.mounted && queue.generation === generation && writeViewerActive()) {
          const sentEfforts = body.efforts ?? [];
          state.setDraft((now) => {
            const sameEfforts =
              now.checked.size === sentEfforts.length && sentEfforts.every((effort) => now.checked.has(effort));
            if (now.cli !== body.cli || now.name !== body.model || !sameEfforts) return now;
            return { cli: body.cli, name: "", checked: EMPTY_EFFORTS };
          });
        }
        await reconcileSettings();
      } catch (cause) {
        const lost = accessErrorStatus(cause);
        if (lost !== null && cause instanceof DatasetRequestError) {
          queue.unreconciled = false;
          if (account.changed()) return;
          const origin = liveOrigin();
          if (origin) {
            const state = originStateRef.deref()?.current;
            if (state?.mounted) state.setError(null);
            recordWriteRefusal(origin, settingsKey, cause, { persistWhenAbsent: true });
            state?.onAccessLost?.(cause);
          } else {
            deliverModelOutcome(scopeKey, queue, {
              kind: "accessLost",
              error: cause,
              generation,
              devUserId: account.devUserId,
            });
          }
          return;
        }
        const state = originStateRef.deref()?.current;
        if (state?.mounted && queue.generation === generation && writeViewerActive() && state.cli === body.cli) {
          state.setError({ cli: body.cli, error: cause });
        }
        if (queue.generation === generation && queue.unreconciled) {
          queue.unreconciled = false;
          await reconcileSettings();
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

/** Subscribe a mounted workflow settings scope to retired-client model commits and access refusals. */
export function useModelScopeHandoff(
  enabled: boolean,
  userId: string,
  workflowId: string,
  settingsKey: QueryKey,
  onAccessLost?: (error: DatasetRequestError) => void,
  canKeepWriting?: () => boolean,
): void {
  const client = useQueryClient();
  const { isDevelopment } = useIdentity();
  const folderViewerActive = useActiveFolderViewer(userId, workflowId, client);
  const scopeKey = `${userId}\n${workflowId}`;
  const settingsKeyRef = useRef(settingsKey);
  const onAccessLostRef = useRef(onAccessLost);
  const canKeepWritingRef = useRef(canKeepWriting);
  const folderViewerActiveRef = useRef(folderViewerActive);
  useLayoutEffect(() => {
    settingsKeyRef.current = settingsKey;
    onAccessLostRef.current = onAccessLost;
    canKeepWritingRef.current = canKeepWriting;
    folderViewerActiveRef.current = folderViewerActive;
  }, [canKeepWriting, folderViewerActive, onAccessLost, settingsKey]);

  useLayoutEffect(() => {
    if (!enabled) return;
    let mounted = true;
    const prefixKey = refinementKeys.settings(userId, workflowId);
    const clientRef = new WeakRef(client);
    /** Cancel any pre-commit settings reads and re-read on this live client, handing off if retired. */
    const reconcileCommitted = (scope: ModelScope, outcome: PendingModelOutcome) => {
      const account = watchAccountFlag(isDevelopment);
      scope.reconciling += 1;
      const current = clientRef.deref();
      if (!current || isViewerClientRetired(current)) {
        account.stop();
        scope.reconciling = Math.max(0, scope.reconciling - 1);
        deliverModelOutcome(scopeKey, scope, outcome);
        return;
      }
      void current
        .cancelQueries({ queryKey: prefixKey })
        .then(() => {
          if (account.changed() || scope.generation !== outcome.generation) return;
          const live = clientRef.deref();
          if (!live || isViewerClientRetired(live)) {
            deliverModelOutcome(scopeKey, scope, outcome);
            return;
          }
          if (folderViewerActiveRef.current() && (!canKeepWritingRef.current || canKeepWritingRef.current())) {
            void live.invalidateQueries({ queryKey: prefixKey });
          }
        })
        .catch(() => {})
        .finally(() => {
          account.stop();
          scope.reconciling = Math.max(0, scope.reconciling - 1);
          pruneScope(scopeKey, scope);
        });
    };

    /** Accept a cross-client handoff and persist any refusal into this client's refusal cache. */
    const onScopeEvent: ModelScopeListener = (event) => {
      const live = clientRef.deref();
      if (!mounted || !live || isViewerClientRetired(live)) return false;
      if (event.devUserId !== null && identityStore.getSnapshot().userId !== event.devUserId) return true;
      if (event.kind === "accessLost") {
        recordWriteRefusal(live, settingsKeyRef.current, event.error, { persistWhenAbsent: true });
        onAccessLostRef.current?.(event.error);
        return true;
      }
      if (!folderViewerActiveRef.current() || (canKeepWritingRef.current && !canKeepWritingRef.current())) return true;
      const scope = MODEL_SCOPES.get(scopeKey);
      if (scope) reconcileCommitted(scope, event);
      return true;
    };
    const unregister = registerModelScopeView(client, scopeKey, onScopeEvent);
    return () => {
      mounted = false;
      unregister();
    };
  }, [client, enabled, isDevelopment, scopeKey, userId, workflowId]);
}

/** Engine-ordered efforts when supplied; otherwise built-ins first, then added-only efforts. */
// Older services omit setting_efforts, so shadowing the sole built-in for an effort moves it last.
export function effortChoicesOf(
  cliRecord: RefinementSetting,
  serviceEfforts?: readonly string[] | null,
): readonly string[] {
  if (serviceEfforts !== undefined && serviceEfforts !== null) return serviceEfforts;
  const seen = new Set<string>();
  for (const addedOnly of [false, true]) {
    for (const choice of cliRecord.choices) {
      for (const model of choice.models ?? []) {
        if (Boolean(model.added) !== addedOnly) continue;
        for (const effort of model.efforts) seen.add(effort);
      }
    }
  }
  return [...seen];
}

/** Workflow-only owner control for adding or removing custom models on the chosen CLI. */
export function YourModelsRow({
  disclosure,
  workflowId,
  userId,
  cli,
  cliLabel,
  models,
  efforts,
  serviceOn,
  onAccessLost,
  canKeepWriting,
  scopeManaged = false,
}: {
  workflowId: string;
  userId: string;
  cli: string;
  cliLabel: string;
  models: readonly SettingModel[];
  efforts: readonly string[];
  disclosure?: RefObject<HTMLDetailsElement | null>;
  serviceOn: boolean;
  onAccessLost?: (error: DatasetRequestError) => void;
  canKeepWriting?: () => boolean;
  /** True when the enclosing `LoopSettingsScope` already registers the cross-client handoff listener. */
  scopeManaged?: boolean;
}) {
  const client = useQueryClient();
  const { isDevelopment } = useIdentity();
  const folderViewerActive = useActiveFolderViewer(userId, workflowId, client);
  const scopeKey = `${userId}\n${workflowId}`;
  const prefixKey = useMemo(() => refinementKeys.settings(userId, workflowId), [userId, workflowId]);
  const settingsKey = useMemo(() => [...refinementKeys.settings(userId, workflowId), ""], [userId, workflowId]);
  const [saving, setSaving] = useState(false);
  const [errorState, setErrorState] = useState<{ readonly cli: string; readonly error: unknown } | null>(null);
  const [draft, setDraft] = useState<ModelDraft>({
    cli,
    name: "",
    checked: EMPTY_EFFORTS,
  });
  const name = draft.cli === cli ? draft.name : "";
  const checked = draft.cli === cli ? draft.checked : EMPTY_EFFORTS;

  /** Return whether this scope may still mutate or refresh settings queries. */
  const isActive = useCallback(
    () => serviceOn && folderViewerActive() && (!canKeepWriting || canKeepWriting()),
    [canKeepWriting, folderViewerActive, serviceOn],
  );

  useModelScopeHandoff(serviceOn && !scopeManaged, userId, workflowId, settingsKey, onAccessLost, isActive);

  const originRef = useRef<ModelOriginState>({
    mounted: true,
    saving: false,
    cli,
    stillActive: isActive,
    onAccessLost,
    setDraft,
    setSaving,
    setError: setErrorState,
  });
  useLayoutEffect(() => {
    const origin = originRef.current;
    origin.mounted = true;
    origin.cli = cli;
    origin.stillActive = isActive;
    origin.onAccessLost = onAccessLost;
    origin.setDraft = setDraft;
    origin.setSaving = setSaving;
    origin.setError = setErrorState;
    return () => {
      origin.mounted = false;
    };
  }, [cli, isActive, onAccessLost]);

  // Match dev drawYours(): changing Agent CLI drops the prior draft and refusal even if switched back.
  const prevCliRef = useRef(cli);
  useEffect(() => {
    if (prevCliRef.current === cli) return;
    prevCliRef.current = cli;
    disclosure?.current?.toggleAttribute("open", models.some((model) => model.added));
    setDraft({ cli, name: "", checked: EMPTY_EFFORTS });
    setErrorState(null);
  }, [cli, disclosure, models]);

  /** Enqueue one add or remove request on this workflow's serialized model queue. */
  const submit = useCallback((body: RefinementModelChange) => {
    if (!serviceOn || originRef.current.saving || !isActive()) return;
    originRef.current.saving = true;
    setSaving(true);
    setErrorState(null);
    enqueueModelWrite(
      scopeFor(client, scopeKey),
      scopeKey,
      workflowId,
      body,
      prefixKey,
      settingsKey,
      isDevelopment,
      new WeakRef(client),
      new WeakRef(originRef),
    );
  }, [client, isActive, isDevelopment, prefixKey, scopeKey, serviceOn, settingsKey, workflowId]);

  /** Toggle one effort checkbox in the draft for the current CLI. */
  const toggleEffort = (effort: string) => {
    if (!serviceOn) return;
    setDraft((was) => {
      const base = was.cli === cli ? was.checked : EMPTY_EFFORTS;
      const baseName = was.cli === cli ? was.name : "";
      const next = new Set(base);
      if (next.has(effort)) next.delete(effort);
      else next.add(effort);
      return { cli, name: baseName, checked: next };
    });
    if (errorState) setErrorState(null);
  };

  if (!serviceOn) return null;
  const supported = cliEfforts(cli, models);
  const allowed = efforts.filter((level) => supported.has(level));
  const added = models.filter((model) => model.added);
  const showError = errorState !== null && accessErrorStatus(errorState.error) === null && errorState.cli === cli;

  return (
    <details ref={disclosure} open={added.length > 0 || showError} aria-label="Custom models" className="py-2.5 sm:pl-[11.75rem]">
      <summary className="mb-2 cursor-pointer text-xs text-accent">Custom models</summary>
      <div className="min-w-0 space-y-2">
        {added.length > 0 ? (
          <div className="flex flex-wrap gap-1.5">
            {added.map((model) => {
              const removeLabel = `Take ${model.value} off ${cliLabel}'s list`;
              return (
                <span
                  key={model.value}
                  className="inline-flex items-center gap-1 rounded border border-border bg-elev px-2 py-0.5 font-mono text-[11px]"
                >
                  <span>{model.efforts.length ? `${model.value} (${model.efforts.join(", ")})` : model.value}</span>
                  <button
                    type="button"
                    className="text-muted hover:text-text"
                    aria-label={removeLabel}
                    title={removeLabel}
                    disabled={saving}
                    onClick={() => submit({ cli, model: model.value, remove: true })}
                  >
                    ×
                  </button>
                </span>
              );
            })}
          </div>
        ) : null}
        <div className="flex flex-wrap items-center gap-2">
          <input
            className="input min-w-[12rem] flex-1 font-mono text-[12px]"
            aria-label="Custom model name"
            placeholder="model, as the CLI takes it"
            autoComplete="off"
            spellCheck={false}
            value={name}
            onChange={(event) => {
              if (!serviceOn) return;
              const nextName = event.target.value;
              setDraft((was) => ({ cli, name: nextName, checked: was.cli === cli ? was.checked : EMPTY_EFFORTS }));
              if (errorState) setErrorState(null);
            }}
          />
          {allowed.map((effort) => (
            <label key={effort} className="inline-flex items-center gap-1 text-[11.5px] text-muted">
              <input
                type="checkbox"
                value={effort}
                disabled={saving}
                checked={checked.has(effort)}
                onChange={() => toggleEffort(effort)}
              />
              <span>{effort}</span>
            </label>
          ))}
          {/* Review (PR 4897, blank add): keep Add enabled so clicking it surfaces the service's own
              422 validation sentence; the refinement service validates stripped names before writing. */}
          <button
            type="button"
            className="button-secondary"
            disabled={saving}
            onClick={() => submit({ cli, model: name, efforts: allowed.filter((effort) => checked.has(effort)) })}
          >
            Add to {cliLabel}
          </button>
        </div>
        {showError ? (
          <SettingFailure field="Custom models" text={`Could not change the model list: ${refusalOf(errorState.error)}`} />
        ) : null}
        <p className="text-[11px] text-muted">
          Adds or removes models for this CLI across your workflows. Leave efforts unchecked if the model name includes its effort.
        </p>
      </div>
    </details>
  );
}
