import { humanPreferenceWireSchema } from "@/lib/human-preference";
import { retainedMetricsSchema } from "@/lib/retained-metrics";
import type { Credential } from "@/contracts";
import type {
  AtifStep,
  AtifTrajectory,
  RewardDetails,
  VerifierArtifacts,
} from "@/contracts/atif";
import {
  ApiRequestError,
  credentialFromWire,
  credentialWireSchema,
  requestErrorDetail,
  type fetchApiTrial,
} from "@/data/client";
import { responseErrorDetail } from "@/data/request-detail";
import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";
import { unrecordedReasonWireSchema } from "@/lib/leaderboard-unrecorded";
import { identifyCriteria, mergeRewardDetails, rewardDetailsFromCriteria } from "@/lib/verifier";
import { knownFailureSentence } from "@/data/failure-reasons";
import {
  consumeSseFrames,
  DEFAULT_MAX_SSE_FRAME_BYTES,
  parseSseLines,
} from "@/lib/sse-frames";
import { retryableStatus } from "@/lib/stream-backoff";

// No bound by default: a step is never cut or refused; tests pass a small one.
const DEFAULT_MAX_FRAME_BYTES = DEFAULT_MAX_SSE_FRAME_BYTES;
const LIVE_TRIAL_NAME = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}$/;

const finiteNonnegative = z.number().finite().nonnegative();
const nullableString = z.string().nullable().optional();
const unknownRecord = z.record(z.string(), z.unknown());

const trialAnalysisSchema = z.object({
  job_id: z.string().uuid(),
  source_trial_id: z.string().uuid(),
  status: z.enum(["pending", "running", "succeeded", "failed", "cancelled"]),
  agent: z.string(),
  model: z.string(),
  created_at: z.string().optional(),
  result_recorded_at: z.string().nullable().optional(),
  report_available: z.boolean().optional(),
  report: unknownRecord.nullable(),
  error: z.string().nullable(),
});

export type TrialAnalysis = {
  jobId: string;
  sourceTrialId: string;
  status: "pending" | "running" | "succeeded" | "failed" | "cancelled";
  agent: string;
  model: string;
  createdAt?: string;
  resultRecordedAt?: string | null;
  reportAvailable?: boolean;
  report: Record<string, unknown> | null;
  error: string | null;
};

/** Map a retained analysis attempt from the API response. */
function mapTrialAnalysis(
  value: z.infer<typeof trialAnalysisSchema>,
): TrialAnalysis {
  return {
    jobId: value.job_id,
    sourceTrialId: value.source_trial_id,
    status: value.status,
    agent: value.agent,
    model: value.model,
    createdAt: value.created_at,
    resultRecordedAt: value.result_recorded_at,
    reportAvailable: value.report_available,
    report: value.report,
    error: value.error,
  };
}

/** Read the latest analysis attempt, or null when none exists. */
export async function fetchTrialAnalysis(
  trialId: string,
): Promise<TrialAnalysis | null> {
  const response = await fetch(
    `${API_BASE_URL}/trials/${encodeURIComponent(trialId)}/analysis?empty_if_absent=true`,
    { cache: "no-store" },
  );
  if (response.status === 204 || response.status === 404) return null;
  if (!response.ok)
    throw new ApiRequestError(`Analysis read failed (${response.status}).`, response.status);
  return mapTrialAnalysis(trialAnalysisSchema.parse(await response.json()));
}

/** The five distinct repair paths the server can name (ticket 170) instead of
 *  one boolean: each needs a different fix shown to the user. */
export type TrialAnalysisBlockedCode =
  | "no_credential"
  | "credential_expired"
  | "credential_ambiguous"
  | "unsupported_route"
  | "artifact_unavailable"
  | "model_unknown";

const analysisReadinessSchema = z.object({
  artifact_available: z.boolean(),
  agent: z.string(),
  model: z.string(),
  credential_required: z.boolean(),
  runnable: z.boolean(),
  blocked_code: z
    .enum([
      "no_credential",
      "credential_expired",
      "credential_ambiguous",
      "unsupported_route",
      "artifact_unavailable",
      "model_unknown",
    ])
    .nullable(),
  blocked_reason: z.string().nullable(),
  credential_options: z.array(credentialWireSchema),
  preselected_credential_id: z.string().uuid().nullable(),
  platform_gateway_available: z.boolean(),
  platform_gateway_reason: z.string().nullable(),
});

export interface TrialAnalysisReadiness {
  readonly artifactAvailable: boolean;
  readonly agent: string;
  readonly model: string;
  readonly credentialRequired: boolean;
  readonly runnable: boolean;
  readonly blockedCode: TrialAnalysisBlockedCode | null;
  readonly blockedReason: string | null;
  readonly credentialOptions: readonly Credential[];
  readonly preselectedCredentialId: string | null;
  readonly platformGatewayAvailable: boolean;
  readonly platformGatewayReason: string | null;
}

/** The full, un-truncated reason from a `detail` that is either a plain
 *  string (most routes) or `{code, message}` (analysis refusals, ticket 170). */
function refusalMessage(payload: unknown, fallback: string): string {
  if (payload && typeof payload === "object" && "detail" in payload) {
    const detail = (payload as { detail?: unknown }).detail;
    if (typeof detail === "string") return detail;
    if (detail && typeof detail === "object" && "message" in detail) {
      const message = (detail as { message?: unknown }).message;
      if (typeof message === "string") return message;
    }
  }
  return fallback;
}

/** Read the repair code from a structured analysis refusal. */
function refusalCode(payload: unknown): TrialAnalysisBlockedCode | null {
  if (payload && typeof payload === "object" && "detail" in payload) {
    const detail = (payload as { detail?: unknown }).detail;
    if (detail && typeof detail === "object" && "code" in detail) {
      const code = (detail as { code?: unknown }).code;
      if (typeof code === "string") return code as TrialAnalysisBlockedCode;
    }
  }
  return null;
}

/** Preserve the server refusal and its credential or route repair code. */
export class TrialAnalysisRefusedError extends Error {
  /** Keep the structured repair code alongside the visible error. */
  constructor(
    message: string,
    readonly code: TrialAnalysisBlockedCode | null,
    readonly status?: number,
  ) {
    super(message);
    this.name = "TrialAnalysisRefusedError";
  }
}

/** Server-owned readiness (ticket 170): guidance for the setup control, never
 *  authorization -- launching re-checks everything fresh. */
export async function fetchTrialAnalysisReadiness(
  trialId: string,
): Promise<TrialAnalysisReadiness> {
  const response = await fetch(
    `${API_BASE_URL}/trials/${encodeURIComponent(trialId)}/analysis-readiness`,
    { cache: "no-store" },
  );
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiRequestError(
      refusalMessage(
        payload,
        `Analysis readiness failed (${response.status}).`,
      ),
      response.status,
    );
  }
  const wire = analysisReadinessSchema.parse(payload);
  return {
    artifactAvailable: wire.artifact_available,
    agent: wire.agent,
    model: wire.model,
    credentialRequired: wire.credential_required,
    runnable: wire.runnable,
    blockedCode: wire.blocked_code,
    blockedReason: wire.blocked_reason,
    credentialOptions: wire.credential_options.map(credentialFromWire),
    preselectedCredentialId: wire.preselected_credential_id,
    platformGatewayAvailable: wire.platform_gateway_available,
    platformGatewayReason: wire.platform_gateway_reason,
  };
}

