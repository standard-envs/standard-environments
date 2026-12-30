import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { pageSchema } from "@/data/custom-benchmark-leaderboard";
import fixture from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import { useZeroLeaderboardEvidence, type EvidenceDemand } from "./zero-leaderboard-evidence";
import { ZERO_WAIT_DEADLINE_MS } from "./zero-connection";
import { ZeroReadProvider, zeroPackage } from "./zero-reads";
import { connectTo, resetSync, sync, syncJwt, zeroModule } from "./zero-reads.test-support";

vi.mock("@/lib/identity", async () => (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/queries", async importOriginal => {
  const original = await importOriginal<typeof import("../../../services/zero/src/queries")>();
  return {...original, queries: {...original.queries, leaderboards: {evidenceParts: (args: unknown) => args}}};
});

const boardId = "11111111-1111-4111-8111-111111111111";
const pageId = "22222222-2222-4222-8222-222222222222";
const ref = {boardId, pageId, page: {benchmarkId: boardId, groupId: null, partitionId: null}};
const full = pageSchema.parse(fixture);
const parts = full.items.map((row, i) => ({boardId, part: `["pageEvidence", "${pageId}", "${row.configuration_id}"]`,
  digest: String(i).repeat(64), content: row.evidence}));
const page = {...full, evidence_board_id: boardId, items: full.items.map((row, i) => ({...row, evidence: [], evidence_ref: ref,
  evidence_count: row.evidence.length, evidence_part: parts[i].part, evidence_digest: parts[i].digest}))};

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  vi.stubGlobal("fetch", async () => Response.json({token: syncJwt("test")}));
  vi.spyOn(zeroPackage, "load").mockResolvedValue(zeroModule as never);
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); resetSync(); });

/** Run through the real listener and deadline, controlling just the materialized view. */
function open(demand: EvidenceDemand = "all") {
  return renderHook(({cut, wanted}) => useZeroLeaderboardEvidence(cut, wanted),
    {initialProps: {cut: page, wanted: demand}, wrapper: ZeroReadProvider});
}

it("keeps a complete cut through reconnect, retires a missing part and restores in page order", async () => {
  const {result} = open();
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({...ref, parts: parts.map(row => row.part)});
  act(() => sync.listeners[0]([parts[0]], "unknown"));
  expect(result.current.pending).toBe(true);
  act(() => sync.listeners[0]([...parts].reverse(), "complete"));
  expect(result.current.complete?.items.map(row => row.evidence)).toEqual(full.items.map(row => row.evidence));
  expect(result.current.complete?.incomplete).toEqual(full.incomplete);
  act(() => connectTo("disconnected", "offline"));
  act(() => connectTo("connected"));
  act(() => sync.listeners[1]([parts[1]], "unknown"));
  expect(result.current.complete?.items[0].evidence).toEqual(full.items[0].evidence);
  act(() => sync.listeners[1]([parts[1]], "complete"));
  expect(result.current.complete).toBeUndefined();
  expect(result.current.lostAt).toBeGreaterThan(0);
  act(() => sync.listeners[1](parts, "complete"));
  expect(result.current.complete?.items[1].evidence).toEqual(full.items[1].evidence);
});

it("keeps the reader benchmark on an Analyze batch and refuses mixed owner and reader references", async () => {
  const readerRef = {...ref, readerBenchmarkId: boardId};
  const items = page.items.map(row => ({...row, evidence_ref: readerRef}));
  const {result, rerender} = open([]);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  rerender({cut: {...page, items: [items[0], page.items[1]]}, wanted: "all"});
  expect(sync.views).toHaveLength(0);
  rerender({cut: {...page, items}, wanted: "all"});
  expect(sync.queries[0]).toEqual({...readerRef, parts: parts.map(row => row.part)});
  act(() => sync.listeners[0](parts, "complete"));
  expect(result.current.complete?.items.map(row => row.evidence)).toEqual(full.items.map(row => row.evidence));
});

