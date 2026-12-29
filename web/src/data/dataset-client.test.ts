import { afterEach, describe, expect, expectTypeOf, it, vi } from "vitest";

import {
  type DatasetLeaderboardQuery,
  DERIVED_CORPUS_ID,
  DatasetRequestError,
  MAX_INLINE_COMPLETED_ROUNDS,
  datasetFilterParams,
  fetchAllDatasetLeaderboard,
  fetchBenchmarkTaskNames,
  fetchCorpusTaskPage,
  fetchOwnTaskPage,
  fetchPublicationTaskPage,
  fetchDataset,
  fetchDatasetFacets,
  fetchDatasetLeaderboard,
  fetchRoundCompletion,
  fetchRoundGap,
  type RoundTarget,
  fetchDatasets,
  fetchBenchmarkTaxonomyFacets,
  fetchTaxonomyFacets,
  taskArchiveUrl,
  fetchTaskManifest,
  fetchTaskFile,
  fetchTaskRuns,
} from "./dataset-client";
import * as corpus from "./real";
import { apiUrl } from "./test-support";

const CORPUS_TRIAL_ID = "5c0e2a91-7b3d-4d1e-9f2a-3c4b5d6e7f80";

/**
 * The bundled corpus, stubbed.
 *
 * The real `data/real` index holds Harbor trial *names*, not UUIDs, so a
 * corpus id can never equal an API `trial_id` and the dedup branch is
 * unreachable against it. Mocking is the only way to exercise the merge and
 * the own-trials flag honestly.
 */
vi.mock("./real", () => ({
  listTrials: () => [
    {
      id: "5c0e2a91-7b3d-4d1e-9f2a-3c4b5d6e7f80",
      taskId: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
      taskDigest: null,
      agent: "claude-code",
      model: "claude-sonnet-5",
      reward: 0,
      stepCount: 16,
      toolCallCount: 21,
      startedAt: "2026-08-22T12:00:00Z",
      finishedAt: "2026-08-22T12:02:08Z",
      costUsd: 1.28,
      exceptionType: null,
    },
    {
      id: "6d1f3ba2-8c4e-4e2f-8a3b-4d5c6e7f8091",
      taskId: "3568d7a9-5c2e-4f1b-9a6d-2b7e8c1d4f03",
      taskDigest: null,
      agent: "claude-code",
      model: "claude-sonnet-5",
      reward: 1,
      stepCount: 9,
      toolCallCount: 12,
      startedAt: "2026-08-01T12:00:00Z",
      finishedAt: "2026-08-01T12:01:00Z",
      costUsd: 0.5,
      exceptionType: null,
    },
    {
      id: "8e2a4cb3-9d5f-4f30-9b4c-5e6d7f8091a2",
      taskId: null,
      taskDigest: `sha256:${"c".repeat(64)}`,
      agent: "claude-code",
      model: "claude-sonnet-5",
      reward: 1,
      stepCount: 4,
      toolCallCount: 6,
      startedAt: "2026-07-01T12:00:00Z",
      finishedAt: "2026-07-01T12:01:00Z",
      costUsd: 0.2,
      exceptionType: null,
    },
    {
      id: "stub-fork-run",
      taskId: "4e94a292-581a-4e20-bfda-cbbaeac7a54d",
      taskDigest: null,
      agent: "claude-code",
      model: "claude-sonnet-5",
      reward: 1,
      stepCount: 12,
      toolCallCount: 6,
      startedAt: "2026-07-02T12:00:00Z",
      finishedAt: "2026-07-02T12:01:00Z",
      costUsd: 0.2,
      exceptionType: null,
    },
  ],
}));

const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
/** An earlier version of `TASK_ID`'s task, which the stubbed corpus holds a trial for. */
const EARLIER_VERSION_TASK_ID = "3568d7a9-5c2e-4f1b-9a6d-2b7e8c1d4f03";
/** A task the stubbed corpus holds no trial for. */
const UNCOVERED_TASK_ID = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
const DIGEST = `sha256:${"a".repeat(64)}`;
const ARCHIVE = `sha256:${"b".repeat(64)}`;

describe("benchmark taxonomy filters", () => {
  it("serializes repeated domain and capability values", () => {
    const params = datasetFilterParams({
      domain: ["health_medicine", "natural_sciences"],
      capability: ["research_information_retrieval", "analysis_reasoning"],
    });

    expect(params.getAll("domain")).toEqual(["health_medicine", "natural_sciences"]);
    expect(params.getAll("capability")).toEqual([
      "research_information_retrieval",
      "analysis_reasoning",
    ]);
  });

  it("keeps the keyword's spelling and U+FEFF, trimming only Python's separators at its ends", () => {
    expect(datasetFilterParams({ q: "Ab" }).get("q")).toBe("Ab");
    expect(datasetFilterParams({ q: "\u0000\ufeffAb\u0085\u001f " }).get("q")).toBe("\ufeffAb");
    expect(datasetFilterParams({ q: "a\u0085b" }).get("q")).toBe("a\u0085b");
    expect(datasetFilterParams({ q: "\u0000\u0085 \u3000" }).has("q")).toBe(false);
  });

  it("normalizes keyed facet labels and falls back to legacy categories", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({
      domains: [{ key: "health_medicine", label: "Health & Medicine", benchmark_count: 2 }],
      categories: [{ value: "Research", benchmark_count: 1 }],
    })));

    await expect(fetchDatasetFacets()).resolves.toEqual({
      domains: [{ key: "health_medicine", label: "Health & Medicine", value: "health_medicine", benchmark_count: 2 }],
      capabilities: [{ key: "Research", label: "Research", value: "Research", benchmark_count: 1 }],
      categories: [{ key: "Research", label: "Research", value: "Research", benchmark_count: 1 }],
    });
  });
});

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function taskWire(overrides: Record<string, unknown> = {}) {
  return {
    task_id: TASK_ID,
    org: "mercor",
    name: "apex-0001",
    version: 1,
    digest: DIGEST,
    archive_digest: ARCHIVE,
    state: "accepted",
    provenance: "benchmark_reference",
    visibility: "benchmark",
    contributor_id: "corpus",
    forked_from_digest: null,
    title: "Reconcile the Q3 ledger",
    summary: null,
    domain: "finance",
    category: "Research",
    difficulty: "hard",
    tags: ["ledger"],
    profile_version: "1",
    task_format_version: "1.0",
    has_structured_prompt: true,
    has_golden_trajectory: false,
    app_slugs: ["sheets"],
    created_at: "2026-08-21T12:00:00Z",
    superseded_by_task_id: null,
    ...overrides,
  };
}

function taskPageWire(total: number, items = [taskWire()], limit = 50, offset = 0) {
  return { items, total, limit, offset };
}

function datasetWire(index: number) {
  return {
    dataset_id: `dataset-${index.toString().padStart(2, "0")}`,
    org: "harbor",
    name: `benchmark-${index.toString().padStart(2, "0")}`,
    version: "1.0.0",
    task_count: index,
    scored_run_count: 0,
    license_expression: "Apache-2.0",
    source_revision_value: `revision-${index}`,
    description: null,
    source_published_at: null,
  };
}

function datasetPage(
  items: ReturnType<typeof datasetWire>[],
  total: number,
  limit: number,
  offset: number,
  orderDigest = digest(10),
) {
  return { items, total, limit, offset, order_digest: orderDigest, filtering_supported: true };
}