/** Launch analysis; omitted targets reuse the caller's prior or source settings. */
export async function startTrialAnalysis(
  trialId: string,
  target: { agent?: string; model?: string; credentialId?: string } = {},
): Promise<TrialAnalysis> {
  const response = await fetch(
    `${API_BASE_URL}/trials/${encodeURIComponent(trialId)}/analyze`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        agent: target.agent,
        model: target.model,
        ...(target.credentialId ? { credential_id: target.credentialId } : {}),
      }),
    },
  );
  if (!response.ok) {
    const payload: unknown = await response.json().catch(() => null);
    throw new TrialAnalysisRefusedError(
      refusalMessage(payload, `Analysis launch failed (${response.status}).`),
      refusalCode(payload),
      response.status,
    );
  }
  return mapTrialAnalysis(trialAnalysisSchema.parse(await response.json()));
}

/** Load a page of attempts, including failures and cancellations. */
export async function fetchTrialAnalysisHistory(
  trialId: string,
  offset = 0,
): Promise<{ items: TrialAnalysis[]; total: number }> {
  const response = await fetch(
    `${API_BASE_URL}/trials/${encodeURIComponent(trialId)}/analyses?offset=${offset}`,
    { cache: "no-store" },
  );
  if (!response.ok)
    throw new ApiRequestError(`Analysis history failed (${response.status}).`, response.status);
  const page = z
    .object({ items: z.array(trialAnalysisSchema), total: z.number() })
    .parse(await response.json());
  return { items: page.items.map(mapTrialAnalysis), total: page.total };
}

/** Address an immutable report through its source trial's visibility check. */
export function trialAnalysisReportUrl(
  trialId: string,
  analysisId: string,
): string {
  return `${API_BASE_URL}/trials/${encodeURIComponent(trialId)}/analyses/${encodeURIComponent(analysisId)}/report`;
}

/** Read a selected attempt, independently of the latest analysis. */
export async function fetchTrialAnalysisAttempt(
  trialId: string,
  analysisId: string,
): Promise<TrialAnalysis> {
  const response = await fetch(
    `${API_BASE_URL}/trials/${encodeURIComponent(trialId)}/analyses/${encodeURIComponent(analysisId)}`,
    { cache: "no-store" },
  );
  if (!response.ok)
    throw new ApiRequestError(`Analysis read failed (${response.status}).`, response.status);
  return mapTrialAnalysis(trialAnalysisSchema.parse(await response.json()));
}

/** Read the saved Markdown bytes for both rendering and downloading. */
export async function fetchTrialAnalysisReport(
  trialId: string,
  analysisId: string,
): Promise<string> {
  const response = await fetch(trialAnalysisReportUrl(trialId, analysisId), {
    cache: "no-store",
  });
  if (!response.ok) {
    throw new ApiRequestError(
      await responseErrorDetail(response, `Analysis report failed (${response.status}).`),
      response.status,
    );
  }
  return response.text();
}

const toolCallSchema = z
  .object({
    tool_call_id: z.string(),
    function_name: z.string(),
    arguments: unknownRecord.optional(),
    extra: unknownRecord.nullable().optional(),
  })
  .passthrough();

const observationSchema = z.union([
  z
    .object({
      results: z
        .array(
          z.object({ source_call_id: z.string(), content: z.string() }).passthrough(),
        )
        .optional(),
    })
    .passthrough(),
  z.string(),
  z.null(),
]);

export const stepSchema: z.ZodType<AtifStep> = z
  .object({
    step_id: z.number().int().nonnegative(),
    source: z.enum(["system", "user", "agent"]),
    timestamp: nullableString,
    message: nullableString,
    reasoning_content: nullableString,
    model_name: nullableString,
    llm_call_count: z.number().int().nonnegative().nullable().optional(),
    tool_calls: z.array(toolCallSchema).nullable().optional(),
    observation: observationSchema.optional(),
    metrics: z
      .object({
        prompt_tokens: finiteNonnegative.nullable().optional(),
        completion_tokens: finiteNonnegative.nullable().optional(),
        cached_tokens: finiteNonnegative.nullable().optional(),
        cost_usd: finiteNonnegative.nullable().optional(),
        extra: unknownRecord.nullable().optional(),
      })
      .passthrough()
      .nullable()
      .optional(),
    extra: unknownRecord.nullable().optional(),
  })
  .passthrough();

const trajectorySchema: z.ZodType<AtifTrajectory> = z
  .object({
    schema_version: z.string().min(1),
    extra: unknownRecord.nullable().optional(),
    session_id: nullableString,
    agent: z
      .object({
        name: z.string().min(1),
        version: nullableString,
        model_name: nullableString,
        extra: unknownRecord.nullable().optional(),
      })
      .passthrough(),
    steps: z.array(stepSchema),
    final_metrics: z
      .object({
        total_prompt_tokens: finiteNonnegative.nullable().optional(),
        total_completion_tokens: finiteNonnegative.nullable().optional(),
        total_cached_tokens: finiteNonnegative.nullable().optional(),
        total_cost_usd: finiteNonnegative.nullable().optional(),
        total_steps: finiteNonnegative.nullable().optional(),
        extra: unknownRecord.nullable().optional(),
      })
      .passthrough()
      .nullable()
      .optional(),
  })
  .passthrough()
  .superRefine((trajectory, context) => {
    let previous = -1;
    for (const step of trajectory.steps) {
      if (step.step_id <= previous) {
        context.addIssue({
          code: "custom",
          message: "ATIF step ids must increase",
          path: ["steps"],
        });
        return;
      }
      previous = step.step_id;
    }
  });

/** Validate one complete prepared step without reserializing previously loaded evidence. */
export function parseRecordedStepText(text: string): AtifStep {
  return stepSchema.parse(JSON.parse(text));
}

/** Parse a complete ATIF artifact without making callers duplicate its schema. */
export function parseRecordedTrajectoryText(text: string): AtifTrajectory | null {
  try {
    const parsed = trajectorySchema.safeParse(JSON.parse(text));
    return parsed.success ? parsed.data : null;
  } catch {
    return null;
  }
}

const streamStateSchema = z.enum([
  "supported",
  "running",
  "complete",
  "failed",
  "cancelled",
  "unsupported",
  "degraded",
]);

const liveStateSchema = z
  .object({
    stream_ref: z.string().min(1),
    trial_name: z.string().min(1),
    agent_name: z.string().min(1),
    model_name: nullableString,
    state: streamStateSchema,
    last_step_id: z.number().int().nonnegative(),
    estimated_cost_usd: finiteNonnegative.nullable().optional(),
    total_tokens: z.number().int().nonnegative().nullable().optional(),
    trial_id: z.string().uuid().nullable().optional(),
    detail: nullableString,
    live_tier: z.enum(["incremental", "snapshot", "raw"]).nullable().optional(),
  })
  .passthrough();

const completeSchema = z.object({
  state: z.literal("complete"),
  trial_id: z.string().uuid().nullable(),
  // null: a raw-floor agent finished with no ATIF projector (419) — absent,
  // not a refused/unsafe read, which still fails the stream.
  trajectory: trajectorySchema.nullable(),
});

// The API streams `{code: "failed"}` alone for a failed attempt with no
// structured failure recorded (Codex, PR 420 r5): the rest defaults.
const attemptFailureSchema = z.object({
  phase: z.enum(["agent", "verifier"]).nullable().default(null),
  code: z.string(),
  message: z.string().nullable().default(null),
  retryable: z.boolean().default(false),
});

