import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { RunGroupsTable } from "./run-groups-table";

const DATASET_ID = "3ca16ac3-0000-4000-8000-000000000001";
const GROUP_ID = "63e9790c-66c5-489b-90de-09fe18ed07fa";

function groupWire(overrides: Readonly<Record<string, unknown>> = {}) {
  return {
    group_id: GROUP_ID,
    dataset_id: DATASET_ID,
    dataset_manifest_digest: `sha256:${"a".repeat(64)}`,
    task_set_digest: `sha256:${"b".repeat(64)}`,
    selected_task_count: 3,
    total_task_count: null,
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

function pageResponse(group: ReturnType<typeof groupWire>, total = 1) {
  return new Response(
    JSON.stringify({ items: [group], total, limit: 50, offset: 0 }),
    { status: 200, headers: { "content-type": "application/json" } },
  );
}

function renderTable(
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  }),
) {
  render(
    <QueryClientProvider client={queryClient}>
      <RunGroupsTable devUserId="dev-contributor" datasetId={DATASET_ID} />
    </QueryClientProvider>,
  );
  return queryClient;
}

afterEach(() => vi.unstubAllGlobals());

it("renders partial evidence without treating provisional Harbor metrics as authoritative", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(pageResponse(groupWire(), 51)));
  renderTable();

  expect(await screen.findByText("grok-build")).toBeInTheDocument();
  expect(screen.getByText("openrouter/acme/model")).toBeInTheDocument();
  expect(screen.getByText("deerflow")).toBeInTheDocument();
  expect(screen.getByText("1 of 3 tasks terminal")).toBeInTheDocument();
  expect(screen.getByText("4 rounds · pass@4 enabled")).toBeInTheDocument();
  expect(screen.getByText("24 planned trials")).toBeInTheDocument();
  expect(screen.getByText("1 queued")).toBeInTheDocument();
  expect(screen.getByText("1 running")).toBeInTheDocument();
  expect(screen.getByText("1–1 of 51")).toBeInTheDocument();

  fireEvent.click(screen.getByText("63e9790c"));
  expect(
    screen.getByText("3 selected tasks · historical total not retained"),
  ).toBeInTheDocument();
  expect(screen.getByText("4 of 24 attempts complete")).toBeInTheDocument();
  expect(screen.getByText("2 scored")).toBeInTheDocument();
  expect(screen.getByText("1 void")).toBeInTheDocument();
  expect(screen.getByText("1 unscored")).toBeInTheDocument();
  expect(screen.getByText("2m elapsed")).toBeInTheDocument();
  expect(screen.getByText("$1.25 retained cost")).toBeInTheDocument();
  expect(
    screen.getByText("Harbor metrics available when every task is terminal"),
  ).toBeInTheDocument();
  expect(screen.queryByText(/reward 0.375/)).not.toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  await waitFor(() =>
    expect(vi.mocked(fetch).mock.calls.at(-1)?.[0]).toContain("offset=50"),
  );
});

it("exposes retained Harbor metrics only for a terminal group", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      pageResponse(
        groupWire({
          total_task_count: 3,
          children: [
            {
              task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
              job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
              status: "succeeded",
            },
            {
              task_id: "238920ac-ccea-4887-b7f7-d8e53cd0d2f3",
              job_id: "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
              status: "failed",
            },
            {
              task_id: "338920ac-ccea-4887-b7f7-d8e53cd0d2f3",
              job_id: "5990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
              status: "cancelled",
            },
          ],
          progress: {
            queued_count: 0,
            running_count: 0,
            terminal_count: 3,
            succeeded_count: 1,
            failed_count: 1,
            cancelled_count: 1,
          },
          harbor_aggregates: [
            {
              task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
              job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
              eval_name: "grok-build__benchmark",
              metrics: [{ reward: 0.375, accuracy: 0.5 }],
              pass_at_k: { "1": 0.625, "4": 0.875 },
            },
            {
              task_id: "238920ac-ccea-4887-b7f7-d8e53cd0d2f3",
              job_id: "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
              eval_name: "deerflow__benchmark",
              metrics: [{ reward: 0.25 }],
              pass_at_k: { "4": 0.5 },
            },
          ],
        }),
      ),
    ),
  );
  renderTable();

  fireEvent.click(await screen.findByText("63e9790c"));
  expect(screen.getByText("3 of 3 selected tasks")).toBeInTheDocument();
  expect(screen.getByText("reward 0.375")).toBeInTheDocument();
  expect(screen.getByText("accuracy 0.5")).toBeInTheDocument();
  expect(screen.getByText("pass@1 0.625")).toBeInTheDocument();
  expect(screen.getByText("pass@4 0.875")).toBeInTheDocument();
  expect(
    screen.getByLabelText(
      "Harbor aggregate for task 138920ac, eval grok-build__benchmark, job 3990fc52",
    ),
  ).toBeInTheDocument();
  expect(
    screen.getByLabelText(
      "Harbor aggregate for task 238920ac, eval deerflow__benchmark, job 4990fc52",
    ),
  ).toBeInTheDocument();
  expect(screen.getByText("reward 0.25")).toBeInTheDocument();
  expect(screen.getByText("pass@4 0.5")).toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "Cancel group" }),
  ).not.toBeInTheDocument();
});

it("cancels a nonterminal group, disables the action, and refreshes group state", async () => {
  let resolveCancellation!: (response: Response) => void;
  const cancellation = new Promise<Response>((resolve) => {
    resolveCancellation = resolve;
  });
  const fetchMock = vi.fn((_: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") return cancellation;
    return Promise.resolve(pageResponse(groupWire()));
  });
  vi.stubGlobal("fetch", fetchMock);
  const queryClient = renderTable();
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");

  fireEvent.click(await screen.findByText("63e9790c"));
  const cancel = screen.getByRole("button", { name: "Cancel group" });
  fireEvent.click(cancel);

  expect(
    await screen.findByRole("button", { name: "Cancelling…" }),
  ).toBeDisabled();
  expect(fetchMock).toHaveBeenCalledWith(
    `http://localhost:8000/run-groups/${GROUP_ID}/cancel`,
    { method: "POST", headers: { "X-Dev-User": "dev-contributor" } },
  );

  resolveCancellation(
    new Response(JSON.stringify(groupWire()), {
      status: 202,
      headers: { "content-type": "application/json" },
    }),
  );
  await waitFor(() => {
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["run-group", "dev-contributor", GROUP_ID],
      exact: true,
    });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["run-groups", "dev-contributor", DATASET_ID],
    });
  });
});
