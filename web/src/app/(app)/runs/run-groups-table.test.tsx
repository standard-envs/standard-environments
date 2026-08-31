import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { RunGroupsTable } from "./run-groups-table";

const DATASET_ID = "3ca16ac3-0000-4000-8000-000000000001";

afterEach(() => vi.unstubAllGlobals());

it("renders one durable group row with rounds and exact progress", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          items: [
            {
              group_id: "63e9790c-66c5-489b-90de-09fe18ed07fa",
              dataset_id: DATASET_ID,
              dataset_manifest_digest: `sha256:${"a".repeat(64)}`,
              task_set_digest: `sha256:${"b".repeat(64)}`,
              selected_task_count: 3,
              target_count: 2,
              n_attempts: 4,
              planned_trial_count: 24,
              submitted_by: "dev-contributor",
              created_at: "2026-08-31T15:00:00Z",
              environment: "gcpbatch",
              targets: [
                { harness: "grok-build", model_name: "openrouter/acme/model" },
                { harness: "deerflow", model_name: "openrouter/acme/other" },
              ],
              children: [
                {
                  task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
                  job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                  status: "pending",
                },
                {
                  task_id: "238920ac-ccea-4887-b7f7-d8e53cd0d2f3",
                  job_id: "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                  status: "running",
                },
                {
                  task_id: "338920ac-ccea-4887-b7f7-d8e53cd0d2f3",
                  job_id: "5990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
                  status: "succeeded",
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
            },
          ],
          total: 51,
          limit: 50,
          offset: 0,
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    ),
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  render(
    <QueryClientProvider client={queryClient}>
      <RunGroupsTable devUserId="dev-contributor" datasetId={DATASET_ID} />
    </QueryClientProvider>,
  );

  expect(await screen.findByText("grok-build")).toBeInTheDocument();
  expect(screen.getByText("openrouter/acme/model")).toBeInTheDocument();
  expect(screen.getByText("deerflow")).toBeInTheDocument();
  expect(screen.getByText("openrouter/acme/other")).toBeInTheDocument();
  expect(screen.getByText("1 of 3 tasks terminal")).toBeInTheDocument();
  expect(screen.getByText("4 rounds · pass@4 enabled")).toBeInTheDocument();
  expect(screen.getByText("24 planned trials")).toBeInTheDocument();
  expect(screen.getByText("dev-contributor")).toBeInTheDocument();
  expect(screen.getByText("1 queued")).toBeInTheDocument();
  expect(screen.getByText("1 running")).toBeInTheDocument();
  expect(screen.getByText("1 succeeded")).toBeInTheDocument();
  expect(screen.getByText("1–1 of 51")).toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  await waitFor(() =>
    expect(vi.mocked(fetch).mock.calls.at(-1)?.[0]).toContain("offset=50"),
  );
});
