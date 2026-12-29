import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { openCustomMemberList, pickCustomMemberForkFactRow, pickCustomMemberList, type ZeroCustomMember } from "./zero-custom-members";
import { ZERO_PENDING, ZERO_WAIT_DEADLINE_MS } from "./zero-connection";
import { ZeroReadProvider, useZeroCustomMemberForkFacts, useZeroCustomMemberList, useZeroCustomMemberPage } from "./zero-reads";
import { resetSync, sync, syncJwt } from "./zero-reads.test-support";

vi.mock("@/lib/identity", async () => (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", async () => (await import("./zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async () => (await import("./zero-reads.test-support")).queriesModule);
vi.mock("@rocicorp/zero", async () => (await import("./zero-reads.test-support")).zeroModule);

const BENCH_ID = "11111111-1111-4111-8111-111111111111";

afterEach(/** Restore real timers and the sync fake. */ () => { vi.useRealTimers(); resetSync(); });

it("detaches member facts from later replica mutations", /** A retained answer must not mutate in place. */ () => {
  const row = {
    taskId: "task", tags: [], appSlugs: [],
    runReadiness: { runnable: true, admission: "accepted", reason: null },
    runKeys: [{ key: "user:alice" }],
    viewerCounts: [{ key: "user:alice", runCount: 3, gradedTrialCount: 2 }],
    forkFacts: { ready: true, sourceBenchmark: "Original", viewerOrigins: [{ viewerId: "alice", origin: { version: 1, latest_version: 2, can_update: true } }] },
  };
  const snapshot = pickCustomMemberList({ partial: false, items: [row as unknown as ZeroCustomMember] });
  row.runReadiness.runnable = false;
  row.runKeys[0].key = "user:bob";
  row.viewerCounts[0].runCount = 9;
  row.forkFacts.viewerOrigins[0].origin.latest_version = 3;
  expect(snapshot.items[0]).toMatchObject({
    runReadiness: { runnable: true }, runKeys: [{ key: "user:alice" }],
    viewerCounts: [{ runCount: 3 }], forkFacts: { viewerOrigins: [{ origin: { latest_version: 2 } }] },
  });
});

it("composes a custom benchmark member page from the count and keyset window", /** Combine scalar count and limit+1 keyset window into one page snapshot. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  /** Render one custom member page result. */
  function Probe() {
    const page = useZeroCustomMemberPage({ benchmarkId: BENCH_ID, limit: 2 }, true);
    return <span data-testid="custom-members">{JSON.stringify(page)}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(sync.queries[0]).toEqual({ customMemberCount: { benchmarkId: BENCH_ID, limit: 2 } });
  expect(sync.queries[1]).toEqual({ customMembers: { benchmarkId: BENCH_ID, limit: 2, forkFacts: false } });
  act(() => sync.listeners[0](3, "complete"));
  act(() => sync.listeners[1]([
    { ordinal: 0, taskId: "a", name: "alpha" },
    { ordinal: 1, taskId: "b", name: "beta" },
    { ordinal: 2, taskId: "c", name: "gamma" },
  ], "complete"));
  await waitFor(() => expect(screen.getByTestId("custom-members")).toHaveTextContent('"total":3'));
  expect(screen.getByTestId("custom-members")).toHaveTextContent('"next":1');
  expect(screen.getByTestId("custom-members")).not.toHaveTextContent('"taskId":"c"');
});

it("holds page emission when count and keyset window momentarily disagree across replica revisions", /** Hold incomplete or contradictory count/rows revisions as pending. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  /** Render the current page status or total/next pair. */
  function Probe() {
    const page = useZeroCustomMemberPage({ benchmarkId: BENCH_ID, limit: 2 }, true);
    const label = page === ZERO_PENDING ? "pending" : page === undefined ? "rest" : "items" in page ? `${page.total}:${page.items.length}:${String(page.next)}` : "revoked";
    return <span data-testid="custom-page-sync">{label}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  act(() => sync.listeners[0](2, "complete"));
  // Rows still have 3 entries (hasMore=true) while count already dropped to 2 -> hold until both agree.
  act(() => sync.listeners[1]([
    { ordinal: 0, taskId: "a", name: "alpha" },
    { ordinal: 1, taskId: "b", name: "beta" },
    { ordinal: 2, taskId: "c", name: "gamma" },
  ], "complete"));
  expect(screen.getByTestId("custom-page-sync")).toHaveTextContent("pending");
  act(() => sync.listeners[1]([
    { ordinal: 0, taskId: "a", name: "alpha" },
    { ordinal: 1, taskId: "b", name: "beta" },
  ], "complete"));
  await waitFor(() => expect(screen.getByTestId("custom-page-sync")).toHaveTextContent("2:2:null"));
});

it("coalesces same-commit count and later-page row updates so removed members are never emitted", /** Same-commit count/rows updates flush once without emitting removed tasks. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  const seen: string[] = [];
  /** Record every emitted later-page total and length. */
  function Probe() {
    const page = useZeroCustomMemberPage({ benchmarkId: BENCH_ID, after: 99, limit: 100 }, true);
    if (page && page !== ZERO_PENDING && "items" in page) {
      seen.push(`${page.total}:${page.items.length}`);
    }
    return <span data-testid="later-page">{seen.at(-1) ?? "pending"}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  act(() => {
    sync.listeners[0](120, "complete");
    sync.listeners[1](Array.from({ length: 20 }, (_, i) => ({ ordinal: 100 + i, taskId: `t-${i}`, name: `task-${i}` })), "complete");
  });
  await waitFor(() => expect(screen.getByTestId("later-page")).toHaveTextContent("120:20"));

  // Same commit drops the last member: count updates first, rows update second -> never emit 119:20.
  act(() => {
    sync.listeners[0](119, "complete");
    sync.listeners[1](Array.from({ length: 19 }, (_, i) => ({ ordinal: 100 + i, taskId: `t-${i}`, name: `task-${i}` })), "complete");
  });
  await waitFor(() => expect(screen.getByTestId("later-page")).toHaveTextContent("119:19"));
  expect(seen).not.toContain("119:20");
});

it("coalesces same-commit same-size member swaps in openCustomMemberList so removed rows are never republished", /** Two window updates in one commit publish only the settled one. */ async () => {
  type Listener = (value: unknown, resultType: string) => void;
  const listeners: Listener[] = [];
  const fakeZero = {
    materialize: /** Return a fake view that records its listener. */ () => ({
      addListener: /** Register one view listener. */ (listener: Listener) => {
        listeners.push(listener);
        return /** No-op unsubscribe. */ () => {};
      },
      destroy: /** No-op destroy. */ () => {},
    }),
  } as never;
  const emissions: string[] = [];
  const view = openCustomMemberList(fakeZero, BENCH_ID);
  const stop = view.addListener(/** Record every complete task-id emission. */ (value, resultType) => {
    if (resultType === "complete" && Array.isArray(value) && value[0]) {
      const page = value[0] as { items: { taskId: string }[] };
      emissions.push(page.items.map(/** Select task id. */ (r) => r.taskId).join(","));
    }
  });
  expect(listeners).toHaveLength(1);
  listeners[0]([
    { ordinal: 0, taskId: "t-a", tags: [], appSlugs: [] },
    { ordinal: 1, taskId: "t-b", tags: [], appSlugs: [] },
  ], "complete");
  await Promise.resolve();
  expect(emissions).toEqual(["t-a,t-b"]);
  emissions.length = 0;

  // Same-size swap in one commit: the window passes through a state without t-b before t-c lands.
  listeners[0]([{ ordinal: 0, taskId: "t-a", tags: [], appSlugs: [] }], "complete");
  listeners[0]([
    { ordinal: 0, taskId: "t-a", tags: [], appSlugs: [] },
    { ordinal: 1, taskId: "t-c", tags: [], appSlugs: [] },
  ], "complete");
  await Promise.resolve();
  stop();
  view.destroy();
  expect(emissions).toEqual(["t-a,t-c"]);
});

it("holds multi-window custom member list emission when windows temporarily carry duplicate ids across a reorder", /** Reordering across a window boundary must not publish duplicate ids until chained windows agree. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  const firstWindow = Array.from({ length: 101 }, /** Build the 101-row first window. */ (_, ordinal) => ({ ordinal, taskId: `t-${ordinal}`, tags: [], appSlugs: [] }));
  const secondWindow = [
    { ordinal: 100, taskId: "t-100", tags: [], appSlugs: [] },
    { ordinal: 101, taskId: "t-101", tags: [], appSlugs: [] },
  ];
  const seen: string[] = [];
  /** Render the chained list length, unique count, and first/last task ids. */
  function Probe() {
    const list = useZeroCustomMemberList(BENCH_ID, true);
    if (list === ZERO_PENDING) return <span data-testid="reorder-list">pending</span>;
    if (!list || !("items" in list)) return <span data-testid="reorder-list">other</span>;
    const summary = `${list.items.length}:${new Set(list.items.map(/** Extract id. */ (r) => r.taskId)).size}:${list.items[0]?.taskId}:${list.items.at(-1)?.taskId}`;
    seen.push(summary);
    return <span data-testid="reorder-list">{summary}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(/** Wait for the window 0 listener. */ () => expect(sync.listeners).toHaveLength(1));
  act(/** Deliver window 0 of a 102-member benchmark. */ () => sync.listeners[0](firstWindow, "complete"));
  await waitFor(/** Wait for window 1 listener. */ () => expect(sync.listeners).toHaveLength(2));
  act(/** Deliver window 1. */ () => sync.listeners[1](secondWindow, "complete"));
  await waitFor(/** Confirm initial 102 unique members. */ () => expect(screen.getByTestId("reorder-list")).toHaveTextContent("102:102:t-0:t-101"));

  // Window 0 moves t-101 into ordinal 0 while window 1 still holds stale t-101 at ordinal 101:
  // openCustomMemberList must emit unknown (keeping the previous coherent snapshot, never 102:101).
  const mixedFirst = [
    { ordinal: 0, taskId: "t-101", tags: [], appSlugs: [] },
    ...firstWindow.slice(1),
  ];
  act(/** Deliver updated window 0 before window 1 catches up. */ () => sync.listeners[0](mixedFirst, "complete"));
  await Promise.resolve();
  expect(screen.getByTestId("reorder-list")).toHaveTextContent("102:102:t-0:t-101");

  // Window 1 catches up with t-0 moved to ordinal 101 -> 102 unique ids settle cleanly.
  act(/** Deliver matching window 1. */ () => sync.listeners[1]([
    { ordinal: 100, taskId: "t-100", tags: [], appSlugs: [] },
    { ordinal: 101, taskId: "t-0", tags: [], appSlugs: [] },
  ], "complete"));
  await waitFor(/** Confirm settled reordered 102 unique members. */ () => expect(screen.getByTestId("reorder-list")).toHaveTextContent("102:102:t-101:t-0"));
  expect(seen.some(/** Ensure no duplicate-id mixed list was ever published. */ (entry) => entry.startsWith("102:101:"))).toBe(false);
});