it("requires the board, digest, count and valid trials together before accepting a selection", async () => {
  const {result} = open("first");
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({...ref, parts: [parts[0].part]});
  for (const change of [{boardId: pageId}, {digest: parts[1].digest}, {content: parts[0].content.slice(1)},
    {content: parts[0].content.map(item => ({...item, trial_id: "invalid"}))}]) {
    act(() => sync.listeners[0]([{...parts[0], ...change}], "complete"));
    expect(result.current.selected).toBeUndefined();
    expect(result.current.lostAt).toBeGreaterThan(0);
    act(() => sync.listeners[0]([parts[0]], "complete"));
    expect(result.current.selected?.[0].evidence).toEqual(parts[0].content);
  }
});

it("opens no view for an empty pick, an explicitly empty row or a mismatched identity", async () => {
  const {result, rerender} = open([]);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  expect(result.current.selected).toEqual([]);
  rerender({cut: {...page, items: [{...page.items[0], evidence_count: 0}]}, wanted: "all"});
  expect(result.current.complete?.items[0].evidence).toEqual([]);
  rerender({cut: {...page, items: [{...page.items[0], evidence_part: parts[1].part}]}, wanted: "first"});
  expect(result.current.selected).toBeUndefined();
  expect(sync.views).toHaveLength(0);
});

it("retires a replaced digest under one stamp, falls back once and accepts the new part", async () => {
  const {result, rerender} = open("first");
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([parts[0]], "complete"));
  expect(result.current.selected?.[0].evidence).toEqual(parts[0].content);
  vi.useFakeTimers();
  const changed = {...page, items: [{...page.items[0], evidence_digest: parts[1].digest}]};
  rerender({cut: changed, wanted: "first"});
  act(() => sync.listeners[0]([parts[0]], "complete"));
  expect(result.current.pending).toBe(true);
  act(() => vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS));
  expect(result.current.pending).toBeFalsy();
  expect(result.current.selected).toBeUndefined();
  act(() => sync.listeners[1]([{...parts[0], digest: parts[1].digest, content: parts[1].content}], "complete"));
  expect(result.current.selected?.[0].evidence).toEqual(parts[1].content);
  sync.userId = "bob";
  rerender({cut: changed, wanted: "first"});
  expect(result.current.selected).toBeUndefined();
  act(() => sync.listeners[1]([parts[0]], "complete"));
  expect(result.current.selected).toBeUndefined();
});

it("reads a Model selection by saved id and requests an unfinished group once on the full page", async () => {
  const ids = ["aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"];
  const modelRef = {...ref, page: {settingsId: boardId, owner: "benchmark" as const}};
  const batch = parts.map((part, i) => ({...part, part: `["pageEvidence", "${pageId}", "${ids[i]}"]`}));
  const items = page.items.map((row, i) => ({...row, model_group_id: ids[i], model_group_name: i ? "Late" : "Early",
    evidence_ref: modelRef, evidence_part: batch[i].part}));
  const setup = {...page, group_id: null, partition_id: null, items, incomplete: [items[1]]};
  const {result, rerender} = renderHook((wanted: EvidenceDemand) => useZeroLeaderboardEvidence(setup, wanted),
    {initialProps: [`group:${ids[1]}`] as EvidenceDemand, wrapper: ZeroReadProvider});
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({...modelRef, parts: [batch[1].part]});
  act(() => sync.listeners[0]([batch[1]], "complete"));
  expect(result.current.selected?.map(row => row.evidence)).toEqual([batch[1].content]);
  rerender("all");
  expect(sync.queries[1]).toEqual({...modelRef, parts: batch.map(row => row.part)});
  act(() => sync.listeners[1]([...batch].reverse(), "complete"));
  expect(result.current.complete?.items.map(row => row.evidence)).toEqual(full.items.map(row => row.evidence));
  expect(result.current.complete?.incomplete[0].evidence).toEqual(batch[1].content);
  act(() => sync.listeners[1]([batch[0], {...batch[1], digest: batch[0].digest}], "complete"));
  expect(result.current.complete).toBeUndefined();
  expect(result.current.lostAt).toBeGreaterThan(0);
});