function digest(seed: number): string {
  return seed.toString(16).repeat(64);
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("fetchDatasets", () => {
  it("returns all 73 publications across server pages without gaps or duplicates", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(
        json(datasetPage(Array.from({ length: 50 }, (_, index) => datasetWire(index)), 73, 50, 0)),
      )
      .mockResolvedValueOnce(
        json(datasetPage(Array.from({ length: 23 }, (_, index) => datasetWire(index + 50)), 73, 50, 50)),
      );
    vi.stubGlobal("fetch", fetch);

    const result = await fetchDatasets();

    expect(result).toMatchObject({ total: 73 });
    expect("items" in result && result.items.map((item) => item.id)).toEqual(
      Array.from({ length: 73 }, (_, index) => `dataset-${index.toString().padStart(2, "0")}`),
    );
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      apiUrl("/datasets?limit=500&offset=0"),
      apiUrl("/datasets?limit=50&offset=50"),
    ]);
  });

  it("uses the server-clamped first-page size for every remaining page", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(
        json(datasetPage(Array.from({ length: 25 }, (_, index) => datasetWire(index)), 30, 25, 0)),
      )
      .mockResolvedValueOnce(
        json(datasetPage(Array.from({ length: 5 }, (_, index) => datasetWire(index + 25)), 30, 25, 25)),
      );
    vi.stubGlobal("fetch", fetch);

    await expect(fetchDatasets()).resolves.toMatchObject({
      total: 30,
      items: expect.arrayContaining([
        expect.objectContaining({ id: "dataset-29" }),
      ]),
    });
    expect(fetch.mock.calls[1]?.[0]).toBe(
      apiUrl("/datasets?limit=25&offset=25"),
    );
  });

  it("restarts the whole walk when the ordered collection changes", async () => {
    const first = Array.from({ length: 50 }, (_, index) => datasetWire(index));
    const last = Array.from({ length: 23 }, (_, index) => datasetWire(index + 50));
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(json(datasetPage(first, 73, 50, 0, digest(1))))
      .mockResolvedValueOnce(json(datasetPage(last, 73, 50, 50, digest(2))))
      .mockResolvedValueOnce(json(datasetPage(first, 73, 50, 0, digest(3))))
      .mockResolvedValueOnce(json(datasetPage(last, 73, 50, 50, digest(3))));
    vi.stubGlobal("fetch", fetch);

    const result = await fetchDatasets();

    expect(result.items).toHaveLength(73);
    expect(fetch).toHaveBeenCalledTimes(4);
  });

  it("rejects a malformed first-page window", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        json(datasetPage([datasetWire(0)], 1, 50, 1)),
      ),
    );

    await expect(fetchDatasets()).rejects.toMatchObject({
      message: "Dataset page does not match the requested window",
      status: 502,
    });
  });

  it.each([
    {
      name: "a first-page limit above the request",
      page: datasetPage([datasetWire(0)], 1, 501, 0),
    },
    {
      name: "more first-page rows than its limit",
      page: datasetPage([datasetWire(0), datasetWire(1)], 2, 1, 0),
    },
  ])("rejects $name", async ({ page }) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json(page)));

    await expect(fetchDatasets()).rejects.toMatchObject({
      message: "Dataset page does not match the requested window",
      status: 502,
    });
  });

  it("stops a fetch-all walk at the dataset page cap", async () => {
    const fetch = vi.fn();
    for (let page = 0; page < 10; page += 1) {
      fetch.mockResolvedValueOnce(
        json(datasetPage(
          Array.from({ length: 50 }, (_, index) => datasetWire(page * 50 + index)),
          501,
          50,
          page * 50,
        )),
      );
    }
    vi.stubGlobal("fetch", fetch);

    await expect(fetchDatasets()).rejects.toThrow(
      "Dataset pagination exceeded its page cap",
    );
    expect(fetch).toHaveBeenCalledTimes(10);
  });

  it("fails clearly after three order-digest restarts", async () => {
    const fetch = vi.fn();
    for (let attempt = 0; attempt < 3; attempt += 1) {
      fetch
        .mockResolvedValueOnce(
          json(datasetPage([datasetWire(0)], 2, 1, 0, digest(attempt + 1))),
        )
        .mockResolvedValueOnce(
          json(datasetPage([datasetWire(1)], 2, 1, 1, digest(attempt + 4))),
        );
    }
    vi.stubGlobal("fetch", fetch);

    await expect(fetchDatasets()).rejects.toMatchObject({
      message: `Dataset library kept changing during the read: ${digest(3)} -> ${digest(6)}`,
      status: 502,
    });
    expect(fetch).toHaveBeenCalledTimes(6);
  });

  it("fails closed when a proven dataset route disappears during a restart", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(
        json(datasetPage([datasetWire(0)], 2, 1, 0, digest(1))),
      )
      .mockResolvedValueOnce(
        json(datasetPage([datasetWire(1)], 2, 1, 1, digest(2))),
      )
      .mockResolvedValueOnce(json({ detail: "Not Found" }, 404))
      .mockResolvedValueOnce(json(taskPageWire(1, [taskWire()], 1, 0)));
    vi.stubGlobal("fetch", fetch);

    await expect(fetchDatasets()).rejects.toMatchObject({
      status: 502,
    });
    expect(fetch).toHaveBeenCalledTimes(3);
  });

  it.each([
    {
      name: "a changed total",
      next: datasetPage([datasetWire(1)], 3, 1, 1),
      message: "Dataset pagination changed during the read",
    },
    {
      name: "a changed page size",
      next: datasetPage([datasetWire(1)], 2, 2, 1),
      message: "Dataset pagination changed during the read",
    },
    {
      name: "a changed offset",
      next: datasetPage([datasetWire(1)], 2, 1, 0),
      message: "Dataset pagination changed during the read",
    },
    {
      name: "an empty page before the total",
      next: datasetPage([], 2, 1, 1),
      message: "Dataset pagination changed during the read",
    },
    {
      name: "more later-page rows than its limit",
      next: datasetPage([datasetWire(1), datasetWire(2)], 2, 1, 1),
      message: "Dataset pagination changed during the read",
    },
    {
      name: "a duplicate publication",
      next: datasetPage([datasetWire(0)], 2, 1, 1),
      message: "Dataset pagination returned a duplicate",
    },
  ])("rejects $name", async ({ next, message }) => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(json(datasetPage([datasetWire(0)], 2, 1, 0)))
        .mockResolvedValueOnce(json(next)),
    );

    await expect(fetchDatasets()).rejects.toMatchObject({
      message,
      status: 502,
    });
  });

  it("rejects when a later page exceeds the reported total", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(
          json(datasetPage([datasetWire(0)], 2, 2, 0)),
        )
        .mockResolvedValueOnce(
          json(datasetPage([datasetWire(1), datasetWire(2)], 2, 2, 1)),
        ),
    );

    await expect(fetchDatasets()).rejects.toThrow(
      "Dataset pagination exceeded its total",
    );
  });

  it("rejects a first page that already exceeds its total", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        json(datasetPage([datasetWire(0), datasetWire(1)], 1, 50, 0)),
      ),
    );

    await expect(fetchDatasets()).rejects.toThrow(
      "Dataset pagination exceeded its total",
    );
  });

  it("maps published datasets when GET /datasets answers", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        json({
          items: [
            {
              dataset_id: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
              org: "mercor",
              name: "apex-agents",
              version: "1.0.0",
              task_count: 480,
              scored_run_count: 12,
              license_expression: "CC-BY-4.0",
              source_revision_value: "abc1234",
              description: "A benchmark of long-horizon agent tasks.",
              source_published_at: "2026-06-18T21:09:53Z",
            },
          ],
          total: 1,
          limit: 50,
          offset: 0,
          order_digest: digest(10),
        }),
      ),
    );

    await expect(fetchDatasets()).resolves.toEqual({
      items: [
        {
          id: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
          org: "mercor",
          name: "apex-agents",
          version: "1.0.0",
          taskCount: 480,
          scoredRunCount: 12,
          matchingTaskCount: null,
          licenseExpression: "CC-BY-4.0",
          sourceRevision: "abc1234",
          description: "A benchmark of long-horizon agent tasks.",
          sourcePublishedAt: "2026-06-18T21:09:53Z",
          derived: false,
        },
      ],
      total: 1,
    });
  });

  it("derives one corpus row with the real task total while the route is absent", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(json({ detail: "Not Found" }, 404))
      .mockResolvedValueOnce(json(taskPageWire(480, [taskWire()], 1, 0)));
    vi.stubGlobal("fetch", fetch);

    const datasets = await fetchDatasets();

    expect(datasets).toEqual({
      items: [
        {
          id: DERIVED_CORPUS_ID,
          org: "mercor",
          name: "benchmark corpus",
          version: null,
          taskCount: 480,
          scoredRunCount: 0,
          licenseExpression: null,
          sourceRevision: null,
          description: null,
          sourcePublishedAt: null,
          derived: true,
        },
      ],
      total: 1,
    });
    expect(fetch.mock.calls[1]?.[0]).toBe(
      apiUrl("/tasks?provenance=benchmark_reference&limit=1&offset=0"),
    );
  });

  it("returns nothing rather than an empty derived row when no corpus is published", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(json({ detail: "Not Found" }, 404))
        .mockResolvedValueOnce(json(taskPageWire(0, [], 1, 0))),
    );

    await expect(fetchDatasets()).resolves.toEqual({
      items: [],
      total: 0,
    });
  });

  it("propagates a permission failure instead of disguising it as a missing route", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(json({ detail: "forbidden" }, 403)),
    );

    await expect(fetchDatasets()).rejects.toBeInstanceOf(
      DatasetRequestError,
    );
  });
});

describe("fetchDataset", () => {
  it("never calls the server for the derived corpus id", async () => {
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);

    await expect(fetchDataset(DERIVED_CORPUS_ID)).resolves.toBe(
      undefined,
    );
    expect(fetch).not.toHaveBeenCalled();
  });

  it("resolves undefined while the route is absent", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({}, 404)));

    await expect(
      fetchDataset("6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11"),
    ).resolves.toBe(undefined);
  });
});

/** The public panel's round at `offset`, as the page names it. */
const DATASET_ROUND = (offset: number): Extract<RoundTarget, { kind: "dataset" }> => ({
  kind: "dataset", datasetId: "ds-1", configDigest: "sha256:abc", incompleteOffset: offset,
});

describe("fetchRoundCompletion", () => {
  it.each([
    [DATASET_ROUND(0), "/datasets/ds-1/leaderboard/completion"],
    [{ kind: "standard", benchmarkId: "bm-1", configurationId: "digest", roundNumber: 1, groupId: null, partitionId: null }, "/custom-benchmarks/bm-1/leaderboard/completion"],
    [{ kind: "modelGroup", ownerKind: "custom", ownerId: "bm-1", audience: "custom", modelGroupId: "mg-1", roundNumber: 1 }, "/custom-benchmarks/bm-1/leaderboard/model-groups/completion"],
    [{ kind: "modelGroup", ownerKind: "dataset", ownerId: "ds-1", audience: "public", modelGroupId: "mg-1", roundNumber: 1 }, "/datasets/ds-1/leaderboard/model-groups/completion"],
  ] as [RoundTarget, string][])("opts in for target %s", async (target, path) => {
    const fetch = vi.fn().mockResolvedValue(json({ kind: "refused", detail: "no agent key" }));
    vi.stubGlobal("fetch", fetch);
    await expect(fetchRoundCompletion(target)).resolves.toEqual({ kind: "refused", reason: "no agent key", judgeReplaceable: false });
    const url = new URL(fetch.mock.calls[0]?.[0], "http://test");
    expect(url.pathname).toContain(path);
    expect(url.searchParams.get("include_refusal")).toBe("true");
  });

  it.each([
    [{ reason: "choose a judge", judge_replaceable: true }, { kind: "refused", reason: "choose a judge", judgeReplaceable: true }],
    [{ reason: "held", campaign_id: "camp-1" }, { kind: "refused", reason: "held", judgeReplaceable: false, campaignId: "camp-1" }],
  ])("preserves marked refusal details", async (detail, expected) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ kind: "refused", detail })));
    await expect(fetchRoundCompletion(DATASET_ROUND(0))).resolves.toEqual(expected);
  });

  it("rejects a malformed marked refusal", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ kind: "refused", detail: { reason: 42 } })));
    await expect(fetchRoundCompletion(DATASET_ROUND(0))).rejects.toThrow();
  });

  it("keeps an unavailable plan as an error", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ detail: "unavailable" }, 503)));
    await expect(fetchRoundCompletion(DATASET_ROUND(0))).rejects.toMatchObject({ status: 503, message: "unavailable" });
  });

  it("returns the server-built requests for the round at this panel position", async () => {
    const request = { idempotency_key: "complete-round:abc", run: { n_attempts: 1 } };
    const fetch = vi.fn().mockResolvedValue(json({
      progress: { missing_task_total: 4 },
      requests: [request],
    }));
    vi.stubGlobal("fetch", fetch);

    const roundKey = { config_digest: "sha256:abc", round_pool: "community", round_number: 3 };
    await expect(fetchRoundCompletion({ ...DATASET_ROUND(2), roundKey })).resolves.toEqual({
      kind: "ready",
      missingTaskCount: 4,
      requests: [request],
      regrades: [],
      harnessVersions: [],
      harnessVersion: null,
    });
    expect(fetch).toHaveBeenCalledWith(
      expect.stringContaining("/datasets/ds-1/leaderboard/completion?config_digest=sha256%3Aabc&incomplete_offset=2&round_pool=community&round_number=3"),
      expect.objectContaining({ method: "GET" }),
    );
  });

  it("asks for a chosen judge and maps the tasks to regrade", async () => {
    // 2026-10-08: the judge is not a round's identity, so completion may change it.
    const trial = "5a4b3c2d-1e0f-4a9b-8c7d-6e5f4a3b2c1d";
    const task = "0d6f3c1e-9a2b-4c7d-8e5f-1a2b3c4d5e6f";
    const fetch = vi.fn().mockResolvedValue(json({
      progress: { missing_task_total: 1 },
      requests: [],
      regrades: [{ task_id: task, trial_id: trial }],
    }));
    vi.stubGlobal("fetch", fetch);

    await expect(fetchRoundCompletion(DATASET_ROUND(0), {
      env: { REWARDKIT_JUDGE: "claude-code", REWARDKIT_MODEL: "claude-x-1m" },
      credentialId: "cred-1",
    })).resolves.toEqual({
      kind: "ready",
      missingTaskCount: 1,
      requests: [],
      regrades: [{ taskId: task, trialId: trial }],
      harnessVersions: [],
      harnessVersion: null,
    });
    expect(fetch.mock.calls[0]?.[0]).toContain(
      "&judge=REWARDKIT_JUDGE%3Dclaude-code&judge=REWARDKIT_MODEL%3Dclaude-x-1m&judge_credential_id=cred-1",
    );
  });

  it("sends the picked agent credential and maps the ones the agent may run on", /** The credential route is not a round's identity, so a completion may pick it. */ async () => {
    const key = "7d6e5f4a-3b2c-4d1e-8f9a-0b1c2d3e4f5a";
    const fetch = vi.fn().mockResolvedValue(json({
      progress: { missing_task_total: 1 },
      requests: [{}],
      agent_credentials: [{ credential_id: key, label: "work_key", provider: "anthropic", kind: "api_key" }],
    }));
    vi.stubGlobal("fetch", fetch);

    await expect(fetchRoundCompletion(DATASET_ROUND(0), null, null, key)).resolves.toMatchObject({
      kind: "ready",
      agentCredentials: [{ id: key, label: "work_key", provider: "anthropic", kind: "api_key" }],
    });
    expect(fetch.mock.calls[0]?.[0]).toContain(`&agent_credential_id=${key}`);
  });

  it("turns a 409 into the reason the round cannot be matched", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
      json({ detail: "codex 0.159.2 can no longer be launched: retired" }, 409),
    ));

    await expect(fetchRoundCompletion(DATASET_ROUND(0))).resolves.toEqual({
      kind: "refused",
      reason: "codex 0.159.2 can no longer be launched: retired",
      judgeReplaceable: false,
    });
  });

  it("names a live campaign holding some of the tasks a plan skips", /** A ready plan carries the campaign whose tasks it leaves out. */ async () => {
    const campaign = "6c5d4e3f-2a1b-4c9d-8e7f-0a1b2c3d4e5f";
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({
      progress: { missing_task_total: 2 },
      requests: [{}],
      campaign_id: campaign,
    })));

    await expect(fetchRoundCompletion(DATASET_ROUND(0))).resolves.toMatchObject({ kind: "ready", campaignId: campaign });
  });

  it("names the live campaign that already holds the round's tasks", /** A refusal carries the campaign that holds every remaining task. */ async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({
      detail: { reason: "a campaign holds these tasks; it fills the round when it ends", campaign_id: "camp-1" },
    }, 409)));

    await expect(fetchRoundCompletion(DATASET_ROUND(0))).resolves.toEqual({
      kind: "refused",
      reason: "a campaign holds these tasks; it fills the round when it ends",
      judgeReplaceable: false,
      campaignId: "camp-1",
    });
  });

  it("marks a refusal only the round's judge route causes", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({
      detail: { reason: "needs your own judge credential", judge_replaceable: true },
    }, 409)));

    await expect(fetchRoundCompletion(DATASET_ROUND(0))).resolves.toEqual({
      kind: "refused",
      reason: "needs your own judge credential",
      judgeReplaceable: true,
    });
  });
});

