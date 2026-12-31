import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useEffect } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import {
  LEAD_SESSION_ID,
  makeAgent,
  makeRun,
  makeSession,
  makeStep,
  openableSse,
  OTHER_SESSION_ID,
  RUN_ID,
  sseFrame,
  SUB_SESSION_ID,
  WORKFLOW_ID,
} from "@/data/workflow-runs.test-support";
import * as identityStore from "@/lib/identity-store";
import { loads, loadsSent, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import {
  emitChange,
  installFakeEventSource,
  liveWrapper,
  markReady,
  streamSubjects,
} from "@/lib/live-events.test-support";
import type { ModuleHostProps } from "@/modules/host";
import { formatViewerTimestamp } from "@/lib/utils";

import CollectedRunPage from "../../../../refinement-sessions/[workflowId]/runs/[runId]/page";

import WorkflowRunPage from "./page";
import {
  pickDefaultSessionId,
  sessionRows,
  WorkflowRunView,
} from "./workflow-run";

const hostDrawn = vi.hoisted(() => ({ gate: undefined as Promise<void> | undefined }));

vi.mock("@/modules/host", () => ({
  /** Stand in for TranscriptViewer: print status, structured step kinds and messages. */
  ModuleHost: ({ slot, resources, onModuleDrawn }: ModuleHostProps) => {
    const transcript = resources.transcript;
    useEffect(() => {
      if (!onModuleDrawn) return;
      if (hostDrawn.gate) void hostDrawn.gate.then(onModuleDrawn);
      else onModuleDrawn();
    }, [onModuleDrawn]);
    return (
      <output
        aria-label={`${slot} viewer`}
        data-cost-source={transcript?.costMeasurementSource ?? ""}
        data-cost-usd={transcript?.costUsd ?? ""}
        data-gateway-cost={transcript?.gatewayCost ? JSON.stringify(transcript.gatewayCost) : ""}
        data-hide-missing-cost={String(transcript?.hideMissingCost ?? false)}
      >
        {transcript
          ? `${transcript.status}: ${transcript.steps.map((step) => `${step.kind}:${step.detail}`).join(" | ")}`
          : "empty"}
      </output>
    );
  },
}));

/** Render the workflow run page inside the shared `LiveEventsProvider`. */
function renderRun(initialSessionId?: string) {
  const { Wrapper } = liveWrapper();
  return render(
    <WorkflowRunView
      workflowId={WORKFLOW_ID}
      runId={RUN_ID}
      initialSessionId={initialSessionId}
    />,
    { wrapper: Wrapper },
  );
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  window.history.replaceState(null, "", `/tasks/workflows/${WORKFLOW_ID}/runs/${RUN_ID}`);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  hostDrawn.gate = undefined;
});

it("picks newest running lane by default, else first lead when all ended", () => {
  const older = makeSession({
    session_id: LEAD_SESSION_ID,
    last_event_at: "2026-12-22T00:01:00Z",
    ended_at: null,
  });
  const newer = makeSession({
    session_id: OTHER_SESSION_ID,
    last_event_at: "2026-12-22T00:05:00Z",
    ended_at: null,
  });
  expect(pickDefaultSessionId([older, newer])).toBe(OTHER_SESSION_ID);

  const subEnded = makeSession({
    session_id: SUB_SESSION_ID,
    parent_session_id: LEAD_SESSION_ID,
    ended_at: "2026-12-22T00:06:00Z",
  });
  const leadEnded = makeSession({
    session_id: LEAD_SESSION_ID,
    parent_session_id: null,
    ended_at: "2026-12-22T00:04:00Z",
  });
  expect(pickDefaultSessionId([subEnded, leadEnded])).toBe(LEAD_SESSION_ID);
  expect(pickDefaultSessionId([])).toBeNull();
});

it("keeps orphan subagents at top level and tolerates cycles iteratively", () => {
  const orphan = makeSession({
    session_id: SUB_SESSION_ID,
    parent_session_id: null,
    parent_cli_session_id: "cli-lead-later",
    seat: null,
  });
  expect(sessionRows([orphan])).toEqual([{ session: orphan, level: 1 }]);

  const first = makeSession({
    session_id: LEAD_SESSION_ID,
    parent_session_id: OTHER_SESSION_ID,
  });
  const second = makeSession({
    session_id: OTHER_SESSION_ID,
    parent_session_id: LEAD_SESSION_ID,
  });
  expect(sessionRows([first, second]).map((row) => row.session.session_id)).toEqual([
    LEAD_SESSION_ID,
    OTHER_SESSION_ID,
  ]);
});

it.each([
  { source: "workflow", route: WorkflowRunPage, collected: false },
  { source: "collected", route: CollectedRunPage, collected: true },
])("refreshes a direct $source run link after ready with its literal session selection", async ({ route, collected }) => {
  const workflowId = "abc00000-0000-4000-8000-000000000001";
  const runId = "def00000-0000-4000-8000-000000000002";
  const runSubject = "trace_run:" + runId;
  const sessionPath = "/workflows/" + workflowId + "/sessions/" + SUB_SESSION_ID + "/stream";
  const runPath = "/workflows/" + workflowId + "/runs/" + runId;
  const sse = openableSse();
  const fixture = makeRun({
    run_id: runId,
    workflow_id: workflowId,
    sessions: [makeSession({ run_id: runId }), makeSession({ run_id: runId, session_id: SUB_SESSION_ID })],
  });
  let name = "Original run";
  const fetch = vi.fn(async (url: string) => {
    const path = new URL(url, "http://fixture").pathname.replace(/^\/api\/ge/, "");
    if (path.toLowerCase() === runPath) return Response.json({ ...fixture, name });
    if (path.toLowerCase() === sessionPath) return sse.response;
    if (path.toLowerCase() === "/trace-folders/" + workflowId) {
      return Response.json({ folder_id: workflowId, name: "Workflow", owner_id: "another-user", groups: [], refinement: null, created_at: fixture.started_at });
    }
    throw new Error("Unexpected fixture request: " + path);
  });
  vi.stubGlobal("fetch", fetch);
  const page = await route({
    params: Promise.resolve({ workflowId: workflowId.toUpperCase(), runId: runId.toUpperCase() }),
    searchParams: Promise.resolve({ session: SUB_SESSION_ID }),
  });
  const { client, Wrapper } = liveWrapper();
  render(page, { wrapper: Wrapper });
  expect(await screen.findByRole("heading", { name: name })).toBeInTheDocument();
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.toLowerCase().endsWith(sessionPath))).toBe(true));
  await act(async () => markReady([runSubject]));
  await waitFor(() => expect(client.isFetching()).toBe(0));

  const before = fetch.mock.calls.length;
  name = "Updated run";
  await act(async () => emitChange(["trace_run:00000000-0000-4000-8000-000000000099"]));
  expect(fetch).toHaveBeenCalledTimes(before);
  await act(async () => emitChange([runSubject]));
  expect(fetch).toHaveBeenCalledTimes(before + 1);
  expect(fetch.mock.lastCall?.[0]).toMatch(new RegExp(runPath + "$"));
  expect(await screen.findByRole("heading", { name })).toBeInTheDocument();
  expect(fetch.mock.calls.filter(([url]) => url.endsWith(sessionPath))).toHaveLength(1);
  expect(fetch.mock.calls.some(([url]) => url.endsWith("/trace-folders/" + workflowId))).toBe(!collected);
  expect(screen.queryByRole("button", { name: "End run" })).toBeNull();
});

