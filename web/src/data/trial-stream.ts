import type { AtifStep, AtifTrajectory } from "@/contracts/atif";
import { z } from "zod";

const API_BASE_URL = (
  process.env.NEXT_PUBLIC_GE_API_URL ?? "http://localhost:8000"
).replace(/\/$/, "");

const DEFAULT_MAX_FRAME_BYTES = 65 * 1024 * 1024;
const LIVE_TRIAL_NAME = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}$/;
const encoder = new TextEncoder();

const finiteNonnegative = z.number().finite().nonnegative();
const nullableString = z.string().nullable().optional();
const unknownRecord = z.record(z.string(), z.unknown());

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

const stepSchema: z.ZodType<AtifStep> = z
  .object({
    step_id: z.number().int().nonnegative(),
    source: z.enum(["system", "user", "agent"]),
    timestamp: nullableString,
    message: nullableString,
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
  })
  .passthrough();

const completeSchema = z.object({
  state: z.literal("complete"),
  trial_id: z.string().uuid().nullable(),
  trajectory: trajectorySchema,
});

const failedSchema = z
  .object({
    state: z.literal("failed"),
    detail: nullableString,
    trial_id: z.string().uuid().nullable().optional(),
    trajectory: trajectorySchema.optional(),
  })
  .passthrough();

const cancelledSchema = z
  .object({
    state: z.literal("cancelled"),
    detail: nullableString,
    trial_id: z.string().uuid().nullable().optional(),
    trajectory: trajectorySchema.optional(),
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
  devUserId: string,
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
  const headers: Record<string, string> = {
    Accept: "text/event-stream",
    "X-Dev-User": devUserId,
  };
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
    const retryable = response.status === 408 || response.status === 429 || response.status >= 500;
    throw new TrialStreamError(
      `Trial stream request failed with HTTP ${response.status}`,
      response.status,
      retryable,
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
  if (!Number.isSafeInteger(maxFrameBytes) || maxFrameBytes < 1) throw protocolError();
  const reader = body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let pending = "";
  let pendingBytes = 0;
  let frame: string[] = [];
  let frameBytes = 0;
  let cursor = initialCursor;

  const acceptLine = async (rawLine: string, lineBytes: number): Promise<boolean> => {
    const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
    if (line === "") {
      if (frame.length > 0) {
        const event = parseFrame(frame, cursor);
        if (event.type === "step") cursor = event.id;
        await onEvent(event);
        if (isTerminalEvent(event)) return true;
      }
      frame = [];
      frameBytes = 0;
      return false;
    }
    frameBytes += lineBytes;
    if (frameBytes > maxFrameBytes) throw protocolError();
    if (line.startsWith(":")) return false;
    frame.push(line);
    return false;
  };

  try {
    while (true) {
      let read: ReadableStreamReadResult<Uint8Array>;
      try {
        read = await reader.read();
      } catch (error) {
        if (signal?.aborted) throw error;
        throw transportError();
      }
      const { done, value } = read;
      if (done) break;
      pendingBytes += value.byteLength;
      pending += decoder.decode(value, { stream: true });
      let boundary = pending.indexOf("\n");
      while (boundary >= 0) {
        const rawLine = pending.slice(0, boundary);
        const lineBytes = encoder.encode(rawLine).byteLength + 1;
        pendingBytes -= lineBytes;
        if (await acceptLine(rawLine, lineBytes)) {
          try {
            await reader.cancel();
          } catch {
            // A terminal event is authoritative even if socket cleanup fails.
          }
          return;
        }
        pending = pending.slice(boundary + 1);
        boundary = pending.indexOf("\n");
      }
      if (frameBytes + pendingBytes > maxFrameBytes) throw protocolError();
    }
    pending += decoder.decode();
    throw transportError();
  } catch (error) {
    try {
      await reader.cancel();
    } catch {
      // The transport is already failed; cancellation is best-effort cleanup.
    }
    if (signal?.aborted && !(error instanceof TrialStreamError)) throw error;
    if (error instanceof TrialStreamError) throw error;
    throw protocolError();
  } finally {
    reader.releaseLock();
  }
}

function isTerminalEvent(event: TrialStreamEvent): boolean {
  return !["state", "step", "degraded"].includes(event.type);
}

function parseFrame(lines: readonly string[], cursor: number): TrialStreamEvent {
  let eventName: string | undefined;
  let eventId: string | undefined;
  const data: string[] = [];
  for (const line of lines) {
    const separator = line.indexOf(":");
    const field = separator < 0 ? line : line.slice(0, separator);
    const raw = separator < 0 ? "" : line.slice(separator + 1);
    const value = raw.startsWith(" ") ? raw.slice(1) : raw;
    if (field === "event") eventName = value;
    else if (field === "id") eventId = value;
    else if (field === "data") data.push(value);
  }
  if (!eventName || data.length === 0) throw protocolError();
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

function protocolError(): TrialStreamError {
  return new TrialStreamError("Trial stream response is invalid", null, false);
}

function transportError(): TrialStreamError {
  return new TrialStreamError("Trial stream ended before terminal state", null, true);
}
