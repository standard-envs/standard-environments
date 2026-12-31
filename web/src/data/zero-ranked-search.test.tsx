import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { EMPTY_SEARCH_FILTER_STATE } from "@/components/search/types";
import { installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import { ZERO_WAIT_DEADLINE_MS } from "@/lib/zero-connection";
import { ZeroReadProvider } from "@/lib/zero-reads";
import { connectTo, resetSync, sync, syncJwt, zeroModule } from "@/lib/zero-reads.test-support";

import { useRankedBenchmarkSearch, useRankedTaskSearch } from "./zero-ranked-search";
import type { RankedUrlState } from "./search-v2-url";
import { packHits, packOrdinals } from "./zero-search-codec";

vi.mock("@/lib/identity", /** Supply the signed-in viewer. */ async () => (await import("@/lib/zero-reads.test-support")).identityModule);
vi.mock("@rocicorp/zero", /** Keep real named queries and control their delivery. */ async (original) => ({
  ...await original<typeof import("@rocicorp/zero")>(),
  ...(await import("@/lib/zero-reads.test-support")).zeroModule,
}));

const a = "abcdef00-0000-4000-8000-000000000001";
const b = "abcdef00-0000-4000-8000-000000000002";
const state: RankedUrlState = { q: "Mail_MAIL", filters: EMPTY_SEARCH_FILTER_STATE, datasetId: null };
const axes = ["app", "band", "capability", "difficulty", "domain", "mcp", "runtime"];
const publication = {
  datasetId: a, isCurrent: true, name: "lab/messages", version: "1", createdAt: 1, sourceRevisionKind: "git",
  sourceRevisionValue: "rev", converterName: "convert", converterVersion: "1", harborVersion: "1",
  sourceUpstream: "https://example.test", sourceDigest: null, sourcePublishedAt: null, licenseExpression: "MIT",
  licenseSource: null, notices: [], signedInScoredRunCount: 3,
  dataset: { datasetId: a, name: "lab/messages", org: "lab", taskCount: 5, description: null },
};
const word = { datasetId: a, word: "mail", directScore: 0, taskCount: 2, bestScore: 90, hits: packHits([[1, 20], [3, 90]]) };
const facets = [
  { datasetId: a, axis: "app", vals: [["inbox", 2, packOrdinals([1, 3])]] },
  { datasetId: a, axis: "runtime", vals: [[0, 1, packOrdinals([3])]] },
];
const metrics = {
  audience: "signed_in", source: "internal_ge", modelCount: 2, strongestScore: 1, weakestScore: 0,
  meanScore: 0.5, difficultyBand: "medium", typicalRuntimeSec: 30,
};
const listed = new Set<string>();

beforeEach(/** Observe network calls with the real provider mounted. */ () => {
  installFakeEventSource();
  listed.clear();
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", /** Supply only the sync mint. */ async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/search/")) listed.add(url);
    return Response.json({ token: syncJwt("sync") });
  });
});
afterEach(/** Restore real deadlines and the replica. */ () => {
  vi.useRealTimers();
  resetSync();
});

/** Wrap the search with both available transports. */
function providers() {
  const { Wrapper } = liveWrapper();
  /** Keep query and replica identity stable across updates. */
  return function SearchProviders({ children }: { children: ReactNode }) {
    return <Wrapper><ZeroReadProvider>{children}</ZeroReadProvider></Wrapper>;
  };
}

/** Flush token exchange and any batched view updates. */
async function flush() {}

/** Find the latest listener for a named query. */
function view(name: string) {
  const result = sync.views.findLast(/** Read the named query built by Zero. */ ({ query }) =>
    (query as { query: { queryName: string } }).query.queryName === name);
  expect(result, name).toBeDefined();
  return result!;
}

/** Finish a view or send an intermediate result. */
async function deliver(name: string, rows: unknown, status = "complete") {
  await act(/** Flush React and sibling notifications. */ async () => view(name).listeners[0](rows, status));
}

/** One version on the search.tasks projection. */
function task(index: number, name = "compose") {
  return {
    taskId: `10000000-0000-4000-8000-${String(index).padStart(12, "0")}`, digest: "sha256:" + index.toString(16).padStart(64, "0"),
    name, title: "Compose", appSlugs: ["inbox"], difficulty: "easy", mcps: undefined, metrics: undefined,
  };
}

