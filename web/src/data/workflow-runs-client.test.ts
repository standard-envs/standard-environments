import { afterEach, describe, expect, it, vi } from "vitest";

import { DatasetRequestError } from "@/data/dataset-client";
import { liveSubject } from "@/lib/live-events";

import { apiUrl } from "./test-support";
import {
  deleteWorkflowLane,
  endWorkflowRun,
  fetchWorkflowLanes,
  fetchWorkflowRun,
  fetchWorkflowRuns,
  linkWorkflowRepository,
  safeSourceUrl,
  streamWorkflowSession,
  unlinkWorkflowRepository,
  WorkflowStreamError,
  type WorkflowSessionStreamEvent,
} from "./workflow-runs-client";
import {
  LEAD_SESSION_ID,
  makeAgent,
  makeRun,
  makeSession,
  makeStep,
  openableSse,
  RUN_ID,
  sseFrame,
  WORKFLOW_ID,
} from "./workflow-runs.test-support";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("workflow run client", () => {
  it.each([2, 2 ** 53])("keeps %s outcomes and seat counts in list responses", async (outcome) => {
    const counts = { outcome, round: 4, finding: 1, reopen: 0, regression: 0, mistake: 0, wrong: 0 };
    const outcomes = { counts, seats: [{ ...counts, seat: "dev", models: ["m"], pr_rounds: 4 }] };
    const runs = [{ ...makeRun(), outcomes }];
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ runs })));
    expect((await fetchWorkflowRuns(WORKFLOW_ID))[0]?.outcomes).toEqual(outcomes);
  });

  it("reads a run list that omits estimated_cost_usd as having no cost", async () => {
    const run: Record<string, unknown> = { ...makeRun() };
    delete run.estimated_cost_usd;
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ runs: [run] }, { status: 200 })));
    const runs = await fetchWorkflowRuns(WORKFLOW_ID);
    expect(runs[0]?.estimated_cost_usd).toBeNull();
  });

  it("parses priced_sessions, total_sessions, and agents on run list, lanes, and detail while tolerating older payloads", async () => {
    const agent = makeAgent();
    const detail = makeRun({
      estimated_cost_usd: 0.04,
      session_count: 3,
      total_sessions: 3,
      priced_sessions: 2,
      agents: [agent],
    });
    const listRow: Record<string, unknown> = { ...detail };
    delete listRow.sessions;
    delete listRow.agents;
    const legacyDetail: Record<string, unknown> = { ...makeRun() };
    delete legacyDetail.total_sessions;
    delete legacyDetail.priced_sessions;
    delete legacyDetail.agents;

    const fetchMock = vi.fn<(url: string) => Promise<Response>>()
      .mockResolvedValueOnce(Response.json({ runs: [listRow] }, { status: 200 }))
      .mockResolvedValueOnce(Response.json({ lanes: [{ name: "default", runs: 1, newest: listRow, has_open_run: true }] }, { status: 200 }))
      .mockResolvedValueOnce(Response.json(detail, { status: 200 }))
      .mockResolvedValueOnce(Response.json(legacyDetail, { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);

    const [listed] = await fetchWorkflowRuns(WORKFLOW_ID);
    expect(listed?.priced_sessions).toBe(2);
    expect(listed?.total_sessions).toBe(3);

    const [lane] = await fetchWorkflowLanes(WORKFLOW_ID);
    expect(lane?.newest.priced_sessions).toBe(2);
    expect(lane?.newest.total_sessions).toBe(3);

    const parsed = await fetchWorkflowRun(WORKFLOW_ID, RUN_ID);
    expect(parsed.priced_sessions).toBe(2);
    expect(parsed.total_sessions).toBe(3);
    expect(parsed.agents).toEqual([agent]);

    const legacy = await fetchWorkflowRun(WORKFLOW_ID, RUN_ID);
    expect(legacy.priced_sessions).toBeUndefined();
    expect(legacy.total_sessions).toBeUndefined();
    expect(legacy.agents).toBeUndefined();
  });

  it("parses optional live metrics on run detail and agents including integers above MAX_SAFE_INTEGER", async () => {
    const huge = 1e20;
    const metrics = {
      measured_sessions: 2,
      total_sessions: 3,
      measures: {
        model_calls: { value: 13, source: "live session steps", covered: 13, eligible: 13 },
        net_tokens: { value: huge, source: "live session steps", covered: huge, eligible: huge },
        cache_hit_rate: { value: 0.7, source: "live session steps", covered: 10, eligible: 13 },
        tool_calls: { value: 15, source: "live session steps", covered: 15, eligible: 15 },
        tool_errors: { value: null, source: "live session steps", covered: 0, eligible: 15 },
      },
    };
    const detail = makeRun({
      metrics,
      agents: [makeAgent({ metrics }), makeAgent({ label: "legacy", seat: "legacy" })],
    });
    const badFractionalCoverage = {
      ...detail,
      metrics: {
        ...metrics,
        measures: {
          ...metrics.measures,
          model_calls: { value: 1, source: "live session steps", covered: 1.5, eligible: 2 },
        },
      },
    };

    const fetchMock = vi.fn<(url: string) => Promise<Response>>()
      .mockResolvedValueOnce(Response.json(detail, { status: 200 }))
      .mockResolvedValueOnce(Response.json(badFractionalCoverage, { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);

    const parsed = await fetchWorkflowRun(WORKFLOW_ID, RUN_ID);
    expect(parsed.metrics).toEqual(metrics);
    expect(parsed.agents?.[0]?.metrics).toEqual(metrics);
    expect(parsed.agents?.[1]?.metrics).toBeUndefined();

    await expect(fetchWorkflowRun(WORKFLOW_ID, RUN_ID)).rejects.toThrow();
  });

  // Next supports Safari 16.4 and Chrome 111, which have no URLSearchParams.size.
  it.each([true, false])("asks for the next page of runs with its cursor (URLSearchParams.size: %s)", /** Asks for the next page with its cursor whether or not URLSearchParams.size exists. */ async (sized) => {
    const size = Object.getOwnPropertyDescriptor(URLSearchParams.prototype, "size")!;
    if (!sized) Reflect.deleteProperty(URLSearchParams.prototype, "size");
    try {
      const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>(/** Answers an empty run page. */ async () => Response.json({ runs: [] }, { status: 200 }));
      vi.stubGlobal("fetch", fetchMock);
      await fetchWorkflowRuns(WORKFLOW_ID, "cursor-1");
      expect(fetchMock.mock.calls[0]?.[0]).toBe(apiUrl(`/workflows/${WORKFLOW_ID}/runs?before=cursor-1`));
    } finally {
      Object.defineProperty(URLSearchParams.prototype, "size", size);
    }
  });

  it("passes lane and before query parameters when listing runs for one lane", async () => {
    const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>(
      async () => Response.json({ runs: [] }, { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);
    await fetchWorkflowRuns(WORKFLOW_ID, "cursor-1", undefined, "control/plane team");
    expect(fetchMock).toHaveBeenCalledWith(
      apiUrl(`/workflows/${WORKFLOW_ID}/runs?before=cursor-1&lane=control%2Fplane+team`),
      { method: "GET", signal: undefined },
    );
  });

  it("parses optional gateway_cost and helper marker on runs and sessions", async () => {
    const run = makeRun({
      gateway_cost: {
        cost_usd: 2.4,
        cost_usd_known: 2,
        call_count: 3,
        unmatched_session_count: 1,
        unmatched_estimated_cost_usd: 0.5,
      },
      sessions: [
        makeSession({
          gateway_cost: { cost_usd: 2.4, cost_usd_known: 2, call_count: 3 },
        }),
        makeSession({
          session_id: "44444444-4444-4444-8444-444444444444",
          parent_session_id: LEAD_SESSION_ID,
          gateway_cost_included_in_parent: true,
        }),
      ],
    });
    vi.stubGlobal("fetch", vi.fn(async () => Response.json(run, { status: 200 })));
    const parsed = await fetchWorkflowRun(WORKFLOW_ID, RUN_ID);
    expect(parsed.gateway_cost).toEqual(run.gateway_cost);
    expect(parsed.sessions[0]?.gateway_cost).toEqual(run.sessions[0]?.gateway_cost);
    expect(parsed.sessions[1]?.gateway_cost_included_in_parent).toBe(true);
  });

  it("parses a contract-shaped run response and builds the trace_run subject", async () => {
    const run = makeRun({
      sessions: [
        makeSession({
          parent_session_id: null,
          parent_cli_session_id: "cli-missing-parent",
        }),
      ],
    });
    const fetchMock = vi.fn(async () => Response.json(run, { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);

    const parsed = await fetchWorkflowRun(WORKFLOW_ID, RUN_ID);

    expect(fetchMock).toHaveBeenCalledWith(
      apiUrl(`/workflows/${WORKFLOW_ID}/runs/${RUN_ID}`),
      { method: "GET", signal: undefined },
    );
    expect(parsed).toEqual(run);
    expect(liveSubject.traceRun(RUN_ID)).toBe(`trace_run:${RUN_ID}`);
    expect(liveSubject.traceRun(null)).toBeNull();
  });

  it("throws DatasetRequestError(404) when a run is missing or unauthorized", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json({ detail: "Not found" }, { status: 404 })),
    );

    await expect(fetchWorkflowRun(WORKFLOW_ID, RUN_ID)).rejects.toEqual(
      expect.objectContaining({
        name: "DatasetRequestError",
        status: 404,
      }),
    );
    await expect(fetchWorkflowRun(WORKFLOW_ID, RUN_ID)).rejects.toBeInstanceOf(
      DatasetRequestError,
    );
  });

  it("rejects malformed run payloads", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json({ run_id: RUN_ID }, { status: 200 })),
    );

    await expect(fetchWorkflowRun(WORKFLOW_ID, RUN_ID)).rejects.toThrow();
  });

  it("reads each lane with its count, newest run, and open-run flag", async () => {
    const newest: Record<string, unknown> = { ...makeRun() };
    delete newest.sessions;
    const lanes = [{ name: "default", runs: 3, newest, has_open_run: true }];
    const fetchMock = vi.fn(async () => Response.json({ lanes }, { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);

    await expect(fetchWorkflowLanes(WORKFLOW_ID)).resolves.toEqual(lanes);
    expect(fetchMock).toHaveBeenCalledWith(apiUrl(`/workflows/${WORKFLOW_ID}/lanes`), {
      method: "GET",
      signal: undefined,
    });

    fetchMock.mockResolvedValue(
      Response.json({ lanes: [{ name: "default", runs: 3, newest }] }, { status: 200 }),
    );
    await expect(fetchWorkflowLanes(WORKFLOW_ID)).rejects.toThrow();

    fetchMock.mockResolvedValue(Response.json({ detail: "Workflow not found" }, { status: 404 }));
    await expect(fetchWorkflowLanes(WORKFLOW_ID)).rejects.toMatchObject({
      name: "DatasetRequestError",
      status: 404,
    });
  });

  it("ends a run with the version 1 run-ended event and parses the receipt", async () => {
    const receipt = {
      run_id: RUN_ID,
      ended_at: "2026-12-22T01:00:00Z",
      event_id: "66666666-6666-4666-8666-666666666666",
    };
    const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>(
      async () => Response.json(receipt, { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(endWorkflowRun(WORKFLOW_ID, "control plane%20team", "nightly")).resolves.toEqual({
      run_id: RUN_ID,
      ended_at: "2026-12-22T01:00:00Z",
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe(apiUrl(`/workflows/${WORKFLOW_ID}/end`));
    expect(init?.method).toBe("POST");
    expect(init?.headers).toEqual({ "Content-Type": "application/json" });
    expect(JSON.parse(String(init?.body))).toEqual({
      type: "workflow.run.ended",
      version: 1,
      lane: "control plane%20team",
      run: "nightly",
    });

    fetchMock.mockResolvedValueOnce(
      Response.json(
        {
          run_id: RUN_ID,
          ended_at: "2026-12-22T01:00:00Z",
          event_id: "77777777-7777-4777-8777-777777777777",
        },
        { status: 200 },
      ),
    );
    await expect(endWorkflowRun(WORKFLOW_ID, "default", "nightly")).resolves.toEqual({
      run_id: RUN_ID,
      ended_at: "2026-12-22T01:00:00Z",
    });
    expect(JSON.parse(String(fetchMock.mock.calls[1]?.[1]?.body))).toEqual({
      type: "workflow.run.ended",
      version: 1,
      lane: "default",
      run: "nightly",
    });
  });

  it("raises DatasetRequestError 404 on plain non-owner and structured unknown_run refusals", async () => {
    const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>()
      .mockResolvedValueOnce(Response.json({ detail: "Run not found" }, { status: 404 }))
      .mockResolvedValueOnce(
        Response.json(
          {
            detail: {
              code: "unknown_run",
              message: "this workflow has no run of that name in that lane",
            },
          },
          { status: 404 },
        ),
      );
    vi.stubGlobal("fetch", fetchMock);

    await expect(endWorkflowRun(WORKFLOW_ID, "mac", "nightly")).rejects.toMatchObject({
      name: "DatasetRequestError",
      status: 404,
      message: "Run not found",
    });
    await expect(endWorkflowRun(WORKFLOW_ID, "mac", "missing")).rejects.toMatchObject({
      name: "DatasetRequestError",
      status: 404,
      message: "Workflow run request failed with HTTP 404",
    });
  });

  it("allows only http and https source URLs", () => {
    expect(safeSourceUrl("https://example.com/run")).toBe("https://example.com/run");
    expect(safeSourceUrl("http://localhost:3000/run")).toBe("http://localhost:3000/run");
    expect(safeSourceUrl("javascript:alert(1)")).toBeNull();
    expect(safeSourceUrl("data:text/html,hi")).toBeNull();
    expect(safeSourceUrl("not-a-url")).toBeNull();
    expect(safeSourceUrl(null)).toBeNull();
  });
});

describe("workflow repository link client", () => {
  const SOURCE_ID = "50000000-0000-4000-8000-000000000101";

  it("keeps original workflow-wide PUT and DELETE URLs and request bodies when lane is omitted", async () => {
    const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>()
      .mockResolvedValueOnce(Response.json({ full_name: "acme/wf", folder: "skills" }, { status: 200 }))
      .mockResolvedValueOnce(new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetchMock);

    await linkWorkflowRepository(WORKFLOW_ID, SOURCE_ID, "skills");
    await unlinkWorkflowRepository(WORKFLOW_ID);

    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      apiUrl(`/workflows/${WORKFLOW_ID}/repository`),
      {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source_id: SOURCE_ID, folder: "skills" }),
      },
    );
    expect(fetchMock).toHaveBeenNthCalledWith(
      2,
      apiUrl(`/workflows/${WORKFLOW_ID}/repository`),
      { method: "DELETE" },
    );
  });

  it("sends an accepted trimmed lane without a slash on both PUT and DELETE", async () => {
    const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>()
      .mockResolvedValueOnce(Response.json({ full_name: "acme/alpha", folder: "skills" }, { status: 200 }))
      .mockResolvedValueOnce(new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetchMock);

    await linkWorkflowRepository(WORKFLOW_ID, SOURCE_ID, "skills", "  nightly-build  ");
    await unlinkWorkflowRepository(WORKFLOW_ID, "  nightly-build  ");

    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      apiUrl(`/workflows/${WORKFLOW_ID}/repository?lane=nightly-build`),
      {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source_id: SOURCE_ID, folder: "skills" }),
      },
    );
    expect(fetchMock).toHaveBeenNthCalledWith(
      2,
      apiUrl(`/workflows/${WORKFLOW_ID}/repository?lane=nightly-build`),
      { method: "DELETE" },
    );
  });

  it("trims Python-equivalent edge whitespace and percent-encodes lane characters independently of server validation", async () => {
    const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>()
      .mockResolvedValueOnce(Response.json({ detail: "Invalid lane" }, { status: 422 }))
      .mockResolvedValueOnce(new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      linkWorkflowRepository(WORKFLOW_ID, SOURCE_ID, "", "\u001f control/plane+team%20 \u001c"),
    ).rejects.toMatchObject({
      name: "DatasetRequestError",
      status: 422,
      message: "Invalid lane",
    });
    await unlinkWorkflowRepository(WORKFLOW_ID, " control/plane+team%20 ");

    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      apiUrl(`/workflows/${WORKFLOW_ID}/repository?lane=control%2Fplane%2Bteam%2520`),
      {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source_id: SOURCE_ID, folder: "" }),
      },
    );
    expect(fetchMock).toHaveBeenNthCalledWith(
      2,
      apiUrl(`/workflows/${WORKFLOW_ID}/repository?lane=control%2Fplane%2Bteam%2520`),
      { method: "DELETE" },
    );
  });

  it.each(["", "   ", "\t\n\u001f\u001c"])(
    "refuses blank lane %j locally on both PUT and DELETE without calling fetch",
    async (blankLane) => {
      const fetchMock = vi.fn();
      vi.stubGlobal("fetch", fetchMock);

      await expect(
        linkWorkflowRepository(WORKFLOW_ID, SOURCE_ID, "skills", blankLane),
      ).rejects.toThrow("Lane must not be empty.");
      await expect(unlinkWorkflowRepository(WORKFLOW_ID, blankLane)).rejects.toThrow(
        "Lane must not be empty.",
      );
      expect(fetchMock).not.toHaveBeenCalled();
    },
  );

  it("propagates DatasetRequestError status and detail on 401, 403, 404, and non-JSON failures", async () => {
    const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>()
      .mockResolvedValueOnce(Response.json({ detail: "Sign in required" }, { status: 401 }))
      .mockResolvedValueOnce(Response.json({ detail: "Forbidden" }, { status: 403 }))
      .mockResolvedValueOnce(Response.json({ detail: "Workflow not found" }, { status: 404 }))
      .mockResolvedValueOnce(new Response("upstream unavailable", { status: 503 }));
    vi.stubGlobal("fetch", fetchMock);

    await expect(linkWorkflowRepository(WORKFLOW_ID, SOURCE_ID, "", "nightly")).rejects.toMatchObject({
      name: "DatasetRequestError",
      status: 401,
      message: "Sign in required",
    });
    await expect(unlinkWorkflowRepository(WORKFLOW_ID, "nightly")).rejects.toMatchObject({
      name: "DatasetRequestError",
      status: 403,
      message: "Forbidden",
    });
    await expect(linkWorkflowRepository(WORKFLOW_ID, SOURCE_ID, "", "nightly")).rejects.toMatchObject({
      name: "DatasetRequestError",
      status: 404,
      message: "Workflow not found",
    });
    await expect(unlinkWorkflowRepository(WORKFLOW_ID, "nightly")).rejects.toMatchObject({
      name: "DatasetRequestError",
      status: 503,
      message: "Repository request failed with HTTP 503",
    });
  });
});

