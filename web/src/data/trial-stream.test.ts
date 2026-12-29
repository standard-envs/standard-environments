import { afterEach, describe, expect, it, vi } from "vitest";


import {
  retryTrialGrading,
  startTrialAnalysis,
  fetchTrialAnalysis,
  fetchTrialAnalysisReport,
  fetchTrialFileDownload,
  fetchRunFolderDownload,
  TrialStreamError,
  fetchRecordedTrajectory,
  fetchTrialOutput,
  fetchTrialOutputDownload,
  fetchTrialTrace,
  fetchTrialTraceDownload,
  fetchTrialTraces,
  fetchTrialVerifier,
  parseRecordedTrajectoryText,
  streamTrial,
  traceDownloadName,
  tracesQueryKey,
  type TrialStreamEvent,
} from "./trial-stream";
import { QueryClient } from "@tanstack/react-query";
import { deriveVerdict } from "@/lib/verifier";
import { API_BASE, apiUrl } from "./test-support";
import { trialDetail } from "./trial.test-support";

const encoder = new TextEncoder();

/** A request path with the artifact preview's opt-in dropped; every other query stays in it. */
function withoutPreviewFlag(url: string): string {
  const path = url.startsWith(API_BASE) ? url.slice(API_BASE.length) : url;
  return path.replace(/(\/artifacts\/[^?]+)\?empty_if_unavailable=true$/, "$1");
}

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

it("reads a completed trial analysis report from its trial-owned endpoint", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
        job_id: "26af7554-ad7d-4141-b9bb-d31b12933aa0",
        source_trial_id: "36af7554-ad7d-4141-b9bb-d31b12933aa0",
        status: "succeeded",
        agent: "antigravity-cli",
        model: "gemini-3.7-flash-medium",
        report: {
          summary: "The agent completed the requested workbook update.",
          checks: { reward_hacking: { outcome: "pass", explanation: "Legitimate." } },
        },
        error: null,
      }),
    ),
  );

  const analysis = await fetchTrialAnalysis(
    "36af7554-ad7d-4141-b9bb-d31b12933aa0",
  );

  expect(analysis?.report?.summary).toBe(
    "The agent completed the requested workbook update.",
  );
});

it("opts into empty_if_absent=true and maps 204 and legacy 404 to null", async () => {
  const trialId = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
  const emptyFetch = vi.fn(async () => new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", emptyFetch);

  expect(await fetchTrialAnalysis(trialId)).toBeNull();
  expect(emptyFetch).toHaveBeenCalledWith(
    apiUrl(`/trials/${trialId}/analysis?empty_if_absent=true`),
    { cache: "no-store" },
  );

  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify({ detail: "no analysis" }), { status: 404 })),
  );
  expect(await fetchTrialAnalysis(trialId)).toBeNull();

  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response("server error", { status: 500 })),
  );
  await expect(fetchTrialAnalysis(trialId)).rejects.toMatchObject({ status: 500 });
});

describe("parseRecordedTrajectoryText", () => {
  it("accepts complete ATIF documents and rejects raw or invalid JSON", () => {
    expect(
      parseRecordedTrajectoryText(
        JSON.stringify({
          schema_version: "ATIF-v1.7",
          agent: { name: "codex" },
          steps: [{ step_id: 1, source: "agent", message: "recorded" }],
        }),
      )?.steps[0]?.message,
    ).toBe("recorded");
    expect(parseRecordedTrajectoryText("plain agent output")).toBeNull();
    expect(parseRecordedTrajectoryText('{"schema_version":"ATIF-v1.7"}')).toBeNull();
  });
});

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
      apiUrl("/trials/7db115b0-5575-4d8a-a6f1-dd2481988ceb%3Acodex-0/stream"),
      expect.objectContaining({
        method: "GET",
        headers: { Accept: "text/event-stream", "Last-Event-ID": "0" },
      }),
    );
  });

  it("accepts a retried execution's steps from 1 again after a reset (448)", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        streamedResponse([
          'id: 1\nevent: step\ndata: {"step_id":1,"source":"agent","message":"first run 1"}\n\n',
          'id: 2\nevent: step\ndata: {"step_id":2,"source":"agent","message":"first run 2"}\n\n',
          'event: reset\ndata: {"reason":"execution_restarted"}\n\n',
          'id: 1\nevent: step\ndata: {"step_id":1,"source":"agent","message":"retry 1"}\n\n',
          'event: complete\ndata: {"state":"complete","trial_id":null,"trajectory":null}\n\n',
        ]),
      ),
    );
    const events: TrialStreamEvent[] = [];

    await streamTrial("trial-ref", (event) => {
      events.push(event);
    });

    expect(events.map((event) => event.type)).toEqual([
      "step",
      "step",
      "reset",
      "step",
      "complete",
    ]);
    expect(events[3]).toMatchObject({ type: "step", id: 1 });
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
      streamTrial("trial-ref", () => undefined),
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
      streamTrial("trial-ref", () => undefined),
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
        streamTrial("trial-ref", () => undefined),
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
      streamTrial("trial-ref", () => undefined),
    ).rejects.toMatchObject({ retryable: false });
  });

  it("rejects an unterminated frame once it exceeds the configured bound", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(streamedResponse(["x".repeat(129)])),
    );

    await expect(
      streamTrial("trial-ref", () => undefined, undefined, 0, {
        maxFrameBytes: 128,
      }),
    ).rejects.toMatchObject({ retryable: false });
  });

  it("delivers a frame larger than the former 65 MiB default whole", async () => {
    const message = "x".repeat(66 * 1024 * 1024);
    const frame = `id: 1\nevent: step\ndata: {"step_id":1,"source":"agent","message":"${message}"}\n\n`;
    const complete = 'event: complete\ndata: {"state":"complete","trial_id":null,"trajectory":null}\n\n';
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(streamedResponse([frame, complete])));
    const lengths: number[] = [];
    await streamTrial("trial-ref", (event) => {
      if (event.type === "step") lengths.push(String(event.data.message).length);
    });
    expect(lengths).toEqual([message.length]);
  }, 60_000);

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
      streamTrial("trial-ref", () => undefined),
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
      streamTrial("trial-ref", () => undefined),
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
      streamTrial("trial-ref", () => undefined),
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

    await streamTrial("trial-ref", () => undefined);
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

    await streamTrial("trial-ref", (event) => {
      events.push(event);
    });

    expect(events.map((event) => event.type)).toEqual([
      "degraded",
      "state",
      "complete",
    ]);
    expect(cancelled).toBe(true);
  });

  it("consumes one oversize single-line frame in near-linear time (181)", async () => {
    /* The real cause of the 40c4c91b tab freeze: a goose trial's sealed
       trajectory arrives as one ~25 MB `data:` line with no interior
       newline. Rebuilding one growing string and re-scanning it from the
       start on every network chunk is O(n^2); at realistic 1 KB chunk
       sizes that measured 20-30s for this exact payload size before the
       fix (packages/ge-core scratch benchmark), which would blow past
       vitest's 5s default timeout. This asserts it stays well inside it. */
    const padding = "x".repeat(20 * 1024 * 1024);
    const trajectory = {
      schema_version: "ATIF-v1.7",
      agent: { name: "goose" },
      steps: [{ step_id: 1, source: "agent", message: padding }],
    };
    const frame =
      "event: complete\n" +
      `data: ${JSON.stringify({ state: "complete", trial_id: null, trajectory })}\n\n`;
    const chunkSize = 1024;
    const chunks: string[] = [];
    for (let offset = 0; offset < frame.length; offset += chunkSize) {
      chunks.push(frame.slice(offset, offset + chunkSize));
    }
    const fetch = vi.fn().mockResolvedValue(streamedResponse(chunks));
    vi.stubGlobal("fetch", fetch);
    const events: TrialStreamEvent[] = [];

    const start = performance.now();
    await streamTrial("trial-ref", (event) => {
      events.push(event);
    });
    const elapsed = performance.now() - start;

    expect(events.map((event) => event.type)).toEqual(["complete"]);
    expect(elapsed).toBeLessThan(2_000);
  });

  it("propagates a consumer callback error unchanged without masking it as a protocol error", async () => {
    const boom = new TypeError("trial callback failed");
    const fetch = vi.fn().mockResolvedValue(
      streamedResponse([
        'event: state\ndata: {"stream_ref":"7db115b0-5575-4d8a-a6f1-dd2481988ceb:codex-0","trial_name":"codex-0","agent_name":"codex","model_name":"gpt-5.2","state":"running","last_step_id":0,"estimated_cost_usd":0.25,"total_tokens":10,"trial_id":null,"detail":null}\n\n',
      ]),
    );
    vi.stubGlobal("fetch", fetch);

    await expect(
      streamTrial("trial-ref", () => {
        throw boom;
      }),
    ).rejects.toBe(boom);
    expect(fetch).toHaveBeenCalledTimes(1);
  });
});

