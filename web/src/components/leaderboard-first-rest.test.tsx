import { QueryClient, QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import standardPage from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import standardGroups from "@/data/__fixtures__/code-review-leaderboard-groups-summary.json";
import { modelGroupKey, modelGroupScopes, modelGroupSummarySchema } from "@/data/leaderboard-model-groups";
import { FakeSource, installFakeEventSource, LiveQueryProvider } from "@/lib/live-events.test-support";
import { pageReplica, pageRow } from "@/lib/zero-leaderboard-page.test-support";
import { resetVisibility, showDocument } from "@/test/visibility";
import { CustomBenchmarkLeaderboard } from "./custom-benchmark-leaderboard";
import { useLeaderboardComparison } from "./leaderboard-group-bar";
import { ModelGroupsLeaderboard } from "./leaderboard-model-groups";
import { ID, page, row, settings, SETUP } from "./leaderboard-model-groups.test-support";

const synced = vi.hoisted(() => ({ zero: undefined as unknown, role: "contributor" }));
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: "owner", role: synced.role } }) }));
vi.mock("@/lib/zero-reads", () => ({ useZeroRows: () => undefined, useZeroReadClient: () => synced.zero, zeroReadQueries: { leaderboards: {
  page: (args: unknown) => args, datasetPage: (args: unknown) => args, modelPage: (args: unknown) => args, datasetModelPage: (args: unknown) => args,
} } }));

const SUBJECT = `leaderboard:${ID}`;
const DEFINITION = `comparison_definition:${ID}:owner`;
const FLAVORS = ["Model", "Standard", "Standard group link"] as const;
type Flavor = typeof FLAVORS[number];

/** Return a page with a known first-row score that can differ across reads. */
function scoredPage(model: boolean, score: number) {
  return model ? page({ items: [row({ mean_score: score })] })
    : { ...standardPage, items: standardPage.items.map((item, i) => i === 0 ? { ...item, mean_score: score } : item) };
}

/** Mount the real leaderboard with a missing replica row and manually settled HTTP pages. */
function openBoard(flavor: Flavor, { withLive = true, owner = "custom", audience = "custom", role = "contributor", stalled = false, cachedSummary = false, holdOpening = false, slowZero = false }:
  { withLive?: boolean; owner?: "custom" | "dataset"; audience?: "custom" | "public"; role?: "contributor" | "dev"; stalled?: boolean; cachedSummary?: boolean; holdOpening?: boolean; slowZero?: boolean } = {}) {
  const model = flavor === "Model";
  const replica = pageReplica(() => undefined);
  if (stalled || slowZero) replica.publish(() => undefined, "unknown");
  synced.zero = replica;
  synced.role = role;
  localStorage.setItem(`ge.leaderboard-grouping:owner:custom:${ID}`, JSON.stringify({ mode: model ? "models" : "standard", opening: JSON.stringify(["custom", SETUP]) }));
  if (flavor === "Standard group link") window.history.replaceState(null, "", `/?leaderboard_group=${standardGroups.groups[0].group_id}`);
  if (owner === "dataset" && model) window.history.replaceState(null, "", `/?leaderboard_models_audience=${audience}`);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  // A Model summary another view already read is not cold, so only the page waits for the stream.
  if (cachedSummary) client.setQueryData(modelGroupScopes.summary(modelGroupKey("custom", "owner", ID, "custom")), modelGroupSummarySchema.parse({ ...settings(), settings_id: SETUP }));
  const pages: ((response: Response) => void)[] = [];
  let summaries = 0, setup = SETUP;
  const heldSummary = Promise.withResolvers<void>();
  const heldOpening = Promise.withResolvers<void>();
  vi.stubGlobal("fetch", vi.fn(/** Record the page requests and let definition reads answer immediately. */ (input: string) => {
    const path = new URL(input, "http://localhost").pathname;
    if (path.endsWith("/summary") || path.endsWith("/groups")) {
      summaries += 1;
      const datasetGroups = { ...standardGroups, version: "v1", tasks: [], run_groups: [], task_versions: [], harness_versions: {} };
      const answer = Response.json(model ? { ...settings(), settings_id: setup } : owner === "dataset" ? datasetGroups : standardGroups);
      return stalled ? heldSummary.promise.then(() => answer) : Promise.resolve(answer);
    }
    if (path.endsWith("/default")) {
      const answer = Response.json({ audience: "custom", settings_ids: { custom: SETUP, public: SETUP } });
      return holdOpening ? heldOpening.promise.then(() => answer) : Promise.resolve(answer);
    }
    return new Promise<Response>(/** Let the test choose when this read's version lands. */ (resolve) => { pages.push(resolve); });
  }));
  const view = owner === "custom" ? <CustomBenchmarkLeaderboard benchmarkId={ID} devUserId="owner" canEdit />
    : model ? <ModelGroupsLeaderboard benchmarkId={ID} devUserId="owner" ownerKind={owner} isAdmin={role === "dev"} />
      : <DatasetStandard />;
  render(withLive ? <LiveQueryProvider client={client}>{view}</LiveQueryProvider> : <QueryClientProvider client={client}>{view}</QueryClientProvider>);
  return {
    client, replica, pages, releaseSummary: heldSummary.resolve, releaseOpening: heldOpening.resolve,
    /** How many definition summary requests have started. */
    summaries: () => summaries,
    /** Make the next summary return another setup while the REST page key stays the same. */
    setSetup: (id: string) => { setup = id; },
    /** Return the specified score to a page request that started earlier. */
    answer: async (read: number, score: number) => {
      await act(async () => { pages[read](Response.json(scoredPage(model, score))); });
      await flushQueries();
    },
  };
}

