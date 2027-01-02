"use client";

import { useEffect, useRef, useState } from "react";

import type { Transcript } from "@/contracts";
import type { AtifStep } from "@/contracts/atif";
import { transcriptFromAtif } from "@/data/hooks";
import {
  streamWorkflowSession,
  WorkflowStreamError,
  type WorkflowSession,
  type WorkflowSessionStreamEvent,
} from "@/data/workflow-runs-client";
import { mergeSteps } from "@/lib/atif";

/** Live transcript state for the single selected workflow session lane. */
export interface WorkflowSessionStreamResult {
  readonly transcript: Transcript | undefined;
  readonly sessionState: WorkflowSession | undefined;
  readonly stepCount: number;
  readonly connected: boolean;
  readonly reconnecting: boolean;
  readonly notFound: boolean;
  readonly error: Error | null;
  readonly isPending: boolean;
}

interface Snapshot extends WorkflowSessionStreamResult {
  readonly key: string;
}

/** Build the `TranscriptViewer` model from the latest session state and merged steps. */
function buildTranscript(
  session: WorkflowSession | undefined,
  sessionId: string,
  steps: readonly AtifStep[],
): Transcript {
  return transcriptFromAtif(
    sessionId,
    {
      schema_version: session?.schema_version ?? "ATIF-v1.7-preview", // Review, shown invalid: no API sends a v2 version with v1 steps.
      agent: {
        name: session?.cli ?? "unknown",
        model_name: session?.model_name ?? null,
      },
      steps,
    },
    session?.ended_at ? "complete" : "running",
    session?.estimated_cost_usd ?? null,
    {
      lane: session?.seat ?? null,
      sourceComplete: false,
      structured: true,
      costMeasurementSource: "uploader_estimate",
      hideMissingCost: true,
    },
  );
}

/** Wait *milliseconds* unless *signal* aborts first. */
function retryDelay(milliseconds: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    /** Clear the timer and listener when either fires. */
    function done() {
      window.clearTimeout(timer);
      signal.removeEventListener("abort", done);
      resolve();
    }
    const timer = window.setTimeout(done, milliseconds);
    signal.addEventListener("abort", done, { once: true });
  });
}

/** Stream one workflow session lane with `Last-Event-ID` resume and retryable backoff. */
export function useWorkflowSessionStream(
  workflowId: string,
  session: WorkflowSession | undefined,
  enabled = true,
): WorkflowSessionStreamResult {
  const sessionId = session?.session_id;
  const sessionRef = useRef(session);
  useEffect(() => {
    sessionRef.current = session;
  }, [session]);

  const activeStream = Boolean(enabled && workflowId && sessionId);
  const key = activeStream ? `${workflowId}\u0000${sessionId}` : "";
  const [snapshot, setSnapshot] = useState<Snapshot>();

  useEffect(() => {
    if (!activeStream || !sessionId) return;
    const controller = new AbortController();
    let active = true;
    let cursor: number | undefined;
    let steps: readonly AtifStep[] = [];
    let pending: AtifStep[] = [];
    let state: WorkflowSession | undefined = sessionRef.current;
    let connected = false;
    let retry = 0;
    let previewTimer: ReturnType<typeof setTimeout> | undefined;

    /** Merge any buffered step burst into `steps`. */
    const flushSteps = () => {
      if (pending.length === 0) return;
      steps = mergeSteps(steps, pending);
      pending = [];
    };

    /** Emit the latest snapshot if this session is still mounted. */
    const publish = (overrides: Partial<WorkflowSessionStreamResult> = {}) => {
      if (!active) return;
      setSnapshot({
        key,
        transcript: buildTranscript(state, sessionId, steps),
        sessionState: state,
        stepCount: steps.length,
        connected,
        reconnecting: false,
        notFound: false,
        error: null,
        isPending: false,
        ...overrides,
      });
    };

    /** Flush pending steps after a brief burst window. */
    const schedulePreview = () => {
      if (previewTimer !== undefined) return;
      previewTimer = setTimeout(() => {
        previewTimer = undefined;
        if (!active) return;
        flushSteps();
        publish();
      }, 50);
    };

    /** Handle one `state` or `step` event from the session stream. */
    const onEvent = (event: WorkflowSessionStreamEvent) => {
      if (!active) return;
      connected = true;
      if (event.type === "state") {
        flushSteps();
        state = event.data;
        publish();
        return;
      }
      // Reset backoff only when a new step arrives, not on a bare state frame.
      retry = 0;
      cursor = event.id;
      pending.push(event.data);
      schedulePreview();
    };

    /** Keep the stream open across reconnects until unmounted or refused. */
    const run = async () => {
      while (active) {
        try {
          await streamWorkflowSession(
            workflowId,
            sessionId,
            onEvent,
            controller.signal,
            cursor,
          );
        } catch (error) {
          if (!active || controller.signal.aborted) return;
          if (previewTimer !== undefined) {
            clearTimeout(previewTimer);
            previewTimer = undefined;
          }
          flushSteps();
          const wasConnected = connected;
          connected = false;
          if (error instanceof WorkflowStreamError && error.retryable) {
            retry += 1;
            publish({ connected: false, reconnecting: !wasConnected });
            await retryDelay(
              Math.min(100 * 2 ** (retry - 1), 2_000),
              controller.signal,
            );
            continue;
          }
          const notFound =
            error instanceof WorkflowStreamError && error.status === 404;
          const cause =
            error instanceof Error
              ? error
              : new Error("Workflow session stream failed");
          publish({
            connected: false,
            notFound,
            error: notFound ? null : cause,
          });
          return;
        }
      }
    };
    void run();
    return () => {
      active = false;
      if (previewTimer !== undefined) clearTimeout(previewTimer);
      controller.abort();
    };
  }, [activeStream, key, sessionId, workflowId]);

  if (!activeStream || snapshot?.key !== key) {
    return {
      transcript: undefined,
      sessionState: undefined,
      stepCount: 0,
      connected: false,
      reconnecting: false,
      notFound: false,
      error: null,
      isPending: activeStream,
    };
  }
  return snapshot;
}