it("renders running state, source_url link, structured steps, and updates URL", async () => {
  const sse = openableSse();
  const lead = makeSession({ seat: "builder", step_count: 1 });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/stream")) return sse.response;
      return Response.json(makeRun({ lane: "server-b", sessions: [lead] }));
    }),
  );

  renderRun();

  expect(await screen.findByRole("heading", { name: "nightly-2026-12-22" })).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "server-b" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WORKFLOW_ID}/lanes/server-b`,
  );
  expect(screen.getByText(/^2026-12-2[12] · 1 session/)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Workflows" })).toHaveAttribute(
    "href",
    "/tasks?section=workflows",
  );
  expect(screen.getByRole("link", { name: "Workflow" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WORKFLOW_ID}`,
  );
  expect(screen.getByRole("link", { name: "Source" })).toHaveAttribute(
    "href",
    "https://example.com/runs/nightly",
  );
  expect(streamSubjects()).toContain(`trace_run:${RUN_ID}`);
  expect(new URL(window.location.href).searchParams.get("session")).toBe(LEAD_SESSION_ID);

  act(() => {
    sse.push(sseFrame("state", lead));
    sse.push(sseFrame("step", makeStep(1, "hello world", "agent"), 1));
  });

  const viewer = await screen.findByRole("status", { name: "transcript viewer" });
  expect(viewer).toHaveTextContent("running: think:hello world");
});

it("shows the date and clock time of an open run's last event instead of a relative age", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  const lastEvent = "2026-12-22T00:02:00Z";
  vi.setSystemTime(new Date(lastEvent));
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json(makeRun({ last_event_at: lastEvent }))),
  );
  renderRun();
  const header = await screen.findByText(/^2026-12-2[12] · 1 session/);
  expect(header).toHaveTextContent(`updated ${formatViewerTimestamp(lastEvent)}`);
  expect(header).not.toHaveTextContent(/just now|ago/);
});

it("keeps the ended time relative when a run has ended", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  const endedAt = "2026-12-22T00:05:00Z";
  vi.setSystemTime(new Date("2026-12-22T00:07:00Z"));
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json(makeRun({ ended_at: endedAt }))),
  );
  renderRun();
  const header = await screen.findByText(/^2026-12-2[12] · 1 session/);
  expect(header).toHaveTextContent("5:00 · ended 2m ago");
});

it("shows open run length from last_event_at and omits invalid or reversed lengths", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json(
        makeRun({
          started_at: "2026-12-22T00:00:00Z",
          last_event_at: "2026-12-22T01:45:00Z",
          ended_at: null,
        }),
      ),
    ),
  );
  renderRun();
  const openHeader = await screen.findByText(/^2026-12-2[12] · 1 session/);
  expect(openHeader).toHaveTextContent("estimated $0.04 · 1:45:00 · updated ");

  cleanup();
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json(
        makeRun({
          started_at: "2026-12-22T02:00:00Z",
          last_event_at: "2026-12-22T01:00:00Z",
          ended_at: "2026-12-22T01:30:00Z",
        }),
      ),
    ),
  );
  renderRun();
  const badHeader = await screen.findByText(/^2026-12-2[12] · 1 session/);
  expect(badHeader).not.toHaveTextContent(/NaN|-\d+:\d+/);
  expect(badHeader).toHaveTextContent(/estimated \$0\.04 · ended /);
});

it("shows each session's last event date and clock time in the sessions list", async () => {
  const first = makeSession({
    session_id: LEAD_SESSION_ID,
    seat: "builder",
    last_event_at: "2026-12-22T00:01:00Z",
  });
  const second = makeSession({
    session_id: OTHER_SESSION_ID,
    seat: "reviewer",
    last_event_at: "2026-12-22T00:05:00Z",
  });
  const sse = openableSse();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/stream")) return sse.response;
      return Response.json(makeRun({ sessions: [first, second] }));
    }),
  );
  renderRun(LEAD_SESSION_ID);
  const nav = await screen.findByRole("navigation", { name: "Sessions" });
  expect(within(nav).getByRole("button", { name: /builder/ })).toHaveTextContent(
    formatViewerTimestamp(first.last_event_at),
  );
  expect(within(nav).getByRole("button", { name: /reviewer/ })).toHaveTextContent(
    formatViewerTimestamp(second.last_event_at),
  );
});

it("shows the run's estimated cost in the header and leaves it out when unknown", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json(makeRun({ estimated_cost_usd: 0.04 }))),
  );
  renderRun();
  const header = await screen.findByText(/^2026-12-2[12] · 1 session/);
  expect(header).toHaveTextContent(/estimated \$0\.04/);

  cleanup();
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json(makeRun({ estimated_cost_usd: null }))),
  );
  renderRun();
  const blank = await screen.findByText(/^2026-12-2[12] · 1 session/);
  expect(blank).not.toHaveTextContent(/estimated/);
  expect(blank).toHaveTextContent(/1,200 tokens/);
});

it("renders ended state without source link when source_url is unsafe", async () => {
  const sse = openableSse();
  const ended = makeSession({ ended_at: "2026-12-22T00:05:00Z", step_count: 1 });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/stream")) return sse.response;
      return Response.json(
        makeRun({
          ended_at: "2026-12-22T00:05:00Z",
          source_url: "javascript:alert(1)",
          sessions: [ended],
        }),
      );
    }),
  );

  renderRun();

  expect(await screen.findByRole("heading", { name: "nightly-2026-12-22" })).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Source" })).toBeNull();
  expect(screen.getAllByText("ended").length).toBeGreaterThanOrEqual(2);

  act(() => {
    sse.push(sseFrame("state", ended));
    sse.push(sseFrame("step", makeStep(1, "done", "agent"), 1));
  });

  expect(await screen.findByRole("status", { name: "transcript viewer" })).toHaveTextContent(
    "complete: final:done",
  );
});

