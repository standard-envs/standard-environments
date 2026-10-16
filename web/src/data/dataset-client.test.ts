import { afterEach, describe, expect, it, vi } from "vitest";

import {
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
  fetchDatasets,
  fetchTaxonomyFacets,
  fetchTaskInspection,
  fetchTaskManifest,
  fetchTaskFile,
  fetchTaskRuns,
} from "./dataset-client";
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
  ],
}));

const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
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

describe("fetchRoundCompletion", () => {
  it("returns the server-built requests for the round at this panel position", async () => {
    const request = { idempotency_key: "complete-round:abc", run: { n_attempts: 1 } };
    const fetch = vi.fn().mockResolvedValue(json({
      progress: { missing_task_total: 4 },
      requests: [request],
    }));
    vi.stubGlobal("fetch", fetch);

    await expect(fetchRoundCompletion("ds-1", "sha256:abc", 2)).resolves.toEqual({
      kind: "ready",
      missingTaskCount: 4,
      requests: [request],
      regrades: [],
    });
    expect(fetch).toHaveBeenCalledWith(
      expect.stringContaining("/datasets/ds-1/leaderboard/completion?config_digest=sha256%3Aabc&incomplete_offset=2"),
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

    await expect(fetchRoundCompletion("ds-1", "sha256:abc", 0, {
      env: { REWARDKIT_JUDGE: "claude-code", REWARDKIT_MODEL: "claude-x-1m" },
      credentialId: "cred-1",
    })).resolves.toEqual({
      kind: "ready",
      missingTaskCount: 1,
      requests: [],
      regrades: [{ taskId: task, trialId: trial }],
    });
    expect(fetch.mock.calls[0]?.[0]).toContain(
      "&judge=REWARDKIT_JUDGE%3Dclaude-code&judge=REWARDKIT_MODEL%3Dclaude-x-1m&judge_credential_id=cred-1",
    );
  });

  it("turns a 409 into the reason the round cannot be matched", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
      json({ detail: "codex 0.159.2 can no longer be launched: retired" }, 409),
    ));

    await expect(fetchRoundCompletion("ds-1", "sha256:abc", 0)).resolves.toEqual({
      kind: "refused",
      reason: "codex 0.159.2 can no longer be launched: retired",
      judgeReplaceable: false,
    });
  });

  it("marks a refusal only the round's judge route causes", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({
      detail: { reason: "needs your own judge credential", judge_replaceable: true },
    }, 409)));

    await expect(fetchRoundCompletion("ds-1", "sha256:abc", 0)).resolves.toEqual({
      kind: "refused",
      reason: "needs your own judge credential",
      judgeReplaceable: true,
    });
  });
});