/** Render a score from a named Library Standard group through its shared reader. */
function DatasetStandard() {
  const { query } = useLeaderboardComparison({ benchmarkId: ID, ownerKind: "dataset", devUserId: "owner" });
  return <output>{query.data?.items[0]?.mean_score?.toFixed(4)}</output>;
}

/** Step only the notifications already queued by the React Query scheduler. */
async function flushQueries() {
  await act(async () => { await vi.advanceTimersByTimeAsync(5); });
}

/** The newest stream the page still holds open. */
function newestStream() {
  return FakeSource.instances.filter((source) => !source.closed).at(-1)!;
}

/** The newest page stream must have asked for the exact leaderboard subject. */
function leaderboardStream() {
  const stream = FakeSource.instances.at(-1)!;
  expect(new URL(stream.url, "http://localhost").searchParams.getAll("s")).toContain(SUBJECT);
  return stream;
}

/** Deliver a production-shaped ready array and settle its query notifications. */
async function ready(stream: FakeSource, subjects?: string[]) {
  await act(async () => { stream.emit("ready", subjects && JSON.stringify(subjects)); });
  await flushQueries();
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date", "performance", "setTimeout", "clearTimeout"] });
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  installFakeEventSource();
});

it("does not start Standard reads before the opening setup resolves", async () => {
  const board = openBoard("Standard group link", { withLive: false, holdOpening: true });
  await flushQueries();
  expect(board.pages).toHaveLength(0);
  expect(board.summaries()).toBe(0);
  await act(async () => { board.releaseOpening(); });
  await flushQueries();
  expect(board.pages).toHaveLength(1);
  expect(board.summaries()).toBe(1);
});

it("starts the Standard summary without waiting for a slow Zero page", async () => {
  const board = openBoard("Standard group link", { withLive: false, slowZero: true });
  await flushQueries();
  expect(board.summaries()).toBe(1);
  expect(board.pages).toHaveLength(0);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  localStorage.clear();
  resetVisibility();
  window.history.replaceState(null, "", "/");
  synced.zero = undefined;
});

describe.each(FLAVORS)("%s", (flavor) => {
  it("subscribes before the first cold REST reads and reads the summary and the covered page once each", async () => {
    const board = openBoard(flavor);
    await flushQueries();
    expect(board.pages).toHaveLength(0);
    expect(board.summaries()).toBe(0);
    const first = newestStream();
    expect(new URL(first.url, "http://localhost").searchParams.getAll("s")).toContain(DEFINITION);
    // A replaced stream's ready covers nothing, so the summary still waits for the current one.
    const replaced = FakeSource.instances.find((source) => source !== first);
    if (replaced) {
      await ready(replaced);
      expect(board.summaries()).toBe(0);
    }
    await ready(first);
    expect(board.summaries()).toBe(1);
    const stream = leaderboardStream();
    if (stream !== first) {
      expect(board.pages).toHaveLength(0);
      await ready(stream);
    }
    expect(board.pages).toHaveLength(1);
    await board.answer(0, 0.321);
    expect(screen.getAllByText("0.3210").length).toBeGreaterThan(0);
    expect(board.pages).toHaveLength(1);
    expect(board.summaries()).toBe(1);
  });

  it("catches up on late coverage after an omitted subject let the first read start", async () => {
    const board = openBoard(flavor);
    await flushQueries();
    // With no group named, the page subscribes after the summary, which this ready releases.
    const opening = newestStream();
    if (!new URL(opening.url, "http://localhost").searchParams.getAll("s").includes(SUBJECT)) await ready(opening);
    const stream = leaderboardStream();
    expect(board.pages).toHaveLength(0);
    await ready(stream, [DEFINITION]);
    expect(board.pages).toHaveLength(1);
    await ready(stream);
    expect(board.pages).toHaveLength(1);
    await board.answer(0, 0.321);
    expect(board.pages).toHaveLength(2);
    await board.answer(1, 0.654);
    expect(screen.queryAllByText("0.3210")).toHaveLength(0);
    expect(screen.getAllByText("0.6540").length).toBeGreaterThan(0);
  });
});