it("renders empty run and empty session states", async () => {
  const fetchMock = vi.fn(async () => Response.json(makeRun({ sessions: [] })));
  vi.stubGlobal("fetch", fetchMock);

  renderRun();
  expect(await screen.findByText("No sessions yet.")).toBeInTheDocument();

  cleanup();
  const sse = openableSse();
  const emptySession = makeSession({ step_count: 0 });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/stream")) return sse.response;
      return Response.json(makeRun({ sessions: [emptySession] }));
    }),
  );

  renderRun();
  act(() => {
    sse.push(sseFrame("state", emptySession));
  });
  expect(await screen.findByText("No steps yet.")).toBeInTheDocument();
});

it("says No sessions, not yet, once the run has ended with none", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json(makeRun({ sessions: [], ended_at: "2026-12-22T01:00:00Z" }))),
  );

  renderRun();

  expect(await screen.findByText("No sessions.")).toBeInTheDocument();
  expect(screen.queryByText("No sessions yet.")).toBeNull();
});

it("renders not found on 404 without a retry button", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json({ detail: "not found" }, { status: 404 })),
  );

  renderRun();

  expect(await screen.findByRole("alert")).toHaveTextContent("This workflow run was not found.");
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
});

it("renders not found when the session stream returns 404", async () => {
  const session = makeSession({ step_count: 1 });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/stream")) {
        return Response.json({ detail: "not found" }, { status: 404 });
      }
      return Response.json(makeRun({ sessions: [session] }));
    }),
  );

  renderRun();

  expect(await screen.findByRole("alert")).toHaveTextContent("This workflow run was not found.");
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
});

it("reconnects quietly with Last-Event-ID when a delivered stream closes", async () => {
  const first = openableSse();
  const second = openableSse();
  const streamHeaders: (Record<string, string> | undefined)[] = [];
  let streamCalls = 0;
  const session = makeSession({ step_count: 1 });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/stream")) {
        streamHeaders.push(init?.headers as Record<string, string> | undefined);
        streamCalls += 1;
        return streamCalls === 1 ? first.response : second.response;
      }
      return Response.json(makeRun({ sessions: [session] }));
    }),
  );

  const { container } = renderRun();
  let sawBanner = false;
  const observer = new MutationObserver(() => {
    if (container.textContent?.includes("Stream lost. Reconnecting…")) sawBanner = true;
  });
  observer.observe(container, { childList: true, subtree: true, characterData: true });

  try {
    act(() => {
      first.push(sseFrame("state", session));
      first.push(sseFrame("step", makeStep(1, "first step", "agent"), 1));
    });
    expect(await screen.findByRole("status", { name: "transcript viewer" })).toHaveTextContent(
      "running: think:first step",
    );

    act(() => {
      first.close();
    });

    await waitFor(() => expect(streamCalls).toBe(2));
    expect(streamHeaders[1]?.["Last-Event-ID"]).toBe("1");
    expect(screen.queryByText("Stream lost. Reconnecting…")).toBeNull();

    act(() => {
      second.push(sseFrame("step", makeStep(2, "second step", "agent"), 2));
    });

    await waitFor(() =>
      expect(screen.getByRole("status", { name: "transcript viewer" })).toHaveTextContent(
        "running: think:first step | think:second step",
      ),
    );
    expect(sawBanner).toBe(false);
    expect(screen.queryByText("Stream lost. Reconnecting…")).toBeNull();
  } finally {
    observer.disconnect();
  }
});

it("shows reconnecting banner when the next attempt fails and clears it when a stream delivers", async () => {
  const first = openableSse();
  const third = openableSse();
  let failSecond!: (response: Response) => void;
  const secondResponse = new Promise<Response>((resolve) => {
    failSecond = resolve;
  });
  let streamCalls = 0;
  const session = makeSession({ step_count: 1 });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/stream")) {
        streamCalls += 1;
        if (streamCalls === 1) return first.response;
        if (streamCalls === 2) return secondResponse;
        return third.response;
      }
      return Response.json(makeRun({ sessions: [session] }));
    }),
  );

  renderRun();

  act(() => {
    first.push(sseFrame("state", session));
    first.push(sseFrame("step", makeStep(1, "first step", "agent"), 1));
  });
  expect(await screen.findByRole("status", { name: "transcript viewer" })).toHaveTextContent(
    "running: think:first step",
  );

  act(() => {
    first.close();
  });

  await waitFor(() => expect(streamCalls).toBe(2));
  expect(screen.queryByText("Stream lost. Reconnecting…")).toBeNull();

  act(() => {
    failSecond(Response.json({ detail: "Command listener reconnecting" }, { status: 503 }));
  });

  expect(await screen.findByText("Stream lost. Reconnecting…")).toBeInTheDocument();
  expect(screen.getByRole("status", { name: "transcript viewer" })).toHaveTextContent(
    "running: think:first step",
  );

  await waitFor(() => expect(streamCalls).toBe(3));
  act(() => {
    third.push(sseFrame("step", makeStep(2, "second step", "agent"), 2));
  });

  await waitFor(() => expect(screen.queryByText("Stream lost. Reconnecting…")).toBeNull());
  expect(screen.getByRole("status", { name: "transcript viewer" })).toHaveTextContent(
    "running: think:first step | think:second step",
  );
});

it("promotes an orphan subagent under its parent after trace_run notice and keeps one stream open", async () => {
  const lead = makeSession({ session_id: LEAD_SESSION_ID, seat: "lead", step_count: 1 });
  const subOrphan = makeSession({
    session_id: SUB_SESSION_ID,
    seat: "researcher",
    parent_session_id: null,
    parent_cli_session_id: "cli-lead-1",
    started_at: "2026-12-22T00:01:00Z",
    last_event_at: "2026-12-22T00:03:00Z",
    step_count: 1,
  });
  const subLinked = { ...subOrphan, parent_session_id: LEAD_SESSION_ID };
  let runRead = 0;
  const activeSignals: AbortSignal[] = [];
  const streams: ReturnType<typeof openableSse>[] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/stream")) {
        const sse = openableSse();
        streams.push(sse);
        if (init?.signal) activeSignals.push(init.signal);
        return sse.response;
      }
      runRead += 1;
      return Response.json(
        makeRun({
          sessions: runRead === 1 ? [lead, subOrphan] : [lead, subLinked],
        }),
      );
    }),
  );

  renderRun(LEAD_SESSION_ID);

  const nav = await screen.findByRole("navigation", { name: "Sessions" });
  expect(within(nav).getAllByRole("listitem").map((item) => item.getAttribute("aria-level"))).toEqual([
    "1",
    "1",
  ]);
  expect(streams).toHaveLength(1);

  await waitFor(() => expect(streamSubjects()).toContain(`trace_run:${RUN_ID}`));
  act(() => {
    emitChange([`trace_run:${RUN_ID}`]);
  });

  await waitFor(() =>
    expect(within(nav).getAllByRole("listitem").map((item) => item.getAttribute("aria-level"))).toEqual([
      "1",
      "2",
    ]),
  );

  const user = userEvent.setup();
  await user.click(within(nav).getByRole("button", { name: /researcher/ }));

  await waitFor(() => expect(streams).toHaveLength(2));
  expect(activeSignals[0]?.aborted).toBe(true);
  expect(activeSignals[1]?.aborted).toBe(false);
  expect(new URL(window.location.href).searchParams.get("session")).toBe(SUB_SESSION_ID);
});