describe("fetchDatasetLeaderboard", () => {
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
        covered_task_count: 239,
        task_count: 240,
        latest_completed_at: "2026-09-22T10:00:00Z",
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
        coveredTaskCount: 239,
        taskCount: 240,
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

  it("loads every completed round across server-clamped pages", async () => {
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
      completed_at: `2026-09-2${roundNumber}T10:00:00Z`,
      task_count: 240,
      cost_usd: null,
      cost_covered_tasks: 0,
      runtime_seconds: null,
      runtime_covered_tasks: 0,
      attempt_count: 240,
      imported_task_count: 0,
    });
    const page = (item: ReturnType<typeof row>, offset: number) => json({
      items: [item],
      total: 2,
      limit: 1,
      offset,
      dataset_id: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
      task_count: 240,
      incomplete_round_total: 0,
      incomplete_round_offset: 0,
      nearest_incomplete_round: null,
    });
    const fetch = vi.fn()
      .mockResolvedValueOnce(page(row(1), 0))
      .mockResolvedValueOnce(page(row(2), 1))
      .mockResolvedValueOnce(page(row(1), 0))
      .mockResolvedValueOnce(page(row(2), 1));
    vi.stubGlobal("fetch", fetch);

    const result = await fetchAllDatasetLeaderboard(
      "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
      undefined,
      { limit: 500, offset: 0 },
    );

    expect(result?.items.map((item) => item.roundNumber)).toEqual([1, 2]);
    expect(fetch.mock.calls[0]?.[0]).toContain("limit=500&offset=0");
    expect(fetch.mock.calls[1]?.[0]).toContain("limit=500&offset=1");
    expect(fetch).toHaveBeenCalledTimes(4);
  });

  it("caps inline completed rounds and the automatic request budget", async () => {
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
    const rows = Array.from(
      { length: MAX_INLINE_COMPLETED_ROUNDS },
      (_, index) => row(index + 1),
    );
    const page = (items: typeof rows, offset: number) => json({
      items,
      total: MAX_INLINE_COMPLETED_ROUNDS + 1,
      limit: 500,
      offset,
      dataset_id: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
      task_count: 240,
      incomplete_round_total: 0,
      incomplete_round_offset: 0,
      nearest_incomplete_round: null,
    });
    const first = rows.slice(0, 500);
    const second = rows.slice(500);
    const fetch = vi.fn()
      .mockResolvedValueOnce(page(first, 0))
      .mockResolvedValueOnce(page(second, 500))
      .mockResolvedValueOnce(page(first, 0))
      .mockResolvedValueOnce(page(second, 500));
    vi.stubGlobal("fetch", fetch);

    const result = await fetchAllDatasetLeaderboard(
      "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
      undefined,
      { limit: 500, offset: 0 },
    );

    expect(result?.items).toHaveLength(MAX_INLINE_COMPLETED_ROUNDS);
    expect(result?.total).toBe(MAX_INLINE_COMPLETED_ROUNDS + 1);
    expect(fetch).toHaveBeenCalledTimes(4);
  });

  it("resets missing-task pagination when a completed round clamps the selection", async () => {
    const page = (incompleteOffset: number) => json({
      items: [],
      total: 0,
      limit: 500,
      offset: 0,
      dataset_id: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
      task_count: 240,
      incomplete_round_total: 1,
      incomplete_round_offset: incompleteOffset,
      nearest_incomplete_round: null,
    });
    const fetch = vi.fn()
      .mockResolvedValueOnce(page(1))
      .mockResolvedValueOnce(page(0));
    vi.stubGlobal("fetch", fetch);

    await fetchAllDatasetLeaderboard(
      "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
      undefined,
      { incompleteOffset: 1, missingLimit: 20, missingOffset: 40 },
    );

    expect(fetch.mock.calls[1]?.[0]).toContain("incomplete_offset=0");
    expect(fetch.mock.calls[1]?.[0]).toContain("missing_offset=0");
  });

  it("restarts multi-page aggregation when completed-round ordering changes", async () => {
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
      completed_at: `2026-09-2${roundNumber}T10:00:00Z`,
      task_count: 240,
      cost_usd: null,
      cost_covered_tasks: 0,
      runtime_seconds: null,
      runtime_covered_tasks: 0,
      attempt_count: 240,
      imported_task_count: 0,
    });
    const page = (item: ReturnType<typeof row>, offset: number) => json({
      items: [item],
      total: 2,
      limit: 1,
      offset,
      dataset_id: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
      task_count: 240,
      incomplete_round_total: 0,
      incomplete_round_offset: 0,
      nearest_incomplete_round: null,
    });
    const fetch = vi.fn()
      // First read sees the old ordering.
      .mockResolvedValueOnce(page(row(1), 0))
      .mockResolvedValueOnce(page(row(2), 1))
      // The confirmation sees a newly ordered result and triggers a restart.
      .mockResolvedValueOnce(page(row(3), 0))
      .mockResolvedValueOnce(page(row(1), 1))
      // The next read confirms that the new ordering is stable.
      .mockResolvedValueOnce(page(row(3), 0))
      .mockResolvedValueOnce(page(row(1), 1));
    vi.stubGlobal("fetch", fetch);

    const result = await fetchAllDatasetLeaderboard(
      "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
      undefined,
      { limit: 500, offset: 0 },
    );

    expect(result?.items.map((item) => item.roundNumber)).toEqual([3, 1]);
    expect(fetch).toHaveBeenCalledTimes(6);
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

