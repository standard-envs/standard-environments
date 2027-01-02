import { z } from "zod";

import { trimLane } from "@/app/(app)/tasks/workflows/workflow-lane-name";
import type { AtifStep } from "@/contracts/atif";
import { requestErrorDetail } from "@/data/client";
import { DatasetRequestError } from "@/data/dataset-client";
import { fetchZip } from "@/data/traces-client";
import { stepSchema } from "@/data/trial-stream";
import { workflowOutcomesSchema } from "@/data/workflow-outcomes";
import { API_BASE_URL } from "@/lib/api-base";
import {
  consumeSseFrames,
  DEFAULT_MAX_SSE_FRAME_BYTES,
  parseSseLines,
} from "@/lib/sse-frames";
import { retryableStatus } from "@/lib/stream-backoff";

const finiteNonnegative = z.number().finite().nonnegative();
// Review (#5229), shown invalid: API sends JSON numbers (`int | float`, no int64 cap),
// lossless through 9e15; rejecting >MAX_SAFE_INTEGER with `.int()` would crash the run
// page on valid unbounded counts, and stringifying breaks the numeric OpenAPI contract.
const nonnegativeInteger = finiteNonnegative.refine(Number.isInteger, "Expected integer");

/** One live metric figure with its observed versus eligible coverage. */
export const workflowMetricSchema = z.object({
  value: finiteNonnegative.nullable(),
  source: z.string(),
  covered: nonnegativeInteger,
  eligible: nonnegativeInteger,
});

/** Summed live session metrics and how many sessions contributed. */
export const workflowMetricsSchema = z.object({
  measured_sessions: z.number().int().nonnegative(),
  total_sessions: z.number().int().nonnegative(),
  measures: z.record(z.string(), workflowMetricSchema),
});

/** Owner-only recorded gateway spend and priced call counts for a session or run. */
export const gatewayCostSchema = z.object({
  cost_usd: finiteNonnegative.nullable(),
  cost_usd_known: z.number().int().nonnegative(),
  call_count: z.number().int().nonnegative(),
});

/** Run-level gateway spend plus the separate estimate for uncovered sessions. */
export const runGatewayCostSchema = gatewayCostSchema.extend({
  unmatched_session_count: z.number().int().nonnegative(),
  unmatched_estimated_cost_usd: finiteNonnegative.nullable(),
});

/** Wire shape for one workflow run (ADR-0079). */
export const workflowRunSchema = z.object({
  run_id: z.string().min(1),
  workflow_id: z.string().min(1),
  lane: z.string().min(1),
  folder: z.string().min(1),
  name: z.string(),
  source_url: z.string().nullable(),
  started_at: z.string(),
  last_event_at: z.string(),
  ended_at: z.string().nullable(),
  outcomes: workflowOutcomesSchema.nullish(),
  session_count: z.number().int().nonnegative(),
  // Optional so responses from APIs older than STA-1935 still parse.
  total_sessions: z.number().int().nonnegative().optional(),
  priced_sessions: z.number().int().nonnegative().optional(),
  step_count: z.number().int().nonnegative(),
  total_tokens: z.number().int().nonnegative().nullable(),
  // Default null so a response from an API older than #4341 still parses.
  estimated_cost_usd: finiteNonnegative.nullable().default(null),
  gateway_cost: runGatewayCostSchema.nullable().optional(),
});

/** Per-agent rollup inside workflow run detail (`seat`, or CLI when absent). */
export const workflowAgentSchema = z.object({
  label: z.string(),
  seat: z.string().nullable(),
  session_ids: z.array(z.string().min(1)),
  total_sessions: z.number().int().nonnegative(),
  priced_sessions: z.number().int().nonnegative(),
  step_count: z.number().int().nonnegative(),
  total_tokens: z.number().int().nonnegative().nullable(),
  estimated_cost_usd: finiteNonnegative.nullable().default(null),
  metrics: workflowMetricsSchema.nullable().optional(),
  started_at: z.string(),
  last_activity_at: z.string(),
});