const failedSchema = z
  .object({
    state: z.literal("failed"),
    detail: nullableString,
    // 166: why the attempt failed, for the transcript's failure strip.
    attempt_failure: attemptFailureSchema.nullable().optional(),
    trial_id: z.string().uuid().nullable().optional(),
    // null: absent trajectory on a failed attempt (419; Codex P1, PR 415).
    trajectory: trajectorySchema.nullable().optional(),
  })
  .passthrough();

const cancelledSchema = z
  .object({
    state: z.literal("cancelled"),
    detail: nullableString,
    trial_id: z.string().uuid().nullable().optional(),
    trajectory: trajectorySchema.nullable().optional(),
  })
  .passthrough();

export type LiveTrialState = z.infer<typeof liveStateSchema>;
export type TerminalTrialState =
  | z.infer<typeof completeSchema>
  | z.infer<typeof failedSchema>
  | z.infer<typeof cancelledSchema>;

export type TrialStreamEvent =
  | { readonly type: "state"; readonly data: LiveTrialState }
  | { readonly type: "step"; readonly id: number; readonly data: AtifStep }
  // 448: a retried VM starts over at step 1; the viewer clears its steps and cursor.
  | { readonly type: "reset" }
  | { readonly type: "complete"; readonly data: z.infer<typeof completeSchema> }
  | { readonly type: "failed"; readonly data: z.infer<typeof failedSchema> }
  | { readonly type: "cancelled"; readonly data: z.infer<typeof cancelledSchema> }
  | { readonly type: "unsupported"; readonly data: LiveTrialState }
  | { readonly type: "degraded"; readonly data: LiveTrialState };

export class TrialStreamError extends Error {
  constructor(
    message: string,
    readonly status: number | null,
    readonly retryable: boolean,
  ) {
    super(message);
    this.name = "TrialStreamError";
  }
}

interface StreamOptions {
  /** Test seam; production accepts the API's bounded 64 MiB terminal artifact. */
  readonly maxFrameBytes?: number;
}

export function isLiveTrialReference(value: string): boolean {
  const separator = value.indexOf(":");
  return (
    separator > 0 &&
    z.string().uuid().safeParse(value.slice(0, separator)).success &&
    LIVE_TRIAL_NAME.test(value.slice(separator + 1))
  );
}

/** Consume one authorized SSE response with backpressure and bounded framing. */
export async function streamTrial(
  reference: string,
  onEvent: (event: TrialStreamEvent) => void | Promise<void>,
  signal?: AbortSignal,
  lastEventId?: number,
  options: StreamOptions = {},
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
      `${API_BASE_URL}/trials/${encodeURIComponent(reference)}/stream`,
      { method: "GET", headers, signal },
    );
  } catch (error) {
    if (signal?.aborted) throw error;
    throw new TrialStreamError("Trial stream request failed", null, true);
  }
  if (!response.ok) {
    throw new TrialStreamError(
      `Trial stream request failed with HTTP ${response.status}`,
      response.status,
      retryableStatus(response.status),
    );
  }
  const contentType = response.headers.get("content-type")?.split(";", 1)[0]?.trim();
  if (contentType !== "text/event-stream" || !response.body) throw protocolError();

  await consumeFrames(
    response.body,
    onEvent,
    lastEventId ?? 0,
    options.maxFrameBytes ?? DEFAULT_MAX_FRAME_BYTES,
    signal,
  );
}

async function consumeFrames(
  body: ReadableStream<Uint8Array>,
  onEvent: (event: TrialStreamEvent) => void | Promise<void>,
  initialCursor: number,
  maxFrameBytes: number,
  signal?: AbortSignal,
): Promise<void> {
  await consumeSseFrames({
    body,
    onEvent,
    parseFrame,
    isTerminal: isTerminalEvent,
    nextCursor: (event, cursor) =>
      event.type === "step" ? event.id : event.type === "reset" ? 0 : cursor,
    initialCursor,
    maxFrameBytes,
    signal,
    protocolError,
    transportError,
  });
}

function isTerminalEvent(event: TrialStreamEvent): boolean {
  return !["state", "step", "degraded", "reset"].includes(event.type);
}

function parseFrame(lines: readonly string[], cursor: number): TrialStreamEvent {
  const rawFrame = parseSseLines(lines);
  if (!rawFrame) throw protocolError();
  const { eventName, eventId, data } = rawFrame;
  let payload: unknown;
  try {
    payload = JSON.parse(data.join("\n"));
  } catch {
    throw protocolError();
  }
  try {
    switch (eventName) {
      case "state":
        return { type: "state", data: liveStateSchema.parse(payload) };
      case "step": {
        const id = Number(eventId);
        const step = stepSchema.parse(payload);
        if (!eventId || !Number.isSafeInteger(id) || id <= cursor || id !== step.step_id) {
          throw protocolError();
        }
        return { type: "step", id, data: step };
      }
      case "reset":
        return { type: "reset" };
      case "complete":
        return { type: "complete", data: completeSchema.parse(payload) };
      case "failed":
        return { type: "failed", data: failedSchema.parse(payload) };
      case "cancelled":
        return { type: "cancelled", data: cancelledSchema.parse(payload) };
      case "unsupported":
        return { type: "unsupported", data: liveStateSchema.parse(payload) };
      case "degraded":
        return { type: "degraded", data: liveStateSchema.parse(payload) };
      default:
        throw protocolError();
    }
  } catch (error) {
    if (error instanceof TrialStreamError) throw error;
    throw protocolError();
  }
}

/* ── traces (GET /trials/{id}/artifacts) ──────────────────────────────── */

const artifactMemberSchema = z.object({
  name: z.string().min(1),
  media_type: z.string().min(1),
  size_bytes: z.number().int().nonnegative(),
  downloadable: z.boolean().default(true),
});

const artifactSchema = z.object({
  name: z.string().min(1),
  kind: z.enum([
    "agent-transcript",
    "agent-trajectory",
    "analysis-report",
    "harbor-log",
    "reward-details",
    "output-archive",
    "output-file",
    "task-log",
  ]),
  media_type: z.string().min(1),
  size_bytes: z.number().int().nonnegative(),
  // Null for a stored tree's file: a layer manifest records no modification time.
  modified_at: z.string().nullable().default(null),
  // Only an output file's retained head is ever cut; a trace is served whole.
  truncated: z.boolean().default(false),
  members: z.array(artifactMemberSchema).optional(),
  downloadable: z.boolean().default(true),
  previewable: z.boolean().default(true),
});

const artifactContentSchema = artifactSchema.extend({ text: z.string() });

export interface TrialTrace {
  readonly name: string;
  readonly kind: z.infer<typeof artifactSchema>["kind"];
  readonly mediaType: string;
  readonly sizeBytes: number;
  readonly modifiedAt: string | null;
  readonly truncated: boolean;
  readonly members?: readonly TrialOutputMember[];
  /** False for an output the server lists but does not serve from this list. */
  readonly downloadable?: boolean;
  /** The server's `previewable`, kept only when false. */
  readonly previewable?: boolean;
}

export interface TrialOutputMember {
  readonly name: string;
  readonly mediaType: string;
  readonly sizeBytes: number;
  /** False for a member the server lists but never serves. */
  readonly downloadable?: boolean;
  /** A loose output row's `previewable`; an archive member has none. */
  readonly previewable?: boolean;
}