describe("terminal frames without a trajectory (Codex P1, PR 415)", () => {
  it("accepts a failed frame whose trajectory is null", async () => {
    // 419: an absent trajectory on a failed attempt reaches the failed frame as null.
    const frame =
      "event: failed\n" +
      `data: ${JSON.stringify({ state: "failed", detail: "attempt failed", trial_id: null, trajectory: null })}\n\n`;
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(streamedResponse([frame])));
    const events: TrialStreamEvent[] = [];

    await streamTrial("trial-ref", (event) => {
      events.push(event);
    });

    expect(events.map((event) => event.type)).toEqual(["failed"]);
  });
});

describe("streamTrial failed frames", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("accepts the server's fallback attempt failure that only carries a code (Codex, PR 420 r5)", async () => {
    const frame =
      "event: failed\n" +
      `data: ${JSON.stringify({ state: "failed", detail: "attempt failed", trial_id: null, trajectory: null, attempt_failure: { code: "failed" } })}\n\n`;
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(streamedResponse([frame])));
    const events: TrialStreamEvent[] = [];

    await streamTrial("trial-ref", (event) => {
      events.push(event);
    });

    expect(events.map((event) => event.type)).toEqual(["failed"]);
    const failed = events[0];
    expect(failed?.type === "failed" ? failed.data.attempt_failure : null).toEqual({
      phase: null,
      code: "failed",
      message: null,
      retryable: false,
    });
  });
});

describe("retryTrialGrading", () => {
  const TRIAL = "36af7554-ad7d-4141-b9bb-d31b12933aa0";

  it("posts the picked judge as the API's snake-case request", async () => {
    const fetchMock = vi.fn(async () =>
      Response.json({ job_id: "26af7554-ad7d-4141-b9bb-d31b12933aa0" }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await retryTrialGrading(TRIAL, {
      judgeCredentialId: "f170263d-a7da-4471-9eb4-97d1972ba455",
      env: { REWARDKIT_JUDGE: "codex", REWARDKIT_MODEL: "gpt-5.6-sol" },
    });

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe(apiUrl(`/trials/${TRIAL}/retry-grading`));
    expect(init.headers).toEqual({ "content-type": "application/json" });
    expect(JSON.parse(String(init.body))).toEqual({
      judge_credential_id: "f170263d-a7da-4471-9eb4-97d1972ba455",
      env: { REWARDKIT_JUDGE: "codex", REWARDKIT_MODEL: "gpt-5.6-sol" },
    });
  });

  it("posts no body when the source judge is kept", async () => {
    const fetchMock = vi.fn(async () =>
      Response.json({ job_id: "26af7554-ad7d-4141-b9bb-d31b12933aa0" }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await retryTrialGrading(TRIAL);

    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(init.body).toBeUndefined();
  });

  // A bare "Grading retry failed" hid a 500's status and a 422's messages.
  it("names the status of a refusal that carries no text detail", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("Internal Server Error", { status: 500 })),
    );

    await expect(retryTrialGrading(TRIAL)).rejects.toThrow(
      "Grading retry request failed with HTTP 500",
    );
  });

  it("shows a validation refusal's messages", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        Response.json(
          { detail: [{ loc: ["body", "env"], msg: "Input should be a valid dictionary" }] },
          { status: 422 },
        ),
      ),
    );

    await expect(retryTrialGrading(TRIAL)).rejects.toThrow(
      "Input should be a valid dictionary",
    );
  });
});