it("latches the initial default lane when another running lane becomes newer", async () => {
  const laneA = makeSession({
    session_id: LEAD_SESSION_ID,
    seat: "alpha",
    last_event_at: "2026-12-22T00:01:00Z",
    ended_at: null,
  });
  const laneB = makeSession({
    session_id: OTHER_SESSION_ID,
    seat: "beta",
    last_event_at: "2026-12-22T00:05:00Z",
    ended_at: null,
  });
  let runRead = 0;
  let streamOpens = 0;
  const firstSse = openableSse();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/stream")) {
        streamOpens += 1;
        return firstSse.response;
      }
      runRead += 1;
      const updatedA =
        runRead === 1
          ? laneA
          : { ...laneA, last_event_at: "2026-12-22T00:10:00Z", step_count: 9 };
      return Response.json(makeRun({ sessions: [updatedA, laneB] }));
    }),
  );

  renderRun();

  const nav = await screen.findByRole("navigation", { name: "Sessions" });
  expect(within(nav).getByRole("button", { name: /beta/ })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await waitFor(() => expect(streamSubjects()).toContain(`trace_run:${RUN_ID}`));
  expect(streamOpens).toBe(1);

  act(() => {
    emitChange([`trace_run:${RUN_ID}`]);
  });

  await waitFor(() =>
    expect(within(nav).getByRole("button", { name: /alpha/ })).toHaveTextContent("9 steps"),
  );
  expect(within(nav).getByRole("button", { name: /beta/ })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  expect(streamOpens).toBe(1);
  expect(new URL(window.location.href).searchParams.get("session")).toBe(OTHER_SESSION_ID);
});

it("grows reconnect backoff when the stream sends only state before closing", async () => {
  const session = makeSession({ step_count: 1 });
  const delays: number[] = [];
  const origSetTimeout = window.setTimeout.bind(window);
  vi.spyOn(window, "setTimeout").mockImplementation(((
    handler: TimerHandler,
    timeout?: number,
    ...args: unknown[]
  ) => {
    if (timeout === 100 || timeout === 200 || timeout === 400) {
      delays.push(timeout);
      return origSetTimeout(handler, 5, ...args);
    }
    return origSetTimeout(handler, timeout, ...args);
  }) as typeof window.setTimeout);

  let streamCalls = 0;
  const third = openableSse();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/stream")) {
        streamCalls += 1;
        if (streamCalls <= 2) {
          const sse = openableSse();
          sse.push(sseFrame("state", session));
          sse.close();
          return sse.response;
        }
        return third.response;
      }
      return Response.json(makeRun({ sessions: [session] }));
    }),
  );

  renderRun();

  await waitFor(() => expect(streamCalls).toBe(3));
  expect(delays.slice(0, 2)).toEqual([100, 200]);
});

it("marks uploader-reported cost as an estimate instead of Harbor context", async () => {
  const session = makeSession({ step_count: 1, estimated_cost_usd: 0.04 });
  const sse = openableSse();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/stream")) {
        sse.push(sseFrame("state", session));
        sse.push(sseFrame("step", makeStep(1, "cost check", "agent"), 1));
        return sse.response;
      }
      return Response.json(makeRun({ sessions: [session] }));
    }),
  );

  renderRun();

  const viewer = await screen.findByRole("status", { name: "transcript viewer" });
  expect(viewer).toHaveAttribute("data-cost-source", "uploader_estimate");
  expect(viewer).toHaveAttribute("data-hide-missing-cost", "true");
  expect(viewer).toHaveTextContent("cost check");
});

it("sets hideMissingCost when a live session reports no cost", async () => {
  const session = makeSession({ step_count: 1, estimated_cost_usd: null });
  const sse = openableSse();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/stream")) {
        sse.push(sseFrame("state", session));
        sse.push(sseFrame("step", makeStep(1, "no cost", "agent"), 1));
        return sse.response;
      }
      return Response.json(makeRun({ sessions: [session] }));
    }),
  );

  renderRun();

  const viewer = await screen.findByRole("status", { name: "transcript viewer" });
  expect(viewer).toHaveAttribute("data-cost-source", "");
  expect(viewer).toHaveAttribute("data-hide-missing-cost", "true");
  expect(viewer).toHaveTextContent("no cost");
});

it("preserves a newly resolved parent_session_id when overlaying stale stream state", async () => {
  const orphan = makeSession({
    session_id: SUB_SESSION_ID,
    seat: "helper",
    parent_session_id: null,
    parent_cli_session_id: "lead-cli",
    step_count: 0,
  });
  const parent = makeSession({
    session_id: LEAD_SESSION_ID,
    seat: "lead",
    parent_session_id: null,
    parent_cli_session_id: null,
  });
  const linked = { ...orphan, parent_session_id: LEAD_SESSION_ID };
  const sse = openableSse();
  let runRead = 0;

  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/stream")) {
        sse.push(sseFrame("state", orphan));
        return sse.response;
      }
      runRead += 1;
      return Response.json(
        makeRun({ sessions: runRead === 1 ? [orphan] : [parent, linked] }),
      );
    }),
  );

  renderRun(SUB_SESSION_ID);

  const nav = await screen.findByRole("navigation", { name: "Sessions" });
  await waitFor(() => expect(streamSubjects()).toContain(`trace_run:${RUN_ID}`));
  expect(within(nav).getByRole("button", { name: /helper/ }).closest("li")).toHaveAttribute(
    "aria-level",
    "1",
  );

  act(() => {
    emitChange([`trace_run:${RUN_ID}`]);
  });

  await waitFor(() =>
    expect(within(nav).getByRole("button", { name: /helper/ }).closest("li")).toHaveAttribute(
      "aria-level",
      "2",
    ),
  );
});