export interface TrialOutputContent extends TrialOutputMember {
  readonly truncated: boolean;
  readonly text: string;
}

const outputContentSchema = artifactMemberSchema.extend({
  truncated: z.boolean(),
  text: z.string(),
});

export interface TrialTraceContent extends TrialTrace {
  /** Scrubbed by the server. The tail of the file when `truncated`. */
  readonly text: string;
}

/** Read trace JSON with optional cancellation shared by its caller; `emptyIs204` reads a 204 as null. */
async function traceResponse(path: string, signal?: AbortSignal, emptyIs204 = false): Promise<Response | null> {
  signal?.throwIfAborted();
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: "GET", signal,
  });
  if (response.status === 404 || (emptyIs204 && response.status === 204)) return null;
  if (!response.ok) {
    throw new ApiRequestError(`Trial traces request failed with HTTP ${response.status}`, response.status);
  }
  return response;
}

/** Decode one authorized JSON response. */
async function traceJson(path: string, signal?: AbortSignal, emptyIs204 = false): Promise<unknown> {
  const response = await traceResponse(path, signal, emptyIs204);
  return response === null ? null : (await response.json()) as unknown;
}

function toTrace(wire: z.infer<typeof artifactSchema>): TrialTrace {
  return {
    name: wire.name,
    kind: wire.kind,
    mediaType: wire.media_type,
    sizeBytes: wire.size_bytes,
    modifiedAt: wire.modified_at,
    truncated: wire.truncated,
    ...(wire.downloadable ? {} : { downloadable: false }),
    ...(wire.previewable ? {} : { previewable: false }),
    ...(wire.members
      ? {
          members: wire.members.map((member) => ({
            name: member.name,
            mediaType: member.media_type,
            sizeBytes: member.size_bytes,
            ...(member.downloadable ? {} : { downloadable: false }),
          })),
        }
      : {}),
  };
}

/** The cache key of a trial's trace list. The list without outputs sits under it, so one re-read covers both. */
export function tracesQueryKey(trialId: string | undefined, devUserId: string, outputs = true) {
  const key = ["trial", trialId, "traces", devUserId] as const;
  return outputs ? key : ([...key, "without-outputs"] as const);
}

/** Every trace and output file of a trial; `outputs: false` leaves the outputs, and their archive read, out,
 *  and adds the log the task names. Empty when nothing was left. */
export async function fetchTrialTraces(
  trialId: string,
  { outputs = true }: { readonly outputs?: boolean } = {},
): Promise<readonly TrialTrace[]> {
  const path = `/trials/${encodeURIComponent(trialId)}/artifacts`;
  const traces: TrialTrace[] = [];
  let cursor = "";
  for (;;) {
    const query = new URLSearchParams(outputs ? {} : { outputs: "false", task_log: "true" });
    if (cursor) query.set("cursor", cursor);
    const search = query.toString();
    const response = await traceResponse(search ? `${path}?${search}` : path);
    if (!response) return [];
    const rows = z.array(artifactSchema).parse(await response.json());
    for (const row of rows) traces.push(toTrace(row));
    const next = response.headers.get("x-next-cursor");
    if (!next) return traces;
    if (next <= cursor) throw new Error("Artifact cursor did not advance");
    cursor = next;
  }
}

/** The log a trial's task names, when the run stored one with text in it. */
export function taskLogOf(traces: readonly TrialTrace[] | undefined): TrialTrace | undefined {
  return traces?.find((trace) => trace.kind === "task-log" && trace.sizeBytes > 0);
}

/** A trace, or with `taskLog` the log the task names, which the API serves only when it is asked for. */
interface TraceRead {
  readonly taskLog?: boolean;
}

/** One JSON read of a trace: whole, or its last 4 MiB with `truncated` set; null when the API has none (204) or is older (404). */
async function fetchTracePreview(trialId: string, name: string, signal?: AbortSignal, { taskLog = false }: TraceRead = {}) {
  const payload = await traceJson(
    `/trials/${encodeURIComponent(trialId)}/artifacts/${name
      .split("/")
      .map(encodeURIComponent)
      .join("/")}?empty_if_unavailable=true${taskLog ? "&task_log=true" : ""}`,
    signal,
    true,
  );
  return payload === null ? null : artifactContentSchema.parse(payload);
}

/** Agent messages, which are always shown whole; other kinds keep the server's preview. */
export const AGENT_MESSAGE_KINDS: ReadonlySet<TrialTrace["kind"]> = new Set(["agent-transcript", "agent-trajectory"]);

/** One trace, scrubbed by the server; an agent trace past one JSON read is read
 *  whole through the streaming download. `null` when it is gone. */
export async function fetchTrialTrace(
  trialId: string,
  name: string,
  signal?: AbortSignal,
  read: TraceRead = {},
): Promise<TrialTraceContent | null> {
  const wire = await fetchTracePreview(trialId, name, signal, read);
  if (wire === null) return null;
  if (wire.truncated && AGENT_MESSAGE_KINDS.has(wire.kind)) {
    const whole = await fetchTrialTraceDownload(trialId, name, signal);
    return { ...toTrace(wire), truncated: false, text: await whole.blob.text() };
  }
  return { ...toTrace(wire), text: wire.text };
}

/** The name the download route puts in `Content-Disposition`, recomputed here
 *  because CORS does not expose that header to the browser. */
export function traceDownloadName(trialId: string, name: string): string {
  const safeName = name
    .replaceAll("/", "-")
    .replace(/[^A-Za-z0-9_.-]+/g, "-")
    .replace(/-+/g, "-")
    .replace(/^-+|-+$/g, "");
  return `${trialId}-${safeName || "artifact"}`;
}

/** One trace as a file: the WHOLE scrubbed artifact, not the 4 MiB tail. */
export async function fetchTrialTraceDownload(
  trialId: string,
  name: string,
  signal?: AbortSignal,
  { taskLog = false }: TraceRead = {},
): Promise<{ readonly filename: string; readonly blob: Blob }> {
  const path = `/trials/${encodeURIComponent(trialId)}/artifacts/${name
    .split("/")
    .map(encodeURIComponent)
    .join("/")}/download${taskLog ? "?task_log=true" : ""}`;
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: "GET", signal,
  });
  if (!response.ok) {
    throw new ApiRequestError(
      await responseErrorDetail(response, `Artifact download failed with HTTP ${response.status}`),
      response.status,
    );
  }
  return { filename: traceDownloadName(trialId, name), blob: await response.blob() };
}

function outputPath(
  trialId: string,
  action: "content" | "download",
  archive: string,
  member: string,
): string {
  const query = new URLSearchParams({ archive, member });
  return `/trials/${encodeURIComponent(trialId)}/outputs/${action}?${query}`;
}

/** One retained text output, bounded and scrubbed by the server. */
export async function fetchTrialOutput(
  trialId: string,
  archive: string,
  member: string,
): Promise<TrialOutputContent | null> {
  const payload = await traceJson(
    outputPath(trialId, "content", archive, member),
  );
  if (payload === null) return null;
  const wire = outputContentSchema.parse(payload);
  return {
    name: wire.name,
    mediaType: wire.media_type,
    sizeBytes: wire.size_bytes,
    truncated: wire.truncated,
    text: wire.text,
  };
}

