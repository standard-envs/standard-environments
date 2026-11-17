import { act, render, renderHook, screen, waitFor } from "@testing-library/react";
import { useEffect } from "react";
import { afterEach, expect, it, vi } from "vitest";

import * as api from "@/data/runs-client";
import { useActiveRuns, useRuns } from "@/data/runs-hooks";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";
import { ZERO_PENDING, ZERO_WAIT_DEADLINE_MS } from "./zero-connection";
import { ZeroReadProvider, useInvalidateZeroReadClient, useZeroActiveRuns, useZeroAnalysisFiles, useZeroRows, useZeroRunList, useZeroRunsByIds, useZeroBoardParts,useZeroCampaignCards, useZeroImprovementIssues, useZeroCampaignTasks, useZeroReadClient, useZeroReplica, useZeroTaskDisplay, useZeroTrialDisplay } from "./zero-reads";

const sync = vi.hoisted(() => ({ userId: "alice", options: [] as Record<string, unknown>[], close: vi.fn(), connect: vi.fn(), listeners: [] as ((...args: unknown[]) => void)[], queries: [] as unknown[], unsubscribe: vi.fn(), destroy: vi.fn(), connection: "connected", reason: undefined as string | undefined, connectionListeners: new Set<(state: { name: string; reason?: string }) => void>() }));
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: sync.userId } }) }));
vi.mock("../../../services/zero/src/schema", () => ({ schema: {} }));
vi.mock("../../../services/zero/src/queries", () => ({ ANALYSIS_FILE_PAGE: 2, queries: { improvementIssues: { viewport: vi.fn((args) => args) }, campaigns: { tasks: vi.fn((args) => args), viewport: vi.fn((args) => args) }, analyses: { files: vi.fn((args) => args) }, analyzeBoards: { parts: vi.fn((args) => args) }, tasks: { display: vi.fn((args) => args) }, trials: { display: vi.fn((args) => args) }, runs: { list: vi.fn((args) => args), active: vi.fn((args) => args), byIds: vi.fn((args) => args) } } }));
vi.mock("@rocicorp/zero", () => ({
  Zero: class {
    connection = { connect: sync.connect, state: { get current() { return { name: sync.connection, reason: sync.reason }; },
      /** Report each connection-state change until unsubscribed. */
      subscribe: (listener: (state: { name: string }) => void) => { sync.connectionListeners.add(listener); return () => { sync.connectionListeners.delete(listener); }; } } };
    /** Record credentials and storage selected by the actual provider. */
    constructor(options: Record<string, unknown>) { sync.options.push(options); }
    /** Register real hook listeners without a network cache. */
    materialize(query: unknown) { sync.queries.push(query); return { addListener: (listener: (...args: unknown[]) => void) => { sync.listeners.push(listener); return sync.unsubscribe; }, destroy: sync.destroy }; }
    /** Release the old user's in-memory replica. */
    close() { sync.close(); return Promise.resolve(); }
  },
}));

afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); sync.options.length = 0; sync.listeners.length = 0; sync.queries.length = 0; sync.close.mockClear(); sync.unsubscribe.mockClear(); sync.destroy.mockClear(); sync.userId = "alice"; sync.connection = "connected"; sync.connectionListeners.clear(); });
/** Move the fake replica to a connection state and tell every subscriber. */
const connectTo = (name: string, reason?: string) => { sync.connection = name; sync.reason = reason; for (const listener of [...sync.connectionListeners]) listener({ name, reason }); };
afterEach(() => { sync.connection = "connected"; sync.reason = undefined; });

it("leaves sync disabled without the explicit URL flag", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "");
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  render(<ZeroReadProvider>REST content</ZeroReadProvider>);
  expect(fetch).not.toHaveBeenCalled();
  expect(sync.options).toHaveLength(0);
});

it("uses only a dedicated sync credential and closes the old identity's replica", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const fetch = vi.fn(async () => Response.json({ token: "narrow-sync-jwt", expires_at: 9999999999 }));
  vi.stubGlobal("fetch", fetch);
  const view = render(<ZeroReadProvider>REST content</ZeroReadProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  expect(fetch).toHaveBeenCalledWith("/api/ge/sync/token", expect.objectContaining({ method: "POST", cache: "no-store" }));
  // A hidden tab keeps its replica: the largest delay setTimeout accepts, since a larger one fires at once.
  expect(sync.options[0]).toMatchObject({ userID: "alice", context: { userId: "alice" }, auth: "narrow-sync-jwt", kvStore: "mem", hiddenTabDisconnectDelay: 2 ** 31 - 1 });
  sync.userId = "bob";
  view.rerender(<ZeroReadProvider>REST content</ZeroReadProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(2));
  expect(sync.close).toHaveBeenCalledTimes(1);
  expect(sync.options[1]).toMatchObject({ userID: "bob", context: { userId: "bob" } });
  view.unmount();
  expect(sync.close).toHaveBeenCalledTimes(2);
});

it.each(["task", "trial"])("retains a %s revocation marker when the sync connection closes", async (kind) => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json({ token: "sync-jwt", expires_at: 9999999999 })).mockResolvedValue(new Response(null, { status: 503 })));
    /** Observe content-free removal markers through the provider's credential refresh. */
    function Probe() {
      const task = useZeroTaskDisplay("task", true);
      const trial = useZeroTrialDisplay("trial", "agent/trajectory.json", true);
      return <><span data-testid="task">{JSON.stringify(task)}</span><span data-testid="trial">{JSON.stringify(trial)}</span></>;
    }
    const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(2));
    act(() => { for (const listener of sync.listeners) listener({ sourceRevision: "r1" }, "complete"); });
    act(() => { for (const listener of sync.listeners) listener(undefined, "complete"); });
    expect(screen.getByTestId(kind)).toHaveTextContent("zeroReadRevokedAt");
    await act(async () => { await vi.advanceTimersByTimeAsync(4 * 60_000); });
    expect(sync.close).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId(kind)).toHaveTextContent("zeroReadRevokedAt");
    view.unmount();
  } finally {
    vi.useRealTimers();
  }
});