describe("round completion targets", /** Each round target's routes and how a refusal reads. */ () => {
  it("names a private Standard row's round, its saved group and the picked CLI version", /** The private route carries the row, its comparison group and the version pick. */ async () => {
    const fetch = vi.fn().mockResolvedValue(json({
      progress: { missing_task_total: 1 },
      requests: [{ idempotency_key: "complete-round:private" }],
      harness_versions: ["0.156.1", "0.155.0"],
      harness_version: "0.156.1",
    }));
    vi.stubGlobal("fetch", fetch);

    const plan = await fetchRoundCompletion({
      kind: "standard", benchmarkId: "bm-1", configurationId: "sha256:abc", roundNumber: 2,
      groupId: "group-1", partitionId: null,
    }, null, "0.156.1");

    expect(plan).toMatchObject({ kind: "ready", harnessVersions: ["0.156.1", "0.155.0"], harnessVersion: "0.156.1" });
    expect(fetch.mock.calls[0]?.[0]).toContain(
      "/custom-benchmarks/bm-1/leaderboard/completion?configuration_id=sha256%3Aabc&round_number=2&group_id=group-1&harness_version=0.156.1",
    );
  });

  it("names a dataset model group by its audience", /** A dataset model group's route names its audience as `kind`. */ async () => {
    const fetch = vi.fn().mockResolvedValue(json({ progress: { missing_task_total: 3 }, requests: [{}] }));
    vi.stubGlobal("fetch", fetch);

    await fetchRoundCompletion({
      kind: "modelGroup", ownerKind: "dataset", ownerId: "ds-1", audience: "public",
      modelGroupId: "mg-1", roundNumber: 1,
    });

    expect(fetch.mock.calls[0]?.[0]).toContain(
      "/datasets/ds-1/leaderboard/model-groups/completion?model_group_id=mg-1&round_number=1&kind=public",
    );
  });

  it("answers a round no longer offered with its reason", /** A 409 comes back as the refusal the panel shows, not a thrown error. */ async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
      json({ detail: "this round is complete or no longer offered; refresh the leaderboard" }, 409),
    ));

    await expect(fetchRoundGap({
      kind: "modelGroup", ownerKind: "custom", ownerId: "bm-1", audience: "custom",
      modelGroupId: "mg-1", roundNumber: 1,
    }, 0)).resolves.toEqual({
      refused: "this round is complete or no longer offered; refresh the leaderboard",
    });
  });
});