/** One retained output as a whole scrubbed attachment. */
export async function fetchTrialOutputDownload(
  trialId: string,
  archive: string,
  member: string,
): Promise<{ readonly filename: string; readonly blob: Blob }> {
  const response = await fetch(
    `${API_BASE_URL}${outputPath(trialId, "download", archive, member)}`,
    { method: "GET" },
  );
  if (!response.ok) {
    throw new ApiRequestError(
      await responseErrorDetail(response, `Output download failed with HTTP ${response.status}`),
      response.status,
    );
  }
  return {
    filename: traceDownloadName(trialId, member),
    blob: await response.blob(),
  };
}

/** One file of the trial's run folder (451): Harbor's job folder for this trial. */
export interface TrialFile {
  readonly path: string;
  readonly mediaType: string;
  readonly sizeBytes: number;
  /** Null for a manifest row: a layer manifest records no modification time. */
  readonly modifiedAt: string | null;
  /** Text the content route will serve; anything else is download-only. */
  readonly previewable: boolean;
  /** False for a binary too large for the server to scrub; it is never served raw. */
  readonly downloadable: boolean;
}

export interface TrialFileContent extends TrialFile {
  readonly truncated: boolean;
  readonly text: string;
}

const trialFileSchema = z.object({
  path: z.string(),
  media_type: z.string(),
  size_bytes: z.number().int().nonnegative(),
  modified_at: z.string().nullable().default(null),
  previewable: z.boolean(),
  downloadable: z.boolean(),
});

const trialFileContentSchema = trialFileSchema.extend({
  truncated: z.boolean(),
  text: z.string(),
});

function toTrialFile(wire: z.infer<typeof trialFileSchema>): TrialFile {
  return {
    path: wire.path,
    mediaType: wire.media_type,
    sizeBytes: wire.size_bytes,
    modifiedAt: wire.modified_at,
    previewable: wire.previewable,
    downloadable: wire.downloadable,
  };
}

// Review (2026-11-19), shown invalid: callers' `phase="agent"` props are typed
// `RunFolderPhase`, so changing this value fails tsc at each one (TS2322 at
// trial-review.tsx:314 when tried); exporting the constant to them adds nothing.
/** The agent tree, the only tree besides a trial's own that the run-folder routes read. */
const AGENT_PHASE = "agent";

// Review (2026-11-19), shown invalid: a leading issue number is this file's
// doc-comment idiom (`/** 452: …` below), which Code rule 1 says to match.
/** #2281: which tree a run-folder request reads; `agent` reads the agent tree's folder
 *  for the trial the grader regraded, where a failed image build leaves its log. */
export type RunFolderPhase = typeof AGENT_PHASE;

/** The query a run-folder request sends, with the tree choice only when one is made. */
function runFolderQuery(params: Record<string, string>, phase?: RunFolderPhase) {
  return new URLSearchParams(phase ? { ...params, phase } : params);
}

/** The content or download route of one run-folder file, in the tree *phase* names. */
function trialFilePath(
  trialId: string,
  action: "content" | "download",
  path: string,
  phase?: RunFolderPhase,
): string {
  const query = runFolderQuery({ path }, phase);
  return `/trials/${encodeURIComponent(trialId)}/files/${action}?${query}`;
}

export interface TrialFileListing {
  readonly files: readonly TrialFile[];
  /** True when the folder holds more files than the server lists. */
  readonly truncated: boolean;
  /** 452: direct child directories, when one directory was listed. */
  readonly directories: readonly string[];
  /** True when the listing route answered 404 (folder missing or no longer stored). */
  readonly unavailable?: boolean;
}

const trialFileListingSchema = z.object({
  files: z.array(trialFileSchema),
  truncated: z.boolean(),
  directories: z.array(z.string()).default([]),
});

const UNAVAILABLE_LISTING: TrialFileListing = {
  files: [],
  truncated: false,
  directories: [],
  unavailable: true,
};

/** The run-folder listing *params* asks for. */
async function listTrialFiles(
  trialId: string,
  params: Record<string, string>,
  phase?: RunFolderPhase,
): Promise<TrialFileListing> {
  const query = runFolderQuery(params, phase);
  const payload = await traceJson(
    `/trials/${encodeURIComponent(trialId)}/files?${query}`,
  );
  if (payload === null) return UNAVAILABLE_LISTING;
  const wire = trialFileListingSchema.parse(payload);
  return {
    files: wire.files.map(toTrialFile),
    truncated: wire.truncated,
    directories: wire.directories,
  };
}

/** One directory of the run folder: its own files and its child directories. */
export function fetchTrialFiles(
  trialId: string,
  directory: string,
  phase?: RunFolderPhase,
): Promise<TrialFileListing> {
  return listTrialFiles(trialId, { directory }, phase);
}

/** Every file of the run folder, in one listing. */
export function fetchAllTrialFiles(trialId: string, phase?: RunFolderPhase): Promise<TrialFileListing> {
  return listTrialFiles(trialId, {}, phase);
}

/** One text file, bounded to its tail and scrubbed. `null` when it is gone. */
export async function fetchTrialFile(
  trialId: string,
  path: string,
  phase?: RunFolderPhase,
): Promise<TrialFileContent | null> {
  const payload = await traceJson(trialFilePath(trialId, "content", path, phase));
  if (payload === null) return null;
  const wire = trialFileContentSchema.parse(payload);
  return { ...toTrialFile(wire), truncated: wire.truncated, text: wire.text };
}

/** Download one scrubbed attachment; a non-2xx error carries its HTTP status. */
async function attachment(path: string, filename: string) {
  const response = await fetch(`${API_BASE_URL}${path}`, { method: "GET" });
  if (!response.ok) {
    throw new ApiRequestError(
      await responseErrorDetail(response, `Download failed with HTTP ${response.status}`),
      response.status,
    );
  }
  return { filename, blob: await response.blob() };
}

/** One run-folder file, whole and scrubbed. */
export function fetchTrialFileDownload(
  trialId: string,
  path: string,
  phase?: RunFolderPhase,
): Promise<{ readonly filename: string; readonly blob: Blob }> {
  return attachment(
    trialFilePath(trialId, "download", path, phase),
    // Job-level files such as `harbor.log` sit at the same path in both trees.
    traceDownloadName(trialId, phase ? `${phase}-phase/${path}` : path),
  );
}

/** The whole run folder as one scrubbed tar.gz. */
export function fetchRunFolderDownload(
  trialId: string,
  phase?: RunFolderPhase,
): Promise<{ readonly filename: string; readonly blob: Blob }> {
  const query = phase ? `?${runFolderQuery({}, phase)}` : "";
  return attachment(
    `/trials/${encodeURIComponent(trialId)}/files/archive${query}`,
    `${trialId}-${phase ? `${phase}-phase` : "run"}-folder.tar.gz`,
  );
}

/** #2281: an image build log a trial left, in its own folder or the agent tree's. */
export interface TrialBuildLog {
  readonly phase: RunFolderPhase | null;
  readonly path: string;
  readonly sizeBytes: number;
}

const trialBuildLogSchema = z.object({
  phase: z.literal(AGENT_PHASE).nullable(),
  path: z.string(),
  size_bytes: z.number().int().nonnegative(),
});

/** The image build logs of a trial's run folder; empty when it left none or is not yours. */
export async function fetchTrialBuildLogs(trialId: string): Promise<readonly TrialBuildLog[]> {
  const payload = await traceJson(`/trials/${encodeURIComponent(trialId)}/files/build-logs`);
  if (payload === null) return [];
  return z
    .array(trialBuildLogSchema)
    .parse(payload)
    .map((wire) => ({ phase: wire.phase, path: wire.path, sizeBytes: wire.size_bytes }));
}

