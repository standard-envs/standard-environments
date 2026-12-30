import { readFileSync } from "node:fs";
import { act, cleanup, render, renderHook, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import groupPage from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import { pageKey } from "../../../services/zero/src/queries";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { groupChangedAt, pageForRead, useRestFollowsStoredRow, useZeroLeaderboardPage, ZeroLeaderboardPageProvider, type ZeroPageInput } from "./zero-leaderboard-page";
import { PAGE_BENCHMARK, pageReplica, pageRow } from "./zero-leaderboard-page.test-support";
import { ZERO_WAIT_DEADLINE_MS, ZeroNoClientContext, ZeroReadStartingContext } from "./zero-connection";
import { markContent, startNavigation } from "./page-reads";
import { fallbacks, loads, visitFresh } from "@/test/beacons";
import { resetVisibility, showDocument } from "@/test/visibility";
import type { LeaderboardReason } from "./zero-fallback.test-support";
import type { SeatPredicate } from "./leaderboard-facets";
import { roundWire } from "@/data/custom-benchmark-rounds.test-support";

const synced = vi.hoisted(() => ({ zero: undefined as unknown, viewer: "alice" }));
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: synced.viewer } }) }));
vi.mock("@/lib/zero-reads", () => ({ useZeroReadClient: () => synced.zero, zeroReadQueries: { leaderboards: {
  page: (args: unknown) => args,
  readerPage: /** Route this query to the reader view. */ (args: object) => ({ ...args, table: "reader" }),
  readerModelPage: /** Route this query to the reader setup. */ (args: object) => ({ ...args, table: "readerModel" }),
  datasetPage: /** Name the dataset group table the query reads. */ (args: object) => ({ ...args, table: "analyze_dataset_stats" }),
  modelPage: /** Name the benchmark model table the query reads. */ (args: object) => ({ ...args, table: "analyze_model_stats" }),
  datasetModelPage: /** Name the dataset model table the query reads. */ (args: object) => ({ ...args, table: "analyze_dataset_model_stats" }),
} } }));

// Review (inline `act`, `publish` and `it` callbacks carry no docstring) stands as decided: each is
// an argument read in place, like the 43 `act` callbacks this file had before (Code rule 1), and a
// function with a name of its own (a helper, a component, a spy's stand-in) gets a docstring.

/** A REST read the test holds open: each `read` is one counted request, and `answer` settles the latest one. */
class HeldRead {
  requests = 0;
  answer: (page: object) => void = /** Nothing to settle before the first request. */ () => undefined;
  /** Start one request that stays open until `answer` settles it. */
  read = (): Promise<object> => {
    this.requests += 1;
    return new Promise<object>(/** Keep this request's settle as `answer`. */ (resolve) => { this.answer = resolve; });
  };
}

/** Show what the hook gives a page: its row ids, rows, the line it was calculated, and when REST may answer. */
function Probe({ input, enabled }: { input: ZeroPageInput; enabled?: boolean }) {
  const live = useZeroLeaderboardPage(input, enabled);
  return <output data-testid="out">{JSON.stringify({
    ids: live.page?.items.map((row) => row.rank), offset: live.page?.offset, computed: live.page?.computed_at, board: live.page?.board_computed_at,
    updating: live.page?.scores_updating, fallback: live.fallbackReady, coldNoRow: live.coldNoRow, freshAfter: live.freshAfter > 0,
    withdrawnAt: live.withdrawnAt, evidence: live.page?.items[0]?.evidence, evidenceRef: live.page?.items[0]?.evidence_ref })}</output>;
}
/** The hook state the test component renders, parsed. */
const out = () => JSON.parse(screen.getByTestId("out").textContent ?? "{}");

beforeEach(() => { vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test"); });
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllEnvs(); resetVisibility(); synced.zero = undefined; synced.viewer = "alice"; });

it("draws a ready row on first open, in rank order, with the time it was calculated", () => {
  synced.zero = pageReplica((args) => pageRow(args));
  render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
  expect(out().ids).toEqual(groupPage.items.map((row) => row.rank));
  expect(out().computed).toBe(new Date(1000).toISOString());
  expect(out().freshAfter).toBe(false);
});

it("binds a split row to the authorized page version and board", () => {
  const boardId = "00000000-0000-4000-8000-0000000000bb";
  synced.zero = pageReplica((args) => {
    const row = pageRow(args);
    const items = row.page.items.map(({evidence, ...item}) => ({...item, evidence_count: evidence.length, evidence_part: "part"}));
    return {...row, page: {...row.page, items, evidence_board_id: boardId}};
  });
  render(<Probe input={{benchmarkId: PAGE_BENCHMARK}} />);
  expect(out().evidence).toEqual([]);
  expect(out().evidenceRef).toEqual({page: {benchmarkId: PAGE_BENCHMARK, groupId: null, partitionId: null},
    pageId: "00000000-0000-4000-8000-000000000001", boardId});
});

it("binds an incomplete row and a later cut to the replacement evidence version", () => {
  const replica = pageReplica();
  synced.zero = replica;
  const input = {benchmarkId: PAGE_BENCHMARK, offset: 1};
  const {result} = renderHook(() => useZeroLeaderboardPage(input));
  const row = pageRow({benchmarkId: PAGE_BENCHMARK, groupId: null, partitionId: null}, {calculation: 2});
  act(() => replica.publish(() => ({...row, page: {...row.page, evidence_board_id: PAGE_BENCHMARK}})));
  const page = result.current.page!;
  expect(page.items.map(item => item.configuration_id)).toEqual([groupPage.items[1].configuration_id]);
  for (const item of [page.items[0], page.incomplete[0]]) {
    expect(item.evidence_ref).toMatchObject({boardId: PAGE_BENCHMARK, pageId: "00000000-0000-4000-8000-000000000002"});
  }
  expect(replica.requests).toHaveLength(1);
});

it("times a stored page's first rows from the row the replica delivers", () => {
  visitFresh("/benchmarks/custom/abc?view=leaderboard");
  synced.zero = pageReplica((args) => pageRow(args));
  render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
  markContent();
  expect(loads()[0].firstRowsMs).toEqual(expect.any(Number));
});

it("hands the page the updating flag the stored row carries, so a Zero-served page says so", () => {
  synced.zero = pageReplica((args) => pageRow(args, { scoresUpdating: true }));
  render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
  expect(out().updating).toBe(true);
});