it("does not restart the opening wait when Model replaces a setup under the same REST key", async () => {
  const board = openBoard("Model", { cachedSummary: true });
  await flushQueries();
  leaderboardStream();
  expect(board.pages).toHaveLength(0);
  const replacement = "22222222-0000-4000-8000-0000000000ef";
  board.setSetup(replacement);
  await act(async () => {
    await board.client.invalidateQueries({ predicate: (query) => query.queryKey.at(-1) === "summary" });
  });
  await flushQueries();
  expect(board.replica.requests.at(-1)).toMatchObject({ settingsId: replacement });
  expect(board.pages).toHaveLength(1);
  await board.answer(0, 0.654);
  expect(screen.getAllByText("0.6540").length).toBeGreaterThan(0);
});

it("starts REST immediately when a slow Zero read answers before the held Standard summary", async () => {
  const board = openBoard("Standard", { stalled: true });
  await flushQueries();
  await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
  expect(board.pages).toHaveLength(0);
  await act(async () => { board.replica.publish(() => undefined, "complete"); });
  await act(async () => { board.releaseSummary(); });
  await flushQueries();
  leaderboardStream();
  expect(board.pages).toHaveLength(1);
  await board.answer(0, 0.321);
  expect(screen.getAllByText("0.3210").length).toBeGreaterThan(0);
});

/** Open a token replacement before its old stream ends. */
async function replaceStream(original: FakeSource) {
  await act(async () => {
    original.emit("stream", "11111111-1111-4111-8111-111111111111");
    original.emit("expiring", "10000");
  });
  const replacement = leaderboardStream();
  expect(replacement).not.toBe(original);
  return replacement;
}

it("preserves the first read deadline across stream replacement and catches up on late coverage", async () => {
  const timer = vi.spyOn(globalThis, "setTimeout");
  const board = openBoard("Model", { cachedSummary: true });
  await flushQueries();
  const original = leaderboardStream();
  await act(async () => { await vi.advanceTimersByTimeAsync(600); });
  const replacement = await replaceStream(original);
  await act(async () => { await vi.advanceTimersByTimeAsync(380); });
  expect(board.pages).toHaveLength(0);
  expect(timer.mock.calls.filter(([, delay]) => delay === 1000)).toHaveLength(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(20); });
  expect(board.pages).toHaveLength(1);
  await ready(replacement);
  await act(async () => { original.emit("end"); });
  await board.answer(0, 0.321);
  expect(board.pages).toHaveLength(2);
  await board.answer(1, 0.654);
  expect(screen.getAllByText("0.6540").length).toBeGreaterThan(0);
});

it.each([true, false])("opens the first read after both handover events (ready first: %s)", async (readyFirst) => {
  const board = openBoard("Standard group link");
  await flushQueries();
  const original = leaderboardStream();
  const replacement = await replaceStream(original);
  if (readyFirst) await ready(replacement);
  else await act(async () => { original.emit("end"); });
  expect(board.pages).toHaveLength(0);
  if (readyFirst) await act(async () => { original.emit("end"); });
  else await ready(replacement);
  expect(board.pages).toHaveLength(1);
  await board.answer(0, 0.654);
  expect(board.pages).toHaveLength(1);
  expect(screen.getAllByText("0.6540").length).toBeGreaterThan(0);
});