describe("trial traces", () => {
  const TRIAL = "36af7554-ad7d-4141-b9bb-d31b12933aa0";

  function routed(routes: Record<string, unknown>) {
    return vi.fn((url: string) => {
      const asked = withoutPreviewFlag(url);
      const plain = asked.replace(/\?include_declared_grading_type=true$/, "");
      // An opted-in read of rows mapped only plainly answers as the API does, wrapped.
      if (!(asked in routes) && Array.isArray(routes[plain])) {
        return Promise.resolve(Response.json({ rewards: routes[plain], declared_grading_type: null }));
      }
      const path = asked in routes ? asked : plain;
      if (!(path in routes)) {
        return Promise.resolve(new Response("null", { status: 404 }));
      }
      if (routes[path] instanceof Response) return Promise.resolve(routes[path]);
      return Promise.resolve(
        new Response(JSON.stringify(routes[path]), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      );
    });
  }

  it("follows the artifact cursor even when the first page is masked", async () => {
    const path = `/trials/${TRIAL}/artifacts`;
    const name = "steps/last/agent/trajectory.json";
    const fetchMock = routed({
      [path]: Response.json([], { headers: { "X-Next-Cursor": "abcd" } }),
      [`${path}?cursor=abcd`]: [
        { name, kind: "agent-trajectory", media_type: "application/json", size_bytes: 2, modified_at: null, truncated: false },
      ],
    });
    vi.stubGlobal("fetch", fetchMock);
    expect((await fetchTrialTraces(TRIAL)).map((trace) => trace.name)).toEqual([name]);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  // Next supports Safari 16.4 and Chrome 111, which have no URLSearchParams.size.
  it.each([true, false])("asks every page of the list without outputs that way (URLSearchParams.size: %s)", async (sized) => {
    const size = Object.getOwnPropertyDescriptor(URLSearchParams.prototype, "size")!;
    if (!sized) Reflect.deleteProperty(URLSearchParams.prototype, "size");
    try {
      const path = `/trials/${TRIAL}/artifacts`;
      const fetchMock = routed({
        [`${path}?outputs=false&task_log=true`]: Response.json([], { headers: { "X-Next-Cursor": "abcd" } }),
        [`${path}?outputs=false&task_log=true&cursor=abcd`]: [],
      });
      vi.stubGlobal("fetch", fetchMock);
      await expect(fetchTrialTraces(TRIAL, { outputs: false })).resolves.toEqual([]);
      expect(fetchMock).toHaveBeenCalledTimes(2);
    } finally {
      Object.defineProperty(URLSearchParams.prototype, "size", size);
    }
  });

  it("re-reads the list without outputs when the trial's list is re-read", async () => {
    const client = new QueryClient();
    client.setQueryData(tracesQueryKey(TRIAL, "dev", false), []);
    client.setQueryData(tracesQueryKey("another-trial", "dev", false), []);
    await client.invalidateQueries({ queryKey: tracesQueryKey(TRIAL, "dev") });
    expect(client.getQueryState(tracesQueryKey(TRIAL, "dev", false))?.isInvalidated).toBe(true);
    expect(client.getQueryState(tracesQueryKey("another-trial", "dev", false))?.isInvalidated).toBe(false);
  });

  it("lists traces and maps the wire shape to camel case", async () => {
    vi.stubGlobal(
      "fetch",
      routed({
        [`/trials/${TRIAL}/artifacts`]: [
          {
            name: "agent/antigravity-cli.txt",
            kind: "agent-transcript",
            media_type: "text/plain",
            size_bytes: 210146,
            modified_at: "2026-08-26T22:20:00Z",
            truncated: false,
          },
        ],
      }),
    );

    const traces = await fetchTrialTraces(TRIAL);

    expect(traces).toEqual([
      {
        name: "agent/antigravity-cli.txt",
        kind: "agent-transcript",
        mediaType: "text/plain",
        sizeBytes: 210146,
        modifiedAt: "2026-08-26T22:20:00Z",
        truncated: false,
      },
    ]);
  });

  it("accepts a stored tree's rows, which carry no modification time", async () => {
    vi.stubGlobal(
      "fetch",
      routed({
        [`/trials/${TRIAL}/artifacts`]: [
          {
            name: "harbor.log",
            kind: "harbor-log",
            media_type: "text/plain",
            size_bytes: 24,
            modified_at: null,
            truncated: false,
          },
        ],
      }),
    );

    const traces = await fetchTrialTraces(TRIAL);

    expect(traces).toEqual([
      {
        name: "harbor.log",
        kind: "harbor-log",
        mediaType: "text/plain",
        sizeBytes: 24,
        modifiedAt: null,
        truncated: false,
      },
    ]);
  });

  it("maps retained archive members into output rows", async () => {
    vi.stubGlobal(
      "fetch",
      routed({
        [`/trials/${TRIAL}/artifacts`]: [
          {
            name: "artifacts/tmp/apex_final.tar.gz",
            kind: "output-archive",
            media_type: "application/gzip",
            size_bytes: 62_000_000,
            modified_at: "2026-08-27T10:00:00Z",
            truncated: false,
            members: [
              {
                name: "app/answer.md",
                media_type: "text/markdown",
                size_bytes: 1440,
              },
            ],
          },
        ],
      }),
    );

    const rows = await fetchTrialTraces(TRIAL);

    expect(rows[0]).toMatchObject({
      kind: "output-archive",
      members: [
        { name: "app/answer.md", mediaType: "text/markdown", sizeBytes: 1440 },
      ],
    });
  });

  it("reads and downloads a retained output member with explicit selectors", async () => {
    const fetchMock = vi.fn<
      (url: string, init?: RequestInit) => Promise<Response>
    >(async (url) => {
      const parsed = new URL(url, "http://test");
      expect(parsed.searchParams.get("archive")).toBe(
        "artifacts/tmp/apex_final.tar.gz",
      );
      expect(parsed.searchParams.get("member")).toBe("app/answer.md");
      if (parsed.pathname.endsWith("/content")) {
        return new Response(
          JSON.stringify({
            name: "app/answer.md",
            media_type: "text/markdown",
            size_bytes: 30,
            truncated: false,
            text: "# Answer\n\nRetained result.",
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      return new Response("# Answer\n\nRetained result.", { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);

    const content = await fetchTrialOutput(
      TRIAL,
      "artifacts/tmp/apex_final.tar.gz",
      "app/answer.md",
    );
    const file = await fetchTrialOutputDownload(
      TRIAL,
      "artifacts/tmp/apex_final.tar.gz",
      "app/answer.md",
    );

    expect(content).toMatchObject({
      name: "app/answer.md",
      mediaType: "text/markdown",
      text: "# Answer\n\nRetained result.",
    });
    expect(file.filename).toBe(`${TRIAL}-app-answer.md`);
    expect(await file.blob.text()).toContain("Retained result");
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[0]?.[1]).toEqual({ method: "GET" });
  });

  it("aborts the whole-trace download when the reader cancels", async () => {
    const controller = new AbortController();
    const downloads: (AbortSignal | null | undefined)[] = [];
    vi.stubGlobal("fetch", vi.fn((url: string, init?: RequestInit): Promise<Response> => {
      if (url.endsWith("/download")) {
        downloads.push(init?.signal);
        return new Promise((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => reject(init.signal!.reason), { once: true });
        });
      }
      return Promise.resolve(Response.json({
        name: "agent/goose.txt", kind: "agent-transcript", media_type: "text/plain",
        size_bytes: 9_000_000, modified_at: null, truncated: true, text: "tail",
      }));
    }));
    const read = fetchTrialTrace(TRIAL, "agent/goose.txt", controller.signal).catch((error) => error);
    await vi.waitFor(() => expect(downloads).toHaveLength(1));
    controller.abort();
    expect(downloads[0]?.aborted).toBe(true);
    expect(await read).toBeInstanceOf(Error);
  });

  it("reads a trace past one JSON read whole through the streaming download", async () => {
    // The JSON read returns its last MAX_ARTIFACT_BYTES with truncated set (trial_artifacts.read_artifact).
    const whole = "x".repeat(10) + "the start of the transcript" + "y".repeat(10);
    vi.stubGlobal(
      "fetch",
      routed({
        [`/trials/${TRIAL}/artifacts/agent/goose.txt`]: {
          name: "agent/goose.txt", kind: "agent-transcript", media_type: "text/plain",
          size_bytes: whole.length, modified_at: null, truncated: true, text: "y".repeat(10),
        },
        [`/trials/${TRIAL}/artifacts/agent/goose.txt/download`]: new Response(whole, { status: 200 }),
        [`/trials/${TRIAL}/artifacts/verifier/output.txt`]: {
          name: "verifier/output.txt", kind: "output-file", media_type: "text/plain",
          size_bytes: 99, modified_at: null, truncated: true, text: "head",
        },
      }),
    );

    await expect(fetchTrialTrace(TRIAL, "agent/goose.txt")).resolves.toMatchObject({ text: whole, truncated: false });
    // A retained output is not an agent message: its head stays a preview.
    await expect(fetchTrialTrace(TRIAL, "verifier/output.txt")).resolves.toMatchObject({ text: "head", truncated: true });
  });

  it("treats a 404 as no traces rather than as a failure", async () => {
    vi.stubGlobal("fetch", routed({}));

    await expect(fetchTrialTraces(TRIAL)).resolves.toEqual([]);
    await expect(
      fetchTrialTrace(TRIAL, "harbor.log"),
    ).resolves.toBeNull();
  });

  it("downloads a cut trajectory whole when the server cannot fold it", async () => {
    const whole = {
      schema_version: "ATIF-v1.7",
      agent: { name: "codex" },
      steps: [
        { step_id: 1, source: "user", message: "ask" },
        { step_id: 2, source: "agent", message: "the whole answer" },
      ],
    };
    const fetcher = routed({
      [`/trials/${TRIAL}?grading_actions=false`]: { harbor_payload: null },
      [`/trials/${TRIAL}/artifacts/agent/trajectory.json`]: {
        name: "agent/trajectory.json", kind: "agent-trajectory", media_type: "application/json",
        size_bytes: 9_000_000, modified_at: null, truncated: true, text: "tail",
      },
      [`/trials/${TRIAL}/artifacts/projected-transcript`]: new Response("unavailable", { status: 503 }),
      [`/trials/${TRIAL}/artifacts/agent/trajectory.json/download`]: new Response(JSON.stringify(whole), { status: 200 }),
    });
    vi.stubGlobal("fetch", fetcher);

    const source = await fetchRecordedTrajectory(TRIAL);

    expect(source?.kind === "trajectory" && source.trajectory.steps.map((s) => s.message)).toEqual([
      "ask",
      "the whole answer",
    ]);
    expect(vi.mocked(fetcher).mock.calls.some(([url]) => String(url).endsWith("/download"))).toBe(true);
  });

  it("reads the recorded trajectory from the sealed artifact", async () => {
    /* The measured case: no trial in the live database carries a trajectory in
       `harbor_payload` (`agent_result.rollout_details` is null for all eleven),
       so the artifact is what actually makes an ingested trial render. */
    vi.stubGlobal(
      "fetch",
      routed({
        [`/trials/${TRIAL}?grading_actions=false`]: {
          harbor_payload: { agent_result: { rollout_details: null } },
        },
        [`/trials/${TRIAL}/artifacts/agent/trajectory.json`]: {
          name: "agent/trajectory.json",
          kind: "agent-trajectory",
          media_type: "application/json",
          size_bytes: 120,
          modified_at: "2026-08-26T22:20:00Z",
          truncated: false,
          text: JSON.stringify({
            schema_version: "ATIF-v1.7",
            agent: { name: "antigravity-cli" },
            steps: [{ step_id: 1, source: "agent", message: "recorded" }],
          }),
        },
      }),
    );

    const source = await fetchRecordedTrajectory(TRIAL);

    expect(source?.kind).toBe("trajectory");
    expect(source?.kind === "trajectory" && source.trajectory.agent.name).toBe(
      "antigravity-cli",
    );
    expect(
      source?.kind === "trajectory" && source.trajectory.steps[0]?.message,
    ).toBe("recorded");
  });

  it("reads a step's own trajectory artifact, never the embedded root one", async () => {
    vi.stubGlobal(
      "fetch",
      routed({
        [`/trials/${TRIAL}?grading_actions=false`]: {
          harbor_payload: { agent_result: { rollout_details: {
            schema_version: "ATIF-v1.7", agent: { name: "codex" }, steps: [{ step_id: 1, source: "agent", message: "embedded root" }],
          } } },
        },
        [`/trials/${TRIAL}/artifacts/steps/security/agent/trajectory.json`]: {
          name: "steps/security/agent/trajectory.json", kind: "agent-trajectory", media_type: "application/json",
          size_bytes: 120, modified_at: "2026-08-26T22:20:00Z", truncated: false,
          text: JSON.stringify({ schema_version: "ATIF-v1.7", agent: { name: "codex" }, steps: [{ step_id: 1, source: "agent", message: "security step" }] }),
        },
      }),
    );

    const source = await fetchRecordedTrajectory(TRIAL, undefined, "steps/security/agent/trajectory.json");

    expect(source?.kind === "trajectory" && source.trajectory.steps[0]?.message).toBe("security step");
    // A step read needs no trial detail; reading it once per step would repeat it N times.
    expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).split("?")[0].endsWith(`/trials/${TRIAL}`))).toBe(false);
  });

  it("downloads a cut step trajectory from its own path, never the root fold", async () => {
    // A step artifact past one JSON read comes back as its tail with truncated set (read_artifact).
    const whole = { schema_version: "ATIF-v1.7", agent: { name: "codex" }, steps: [{ step_id: 1, source: "agent", message: "whole security step" }] };
    vi.stubGlobal(
      "fetch",
      routed({
        [`/trials/${TRIAL}/artifacts/steps/security/agent/trajectory.json`]: {
          name: "steps/security/agent/trajectory.json", kind: "agent-trajectory", media_type: "application/json",
          size_bytes: 5_000_000, modified_at: "2026-08-26T22:20:00Z", truncated: true, text: "…tail",
        },
        [`/trials/${TRIAL}/artifacts/steps/security/agent/trajectory.json/download`]: new Response(JSON.stringify(whole), { status: 200 }),
      }),
    );

    const source = await fetchRecordedTrajectory(TRIAL, undefined, "steps/security/agent/trajectory.json");

    expect(source?.kind === "trajectory" && source.trajectory.steps[0]?.message).toBe("whole security step");
    const urls = vi.mocked(fetch).mock.calls.map(([url]) => String(url));
    expect(urls.some((url) => url.endsWith("/steps/security/agent/trajectory.json/download"))).toBe(true);
    expect(urls.some((url) => url.includes("projected-transcript"))).toBe(false);
  });

  it("prefers a trajectory embedded in harbor_payload when one exists", async () => {
    vi.stubGlobal(
      "fetch",
      routed({
        [`/trials/${TRIAL}?grading_actions=false`]: {
          harbor_payload: {
            agent_result: {
              rollout_details: {
                schema_version: "ATIF-v1.7",
                agent: { name: "codex" },
                steps: [{ step_id: 1, source: "agent", message: "embedded" }],
              },
            },
          },
        },
      }),
    );

    const source = await fetchRecordedTrajectory(TRIAL);

    expect(
      source?.kind === "trajectory" && source.trajectory.steps[0]?.message,
    ).toBe("embedded");
  });

  it("re-folds a small single-step trajectory when the server offers a projection", async () => {
    /* GCP trial 945fa7c1 (2026-09-13): a 2.2 MB goose ATIF is one agent step,
       well under the truncation cap, and rendered as a raw terminal blob. */
    const fetchMock = routed({
      [`/trials/${TRIAL}?grading_actions=false`]: { harbor_payload: null },
      [`/trials/${TRIAL}/artifacts/agent/trajectory.json`]: {
        name: "agent/trajectory.json",
        kind: "agent-trajectory",
        media_type: "application/json",
        size_bytes: 2_205_351,
        modified_at: "2026-09-13T16:06:18Z",
        truncated: false,
        text: JSON.stringify({
          schema_version: "ATIF-v1.2",
          session_id: "sealed-session",
          agent: { name: "goose", model_name: "openai/openrouter/ling:free" },
          steps: [{ step_id: 1, source: "agent", message: '{"type":"message",…}' }],
          final_metrics: { total_steps: 1, total_cost_usd: 0.42, total_prompt_tokens: 7040 },
        }),
      },
      [`/trials/${TRIAL}/artifacts/projected-transcript`]: {
        schema_version: "ATIF-v1.7-preview",
        agent: { name: "goose", version: "unknown", model_name: null, extra: {} },
        steps: [
          { step_id: 1, source: "system", message: "Loading recipe: harbor-task" },
          { step_id: 2, source: "agent", message: "folded turn" },
        ],
      },
    });
    vi.stubGlobal("fetch", fetchMock);

    const source = await fetchRecordedTrajectory(TRIAL);

    expect(source?.kind).toBe("trajectory");
    if (source?.kind !== "trajectory") return;
    expect(source.trajectory.steps.length).toBe(2);
    expect(source.trajectory.steps[1]?.message).toBe("folded turn");
    // Codex P2 (PR 359): the fold supplies steps, the sealed document keeps its
    // metadata, so cost and token totals do not vanish from the Transcript tab.
    expect(source.trajectory.final_metrics?.total_cost_usd).toBe(0.42);
    expect(source.trajectory.session_id).toBe("sealed-session");
    expect(source.trajectory.agent.model_name).toBe("openai/openrouter/ling:free");
    expect(source.trajectory.agent.version).toBe("unknown");
  });

  it("takes a cut trajectory from the server's fold without downloading the whole document", async () => {
    // A cut preview is read_artifact's last 4 MiB; goose's one folded step is what makes it that large.
    const fetchMock = routed({
      [`/trials/${TRIAL}?grading_actions=false`]: { harbor_payload: null },
      [`/trials/${TRIAL}/artifacts/agent/trajectory.json`]: {
        name: "agent/trajectory.json", kind: "agent-trajectory", media_type: "application/json",
        size_bytes: 25_000_000, modified_at: null, truncated: true, text: "…tail of a 25 MB document",
      },
      [`/trials/${TRIAL}/artifacts/projected-transcript`]: {
        schema_version: "ATIF-v1.7-preview",
        agent: { name: "goose", version: "unknown", model_name: null, extra: {} },
        steps: [{ step_id: 1, source: "agent", message: "folded turn" }],
      },
    });
    vi.stubGlobal("fetch", fetchMock);

    const source = await fetchRecordedTrajectory(TRIAL);

    expect(source?.trajectory.steps[0]?.message).toBe("folded turn");
    expect(fetchMock).not.toHaveBeenCalledWith(expect.stringContaining("/download"), expect.anything());
  });

  it("keeps a single-step trajectory when no projection exists, and never asks for a structured one", async () => {
    const single = routed({
      [`/trials/${TRIAL}?grading_actions=false`]: { harbor_payload: null },
      [`/trials/${TRIAL}/artifacts/agent/trajectory.json`]: {
        name: "agent/trajectory.json",
        kind: "agent-trajectory",
        media_type: "application/json",
        size_bytes: 120,
        modified_at: "2026-09-13T16:06:18Z",
        truncated: false,
        text: JSON.stringify({
          schema_version: "ATIF-v1.7",
          agent: { name: "grok-build" },
          steps: [{ step_id: 1, source: "agent", message: "the only step" }],
        }),
      },
    });
    vi.stubGlobal("fetch", single);
    const kept = await fetchRecordedTrajectory(TRIAL);
    expect(kept?.kind === "trajectory" && kept.trajectory.steps[0]?.message).toBe(
      "the only step",
    );
    expect(single).toHaveBeenCalledWith(
      expect.stringContaining("/artifacts/projected-transcript"),
      expect.anything(),
    );

    const structured = routed({
      [`/trials/${TRIAL}?grading_actions=false`]: { harbor_payload: null },
      [`/trials/${TRIAL}/artifacts/agent/trajectory.json`]: {
        name: "agent/trajectory.json",
        kind: "agent-trajectory",
        media_type: "application/json",
        size_bytes: 200,
        modified_at: "2026-09-13T16:06:18Z",
        truncated: false,
        text: JSON.stringify({
          schema_version: "ATIF-v1.7",
          agent: { name: "antigravity-cli" },
          steps: [
            { step_id: 1, source: "user", message: "do it" },
            { step_id: 2, source: "agent", message: "done" },
          ],
        }),
      },
    });
    vi.stubGlobal("fetch", structured);
    await fetchRecordedTrajectory(TRIAL);
    expect(structured).not.toHaveBeenCalledWith(
      expect.stringContaining("/artifacts/projected-transcript"),
      expect.anything(),
    );
  });

  it("prefers the re-folded projection over downloading an oversize trajectory", async () => {
    /* Harbor's goose ATIF is a single oversize agent step (181); the server
       re-derives folded steps from the raw transcript, and that must win
       over downloading and parsing the giant sealed document. */
    const fetchMock = vi.fn(async (url: string) => {
      const path = withoutPreviewFlag(url);
      const payloads: Record<string, unknown> = {
        [`/trials/${TRIAL}?grading_actions=false`]: { harbor_payload: null },
        [`/trials/${TRIAL}/artifacts/agent/trajectory.json`]: {
          name: "agent/trajectory.json",
          kind: "agent-trajectory",
          media_type: "application/json",
          size_bytes: 5_200_000,
          modified_at: "2026-09-05T00:00:00Z",
          truncated: false,
          text: '{"schema_version":"ATIF-v1.2","agent":{"name":"goose"},"steps":[{"step_id":1,"source":"agent","message":"the whole raw log"}]}',
        },
        [`/trials/${TRIAL}/artifacts/projected-transcript`]: {
          schema_version: "ATIF-v1.7-preview",
          agent: { name: "goose", version: "unknown", model_name: null, extra: {} },
          steps: [{ step_id: 1, source: "agent", message: "folded turn" }],
          session_id: "sealed-session",
          final_metrics: { total_steps: 1, total_cost_usd: 0.42 },
        },
      };
      if (!(path in payloads)) return new Response("null", { status: 404 });
      return new Response(JSON.stringify(payloads[path]), { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);

    const source = await fetchRecordedTrajectory(TRIAL);

    expect(source?.kind).toBe("trajectory");
    expect(source?.kind === "trajectory" && source.trajectory.steps[0]?.message).toBe(
      "folded turn",
    );
    // Sealed metadata (cost, session) stays authoritative beside the fold's steps.
    expect(source?.kind === "trajectory" && source.trajectory.final_metrics?.total_cost_usd).toBe(0.42);
    expect(source?.kind === "trajectory" && source.trajectory.session_id).toBe("sealed-session");
    expect(fetchMock).not.toHaveBeenCalledWith(
      expect.stringContaining("/download"),
      expect.anything(),
    );
  });

  it("reads a 20 MiB trajectory whole: every step arrives and no tail notice stands in", async () => {
    const steps = Array.from({ length: 40 }, (_, i) => ({
      step_id: i + 1,
      source: "agent",
      message: `step ${i} ${"y".repeat(512 * 1024)}`,
    }));
    const text = JSON.stringify({ schema_version: "ATIF-v1.7", agent: { name: "codex" }, steps });
    expect(text.length).toBeGreaterThan(20 * 1024 * 1024);
    vi.stubGlobal(
      "fetch",
      routed({
        [`/trials/${TRIAL}?grading_actions=false`]: { harbor_payload: null },
        [`/trials/${TRIAL}/artifacts/agent/trajectory.json`]: {
          name: "agent/trajectory.json",
          kind: "agent-trajectory",
          media_type: "application/json",
          size_bytes: text.length,
          modified_at: "2026-09-03T23:58:00Z",
          text,
        },
      }),
    );

    const source = await fetchRecordedTrajectory(TRIAL);

    expect(source?.kind).toBe("trajectory");
    expect(source?.trajectory.steps).toHaveLength(40);
    expect(source?.trajectory.steps[39]?.message).toBe(steps[39]?.message);
  });

  it("reads a projected transcript of any size, never refusing it", async () => {
    const message = "z".repeat(9 * 1024 * 1024);
    const fetchMock = vi.fn(async (url: string) => {
      const path = withoutPreviewFlag(url);
      if (path === `/trials/${TRIAL}?grading_actions=false`) return Response.json({ harbor_payload: null });
      if (path === `/trials/${TRIAL}/artifacts/agent/trajectory.json`) {
        return Response.json({
          name: "agent/trajectory.json",
          kind: "agent-trajectory",
          media_type: "application/json",
          size_bytes: 30_000_000,
          modified_at: null,
          text: '{"schema_version":"ATIF-v1.2","agent":{"name":"goose"},"steps":[{"step_id":1,"source":"agent","message":"raw"}]}',
        });
      }
      if (path === `/trials/${TRIAL}/artifacts/projected-transcript`) {
        return Response.json({
          schema_version: "ATIF-v1.7-preview",
          agent: { name: "goose" },
          steps: [{ step_id: 1, source: "agent", message }],
        });
      }
      return new Response("null", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    const source = await fetchRecordedTrajectory(TRIAL);

    expect(source?.trajectory.steps[0]?.message).toBe(message);
  });

  it("names a download the way the API's Content-Disposition does", async () => {
    const body = '{"schema_version":"ATIF-v1.7"}';
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(body, { status: 200 })),
    );

    const file = await fetchTrialTraceDownload(
      TRIAL,
      "agent/trajectory.json",
    );

    expect(file.filename).toBe(`${TRIAL}-agent-trajectory.json`);
    expect(await file.blob.text()).toBe(body);
    expect(vi.mocked(fetch).mock.calls[0]?.[0]).toContain(
      `/trials/${TRIAL}/artifacts/agent/trajectory.json/download`,
    );
    expect(vi.mocked(fetch).mock.calls[0]?.[1]).toEqual({ method: "GET" });
  });

  it("sanitizes unsafe and control characters from browser download names", () => {
    expect(traceDownloadName(TRIAL, "app/\nreport\u0000final.md")).toBe(
      `${TRIAL}-app-report-final.md`,
    );
    expect(traceDownloadName(TRIAL, "\n/")).toBe(`${TRIAL}-artifact`);
  });

  it("names the agent phase in a download, so a job-level file in both trees does not collide", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response("log\n")));

    const run = await fetchTrialFileDownload(TRIAL, "harbor.log");
    const agent = await fetchTrialFileDownload(TRIAL, "harbor.log", "agent");

    expect(run.filename).toBe(`${TRIAL}-harbor.log`);
    expect(agent.filename).toBe(`${TRIAL}-agent-phase-harbor.log`);
  });

  /** A failed download keeps the response status for the caller. */
  it("keeps the HTTP status on a failed download", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(null, { status: 404 })));

    await expect(
      fetchTrialFileDownload(TRIAL, "missing"),
    ).rejects.toMatchObject({ name: "ApiRequestError", status: 404 });
  });

  it("asks the archive route for the agent tree with phase=agent and names the archive for it", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response("gz")));

    const run = await fetchRunFolderDownload(TRIAL);
    const agent = await fetchRunFolderDownload(TRIAL, "agent");

    const urls = vi.mocked(fetch).mock.calls.map(([url]) => new URL(String(url), "http://test"));
    expect(urls.map((url) => [url.pathname.split("/").at(-1), url.searchParams.get("phase")])).toEqual([
      ["archive", null],
      ["archive", "agent"],
    ]);
    expect([run.filename, agent.filename]).toEqual([
      `${TRIAL}-run-folder.tar.gz`,
      `${TRIAL}-agent-phase-folder.tar.gz`,
    ]);
  });

  it("surfaces a refused download rather than saving an error page", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("nope", { status: 404 })),
    );

    await expect(
      fetchTrialTraceDownload(TRIAL, "agent/trajectory.json"),
    ).rejects.toThrow("HTTP 404");
  });

  it("preserves HTTP 402 status and actionable detail on paid trial downloads", async () => {
    const remedy =
      "The organization paying for this download has no prepaid credit left. Ask an owner to add credit in Settings → Usage, then retry.";
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(JSON.stringify({ detail: remedy }), {
            status: 402,
            headers: { "content-type": "application/json" },
          }),
      ),
    );

    const calls = [
      () => fetchTrialTraceDownload(TRIAL, "agent/trajectory.json"),
      () => fetchTrialOutputDownload(TRIAL, "artifacts/final.tar.gz", "app/answer.md"),
      () => fetchTrialFileDownload(TRIAL, "harbor.log"),
      () => fetchRunFolderDownload(TRIAL),
      () => fetchTrialAnalysisReport(TRIAL, "26af7554-ad7d-4141-b9bb-d31b12933aa0"),
    ];
    for (const run of calls) {
      await expect(run()).rejects.toMatchObject({
        name: "ApiRequestError",
        status: 402,
        message: remedy,
      });
    }
  });

  it("preserves HTTP 402 status and message on trial analysis launch refusal", async () => {
    const detail =
      "the organization this launch is billed to has no prepaid credit left; an owner must add credit in Settings → Usage before new work starts";
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(JSON.stringify({ detail }), {
            status: 402,
            headers: { "content-type": "application/json" },
          }),
      ),
    );
    await expect(startTrialAnalysis(TRIAL)).rejects.toMatchObject({
      name: "TrialAnalysisRefusedError",
      status: 402,
      message: detail,
    });
  });

  it("builds the verifier envelope from rewards plus the details trace", async () => {
    vi.stubGlobal(
      "fetch",
      routed({
        [`/trials/${TRIAL}/rewards`]: [
          { dimension: "reward", value: 0.5, status: "scored" },
          { dimension: "broken", value: null, status: "errored" },
        ],
        [`/trials/${TRIAL}`]: { exception_type: null },
        [`/trials/${TRIAL}/artifacts/verifier/reward-details.json`]: {
          name: "verifier/reward-details.json",
          kind: "reward-details",
          media_type: "application/json",
          size_bytes: 40,
          modified_at: "2026-08-26T22:20:00Z",
          truncated: false,
          text: JSON.stringify({ reward: { score: 0.5, criteria: [] } }),
        },
      }),
    );

    const verifier = await fetchTrialVerifier(TRIAL);

    // An errored dimension is not a zero, so it never enters the reward map.
    expect(verifier?.reward).toEqual({ reward: 0.5 });
    expect(verifier?.rewardDetails).toEqual({
      reward: { score: 0.5, criteria: [] },
    });
    expect(verifier?.exceptionType).toBeNull();
  });

  it("keeps a void team trial's report criteria that carry no id", async () => {
    // Trial 776de7ca's grading-details, trimmed: RewardKit writes `id` only when a criterion sets one.
    const criterion = (name: string, value: number) => ({ name, value, weight: 1 });
    vi.stubGlobal("fetch", routed({
      [`/trials/${TRIAL}/rewards`]: [{ dimension: "reward", value: null, status: "errored" }],
      [`/trials/${TRIAL}`]: { agent_name: "team-harness", exception_type: "AgentTimeoutError" },
      [`/trials/${TRIAL}/grading-details`]: { errors: [], evidence_invalid: true, details: {
        pongs: { score: 0.8, kind: "programmatic", criteria: [criterion("pongs", 0.8)] },
        startup: { score: 1, kind: "agent", criteria: [criterion("clean_startup", 1)] },
      } },
    }));

    const verifier = await fetchTrialVerifier(TRIAL);

    expect(verifier?.rewardDetails?.pongs.criteria?.map(({ id }) => id)).toEqual(["pongs"]);
    expect(verifier?.rewardDetails?.startup.criteria?.map(({ id }) => id)).toEqual(["clean_startup"]);
  });

  const detail = (value: number, name: string, id?: string) =>
    ({ score: value, kind: "programmatic", criteria: [{ name, value, weight: 1, ...(id ? { id } : {}) }] });
  const group = { kind: "group", score: 0.5, aggregation: "mean", components: [
    { name: "lint", weight: 1, detail: detail(0, "a") }, { name: "tests", weight: 1, detail: detail(1, "b") }] };
  const LONG = "n".repeat(8193);

  it.each([
    ["a list of groups", [group], ["a", "b"], 0.5, true],
    ["a plain list", [detail(0, "a"), detail(1, "b")], ["a", "b"], 0.5, true],
    // As on main: a list whose checks have ids takes its last item's score.
    ["a list with ids", [detail(0, "a", "a"), detail(1, "b", "b")], ["a", "b"], 1, false],
    ["one group", group, ["a", "b"], 0.5, true],
    ["a name the report read cuts to 8192 bytes", detail(0.5, LONG.slice(0, 8192)), [LONG], 0.5, true],
  ])("reads a dimension with stored rows past %s", async (_case, report, ids, score, agrees) => {
    const rows = ids.map((id) => ({ dimension: "d", criterion_id: id, criterion_name: id.slice(0, 8192),
      score: ({ a: 0, b: 1 } as Record<string, number>)[id] ?? 0.5, weight: 1, raw: null, reasoning: null, description: null, error: null,
      kind: "programmatic", judge_agent: null, judge_model: null }));
    vi.stubGlobal("fetch", routed({
      [`/trials/${TRIAL}/rewards`]: [{ dimension: "d", value: 0.5, status: "scored" }],
      [`/trials/${TRIAL}`]: { agent_name: "claude-code", criterion_results: rows },
      [`/trials/${TRIAL}/grading-details`]: { errors: [], evidence_invalid: false, details: { d: report } },
    }));

    const verifier = await fetchTrialVerifier(TRIAL);
    const [dimension] = deriveVerdict(verifier!.reward, verifier!.rewardDetails).dimensions;

    expect(dimension.criteria.map(({ id }) => id)).toEqual(ids);
    expect(dimension).toMatchObject({ score, agrees });
  });

  it.each([
    ["the owner", "verifier_not_scored", "grader did not score; its last output: reward: 0.84",
      "grader did not score; its last output: reward: 0.84"],
    ["another viewer", "verifier_not_scored", null, "The verifier did not score the run."],
    ["another viewer of an unnamed code", "judge_model_unsupported", null, null],
    ["a failure Harbor recorded no text for", "verifier_not_scored", "", "The verifier did not score the run."],
  ])("gives %s the recorded failure reason", async (_viewer, code, message, shown) => {
    vi.stubGlobal("fetch", routed({
      [`/trials/${TRIAL}/rewards`]: [{ dimension: "reward", value: null, status: "errored" }],
      [`/trials/${TRIAL}`]: {
        exception_type: "AgentTimeoutError",
        attempt_failure: { phase: "verifier", code, message, retryable: true },
      },
    }));
    expect((await fetchTrialVerifier(TRIAL))?.failureReason).toBe(shown);
  });

  describe("declared grading method", () => {
    const TASK = "6d357f35-ef22-4386-b8e6-5b221efad960";
    const REGRADE = "8d8e2862-2872-41e0-b4aa-b90ed7a027e9";
    const FLAG = "?include_declared_grading_type=true";
    const ROWS = [{ dimension: "reward", value: 0.12, status: "scored" }];

    /** Authorized detail as `fetchApiTrial` passes it through, with its regrade pointer. */
    function pointing(pointer: string | null, taskId: string | null = TASK) {
      return { ...trialDetail(TRIAL, { task_id: taskId }), grading_retry_trial_id: pointer };
    }

    /** Every path the verifier asked for, in order. */
    function asked(fetch: ReturnType<typeof routed>): string[] {
      return fetch.mock.calls.map(([url]) => withoutPreviewFlag(url));
    }

    it("reads the declaration with the trial's rewards and never asks for a task file", async () => {
      const fetch = routed({
        [`/trials/${TRIAL}/rewards`]: ROWS,
        [`/trials/${TRIAL}/rewards${FLAG}`]: { rewards: ROWS, declared_grading_type: "hybrid" },
        [`/trials/${TRIAL}`]: { task_id: TASK, exception_type: null },
      });
      vi.stubGlobal("fetch", fetch);
      const verifier = await fetchTrialVerifier(TRIAL);
      expect(verifier?.reward).toEqual({ reward: 0.12 });
      expect(verifier?.gradingType).toBe("hybrid");
      expect(asked(fetch)).toContain(`/trials/${TRIAL}/rewards${FLAG}`);
      expect(asked(fetch).filter((path) => path.startsWith("/tasks/"))).toEqual([]);
    });

    it("takes an old server's plain reward array as no declaration, without another read", async () => {
      const fetch = routed({
        // An old server ignores the query it does not know and answers its array.
        [`/trials/${TRIAL}/rewards${FLAG}`]: ROWS,
        [`/trials/${TRIAL}`]: { task_id: TASK, exception_type: null },
      });
      vi.stubGlobal("fetch", fetch);
      const verifier = await fetchTrialVerifier(TRIAL);
      expect(verifier?.reward).toEqual({ reward: 0.12 });
      expect(verifier?.gradingType).toBeNull();
      expect(asked(fetch).filter((path) => path.includes("/rewards"))).toEqual([`/trials/${TRIAL}/rewards${FLAG}`]);
    });

    it("keeps valid rewards when the declaration is not a string", async () => {
      vi.stubGlobal("fetch", routed({
        [`/trials/${TRIAL}/rewards${FLAG}`]: { rewards: ROWS, declared_grading_type: 42 },
        [`/trials/${TRIAL}`]: { task_id: TASK, exception_type: null },
      }));
      const verifier = await fetchTrialVerifier(TRIAL);
      expect(verifier?.reward).toEqual({ reward: 0.12 });
      expect(verifier?.gradingType).toBeNull();
    });

    it("keeps the declaration when the grading report cannot be read", async () => {
      vi.stubGlobal("fetch", routed({
        [`/trials/${TRIAL}/rewards${FLAG}`]: { rewards: ROWS, declared_grading_type: "llm_judge" },
        [`/trials/${TRIAL}`]: { task_id: TASK, exception_type: null },
        [`/trials/${TRIAL}/grading-details`]: new Response("unavailable", { status: 503 }),
      }));
      const verifier = await fetchTrialVerifier(TRIAL);
      expect(verifier?.detailsError).toBeTruthy();
      expect(verifier?.gradingType).toBe("llm_judge");
    });

    it("reads only the replacement's declaration when the detail in hand names it", async () => {
      const fetch = routed({
        [`/trials/${TRIAL}/rewards`]: ROWS,
        [`/trials/${REGRADE}/rewards${FLAG}`]: { rewards: [{ dimension: "reward", value: 1, status: "scored" }], declared_grading_type: "automated" },
        [`/trials/${REGRADE}`]: { task_id: TASK, exception_type: null, grading_retry_trial_id: null },
      });
      vi.stubGlobal("fetch", fetch);
      const detail = pointing(REGRADE);
      const verifier = await fetchTrialVerifier(TRIAL, true, detail);
      expect(verifier?.trialId).toBe(REGRADE);
      expect(verifier?.gradingType).toBe("automated");
      expect(asked(fetch).filter((path) => path.includes("/rewards"))).toEqual([
        `/trials/${TRIAL}/rewards`, `/trials/${REGRADE}/rewards${FLAG}`,
      ]);
    });

    it.each([
      ["readable", { rewards: ROWS, declared_grading_type: "hybrid" }, "hybrid"],
      ["refused", new Response("boom", { status: 500 }), null],
    ] as const)("reads the original's declaration once more when its replacement fails (%s)", async (_, second, expected) => {
      const fetch = routed({
        [`/trials/${TRIAL}/rewards`]: ROWS,
        [`/trials/${TRIAL}/rewards${FLAG}`]: second,
        [`/trials/${REGRADE}/rewards${FLAG}`]: new Response("boom", { status: 500 }),
      });
      vi.stubGlobal("fetch", fetch);
      const detail = pointing(REGRADE);
      const verifier = await fetchTrialVerifier(TRIAL, true, detail);
      expect(verifier?.trialId).toBe(TRIAL);
      expect(verifier?.reward).toEqual({ reward: 0.12 });
      expect(verifier?.gradingType).toBe(expected);
      expect(asked(fetch).filter((path) => path.startsWith(`/trials/${TRIAL}/rewards`))).toEqual([
        `/trials/${TRIAL}/rewards`, `/trials/${TRIAL}/rewards${FLAG}`,
      ]);
    });

    it("asks no second time for a failed replacement's original without a task", async () => {
      const fetch = routed({
        [`/trials/${TRIAL}/rewards`]: ROWS,
        [`/trials/${REGRADE}/rewards${FLAG}`]: new Response("boom", { status: 500 }),
      });
      vi.stubGlobal("fetch", fetch);
      const verifier = await fetchTrialVerifier(TRIAL, true, pointing(REGRADE, null));
      expect(verifier?.gradingType).toBeNull();
      expect(asked(fetch).filter((path) => path.startsWith(`/trials/${TRIAL}/rewards`))).toEqual([`/trials/${TRIAL}/rewards`]);
    });

    it("never repeats an opt-in made before the fetched detail named a failed replacement", async () => {
      const fetch = routed({
        [`/trials/${TRIAL}/rewards${FLAG}`]: { rewards: ROWS, declared_grading_type: "hybrid" },
        [`/trials/${TRIAL}`]: { task_id: TASK, exception_type: null, grading_retry_trial_id: REGRADE },
        [`/trials/${REGRADE}/rewards${FLAG}`]: new Response("boom", { status: 500 }),
      });
      vi.stubGlobal("fetch", fetch);
      const verifier = await fetchTrialVerifier(TRIAL);
      expect(verifier?.gradingType).toBe("hybrid");
      expect(asked(fetch).filter((path) => path.startsWith(`/trials/${TRIAL}/rewards`))).toEqual([`/trials/${TRIAL}/rewards${FLAG}`]);
    });

    it.each([
      ["absent", null],
      ["self", TRIAL],
      ["malformed", "not-a-trial"],
    ])("opts in at once when the detail in hand names no other replacement (%s)", async (_, pointer) => {
      const fetch = routed({
        [`/trials/${TRIAL}/rewards${FLAG}`]: { rewards: ROWS, declared_grading_type: "hybrid" },
      });
      vi.stubGlobal("fetch", fetch);
      const detail = pointing(pointer);
      const verifier = await fetchTrialVerifier(TRIAL, true, detail);
      expect(verifier?.trialId).toBe(TRIAL);
      expect(verifier?.gradingType).toBe("hybrid");
      expect(asked(fetch).filter((path) => path.includes("/rewards"))).toEqual([`/trials/${TRIAL}/rewards${FLAG}`]);
    });
  });

  it("shows a succeeded regrade's grading for the trial it regraded", async () => {
    const regrade = "8d8e2862-2872-41e0-b4aa-b90ed7a027e9";
    const job = "33e5168a-b0a0-4434-a517-d99bc2ebae91";
    // A later regrade still pending is the latest job; the grades are the older one's.
    const pending = "5d0c1b6e-1f0a-4f55-9f6c-2a7b1d3e9c40";
    vi.stubGlobal("fetch", routed({
      [`/trials/${TRIAL}/rewards`]: [
        { dimension: "reward", value: null, status: "errored" },
      ],
      [`/trials/${TRIAL}`]: {
        exception_type: null,
        grading_retry_job_id: pending,
        grading_retry_trial_id: regrade,
      },
      [`/trials/${regrade}/rewards`]: [
        { dimension: "reward", value: 0, status: "scored" },
        { dimension: "format", value: 1, status: "scored" },
      ],
      // A regrade's own detail names itself; that link is not followed again.
      [`/trials/${regrade}`]: {
        job_id: job,
        exception_type: null,
        grading_retry_job_id: pending,
        grading_retry_trial_id: null,
      },
    }));

    const verifier = await fetchTrialVerifier(TRIAL);

    expect(verifier?.trialId).toBe(regrade);
    expect(verifier?.reward).toEqual({ reward: 0, format: 1 });
    expect(verifier?.regrade).toEqual({ jobId: job });
  });

  it("keeps the regraded trial's result role on its regrade's grading", async () => {
    // A regrade job joins no run group, so only the regraded trial's read names the role.
    const regrade = "8d8e2862-2872-41e0-b4aa-b90ed7a027e9";
    const integrity = { machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 1, decided_count: 1 };
    vi.stubGlobal("fetch", routed({
      [`/trials/${TRIAL}/rewards`]: [{ dimension: "reward", value: 1, status: "scored" }],
      [`/trials/${TRIAL}`]: { exception_type: null, grading_retry_trial_id: regrade, human_preference: integrity },
      [`/trials/${regrade}/rewards`]: [{ dimension: "reward", value: 1, status: "scored" }],
      [`/trials/${regrade}`]: { exception_type: null, grading_retry_trial_id: null, human_preference: null },
    }));

    const verifier = await fetchTrialVerifier(TRIAL);

    expect(verifier?.trialId).toBe(regrade);
    expect(verifier?.machineResultRole).toBe("execution_integrity");
    expect(verifier?.reviewEnabled).toBe(true);
  });

  it("says whether a review round can still show the trial's output", async () => {
    // Production trial 508ca2f3: preparation ruled its run out, so its read is closed.
    const closed = { machine_result_role: "execution_integrity", review_enabled: false, preferred_count: 0, decided_count: 0 };
    vi.stubGlobal("fetch", routed({
      [`/trials/${TRIAL}/rewards`]: [{ dimension: "reward", value: 0, status: "scored" }],
      [`/trials/${TRIAL}`]: { exception_type: null, grading_retry_trial_id: null, human_preference: closed },
    }));

    const verifier = await fetchTrialVerifier(TRIAL);

    expect(verifier?.machineResultRole).toBe("execution_integrity");
    expect(verifier?.reviewEnabled).toBe(false);
  });

  it("keeps the original's grading when its regrade cannot be read", async () => {
    const regrade = "8d8e2862-2872-41e0-b4aa-b90ed7a027e9";
    vi.stubGlobal("fetch", routed({
      [`/trials/${TRIAL}/rewards`]: [{ dimension: "reward", value: 0.25, status: "scored" }],
      [`/trials/${TRIAL}`]: { exception_type: null, grading_retry_trial_id: regrade },
      [`/trials/${regrade}/rewards`]: new Response("boom", { status: 500 }),
    }));

    const verifier = await fetchTrialVerifier(TRIAL);

    expect(verifier?.trialId).toBe(TRIAL);
    expect(verifier?.reward).toEqual({ reward: 0.25 });
    expect(verifier?.regrade).toBeUndefined();
    expect(verifier?.detailsError).toBe("Grading details could not be loaded. Refresh to retry.");
  });

  it("reports a void trial as a null reward with its exception type", async () => {
    vi.stubGlobal(
      "fetch",
      routed({
        [`/trials/${TRIAL}/rewards`]: [
          { dimension: "reward", value: null, status: "errored" },
        ],
        [`/trials/${TRIAL}`]: { exception_type: "VerifierError" },
      }),
    );

    const verifier = await fetchTrialVerifier(TRIAL);

    // `null`, not `{}`: the panel prints "—" for a void trial and a zero bar
    // for a graded one, and an empty map would make it print the zero.
    expect(verifier?.reward).toBeNull();
    expect(verifier?.exceptionType).toBe("VerifierError");
  });


  it("reads native reports even without indexed criteria", async () => {
    const details = { reward: { score: 1, criteria: [{ id: "city", name: "city", value: 1, weight: 1, description: "States RMS is 1.00", reasoning: "The table states 1.00." }] } };
    vi.stubGlobal("fetch", routed({
      [`/trials/${TRIAL}/rewards`]: [{ dimension: "reward", value: 1, status: "scored" }],
      [`/trials/${TRIAL}`]: { exception_type: null, criterion_results: [] },
      [`/trials/${TRIAL}/grading-details`]: { details, errors: [], evidence_invalid: true },
    }));
    const result = await fetchTrialVerifier(TRIAL);
    expect(result?.rewardDetails).toEqual(details);
    expect(result?.evidenceInvalid).toBe(true);
    expect(result?.reward).toEqual({ reward: 1 });
  });

  it("keeps the score visible during a report read failure", async () => {
    vi.stubGlobal("fetch", routed({
      [`/trials/${TRIAL}/rewards`]: [{ dimension: "reward", value: 1, status: "scored" }],
      [`/trials/${TRIAL}`]: { exception_type: null },
      [`/trials/${TRIAL}/grading-details`]: new Response("unavailable", { status: 503 }),
    }));
    const result = await fetchTrialVerifier(TRIAL);
    expect(result?.reward).toEqual({ reward: 1 });
    expect(result?.detailsError).toBeTruthy();
  });
});