/** Contract shape for one session inside a workflow run (`se_key_prefix` omitted). */
export const workflowSessionSchema = z.object({
  session_id: z.string().min(1),
  run_id: z.string().min(1),
  cli: z.string(),
  cli_session_id: z.string(),
  seat: z.string().nullable(),
  parent_session_id: z.string().nullable(),
  parent_cli_session_id: z.string().nullable(),
  model_name: z.string().nullable(),
  step_count: z.number().int().nonnegative(),
  total_tokens: z.number().int().nonnegative().nullable(),
  estimated_cost_usd: finiteNonnegative.nullable(),
  gateway_cost: gatewayCostSchema.nullable().optional(),
  gateway_cost_included_in_parent: z.boolean().nullable().optional(),
  trace_group_id: z.string().nullable(),
  started_at: z.string(),
  last_event_at: z.string(),
  ended_at: z.string().nullable(),
  // Optional: no API sends it yet, and a session without it is read as the v1 preview.
  schema_version: z.string().min(1).nullish(),
});

/** Response body of `GET /workflows/{workflow_id}/runs/{run_id}`. */
export const workflowRunDetailSchema = workflowRunSchema.extend({
  sessions: z.array(workflowSessionSchema),
  agents: z.array(workflowAgentSchema).optional(),
  metrics: workflowMetricsSchema.nullable().optional(),
});

/** Response body of `GET /workflows/{workflow_id}/runs`. */
export const workflowRunListSchema = z.object({
  runs: z.array(workflowRunSchema),
});

/** Response body of `GET /workflows/{workflow_id}/lanes`, by each newest run's activity. */
export const workflowLaneListSchema = z.object({
  lanes: z.array(
    z.object({
      name: z.string().min(1),
      runs: z.number().int().positive(),
      newest: workflowRunSchema,
      has_open_run: z.boolean(),
    }),
  ),
});

/** Response body of `POST /workflows/{workflow_id}/end`. */
export const workflowEndSchema = z.object({
  run_id: z.string().min(1),
  ended_at: z.string(),
});

export type WorkflowMetric = z.infer<typeof workflowMetricSchema>;
export type WorkflowMetrics = z.infer<typeof workflowMetricsSchema>;
export type WorkflowGatewayCost = z.infer<typeof gatewayCostSchema>;
export type WorkflowRunGatewayCost = z.infer<typeof runGatewayCostSchema>;
export type WorkflowRun = z.infer<typeof workflowRunSchema>;
export type WorkflowAgent = z.infer<typeof workflowAgentSchema>;
export type WorkflowSession = z.infer<typeof workflowSessionSchema>;
export type WorkflowRunDetail = z.infer<typeof workflowRunDetailSchema>;
export type WorkflowLane = z.infer<typeof workflowLaneListSchema>["lanes"][number];

/** One SSE event emitted by `GET /workflows/{workflow_id}/sessions/{session_id}/stream`. */
export type WorkflowSessionStreamEvent =
  | { readonly type: "state"; readonly data: WorkflowSession }
  | { readonly type: "step"; readonly id: number; readonly data: AtifStep };

type ParsedWorkflowEvent =
  | WorkflowSessionStreamEvent
  | { readonly type: "ignored" };

/** Query keys for workflow run reads, scoped by signed-in user id. */
export const workflowKeys = {
  runPrefix: (userId: string, workflowId: string) =>
    ["workflow-run", userId, workflowId] as const,
  run: (userId: string, workflowId: string, runId: string) =>
    ["workflow-run", userId, workflowId, runId] as const,
  runRowPrefix: (userId: string, workflowId: string) =>
    ["workflow-run-row", userId, workflowId] as const,
  runRow: (userId: string, workflowId: string, runId: string) =>
    ["workflow-run-row", userId, workflowId, runId] as const,
  runs: (userId: string, workflowId: string, lane?: string) =>
    lane === undefined
      ? (["workflow-runs", userId, workflowId] as const)
      : (["workflow-runs", userId, workflowId, lane] as const),
  lanes: (userId: string, workflowId: string) =>
    ["workflow-lanes", userId, workflowId] as const,
};

/** Transport, HTTP, or framing error raised while reading a workflow session stream. */
export class WorkflowStreamError extends Error {
  /** Store the HTTP status and whether reconnecting with backoff can recover. */
  constructor(
    message: string,
    readonly status: number | null,
    readonly retryable: boolean,
  ) {
    super(message);
    this.name = "WorkflowStreamError";
  }
}

/** Optional test seams for `streamWorkflowSession`. */
export interface WorkflowStreamOptions {
  readonly maxFrameBytes?: number;
}

/** Extract an API error `detail` string, or fall back to an HTTP status message. */
function errorDetail(payload: unknown, status: number, subject = "Workflow run request"): string {
  if (payload && typeof payload === "object" && "detail" in payload) {
    const { detail } = payload as { detail: unknown };
    if (typeof detail === "string" && detail) return detail;
  }
  return `${subject} failed with HTTP ${status}`;
}