/** What the sealed trajectory read produced: the whole document. */
export type RecordedTrajectory = {
  readonly kind: "trajectory";
  readonly trajectory: AtifTrajectory;
};

/**
 * The recorded ATIF trajectory of an ingested trial.
 *
 * Two sources, in the order the plan named them. First `harbor_payload` — the
 * whole `TrialResult`, which carries a trajectory under `rollout_details` for
 * agents that populate it. **Measured caveat:** none of the eleven trials in
 * the live database do (`agent_result.rollout_details` is null for every one,
 * antigravity and grok-build alike), so the payload path is written for the
 * agents that will and is not what makes this work today.
 *
 * What makes it work today is the second source: `agent/trajectory.json`, the
 * sealed document Harbor writes into the trial directory, served through the
 * traces API. That is the file the live stream's `complete` event carries, so
 * this is the same evidence read after the stream is gone — which is exactly
 * the principal's requirement, "even if it doesnt grade it should show the
 * trajectory if it completed".
 */
/** Read the projected transcript whole, preserving caller cancellation. */
async function fetchProjectedTranscript(
  trialId: string,
  signal?: AbortSignal,
): Promise<AtifTrajectory | null> {
  const response = await fetch(
    `${API_BASE_URL}/trials/${encodeURIComponent(trialId)}/artifacts/projected-transcript`,
    { method: "GET", signal },
  );
  if (response.status === 404) return null;
  if (!response.ok) {
    throw new Error(`Trial traces request failed with HTTP ${response.status}`);
  }
  let payload: unknown;
  try {
    payload = (await response.json()) as unknown;
  } catch {
    return null;
  }
  const parsed = trajectorySchema.safeParse(payload);
  return parsed.success ? parsed.data : null;
}

/** Read retained trajectory evidence without falling back after cancellation; a step artifact skips the root-only embedded and projected reads. */
export async function fetchRecordedTrajectory(
  trialId: string,
  signal?: AbortSignal,
  artifactPath = "agent/trajectory.json",
  trialDetail?: unknown,
): Promise<RecordedTrajectory | null> {
  const root = artifactPath === "agent/trajectory.json";
  const needsEmbedded = typeof trialDetail === "object" && trialDetail !== null &&
    "hasEmbeddedTrajectory" in trialDetail && trialDetail.hasEmbeddedTrajectory === true;
  const detail = root
    ? trialDetail === undefined || needsEmbedded
      ? await traceJson(`/trials/${encodeURIComponent(trialId)}?grading_actions=false`, signal)
      : trialDetail
    : null;
  const retained = retainedMetricsSchema.safeParse(typeof detail === "object" && detail !== null && "retained_metrics" in detail ? detail.retained_metrics : null);
  /** Attach retained coverage without changing trajectory playback evidence. */
  const withMetrics = (trajectory: AtifTrajectory): AtifTrajectory => retained.success ? { ...trajectory, extra: { ...trajectory.extra, _ge_retained_metrics: retained.data } } : trajectory;
  const embedded = root ? embeddedTrajectory(detail) : null;
  if (embedded) return { kind: "trajectory", trajectory: withMetrics(await refolded(trialId, embedded, signal)) };
  const preview = await fetchTracePreview(trialId, artifactPath, signal);
  if (preview === null) return null;
  if (preview.truncated && root) {
    // A cut trajectory is usually goose's one huge folded step (181): the server's
    // kilobyte fold comes before downloading and parsing the whole document.
    const projected = await fetchProjectedTranscript(trialId, signal).catch(() => { signal?.throwIfAborted(); return null; });
    if (projected) return { kind: "trajectory", trajectory: withMetrics(projected) };
  }
  const text = preview.truncated
    ? await (await fetchTrialTraceDownload(trialId, artifactPath, signal)).blob.text()
    : preview.text;
  const trajectory = parseRecordedTrajectoryText(text);
  return trajectory
    ? { kind: "trajectory", trajectory: withMetrics(root ? await refolded(trialId, trajectory, signal) : trajectory) }
    : null;
}

/** One agent step holding a whole run is the goose ATIF shape at any size; the
 *  server's fold supplies the steps, the sealed document keeps its metadata. */
async function refolded(
  trialId: string,
  trajectory: AtifTrajectory,
  signal?: AbortSignal,
): Promise<AtifTrajectory> {
  const single = trajectory.steps.length === 1 && trajectory.steps[0]?.source === "agent";
  if (!single) return trajectory;
  const projected = await fetchProjectedTranscript(trialId, signal).catch(() => { signal?.throwIfAborted(); return null; });
  if (!projected) return trajectory;
  // Mirrors the API's `_authoritative_or_projected_trajectory`: top-level fields
  // (final_metrics, session_id) stay sealed; empty sealed agent fields defer to the fold.
  const sealedAgent = Object.fromEntries(
    Object.entries(trajectory.agent).filter(
      ([, value]) => value !== null && value !== undefined && value !== "" &&
        !(typeof value === "object" && Object.keys(value as object).length === 0),
    ),
  );
  return {
    ...trajectory,
    schema_version: projected.schema_version,
    session_id: trajectory.session_id ?? projected.session_id ?? null,
    agent: { ...projected.agent, ...sealedAgent } as AtifTrajectory["agent"],
    steps: projected.steps,
    final_metrics: trajectory.final_metrics ?? projected.final_metrics ?? null,
  };
}

const rewardRowSchema = z.object({
  dimension: z.string().min(1),
  value: z.number().nullable(),
  status: z.enum(["scored", "errored"]),
});

// An old server answers the opted-in read with its plain array; a bad label keeps the rows.
const rewardsReadSchema = z.union([
  z.array(rewardRowSchema),
  z.object({
    rewards: z.array(rewardRowSchema),
    declared_grading_type: z.string().nullable().catch(null),
  }),
]);

/** One trial's rewards path, opted in to its task's declared grading method on request. */
function rewardsPath(trialId: string, declared: boolean): string {
  const path = `/trials/${encodeURIComponent(trialId)}/rewards`;
  return declared ? `${path}?include_declared_grading_type=true` : path;
}

/** The declaration alone, for an original whose replacement left no grading; failure is none. */
async function fetchDeclaredGradingType(trialId: string): Promise<string | null> {
  const payload = await traceJson(rewardsPath(trialId, true)).catch(() => null);
  const read = rewardsReadSchema.safeParse(payload).data;
  return read === undefined || Array.isArray(read) ? null : read.declared_grading_type;
}

const storedCriteriaSchema = z
  .object({
    criterion_results: z
      .array(
        z.object({
          dimension: z.string().min(1),
          criterion_id: z.string().min(1),
          criterion_name: z.string().nullable(),
          score: z.number().nullable(),
          weight: z.number().nonnegative().nullable(),
          raw: z.string().nullable(),
          reasoning: z.string().nullable(),
          description: z.string().nullable(),
          error: z.string().nullable(),
          kind: z.string().nullable(),
          judge_agent: z.string().nullable(),
          judge_model: z.string().nullable(),
        }),
      )
      .default([]),
  })
  .passthrough();

