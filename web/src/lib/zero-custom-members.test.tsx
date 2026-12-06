import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { openCustomMemberList, pickCustomMemberList, type ZeroCustomMember } from "./zero-custom-members";
import { ZERO_PENDING } from "./zero-connection";
import {
  ZeroReadProvider,
  useZeroCustomMemberDocuments,
  useZeroCustomMemberList,
  useZeroCustomMemberPage,
} from "./zero-reads";
import { resetSync, sync } from "./zero-reads.test-support";

vi.mock("@/lib/identity", async () => (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", async () => (await import("./zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async () => (await import("./zero-reads.test-support")).queriesModule);
vi.mock("@rocicorp/zero", async () => (await import("./zero-reads.test-support")).zeroModule);

const BENCH_ID = "11111111-1111-4111-8111-111111111111";

afterEach(resetSync);

it("detaches member facts from later replica mutations", /** A retained answer must not mutate in place. */ () => {
  const row = {
    taskId: "task", tags: [], appSlugs: [],
    runReadiness: { runnable: true, admission: "accepted", reason: null },
    runKeys: [{ key: "user:alice" }],
    viewerCounts: [{ key: "user:alice", runCount: 3, gradedTrialCount: 2 }],
    forkFacts: { ready: true, sourceBenchmark: "Original", viewerOrigins: [{ viewerId: "alice", origin: { version: 1, latest_version: 2, can_update: true } }] },
  };
  const snapshot = pickCustomMemberList({ total: 1, items: [row as unknown as ZeroCustomMember] });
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
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: "sync-jwt" })));
  /** Render one custom member page result. */
  function Probe() {
    const page = useZeroCustomMemberPage({ benchmarkId: BENCH_ID, limit: 2 }, true);
    return <span data-testid="custom-members">{JSON.stringify(page)}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(sync.queries[0]).toEqual({ customMemberCount: { benchmarkId: BENCH_ID, limit: 2 } });
  expect(sync.queries[1]).toEqual({ customMembers: { benchmarkId: BENCH_ID, limit: 2 } });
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
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: "sync-jwt" })));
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
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: "sync-jwt" })));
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

it("coalesces same-commit same-size member swaps in openCustomMemberList so removed rows are never republished", /** Count updating before rows in the same commit must not re-emit the removed task. */ async () => {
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
  listeners[0](2, "complete");
  listeners[1]([
    { ordinal: 0, taskId: "t-a", tags: [], appSlugs: [] },
    { ordinal: 1, taskId: "t-b", tags: [], appSlugs: [] },
  ], "complete");
  await Promise.resolve();
  expect(emissions).toEqual(["t-a,t-b"]);
  emissions.length = 0;

  // Same-size swap: count fires first with 2, rows fires second with [t-a, t-c] in the same commit.
  listeners[0](2, "complete");
  listeners[1]([
    { ordinal: 0, taskId: "t-a", tags: [], appSlugs: [] },
    { ordinal: 1, taskId: "t-c", tags: [], appSlugs: [] },
  ], "complete");
  await Promise.resolve();
  stop();
  view.destroy();
  expect(emissions).toEqual(["t-a,t-c"]);
});