it("chains 200-row custom member keyset windows without capping large benchmarks", /** Chain 200-row follow-on keyset windows after the 100-row first page across a 1,601-member benchmark. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  // The server query applies limit + 1 as the lookahead for a next window.
  const row = /** Build one member at *ordinal*. */ (ordinal: number) => ({ ordinal, taskId: `t-${ordinal}`, tags: [], appSlugs: [] });
  const total = 1601;
  const windowData = /** Build window *index* (100 first, 200 follow-on) with lookahead row. */ (index: number) => {
    const start = index === 0 ? 0 : 100 + 200 * (index - 1);
    const size = index === 0 ? 100 : 200;
    const count = Math.min(size + 1, total - start);
    return Array.from({ length: count }, (_, offset) => row(start + offset));
  };
  /** Render whether the list is partial, its length and its last member id. */
  function Probe() {
    const list = useZeroCustomMemberList(BENCH_ID, true);
    const label = list === ZERO_PENDING ? "pending" : list === undefined ? "rest" : "items" in list ? `${list.partial ? "partial" : "whole"}:${list.items.length}:${list.items.at(-1)?.taskId}` : "revoked";
    return <span data-testid="custom-list">{label}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ customMembers: { benchmarkId: BENCH_ID, limit: 100, forkFacts: false } });
  // 1,601 members = 100 + 7x200 + 101 = 9 windows.
  for (let index = 0; index < 8; index += 1) {
    act(() => sync.listeners[index](windowData(index), "complete"));
    await waitFor(() => expect(sync.listeners).toHaveLength(index + 2));
    const expectedAfter = index === 0 ? 99 : 99 + 200 * index;
    expect(sync.queries[index + 1]).toEqual({ customMembers: { benchmarkId: BENCH_ID, after: expectedAfter, limit: 200, forkFacts: false } });
  }
  // The whole list waits for the final 101-row window; until then the rows so far show as partial.
  await waitFor(() => expect(screen.getByTestId("custom-list")).toHaveTextContent("partial:1500:t-1499"));
  act(() => sync.listeners[8](windowData(8), "complete"));
  await waitFor(() => expect(screen.getByTestId("custom-list")).toHaveTextContent("whole:1601:t-1600"));
});