/** Return *url* only when it uses `http:` or `https:`, matching the DB check constraint. */
export function safeSourceUrl(url: string | null | undefined): string | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    return parsed.protocol === "http:" || parsed.protocol === "https:"
      ? parsed.href
      : null;
  } catch {
    return null;
  }
}

/** Build a non-retryable framing error for a malformed session SSE response. */
function protocolError(): WorkflowStreamError {
  return new WorkflowStreamError("Workflow session stream response is invalid", null, false);
}

/** Build a retryable error when the stream disconnects or closes unexpectedly. */
function transportError(): WorkflowStreamError {
  return new WorkflowStreamError("Workflow session stream disconnected", null, true);
}

/** Parse one raw SSE block into a `state`, `step`, or ignored restart frame. */
function parseWorkflowFrame(
  lines: readonly string[],
  cursor: number,
): ParsedWorkflowEvent {
  const rawFrame = parseSseLines(lines);
  if (!rawFrame) throw protocolError();
  const { eventName, eventId, data } = rawFrame;
  // Step ids never restart for workflow sessions, so ignore reset/restart frames.
  if (eventName === "reset" || eventName === "restarted") return { type: "ignored" };
  let payload: unknown;
  try {
    payload = JSON.parse(data.join("\n"));
  } catch {
    throw protocolError();
  }
  try {
    if (eventName === "state") {
      return { type: "state", data: workflowSessionSchema.parse(payload) };
    }
    if (eventName === "step") {
      const id = Number(eventId);
      const step = stepSchema.parse(payload);
      if (!eventId || !Number.isSafeInteger(id) || id <= cursor || id !== step.step_id) {
        throw protocolError();
      }
      return { type: "step", id, data: step };
    }
    throw protocolError();
  } catch (error) {
    if (error instanceof WorkflowStreamError) throw error;
    throw protocolError();
  }
}

/** One page of a workflow's runs, newest start first. `before` pages and `lane` filters one lane. */
export async function fetchWorkflowRuns(
  workflowId: string,
  before?: string,
  signal?: AbortSignal,
  lane?: string,
): Promise<WorkflowRun[]> {
  const params = new URLSearchParams();
  if (before) params.set("before", before);
  if (lane !== undefined) params.set("lane", lane);
  const query = params.toString() !== "" ? `?${params.toString()}` : "";
  const response = await fetch(
    `${API_BASE_URL}/workflows/${encodeURIComponent(workflowId)}/runs${query}`,
    { method: "GET", signal },
  );
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new DatasetRequestError(errorDetail(payload, response.status), response.status);
  }
  return workflowRunListSchema.parse(payload).runs;
}

/** Every lane of a workflow that has a run, with its count of runs and its newest run. */
export async function fetchWorkflowLanes(
  workflowId: string,
  signal?: AbortSignal,
): Promise<WorkflowLane[]> {
  const response = await fetch(
    `${API_BASE_URL}/workflows/${encodeURIComponent(workflowId)}/lanes`,
    { method: "GET", signal },
  );
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new DatasetRequestError(errorDetail(payload, response.status), response.status);
  }
  return workflowLaneListSchema.parse(payload).lanes;
}

/** One run of a workflow the caller owns, as one zip. */
export async function fetchWorkflowRunArchive(
  workflowId: string,
  runId: string,
): Promise<Blob> {
  return fetchZip(
    `${API_BASE_URL}/workflows/${encodeURIComponent(workflowId)}/runs/${encodeURIComponent(runId)}/archive`,
  );
}

/** Delete one lane of the caller's workflow; its runs, saved traces and lane config go at once. */
export async function deleteWorkflowLane(workflowId: string, lane: string): Promise<void> {
  const response = await fetch(
    `${API_BASE_URL}/workflows/${encodeURIComponent(workflowId)}/lanes?lane=${encodeURIComponent(lane)}`,
    { method: "DELETE" },
  );
  if (!response.ok) {
    const payload: unknown = await response.json().catch(() => null);
    throw new DatasetRequestError(
      errorDetail(payload, response.status, "Workflow lane deletion"),
      response.status,
    );
  }
}

/** Event fields sent with an explicit owner end so refinement can act on it (ADR-0093). */
const RUN_ENDED_EVENT = { type: "workflow.run.ended", version: 1 } as const;