/** One canonical pin and its exact version. */
function member(ordinal: number) {
  const card = task(ordinal, ordinal === 3 ? "send-mail" : "compose");
  return {
    datasetId: a, ordinal, taskId: card.taskId, taskDigest: card.digest, org: "lab", name: card.name, title: card.title,
    domain: null, category: null, tags: [], appSlugs: card.appSlugs, difficulty: card.difficulty, primaryDomainKey: null,
    primaryCapabilityKey: null, visibility: "benchmark", provenance: "benchmark_reference", state: "active",
    version: 1, digest: card.digest, forkedFromDigest: null, createdAt: 1, searchText: card.name,
    signedInRunCount: 0, signedInGradedTrialCount: 0, runReadiness: null, task: card,
  };
}

it("combines canonical Zero reads in score order without ranked HTTP or SSE", /** Merge keyed and pinned hits. */ async () => {
  const open = vi.spyOn(zeroModule.Zero.prototype, "materialize");
  const { result, unmount } = renderHook(/** Search global tasks. */ () => useRankedTaskSearch("alice", state), { wrapper: providers() });
  await act(flush);
  expect([...listed]).toEqual([]);
  expect(streamSubjects()).not.toContain("search_v2");
  expect(sync.queries).toHaveLength(4);
  expect(view("search.word").query).toMatchObject({ args: { word: "mail" } });
  expect(view("search.facets").query).toMatchObject({ args: { axes: [...axes, "shared", "superseded"] } });
  await deliver("datasets.list", [publication]);
  await deliver("search.facets", facets);
  await deliver("search.word", [word]);
  const keyed = task(8);
  await deliver("search.keyedTasks", [{
    taskId: keyed.taskId, digest: keyed.digest, name: keyed.name, title: keyed.title, searchText: " mail:40 ", facets: { app: ["inbox"], runtime: [20] },
  }]);
  expect(view("search.members").query).toMatchObject({ args: { members: [{ datasetId: a, ordinal: 1 }, { datasetId: a, ordinal: 3 }] } });
  expect(view("search.tasks").query).toMatchObject({ args: { ids: [keyed.taskId] } });
  await deliver("search.members", [member(1), member(3)]);
  await deliver("search.tasks", [keyed], "unknown");
  expect(result.current.items).toEqual([]);
  const version = { taskId: keyed.taskId, digest: keyed.digest };
  const card = { ...keyed, metrics: { ...version, ...metrics }, mcps: { ...version, names: ["messages"] } };
  await deliver("search.tasks", [card]);
  expect(result.current).toMatchObject({
    total: 3, facets: { apps: { inbox: 3 } }, hasNextPage: false,
    items: [
      { task_id: task(3).taskId, reason: { kind: "name" }, benchmark_name: "lab/messages", runtime: { median_seconds: 0 } },
      {
        task_id: keyed.taskId, reason: { kind: "task" }, benchmark_id: null, runtime: { median_seconds: 20 },
        mcps: ["messages"], empirical_metrics: { weakest_score: 0, typical_runtime_sec: 30 },
      },
      { task_id: task(1).taskId, reason: { kind: "task" } },
    ],
  });
  await deliver("search.tasks", [{ ...card, metrics: { ...card.metrics, audience: "public" }, mcps: { ...card.mcps, digest: task(7).digest } }]);
  expect(result.current.items[1]).toMatchObject({ mcps: [], empirical_metrics: null });
  await deliver("search.tasks", [{ ...card, digest: task(7).digest }]);
  expect(result.current.items.map(/** Hide a replacement version. */ item => item.task_id)).toEqual([task(3).taskId, task(1).taskId]);
  for (const name of ["search.word", "search.members", "search.tasks"]) {
    expect(open).toHaveBeenCalledWith(view(name).query, { ttl: 0 });
  }
  expect([...listed]).toEqual([]);
  unmount();
  expect(sync.destroy).toHaveBeenCalledTimes(sync.views.length);
});

