import { afterEach, expect, it, vi } from "vitest";

import { authorizedRoundsFromZero, fetchCustomBenchmarkRounds, roundsFromZero } from "./custom-benchmark-rounds-client";
import { roundWire, roundsPageWire } from "./custom-benchmark-rounds.test-support";
import { apiUrl } from "./test-support";

const BENCHMARK_ID = "5d0c1e2f-0000-4000-8000-00000000c0de";
const GROUP_ID = "11111111-0000-4000-8000-0000000000aa";

afterEach(() => {
  vi.unstubAllGlobals();
});

/** Stubs `fetch` with one JSON answer and returns the mock. */
function serve(payload: unknown, status = 200) {
  const mock = vi.fn(async () => new Response(JSON.stringify(payload), { status }));
  vi.stubGlobal("fetch", mock);
  return mock;
}

it("reads the rounds route and maps every metric", async () => {
  const fetchMock = serve(
    roundsPageWire([roundWire()], [{ group_id: GROUP_ID, failed_trials: 2 }]),
  );

  const page = await fetchCustomBenchmarkRounds(BENCHMARK_ID);

  expect(String((fetchMock.mock.calls as unknown[][])[0]?.[0])).toBe(
    apiUrl(`/custom-benchmarks/${BENCHMARK_ID}/rounds?limit=500`),
  );
  const [round] = page.items;
  expect(round).toMatchObject({
    groupId: GROUP_ID,
    roundNumber: 1,
    score: 0.5,
    bestGrade: 1,
    fullMarksTasks: 1,
    costPerFullMarksTask: 0.3,
    rewardPerDollar: 5,
    inputTokens: 3000,
    cacheTokens: 900,
    outputTokens: 300,
    cacheRatio: 0.3,
    runtimeSeconds: 180,
    errorRate: 0.25,
    complete: true,
  });
  expect(round?.configuration.judges[0]?.trialCount).toBe(3);
  expect(page.unattributedFailures.get(GROUP_ID)).toBe(2);
});

it("keeps a value no trial reported as null, never zero", async () => {
  serve(
    roundsPageWire([
      roundWire({
        cost_usd: null,
        cost_per_full_marks_task: null,
        reward_per_dollar: null,
        input_tokens: null,
        cache_tokens: null,
        output_tokens: null,
        cache_ratio: null,
        runtime_seconds: null,
      }),
    ]),
  );

  const [round] = (await fetchCustomBenchmarkRounds(BENCHMARK_ID)).items;

  expect(round?.costUsd).toBeNull();
  expect(round?.inputTokens).toBeNull();
  expect(round?.cacheRatio).toBeNull();
  expect(round?.runtimeSeconds).toBeNull();
});

it("surfaces a refusal's detail", async () => {
  serve({ detail: "no custom benchmark" }, 404);

  await expect(fetchCustomBenchmarkRounds(BENCHMARK_ID)).rejects.toMatchObject({
    status: 404,
  });
});

it("pages until it holds every row the total reports", async () => {
  const other = "22222222-0000-4000-8000-0000000000bb";
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const offset = Number(new URL(String(input), "http://localhost").searchParams.get("offset") ?? 0);
    const items = offset === 0 ? [roundWire(), roundWire({ score: 0.2 })] : [roundWire({ group_id: other })];
    return new Response(
      JSON.stringify({
        ...roundsPageWire(items, offset === 0 ? [{ group_id: GROUP_ID, failed_trials: 1 }] : []),
        total: 3,
        offset,
      }),
    );
  });
  vi.stubGlobal("fetch", fetchMock);

  const page = await fetchCustomBenchmarkRounds(BENCHMARK_ID);

  expect(fetchMock).toHaveBeenCalledTimes(2);
  expect(String(fetchMock.mock.calls[1]?.[0])).toContain("offset=2");
  expect(page.items.map((item) => item.groupId)).toEqual([GROUP_ID, GROUP_ID, other]);
  expect(page.total).toBe(3);
  expect(page.unattributedFailures.get(GROUP_ID)).toBe(1);
});