it("re-reads when a change reaches the stream while the first covered page is in flight", async () => {
  const board = openBoard("Model");
  await flushQueries();
  const stream = leaderboardStream();
  await ready(stream);
  expect(board.pages).toHaveLength(1);
  await act(async () => { stream.changed([SUBJECT]); });
  expect(board.pages).toHaveLength(1);
  await board.answer(0, 0.321);
  expect(board.pages).toHaveLength(2);
  await board.answer(1, 0.654);
  expect(screen.queryAllByText("0.3210")).toHaveLength(0);
  expect(screen.getAllByText("0.6540").length).toBeGreaterThan(0);
});

it("retains Model recovery when a definition stream is still retiring at token handover", async () => {
  const board = openBoard("Model");
  await flushQueries();
  const original = leaderboardStream();
  expect(FakeSource.instances.filter((source) => !source.closed)).toHaveLength(2);
  const replacement = await replaceStream(original);
  await act(async () => { replacement.changed([SUBJECT]); original.emit("end"); });
  expect(board.pages).toHaveLength(0);
  await ready(replacement);
  expect(board.pages).toHaveLength(1);
  await board.answer(0, 0.321);
  expect(board.pages).toHaveLength(2);
  await board.answer(1, 0.654);
  expect(screen.queryAllByText("0.3210")).toHaveLength(0);
  expect(screen.getAllByText("0.6540").length).toBeGreaterThan(0);
});

it("retains Standard recovery when a definition stream is still retiring at token handover", async () => {
  const board = openBoard("Standard group link", { slowZero: true });
  await flushQueries();
  await act(async () => { board.replica.publish(() => undefined, "complete"); });
  await flushQueries();
  const original = leaderboardStream();
  expect(FakeSource.instances.filter((source) => !source.closed)).toHaveLength(2);
  const replacement = await replaceStream(original);
  await act(async () => { replacement.changed([SUBJECT]); original.emit("end"); });
  expect(board.pages).toHaveLength(0);
  await ready(replacement);
  expect(board.pages).toHaveLength(1);
  await board.answer(0, 0.321);
  expect(board.pages).toHaveLength(2);
  await board.answer(1, 0.654);
  expect(screen.queryAllByText("0.3210")).toHaveLength(0);
  expect(screen.getAllByText("0.6540").length).toBeGreaterThan(0);
});

it.each(["no-provider", "hidden", "stream-error"] as const)("starts REST promptly on %s", async (why) => {
  if (why === "hidden") showDocument("hidden");
  const board = openBoard("Model", { withLive: why !== "no-provider" });
  await flushQueries();
  if (why === "stream-error") {
    expect(board.pages).toHaveLength(0);
    const stream = leaderboardStream();
    await act(async () => { stream.readyState = 0; stream.onerror?.(); });
  }
  expect(board.pages).toHaveLength(1);
  await board.answer(0, 0.321);
  expect(screen.getAllByText("0.3210").length).toBeGreaterThan(0);
});

it.each([true, false])("prefers an arriving Zero row (before REST: %s)", async (beforeRest) => {
  const board = openBoard("Model");
  await flushQueries();
  const stream = leaderboardStream();
  expect(board.pages).toHaveLength(0);
  if (!beforeRest) await ready(stream);
  await act(async () => {
    board.replica.publish(() => ({
      settingsId: SETUP, page: scoredPage(true, 0.654), pageId: SETUP, pageOrders: {}, computedAt: 1000, scoresUpdating: false, scoresStale: false,
    }));
  });
  if (beforeRest) await ready(stream);
  else await board.answer(0, 0.321);
  expect(board.pages).toHaveLength(Number(!beforeRest));
  expect(screen.queryAllByText("0.3210")).toHaveLength(0);
  expect(screen.getAllByText("0.6540").length).toBeGreaterThan(0);
});

it("keeps ordinary catch-up when another enabled observer starts the waiting page's key", async () => {
  const board = openBoard("Model");
  await flushQueries();
  expect(board.pages).toHaveLength(0);
  const query = board.client.getQueryCache().findAll().find(({ queryKey }) => queryKey.at(-2) === "page")!;
  const other = new QueryObserver(board.client, { ...query.options, queryKey: query.queryKey, enabled: true });
  const stop = other.subscribe(() => {});
  try {
    expect(board.pages).toHaveLength(1);
    await ready(leaderboardStream());
    await board.answer(0, 0.321);
    expect(board.pages).toHaveLength(2);
    await board.answer(1, 0.654);
    expect(screen.getAllByText("0.6540").length).toBeGreaterThan(0);
  } finally {
    stop();
  }
});

