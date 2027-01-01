import { QueryClient } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import * as identityStore from "@/lib/identity-store";


import { emitChange, installFakeEventSource, LiveQueryProvider, streamSubjects } from "@/lib/live-events.test-support";

import { AnalyzeButton, AnalyzeControl } from "./analyze-control";
import { analysesQuery } from "@/data/analysis-queries";

const GROUP_ID = "7e8f9a0b-1c2d-4e3f-8a5b-6c7d8e9f0a1b";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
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
    trialIds: [],
    status: "ready",
    agent: null,
    error: null,
    canCancel: true,
    canDelete: false,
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
function renderWith(ui: ReactNode, refusal: analysesApi.LaunchRefusal | null = null, queries = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })) {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
    plugin: "run-analysis",
    version: "0.3.0",
    targets: ["round", "run_group", "jobs"],
    refusal,
  });
  installFakeEventSource();
  return render(<LiveQueryProvider client={queries}>{ui}</LiveQueryProvider>);
}

/** Shared history avoids duplicate reads, and a queued analysis re-reads only on its own change. */
it("shares history with report loading and follows a queued analysis until the report is ready", async () => {
  vi.useFakeTimers();
  try {
    const target = { kind: "run_group", groupId: GROUP_ID } as const;
    const queries = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    const read = vi.spyOn(analysesApi, "fetchAnalyses")
      .mockResolvedValueOnce([analysis({ status: "queued" })])
      .mockResolvedValue([analysis({ status: "ready" })]);
    renderWith(<AnalyzeControl target={target} />, null, queries);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByRole("link", { name: "Analyzing…" })).toBeInTheDocument();
    await queries.fetchQuery(analysesQuery(identityStore.getSnapshot().userId, target));
    expect(read).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
    expect(read).toHaveBeenCalledTimes(1);
    const subject = `analysis:${analysis().analysisId}`;
    expect(streamSubjects()).toEqual([subject]);
    await act(async () => { emitChange([subject]); await vi.advanceTimersByTimeAsync(1); });
    expect(screen.getByRole("link", { name: "View analysis" })).toBeInTheDocument();
    expect(read).toHaveBeenCalledTimes(2);
    expect(streamSubjects()).toEqual([]);
  } finally { vi.useRealTimers(); }
});

it("launches on one click with the target alone, and shows it running", async () => {
  const user = userEvent.setup();
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  const launch = vi
    .spyOn(analysesApi, "launchAnalysis")
    .mockResolvedValue(analysis({ status: "queued", fileCount: null }));
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} />);

  await user.click(await screen.findByRole("button", { name: "SE analyze" }));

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
  expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
});

it("shows a running analysis without Cancel to a reader who did not launch it", async () => {
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([analysis({ status: "queued", canCancel: false })]);
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} />);

  expect(await screen.findByRole("link", { name: "Analyzing…" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
});

it("sends someone with no pick of their own to Settings instead of offering Analyze", async () => {
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  const target = { kind: "run_group", groupId: GROUP_ID } as const;
  renderWith(<AnalyzeButton target={target} />, "not_picked");

  expect(await screen.findByRole("link", { name: "Set up SE analyze" })).toHaveAttribute("href", "/settings?section=plugins&plugin=run-analysis");
  expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
});

it("hides Analyze when an admin switched it off or limited it to admins", async () => {
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  const target = { kind: "run_group", groupId: GROUP_ID } as const;
  const off = renderWith(<AnalyzeButton target={target} />, "off");
  await vi.waitFor(() => expect(analysesApi.fetchAnalysisLaunchOptions).toHaveBeenCalled());
  expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
  off.unmount();

  renderWith(<AnalyzeButton target={target} />, "admins_only");
  await vi.waitFor(() => expect(analysesApi.fetchAnalysisLaunchOptions).toHaveBeenCalledTimes(2));
  expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
});

it("asks the launch options again when the caller's role changes", async () => {
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  act(() => identityStore.setIdentity(identityStore.PRESETS.contributor));
  renderWith(<AnalyzeButton target={{ kind: "run_group", groupId: GROUP_ID }} />, "admins_only");
  await vi.waitFor(() => expect(analysesApi.fetchAnalysisLaunchOptions).toHaveBeenCalledTimes(1));
  expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();

  vi.mocked(analysesApi.fetchAnalysisLaunchOptions).mockResolvedValue({
    plugin: "run-analysis",
    version: "0.3.0",
    targets: ["round", "run_group", "jobs"],
    refusal: null,
  });
  act(() => identityStore.setIdentity(identityStore.PRESETS.admin));

  expect(await screen.findByRole("button", { name: "SE analyze" })).toBeEnabled();
});

it("holds Analyze until an admin sets the plugin up", async () => {
  renderWith(<AnalyzeButton target={{ kind: "run_group", groupId: GROUP_ID }} />, "not_set_up");

  expect(await screen.findByRole("button", { name: "SE analyze" })).toBeDisabled();
});

it("names a refused launch and its repair", async () => {
  const user = userEvent.setup();
  vi.spyOn(analysesApi, "launchAnalysis").mockRejectedValue(
    new analysesApi.AnalysisLaunchError("The analysis run could not be launched.", "launch_refused"),
  );
  renderWith(<AnalyzeButton target={{ kind: "run_group", groupId: GROUP_ID }} />);

  await user.click(await screen.findByRole("button", { name: "SE analyze" }));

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
  expect(await screen.findByRole("button", { name: "SE analyze" })).toBeEnabled();
});

it("keeps existing reports and a queued analysis's Cancel when new launches are not offered", async () => {
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([
    analysis({ analysisId: "a54bc2f5-1ef9-40e1-a624-c28103fb2c87", status: "queued" }),
    analysis({ analysisId: "179903d5-2ce0-48b3-a5c6-ba039bd1941c" }),
  ]);
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} launchable={false} />);

  expect(await screen.findByRole("link", { name: "View analysis" })).toHaveAttribute(
    "href",
    "/benchmarks/analyses/179903d5-2ce0-48b3-a5c6-ba039bd1941c",
  );
  expect(screen.getByRole("button", { name: "Cancel" })).toBeInTheDocument();
  await expect(screen.findByRole("button", { name: "SE analyze" }, { timeout: 300 })).rejects.toThrow();
});