describe("fetchDatasetLeaderboard", () => {
  it("keeps endpoint selection out of paginated query options", () => {
    expectTypeOf<DatasetLeaderboardQuery>().not.toHaveProperty("snapshot");
  });

  it("maps strict configuration, contributors and partial metadata coverage", async () => {
    const fetch = vi.fn().mockResolvedValue(json({
      items: [{
        configuration: {
          digest: DIGEST,
          model_provider: "openai",
          model_name: "gpt-5.5",
          model_quantization: "fp8",
          harness: "codex",
          harness_version: "1.2.3",
          reasoning_effort: "xhigh",
          agent_options: { reasoning_effort: "xhigh" },
          judges: [{
            backend: "codex",
            model: "gpt-5.2",
            effort: "high",
            model_quantization: "int8",
            trial_count: 1,
          }],
        },
        round_number: 2,
        score: 0.75,
        completed_at: "2026-09-22T10:00:00Z",
        task_count: 240,
        cost_usd: 12.5,
        cost_covered_tasks: 200,
        runtime_seconds: null,
        runtime_covered_tasks: 0,
        attempt_count: 243,
        imported_task_count: 2,
        older_version_task_count: 1,
        round_id: "3a1c9f0e-6b2d-4e8a-9c1f-7d5e4b3a2c10",
      }],
      total: 1,
      limit: 20,
      offset: 0,
      dataset_id: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
      task_count: 240,
      incomplete_round_total: 3,
      incomplete_round_offset: 1,
      nearest_incomplete_round: {
        configuration: {
          digest: DIGEST,
          model_provider: "anthropic",
          model_name: "claude-sonnet-5",
          model_quantization: null,
          harness: "claude-code",
          harness_version: "2.1.266",
          reasoning_effort: "xhigh",
          agent_options: {},
          credential_source: "byo_oauth",
          judges: [{
            backend: "claude-code",
            model: "claude-haiku-4-5-20251001",
            effort: "provider_default",
            model_quantization: null,
            credential_source: "byo_api_key",
            credential_provider: "anthropic",
            trial_count: 2,
          }],
        },
        contributors: [
          { name: "Ada", task_count: 200 },
          { name: "Contributor", task_count: 39 },
        ],
        round_number: 1,
        round_key: { config_digest: DIGEST, round_pool: "community", round_number: 1 },
        covered_task_count: 239,
        task_count: 240,
        latest_completed_at: "2026-09-22T10:00:00Z",
        score_so_far: 0.684,
        missing_task_total: 1,
        missing_task_limit: 20,
        missing_task_offset: 0,
        missing_tasks: [{
          task_id: "d0be0102-a79e-4db0-aea4-c4017e65d3c7",
          name: "apex-agents-v1.1/128-jr-1-f7f95d92",
        }],
      },
    }));
    vi.stubGlobal("fetch", fetch);

    await expect(fetchDatasetLeaderboard(
      "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
      undefined,
      { limit: 5, offset: 10, incompleteOffset: 1, missingLimit: 2, missingOffset: 4 },
    )).resolves.toMatchObject({
      total: 1,
      limit: 20,
      offset: 0,
      incompleteRoundTotal: 3,
      incompleteRoundOffset: 1,
      nearestIncompleteRound: {
        contributors: [
          { name: "Ada", taskCount: 200 },
          { name: "Contributor", taskCount: 39 },
        ],
        roundNumber: 1,
        roundKey: { config_digest: DIGEST, round_pool: "community", round_number: 1 },
        coveredTaskCount: 239,
        taskCount: 240,
        scoreSoFar: 0.684,
        missingTaskTotal: 1,
        missingTaskLimit: 20,
        missingTaskOffset: 0,
        missingTasks: [{
          taskId: "d0be0102-a79e-4db0-aea4-c4017e65d3c7",
          name: "apex-agents-v1.1/128-jr-1-f7f95d92",
        }],
        configuration: {
          harnessVersion: "2.1.266",
          reasoningEffort: "xhigh",
          credentialSource: "byo_oauth",
          judges: [{
            credentialSource: "byo_api_key",
            credentialProvider: "anthropic",
            trialCount: 2,
          }],
        },
      },
      items: [{
        contributors: [],
        roundNumber: 2,
        costCoveredTasks: 200,
        runtimeSeconds: null,
        attemptCount: 243,
        importedTaskCount: 2,
        olderVersionTaskCount: 1,
        roundId: "3a1c9f0e-6b2d-4e8a-9c1f-7d5e4b3a2c10",
        configuration: {
          harnessVersion: "1.2.3",
          reasoningEffort: "xhigh",
          modelQuantization: "fp8",
          judges: [{ modelQuantization: "int8", trialCount: 1 }],
        },
      }],
    });
    expect(fetch).toHaveBeenCalledWith(
      expect.stringContaining("/leaderboard?limit=5&offset=10&incomplete_offset=1&missing_limit=2&missing_offset=4"),
      expect.objectContaining({ method: "GET" }),
    );
  });

  it("reads a round whose trials ran on more than one credential route", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({
      items: [],
      total: 0,
      limit: 20,
      offset: 0,
      dataset_id: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
      task_count: 2,
      incomplete_round_total: 1,
      incomplete_round_offset: 0,
      nearest_incomplete_round: {
        configuration: {
          digest: DIGEST,
          model_provider: "openai",
          model_name: "gpt-5.5",
          model_quantization: null,
          harness: "codex",
          harness_version: "1.2.3",
          reasoning_effort: "xhigh",
          agent_options: {},
          credential_source: null,
          judges: [{
            backend: "task_default",
            model: "task_default",
            effort: "provider_default",
            model_quantization: null,
            trial_count: 1,
          }],
        },
        contributors: [],
        round_number: 1,
        covered_task_count: 1,
        task_count: 2,
        latest_completed_at: "2026-09-22T10:00:00Z",
        missing_task_total: 1,
        missing_task_limit: 20,
        missing_task_offset: 0,
        missing_tasks: [],
      },
    })));

    const page = await fetchDatasetLeaderboard("6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11");

    expect(page?.nearestIncompleteRound?.configuration.credentialSource).toBeNull();
  });

  it("reads every inline round from one bounded snapshot request", async () => {
    const row = (roundNumber: number) => ({
      configuration: {
        digest: DIGEST,
        model_provider: "openai",
        model_name: "gpt-5.5",
        model_quantization: null,
        harness: "codex",
        harness_version: "1.2.3",
        reasoning_effort: "high",
        agent_options: {},
        judges: [{
          backend: "codex",
          model: "gpt-5.2",
          effort: "high",
          model_quantization: null,
          trial_count: 1,
        }],
      },
      round_number: roundNumber,
      score: 0.5,
      completed_at: "2026-09-22T10:00:00Z",
      task_count: 240,
      cost_usd: null,
      cost_covered_tasks: 0,
      runtime_seconds: null,
      runtime_covered_tasks: 0,
      attempt_count: 240,
      imported_task_count: 0,
    });
    const items = Array.from({ length: MAX_INLINE_COMPLETED_ROUNDS }, (_, index) => row(index + 1));
    const fetch = vi.fn().mockResolvedValue(json({
      items, total: MAX_INLINE_COMPLETED_ROUNDS + 1, limit: MAX_INLINE_COMPLETED_ROUNDS,
      offset: 0, dataset_id: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11", task_count: 240,
      nearest_incomplete_round: null, incomplete_round_total: 0, incomplete_round_offset: 0,
    }));
    vi.stubGlobal("fetch", fetch);
    const result = await fetchAllDatasetLeaderboard("6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11");
    expect(result?.items.map((item) => item.roundNumber)).toEqual(items.map((item) => item.round_number));
    expect(result?.total).toBe(MAX_INLINE_COMPLETED_ROUNDS + 1);
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetch.mock.calls[0]?.[0]).toBe("/api/ge/datasets/6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11/leaderboard/snapshot");
  });

  it("forwards workflow filters including a zero score bound on a completed page", async () => {
    const datasetId = "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11";
    const fetch = vi.fn().mockResolvedValue(json({
      items: [], total: 0, limit: 5, offset: 10, dataset_id: datasetId, task_count: 240,
      nearest_incomplete_round: null, incomplete_round_total: 0, incomplete_round_offset: 0,
    }));
    vi.stubGlobal("fetch", fetch);

    await fetchDatasetLeaderboard(datasetId, undefined, {
      section: "completed", limit: 5, offset: 10,
      filters: {
        seat_filters: [{ role: ["builder"], labels: { stack: ["C++ & Rust"] } }],
        competitor_kind: "team", step: "build/test", min_score: 0, max_score: 0.75, include_unscored: true,
      },
    });

    const { pathname, searchParams } = new URL(fetch.mock.calls[0][0], "http://localhost");
    expect(pathname).toBe(`/api/ge/datasets/${datasetId}/leaderboard`);
    expect(Object.fromEntries(searchParams)).toMatchObject({
      section: "completed", limit: "5", offset: "10", competitor_kind: "team",
      step: "build/test", min_score: "0", max_score: "0.75", include_unscored: "true",
    });
    expect(JSON.parse(searchParams.get("seat_filters")!)).toEqual([{ role: ["builder"], labels: { stack: ["C++ & Rust"] } }]);
  });

  it("requests progress independently from the completed snapshot", async () => {
    const fetch = vi.fn().mockResolvedValue(json({ items: [], total: 0, limit: 20, offset: 0,
      task_count: 240, dataset_id: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11", nearest_incomplete_round: null }));
    vi.stubGlobal("fetch", fetch);
    await fetchDatasetLeaderboard("6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11", undefined,
      { section: "progress", incompleteOffset: 1, missingOffset: 40 });
    expect(fetch.mock.calls[0]?.[0]).toContain("section=progress");
    expect(fetch.mock.calls[0]?.[0]).toContain("incomplete_offset=1");
    expect(fetch.mock.calls[0]?.[0]).toContain("missing_offset=40");
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("sends a held round's whole key with a progress read", /** The server reads a held round only when its digest, pool and number all arrive. */ async () => {
    const fetch = vi.fn().mockResolvedValue(json({ items: [], total: 0, limit: 20, offset: 0,
      task_count: 240, dataset_id: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11", nearest_incomplete_round: null }));
    vi.stubGlobal("fetch", fetch);
    await fetchDatasetLeaderboard("6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11", undefined, {
      section: "progress", incompleteOffset: 1,
      heldRound: { config_digest: "sha256:abc", round_pool: "community", round_number: 3 },
    });
    expect(fetch.mock.calls[0]?.[0]).toContain("config_digest=sha256%3Aabc");
    expect(fetch.mock.calls[0]?.[0]).toContain("round_pool=community");
    expect(fetch.mock.calls[0]?.[0]).toContain("round_number=3");
  });

  it("preserves building=true when parsing leaderboard and snapshot wire responses", async () => {
    const buildingWire = {
      items: [], total: 0, limit: 20, offset: 0,
      dataset_id: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11", task_count: 0,
      nearest_incomplete_round: null, incomplete_round_total: 0, incomplete_round_offset: 0,
      scores_updating: false, scores_stale: false, building: true, generated_at: null,
    };
    const fetch = vi.fn()
      .mockResolvedValueOnce(json(buildingWire))
      .mockResolvedValueOnce(json({ ...buildingWire, limit: MAX_INLINE_COMPLETED_ROUNDS }));
    vi.stubGlobal("fetch", fetch);

    const page = await fetchDatasetLeaderboard("6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11");
    const snapshot = await fetchAllDatasetLeaderboard("6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11");
    expect(page?.building).toBe(true);
    expect(snapshot?.building).toBe(true);
  });

  it("returns undefined without fetching for the derived corpus", async () => {
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);

    await expect(fetchDatasetLeaderboard(DERIVED_CORPUS_ID)).resolves.toBeUndefined();
    expect(fetch).not.toHaveBeenCalled();
  });

  it("returns undefined when the leaderboard route is absent", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ detail: "missing" }, 404)));

    await expect(fetchDatasetLeaderboard(
      "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
    )).resolves.toBeUndefined();
  });
});

describe("fetchCorpusTaskPage", () => {
  it("maps a fork's source benchmark, and null when the API leaves it out", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        json(taskPageWire(2, [taskWire({ source_benchmark: "acme/suite" }), taskWire()])),
      ),
    );

    const page = await fetchCorpusTaskPage({ offset: 0, limit: 50 });

    expect(page.items.map((task) => task.sourceBenchmark)).toEqual(["acme/suite", null]);
  });

  it("identifies forks separately from origin versions", async () => {
    const forked_from_digest = `sha256:${"b".repeat(64)}`;
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        json(
          taskPageWire(4, [
            taskWire({ forked_from_digest, fork_origin: { version: 1, latest_version: 3, can_update: true } }),
            taskWire({ forked_from_digest, fork_origin: { version: 2, latest_version: null, can_update: false } }),
            taskWire({ forked_from_digest, fork_origin: null }),
            taskWire(),
          ]),
        ),
      ),
    );

    const page = await fetchCorpusTaskPage({ offset: 0, limit: 50 });

    expect(page.items.map((task) => task.isFork)).toEqual([true, true, true, false]);
    expect(page.items.map((task) => task.forkOrigin)).toEqual([
      { version: 1, latestVersion: 3, canUpdate: true },
      { version: 2, latestVersion: null, canUpdate: false },
      null,
      null,
    ]);
  });

  /** An API one release behind sends no `can_update`; the page still loads. */
  it("reads a fork origin without can_update as one the reader may not update", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        json(taskPageWire(1, [taskWire({ fork_origin: { version: 1, latest_version: 3 } })])),
      ),
    );

    const page = await fetchCorpusTaskPage({ offset: 0, limit: 50 });

    expect(page.items[0].forkOrigin).toEqual({ version: 1, latestVersion: 3, canUpdate: false });
  });

  /** Keep creator identity independent of the task namespace. */
  it("preserves the API contributor id for author attribution", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json(taskPageWire(1, [
      taskWire({ org: "code-review-team", contributor_id: "task-creator" }),
    ]))));

    const page = await fetchCorpusTaskPage({ offset: 0, limit: 50 });

    expect(page.items[0]).toMatchObject({ org: "code-review-team", contributorId: "task-creator" });
  });

  it("sends search, domain, and category as server filters", async () => {
    const fetch = vi.fn().mockResolvedValue(json(taskPageWire(480)));
    vi.stubGlobal("fetch", fetch);

    const page = await fetchCorpusTaskPage({
      q: "ledger",
      domain: "finance",
      category: "Research",
      offset: 0,
      limit: 50,
    });

    expect(fetch).toHaveBeenCalledWith(
      apiUrl("/tasks?provenance=benchmark_reference&limit=50&offset=0&q=ledger&domain=finance&category=Research"),
      { method: "GET", signal: undefined },
    );
    expect(page.total).toBe(480);
    expect(page.items[0]).toMatchObject({
      id: TASK_ID,
      difficulty: "hard",
      tags: ["ledger"],
      appSlugs: ["sheets"],
      digest: DIGEST,
    });
  });

  it("maps the API's run readiness and leaves it off when the API sends none", async () => {
    const readiness = {
      runnable: false,
      admission: "needs_trust",
      reason: "Trust it first.",
    };
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        json(taskPageWire(2, [taskWire({ run_readiness: readiness }), taskWire()])),
      ),
    );

    const page = await fetchCorpusTaskPage({ offset: 0, limit: 50 });

    expect(page.items[0]?.runReadiness).toEqual({
      runnable: false,
      admission: "needs_trust",
      reason: "Trust it first.",
    });
    expect(page.items[1]).not.toHaveProperty("runReadiness");
  });

  // Review (PR 890): the delete menus read visibility, so the mapping keeps it.
  it("maps each task's visibility from the wire", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        json(taskPageWire(2, [taskWire({ visibility: "private" }), taskWire()])),
      ),
    );

    const page = await fetchCorpusTaskPage({ offset: 0, limit: 50 });

    expect(page.items.map((task) => task.visibility)).toEqual(["private", "benchmark"]);
  });

  it("refuses a page that does not answer the requested window", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(json(taskPageWire(480, [taskWire()], 50, 50))),
    );

    await expect(
      fetchCorpusTaskPage({ offset: 0, limit: 50 }),
    ).rejects.toThrow("Corpus page does not match the requested window");
  });
});

