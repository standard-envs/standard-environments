import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import * as client from "@/data/client";
import * as runGroupsApi from "@/data/run-groups-client";
import * as runsApi from "@/data/runs-client";

import { AnalyzeBenchmark, AnalyzeButton, AnalyzeControl, AnalyzeTasks } from "./analyze-control";

const GROUP_ID = "7e8f9a0b-1c2d-4e3f-8a5b-6c7d8e9f0a1b";

afterEach(() => vi.restoreAllMocks());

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
    jobId: null,
    agent: null,
    error: null,
    fileCount: 4,
    producer: "run-analysis@0.3.0",
    model: null,
    author: "Ada",
    createdAt: "2026-10-10T20:00:00Z",
    ...overrides,
  };
}

/** One runnable credential the roster offers a harness. */
function CHOICE(credentialId: string, label: string) {
  return { credentialId, label, kind: "api_key", source: "user", preferred: false };
}

/** Render *ui* in a fresh query client, with the plugin runnable on Claude Code. */
function renderWith(ui: ReactNode) {
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
    agents: ["claude-code", "codex"],
    pluginVersion: "0.3.0",
    runnable: true,
    blockedReason: null,
  });
  vi.spyOn(runGroupsApi, "fetchRunGroupRetryState").mockResolvedValue({
    pendingCount: 0,
  } as runGroupsApi.RunGroupOperatorRetryState);
  vi.spyOn(client, "fetchAgentVerdicts").mockResolvedValue({
    verdicts: [
      { name: "claude-code", state: "available", credentialKinds: [], credentialChoices: [CHOICE("cred-ant", "Anthropic key")] },
      { name: "codex", state: "available", credentialKinds: [], credentialChoices: [CHOICE("cred-oai", "OpenAI key")] },
    ] as unknown as Awaited<ReturnType<typeof client.fetchAgentVerdicts>>["verdicts"],
    unreadable: [],
  });
  return render(<QueryClientProvider client={queries}>{ui}</QueryClientProvider>);
}

it("shows a running analysis and holds the button until it ends", async () => {
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([
    analysis({ status: "queued", agent: "claude-code" }),
  ]);
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} />);

  expect(await screen.findByRole("link", { name: "Analyzing…" })).toHaveAttribute(
    "href",
    "/benchmarks/analyses/d893d2a4-d46d-4ef8-9141-81295a8f8bf8",
  );
  expect(screen.getByRole("button", { name: "Analyze" })).toBeDisabled();
});

it("launches with the chosen model and links the queued analysis", async () => {
  const user = userEvent.setup();
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  const launch = vi
    .spyOn(analysesApi, "launchAnalysis")
    .mockResolvedValue(analysis({ status: "queued", agent: "claude-code" }));
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} />);

  await user.click(await screen.findByRole("button", { name: "Analyze" }));
  const model = await screen.findByLabelText("model");
  expect(model).toHaveValue("claude-sonnet-5-5");
  await user.clear(model);
  await user.type(model, "claude-opus-5-5");
  await user.click(screen.getByRole("button", { name: "Launch analysis" }));

  expect(launch).toHaveBeenCalledWith(
    { kind: "run_group", groupId: GROUP_ID },
    { agent: "claude-code", model: "claude-opus-5-5", credentialId: undefined },
  );
  expect(await screen.findByRole("status")).toHaveTextContent("Queued on claude-code");
  expect(screen.getByRole("link", { name: "Analyzing…" })).toBeInTheDocument();
});

it("says what to do about a refused launch", async () => {
  const user = userEvent.setup();
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  vi.spyOn(analysesApi, "launchAnalysis").mockRejectedValue(
    new analysesApi.AnalysisLaunchError("No usable credential.", "no_credential"),
  );
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} />);

  await user.click(await screen.findByRole("button", { name: "Analyze" }));
  await user.click(await screen.findByRole("button", { name: "Launch analysis" }));

  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("No usable credential.");
  expect(alert).toHaveTextContent("Register a credential for this harness in Settings");
});