const trialExceptionSchema = z
  .object({
    task_id: z.string().uuid().nullable().optional(),
    job_id: z.string().uuid().nullable().optional(),
    agent_name: z.string().nullable().optional(),
    grading_retry_job_id: z.string().uuid().nullable().optional(),
    grading_retry_trial_id: z.string().uuid().nullable().optional(),
    exception_type: z.string().nullable().optional(),
    score_reason: z.enum(["no_answer", "refusal"]).nullable().optional(),
    no_answer_counts: z.boolean().optional(),
    leaderboard_unrecorded: unrecordedReasonWireSchema.nullable().optional(),
    human_preference: humanPreferenceWireSchema.nullable().optional(),
    attempt_failure: z
      .object({
        phase: z.enum(["agent", "verifier"]),
        code: z.string(),
        message: z.string().nullable(),
        retryable: z.boolean(),
      })
      .nullable()
      .optional(),
  })
  .passthrough();

const trialRetryStateSchema = z.object({
  grading_retryable: z.boolean().default(false),
  grading_retry_reason: z.string().nullable().default(null),
  grading_retry_job_id: z.string().uuid().nullable().default(null),
  grading_retry_job_status: z
    .enum(["pending", "running", "succeeded", "failed", "cancelled"])
    .nullable()
    .default(null),
  attempt_failure: attemptFailureSchema.nullable().default(null),
  /** False when the source judge is a self-hosted route a regrade can only
   *  clone, never replace (absent on older servers: assume switchable). */
  grading_judge_switchable: z.boolean().default(true),
  /** The source job's judge selector; null when it ran without a judge.
   *  Absent on older servers: unknown, and no hint is shown. */
  grading_source_judge: z.string().nullable().optional(),
  /** Versions of the trial's task a regrade may target, newest first; each
   *  refusal is why Harbor cannot grade against it. Absent on older servers. */
  grading_task_versions: z
    .array(
      z.object({
        task_id: z.string().uuid(),
        version: z.number().int(),
        refusal: z.string().nullable().default(null),
        default: z.boolean().default(false),
      }),
    )
    .default([]),
  /** The newer task a no-agent-output trial's page may rerun alone; absent on
   *  older servers and null when not offered. */
  latest_version_rerun: z
    .object({
      group_id: z.string().uuid(),
      task_id: z.string().uuid(),
      version: z.number().int(),
    })
    .nullable()
    .default(null),
});

/** Verifier failure codes that name the judge itself (attempt_outcome.py):
 *  another judge can score; any other non-retryable code repeats regardless. */
export const JUDGE_FAILURE_CODES: ReadonlySet<string> = new Set([
  "judge_model_unsupported",
  "judge_credential_unusable",
]);

export interface TrialAttemptFailure {
  readonly phase: "agent" | "verifier" | null;
  readonly code: string;
  readonly message: string | null;
  /** False when the same inputs fail again (a refused judge model or
   *  credential); the judge must change before a regrade can score. */
  readonly retryable: boolean;
}

export interface TrialRetryState {
  readonly retryable: boolean;
  readonly reason: string | null;
  readonly replacementJobId: string | null;
  readonly replacementStatus:
    | "pending"
    | "running"
    | "succeeded"
    | "failed"
    | "cancelled"
    | null;
  readonly attemptFailure: TrialAttemptFailure | null;
  readonly judgeSwitchable: boolean;
  /** undefined: server did not say; null: the source ran with no judge. */
  readonly sourceJudge: string | null | undefined;
  readonly taskVersions: readonly GradingTaskVersion[];
  /** The group and newer task a no-output page reruns, or null when not offered. */
  readonly latestVersionRerun: LatestVersionRerun | null;
}

/** The run group and newer version of this trial's task a no-output page reruns. */
export interface LatestVersionRerun {
  readonly groupId: string;
  readonly taskId: string;
  readonly version: number;
}

/** One version of the trial's task; `refusal` null when it can grade the trial. */
export interface GradingTaskVersion {
  readonly taskId: string;
  readonly version: number;
  readonly refusal: string | null;
  /** The version a regrade without a choice grades against. */
  readonly isDefault: boolean;
}

/** What a regrade may change: the judge credential, the reviewed judge
 *  selectors and the lane. Empty keeps the source job's. */
export interface GradingRetryRequest {
  readonly judgeCredentialId?: string;
  readonly env?: Record<string, string>;
  readonly environment?: string;
}

/** Parse retry controls from supplied trial detail, or fetch the detail when omitted. */
export async function fetchTrialRetryState(
  trialId: string,
  detail?: unknown,
): Promise<TrialRetryState> {
  const wire = trialRetryStateSchema.parse(
    detail ?? await traceJson(`/trials/${encodeURIComponent(trialId)}`),
  );
  return {
    retryable: wire.grading_retryable,
    reason: wire.grading_retry_reason,
    replacementJobId: wire.grading_retry_job_id,
    replacementStatus: wire.grading_retry_job_status,
    attemptFailure: wire.attempt_failure,
    judgeSwitchable: wire.grading_judge_switchable,
    sourceJudge: wire.grading_source_judge,
    taskVersions: wire.grading_task_versions.map((row) => ({
      taskId: row.task_id,
      version: row.version,
      refusal: row.refusal,
      isDefault: row.default,
    })),
    latestVersionRerun: wire.latest_version_rerun
      ? {
          groupId: wire.latest_version_rerun.group_id,
          taskId: wire.latest_version_rerun.task_id,
          version: wire.latest_version_rerun.version,
        }
      : null,
  };
}

/** Regrade a trial's retained output; resolves to the replacement job id and
 * throws the API's refusal text, or its HTTP status when it sent none. */
export async function retryTrialGrading(
  trialId: string,
  request: GradingRetryRequest = {},
): Promise<string> {
  const body = {
    ...(request.judgeCredentialId
      ? { judge_credential_id: request.judgeCredentialId }
      : {}),
    ...(request.env ? { env: request.env } : {}),
    ...(request.environment ? { environment: request.environment } : {}),
  };
  const response = await fetch(
    `${API_BASE_URL}/trials/${encodeURIComponent(trialId)}/retry-grading`,
    Object.keys(body).length
      ? {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify(body),
        }
      : { method: "POST" },
  );
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(requestErrorDetail(payload, response.status, "Grading retry"));
  }
  const parsed = z.object({ job_id: z.string().uuid() }).safeParse(payload);
  if (!parsed.success) {
    throw new Error("Grading retry returned an invalid response");
  }
  return parsed.data.job_id;
}

const DETAILS_UNREAD = "Grading details could not be loaded. Refresh to retry.";

/** Read retained explanations and report failures without discarding scores. */
async function fetchRecordedGrading(trialId: string): Promise<{
  details: RewardDetails | null; error: string | null; invalid: boolean;
}> {
  try {
    const payload = await traceJson(`/trials/${encodeURIComponent(trialId)}/grading-details`);
    if (payload !== null) {
      const report = z.object({
        details: z.record(z.string(), z.unknown()).nullable(),
        errors: z.array(z.string()).default([]),
        evidence_invalid: z.boolean().default(false),
      }).parse(payload);
      return { details: report.details as RewardDetails | null,
        error: report.errors.join(" ") || null, invalid: report.evidence_invalid };
    }
    const legacy = await fetchTrialTrace(trialId, "verifier/reward-details.json");
    const details = legacy && !legacy.truncated ? safeJson(legacy.text) as RewardDetails | null : null;
    return { details, invalid: false,
      error: legacy && !details ? "The grading report could not be read completely." : null };
  } catch {
    // Upstream connection failures are logged by api-transport on the server.
    // Keep a user-visible diagnostic here without logging raw report/parse data.
    return { details: null, invalid: false,
      error: DETAILS_UNREAD };
  }
}