it.each(["detail", "artifact", "projection", "refold"])("aborts a pending %s trajectory read without starting a fallback", async (stage) => {
  const controller = new AbortController();
  const pending: { reject?: (reason: unknown) => void } = {};
  const trajectory = { schema_version: "ATIF-v1.7", agent: { name: "goose" }, steps: [{ step_id: 1, source: "agent" }] };
  const fetcher = vi.fn((url: string, init?: RequestInit): Promise<Response> => {
    const path = url.split("/artifacts/")[1];
    const current = !path ? "detail" : path === "projected-transcript" ? "projection" : "artifact";
    if (current === (stage === "refold" ? "projection" : stage)) return new Promise((_resolve, reject) => {
      pending.reject = reject;
      init?.signal?.addEventListener("abort", () => reject(init.signal!.reason), { once: true });
    });
    if (current === "projection") return Promise.resolve(new Response("", { status: 404 }));
    return Promise.resolve(new Response(JSON.stringify(current === "detail" ? {
      harbor_payload: stage === "refold" ? { trajectory } : null,
    } : { name: "agent/trajectory.json", kind: "agent-trajectory", media_type: "application/json",
      size_bytes: 5000000, modified_at: null, text: JSON.stringify(trajectory) }), { status: 200 }));
  });
  vi.stubGlobal("fetch", fetcher);
  const result = fetchRecordedTrajectory("trial", controller.signal).catch((error) => error);
  try {
    await vi.waitFor(() => expect(pending.reject).toBeDefined());
    const calls = fetcher.mock.calls.length;
    expect(fetcher.mock.calls[calls - 1][1]?.signal).toBe(controller.signal);
    controller.abort();
    expect(await result).toBe(controller.signal.reason);
    expect(fetcher).toHaveBeenCalledTimes(calls);
  } finally {
    controller.abort();
    pending.reject?.(controller.signal.reason);
    await result;
  }
});

