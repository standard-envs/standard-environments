import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { DERIVED_CORPUS_ID } from "@/data/dataset-client";
import * as runGroupsApi from "@/data/run-groups-client";
import { customBenchmarkSource, datasetSource } from "@/data/run-groups-client";
import type { Run, RunPage } from "@/data/runs-client";
import * as runsApi from "@/data/runs-client";
import * as identityStore from "@/lib/identity-store";

import { BenchmarkRuns } from "./benchmark-runs";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));

const BENCHMARK_ID = "5d0c1e2f-0000-4000-8000-00000000c0de";
const TRIAL_ID = "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f";

/** One finished run as the runs API returns it, with an ingested trial. */
function run(): Run {
  return {
    jobId: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
    taskId: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
    taskName: "code-review-1",
    taskVersion: null,
    org: "dev-contributor",
    dataset: null,
    agent: "codex",
    model: "gpt-5.4",
    status: "succeeded",
    cancelRequestedAt: null,
    reward: 0.5,
    costUsd: 0.36,
    lastError: null,
    failureStage: null,
    failureReason: null,
    failureRetryable: null,
    retryOfJobId: null,
    retryOfTrialId: null,
    replacedByJobId: null,
    replacedByJobStatus: null,
    submittedAt: "2026-08-27T02:15:00Z",
    startedAt: "2026-08-27T02:15:04Z",
    finishedAt: "2026-08-27T02:17:41Z",
    submittedBy: "dev-contributor",
    trialIds: [TRIAL_ID],
  };
}

const EMPTY: RunPage = { items: [], total: 0, limit: 50, offset: 0 };

/** Renders the benchmark's Runs tab for a source. */
function renderRuns(source: runGroupsApi.BenchmarkSource) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  /** Provides this test's query client to the tree under test. */
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return render(<BenchmarkRuns source={source} />, { wrapper: Wrapper });
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue({
    items: [],
    total: 0,
    limit: 50,
    offset: 0,
  });
  vi.spyOn(runsApi, "fetchActiveRuns").mockResolvedValue(EMPTY);
});

afterEach(() => {
  vi.restoreAllMocks();
});

it("lists every individual run of a custom benchmark, group children included", async () => {
  const fetchRuns = vi
    .spyOn(runsApi, "fetchRuns")
    .mockResolvedValue({ ...EMPTY, items: [run()], total: 1 });

  renderRuns(customBenchmarkSource(BENCHMARK_ID));

  await waitFor(() => expect(fetchRuns).toHaveBeenCalled());
  const query = fetchRuns.mock.calls[0]?.[0];
  expect(query).toMatchObject({ customBenchmark: BENCHMARK_ID });
  expect(query).not.toHaveProperty("grouped");
  expect(await screen.findByText("dev-contributor/code-review-1")).toBeInTheDocument();
  expect(
    screen.getAllByRole("link").some((link) => link.getAttribute("href") === `/trials/${TRIAL_ID}`),
  ).toBe(true);
  expect(runsApi.fetchActiveRuns).toHaveBeenCalledWith(
    expect.objectContaining({ customBenchmark: BENCHMARK_ID }),
    expect.anything(),
  );
});

/** A benchmark's Runs tab starts on the viewer's own runs, and widening them keeps the benchmark's scope. */
it("opens a benchmark's runs and in-progress strip on the viewer's own runs, keeping its scope", async () => {
  const fetchRuns = vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(EMPTY);
  const scope = { customBenchmark: BENCHMARK_ID };
  /** The last query each read sent. */
  const last = (spy: typeof fetchRuns) => spy.mock.calls[spy.mock.calls.length - 1]?.[0];

  renderRuns(customBenchmarkSource(BENCHMARK_ID));

  const mine = await screen.findByLabelText("Only mine");
  expect(mine).toBeChecked();
  await waitFor(() => expect(last(fetchRuns)).toMatchObject({ ...scope, submittedBy: "dev-contributor" }));
  expect(last(vi.mocked(runsApi.fetchActiveRuns))).toMatchObject({ ...scope, submittedBy: "dev-contributor" });

  await userEvent.click(mine);

  await waitFor(() => expect(last(fetchRuns)).not.toHaveProperty("submittedBy"));
  await waitFor(() => expect(last(vi.mocked(runsApi.fetchActiveRuns))).not.toHaveProperty("submittedBy"));
  expect(last(vi.mocked(runsApi.fetchActiveRuns))).toMatchObject(scope);
});

/** The Runs page is admin-only (STA-450), so a benchmark's Runs tab links to it only for an admin. */
it.each([
  ["admin", true],
  ["contributor", false],
] as const)("links a run's agent retry and replacement to the Runs page for an admin only: %s", async (role, linked) => {
  const viewer = identityStore.PRESETS[role];
  identityStore.setIdentity(viewer);
  const original = "7990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
  const replacement = "8990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
  const retried = {
    ...run(),
    submittedBy: viewer.userId,
    retryOfJobId: original,
    replacedByJobId: replacement,
    replacedByJobStatus: "failed",
  } satisfies Run;
  vi.spyOn(runsApi, "fetchRuns").mockResolvedValue({ ...EMPTY, items: [retried], total: 1 });

  renderRuns(customBenchmarkSource(BENCHMARK_ID));

  await screen.findByText("agent retry");
  expect(screen.getByText("replacement failed")).toBeInTheDocument();
  const hrefs = screen.getAllByRole("link").map((link) => link.getAttribute("href"));
  expect(hrefs.includes(`/runs?q=${original}`)).toBe(linked);
  expect(hrefs.includes(`/runs?q=${replacement}`)).toBe(linked);
});

/** The derived corpus names no benchmark, so its runs are the all-runs list only an admin may ask for (STA-450). */
it.each([
  ["admin", true],
  ["contributor", false],
] as const)("asks for the derived corpus's runs for an admin only: %s", async (role, asked) => {
  identityStore.setIdentity(identityStore.PRESETS[role]);
  const fetchRuns = vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(EMPTY);

  renderRuns(datasetSource(DERIVED_CORPUS_ID));

  if (asked) {
    await waitFor(() => expect(fetchRuns).toHaveBeenCalled());
    expect(fetchRuns.mock.calls[0]?.[0]).toMatchObject({ grouped: false });
  } else {
    await act(async () => {});
    expect(fetchRuns).not.toHaveBeenCalled();
    expect(runsApi.fetchActiveRuns).not.toHaveBeenCalled();
  }
});

it("keeps a dataset's individual runs to those outside run groups", async () => {
  const fetchRuns = vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(EMPTY);

  renderRuns(datasetSource("3ca16ac3-0000-4000-8000-000000000001"));

  await waitFor(() => expect(fetchRuns).toHaveBeenCalled());
  expect(fetchRuns.mock.calls[0]?.[0]).toMatchObject({
    dataset: "3ca16ac3-0000-4000-8000-000000000001",
    grouped: false,
  });
});