it("does not pick an orphan subagent as the default lane when all sessions have ended", () => {
  const orphan = makeSession({
    session_id: SUB_SESSION_ID,
    seat: "helper",
    parent_session_id: null,
    parent_cli_session_id: "lead-cli",
    ended_at: "2026-12-22T00:10:00Z",
  });
  const lead = makeSession({
    session_id: LEAD_SESSION_ID,
    seat: "lead",
    parent_session_id: null,
    parent_cli_session_id: null,
    ended_at: "2026-12-22T00:12:00Z",
  });

  expect(pickDefaultSessionId([orphan, lead])).toBe(LEAD_SESSION_ID);
});

/** Build a trace folder detail stub matching the owner check query. */
function makeFolder(ownerId: string) {
  return {
    folder_id: WORKFLOW_ID,
    owner_id: ownerId,
    name: "wf",
    created_at: "2026-12-22T00:00:00Z",
    lane_count: 1,
    group_count: 0,
    groups: [],
  };
}

it("updates an ended owned run on gateway_calls and keeps gateway cost across stream state frames", async () => {
  const ownerId = identityStore.PRESETS.contributor.userId;
  const lead = makeSession({
    step_count: 1,
    estimated_cost_usd: 2.0,
    ended_at: "2026-12-22T00:05:00Z",
    gateway_cost: { cost_usd: 2.4, cost_usd_known: 3, call_count: 3 },
  });
  let read = 0;
  const sse = openableSse();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.includes("/trace-folders/")) return Response.json(makeFolder(ownerId));
      if (url.endsWith("/stream")) {
        const bare = { ...lead };
        delete bare.gateway_cost;
        sse.push(sseFrame("state", bare));
        sse.push(sseFrame("step", makeStep(1, "after end", "agent"), 1));
        return sse.response;
      }
      read += 1;
      const amount = read === 1 ? 2.4 : 2.65;
      return Response.json(
        makeRun({
          ended_at: "2026-12-22T00:05:00Z",
          estimated_cost_usd: 2.5,
          gateway_cost: {
            cost_usd: amount,
            cost_usd_known: 3,
            call_count: 3,
            unmatched_session_count: 1,
            unmatched_estimated_cost_usd: 0.5,
          },
          sessions: [{ ...lead, gateway_cost: { cost_usd: amount, cost_usd_known: 3, call_count: 3 } }],
        }),
      );
    }),
  );

  renderRun();
  const header = await screen.findByText(/^2026-12-2[12] · 1 session/);
  expect(header).toHaveTextContent(/\$2\.40 · estimated \$0\.50/);
  await waitFor(() => expect(streamSubjects()).toContain(`gateway_calls:${ownerId}`));

  const viewer = await screen.findByRole("status", { name: "transcript viewer" });
  expect(viewer).toHaveAttribute(
    "data-gateway-cost",
    JSON.stringify({ cost_usd: 2.4, cost_usd_known: 3, call_count: 3 }),
  );
  expect(viewer).toHaveAttribute("data-cost-source", "");

  act(() => emitChange([`gateway_calls:${ownerId}`]));
  await waitFor(() => expect(header).toHaveTextContent(/\$2\.65 · estimated \$0\.50/));
  expect(viewer).toHaveAttribute(
    "data-gateway-cost",
    JSON.stringify({ cost_usd: 2.65, cost_usd_known: 3, call_count: 3 }),
  );
});

it("hides a covered helper's estimate only while the run has a known gateway cost", async () => {
  const ownerId = identityStore.PRESETS.contributor.userId;
  const lead = makeSession({ step_count: 1, estimated_cost_usd: 2.0 });
  const helper = makeSession({
    session_id: SUB_SESSION_ID,
    parent_session_id: LEAD_SESSION_ID,
    seat: "helper",
    step_count: 1,
    estimated_cost_usd: 0.75,
    gateway_cost_included_in_parent: true,
  });
  let read = 0;
  const sse = openableSse();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.includes("/trace-folders/")) return Response.json(makeFolder(ownerId));
      if (url.endsWith("/stream")) {
        sse.push(sseFrame("state", helper));
        sse.push(sseFrame("step", makeStep(1, "helper step", "agent"), 1));
        return sse.response;
      }
      read += 1;
      return Response.json(
        makeRun({
          estimated_cost_usd: 2.75,
          gateway_cost: {
            cost_usd: read === 1 ? 2.4 : null,
            cost_usd_known: read === 1 ? 2 : 0,
            call_count: 2,
            unmatched_session_count: 0,
            unmatched_estimated_cost_usd: null,
          },
          sessions: [lead, helper],
        }),
      );
    }),
  );

  renderRun(SUB_SESSION_ID);
  const viewer = await screen.findByRole("status", { name: "transcript viewer" });
  expect(viewer).toHaveAttribute("data-cost-usd", "");
  expect(viewer).toHaveAttribute("data-cost-source", "");
  expect(viewer).toHaveAttribute("data-hide-missing-cost", "true");

  await waitFor(() => expect(streamSubjects()).toContain(`gateway_calls:${ownerId}`));
  act(() => emitChange([`gateway_calls:${ownerId}`]));
  await waitFor(() => expect(viewer).toHaveAttribute("data-cost-usd", "0.75"));
  expect(viewer).toHaveAttribute("data-cost-source", "uploader_estimate");
});

it("does not subscribe a shared reader to gateway_calls", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.includes("/trace-folders/")) return Response.json(makeFolder("someone-else"));
      return Response.json(makeRun({ estimated_cost_usd: 0.04 }));
    }),
  );

  renderRun();
  await screen.findByText(/estimated \$0\.04/);
  await waitFor(() => expect(streamSubjects()).toContain(`trace_run:${RUN_ID}`));
  expect(streamSubjects().some((subject) => subject.startsWith("gateway_calls:"))).toBe(false);
});

const LEAD = makeSession({ step_count: 1 });

/** Answer the run read with *run* and its session stream with *stream*, then open the page. */
function open(stream: () => Promise<Response> = () => new Promise(() => undefined), run = async () => Response.json(makeRun({ sessions: [LEAD] }))) {
  vi.stubGlobal("fetch", vi.fn((url: string) => (url.endsWith("/stream") ? stream() : run())));
  renderRun();
}

/** Open the page on a live stream that has sent the lane's state, and return the stream. */
async function openLane() {
  const sse = openableSse();
  open(async () => sse.response);
  await screen.findByText("Loading session…");
  act(() => sse.push(sseFrame("state", LEAD)));
  await screen.findByText("No steps yet.");
  return sse;
}