it("says why nothing can run when the plugin is not set up", async () => {
  const user = userEvent.setup();
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} />);
  vi.mocked(analysesApi.fetchAnalysisLaunchOptions).mockResolvedValue({
    agents: [],
    pluginVersion: null,
    runnable: false,
    blockedReason: "No analysis plugin is registered.",
  });

  await user.click(await screen.findByRole("button", { name: "Analyze" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("No analysis plugin is registered.");
  expect(screen.queryByRole("button", { name: "Launch analysis" })).toBeNull();
});

const TASK_A = { id: "task-a", label: "acme/review-depth" };
const TASK_B = { id: "task-b", label: "acme/voice-notes" };

it("analyzes each selected task's newest finished run and names the ones left out", async () => {
  const user = userEvent.setup();
  // The server filters by status, so twenty newer live runs cannot hide a finished one.
  const runs = vi.spyOn(runsApi, "fetchRuns").mockImplementation(async (query) => ({
    items: query?.taskId === "task-a" ? ([{ jobId: "job-finished", status: "failed" }] as unknown as runsApi.Run[]) : [],
    total: 0,
    limit: 1,
    offset: 0,
  }));
  const launch = vi.spyOn(analysesApi, "launchAnalysis").mockResolvedValue(analysis({ status: "queued" }));
  renderWith(<AnalyzeTasks tasks={[TASK_A, TASK_B]} />);

  await user.click(screen.getByRole("button", { name: "Analyze 2 selected" }));
  expect(await screen.findByRole("status")).toHaveTextContent("Left out, no finished run of yours: acme/voice-notes.");
  await user.click(await screen.findByRole("button", { name: "Launch analysis" }));

  expect(runs).toHaveBeenCalledWith(
    expect.objectContaining({ taskId: "task-a", status: runsApi.FINISHED_RUN_STATUSES, limit: 1 }),
  );
  expect(launch.mock.calls[0][0]).toEqual({ kind: "jobs", jobIds: ["job-finished"] });
});

it("says a selection past the launch limit cannot be one analysis", async () => {
  const user = userEvent.setup();
  const runs = vi.spyOn(runsApi, "fetchRuns");
  const tasks = Array.from({ length: 201 }, (_, index) => ({ id: `task-${index}`, label: `acme/t${index}` }));
  renderWith(<AnalyzeTasks tasks={tasks} />);

  await user.click(screen.getByRole("button", { name: "Analyze 201 selected" }));

  expect(await screen.findByRole("status")).toHaveTextContent("at most 200 tasks; 201 are selected");
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(runs).not.toHaveBeenCalled();
});

it("offers only the credentials the chosen harness accepts", async () => {
  const user = userEvent.setup();
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} />);

  await user.click(await screen.findByRole("button", { name: "Analyze" }));
  const credential = await screen.findByLabelText("credential");
  await screen.findByRole("option", { name: "Anthropic key" });
  expect(screen.queryByRole("option", { name: "OpenAI key" })).toBeNull();
  await user.selectOptions(credential, "cred-ant");
  await user.selectOptions(screen.getByLabelText("harness"), "codex");

  expect(screen.getByRole("option", { name: "OpenAI key" })).toBeInTheDocument();
  expect(screen.queryByRole("option", { name: "Anthropic key" })).toBeNull();
  expect(credential).toHaveValue("");
});

it("keeps Tab inside the open dialog", async () => {
  const user = userEvent.setup();
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} />);

  await user.click(await screen.findByRole("button", { name: "Analyze" }));
  const launch = await screen.findByRole("button", { name: "Launch analysis" });
  launch.focus();
  await user.tab();

  expect(screen.getByRole("button", { name: "Close" })).toHaveFocus();
});