describe("workflow lane delete client", () => {
  it("deletes one lane with its percent-encoded name", async () => {
    const fetchMock = vi.fn(async () => new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetchMock);

    await expect(deleteWorkflowLane(WORKFLOW_ID, "control/plane team%20")).resolves.toBeUndefined();
    expect(fetchMock).toHaveBeenCalledWith(
      apiUrl(`/workflows/${WORKFLOW_ID}/lanes?lane=control%2Fplane%20team%2520`),
      { method: "DELETE" },
    );
  });

  it("propagates DatasetRequestError status and detail when lane deletion is refused", async () => {
    const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>()
      .mockResolvedValueOnce(Response.json(
        { detail: "This lane is being deleted. Try again once cleanup finishes." },
        { status: 409 },
      ))
      .mockResolvedValueOnce(new Response("upstream unavailable", { status: 503 }));
    vi.stubGlobal("fetch", fetchMock);

    await expect(deleteWorkflowLane(WORKFLOW_ID, "nightly")).rejects.toMatchObject({
      name: "DatasetRequestError",
      status: 409,
      message: "This lane is being deleted. Try again once cleanup finishes.",
    });
    await expect(deleteWorkflowLane(WORKFLOW_ID, "nightly")).rejects.toMatchObject({
      name: "DatasetRequestError",
      status: 503,
      message: "Workflow lane deletion failed with HTTP 503",
    });
  });
});

