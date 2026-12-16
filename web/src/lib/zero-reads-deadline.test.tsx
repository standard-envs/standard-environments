import { act, render, renderHook, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import * as api from "@/data/runs-client";
import { useActiveRuns, useRuns } from "@/data/runs-hooks";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";
import { fallbacks, visitFresh } from "@/test/beacons";
import { resetVisibility, showDocument } from "@/test/visibility";
import { ZERO_PENDING, ZERO_WAIT_DEADLINE_MS } from "./zero-connection";
import { ZeroReadProvider, useZeroBoardParts, useZeroCommunityBenchmarks, useZeroRepoImports, useZeroReplica, useZeroRows, useZeroRunList, useZeroRunsByFamily, useZeroTrialDisplay } from "./zero-reads";
import { connectTo, openRows, pickRow, resetSync, runRow, sync, syncJwt } from "./zero-reads.test-support";

vi.mock("@/lib/identity", async () => (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", async () => (await import("./zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async () => (await import("./zero-reads.test-support")).queriesModule);
vi.mock("@rocicorp/zero", async () => (await import("./zero-reads.test-support")).zeroModule);

afterEach(() => { resetSync(); resetVisibility(); });
// Review finding (inline `it`, `act` and effect callbacks carry no docstring), shown invalid: each is an argument read in place, as in
// every `it` of `zero-reads.test.tsx` and `zero-leaderboard-page.test.tsx`; each named helper and component here has one (Code rule 1).

/** Margin so the clock's drift under `shouldAdvanceTime` never decides which side of the deadline a check lands on. */
const MARGIN_MS = 500;
/** Advance the fake clock by *ms*, letting the state its timers set settle. */
const elapse = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
/** A connected replica that will deliver nothing until a test says so, under a clock the test moves. */
const slowReplica = () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
};
/** Show a read's answer: pending, REST, its rows' ids or paths, or its one row as JSON (which holds a revocation marker's name). */
const shownRead = (answer: unknown) => (answer === ZERO_PENDING ? "pending" : answer === undefined ? "rest" : Array.isArray(answer) ? answer.map((row) => row.jobId ?? row.path).join(",") || "empty" : JSON.stringify(answer));
/** The two producers that share the deadline, each with rows it can be given, the text those rows show and the name its fallback reports under. */
const READS = [
  { name: "list (useZeroRows)", useRead: () => useZeroRunList({ scope: {} }, true), rows: [runRow("a1")], shows: "a1", reported: "runs.list" },
  { name: "trial display (useZeroDisplay)", useRead: () => useZeroTrialDisplay("t1", "agent/trajectory.json", true), rows: { sourceRevision: "r1" }, shows: "r1", reported: "trials.display" },
  { name: "family (useZeroRunsByFamily)", useRead: () => useZeroRunsByFamily("example/bench", true), rows: [runRow("a1")], shows: "a1", reported: "runs.byFamily" },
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
  "20": "the fallback: reported once as slow under the read's own name, and only when the deadline passes",
  "21": "rows shown before the deadline: nothing is reported",
  "22": "a read that reported slow and then loses its connection: it also reports not-answering, once, and REST keeps answering",
  "23": "REST at the deadline, then a reconnect with or without a failed connect: REST stays on screen, with no wait in between",
  "24": "a hidden tab whose replica has not connected: REST at once, reported as hidden and never slow; shown and connected, the replica's rows replace REST's",
} as const;
/** The table rows that have a test, filled as the tests below register. */
const covered = new Set<string>();

it("falls back on connection loss and waits for a fresh answer when requested", /** A live list can use its event-driven fallback while its replica is disconnected. */ async () => {
  slowReplica();
  try {
    /** Show whether the list has current rows or needs its fallback. */
    function Probe() { return <span data-testid="rows">{shownRead(useZeroRows<{ jobId: string }>("a", openRows, pickRow, true, { emptyIsAnswer: true, fallbackOnDisconnect: true }))}</span>; }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(/** Wait for the view to open. */ () => expect(sync.listeners).toHaveLength(1));
    act(/** Show the initial complete list. */ () => sync.listeners[0]([{ jobId: "published" }], "complete"));
    expect(screen.getByTestId("rows")).toHaveTextContent("published");
    act(/** Lose the connection after the list was shown. */ () => connectTo("disconnected", "offline"));
    expect(screen.getByTestId("rows")).toHaveTextContent("rest");
    act(/** Connect a new epoch. */ () => connectTo("connected"));
    await waitFor(/** Wait for the new view. */ () => expect(sync.listeners).toHaveLength(2));
    act(/** A partial view is not yet the new list. */ () => sync.listeners[1]([{ jobId: "published" }], "unknown"));
    expect(screen.getByTestId("rows")).toHaveTextContent("rest");
    act(/** The new complete list no longer contains the unpublished item. */ () => sync.listeners[1]([], "complete"));
    expect(screen.getByTestId("rows")).toHaveTextContent("empty");
  } finally {
    vi.useRealTimers();
  }
});
it("the Community hook falls back on disconnect until its new snapshot completes", /** Exercise the real Community query and its disconnect option. */ async () => {
  slowReplica();
  try {
    /** Show the Community read's benchmark ids or fallback state. */
    function Probe() {
      const rows = useZeroCommunityBenchmarks(true);
      return <span data-testid="community">{rows === undefined ? "rest" : rows === ZERO_PENDING ? "pending" : Array.isArray(rows) ? rows.map(/** Pick the id. */ row => row.benchmarkId).join(",") || "empty" : "revoked"}</span>;
    }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(/** Wait for the Community query. */ () => expect(sync.listeners).toHaveLength(1));
    expect(sync.queries).toContainEqual({ community: {} });
    act(/** Deliver a published benchmark. */ () => sync.listeners[0]([{ benchmarkId: "published", viewerShare: [], unapprovedCounts: [] }], "complete"));
    expect(screen.getByTestId("community")).toHaveTextContent("published");
    act(/** Lose the replica. */ () => connectTo("disconnected", "offline"));
    expect(screen.getByTestId("community")).toHaveTextContent("rest");
    act(/** Reconnect the replica. */ () => connectTo("connected"));
    await waitFor(/** Wait for the new view. */ () => expect(sync.listeners).toHaveLength(2));
    act(/** A partial answer cannot replace REST. */ () => sync.listeners[1]([{ benchmarkId: "published", viewerShare: [], unapprovedCounts: [] }], "unknown"));
    expect(screen.getByTestId("community")).toHaveTextContent("rest");
    act(/** The complete list has no published benchmark. */ () => sync.listeners[1]([], "complete"));
    expect(screen.getByTestId("community")).toHaveTextContent("empty");
  } finally {
    vi.useRealTimers();
  }
});
it("the repo-imports hook falls back on disconnect until its new snapshot completes", /** A running import must not go stale while Zero is offline. */ async () => {
  slowReplica();
  try {
    const sourceId = "11111111-1111-4111-8111-111111111111";
    /** Show the repo-imports read's import ids or fallback state. */
    function Probe() {
      const rows = useZeroRepoImports(sourceId, "se.toml", true);
      return <span data-testid="imports">{rows === undefined ? "rest" : rows === ZERO_PENDING ? "pending" : Array.isArray(rows) ? rows.map(/** Pick the import id. */ row => row.importId).join(",") || "empty" : "revoked"}</span>;
    }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(/** Wait for the repo-imports view. */ () => expect(sync.listeners).toHaveLength(1));
    expect(sync.queries).toContainEqual({ repoImports: { sourceId, manifestPath: "se.toml", limit: 20 } });
    act(/** Deliver a running import snapshot. */ () => sync.listeners[0]([{ importId: "imp-1", tasks: [] }], "complete"));
    expect(screen.getByTestId("imports")).toHaveTextContent("imp-1");
    act(/** Lose the replica while the import is running. */ () => connectTo("disconnected", "offline"));
    expect(screen.getByTestId("imports")).toHaveTextContent("rest");
    act(/** Reconnect the replica. */ () => connectTo("connected"));
    await waitFor(/** Wait for the new view. */ () => expect(sync.listeners).toHaveLength(2));
    act(/** A partial answer cannot replace REST. */ () => sync.listeners[1]([{ importId: "imp-1", tasks: [] }], "unknown"));
    expect(screen.getByTestId("imports")).toHaveTextContent("rest");
    act(/** The new complete snapshot takes over. */ () => sync.listeners[1]([{ importId: "imp-2", tasks: [] }], "complete"));
    expect(screen.getByTestId("imports")).toHaveTextContent("imp-2");
  } finally {
    vi.useRealTimers();
  }
});
it("the empty Community snapshot falls back when the replica disconnects", /** An empty live list can gain rows while disconnected. */ async () => {
  slowReplica();
  try {
    /** Show whether Community is empty or needs its fallback. */
    function Probe() {
      const rows = useZeroCommunityBenchmarks(true);
      return <span data-testid="community">{rows === undefined ? "rest" : Array.isArray(rows) ? "empty" : "pending"}</span>;
    }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(/** Wait for the Community view. */ () => expect(sync.listeners).toHaveLength(1));
    act(/** Deliver a complete empty snapshot. */ () => sync.listeners[0]([], "complete"));
    expect(screen.getByTestId("community")).toHaveTextContent("empty");
    act(/** Lose the replica. */ () => connectTo("disconnected", "offline"));
    expect(screen.getByTestId("community")).toHaveTextContent("rest");
  } finally {
    vi.useRealTimers();
  }
});
/** A test of one table row, titled by it. */
const deadlineCase = (row: keyof typeof DEADLINE_CASES, run: () => Promise<void>) => { covered.add(row); it(`row ${row}: ${DEADLINE_CASES[row]}`, run); };
/** A test of one table row, run once for each of the four reads. */
const deadlineCaseEach = (row: keyof typeof DEADLINE_CASES, run: (read: (typeof READS)[number]) => Promise<void>) => { covered.add(row); it.each(READS)(`row ${row}: ${DEADLINE_CASES[row]} ($name)`, run); };

/** A run window retains preference parts as the replica sends updates. */
it("keeps a run window's preference part as the replica updates it", async () => {
  slowReplica();
  try {
    /** Show the parts on the run the real row picker delivers. */
    function Probe() {
      const rows = useZeroRunList({ scope: {} }, true);
      return <span data-testid="preferences">{Array.isArray(rows) ? JSON.stringify(rows[0]?.preferenceParts) : "waiting"}</span>;
    }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    act(() => sync.listeners[0]([{ ...runRow("a1"), preferenceParts: [{ preference: { human_preference: { preferred_count: 2 } } }] }], "complete"));
    expect(screen.getByTestId("preferences")).toHaveTextContent('"preferred_count":2');
    act(() => sync.listeners[0]([{ ...runRow("a1"), preferenceParts: [{ preference: { human_preference: null } }] }], "complete"));
    expect(screen.getByTestId("preferences")).toHaveTextContent('"human_preference":null');
  } finally {
    vi.useRealTimers();
  }
});

/** A family's rows keep the graded flag and outcome parts the table folds totals from. */
it("keeps a tested family's graded flag and outcome parts", async () => {
  slowReplica();
  try {
    /** Show what `runs.byFamily` delivers for a family. */
    function Probe() {
      const rows = useZeroRunsByFamily("example/bench", true);
      return <span data-testid="family">{Array.isArray(rows) ? JSON.stringify(rows[0]) : "waiting"}</span>;
    }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    expect(sync.queries[0]).toEqual({ family: "example/bench" });
    act(() => sync.listeners[0]([{ ...runRow("a1"), graded: true, outcomeParts: [{ outcomes: { t1: { configuration: "digest", eligible: true, graded: true, solved: true, reward: 1, grades: [] } } }] }], "complete"));
    expect(screen.getByTestId("family")).toHaveTextContent('"graded":true');
    expect(screen.getByTestId("family")).toHaveTextContent('"eligible":true');
  } finally {
    vi.useRealTimers();
  }
});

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
    function Probe() { return <span data-testid="runs">{shownRead(useZeroRunList({ scope: {} }, true))}</span>; }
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
    act(() => sync.listeners[0](undefined, "complete"));
    await elapse(ZERO_WAIT_DEADLINE_MS - MARGIN_MS);
    expect(screen.getByTestId("parts")).toHaveTextContent("pending");
    await elapse(2 * MARGIN_MS);
    expect(screen.getByTestId("parts")).toHaveTextContent("rest");
    act(() => sync.listeners[0]({ boardId: "b1", key: "user:u1", parts: [{ part: "tasks", digest: "d1", content: {} }] }, "complete"));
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
    function Probe() { return <span data-testid="runs">{shownRead(useZeroRunList({ scope: {} }, true))}</span>; }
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
    function Probe({ id }: { id: string }) { return <span data-testid="rows">{shownRead(useZeroRows<{ jobId: string }>(id, openRows, pickRow, true))}</span>; }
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
    function Probe({ id }: { id: string }) { return <span data-testid="rows">{shownRead(useZeroRows<{ jobId: string }>(id, openRows, pickRow, true, { emptyIsAnswer: true, keepWhilePending: true }))}</span>; }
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
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((resolve) => { release = () => resolve(Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })); })));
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