it("holds multi-window custom member list emission when windows temporarily carry duplicate ids across a reorder", /** Reordering across the 500-row boundary must not publish duplicate ids until chained windows agree. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: "sync-jwt" })));
  const firstWindow = Array.from({ length: 501 }, /** Build first 501-row window. */ (_, ordinal) => ({ ordinal, taskId: `t-${ordinal}`, tags: [], appSlugs: [] }));
  const secondWindow = [
    { ordinal: 500, taskId: "t-500", tags: [], appSlugs: [] },
    { ordinal: 501, taskId: "t-501", tags: [], appSlugs: [] },
  ];
  const seen: string[] = [];
  /** Render the chained list total, unique count, and first/last task ids. */
  function Probe() {
    const list = useZeroCustomMemberList(BENCH_ID, true);
    if (list === ZERO_PENDING) return <span data-testid="reorder-list">pending</span>;
    if (!list || !("items" in list)) return <span data-testid="reorder-list">other</span>;
    const summary = `${list.total}:${new Set(list.items.map(/** Extract id. */ (r) => r.taskId)).size}:${list.items[0]?.taskId}:${list.items.at(-1)?.taskId}`;
    seen.push(summary);
    return <span data-testid="reorder-list">{summary}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(/** Wait for count and window 0 listeners. */ () => expect(sync.listeners).toHaveLength(2));
  act(/** Deliver initial 502-member benchmark across two windows. */ () => {
    sync.listeners[0](502, "complete");
    sync.listeners[1](firstWindow, "complete");
  });
  await waitFor(/** Wait for window 1 listener. */ () => expect(sync.listeners).toHaveLength(3));
  act(/** Deliver window 1. */ () => sync.listeners[2](secondWindow, "complete"));
  await waitFor(/** Confirm initial 502 unique members. */ () => expect(screen.getByTestId("reorder-list")).toHaveTextContent("502:502:t-0:t-501"));

  // Window 0 moves t-501 into ordinal 0 while window 1 still holds stale t-501 at ordinal 501:
  // openCustomMemberList must emit unknown (keeping the previous coherent snapshot, never 502:501).
  const mixedFirst = [
    { ordinal: 0, taskId: "t-501", tags: [], appSlugs: [] },
    ...firstWindow.slice(1),
  ];
  act(/** Deliver updated window 0 before window 1 catches up. */ () => sync.listeners[1](mixedFirst, "complete"));
  await Promise.resolve();
  expect(screen.getByTestId("reorder-list")).toHaveTextContent("502:502:t-0:t-501");

  // Window 1 catches up with t-0 moved to ordinal 501 -> 502 unique ids settle cleanly.
  act(/** Deliver matching window 1. */ () => sync.listeners[2]([
    { ordinal: 500, taskId: "t-500", tags: [], appSlugs: [] },
    { ordinal: 501, taskId: "t-0", tags: [], appSlugs: [] },
  ], "complete"));
  await waitFor(/** Confirm settled reordered 502 unique members. */ () => expect(screen.getByTestId("reorder-list")).toHaveTextContent("502:502:t-501:t-0"));
  expect(seen.some(/** Ensure no duplicate-id mixed list was ever published. */ (entry) => entry.startsWith("502:501:"))).toBe(false);
});

it("chains 500-row custom member keyset windows without capping large benchmarks", /** Chain sequential keyset windows past 500 members until total matches. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: "sync-jwt" })));
  // The server query applies limit + 1 (501 rows) as the lookahead for a next window.
  const firstWindow = Array.from({ length: 501 }, (_, ordinal) => ({ ordinal, taskId: `t-${ordinal}`, tags: [], appSlugs: [] }));
  const secondWindow = [{ ordinal: 500, taskId: "t-500", tags: [], appSlugs: [] }, { ordinal: 501, taskId: "t-501", tags: [], appSlugs: [] }];
  /** Render the chained member count and last member id. */
  function Probe() {
    const list = useZeroCustomMemberList(BENCH_ID, true);
    const label = list === ZERO_PENDING ? "pending" : list === undefined ? "rest" : "items" in list ? `${list.total}:${list.items.length}:${list.items.at(-1)?.taskId}` : "revoked";
    return <span data-testid="custom-list">{label}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  act(() => sync.listeners[0](502, "complete"));
  act(() => sync.listeners[1](firstWindow, "complete"));
  // Still pending until the chained second window completes.
  expect(screen.getByTestId("custom-list")).toHaveTextContent("pending");
  await waitFor(() => expect(sync.listeners).toHaveLength(3));
  expect(sync.queries[2]).toEqual({ customMembers: { benchmarkId: BENCH_ID, after: 499, limit: 500 } });
  act(() => sync.listeners[2](secondWindow, "complete"));
  await waitFor(() => expect(screen.getByTestId("custom-list")).toHaveTextContent("502:502:t-501"));
});

