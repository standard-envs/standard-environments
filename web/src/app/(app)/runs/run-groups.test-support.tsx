import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";

import { datasetSource, type BenchmarkSource } from "@/data/run-groups-client";
import { RunGroupsTable } from "./run-groups-table";

export const DATASET_ID = "3ca16ac3-0000-4000-8000-000000000001";
export const GROUP_ID = "63e9790c-66c5-489b-90de-09fe18ed07fa";

/** One run-group record as the list endpoint returns it. */
export function groupWire(overrides: Readonly<Record<string, unknown>> = {}) {
  return {
    group_id: GROUP_ID,
    dataset_id: DATASET_ID,
    dataset_manifest_digest: `sha256:${"a".repeat(64)}`,
    task_set_digest: `sha256:${"b".repeat(64)}`,
    comparison_fingerprint: null,
    selected_task_count: 3,
    total_task_count: null,
    target_count: 2,
    n_attempts: 4,
    planned_trial_count: 24,
    submitted_by: "dev-contributor",
    created_at: "2026-08-31T15:00:00Z",
    environment: "gcpbatch",
    trial_data_visible: true,
    root_error: null,
    targets: [
      { harness: "grok-build", model_name: "openrouter/acme/model" },
      { harness: "deerflow", model_name: "openrouter/acme/other" },
    ],
    children: [
      {
        task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
        task_name: "acme/fix-login",
        job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
        current_job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
        status: "pending",
        error: null,
      },
      {
        task_id: "238920ac-ccea-4887-b7f7-d8e53cd0d2f3",
        task_name: "acme/add-cache",
        job_id: "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
        current_job_id: "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
        status: "running",
        error: null,
      },
      {
        task_id: "338920ac-ccea-4887-b7f7-d8e53cd0d2f3",
        task_name: "acme/parse-csv",
        job_id: "5990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
        current_job_id: "5990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
        status: "succeeded",
        error: null,
      },
    ],
    progress: {
      queued_count: 1,
      running_count: 1,
      terminal_count: 1,
      succeeded_count: 1,
      failed_count: 0,
      cancelled_count: 0,
    },
    attempts: {
      complete_count: 4,
      scored_count: 2,
      void_count: 1,
      unscored_count: 1,
      total_count: 24,
    },
    elapsed_seconds: 120,
    cost_usd: 1.25,
    harbor_aggregates: [],
    ...overrides,
  };
}

/** Builds the paged list response used by run-group table tests. */
export function pageOf(
  groups: readonly ReturnType<typeof groupWire>[],
  total = groups.length,
  offset = 0,
  limit = 50,
) {
  return new Response(
    JSON.stringify({ items: groups, total, limit, offset }),
    { status: 200, headers: { "content-type": "application/json" } },
  );
}

/** Renders the run-group table with a query client and returns that client. */
export function renderTable(
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  }),
  initialGroupId?: string,
  source: BenchmarkSource = datasetSource(DATASET_ID),
) {
  render(
    <QueryClientProvider client={queryClient}>
      <RunGroupsTable
        devUserId="dev-contributor"
        source={source}
        initialGroupId={initialGroupId}
      />
    </QueryClientProvider>,
  );
  return queryClient;
}