/** How each row of the mark table is arranged: the run read and the session stream answer as the row names. */
const MARK_STATES: Record<string, () => Promise<unknown>> = {
  "run pending": async () => {
    open(undefined, () => new Promise(() => undefined));
    await screen.findByText("Loading workflow run…");
  },
  "run read failed": async () => {
    open(undefined, async () => new Response("{}", { status: 500 }));
    await screen.findByRole("alert");
  },
  "session state read, its steps not yet": openLane,
  "session stream refused": async () => {
    open(async () => new Response("{}", { status: 403 }));
    await screen.findByRole("alert");
  },
  "first steps read": async () => {
    const sse = await openLane();
    act(() => sse.push(sseFrame("step", makeStep(1, "hello world", "agent"), 1)));
    await screen.findByRole("status", { name: "transcript viewer" });
  },
  "first steps read, stream failed for good": async () => {
    const sse = openableSse();
    open(async () => sse.response);
    await screen.findByText("Loading session…");
    // One chunk: a step, then a frame the client refuses for good, so both reach the page together.
    act(() => sse.push(`${sseFrame("step", makeStep(1, "hello world", "agent"), 1)}event: step\ndata: not json\n\n`));
    await screen.findByRole("alert");
    await screen.findByRole("status", { name: "transcript viewer" });
  },
  "run with no sessions": async () => {
    open(undefined, async () => Response.json(makeRun({ sessions: [] })));
    await screen.findByText(/· 0 sessions/);
  },
};

it("has an arrangement for every workflow-run row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("workflow-run").map((row) => row.state).sort());
});

it.each(markCases("workflow-run"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh(`/tasks/workflows/${WORKFLOW_ID}/runs/${RUN_ID}`);
  await MARK_STATES[state]();
  if (marks) await loadsSent(marks);
  expect(loads()).toHaveLength(marks);
});

it("waits for the transcript module to draw before sending page_load", async () => {
  const gate = Promise.withResolvers<void>();
  hostDrawn.gate = gate.promise;
  visitFresh(`/tasks/workflows/${WORKFLOW_ID}/runs/${RUN_ID}`);
  const sse = await openLane();
  act(() => sse.push(sseFrame("step", makeStep(1, "hello world", "agent"), 1)));
  await screen.findByRole("status", { name: "transcript viewer" });
  expect(loads()).toHaveLength(0);
  await act(async () => {
    gate.resolve();
    await gate.promise;
  });
  await loadsSent(1);
  expect(loads()).toHaveLength(1);
});

it("links a collected run back to Workflow refinement under Settings Plugins", async () => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  vi.stubGlobal("fetch", vi.fn(async () => Response.json(makeRun({ sessions: [] }))));
  const { Wrapper } = liveWrapper();
  const { container } = render(<WorkflowRunView workflowId={WORKFLOW_ID} runId={RUN_ID} collected />, { wrapper: Wrapper });
  const back = await screen.findByRole("link", { name: "Workflow refinement" });
  expect(back).toHaveAttribute("href", "/settings?section=plugins&plugin=workflow-refinement");
  expect(container.firstElementChild).toHaveClass("h-full");
  expect(container.firstElementChild?.className).not.toContain("100dvh");
});

it("offers the owner Download run (.zip) beside Source and shows a failure alert", async () => {
  const ownerId = identityStore.PRESETS.contributor.userId;
  const fixture = makeRun({ sessions: [], source_url: "https://example.com/run/1" });
  const calls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      calls.push(url);
      if (url.endsWith(`/workflows/${WORKFLOW_ID}/runs/${RUN_ID}/archive`)) {
        return Response.json({ detail: "Run archive failed." }, { status: 503 });
      }
      if (url.endsWith(`/trace-folders/${WORKFLOW_ID}`)) {
        return Response.json({
          folder_id: WORKFLOW_ID,
          name: "Workflow",
          owner_id: ownerId,
          groups: [],
          refinement: null,
          created_at: fixture.started_at,
        });
      }
      return Response.json(fixture);
    }),
  );
  renderRun();
  const button = await screen.findByRole("button", { name: "Download run (.zip)" });
  const source = screen.getByRole("link", { name: "Source" });
  expect(button.parentElement).toBe(source.parentElement);
  await userEvent.click(button);
  expect(await screen.findByText("Run archive failed.")).toHaveAttribute("role", "alert");
  expect(screen.getByRole("button", { name: "Download run (.zip)" })).toBeEnabled();
  expect(calls.some((url) => url.endsWith(`/workflows/${WORKFLOW_ID}/runs/${RUN_ID}/archive`))).toBe(true);
});

it("hides Download run (.zip) from a shared reader", async () => {
  const fixture = makeRun({ sessions: [] });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith(`/trace-folders/${WORKFLOW_ID}`)) {
        return Response.json({
          folder_id: WORKFLOW_ID,
          name: "Workflow",
          owner_id: "someone-else",
          groups: [],
          refinement: null,
          created_at: fixture.started_at,
        });
      }
      return Response.json(fixture);
    }),
  );
  renderRun();
  await screen.findByRole("heading", { name: fixture.name });
  expect(screen.queryByRole("button", { name: "Download run (.zip)" })).toBeNull();
});