deadlineCaseEach("20", async ({ useRead, reported }) => {
  visitFresh("/deadline-slow");
  slowReplica();
  try {
    /** Show what one read returns. */
    function Probe() { return <span data-testid="read">{shownRead(useRead())}</span>; }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    await elapse(ZERO_WAIT_DEADLINE_MS - MARGIN_MS);
    expect(fallbacks()).toEqual([]);
    await elapse(2 * MARGIN_MS);
    expect(screen.getByTestId("read")).toHaveTextContent("rest");
    expect(fallbacks()).toEqual([`${reported}: slow`]);
    // Later renders of the same page view add nothing.
    await elapse(ZERO_WAIT_DEADLINE_MS);
    expect(fallbacks()).toEqual([`${reported}: slow`]);
  } finally {
    vi.useRealTimers();
  }
});

deadlineCaseEach("21", async ({ useRead, rows }) => {
  visitFresh("/deadline-rows");
  slowReplica();
  try {
    /** Show what one read returns. */
    function Probe() { return <span data-testid="read">{shownRead(useRead())}</span>; }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    await elapse(1_000);
    act(() => sync.listeners[0](rows, "complete"));
    await elapse(ZERO_WAIT_DEADLINE_MS + MARGIN_MS);
    expect(fallbacks()).toEqual([]);
  } finally {
    vi.useRealTimers();
  }
});