it("drops trailing keyset windows when a live membership contraction shrinks below 500 members", /** Destroy and unsubscribe trailing windows when membership shrinks. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: "sync-jwt" })));
  const firstWindow = Array.from({ length: 501 }, (_, ordinal) => ({ ordinal, taskId: `t-${ordinal}`, tags: [], appSlugs: [] }));
  const secondWindow = [{ ordinal: 500, taskId: "t-500", tags: [], appSlugs: [] }, { ordinal: 501, taskId: "t-501", tags: [], appSlugs: [] }];
  /** Render the live member count and joined ids. */
  function Probe() {
    const list = useZeroCustomMemberList(BENCH_ID, true);
    const label = list === ZERO_PENDING ? "pending" : list === undefined ? "rest" : "items" in list ? `${list.total}:${list.items.length}:${list.items.at(-1)?.taskId}` : "revoked";
    return <span data-testid="custom-list-shrink">{label}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  act(() => sync.listeners[0](502, "complete"));
  act(() => sync.listeners[1](firstWindow, "complete"));
  await waitFor(() => expect(sync.listeners).toHaveLength(3));
  act(() => sync.listeners[2](secondWindow, "complete"));
  await waitFor(() => expect(screen.getByTestId("custom-list-shrink")).toHaveTextContent("502:502:t-501"));

  // Shrink membership down to 2 rows: window 2 must be unsubscribed and destroyed cleanly.
  act(() => {
    sync.listeners[0](2, "complete");
    sync.listeners[1]([
      { ordinal: 0, taskId: "t-0", tags: [], appSlugs: [] },
      { ordinal: 1, taskId: "t-1", tags: [], appSlugs: [] },
    ], "complete");
  });
  await waitFor(() => expect(screen.getByTestId("custom-list-shrink")).toHaveTextContent("2:2:t-1"));
  expect(sync.unsubscribe).toHaveBeenCalledTimes(1);
  expect(sync.destroy).toHaveBeenCalledTimes(1);
});

it("keeps a complete chained custom member list when the next window fires synchronously from cache", /** Synchronous warm-cache window delivery resolves without losing completeness. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: "sync-jwt" })));
  const firstWindow = Array.from({ length: 501 }, (_, ordinal) => ({ ordinal, taskId: `t-${ordinal}`, tags: [], appSlugs: [] }));
  const secondWindow = [{ ordinal: 500, taskId: "t-500", tags: [], appSlugs: [] }, { ordinal: 501, taskId: "t-501", tags: [], appSlugs: [] }];
  const originalPush = sync.listeners.push.bind(sync.listeners);
  const pushSpy = vi.spyOn(sync.listeners, "push").mockImplementation((...items) => {
    const length = originalPush(...items);
    // Deliver window 2 synchronously upon listener registration, matching a warm local replica.
    if (length === 3) items[0](secondWindow, "complete");
    return length;
  });
  /** Render the chained member count and last member id. */
  function Probe() {
    const list = useZeroCustomMemberList(BENCH_ID, true);
    const label = list === ZERO_PENDING ? "pending" : list === undefined ? "rest" : "items" in list ? `${list.total}:${list.items.length}:${list.items.at(-1)?.taskId}` : "revoked";
    return <span data-testid="custom-list-sync">{label}</span>;
  }
  try {
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(2));
    act(() => sync.listeners[0](502, "complete"));
    act(() => sync.listeners[1](firstWindow, "complete"));
    await waitFor(() => expect(screen.getByTestId("custom-list-sync")).toHaveTextContent("502:502:t-501"));
  } finally {
    pushSpy.mockRestore();
  }
});