it.each(["task", "trial"])("preserves %s subscription cleanup and resource isolation", async (kind) => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt" })));
  /** Observe one display lane while its subscription identity changes. */
  function Probe({ resourceId, artifactPath, enabled }: { resourceId: string; artifactPath: string; enabled: boolean }) {
    const task = useZeroTaskDisplay(resourceId, enabled && kind === "task");
    const trial = useZeroTrialDisplay(resourceId, artifactPath, enabled && kind === "trial");
    return <span data-testid="display">{JSON.stringify(kind === "task" ? task : trial) ?? "absent"}</span>;
  }
  /** Keep the provider mounted through resource, enablement, and identity transitions. */
  function Contents({ resourceId = "one", artifactPath = "agent/trajectory.json", enabled = true }: { resourceId?: string; artifactPath?: string; enabled?: boolean }) {
    return <ZeroReadProvider><Probe resourceId={resourceId} artifactPath={artifactPath} enabled={enabled} /></ZeroReadProvider>;
  }
  // A switch waits for the replica: an overlay (task) shows nothing, the trial lane reports pending.
  const waiting = kind === "trial" ? "pending" : "absent";
  const view = render(<Contents />);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => { sync.listeners[0](undefined, "complete"); });
  expect(screen.getByTestId("display")).toHaveTextContent("absent");
  act(() => { sync.listeners[0]({ sourceRevision: "private-one" }, "complete"); });
  expect(screen.getByTestId("display")).toHaveTextContent("private-one");
  view.rerender(<Contents resourceId="two" />);
  expect(screen.getByTestId("display")).toHaveTextContent(waiting);
  expect(screen.getByTestId("display")).not.toHaveTextContent("private-one");
  expect(sync.unsubscribe).toHaveBeenCalledTimes(1);
  expect(sync.destroy).toHaveBeenCalledTimes(1);
  act(() => { sync.listeners[1]({ sourceRevision: "private-two" }, "complete"); sync.listeners[1](undefined, "complete"); });
  expect(screen.getByTestId("display")).toHaveTextContent("zeroReadRevokedAt");
  act(() => { sync.listeners[1]({ sourceRevision: "reauthorized-two" }, "complete"); });
  expect(screen.getByTestId("display")).toHaveTextContent("reauthorized-two");
  expect(screen.getByTestId("display")).not.toHaveTextContent("zeroReadRevokedAt");
  view.rerender(<Contents resourceId="two" enabled={false} />);
  expect(screen.getByTestId("display")).toHaveTextContent("absent");
  expect(sync.destroy).toHaveBeenCalledTimes(2);
  view.rerender(<Contents resourceId="two" />);
  await waitFor(() => expect(sync.listeners).toHaveLength(3));
  act(() => { sync.listeners[2]({ sourceRevision: "private-alice" }, "complete"); sync.listeners[2](undefined, "complete"); });
  sync.userId = "bob";
  view.rerender(<Contents resourceId="two" />);
  expect(screen.getByTestId("display")).toHaveTextContent(waiting);
  expect(screen.getByTestId("display")).not.toHaveTextContent("private-alice");
  await waitFor(() => expect(sync.listeners).toHaveLength(4));
  act(() => { sync.listeners[3](undefined, "complete"); });
  expect(screen.getByTestId("display")).toHaveTextContent("absent");
  if (kind === "trial") {
    act(() => { sync.listeners[3]({ sourceRevision: "old-artifact" }, "complete"); });
    view.rerender(<Contents resourceId="two" artifactPath="other/trajectory.json" />);
    expect(screen.getByTestId("display")).toHaveTextContent(waiting);
    expect(screen.getByTestId("display")).not.toHaveTextContent("old-artifact");
  }
  view.unmount();
  expect(sync.destroy).toHaveBeenCalledTimes(sync.listeners.length);
  expect(sync.unsubscribe).toHaveBeenCalledTimes(sync.listeners.length);
});

it("walks an analysis's file pages and returns them once every page is complete", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  /** Show what the hook returns for one analysis. */
  function Probe() {
    const files = useZeroAnalysisFiles("a1", true);
    return <span data-testid="files">{Array.isArray(files) ? files.map((file) => file.path).join(",") : "pending"}</span>;
  }
  const row = (path: string) => ({ analysisId: "a1", path, digest: "sha256:x", sizeBytes: 3, narrative: true });
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ analysisId: "a1" });

  act(() => sync.listeners[0]([row("a.md"), row("b.md")], "complete"));
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(sync.queries[1]).toEqual({ analysisId: "a1", after: "b.md" });
  expect(screen.getByTestId("files")).toHaveTextContent("pending");

  act(() => sync.listeners[1]([row("c.md")], "complete"));
  expect(screen.getByTestId("files")).toHaveTextContent("a.md,b.md,c.md");
});

it("keeps a walked file list through a re-sync's partial page, as list reads keep their rows", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  /** Show the walked file list, or what the hook returns instead. */
  function Probe() {
    const files = useZeroAnalysisFiles("a1", true);
    return <span data-testid="files">{Array.isArray(files) ? files.map((file) => file.path).join(",") : JSON.stringify(files) ?? "rest"}</span>;
  }
  const row = (path: string) => ({ analysisId: "a1", path, digest: "sha256:x", sizeBytes: 3, narrative: true });
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([row("a.md")], "complete"));
  expect(screen.getByTestId("files")).toHaveTextContent("a.md");
  act(() => sync.listeners[0]([], "unknown"));
  expect(screen.getByTestId("files")).toHaveTextContent("a.md");
  act(() => sync.listeners[0]([row("b.md")], "complete"));
  expect(screen.getByTestId("files")).toHaveTextContent("b.md");
  expect(screen.getByTestId("files")).not.toHaveTextContent("a.md");
});

it("keeps a display row through a re-sync's partial answer, and takes a complete empty one as revocation", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  /** Show the trial display row the replica serves, or what the hook returns instead. */
  function Probe() { return <span data-testid="trial">{JSON.stringify(useZeroTrialDisplay("trial", "agent/trajectory.json", true))}</span>; }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]({ sourceRevision: "r1" }, "complete"));
  expect(screen.getByTestId("trial")).toHaveTextContent("r1");
  act(() => sync.listeners[0](undefined, "unknown"));
  expect(screen.getByTestId("trial")).toHaveTextContent("r1");
  act(() => sync.listeners[0](undefined, "complete"));
  expect(screen.getByTestId("trial")).toHaveTextContent("zeroReadRevokedAt");
});

it("returns a board's parts once they arrive complete, and a revocation when they go", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  /** Show what the hook returns for one board. */
  function Probe({ id }: { id: string }) {
    const parts = useZeroBoardParts(id, true);
    return <span data-testid="parts">{parts === ZERO_PENDING ? "pending" : parts === undefined ? "rest" : Array.isArray(parts) ? parts.map((p) => p.part).join(",") : "revoked"}</span>;
  }
  const view = render(<ZeroReadProvider><Probe id="b1" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ boardId: "b1" });
  act(() => sync.listeners[0]([{ boardId: "b1", part: '["board"]', digest: "d", content: {} }], "unknown"));
  expect(screen.getByTestId("parts")).toHaveTextContent("pending");
  act(() => sync.listeners[0]([{ boardId: "b1", part: '["board"]', digest: "d", content: {} }], "complete"));
  expect(screen.getByTestId("parts")).toHaveTextContent('["board"]');
  act(() => sync.listeners[0]([], "complete"));
  expect(screen.getByTestId("parts")).toHaveTextContent("revoked");
  view.rerender(<ZeroReadProvider><Probe id="b2" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  // Measured cold start: an empty "complete" comes before the grant replicates; still pending.
  act(() => sync.listeners[1]([], "complete"));
  expect(screen.getByTestId("parts")).toHaveTextContent("pending");
});