it.each([
  ["Standard group link", "custom", "contributor"],
  ["Model", "public", "dev"],
  ["Model", "custom", "contributor"],
] as const)("opens a Library %s page for the %s audience (%s)", async (flavor, audience, role) => {
  const board = openBoard(flavor, { owner: "dataset", audience, role });
  await flushQueries();
  const stream = leaderboardStream();
  expect(board.pages).toHaveLength(0);
  await ready(stream);
  await board.answer(0, 0.321);
  expect(board.pages).toHaveLength(1);
  expect(screen.getAllByText("0.3210").length).toBeGreaterThan(0);
});

const [FIRST_GROUP] = standardGroups.groups;
const LATER_GROUP = { ...FIRST_GROUP, group_id: "33333333-0000-4000-8000-000000000003", name: "Later" };
const PICKED_GROUP = { ...FIRST_GROUP, group_id: "44444444-0000-4000-8000-000000000004", name: "Picked" };

/** Draw Standard as Analyze does, on the group its list names when none is chosen. */
function OpeningStandard({ owner }: { owner: "custom" | "dataset" }) {
  const { settings: bar, query } = useLeaderboardComparison({ benchmarkId: ID, ownerKind: owner, devUserId: "owner", evidence: owner === "custom" ? "all" : undefined, openOnResults: true });
  return <>{bar}<output>{query.data?.items[0]?.mean_score?.toFixed(4)}</output></>;
}

/** Open Standard with a controlled group list, stream admission and next Zero answer. */
async function openStandard(owner: "custom" | "dataset", stored: string[] = [], opens: string | null = LATER_GROUP.group_id,
  { pending = false, late = false }: { pending?: boolean; late?: boolean } = {}) {
  const replica = pageReplica((args) => {
    if (!stored.includes(args.groupId ?? FIRST_GROUP.group_id)) return undefined;
    const row = pageRow(args, args.groupId ? {} : { items: [], total: 0 });
    return { ...row, datasetId: ID, page: { ...row.page, benchmark_id: ID, group_id: row.groupId } };
  });
  synced.zero = replica;
  const reads: string[] = [], pages: ((score: number) => void)[] = [];
  vi.stubGlobal("fetch", vi.fn(/** Answer the list at once and hold each page, noting the group it asked for. */ (input: string) => {
    const { pathname, searchParams } = new URL(input, "http://localhost");
    if (/\/groups(\/summary)?$/.test(pathname)) {
      reads.push("list");
      return Promise.resolve(Response.json({ ...standardGroups, version: "v1", tasks: [], run_groups: [], task_versions: [], harness_versions: {},
        groups: [FIRST_GROUP, LATER_GROUP, PICKED_GROUP], opens_group_id: opens }));
    }
    const group = searchParams.get("group_id") ?? pathname.split("/").at(-2)!;
    reads.push(group);
    return new Promise<Response>((resolve) => {
      pages.push((score) => resolve(Response.json({ ...scoredPage(false, score), benchmark_id: ID, group_id: group })));
    });
  }));
  render(<LiveQueryProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><OpeningStandard owner={owner} /></LiveQueryProvider>);
  await flushQueries();
  if (pending) await act(async () => { replica.publish(() => undefined, "unknown"); });
  const beforeReady = [...reads];
  if (late) {
    // Let the list's deadline pass while the stream has yet to admit any subject.
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    await flushQueries();
  } else await ready(newestStream());
  return { reads, beforeReady, replica, /** Settle one page read with this score. */ answer: async (read: number, score: number) => {
    await act(async () => { pages[read](score); });
    await flushQueries();
  } };
}

it("reads a named page when a stored split replaces inline rows without available parts", async () => {
  const {reads, replica, answer} = await openStandard("custom", [LATER_GROUP.group_id]);
  expect(reads).toEqual(["list"]);
  await act(async () => replica.publish(args => {
    const row = pageRow(args);
    const items = row.page.items.map(({evidence, ...item}) => ({...item, evidence_count: evidence.length,
      evidence_part: `["pageEvidence", "${row.pageId}", "${item.configuration_id}"]`}));
    return {...row, page: {...row.page, items, evidence_board_id: ID, group_id: LATER_GROUP.group_id}};
  }));
  await flushQueries();
  expect(reads).toEqual(["list", LATER_GROUP.group_id]);
  await answer(0, 0.321);
  expect(screen.getByText("0.3210")).toBeInTheDocument();
});

