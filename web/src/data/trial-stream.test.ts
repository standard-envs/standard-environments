import { afterEach, describe, expect, it, vi } from "vitest";

import {
  TrialStreamError,
  streamTrial,
  type TrialStreamEvent,
} from "./trial-stream";

const encoder = new TextEncoder();

function streamedResponse(
  chunks: readonly string[],
  init: ResponseInit = {},
): Response {
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { "content-type": "text/event-stream; charset=utf-8" },
    ...init,
  });
}

afterEach(() => vi.unstubAllGlobals());

describe("streamTrial", () => {
  it("parses chunked state, step, and authoritative completion events", async () => {
    const fetch = vi.fn().mockResolvedValue(
      streamedResponse([
        'event: state\ndata: {"stream_ref":"7db115b0-5575-4d8a-a6f1-dd2481988ceb:codex-0","trial_name":"codex-0","agent_name":"codex","model_name":"gpt-5.2","state":"running","last_step_id":0,"estimated_cost_usd":0.25,"total_tokens":10,"trial_id":null,"detail":null}\n\nid: 1\nevent: st',
        'ep\ndata: {"step_id":1,"source":"agent","message":"working"}\n\nevent: complete\ndata: {"state":"complete","trial_id":"36af7554-ad7d-4141-b9bb-d31b12933aa0","trajectory":{"schema_version":"ATIF-v1.7","agent":{"name":"codex","model_name":"gpt-5.2"},"steps":[{"step_id":1,"source":"agent","message":"done"}],"final_metrics":{"total_steps":1,"total_cost_usd":0.3}}}\n\n',
      ]),
    );
    vi.stubGlobal("fetch", fetch);
    const events: TrialStreamEvent[] = [];

    await streamTrial(
      "7db115b0-5575-4d8a-a6f1-dd2481988ceb:codex-0",
      "dev-contributor",
      (event) => {
        events.push(event);
      },
      undefined,
      0,
    );

    expect(events.map((event) => event.type)).toEqual([
      "state",
      "step",
      "complete",
    ]);
    expect(events[1]).toMatchObject({ type: "step", id: 1 });
    expect(events[2]).toMatchObject({
      type: "complete",
      data: { trial_id: "36af7554-ad7d-4141-b9bb-d31b12933aa0" },
    });
    expect(fetch).toHaveBeenCalledWith(
      "http://localhost:8000/trials/7db115b0-5575-4d8a-a6f1-dd2481988ceb%3Acodex-0/stream",
      expect.objectContaining({
        method: "GET",
        headers: {
          Accept: "text/event-stream",
          "Last-Event-ID": "0",
          "X-Dev-User": "dev-contributor",
        },
      }),
    );
  });

  it("rejects a step whose SSE id does not bind its ATIF step id", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        streamedResponse([
          'id: 2\nevent: step\ndata: {"step_id":1,"source":"agent","message":"wrong cursor"}\n\n',
        ]),
      ),
    );

    await expect(
      streamTrial("trial-ref", "dev-contributor", () => undefined),
    ).rejects.toMatchObject({ retryable: false, status: null });
  });

  it("rejects malformed terminal trajectories without exposing payload data", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        streamedResponse([
          'event: complete\ndata: {"state":"complete","trial_id":null,"trajectory":{"schema_version":"ATIF-v1.7","agent":{"name":"codex"},"steps":[{"step_id":-1,"source":"agent","message":"private-value"}]}}\n\n',
        ]),
      ),
    );

    await expect(
      streamTrial("trial-ref", "dev-contributor", () => undefined),
    ).rejects.toSatisfy(
      (error: unknown) =>
        error instanceof TrialStreamError &&
        !error.message.includes("private-value") &&
        error.retryable === false,
    );
  });

  it("marks hidden and unauthorized streams as non-retryable", async () => {
    for (const status of [401, 403, 404]) {
      vi.stubGlobal(
        "fetch",
        vi.fn().mockResolvedValue(
          new Response(JSON.stringify({ detail: "hidden" }), {
            status,
            headers: { "content-type": "application/json" },
          }),
        ),
      );

      await expect(
        streamTrial("trial-ref", "dev-contributor", () => undefined),
      ).rejects.toMatchObject({ status, retryable: false });
    }
  });

  it("refuses a successful non-SSE response instead of buffering it", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response("not a stream", {
          status: 200,
          headers: { "content-type": "text/plain" },
        }),
      ),
    );

    await expect(
      streamTrial("trial-ref", "dev-contributor", () => undefined),
    ).rejects.toMatchObject({ retryable: false });
  });

  it("rejects an unterminated frame once it exceeds the configured bound", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(streamedResponse(["x".repeat(129)])),
    );

    await expect(
      streamTrial("trial-ref", "dev-contributor", () => undefined, undefined, 0, {
        maxFrameBytes: 128,
      }),
    ).rejects.toMatchObject({ retryable: false });
  });

  it("cancels the response body when a malformed live stream is rejected", async () => {
    let cancelled = false;
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(
          encoder.encode('event: step\ndata: {"step_id":"bad"}\n\n'),
        );
      },
      cancel() {
        cancelled = true;
      },
    });
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(body, {
          status: 200,
          headers: { "content-type": "text/event-stream" },
        }),
      ),
    );

    await expect(
      streamTrial("trial-ref", "dev-contributor", () => undefined),
    ).rejects.toMatchObject({ retryable: false });
    expect(cancelled).toBe(true);
  });

  it("makes a clean EOF before a terminal event retryable", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        streamedResponse([
          'event: state\ndata: {"stream_ref":"7db115b0-5575-4d8a-a6f1-dd2481988ceb:codex-0","trial_name":"codex-0","agent_name":"codex","state":"running","last_step_id":0}\n\n',
        ]),
      ),
    );

    await expect(
      streamTrial("trial-ref", "dev-contributor", () => undefined),
    ).rejects.toMatchObject({ status: null, retryable: true });
  });

  it("preserves an intentional abort while reading the response body", async () => {
    const abort = new AbortController();
    const reason = new DOMException("stream closed by caller", "AbortError");
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        abort.signal.addEventListener(
          "abort",
          () => controller.error(abort.signal.reason),
          { once: true },
        );
      },
    });
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(body, {
          status: 200,
          headers: { "content-type": "text/event-stream" },
        }),
      ),
    );

    const streaming = streamTrial(
      "trial-ref",
      "dev-contributor",
      () => undefined,
      abort.signal,
    );
    abort.abort(reason);

    await expect(streaming).rejects.toBe(reason);
  });

  it("makes a partial terminal frame at EOF retryable", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        streamedResponse([
          'event: complete\ndata: {"state":"complete","trial_id":null',
        ]),
      ),
    );

    await expect(
      streamTrial("trial-ref", "dev-contributor", () => undefined),
    ).rejects.toMatchObject({ status: null, retryable: true });
  });

  it("stops and cancels the body immediately after a terminal event", async () => {
    let cancelled = false;
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(
          encoder.encode(
            'event: complete\ndata: {"state":"complete","trial_id":null,"trajectory":{"schema_version":"ATIF-v1.7","agent":{"name":"codex"},"steps":[]}}\n\n',
          ),
        );
      },
      cancel() {
        cancelled = true;
      },
    });
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(body, {
          status: 200,
          headers: { "content-type": "text/event-stream" },
        }),
      ),
    );

    await streamTrial("trial-ref", "dev-contributor", () => undefined);
    expect(cancelled).toBe(true);
  });

  it("keeps a degraded stream connected through recovery and completion", async () => {
    let cancelled = false;
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(
          encoder.encode(
            'event: degraded\ndata: {"stream_ref":"7db115b0-5575-4d8a-a6f1-dd2481988ceb:codex-0","trial_name":"codex-0","agent_name":"codex","state":"degraded","last_step_id":0,"detail":"preview unavailable"}\n\n' +
              'event: state\ndata: {"stream_ref":"7db115b0-5575-4d8a-a6f1-dd2481988ceb:codex-0","trial_name":"codex-0","agent_name":"codex","state":"running","last_step_id":0}\n\n' +
              'event: complete\ndata: {"state":"complete","trial_id":null,"trajectory":{"schema_version":"ATIF-v1.7","agent":{"name":"codex"},"steps":[]}}\n\n',
          ),
        );
      },
      cancel() {
        cancelled = true;
      },
    });
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(body, {
          status: 200,
          headers: { "content-type": "text/event-stream" },
        }),
      ),
    );
    const events: TrialStreamEvent[] = [];

    await streamTrial("trial-ref", "dev-contributor", (event) => {
      events.push(event);
    });

    expect(events.map((event) => event.type)).toEqual([
      "degraded",
      "state",
      "complete",
    ]);
    expect(cancelled).toBe(true);
  });
});