it("returns a campaign's tiles once they arrive complete, and a revocation when they go", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  /** Show what the hook returns for one campaign. */
  function Probe() {
    const tiles = useZeroCampaignTasks("c1", true);
    return <span data-testid="tiles">{tiles === ZERO_PENDING ? "pending" : tiles === undefined ? "rest" : Array.isArray(tiles) ? tiles.map((tile) => `${tile.ordinal}:${tile.state}`).join(",") : "revoked"}</span>;
  }
  /** A tile with only the fields this probe reads. */
  const tile = (ordinal: number, state: string) => ({ campaignId: "c1", taskId: `t${ordinal}`, ordinal, state });
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ campaignId: "c1" });
  expect(screen.getByTestId("tiles")).toHaveTextContent("pending");
  act(() => sync.listeners[0]([tile(0, "open")], "unknown"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("pending");
  // An empty read that has not finished proves nothing was removed.
  act(() => sync.listeners[0]([], "unknown"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("pending");
  act(() => sync.listeners[0]([tile(0, "open"), tile(1, "running")], "complete"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("0:open,1:running");
  act(() => sync.listeners[0]([tile(0, "finished"), tile(1, "running")], "complete"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("0:finished,1:running");
  act(() => sync.listeners[0]([], "complete"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("revoked");
});

it("asks for the campaign cards on screen by id", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  /** Show which cards the hook returned. */
  function Probe() {
    const cards = useZeroCampaignCards(["c1", "c2"], true);
    return <span data-testid="cards">{Array.isArray(cards) ? cards.map((card) => card.campaignId).join(",") : "pending"}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ campaignIds: ["c1", "c2"] });
  act(() => sync.listeners[0]([{ campaignId: "c1" }], "complete"));
  expect(screen.getByTestId("cards")).toHaveTextContent("c1");
});

it("keeps a list's rows through a disconnect and the reconnect's re-sync, until a complete answer replaces them (Q1)", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  /** Show which cards the hook returned. */
  function Probe() {
    const cards = useZeroCampaignCards(["c1"], true);
    return <span data-testid="cards">{Array.isArray(cards) ? cards.map((card) => card.campaignId).join(",") : "none"}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([{ campaignId: "c1" }], "complete"));
  expect(screen.getByTestId("cards")).toHaveTextContent("c1");
  act(() => connectTo("disconnected", "offline"));
  expect(screen.getByTestId("cards")).toHaveTextContent("c1");
  act(() => connectTo("connected"));
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  act(() => sync.listeners[1]([], "unknown"));
  expect(screen.getByTestId("cards")).toHaveTextContent("c1");
  act(() => sync.listeners[1]([{ campaignId: "c1" }, { campaignId: "c3" }], "complete"));
  expect(screen.getByTestId("cards")).toHaveTextContent("c1,c3");
});

/** The opener the hook takes, so a module-level one keeps the hook's effect from restarting. */
type OpenRows = Parameters<typeof useZeroRows<{ jobId: string }>>[1];
/** Open one id's view on the fake replica. */
const openRows: OpenRows = (zero, id) => zero.materialize({ id } as never, { ttl: 60 }) as ReturnType<OpenRows>;
/** A row as it is. */
const pickRow = <Row,>(row: Row): Row => row;

it.each([[true, "a1"], [false, "pending"]])("with keepWhilePending %s, a new id reads %s until its own first complete answer", async (keep, between) => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  /** Show what the hook returns for one id. */
  function Probe({ id }: { id: string }) {
    const rows = useZeroRows<{ jobId: string }>(id, openRows, pickRow, true, { keepWhilePending: keep });
    return <span data-testid="rows">{rows === ZERO_PENDING ? "pending" : Array.isArray(rows) ? rows.map((row) => row.jobId).join(",") : "rest"}</span>;
  }
  const view = render(<ZeroReadProvider><Probe id="a" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([{ jobId: "a1" }], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent("a1");
  view.rerender(<ZeroReadProvider><Probe id="b" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(screen.getByTestId("rows")).toHaveTextContent(between);
  // A partial answer for the new id proves nothing yet.
  act(() => sync.listeners[1]([], "unknown"));
  expect(screen.getByTestId("rows")).toHaveTextContent(between);
  act(() => sync.listeners[1]([{ jobId: "b1" }], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent("b1");
});

it.each([[true, "empty", "empty"], [false, "rest", "revoked"]])("with emptyIsAnswer %s, a complete empty answer reads %s first and %s after rows", async (answer, first, after) => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  /** Show what the hook returns for one id. */
  function Probe() {
    const rows = useZeroRows<{ jobId: string }>("a", openRows, pickRow, true, { emptyIsAnswer: answer });
    return <span data-testid="rows">{rows === ZERO_PENDING ? "pending" : rows === undefined ? "rest" : Array.isArray(rows) ? rows.map((row) => row.jobId).join(",") || "empty" : "revoked"}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent(first);
  act(() => sync.listeners[0]([{ jobId: "a1" }], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent("a1");
  // The last row going is an answer for a list, and a revocation for a read of something granted.
  act(() => sync.listeners[0]([], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent(after);
});

/** An empty answer is pending or an answer, so naming both is a type error rather than one policy silently winning. */
it("refuses to name both empty-answer policies", () => {
  // @ts-expect-error `emptyIsPending` and `emptyIsAnswer` cannot both be on.
  const both: NonNullable<Parameters<typeof useZeroRows>[4]> = { emptyIsPending: true, emptyIsAnswer: true };
  expect(both.keepWhilePending).toBeUndefined();
});

/** A stored run row with only the columns a cursor reads. */
const runRow = (jobId: string) => ({ jobId, row: {}, submittedAt: 1, statusRank: 0, hasReward: false, bestReward: undefined });
/** Show a hook's answer as the ids it holds or the word for what it returned instead. */
const shownRuns = (rows: unknown) => (rows === ZERO_PENDING ? "pending" : rows === undefined ? "rest" : Array.isArray(rows) ? rows.map((row) => row.jobId).join(",") || "empty" : "revoked");

it("opens the runs list by its args, answers an empty window, and holds the last window until a cursor's first answer", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  const cursor = { jobId: "a2", submittedAt: 1, statusRank: 0, hasReward: false, bestReward: null };
  /** Show what the hook returns for the first window or the one after a cursor. */
  function Probe({ after }: { after?: boolean }) {
    return <span data-testid="runs">{shownRuns(useZeroRunList(after ? { scope: {}, start: cursor } : { scope: {} }, true))}</span>;
  }
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ scope: {} });
  expect(screen.getByTestId("runs")).toHaveTextContent("pending");
  act(() => sync.listeners[0]([runRow("a1"), runRow("a2")], "complete"));
  expect(screen.getByTestId("runs")).toHaveTextContent("a1,a2");
  view.rerender(<ZeroReadProvider><Probe after /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(sync.queries[1]).toEqual({ scope: {}, start: cursor });
  expect(screen.getByTestId("runs")).toHaveTextContent("a1,a2");
  act(() => sync.listeners[1]([runRow("b1")], "complete"));
  expect(screen.getByTestId("runs")).toHaveTextContent("b1");
  act(() => sync.listeners[1]([], "complete"));
  expect(screen.getByTestId("runs")).toHaveTextContent("empty");
});

it("answers an empty first window as no runs, where a read of one granted row would wait", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  /** Show what the hook returns for a list that holds nothing. */
  function Probe() {
    return <span data-testid="runs">{shownRuns(useZeroRunList({ scope: {}, statuses: ["failed"] }, true))}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([], "complete"));
  expect(screen.getByTestId("runs")).toHaveTextContent("empty");
});

it("opens the in-flight runs by their args and leaves REST the answer when it is given none", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  /** Show what the hook returns for one scope, or for none a replica can take. */
  function Probe({ args }: { args?: { scope: { taskId: string } } }) {
    return <span data-testid="runs">{shownRuns(useZeroActiveRuns(args, true))}</span>;
  }
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  expect(screen.getByTestId("runs")).toHaveTextContent("rest");
  expect(sync.queries).toHaveLength(0);
  view.rerender(<ZeroReadProvider><Probe args={{ scope: { taskId: "t1" } }} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ scope: { taskId: "t1" } });
  act(() => sync.listeners[0]([runRow("r1"), runRow("r2")], "complete"));
  expect(screen.getByTestId("runs")).toHaveTextContent("r1,r2");
  act(() => sync.listeners[0]([], "complete"));
  expect(screen.getByTestId("runs")).toHaveTextContent("empty");
});

it.each([["list", (args: object) => useZeroRunList(args, true)], ["in-flight set", (args: object) => useZeroActiveRuns(args, true)]])(
  "reads REST while a mounted replica cannot connect, and keeps the %s it showed through a disconnect", async (_name, read) => {
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
    sync.connection = "connecting";
    sync.reason = "ConnectTimeout";
    /** Show what the hook returns while the replica cannot connect. */
    function Probe() {
      return <span data-testid="runs">{shownRuns(read({ scope: {} }))}</span>;
    }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.options).toHaveLength(1));
    expect(screen.getByTestId("runs")).toHaveTextContent("rest");
    act(() => connectTo("connected"));
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    act(() => sync.listeners[0]([runRow("a1")], "complete"));
    expect(screen.getByTestId("runs")).toHaveTextContent("a1");
    act(() => connectTo("disconnected", "offline"));
    expect(screen.getByTestId("runs")).toHaveTextContent("a1");
  });

it("reads REST for a runs list only where no replica is mounted", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => { throw new Error("sync down"); }));
  /** Show what the hook returns while no replica can be mounted. */
  function Probe() {
    return <span data-testid="runs">{shownRuns(useZeroRunList({ scope: {} }, true))}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(screen.getByTestId("runs")).toHaveTextContent("rest"));
});

it("opens the searched runs by id, and opens nothing for none", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  /** Show what the hook returns for the ids a search names. */
  function Probe({ ids }: { ids: string[] }) {
    return <span data-testid="runs">{shownRuns(useZeroRunsByIds(ids, true))}</span>;
  }
  const view = render(<ZeroReadProvider><Probe ids={[]} /></ZeroReadProvider>);
  expect(screen.getByTestId("runs")).toHaveTextContent("rest");
  expect(sync.queries).toHaveLength(0);
  view.rerender(<ZeroReadProvider><Probe ids={["r1", "r2"]} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ jobIds: ["r1", "r2"] });
  act(() => sync.listeners[0]([runRow("r2"), runRow("r1")], "complete"));
  expect(screen.getByTestId("runs")).toHaveTextContent("r2,r1");
});

it("copies a stored run row's reward as null when the column is empty", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  /** Show the reward the hook returns for one run. */
  function Probe() {
    const rows = useZeroRunsByIds(["r1"], true);
    return <span data-testid="reward">{Array.isArray(rows) ? String(rows[0].bestReward) : "pending"}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([runRow("r1")], "complete"));
  expect(screen.getByTestId("reward")).toHaveTextContent("null");
});