it("drops trailing keyset windows when a live membership contraction shrinks below 500 members", /** Destroy and unsubscribe trailing windows when membership shrinks. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  const firstWindow = Array.from({ length: 101 }, (_, ordinal) => ({ ordinal, taskId: `t-${ordinal}`, tags: [], appSlugs: [] }));
  const secondWindow = [{ ordinal: 100, taskId: "t-100", tags: [], appSlugs: [] }, { ordinal: 101, taskId: "t-101", tags: [], appSlugs: [] }];
  /** Render the live member list's state, length and last id. */
  function Probe() {
    const list = useZeroCustomMemberList(BENCH_ID, true);
    const label = list === ZERO_PENDING ? "pending" : list === undefined ? "rest" : "items" in list ? `${list.partial ? "partial" : "whole"}:${list.items.length}:${list.items.at(-1)?.taskId}` : "revoked";
    return <span data-testid="custom-list-shrink">{label}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0](firstWindow, "complete"));
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  act(() => sync.listeners[1](secondWindow, "complete"));
  await waitFor(() => expect(screen.getByTestId("custom-list-shrink")).toHaveTextContent("whole:102:t-101"));

  // Shrink membership down to 2 rows: window 2 must be unsubscribed and destroyed cleanly.
  act(() => {
    sync.listeners[0]([
      { ordinal: 0, taskId: "t-0", tags: [], appSlugs: [] },
      { ordinal: 1, taskId: "t-1", tags: [], appSlugs: [] },
    ], "complete");
  });
  await waitFor(() => expect(screen.getByTestId("custom-list-shrink")).toHaveTextContent("whole:2:t-1"));
  expect(sync.unsubscribe).toHaveBeenCalledTimes(1);
  expect(sync.destroy).toHaveBeenCalledTimes(1);
});

