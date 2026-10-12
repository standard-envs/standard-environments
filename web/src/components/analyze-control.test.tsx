import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import * as runGroupsApi from "@/data/run-groups-client";
import * as runsApi from "@/data/runs-client";
import * as identityStore from "@/lib/identity-store";

import { AnalyzeBenchmark, AnalyzeButton, AnalyzeControl, AnalyzeTasks } from "./analyze-control";

const GROUP_ID = "7e8f9a0b-1c2d-4e3f-8a5b-6c7d8e9f0a1b";
const TASK_A = { id: "task-a", label: "acme/review-depth" };
const TASK_B = { id: "task-b", label: "acme/voice-notes" };

afterEach(() => {
  vi.restoreAllMocks();
  identityStore.setIdentity(identityStore.getServerSnapshot());
});

/** An analysis as the client maps one, overridden per test. */
function analysis(overrides: Partial<analysesApi.Analysis> = {}): analysesApi.Analysis {
  return {
    analysisId: "d893d2a4-d46d-4ef8-9141-81295a8f8bf8",
    targetKind: "run_group",
    roundId: null,
    roundRevision: null,
    currentRevision: null,
    stale: false,
    groupId: GROUP_ID,
    jobIds: [],
    status: "ready",
    agent: null,
    error: null,
    canCancel: true,
    tokens: null,
    fileCount: 4,
    producer: "run-analysis@0.3.0",
    model: null,
    author: "Ada",
    createdAt: "2026-10-10T20:00:00Z",
    ...overrides,
  };
}

/** Render *ui* in a fresh query client, with the admin's launch switch at *refusal*. */
function renderWith(ui: ReactNode, refusal: analysesApi.LaunchRefusal | null = null) {
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
    plugin: "run-analysis",
    version: "0.3.0",
    targets: ["round", "run_group", "jobs"],
    refusal,
  });
  return render(<QueryClientProvider client={queries}>{ui}</QueryClientProvider>);
}

it("launches on one click with the target alone, and shows it running", async () => {
  const user = userEvent.setup();
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  const launch = vi
    .spyOn(analysesApi, "launchAnalysis")
    .mockResolvedValue(analysis({ status: "queued", fileCount: null }));
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} />);

  await user.click(await screen.findByRole("button", { name: "Analyze" }));

  expect(launch).toHaveBeenCalledWith({ kind: "run_group", groupId: GROUP_ID });
  expect(await screen.findByRole("link", { name: "Analyzing…" })).toHaveAttribute(
    "href",
    "/benchmarks/analyses/d893d2a4-d46d-4ef8-9141-81295a8f8bf8",
  );
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("offers Cancel while an analysis runs, and stops its run", async () => {
  const user = userEvent.setup();
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([analysis({ status: "queued" })]);
  const cancel = vi.spyOn(analysesApi, "cancelAnalysis").mockResolvedValue(analysis({ status: "queued" }));
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} />);

  await user.click(await screen.findByRole("button", { name: "Cancel" }));

  expect(cancel).toHaveBeenCalledWith("d893d2a4-d46d-4ef8-9141-81295a8f8bf8");
  expect(screen.queryByRole("button", { name: "Analyze" })).toBeNull();
});