it("asks for the issues on screen by id", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  /** Show which issues the hook returned. */
  function Probe() {
    const issues = useZeroImprovementIssues(["i1", "i2"], true);
    return <span data-testid="issues">{Array.isArray(issues) ? issues.map((issue) => issue.state).join(",") : "pending"}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ issueIds: ["i1", "i2"] });
  act(() => sync.listeners[0]([{ issueId: "i1", state: "resolved" }], "complete"));
  expect(screen.getByTestId("issues")).toHaveTextContent("resolved");
});

it("reopens later file pages when an earlier page's last path moves", async () => {
  // Review (#1141): a later page kept its old cursor, so a changed first page returned duplicates.
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  /** Show what the hook returns for one analysis. */
  function Probe() {
    const files = useZeroAnalysisFiles("a1", true);
    return <span data-testid="files">{Array.isArray(files) ? files.map((file) => file.path).join(",") : "pending"}</span>;
  }
  const row = (path: string) => ({ analysisId: "a1", path, digest: "sha256:x", sizeBytes: 3, narrative: true });
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([row("a.md"), row("b.md")], "complete"));
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  act(() => sync.listeners[1]([row("c.md")], "complete"));

  act(() => sync.listeners[0]([row("a.md"), row("c.md")], "complete"));

  await waitFor(() => expect(sync.listeners).toHaveLength(3));
  expect(sync.queries[2]).toEqual({ analysisId: "a1", after: "c.md" });
  expect(sync.destroy).toHaveBeenCalledTimes(1);
  act(() => sync.listeners[2]([], "complete"));
  expect(screen.getByTestId("files")).toHaveTextContent("a.md,c.md");
});

// The text zero-cache's checkClientSchema sends in a SchemaVersionNotSupported error (Zero 1.10).
const SKEW_MESSAGE = 'The "analysisFiles" table does not exist or is not one of the replicated tables: "comparison_reads","job_submissions","run_groups".';

it.each(["SchemaVersionNotSupported", "VersionNotSupported", "NewClientGroup"])("%s falls back to REST and retries without reloading the page", async (type) => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt" })));
  const reload = vi.fn();
  vi.stubGlobal("location", { reload });
  /** Show whether the replica answers or REST must. */
  function Probe() { return <span data-testid="files">{JSON.stringify(useZeroAnalysisFiles("a1", true)) ?? "rest"}</span>; }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  const onUpdateNeeded = sync.options[0].onUpdateNeeded as (reason: { type: string; message: string }) => void;
  expect(onUpdateNeeded).toBeTypeOf("function");
  act(() => { onUpdateNeeded({ type, message: SKEW_MESSAGE }); });
  expect(reload).not.toHaveBeenCalled();
  expect(sync.close).toHaveBeenCalledTimes(1);
  expect(screen.getByTestId("files")).toHaveTextContent("rest");
  await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
  await waitFor(() => expect(sync.options).toHaveLength(2));
  expect(reload).not.toHaveBeenCalled();
});

it("a token refresh still in flight when skew drops the client waits for the 30-second retry", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  let release: (() => void) | undefined;
  let calls = 0;
  vi.stubGlobal("fetch", vi.fn(async () => {
    calls += 1;
    if (calls === 2) await new Promise<void>((resolve) => { release = resolve; });
    return Response.json({ token: "sync-jwt" });
  }));
  render(<ZeroReadProvider><span /></ZeroReadProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  await act(async () => { await vi.advanceTimersByTimeAsync(4 * 60_000); });
  await waitFor(() => expect(release).toBeTypeOf("function"));
  const onUpdateNeeded = sync.options[0].onUpdateNeeded as (reason: { type: string; message: string }) => void;
  act(() => { onUpdateNeeded({ type: "SchemaVersionNotSupported", message: SKEW_MESSAGE }); });
  await act(async () => { release!(); await vi.advanceTimersByTimeAsync(1_000); });
  expect(sync.options).toHaveLength(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
  await waitFor(() => expect(sync.options).toHaveLength(2));
});

it("a skew in the same batch as a revocation keeps the revocation boundary", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt" })));
  let invalidateClient: ((client: never) => void) | undefined;
  let client: unknown;
  /** Expose the provider's invalidation and client, and show what the file hook returns. */
  function Probe() {
    const invalidate = useInvalidateZeroReadClient();
    const current = useZeroReadClient();
    useEffect(() => { invalidateClient = invalidate; client = current ?? client; });
    return <span data-testid="files">{JSON.stringify(useZeroAnalysisFiles("a1", true)) ?? "rest"}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(client).toBeDefined());
  const onUpdateNeeded = sync.options[0].onUpdateNeeded as (reason: { type: string; message: string }) => void;
  act(() => {
    invalidateClient!(client as never);
    onUpdateNeeded({ type: "SchemaVersionNotSupported", message: SKEW_MESSAGE });
  });
  expect(screen.getByTestId("files")).toHaveTextContent("zeroReadRevokedAt");
});