it("warms visible custom member task documents only for non-empty task id lists", /** Skip materializing memberDocuments when visible taskIds is empty. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: "sync-jwt" })));
  /** Render the warmed document count for the visible page ids. */
  function Probe({ taskIds }: { taskIds: string[] }) {
    const docs = useZeroCustomMemberDocuments(BENCH_ID, taskIds, true);
    return <span data-testid="docs">{Array.isArray(docs) ? String(docs.length) : docs === ZERO_PENDING ? "pending" : "rest"}</span>;
  }
  const view = render(<ZeroReadProvider><Probe taskIds={[]} /></ZeroReadProvider>);
  expect(sync.queries).toHaveLength(0);
  view.rerender(<ZeroReadProvider><Probe taskIds={["t1", "t2"]} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ customMemberDocuments: { benchmarkId: BENCH_ID, taskIds: ["t1", "t2"] } });
  act(() => sync.listeners[0]([{ taskId: "t1", ordinal: 0, tags: [], appSlugs: [], document: { taskId: "t1", projectorVersion: 1, state: "ready", payload: {} } }], "complete"));
  expect(screen.getByTestId("docs")).toHaveTextContent("1");
});

it("coalesces a same-count two-window swap delivered synchronously in one poke without emitting the removed member", /** Synchronous sibling-window poke updates flush once via microtask and never publish removed rows. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: "sync-jwt" })));
  const seenSnapshots: string[] = [];
  const firstWindow = Array.from({ length: 501 }, /** Build initial window 0 rows. */ (_, ordinal) => ({
    ordinal, taskId: `t-${ordinal}`, tags: [], appSlugs: [],
  }));
  const secondWindow = [
    { ordinal: 500, taskId: "t-500", tags: [], appSlugs: [] },
    { ordinal: 501, taskId: "t-501", tags: [], appSlugs: [] },
  ];

  /** Record every settled member list snapshot published by useZeroCustomMemberList. */
  function Probe() {
    const list = useZeroCustomMemberList(BENCH_ID, true);
    const label =
      list && typeof list === "object" && "items" in list
        ? `${list.total}:${list.items.length}:${list.items[0]?.taskId}:${list.items.at(-1)?.taskId}`
        : "other";
    if (label !== "other" && seenSnapshots.at(-1) !== label) seenSnapshots.push(label);
    return <span data-testid="swap">{label}</span>;
  }

  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(/** Wait for count and first window subscriptions. */ () => expect(sync.listeners).toHaveLength(2));
  act(() => {
    sync.listeners[0](502, "complete");
    sync.listeners[1](firstWindow, "complete");
  });
  await waitFor(/** Wait for second window subscription. */ () => expect(sync.listeners).toHaveLength(3));
  act(() => {
    sync.listeners[2](secondWindow, "complete");
  });
  await waitFor(/** Confirm initial 502-row list settled. */ () =>
    expect(screen.getByTestId("swap")).toHaveTextContent("502:502:t-0:t-501"),
  );

  // Deliver a same-count, same-cursor swap synchronously in one Zero poke: window 0 replaces t-0 with t-0-v2
  // and window 1 replaces t-501 with t-501-v2 inside the same ZeroContext.#endTransaction() turn.
  const swappedWindow0 = firstWindow.map(/** Replace ordinal 0 with t-0-v2 while keeping cursor ordinal 499. */ (row) =>
    row.ordinal === 0 ? { ...row, taskId: "t-0-v2" } : row,
  );
  const swappedWindow1 = [
    { ordinal: 500, taskId: "t-500", tags: [], appSlugs: [] },
    { ordinal: 501, taskId: "t-501-v2", tags: [], appSlugs: [] },
  ];
  act(() => {
    sync.listeners[1](swappedWindow0, "complete");
    sync.listeners[2](swappedWindow1, "complete");
  });
  await waitFor(/** Confirm final swapped list settled with t-0-v2 first and t-501-v2 last. */ () =>
    expect(screen.getByTestId("swap")).toHaveTextContent("502:502:t-0-v2:t-501-v2"),
  );
  // Only the initial and final coherent lists were ever published — never a mixed snapshot with t-0-v2 and removed t-501.
  expect(seenSnapshots).toEqual(["502:502:t-0:t-501", "502:502:t-0-v2:t-501-v2"]);
});