it("keeps a complete chained custom member list when the next window fires synchronously from cache", /** Synchronous warm-cache window delivery resolves without losing completeness. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  const firstWindow = Array.from({ length: 101 }, (_, ordinal) => ({ ordinal, taskId: `t-${ordinal}`, tags: [], appSlugs: [] }));
  const secondWindow = [{ ordinal: 100, taskId: "t-100", tags: [], appSlugs: [] }, { ordinal: 101, taskId: "t-101", tags: [], appSlugs: [] }];
  const originalPush = sync.listeners.push.bind(sync.listeners);
  const pushSpy = vi.spyOn(sync.listeners, "push").mockImplementation((...items) => {
    const length = originalPush(...items);
    // Deliver window 2 synchronously upon listener registration, matching a warm local replica.
    if (length === 2) items[0](secondWindow, "complete");
    return length;
  });
  /** Render the chained list's state, length and last member id. */
  function Probe() {
    const list = useZeroCustomMemberList(BENCH_ID, true);
    const label = list === ZERO_PENDING ? "pending" : list === undefined ? "rest" : "items" in list ? `${list.partial ? "partial" : "whole"}:${list.items.length}:${list.items.at(-1)?.taskId}` : "revoked";
    return <span data-testid="custom-list-sync">{label}</span>;
  }
  try {
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    act(() => sync.listeners[0](firstWindow, "complete"));
    await waitFor(() => expect(screen.getByTestId("custom-list-sync")).toHaveTextContent("whole:102:t-101"));
  } finally {
    pushSpy.mockRestore();
  }
});