it("shows a running analysis without Cancel to a reader who did not launch it", async () => {
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([analysis({ status: "queued", canCancel: false })]);
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} />);

  expect(await screen.findByRole("link", { name: "Analyzing…" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
});

it("hides Analyze when an admin switched it off or limited it to admins", async () => {
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  const target = { kind: "run_group", groupId: GROUP_ID } as const;
  const off = renderWith(<AnalyzeButton target={target} />, "off");
  await vi.waitFor(() => expect(analysesApi.fetchAnalysisLaunchOptions).toHaveBeenCalled());
  expect(screen.queryByRole("button", { name: "Analyze" })).toBeNull();
  off.unmount();

  renderWith(<AnalyzeButton target={target} />, "admins_only");
  await vi.waitFor(() => expect(analysesApi.fetchAnalysisLaunchOptions).toHaveBeenCalledTimes(2));
  expect(screen.queryByRole("button", { name: "Analyze" })).toBeNull();
});

it("asks the launch options again when the caller's role changes", async () => {
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  act(() => identityStore.setIdentity(identityStore.PRESETS.contributor));
  renderWith(<AnalyzeButton target={{ kind: "run_group", groupId: GROUP_ID }} />, "admins_only");
  await vi.waitFor(() => expect(analysesApi.fetchAnalysisLaunchOptions).toHaveBeenCalledTimes(1));
  expect(screen.queryByRole("button", { name: "Analyze" })).toBeNull();

  vi.mocked(analysesApi.fetchAnalysisLaunchOptions).mockResolvedValue({
    plugin: "run-analysis",
    version: "0.3.0",
    targets: ["round", "run_group", "jobs"],
    refusal: null,
  });
  act(() => identityStore.setIdentity(identityStore.PRESETS.admin));

  expect(await screen.findByRole("button", { name: "Analyze" })).toBeEnabled();
});

it("holds Analyze until an admin sets the plugin up", async () => {
  renderWith(<AnalyzeButton target={{ kind: "run_group", groupId: GROUP_ID }} />, "not_set_up");

  expect(await screen.findByRole("button", { name: "Analyze" })).toBeDisabled();
});

it("names a refused launch and its repair", async () => {
  const user = userEvent.setup();
  vi.spyOn(analysesApi, "launchAnalysis").mockRejectedValue(
    new analysesApi.AnalysisLaunchError("The analysis run could not be launched.", "launch_refused"),
  );
  renderWith(<AnalyzeButton target={{ kind: "run_group", groupId: GROUP_ID }} />);

  await user.click(await screen.findByRole("button", { name: "Analyze" }));

  expect(await screen.findByRole("alert")).toHaveTextContent(
    "The analysis run could not be launched. An admin can check how it runs in Settings → Plugins.",
  );
});

it("keeps the last report one click away after a newer launch failed or was cancelled", async () => {
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([
    analysis({ analysisId: "a54bc2f5-1ef9-40e1-a624-c28103fb2c87", status: "cancelled" }),
    analysis({ analysisId: "179903d5-2ce0-48b3-a5c6-ba039bd1941c" }),
  ]);
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} />);

  expect(await screen.findByRole("link", { name: "Analysis cancelled" })).toHaveAttribute(
    "href",
    "/benchmarks/analyses/a54bc2f5-1ef9-40e1-a624-c28103fb2c87",
  );
  expect(screen.getByRole("link", { name: "View analysis" })).toHaveAttribute(
    "href",
    "/benchmarks/analyses/179903d5-2ce0-48b3-a5c6-ba039bd1941c",
  );
  expect(await screen.findByRole("button", { name: "Analyze" })).toBeEnabled();
});

it("analyzes each selected task's newest finished run and names the ones left out", async () => {
  const user = userEvent.setup();
  const runs = vi.spyOn(runsApi, "fetchRuns").mockImplementation(async (query) => ({
    items:
      query?.taskId === "task-a"
        ? ([{ jobId: "job-finished", status: "failed", trialIds: [] }] as unknown as runsApi.Run[])
        : [],
    total: 0,
    limit: 1,
    offset: 0,
  }));
  const launch = vi.spyOn(analysesApi, "launchAnalysis").mockResolvedValue(analysis({ status: "queued" }));
  renderWith(<AnalyzeTasks tasks={[TASK_A, TASK_B]} />);

  await user.click(await screen.findByRole("button", { name: "Analyze 2 selected" }));

  expect(await screen.findByRole("status")).toHaveTextContent("Left out, no finished run of yours: acme/voice-notes.");
  expect(runs).toHaveBeenCalledWith(
    expect.objectContaining({ taskId: "task-a", status: runsApi.FINISHED_RUN_STATUSES }),
  );
  expect(launch).toHaveBeenCalledWith({ kind: "jobs", jobIds: ["job-finished"] });
  expect(await screen.findByRole("link", { name: "Launched analysis" })).toBeInTheDocument();
});

it("passes over a run cancelled before it ran to the task's newest one with trials", async () => {
  const user = userEvent.setup();
  vi.spyOn(runsApi, "fetchRuns").mockResolvedValue({
    items: [
      { jobId: "job-cancelled", status: "cancelled", trialIds: [] },
      { jobId: "job-ran", status: "succeeded", trialIds: ["t1"] },
    ] as unknown as runsApi.Run[],
    total: 2,
    limit: 20,
    offset: 0,
  });
  const launch = vi.spyOn(analysesApi, "launchAnalysis").mockResolvedValue(analysis({ status: "queued" }));
  renderWith(<AnalyzeTasks tasks={[TASK_A]} />);

  await user.click(await screen.findByRole("button", { name: "Analyze 1 selected" }));

  await vi.waitFor(() => expect(launch).toHaveBeenCalledWith({ kind: "jobs", jobIds: ["job-ran"] }));
});