it("reads the later group a custom benchmark opens once, after the stream covers it, when Zero holds the first group", async () => {
  const { reads, answer } = await openStandard("custom", [FIRST_GROUP.group_id], LATER_GROUP.group_id, { late: true });
  expect(reads).toEqual(["list"]);
  await ready(leaderboardStream(), [SUBJECT]);
  expect(reads).toEqual(["list", LATER_GROUP.group_id]);
  await answer(0, 0.321);
  expect(screen.getByText("0.3210")).toBeInTheDocument();
  expect(reads).toEqual(["list", LATER_GROUP.group_id]);
});

it.each([["custom", LATER_GROUP.group_id], ["dataset", LATER_GROUP.group_id], ["dataset", null]] as const)(
  "reads a %s benchmark's list and the group it opens (named: %s) once each after one ready, with no stored page", async (owner, opens) => {
    const { reads, answer } = await openStandard(owner, [], opens);
    expect(reads).toEqual(["list", opens ?? FIRST_GROUP.group_id]);
    await answer(0, 0.321);
    expect(screen.getByText("0.3210")).toBeInTheDocument();
    expect(reads).toEqual(["list", opens ?? FIRST_GROUP.group_id]);
    expect(FakeSource.instances).toEqual([leaderboardStream()]);
  });

it("reads a dataset's group picked by hand once, on the stream the visit opened with", async () => {
  const { reads, answer } = await openStandard("dataset");
  await answer(0, 0.321);
  fireEvent.change(screen.getByRole("combobox", { name: "Leaderboard group" }), { target: { value: PICKED_GROUP.group_id } });
  await flushQueries();
  await answer(1, 0.654);
  expect(screen.getByText("0.6540")).toBeInTheDocument();
  expect(reads).toEqual(["list", LATER_GROUP.group_id, PICKED_GROUP.group_id, "list"]);
  expect(FakeSource.instances).toEqual([leaderboardStream()]);
});

it("keeps the dataset stream without reading a stored page again", async () => {
  const { reads } = await openStandard("dataset", [LATER_GROUP.group_id]);
  await act(async () => { newestStream().changed([SUBJECT]); });
  await flushQueries();
  expect(screen.getByText("0.4788")).toBeInTheDocument();
  expect(reads).toEqual(["list"]);
  expect(FakeSource.instances).toEqual([leaderboardStream()]);
});

it("shows a change made before a late ready to the group a visit opened", async () => {
  const { reads, answer } = await openStandard("custom", [FIRST_GROUP.group_id], LATER_GROUP.group_id, { late: true });
  await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
  expect(reads).toEqual(["list", LATER_GROUP.group_id]);
  await answer(0, 0.321);
  await ready(leaderboardStream());
  await answer(1, 0.654);
  expect(screen.getByText("0.6540")).toBeInTheDocument();
});

it("reads a group picked by hand at once, though the visit opened another", async () => {
  const { reads } = await openStandard("custom", [FIRST_GROUP.group_id, LATER_GROUP.group_id]);
  expect(reads).toEqual(["list"]);
  fireEvent.change(screen.getByRole("combobox", { name: "Leaderboard group" }), { target: { value: PICKED_GROUP.group_id } });
  await flushQueries();
  leaderboardStream();
  expect(reads).toEqual(["list", PICKED_GROUP.group_id]);
});

