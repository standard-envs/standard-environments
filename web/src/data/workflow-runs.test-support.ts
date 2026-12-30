import type { AtifStep } from "@/contracts/atif";
import type { WorkflowAgent, WorkflowRunDetail, WorkflowSession } from "@/data/workflow-runs-client";

export const WORKFLOW_ID = "11111111-1111-4111-8111-111111111111";
export const RUN_ID = "22222222-2222-4222-8222-222222222222";
export const LEAD_SESSION_ID = "33333333-3333-4333-8333-333333333333";
export const SUB_SESSION_ID = "44444444-4444-4444-8444-444444444444";
export const OTHER_SESSION_ID = "55555555-5555-4555-8555-555555555555";

const encoder = new TextEncoder();

/** Build a contract-shaped `Agent` rollup fixture with optional overrides. */
export function makeAgent(overrides: Partial<WorkflowAgent> = {}): WorkflowAgent {
  return {
    label: "builder",
    seat: "builder",
    session_ids: [LEAD_SESSION_ID],
    total_sessions: 1,
    priced_sessions: 1,
    step_count: 2,
    total_tokens: 1200,
    estimated_cost_usd: 0.04,
    started_at: "2026-12-22T00:00:00Z",
    last_activity_at: "2026-12-22T00:02:00Z",
    ...overrides,
  };
}

/** Build a contract-shaped `Session` fixture with optional overrides. */
export function makeSession(overrides: Partial<WorkflowSession> = {}): WorkflowSession {
  return {
    session_id: LEAD_SESSION_ID,
    run_id: RUN_ID,
    cli: "claude-code",
    cli_session_id: "cli-lead-1",
    seat: "builder",
    parent_session_id: null,
    parent_cli_session_id: null,
    model_name: "claude-opus-5-6",
    step_count: 2,
    total_tokens: 1200,
    estimated_cost_usd: 0.04,
    trace_group_id: null,
    started_at: "2026-12-22T00:00:00Z",
    last_event_at: "2026-12-22T00:02:00Z",
    ended_at: null,
    ...overrides,
  };
}

/** The run's cost: null when no session has one or a session with steps has none. */
function runCost(sessions: readonly WorkflowSession[]): number | null {
  const costs = sessions.flatMap((session) =>
    session.estimated_cost_usd === null ? [] : [session.estimated_cost_usd],
  );
  const unpriced = sessions.some(
    (session) => session.step_count > 0 && session.estimated_cost_usd === null,
  );
  if (unpriced || costs.length === 0) return null;
  return costs.reduce((sum, cost) => sum + cost, 0);
}

/** Build a contract-shaped `Run` + `sessions` fixture with optional overrides. */
export function makeRun(
  overrides: Partial<WorkflowRunDetail> = {},
): WorkflowRunDetail {
  const sessions = overrides.sessions ?? [makeSession()];
  return {
    run_id: RUN_ID,
    workflow_id: WORKFLOW_ID,
    lane: "default",
    folder: "2026-12-22-000000-22222222",
    name: "nightly-2026-12-22",
    source_url: "https://example.com/runs/nightly",
    started_at: "2026-12-22T00:00:00Z",
    last_event_at: "2026-12-22T00:02:00Z",
    ended_at: null,
    session_count: sessions.length,
    step_count: sessions.reduce((sum, session) => sum + session.step_count, 0),
    total_tokens: sessions.reduce((sum, session) => sum + (session.total_tokens ?? 0), 0),
    estimated_cost_usd: runCost(sessions),
    ...overrides,
    sessions,
  };
}

/** Build one ATIF step matching the projector output shape. */
export function makeStep(
  stepId: number,
  message: string,
  source: AtifStep["source"] = "agent",
): AtifStep {
  return {
    step_id: stepId,
    source,
    message,
    timestamp: new Date(Date.UTC(2026, 11, 22, 0, 0, stepId)).toISOString(),
  };
}

/** Format one SSE event block with optional event id. */
export function sseFrame(event: string, data: unknown, id?: number): string {
  const idLine = id === undefined ? "" : `id: ${id}\n`;
  return `event: ${event}\n${idLine}data: ${JSON.stringify(data)}\n\n`;
}

/** Controller handle for pushing SSE frames incrementally inside tests. */
export interface ControlledSseResponse {
  readonly response: Response;
  push: (chunk: string) => void;
  close: () => void;
  error: (cause: Error) => void;
}

/** Create a streaming `text/event-stream` Response whose chunks tests push on demand. */
export function openableSse(): ControlledSseResponse {
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const body = new ReadableStream<Uint8Array>({
    start(next) {
      controller = next;
    },
  });
  return {
    response: new Response(body, {
      status: 200,
      headers: { "content-type": "text/event-stream; charset=utf-8" },
    }),
    /** Enqueue one UTF-8 SSE chunk. */
    push: (chunk) => controller.enqueue(encoder.encode(chunk)),
    /** Close the stream normally (EOF). */
    close: () => controller.close(),
    /** Fail the stream with a transport error. */
    error: (cause) => controller.error(cause),
  };
}