/** End a run and record its v1 run-ended event (ADR-0093). Repeat ends return the first time. */
export async function endWorkflowRun(
  workflowId: string,
  lane: string,
  run: string,
): Promise<{ run_id: string; ended_at: string }> {
  const response = await fetch(
    `${API_BASE_URL}/workflows/${encodeURIComponent(workflowId)}/end`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...RUN_ENDED_EVENT, lane, run }),
    },
  );
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new DatasetRequestError(errorDetail(payload, response.status), response.status);
  }
  return workflowEndSchema.parse(payload);
}

/** Canonicalize a supplied lane and refuse blank values so `?lane=` never falls back to workflow scope. */
function targetLaneParam(lane: string): string {
  const canonical = trimLane(lane);
  if (!canonical) {
    throw new Error("Lane must not be empty.");
  }
  return canonical;
}

/** Change a workflow's or explicit lane's repository link; both routes answer its owner only. */
async function sendRepository(workflowId: string, init: RequestInit, lane?: string): Promise<void> {
  const base = `${API_BASE_URL}/workflows/${encodeURIComponent(workflowId)}/repository`;
  const url = lane === undefined ? base : `${base}?lane=${encodeURIComponent(targetLaneParam(lane))}`;
  const response = await fetch(url, init);
  if (!response.ok) {
    const payload: unknown = await response.json().catch(() => null);
    throw new DatasetRequestError(requestErrorDetail(payload, response.status, "Repository"), response.status);
  }
}

/** Link the workflow or explicit *lane* to a connected repository and a folder in it, "" for all of it. */
export function linkWorkflowRepository(
  workflowId: string,
  sourceId: string,
  folder: string,
  lane?: string,
): Promise<void> {
  return sendRepository(
    workflowId,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source_id: sourceId, folder }),
    },
    lane,
  );
}

/** Unlink the workflow or explicit *lane*; the repository stays connected. */
export function unlinkWorkflowRepository(workflowId: string, lane?: string): Promise<void> {
  return sendRepository(workflowId, { method: "DELETE" }, lane);
}

/** Read one workflow run and its sessions, oldest start first. */
export async function fetchWorkflowRun(
  workflowId: string,
  runId: string,
  signal?: AbortSignal,
): Promise<WorkflowRunDetail> {
  const response = await fetch(
    `${API_BASE_URL}/workflows/${encodeURIComponent(workflowId)}/runs/${encodeURIComponent(runId)}`,
    { method: "GET", signal },
  );
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new DatasetRequestError(errorDetail(payload, response.status), response.status);
  }
  return workflowRunDetailSchema.parse(payload);
}

/** Stream live `state` and `step` events for one workflow session without closing on end. */
export async function streamWorkflowSession(
  workflowId: string,
  sessionId: string,
  onEvent: (event: WorkflowSessionStreamEvent) => void | Promise<void>,
  signal?: AbortSignal,
  lastEventId?: number,
  options: WorkflowStreamOptions = {},
): Promise<void> {
  if (
    lastEventId !== undefined &&
    (!Number.isSafeInteger(lastEventId) || lastEventId < 0)
  ) {
    throw protocolError();
  }
  const headers: Record<string, string> = { Accept: "text/event-stream" };
  if (lastEventId !== undefined) headers["Last-Event-ID"] = String(lastEventId);

  let response: Response;
  try {
    response = await fetch(
      `${API_BASE_URL}/workflows/${encodeURIComponent(workflowId)}/sessions/${encodeURIComponent(sessionId)}/stream`,
      { method: "GET", headers, signal },
    );
  } catch (error) {
    if (signal?.aborted) throw error;
    throw new WorkflowStreamError("Workflow session stream request failed", null, true);
  }
  if (!response.ok) {
    throw new WorkflowStreamError(
      `Workflow session stream failed with HTTP ${response.status}`,
      response.status,
      retryableStatus(response.status),
    );
  }
  const contentType = response.headers.get("content-type")?.split(";", 1)[0]?.trim();
  if (contentType !== "text/event-stream" || !response.body) throw protocolError();

  await consumeSseFrames<ParsedWorkflowEvent>({
    body: response.body,
    onEvent: async (event) => {
      if (event.type !== "ignored") await onEvent(event);
    },
    parseFrame: parseWorkflowFrame,
    nextCursor: (event, cursor) => (event.type === "step" ? event.id : cursor),
    initialCursor: lastEventId ?? 0,
    maxFrameBytes: options.maxFrameBytes ?? DEFAULT_MAX_SSE_FRAME_BYTES,
    signal,
    protocolError,
    transportError,
  });
}