deadlineCaseEach("22", async ({ useRead, reported }) => {
  visitFresh("/deadline-pair");
  slowReplica();
  try {
    /** Show what one read returns. */
    function Probe() { return <span data-testid="read">{shownRead(useRead())}</span>; }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    await elapse(ZERO_WAIT_DEADLINE_MS + MARGIN_MS);
    expect(fallbacks()).toEqual([`${reported}: slow`]);
    act(() => connectTo("disconnected", "offline"));
    await elapse(ZERO_WAIT_DEADLINE_MS);
    expect(screen.getByTestId("read")).toHaveTextContent("rest");
    expect(fallbacks()).toEqual([`${reported}: slow`, `${reported}: not-answering`]);
  } finally {
    vi.useRealTimers();
  }
});

deadlineCaseEach("23", async ({ useRead }) => {
  visitFresh("/deadline-pair");
  slowReplica();
  try {
    /** Show what one read returns. */
    function Probe() { return <span data-testid="read">{shownRead(useRead())}</span>; }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    await elapse(ZERO_WAIT_DEADLINE_MS + MARGIN_MS);
    expect(screen.getByTestId("read")).toHaveTextContent("rest");
    act(() => connectTo("connecting"));
    expect(screen.getByTestId("read")).toHaveTextContent("rest");
    act(() => connectTo("connected"));
    expect(screen.getByTestId("read")).toHaveTextContent("rest");
    act(() => connectTo("connecting", "ConnectTimeout"));
    act(() => connectTo("connected"));
    await elapse(MARGIN_MS);
    expect(screen.getByTestId("read")).toHaveTextContent("rest");
  } finally {
    vi.useRealTimers();
  }
});