it("coalesces a same-count two-window swap delivered synchronously in one poke without emitting the removed member", /** Synchronous sibling-window poke updates flush once via microtask and never publish removed rows. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  const seenSnapshots: string[] = [];
  const firstWindow = Array.from({ length: 101 }, /** Build initial window 0 rows. */ (_, ordinal) => ({
    ordinal, taskId: `t-${ordinal}`, tags: [], appSlugs: [],
  }));
  const secondWindow = [
    { ordinal: 100, taskId: "t-100", tags: [], appSlugs: [] },
    { ordinal: 101, taskId: "t-101", tags: [], appSlugs: [] },
  ];

  /** Record every settled member list snapshot published by useZeroCustomMemberList. */
  function Probe() {
    const list = useZeroCustomMemberList(BENCH_ID, true);
    const label =
      list && typeof list === "object" && "items" in list
        ? `${list.partial ? "partial" : "whole"}:${list.items.length}:${list.items[0]?.taskId}:${list.items.at(-1)?.taskId}`
        : "other";
    if (label !== "other" && seenSnapshots.at(-1) !== label) seenSnapshots.push(label);
    return <span data-testid="swap">{label}</span>;
  }

  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(/** Wait for the first window subscription. */ () => expect(sync.listeners).toHaveLength(1));
  act(() => {
    sync.listeners[0](firstWindow, "complete");
  });
  await waitFor(/** Wait for second window subscription. */ () => expect(sync.listeners).toHaveLength(2));
  act(() => {
    sync.listeners[1](secondWindow, "complete");
  });
  await waitFor(/** Confirm initial 102-row list settled. */ () =>
    expect(screen.getByTestId("swap")).toHaveTextContent("whole:102:t-0:t-101"),
  );

  // Deliver a same-count, same-cursor swap synchronously in one Zero poke: window 0 replaces t-0 with t-0-v2
  // and window 1 replaces t-101 with t-101-v2 inside the same ZeroContext.#endTransaction() turn.
  const swappedWindow0 = firstWindow.map(/** Replace ordinal 0 with t-0-v2 while keeping cursor ordinal 99. */ (row) =>
    row.ordinal === 0 ? { ...row, taskId: "t-0-v2" } : row,
  );
  const swappedWindow1 = [
    { ordinal: 100, taskId: "t-100", tags: [], appSlugs: [] },
    { ordinal: 101, taskId: "t-101-v2", tags: [], appSlugs: [] },
  ];
  act(() => {
    sync.listeners[0](swappedWindow0, "complete");
    sync.listeners[1](swappedWindow1, "complete");
  });
  await waitFor(/** Confirm final swapped list settled with t-0-v2 first and t-101-v2 last. */ () =>
    expect(screen.getByTestId("swap")).toHaveTextContent("whole:102:t-0-v2:t-101-v2"),
  );
  // Only the first page, then coherent whole lists were published — never a mixed snapshot with t-0-v2 and removed t-101.
  expect(seenSnapshots).toEqual(["partial:100:t-0:t-99", "whole:102:t-0:t-101", "whole:102:t-0-v2:t-101-v2"]);
});

