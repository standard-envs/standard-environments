import { afterEach, describe, expect, it, vi } from "vitest";

import {
  cancelDatasetPipelineRun,
  DatasetPipelineRequestError,
  fetchDatasetPipelineDefinitions,
  fetchDatasetPipelineRuns,
  startDatasetPipelineRun,
  syncDatasetPipelineCatalog,
} from "./dataset-pipeline-client";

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
    catalog_commit: "d".repeat(40),
    catalog_digest: `sha256:${"e".repeat(64)}`,
    plugin_commit: "f".repeat(40),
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

    const page = await fetchDatasetPipelineDefinitions("dev-admin", {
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
      "http://localhost:8000/dataset-pipelines?limit=50&offset=0",
      expect.objectContaining({
        method: "GET",
        headers: { "X-Dev-User": "dev-admin" },
      }),
    );
  });

  it("preserves zero-valued run metrics", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response({
          items: [
            runWire({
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

    const page = await fetchDatasetPipelineRuns("dev-admin", {
      limit: 25,
      offset: 0,
    });

    expect(page.items[0]).toMatchObject({
      taskTotal: 0,
      failureTotal: 0,
      logicalBytes: 0,
      uniqueBytes: 0,
      dedupRatio: 0,
      walkSeconds: 0,
      uploadSeconds: 0,
    });
  });

  it("posts sync, start, and cancel to their exact routes", async () => {
    const request = vi
      .fn()
      .mockResolvedValueOnce(
        response({
          active: 76,
          blocked: 8,
          catalog_commit: "a".repeat(40),
          catalog_digest: `sha256:${"b".repeat(64)}`,
          plugin_commit: "c".repeat(40),
        }),
      )
      .mockResolvedValueOnce(response(runWire({ status: "queued", stage: "queued" })))
      .mockResolvedValueOnce(response(runWire({ status: "cancel_requested" })));
    vi.stubGlobal("fetch", request);

    const sync = await syncDatasetPipelineCatalog("dev-admin");
    const started = await startDatasetPipelineRun(DEFINITION_ID, "dev-admin");
    const cancelled = await cancelDatasetPipelineRun(RUN_ID, "dev-admin");

    expect(sync).toMatchObject({ active: 76, blocked: 8 });
    expect(started.status).toBe("queued");
    expect(cancelled.status).toBe("cancel_requested");
    expect(request.mock.calls.map(([url]) => url)).toEqual([
      "http://localhost:8000/dataset-pipelines/sync",
      `http://localhost:8000/dataset-pipelines/${DEFINITION_ID}/runs`,
      `http://localhost:8000/dataset-pipelines/runs/${RUN_ID}/cancel`,
    ]);
    for (const [, init] of request.mock.calls) {
      expect(init).toMatchObject({
        method: "POST",
        headers: { "X-Dev-User": "dev-admin" },
      });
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
              reasons: ["resource_limit:max_tasks:25000"],
              detail: "/home/operator/private/catalog",
            },
          },
          409,
        ),
      ),
    );

    const caught = await cancelDatasetPipelineRun(RUN_ID, "dev-admin").catch(
      (error: unknown) => error,
    );

    expect(caught).toBeInstanceOf(DatasetPipelineRequestError);
    expect(caught).toMatchObject({
      status: 409,
      code: "pipeline_blocked",
      reasons: ["resource_limit:max_tasks:25000"],
      message: "resource_limit:max_tasks:25000",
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
      fetchDatasetPipelineDefinitions("dev-admin", { limit: 50, offset: 0 }),
    ).rejects.toMatchObject({ name: "ZodError" });
  });
});
