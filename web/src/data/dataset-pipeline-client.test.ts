import { afterEach, describe, expect, it, vi } from "vitest";

import {
  cancelDatasetPipelineRun,
  DatasetPipelineRequestError,
  fetchDatasetPipelineDefinitions,
  fetchDatasetPipelineRuns,
  startDatasetPipelineRun,
  syncDatasetPipelineCatalog,
} from "./dataset-pipeline-client";
import { apiUrl } from "./test-support";

const DEFINITION_ID = "e9700fb9-eac2-54d4-ab34-377a8e744186";
const RUN_ID = "4f9d918b-f8bc-41ec-b068-0d0924275d5a";

function response(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  } as Response;
}

function definitionWire(overrides: Record<string, unknown> = {}) {
  return {
    definition_id: DEFINITION_ID,
    catalog_dataset_id: "agencybench",
    manifest_path: "agencybench/tasks/dataset.toml",
    source_id: "agencybench/source",
    source_revision: "a".repeat(40),
    family: "agencybench",
    readiness: "runnable",
    task_count: 14,
    adapter_name: "archipelago-to-harbor",
    adapter_version: `plugin@${"b".repeat(40)}`,
    mapping_digest: `sha256:${"c".repeat(64)}`,
    catalog_digest: `sha256:${"e".repeat(64)}`,
    blocked_reasons: [],
    active: true,
    observed_at: "2026-08-26T12:00:00Z",
    ...overrides,
  };
}

function runWire(overrides: Record<string, unknown> = {}) {
  return {
    run_id: RUN_ID,
    definition_id: DEFINITION_ID,
    workflow_id: `dataset-publish-${RUN_ID}`,
    status: "running",
    stage: "curate",
    requested_by: "dev-admin",
    force_add: false,
    conversion_identity: `sha256:${"1".repeat(64)}`,
    manifest_digest: null,
    publication_dataset_id: null,
    task_total: null,
    failure_total: null,
    logical_bytes: null,
    unique_bytes: null,
    dedup_ratio: null,
    walk_seconds: null,
    upload_seconds: null,
    replay_verified: null,
    error_code: null,
    created_at: "2026-08-26T12:00:00Z",
    started_at: "2026-08-26T12:00:01Z",
    finished_at: null,
    ...overrides,
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("dataset pipeline client", () => {
  it("maps definition pages and sends the development identity", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response({ items: [definitionWire()], total: 1, limit: 50, offset: 0 }),
      ),
    );

    const page = await fetchDatasetPipelineDefinitions({
      limit: 50,
      offset: 0,
    });

    expect(page.items[0]).toMatchObject({
      definitionId: DEFINITION_ID,
      catalogDatasetId: "agencybench",
      taskCount: 14,
      blockedReasons: [],
    });
    expect(fetch).toHaveBeenCalledWith(
      apiUrl("/dataset-pipelines?limit=50&offset=0"),
      expect.objectContaining({ method: "GET" }),
    );
  });

  it("preserves zero-valued run metrics", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response({
          items: [
            runWire({
              force_add: true,
              task_total: 0,
              failure_total: 0,
              logical_bytes: 0,
              unique_bytes: 0,
              dedup_ratio: 0,
              walk_seconds: 0,
              upload_seconds: 0,
            }),
          ],
          total: 1,
          limit: 25,
          offset: 0,
        }),
      ),
    );

    const page = await fetchDatasetPipelineRuns({
      limit: 25,
      offset: 0,
    });

    expect(page.items[0]).toMatchObject({
      forceAdd: true,
      taskTotal: 0,
      failureTotal: 0,
      logicalBytes: 0,
      uniqueBytes: 0,
      dedupRatio: 0,
      walkSeconds: 0,
      uploadSeconds: 0,
    });
  });

  it("parses a run at every stage the server stores", async () => {
    // The server's list is DATASET_PIPELINE_STAGES in ge_api/db/tables/dataset_pipelines.py.
    const stages = [
      "queued",
      "prepare",
      "convert",
      "curate",
      "classify",
      "publish",
      "verify",
      "replay",
      "cleanup",
      "complete",
    ];
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response({
          items: stages.map((stage) => runWire({ stage, status: "failed" })),
          total: stages.length,
          limit: 25,
          offset: 0,
        }),
      ),
    );

    const page = await fetchDatasetPipelineRuns({ limit: 25, offset: 0 });

    expect(page.items.map((run) => run.stage)).toEqual(stages);
  });

  it("maps a failed run's error detail and tolerates its absence", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response({
          items: [
            runWire({
              error_code: "output_inventory:limit_exceeded",
              error_detail: "task ale/big exceeds max_task_bytes (9 bytes > 8)",
            }),
            runWire(),
          ],
          total: 2,
          limit: 25,
          offset: 0,
        }),
      ),
    );

    const page = await fetchDatasetPipelineRuns({ limit: 25, offset: 0 });

    expect(page.items[0].errorDetail).toBe(
      "task ale/big exceeds max_task_bytes (9 bytes > 8)",
    );
    expect(page.items[1].errorDetail).toBeNull();
  });

  it("posts sync, start, and cancel to their exact routes", async () => {
    const request = vi
      .fn()
      .mockResolvedValueOnce(
        response({
          active: 76,
          blocked: 8,
          catalog_digest: `sha256:${"b".repeat(64)}`,
        }),
      )
      .mockResolvedValueOnce(response(runWire({ status: "queued", stage: "queued" })))
      .mockResolvedValueOnce(response(runWire({ status: "cancel_requested" })));
    vi.stubGlobal("fetch", request);

    const sync = await syncDatasetPipelineCatalog();
    const started = await startDatasetPipelineRun(DEFINITION_ID);
    const cancelled = await cancelDatasetPipelineRun(RUN_ID);

    expect(sync).toEqual({
      active: 76,
      blocked: 8,
      catalogDigest: `sha256:${"b".repeat(64)}`,
    });
    expect(started.status).toBe("queued");
    expect(cancelled.status).toBe("cancel_requested");
    expect(request.mock.calls.map(([url]) => url)).toEqual([
      apiUrl("/dataset-pipelines/sync"),
      apiUrl(`/dataset-pipelines/${DEFINITION_ID}/runs`),
      apiUrl(`/dataset-pipelines/runs/${RUN_ID}/cancel`),
    ]);
    for (const [, init] of request.mock.calls) {
      expect(init).toMatchObject({ method: "POST" });
    }
  });

  it("keeps stable structured error data without exposing free-form detail", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response(
          {
            detail: {
              code: "pipeline_blocked",
              reasons: ["catalog_readiness:blocked"],
              detail: "/home/operator/private/catalog",
            },
          },
          409,
        ),
      ),
    );

    const caught = await cancelDatasetPipelineRun(RUN_ID).catch(
      (error: unknown) => error,
    );

    expect(caught).toBeInstanceOf(DatasetPipelineRequestError);
    expect(caught).toMatchObject({
      status: 409,
      code: "pipeline_blocked",
      reasons: ["catalog_readiness:blocked"],
      message: "catalog_readiness:blocked",
    });
    expect((caught as Error).message).not.toContain("/home/operator");
  });

  it("rejects malformed wire responses at the client boundary", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response({
          items: [definitionWire({ task_count: -1 })],
          total: 1,
          limit: 50,
          offset: 0,
        }),
      ),
    );

    await expect(
      fetchDatasetPipelineDefinitions({ limit: 50, offset: 0 }),
    ).rejects.toMatchObject({ name: "ZodError" });
  });
});