it("applies a single-column sort and an offset to the stored row without another read", () => {
  const replica = pageReplica((args) => pageRow(args));
  synced.zero = replica;
  const { rerender } = render(<Probe input={{ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc"] }} />);
  const byScore = [...groupPage.items].sort((a, b) => (b.mean_score ?? -1) - (a.mean_score ?? -1) || a.rank - b.rank).map((row) => row.rank);
  expect(out().ids).toEqual(byScore);
  rerender(<Probe input={{ benchmarkId: PAGE_BENCHMARK, offset: 1 }} />);
  expect(out().ids).toEqual(groupPage.items.slice(1).map((row) => row.rank));
  expect(out().offset).toBe(1);
  expect(replica.requests).toHaveLength(1);
});

it.each([
  ["two sort keys", { sort: ["mean_score:desc", "rank:asc"] }],
  ["a named revision", { revision: "sha256:old" }],
  ["a column with no stored order", { sort: ["cost:asc"] }],
])("leaves %s to REST", (_name, extra) => {
  synced.zero = pageReplica((args) => pageRow(args));
  render(<Probe input={{ benchmarkId: PAGE_BENCHMARK, ...extra }} />);
  expect(out().ids).toBeUndefined();
  expect(out().fallback).toBe(true);
  expect(pageForRead(pageRow({ benchmarkId: PAGE_BENCHMARK, groupId: null, partitionId: null }) as never, extra)).toBeUndefined();
});

it.each([
  ["re-reads REST for two sort keys", { sort: ["mean_score:desc", "rank:asc"] }, 1],
  ["re-reads REST for a column with no stored order", { sort: ["cost:asc"] }, 1],
  ["leaves a named revision alone, since the row is the current one", { revision: "sha256:old" }, 0],
  ["leaves a page Zero cuts alone, since Zero shows the change", { sort: ["mean_score:desc"] }, 0],
])("%s each time the stored row changes", (_name, extra, reads) => {
  const replica = pageReplica((args) => pageRow(args, { calculation: 1 }));
  synced.zero = replica;
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries").mockResolvedValue();
  /** Wire the follower to the hook as the leaderboard panels do. */
  function Follower() {
    const input = { benchmarkId: PAGE_BENCHMARK, ...extra };
    useRestFollowsStoredRow(["rest", "page"], useZeroLeaderboardPage(input), "revision" in extra ? extra.revision : null);
    return null;
  }
  render(<QueryClientProvider client={client}><Follower /></QueryClientProvider>);
  expect(invalidate).not.toHaveBeenCalled();
  act(() => replica.publish((args) => pageRow(args, { calculation: 2 })));
  expect(invalidate.mock.calls).toEqual(reads ? [[{ queryKey: ["rest", "page"], exact: true }]] : []);
});

/** A board held for a run: the stamp, the id and the flag stay while the stored page takes a score. */
it("re-reads a page Zero cannot cut when the stored page changes under one stamp", () => {
  const replica = pageReplica((args) => pageRow(args, { scoresUpdating: true }));
  synced.zero = replica;
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries").mockResolvedValue();
  /** Wire the follower as the leaderboard panels do. */
  function Follower() {
    useRestFollowsStoredRow(["rest", "page"], useZeroLeaderboardPage({ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc", "rank:asc"] }));
    return null;
  }
  render(<QueryClientProvider client={client}><Follower /></QueryClientProvider>);
  act(() => replica.publish((args) => pageRow(args, { scoresUpdating: true, total: 99 })));
  expect(invalidate).toHaveBeenCalledTimes(1);
  act(() => replica.publish((args) => pageRow(args, { scoresUpdating: true, total: 99 })));
  expect(invalidate).toHaveBeenCalledTimes(1);
});

/** An invalidation reuses a first read in flight and its answer clears the mark, so the change would be lost. */
it("re-reads after a first read still in flight settles, when the stored page changed during it", async () => {
  const replica = pageReplica((args) => pageRow(args, { scoresUpdating: true }));
  synced.zero = replica;
  const client = new QueryClient();
  let answer: (page: unknown) => void = () => undefined;
  const first = client.prefetchQuery({ queryKey: ["rest", "page"], queryFn: () => new Promise((resolve) => { answer = resolve; }) });
  const invalidate = vi.spyOn(client, "invalidateQueries").mockResolvedValue();
  /** Wire the follower as the leaderboard panels do. */
  function Follower() {
    useRestFollowsStoredRow(["rest", "page"], useZeroLeaderboardPage({ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc", "rank:asc"] }));
    return null;
  }
  render(<QueryClientProvider client={client}><Follower /></QueryClientProvider>);
  act(() => replica.publish((args) => pageRow(args, { scoresUpdating: true, total: 99 })));
  expect(invalidate).not.toHaveBeenCalled();
  // The row's own stamp: a later one would come from a build that already holds the change.
  await act(async () => { answer({ items: [], computed_at: new Date(1000).toISOString() }); await first; });
  await vi.waitFor(() => expect(invalidate).toHaveBeenCalledTimes(1));
});

/** REST's `computed_at` is the stored row's own stamp, so only an answer stamped after the row's current stamp holds its change. */
it.each([
  ["leaves a page change alone when the answer is stamped after the row", { total: 99 }, 2000, 1],
  ["re-reads a page change when the answer carries the row's own stamp", { total: 99 }, 1000, 2],
  ["re-reads a page change when the answer carries no stamp", { total: 99 }, undefined, 2],
  ["re-reads a moved stamp when the answer falls between the first row's stamp and the new one", { calculation: 3 }, 2000, 2],
] as const)("for a marked row that changes while REST is still reading, %s", async (_name, change, restComputedAt, requests) => {
  const replica = pageReplica((args) => pageRow(args, { scoresUpdating: true }));
  synced.zero = replica;
  const client = new QueryClient();
  const rest = new HeldRead();
  /** A panel reading REST, with the follower wired as the panels do. */
  function Panel() {
    useQuery<object>({ queryKey: ["rest", "page"], queryFn: rest.read });
    useRestFollowsStoredRow(["rest", "page"], useZeroLeaderboardPage({ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc", "rank:asc"] }));
    return null;
  }
  render(<QueryClientProvider client={client}><Panel /></QueryClientProvider>);
  expect(rest.requests).toBe(1);
  act(() => replica.publish((args) => pageRow(args, { scoresUpdating: true, ...change })));
  expect(rest.requests).toBe(1);
  const stamp = restComputedAt === undefined ? {} : { computed_at: new Date(restComputedAt).toISOString() };
  await act(async () => { rest.answer({ items: [], ...stamp }); });
  await act(async () => { await Promise.resolve(); });
  expect(rest.requests).toBe(requests);
});

/** Invalidating notifies the query cache while it runs, so a listener still installed would re-read again. */
it("re-reads once, not once per cache notice, after a first read still in flight settles", async () => {
  const replica = pageReplica((args) => pageRow(args, { scoresUpdating: true }));
  synced.zero = replica;
  const client = new QueryClient();
  let answer: (page: unknown) => void = () => undefined;
  const first = client.prefetchQuery({ queryKey: ["rest", "page"], queryFn: () => new Promise((resolve) => { answer = resolve; }) });
  // Not mocked: the real invalidation is what notifies the cache.
  const invalidate = vi.spyOn(client, "invalidateQueries");
  /** Wire the follower as the leaderboard panels do. */
  function Follower() {
    useRestFollowsStoredRow(["rest", "page"], useZeroLeaderboardPage({ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc", "rank:asc"] }));
    return null;
  }
  render(<QueryClientProvider client={client}><Follower /></QueryClientProvider>);
  act(() => replica.publish((args) => pageRow(args, { scoresUpdating: true, total: 99 })));
  await act(async () => { answer({ items: [], computed_at: new Date(1000).toISOString() }); await first; });
  await vi.waitFor(() => expect(invalidate).toHaveBeenCalled());
  expect(invalidate).toHaveBeenCalledTimes(1);
});

it("re-reads a page Zero cannot cut once when a pass that changed no number clears its flag", () => {
  const replica = pageReplica((args) => pageRow(args, { scoresUpdating: true }));
  synced.zero = replica;
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries").mockResolvedValue();
  /** Wire the follower as the leaderboard panels do. */
  function Follower() {
    useRestFollowsStoredRow(["rest", "page"], useZeroLeaderboardPage({ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc", "rank:asc"] }));
    return null;
  }
  render(<QueryClientProvider client={client}><Follower /></QueryClientProvider>);
  expect(invalidate).not.toHaveBeenCalled();
  act(() => replica.publish((args) => pageRow(args)));
  expect(invalidate).toHaveBeenCalledTimes(1);
  act(() => replica.publish((args) => pageRow(args, { scoresUpdating: true })));
  expect(invalidate).toHaveBeenCalledTimes(1);
});

it.each([["updating", { scoresUpdating: true }], ["quiet", {}]])(
  "re-reads a page Zero cannot cut once when a failed pass turns a %s page stale", /** The stamp stays, so only the flag can carry the warning. */ (_name, before) => {
    const replica = pageReplica((args) => pageRow(args, before));
    synced.zero = replica;
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries").mockResolvedValue();
    /** Wire the follower as the leaderboard panels do. */
    function Follower() {
      useRestFollowsStoredRow(["rest", "page"], useZeroLeaderboardPage({ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc", "rank:asc"] }));
      return null;
    }
    render(<QueryClientProvider client={client}><Follower /></QueryClientProvider>);
    expect(invalidate).not.toHaveBeenCalled();
    act(() => replica.publish((args) => pageRow(args, { scoresStale: true })));
    expect(invalidate).toHaveBeenCalledTimes(1);
  });

it("re-reads when stale clears while updating remains set, then ignores an updating-only change", () => {
  const replica = pageReplica((args) => pageRow(args, { scoresUpdating: true, scoresStale: true }));
  synced.zero = replica;
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries").mockResolvedValue();
  /** Wire the follower as the leaderboard panels do. */
  function Follower() {
    useRestFollowsStoredRow(["rest", "page"], useZeroLeaderboardPage({ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc", "rank:asc"] }));
    return null;
  }
  render(<QueryClientProvider client={client}><Follower /></QueryClientProvider>);
  act(() => replica.publish((args) => pageRow(args, { scoresUpdating: true })));
  expect(invalidate).toHaveBeenCalledTimes(1);
  act(() => replica.publish((args) => pageRow(args, { scoresUpdating: true, scoresStale: true })));
  expect(invalidate).toHaveBeenCalledTimes(2);
  act(() => replica.publish((args) => pageRow(args, { scoresStale: true })));
  expect(invalidate).toHaveBeenCalledTimes(2);
});

it("re-reads REST once when the first stored row arrives after REST answered a page Zero cannot cut", () => {
  const replica = pageReplica(() => undefined);
  synced.zero = replica;
  const client = new QueryClient();
  client.setQueryData(["rest", "page"], { items: [] });
  const invalidate = vi.spyOn(client, "invalidateQueries").mockResolvedValue();
  /** Wire the follower as the leaderboard panels do. */
  function Follower() {
    useRestFollowsStoredRow(["rest", "page"], useZeroLeaderboardPage({ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc", "rank:asc"] }));
    return null;
  }
  render(<QueryClientProvider client={client}><Follower /></QueryClientProvider>);
  expect(invalidate).not.toHaveBeenCalled();
  act(() => replica.publish((args) => pageRow(args, { calculation: 1 })));
  expect(invalidate.mock.calls).toEqual([[{ queryKey: ["rest", "page"], exact: true }]]);
});

/** A held board keeps its stamp while its page takes scores, so an equal stamp does not show REST is current. */
it("re-reads REST once when the first marked row carries the stamp REST already answered with", () => {
  const replica = pageReplica(() => undefined);
  synced.zero = replica;
  const client = new QueryClient();
  client.setQueryData(["rest", "page"], { items: [], computed_at: new Date(1000).toISOString() });
  const invalidate = vi.spyOn(client, "invalidateQueries").mockResolvedValue();
  /** Wire the follower as the leaderboard panels do. */
  function Follower() {
    useRestFollowsStoredRow(["rest", "page"], useZeroLeaderboardPage({ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc", "rank:asc"] }));
    return null;
  }
  render(<QueryClientProvider client={client}><Follower /></QueryClientProvider>);
  act(() => replica.publish((args) => pageRow(args, { calculation: 1, scoresUpdating: true })));
  expect(invalidate.mock.calls).toEqual([[{ queryKey: ["rest", "page"], exact: true }]]);
});

/** Invalidating notifies the query cache while it runs, so a first-row listener still installed would re-read again. */
it("re-reads once, not once per cache notice, when a first marked row's REST read settles with the row's stamp", async () => {
  const replica = pageReplica(() => undefined);
  synced.zero = replica;
  const client = new QueryClient();
  let answer: (page: unknown) => void = () => undefined;
  const first = client.prefetchQuery({ queryKey: ["rest", "page"], queryFn: () => new Promise((resolve) => { answer = resolve; }) });
  // Not mocked: the real invalidation is what notifies the cache.
  const invalidate = vi.spyOn(client, "invalidateQueries");
  /** Wire the follower as the leaderboard panels do. */
  function Follower() {
    useRestFollowsStoredRow(["rest", "page"], useZeroLeaderboardPage({ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc", "rank:asc"] }));
    return null;
  }
  render(<QueryClientProvider client={client}><Follower /></QueryClientProvider>);
  act(() => replica.publish((args) => pageRow(args, { calculation: 1, scoresUpdating: true })));
  expect(invalidate).not.toHaveBeenCalled();
  await act(async () => { answer({ items: [], computed_at: new Date(1000).toISOString() }); await first; });
  await vi.waitFor(() => expect(invalidate).toHaveBeenCalled());
  expect(invalidate).toHaveBeenCalledTimes(1);
});

/** Two reasons to re-read pile up while one read is in flight; its settling owes one re-read, not one per reason. */
it("re-reads once when a first marked row's page also changes before the read in flight settles", async () => {
  const replica = pageReplica(() => undefined);
  synced.zero = replica;
  const client = new QueryClient();
  const rest = new HeldRead();
  const first = client.prefetchQuery({ queryKey: ["rest", "page"], queryFn: rest.read });
  // Not mocked: the real invalidation is what notifies the cache.
  const invalidate = vi.spyOn(client, "invalidateQueries");
  /** Wire the follower as the leaderboard panels do. */
  function Follower() {
    useRestFollowsStoredRow(["rest", "page"], useZeroLeaderboardPage({ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc", "rank:asc"] }));
    return null;
  }
  render(<QueryClientProvider client={client}><Follower /></QueryClientProvider>);
  act(() => replica.publish((args) => pageRow(args, { calculation: 1, scoresUpdating: true })));
  act(() => replica.publish((args) => pageRow(args, { calculation: 1, scoresUpdating: true, total: 99 })));
  expect(invalidate).not.toHaveBeenCalled();
  await act(async () => { rest.answer({ items: [], computed_at: new Date(1000).toISOString() }); await first; });
  await vi.waitFor(() => expect(invalidate).toHaveBeenCalled());
  expect(invalidate).toHaveBeenCalledTimes(1);
});

/** A change delivered while a re-read is being asked for may postdate it, so it gets its own; so does a later one. */
it("re-reads for a change delivered while a re-read is being asked for, and for each change after it", () => {
  const replica = pageReplica((args) => pageRow(args, { scoresUpdating: true }));
  synced.zero = replica;
  const client = new QueryClient();
  // A later answer than the row's 1000, so the row's first arrival needs no re-read and the first call is a change's.
  client.setQueryData(["rest", "page"], { items: [], computed_at: new Date(2000).toISOString() });
  const real = client.invalidateQueries.bind(client);
  let delivered = false;
  // Not mocked: the real invalidation runs after the first call delivers its change.
  const invalidate = vi.spyOn(client, "invalidateQueries").mockImplementation(/** Deliver a change on the first call only, then invalidate. */ (...args) => {
    if (!delivered) { delivered = true; replica.publish((row) => pageRow(row, { scoresUpdating: true, total: 98 })); }
    return real(...args);
  });
  /** Wire the follower as the leaderboard panels do. */
  function Follower() {
    useRestFollowsStoredRow(["rest", "page"], useZeroLeaderboardPage({ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc", "rank:asc"] }));
    return null;
  }
  render(<QueryClientProvider client={client}><Follower /></QueryClientProvider>);
  expect(invalidate).not.toHaveBeenCalled();
  act(() => replica.publish((args) => pageRow(args, { scoresUpdating: true, total: 99 })));
  expect(invalidate).toHaveBeenCalledTimes(2);
  act(() => replica.publish((args) => pageRow(args, { scoresUpdating: true, total: 97 })));
  expect(invalidate).toHaveBeenCalledTimes(3);
});

/** A key switched away and back starts afresh, so its next change still re-reads. */
it("re-reads a page whose query key switched away and back", () => {
  const replica = pageReplica((args) => pageRow(args, { scoresUpdating: true }));
  synced.zero = replica;
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries").mockResolvedValue();
  /** Wire the follower as the leaderboard panels do, under the named key. */
  function Follower({ name }: { name: string }) {
    useRestFollowsStoredRow(["rest", name], useZeroLeaderboardPage({ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc", "rank:asc"] }));
    return null;
  }
  const view = render(<QueryClientProvider client={client}><Follower name="a" /></QueryClientProvider>);
  act(() => replica.publish((args) => pageRow(args, { scoresUpdating: true, total: 99 })));
  expect(invalidate).toHaveBeenCalledTimes(1);
  view.rerender(<QueryClientProvider client={client}><Follower name="b" /></QueryClientProvider>);
  view.rerender(<QueryClientProvider client={client}><Follower name="a" /></QueryClientProvider>);
  act(() => replica.publish((args) => pageRow(args, { scoresUpdating: true, total: 98 })));
  expect(invalidate).toHaveBeenCalledTimes(2);
});

/** TanStack cancels and restarts a re-read that has data, so waiting for it would only delay the fresh page. */
it("re-reads at once when the stamp moves during a re-read that already has data", async () => {
  const replica = pageReplica((args) => pageRow(args, { calculation: 1 }));
  synced.zero = replica;
  const client = new QueryClient();
  client.setQueryData(["rest", "page"], { items: [], computed_at: new Date(1000).toISOString() });
  const rest = new HeldRead();
  /** A panel reading REST, whose cached page is stale on mount, with the follower wired as the panels do. */
  function Panel() {
    const query = useQuery<object>({ queryKey: ["rest", "page"], queryFn: rest.read });
    useRestFollowsStoredRow(["rest", "page"], useZeroLeaderboardPage({ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc", "rank:asc"] }));
    return <output data-testid="rest">{(query.data as { computed_at?: string } | undefined)?.computed_at}</output>;
  }
  render(<QueryClientProvider client={client}><Panel /></QueryClientProvider>);
  expect(rest.requests).toBe(1);
  expect(client.getQueryState(["rest", "page"])?.fetchStatus).toBe("fetching");
  act(() => replica.publish((args) => pageRow(args, { calculation: 2 })));
  expect(rest.requests).toBe(2);
  await act(async () => { rest.answer({ items: [], computed_at: new Date(2000).toISOString() }); });
  expect(screen.getByTestId("rest").textContent).toBe(new Date(2000).toISOString());
  expect(rest.requests).toBe(2);
});

/** A first row's check needs the answer of a re-read under way, not the page cached before it. */
it("checks a first row arriving during a re-read that already has data against that re-read's answer", async () => {
  const replica = pageReplica(() => undefined);
  synced.zero = replica;
  const client = new QueryClient();
  client.setQueryData(["rest", "page"], { items: [], computed_at: new Date(500).toISOString() });
  const rest = new HeldRead();
  void client.fetchQuery({ queryKey: ["rest", "page"], queryFn: rest.read });
  // Not mocked: the real invalidation is what notifies the cache.
  const invalidate = vi.spyOn(client, "invalidateQueries");
  /** Wire the follower as the leaderboard panels do. */
  function Follower() {
    useRestFollowsStoredRow(["rest", "page"], useZeroLeaderboardPage({ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc", "rank:asc"] }));
    return null;
  }
  render(<QueryClientProvider client={client}><Follower /></QueryClientProvider>);
  expect(client.getQueryState(["rest", "page"])?.fetchStatus).toBe("fetching");
  act(() => replica.publish((args) => pageRow(args, { calculation: 1 })));
  expect(invalidate).not.toHaveBeenCalled();
  await act(async () => { rest.answer({ items: [], computed_at: new Date(1000).toISOString() }); });
  expect(invalidate).not.toHaveBeenCalled();
});

/** The first row needs nothing, since REST already answered with its stamp; the stale flip still re-reads, once. */
it("re-reads once for a first row that REST's settled answer covers, arriving with a stale flip", async () => {
  const replica = pageReplica(() => undefined);
  synced.zero = replica;
  const client = new QueryClient();
  client.setQueryData(["rest", "page"], { items: [], computed_at: new Date(1000).toISOString() });
  // Not mocked: the real invalidation is what notifies the cache.
  const invalidate = vi.spyOn(client, "invalidateQueries");
  /** Wire the follower as the leaderboard panels do. */
  function Follower() {
    useRestFollowsStoredRow(["rest", "page"], useZeroLeaderboardPage({ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc", "rank:asc"] }));
    return null;
  }
  render(<QueryClientProvider client={client}><Follower /></QueryClientProvider>);
  act(() => {
    replica.publish((args) => pageRow(args, { calculation: 1 }));
    replica.publish((args) => pageRow(args, { calculation: 1, scoresStale: true }));
  });
  await act(async () => { await Promise.resolve(); });
  expect(invalidate).toHaveBeenCalledTimes(1);
});

it.each([
  ["re-reads it once when that answer predates the row", 500, 1],
  ["leaves it alone when that answer already carries the row's computation", 1000, 0],
] as const)("for a first stored row that arrives while REST is still reading, %s", async (_name, restComputedAt, rereads) => {
  const replica = pageReplica(() => undefined);
  synced.zero = replica;
  const client = new QueryClient();
  let answer: (page: object) => void = () => undefined;
  void client.fetchQuery({ queryKey: ["rest", "page"], queryFn: () => new Promise<object>((resolve) => { answer = resolve; }) });
  const invalidate = vi.spyOn(client, "invalidateQueries").mockResolvedValue();
  /** Wire the follower as the leaderboard panels do. */
  function Follower() {
    useRestFollowsStoredRow(["rest", "page"], useZeroLeaderboardPage({ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc", "rank:asc"] }));
    return null;
  }
  render(<QueryClientProvider client={client}><Follower /></QueryClientProvider>);
  // The row's computation is stamped at 1000 (`pageRow`: calculation x 1000).
  act(() => replica.publish((args) => pageRow(args, { calculation: 1 })));
  expect(invalidate).not.toHaveBeenCalled();
  await act(async () => { answer({ items: [], computed_at: new Date(restComputedAt).toISOString() }); });
  expect(invalidate).toHaveBeenCalledTimes(rereads);
});

it("removes the page as its row goes, reads fresh REST and never shows the old page again", () => {
  const replica = pageReplica((args) => pageRow(args));
  synced.zero = replica;
  render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
  expect(out().ids).toBeDefined();
  act(() => replica.publish(() => undefined));
  expect(out().ids).toBeUndefined();
  expect(out().freshAfter).toBe(true);
  expect(out().fallback).toBe(true);
  const firstWithdrawal = out().withdrawnAt;
  expect(firstWithdrawal).toBeGreaterThan(0);
  act(() => replica.publish(() => undefined));
  expect(out().withdrawnAt).toBe(firstWithdrawal);
  act(() => replica.publish((args) => pageRow(args, { calculation: 2 })));
  expect(out().ids).toBeDefined();
  expect(out().computed).toBe(new Date(2000).toISOString());
  expect(out().withdrawnAt).toBe(0);
  act(() => replica.publish(() => undefined));
  expect(out().withdrawnAt).toBeGreaterThan(firstWithdrawal);
});

it("still owes a fresh read when the connection drops after a row left", () => {
  const replica = pageReplica((args) => pageRow(args));
  synced.zero = replica;
  render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
  act(() => replica.publish(() => undefined));
  const withdrawnAt = out().withdrawnAt;
  act(() => replica.disconnect());
  expect(out().ids).toBeUndefined();
  expect(out().freshAfter).toBe(true);
  expect(out().withdrawnAt).toBe(withdrawnAt);
});

it("keeps the page it was showing through a reconnect and reads no REST meanwhile (Q1)", () => {
  const replica = pageReplica((args) => pageRow(args));
  synced.zero = replica;
  render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
  act(() => replica.disconnect());
  expect(out().ids).toBeDefined();
  expect(out().fallback).toBe(false);
  // The reconnect's re-sync answers partially first; that is not the row going away.
  act(() => replica.publish(() => undefined, "unknown"));
  act(() => replica.reconnect());
  expect(out().ids).toBeDefined();
  act(() => replica.publish((args) => pageRow(args, { calculation: 2 })));
  expect(out().computed).toBe(new Date(2000).toISOString());
});

it("waits for a connected replica's answer within the deadline, then reads REST once it answers none", () => {
  vi.useFakeTimers();
  const replica = pageReplica(() => undefined);
  replica.publish(() => undefined, "unknown");
  synced.zero = replica;
  render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
  act(() => { vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS - 1); });
  expect(out().fallback).toBe(false);
  act(() => replica.publish(() => undefined, "complete"));
  expect(out().ids).toBeUndefined();
  expect(out().fallback).toBe(true);
});

it("reads REST once a connected replica has delivered nothing for the deadline, and shows its row when it comes", () => {
  vi.useFakeTimers();
  const replica = pageReplica(() => undefined);
  replica.publish(() => undefined, "unknown");
  synced.zero = replica;
  render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
  act(() => { vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS); });
  expect(out().fallback).toBe(true);
  act(() => replica.publish((args) => pageRow(args), "complete"));
  expect(out().ids).toBeDefined();
});

it("keeps the fresh-read boundary a replaced client leaves past the deadline", () => {
  vi.useFakeTimers();
  synced.zero = pageReplica();
  const view = render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
  expect(out().ids).toBeDefined();
  const second = pageReplica(() => undefined);
  second.publish(() => undefined, "unknown");
  synced.zero = second;
  view.rerender(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
  act(() => { vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS + 1); });
  expect(out().ids).toBeUndefined();
  expect(out().fallback).toBe(false);
  expect(out().withdrawnAt).toBe(0);
});

it("waits through the replica's first connect attempt within the deadline and reads REST once an attempt fails", () => {
  vi.useFakeTimers();
  const replica = pageReplica(() => undefined);
  replica.connecting();
  synced.zero = replica;
  render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
  act(() => { vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS - 1); });
  expect(out().fallback).toBe(false);
  act(() => replica.connecting("ConnectTimeout"));
  expect(out().fallback).toBe(true);
});

it("keeps REST answering when a failed replica connects, until its stored row lands (STA-313: the switch blanked the page)", () => {
  vi.useFakeTimers();
  const replica = pageReplica(() => undefined);
  replica.connecting();
  synced.zero = replica;
  render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
  act(() => replica.connecting("ConnectTimeout"));
  replica.publish(() => undefined, "unknown");
  act(() => replica.reconnect());
  expect(out().fallback).toBe(true);
  act(() => replica.publish(pageRow));
  expect(out().ids).toEqual(pageRow({ benchmarkId: PAGE_BENCHMARK } as Parameters<typeof pageRow>[0]).page.items.map((item) => item.rank));
  expect(out().fallback).toBe(false);
});

it("waits while the provider is still starting the replica within the deadline, and reads REST when none is coming", () => {
  vi.useFakeTimers();
  const view = render(<ZeroReadStartingContext.Provider value><Probe input={{ benchmarkId: PAGE_BENCHMARK }} /></ZeroReadStartingContext.Provider>);
  act(() => { vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS - 1); });
  expect(out().fallback).toBe(false);
  view.rerender(<ZeroReadStartingContext.Provider value={false}><Probe input={{ benchmarkId: PAGE_BENCHMARK }} /></ZeroReadStartingContext.Provider>);
  expect(out().fallback).toBe(true);
});

it("keeps REST answering when the viewer's first replica mounts after the deadline and stays silent", () => {
  vi.useFakeTimers();
  const view = render(<ZeroReadStartingContext.Provider value><Probe input={{ benchmarkId: PAGE_BENCHMARK }} /></ZeroReadStartingContext.Provider>);
  act(() => { vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS + 1); });
  expect(out().fallback).toBe(true);
  const replica = pageReplica(() => undefined);
  replica.publish(() => undefined, "unknown");
  synced.zero = replica;
  view.rerender(<ZeroReadStartingContext.Provider value={false}><Probe input={{ benchmarkId: PAGE_BENCHMARK }} /></ZeroReadStartingContext.Provider>);
  expect(out().fallback).toBe(true);
  act(() => { vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS + 1); });
  expect(out().fallback).toBe(true);
});

it("refuses a row for another benchmark or group than the one asked for", () => {
  synced.zero = pageReplica((args) => ({ ...pageRow(args), benchmarkId: "22222222-2222-4222-8222-222222222222" }));
  render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
  expect(out().ids).toBeUndefined();
});

const DATASET = "33333333-3333-4333-8333-333333333333";
const DATASET_GROUP = "44444444-4444-4444-8444-444444444444";
/** A dataset group's stored row as `analyze_dataset_stats` replicates it, for the group a read names. */
const datasetRow = (args: { datasetId?: string; groupId?: string | null }) => {
  const row: Record<string, unknown> = { ...pageRow({ benchmarkId: PAGE_BENCHMARK, groupId: args.groupId ?? null, partitionId: null }) };
  delete row.benchmarkId;
  return { ...row, datasetId: args.datasetId };
};

it("draws a dataset group's page from its stored row, reading the dataset table, and refuses another group's", () => {
  const replica = pageReplica((args) => datasetRow(args as never));
  synced.zero = replica;
  render(<Probe input={{ datasetId: DATASET, groupId: DATASET_GROUP }} />);
  expect(out().ids).toEqual(groupPage.items.map((row) => row.rank));
  expect(replica.requests).toEqual([{ datasetId: DATASET, groupId: DATASET_GROUP, partitionId: null, table: "analyze_dataset_stats" }]);
  cleanup();
  synced.zero = pageReplica((args) => ({ ...datasetRow(args as never), groupId: "55555555-5555-4555-8555-555555555555" }));
  render(<Probe input={{ datasetId: DATASET, groupId: DATASET_GROUP }} />);
  expect(out().ids).toBeUndefined();
});

it("asks Zero for the key the Zero service compares, however the ids are cased", () => {
  const replica = pageReplica((args) => pageRow(args));
  synced.zero = replica;
  const upper = { benchmarkId: PAGE_BENCHMARK.toUpperCase(), groupId: null, partitionId: null };
  render(<Probe input={upper} />);
  expect(replica.requests).toEqual([{ benchmarkId: PAGE_BENCHMARK, groupId: null, partitionId: null }]);
  expect(pageKey(replica.requests[0])).toBe(pageKey(upper));
});

/** The change signal of a group read follows the stored row when one is shown, else REST. */
it("signals a group change by the stored row's update time, else by the REST answer's", () => {
  expect(groupChangedAt(1000, 5)).toBe(1000);
  expect(groupChangedAt(undefined, 5)).toBe(5);
});

const SETUP = "22222222-2222-4222-8222-222222222222";
const share = {benchmarkId: PAGE_BENCHMARK, ownerId: "owner"};
const selection = {benchmarkId: PAGE_BENCHMARK, groupId: null, partitionId: null};

/** Two independently delivered page views on the same connection. */
function pairedReplica() {
  const owner = pageReplica(), reader = pageReplica();
  owner.publish(() => undefined, "unknown");
  reader.publish(() => undefined, "unknown");
  synced.zero = {...owner, materialize: /** Match a materialization to its table. */ (args: typeof selection & {table?: string}) =>
    (args.table?.startsWith("reader") ? reader : owner).materialize(args)};
  return {owner, reader};
}

/** A reader page with its own version and grant, separate from the owner's calculation. */
function shareRow(model = false, ownerComputedAt: number | null = 1000) {
  const row = model ? modelRow() : pageRow(selection, {calculation: 2});
  return {...row, benchmarkId: PAGE_BENCHMARK, boardId: DATASET, ownerComputedAt,
    grants: [{benchmarkId: PAGE_BENCHMARK, boardId: DATASET, pageId: row.pageId, key: `bench:${PAGE_BENCHMARK}`, updating: true}],
    page: {...row.page, evidence_board_id: DATASET}};
}

it.each([true, false])("prefers the reader page in either arrival order, owner first = %s", async ownerFirst => {
  const {owner, reader} = pairedReplica();
  render(<Probe input={share} />);
  if (ownerFirst) {
    await act(async () => owner.publish(pageRow));
    expect(out().ids).toBeUndefined();
    expect(out().fallback).toBe(false);
  }
  await act(async () => reader.publish(() => shareRow()));
  expect(out().computed).toBe(new Date(2000).toISOString());
  if (!ownerFirst) await act(async () => owner.publish(pageRow));
  expect(out()).toMatchObject({computed: new Date(2000).toISOString(), board: new Date(1000).toISOString(), updating: true,
    evidenceRef: {readerBenchmarkId: PAGE_BENCHMARK, page: selection, boardId: DATASET}});
  await act(async () => reader.publish(() => undefined));
  expect(out().ids).toBeUndefined();
  expect(out().withdrawnAt).toBeGreaterThan(0);
  expect(out().coldNoRow).toBe(false);
  await act(async () => owner.publish(pageRow));
  expect(out()).toMatchObject({computed: new Date(1000).toISOString(), withdrawnAt: 0});
});

it("waits for both empty views, and switches to an owner row delivered with the reader withdrawal", async () => {
  const {owner, reader} = pairedReplica();
  render(<Probe input={share} />);
  await act(async () => owner.publish(() => undefined));
  expect(out().fallback).toBe(false);
  await act(async () => reader.publish(() => undefined));
  expect(out()).toMatchObject({fallback: true, coldNoRow: true});
  await act(async () => reader.publish(() => shareRow(false, null)));
  expect(out().board).toBeNull();
  await act(async () => { owner.publish(pageRow); reader.publish(() => undefined); });
  expect(out()).toMatchObject({computed: new Date(1000).toISOString(), withdrawnAt: 0, freshAfter: false});
  await act(async () => { reader.publish(() => shareRow()); owner.publish(() => undefined); });
  expect(out()).toMatchObject({computed: new Date(2000).toISOString(), withdrawnAt: 0, freshAfter: false});
});

it("opens no reader view for an unknown owner or the owner, including after an account switch", async () => {
  const {owner, reader} = pairedReplica();
  const view = render(<Probe input={{...share, ownerId: null}} />);
  expect(reader.requests).toHaveLength(0);
  view.rerender(<Probe input={{...share, ownerId: "alice"}} />);
  await act(async () => owner.publish(pageRow));
  expect(out().computed).toBe(new Date(1000).toISOString());
  expect(reader.requests).toHaveLength(0);
  synced.viewer = "bob";
  view.rerender(<Probe input={{...share, ownerId: "alice"}} />);
  await act(async () => reader.publish(() => shareRow()));
  expect(out().computed).toBe(new Date(2000).toISOString());
  synced.viewer = "alice";
  view.rerender(<Probe input={{...share, ownerId: "alice"}} />);
  expect(out().computed).toBe(new Date(1000).toISOString());
  expect(reader.requests).toHaveLength(1);
});

it("retains a reader through a partial reconnect and retires it on tab return and client replacement", async () => {
  const {owner, reader} = pairedReplica();
  const view = render(<Probe input={share} />);
  await act(async () => { owner.publish(() => undefined); reader.publish(() => shareRow()); });
  act(() => owner.disconnect());
  reader.publish(() => undefined, "unknown");
  await act(async () => owner.reconnect());
  expect(out().computed).toBe(new Date(2000).toISOString());
  view.rerender(<Probe input={share} enabled={false} />);
  reader.publish(() => undefined);
  await act(async () => view.rerender(<Probe input={share} />));
  expect(out().withdrawnAt).toBeGreaterThan(0);
  expect(out().ids).toBeUndefined();
  await act(async () => reader.publish(() => shareRow()));
  expect(out().ids).toBeDefined();
  pairedReplica();
  view.rerender(<Probe input={share} />);
  expect(out().ids).toBeUndefined();
  expect(out().freshAfter).toBe(true);
});

it("shares the Standard subscription and carries the header's owner into Model page and evidence reads", async () => {
  const {reader} = pairedReplica();
  /** Open both cuts under the detail page's ownership decision. */
  function Detail({model}: {model: boolean}) {
    const live = useZeroLeaderboardPage(share);
    return <ZeroLeaderboardPageProvider input={share} value={live}>
      <Probe input={model ? {settingsId: SETUP, owner: "benchmark", benchmarkId: PAGE_BENCHMARK} : selection} />
    </ZeroLeaderboardPageProvider>;
  }
  const view = render(<Detail model={false} />);
  await act(async () => reader.publish(() => shareRow()));
  expect(out().computed).toBe(new Date(2000).toISOString());
  expect(reader.requests).toHaveLength(1);
  view.rerender(<Detail model />);
  await act(async () => reader.publish(args => shareRow("settingsId" in args)));
  expect(reader.requests[1]).toEqual({benchmarkId: PAGE_BENCHMARK, settingsId: SETUP, table: "readerModel"});
  expect(out()).toMatchObject({computed: new Date(3000).toISOString(), board: new Date(1000).toISOString(), updating: true,
    evidenceRef: {readerBenchmarkId: PAGE_BENCHMARK, page: {settingsId: SETUP, owner: "benchmark"}}});
});
it.each([
  ["a table's read to its 50-row page", {}, 50, 50, 0],
  ["a later offset to the rows left", { offset: 50 }, 50, 1, 50],
  ["nothing off a read that asks for every row", { limit: Infinity }, Infinity, 51, 0],
])("cuts %s", (_name, cut, limit, shown, first) => {
  const row = { page: { items: Array.from({ length: 51 }, (_, i) => i), limit: 51 }, pageOrders: {}, scoresUpdating: false, scoresStale: false, computedAt: 1000 };
  const page = pageForRead(row, cut)!;
  expect([page.limit, page.items.length, page.items[0]]).toEqual([limit, shown, first]);
});

/** A model setup's stored row as its table replicates it: two groups, ranked, with a stored score order. */
function modelRow(settingsId = SETUP) {
  /** One ranked model-group row of the page, at this rank and mean score. */
  const item = (rank: number, mean: number) => ({ configuration_id: `sha256:${rank}`, model_group_id: `33333333-3333-4333-8333-00000000000${rank}`,
    model_group_name: `Model ${rank}`, configuration: roundWire().configuration, rank, mean_score: mean, completed_rounds: 1, covered_tasks: 1,
    task_count: 1, next_round_covered_tasks: 0, pass_at_k: {}, evidence: [] });
  return { settingsId, pageId: "00000000-0000-4000-8000-000000000009", scoresUpdating: false, scoresStale: false, computedAt: 3000,
    page: { items: [item(1, 0.9), item(2, 0.4)], total: 2, limit: 50, offset: 0, revision: "sha256:tasks", revisions: [], incomplete: [], unresolved_group_ids: [] },
    pageOrders: { "mean_score:asc": [1, 0] } };
}

it.each([["benchmark", "analyze_model_stats"], ["dataset", "analyze_dataset_model_stats"]] as const)(
  "reads a %s model setup's stored page from its own table, cut for the viewer's sort", /** One query per owner kind, with the setup id lower-cased. */ (owner, table) => {
    const replica = pageReplica(/** Answer with the setup's stored row. */ () => modelRow());
    synced.zero = replica;
    render(<Probe input={{ settingsId: SETUP.toUpperCase(), owner, sort: ["mean_score:asc"] }} />);
    expect(replica.requests).toEqual([{ settingsId: SETUP, table }]);
    expect(out().ids).toEqual([2, 1]);
    expect(out().computed).toBe(new Date(3000).toISOString());
  });

it("never shows another setup's row for a model page", /** A row naming a different setup leaves the page to REST. */ () => {
  synced.zero = pageReplica(/** Answer with a different setup's row. */ () => modelRow("44444444-4444-4444-8444-444444444444"));
  render(<Probe input={{ settingsId: SETUP, owner: "benchmark" }} />);
  expect(out().ids).toBeUndefined();
  expect(out().coldNoRow).toBe(false);
});

describe("fallback reasons", () => {
  let cases = 0;
  beforeEach(() => {
    // A fresh path is a fresh page view, so an earlier case's reports do not hide this one's.
    cases += 1;
    window.history.pushState({}, "", `/leaderboard-case-${cases}`);
    startNavigation();
  });

  /** The two reasons only a stored page gives, each driven through the real hook with the state that makes it. */
  const CASES: Record<LeaderboardReason, () => void> = {
    "no-row": () => {
      synced.zero = pageReplica(() => undefined);
      render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
    },
    uncut: () => {
      synced.zero = pageReplica((args) => pageRow(args));
      render(<Probe input={{ benchmarkId: PAGE_BENCHMARK, sort: ["mean_score:desc", "rank:asc"] }} />);
    },
  };

  it.each(Object.keys(CASES) as LeaderboardReason[])("reports %s once, under the query that holds the page", (reason) => {
    CASES[reason]();
    expect(fallbacks()).toEqual([`leaderboards.page: ${reason}`]);
    expect(out().coldNoRow).toBe(reason === "no-row");
  });

  it("names the query it opened, for each owner kind", () => {
    const replica = pageReplica(() => undefined);
    synced.zero = replica;
    const kinds = [[{ datasetId: DATASET, groupId: DATASET_GROUP }, "leaderboards.datasetPage", "analyze_dataset_stats"],
      [{ settingsId: SETUP, owner: "benchmark" }, "leaderboards.modelPage", "analyze_model_stats"],
      [{ settingsId: SETUP, owner: "dataset" }, "leaderboards.datasetModelPage", "analyze_dataset_model_stats"]] as const;
    for (const [input, name, table] of kinds) {
      render(<Probe input={input} />);
      expect(fallbacks().at(-1)).toBe(`${name}: no-row`);
      expect(replica.requests.at(-1)).toMatchObject({ table });
      cleanup();
    }
  });

  it("reports a row taken away as withdrawn, not as no-row", () => {
    const replica = pageReplica((args) => pageRow(args));
    synced.zero = replica;
    render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
    act(() => replica.publish(() => undefined));
    expect(fallbacks()).toEqual(["leaderboards.page: withdrawn"]);
  });

  it("reports a connected replica silent for the deadline as slow, once, and not as no-row", () => {
    vi.useFakeTimers();
    const replica = pageReplica(() => undefined);
    replica.publish(() => undefined, "unknown");
    synced.zero = replica;
    render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
    act(() => { vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS - 1); });
    expect(fallbacks()).toEqual([]);
    act(() => { vi.advanceTimersByTime(1); });
    expect(fallbacks()).toEqual(["leaderboards.page: slow"]);
    act(() => { vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS); });
    expect(fallbacks()).toEqual(["leaderboards.page: slow"]);
  });

  it("reports a replica that cannot connect as not-answering", () => {
    const replica = pageReplica(() => undefined);
    replica.connecting("ConnectTimeout");
    synced.zero = replica;
    render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
    expect(fallbacks()).toEqual(["leaderboards.page: not-answering"]);
  });

  it("reports a hidden tab's unconnected replica as hidden, never slow, and keeps REST until the shown tab's replica answers", () => {
    vi.useFakeTimers();
    showDocument("hidden");
    const replica = pageReplica(() => undefined);
    replica.publish(() => undefined, "unknown");
    replica.connecting();
    synced.zero = replica;
    render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
    expect(out().fallback).toBe(true);
    act(() => { vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS); });
    expect(fallbacks()).toEqual(["leaderboards.page: hidden"]);
    showDocument("visible");
    expect(out().fallback).toBe(true);
    act(() => replica.reconnect());
    act(() => replica.publish((args) => pageRow(args)));
    expect(out().ids).toBeDefined();
    expect(fallbacks()).toEqual(["leaderboards.page: hidden"]);
  });

  it.each([["a complete empty answer", "no-row", false], ["a withdrawal", "withdrawn", true]] as const)(
    "ends REST's hold at %s, so a viewer who lost the row is owed a fresh read (STA-313)", (_, reason, owed) => {
      const replica = pageReplica(() => undefined);
      replica.connecting("ConnectTimeout");
      synced.zero = replica;
      render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
      replica.publish(() => undefined, "unknown");
      act(() => replica.reconnect());
      if (owed) act(() => replica.publish((args) => pageRow(args)));
      act(() => replica.publish(() => undefined));
      expect(fallbacks()).toEqual(["leaderboards.page: not-answering", `leaderboards.page: ${reason}`]);
      expect(out().freshAfter).toBe(owed);
    });

  it("reports the build's missing URL, and the reason the provider has no client", () => {
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "");
    const view = render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
    expect(fallbacks()).toEqual(["leaderboards.page: no-url"]);
    view.unmount();
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
    render(<ZeroNoClientContext.Provider value="skew"><Probe input={{ benchmarkId: PAGE_BENCHMARK }} /></ZeroNoClientContext.Provider>);
    expect(fallbacks()).toEqual(["leaderboards.page: no-url", "leaderboards.page: skew"]);
  });

  it("reports nothing while a replica is on its way, for a disabled read, or while a row is shown", () => {
    synced.zero = pageReplica((args) => pageRow(args));
    const input = { benchmarkId: PAGE_BENCHMARK };
    const view = render(<Probe input={input} />);
    expect(out().coldNoRow).toBe(false);
    view.unmount();
    const replica = pageReplica(() => undefined);
    synced.zero = replica;
    const disabled = render(<Probe input={input} enabled={false} />);
    expect(out().coldNoRow).toBe(false);
    expect(out().fallback).toBe(true);
    expect(replica.requests).toHaveLength(0);
    disabled.unmount();
    synced.zero = undefined;
    render(<ZeroReadStartingContext.Provider value><Probe input={{ benchmarkId: PAGE_BENCHMARK }} /></ZeroReadStartingContext.Provider>);
    expect(fallbacks()).toEqual([]);
  });
});

describe("team facet pages", () => {
  const golden = JSON.parse(readFileSync("../services/api/tests/fixtures/team_leaderboard_facets.json", "utf8")).page;
  const items = golden.items.map((row: { rank: number }) => ({
    ...groupPage.items[0], ...row, configuration_id: String(row.rank),
  }));
  const base = pageRow({ benchmarkId: PAGE_BENCHMARK, groupId: null, partitionId: null }, { items, total: items.length });
  const legacy = { ...base, page: { ...base.page, incomplete: [], workflows: golden.workflows } };
  const row = { ...legacy, page: { ...legacy.page, workflow_enriched: true } };
  const query = { filters: golden.filters, offset: golden.cut.offset, limit: golden.cut.limit };

  /** Try the same complete replica with each filter list. */
  const read = (seat_filters: SeatPredicate[]) => pageForRead(row, { filters: { seat_filters } });

  it("shows Building for workflow filters even when an old page carries a summary", () => {
    for (const filters of [{ competitor_kind: "single" as const }, { seat_filters: [{ role: ["builder"] }] },
      { step: "build", min_score: 0 }, { step: "build", max_score: 0, include_unscored: true }]) {
      const waiting = pageForRead(legacy, { filters });
      expect(waiting).toMatchObject({ building: true, items: [], incomplete: [], total: 0 });
      expect(waiting?.workflows).toBeUndefined();
      expect(pageForRead(row, { filters })).toBeDefined();
    }
    expect(pageForRead(legacy, { filters: { step: "build" } })).toBeDefined();
    expect(pageForRead(legacy, { filters: { min_score: 0 } })).toBeDefined();
    expect(pageForRead(row, query)).not.toHaveProperty("workflow_enriched");
  });

  it("leaves invalid bounds and text to REST even when unscored rows could match", () => {
    for (const filters of [{ min_score: 1, max_score: 0 }, { min_score: Number.NaN }, { max_score: Infinity }, { step: "x\0" }]) {
      expect(pageForRead(row, { filters: { ...filters, include_unscored: true } })).toBeUndefined();
    }
    for (const bad of ["\0", "\ud800", "\udfff"]) {
      expect(read([{ role: [bad] }])).toBeUndefined();
      expect(read([{ labels: { [bad]: ["ok"] } }])).toBeUndefined();
      expect(read([{ labels: { key: [bad] } }])).toBeUndefined();
    }
    expect(read([{ role: ["🛠"] }])?.total).toBe(0);
  });

  it("filters seats on browsers without String.isWellFormed", () => {
    const method = Object.getOwnPropertyDescriptor(String.prototype, "isWellFormed");
    Reflect.deleteProperty(String.prototype, "isWellFormed");
    try {
      const roles = [{ role: ["builder", "🛠"] }];
      expect(() => read(roles)).not.toThrow();
      expect(read(roles)?.total).toBe(3);
      expect(read([{ role: ["x\ud800y"] }])).toBeUndefined();
    } finally {
      if (method) Object.defineProperty(String.prototype, "isWellFormed", method);
    }
  });

  it("defers oversized UTF-8 filters to REST at the byte boundary", () => {
    const value = "é".repeat(2035) + "x";
    const atLimit = [{ role: ["builder", value] }];
    expect(new TextEncoder().encode(JSON.stringify(atLimit))).toHaveLength(4096);
    expect(read(atLimit)?.total).toBe(3);
    expect(read([{ role: ["builder", value + "x"] }])).toBeUndefined();
  });

  it("counts label keys across distinct predicates even when their names repeat", () => {
    const labels = Object.fromEntries(Array.from({ length: 32 }, (_, i) => [String(i), ["x"]]));
    const left = { labels, role: ["builder"] }, right = { labels, role: ["lead"] };
    expect(read([left, right, left])?.total).toBe(0);
    expect(read([left, { ...right, labels: { ...labels, extra: ["x"] } }])).toBeUndefined();
  });

  it("counts distinct field and label choices across the entire filter", () => {
    const values = Array.from({ length: 64 }, (_, i) => String(i));
    const left = { model: values };
    expect(read([left, { labels: { rung: [...values, "0"] } }, left])?.total).toBe(0);
    expect(read([left, { labels: { rung: [...values, "64"] } }])).toBeUndefined();
  });

  it("defers invalid predicates to REST and counts equivalent predicates once", () => {
    const predicates = Array.from({ length: 16 }, (_, i) => ({ role: ["builder", String(i)] }));
    expect(read([{}])).toBeUndefined();
    expect(read([{ role: [], labels: { rung: [] } }])).toBeUndefined();
    expect(read([...predicates, { role: ["builder"] }])).toBeUndefined();
    expect(read([...predicates, { role: ["0", "builder", "0"], labels: { empty: [] } }])?.total).toBe(3);
  });

  it("cuts the same filtered ranks and total as REST before paging", () => {
    const page = pageForRead(row, query);
    expect({ ranks: page?.items.map((item) => item.rank), total: page?.total,
      offset: page?.offset, limit: page?.limit }).toEqual(golden.cut);
  });

  it("recuts a single subscription as filters and replica metadata change", () => {
    const replica = pageReplica(() => row);
    synced.zero = replica;
    const view = render(<Probe input={{ benchmarkId: PAGE_BENCHMARK, ...query }} />);
    expect(out().ids).toEqual([4]);
    view.rerender(<Probe input={{ benchmarkId: PAGE_BENCHMARK, filters: { competitor_kind: "single" } }} />);
    expect(out().ids).toEqual([1]);
    expect(replica.requests).toHaveLength(1);
    act(() => replica.publish(() => base));
    expect(out()).toMatchObject({ ids: [], fallback: false });
    act(() => replica.publish(() => row));
    expect(out().ids).toEqual([1]);
    expect(replica.requests).toHaveLength(1);
  });

  it.each([false, true])("waits for a shared page rebuild without requesting REST, model = %s", async (model) => {
    const { reader } = pairedReplica();
    const input: ZeroPageInput = model ? { settingsId: SETUP, owner: "benchmark", benchmarkId: PAGE_BENCHMARK } : selection;
    /** Use the owner's identity from the detail view for either page subscription. */
    function Detail({ children }: { children: React.ReactNode }) {
      const live = useZeroLeaderboardPage(share);
      return <ZeroLeaderboardPageProvider input={share} value={live}>{children}</ZeroLeaderboardPageProvider>;
    }
    const { result } = renderHook(() => useZeroLeaderboardPage({ ...input, filters: { step: "build", min_score: 0.5 } }), { wrapper: Detail });
    const shared = shareRow(model);
    /** Deliver the Standard page to the detail view alongside the selected setup. */
    const deliver = (page: object) => reader.publish(args => model && !("settingsId" in args) ? shareRow() : { ...shared, page });
    for (const workflow_enriched of [undefined, false, null]) {
      await act(async () => deliver({ ...shared.page, workflow_enriched }));
      expect(result.current.page).toMatchObject({ building: true, items: [], incomplete: [] });
      expect(result.current.page?.evidence_board_id).toBeUndefined();
      expect(result.current.fallbackReady).toBe(false);
    }
    await act(async () => deliver({ ...shared.page, incomplete: [], workflows: { ...golden.workflows, steps: ["build"] },
      workflow_enriched: true, items: shared.page.items.map((item, index) => ({ ...item, competitor_kind: "single", step_scores: { build: index === 1 ? 0.8 : 0.1 } })) }));
    expect(result.current.page?.items.map(item => item.rank)).toEqual([model ? 2 : 3]);
    expect(result.current.page?.items[0].evidence_ref?.readerBenchmarkId).toBe(PAGE_BENCHMARK);
    await act(async () => reader.publish(() => undefined));
    expect(result.current.page).toBeUndefined();
    expect(result.current.withdrawnAt).toBeGreaterThan(0);
  });

  it("retains the requested column order across matching ranks", () => {
    const page = pageForRead(row, { ...query, sort: ["rank:desc"] });
    expect(page?.items.map((item) => item.rank)).toEqual([2]);
  });

  it("falls back when a filtered replica lacks workflows or a team roster off page", () => {
    expect(pageForRead({ ...base, page: { ...base.page, workflow_enriched: true } }, query)).toBeUndefined();
    const old = { ...row, page: { ...row.page, items: items.map((item: { rank: number }) =>
      item.rank === 4 ? { ...item, team: undefined } : item) } };
    expect(pageForRead(old, query)).toBeUndefined();
    expect(pageForRead(old, {})).toBeDefined();
  });
});