describe("streamWorkflowSession", () => {
  it("sends Last-Event-ID, emits state/step, ignores reset, and stays open after end", async () => {
    const sse = openableSse();
    const fetchMock = vi.fn(async () => sse.response);
    vi.stubGlobal("fetch", fetchMock);

    const events: WorkflowSessionStreamEvent[] = [];
    const streaming = streamWorkflowSession(
      WORKFLOW_ID,
      LEAD_SESSION_ID,
      (event) => {
        events.push(event);
      },
      undefined,
      1,
    );

    const endedSession = makeSession({ ended_at: "2026-12-22T00:05:00Z", step_count: 3 });
    sse.push(sseFrame("state", endedSession));
    sse.push(sseFrame("reset", {}));
    sse.push(sseFrame("restarted", {}));
    sse.push(sseFrame("step", makeStep(2, "late step after end"), 2));

    await vi.waitFor(() => expect(events).toHaveLength(2));
    expect(fetchMock).toHaveBeenCalledWith(
      apiUrl(`/workflows/${WORKFLOW_ID}/sessions/${LEAD_SESSION_ID}/stream`),
      {
        method: "GET",
        headers: { Accept: "text/event-stream", "Last-Event-ID": "1" },
        signal: undefined,
      },
    );
    expect(events[0]).toEqual({ type: "state", data: endedSession });
    expect(events[1]).toEqual({
      type: "step",
      id: 2,
      data: makeStep(2, "late step after end"),
    });

    // Closing without error is treated as a retryable disconnect.
    sse.close();
    await expect(streaming).rejects.toMatchObject({
      name: "WorkflowStreamError",
      retryable: true,
    });
  });

  it("classifies 503 as retryable and 404/403 as non-retryable", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(null, { status: 503 })));
    await expect(
      streamWorkflowSession(WORKFLOW_ID, LEAD_SESSION_ID, () => undefined),
    ).rejects.toMatchObject({
      status: 503,
      retryable: true,
    });

    vi.stubGlobal("fetch", vi.fn(async () => new Response(null, { status: 404 })));
    await expect(
      streamWorkflowSession(WORKFLOW_ID, LEAD_SESSION_ID, () => undefined),
    ).rejects.toBeInstanceOf(WorkflowStreamError);
    await expect(
      streamWorkflowSession(WORKFLOW_ID, LEAD_SESSION_ID, () => undefined),
    ).rejects.toMatchObject({
      status: 404,
      retryable: false,
    });

    vi.stubGlobal("fetch", vi.fn(async () => new Response(null, { status: 403 })));
    await expect(
      streamWorkflowSession(WORKFLOW_ID, LEAD_SESSION_ID, () => undefined),
    ).rejects.toMatchObject({
      status: 403,
      retryable: false,
    });
  });

  it("rejects out-of-order step ids as a non-retryable protocol error", async () => {
    const sse = openableSse();
    vi.stubGlobal("fetch", vi.fn(async () => sse.response));
    const streaming = streamWorkflowSession(
      WORKFLOW_ID,
      LEAD_SESSION_ID,
      () => undefined,
      undefined,
      3,
    );
    sse.push(sseFrame("step", makeStep(2, "stale"), 2));

    await expect(streaming).rejects.toMatchObject({
      name: "WorkflowStreamError",
      retryable: false,
    });
  });

  it("propagates consumer callback errors instead of masking them as protocol errors", async () => {
    const sse = openableSse();
    const boom = new TypeError("consumer failed");
    vi.stubGlobal("fetch", vi.fn(async () => sse.response));

    const streaming = streamWorkflowSession(WORKFLOW_ID, LEAD_SESSION_ID, () => {
      throw boom;
    });
    sse.push(sseFrame("state", makeSession()));

    await expect(streaming).rejects.toBe(boom);
  });

  it("produces strictly increasing timestamps across multi-digit step ids in makeStep", () => {
    const t9 = Date.parse(makeStep(9, "nine").timestamp!);
    const t10 = Date.parse(makeStep(10, "ten").timestamp!);
    const t11 = Date.parse(makeStep(11, "eleven").timestamp!);
    expect(t9).toBeLessThan(t10);
    expect(t10).toBeLessThan(t11);
  });
});