describe("fetchTaskInspection", () => {
  it("reads the task and its workspace without creating a draft", async () => {
    const fetch = vi.fn().mockImplementation((url: string) =>
      url.includes("/workspace")
        ? Promise.resolve(
            json({
              task: taskWire(),
              validity_gate: {
                nop_reward: 0,
                oracle_reward: 1,
                nop_exceptions: 0,
                oracle_exceptions: 0,
                gate_error: null,
                canary_present: true,
                schema_valid: true,
                quality_check_passed: true,
                checked_at: "2026-08-22T12:00:00Z",
                passed: true,
                outcome: "passing",
                rungs: [
                  {
                    rung: "nop",
                    status: "pass",
                    job_id: "11111111-1111-4111-8111-111111111111",
                    trial_id: null,
                  },
                  {
                    rung: "oracle",
                    status: "pass",
                    job_id: "22222222-2222-4222-8222-222222222222",
                    trial_id: null,
                  },
                  {
                    rung: "check",
                    status: "pass",
                    job_id: "33333333-3333-4333-8333-333333333333",
                    trial_id: "44444444-4444-4444-8444-444444444444",
                  },
                ],
                quality_report: {
                  trial_id: "44444444-4444-4444-8444-444444444444",
                  agent: "claude-code",
                  model: "claude-sonnet-4-6",
                  criteria: [
                    {
                      id: "taskgen_quality",
                      outcome: "pass",
                      explanation: "The task is self-contained.",
                    },
                  ],
                },
              },
              instruction: "Reconcile the ledger.",
              task_toml: '[environment]\ncpus = 2\n',
              criteria: { aggregation: "weighted_mean", criteria: [] },
              can_edit: false,
              can_run: false,
            }),
          )
        : Promise.resolve(json({ ...taskWire(), bundle_url: "https://gcs/bundle" })),
    );
    vi.stubGlobal("fetch", fetch);

    const inspection = await fetchTaskInspection(TASK_ID);
    expect(inspection.canRun).toBe(false);

    expect(fetch.mock.calls.every((call) => call[1]?.method === "GET")).toBe(true);
    expect(inspection).toMatchObject({
      id: TASK_ID,
      org: "mercor",
      instruction: "Reconcile the ledger.",
      bundleUrl: "https://gcs/bundle",
      canEdit: false,
      criteria: { aggregation: "weighted_mean", criteria: [] },
      gate: {
        outcome: "passing",
        passed: true,
        nopReward: 0,
        oracleReward: 1,
        checks: [
          { id: "schema", status: "pass" },
          { id: "canary", kind: "info" },
          { id: "nop", status: "pass", offerable: false },
          { id: "oracle", status: "pass", offerable: false },
          {
            id: "check",
            status: "pass",
            trialId: "44444444-4444-4444-8444-444444444444",
            report: {
              criteria: [
                {
                  id: "taskgen_quality",
                  outcome: "pass",
                  explanation: "The task is self-contained.",
                },
              ],
            },
          },
        ],
      },
    });
  });

  it("surfaces a null gate rather than inventing a passing one", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) =>
        url.includes("/workspace")
          ? Promise.resolve(
              json({
                task: taskWire(),
                validity_gate: null,
                instruction: "",
                task_toml: "",
                criteria: { aggregation: "all_pass", criteria: [] },
                can_edit: true,
              }),
            )
          : Promise.resolve(json({ ...taskWire(), bundle_url: null })),
      ),
    );

    const inspection = await fetchTaskInspection(TASK_ID);
    expect(inspection.gate).toBeNull();
    expect(inspection.bundleUrl).toBeNull();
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

describe("fetchTaskRuns", () => {
  function trialsPage(items: unknown[]) {
    return json({ items, total: items.length, limit: 50, offset: 0 });
  }

  it("merges the caller's API trials with the bundled corpus, keeping the source", async () => {
    vi.stubGlobal(
      "fetch",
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
            rewards: [{ dimension: "reward", value: 1, status: "scored", error: null }],
          },
        ]),
      ),
    );

    const runs = await fetchTaskRuns(TASK_ID, DIGEST);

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

  it("uses the API's retained-artifact eligibility for Analyze", async () => {
    vi.stubGlobal(
      "fetch",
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

    const runs = await fetchTaskRuns(TASK_ID, null);

    expect(runs.items.find((run) => run.source === "api")?.canAnalyze).toBe(false);
  });

  it("dedupes a trial the corpus already holds rather than listing it twice", async () => {
    // The corpus already holds this trial, so the API row is dropped and the
    // corpus row — the one with a real trajectory behind it — is kept.
    vi.stubGlobal(
      "fetch",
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

    const runs = await fetchTaskRuns(TASK_ID, DIGEST);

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
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(trialsPage([])));

    const runs = await fetchTaskRuns(UNCOVERED_TASK_ID, null);

    expect(runs.items).toEqual([]);
    expect(Object.keys(runs)).toEqual(["items"]);
  });

  it("reads a null aggregate reward as a void trial rather than a zero", async () => {
    vi.stubGlobal(
      "fetch",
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
            rewards: [
              { dimension: "reward", value: null, status: "errored", error: "boom" },
            ],
          },
        ]),
      ),
    );

    const runs = await fetchTaskRuns(UNCOVERED_TASK_ID, null);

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