describe("fetchOwnTaskPage", () => {
  it("asks for the caller's versions by provenance and fork flag, and maps readiness", async () => {
    const fetch = vi.fn().mockResolvedValue(
      json(
        taskPageWire(3, [taskWire({ run_readiness: { runnable: true, admission: "ok", reason: null } })], 25, 50),
      ),
    );
    vi.stubGlobal("fetch", fetch);

    const page = await fetchOwnTaskPage({
      contributorId: "dev-contributor",
      provenance: "benchmark_reference",
      forked: true,
      limit: 25,
      offset: 50,
    });

    expect(fetch).toHaveBeenCalledWith(
      apiUrl(
        "/tasks?contributor_id=dev-contributor&provenance=benchmark_reference&limit=25&offset=50&forked=true",
      ),
      { method: "GET", signal: undefined },
    );
    expect(page).toMatchObject({ total: 3, limit: 25, offset: 50 });
    expect(page.items[0]).toMatchObject({ id: TASK_ID, digest: DIGEST, runReadiness: { runnable: true } });
  });

  it("leaves the fork flag off when it is not asked, and refuses another window", async () => {
    const fetch = vi.fn().mockResolvedValue(json(taskPageWire(1, [taskWire()], 50, 0)));
    vi.stubGlobal("fetch", fetch);

    await expect(
      fetchOwnTaskPage({ contributorId: "me", provenance: "contributed", limit: 50, offset: 50 }),
    ).rejects.toThrow("Task page does not match the requested window");
    expect(fetch).toHaveBeenCalledWith(
      apiUrl("/tasks?contributor_id=me&provenance=contributed&limit=50&offset=50"),
      { method: "GET", signal: undefined },
    );
  });
});

describe("fetchTaskManifest", () => {
  it("maps manifest entries including the mode the draft tree omits", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        json({
          entries: [
            { path: "tests", directory: true, size_bytes: null, digest: null },
            {
              path: "tests/run.py",
              directory: false,
              size_bytes: 2048,
              digest: DIGEST,
              mode: "0755",
            },
          ],
          total: 2,
          limit: 500,
          offset: 0,
        }),
      ),
    );

    await expect(fetchTaskManifest(TASK_ID)).resolves.toEqual([
      { path: "tests", directory: true, sizeBytes: null, digest: null, mode: null },
      {
        path: "tests/run.py",
        directory: false,
        sizeBytes: 2048,
        digest: DIGEST,
        mode: "0755",
      },
    ]);
  });

  it("collects every manifest page before returning the file index", async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(json({
        entries: [{ path: "instruction.md", directory: false, size_bytes: 12, digest: DIGEST, mode: "0644" }],
        total: 2,
        limit: 500,
        offset: 0,
      }))
      .mockResolvedValueOnce(json({
        entries: [{ path: "tests/run.py", directory: false, size_bytes: 20, digest: DIGEST, mode: "0755" }],
        total: 2,
        limit: 500,
        offset: 1,
      }));
    vi.stubGlobal("fetch", fetch);

    await expect(fetchTaskManifest(TASK_ID)).resolves.toHaveLength(2);
    expect(fetch).toHaveBeenNthCalledWith(
      2,
      expect.stringContaining("limit=500&offset=1"),
      { method: "GET", signal: undefined },
    );
  });

  it("resolves undefined while the tree route is absent", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({}, 404)));

    await expect(fetchTaskManifest(TASK_ID)).resolves.toBe(
      undefined,
    );
  });
});

describe("fetchTaskFile", () => {
  it("maps one manifest-authorized text file and encodes its path", async () => {
    const fetch = vi.fn().mockResolvedValue(
      json({
        path: "tests/check me.py",
        content: "assert True\n",
        digest: DIGEST,
        size_bytes: 12,
        mode: "0644",
      }),
    );
    vi.stubGlobal("fetch", fetch);

    await expect(fetchTaskFile(TASK_ID, "tests/check me.py")).resolves.toEqual({
      path: "tests/check me.py",
      content: "assert True\n",
      digest: DIGEST,
      sizeBytes: 12,
      mode: "0644",
    });
    expect(fetch).toHaveBeenCalledWith(
      expect.stringContaining("path=tests%2Fcheck+me.py"),
      { method: "GET", signal: undefined },
    );
  });
});

describe("taskArchiveUrl", () => {
  it("builds an authenticated archive URL and encodes the task id", () => {
    expect(taskArchiveUrl(TASK_ID)).toBe(`/api/ge/tasks/${TASK_ID}/archive`);
    expect(taskArchiveUrl("a/b ?")).toBe("/api/ge/tasks/a%2Fb%20%3F/archive");
  });
});

describe("fetchTaxonomyFacets", () => {
  it("maps served facets and reports them as not derived", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        json({
          // The real payload shape, verbatim from GET /tasks/facets: the
          // server's array is `values` (a mocked `items` here is how the live
          // page broke while this suite stayed green).
          field: "domain",
          values: [
            { value: "Investment Banking", count: 37 },
            { value: "Management Consulting", count: 29 },
          ],
          total: 480,
        }),
      ),
    );

    await expect(fetchTaxonomyFacets("domain")).resolves.toEqual({
      items: [
        { value: "Investment Banking", taskCount: 37 },
        { value: "Management Consulting", taskCount: 29 },
      ],
      total: 480,
      derived: false,
      truncated: false,
    });
  });

  it("derives the tally by walking the corpus at the server's page ceiling", async () => {
    const fetch = vi
      .fn()
      // The facet route is absent.
      .mockResolvedValueOnce(json({ detail: "Not Found" }, 404))
      .mockResolvedValueOnce(
        json({
          items: [
            taskWire({ domain: "Investment Banking" }),
            taskWire({
              task_id: "22222222-ccea-4887-b7f7-d8e53cd0d2f3",
              domain: "Investment Banking",
            }),
            taskWire({
              task_id: "33333333-ccea-4887-b7f7-d8e53cd0d2f3",
              domain: "Legal",
            }),
          ],
          total: 3,
          limit: 200,
          offset: 0,
        }),
      );
    vi.stubGlobal("fetch", fetch);

    const result = await fetchTaxonomyFacets("domain");

    // Ranked by task count descending — the basis the index states on screen.
    expect(result.items).toEqual([
      { value: "Investment Banking", taskCount: 2 },
      { value: "Legal", taskCount: 1 },
    ]);
    expect(result).toMatchObject({ total: 3, derived: true, truncated: false });
    expect(fetch.mock.calls[1]?.[0]).toContain("limit=200&offset=0");
  });

  it("pages until the corpus is exhausted", async () => {
    const page = (offset: number) =>
      json({
        items: [
          taskWire({
            task_id: `${String(offset).repeat(8)}-ccea-4887-b7f7-d8e53cd0d2f3`,
            domain: "Legal",
          }),
        ],
        total: 2,
        limit: 200,
        offset,
      });
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(json({}, 404))
      .mockResolvedValueOnce(page(0))
      .mockResolvedValueOnce(page(1));
    vi.stubGlobal("fetch", fetch);

    const result = await fetchTaxonomyFacets("domain");

    expect(result.items).toEqual([{ value: "Legal", taskCount: 2 }]);
    expect(fetch).toHaveBeenCalledTimes(3);
  });

  it("walks a benchmark's own membership at the page ceiling, scoped by dataset", async () => {
    // The Results tab scopes trials by this set. It must be the benchmark's
    // whole membership, so it asks for `dataset_id` at the server's ceiling
    // rather than reading the detail page's 50-row filtered table.
    const fetch = vi.fn().mockResolvedValue(
      json({
        items: [
          {
            run_count: 3,
            graded_trial_count: 5,
            task: taskWire({ org: "agencybench", name: "world131-ib-05" }),
          },
          {
            run_count: 0,
            graded_trial_count: 0,
            task: taskWire({
              task_id: "22222222-ccea-4887-b7f7-d8e53cd0d2f3",
              org: "agencybench",
              name: "world226-ta-01",
            }),
          },
        ],
        total: 2,
        limit: 200,
        offset: 0,
      }),
    );
    vi.stubGlobal("fetch", fetch);

    const result = await fetchBenchmarkTaskNames(
      "7c2a5b3d-5b2f-5b0f-9a3c-3a1a1c7eab22",
    );

    // Qualified by the task's OWN org tag, which is what a trial records —
    // never by the org the benchmark publishes under.
    expect([...result.names].sort()).toEqual([
      "agencybench/world131-ib-05",
      "agencybench/world226-ta-01",
    ]);
    expect([...result.ids].sort()).toEqual([
      "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
      "22222222-ccea-4887-b7f7-d8e53cd0d2f3",
    ]);
    expect([...result.runCounts.entries()].sort()).toEqual([
      ["agencybench/world131-ib-05", 3],
      ["agencybench/world226-ta-01", 0],
    ]);
    expect(result.gradedTrialCounts?.get("agencybench/world131-ib-05")).toBe(5);
    expect(result.truncated).toBe(false);
    expect(fetch.mock.calls[0]?.[0]).toContain("limit=200&offset=0");
    expect(fetch.mock.calls[0]?.[0]).toContain(
      "/datasets/7c2a5b3d-5b2f-5b0f-9a3c-3a1a1c7eab22/tasks?",
    );
  });

  it("derives when the missing route 422s through GET /tasks/{task_id}", async () => {
    // Today `/tasks/facets` matches the UUID route, so the absent endpoint
    // answers 422 rather than 404. Treating that as a hard error broke the page.
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(
        json({ detail: [{ msg: "Input should be a valid UUID" }] }, 422),
      )
      .mockResolvedValueOnce(
        json({
          items: [taskWire({ domain: "Legal" })],
          total: 1,
          limit: 200,
          offset: 0,
        }),
      );
    vi.stubGlobal("fetch", fetch);

    const result = await fetchTaxonomyFacets("domain");

    expect(result).toMatchObject({ derived: true });
    expect(result.items).toEqual([{ value: "Legal", taskCount: 1 }]);
  });

  it("keeps 422 scoped to the facets probe and never widens it globally", async () => {
    // The same status on a different proposed route is still a real failure.
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(json({ detail: "unprocessable" }, 422)),
    );

    await expect(
      fetchDataset("6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11"),
    ).rejects.toBeInstanceOf(DatasetRequestError);
    await expect(fetchTaskManifest(TASK_ID)).rejects.toBeInstanceOf(
      DatasetRequestError,
    );
  });

  it("propagates a permission failure instead of deriving around it", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(json({ detail: "forbidden" }, 403)),
    );

    await expect(fetchTaxonomyFacets("domain")).rejects.toBeInstanceOf(
      DatasetRequestError,
    );
  });
});