const trialGradingSchema = z.object({
  // Null while the grading is queued or running, or when it failed before a trial.
  trial_id: z.string().uuid().nullable(),
  job_id: z.string().uuid().nullable(),
  purpose: z.enum(["original", "replace", "additional"]),
  counted: z.boolean(),
  job_status: z.string().nullable(),
  submitted_at: z.string().nullable(),
  judge: z.object({ backend: z.string(), model: z.string().nullable(), effort: z.string().nullable() }).nullable(),
  reward: z.number().nullable(),
  criterion_results: z.array(z.object({ status: z.string(), score: z.number().nullable() })),
});

export type TrialGrading = z.infer<typeof trialGradingSchema>;

/** Every grading of the run a trial stands for (`GET /trials/{id}/gradings`), the counted one first. */
export async function fetchTrialGradings(trialId: string, signal?: AbortSignal): Promise<TrialGrading[]> {
  const payload = await traceJson(`/trials/${encodeURIComponent(trialId)}/gradings`, signal);
  return payload === null ? [] : z.array(trialGradingSchema).parse(payload);
}

/** Load recorded grading without hiding scores when an evidence read fails; a
 *  trial whose regrade succeeded shows that regrade's grading, marked as such. */
export async function fetchTrialVerifier(
  trialId: string,
  followRegrade = true,
  detail?: Awaited<ReturnType<typeof fetchApiTrial>>,
): Promise<VerifierArtifacts | null> {
  // A detail in hand naming another trial's regrade leaves the label to that trial.
  // Review finding shown invalid: with no detail in hand the flag stays on though a regrade may
  // discard it; awaiting the detail would serialize the rewards read, and asking only after the
  // lookup would read rewards twice for every trial without a regrade (STA-943 approval, D3).
  const named = detail && trialExceptionSchema.safeParse(detail).data?.grading_retry_trial_id;
  const declared = !(followRegrade && named && named !== trialId);
  const reads = Promise.all([
    traceJson(rewardsPath(trialId, declared)),
    detail ?? traceJson(`/trials/${encodeURIComponent(trialId)}`),
  ]);
  // No rewards answer says whose grading is shown, so neither read started here waits for one.
  // Neither can reject unheard: the regrade's has a `catch`, and the report read catches its own.
  const followed = !declared && named ? fetchTrialVerifier(named, false).catch(() => undefined) : null;
  const report = declared && (detail || !followRegrade) ? fetchRecordedGrading(trialId) : null;
  const [rewardPayload, detailPayload] = await reads;
  const retry = trialExceptionSchema.safeParse(detailPayload).data;
  const regradeTrialId = retry?.grading_retry_trial_id ?? null;
  let regradeUnread = false;
  // A regrade's own detail names itself, so only another trial is followed, once.
  if (followRegrade && regradeTrialId !== null && regradeTrialId !== trialId) {
    // An unreadable regrade leaves the original's grading in place, and the panel says a read failed.
    const regraded = await (followed ?? fetchTrialVerifier(regradeTrialId, false).catch(() => undefined));
    // A regrade job joins no run group, so its role is the regraded trial's launch's.
    if (regraded) {
      return {
        ...regraded,
        machineResultRole: retry?.human_preference?.machine_result_role ?? regraded.machineResultRole,
        reviewEnabled: retry?.human_preference?.review_enabled ?? regraded.reviewEnabled,
      };
    }
    // `null` is a regrade with nothing to read (a 404); `undefined` is a read that failed.
    regradeUnread = regraded === undefined;
  }
  // Review finding (the unread regrade's notice is lost when the original has no rewards) shown invalid: the rewards
  // route answers `[]` for a trial with none, and 404 only for one the viewer may not see (`visible_trial`).
  if (rewardPayload === null) return null;
  const read = rewardsReadSchema.parse(rewardPayload);
  const rows = Array.isArray(read) ? read : read.rewards;
  const scored = rows.filter(
    (row) => row.status === "scored" && row.value !== null,
  );
  const taskId = trialExceptionSchema.safeParse(detailPayload).data?.task_id;
  const attemptFailure = trialExceptionSchema.safeParse(detailPayload).data?.attempt_failure ?? null;
  const [details, gradingType] = await Promise.all([
    report ?? fetchRecordedGrading(trialId),
    // Only a replacement that left no grading asks again, and only for a task's label.
    // Review finding shown invalid: the rows shown stay the first read's, so a row changed by
    // the second read is never shown; D3 approves this one extra read and its failure as no label.
    !Array.isArray(read) ? read.declared_grading_type
      : !declared && taskId ? fetchDeclaredGradingType(trialId) : null,
  ]);
  // `null`, not `{}`: an empty map is a graded trial whose every dimension
  // errored, and the panel prints "—" for one and a zero bar for the other.
  const reward =
    scored.length > 0
      ? Object.fromEntries(scored.map((row) => [row.dimension, row.value as number]))
      : null;
  const stored = rewardDetailsFromCriteria(
    storedCriteriaSchema.safeParse(detailPayload).data?.criterion_results ?? [], reward,
  );
  return {
    trialId,
    gradingType,
    reward,
    rewardDetails: mergeRewardDetails(
      identifyCriteria(details.details, trialExceptionSchema.safeParse(detailPayload).data?.agent_name, stored),
      stored,
    ),
    detailsError: details.error ?? (regradeUnread ? DETAILS_UNREAD : null),
    evidenceInvalid: details.invalid,
    exceptionType:
      trialExceptionSchema.safeParse(detailPayload).data?.exception_type ?? null,
    scoreReason:
      trialExceptionSchema.safeParse(detailPayload).data?.score_reason ?? null,
    noAnswerCounts:
      trialExceptionSchema.safeParse(detailPayload).data?.no_answer_counts ?? false,
    attemptFailure,
    failureReason: attemptFailure?.message || knownFailureSentence(attemptFailure?.code),
    machineResultRole:
      retry?.human_preference?.machine_result_role ?? null,
    reviewEnabled: retry?.human_preference?.review_enabled ?? false,
    // Named from the regrade trial itself: a later pending regrade is not its job.
    ...(followRegrade ? {} : { regrade: { jobId: retry?.job_id ?? null } }),
  };
}

function safeJson(text: string): unknown {
  try {
    const value: unknown = JSON.parse(text);
    return typeof value === "object" && value !== null && !Array.isArray(value)
      ? value
      : null;
  } catch {
    return null;
  }
}

function embeddedTrajectory(detail: unknown): AtifTrajectory | null {
  if (typeof detail !== "object" || detail === null) return null;
  const payload = (detail as { harbor_payload?: unknown }).harbor_payload;
  if (typeof payload !== "object" || payload === null) return null;
  const record = payload as Record<string, unknown>;
  const agentResult = record.agent_result;
  const candidates = [
    record.trajectory,
    record.rollout_details,
    typeof agentResult === "object" && agentResult !== null
      ? (agentResult as Record<string, unknown>).rollout_details
      : undefined,
  ];
  for (const candidate of candidates) {
    const parsed = trajectorySchema.safeParse(candidate);
    if (parsed.success) return parsed.data;
  }
  return null;
}

function protocolError(): TrialStreamError {
  return new TrialStreamError("Trial stream response is invalid", null, false);
}

function transportError(): TrialStreamError {
  return new TrialStreamError("Trial stream ended before terminal state", null, true);
}