it("analyzes a benchmark's newest run group whose runs have all ended", async () => {
  const user = userEvent.setup();
  vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue({
    items: [
      { groupId: "group-running", children: [{ status: "running" }] },
      { groupId: GROUP_ID, children: [{ status: "succeeded" }, { status: "failed" }] },
    ] as unknown as runGroupsApi.RunGroup[],
    total: 2,
    limit: 20,
    offset: 0,
  });
  const launch = vi.spyOn(analysesApi, "launchAnalysis").mockResolvedValue(analysis({ status: "queued" }));
  renderWith(<AnalyzeBenchmark benchmarkId="bench-1" />);

  await user.click(screen.getByRole("button", { name: "Analyze latest run" }));
  await user.click(await screen.findByRole("button", { name: "Launch analysis" }));

  expect(launch.mock.calls[0][0]).toEqual({ kind: "run_group", groupId: GROUP_ID });
});

it("keeps the last report one click away after a newer launch failed", async () => {
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([
    analysis({ analysisId: "a54bc2f5-1ef9-40e1-a624-c28103fb2c87", status: "failed" }),
    analysis({ analysisId: "179903d5-2ce0-48b3-a5c6-ba039bd1941c" }),
  ]);
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} />);

  expect(await screen.findByRole("link", { name: "Analysis failed" })).toHaveAttribute(
    "href",
    "/benchmarks/analyses/a54bc2f5-1ef9-40e1-a624-c28103fb2c87",
  );
  expect(screen.getByRole("link", { name: "View analysis" })).toHaveAttribute(
    "href",
    "/benchmarks/analyses/179903d5-2ce0-48b3-a5c6-ba039bd1941c",
  );
});

it("keeps a link to a launch made from a looked-up target after its dialog closes", async () => {
  const user = userEvent.setup();
  vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue({
    items: [{ groupId: GROUP_ID, children: [{ status: "succeeded" }] }] as unknown as runGroupsApi.RunGroup[],
    total: 1,
    limit: 20,
    offset: 0,
  });
  vi.spyOn(analysesApi, "launchAnalysis").mockResolvedValue(
    analysis({ status: "queued", agent: "claude-code" }),
  );
  renderWith(<AnalyzeBenchmark benchmarkId="bench-1" />);

  await user.click(screen.getByRole("button", { name: "Analyze latest run" }));
  await user.click(await screen.findByRole("button", { name: "Launch analysis" }));
  await user.click(await screen.findByRole("button", { name: "Close" }));

  // Nothing refreshes this link, so like the bare button's it names no running state.
  expect(screen.getByRole("link", { name: "Launched analysis" })).toHaveAttribute(
    "href",
    "/benchmarks/analyses/d893d2a4-d46d-4ef8-9141-81295a8f8bf8",
  );
});

it("keeps a bare button's launch linked after its dialog closes", async () => {
  const user = userEvent.setup();
  vi.spyOn(analysesApi, "launchAnalysis").mockResolvedValue(analysis({ status: "queued" }));
  renderWith(<AnalyzeButton target={{ kind: "round", roundId: "round-1" }} />);

  await user.click(screen.getByRole("button", { name: "Analyze" }));
  await user.click(await screen.findByRole("button", { name: "Launch analysis" }));
  await user.click(await screen.findByRole("button", { name: "Close" }));

  // The bare button holds no list to refresh, so its link claims no running state.
  expect(screen.getByRole("link", { name: "Launched analysis" })).toHaveAttribute(
    "href",
    "/benchmarks/analyses/d893d2a4-d46d-4ef8-9141-81295a8f8bf8",
  );
});

it("reads only analyses of the same job set as a jobs target's own", async () => {
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([
    analysis({ targetKind: "jobs", groupId: null, jobIds: ["job-a", "job-b"], status: "queued" }),
    analysis({ analysisId: "179903d5-2ce0-48b3-a5c6-ba039bd1941c", targetKind: "jobs", groupId: null, jobIds: ["job-a"] }),
  ]);
  renderWith(<AnalyzeControl target={{ kind: "jobs", jobIds: ["job-a"] }} />);

  expect(await screen.findByRole("link", { name: "View analysis" })).toHaveAttribute(
    "href",
    "/benchmarks/analyses/179903d5-2ce0-48b3-a5c6-ba039bd1941c",
  );
  expect(screen.queryByRole("link", { name: "Analyzing…" })).toBeNull();
  expect(screen.getByRole("button", { name: "Analyze" })).toBeEnabled();
});