describe("fetchBenchmarkTaxonomyFacets", () => {
  it("sends only the other filter on REST and derived-corpus walks", async () => {
    const datasetId = "58000000-0000-4000-8000-000000000008";
    const fetch = vi.fn()
      .mockResolvedValueOnce(json({ field: "category", values: [{ value: "Analysis & Reasoning", count: 69 }], total: 79 }))
      .mockResolvedValueOnce(json({ items: [taskWire({ category: "Analysis & Reasoning" })], total: 1, limit: 200, offset: 0 }));
    vi.stubGlobal("fetch", fetch);

    const rest = await fetchBenchmarkTaxonomyFacets(datasetId, "category", undefined, {
      domain: "Law & Public Policy",
      category: "Ignored",
    });
    expect(rest.items).toEqual([{ value: "Analysis & Reasoning", taskCount: 69 }]);
    expect(rest.total).toBe(79);
    const restUrl = new URL(String(fetch.mock.calls[0]?.[0]), "http://localhost");
    expect(restUrl.pathname).toBe("/api/ge/tasks/facets");
    expect(restUrl.searchParams.get("field")).toBe("category");
    expect(restUrl.searchParams.get("dataset_id")).toBe(datasetId);
    expect(restUrl.searchParams.get("domain")).toBe("Law & Public Policy");
    expect(restUrl.searchParams.has("category")).toBe(false);

    const derived = await fetchBenchmarkTaxonomyFacets(DERIVED_CORPUS_ID, "domain", undefined, {
      domain: "Ignored",
      category: "Analysis & Reasoning",
    });
    expect(derived.derived).toBe(true);
    const derivedUrl = new URL(String(fetch.mock.calls[1]?.[0]), "http://localhost");
    expect(derivedUrl.pathname).toBe("/api/ge/tasks");
    expect(derivedUrl.searchParams.get("category")).toBe("Analysis & Reasoning");
    expect(derivedUrl.searchParams.has("domain")).toBe(false);
  });
});