describe("empty trajectory preview opt-in", () => {
  const TRIAL = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
  const SCOPES = ["agent/trajectory.json", "agent/root-trajectory.json", "steps/security/agent/trajectory.json"];
  /** The opted-in preview URL of one trajectory scope. */
  const previewUrl = (name: string) => `${API_BASE}/trials/${TRIAL}/artifacts/${name}?empty_if_unavailable=true`;

  /** Stub `fetch` to answer every request with *response* and return the mock. */
  function stub(response: () => Response) {
    const fetchMock = vi.fn<(url: string) => Promise<Response>>(async () => response());
    vi.stubGlobal("fetch", fetchMock);
    return fetchMock;
  }

  it.each(SCOPES)("reads a 204 as no preview, without parsing a body (%s)", async (name) => {
    const fetchMock = stub(() => new Response(null, { status: 204 }));

    await expect(fetchTrialTrace(TRIAL, name)).resolves.toBeNull();

    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([previewUrl(name)]);
  });

  it.each(SCOPES)("hands a recorded read the same null for a 204 with one request (%s)", async (name) => {
    const fetchMock = stub(() => new Response(null, { status: 204 }));

    await expect(fetchRecordedTrajectory(TRIAL, undefined, name, { hasEmbeddedTrajectory: false })).resolves.toBeNull();

    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([previewUrl(name)]);
  });

  it("still reads an older server's 404 as no preview", async () => {
    const fetchMock = stub(() => new Response("null", { status: 404 }));

    await expect(fetchTrialTrace(TRIAL, SCOPES[0] as string)).resolves.toBeNull();

    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("keeps a server error an error", async () => {
    const fetchMock = stub(() => new Response("down", { status: 503 }));

    await expect(fetchTrialTrace(TRIAL, SCOPES[0] as string)).rejects.toMatchObject({
      name: "ApiRequestError",
      status: 503,
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("leaves the listing and the download without the opt-in", async () => {
    const fetchMock = stub(() => Response.json([]));
    await fetchTrialTraces(TRIAL);
    fetchMock.mockImplementation(async () => new Response("x", { status: 200 }));
    await fetchTrialTraceDownload(TRIAL, SCOPES[0] as string);

    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      `${API_BASE}/trials/${TRIAL}/artifacts`,
      `${API_BASE}/trials/${TRIAL}/artifacts/${SCOPES[0]}/download`,
    ]);
  });
});

it("keeps the server's refusal on a listed output and on an archive member", async () => {
  const row = { name: "artifacts/out.tar", media_type: "application/x-tar", size_bytes: 9, truncated: false };
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json([
        { ...row, kind: "output-archive", members: [{ name: "big.log", media_type: "text/plain", size_bytes: 9, downloadable: false }] },
        { ...row, name: "artifacts/huge.csv", kind: "output-file", downloadable: false },
      ]),
    ),
  );

  const [archive, file] = await fetchTrialTraces("36af7554-ad7d-4141-b9bb-d31b12933aa0");

  expect(archive!.members![0]!.downloadable).toBe(false);
  expect(file!.downloadable).toBe(false);
});

it("keeps that a listed output has no preview", async () => {
  const row = { kind: "output-file", media_type: "text/plain", size_bytes: 9, truncated: false };
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json([
        { ...row, name: "artifacts/big.log", previewable: false },
        { ...row, name: "artifacts/small.log", previewable: true },
      ]),
    ),
  );

  const [big, small] = await fetchTrialTraces("36af7554-ad7d-4141-b9bb-d31b12933aa0");

  expect(big!.previewable).toBe(false);
  expect(small!.previewable).toBeUndefined();
});