it("hydrates Library matches in tier order and follows withdrawals", /** Never substitute an HTTP card for a missing publication. */ async () => {
  const { result } = renderHook(/** Library search. */ () => useRankedBenchmarkSearch("alice", { ...state, q: "mail" }), { wrapper: providers() });
  await act(flush);
  expect([...listed]).toEqual([]);
  expect(streamSubjects()).not.toContain("search_v2");
  const named = { ...publication, datasetId: b, name: "lab/mail", dataset: { ...publication.dataset, datasetId: b, name: "lab/mail" } };
  expect(view("search.facets").query).toMatchObject({ args: { axes: axes.slice(0, -1) } });
  await deliver("datasets.list", [publication, named]);
  await deliver("search.facets", facets);
  await deliver("search.word", [word]);
  expect(sync.queries).toHaveLength(4);
  expect(view("search.benchmarks").query).toMatchObject({ args: { ids: [a, b] } });
  const summary = { ...metrics, datasetId: a, scoredTaskCount: 3, totalTaskCount: 5 };
  await deliver("search.benchmarks", [{ ...publication, metrics: summary }, named]);
  expect(result.current).toMatchObject({
    total: 2, facets: { apps: { inbox: 1 } },
    items: [
      { dataset_id: b, reason: { kind: "name" }, matching_task_count: 0 },
      {
        dataset_id: a, reason: { kind: "task" }, matching_task_count: 2,
        empirical_metrics: { scored_task_count: 3, total_task_count: 5, mean_score: 0.5 },
      },
    ],
  });
  await deliver("search.benchmarks", [{ ...publication, metrics: { ...summary, audience: "public" } }]);
  expect(result.current.items).toMatchObject([{ dataset_id: a, empirical_metrics: null }]);
  await deliver("search.benchmarks", []);
  expect(result.current).toMatchObject({ items: [], total: 0, isPending: false });
  await deliver("search.benchmarks", [publication]);
  expect(result.current.items).toMatchObject([{ dataset_id: a }]);
  act(/** End this connection. */ () => connectTo("disconnected"));
  expect(result.current).toMatchObject({ items: [], isUnavailable: true, facets: undefined });
  expect([...listed]).toEqual([]);
});

it("uses real scope ordinals and full facet totals when no word or filter is set", /** Exercise a gap and a moving page boundary. */ async () => {
  const open = vi.spyOn(zeroModule.Zero.prototype, "materialize");
  const scope = { ...state, datasetId: a.toUpperCase(), q: "..." };
  const { result } = renderHook(/** Scope alone still lists pinned versions. */ () => useRankedTaskSearch("alice", scope), { wrapper: providers() });
  await act(flush);
  expect(view("search.facets").query).toMatchObject({ args: { axes } });
  expect(sync.queries).toHaveLength(2);
  const pins = Array.from({ length: 52 }, /** Nonconsecutive membership. */ (_, i) => member(i * 2 + 1));
  await deliver("datasets.list", [{ ...publication, dataset: { ...publication.dataset, taskCount: 52 } }]);
  await deliver("search.facets", [{ datasetId: a, axis: "app", vals: [["inbox", 52, packOrdinals(pins.map(pin => pin.ordinal))]] }]);
  for (const { query, listeners } of sync.views) {
    const request = query as { query: { queryName: string }; args: { part: string } };
    if (request.query.queryName === "canonicalBenchmarks.taskCount") {
      await act(/** Answer both parts of the viewer count. */ async () => listeners[0](request.args.part === "open" ? 52 : 0, "complete"));
    }
  }
  expect(open).toHaveBeenCalledWith(view("canonicalBenchmarks.tasks").query, { ttl: 0 });
  const first = view("canonicalBenchmarks.tasks").listeners[0];
  await deliver("canonicalBenchmarks.tasks", pins.slice(0, 51));
  expect(view("search.members").query).toMatchObject({ args: { members: pins.slice(0, 51).map(({ ordinal }) => ({ datasetId: a, ordinal })) } });
  await deliver("search.members", pins.slice(0, 51));
  expect(result.current).toMatchObject({ total: 52, hasNextPage: true, scope: { id: a }, facets: { apps: { inbox: 52 } } });
  expect(result.current.items).toHaveLength(50);
  const original = view("search.members").listeners[0];
  act(/** Extend the page. */ () => result.current.fetchNextPage());
  expect(result.current.items).toHaveLength(50);
  expect(result.current).toMatchObject({ isPending: false, isFetchingNextPage: true, hasNextPage: true, total: 52 });
  expect(view("canonicalBenchmarks.tasks").query).toMatchObject({ args: { datasetId: a, after: 99, limit: 50 } });
  act(/** A second request after render must keep the first page live. */ () => result.current.fetchNextPage());
  expect(result.current.items).toHaveLength(50);
  await deliver("canonicalBenchmarks.tasks", pins.slice(50));
  expect(result.current.items).toHaveLength(50);
  await act(/** A pin disappears before the next hydration completes. */ async () => original(pins.slice(1, 51), "complete"));
  expect(result.current.items).toHaveLength(49);
  expect(result.current.items[0].task_id).toBe(task(3).taskId);
  expect(result.current.total).toBeUndefined();
  await deliver("search.members", pins);
  expect(result.current.isFetchingNextPage).toBe(false);
  expect(result.current.items.at(-1)?.task_id).toBe(task(103).taskId);
  expect(result.current.hasNextPage).toBe(false);
  await act(/** A withdrawal shifts the following page. */ async () => first(pins.slice(1), "complete"));
  expect(view("canonicalBenchmarks.tasks").query).toMatchObject({ args: { after: 101 } });
  expect(result.current.items).toEqual([]);
});

