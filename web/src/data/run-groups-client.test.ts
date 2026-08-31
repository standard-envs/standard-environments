import { afterEach, expect, it, vi } from "vitest";

import { fetchRunGroups } from "./run-groups-client";

const GROUP_ID = "63e9790c-66c5-489b-90de-09fe18ed07fa";
const DATASET_ID = "3ca16ac3-0000-4000-8000-000000000001";
const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const JOB_ID = "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";

afterEach(() => vi.unstubAllGlobals());

it("reads one benchmark run-group page through the principal boundary", async () => {
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(
      JSON.stringify({
        items: [
          {
            group_id: GROUP_ID,
            dataset_id: DATASET_ID,
            dataset_manifest_digest: `sha256:${"a".repeat(64)}`,
            task_set_digest: `sha256:${"b".repeat(64)}`,
            selected_task_count: 1,
            target_count: 1,
            n_attempts: 4,
            planned_trial_count: 4,
            submitted_by: "dev-contributor",
            created_at: "2026-08-31T15:00:00Z",
            environment: "gcpbatch",
            targets: [{ harness: "grok-build", model_name: "openrouter/acme/model" }],
            children: [{ task_id: TASK_ID, job_id: JOB_ID, status: "running" }],
            progress: {
              queued_count: 0,
              running_count: 1,
              terminal_count: 0,
              succeeded_count: 0,
              failed_count: 0,
              cancelled_count: 0,
            },
          },
        ],
        total: 1,
        limit: 25,
        offset: 0,
      }),
      { status: 200, headers: { "content-type": "application/json" } },
    ),
  );
  vi.stubGlobal("fetch", fetchMock);

  const page = await fetchRunGroups("dev-contributor", DATASET_ID, {
    limit: 25,
  });

  expect(String(fetchMock.mock.calls[0]?.[0])).toContain(
    `/run-groups?dataset_id=${DATASET_ID}&limit=25&offset=0`,
  );
  expect(fetchMock.mock.calls[0]?.[1]).toMatchObject({
    headers: { "X-Dev-User": "dev-contributor" },
  });
  expect(page.items[0]).toMatchObject({
    groupId: GROUP_ID,
    selectedTaskCount: 1,
    plannedTrialCount: 4,
    environment: "gcpbatch",
    targets: [{ harness: "grok-build", modelName: "openrouter/acme/model" }],
    children: [{ taskId: TASK_ID, jobId: JOB_ID, status: "running" }],
    progress: { runningCount: 1, terminalCount: 0 },
  });
});