describe("fetchTaskRuns", () => {
  const TASK_RUN_FAMILY = { id: TASK_ID, org: "mercor", name: "apex-0001" };
  const UNCOVERED_FAMILY = { ...TASK_RUN_FAMILY, id: UNCOVERED_TASK_ID, name: "uncovered" };
  const FORK_FAMILY = { id: "4e94a292-581a-4e20-bfda-cbbaeac7a54d", org: "contributor", name: "apex-fork" };
  const returnedForkTrial = {
    trial_id: "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
    task_id: FORK_FAMILY.id,
    task_name: `${FORK_FAMILY.org}/${FORK_FAMILY.name}`,
    task_digest: `sha256:${"c".repeat(64)}`,
    task_version: 7,
    agent_name: "codex",
    model_name: null,
    exception_type: null,
    started_at: "2026-10-01T12:00:00Z",
    finished_at: "2026-10-01T12:01:00Z",
    cost_usd: 0.2,
  };
  const returnedForkTask = taskWire({
    task_id: FORK_FAMILY.id,
    org: FORK_FAMILY.org,
    name: FORK_FAMILY.name,
    version: 1,
    digest: returnedForkTrial.task_digest,
    forked_from_digest: DIGEST,
  });

  function trialsPage(items: unknown[]) {
    return json({ items, total: items.length, limit: 50, offset: 0 });
  }

  /** Stubs the trials read and the visible versions in the task's family. */
  function stubTrialRead(read: typeof fetch, versions = [taskWire()]) {
    vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === apiUrl("/tasks/mercor/apex-0001/versions?limit=50&offset=0")) {
        return Promise.resolve(json(taskPageWire(versions.length, versions)));
      }
      if (url === apiUrl("/tasks/mercor/uncovered/versions?limit=50&offset=0")) {
        return Promise.resolve(json(taskPageWire(0, [])));
      }
      return read(input, init);
    });
  }

  it("starts reading task versions while the first trial page is still pending", async () => {
    const pendingTrials = Promise.withResolvers<Response>();
    const fetch = vi.fn<typeof globalThis.fetch>((request) => {
      if (String(request).includes("/versions?")) return Promise.resolve(json(taskPageWire(0, [])));
      return pendingTrials.promise;
    });
    vi.stubGlobal("fetch", fetch);

    const history = fetchTaskRuns(TASK_RUN_FAMILY);
    const requestedVersions = fetch.mock.calls.some(([request]) => String(request).includes("/versions?"));
    pendingTrials.resolve(trialsPage([]));
    await history;

    expect(requestedVersions).toBe(true);
  });

  it("reads past the first 50 trials and returns the oldest version's row", async () => {
    const older = "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f";
    const recent = Array.from({ length: 50 }, (_, index) => ({
      trial_id: `00000000-0000-4000-8000-${String(index).padStart(12, "0")}`,
      task_id: UNCOVERED_TASK_ID,
      task_version: 2,
      agent_name: "codex",
      model_name: "gpt-6.1-sol",
      exception_type: null,
      started_at: "2026-11-20T12:00:00Z",
      finished_at: "2026-11-20T12:01:00Z",
      cost_usd: 1,
    }));
    const controller = new AbortController();
    const fetch = vi.fn<typeof globalThis.fetch>((input) => {
      const url = String(input);
      if (url.includes("/versions?")) return Promise.resolve(json(taskPageWire(0, [])));
      const offset = Number(new URL(url, "https://example.test").searchParams.get("offset"));
      const items = offset === 0 ? recent : [...recent.slice(offset), {
        ...recent[0],
        trial_id: older,
        task_id: "b6ba3404-be9b-4d25-acbb-5c82a1f4bc16",
        task_version: 1,
        started_at: "2026-10-01T12:00:00Z",
        finished_at: "2026-10-01T12:01:00Z",
      }];
      return Promise.resolve(json({ items, total: 51, limit: 50, offset }));
    });
    vi.stubGlobal("fetch", fetch);

    const result = await fetchTaskRuns(UNCOVERED_FAMILY, controller.signal);

    expect(result.items).toHaveLength(51);
    expect(result.items.at(-1)).toMatchObject({ trialId: older, taskVersion: 1 });
    const trialPages = fetch.mock.calls.filter(([request]) => String(request).includes("/trials?"));
    expect(trialPages.map(([request]) => request)).toEqual([0, 49].map((offset) =>
      apiUrl(`/trials?task_id=${UNCOVERED_TASK_ID}&all_versions=true&limit=50&offset=${offset}`),
    ));
    const secondPage = trialPages[1];
    expect(secondPage?.[1]?.signal?.aborted).toBe(false);
    controller.abort();
    expect(secondPage?.[1]?.signal?.aborted).toBe(true);
  });

  it("carries the list's row facts, null where an older answer has none", async () => {
    const run = { task_id: UNCOVERED_TASK_ID, agent_name: "codex", model_name: null, exception_type: null, finished_at: "2026-11-21T12:01:00Z", cost_usd: 1 };
    stubTrialRead(vi.fn().mockResolvedValue(trialsPage([
      { ...run, trial_id: "00000000-0000-4000-8000-000000000001", started_at: "2026-11-21T12:00:00Z", job_status: "succeeded", analysis_running: true, analysis_history_readable: false },
      { ...run, trial_id: "00000000-0000-4000-8000-000000000002", started_at: "2026-11-20T12:00:00Z" },
    ])));

    const { items } = await fetchTaskRuns(UNCOVERED_FAMILY);

    expect(items.map((item) => [item.jobStatus, item.analysisRunning, item.analysisHistoryReadable])).toEqual([["succeeded", true, false], [null, null, null]]);
  });

  it("merges the caller's API trials with the bundled corpus, keeping the source", async () => {
    stubTrialRead(
      vi.fn().mockResolvedValue(
        trialsPage([
          {
            trial_id: "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
            task_id: TASK_ID,
            agent_name: "codex",
            model_name: "gpt-5.4-mini",
            exception_type: null,
            started_at: "2026-08-22T12:00:00Z",
            finished_at: "2026-08-22T12:02:00Z",
            cost_usd: 0.36,
            can_analyze: true,
            reward: 1,
            reward_dimension: "reward",
          },
        ]),
      ),
    );

    const runs = await fetchTaskRuns(TASK_RUN_FAMILY);

    expect(runs.items).toHaveLength(2);
    expect(runs.items.map((run) => run.source)).toEqual(["claude-code", "codex"].map(
      (agent) => (agent === "claude-code" ? "corpus" : "api"),
    ));
    expect(runs.items[0]).toMatchObject({
      agent: "claude-code",
      source: "corpus",
      canAnalyze: false,
      href: `/bench/${CORPUS_TRIAL_ID}`,
    });
    expect(runs.items[1]).toMatchObject({
      agent: "codex",
      reward: 1,
      durationMs: 120_000,
      costUsd: 0.36,
      source: "api",
      canAnalyze: true,
      href: "/trials/9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
    });
  });

  /** The paged sharing read keeps the agent-name order it had before the family read. */
  it("orders the paged sharing read by agent, not by start", async () => {
    /** One `GET /trials` row of the requested task, run by the given agent. */
    const row = (trialId: string, agent: string, startedAt: string) => ({
      trial_id: trialId,
      task_id: TASK_ID,
      agent_name: agent,
      model_name: "gpt-6.1-sol",
      exception_type: null,
      started_at: startedAt,
      finished_at: startedAt,
      cost_usd: 0.4,
      reward: 1,
      reward_dimension: "reward",
    });
    stubTrialRead(
      vi.fn().mockResolvedValue(
        trialsPage([
          row("9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f", "codex", "2026-11-20T12:00:00Z"),
          row("7875f342-8b96-4d95-9e99-d9273939aa23", "aider", "2026-10-01T12:00:00Z"),
        ]),
      ),
    );

    const runs = await fetchTaskRuns(TASK_ID, DIGEST, undefined, { offset: 0 });

    expect(runs.items.map((run) => run.agent)).toEqual(["aider", "codex"]);
  });

  /** A task's runs read as one history across versions, as the API's family scope lists them. */
  it("reads every version of the task, newest first, naming each run's version", async () => {
    /** One `GET /trials` row on the given task id and version. */
    const row = (trialId: string, taskId: string, version: number, startedAt: string | null) => ({
      trial_id: trialId,
      task_id: taskId,
      task_version: version,
      agent_name: "codex",
      model_name: "gpt-6.1-sol",
      exception_type: null,
      started_at: startedAt,
      finished_at: startedAt,
      cost_usd: 0.4,
      reward: 1,
      reward_dimension: "reward",
    });
    const fetch = vi.fn().mockResolvedValue(
      trialsPage([
        row("9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f", TASK_ID, 2, "2026-11-20T12:00:00Z"),
        row("7875f342-8b96-4d95-9e99-d9273939aa23", EARLIER_VERSION_TASK_ID, 1, "2026-10-01T12:00:00Z"),
        row("2c1d7e0a-4b6f-4a3d-8e5c-1f9a0b7d6c42", EARLIER_VERSION_TASK_ID, 1, null),
      ]),
    );
    stubTrialRead(fetch, [
      taskWire({ version: 2 }),
      taskWire({ task_id: EARLIER_VERSION_TASK_ID, version: 1, digest: `sha256:${"d".repeat(64)}` }),
    ]);

    const runs = await fetchTaskRuns(TASK_RUN_FAMILY);

    expect(fetch.mock.calls[0][0]).toContain(`/trials?task_id=${TASK_ID}&all_versions=true&limit=50&offset=0`);
    // The corpus trial of the earlier version joins the visible family history.
    expect(runs.items.map((run) => [run.trialId, run.taskVersion])).toEqual([
      ["9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f", 2],
      ["7875f342-8b96-4d95-9e99-d9273939aa23", 1],
      [CORPUS_TRIAL_ID, 2],
      ["6d1f3ba2-8c4e-4e2f-8a3b-4d5c6e7f8091", 1],
      ["2c1d7e0a-4b6f-4a3d-8e5c-1f9a0b7d6c42", 1],
    ]);
  });

  it("labels a corpus trial from its digest when it has no task ID or API trial", async () => {
    stubTrialRead(vi.fn().mockResolvedValue(trialsPage([])), [
      taskWire({ version: 2, digest: `sha256:${"c".repeat(64)}` }),
    ]);

    const runs = await fetchTaskRuns(TASK_RUN_FAMILY);

    expect(
      runs.items.find((run) => run.trialId === "8e2a4cb3-9d5f-4f30-9b4c-5e6d7f8091a2")?.taskVersion,
    ).toBe(2);
  });

  it("joins corpus runs by a returned fork's ID or digest even when the versions read omits it", async () => {
    const read = vi.fn<typeof globalThis.fetch>((input) => Promise.resolve(
      String(input) === apiUrl(`/tasks/${FORK_FAMILY.id}`)
        ? json(returnedForkTask)
        : trialsPage([returnedForkTrial]),
    ));
    stubTrialRead(read, [taskWire({ version: 2 })]);

    const runs = await fetchTaskRuns(TASK_RUN_FAMILY);

    expect(runs.items.filter((run) => run.source === "corpus").map((run) => [run.trialId, run.taskVersion])).toEqual([
      [CORPUS_TRIAL_ID, 2],
      ["stub-fork-run", 7],
      ["8e2a4cb3-9d5f-4f30-9b4c-5e6d7f8091a2", 7],
    ]);
    expect(read.mock.calls.filter(([input]) => String(input) === apiUrl(`/tasks/${FORK_FAMILY.id}`))).toHaveLength(1);
  });

  it("rejects a successful task detail response for a different task ID", async () => {
    const wrongVersion = { ...returnedForkTask, task_id: EARLIER_VERSION_TASK_ID };
    const read = vi.fn<typeof globalThis.fetch>((input) => Promise.resolve(
      String(input) === apiUrl(`/tasks/${FORK_FAMILY.id}`)
        ? json(wrongVersion)
        : trialsPage([returnedForkTrial]),
    ));
    stubTrialRead(read);

    await expect(fetchTaskRuns(TASK_RUN_FAMILY)).rejects.toThrow("Invalid task version read");
  });

  it("confirms each distinct task ID once when imported trials share a bundled digest", async () => {
    const alias = {
      ...returnedForkTrial,
      task_id: UNCOVERED_TASK_ID,
      trial_id: "7875f342-8b96-4d95-9e99-d9273939aa23",
    };
    const trials = [
      returnedForkTrial,
      { ...returnedForkTrial, trial_id: "2c1d7e0a-4b6f-4a3d-8e5c-1f9a0b7d6c42" },
      alias,
      { ...alias, trial_id: "bd6763a1-3ee2-44da-9a01-ced3ca3e5ff3" },
    ];
    const forkPath = apiUrl(`/tasks/${FORK_FAMILY.id}`);
    const aliasPath = apiUrl(`/tasks/${UNCOVERED_TASK_ID}`);
    const read = vi.fn<typeof globalThis.fetch>((input) => {
      if (String(input) === forkPath) return Promise.resolve(json(returnedForkTask));
      if (String(input) === aliasPath) return Promise.resolve(json({ detail: "Task not found" }, 404));
      return Promise.resolve(trialsPage(trials));
    });
    stubTrialRead(read);

    const runs = await fetchTaskRuns(TASK_RUN_FAMILY);

    const detailReads = read.mock.calls.map(([input]) => String(input))
      .filter((url) => url === forkPath || url === aliasPath);
    expect(detailReads).toEqual([forkPath, aliasPath]);
    expect(runs.items.filter((run) => run.source === "api")).toHaveLength(trials.length);
    expect(runs.items.find((run) => run.trialId === "stub-fork-run")?.taskVersion).toBe(7);
  });

  it.each([403, 404])("keeps a caller-owned API trial when its task detail returns %i", async (status) => {
    const ownedTrial = { ...returnedForkTrial, task_name: "mercor/apex-0001", submitted_by: "caller" };
    const read = vi.fn<typeof globalThis.fetch>((input) => Promise.resolve(
      String(input) === apiUrl(`/tasks/${FORK_FAMILY.id}`)
        ? json({ detail: "Task unavailable to this viewer" }, status)
        : trialsPage([ownedTrial]),
    ));
    stubTrialRead(read, [taskWire({ version: 2 })]);

    const runs = await fetchTaskRuns(TASK_RUN_FAMILY);

    expect(runs.items.map((run) => run.trialId)).toEqual([ownedTrial.trial_id, CORPUS_TRIAL_ID]);
    expect(read.mock.calls.filter(([input]) => String(input) === apiUrl(`/tasks/${FORK_FAMILY.id}`))).toHaveLength(1);
  });

  it.each([403, 404])("excludes a bundled row with a task ID refused by %i even when its digest matches", async (status) => {
    vi.spyOn(corpus, "listTrials").mockReturnValue(corpus.listTrials().map((entry) =>
      entry.taskId === FORK_FAMILY.id ? { ...entry, taskDigest: returnedForkTrial.task_digest } : entry,
    ));
    const read = vi.fn<typeof globalThis.fetch>((input) => Promise.resolve(
      String(input) === apiUrl(`/tasks/${FORK_FAMILY.id}`)
        ? json({ detail: "Task unavailable to this viewer" }, status)
        : trialsPage([returnedForkTrial]),
    ));
    stubTrialRead(read, [taskWire({ version: 2, digest: returnedForkTrial.task_digest })]);

    const runs = await fetchTaskRuns(TASK_RUN_FAMILY);

    expect(runs.items.map((run) => run.trialId)).toEqual([
      returnedForkTrial.trial_id,
      CORPUS_TRIAL_ID,
      "8e2a4cb3-9d5f-4f30-9b4c-5e6d7f8091a2",
    ]);
  });

  it.each([
    {
      failure: "503",
      lookup: () => Promise.resolve(json({ detail: "Task read unavailable" }, 503)),
      expected: { status: 503, message: "Task read unavailable" },
    },
    {
      failure: "network error",
      lookup: () => Promise.reject(new TypeError("Failed to fetch")),
      expected: { name: "TypeError", message: "Failed to fetch" },
    },
  ])("rejects a partial history after a task detail $failure", async ({ lookup, expected }) => {
    const read = vi.fn<typeof globalThis.fetch>((input) =>
      String(input) === apiUrl(`/tasks/${FORK_FAMILY.id}`)
        ? lookup()
        : Promise.resolve(trialsPage([returnedForkTrial])),
    );
    stubTrialRead(read, [taskWire({ version: 2 })]);

    await expect(fetchTaskRuns(TASK_RUN_FAMILY)).rejects.toMatchObject(expected);
    expect(read.mock.calls.filter(([input]) => String(input) === apiUrl(`/tasks/${FORK_FAMILY.id}`))).toHaveLength(1);
  });

  it.each([
    { reason: "another detail read fails", cancelQuery: false },
    { reason: "the query is cancelled", cancelQuery: true },
  ])("aborts in-flight task detail reads when $reason", async ({ cancelQuery }) => {
    const alias = {
      ...returnedForkTrial,
      task_id: UNCOVERED_TASK_ID,
      trial_id: "7875f342-8b96-4d95-9e99-d9273939aa23",
    };
    const forkPath = apiUrl(`/tasks/${FORK_FAMILY.id}`);
    const aliasPath = apiUrl(`/tasks/${UNCOVERED_TASK_ID}`);
    const first = Promise.withResolvers<Response>();
    const bothStarted = Promise.withResolvers<void>();
    const detailSignals: AbortSignal[] = [];
    const read = vi.fn<typeof globalThis.fetch>((input, init) => {
      const url = String(input);
      if (url !== forkPath && url !== aliasPath) return Promise.resolve(trialsPage([returnedForkTrial, alias]));
      const signal = init?.signal;
      if (!signal) throw new Error("Expected a task detail request signal");
      detailSignals.push(signal);
      if (detailSignals.length === 2) bothStarted.resolve();
      return new Promise((resolve, reject) => {
        signal.addEventListener("abort", () => reject(signal.reason), { once: true });
        if (url === forkPath) void first.promise.then(resolve);
      });
    });
    stubTrialRead(read);

    const controller = new AbortController();
    const history = fetchTaskRuns(TASK_RUN_FAMILY, controller.signal);

    try {
      await bothStarted.promise;
      if (cancelQuery) controller.abort();
      else first.resolve(json({ detail: "Task read unavailable" }, 503));
      await expect(history).rejects.toMatchObject(cancelQuery ? { name: "AbortError" } : { status: 503 });
      expect(detailSignals.every((signal) => signal.aborted)).toBe(true);
    } finally {
      controller.abort();
    }
  });

  it.each([
    { projected: 7, label: 7 },
    { projected: null, label: 1 },
  ])("uses the returned fork's projected version $projected with its own version as fallback", async ({ projected, label }) => {
    vi.stubGlobal("fetch", vi.fn((url: string) => {
      if (url === apiUrl(`/tasks/${FORK_FAMILY.org}/${FORK_FAMILY.name}/versions?limit=50&offset=0`)) {
        return Promise.resolve(json(taskPageWire(1, [returnedForkTask])));
      }
      return Promise.resolve(trialsPage([{ ...returnedForkTrial, task_version: projected }]));
    }));

    const runs = await fetchTaskRuns(FORK_FAMILY);

    expect(runs.items.map((run) => [run.trialId, run.taskVersion])).toEqual([
      [returnedForkTrial.trial_id, projected],
      ["stub-fork-run", label],
      ["8e2a4cb3-9d5f-4f30-9b4c-5e6d7f8091a2", label],
    ]);
  });

  it("labels a readable corpus-only older version and excludes a hidden version", async () => {
    vi.stubGlobal("fetch", vi.fn((url: string) => {
      if (url === apiUrl("/tasks/mercor/apex-0001/versions?limit=50&offset=0")) {
        return Promise.resolve(json(taskPageWire(2, [taskWire({ version: 2 })], 1, 0)));
      }
      if (url === apiUrl("/tasks/mercor/apex-0001/versions?limit=50&offset=1")) {
        return Promise.resolve(json(taskPageWire(2, [
          taskWire({ task_id: EARLIER_VERSION_TASK_ID, version: 1, digest: `sha256:${"d".repeat(64)}` }),
        ], 1, 1)));
      }
      return Promise.resolve(trialsPage([]));
    }));

    const runs = await fetchTaskRuns(TASK_RUN_FAMILY);

    expect(runs.items.map((run) => [run.trialId, run.taskVersion])).toEqual([
      [CORPUS_TRIAL_ID, 2],
      ["6d1f3ba2-8c4e-4e2f-8a3b-4d5c6e7f8091", 1],
    ]);
  });

  it("reads each listed run's score and job from the list projection, which sends no rewards", async () => {
    // GET /trials?task_id= (TrialRead list projection) carries `reward` and `job_id`, never `rewards`.
    stubTrialRead(
      vi.fn().mockResolvedValue(
        trialsPage([
          {
            trial_id: "7875f342-8b96-4d95-9e99-d9273939aa23",
            job_id: "efcb7487-750b-4d3a-acb5-336c5d0268b5",
            task_id: TASK_ID,
            agent_name: "codex",
            model_name: "gpt-6-luna",
            exception_type: null,
            started_at: "2026-10-21T12:00:00Z",
            finished_at: "2026-10-21T12:05:00Z",
            cost_usd: 0,
            can_analyze: true,
            reward: 0,
            reward_dimension: "reward",
          },
        ]),
      ),
    );

    const runs = await fetchTaskRuns(TASK_RUN_FAMILY);

    expect(runs.items.find((run) => run.source === "api")).toMatchObject({ reward: 0, rewardDimension: "reward", jobId: "efcb7487-750b-4d3a-acb5-336c5d0268b5" });
  });

  it("uses the API's retained-artifact eligibility for Analyze", async () => {
    stubTrialRead(
      vi.fn().mockResolvedValue(
        trialsPage([
          {
            trial_id: "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
            task_id: TASK_ID,
            agent_name: "codex",
            model_name: "gpt-5.4-mini",
            exception_type: null,
            started_at: "2026-08-22T12:00:00Z",
            finished_at: "2026-08-22T12:02:00Z",
            cost_usd: 0.36,
            can_analyze: false,
            rewards: [],
          },
        ]),
      ),
    );

    const runs = await fetchTaskRuns(TASK_RUN_FAMILY);

    expect(runs.items.find((run) => run.source === "api")?.canAnalyze).toBe(false);
  });

  it("dedupes a trial the corpus already holds rather than listing it twice", async () => {
    // The corpus already holds this trial, so the API row is dropped and the
    // corpus row — the one with a real trajectory behind it — is kept.
    stubTrialRead(
      vi.fn().mockResolvedValue(
        trialsPage([
          {
            trial_id: CORPUS_TRIAL_ID,
            task_id: TASK_ID,
            agent_name: "codex",
            model_name: null,
            exception_type: null,
            started_at: null,
            finished_at: null,
            cost_usd: null,
            rewards: [],
          },
        ]),
      ),
    );

    const runs = await fetchTaskRuns(TASK_RUN_FAMILY);

    expect(runs.items).toHaveLength(1);
    expect(runs.items[0]?.source).toBe("corpus");
  });

  /**
   * An empty listing used to set `apiListingIsOwnTrialsOnly`, which the task
   * page rendered as "GET /trials returns only trials you submitted". Trial
   * visibility has been own-OR-benchmark since the redaction projection
   * landed, so that copy was false — and an empty list could never tell "no
   * rows" from "rows withheld" in the first place. The inference is gone; an
   * empty half is an empty half.
   */
  it("returns an empty list, and no inference, when the API half is empty", async () => {
    stubTrialRead(vi.fn().mockResolvedValue(trialsPage([])));

    const runs = await fetchTaskRuns(UNCOVERED_FAMILY);

    expect(runs.items).toEqual([]);
    expect(Object.keys(runs)).toEqual(["items"]);
  });

  it("reads a null aggregate reward as a void trial rather than a zero", async () => {
    stubTrialRead(
      vi.fn().mockResolvedValue(
        trialsPage([
          {
            trial_id: "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
            task_id: UNCOVERED_TASK_ID,
            agent_name: "claude-code",
            model_name: null,
            exception_type: "Timeout",
            started_at: null,
            finished_at: null,
            cost_usd: null,
            reward: null,
            reward_dimension: null,
          },
        ]),
      ),
    );

    const runs = await fetchTaskRuns(UNCOVERED_FAMILY);

    expect(runs.items[0]).toMatchObject({
      reward: null,
      durationMs: null,
      costUsd: null,
      exceptionType: "Timeout",
    });
  });
});