describe.each(["custom", "dataset"] as const)("%s Standard opening", (owner) => {
  it("reads a manual pick once with no list refresh after a linked stored page", async () => {
    window.history.replaceState(null, "", `/?leaderboard_group=${FIRST_GROUP.group_id}`);
    const { reads, answer } = await openStandard(owner, [FIRST_GROUP.group_id]);
    const opening = newestStream();
    expect(reads).toEqual(["list"]);
    fireEvent.change(screen.getByLabelText("Leaderboard group"), { target: { value: PICKED_GROUP.group_id } });
    await flushQueries();
    expect(reads).toEqual(["list", PICKED_GROUP.group_id]);
    await answer(0, 0.654);
    if (newestStream() !== opening) await ready(newestStream());
    expect(screen.getByText("0.6540")).toBeInTheDocument();
    expect(reads).toEqual(["list", PICKED_GROUP.group_id]);
    expect(FakeSource.instances).toEqual([leaderboardStream()]);
  });

  it("starts fresh after an intervening stored page and still refreshes on a score change", async () => {
    window.history.replaceState(null, "", `/?leaderboard_group=${FIRST_GROUP.group_id}`);
    const { reads, answer } = await openStandard(owner, [LATER_GROUP.group_id]);
    await answer(0, 0.321);
    const selector = screen.getByLabelText("Leaderboard group");
    fireEvent.change(selector, { target: { value: LATER_GROUP.group_id } });
    await flushQueries();
    expect(screen.getByText("0.4788")).toBeInTheDocument();
    fireEvent.change(selector, { target: { value: PICKED_GROUP.group_id } });
    await flushQueries();
    await answer(1, 0.654);
    expect(reads).toEqual(["list", FIRST_GROUP.group_id, PICKED_GROUP.group_id]);
    await act(async () => { leaderboardStream().changed([SUBJECT]); });
    await answer(2, 0.789);
    expect(reads).toEqual(["list", FIRST_GROUP.group_id, PICKED_GROUP.group_id, PICKED_GROUP.group_id, "list"]);
    expect(screen.getByText("0.7890")).toBeInTheDocument();
  });

  it("waits for coverage on a cold initial link", async () => {
    window.history.replaceState(null, "", `/?leaderboard_group=${PICKED_GROUP.group_id}`);
    const { beforeReady, reads, answer } = await openStandard(owner);
    expect(beforeReady).toEqual([]);
    expect(reads.filter((id) => id !== "list")).toEqual([PICKED_GROUP.group_id]);
    await answer(0, 0.321);
    expect(screen.getByRole("combobox", { name: "Leaderboard group" })).toHaveValue(PICKED_GROUP.group_id);
    expect(screen.getByText("0.3210")).toBeInTheDocument();
  });

  it.each([PICKED_GROUP, LATER_GROUP])("starts a manual pick of $name before ready while Zero checks the opening", async (picked) => {
    const { reads, replica, answer } = await openStandard(owner, [FIRST_GROUP.group_id], LATER_GROUP.group_id, { pending: true, late: owner === "custom" });
    const selector = screen.getByRole("combobox", { name: "Leaderboard group" });
    expect(selector).toHaveValue(LATER_GROUP.group_id);
    expect(replica.requests.at(-1)?.groupId).toBe(LATER_GROUP.group_id);
    // Exercise a covered handover on the dataset and late admission on the custom benchmark.
    const original = owner === "dataset" ? leaderboardStream() : undefined;
    if (original) await replaceStream(original);
    fireEvent.change(selector, { target: { value: picked.group_id } });
    await flushQueries();
    expect(new URLSearchParams(location.search).get("leaderboard_group")).toBe(picked.group_id);
    expect(reads).toEqual(["list"]);
    await act(async () => { replica.publish(() => undefined); });
    await flushQueries();
    expect(reads).toEqual(["list", picked.group_id]);
    const stream = leaderboardStream();
    if (original) await act(async () => { original.emit("end"); });
    await ready(stream);
    await answer(0, 0.321);
    if (!original) {
      expect(reads).toEqual(["list", picked.group_id, "list", picked.group_id]);
      await answer(1, 0.654);
    }
    expect(screen.getByText(original ? "0.3210" : "0.6540")).toBeInTheDocument();
    expect(selector).toHaveValue(picked.group_id);
  });

  it("returns to the automatic group on Back and catches up after a dropped stream", async () => {
    const { reads, answer } = await openStandard(owner);
    await answer(0, 0.321);
    const selector = screen.getByRole("combobox", { name: "Leaderboard group" });
    fireEvent.change(selector, { target: { value: PICKED_GROUP.group_id } });
    await flushQueries();
    await answer(1, 0.654);
    expect(selector).toHaveValue(PICKED_GROUP.group_id);
    window.history.back();
    await flushQueries();
    expect(selector).toHaveValue(LATER_GROUP.group_id);
    expect(screen.getByText("0.3210")).toBeInTheDocument();
    const stream = leaderboardStream();
    await act(async () => { stream.readyState = 0; stream.onerror?.(); });
    await ready(stream);
    expect(reads.filter((id) => id !== "list")).toEqual([LATER_GROUP.group_id, PICKED_GROUP.group_id, LATER_GROUP.group_id]);
    await answer(2, 0.789);
    expect(screen.getByText("0.7890")).toBeInTheDocument();
  });
});