it("retains common words and discards retired listeners across errors, reconnects and viewer changes", /** Eliminate stale deliveries. */ async () => {
  const { result, rerender, unmount } = renderHook(/** Follow each committed keyword. */ (q: string) =>
    useRankedTaskSearch("alice", { ...state, q }), { initialProps: "...", wrapper: providers() });
  await act(flush);
  expect(sync.views).toHaveLength(0);
  rerender("mail");
  const first = view("search.word");
  rerender("mail Mail / inbox");
  expect(sync.views).toHaveLength(5);
  const extra = view("search.word");
  expect(extra.query).toMatchObject({ args: { word: "inbox" } });
  rerender("MAIL");
  expect(sync.destroy).toHaveBeenCalledTimes(1);
  await deliver("datasets.list", [publication]);
  await deliver("search.facets", []);
  await deliver("search.keyedTasks", []);
  await act(/** A late delivery cannot satisfy the still-open word. */ async () => extra.listeners[0]([word], "complete"));
  expect(result.current.isPending).toBe(true);
  await act(/** The current word failed. */ async () => first.listeners[0]([], "error"));
  expect(result.current).toMatchObject({ items: [], isUnavailable: true, isPending: false });
  act(/** Start fresh subscriptions. */ () => result.current.refetch());
  expect(result.current.isPending).toBe(true);
  await deliver("datasets.list", [publication]);
  await deliver("search.facets", []);
  await deliver("search.keyedTasks", []);
  await deliver("search.word", []);
  expect(result.current).toMatchObject({ items: [], total: 0, isPending: false, isUnavailable: false });
  act(/** Close the socket. */ () => connectTo("disconnected"));
  expect(result.current.isUnavailable).toBe(true);
  act(/** Restart with new listeners. */ () => connectTo("connected"));
  await act(/** Ignore an old epoch. */ async () => first.listeners[0]([word], "complete"));
  expect(result.current.isPending).toBe(true);
  await deliver("datasets.list", [publication]);
  await deliver("search.facets", facets);
  await deliver("search.keyedTasks", []);
  await deliver("search.word", [word]);
  await deliver("search.members", [member(1), member(3)]);
  expect(result.current.items).toHaveLength(2);
  sync.userId = "bob";
  rerender("MAIL");
  expect(result.current).toMatchObject({ items: [], facets: undefined, isUnavailable: true });
  unmount();
  expect(sync.destroy).toHaveBeenCalledTimes(sync.views.length);
});