it("offers no launch on a group with nothing to analyze, but still links its earlier report", async () => {
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([analysis({ analysisId: "179903d5-2ce0-48b3-a5c6-ba039bd1941c" })]);
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} launchable={false} />);

  expect(await screen.findByRole("link", { name: "View analysis" })).toBeInTheDocument();
  await expect(screen.findByRole("button", { name: "SE analyze" }, { timeout: 300 })).rejects.toThrow();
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

it("picks among a target's ready analyses, newest first, when it shows reports in place", async () => {
  const user = userEvent.setup();
  const older = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d";
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([
    // An uploaded report (no agent) is ready but not one the in-place view renders.
    analysis({ analysisId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", createdAt: "2026-10-13T20:00:00Z", producer: "upload@1" }),
    analysis({ createdAt: "2026-10-12T20:00:00Z", model: "gpt-6-luna", agent: "codex" }),
    analysis({ analysisId: "f0e1d2c3-b4a5-4697-8879-6a5b4c3d2e1f", status: "failed", agent: "codex", createdAt: "2026-10-11T20:00:00Z" }),
    analysis({ analysisId: older, createdAt: "2026-10-10T20:00:00Z", agent: "codex" }),
  ]);
  const onPick = vi.fn();
  const onView = vi.fn();
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} onView={onView} onPick={onPick} />);
  const picker = await screen.findByRole("combobox", { name: "Analysis to view" });
  expect(picker).toHaveValue("d893d2a4-d46d-4ef8-9141-81295a8f8bf8");
  // A failed analysis has no report and an upload is not rendered in place, so two are offered.
  expect(screen.getAllByRole("option")).toHaveLength(2);
  await user.selectOptions(picker, older);
  expect(onPick).toHaveBeenCalledWith(older);
  await user.click(screen.getByRole("button", { name: "View analysis" }));
  expect(onView).toHaveBeenCalledTimes(1);
});

it("hides a BYOK route prefix from analysis history labels", async () => {
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([
    analysis({ model: "openai/byok/anthropic/claude-haiku-5-5", agent: "codex" }),
    analysis({ analysisId: "a54bc2f5-1ef9-40e1-a624-c28103fb2c87", model: "gpt-6-luna", agent: "codex" }),
  ]);
  renderWith(
    <AnalyzeControl
      target={{ kind: "run_group", groupId: GROUP_ID }}
      onView={vi.fn()}
      onPick={vi.fn()}
    />,
  );

  const picker = await screen.findByRole("combobox", { name: "Analysis to view" });
  const option = screen.getAllByRole("option").find((entry) =>
    entry.textContent?.includes("claude-haiku-5-5"),
  )!;
  expect(option).toHaveTextContent("analyst: claude-haiku-5-5");
  expect(option).not.toHaveTextContent("openai/byok/");
  expect(picker).toBeInTheDocument();
  expect(picker.parentElement).toHaveClass("min-w-0", "max-w-full", "flex-wrap");
  expect(picker).toHaveClass("input", "min-h-0", "h-7");
  expect(screen.getByRole("button", { name: "View analysis" })).toHaveClass("h-7", "rounded-full", "bg-default");
  expect(screen.getByRole("button", { name: "SE analyze" })).toHaveClass("h-7", "rounded-full", "bg-default");
});

it("links an uploaded-only report to its page instead of offering to show it in place", async () => {
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([analysis({ producer: "upload@1" })]);
  const onView = vi.fn();
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} onView={onView} onPick={vi.fn()} />);
  const link = await screen.findByRole("link", { name: "View analysis" });
  expect(link).toHaveAttribute("href", "/benchmarks/analyses/d893d2a4-d46d-4ef8-9141-81295a8f8bf8");
  expect(link).toHaveClass("h-7", "rounded-full", "bg-default");
  expect(screen.queryByRole("button", { name: "View analysis" })).toBeNull();
});

it("tells its caller about each analysis it launches", async () => {
  const user = userEvent.setup();
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  const launched = analysis({ status: "queued" });
  vi.spyOn(analysesApi, "launchAnalysis").mockResolvedValue(launched);
  const onLaunched = vi.fn();
  renderWith(<AnalyzeControl target={{ kind: "run_group", groupId: GROUP_ID }} onView={vi.fn()} onLaunched={onLaunched} />);
  await user.click(await screen.findByRole("button", { name: "SE analyze" }));
  await vi.waitFor(() => expect(onLaunched).toHaveBeenCalledWith(launched));
});

it("drops the report it had read once the list says the history is refused", async () => {
  const jobId = "efcb7487-750b-4d3a-acb5-336c5d0268b5";
  const target = { kind: "jobs", jobIds: [jobId] } as const;
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([analysis({ targetKind: "jobs", groupId: null, jobIds: [jobId] })]);
  const view = renderWith(<AnalyzeControl target={target} />, null, queries);
  expect(await screen.findByRole("link", { name: "View analysis" })).toBeVisible();

  view.rerender(<LiveQueryProvider client={queries}><AnalyzeControl target={target} historyRefused /></LiveQueryProvider>);

  expect(screen.queryByRole("link", { name: "View analysis" })).toBeNull();
});