it("drops the last selection's note when the selection changes", async () => {
  const user = userEvent.setup();
  vi.spyOn(runsApi, "fetchRuns").mockResolvedValue({ items: [], total: 0, limit: 20, offset: 0 });
  const view = renderWith(<AnalyzeTasks tasks={[TASK_A, TASK_B]} />);

  await user.click(screen.getByRole("button", { name: "Analyze 2 selected" }));
  expect(await screen.findByRole("status")).toHaveTextContent("None of these tasks");
  view.rerender(
    <QueryClientProvider client={new QueryClient()}>
      <AnalyzeTasks tasks={[{ id: "task-c", label: "acme/c" }]} />
    </QueryClientProvider>,
  );

  expect(screen.queryByRole("status")).toBeNull();
});

it("starts the model over when the harness changes (Codex, PR 819)", async () => {
  const user = userEvent.setup();
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} />);

  await user.click(await screen.findByRole("button", { name: "Analyze" }));
  const model = await screen.findByLabelText("model");
  await user.clear(model);
  await user.type(model, "claude-opus-5-5");
  await user.selectOptions(screen.getByLabelText("harness"), "codex");

  expect(screen.getByLabelText("model")).toHaveValue("");
});

it("skips a benchmark's finished group whose failures still await a retry (CI review, PR 819)", async () => {
  const user = userEvent.setup();
  const OLDER = "0b1c2d3e-4f5a-4b6c-8d7e-9f0a1b2c3d4e";
  vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue({
    items: [
      { groupId: GROUP_ID, children: [{ status: "failed" }] },
      { groupId: OLDER, children: [{ status: "succeeded" }] },
    ] as unknown as runGroupsApi.RunGroup[],
    total: 2,
    limit: 20,
    offset: 0,
  });
  const launch = vi.spyOn(analysesApi, "launchAnalysis").mockResolvedValue(analysis({ status: "queued" }));
  renderWith(<AnalyzeBenchmark benchmarkId="bench-1" />);
  vi.mocked(runGroupsApi.fetchRunGroupRetryState).mockImplementation(
    async (groupId) => ({ pendingCount: groupId === GROUP_ID ? 1 : 0 }) as runGroupsApi.RunGroupOperatorRetryState,
  );

  await user.click(screen.getByRole("button", { name: "Analyze latest run" }));
  await user.click(await screen.findByRole("button", { name: "Launch analysis" }));

  expect(launch.mock.calls[0][0]).toEqual({ kind: "run_group", groupId: OLDER });
});

it("turns a running analysis into its report once it publishes (CI review, PR 819)", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    const list = vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([
      analysis({ status: "queued", agent: "claude-code" }),
    ]);
    renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} />);
    expect(await screen.findByRole("link", { name: "Analyzing…" })).toBeInTheDocument();
    list.mockResolvedValue([analysis()]);

    await vi.advanceTimersByTimeAsync(5_000);

    expect(await screen.findByRole("link", { name: "View analysis" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Analyzing…" })).toBeNull();
    expect(screen.getByRole("button", { name: "Analyze" })).toBeEnabled();
  } finally {
    vi.useRealTimers();
  }
});

it("launches with the credential the user picked (CI review, PR 819)", async () => {
  const user = userEvent.setup();
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  const launch = vi.spyOn(analysesApi, "launchAnalysis").mockResolvedValue(analysis({ status: "queued" }));
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} />);

  await user.click(await screen.findByRole("button", { name: "Analyze" }));
  await screen.findByRole("option", { name: "Anthropic key" });
  await user.selectOptions(screen.getByLabelText("credential"), "cred-ant");
  await user.click(screen.getByRole("button", { name: "Launch analysis" }));

  expect(launch).toHaveBeenCalledWith(
    { kind: "run_group", groupId: GROUP_ID },
    expect.objectContaining({ agent: "claude-code", credentialId: "cred-ant" }),
  );
});