it("uses a lookahead even when every displayed pin is withdrawn", /** The last visible page reports surviving versions. */ async () => {
  const { result, rerender } = renderHook(/** Filter within a publication. */ (datasetId: string) =>
    useRankedTaskSearch("alice", { ...state, datasetId, q: "", filters: { ...state.filters, appSlug: ["inbox"] } }),
  { initialProps: a, wrapper: providers() });
  await act(flush);
  const pins = Array.from({ length: 53 }, /** Filter-only results follow ordinal order. */ (_, index) => member(index));
  await deliver("datasets.list", [{ ...publication, dataset: { ...publication.dataset, taskCount: 53 } }]);
  await deliver("search.facets", [{ datasetId: a, axis: "app", vals: [["inbox", 53, packOrdinals(pins.map(pin => pin.ordinal))]] }]);
  expect(sync.queries).toHaveLength(3);
  expect((view("search.members").query as { args: { members: unknown[] } }).args.members).toHaveLength(51);
  await deliver("search.members", [pins[50]]);
  expect(result.current).toMatchObject({ items: [], total: undefined, isPending: false, hasNextPage: true });
  act(/** Advance past missing hits. */ () => result.current.fetchNextPage());
  expect(result.current.isFetchingNextPage).toBe(true);
  expect(result.current).toMatchObject({ items: [], isPending: false, hasNextPage: true });
  const stale = { ...pins[52], task: task(52), taskDigest: task(51).digest };
  await deliver("search.members", [pins[51], pins[50], stale]);
  expect(result.current).toMatchObject({
    total: 2, hasNextPage: false, items: [
      { task_id: task(50).taskId, reason: { kind: "filter" } }, { task_id: task(51).taskId },
    ],
  });
  await deliver("search.members", pins);
  expect(result.current.total).toBe(53);
  rerender("");
  expect(result.current).toMatchObject({ items: [], isUnavailable: true });
  rerender("invalid");
  expect(result.current).toMatchObject({ items: [], isUnavailable: true });
  expect(sync.destroy).toHaveBeenCalledTimes(sync.views.length);
});

it("restarts the loading deadline on retry without falling back to HTTP", /** The next listener gets its own wait. */ async () => {
  vi.useFakeTimers();
  const { result } = renderHook(/** Leave the first set of queries unanswered. */ () =>
    useRankedBenchmarkSearch("alice", state), { wrapper: providers() });
  await act(flush);
  act(/** Reach the one-shot slow signal. */ () => { vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS); });
  expect(result.current).toMatchObject({ isPending: false, isUnavailable: true });
  act(/** Reopen still-pending reads. */ () => result.current.refetch());
  expect(result.current).toMatchObject({ isPending: true, isUnavailable: false });
  await deliver("datasets.list", []);
  await deliver("search.facets", []);
  await deliver("search.word", []);
  expect(result.current).toMatchObject({ total: 0, isPending: false, isUnavailable: false });
  expect([...listed]).toEqual([]);
});

it("ranks a shared pin once globally and keeps superseded pins in scope", /** Change scope without changing words. */ async () => {
  const { result, rerender } = renderHook(/** Select the scope. */ (datasetId: string | null) =>
    useRankedTaskSearch("alice", { ...state, datasetId }), { initialProps: null as string | null, wrapper: providers() });
  await act(flush);
  const other = { ...publication, datasetId: b, name: "lab/archive", dataset: { ...publication.dataset, datasetId: b, name: "lab/archive" } };
  await deliver("datasets.list", [publication, other]);
  await deliver("search.facets", [
    ...facets,
    { datasetId: a, axis: "superseded", vals: [["true", 1, packOrdinals([3])]] },
    { datasetId: a, axis: "shared", vals: [[task(1).taskId + ":" + task(1).digest, 1, packOrdinals([1])]] },
    { datasetId: b, axis: "shared", vals: [[task(1).taskId + ":" + task(1).digest, 1, packOrdinals([5])]] },
  ]);
  await deliver("search.keyedTasks", []);
  await deliver("search.word", [word, { ...word, datasetId: b, taskCount: 1, bestScore: 60, hits: packHits([[5, 60]]) }]);
  expect(view("search.members").query).toMatchObject({ args: { members: [{ datasetId: b, ordinal: 5 }] } });
  await deliver("search.members", [{ ...member(1), datasetId: b, ordinal: 5 }]);
  expect(result.current).toMatchObject({ total: 1, items: [{ benchmark_name: "lab/archive" }] });
  rerender(a);
  expect(view("search.facets").query).toMatchObject({ args: { axes } });
  await deliver("search.facets", facets);
  await deliver("search.members", [member(1), member(3)]);
  expect(result.current).toMatchObject({ total: 2, items: [{ task_id: task(3).taskId }, { task_id: task(1).taskId }] });
});