it("analyzes every selected task, past the old 200 limit", async () => {
  const user = userEvent.setup();
  vi.spyOn(runsApi, "fetchRuns").mockImplementation(async (query) => ({
    items: [{ jobId: `job-${query?.taskId}`, status: "succeeded", trialIds: ["t1"] }] as unknown as runsApi.Run[],
    total: 1,
    limit: 1,
    offset: 0,
  }));
  const launch = vi.spyOn(analysesApi, "launchAnalysis").mockResolvedValue(analysis({ status: "queued" }));
  const tasks = Array.from({ length: 201 }, (_, index) => ({ id: `task-${index}`, label: `acme/t${index}` }));
  renderWith(<AnalyzeTasks tasks={tasks} />);

  await user.click(await screen.findByRole("button", { name: "Analyze 201 selected" }));

  await vi.waitFor(() => expect(launch).toHaveBeenCalled());
  const [target] = launch.mock.calls[0];
  expect(target.kind === "jobs" && target.jobIds.length).toBe(201);
});

it("looks up a large selection's runs at most eight at a time", async () => {
  const user = userEvent.setup();
  let open = 0;
  let most = 0;
  vi.spyOn(runsApi, "fetchRuns").mockImplementation(async (query) => {
    open += 1;
    most = Math.max(most, open);
    await new Promise((resolve) => setTimeout(resolve, 1));
    open -= 1;
    return {
      items: [{ jobId: `job-${query?.taskId}`, status: "succeeded", trialIds: ["t1"] }] as unknown as runsApi.Run[],
      total: 1,
      limit: 1,
      offset: 0,
    };
  });
  const launch = vi.spyOn(analysesApi, "launchAnalysis").mockResolvedValue(analysis({ status: "queued" }));
  const tasks = Array.from({ length: 40 }, (_, index) => ({ id: `task-${index}`, label: `acme/t${index}` }));
  renderWith(<AnalyzeTasks tasks={tasks} />);

  await user.click(await screen.findByRole("button", { name: "Analyze 40 selected" }));

  await vi.waitFor(() => expect(launch).toHaveBeenCalled());
  const [target] = launch.mock.calls[0];
  expect(target.kind === "jobs" && target.jobIds).toEqual(tasks.map((task) => `job-${task.id}`));
  expect(most).toBe(8);
});

it("analyzes a benchmark's newest run group even while some of its runs still go", async () => {
  const user = userEvent.setup();
  vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue({
    items: [{ groupId: GROUP_ID, children: [{ status: "running" }, { status: "failed" }] }] as unknown as runGroupsApi.RunGroup[],
    total: 1,
    limit: 1,
    offset: 0,
  });
  const launch = vi.spyOn(analysesApi, "launchAnalysis").mockResolvedValue(analysis({ status: "queued" }));
  renderWith(<AnalyzeBenchmark benchmarkId="bench-1" />);

  await user.click(await screen.findByRole("button", { name: "Analyze latest run" }));

  await vi.waitFor(() => expect(launch).toHaveBeenCalledWith({ kind: "run_group", groupId: GROUP_ID }));
});

it("gives the next analysis its own Cancel after an earlier one was cancelled", async () => {
  const user = userEvent.setup();
  const first = analysis({ analysisId: "a54bc2f5-1ef9-40e1-a624-c28103fb2c87", status: "queued" });
  const second = analysis({ analysisId: "179903d5-2ce0-48b3-a5c6-ba039bd1941c", status: "queued" });
  const list = vi
    .spyOn(analysesApi, "fetchAnalyses")
    .mockResolvedValueOnce([first])
    .mockResolvedValue([second, { ...first, status: "cancelled" }]);
  vi.spyOn(analysesApi, "cancelAnalysis").mockResolvedValue(first);
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} />);

  await user.click(await screen.findByRole("button", { name: "Cancel" }));
  await vi.waitFor(() => expect(list).toHaveBeenCalledTimes(2));

  expect(await screen.findByRole("link", { name: "Analyzing…" })).toHaveAttribute(
    "href",
    "/benchmarks/analyses/179903d5-2ce0-48b3-a5c6-ba039bd1941c",
  );
  expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
});