it("reads the member list with no count query and reports its first page before the rest arrive", /** The table's first page shows as soon as its window lands. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  const firstWindow = Array.from({ length: 101 }, /** Build the first window and its lookahead row. */ (_, ordinal) => ({ ordinal, taskId: `t-${ordinal}`, tags: [], appSlugs: [] }));
  const rest = Array.from({ length: 50 }, /** Build the rest of the list. */ (_, index) => ({ ordinal: 100 + index, taskId: `t-${100 + index}`, tags: [], appSlugs: [] }));
  /** Render whether the list is partial, its length and its last id. */
  function Probe() {
    const list = useZeroCustomMemberList(BENCH_ID, true);
    const label = list === ZERO_PENDING ? "pending" : list === undefined ? "rest" : "items" in list ? `${list.partial ? "partial" : "whole"}:${list.items.length}:${list.items.at(-1)?.taskId}` : "revoked";
    return <span data-testid="first-page">{label}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(/** Wait for the first window's listener. */ () => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries).toEqual([{ customMembers: { benchmarkId: BENCH_ID, limit: 100, forkFacts: false } }]);
  act(/** Deliver the first window. */ () => sync.listeners[0](firstWindow, "complete"));
  await waitFor(/** The first page shows before the rest. */ () => expect(screen.getByTestId("first-page")).toHaveTextContent("partial:100:t-99"));
  expect(sync.queries[1]).toEqual({ customMembers: { benchmarkId: BENCH_ID, after: 99, limit: 200, forkFacts: false } });
  act(/** Deliver the rest. */ () => sync.listeners[1](rest, "complete"));
  await waitFor(/** The whole list replaces the first page. */ () => expect(screen.getByTestId("first-page")).toHaveTextContent("whole:150:t-149"));
  expect(sync.queries.some(/** No count query is ever opened. */ (query) => JSON.stringify(query).includes("customMemberCount"))).toBe(false);
});

it("keeps the whole member list shown while a reopened window catches up", /** A boundary move after the whole list never shrinks it to the first page. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  const firstWindow = Array.from({ length: 101 }, /** Build the first window and its lookahead row. */ (_, ordinal) => ({ ordinal, taskId: `t-${ordinal}`, tags: [], appSlugs: [] }));
  const seen: string[] = [];
  /** Record every list the hook publishes. */
  function Probe() {
    const list = useZeroCustomMemberList(BENCH_ID, true);
    const label = list && typeof list === "object" && "items" in list ? `${list.partial ? "partial" : "whole"}:${list.items.length}` : "other";
    if (seen.at(-1) !== label) seen.push(label);
    return <span data-testid="reopen">{label}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(/** Wait for the first window's listener. */ () => expect(sync.listeners).toHaveLength(1));
  act(/** Deliver the first window. */ () => sync.listeners[0](firstWindow, "complete"));
  await waitFor(/** Wait for the second window's listener. */ () => expect(sync.listeners).toHaveLength(2));
  act(/** Deliver the second window. */ () => sync.listeners[1]([
    { ordinal: 100, taskId: "t-100", tags: [], appSlugs: [] }, { ordinal: 101, taskId: "t-101", tags: [], appSlugs: [] },
  ], "complete"));
  await waitFor(/** The whole list shows. */ () => expect(screen.getByTestId("reopen")).toHaveTextContent("whole:102"));

  // Removing ordinal 50 leaves a gap, so the first window now ends at ordinal 100 and the second reopens after it.
  const gapped = [...firstWindow.slice(0, 50), ...firstWindow.slice(51), { ordinal: 101, taskId: "t-101", tags: [], appSlugs: [] }];
  act(/** Deliver the gapped first window. */ () => sync.listeners[0](gapped, "complete"));
  await waitFor(/** Wait for the reopened second window. */ () => expect(sync.listeners).toHaveLength(3));
  expect(sync.queries[2]).toEqual({ customMembers: { benchmarkId: BENCH_ID, after: 100, limit: 200, forkFacts: false } });
  expect(screen.getByTestId("reopen")).toHaveTextContent("whole:102");
  act(/** Deliver the reopened window. */ () => sync.listeners[2]([{ ordinal: 101, taskId: "t-101", tags: [], appSlugs: [] }], "complete"));
  await waitFor(/** The shrunk list replaces the old one. */ () => expect(screen.getByTestId("reopen")).toHaveTextContent("whole:101"));
  expect(seen).toEqual(["other", "partial:100", "whole:102", "whole:101"]);
});

