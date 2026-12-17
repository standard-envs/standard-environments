import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { fallbacks, visitFresh } from "@/test/beacons";
import { resetVisibility, showDocument } from "@/test/visibility";
import { ZERO_PENDING, ZERO_WAIT_DEADLINE_MS } from "./zero-connection";
import {
  isZeroRevoked, useInvalidateZeroReadClient, useZeroDatasetRoundMembers, useZeroDatasetRounds,
  useZeroReadClient, ZeroReadProvider, zeroPackage,
} from "./zero-reads";
import { connectTo, listenerOf, resetSync, sync, syncJwt, zeroModule } from "./zero-reads.test-support";

vi.mock("@/lib/identity", async () => (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", async () => (await import("./zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async () => (await import("./zero-reads.test-support")).queriesModule);

const DATASET = "73ffc501-366f-49c4-950b-e70f29986eb9";
const OTHER = "771e2eae-1698-4eea-99b5-8d9fab2dbea1";
const ROUND = "edd0bd3f-cd1b-43df-94b6-dd3528b9a7b9";
const NEXT = "214756cf-536f-4022-97bc-45b213658661";
const header = {
  datasetId: DATASET, published: true, publicRows: true, storedAt: 1_790_000_000_000, taskCount: 12, completeRoundCount: 0,
  scoresUpdating: false, scoresStale: false, completedRows: [], incompleteRows: [],
};
const member = {
  datasetId: DATASET, ordinal: 2, taskId: "2ecc393f-f746-43e8-8d92-cafc4aaa9b7b", taskDigest: "abc", org: "org", name: "two",
  title: "Two", domain: null, category: null, difficulty: null, tags: [], appSlugs: [], primaryDomainKey: null,
  primaryCapabilityKey: null, visibility: "benchmark", provenance: "imported", state: "accepted", version: 1, digest: "abc",
  forkedFromDigest: null, createdAt: 1_780_000_000_000, searchText: "two", signedInRunCount: 0, signedInGradedTrialCount: 0, runReadiness: null,
};
const initial = { datasetId: DATASET, rowId: ROUND, ordinals: [2], enabled: true };

/** Observe the hook answers for a board and a caller-selected gap window independently. */
function useReads({ datasetId, rowId, ordinals, enabled }: typeof initial) {
  const board = useZeroDatasetRounds(datasetId, enabled);
  const members = useZeroDatasetRoundMembers(datasetId, rowId, ordinals, enabled);
  const client = useZeroReadClient();
  const invalidate = useInvalidateZeroReadClient();
  return { board, members, client, invalidate };
}

/** Mount both subscriptions and flush the provider's token mint. */
async function mount(props = initial) {
  const view = renderHook(useReads, { wrapper: ZeroReadProvider, initialProps: props });
  await act(async () => {});
  return view;
}

/** The current listener to a dataset's singleton header. */
const boardOf = (datasetId = DATASET) => listenerOf({ rounds: { datasetId } });
/** The round id scopes replies locally and never goes into the strict query arguments. */
const membersOf = (datasetId = DATASET, ordinals = [2]) => listenerOf({ membersByOrdinals: { datasetId, ordinals } });

beforeEach(() => {
  vi.spyOn(Date, "now").mockReturnValue(1_790_000_000_000);
  visitFresh("/datasets");
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", async () => Response.json({ token: syncJwt("viewer"), permissions_generation: 4 }));
  vi.spyOn(zeroPackage, "load").mockResolvedValue(zeroModule as unknown as Awaited<ReturnType<typeof zeroPackage.load>>);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  resetVisibility();
  resetSync();
});

it("requires a complete published header and keeps a withdrawal through stale partial replies", async () => {
  const { result } = await mount({ ...initial, datasetId: DATASET.toUpperCase() });
  const send = boardOf();
  act(() => send(header, "cached"));
  expect(result.current.board).toBe(ZERO_PENDING);
  act(() => send(header, "complete"));
  expect(result.current.board).toEqual(header);
  act(() => send(undefined, "complete"));
  const withdrawn = result.current.board;
  expect(isZeroRevoked(withdrawn)).toBe(true);
  act(() => send(header, "unknown"));
  expect(result.current.board).toEqual(withdrawn);
  act(() => send({ ...header, scoresStale: true, scoresUpdating: true }, "complete"));
  expect(result.current.board).toMatchObject({ scoresStale: true, scoresUpdating: true });
  expect(fallbacks()).toEqual(["datasets.rounds: withdrawn"]);
});

it("opens a new window for a different round with identical ordinals, even after a silent detour", async () => {
  const { result, rerender } = await mount();
  const first = membersOf();
  act(() => first([member], "cached"));
  expect(result.current.members).toBe(ZERO_PENDING);
  act(() => first([member], "complete"));
  expect(result.current.members).toMatchObject([{ ordinal: 2, name: "two" }]);
  rerender({ ...initial, rowId: NEXT });
  expect(result.current.members).toBe(ZERO_PENDING);
  const second = membersOf();
  rerender(initial);
  expect(result.current.members).toBe(ZERO_PENDING);
  act(() => membersOf()([{ ...member, name: "fresh" }], "complete"));
  act(() => { first([member], "complete"); second([], "complete"); });
  expect(result.current.members).toMatchObject([{ name: "fresh" }]);
  rerender({ ...initial, ordinals: [6] });
  expect(result.current.members).toBe(ZERO_PENDING);
  act(() => membersOf(DATASET, [6])([{ ...member, ordinal: 6, name: "six" }], "complete"));
  expect(result.current.members).toMatchObject([{ name: "six" }]);
});

it("distinguishes initial absence from withdrawal and advances once per loss at a fixed time", async () => {
  const { result } = await mount();
  const send = boardOf();
  vi.mocked(Date.now).mockReturnValue(1_800_000_000_000);
  act(() => send(undefined, "complete"));
  const first = result.current.board;
  expect(first).toEqual({ zeroReadRevokedAt: 1_800_000_000_000 });
  expect(fallbacks()).toEqual(["datasets.rounds: no-row"]);
  act(() => send(undefined, "complete"));
  expect(result.current.board).toEqual(first);
  act(() => send(header, "complete"));
  expect(result.current.board).toEqual(header);
  act(() => send(undefined, "complete"));
  const removed = result.current.board;
  expect(isZeroRevoked(removed) && removed.zeroReadRevokedAt).toBeGreaterThan(1_800_000_000_000);
  act(() => { send(header, "complete"); send(undefined, "complete"); });
  expect(result.current.board).not.toEqual(removed);
  expect(isZeroRevoked(result.current.board)).toBe(true);
  expect(fallbacks()).toEqual(["datasets.rounds: no-row", "datasets.rounds: withdrawn"]);
});

it("keeps fallback through reconnect and remembers the grant when the new listener answers empty first", async () => {
  const { result } = await mount();
  const old = boardOf();
  act(() => { old(header, "complete"); membersOf()([member], "complete"); });
  act(() => connectTo("offline"));
  expect(result.current.board).toBeUndefined();
  expect(result.current.members).toBeUndefined();
  act(() => connectTo("connected"));
  act(() => membersOf()([member], "cached"));
  expect(result.current.members).toBeUndefined();
  expect(result.current.board).toBeUndefined();
  act(() => { boardOf()(undefined, "complete"); membersOf()([], "complete"); });
  expect(isZeroRevoked(result.current.board)).toBe(true);
  expect(isZeroRevoked(result.current.members)).toBe(true);
  expect(fallbacks()).toContain("datasets.rounds: withdrawn");
  expect(fallbacks()).toContain("canonicalBenchmarks.membersByOrdinals: withdrawn");
  act(() => { old(header, "complete"); boardOf()(header, "cached"); });
  expect(isZeroRevoked(result.current.board)).toBe(true);
  act(() => boardOf()({ ...header, scoresUpdating: true }, "complete"));
  expect(result.current.board).toMatchObject({ scoresUpdating: true });
});

it.each(["viewer", "dataset", "enabled"])("drops both old views across a silent %s switch and ignores late answers after return", async (scope) => {
  const { result, rerender } = await mount();
  const old = boardOf();
  const oldMembers = membersOf();
  act(() => { old(header, "complete"); oldMembers([member], "complete"); });
  if (scope === "viewer") sync.userId = "bob";
  rerender({ ...initial, datasetId: scope === "dataset" ? OTHER : DATASET, enabled: scope !== "enabled" });
  await act(async () => {});
  expect(result.current.board).toBe(scope === "enabled" ? undefined : ZERO_PENDING);
  expect(result.current.members).toBe(scope === "enabled" ? undefined : ZERO_PENDING);
  sync.userId = "alice";
  rerender(initial);
  await act(async () => {});
  expect(result.current.board).toBe(ZERO_PENDING);
  expect(result.current.members).toBe(ZERO_PENDING);
  act(() => {
    boardOf()({ ...header, scoresStale: true }, "complete");
    membersOf()([{ ...member, name: "fresh" }], "complete");
    old(header, "complete");
    oldMembers([member], "complete");
  });
  expect(result.current.board).toMatchObject({ scoresStale: true });
  expect(result.current.members).toMatchObject([{ name: "fresh" }]);
});

it.each(["viewer", "dataset"])("drops delayed replies once the next %s answers and after unmount", async (scope) => {
  const { result, rerender, unmount } = await mount();
  const old = boardOf();
  const oldMembers = membersOf();
  const datasetId = scope === "dataset" ? OTHER : DATASET;
  if (scope === "viewer") sync.userId = "bob";
  rerender({ ...initial, datasetId });
  await act(async () => {});
  act(() => {
    boardOf(datasetId)({ ...header, datasetId, scoresUpdating: true }, "complete");
    membersOf(datasetId)([{ ...member, datasetId, name: "other" }], "complete");
  });
  act(() => { old(header, "complete"); oldMembers([member], "complete"); });
  expect(result.current.board).toMatchObject({ datasetId, scoresUpdating: true });
  expect(result.current.members).toMatchObject([{ name: "other" }]);
  unmount();
  expect(sync.destroy).toHaveBeenCalledTimes(sync.views.length);
  const next = await mount();
  act(() => { old(header, "complete"); oldMembers([member], "complete"); });
  expect(next.result.current.board).toBe(ZERO_PENDING);
  expect(next.result.current.members).toBe(ZERO_PENDING);
});

it("opens neither invalid datasets nor an empty ordinal window, and never holds a missing task", async () => {
  const { result, rerender } = await mount({ ...initial, datasetId: "invalid" });
  expect(result.current.board).toBeUndefined();
  expect(result.current.members).toBeUndefined();
  rerender({ ...initial, ordinals: [] });
  expect(sync.queries).toEqual([{ viewer: {} }, { rounds: { datasetId: DATASET } }]);
  expect(result.current.members).toEqual([]);
  rerender(initial);
  act(() => membersOf()([member], "complete"));
  expect(result.current.members).toMatchObject([{ name: "two" }]);
  act(() => membersOf()([], "complete"));
  expect(isZeroRevoked(result.current.members)).toBe(true);
  act(() => membersOf()([member], "cached"));
  expect(isZeroRevoked(result.current.members)).toBe(true);
});

it("drops both subscriptions on provider revocation and requires the replacement client's complete replies", async () => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  const { result } = await mount();
  const old = boardOf();
  const oldMembers = membersOf();
  act(() => { old(header, "complete"); oldMembers([member], "complete"); });
  act(() => result.current.invalidate(result.current.client!));
  expect(isZeroRevoked(result.current.board)).toBe(true);
  expect(isZeroRevoked(result.current.members)).toBe(true);
  await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
  expect(sync.options).toHaveLength(2);
  act(() => { boardOf()(header, "cached"); membersOf()([member], "cached"); });
  expect(isZeroRevoked(result.current.board)).toBe(true);
  expect(isZeroRevoked(result.current.members)).toBe(true);
  act(() => { boardOf()(header, "complete"); membersOf()([member], "complete"); });
  act(() => { old(undefined, "complete"); oldMembers([], "complete"); });
  expect(result.current.board).toEqual(header);
  expect(result.current.members).toMatchObject([{ name: "two" }]);
});