/** Show what a list hook returns: the replica's rows, a pending wait, REST, or a revocation. */
function TilesProbe() {
  const tiles = useZeroCampaignTasks("c1", true);
  return <span data-testid="tiles">{tiles === ZERO_PENDING ? "pending" : tiles === undefined ? "rest" : Array.isArray(tiles) ? tiles.map((tile) => tile.taskId).join(",") : "revoked"}</span>;
}

it("a list read holds one subscription to the replica's connection", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  render(<ZeroReadProvider><TilesProbe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.connectionListeners.size).toBe(1);
});

it("waits while the provider starts its replica, and reads REST once the start fails", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  let fail: (() => void) | undefined;
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((_, reject) => { fail = () => reject(new Error("sync down")); })));
  render(<ZeroReadProvider><TilesProbe /></ZeroReadProvider>);
  await waitFor(() => expect(fail).toBeTypeOf("function"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("pending");
  await act(async () => { fail!(); });
  await waitFor(() => expect(screen.getByTestId("tiles")).toHaveTextContent("rest"));
});

it("waits for a connected replica's complete answer, and keeps the rows it showed through a reconnect (Q1)", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  const tile = { campaignId: "c1", taskId: "t0", ordinal: 0, state: "open" };
  render(<ZeroReadProvider><TilesProbe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([], "unknown"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("pending");
  act(() => sync.listeners[0]([tile], "complete"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("t0");
  act(() => connectTo("connecting", "AbruptClose"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("t0");
  act(() => connectTo("connected"));
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  // The reconnect's re-sync answers partially first; the shown rows stay until a complete answer.
  act(() => sync.listeners[1]([], "unknown"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("t0");
});

it("waits through the replica's first connect attempt, and reads REST once an attempt fails", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
  sync.connection = "connecting";
  render(<ZeroReadProvider><TilesProbe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  expect(screen.getByTestId("tiles")).toHaveTextContent("pending");
  act(() => connectTo("connecting", "ConnectTimeout"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("rest");
});

it("backs off a repeated schema skew: the second retry waits 60 s, not 30 s", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt" })));
    render(<ZeroReadProvider><span /></ZeroReadProvider>);
    await waitFor(() => expect(sync.options).toHaveLength(1));
    /** Report a schema skew on the *index*th client the provider made. */
    const skew = (index: number) => (sync.options[index].onUpdateNeeded as (reason: { type: string; message: string }) => void)({ type: "SchemaVersionNotSupported", message: SKEW_MESSAGE });
    act(() => skew(0));
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    await waitFor(() => expect(sync.options).toHaveLength(2));
    act(() => skew(1));
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(sync.options).toHaveLength(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    await waitFor(() => expect(sync.options).toHaveLength(3));
  } finally {
    vi.useRealTimers();
  }
});
it("starts the backoff over once a client has run a whole refresh interval unskewed", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt" })));
    render(<ZeroReadProvider><span /></ZeroReadProvider>);
    await waitFor(() => expect(sync.options).toHaveLength(1));
    /** Report a schema skew on the *index*th client the provider made. */
    const skew = (index: number) => (sync.options[index].onUpdateNeeded as (reason: { type: string; message: string }) => void)({ type: "SchemaVersionNotSupported", message: SKEW_MESSAGE });
    act(() => skew(0));
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    await waitFor(() => expect(sync.options).toHaveLength(2));
    // The second client runs its four-minute refresh with no skew: it is healthy.
    await act(async () => { await vi.advanceTimersByTimeAsync(4 * 60_000); });
    act(() => skew(1));
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    await waitFor(() => expect(sync.options).toHaveLength(3));
  } finally {
    vi.useRealTimers();
  }
});

it("caps a long skew backoff at the longest delay a timer takes, so it never fires at once", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt" })));
    render(<ZeroReadProvider><span /></ZeroReadProvider>);
    await waitFor(() => expect(sync.options).toHaveLength(1));
    /** Report a schema skew on the *index*th client the provider made. */
    const skew = (index: number) => (sync.options[index].onUpdateNeeded as (reason: { type: string; message: string }) => void)({ type: "SchemaVersionNotSupported", message: SKEW_MESSAGE });
    // Seventeen skews in a row, each retry waiting twice the last; the eighteenth would wait past 2^31 - 1 ms.
    for (let n = 1; n <= 17; n++) {
      act(() => skew(n - 1));
      await act(async () => { await vi.advanceTimersByTimeAsync(30_000 * 2 ** (n - 1)); });
      await waitFor(() => expect(sync.options).toHaveLength(n + 1));
    }
    act(() => skew(17));
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(sync.options).toHaveLength(18);
  } finally {
    vi.useRealTimers();
  }
});

/** Margin so the clock's drift under `shouldAdvanceTime` never decides which side of the deadline a check lands on. */
const MARGIN_MS = 500;
/** Advance the fake clock by *ms*, letting the state its timers set settle. */
const elapse = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
/** A connected replica that will deliver nothing until a test says so, under a clock the test moves. */
const slowReplica = () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt", expires_at: 9999999999 })));
};
/** Show a read's answer: pending, REST, its rows' ids or paths, or its one row as JSON (which holds a revocation marker's name). */
const shownRead = (answer: unknown) => (answer === ZERO_PENDING ? "pending" : answer === undefined ? "rest" : Array.isArray(answer) ? answer.map((row) => row.jobId ?? row.path).join(",") || "empty" : JSON.stringify(answer));
/** The three producers that share the deadline, each with rows it can be given and the text those rows show. */
const READS = [
  { name: "list (useZeroRows)", useRead: () => useZeroRunList({ scope: {} }, true), rows: [runRow("a1")], shows: "a1" },
  { name: "trial display (useZeroDisplay)", useRead: () => useZeroTrialDisplay("t1", "agent/trajectory.json", true), rows: { sourceRevision: "r1" }, shows: "r1" },
  { name: "analysis files (useZeroAnalysisFiles)", useRead: () => useZeroAnalysisFiles("a1", true), rows: [{ analysisId: "a1", path: "a.md", digest: "sha256:x", sizeBytes: 3, narrative: true }], shows: "a.md" },
];
/** The deadline's cases by read state, viewer, client and lifecycle, one row per test below (the leaderboard page's are in its own file). */
const DEADLINE_CASES = {
  "1": "waiting on a connected replica: REST at the deadline, the client stays, the replica's rows then replace REST's",
  "2": "waiting, the client late (mint in flight): REST at the deadline, and it stays on screen when the client mounts",
  "3": "waiting, the mint hangs: REST at the deadline, not at the mint's own 10 s",
  "4": "rows shown: they stay past the deadline, and nothing reads REST",
  "5": "rows shown, the connection lost: they stay past the deadline",
  "6": "held rows (keepWhilePending), the next window silent: the held rows stay, nothing reads REST",
  "7": "held empty window, the next window silent: it shows until the deadline, then REST answers",
  "8": "a complete empty answer (emptyIsAnswer): it is an answer, so it stays and nothing reads REST",
  "9": "a grant still on its way (emptyIsPending): REST at the deadline, the replica's rows then replace REST's",
  "10": "a revocation marker: it outranks the deadline and stays",
  "11": "a viewer switch after the fallback: the new viewer's replica gets a wait of its own",
  "12": "rows shown, then a viewer switch: the old viewer's rows go, and the new viewer gets a wait of its own",
  "13": "held rows, then a viewer and id switch: no old rows show, and the new viewer gets a wait of its own",
  "14": "an id switch for the same viewer: the next id gets a wait of its own",
  "15": "an unmount during the wait: the timer is cleared",
  "16": "a remount after the fallback: it waits a full deadline again",
  "17": "disabled, then enabled: REST while disabled, a fresh wait once enabled, each time",
  "18": "the Runs list: exactly one REST read at the deadline, then the replica's rows with no other",
  "19": "the runs refusals and the replica flag: they do not change at the deadline",
} as const;
/** The table rows that have a test, filled as the tests below register. */
const covered = new Set<string>();
/** A test of one table row, titled by it. */
const deadlineCase = (row: keyof typeof DEADLINE_CASES, run: () => Promise<void>) => { covered.add(row); it(`row ${row}: ${DEADLINE_CASES[row]}`, run); };
/** A test of one table row, run once for each of the three reads. */
const deadlineCaseEach = (row: keyof typeof DEADLINE_CASES, run: (read: (typeof READS)[number]) => Promise<void>) => { covered.add(row); it.each(READS)(`row ${row}: ${DEADLINE_CASES[row]} ($name)`, run); };

deadlineCase("3", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
    // A mint that never answers, as fetch behaves: only its signal ends it.
    vi.stubGlobal("fetch", vi.fn((_url: string, init: RequestInit) => new Promise((_resolve, reject) => {
      init.signal?.addEventListener("abort", () => reject(new DOMException("The operation was aborted.", "AbortError")));
    })));
    /** Show whether the board-parts read waits, reads REST, or has rows. */
    function Probe() {
      const parts = useZeroBoardParts("b1", true);
      return <span data-testid="parts">{parts === ZERO_PENDING ? "pending" : parts === undefined ? "rest" : "rows"}</span>;
    }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    expect(screen.getByTestId("parts")).toHaveTextContent("pending");
    await act(async () => { await vi.advanceTimersByTimeAsync(ZERO_WAIT_DEADLINE_MS - 500); });
    expect(screen.getByTestId("parts")).toHaveTextContent("pending");
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    expect(screen.getByTestId("parts")).toHaveTextContent("rest");
    // The mint's own 10 s deadline then ends it, and REST keeps answering.
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(screen.getByTestId("parts")).toHaveTextContent("rest");
  } finally {
    vi.useRealTimers();
  }
});

deadlineCase("1", async () => {
  slowReplica();
  try {
    /** Show what the runs list returns. */
    function Probe() { return <span data-testid="runs">{shownRuns(useZeroRunList({ scope: {} }, true))}</span>; }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    await elapse(ZERO_WAIT_DEADLINE_MS - MARGIN_MS);
    expect(screen.getByTestId("runs")).toHaveTextContent("pending");
    await elapse(2 * MARGIN_MS);
    expect(screen.getByTestId("runs")).toHaveTextContent("rest");
    // Slow is not failed: the client stays, and nothing reconnects or retries because of the deadline.
    expect(sync.options).toHaveLength(1);
    expect(sync.close).not.toHaveBeenCalled();
    expect(sync.connect).not.toHaveBeenCalled();
    act(() => sync.listeners[0]([runRow("a1")], "complete"));
    expect(screen.getByTestId("runs")).toHaveTextContent("a1");
  } finally {
    vi.useRealTimers();
  }
});

deadlineCaseEach("1", async ({ useRead }) => {
  slowReplica();
  try {
    /** Show what one read returns. */
    function Probe() { return <span data-testid="read">{shownRead(useRead())}</span>; }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    await elapse(ZERO_WAIT_DEADLINE_MS - MARGIN_MS);
    expect(screen.getByTestId("read")).toHaveTextContent("pending");
    await elapse(2 * MARGIN_MS);
    expect(screen.getByTestId("read")).toHaveTextContent("rest");
  } finally {
    vi.useRealTimers();
  }
});

deadlineCase("9", async () => {
  slowReplica();
  try {
    /** Show whether the board-parts read waits, reads REST, or has rows. */
    function Probe() {
      const parts = useZeroBoardParts("b1", true);
      return <span data-testid="parts">{parts === ZERO_PENDING ? "pending" : parts === undefined ? "rest" : "rows"}</span>;
    }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    // A replicated board always has parts, so an empty first answer is the grant not yet in.
    act(() => sync.listeners[0]([], "complete"));
    await elapse(ZERO_WAIT_DEADLINE_MS - MARGIN_MS);
    expect(screen.getByTestId("parts")).toHaveTextContent("pending");
    await elapse(2 * MARGIN_MS);
    expect(screen.getByTestId("parts")).toHaveTextContent("rest");
    act(() => sync.listeners[0]([{ part: "tasks", digest: "d1", content: {} }], "complete"));
    expect(screen.getByTestId("parts")).toHaveTextContent("rows");
  } finally {
    vi.useRealTimers();
  }
});

deadlineCaseEach("4", async ({ useRead, rows, shows }) => {
  slowReplica();
  try {
    /** Show what one read returns. */
    function Probe() { return <span data-testid="read">{shownRead(useRead())}</span>; }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    await elapse(1_000);
    act(() => sync.listeners[0](rows, "complete"));
    await elapse(ZERO_WAIT_DEADLINE_MS + MARGIN_MS);
    expect(screen.getByTestId("read")).toHaveTextContent(shows);
  } finally {
    vi.useRealTimers();
  }
});

deadlineCase("5", async () => {
  slowReplica();
  try {
    /** Show what the runs list returns. */
    function Probe() { return <span data-testid="runs">{shownRuns(useZeroRunList({ scope: {} }, true))}</span>; }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    act(() => sync.listeners[0]([runRow("a1")], "complete"));
    act(() => connectTo("connecting", "lost"));
    await elapse(ZERO_WAIT_DEADLINE_MS + MARGIN_MS);
    expect(screen.getByTestId("runs")).toHaveTextContent("a1");
  } finally {
    vi.useRealTimers();
  }
});

deadlineCase("14", async () => {
  slowReplica();
  try {
    /** Show what the list returns for one id. */
    function Probe({ id }: { id: string }) { return <span data-testid="rows">{shownRuns(useZeroRows<{ jobId: string }>(id, openRows, pickRow, true))}</span>; }
    const view = render(<ZeroReadProvider><Probe id="a" /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    await elapse(ZERO_WAIT_DEADLINE_MS + MARGIN_MS);
    expect(screen.getByTestId("rows")).toHaveTextContent("rest");
    view.rerender(<ZeroReadProvider><Probe id="b" /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(2));
    expect(screen.getByTestId("rows")).toHaveTextContent("pending");
    await elapse(ZERO_WAIT_DEADLINE_MS - MARGIN_MS);
    expect(screen.getByTestId("rows")).toHaveTextContent("pending");
    await elapse(2 * MARGIN_MS);
    expect(screen.getByTestId("rows")).toHaveTextContent("rest");
  } finally {
    vi.useRealTimers();
  }
});

deadlineCase("7", async () => {
  slowReplica();
  try {
    /** Show what one window of the list returns, keeping the last window until its own first answer. */
    function Probe({ id }: { id: string }) { return <span data-testid="rows">{shownRuns(useZeroRows<{ jobId: string }>(id, openRows, pickRow, true, { emptyIsAnswer: true, keepWhilePending: true }))}</span>; }
    const view = render(<ZeroReadProvider><Probe id="a" /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    act(() => sync.listeners[0]([], "complete"));
    expect(screen.getByTestId("rows")).toHaveTextContent("empty");
    view.rerender(<ZeroReadProvider><Probe id="b" /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(2));
    expect(screen.getByTestId("rows")).toHaveTextContent("empty");
    await elapse(ZERO_WAIT_DEADLINE_MS - MARGIN_MS);
    expect(screen.getByTestId("rows")).toHaveTextContent("empty");
    await elapse(2 * MARGIN_MS);
    expect(screen.getByTestId("rows")).toHaveTextContent("rest");
  } finally {
    vi.useRealTimers();
  }
});

deadlineCaseEach("2", async ({ useRead }) => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  let release: () => void = () => undefined;
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((resolve) => { release = () => resolve(Response.json({ token: "sync-jwt", expires_at: 9999999999 })); })));
  try {
    /** Show what one read returns. */
    function Probe() { return <span data-testid="read">{shownRead(useRead())}</span>; }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await elapse(ZERO_WAIT_DEADLINE_MS + MARGIN_MS);
    expect(screen.getByTestId("read")).toHaveTextContent("rest");
    release();
    await waitFor(() => expect(sync.options).toHaveLength(1));
    expect(screen.getByTestId("read")).toHaveTextContent("rest");
  } finally {
    vi.useRealTimers();
  }
});

