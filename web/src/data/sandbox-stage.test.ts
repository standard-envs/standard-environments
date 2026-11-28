import { afterEach, describe, expect, it, vi } from "vitest";

import { fetchJob } from "./client";
import { datasetSource, fetchRunGroups } from "./run-groups-client";
import { fetchRuns } from "./runs-client";

const JOB_ID = "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";

/** Parse a served row through each client that shares the stage wire. */
async function readStage(client: string, stage: unknown) {
  const job = {
    job_id: JOB_ID,
    status: "pending",
    submitted_at: "2026-10-01T12:00:00Z",
    kind: "harbor_run",
    stage,
  };
  const group = {
    group_id: "63e9790c-66c5-489b-90de-09fe18ed07fa",
    dataset_id: "3ca16ac3-0000-4000-8000-000000000001",
    dataset_manifest_digest: `sha256:${"a".repeat(64)}`,
    task_set_digest: `sha256:${"b".repeat(64)}`,
    comparison_fingerprint: null,
    selected_task_count: 1,
    total_task_count: null,
    target_count: 1,
    n_attempts: 1,
    planned_trial_count: 1,
    // Same note as `synced` in campaign-board.test.tsx: #2871's client needs this flag.
    trial_data_visible: true,
    submitted_by: "dev-contributor",
    created_at: "2026-10-01T12:00:00Z",
    environment: "gcpbatch",
    targets: [{ harness: "nop", model_name: null }],
    children: [{ task_id: TASK_ID, job_id: JOB_ID, status: "pending", stage }],
    progress: {
      queued_count: 1, running_count: 0, terminal_count: 0,
      succeeded_count: 0, failed_count: 0, cancelled_count: 0,
    },
    attempts: {
      complete_count: 0, scored_count: 0, void_count: 0,
      unscored_count: 0, total_count: 1,
    },
    elapsed_seconds: null,
    cost_usd: null,
    harbor_aggregates: [],
  };
  const page = { items: [client === "groups" ? group : job], total: 1, limit: 50, offset: 0 };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
    new Response(JSON.stringify(client === "jobs" ? job : page), {
      headers: { "content-type": "application/json" },
    }),
  ));
  if (client === "jobs") return (await fetchJob(JOB_ID)).stage;
  if (client === "groups") return (await fetchRunGroups(datasetSource("3ca16ac3-0000-4000-8000-000000000001"))).items[0].children[0].stage;
  return (await fetchRuns())?.items[0].stage;
}

afterEach(() => vi.unstubAllGlobals());

describe.each(["jobs", "groups", "runs"])("%s stage compatibility", (client) => {
  it("keeps a row readable when the API adds an unknown stage", async () => {
    await expect(readStage(client, "future_runner_stage")).resolves.toBeNull();
  });

  it.each(["checking_images", "preparing_runner", "grading"])("preserves %s", async (stage) => {
    await expect(readStage(client, stage)).resolves.toBe(stage);
  });

  it.each([42, true, { phase: "runner" }])("rejects malformed stage %j", async (stage) => {
    await expect(readStage(client, stage)).rejects.toThrow();
  });
});
