import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import groupPage from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import { pageKey } from "../../../services/zero/src/queries";
import { groupChangedAt, pageForRead, useZeroLeaderboardPage, type ZeroPageInput } from "./zero-leaderboard-page";
import { PAGE_BENCHMARK, pageReplica, pageRow } from "./zero-leaderboard-page.test-support";

const synced = vi.hoisted(() => ({ zero: undefined as unknown }));
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: "alice" } }) }));
vi.mock("@/lib/zero-reads", () => ({ useZeroReadClient: () => synced.zero, zeroReadQueries: { leaderboards: { page: (args: unknown) => args } } }));

/** Show what the hook gives a page: its row ids, rows, the line it was calculated, and when REST may answer. */
function Probe({ input }: { input: ZeroPageInput }) {
  const live = useZeroLeaderboardPage(input);
  return <output data-testid="out">{JSON.stringify({
    ids: live.page?.items.map((row) => row.rank), offset: live.page?.offset, computed: live.page?.computed_at,
    updating: live.page?.scores_updating, fallback: live.fallbackReady, freshAfter: live.freshAfter > 0 })}</output>;
}
/** The hook state the test component renders, parsed. */
const out = () => JSON.parse(screen.getByTestId("out").textContent ?? "{}");

beforeEach(() => { vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test"); });
afterEach(() => { cleanup(); vi.unstubAllEnvs(); synced.zero = undefined; });

it("draws a ready row on first open, in rank order, with the time it was calculated", () => {
  synced.zero = pageReplica((args) => pageRow(args));
  render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
  expect(out().ids).toEqual(groupPage.items.map((row) => row.rank));
  expect(out().computed).toBe(new Date(1000).toISOString());
  expect(out().freshAfter).toBe(false);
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

it("removes the page when its row leaves, reads fresh REST and never shows the old page again", () => {
  const replica = pageReplica((args) => pageRow(args));
  synced.zero = replica;
  render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
  expect(out().ids).toBeDefined();
  act(() => replica.publish(() => undefined));
  expect(out().ids).toBeUndefined();
  expect(out().freshAfter).toBe(true);
  expect(out().fallback).toBe(true);
  act(() => replica.publish((args) => pageRow(args, { calculation: 2 })));
  expect(out().ids).toBeDefined();
  expect(out().computed).toBe(new Date(2000).toISOString());
});

it("treats a lost connection as a revocation: no old page, fresh REST", () => {
  const replica = pageReplica((args) => pageRow(args));
  synced.zero = replica;
  render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
  act(() => replica.disconnect());
  expect(out().ids).toBeUndefined();
  expect(out().freshAfter).toBe(true);
  expect(out().fallback).toBe(true);
});

it("refuses a row for another benchmark or group than the one asked for", () => {
  synced.zero = pageReplica((args) => ({ ...pageRow(args), benchmarkId: "22222222-2222-4222-8222-222222222222" }));
  render(<Probe input={{ benchmarkId: PAGE_BENCHMARK }} />);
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