deadlineCaseEach("11", async ({ useRead }) => {
  slowReplica();
  try {
    /** Show what one read returns. */
    function Probe() { return <span data-testid="read">{shownRead(useRead())}</span>; }
    const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    await elapse(ZERO_WAIT_DEADLINE_MS + MARGIN_MS);
    expect(screen.getByTestId("read")).toHaveTextContent("rest");
    sync.userId = "bob";
    view.rerender(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.options).toHaveLength(2));
    expect(screen.getByTestId("read")).toHaveTextContent("pending");
    await elapse(ZERO_WAIT_DEADLINE_MS - MARGIN_MS);
    expect(screen.getByTestId("read")).toHaveTextContent("pending");
    await elapse(2 * MARGIN_MS);
    expect(screen.getByTestId("read")).toHaveTextContent("rest");
  } finally {
    vi.useRealTimers();
  }
});

deadlineCaseEach("12", async ({ useRead, rows, shows }) => {
  slowReplica();
  try {
    /** Show what one read returns. */
    function Probe() { return <span data-testid="read">{shownRead(useRead())}</span>; }
    const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    act(() => sync.listeners[0](rows, "complete"));
    expect(screen.getByTestId("read")).toHaveTextContent(shows);
    sync.userId = "bob";
    view.rerender(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.options).toHaveLength(2));
    expect(screen.getByTestId("read")).toHaveTextContent("pending");
    await elapse(ZERO_WAIT_DEADLINE_MS - MARGIN_MS);
    expect(screen.getByTestId("read")).toHaveTextContent("pending");
    await elapse(2 * MARGIN_MS);
    expect(screen.getByTestId("read")).toHaveTextContent("rest");
  } finally {
    vi.useRealTimers();
  }
});