it("keeps Library cards live during expansion and drops them on a new search", /** A pending window must still reflect withdrawals. */ async () => {
  const { result, rerender } = renderHook(/** Search the Library by benchmark name. */ (q: string) =>
    useRankedBenchmarkSearch("alice", { ...state, q }), { initialProps: "mail", wrapper: providers() });
  await act(flush);
  const catalog = Array.from({ length: 52 }, /** Give each name the same prefix. */ (_, index) => {
    const datasetId = task(index).taskId;
    const name = "lab/mail-" + index;
    return { ...publication, datasetId, name, dataset: { ...publication.dataset, datasetId, name } };
  });
  await deliver("datasets.list", catalog);
  await deliver("search.facets", []);
  await deliver("search.word", []);
  const original = view("search.benchmarks").listeners[0];
  await deliver("search.benchmarks", catalog.slice(0, 51));
  expect(result.current.items).toHaveLength(50);
  act(/** Request the remaining cards. */ () => result.current.fetchNextPage());
  expect(result.current.items).toHaveLength(50);
  expect(result.current).toMatchObject({ isPending: false, isFetchingNextPage: true, total: 52, hasNextPage: true });
  act(/** A second click must not retire the completed summaries. */ () => result.current.fetchNextPage());
  expect(result.current.items).toHaveLength(50);
  const expanded = view("search.benchmarks").listeners[0];
  await act(/** Keep the old listener until the larger view answers. */ async () => original(catalog.slice(1, 51), "complete"));
  expect(result.current.items).toHaveLength(49);
  expect(result.current.items[0].dataset_id).toBe(task(1).taskId);
  rerender("unrelated");
  await act(/** An obsolete continuation completes. */ async () => expanded(catalog, "complete"));
  expect(result.current).toMatchObject({ items: [], isPending: true, isFetchingNextPage: false });
});

it("keeps the settled task window live through a slow expansion and Retry", /** Only one page can be outstanding. */ async () => {
  vi.useFakeTimers();
  const filter = { ...state, q: "", datasetId: a, filters: { ...state.filters, appSlug: ["inbox"] } };
  const { result } = renderHook(/** Rank the filtered pins. */ () => useRankedTaskSearch("alice", filter), { wrapper: providers() });
  await act(flush);
  const pins = Array.from({ length: 103 }, /** Two full pages and a partial page. */ (_, index) => member(index));
  await deliver("datasets.list", [{ ...publication, dataset: { ...publication.dataset, taskCount: pins.length } }]);
  await deliver("search.facets", [{ datasetId: a, axis: "app", vals: [["inbox", 103, packOrdinals(pins.map(pin => pin.ordinal))]] }]);
  const first = view("search.members").listeners[0];
  await deliver("search.members", pins.slice(0, 51));
  act(/** Request page two. */ () => result.current.fetchNextPage());
  const pending = view("search.members").listeners[0];
  act(/** Let the loading indicator expire. */ () => { vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS); });
  expect(result.current).toMatchObject({ isUnavailable: true, isFetchingNextPage: false, hasNextPage: true });
  act(/** The timeout does not complete page two. */ () => result.current.fetchNextPage());
  expect(result.current.items).toHaveLength(50);
  act(/** Restart the pending read. */ () => result.current.refetch());
  expect(result.current.items).toHaveLength(50);
  expect(result.current).toMatchObject({ isUnavailable: false, isFetchingNextPage: true });
  await act(/** A late response cannot finish the retry. */ async () => pending(pins.slice(0, 101), "complete"));
  await act(/** The original page still observes withdrawals. */ async () => first(pins.slice(1, 51), "complete"));
  expect(result.current.items).toHaveLength(49);
  expect(result.current.items[0].task_id).toBe(task(1).taskId);
  expect((view("search.members").query as { args: { members: unknown[] } }).args.members).toHaveLength(101);
  await deliver("search.members", pins.slice(0, 101));
  expect(result.current.items).toHaveLength(100);
  expect(result.current.hasNextPage).toBe(true);
  act(/** A successful second page allows the third. */ () => result.current.fetchNextPage());
  await deliver("search.members", [], "error");
  expect(result.current.isUnavailable).toBe(true);
  expect(result.current.items).toHaveLength(100);
  act(/** Retry a failed expansion without discarding either page. */ () => result.current.refetch());
  expect(result.current.items).toHaveLength(100);
  await deliver("search.members", pins);
  expect(result.current.items).toHaveLength(103);
  expect(result.current.hasNextPage).toBe(false);
});
