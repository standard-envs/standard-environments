"use client";

/**
 * Load/unload controls for one Unsloth Studio model (studio-load layer 2).
 * Lanes and context length are a user specification: this form prefills from
 * what the server currently reports and never invents a number.
 */

import { useEffect, useId, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { FieldHelp } from "@/components/ui/field-help";
import type { EndpointModel, StudioLoadRequest, StudioLoadStatus } from "@/contracts";
import { useIdentity } from "@/lib/identity";
import { liveSubject, readUntil, useLiveEvents, oneAtATime } from "@/lib/live-events";
import { STUDIO_LOAD_HELP, type LoadFieldHelp } from "@/lib/studio-load-help";

// Retries of one failed progress read, after 1, 2 and 4 s, before giving up.
const MAX_PROGRESS_FAILURES = 3;
// Studio exposes progress only as a snapshot, so a running load is read again this long after each reply.
const PROGRESS_SAMPLE_MS = 2_000;
// A deploy restart keeps the API away about a minute (2026-11-02 boot rerun), so sampled
// reads failing for twice that end the load the way a change notice's failed read does.
const SAMPLE_OUTAGE_MS = 120_000;
// polling-allowed: sampling StudioLoadForm Studio exposes progress only as a snapshot, sampled only while a viewer watches a running load
// Mirrors StudioLoadRequest (services/api schemas): 32 entries, 200 chars each.
const MAX_EXTRA_ARGS = 32;
const MAX_EXTRA_ARG_CHARS = 200;
const ACTION_UNAVAILABLE = "Loading is not available in this view.";
const IDLE_MESSAGE = "Load is no longer tracked; refresh the server to re-check.";

// polling-allowed: retry readWithRetries failure-only backoff of 1, 2 and 4 s, three retries
/** Run `read`, retrying a failed attempt after 1, 2 and 4 s unless `stopped()`; only a
 *  failed request is retried, so an unchanged load is never re-read on a timer. */
function readWithRetries<T>(read: () => Promise<T>, stopped: () => boolean, retries = MAX_PROGRESS_FAILURES, delayMs = 1_000): Promise<T> {
  return read().catch((error: unknown) => {
    if (retries <= 0 || stopped()) throw error;
    return new Promise<T>((resolve, reject) => {
      setTimeout(() => {
        if (stopped()) reject(error);
        else readWithRetries(read, stopped, retries - 1, delayMs * 2).then(resolve, reject);
      }, delayMs);
    });
  });
}

const FIELD =
  "h-6 w-full rounded-sm border border-border bg-bg px-1.5 font-mono text-[10.5px] text-text outline-none focus:border-accent disabled:opacity-50";

/** A load field's visible label and its help, both named by the field's one help row. */
function FieldHeading({
  row,
  htmlFor,
  suffix,
  align,
}: {
  row: LoadFieldHelp;
  htmlFor: string;
  suffix?: string;
  align?: "left" | "right";
}) {
  return (
    <span className="flex items-center gap-1">
      <label htmlFor={htmlFor}>
        {row.label}
        {suffix}
      </label>
      <FieldHelp label={row.label} what={row.what} enter={row.enter} note={row.note} align={align} />
    </span>
  );
}

function idleStatus(state: StudioLoadStatus["state"], error: string | null = null): StudioLoadStatus {
  return {
    state,
    phase: null,
    fraction: null,
    bytesLoaded: null,
    bytesTotal: null,
    error,
    startedAt: null,
  };
}

function parseExtraArgs(raw: string): readonly string[] {
  return raw
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
}

/** One reported load setting as the form holds it: a list is one entry per line. */
// Review (an empty or space-padded argument is lost on a manual reload): the field is
// one argument per line, so it cannot hold either, and the form never sends one. Such
// a list comes only from a load made outside this form; pressing Load here replaces
// it with what the field shows, which the next report and the round then state.
function reportedText(options: EndpointModel["loadOptions"], name: string): string {
  const value = options?.settings?.[name];
  if (value === undefined) return "";
  return typeof value === "string" ? value : value.join("\n");
}

/** The reported options as the form's field values; empty where nothing is reported. */
function reportedFields(options: EndpointModel["loadOptions"]) {
  return {
    contextLength:
      options?.contextLength != null
        ? String(options.contextLength)
        : options?.nativeContextLength != null
          ? String(options.nativeContextLength)
          : "",
    // Never a literal default: empty when the server reports nothing loaded.
    lanes: options?.parallelSlots != null ? String(options.parallelSlots) : "",
    ggufVariant: options?.ggufVariant ?? "",
    cacheTypeKv: reportedText(options, "cache_type_kv"),
    speculativeType: reportedText(options, "speculative_type"),
    gpuMemoryMode: reportedText(options, "gpu_memory_mode"),
    extraArgs: reportedText(options, "llama_extra_args"),
  };
}

function blankToNull(value: string): string | null {
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

/** Current edits and the action that applies them. */
export interface StudioSettingsController {
  automatic: boolean;
  dirty: boolean;
  valid: boolean;
  apply: () => Promise<void>;
}

export interface StudioLoadFormProps {
  onController?: (controller: StudioSettingsController) => void;
  embedded?: boolean;
  readonly endpointId: string;
  readonly model: EndpointModel;
  /** `undefined` is a host that omitted this write (module NOOP_SYNC). */
  readonly onLoad: (
    endpointId: string,
    gatewayAlias: string,
    request: StudioLoadRequest,
  ) => Promise<StudioLoadStatus | undefined>;
  readonly onUnload: (endpointId: string, gatewayAlias: string) => Promise<void>;
  readonly onLoadProgress: (
    endpointId: string,
    gatewayAlias: string,
  ) => Promise<StudioLoadStatus | undefined>;
  /** Reconcile cached model identity after terminal load outcomes, lost tracking,
   *  or exhausted progress retries. */
  readonly onLoaded: () => void | Promise<void>;
  /** Mirrors whether a load is in flight, so a launch gate can refuse mid-reload. */
  readonly onActiveChange?: (active: boolean) => void;
}

/** Whether the document is visible, following the Page Visibility API. */
function useDocumentVisible(): boolean {
  const [visible, setVisible] = useState(() => typeof document === "undefined" || document.visibilityState !== "hidden");
  useEffect(() => {
    const onChange = () => setVisible(document.visibilityState !== "hidden");
    document.addEventListener("visibilitychange", onChange);
    return () => document.removeEventListener("visibilitychange", onChange);
  }, []);
  return visible;
}

/** Edit one Studio load request and report verified completion. */
export function StudioLoadForm({
  endpointId,
  model,
  onLoad,
  onUnload,
  onLoadProgress,
  onLoaded,
  onActiveChange, onController, embedded = false,
}: StudioLoadFormProps) {
  const options = model.loadOptions;
  const saved = options?.requested;
  const listId = useId();
  // The model's last load as the server reported it.
  const reported = saved ? {
    contextLength: String(saved.contextLength), lanes: String(saved.lanes),
    ggufVariant: saved.ggufVariant ?? "", cacheTypeKv: saved.cacheTypeKv ?? "",
    speculativeType: saved.speculativeType ?? "", gpuMemoryMode: saved.gpuMemoryMode ?? "",
    extraArgs: saved.llamaExtraArgs.join("\n"),
  } : reportedFields(options);
  const [contextLength, setContextLength] = useState(reported.contextLength);
  const [lanes, setLanes] = useState(reported.lanes);
  const [ggufVariant, setGgufVariant] = useState(reported.ggufVariant);
  const [cacheTypeKv, setCacheTypeKv] = useState(reported.cacheTypeKv);
  const [speculativeType, setSpeculativeType] = useState(reported.speculativeType);
  const [gpuMemoryMode, setGpuMemoryMode] = useState(reported.gpuMemoryMode);
  const [extraArgs, setExtraArgs] = useState(reported.extraArgs);
  // A refresh can report other values for the same model (a reload in Studio's own
  // screen, a value the server normalized): follow it, but never over an unsent edit.
  const report = JSON.stringify(reported);
  const fields = JSON.stringify({
    contextLength,
    lanes,
    ggufVariant,
    cacheTypeKv,
    speculativeType,
    gpuMemoryMode,
    extraArgs,
  } satisfies typeof reported);
  const [seenReport, setSeenReport] = useState(report);
  // What the fields held when last filled from a report or sent; fields that differ
  // from it are an unsent edit, and putting them back ends it.
  const [settled, setSettled] = useState(report);
  if (report !== seenReport) {
    setSeenReport(report);
    // Nothing is unsent when the fields hold what they were filled from or sent, or
    // what the server reports, before this refresh or in it.
    if ([settled, seenReport, report].includes(fields)) {
      setSettled(report);
      setContextLength(reported.contextLength);
      setLanes(reported.lanes);
      setGgufVariant(reported.ggufVariant);
      setCacheTypeKv(reported.cacheTypeKv);
      setSpeculativeType(reported.speculativeType);
      setGpuMemoryMode(reported.gpuMemoryMode);
      setExtraArgs(reported.extraArgs);
    }
  }
  /** A field's change handler. */
  const edit =
    (set: (value: string) => void) =>
    (event: { target: { value: string } }) =>
      set(event.target.value);
  const [status, setStatusState] = useState<StudioLoadStatus | null>(null);
  // Counts replies, so the sampler waits a full period after each one even when two replies are equal.
  const [replies, setReplies] = useState(0);
  /** Keep a reply and count it. */
  const setStatus = (next: StudioLoadStatus | null) => {
    setStatusState(next);
    setReplies((count) => count + 1);
  };
  const [unloading, setUnloading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const live = useLiveEvents();
  const { identity } = useIdentity();
  const endpointsSubject = liveSubject.endpoints(identity.userId);
  // Removes the live subscription that re-reads progress while a load runs.
  const followStopRef = useRef<(() => void) | null>(null);
  // Bumped on every stop/restart; a response checks it against its own
  // capture to discard a stale reply from a superseded or unmounted wait.
  const followTokenRef = useRef(0);
  // Ends a settings wait, and its live subscription, when following stops.
  const settingsWaitRef = useRef<AbortController | null>(null);
  // Reads progress once more as a change would, set by whichever wait is running.
  const rereadRef = useRef<(() => void) | null>(null);
  // True while a progress read (retries included) is under way, so the sampler never stacks one on it.
  const readingRef = useRef(false);
  // Marks the one read the sampler starts: its final failure means the API is unreachable, not that the load failed.
  const sampledRef = useRef(false);
  // When sampled reads began failing in a row; a read that lands clears it.
  const outageSinceRef = useRef<number | null>(null);

  /** Whether the read starting now is the sampler's; clears the mark so the next read is not. */
  function takeSampled() {
    const sampled = sampledRef.current;
    sampledRef.current = false;
    return sampled;
  }

  /** Whether sampled reads have been failing for less than `SAMPLE_OUTAGE_MS`. */
  function outageContinues() {
    const now = Date.now();
    outageSinceRef.current ??= now;
    return now - outageSinceRef.current < SAMPLE_OUTAGE_MS;
  }

  /** Stop every wait on this model's load: the progress follow and a settings wait. */
  function stopFollowing() {
    followTokenRef.current += 1;
    followStopRef.current?.();
    followStopRef.current = null;
    rereadRef.current = null;
    sampledRef.current = false;
    outageSinceRef.current = null;
    settingsWaitRef.current?.abort(new Error("Settings editor changed during load."));
    settingsWaitRef.current = null;
  }

  useEffect(() => stopFollowing, []);

  const contextValue = Number(contextLength);
  const lanesValue = Number(lanes);
  const contextValid =
    contextLength.trim() !== "" &&
    Number.isInteger(contextValue) &&
    contextValue >= 1024;
  const lanesValid =
    lanes.trim() !== "" &&
    Number.isInteger(lanesValue) &&
    lanesValue >= 1 &&
    lanesValue <= 64;
  const loading = status?.state === "loading";
  const extraArgsList = parseExtraArgs(extraArgs);
  const extraArgsValid =
    extraArgsList.length <= MAX_EXTRA_ARGS &&
    extraArgsList.every((item) => item.length <= MAX_EXTRA_ARG_CHARS);
  const canSubmit = contextValid && lanesValid && extraArgsValid && !loading && !unloading;

  const onActiveChangeRef = useRef(onActiveChange);
  useEffect(() => { onActiveChangeRef.current = onActiveChange; });
  useEffect(() => {
    onActiveChangeRef.current?.(loading);
  }, [loading]);
  useEffect(() => () => onActiveChangeRef.current?.(false), []);
  const visible = useDocumentVisible();
  // Review note: Code rule 10 bars timed reads; the owner approved this one on 2026-11-07. Studio
  // pushes no progress, so a visible form reads a running load one period after each reply, and
  // stops when the load ends, the tab hides or the form unmounts (`polling-allowed: sampling` above).
  useEffect(() => {
    if (!loading || !visible) return;
    const timer = setTimeout(() => {
      const reread = rereadRef.current;
      if (readingRef.current || !reread) return;
      sampledRef.current = true;
      reread();
    }, PROGRESS_SAMPLE_MS);
    return () => clearTimeout(timer);
  }, [loading, visible, replies]);

  /** Re-read a running load's progress and reconcile terminal model identity changes. */
  function readProgress(token: number, sampled = false): Promise<void> {
    return readWithRetries(() => onLoadProgress(endpointId, model.gatewayAlias), () => followTokenRef.current !== token)
      .then(async (next) => {
        if (followTokenRef.current !== token) return;
        outageSinceRef.current = null;
        if (!next) {
          stopFollowing();
          setStatus(idleStatus("failed", ACTION_UNAVAILABLE));
          return;
        }
        setStatus(next);
        // Idle also ends the follow. With no tracked job, reconcile the endpoint.
        if (next.state === "loading") return;
        stopFollowing();
        const settled = followTokenRef.current;
        try {
          await onLoaded();
        } catch (error) {
          if (followTokenRef.current === settled && next.state !== "failed") {
            setStatus(idleStatus("failed", error instanceof Error ? error.message : "Could not verify Studio settings"));
          }
        }
      })
      .catch(async (error: unknown) => {
        if (followTokenRef.current !== token) return;
        // A sample that cannot reach the API leaves the load running, for up to SAMPLE_OUTAGE_MS.
        if (sampled && outageContinues()) {
          setReplies((count) => count + 1);
          return;
        }
        stopFollowing();
        setStatus(
          idleStatus(
            "failed",
            error instanceof Error ? error.message : "load progress failed",
          ),
        );
        // The server-side load may have finished while progress was unavailable.
        try {
          await onLoaded();
        } catch {
          // Keep the progress failure already shown by the form.
        }
      });
  }

  /** Follow a running load: each change to the viewer's endpoints re-reads its progress. */
  function startFollowing(since: number) {
    stopFollowing();
    const token = followTokenRef.current;
    const follow = oneAtATime(async () => {
      const sampled = takeSampled();
      if (followTokenRef.current !== token) return;
      readingRef.current = true;
      try {
        await readProgress(token, sampled);
      } finally {
        readingRef.current = false;
      }
    });
    rereadRef.current = follow;
    if (live && endpointsSubject) followStopRef.current = live.add([endpointsSubject], follow, since);
  }

  /** Submit the standalone editor and reconcile successful or failed terminal loads. */
  async function handleLoad() {
    const request: StudioLoadRequest = {
      contextLength: contextValue,
      lanes: lanesValue,
      ggufVariant: blankToNull(ggufVariant),
      cacheTypeKv: blankToNull(cacheTypeKv),
      speculativeType: blankToNull(speculativeType),
      gpuMemoryMode: blankToNull(gpuMemoryMode),
      llamaExtraArgs: extraArgsList,
    };
    setSubmitting(true);
    setSettled(fields);
    // An unload or unmount bumps the token; a load reply landing after that
    // must not start following a model the user just let go of.
    const token = followTokenRef.current;
    // This runs in a click handler, not render; it records when the load began, so a change during it is caught.
    // eslint-disable-next-line react-hooks/purity
    const since = Date.now();
    try {
      const initial = await onLoad(endpointId, model.gatewayAlias, request);
      if (followTokenRef.current !== token) return;
      if (!initial) {
        setStatus(idleStatus("failed", ACTION_UNAVAILABLE));
        return;
      }
      setStatus(initial);
      if (initial.state === "loading") startFollowing(since);
      else if (initial.state === "loaded" || initial.state === "failed") await onLoaded();
    } catch (error) {
      if (followTokenRef.current !== token) return;
      setStatus(
        idleStatus("failed", error instanceof Error ? error.message : "load failed"),
      );
    } finally {
      setSubmitting(false);
    }
  }

  async function handleUnload() {
    stopFollowing();
    setUnloading(true);
    try {
      await onUnload(endpointId, model.gatewayAlias);
      setStatus(null);
    } catch (error) {
      setStatus(
        idleStatus("failed", error instanceof Error ? error.message : "unload failed"),
      );
    } finally {
      setUnloading(false);
    }
  }

  const request: StudioLoadRequest = {
    contextLength: contextValue, lanes: lanesValue,
    ggufVariant: blankToNull(ggufVariant), cacheTypeKv: blankToNull(cacheTypeKv),
    speculativeType: blankToNull(speculativeType), gpuMemoryMode: blankToNull(gpuMemoryMode),
    llamaExtraArgs: extraArgsList,
  };
  const observed: StudioLoadRequest = {
    contextLength: options?.contextLength ?? 0, lanes: options?.parallelSlots ?? 0,
    ggufVariant: options?.ggufVariant ?? null,
    cacheTypeKv: blankToNull(reportedText(options, "cache_type_kv")),
    speculativeType: blankToNull(reportedText(options, "speculative_type")),
    gpuMemoryMode: blankToNull(reportedText(options, "gpu_memory_mode")),
    llamaExtraArgs: parseExtraArgs(reportedText(options, "llama_extra_args")),
  };

  const requestKey = JSON.stringify(request);
  const dirty = status?.state === "failed" || model.loaded !== true || requestKey !== JSON.stringify(saved ?? observed) || (contextValue !== options?.contextLength || lanesValue !== options?.parallelSlots || (request.ggufVariant !== null && request.ggufVariant !== options?.ggufVariant));
  const [initialRequestKey] = useState(requestKey);
  const automatic = !saved && model.loaded !== true && !canSubmit && requestKey === initialRequestKey;
  const applyRef = useRef(async () => {});
  const controllerRef = useRef(onController);
  useEffect(() => { controllerRef.current = onController; });
  useEffect(() => {
    controllerRef.current?.({ dirty, valid: canSubmit, automatic, apply: () => applyRef.current() });
  }, [dirty, canSubmit, automatic, requestKey]);

  /** Apply this editor's values and wait until the API verifies the loaded configuration. */
  async function applySettings() {
    if (!canSubmit) throw new Error("Enter valid context length and lanes before saving settings.");
    stopFollowing();
    const token = followTokenRef.current;
    const since = Date.now();
    setSubmitting(true);
    setSettled(fields);
    try {
      let next = dirty
        ? await onLoad(endpointId, model.gatewayAlias, request)
        : await onLoadProgress(endpointId, model.gatewayAlias);
      if (token !== followTokenRef.current) throw new Error("Settings editor changed during load.");
      // The server owns the wait and load deadlines; keep tracking its outcome,
      // re-reading on each change it records to the viewer's endpoints.
      if (next?.state === "loading") {
        setStatus(next);
        let latest = next;
        const wait = new AbortController();
        settingsWaitRef.current = wait;
        next = await readUntil(live, {
          subjects: endpointsSubject ? [endpointsSubject] : [],
          read: async () => {
            const sampled = takeSampled();
            readingRef.current = true;
            try {
              const read = await readWithRetries(
                () => onLoadProgress(endpointId, model.gatewayAlias),
                () => token !== followTokenRef.current,
              );
              outageSinceRef.current = null;
              if (read?.state === "loading" && token === followTokenRef.current) {
                latest = read;
                setStatus(read);
              }
              return read;
            } catch (error) {
              if (sampled && token === followTokenRef.current && outageContinues()) {
                setReplies((count) => count + 1);
                return latest;
              }
              if (token === followTokenRef.current) await onLoaded();
              throw error;
            } finally {
              readingRef.current = false;
            }
          },
          done: (read) => read?.state !== "loading",
          deadlineMs: null,
          timeout: () => new Error("unreachable"),
          cancelled: () => token !== followTokenRef.current,
          since,
          signal: wait.signal,
          onReread: (run) => {
            if (token === followTokenRef.current) rereadRef.current = run;
          },
        });
      }
      if (token !== followTokenRef.current) throw new Error("Settings editor changed during load.");
      if (next?.state === "failed") await onLoaded();
      if (next?.state !== "loaded") throw new Error(next?.error ?? "Model settings could not be verified. Try saving again.");
      setStatus(next);
      await onLoaded();
    } catch (error) {
      setStatus(idleStatus("failed", error instanceof Error ? error.message : "Settings failed"));
      throw error;
    } finally {
      setSubmitting(false);
    }
  }
  useEffect(() => { applyRef.current = applySettings; });
  const Container = embedded ? "div" : "form";

  return (
    <Container
      className="grid gap-1.5"
      aria-label={`Load ${model.displayName}`}
      onSubmit={(event) => {
        event.preventDefault();
        if (!embedded) void handleLoad();
      }}
    >
      <div className="grid grid-cols-2 gap-1.5">
        <div className="grid gap-0.5 font-mono text-[10px] text-faint">
          <FieldHeading row={STUDIO_LOAD_HELP.contextLength} htmlFor={`${listId}-contextLength-input`} />
          <input
            id={`${listId}-contextLength-input`}
            aria-label={STUDIO_LOAD_HELP.contextLength.label}
            className={FIELD}
            type="number"
            min={1024}
            step={1}
            value={contextLength}
            onChange={edit(setContextLength)}
            disabled={loading || submitting}
          />
          {options?.nativeContextLength != null ? (
            <span>native max {options.nativeContextLength.toLocaleString()}</span>
          ) : null}
        </div>
        <div className="grid gap-0.5 font-mono text-[10px] text-faint">
          <FieldHeading row={STUDIO_LOAD_HELP.lanes} htmlFor={`${listId}-lanes-input`} align="right" />
          <input
            id={`${listId}-lanes-input`}
            aria-label={STUDIO_LOAD_HELP.lanes.label}
            className={FIELD}
            type="number"
            min={1}
            max={64}
            step={1}
            value={lanes}
            onChange={edit(setLanes)}
            disabled={loading || submitting}
          />
        </div>
      </div>
      <div className="grid grid-cols-2 gap-1.5">
        <div className="grid gap-0.5 font-mono text-[10px] text-faint">
          <FieldHeading row={STUDIO_LOAD_HELP.ggufVariant} htmlFor={`${listId}-ggufVariant-input`} />
          <input
            id={`${listId}-ggufVariant-input`}
            aria-label={STUDIO_LOAD_HELP.ggufVariant.label}
            className={FIELD}
            value={ggufVariant}
            onChange={edit(setGgufVariant)}
            disabled={loading || submitting}
          />
        </div>
        <div className="grid gap-0.5 font-mono text-[10px] text-faint">
          <FieldHeading row={STUDIO_LOAD_HELP.cacheTypeKv} htmlFor={`${listId}-cacheTypeKv-input`} align="right" />
          <input
            id={`${listId}-cacheTypeKv-input`}
            aria-label={STUDIO_LOAD_HELP.cacheTypeKv.label}
            className={FIELD}
            list={`${listId}-cacheTypeKv`}
            value={cacheTypeKv}
            onChange={edit(setCacheTypeKv)}
            disabled={loading || submitting}
          />
          <datalist id={`${listId}-cacheTypeKv`}>
            {STUDIO_LOAD_HELP.cacheTypeKv.values.map((value) => (
              <option key={value} value={value} />
            ))}
          </datalist>
        </div>
        <div className="grid gap-0.5 font-mono text-[10px] text-faint">
          <FieldHeading row={STUDIO_LOAD_HELP.speculativeType} htmlFor={`${listId}-speculativeType-input`} />
          <input
            id={`${listId}-speculativeType-input`}
            aria-label={STUDIO_LOAD_HELP.speculativeType.label}
            className={FIELD}
            list={`${listId}-speculativeType`}
            value={speculativeType}
            onChange={edit(setSpeculativeType)}
            disabled={loading || submitting}
          />
          <datalist id={`${listId}-speculativeType`}>
            {STUDIO_LOAD_HELP.speculativeType.values.map((value) => (
              <option key={value} value={value} />
            ))}
          </datalist>
        </div>
        <div className="grid gap-0.5 font-mono text-[10px] text-faint">
          <FieldHeading row={STUDIO_LOAD_HELP.gpuMemoryMode} htmlFor={`${listId}-gpuMemoryMode-input`} align="right" />
          <input
            id={`${listId}-gpuMemoryMode-input`}
            aria-label={STUDIO_LOAD_HELP.gpuMemoryMode.label}
            className={FIELD}
            list={`${listId}-gpuMemoryMode`}
            value={gpuMemoryMode}
            onChange={edit(setGpuMemoryMode)}
            disabled={loading || submitting}
          />
          <datalist id={`${listId}-gpuMemoryMode`}>
            {STUDIO_LOAD_HELP.gpuMemoryMode.values.map((value) => (
              <option key={value} value={value} />
            ))}
          </datalist>
        </div>
      </div>
      <div className="grid gap-0.5 font-mono text-[10px] text-faint">
        <FieldHeading
          row={STUDIO_LOAD_HELP.extraArgs}
          htmlFor={`${listId}-extraArgs-input`}
          suffix=" (one per line)"
        />
        <textarea
          id={`${listId}-extraArgs-input`}
          aria-label={STUDIO_LOAD_HELP.extraArgs.label}
          className={`${FIELD} h-14 resize-none`}
          value={extraArgs}
          onChange={edit(setExtraArgs)}
          disabled={loading || submitting}
        />
        {!extraArgsValid ? (
          <p role="alert" className="font-mono text-[10.5px] text-danger">
            Extra args: at most {MAX_EXTRA_ARGS} entries of {MAX_EXTRA_ARG_CHARS} characters
            or fewer.
          </p>
        ) : null}
      </div>
      <div className="flex items-center gap-1.5">
        {!embedded ? <Button
          type="submit"
          variant="primary"
          size="sm"
          disabled={!canSubmit || submitting}
        >
          {loading ? "Loading…" : model.loaded ? "Reload" : "Load"}
        </Button> : null}
        {model.loaded ? (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => void handleUnload()}
            disabled={unloading || submitting || loading}
          >
            {unloading ? "Unloading…" : "Unload"}
          </Button>
        ) : null}
      </div>
      {status?.state === "loading" ? (
        <p role="status" className="font-mono text-[10.5px] text-faint">
          {status.phase ?? "loading"}
          {status.fraction != null ? ` · ${Math.round(status.fraction * 100)}%` : ""}
        </p>
      ) : null}
      {status?.state === "failed" && status.error ? (
        <p role="alert" className="font-mono text-[10.5px] text-err">
          {status.error}
        </p>
      ) : null}
      {status?.state === "idle" ? (
        <p role="alert" className="font-mono text-[10.5px] text-warn">
          {IDLE_MESSAGE}
        </p>
      ) : null}
    </Container>
  );
}