deadlineCase("6", async () => {
  slowReplica();
  try {
    /** Show one window of the list, keeping the last window until its own first answer. */
    function Probe({ id }: { id: string }) { return <span data-testid="rows">{shownRead(useZeroRows<{ jobId: string }>(id, openRows, pickRow, true, { emptyIsAnswer: true, keepWhilePending: true }))}</span>; }
    const view = render(<ZeroReadProvider><Probe id="a" /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    act(() => sync.listeners[0]([{ jobId: "a1" }], "complete"));
    view.rerender(<ZeroReadProvider><Probe id="b" /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(2));
    await elapse(ZERO_WAIT_DEADLINE_MS + MARGIN_MS);
    expect(screen.getByTestId("rows")).toHaveTextContent(/^a1$/);
  } finally {
    vi.useRealTimers();
  }
});

deadlineCase("8", async () => {
  slowReplica();
  try {
    /** Show one list that takes a complete empty answer as its answer. */
    function Probe() { return <span data-testid="rows">{shownRead(useZeroRows<{ jobId: string }>("a", openRows, pickRow, true, { emptyIsAnswer: true }))}</span>; }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    act(() => sync.listeners[0]([], "complete"));
    expect(screen.getByTestId("rows")).toHaveTextContent(/^empty$/);
    await elapse(ZERO_WAIT_DEADLINE_MS + MARGIN_MS);
    expect(screen.getByTestId("rows")).toHaveTextContent(/^empty$/);
  } finally {
    vi.useRealTimers();
  }
});

deadlineCase("10", async () => {
  slowReplica();
  try {
    /** Show a display row and a list that each lose a granted row. */
    function Probe() {
      return <><span data-testid="display">{shownRead(useZeroTrialDisplay("t1", "agent/trajectory.json", true))}</span><span data-testid="rows">{shownRead(useZeroRows<{ jobId: string }>("a", openRows, pickRow, true))}</span></>;
    }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(2));
    act(() => { sync.listeners[0]({ sourceRevision: "r1" }, "complete"); sync.listeners[1]([{ jobId: "a1" }], "complete"); });
    act(() => { sync.listeners[0](undefined, "complete"); sync.listeners[1]([], "complete"); });
    expect(screen.getByTestId("display")).toHaveTextContent("zeroReadRevokedAt");
    expect(screen.getByTestId("rows")).toHaveTextContent("zeroReadRevokedAt");
    await elapse(ZERO_WAIT_DEADLINE_MS + MARGIN_MS);
    expect(screen.getByTestId("display")).toHaveTextContent("zeroReadRevokedAt");
    expect(screen.getByTestId("rows")).toHaveTextContent("zeroReadRevokedAt");
  } finally {
    vi.useRealTimers();
  }
});