it.each(["no-url", "hidden", "skew", "not-answering", "slow"])("falls back for both subscriptions on %s", async (reason) => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  if (reason === "no-url") vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "");
  if (reason === "hidden") { sync.connection = "connecting"; showDocument("hidden"); }
  if (reason === "not-answering") { sync.connection = "connecting"; sync.reason = "AbruptClose"; }
  const { result } = await mount();
  if (reason === "skew") act(() => (sync.options[0].onUpdateNeeded as () => void)());
  if (reason === "slow") {
    expect(result.current.board).toBe(ZERO_PENDING);
    expect(result.current.members).toBe(ZERO_PENDING);
    await act(async () => { await vi.advanceTimersByTimeAsync(ZERO_WAIT_DEADLINE_MS); });
  }
  expect(result.current.board).toBeUndefined();
  expect(result.current.members).toBeUndefined();
  expect(fallbacks()).toEqual([`datasets.rounds: ${reason}`, `canonicalBenchmarks.membersByOrdinals: ${reason}`]);
});

it("gives a second loss a newer boundary even when the reader remounts in the same tick", async () => {
  vi.mocked(Date.now).mockReturnValue(1_795_000_000_000);
  const first = await mount();
  act(() => boardOf()(header, "complete"));
  act(() => boardOf()(undefined, "complete"));
  const before = first.result.current.board;
  expect(isZeroRevoked(before)).toBe(true);
  first.unmount();
  const second = await mount();
  act(() => boardOf()(header, "complete"));
  expect(second.result.current.board).toEqual(header);
  act(() => boardOf()(undefined, "complete"));
  const after = second.result.current.board;
  expect(isZeroRevoked(after) && after.zeroReadRevokedAt).toBeGreaterThan(isZeroRevoked(before) ? before.zeroReadRevokedAt : Infinity);
});
