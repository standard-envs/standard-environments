import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiRequestError, HarnessVersionRequestError } from "./client";
import {
  CampaignDuplicateError,
  CampaignHeldError,
  CampaignRangeError,
  endCampaign,
  fetchCampaign,
  fetchCampaignComparison,
  fetchCampaignTasks,
  launchCampaignRange,
} from "./campaigns-client";

const CAMPAIGN = "11111111-1111-4111-8111-111111111111";
const GROUP = "22222222-2222-4222-8222-222222222222";
const DATASET = "33333333-3333-4333-8333-333333333333";
const TASK = "44444444-4444-4444-8444-444444444444";
const RUN = { agents: ["codex"], nAttempts: 1, sandbox: "docker" };

/** The body each stubbed post received. */
function bodies(fetcher: ReturnType<typeof vi.fn>): Record<string, unknown>[] {
  return fetcher.mock.calls.map((call) => JSON.parse(String((call[1] as RequestInit).body)));
}

/** A launch route that claims up to 500 tasks from each piece's first ordinal. */
function claimingFetch() {
  return vi.fn(async (_url: string, init: RequestInit) => {
    const body = JSON.parse(String(init.body)) as { from_ordinal: number; to_ordinal: number };
    const last = Math.min(body.from_ordinal + 499, body.to_ordinal);
    return Response.json(
      { campaign_id: CAMPAIGN, group_id: GROUP, claimed: last - body.from_ordinal + 1, last_ordinal: last },
      { status: 202 },
    );
  });
}

afterEach(() => vi.unstubAllGlobals());

/** The client distinguishes an owed snapshot from stored standings at the HTTP boundary. */
it("reads the Building response and decodes the saved campaign comparison", async () => {
  const fetcher = vi.fn()
    .mockResolvedValueOnce(Response.json({ status: "building" }, { status: 202 }))
    .mockResolvedValueOnce(Response.json({
      outside_trials: 3,
      rows: [{
        config_digest: "other-setup",
        harness: "codex",
        harness_version: "1",
        model_provider: "openai",
        model_name: "other-model",
        reasoning_effort: "high",
        effective_reasoning_effort: "high",
        task_means: { 2: 0.75 },
      }],
    }));
  vi.stubGlobal("fetch", fetcher);
  const signal = new AbortController().signal;

  await expect(fetchCampaignComparison(CAMPAIGN, signal)).resolves.toBeNull();
  await expect(fetchCampaignComparison(CAMPAIGN, signal)).resolves.toEqual({
    outsideTrials: 3,
    rows: [{
      configDigest: "other-setup",
      harness: "codex",
      harnessVersion: "1",
      modelProvider: "openai",
      modelName: "other-model",
      reasoningEffort: "high",
      effectiveReasoningEffort: "high",
      taskMeans: { 2: 0.75 },
    }],
  });
  const request = [`/api/ge/campaigns/${CAMPAIGN}/comparison`, { cache: "no-store", signal }];
  expect(fetcher.mock.calls).toEqual([request, request]);
});

/** The board's refusal handling depends on the error type and status surviving HTTP decoding. */
it.each([401, 403, 404])("rejects comparison HTTP %i with a typed refusal", async (status) => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({ detail: "Comparison refused" }, { status })));

  const read = fetchCampaignComparison(CAMPAIGN);

  await expect(read).rejects.toBeInstanceOf(ApiRequestError);
  await expect(read).rejects.toMatchObject({ status, message: "Comparison refused" });
});