deadlineCase("13", async () => {
  slowReplica();
  try {
    /** Show one window of the list, keeping the last window until its own first answer. */
    function Probe({ id }: { id: string }) { return <span data-testid="rows">{shownRead(useZeroRows<{ jobId: string }>(id, openRows, pickRow, true, { emptyIsAnswer: true, keepWhilePending: true }))}</span>; }
    const view = render(<ZeroReadProvider><Probe id="a" /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    act(() => sync.listeners[0]([{ jobId: "a1" }], "complete"));
    sync.userId = "bob";
    view.rerender(<ZeroReadProvider><Probe id="b" /></ZeroReadProvider>);
    await waitFor(() => expect(sync.options).toHaveLength(2));
    expect(screen.getByTestId("rows")).toHaveTextContent(/^pending$/);
    await elapse(ZERO_WAIT_DEADLINE_MS - MARGIN_MS);
    expect(screen.getByTestId("rows")).toHaveTextContent(/^pending$/);
    await elapse(2 * MARGIN_MS);
    expect(screen.getByTestId("rows")).toHaveTextContent(/^rest$/);
  } finally {
    vi.useRealTimers();
  }
});

deadlineCase("15", async () => {
  slowReplica();
  try {
    /** Show what the runs list returns. */
    function Probe() { return <span data-testid="read">{shownRead(useZeroRunList({ scope: {} }, true))}</span>; }
    const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    const waiting = vi.getTimerCount();
    view.rerender(<ZeroReadProvider>{null}</ZeroReadProvider>);
    expect(vi.getTimerCount()).toBe(waiting - 1);
  } finally {
    vi.useRealTimers();
  }
});

deadlineCase("16", async () => {
  slowReplica();
  try {
    /** Show what the runs list returns. */
    function Probe() { return <span data-testid="read">{shownRead(useZeroRunList({ scope: {} }, true))}</span>; }
    const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    await elapse(ZERO_WAIT_DEADLINE_MS + MARGIN_MS);
    expect(screen.getByTestId("read")).toHaveTextContent(/^rest$/);
    view.rerender(<ZeroReadProvider>{null}</ZeroReadProvider>);
    view.rerender(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(2));
    expect(screen.getByTestId("read")).toHaveTextContent(/^pending$/);
    await elapse(ZERO_WAIT_DEADLINE_MS - MARGIN_MS);
    expect(screen.getByTestId("read")).toHaveTextContent(/^pending$/);
    await elapse(2 * MARGIN_MS);
    expect(screen.getByTestId("read")).toHaveTextContent(/^rest$/);
  } finally {
    vi.useRealTimers();
  }
});

deadlineCase("17", async () => {
  slowReplica();
  try {
    /** Show one list that a page turns on and off. */
    function Probe({ enabled }: { enabled: boolean }) { return <span data-testid="rows">{shownRead(useZeroRows<{ jobId: string }>("a", openRows, pickRow, enabled))}</span>; }
    const view = render(<ZeroReadProvider><Probe enabled={false} /></ZeroReadProvider>);
    expect(screen.getByTestId("rows")).toHaveTextContent(/^rest$/);
    await elapse(ZERO_WAIT_DEADLINE_MS + MARGIN_MS);
    for (const round of [1, 2]) {
      view.rerender(<ZeroReadProvider><Probe enabled /></ZeroReadProvider>);
      await waitFor(() => expect(sync.listeners).toHaveLength(round));
      expect(screen.getByTestId("rows")).toHaveTextContent(/^pending$/);
      await elapse(ZERO_WAIT_DEADLINE_MS - MARGIN_MS);
      expect(screen.getByTestId("rows")).toHaveTextContent(/^pending$/);
      await elapse(2 * MARGIN_MS);
      expect(screen.getByTestId("rows")).toHaveTextContent(/^rest$/);
      view.rerender(<ZeroReadProvider><Probe enabled={false} /></ZeroReadProvider>);
      expect(screen.getByTestId("rows")).toHaveTextContent(/^rest$/);
    }
  } finally {
    vi.useRealTimers();
  }
});

/** A stored run as the replica delivers it: the public run json in `row`, with its sort columns. */
const storedRun = (n: number) => ({ jobId: `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`, submittedAt: 1_000_000 - n, statusRank: 4, hasReward: true, bestReward: 1, row: {
  job_id: `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`, task_id: `00000000-0000-4000-8000-${String(1000 + n).padStart(12, "0")}`, task_name: `task-${n}`, task_org: "example",
  dataset_id: "00000000-0000-4000-8000-000000009000", dataset_name: "example/bench", agents: ["codex"], models: ["gpt-5.4"], status: "succeeded", cancel_requested_at: null, best_reward: 1,
  solved: true, cost_usd: 0.1, last_error: null, submitted_at: "2026-08-27T02:15:00Z", started_at: null, finished_at: null, submitted_by: "viewer", trial_ids: [], human_preference: null } });

deadlineCase("18", async () => {
  slowReplica();
  installFakeEventSource();
  try {
    const fetchRuns = vi.spyOn(api, "fetchRuns").mockResolvedValue({ items: [], total: 0, limit: 50, offset: 0 } as unknown as api.RunPage);
    const { Wrapper } = liveWrapper();
    const { result } = renderHook(() => useRuns("viewer", {}), { wrapper: ({ children }) => <ZeroReadProvider><Wrapper>{children}</Wrapper></ZeroReadProvider> });
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    await elapse(ZERO_WAIT_DEADLINE_MS - MARGIN_MS);
    expect(fetchRuns).not.toHaveBeenCalled();
    await elapse(2 * MARGIN_MS);
    await waitFor(() => expect(fetchRuns).toHaveBeenCalledTimes(1));
    act(() => sync.listeners[0]([storedRun(1)], "complete"));
    await waitFor(() => expect(result.current.data?.items.map((run) => run.jobId)).toEqual([storedRun(1).jobId]));
    await elapse(ZERO_WAIT_DEADLINE_MS);
    expect(fetchRuns).toHaveBeenCalledTimes(1);
  } finally {
    vi.restoreAllMocks();
    vi.useRealTimers();
  }
});

deadlineCase("19", async () => {
  slowReplica();
  installFakeEventSource();
  try {
    const fetchRuns = vi.spyOn(api, "fetchRuns").mockResolvedValue(undefined);
    const fetchActive = vi.spyOn(api, "fetchActiveRuns").mockResolvedValue(undefined);
    const { Wrapper } = liveWrapper();
    const { result } = renderHook(() => ({ replica: useZeroReplica(), list: useRuns("viewer", { offset: 50 }), active: useActiveRuns("viewer", { limit: 5 }) }),
      { wrapper: ({ children }) => <ZeroReadProvider><Wrapper>{children}</Wrapper></ZeroReadProvider> });
    await waitFor(() => expect(result.current.replica).toBe(true));
    /** The messages the two pages refuse with; one is undefined once its page stops refusing. */
    const refusals = () => [result.current.list.error?.message, result.current.active.error?.message];
    const before = refusals();
    expect(before.every(Boolean)).toBe(true);
    await elapse(ZERO_WAIT_DEADLINE_MS + MARGIN_MS);
    expect(result.current.replica).toBe(true);
    expect(refusals()).toEqual(before);
    expect(fetchRuns).not.toHaveBeenCalled();
    expect(fetchActive).not.toHaveBeenCalled();
  } finally {
    vi.restoreAllMocks();
    vi.useRealTimers();
  }
});

it("has a test for every row of the deadline table", () => {
  expect([...covered].sort()).toEqual(Object.keys(DEADLINE_CASES).sort());
});