it("preserves filters and cancellation signals on every benchmark page", async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(json(datasetPage([datasetWire(1)], 2, 1, 0)))
    .mockResolvedValueOnce(json(datasetPage([datasetWire(2)], 2, 1, 1)));
  vi.stubGlobal("fetch", fetch);
  const controller = new AbortController();
  const result = await fetchDatasets(controller.signal, {
    q: " health & finance ", domain: "Health", category: "Research", searchTasks: true,
  });
  expect(result.total).toBe(2);
  for (const [url, init] of fetch.mock.calls) {
    const params = new URL(url, "http://test").searchParams;
    expect(params.get("q")).toBe("health & finance");
    expect(params.get("domain")).toBe("Health");
    expect(params.get("category")).toBe("Research");
    expect(params.get("search_tasks")).toBe("true");
    expect(init.signal).toBe(controller.signal);
  }
});

it("does not silently return an unfiltered corpus when filtering is unavailable", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ detail: "Not Found" }, 404)));
  await expect(fetchDatasets(undefined, { domain: "Finance" })).rejects.toMatchObject({ status: 503 });
});

it.each([{ q: "health" }, { domain: "Finance" }, { category: "Research" }, { searchTasks: true }])(
  "rejects an older API that silently ignores %j",
  async (filters) => {
    const page = { ...datasetPage([datasetWire(1)], 1, 500, 0), filtering_supported: undefined };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json(page)));
    await expect(fetchDatasets(undefined, filters)).rejects.toMatchObject({ status: 503 });
  },
);

// Next supports Safari 16.4 and Chrome 111, which have no URLSearchParams.size.
it("refuses a filter on the corpus fallback without URLSearchParams.size", /** Refuses a filter on the corpus fallback when URLSearchParams.size is missing. */ async () => {
  const size = Object.getOwnPropertyDescriptor(URLSearchParams.prototype, "size")!;
  Reflect.deleteProperty(URLSearchParams.prototype, "size");
  try {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ detail: "Not Found" }, 404)));
    await expect(fetchDatasets(undefined, { domain: "Finance" })).rejects.toMatchObject({ status: 503 });
  } finally {
    Object.defineProperty(URLSearchParams.prototype, "size", size);
  }
});

it.each([{ q: "health" }, { domain: "Finance" }, { category: "Research" }, { searchTasks: true }])(
  "rejects an older API that silently ignores %j without URLSearchParams.size",
  /** Refuses each filter an older API ignores when URLSearchParams.size is missing. */ async (filters) => {
    const size = Object.getOwnPropertyDescriptor(URLSearchParams.prototype, "size")!;
    Reflect.deleteProperty(URLSearchParams.prototype, "size");
    try {
      const page = { ...datasetPage([datasetWire(1)], 1, 500, 0), filtering_supported: undefined };
      vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json(page)));
      await expect(fetchDatasets(undefined, filters)).rejects.toMatchObject({ status: 503 });
    } finally {
      Object.defineProperty(URLSearchParams.prototype, "size", size);
    }
  },
);

it("rejects an older server on a later page during a rolling deployment", async () => {
  vi.stubGlobal("fetch", vi.fn()
    .mockResolvedValueOnce(json(datasetPage([datasetWire(1)], 2, 1, 0)))
    .mockResolvedValueOnce(json({ ...datasetPage([datasetWire(2)], 2, 1, 1), filtering_supported: undefined })));
  await expect(fetchDatasets(undefined, { q: "health" })).rejects.toMatchObject({ status: 503 });
});

it("keeps unfiltered reads compatible with an older datasets API", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({
    ...datasetPage([datasetWire(1)], 1, 500, 0), filtering_supported: undefined,
  })));
  await expect(fetchDatasets()).resolves.toMatchObject({ total: 1, items: [{ id: "dataset-01" }] });
});

// Code review, PR 576: a whole-benchmark fork walked /tasks, newest first; the
// publication's own order is its membership ordinal.
it("reads a publication's tasks in its corpus order", async () => {
  const second = "00000002-ccea-4887-b7f7-d8e53cd0d2f3";
  const fetch = vi.fn().mockResolvedValue(
    json({
      items: [
        { ordinal: 0, task: taskWire() },
        { ordinal: 1, task: taskWire({ task_id: second, name: "apex-0002" }) },
      ],
      total: 2,
      limit: 500,
      offset: 0,
    }),
  );
  vi.stubGlobal("fetch", fetch);

  const page = await fetchPublicationTaskPage("dataset-01", { limit: 500, offset: 0 });

  expect(String(fetch.mock.calls[0]?.[0])).toBe(
    apiUrl("/datasets/dataset-01/tasks?limit=500&offset=0"),
  );
  expect(page.items.map((task) => task.id)).toEqual([TASK_ID, second]);
  expect(page.total).toBe(2);
});


describe("canonical member page facts", () => {
  it("opts in on the exact filtered GET and maps its nested member counts", /** Rows and viewer counts share one authorized page response. */ async () => {
    const fetch = vi.fn().mockResolvedValue(json(taskPageWire(480, [taskWire({
      member_counts: { run_count: 3, graded_trial_count: 5 },
      run_readiness: { runnable: false, admission: "blocked", reason: "image" },
      source_benchmark: "org/bench", fork_origin: { version: 1, latest_version: 4, can_update: false },
    })], 50, 100)));
    vi.stubGlobal("fetch", fetch);
    const page = await fetchCorpusTaskPage({ datasetId: "dataset", includeMemberCounts: true,
      q: "ledger", domain: "finance", category: "Research", limit: 50, offset: 100 });
    expect(fetch).toHaveBeenCalledTimes(1);
    const [url, options] = fetch.mock.calls[0];
    expect(options).toEqual({ method: "GET", signal: undefined });
    expect(new URL(url, "http://localhost").searchParams).toEqual(new URLSearchParams({
      provenance: "benchmark_reference", limit: "50", offset: "100", q: "ledger", domain: "finance",
      category: "Research", dataset_id: "dataset", include_member_counts: "true",
    }));
    expect(page.items[0]).toMatchObject({ memberCounts: { runCount: 3, gradedTrialCount: 5 },
      sourceBenchmark: "org/bench", forkOrigin: { version: 1, latestVersion: 4, canUpdate: false } });
  });
  it("leaves counts off ordinary dataset and derived reads", /** Launchers and corpus walks keep their existing GET cost. */ async () => {
    const fetch = vi.fn().mockImplementation(() => Promise.resolve(json(taskPageWire(1))));
    vi.stubGlobal("fetch", fetch);
    await fetchCorpusTaskPage({ datasetId: "dataset" });
    await fetchCorpusTaskPage();
    expect(fetch.mock.calls.every(([url]) => !String(url).includes("include_member_counts"))).toBe(true);
  });
});