it("renders partial cost coverage in the header, per-agent rollup table, expandable numbered sessions, and Previous/Next chaining", async () => {
  const s1 = makeSession({
    session_id: LEAD_SESSION_ID,
    seat: "builder",
    cli: "claude-code",
    step_count: 3,
    total_tokens: 2000,
    estimated_cost_usd: 0.2,
    started_at: "2026-12-22T00:00:00Z",
    last_event_at: "2026-12-22T00:05:00Z",
    ended_at: "2026-12-22T00:05:00Z",
  });
  const s2 = makeSession({
    session_id: OTHER_SESSION_ID,
    seat: "builder",
    cli: "claude-code",
    step_count: 4,
    total_tokens: 3000,
    estimated_cost_usd: null,
    started_at: "2026-12-22T00:10:00Z",
    last_event_at: "2026-12-22T00:20:00Z",
    ended_at: "2026-12-22T00:20:00Z",
  });
  const s3 = makeSession({
    session_id: SUB_SESSION_ID,
    seat: null,
    cli: "codex",
    step_count: 1,
    total_tokens: null,
    estimated_cost_usd: 0.05,
    started_at: "2026-12-22T00:02:00Z",
    last_event_at: "2026-12-22T00:03:00Z",
    ended_at: "2026-12-22T00:03:00Z",
  });
  const fixture = {
    ...makeRun({
      session_count: 3,
      step_count: 8,
      total_tokens: 5000,
      estimated_cost_usd: 0.25,
      ended_at: "2026-12-22T00:20:00Z",
      sessions: [s1, s2, s3],
    }),
    total_sessions: 3,
    priced_sessions: 2,
    agents: [
      {
        label: "builder",
        seat: "builder",
        session_ids: [LEAD_SESSION_ID, OTHER_SESSION_ID],
        total_sessions: 2,
        priced_sessions: 1,
        step_count: 7,
        total_tokens: 5000,
        estimated_cost_usd: 0.2,
        started_at: "2026-12-22T00:00:00Z",
        last_activity_at: "2026-12-22T00:20:00Z",
      },
      {
        label: "codex",
        seat: null,
        session_ids: [SUB_SESSION_ID],
        total_sessions: 1,
        priced_sessions: 1,
        step_count: 1,
        total_tokens: null,
        estimated_cost_usd: 0.05,
        started_at: "2026-12-22T00:02:00Z",
        last_activity_at: "2026-12-22T00:03:00Z",
      },
    ],
  };

  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/stream")) return openableSse().response;
      return Response.json(fixture);
    }),
  );

  renderRun(LEAD_SESSION_ID);

  const header = await screen.findByText(/^2026-12-2[12] · 3 sessions/);
  expect(header).toHaveTextContent("estimated $0.25 (2 of 3 sessions priced)");

  const agentsRegion = screen.getByRole("region", { name: "Agents" });
  const rows = within(agentsRegion).getAllByRole("row");
  expect(rows[1]).toHaveTextContent("builder");
  expect(rows[1]).toHaveTextContent("2");
  expect(rows[1]).toHaveTextContent("7");
  expect(rows[1]).toHaveTextContent("5,000");
  expect(rows[1]).toHaveTextContent("20:00");
  expect(rows[1]).toHaveTextContent("$0.20 (1 of 2 sessions priced)");
  expect(rows[2]).toHaveTextContent("codex");
  expect(rows[2]).toHaveTextContent("1:00");
  expect(rows[2]).toHaveTextContent("$0.05");

  const user = userEvent.setup();
  await user.click(within(agentsRegion).getByRole("button", { name: /builder/ }));
  const builderList = within(agentsRegion).getByRole("list", { name: "builder sessions" });
  expect(within(builderList).getByRole("button", { name: /1 of 2/ })).toHaveAttribute("aria-pressed", "true");
  const secondSessionBtn = within(builderList).getByRole("button", { name: /2 of 2/ });
  expect(secondSessionBtn).toHaveAttribute("aria-pressed", "false");

  const chainNav = screen.getByRole("region", { name: "Session navigation" });
  expect(chainNav).toHaveTextContent("builder · Session 1 of 2");
  const prevBtn = within(chainNav).getByRole("button", { name: "Previous session" });
  const nextBtn = within(chainNav).getByRole("button", { name: "Next session" });
  expect(prevBtn).toBeDisabled();
  expect(nextBtn).toBeEnabled();

  await user.click(nextBtn);
  expect(new URL(window.location.href).searchParams.get("session")).toBe(OTHER_SESSION_ID);
  expect(chainNav).toHaveTextContent("builder · Session 2 of 2");
  expect(prevBtn).toBeEnabled();
  expect(nextBtn).toBeDisabled();

  await user.click(prevBtn);
  expect(new URL(window.location.href).searchParams.get("session")).toBe(LEAD_SESSION_ID);
  expect(chainNav).toHaveTextContent("builder · Session 1 of 2");

  await user.click(secondSessionBtn);
  expect(new URL(window.location.href).searchParams.get("session")).toBe(OTHER_SESSION_ID);
  expect(chainNav).toHaveTextContent("builder · Session 2 of 2");

  // Collapsing the expanded agent row hides its numbered session list.
  await user.click(within(agentsRegion).getByRole("button", { name: /builder/ }));
  expect(within(agentsRegion).queryByRole("list", { name: "builder sessions" })).toBeNull();

  // Switching to a single-session agent hides the Previous/Next chaining bar.
  await user.click(within(agentsRegion).getByRole("button", { name: /codex/ }));
  const codexList = within(agentsRegion).getByRole("list", { name: "codex sessions" });
  await user.click(within(codexList).getByRole("button", { name: /1 of 1/ }));
  expect(new URL(window.location.href).searchParams.get("session")).toBe(SUB_SESSION_ID);
  expect(screen.queryByRole("region", { name: "Session navigation" })).toBeNull();
});

it("separates a seat and a seatless CLI with the same label and handles zero vs null agent fields", async () => {
  const seatSession = makeSession({
    session_id: LEAD_SESSION_ID,
    seat: "codex",
    cli: "codex",
    step_count: 1,
    total_tokens: 0,
    estimated_cost_usd: 0,
  });
  const cliSession = makeSession({
    session_id: OTHER_SESSION_ID,
    seat: null,
    cli: "codex",
    step_count: 0,
    total_tokens: null,
    estimated_cost_usd: null,
  });
  const fixture = makeRun({
    session_count: 2,
    total_sessions: 2,
    priced_sessions: 1,
    estimated_cost_usd: 0,
    sessions: [seatSession, cliSession],
    agents: [
      makeAgent({
        label: "codex",
        seat: "codex",
        session_ids: [LEAD_SESSION_ID],
        total_sessions: 1,
        priced_sessions: 1,
        step_count: 1,
        total_tokens: 0,
        estimated_cost_usd: 0,
        started_at: "2026-12-22T00:00:00Z",
        last_activity_at: "2026-12-22T00:00:00Z",
      }),
      makeAgent({
        label: "codex",
        seat: null,
        session_ids: [OTHER_SESSION_ID],
        total_sessions: 1,
        priced_sessions: 0,
        step_count: 0,
        total_tokens: null,
        estimated_cost_usd: null,
        started_at: "2026-12-22T00:05:00Z",
        last_activity_at: "2026-12-22T00:01:00Z",
      }),
    ],
  });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/stream")) return openableSse().response;
      return Response.json(fixture);
    }),
  );

  renderRun(LEAD_SESSION_ID);

  const agentsRegion = await screen.findByRole("region", { name: "Agents" });
  const rows = within(agentsRegion).getAllByRole("row");
  expect(rows).toHaveLength(3);
  expect(rows[1]).toHaveTextContent("codex110————0ms$0.00");
  expect(rows[2]).toHaveTextContent("codex10———————");

  const user = userEvent.setup();
  const toggles = within(agentsRegion).getAllByRole("button", { name: /codex/ });
  expect(toggles).toHaveLength(2);
  await user.click(toggles[0]!);
  expect(toggles[0]).toHaveAttribute("aria-expanded", "true");
  expect(toggles[1]).toHaveAttribute("aria-expanded", "false");
});