describe("launchCampaignRange", () => {
  it("carries a refused release from the campaign start response to its picker", async () => {
    const message = "Choose a release recorded for Codex.";
    const fetcher = vi.fn(async () => Response.json({
      detail: message,
      harness_version_refusal: {
        code: "uncataloged_harness_version",
        harness: "codex",
        version: "9.9.9",
      },
    }, { status: 409 }));
    vi.stubGlobal("fetch", fetcher);

    const start = launchCampaignRange({
      target: { source: { kind: "dataset", id: DATASET } },
      fromOrdinal: 0,
      toOrdinal: 0,
      idempotencyKey: "key",
      run: { ...RUN, harnessVersions: { codex: "9.9.9" } },
    });

    await expect(start).rejects.toBeInstanceOf(HarnessVersionRequestError);
    await expect(start).rejects.toMatchObject({
      message,
      status: 409,
      refusal: { harness: "codex", version: "9.9.9" },
    });
    expect(fetcher).toHaveBeenCalledExactlyOnceWith("/api/ge/campaigns", expect.any(Object));
  });

  it("posts a 1,200-task range as three joins under one key per piece", async () => {
    const fetcher = claimingFetch();
    vi.stubGlobal("fetch", fetcher);

    const result = await launchCampaignRange({
      target: { campaignId: CAMPAIGN },
      fromOrdinal: 0,
      toOrdinal: 1199,
      idempotencyKey: "key",
      run: RUN,
    });

    expect(result).toEqual({ campaignId: CAMPAIGN, claimed: 1200 });
    expect(fetcher.mock.calls.map((call) => call[0])).toEqual(Array(3).fill(`/api/ge/campaigns/${CAMPAIGN}/joins`));
    expect(bodies(fetcher).map(({ from_ordinal, to_ordinal, idempotency_key }) => [from_ordinal, to_ordinal, idempotency_key])).toEqual([
      [0, 1199, "key:0"],
      [500, 1199, "key:1"],
      [1000, 1199, "key:2"],
    ]);
  });

  it("tells each piece how many tasks the form still has left to claim", async () => {
    const fetcher = claimingFetch();
    vi.stubGlobal("fetch", fetcher);

    const result = await launchCampaignRange({
      target: { campaignId: CAMPAIGN },
      fromOrdinal: 0,
      toOrdinal: 1199,
      maxTasks: 1000,
      idempotencyKey: "key",
      run: RUN,
    });

    expect(result).toEqual({ campaignId: CAMPAIGN, claimed: 1000 });
    expect(bodies(fetcher).map(({ max_tasks }) => max_tasks)).toEqual([1000, 500]);
  });

  it("stops when a replayed piece already covers a count read after a reload", async () => {
    const fetcher = claimingFetch();
    vi.stubGlobal("fetch", fetcher);

    const result = await launchCampaignRange({
      target: { campaignId: CAMPAIGN },
      fromOrdinal: 0,
      toOrdinal: 1199,
      maxTasks: 200,
      idempotencyKey: "key",
      run: RUN,
    });

    expect(result).toEqual({ campaignId: CAMPAIGN, claimed: 500 });
    expect(bodies(fetcher)).toHaveLength(1);
  });

  it("starts with the first piece and joins with the rest", async () => {
    const fetcher = claimingFetch();
    vi.stubGlobal("fetch", fetcher);

    await launchCampaignRange({
      target: { source: { kind: "dataset", id: DATASET } },
      fromOrdinal: 0,
      toOrdinal: 599,
      idempotencyKey: "key",
      run: RUN,
    });

    expect(fetcher.mock.calls.map((call) => call[0])).toEqual([
      "/api/ge/campaigns",
      `/api/ge/campaigns/${CAMPAIGN}/joins`,
    ]);
    expect(bodies(fetcher)[0]).toMatchObject({ dataset_id: DATASET, from_ordinal: 0 });
  });

  it("starts a Community campaign by its custom benchmark alone", async () => {
    const fetcher = claimingFetch();
    vi.stubGlobal("fetch", fetcher);

    await launchCampaignRange({
      target: { source: { kind: "custom", id: DATASET } },
      fromOrdinal: 0,
      toOrdinal: 9,
      idempotencyKey: "key",
      run: RUN,
    });

    expect(bodies(fetcher)[0]).toMatchObject({ custom_benchmark_id: DATASET, from_ordinal: 0 });
    expect(bodies(fetcher)[0]).not.toHaveProperty("dataset_id");
  });

  it("asks to run immediately on the start piece only, since later pieces join an open campaign", async () => {
    const fetcher = claimingFetch();
    vi.stubGlobal("fetch", fetcher);

    await launchCampaignRange({
      target: { source: { kind: "dataset", id: DATASET } },
      fromOrdinal: 0,
      toOrdinal: 599,
      idempotencyKey: "key",
      run: RUN,
      runImmediately: true,
    });

    const [start, join] = bodies(fetcher);
    expect(start).toMatchObject({ dataset_id: DATASET, run_immediately: true });
    expect(join).not.toHaveProperty("run_immediately");
  });

  it("converts a round in its start piece alone, posting the round's own run unchanged", /** A join claims by ordinal, outside the round, so a convert sends no join. */ async () => {
    const fetcher = claimingFetch();
    vi.stubGlobal("fetch", fetcher);
    const wire = { agents: ["codex"], gateway: "litellm", credential_id: "cred-1", max_concurrency: 4 };
    const roundKey = { config_digest: "sha256:abc", round_pool: "community", round_number: 2 };

    await launchCampaignRange({
      target: { source: { kind: "dataset", id: DATASET } },
      fromOrdinal: 0,
      toOrdinal: 599,
      maxTasks: 600,
      idempotencyKey: "key",
      run: { wire },
      round: { kind: "dataset", datasetId: DATASET, configDigest: "sha256:abc", incompleteOffset: 1, roundKey },
    });

    const sent = bodies(fetcher);
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({
      dataset_id: DATASET,
      max_tasks: 600,
      run: wire,
      round: { kind: "dataset", config_digest: "sha256:abc", incomplete_offset: 1, round_key: roundKey },
    });
  });

  it("names a Standard row's round by its row, group and partition", /** The identity the round panel sends for a Community row. */ async () => {
    const fetcher = claimingFetch();
    vi.stubGlobal("fetch", fetcher);

    await launchCampaignRange({
      target: { source: { kind: "custom", id: DATASET } },
      fromOrdinal: 0,
      toOrdinal: 9,
      idempotencyKey: "key",
      run: { wire: {} },
      round: {
        kind: "standard", benchmarkId: DATASET, configurationId: "sha256:abc", roundNumber: 2,
        groupId: GROUP, partitionId: null,
      },
    });

    expect(bodies(fetcher)[0]?.round).toEqual({
      kind: "standard", configuration_id: "sha256:abc", round_number: 2, group_id: GROUP, partition_id: null,
    });
  });

  it("names a Community model group's round by its group and round number", /** The identity the round panel sends for a model group. */ async () => {
    const fetcher = claimingFetch();
    vi.stubGlobal("fetch", fetcher);

    await launchCampaignRange({
      target: { source: { kind: "custom", id: DATASET } },
      fromOrdinal: 0,
      toOrdinal: 9,
      idempotencyKey: "key",
      run: { wire: {} },
      round: {
        kind: "modelGroup", ownerKind: "custom", ownerId: DATASET, audience: "custom", modelGroupId: GROUP,
        roundNumber: 3,
      },
    });

    expect(bodies(fetcher)[0]?.round).toEqual({ kind: "model_group", model_group_id: GROUP, round_number: 3 });
  });

  it("names the campaign that holds a round a start would convert", /** A held 409 keeps its reason and the campaign the panel links to. */ async () => {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json(
      { detail: { reason: "a campaign already holds some of this round's tasks; join it instead", campaign_id: CAMPAIGN } },
      { status: 409 },
    )));

    const start = launchCampaignRange({
      target: { source: { kind: "dataset", id: DATASET } },
      fromOrdinal: 0,
      toOrdinal: 9,
      idempotencyKey: "key",
      run: { wire: {} },
      round: { kind: "dataset", datasetId: DATASET, configDigest: "sha256:abc", incompleteOffset: 0 },
    });

    await expect(start).rejects.toBeInstanceOf(CampaignHeldError);
    await expect(start).rejects.toMatchObject({
      message: "a campaign already holds some of this round's tasks; join it instead",
      campaignId: CAMPAIGN,
    });
  });

  it("reports how far a range got when the next piece is refused", async () => {
    const claims = claimingFetch();
    const fetcher = vi.fn(async (url: string, init: RequestInit) =>
      fetcher.mock.calls.length === 1
        ? claims(url, init)
        : Response.json({ detail: "no open task in this range" }, { status: 409 }),
    );
    vi.stubGlobal("fetch", fetcher);

    const launch = launchCampaignRange({
      target: { campaignId: CAMPAIGN },
      fromOrdinal: 0,
      toOrdinal: 1199,
      idempotencyKey: "key",
      run: RUN,
    });

    await expect(launch).rejects.toBeInstanceOf(CampaignRangeError);
    await expect(launch).rejects.toMatchObject({
      claimed: 500,
      message: "500 tasks claimed, then: no open task in this range",
    });
  });

  it("stops when a piece holds fewer tasks than a launch can take", async () => {
    const fetcher = vi.fn(async () =>
      Response.json({ campaign_id: CAMPAIGN, group_id: GROUP, claimed: 3, last_ordinal: 9 }, { status: 202 }),
    );
    vi.stubGlobal("fetch", fetcher);

    const result = await launchCampaignRange({
      target: { campaignId: CAMPAIGN },
      fromOrdinal: 0,
      toOrdinal: 1199,
      idempotencyKey: "key",
      run: RUN,
    });

    expect(result.claimed).toBe(3);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it("sends the person's whole cap on every piece, since the worker counts them as one", async () => {
    const fetcher = claimingFetch();
    vi.stubGlobal("fetch", fetcher);

    await launchCampaignRange({
      target: { campaignId: CAMPAIGN },
      fromOrdinal: 0,
      toOrdinal: 1199,
      idempotencyKey: "key",
      run: { ...RUN, maxConcurrency: 9 },
    });

    expect(bodies(fetcher).map((body) => (body.run as { max_concurrency: number }).max_concurrency)).toEqual([9, 9, 9]);
  });

  it("names a campaign in a refusal that carries no detail", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response("", { status: 500 })));

    await expect(endCampaign(CAMPAIGN)).rejects.toThrow("Campaign request failed with HTTP 500");
  });

  it("surfaces a duplicate start with its open campaign and what differs", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        Response.json(
          { detail: { message: "already open", campaign_id: CAMPAIGN, differences: ["reasoning_effort"] } },
          { status: 409 },
        ),
      ),
    );

    const launch = launchCampaignRange({
      target: { source: { kind: "dataset", id: DATASET } },
      fromOrdinal: 0,
      toOrdinal: 9,
      idempotencyKey: "key",
      run: RUN,
    });

    await expect(launch).rejects.toBeInstanceOf(CampaignDuplicateError);
    await expect(launch).rejects.toMatchObject({ campaignId: CAMPAIGN, differences: ["reasoning_effort"] });
  });
});