deadlineCaseEach("24", async ({ useRead, rows, shows, reported }) => {
  visitFresh("/deadline-hidden");
  slowReplica();
  // Zero 1.12 starts no connection in a hidden tab, so its client stays `connecting` until the tab is shown.
  sync.connection = "connecting";
  showDocument("hidden");
  try {
    /** Show what one read returns. */
    function Probe() { return <span data-testid="read">{shownRead(useRead())}</span>; }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    expect(screen.getByTestId("read")).toHaveTextContent("rest");
    await waitFor(() => expect(sync.options).toHaveLength(1));
    await elapse(ZERO_WAIT_DEADLINE_MS + MARGIN_MS);
    expect(screen.getByTestId("read")).toHaveTextContent("rest");
    expect(fallbacks()).toEqual([`${reported}: hidden`]);
    showDocument("visible");
    expect(screen.getByTestId("read")).toHaveTextContent("rest");
    act(() => connectTo("connected"));
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    act(() => sync.listeners[0](rows, "complete"));
    expect(screen.getByTestId("read")).toHaveTextContent(shows);
    expect(fallbacks()).toEqual([`${reported}: hidden`]);
  } finally {
    vi.useRealTimers();
  }
});

it("has a test for every row of the deadline table", () => {
  expect([...covered].sort()).toEqual(Object.keys(DEADLINE_CASES).sort());
});