it("falls back to REST when the rest of a partial member list misses the deadline", /** A first page alone does not end the wait for the whole list. */ async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  const firstWindow = Array.from({ length: 101 }, /** Build the first window and its lookahead row. */ (_, ordinal) => ({ ordinal, taskId: `t-${ordinal}`, tags: [], appSlugs: [] }));
  /** Render whether the list is partial, whole, or left to REST. */
  function Probe() {
    const list = useZeroCustomMemberList(BENCH_ID, true);
    const label = list === ZERO_PENDING ? "pending" : list === undefined ? "rest" : "items" in list ? `${list.partial ? "partial" : "whole"}:${list.items.length}` : "revoked";
    return <span data-testid="stalled">{label}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(/** Wait for the first window's listener. */ () => expect(sync.listeners).toHaveLength(1));
  act(/** Deliver the first window only. */ () => sync.listeners[0](firstWindow, "complete"));
  await waitFor(/** The first page shows. */ () => expect(screen.getByTestId("stalled")).toHaveTextContent("partial:100"));
  await act(/** Pass the pending deadline with the second window still loading. */ async () => { await vi.advanceTimersByTimeAsync(ZERO_WAIT_DEADLINE_MS); });
  expect(screen.getByTestId("stalled")).toHaveTextContent("rest");
  act(/** The second window lands late. */ () => sync.listeners[1]([{ ordinal: 100, taskId: "t-100", tags: [], appSlugs: [] }], "complete"));
  await waitFor(/** The whole list replaces REST. */ () => expect(screen.getByTestId("stalled")).toHaveTextContent("whole:101"));
});

it("subscribes to customBenchmarks.memberForkFacts with sorted deduplicated task ids and detaches nested origins", /** Visible fork-fact reads open no query when empty and isolate returned rows from later replica mutation. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  const raw = {
    taskId: "t-b", forkedFromDigest: "sha256:parent",
    forkFacts: { ready: true, sourceBenchmark: "acme/src", viewerOrigins: [{ viewerId: "alice", origin: { version: 1, latest_version: 2, can_update: true } }] },
  };
  const detached = pickCustomMemberForkFactRow(raw);
  raw.forkFacts.viewerOrigins[0].origin.latest_version = 9;
  expect(detached.forkFacts?.viewerOrigins?.[0]?.origin?.latest_version).toBe(2);

  /** Render the visible fork-facts answer for *taskIds*. */
  function Probe({ taskIds }: { readonly taskIds: readonly string[] }) {
    const facts = useZeroCustomMemberForkFacts(BENCH_ID, taskIds, true);
    const label = facts === ZERO_PENDING ? "pending" : facts === undefined ? "none" : Array.isArray(facts) ? `rows:${facts.length}` : "revoked";
    return <span data-testid="fork-facts">{label}</span>;
  }
  const { rerender } = render(<ZeroReadProvider><Probe taskIds={[]} /></ZeroReadProvider>);
  expect(screen.getByTestId("fork-facts")).toHaveTextContent("none");
  expect(sync.queries).toHaveLength(0);

  rerender(<ZeroReadProvider><Probe taskIds={["t-b", "t-a", "t-b"]} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ customMemberForkFacts: { benchmarkId: BENCH_ID, taskIds: ["t-a", "t-b"] } });
  act(() => sync.listeners[0]([detached], "complete"));
  await waitFor(() => expect(screen.getByTestId("fork-facts")).toHaveTextContent("rows:1"));
});