/** A campaign as its read route serves it, with *setup*. */
function wireCampaign(setup: Record<string, unknown> | null) {
  return {
    campaign_id: CAMPAIGN,
    dataset_id: DATASET,
    benchmark: "Apex",
    benchmark_org: "mercor",
    status: "open",
    harness: "codex",
    harness_version: "0.156.1",
    provider: "openai",
    model: "gpt-6-luna",
    reasoning_effort: "high",
    task_total: 10,
    finished_count: 0,
    running_count: 1,
    claimed_count: 2,
    contributor_count: 1,
    score_so_far: null,
    config_digest: null,
    publish_error: null,
    created_at: "2026-10-31T00:00:00Z",
    updated_at: "2026-10-31T00:00:01Z",
    completed_at: null,
    ended_at: null,
    published_at: null,
    setup,
    viewer_ref: "ref",
    viewer_group_ids: [],
    viewer_can_end: false,
  };
}

describe("campaign reads", () => {
  it("reads a campaign stored with the retired continuation lock and drops it", async () => {
    const setup = {
      harness: "codex",
      harness_version: "0.156.1",
      provider: "openai",
      model: "gpt-6-luna",
      reasoning_effort: "high",
      options: {},
      n_attempts: 1,
      judge: {},
      lane: "gcpbatch",
      continue_until_budget: false,
    };
    vi.stubGlobal("fetch", vi.fn(async () => Response.json(wireCampaign(setup))));

    const campaign = await fetchCampaign(CAMPAIGN);

    expect(campaign.setup).not.toHaveProperty("continueUntilBudget");
    expect(campaign.setup?.lane).toBe("gcpbatch");
  });

  it("carries times as numbers, as the replica sends them", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json(wireCampaign(null))));

    const campaign = await fetchCampaign(CAMPAIGN);

    expect(campaign.updatedAt).toBe(Date.parse("2026-10-31T00:00:01Z"));
    expect(campaign.completedAt).toBeNull();
    expect(campaign.contributorCount).toBe(1);
  });

  it("walks every page of a long board", async () => {
    /** A stored tile at *ordinal*, as the tasks route serves it. */
    const tile = (ordinal: number) => ({
      campaign_id: CAMPAIGN,
      task_id: TASK,
      ordinal,
      task_name: `task-${ordinal}`,
      state: "claimed",
      contributor_ref: "ref",
      contributor_label: "Ana",
      job_id: null,
      trial_id: null,
      reward: null,
      return_count: 0,
      last_failure: null,
      finished_at: null,
      updated_at: "2026-10-31T00:00:00Z",
    });
    const fetcher = vi.fn(async (url: string) => {
      const offset = Number(new URL(url, "http://api.test").searchParams.get("offset"));
      const items = Array.from({ length: offset === 0 ? 1000 : 1 }, (_unused, index) => tile(offset + index));
      return Response.json({ items, total: 1001, limit: 1000, offset });
    });
    vi.stubGlobal("fetch", fetcher);

    const tiles = await fetchCampaignTasks(CAMPAIGN);

    expect(tiles).toHaveLength(1001);
    expect(tiles.at(-1)?.ordinal).toBe(1000);
    expect(fetcher).toHaveBeenCalledTimes(2);
  });
});