it("maps a whole versioned answer like REST and refuses incomplete pages", /** Check both readers against one wire response. */ async () => {
  const answer = {
    ...roundsPageWire([roundWire(), roundWire({ round_number: 2, score: 0.25 })], [{ group_id: GROUP_ID, failed_trials: 2 }]),
    limit: 2, scores_stale: true, scores_updating: false,
  };
  const grant = { benchmarkId: BENCHMARK_ID, key: "audience:signed_in", pageVersion: crypto.randomUUID(), answer };
  serve({ ...answer, limit: 500 });
  const rest = await fetchCustomBenchmarkRounds(BENCHMARK_ID);
  expect(rest).toMatchObject({ scoresStale: true, scoresUpdating: false, items: [{ score: 0.5 }, { score: 0.25 }] });
  expect(roundsFromZero(BENCHMARK_ID.toUpperCase(), grant)).toEqual(rest);
  for (const change of [{ pageVersion: undefined }, { pageVersion: "old" }, { key: "audience:public" }, { benchmarkId: GROUP_ID }]) {
    expect(roundsFromZero(BENCHMARK_ID, { ...grant, ...change })).toBeUndefined();
  }
  // Another benchmark's whole grant, its two ids in agreement.
  expect(roundsFromZero(BENCHMARK_ID, { ...grant, benchmarkId: GROUP_ID, answer: { ...answer, benchmark_id: GROUP_ID } })).toBeUndefined();
  for (const change of [
    { benchmark_id: GROUP_ID }, { scores_stale: undefined }, { scores_updating: undefined },
    { offset: 1 }, { limit: 500 }, { items: [roundWire()] }, { items: [roundWire(), roundWire({ score: "0" })] },
  ]) {
    expect(roundsFromZero(BENCHMARK_ID, { ...grant, answer: { ...answer, ...change } })).toBeUndefined();
  }
});

it("maps each audience's answer like REST and refuses one stored for anyone else", /** The key and organization must agree; a stored priority only orders the rows. */ async () => {
  const answer = { ...roundsPageWire([roundWire()]), limit: 1, scores_stale: false, scores_updating: true };
  const organizationId = crypto.randomUUID();
  const grant = { benchmarkId: BENCHMARK_ID, pageVersion: crypto.randomUUID(), answer, organizationId: null };
  const audiences = [
    { priority: 1, key: "user:alice" }, { priority: 2, key: "audience:evidence" }, { priority: 3, key: `bench:${BENCHMARK_ID}` },
    { priority: 4, key: `org_member:${organizationId}`, organizationId },
  ];
  serve({ ...answer, limit: 500 });
  const rest = await fetchCustomBenchmarkRounds(BENCHMARK_ID);
  expect(rest).toMatchObject({ scoresUpdating: true, items: [{ score: 0.5 }] });
  for (const audience of audiences) {
    expect(authorizedRoundsFromZero("alice", BENCHMARK_ID.toUpperCase(), { ...grant, ...audience })).toEqual(rest);
    expect(authorizedRoundsFromZero("alice", BENCHMARK_ID, { ...grant, ...audience, priority: 9 })).toEqual(rest);
  }
  const [own, , share, member] = audiences;
  for (const row of [
    { ...own, key: "user:bob" }, { ...own, organizationId }, { ...share, key: `bench:${GROUP_ID}` },
    { ...member, organizationId: null }, { ...member, organizationId: GROUP_ID }, { ...own, key: "audience:signed_in" },
    { ...own, pageVersion: "old" }, { ...own, benchmarkId: GROUP_ID },
    { ...own, benchmarkId: GROUP_ID, answer: { ...answer, benchmark_id: GROUP_ID } }, { ...own, answer: { ...answer, total: 2 } }, { ...own, answer: { ...answer, scores_stale: undefined } },
  ]) {
    expect(authorizedRoundsFromZero("alice", BENCHMARK_ID, { ...grant, ...row })).toBeUndefined();
  }
});