it("keeps the mobile run layout scrollable so the transcript and session nav stay reachable with Agents open", async () => {
  const first = makeSession({ session_id: LEAD_SESSION_ID, seat: "builder", step_count: 1 });
  const second = makeSession({ session_id: OTHER_SESSION_ID, seat: "builder", step_count: 1 });
  const fixture = makeRun({
    session_count: 2,
    sessions: [first, second],
    agents: [
      makeAgent({
        label: "builder",
        seat: "builder",
        session_ids: [LEAD_SESSION_ID, OTHER_SESSION_ID],
        total_sessions: 2,
      }),
    ],
  });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/stream")) return openableSse().response;
      return Response.json(fixture);
    }),
  );

  const { container } = renderRun(LEAD_SESSION_ID);
  const chainNav = await screen.findByRole("region", { name: "Session navigation" });
  const sessionsNav = screen.getByRole("navigation", { name: "Sessions" });
  const root = container.firstElementChild;
  const header = container.querySelector("header");
  const split = sessionsNav.parentElement;
  const sessionPane = chainNav.parentElement;

  expect(root).toHaveClass("h-full", "min-h-0", "min-w-0", "overflow-y-auto", "lg:overflow-clip");
  expect(root?.className).not.toContain("100dvh");
  expect(header).toHaveClass("shrink-0");
  expect(split).toHaveClass("shrink-0", "lg:min-h-0", "lg:flex-1");
  expect(split?.className.split(/\s+/)).not.toContain("min-h-0");
  expect(split?.className.split(/\s+/)).not.toContain("flex-1");
  expect(sessionsNav).toHaveClass("max-h-[24dvh]", "lg:max-h-none");
  expect(sessionPane).toHaveClass("min-h-0", "min-w-0", "overflow-clip", "max-lg:h-[65dvh]", "max-lg:shrink-0");
});

it("renders live session metrics in the run header and per-agent table with split-reply, unknown-error, and partial coverage", async () => {
  const claudeMetrics = {
    measured_sessions: 1,
    total_sessions: 1,
    measures: {
      model_calls: { value: 3, source: "live session steps", covered: 3, eligible: 3 },
      net_tokens: { value: 3500, source: "live session steps", covered: 2, eligible: 3 },
      cache_hit_rate: { value: 0.7, source: "live session steps", covered: 2, eligible: 3 },
      tool_calls: { value: 4, source: "live session steps", covered: 4, eligible: 4 },
      tool_errors: { value: 1, source: "live session steps", covered: 4, eligible: 4 },
    },
  };
  const codexMetrics = {
    measured_sessions: 1,
    total_sessions: 2,
    measures: {
      model_calls: { value: 5, source: "live session steps", covered: 5, eligible: 5 },
      net_tokens: { value: 12000, source: "live session steps", covered: 5, eligible: 5 },
      cache_hit_rate: { value: 0.5, source: "live session steps", covered: 5, eligible: 5 },
      tool_calls: { value: 15, source: "live session steps", covered: 15, eligible: 15 },
      tool_errors: { value: null, source: "live session steps", covered: 0, eligible: 15 },
    },
  };
  const runMetrics = {
    measured_sessions: 2,
    total_sessions: 3,
    measures: {
      model_calls: { value: 8, source: "live session steps", covered: 8, eligible: 8 },
      net_tokens: { value: 15500, source: "live session steps", covered: 7, eligible: 8 },
      cache_hit_rate: { value: 0.625, source: "live session steps", covered: 7, eligible: 8 },
      tool_calls: { value: 19, source: "live session steps", covered: 19, eligible: 19 },
      tool_errors: { value: 1, source: "live session steps", covered: 4, eligible: 19 },
    },
  };
  const s1 = makeSession({ session_id: LEAD_SESSION_ID, seat: "builder", cli: "claude-code" });
  const s2 = makeSession({ session_id: OTHER_SESSION_ID, seat: "reviewer", cli: "codex" });
  const s3 = makeSession({ session_id: SUB_SESSION_ID, seat: "legacy", cli: "pi" });
  const fixture = makeRun({
    session_count: 3,
    total_sessions: 3,
    priced_sessions: 3,
    metrics: runMetrics,
    sessions: [s1, s2, s3],
    agents: [
      makeAgent({
        label: "builder",
        seat: "builder",
        session_ids: [LEAD_SESSION_ID],
        total_sessions: 1,
        priced_sessions: 1,
        metrics: claudeMetrics,
      }),
      makeAgent({
        label: "reviewer",
        seat: "reviewer",
        session_ids: [OTHER_SESSION_ID],
        total_sessions: 2,
        priced_sessions: 2,
        metrics: codexMetrics,
      }),
      makeAgent({
        label: "legacy",
        seat: "legacy",
        session_ids: [SUB_SESSION_ID],
        total_sessions: 1,
        priced_sessions: 1,
      }),
    ],
  });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/stream")) return openableSse().response;
      return Response.json(fixture);
    }),
  );

  renderRun(LEAD_SESSION_ID);

  const header = await screen.findByText(/^2026-12-2[12] · 3 sessions/);
  expect(header).toHaveTextContent("15,500 net tokens");
  expect(header).toHaveTextContent("62.5% cache hit");
  expect(header).toHaveTextContent("8 model calls");
  expect(header).toHaveTextContent("19 tools (1 error, 4/19 checked)");
  expect(header).toHaveTextContent("2 of 3 sessions measured");
  expect(within(header).getByText("15,500 net tokens")).toHaveAttribute(
    "title",
    "Based on 7 usage records across 8 model calls",
  );
  expect(within(header).getByText("62.5% cache hit")).toHaveAttribute(
    "title",
    "Based on 7 usage records across 8 model calls",
  );
  expect(within(header).getByText("19 tools (1 error, 4/19 checked)")).toHaveAttribute(
    "title",
    "4 of 19 tool calls reported error status",
  );

  const agentsRegion = screen.getByRole("region", { name: "Agents" });
  const rows = within(agentsRegion).getAllByRole("row");
  expect(rows[0]).toHaveTextContent("Net tokens");
  expect(rows[0]).toHaveTextContent("Cache hit");
  expect(rows[0]).toHaveTextContent("Model calls");
  expect(rows[0]).toHaveTextContent("Tools / errors");

  // Claude Code split reply: clean values with neutral title and no error wording.
  expect(rows[1]).toHaveTextContent("3,500");
  expect(rows[1]).toHaveTextContent("70%");
  expect(rows[1]).toHaveTextContent("4 / 1");
  expect(rows[1]).not.toHaveTextContent(/missing|incomplete/i);
  const netCell = within(rows[1]!).getByText("3,500");
  expect(netCell).toHaveAttribute("title", "Based on 2 usage records across 3 model calls");

  // Codex with unknown tool errors and partial session coverage.
  expect(rows[2]).toHaveTextContent("2 (1 measured)");
  expect(rows[2]).toHaveTextContent("12,000");
  expect(rows[2]).toHaveTextContent("50%");
  expect(rows[2]).toHaveTextContent("15 / —");

  // Legacy agent without metrics renders dashes cleanly.
  expect(within(rows[3]!).getAllByText("—")).toHaveLength(4);
});
