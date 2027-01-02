import { BOARD_READ, CANCELLED, clickWhenEnabled, DATASET_GROUPS, expectColumnHeaders, FIRST, groupsResponse, LOW_ROW, mount, openAnalyze, OWNED_GROUPS_PATH, PUBLIC_GROUP_MODELS, RECORDED_RUN_GROUPS, SECOND, synced, XHIGH_ROW } from "./benchmark-analyze.test-support";
import { QueryClient } from "@tanstack/react-query";
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, onTestFinished, vi } from "vitest";
import * as identityStore from "@/lib/identity-store";
import { BenchmarkAnalyze } from "./benchmark-analyze";
import { deleteAnalysis, fetchAnalyses, fetchAnalysisFile, fetchAnalysis, fetchAnalysisLaunchOptions, launchAnalysis, launchComparison, launchOptionsKey, previewAnalysisDeletion, type Analysis } from "@/data/analyses-client";
import { buildExport } from "@/data/analysis-export";
import { summarize } from "@/data/analysis-stats";
import { fetchRunGroup, fetchRunGroups } from "@/data/run-groups-client";
import { CustomBenchmarkRequestError, fetchCustomBenchmarkJson } from "@/data/custom-benchmarks-client";
import { fetchAnalyzeBoard } from "@/data/analyze-board";
import { fetchAllDatasetLeaderboard, fetchDatasetLeaderboard } from "@/data/dataset-client";
import { fetchTrialSetObservability, loadRunTraces } from "@/data/run-observability";
import groupPage from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import groupsSummary from "@/data/__fixtures__/code-review-leaderboard-groups-summary.json";
import { labelFor } from "@/components/analyze-board/board-model";
import { BUILDING_PAGE } from "@/data/custom-benchmark-leaderboard";
import { liveSubject } from "@/lib/live-events";
import { emitChange, installFakeEventSource, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";

/** Standard Metrics needs no ownership, and SE Analyze can authorize without detail reads. */
it("resolves Standard row ownership without detail reads", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  const user = userEvent.setup();
  mount("custom");
  expect(await screen.findByRole("button", { name: /Export CSV/ })).toBeEnabled();
  expect(fetchRunGroup).not.toHaveBeenCalled();
  expect(ownReads()).toHaveLength(0);
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  await waitFor(() => expect(screen.getAllByText("Analyze control").every((control) => control.getAttribute("data-launchable") === "true")).toBe(true));
  expect(fetchRunGroup).not.toHaveBeenCalled();
  expect(ownReads()).toHaveLength(1);
});

/** Calls for the compact run ownership projection. */
function ownReads() {
  return vi.mocked(fetchCustomBenchmarkJson).mock.calls.filter(([path]) => path === OWNED_GROUPS_PATH);
}

/** A complete source list can include other viewers' run groups. */
it("uses complete Zero rows and checks the submitter without an ownership GET", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  synced.runGroups = RECORDED_RUN_GROUPS.map((groupId, index) => ({
    groupId, submittedBy: index === 0 ? "foreign-owner" : "dev-contributor", active: false,
  }));
  mount("custom");
  await openAnalyze();
  await waitFor(() => expect(screen.getAllByText("Analyze control").map((control) => control.getAttribute("data-launchable"))).toEqual(["false", "true", "true"]));
  expect(ownReads()).toHaveLength(0);
  expect(fetchRunGroup).not.toHaveBeenCalled();
  expect(fetchRunGroups).not.toHaveBeenCalled();
});

/** Admin launch rights require no per-run ownership fetches. */
it("allows admins to launch model-row analyses without fetching run ownership", async () => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  mount("custom");
  await openAnalyze();
  await waitFor(() => expect(screen.getAllByText("Analyze control").every((control) => control.getAttribute("data-launchable") === "true")).toBe(true));
  expect(fetchRunGroup).not.toHaveBeenCalled();
  expect(ownReads()).toHaveLength(0);
});

/** Warm tab revisits can use the same ownership answer across group-detail changes. */
it("reuses the source ownership read on a warm SE Analyze tab revisit", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const user = userEvent.setup();
  mount("custom", client);
  await openAnalyze();
  await waitFor(() => expect(screen.getAllByText("Analyze control").every((control) => control.getAttribute("data-launchable") === "true")).toBe(true));
  await user.click(screen.getByRole("tab", { name: "Metrics" }));
  await openAnalyze();
  expect(screen.getAllByText("Analyze control").every((control) => control.getAttribute("data-launchable") === "true")).toBe(true);
  expect(ownReads()).toHaveLength(1);
  expect(fetchRunGroup).not.toHaveBeenCalled();
});

/** A recipient's grant notice rechecks ownership and removes launch permission after refusal. */
it("rechecks ownership when a benchmark grant changes", async () => {
  installFakeEventSource();
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  let revoked = false;
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => {
    if (revoked && path === OWNED_GROUPS_PATH) throw new CustomBenchmarkRequestError("Benchmark read refused", 404);
    return groupsResponse(path);
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  mount("custom", client, undefined, true);
  await openAnalyze();
  const grant = liveSubject.comparisonDefinition(FIRST, "dev-contributor")!;
  await waitFor(() => expect(streamSubjects()).toContain(grant));
  await act(async () => { markReady(); });
  await waitFor(() => expect(screen.getAllByText("Analyze control").every((control) => control.getAttribute("data-launchable") === "true")).toBe(true));
  revoked = true;
  await act(async () => { emitChange([grant]); });
  expect(await screen.findByText(/Could not check run ownership. Benchmark read refused/)).toBeVisible();
  expect(screen.getAllByText("Analyze control").every((control) => control.getAttribute("data-launchable") === "false")).toBe(true);
  expect(screen.getAllByRole("button", { name: "View analysis" })).toHaveLength(3);
});

/** Report selection and rendered results share one ready detail read. */
it("reuses a ready report detail between report selection and its rendered results", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  await user.click((await screen.findAllByRole("button", { name: "View analysis" }))[0]);
  await screen.findByRole("link", { name: "Open complete SE Analyze report" });
  expect(fetchAnalysis).toHaveBeenCalledTimes(1);
});

/** Public rounds are picked on SE Analyze by their recorded configuration. */
it("labels, filters and picks public rounds by their recorded configuration", async () => {
  const roundId = "33333333-3333-4333-8333-333333333333";
  vi.mocked(fetchAllDatasetLeaderboard).mockResolvedValueOnce({
    items: [{
      configuration: { digest: "sha256:round", modelProvider: "openai", modelName: "round-model", modelQuantization: null,
        harness: "round-harness", harnessVersion: "2.3.4", reasoningEffort: "medium", agentOptions: {}, judges: [] },
      contributors: [], roundNumber: 7, score: .8, completedAt: "2026-10-13T12:00:00Z", taskCount: 6,
      costUsd: null, costCoveredTasks: 0, runtimeSeconds: null, runtimeCoveredTasks: 0, attemptCount: 6,
      importedTaskCount: 0, olderVersionTaskCount: 0, roundId, latestAnalysisId: null,
    }],
    total: 1, limit: 200, offset: 0, taskCount: 6, nearestIncompleteRound: null, incompleteRoundTotal: 0, incompleteRoundOffset: 0,
  });
  const user = userEvent.setup();
  mount("dataset");
  await openAnalyze();
  const label = "round-model · round-harness@2.3.4 · medium · Round 7";
  expect(await screen.findByText(label)).toBeInTheDocument();
  await user.click(screen.getByText(/Choose runs and baseline/));
  const filter = screen.getByRole("textbox", { name: "Filter runs by task, version, model, harness or date" });
  for (const term of ["round-model", "round-harness@2.3.4", "medium"]) {
    await user.clear(filter);
    await user.type(filter, term);
    expect(screen.getByText(label)).toBeVisible();
    expect(screen.getByRole("checkbox", { name: new RegExp(roundId) })).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: new RegExp(FIRST) })).not.toBeInTheDocument();
  }
  await user.click(screen.getByRole("checkbox", { name: new RegExp(roundId) }));
  expect(new URLSearchParams(window.location.search).getAll("compare")).toContain(roundId);
  // SE Analyze reads reports, never a live snapshot.
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
});

/** Public dataset Analyze renders Building until the dataset leaderboard wake fires. */
it("shows Building for a public dataset board and refreshes on its leaderboard wake", async () => {
  installFakeEventSource();
  const roundId = "44444444-4444-4444-8444-444444444444";
  const originalGroups = vi.mocked(fetchRunGroups).getMockImplementation()!;
  const originalLeaderboard = vi.mocked(fetchAllDatasetLeaderboard).getMockImplementation()!;
  let building = true;
  vi.mocked(fetchRunGroups).mockResolvedValue({ items: [], total: 0, limit: 200, offset: 0 });
  vi.mocked(fetchAllDatasetLeaderboard).mockImplementation(async () => building
    ? {
        items: [], total: 0, limit: 200, offset: 0, taskCount: 0,
        nearestIncompleteRound: null, incompleteRoundTotal: 0, incompleteRoundOffset: 0,
        building: true,
      }
    : {
        items: [{
          configuration: { digest: "sha256:ready", modelProvider: "openai", modelName: "ready-model", modelQuantization: null,
            harness: "ready-harness", harnessVersion: "1.0.0", reasoningEffort: "high", agentOptions: {}, judges: [] },
          contributors: [], roundNumber: 1, score: .9, completedAt: "2026-10-13T12:00:00Z", taskCount: 6,
          costUsd: null, costCoveredTasks: 0, runtimeSeconds: null, runtimeCoveredTasks: 0, attemptCount: 6,
          importedTaskCount: 0, olderVersionTaskCount: 0, roundId, latestAnalysisId: null,
        }],
        total: 1, limit: 200, offset: 0, taskCount: 6,
        nearestIncompleteRound: null, incompleteRoundTotal: 0, incompleteRoundOffset: 0,
        building: false,
      });
  onTestFinished(() => {
    vi.mocked(fetchRunGroups).mockImplementation(originalGroups);
    vi.mocked(fetchAllDatasetLeaderboard).mockImplementation(originalLeaderboard);
  });
  window.history.replaceState(null, "", `/?view=analyze&compare=${roundId}&baseline=${roundId}`);
  mount("dataset", undefined, undefined, true);
  await openAnalyze();
  expect(await screen.findByText(BUILDING_PAGE)).toBeInTheDocument();
  // Saved round selections stay intact while the stored board is building.
  expect(new URLSearchParams(window.location.search).getAll("compare")).toEqual([roundId]);
  expect(new URLSearchParams(window.location.search).get("baseline")).toBe(roundId);
  act(() => { markReady(); });
  building = false;
  const subject = liveSubject.leaderboard(FIRST);
  expect(subject).not.toBeNull();
  act(() => { if (subject) emitChange([subject]); });
  expect(await screen.findByRole("checkbox", { name: /ready-model · ready-harness@1\.0\.0 · high · Round 1/ })).toBeChecked();
  expect(screen.getByRole("radio", { name: /Baseline ready-model · ready-harness@1\.0\.0 · high · Round 1/ })).toBeChecked();
  expect(screen.queryByText(BUILDING_PAGE)).not.toBeInTheDocument();
});

it("launches one analysis per selected public run, from SE Analyze", async () => {
  mount();
  await openAnalyze();
  expect(await screen.findByRole("radio", { name: new RegExp(FIRST) })).toBeChecked();
  await userEvent.click(screen.getByText(/Choose runs and baseline/));
  expectColumnHeaders(screen.getByRole("radio", { name: new RegExp(FIRST) }), ["Select", "Baseline", "Tasks / versions", "Configuration", "Completed", "Date", "Analysis"]);
  expect(screen.getByPlaceholderText("Filter task, version, model or date…")).toHaveClass("input", "h-8", "w-full", "sm:w-72");
  expect(screen.getByRole("button", { name: "Run SE Analyze (2)" })).toHaveClass("h-8", "bg-accent");
  for (const name of ["Compare SE Analyze reports", "Refresh"]) {
    expect(screen.getByRole("button", { name })).toHaveClass("h-8", "rounded-full", "bg-default", "text-text");
  }
  await clickWhenEnabled("Run SE Analyze (2)");
  await waitFor(() => expect(launchAnalysis).toHaveBeenCalledTimes(2));
  expect(launchAnalysis).toHaveBeenCalledWith({ kind: "run_group", groupId: FIRST }, undefined);
  expect(launchAnalysis).toHaveBeenCalledWith({ kind: "run_group", groupId: SECOND }, undefined);
  expect(screen.queryByRole("link", { name: "Edit prompts" })).not.toBeInTheDocument();
  expect(launchComparison).not.toHaveBeenCalled();
});

it("leaves out a run group whose every slot was cancelled, even when the URL selects it", async () => {
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&compare=${SECOND}&compare=${CANCELLED}&baseline=${FIRST}`);
  mount();
  await openAnalyze();
  expect(await screen.findByText(/Choose runs and baseline · 2 selected/)).toBeInTheDocument();
  expect(screen.queryByRole("radio", { name: new RegExp(CANCELLED) })).not.toBeInTheDocument();
  await clickWhenEnabled("Run SE Analyze (2)");
  await waitFor(() => expect(launchAnalysis).toHaveBeenCalledTimes(2));
  expect(launchAnalysis).not.toHaveBeenCalledWith({ kind: "run_group", groupId: CANCELLED }, undefined);
});

it("moves the baseline to the first remaining run when the URL names a cancelled group as baseline", async () => {
  window.history.replaceState(null, "", `/?view=analyze&compare=${CANCELLED}&compare=${FIRST}&compare=${SECOND}&baseline=${CANCELLED}`);
  mount();
  await openAnalyze();
  expect(await screen.findByRole("radio", { name: new RegExp(FIRST) })).toBeChecked();
  // The fallback is written back like a manual baseline change.
  await waitFor(() => expect(new URLSearchParams(window.location.search).get("baseline")).toBe(FIRST));
});

it("carries the earlier recommendations into each follow-up analysis", async () => {
  window.history.replaceState(null, "", `${window.location.href}&previous_analysis=${FIRST}`);
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  await user.click(await screen.findByRole("button", { name: "Run SE Analyze (2)" }));
  await waitFor(() => expect(launchAnalysis).toHaveBeenCalledTimes(2));
  expect(launchAnalysis).toHaveBeenCalledWith({ kind: "run_group", groupId: SECOND }, FIRST);
});

it("does not compare older reports that saved no metrics", async () => {
  vi.mocked(fetchAnalysis).mockResolvedValueOnce({ entryFile: "SUMMARY.md", files: [] } as never).mockResolvedValueOnce({ entryFile: "SUMMARY.md", files: [] } as never);
  mount();
  await openAnalyze();
  expect(await screen.findAllByRole("button", { name: "Use recommendations" })).toHaveLength(2);
  expect(screen.getByRole("button", { name: "Compare SE Analyze reports" })).toBeDisabled();
});

it("pins the chosen baseline when saving a comparison", async () => {
  window.history.replaceState(null, "", `/?compare=${FIRST}&compare=${SECOND}&baseline=${SECOND}`);
  mount();
  await openAnalyze();
  await clickWhenEnabled("Compare SE Analyze reports");
  await waitFor(() => expect(launchComparison).toHaveBeenCalledWith([SECOND, FIRST], SECOND));
  expect(new URLSearchParams(window.location.search).get("comparison")).toBe("33333333-3333-4333-8333-333333333333");
});

it("does not apply a report's recommendations back to its source run", async () => {
  window.history.replaceState(null, "", `${window.location.href}&previous_analysis=${FIRST}`);
  mount();
  await openAnalyze();
  // The reports read their analyses first, so the next read is the launch's previous analysis.
  await screen.findAllByRole("button", { name: "Use recommendations" });
  vi.mocked(fetchAnalysis).mockResolvedValueOnce({ groupId: FIRST, entryFile: "SUMMARY.md", files: [] } as never);
  await clickWhenEnabled("Run SE Analyze (2)");
  await waitFor(() => expect(launchAnalysis).toHaveBeenCalledTimes(2));
  expect(launchAnalysis).toHaveBeenCalledWith({ kind: "run_group", groupId: FIRST }, undefined);
  expect(launchAnalysis).toHaveBeenCalledWith({ kind: "run_group", groupId: SECOND }, FIRST);
});


it("opens the existing Prompts workspace with the displayed report's recommendations", async () => {
  const user = userEvent.setup();
  mount();
  await openAnalyze();
  await user.click((await screen.findAllByRole("button", { name: "Use recommendations" }))[1]);
  const params = new URLSearchParams(window.location.search);
  expect(params.get("view")).toBe("prompts");
  expect(params.get("previous_analysis")).toBe(SECOND);
  expect(params.getAll("compare")).toEqual([FIRST, SECOND]);
  expect(params.get("baseline")).toBe(FIRST);
  expect(screen.queryByRole("link", { name: "Edit prompts" })).not.toBeInTheDocument();
});


it("ignores newer uploaded reports when selecting hosted analysis and comparison sources", async () => {
  vi.mocked(fetchAnalyses).mockImplementationOnce(async () => [
    { analysisId: "uploaded", status: "ready", agent: null, producer: "run-analysis@0.4.0" },
    { analysisId: FIRST, status: "ready", agent: "codex", producer: "run-analysis@0.4.0" },
  ] as never);
  mount();
  await openAnalyze();
  await clickWhenEnabled("Compare SE Analyze reports");
  await waitFor(() => expect(launchComparison).toHaveBeenCalledWith([FIRST, SECOND], FIRST));
  expect(fetchAnalysis).not.toHaveBeenCalledWith("uploaded", expect.anything());
});

it("does not enable comparison from uploaded reports alone", async () => {
  vi.mocked(fetchAnalyses).mockImplementationOnce(async () => [{ analysisId: "uploaded", status: "ready", agent: null, producer: "run-analysis@0.4.0" }] as never);
  mount();
  await openAnalyze();
  await screen.findAllByRole("button", { name: "Use recommendations" });
  expect(screen.getByRole("button", { name: "Compare SE Analyze reports" })).toBeDisabled();
});

it.each([["custom", /calculated and stored when this group's scores last changed/], ["dataset", /calculated and stored when this group's scores last changed/]] as const)("describes the actual %s metrics scope", async (kind, scope) => {
  mount(kind);
  expect(screen.getByText(scope)).toBeInTheDocument();
});


/** A ready analysis as the analyses list reads it, overridden by *fields*. */
function savedAnalysis(fields: Partial<Analysis>): Analysis {
  return {
    analysisId: FIRST, targetKind: "run_group", roundId: null, roundRevision: null, currentRevision: null, stale: false,
    groupId: null, jobIds: [], trialIds: [], status: "ready", agent: "codex", error: null, canCancel: false, canDelete: false,
    tokens: null, fileCount: 3, producer: "run-analysis@0.4.1", model: null, author: "Ada", createdAt: "2026-10-13T12:00:00Z",
    ...fields,
  };
}

// Review (PR 928), shown invalid: it() callbacks carry no docstring; the test name is its description, as in every web test.
it.each([
  ["33333333-3333-4333-8333-333333333333", true],
  ["55555555-5555-4555-8555-555555555555", true],
  ["66666666-6666-4666-8666-666666666666", false],
])("deleting a saved comparison clears selection %s only when removed", async (selected, cleared) => {
  window.history.replaceState(null, "", `${window.location.href}&comparison=${selected}#reports`);
  const user = userEvent.setup();
  const original = vi.mocked(fetchAnalyses).getMockImplementation()!;
  onTestFinished(() => { vi.mocked(fetchAnalyses).mockImplementation(original); });
  let deleted = false;
  vi.mocked(fetchAnalyses).mockImplementation(async (target) => {
    if (target.kind !== "run_group") throw new Error(`unexpected analyses target ${target.kind}`);
    return [
      savedAnalysis({ analysisId: target.groupId, groupId: target.groupId }),
      ...(deleted ? [] : [savedAnalysis({ analysisId: "33333333-3333-4333-8333-333333333333", targetKind: "comparison", canDelete: true })]),
    ];
  });
  vi.mocked(previewAnalysisDeletion).mockResolvedValue({ analysisIds: [], previewToken: "t", comparisons: 0, clearedFollowups: 0 });
  vi.mocked(deleteAnalysis).mockImplementation(async () => { deleted = true; return ["33333333-3333-4333-8333-333333333333", "55555555-5555-4555-8555-555555555555"]; });
  mount();
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  await user.click(await screen.findByText("Saved comparisons (1)"));
  await user.click(screen.getByRole("button", { name: "Actions for analysis 33333333" }));
  await user.click(screen.getByRole("menuitem", { name: "Delete analysis…" }));
  await user.click(await screen.findByRole("button", { name: "Delete analysis" }));

  await waitFor(() => expect(screen.queryByText(/Saved comparisons/)).not.toBeInTheDocument());
  const params = new URLSearchParams(window.location.search);
  expect(params.get("comparison")).toBe(cleared ? null : selected);
  expect(params.getAll("compare")).toEqual([FIRST, SECOND]);
  expect(params.get("baseline")).toBe(FIRST);
  expect(window.location.hash).toBe("#reports");
  expect(Boolean(screen.queryByRole("link", { name: /Comparison synthesis/ }))).toBe(!cleared);
});

/** Keep Export's one-second revoke off the real clock, so none fires inside a later test; returns the held call. */
function holdRevoke() {
  const realSetTimeout = globalThis.setTimeout;
  let revoke: (() => void) | undefined;
  const timers = vi.spyOn(globalThis, "setTimeout").mockImplementation(((handler: () => void, delay?: number, ...rest: unknown[]) => {
    if (delay === 1000 && String(handler).includes("revokeObjectURL")) { revoke = handler; return 0; }
    return realSetTimeout(handler, delay, ...rest);
  }) as unknown as typeof setTimeout);
  onTestFinished(() => { timers.mockRestore(); });
  return () => revoke;
}

it("exports a run group's counted trials under the run and job the stored board names", async () => {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  holdRevoke();
  const user = userEvent.setup();
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&baseline=${XHIGH_ROW}`);
  mount("custom");
  await user.click(await screen.findByRole("button", { name: "Export CSV (1)" }));
  await waitFor(() => expect(buildExport).toHaveBeenCalled());
  const executions = vi.mocked(buildExport).mock.calls.at(-1)![0].flatMap((report) => report.executions);
  // The board counts a complete row's included attempts; the fixture's rows include all of theirs.
  expect(executions.map((e) => [e.trial_id, e.lineage?.run_group_id, e.lineage?.job_id]).sort())
    .toEqual(xhigh.evidence.filter((item) => item.included).map((item) => [item.trial_id, item.group_id, item.job_id]).sort());
});

it.each([
  ["custom", true, "replaced"], ["dataset", false, "replaced"], ["custom", true, "relaunched"], ["dataset", false, "relaunched"],
] as const)("marks an attempt a later run replaced in the Export of a %s board (runs named: %s, listed as %s), so its statistics leave it out", async (kind, named, field) => {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const early = BOARD_READ.board.configurations.map((c) => c.trial_ids[0]);
  vi.mocked(fetchAnalyzeBoard).mockResolvedValue({ ...BOARD_READ, board: { ...BOARD_READ.board, configurations: BOARD_READ.board.configurations.map(({ trial_runs, ...c }, i) => (
    { ...c, [field]: [early[i]], ...(named ? { trial_runs } : {}) })) } } as never);
  holdRevoke();
  const user = userEvent.setup();
  window.history.replaceState(null, "", `/?view=analyze&${kind === "custom" ? "compare" : "lineup"}=${encodeURIComponent(XHIGH_ROW)}`);
  mount(kind);
  await user.click(await screen.findByRole("button", { name: "Export CSV (1)" }));
  await waitFor(() => expect(buildExport).toHaveBeenCalled());
  const executions = vi.mocked(buildExport).mock.calls.at(-1)![0].flatMap((report) => report.executions);
  expect(executions.length).toBeGreaterThan(1);
  expect(executions.filter((e) => e.lineage?.is_current === false).map((e) => e.trial_id)).toEqual(early.filter((id) => executions.some((e) => e.trial_id === id)));
  expect(executions.filter((e) => e.lineage?.is_current === false)).toHaveLength(1);
  const [exported] = summarize(executions).configurations;
  expect([exported.runs, exported.retried]).toEqual([executions.length - 1, 1]);
  // The files keep the replaced attempt's own row and count it once in each summary.
  const files = vi.mocked(buildExport).mock.results.at(-1)!.value as ReturnType<typeof buildExport>;
  /** One column of the named file; no cell of these columns or before them holds a comma. */
  const column = (file: string, name: string) => { const [head, ...rows] = files.find((f) => f.name === file)!.content.trim().split("\n").map((line) => line.split(",")); return rows.map((r) => r[head.indexOf(name)]); };
  expect(column("executions.csv", "trial_id").sort()).toEqual(executions.map((e) => e.trial_id).sort());
  for (const file of ["summary_tasks.csv", "summary_configurations.csv"]) expect(column(file, "retried").map(Number).reduce((sum, n) => sum + n, 0)).toBe(1);
});

it("exports only the lineup's run groups of a custom benchmark, adding criterion text only when asked", async () => {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const heldRevoke = holdRevoke();
  const user = userEvent.setup();
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&compare=${LOW_ROW}&baseline=${XHIGH_ROW}`);
  mount("custom");
  await user.click(await screen.findByRole("button", { name: "Export CSV (2)" }));
  await waitFor(() => expect(click).toHaveBeenCalledTimes(1));
  // The export's own reports, one per run group in the lineup.
  expect(vi.mocked(buildExport).mock.calls[0][0]).toHaveLength(2);
  expect(buildExport).toHaveBeenLastCalledWith(expect.any(Array), expect.objectContaining({ runIds: ["a6f63170-5bc1-4773-8131-f7fdfbb0e7d2", "2bb1c913-8002-4c1a-bafc-d2b12f5deedf"], includeCriterionText: false }));
  // The blob URL outlives click() so a browser that starts the download late still gets it.
  const revoke = heldRevoke();
  expect(revoke).toBeDefined();
  expect(URL.revokeObjectURL).not.toHaveBeenCalled();
  revoke!();
  expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:export");
  expect(vi.mocked(buildExport).mock.results[0].value.map((f: { name: string }) => f.name)).toEqual(["executions.csv", "steps.csv", "criteria.csv", "summary_tasks.csv", "summary_configurations.csv", "comparisons.csv", "judge_consistency.csv", "judge_means.csv", "manifest.json"]);
  await user.click(screen.getByRole("checkbox", { name: "Include criterion text" }));
  await user.click(screen.getByRole("button", { name: "Export CSV (2)" }));
  await waitFor(() => expect(buildExport).toHaveBeenLastCalledWith(expect.any(Array), expect.objectContaining({ includeCriterionText: true })));
  click.mockRestore();
});

it("leaves a run group outside the lineup, and its runs, out of the export", async () => {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  // Both rows are listed; only the first is ticked.
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&baseline=${XHIGH_ROW}`);
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("button", { name: "Export CSV (1)" }));
  await waitFor(() => expect(click).toHaveBeenCalledTimes(1));
  expect(buildExport).toHaveBeenLastCalledWith(expect.any(Array), expect.objectContaining({ runIds: ["a6f63170-5bc1-4773-8131-f7fdfbb0e7d2"] }));
  expect(vi.mocked(buildExport).mock.lastCall![0]).toHaveLength(1);
  click.mockRestore();
});

it("reads each exported row's traces itself, since the stored board loads none", async () => {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  // No saved report, so the export reads live indexed data.
  const original = vi.mocked(fetchAnalyses).getMockImplementation()!;
  onTestFinished(() => { vi.mocked(fetchAnalyses).mockImplementation(original); });
  vi.mocked(fetchAnalyses).mockImplementation(async () => []);
  const user = userEvent.setup();
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&compare=${LOW_ROW}&baseline=${XHIGH_ROW}`);
  mount("custom");
  const exportButton = await screen.findByRole("button", { name: "Export CSV (2)" });
  expect(loadRunTraces).not.toHaveBeenCalled();
  await user.click(exportButton);
  await waitFor(() => expect(click).toHaveBeenCalledTimes(1));
  expect(loadRunTraces).toHaveBeenCalledTimes(2);
  click.mockRestore();
});

/** Give the board groups *names* of *trials* trials each, whose export reads (a list by its group, a trace by its trial) end when *answer* does. */
function countReads(names: string[], trials: number, answer: (read: string, again: boolean) => Promise<void>,
  trialsOf = (name: string) => Array.from({ length: trials }, (_, n) => `${name}-${n + 1}`)) {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {}), [stored] = BOARD_READ.board.configurations;
  holdRevoke();
  vi.mocked(fetchAnalyzeBoard).mockResolvedValue({ ...BOARD_READ, board: { ...BOARD_READ.board, configurations: names.map((name) => (
    { ...stored, key: `key-${name}`, id: `${stored.id}-${name}`, model: `model-${name}`, identity: `model-${name}`, trial_ids: trialsOf(name), trial_runs: {} })) } } as never);
  const list = vi.mocked(fetchTrialSetObservability).getMockImplementation()!, traces = vi.mocked(loadRunTraces).getMockImplementation()!;
  const reads = { asked: [] as string[], open: 0, most: 0, click };
  /** Count *read* as open until its answer. */
  const counted = async <T,>(read: string, result: () => T | Promise<T>): Promise<T> => {
    const again = reads.asked.includes(read);
    reads.asked.push(read); reads.most = Math.max(reads.most, ++reads.open);
    try { await answer(read, again); return await result(); } finally { reads.open--; }
  };
  vi.mocked(loadRunTraces).mockImplementation(async (...args) => (await vi.importActual<typeof import("@/data/run-observability")>("@/data/run-observability")).loadRunTraces(...args));
  vi.mocked(fetchTrialSetObservability).mockImplementation((id, trialIds, signal) => counted(trialIds[0].split("-")[0], async () => {
    const report = await list(id, trialIds, signal);
    return { ...report, executions: report.executions.map((e) => ({ ...e, trace_status: "unavailable" as const })) };
  }));
  const fetched = vi.spyOn(globalThis, "fetch").mockImplementation((url) => counted(String(url).split("/").at(-2)!, () => new Response(JSON.stringify({ state: "unavailable" }))));
  onTestFinished(() => { click.mockRestore(); fetched.mockRestore(); vi.mocked(fetchTrialSetObservability).mockImplementation(list); vi.mocked(loadRunTraces).mockImplementation(traces); });
  /** Put *lineup* in the page's address. */
  const choose = (lineup: string[]) => window.history.replaceState(null, "", `/?view=analyze${lineup.map((name) => `&lineup=${encodeURIComponent(`row:${stored.id}-${name}`)}`).join("")}`);
  return { reads, choose, trialsOf };
}

it("never has more than four requests open in an export, its lists and trace reads together", async () => {
  const names = ["a", "b", "c", "d", "e", "f"];
  const { reads, choose, trialsOf } = countReads(names, 5, () => new Promise((done) => setTimeout(done, 0)));
  choose(names);
  mount("dataset");
  await userEvent.setup().click(await screen.findByRole("button", { name: "Export CSV (6)" }));
  await waitFor(() => expect(reads.click).toHaveBeenCalledTimes(1));

  expect(reads.most).toBe(4);
  expect([...reads.asked].sort()).toEqual([...names, ...names.flatMap(trialsOf)].sort());
  // Every group is in the file once, in the lineup's order.
  expect(vi.mocked(buildExport).mock.lastCall![0].map((report) => report.executions.map((e) => e.trial_id))).toEqual(names.map(trialsOf));
});

it("stays at four requests when a failed export is refreshed and pressed again", async () => {
  let release = () => {}, refuse = () => {};
  const held = new Promise<void>((done) => { release = done; }), allAsked = new Promise<void>((done) => { refuse = done; });
  const names = ["a", "b", "c", "d", "e", "f", "g"];
  const { reads, choose } = countReads(names, 1, async (read, again) => {
    if (read === "g") refuse();
    if (read === "d" && !again) { await allAsked; throw new Error("list refused"); }
    if (["e", "f", "g"].includes(read)) await held;
  });
  choose(names);
  mount("dataset");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Export CSV (7)" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("list refused");
  expect(reads.open).toBe(3);
  // Refresh marks the lists that ended as stale, so the next press asks for them again.
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  await user.click(screen.getByRole("button", { name: "Export CSV (7)" }));
  await waitFor(() => expect(reads.asked.filter((read) => read === "d")).toHaveLength(2));
  release();
  await waitFor(() => expect(reads.click).toHaveBeenCalledTimes(1));

  expect(reads.most).toBe(4);
});

it("stays at four requests when the page is left during an export and other rows are exported", async () => {
  let release = () => {};
  const held = new Promise<void>((done) => { release = done; });
  const { reads, choose, trialsOf } = countReads(["a", "b", "c", "d", "e"], 4, (read) => (read.startsWith("a-") ? held : Promise.resolve()));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } }), user = userEvent.setup();
  choose(["a"]);
  const view = mount("dataset", client);
  await user.click(await screen.findByRole("button", { name: "Export CSV (1)" }));
  await waitFor(() => expect(reads.asked).toEqual(["a", ...trialsOf("a")]));
  view.unmount();
  choose(["b", "c", "d", "e"]);
  mount("dataset", client);
  await user.click(await screen.findByRole("button", { name: "Export CSV (4)" }));
  expect(await screen.findByRole("button", { name: "Exporting…" })).toBeDisabled();
  // The first export's trace reads hold all four places, so no list has started.
  expect(reads.asked).toEqual(["a", ...trialsOf("a")]);
  release();
  await waitFor(() => expect(reads.click).toHaveBeenCalledTimes(2));

  expect(reads.most).toBe(4);
});

it("says how many traces an export could not read, and reads only those at the next press", async () => {
  const down = new Set(["a-1", "a-2"]);
  const { reads, choose } = countReads(["a"], 3, async (read) => { if (down.has(read)) throw new TypeError("Failed to fetch"); });
  choose(["a"]);
  mount("dataset");
  const user = userEvent.setup();
  /** Press Export and wait for file number *file*. */
  const press = async (file: number) => {
    reads.asked.length = 0;
    await user.click(screen.getByRole("button", { name: "Export CSV (1)" }));
    await waitFor(() => expect(reads.click).toHaveBeenCalledTimes(file));
    return [...reads.asked].sort();
  };
  await screen.findByRole("button", { name: "Export CSV (1)" });

  // The file is saved all the same, and each failed read was asked once more.
  expect(await press(1)).toEqual(["a", "a-1", "a-1", "a-2", "a-2", "a-3"]);
  expect(screen.getByRole("alert")).toHaveTextContent("2 traces could not be read. Export again to try them.");

  down.delete("a-1");
  expect(await press(2)).toEqual(["a-1", "a-2", "a-2"]);
  expect(screen.getByRole("alert")).toHaveTextContent("1 trace could not be read. Export again to try it.");

  down.delete("a-2");
  expect(await press(3)).toEqual(["a-2"]);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  // With nothing failed, the answer is kept as before.
  expect(await press(4)).toEqual([]);
});

it("counts a trial that two rows share once", async () => {
  const { reads, choose } = countReads(["a", "b"], 1, async (read) => { if (read === "a-1") throw new TypeError("Failed to fetch"); }, () => ["a-1"]);
  choose(["a", "b"]);
  mount("dataset");
  await userEvent.setup().click(await screen.findByRole("button", { name: "Export CSV (2)" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("1 trace could not be read.");
  expect(reads.asked.filter((read) => read === "a-1")).toHaveLength(4);
});

it("clears the failed export warning when its lineup changes", async () => {
  const { choose } = countReads(["a", "b"], 1, async (read) => { if (read === "a-1") throw new TypeError("Failed to fetch"); });
  choose(["a", "b"]);
  mount("dataset");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Export CSV (2)" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("1 trace could not be read.");
  await user.click(screen.getByRole("button", { name: "Remove Model a xhigh" }));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("keeps to four requests while every trace read is asked twice", async () => {
  const { reads, choose } = countReads(["a", "b"], 6, async (read, again) => {
    await new Promise((done) => setTimeout(done, 0));
    if (read.includes("-") && !again) throw new TypeError("Failed to fetch");
  });
  choose(["a", "b"]);
  mount("dataset");
  await userEvent.setup().click(await screen.findByRole("button", { name: "Export CSV (2)" }));
  await waitFor(() => expect(reads.click).toHaveBeenCalledTimes(1));

  expect(reads.asked).toHaveLength(26);
  expect(reads.most).toBe(4);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("says why an export failed and lets the user try again", async () => {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  vi.mocked(buildExport).mockImplementationOnce(() => { throw new Error("trace read failed"); });
  const user = userEvent.setup();
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&compare=${LOW_ROW}&baseline=${XHIGH_ROW}`);
  mount("custom");
  await user.click(await screen.findByRole("button", { name: "Export CSV (2)" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("trace read failed");
  expect(click).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Export CSV (2)" })).toBeEnabled();
  click.mockRestore();
});

it("lists one row per model and reasoning setting of the selected group, without reading the run list", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  mount("custom");
  await userEvent.setup().click(await screen.findByRole("tab", { name: "SE Analyze" }));
  const rows = await screen.findByRole("table", { name: "Model rows" });
  expect(screen.getByText(/SE Analyze reads every graded attempt a row pools/)).toBeVisible();
  expect(rows.querySelector("thead")).toHaveClass("sticky", "top-0", "bg-elev");
  expectColumnHeaders(await within(rows).findByRole("cell", { name: "xhigh" }), ["Model", "Harness / version", "Reasoning", "Graded", "Analysis"]);
  for (const effort of ["xhigh", "low", "medium"]) expect(await within(rows).findByRole("cell", { name: effort })).toBeInTheDocument();
  expect(screen.getByRole("combobox", { name: "Leaderboard group" })).toHaveValue("00000000-0000-0000-0000-000000000000");
  expect(fetchRunGroups).not.toHaveBeenCalled();
});

it("reads the group's stored board once, for the partition the leaderboard shows, and no row's metrics", async () => {
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&baseline=${XHIGH_ROW}`);
  mount("custom");
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeInTheDocument();
  expect(fetchAnalyzeBoard).toHaveBeenCalledExactlyOnceWith({ kind: "custom", id: FIRST, groupId: groupsSummary.groups[0].group_id, partitionId: groupPage.partition_id }, expect.any(AbortSignal));
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
});

it("pages a group with more model rows than one leaderboard page holds", async () => {
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : { ...groupPage, total: 51, limit: 50 });
  onTestFinished(() => { vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : groupPage); });
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  const pages = await screen.findByRole("navigation", { name: "Model row pages" });
  expect(pages).toHaveTextContent("1–50 of 51");
  await user.click(within(pages).getByRole("button", { name: "Next" }));
  await waitFor(() => expect(vi.mocked(fetchCustomBenchmarkJson).mock.calls.some(([path]) => String(path).includes("offset=50"))).toBe(true));
});

it("reads the stored board again on Refresh, as no Zero score revision moves without Zero", async () => {
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&baseline=${XHIGH_ROW}`);
  const user = userEvent.setup();
  mount("custom");
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeInTheDocument();
  expect(fetchAnalyzeBoard).toHaveBeenCalledTimes(1);
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(fetchAnalyzeBoard).toHaveBeenCalledTimes(2));
});

it("keeps refreshed selections unresolved until every leaderboard page confirms a row is absent", async () => {
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  let first: typeof groupPage = { ...groupPage, total: 51, limit: 50 };
  const second = { ...groupPage, items: [], incomplete: [], offset: 50, total: 51, limit: 50 };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : path.includes("offset=50") ? second : first);
  onTestFinished(() => { vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : groupPage); });
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}`);
  const user = userEvent.setup();
  mount("custom");
  await user.click(within(await screen.findByRole("navigation", { name: "Model row pages" })).getByRole("button", { name: "Next" }));
  await waitFor(() => expect(vi.mocked(fetchCustomBenchmarkJson).mock.calls.some(([path]) => String(path).includes("offset=50"))).toBe(true));
  // An edit drops the xhigh row from page one while the viewer is on page two.
  first = { ...first, items: first.items.filter((row) => row !== xhigh) };
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  await screen.findByText("Load the remaining pages to resolve selected rows before updating the Task QA selection.");
  expect(new URL(window.location.href).searchParams.getAll("compare")).toContain(XHIGH_ROW);
  await user.click(within(await screen.findByRole("navigation", { name: "Model row pages" })).getByRole("button", { name: "Previous" }));
  await waitFor(() => expect(new URL(window.location.href).searchParams.getAll("compare")).not.toContain(XHIGH_ROW));
});

it.each([true, false])("counts a run an older picker saved as its model row on the board; row ticked too: %s", async (rowToo) => {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const run = `${XHIGH_ROW}/run:${xhigh.evidence[0].group_id}`;
  const user = userEvent.setup();
  window.history.replaceState(null, "", `/?view=analyze${rowToo ? `&compare=${XHIGH_ROW}` : ""}&compare=${encodeURIComponent(run)}&baseline=${XHIGH_ROW}`);
  mount("custom");
  expect(await screen.findByText(/One run group: every chart shows it/)).toBeInTheDocument();
  // The saved pick stays in the URL for SE Analyze; only a lineup change saves the row in its place.
  expect(new URL(window.location.href).searchParams.getAll("compare")).toEqual(rowToo ? [XHIGH_ROW, run] : [run]);
  await user.click(await screen.findByRole("button", { name: "Export CSV (1)" }));
  await waitFor(() => expect(buildExport).toHaveBeenCalled());
  const trials = vi.mocked(buildExport).mock.calls.at(-1)![0].flatMap((report) => report.executions.map((e) => e.trial_id));
  expect(trials).toHaveLength(new Set(trials).size);
  expect(new Set(trials)).toEqual(new Set(xhigh.evidence.filter((item) => item.included).map((item) => item.trial_id)));
});

it("exports a board selection without the SE Analyze row filter the board does not apply", async () => {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const user = userEvent.setup();
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}`);
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  await user.type(screen.getByRole("textbox", { name: "Filter runs by task, version, model, harness or date" }), "xhigh");
  await user.click(screen.getByRole("tab", { name: "Metrics" }));
  await user.click(await screen.findByRole("button", { name: "Export CSV (1)" }));
  await waitFor(() => expect(buildExport).toHaveBeenLastCalledWith(expect.any(Array), expect.objectContaining({ filter: "" })));
});

it("puts SE analyze and a row's report on every row, with nothing to select or baseline", async () => {
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&baseline=${XHIGH_ROW}`);
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  await waitFor(() => expect(screen.getAllByText("Analyze control")).toHaveLength(groupPage.items.length + groupPage.incomplete.length));
  expect(screen.queryByRole("checkbox", { name: /^Select / })).toBeNull();
  expect(screen.queryByRole("radio", { name: /^Baseline / })).toBeNull();
  expect(screen.queryByRole("button", { name: /Run SE Analyze/ })).toBeNull();
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  // A one-run row is that run, so the reports made on it before rows existed still show.
  const targets = screen.getAllByText("Analyze control").map((control) => JSON.parse(control.getAttribute("data-target")!));
  expect(targets).toContainEqual({ kind: "run_group", groupId: xhigh.evidence[0].group_id });
  await waitFor(() => expect(document.querySelectorAll("[data-launchable='true']")).toHaveLength(targets.length));
});

it("analyzes a row pooled from several runs by its jobs, launchable only when the viewer submitted every run", async () => {
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const other = { group_id: "c2b1d0e4-8d7a-4b5f-9e2c-1a3b4c5d6e7f", job_id: "d3c2b1a0-9e8d-4c7b-8a6f-5e4d3c2b1a09" };
  const page = { ...groupPage, items: groupPage.items.map((row) => row !== xhigh ? row : { ...row, evidence: row.evidence.map((item, index) => index === 2 ? { ...item, ...other, included: false } : item) }) };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.includes("/leaderboard?") ? page : groupsResponse(path));
  onTestFinished(() => { vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : groupPage); });
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  const target = JSON.stringify({ kind: "jobs", jobIds: [xhigh.evidence[0].job_id, other.job_id], trialIds: xhigh.evidence.map((item) => item.trial_id).sort() });
  const pooled = await waitFor(() => screen.getAllByText("Analyze control").find((control) => control.getAttribute("data-target") === target)!);
  await waitFor(() => expect(screen.getAllByText("Analyze control").some((control) => control.getAttribute("data-launchable") === "true")).toBe(true));
  expect(ownReads()).toHaveLength(1);
  expect(fetchRunGroup).not.toHaveBeenCalled();
  expect(pooled).toHaveAttribute("data-launchable", "false");
  expect(within(pooled.closest("tr")!).getByRole("button", { name: "View analysis" })).toBeVisible();
});

it("analyzes a run that feeds several rows by each row's own trials, not the whole run or its jobs", async () => {
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const shared = xhigh.evidence[0].group_id;
  // One run group that launched both targets pools into both model rows.
  const page = { ...groupPage, items: groupPage.items.map((row) => row === xhigh ? row : { ...row, evidence: row.evidence.map((item) => ({ ...item, group_id: shared })) }) };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.includes("/leaderboard?") ? page : groupsResponse(path));
  onTestFinished(() => { vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : groupPage); });
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  const targets = (await screen.findAllByText("Analyze control")).map((control) => JSON.parse(control.getAttribute("data-target")!));
  expect(targets).not.toContainEqual({ kind: "run_group", groupId: shared });
  // The shared run's jobs hold every model's trials, so the row names its own.
  expect(targets).toContainEqual({ kind: "jobs", jobIds: [xhigh.evidence[0].job_id], trialIds: xhigh.evidence.map((item) => item.trial_id).sort() });
});

it("keeps the selection's Task QA handoff while a row's report is viewed", async () => {
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const low = groupPage.items.find((row) => row.configuration.reasoning_effort === "low")!;
  const original = vi.mocked(fetchAnalyses).getMockImplementation()!;
  vi.mocked(fetchAnalyses).mockImplementation(async (target, ...args) => (await original(target, ...args)).map((analysis) => ({ ...analysis, analysisId: target.kind === "run_group" && target.groupId === low.evidence[0].group_id ? OLDER : NEWER })));
  onTestFinished(() => { vi.mocked(fetchAnalyses).mockImplementation(original); });
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&baseline=${XHIGH_ROW}`);
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  const handedOff = () => JSON.parse(localStorage.getItem(`ge.task-qa-analyze:dev-contributor:${FIRST}`) ?? "null")?.analysis_ids;
  await waitFor(() => expect(handedOff()).toEqual([NEWER]));
  const index = screen.getAllByText("Analyze control").findIndex((control) => control.getAttribute("data-target")!.includes(low.evidence[0].group_id));
  await user.click(screen.getAllByRole("button", { name: "View analysis" })[index]);
  expect(await screen.findByRole("heading", { name: "gpt-6-luna · codex@0.162.1 · low" })).toBeInTheDocument();
  await waitFor(() => expect(fetchAnalyses).toHaveBeenCalledWith({ kind: "run_group", groupId: low.evidence[0].group_id }, expect.anything()));
  expect(handedOff()).toEqual([NEWER]);
  expect(xhigh.evidence[0].group_id).not.toBe(low.evidence[0].group_id);
});

it("shows no report below the SE Analyze table until a row's View analysis is clicked, whatever Metrics selected", async () => {
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&baseline=${XHIGH_ROW}`);
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  await screen.findAllByText("Analyze control");
  expect(screen.queryByRole("heading", { name: "gpt-6-luna · codex@0.162.1 · xhigh" })).toBeNull();
  expect(screen.queryByText(/No completed SE Analyze report yet/)).toBeNull();
});

it("closes a viewed report when the workspace tab changes", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  await user.click((await screen.findAllByRole("button", { name: "View analysis" }))[0]);
  const heading = await screen.findByRole("heading", { name: /gpt-6-luna · codex@0\.162\.1/ });
  await user.click(screen.getByRole("tab", { name: "Metrics" }));
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  await screen.findAllByText("Analyze control");
  expect(screen.queryByRole("heading", { name: heading.textContent! })).toBeNull();
});

it("lets no row claim a whole run when the group spans more than one leaderboard page", async () => {
  const page = { ...groupPage, total: groupPage.items.length + 50, limit: 50 };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.includes("/leaderboard?") ? page : groupsResponse(path));
  onTestFinished(() => { vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : groupPage); });
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  const targets = (await screen.findAllByText("Analyze control")).map((control) => JSON.parse(control.getAttribute("data-target")!));
  expect(targets.length).toBeGreaterThan(0);
  for (const target of targets) expect(target.kind).toBe("jobs");
});

it("shows a row's newest report when it is viewed again after a launch added one", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const view = async () => {
    const index = (await screen.findAllByText("Analyze control")).findIndex((control) => control.getAttribute("data-target")!.includes(xhigh.evidence[0].group_id));
    await user.click(screen.getAllByRole("button", { name: "View analysis" })[index]);
  };
  await view();
  await waitFor(() => expect(fetchAnalysis).toHaveBeenCalledWith(xhigh.evidence[0].group_id, expect.anything()));
  const original = vi.mocked(fetchAnalyses).getMockImplementation()!;
  vi.mocked(fetchAnalyses).mockImplementation(async (target, ...args) => (await original(target, ...args)).map((analysis) => ({ ...analysis, analysisId: NEWER })));
  onTestFinished(() => { vi.mocked(fetchAnalyses).mockImplementation(original); });
  await user.click(screen.getByRole("tab", { name: "Metrics" }));
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  await view();
  await waitFor(() => expect(fetchAnalysis).toHaveBeenCalledWith(NEWER, expect.anything()));
});

it("reloads the open row's report when that row launches a new analysis", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const index = (await screen.findAllByText("Analyze control")).findIndex((control) => control.getAttribute("data-target")!.includes(xhigh.evidence[0].group_id));
  await user.click(screen.getAllByRole("button", { name: "View analysis" })[index]);
  await waitFor(() => expect(fetchAnalysis).toHaveBeenCalledWith(xhigh.evidence[0].group_id, expect.anything()));
  const original = vi.mocked(fetchAnalyses).getMockImplementation()!;
  vi.mocked(fetchAnalyses).mockImplementation(async (target, ...args) => (await original(target, ...args)).map((analysis) => ({ ...analysis, analysisId: NEWER })));
  onTestFinished(() => { vi.mocked(fetchAnalyses).mockImplementation(original); });
  await user.click(screen.getAllByRole("button", { name: "Launched" })[index]);
  await waitFor(() => expect(fetchAnalysis).toHaveBeenCalledWith(NEWER, expect.anything()));
});

it("closes a viewed report when the comparison it was opened in changes", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  await user.click((await screen.findAllByRole("button", { name: "View analysis" }))[0]);
  const heading = await screen.findByRole("heading", { name: /gpt-6-luna · codex@0\.162\.1/ });
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(screen.queryByRole("heading", { name: heading.textContent! })).toBeNull());
});

it("shows the analysis picked on a row below the table and keeps the pick in the URL", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const index = (await screen.findAllByText("Analyze control")).findIndex((control) => control.getAttribute("data-target")!.includes(xhigh.evidence[0].group_id));
  await user.click(screen.getAllByRole("button", { name: "Pick older" })[index]);
  expect(await screen.findByRole("heading", { name: "gpt-6-luna · codex@0.162.1 · xhigh" })).toBeInTheDocument();
  await waitFor(() => expect(new URL(window.location.href).searchParams.getAll("analysis")).toEqual([`${XHIGH_ROW}:55555555-5555-4555-8555-555555555555`]));
});

it("shows a row's report below the table when its View analysis is clicked", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  expect(screen.queryByRole("heading", { name: "gpt-6-luna · codex@0.162.1 · xhigh" })).toBeNull();
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const index = screen.getAllByText("Analyze control").findIndex((control) => control.getAttribute("data-target")!.includes(xhigh.evidence[0].group_id));
  await user.click(screen.getAllByRole("button", { name: "View analysis" })[index]);
  expect(await screen.findByRole("heading", { name: "gpt-6-luna · codex@0.162.1 · xhigh" })).toBeInTheDocument();
  await waitFor(() => expect(fetchAnalyses).toHaveBeenCalledWith({ kind: "run_group", groupId: xhigh.evidence[0].group_id }, expect.anything()));
});

/** Bug (principal, 2026-10-19): the report rendered below the fold, so View analysis looked unclickable. */
it("brings a row's report into view and marks its row on every View analysis click", async () => {
  const scrolled = vi.fn(function (this: Element) { return this; });
  Object.defineProperty(Element.prototype, "scrollIntoView", { configurable: true, value: scrolled });
  onTestFinished(() => void delete (Element.prototype as Partial<Element>).scrollIntoView);
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const index = (await screen.findAllByText("Analyze control")).findIndex((control) => control.getAttribute("data-target")!.includes(xhigh.evidence[0].group_id));
  await user.click(screen.getAllByRole("button", { name: "View analysis" })[index]);
  const heading = await screen.findByRole("heading", { name: "gpt-6-luna · codex@0.162.1 · xhigh" });
  await waitFor(() => expect(scrolled.mock.contexts.some((el) => (el as Element).contains(heading))).toBe(true));
  expect(screen.getAllByText("Analyze control")[index].closest("tr")).toHaveAttribute("aria-current", "true");
  const before = scrolled.mock.calls.length;
  await user.click(screen.getAllByRole("button", { name: "View analysis" })[index]);
  await waitFor(() => expect(scrolled.mock.calls.length).toBeGreaterThan(before));
});

it("shows a public benchmark's stored board on Metrics and exports its lineup by trials, naming no runs", async () => {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  // A public board stores each run group's trials but no runs, which the community pool has none of.
  const board = { ...BOARD_READ, board: { ...BOARD_READ.board, configurations: BOARD_READ.board.configurations.map(({ trial_runs: _, ...c }) => c) } };
  vi.mocked(fetchAnalyzeBoard).mockResolvedValueOnce(board as never);
  const [xhigh] = board.board.configurations;
  window.history.replaceState(null, "", `/?view=analyze&lineup=${encodeURIComponent(`row:${xhigh.id}`)}&compare=${FIRST}`);
  const user = userEvent.setup();
  mount("dataset");
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeInTheDocument();
  // A dataset group's page has one partition, "", which the board read names.
  expect(fetchAnalyzeBoard).toHaveBeenCalledExactlyOnceWith({ kind: "dataset", id: FIRST, groupId: DATASET_GROUPS.groups[0].group_id, partitionId: "" }, expect.any(AbortSignal));
  expect(screen.queryByText(/Choose runs and baseline/)).not.toBeInTheDocument();
  expect(fetchRunGroups).not.toHaveBeenCalled();
  await user.click(await screen.findByRole("button", { name: "Export CSV (1)" }));
  await waitFor(() => expect(buildExport).toHaveBeenCalled());
  expect(fetchTrialSetObservability).toHaveBeenCalledWith(`row:${xhigh.id}`, [...xhigh.trial_ids].sort(), expect.any(AbortSignal));
  expect(buildExport).toHaveBeenLastCalledWith(expect.any(Array), expect.objectContaining({ runIds: [] }));
  expect(vi.mocked(buildExport).mock.lastCall![0].flatMap((report) => report.executions.map((e) => e.lineage))).toEqual(xhigh.trial_ids.map(() => undefined));
});

/** Answer a public benchmark's group page as *held* says, never or normally; every other path keeps its recorded answer. */
function holdRows(held: boolean) {
  const rows = /^\/datasets\/[^/]+\/leaderboard\/groups\/[^/]+\/leaderboard/;
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => held && rows.test(path) ? new Promise(() => undefined) : groupsResponse(path));
}

/** How each row of the shared mark table puts a public benchmark's Analyze page in its state. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "public rows pending": async () => {
    holdRows(true);
    mount("dataset");
    await waitFor(() => expect(vi.mocked(fetchCustomBenchmarkJson).mock.calls.some(([path]) => String(path).includes("/leaderboard/groups/"))).toBe(true));
  },
  "public rows read": async () => {
    mount("dataset");
    await screen.findByRole("heading", { name: "Outcome and quality" });
  },
  "run list read, rows pending": async () => {
    holdRows(true);
    mount("dataset");
    await openAnalyze();
    await screen.findByText(/Choose runs and baseline/);
  },
};

it("has an arrangement for every benchmark-analyze row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("benchmark-analyze").map((row) => row.state).sort());
});

it.each(markCases("benchmark-analyze"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh(`/?view=analyze&compare=${FIRST}`);
  await MARK_STATES[state]!();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});

it("shows a public benchmark with no saved group a create prompt and reads no page or board", async () => {
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => groupsResponse(path, { ...DATASET_GROUPS, groups: [] }));
  mount("dataset");
  expect(await screen.findByText(/No run group yet/)).toBeInTheDocument();
  expect(screen.queryByRole("combobox", { name: "Leaderboard group" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Create group" })).toBeEnabled();
  expect(screen.queryByRole("button", { name: "Leaderboard settings" })).not.toBeInTheDocument();
  expect(fetchAnalyzeBoard).not.toHaveBeenCalled();
  expect(vi.mocked(fetchCustomBenchmarkJson).mock.calls.some(([path]) => path.includes("/leaderboard?"))).toBe(false);
});

it("lists a public benchmark's public groups before the viewer's own, and a non-admin creates only a custom group", async () => {
  const user = userEvent.setup();
  mount("dataset");
  const picker = await screen.findByRole("combobox", { name: "Leaderboard group" });
  expect(within(picker).getAllByRole("option").map((o) => o.textContent)).toEqual([`${DATASET_GROUPS.groups[0].name} · public`, `${DATASET_GROUPS.groups[1].name} · yours`]);
  // The public group is an admin's to change; any signed-in viewer may still create one of their own.
  expect(screen.getByRole("button", { name: "Edit group" })).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "Create group" }));
  expect(await screen.findByRole("heading", { name: "Create group" })).toBeInTheDocument();
  expect(screen.queryByRole("combobox", { name: "Who sees this group" })).not.toBeInTheDocument();
  expect(within(screen.getByRole("combobox", { name: "Task version comparisons" })).getAllByRole("option").map((o) => o.textContent)).toEqual(["Combine allowed versions"]);
});

it("offers an admin the audience of a new public benchmark group, public by default", async () => {
  const user = userEvent.setup();
  mount("dataset", undefined, identityStore.PRESETS.admin);
  await user.click(await screen.findByRole("button", { name: "Create group" }));
  expect(await screen.findByRole("combobox", { name: "Who sees this group" })).toHaveValue("public");
});

it("saves a non-admin's duplicate of a public group as their own custom group and selects it", async () => {
  const user = userEvent.setup();
  mount("dataset");
  await user.click(await screen.findByRole("button", { name: "Duplicate group" }));
  const name = await screen.findByRole("textbox", { name: "Group name" });
  expect(name).toHaveValue(`${DATASET_GROUPS.groups[0].name} copy`);
  await user.click(screen.getByRole("button", { name: "Save group and recalculate" }));
  await waitFor(() => expect(fetchCustomBenchmarkJson).toHaveBeenCalledWith(`/datasets/${FIRST}/leaderboard/groups`, expect.objectContaining({ method: "POST" })));
  const [, init] = vi.mocked(fetchCustomBenchmarkJson).mock.calls.find(([, i]) => i?.method === "POST")!;
  const body = JSON.parse(String(init!.body));
  expect(body.kind).toBe("custom");
  expect(body.group.name).toBe(`${DATASET_GROUPS.groups[0].name} copy`);
  expect(body.group.group_id).not.toBe(DATASET_GROUPS.groups[0].group_id);
  expect(body.group.harness_models).toEqual(PUBLIC_GROUP_MODELS);
  await waitFor(() => expect(new URLSearchParams(window.location.search).get("leaderboard_group")).toBe(body.group.group_id));
});

it("deletes a viewer's own group from a public benchmark after a confirm, never the public one, and offers no delete on a custom benchmark", async () => {
  const user = userEvent.setup();
  mount("dataset");
  const [publicGroup, own] = DATASET_GROUPS.groups;
  // The public group is an admin's to remove.
  expect(await screen.findByRole("button", { name: "Delete group" })).toBeDisabled();
  await user.selectOptions(screen.getByRole("combobox", { name: "Leaderboard group" }), own.group_id);
  await user.click(screen.getByRole("button", { name: "Delete group" }));
  expect(fetchCustomBenchmarkJson).not.toHaveBeenCalledWith(expect.anything(), expect.objectContaining({ method: "DELETE" }));
  await user.click(screen.getByRole("button", { name: `Delete “${own.name}”` }));
  await waitFor(() => expect(fetchCustomBenchmarkJson).toHaveBeenCalledWith(`/datasets/${FIRST}/leaderboard/groups/${own.group_id}`, expect.objectContaining({ method: "DELETE" })));
  // The list is read again and the page falls back to the first group.
  await waitFor(() => expect(new URLSearchParams(window.location.search).get("leaderboard_group")).toBeNull());
  expect(publicGroup.kind).toBe("public");
});

it("offers the available groups when a link names one this viewer cannot see", async () => {
  // Another user's custom group in a shared link, or one deleted in another session.
  const unseen = "9d1b69f9-d012-49da-a0c1-5133d6f1e456";
  window.history.replaceState(null, "", `/?view=analyze&compare=&leaderboard_group=${unseen}`);
  const user = userEvent.setup();
  mount("dataset");
  const [publicGroup] = DATASET_GROUPS.groups;
  await user.click(await screen.findByRole("button", { name: "Show available groups" }));
  await waitFor(() => expect(new URLSearchParams(window.location.search).get("leaderboard_group")).toBeNull());
  await waitFor(() => expect(fetchAnalyzeBoard).toHaveBeenCalledWith(expect.objectContaining({ kind: "dataset", groupId: publicGroup.group_id }), expect.any(AbortSignal)));
  expect(screen.queryByRole("button", { name: "Show available groups" })).not.toBeInTheDocument();
});

it("offers no group delete on a custom benchmark, which saves its whole list", async () => {
  mount("custom");
  expect(await screen.findByRole("button", { name: "Duplicate group" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Delete group" })).not.toBeInTheDocument();
});

it("keeps a public board's lineup and SE Analyze's runs apart, and drops an old run pick from the lineup", async () => {
  const [xhigh] = BOARD_READ.board.configurations;
  // An old public Metrics link names runs in `compare`; the board reads its lineup only from `lineup`.
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&baseline=${FIRST}`);
  const user = userEvent.setup();
  mount("dataset");
  expect(await screen.findByText("No run group chosen", { exact: false })).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "+ Add run group" }));
  await user.click(screen.getByRole("checkbox", { name: labelFor(xhigh) }));
  await waitFor(() => expect(new URLSearchParams(window.location.search).getAll("lineup")).toEqual([`row:${xhigh.id}`]));
  await openAnalyze();
  expect(await screen.findByText(/Choose runs and baseline · 1 selected/)).toBeInTheDocument();
  await user.click(screen.getByRole("tab", { name: "Metrics" }));
  await openAnalyze();
  const params = new URLSearchParams(window.location.search);
  expect([params.getAll("lineup"), params.getAll("compare")]).toEqual([[`row:${xhigh.id}`], [FIRST]]);
});


/** A custom benchmark's model rows show the same cap and scroll inside a four-row viewport. */
it("caps the board's lineup at 20 configurations, and SE Analyze has no selection to cap", async () => {
  const [base] = groupPage.items;
  const items = Array.from({ length: 9 }, (_, index) => ({ ...base, configuration_id: `sha256:cap-${index}`,
    configuration: { ...base.configuration, reasoning_effort: `effort-${index}` } }));
  const page = { ...groupPage, items, total: items.length };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.includes("/leaderboard?") ? page : groupsResponse(path));
  onTestFinished(() => { vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : groupPage); });
  window.history.replaceState(null, "", `/?view=analyze&${items.slice(0, 8).map((item) => `compare=row:${item.configuration_id}`).join("&")}`);
  mount("custom");
  expect(await screen.findByText(/Up to 20\./)).toBeInTheDocument();
  expect(screen.queryByRole("table", { name: "Model rows" })).toBeNull();
  await userEvent.setup().click(screen.getByRole("tab", { name: "SE Analyze" }));
  // Each SE Analyze row launches and views its own analysis, so there is nothing to tick or cap.
  const rows = await screen.findByRole("region", { name: "Model rows" });
  expect(within(rows).queryByRole("columnheader", { name: /^Select/ })).toBeNull();
  expect(screen.queryByRole("checkbox", { name: /^Select / })).toBeNull();
  expect(rows.querySelector("thead")).toHaveClass("sticky", "top-0");
});

/** Analysis status does not load unused live snapshots, even for an oversized shared selection. */
it.each([true, false])("reads Analysis status without live snapshots; saved report: %s", async (savedExists) => {
  const original = vi.mocked(fetchRunGroups).getMockImplementation()!;
  const analyses = vi.mocked(fetchAnalyses).getMockImplementation()!;
  const page = await original({ kind: "custom", id: FIRST }, { limit: 200, offset: 0 }, new AbortController().signal);
  const items = Array.from({ length: 9 }, (_, index) => ({ ...page.items[0], groupId: `analysis-${index}` }));
  vi.mocked(fetchRunGroups).mockResolvedValue({ ...page, items, total: items.length });
  if (!savedExists) vi.mocked(fetchAnalyses).mockResolvedValue([]);
  onTestFinished(() => { vi.mocked(fetchRunGroups).mockImplementation(original); vi.mocked(fetchAnalyses).mockImplementation(analyses); });
  window.history.replaceState(null, "", `/?view=analyze&${items.map((item) => `compare=${item.groupId}`).join("&")}`);
  mount();
  await openAnalyze();
  if (savedExists) await waitFor(() => expect(screen.getAllByRole("button", { name: "Use recommendations" })).toHaveLength(9));
  else await waitFor(() => expect(screen.getAllByText(/No completed SE Analyze report yet/)).toHaveLength(9));
  // Each shown report reads its own summary; no saved metrics and no report-files panel load.
  expect(vi.mocked(fetchAnalysisFile).mock.calls.map(([, path]) => path)).toEqual(savedExists ? Array(9).fill("SUMMARY.md") : []);
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
  expect(loadRunTraces).not.toHaveBeenCalled();
});

/** Failed or unfinished groups are not completed comparison candidates, even from saved URLs. */
it("excludes failed and in-progress groups and removes their saved selections", async () => {
  const original = vi.mocked(fetchRunGroups).getMockImplementation()!;
  const page = await original({ kind: "custom", id: FIRST });
  vi.mocked(fetchRunGroups).mockResolvedValueOnce({ ...page, items: [page.items[0],
    { ...page.items[1], progress: { ...page.items[1].progress, succeededCount: 0, failedCount: 6 }, attempts: { ...page.items[1].attempts, scoredCount: 0, failedCount: 6 } },
    { ...page.items[2], progress: { ...page.items[2].progress, cancelledCount: 0, runningCount: 6 }, attempts: { ...page.items[2].attempts, scoredCount: 0 } },
  ] });
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&compare=${SECOND}&compare=${CANCELLED}&baseline=${SECOND}`);
  mount();
  await openAnalyze();
  await screen.findByText(/Choose runs and baseline · 1 selected/);
  expect(screen.queryByRole("checkbox", { name: new RegExp(SECOND) })).not.toBeInTheDocument();
  expect(screen.queryByRole("checkbox", { name: new RegExp(CANCELLED) })).not.toBeInTheDocument();
  await waitFor(() => expect(new URLSearchParams(window.location.search).getAll("compare")).toEqual([FIRST]));
  expect(new URLSearchParams(window.location.search).get("baseline")).toBe(FIRST);
});

it("falls back to the default row when none of a saved selection's rows remain, instead of saving an empty pick", async () => {
  // A selection saved on another group, or of rows since removed, names nothing on this page.
  window.history.replaceState(null, "", "/?view=analyze&compare=run-group-no-longer-listed");
  mount();
  await openAnalyze();
  await waitFor(() => expect(new URLSearchParams(window.location.search).has("compare")).toBe(false));
  expect(await screen.findByText(/Choose runs and baseline · 1 selected/)).toBeInTheDocument();
  const saved = Object.keys(localStorage).filter((key) => key.startsWith("ge.analyze-selection:")).map((key) => localStorage.getItem(key) ?? "");
  expect(saved.some((value) => new URLSearchParams(value).has("compare"))).toBe(false);
});

/** Task revisions are visible and searchable without inspecting UUIDs or raw JSON. */
it("shows and filters the task versions actually run", async () => {
  const user = userEvent.setup();
  mount();
  await openAnalyze();
  await screen.findByText(/Choose runs and baseline/);
  expect(await screen.findByText("code-review/ge-d02 · v4")).toBeInTheDocument();
  expect(screen.getByText("code-review/ge-d02 · v5")).toBeInTheDocument();
  await user.type(screen.getByRole("textbox", { name: /Filter runs/ }), "ge-d02 v5");
  expect(screen.queryByRole("checkbox", { name: new RegExp(FIRST) })).not.toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: new RegExp(SECOND) })).toBeInTheDocument();
});

it("restores selected runs and baseline when returning without selection parameters", async () => {
  const user = userEvent.setup();
  const view = mount();
  await openAnalyze();
  await screen.findByText(/Choose runs and baseline · 2 selected/);
  await user.click(screen.getByText(/Choose runs and baseline/));
  await user.click(screen.getByRole("checkbox", { name: new RegExp(`Select .*${FIRST}`) }));
  view.rerender(<BenchmarkAnalyze source={{ kind: "custom", id: FIRST }} />);
  await waitFor(() => expect(new URLSearchParams(window.location.search).get("baseline")).toBe(SECOND));
  view.unmount();
  window.history.replaceState(null, "", "/?view=analyze");
  mount();
  await waitFor(() => expect(new URLSearchParams(window.location.search).getAll("compare")).toEqual([SECOND]));
  expect(new URLSearchParams(window.location.search).get("baseline")).toBe(SECOND);
});

it("remembers an explicitly empty selection without overriding a shared URL", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const view = mount();
  await openAnalyze();
  await screen.findByText(/Choose runs and baseline · 0 selected/);
  view.unmount();
  window.history.replaceState(null, "", "/?view=analyze");
  const restored = mount();
  await waitFor(() => expect(new URLSearchParams(window.location.search).has("compare")).toBe(true));
  expect(new URLSearchParams(window.location.search).get("compare")).toBe("");
  restored.unmount();
  window.history.replaceState(null, "", `/?view=analyze&compare=${SECOND}&baseline=${SECOND}`);
  mount();
  await openAnalyze();
  await screen.findByText(/Choose runs and baseline · 1 selected/);
  expect(new URLSearchParams(window.location.search).getAll("compare")).toEqual([SECOND]);
});


it("combines matching completed rounds while separating harness and task versions", async () => {
  const original = vi.mocked(fetchRunGroups).getMockImplementation()!;
  const page = await original({ kind: "custom", id: FIRST }, { limit: 200, offset: 0 }, new AbortController().signal);
  const items = [page.items[0], { ...page.items[0], groupId: "repeat-two", nAttempts: 1, targets: [{ ...page.items[0].targets[0], credentialSource: "byo_api_key" as const }] }, { ...page.items[0], groupId: "repeat-three", nAttempts: 3, targets: [{ ...page.items[0].targets[0], credentialSource: "platform" as const }] }, page.items[1],
    { ...page.items[0], groupId: "other-harness", targets: [{ ...page.items[0].targets[0], harnessVersion: "2" }] }];
  vi.mocked(fetchRunGroups).mockResolvedValue({ ...page, items, total: items.length });
  onTestFinished(() => { vi.mocked(fetchRunGroups).mockImplementation(original); });
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const view = mount();
  const user = userEvent.setup();
  await openAnalyze();
  await screen.findByText(/Choose runs and baseline/);
  await user.click(screen.getByText(/Choose runs and baseline/));
  const combined = await screen.findByRole("checkbox", { name: /Select all 3 rounds/ });
  await user.click(combined);
  view.rerender(<BenchmarkAnalyze source={{ kind: "dataset", id: FIRST }} />);
  expect(new URLSearchParams(window.location.search).getAll("compare")).toEqual([FIRST, "repeat-two", "repeat-three"]);
  expect(screen.getByRole("checkbox", { name: /other-harness/ })).not.toBeChecked();
  expect(screen.getByRole("checkbox", { name: new RegExp(`Select .*${SECOND}`) })).not.toBeChecked();
  await user.click(screen.getByText("3 rounds"));
  expect(screen.getByRole("checkbox", { name: /repeat-two/ })).toBeChecked();
});


it("does not save an automatic default or fight another tab's selection", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  const view = mount();
  await openAnalyze();
  await screen.findByText(/Choose runs and baseline · 1 selected/);
  expect(Object.keys(localStorage).filter((key) => key.startsWith("ge.analyze-selection:"))).toEqual([]);
  view.unmount();
  window.history.replaceState(null, "", `/?compare=${FIRST}&baseline=${FIRST}`);
  mount();
  await openAnalyze();
  await screen.findByText(/Choose runs and baseline · 1 selected/);
  const key = Object.keys(localStorage).find((key) => key.startsWith("ge.analyze-selection:"))!;
  const other = `compare=${SECOND}&baseline=${SECOND}`;
  act(() => {
    localStorage.setItem(key, other);
    window.dispatchEvent(new StorageEvent("storage", { key, newValue: other }));
  });
  await waitFor(() => expect(localStorage.getItem(key)).toBe(other));
  expect(new URLSearchParams(window.location.search).get("compare")).toBe(FIRST);
});

it("does not rewrite another tab's saved preference when this URL stays explicit", async () => {
  mount();
  await openAnalyze();
  await screen.findByText(/Choose runs and baseline · 2 selected/);
  const key = Object.keys(localStorage).find((key) => key.startsWith("ge.analyze-selection:"))!;
  const other = `compare=${SECOND}&baseline=${SECOND}`;
  act(() => {
    localStorage.setItem(key, other);
    window.dispatchEvent(new StorageEvent("storage", { key, newValue: other }));
  });
  await waitFor(() => expect(localStorage.getItem(key)).toBe(other));
});

// A custom benchmark's rows come from the leaderboard, which admits only graded attempts.
it("excludes unfinished, failed and partially scored groups", async () => {
  const kind = "dataset" as const;
  const original = vi.mocked(fetchRunGroups).getMockImplementation()!;
  const page = await original({ kind, id: FIRST }, { limit: 200, offset: 0 }, new AbortController().signal);
  const scored = page.items[0];
  const blocked = ["queuedCount", "runningCount", "failedCount", "cancelledCount"].map((field) => ({
    ...scored, groupId: field, progress: { ...scored.progress, [field]: 1 },
  }));
  const empty = { ...scored, groupId: "empty", attempts: { ...scored.attempts, totalCount: 0, scoredCount: 0 } };
  const partial = { ...scored, groupId: "partial", attempts: { ...scored.attempts, scoredCount: 5, unscoredCount: 1 } };
  vi.mocked(fetchRunGroups).mockResolvedValue({ ...page, items: [scored, ...blocked, empty, partial], total: 7 });
  onTestFinished(() => { vi.mocked(fetchRunGroups).mockImplementation(original); });
  mount(kind);
  await openAnalyze();
  await screen.findByText(/Choose runs and baseline · 1 selected/);
  await userEvent.setup().click(screen.getByText(/Choose runs and baseline/));
  expect(screen.getAllByRole("checkbox").filter((node) => node.getAttribute("aria-label")?.startsWith("Select "))).toHaveLength(1);
});

it("shows recorded draft revisions and explicit missing task metadata", async () => {
  const original = vi.mocked(fetchRunGroups).getMockImplementation()!;
  const page = await original({ kind: "custom", id: FIRST }, { limit: 200, offset: 0 }, new AbortController().signal);
  const group = page.items[0];
  const children = [{ ...group.children[0], draftRevisionSequence: 2 }, { ...group.children[0], taskId: SECOND, taskName: null, taskVersion: null }];
  vi.mocked(fetchRunGroups).mockResolvedValue({ ...page, items: [{ ...group, children }], total: 1 });
  onTestFinished(() => { vi.mocked(fetchRunGroups).mockImplementation(original); });
  mount();
  await openAnalyze();
  await screen.findByText(/Choose runs and baseline · 1 selected/);
  await userEvent.setup().click(screen.getByText(/Choose runs and baseline/));
  expect(screen.getByText("code-review/ge-d02 · v4 · draft r2")).toBeVisible();
  expect(screen.getByText("Task name unavailable · version unavailable")).toBeVisible();
});

/** Two ready analyses of one run, newest first, as `GET /analyses` lists them. */
const NEWER = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const OLDER = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
/** Mock `GET /analyses` with NEWER and OLDER, both ready and deletable. */
function twoAnalyses() {
  vi.mocked(fetchAnalyses).mockImplementation(async () => [
    { analysisId: NEWER, targetKind: "run_group", status: "ready", agent: "codex", producer: "run-analysis@0.4.2", model: "gpt-6.1-sol", createdAt: "2026-10-15T17:10:00Z", canDelete: true, tokens: null } as unknown as Analysis,
    { analysisId: OLDER, targetKind: "run_group", status: "ready", agent: "claude-code", producer: "run-analysis@0.4.1", model: "claude-sonnet-5-5", createdAt: "2026-10-14T15:25:00Z", canDelete: true, tokens: null } as unknown as Analysis,
  ]);
}

it("shows the newest ready analysis unless the URL picks another of the run's analyses", async () => {
  twoAnalyses();
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&baseline=${FIRST}&analysis=${FIRST}:${OLDER}`);
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  const older = await screen.findByRole("radio", { name: /Show the analysis from/, checked: true });
  expect(older).toHaveAttribute("aria-label", expect.stringContaining(new Date("2026-10-14T15:25:00Z").toLocaleString()));
  await waitFor(() => expect(vi.mocked(fetchAnalysis).mock.calls.some(([id]) => id === OLDER)).toBe(true));
  expect(vi.mocked(fetchAnalysis).mock.calls.some(([id]) => id === NEWER)).toBe(false);
});

it("picking another analysis puts it in the URL and shows it", async () => {
  twoAnalyses();
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&baseline=${FIRST}`);
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  await user.click(await screen.findByText(/All analyses of this run/));
  const radios = await screen.findAllByRole("radio", { name: /Show the analysis from/ });
  expect(radios[0]).toBeChecked();
  expectColumnHeaders(radios[0], ["Shown", "Started", "Plugin", "Model", "Tokens in", "Status", "Actions"]);
  const viewport = radios[0].closest(".overflow-auto");
  expect(viewport).toHaveAccessibleName(/^Run analyses for /);
  expect(viewport).toHaveAttribute("tabindex", "0");
  await user.click(radios[1]);
  expect(new URLSearchParams(window.location.search).getAll("analysis")).toEqual([`${FIRST}:${OLDER}`]);
  await waitFor(() => expect(vi.mocked(fetchAnalysis).mock.calls.some(([id]) => id === OLDER)).toBe(true));
});

it("keeps long failed-analysis error text inside a focusable bounded region above run history", async () => {
  const longError = [
    "Traceback (most recent call last):",
    `  File "worker.py", line 42, in run_${"x".repeat(120)}`,
    ...Array.from({ length: 12 }, (_, index) => `  detail line ${index + 1}: failed while reading artifact`),
  ].join("\n");
  const original = vi.mocked(fetchAnalyses).getMockImplementation()!;
  onTestFinished(() => { vi.mocked(fetchAnalyses).mockImplementation(original); });
  vi.mocked(fetchAnalyses).mockImplementation(async () => [
    { analysisId: NEWER, targetKind: "run_group", status: "failed", agent: "codex", producer: "run-analysis@0.4.2", model: "gpt-6.1-sol", error: longError, createdAt: "2026-10-15T17:10:00Z", canDelete: true, tokens: null } as unknown as Analysis,
    { analysisId: OLDER, targetKind: "run_group", status: "ready", agent: "claude-code", producer: "run-analysis@0.4.1", model: "claude-sonnet-5-5", error: null, createdAt: "2026-10-14T15:25:00Z", canDelete: true, tokens: null } as unknown as Analysis,
  ]);
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&baseline=${FIRST}`);
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  const region = await screen.findByRole("region", { name: /^Latest SE Analyze error for / });
  expect(region).toHaveClass("max-h-40", "overflow-y-auto", "whitespace-pre-wrap", "[overflow-wrap:anywhere]", "text-err");
  expect(region).toHaveAttribute("tabindex", "0");
  expect(region.textContent).toBe(longError);
  const historySummary = screen.getByText(/All analyses of this run/);
  expect(Boolean(region.compareDocumentPosition(historySummary) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
  historySummary.focus();
  await user.tab({ shift: true });
  expect(region).toHaveFocus();
});

it("keeps short failed-analysis error text immediately visible and omits the region when empty", async () => {
  const original = vi.mocked(fetchAnalyses).getMockImplementation()!;
  onTestFinished(() => { vi.mocked(fetchAnalyses).mockImplementation(original); });
  vi.mocked(fetchAnalyses).mockImplementation(async () => [
    { analysisId: NEWER, targetKind: "run_group", status: "failed", agent: "codex", producer: "run-analysis@0.4.2", model: "gpt-6.1-sol", error: "worker timed out", createdAt: "2026-10-15T17:10:00Z", canDelete: true, tokens: null } as unknown as Analysis,
    { analysisId: OLDER, targetKind: "run_group", status: "ready", agent: "claude-code", producer: "run-analysis@0.4.1", model: "claude-sonnet-5-5", error: null, createdAt: "2026-10-14T15:25:00Z", canDelete: true, tokens: null } as unknown as Analysis,
  ]);
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&baseline=${FIRST}`);
  const user = userEvent.setup();
  const first = mount();
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  const region = await screen.findByRole("region", { name: /^Latest SE Analyze error for / });
  expect(region).toBeVisible();
  expect(region).toHaveTextContent("worker timed out");
  first.unmount();

  vi.mocked(fetchAnalyses).mockImplementation(async () => [
    { analysisId: NEWER, targetKind: "run_group", status: "failed", agent: "codex", producer: "run-analysis@0.4.2", model: "gpt-6.1-sol", error: null, createdAt: "2026-10-15T17:10:00Z", canDelete: true, tokens: null } as unknown as Analysis,
    { analysisId: OLDER, targetKind: "run_group", status: "ready", agent: "claude-code", producer: "run-analysis@0.4.1", model: "claude-sonnet-5-5", error: null, createdAt: "2026-10-14T15:25:00Z", canDelete: true, tokens: null } as unknown as Analysis,
  ]);
  mount();
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  await screen.findByText(/All analyses of this run/);
  expect(screen.queryByRole("region", { name: /^Latest SE Analyze error for / })).toBeNull();
});

it("keeps the analyses list open after a pick", async () => {
  twoAnalyses();
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&baseline=${FIRST}`);
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  await user.click(await screen.findByText(/All analyses of this run/));
  const radios = await screen.findAllByRole("radio", { name: /Show the analysis from/ });
  await user.click(radios[1]);
  expect(screen.getByText(/All analyses of this run/).closest("details")).toHaveAttribute("open");
});

it("drops a picked older analysis once SE Analyze is launched again, so the new report shows", async () => {
  twoAnalyses();
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&baseline=${FIRST}&analysis=${FIRST}:${OLDER}`);
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  await screen.findByRole("radio", { name: /Show the analysis from/, checked: true });
  const listed = vi.mocked(fetchAnalyses).getMockImplementation()!;
  const launchedAt = "2026-10-15T19:00:00Z";
  vi.mocked(fetchAnalyses).mockImplementation(async (...args) => [
    ...(vi.mocked(launchAnalysis).mock.calls.length ? [{ analysisId: "cccccccc-cccc-4ccc-8ccc-cccccccccccc", targetKind: "run_group", status: "ready", agent: "codex", producer: "run-analysis@0.4.2", model: "gpt-6.1-sol", createdAt: launchedAt, canDelete: true, tokens: null } as unknown as Analysis] : []),
    ...await listed(...args),
  ]);
  await user.click(await screen.findByText(/All analyses of this run/));
  await user.click(screen.getByRole("button", { name: /Run SE Analyze/ }));
  await waitFor(() => expect(vi.mocked(launchAnalysis)).toHaveBeenCalled());
  await waitFor(() => expect(new URLSearchParams(window.location.search).getAll("analysis")).toEqual([]));
  expect(await screen.findByRole("radio", { name: `Show the analysis from ${new Date(launchedAt).toLocaleString()}` })).toBeChecked();
});

it("keeps a picked analysis when its relaunch fails, since nothing newer exists", async () => {
  twoAnalyses();
  vi.mocked(launchAnalysis).mockRejectedValueOnce(new Error("quota"));
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&baseline=${FIRST}&analysis=${FIRST}:${OLDER}`);
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  await screen.findByRole("radio", { name: /Show the analysis from/, checked: true });
  await user.click(screen.getByRole("button", { name: /Run SE Analyze/ }));

  expect(await screen.findByRole("alert")).toHaveTextContent("1 analysis launch(es) failed");
  expect(new URLSearchParams(window.location.search).getAll("analysis")).toEqual([`${FIRST}:${OLDER}`]);
});

it("deleting a run's analysis from the list clears the pick and the comparison it took with it", async () => {
  twoAnalyses();
  const comparison = "33333333-3333-4333-8333-333333333333";
  vi.mocked(previewAnalysisDeletion).mockResolvedValue({ analysisIds: [], previewToken: "t", comparisons: 1, clearedFollowups: 0 });
  vi.mocked(deleteAnalysis).mockResolvedValue([OLDER, comparison]);
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&baseline=${FIRST}&analysis=${FIRST}:${OLDER}&comparison=${comparison}`);
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  await user.click(await screen.findByText(/All analyses of this run/));
  await user.click(screen.getByRole("button", { name: `Actions for analysis ${OLDER.slice(0, 8)}` }));
  await user.click(screen.getByRole("menuitem", { name: "Delete analysis…" }));
  await user.click(await screen.findByRole("button", { name: "Delete analysis" }));

  await waitFor(() => expect(new URLSearchParams(window.location.search).get("comparison")).toBeNull());
  expect(new URLSearchParams(window.location.search).getAll("analysis")).toEqual([]);
});

it("clears a run's pick after a successful relaunch even before its history has loaded", async () => {
  const original = vi.mocked(fetchAnalyses).getMockImplementation()!;
  onTestFinished(() => { vi.mocked(fetchAnalyses).mockImplementation(original); });
  vi.mocked(fetchAnalyses).mockImplementation(() => new Promise<Analysis[]>(() => {}));
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&baseline=${FIRST}&analysis=${FIRST}:${OLDER}`);
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  await user.click(await screen.findByRole("button", { name: /Run SE Analyze/ }));

  await waitFor(() => expect(vi.mocked(launchAnalysis)).toHaveBeenCalled());
  await waitFor(() => expect(new URLSearchParams(window.location.search).getAll("analysis")).toEqual([]));
});

it("leaves the pick of a run that is not selected when the selected runs relaunch", async () => {
  twoAnalyses();
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&baseline=${FIRST}&analysis=${SECOND}:${NEWER}&analysis=${FIRST}:${OLDER}`);
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  await user.click(await screen.findByRole("button", { name: /Run SE Analyze/ }));

  await waitFor(() => expect(new URLSearchParams(window.location.search).getAll("analysis")).toEqual([`${SECOND}:${NEWER}`]));
});

it("keeps a run's pick when its launch fails before its history has loaded", async () => {
  const original = vi.mocked(fetchAnalyses).getMockImplementation()!;
  onTestFinished(() => { vi.mocked(fetchAnalyses).mockImplementation(original); });
  vi.mocked(fetchAnalyses).mockImplementation(() => new Promise<Analysis[]>(() => {}));
  vi.mocked(launchAnalysis).mockRejectedValueOnce(new Error("quota"));
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&baseline=${FIRST}&analysis=${FIRST}:${OLDER}`);
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  await user.click(await screen.findByRole("button", { name: /Run SE Analyze/ }));

  await waitFor(() => expect(vi.mocked(launchAnalysis)).toHaveBeenCalled());
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(new URLSearchParams(window.location.search).getAll("analysis")).toEqual([`${FIRST}:${OLDER}`]);
});

it("leaves the next page's URL alone when a launch finishes after the user navigated away", async () => {
  twoAnalyses();
  let finish!: () => void;
  vi.mocked(launchAnalysis).mockImplementationOnce(() => new Promise((resolve) => { finish = () => resolve({ status: "queued", analysisId: NEWER } as never); }));
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&baseline=${FIRST}&analysis=${FIRST}:${OLDER}`);
  const user = userEvent.setup();
  const view = mount();
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  await user.click(await screen.findByRole("button", { name: /Run SE Analyze/ }));
  await waitFor(() => expect(finish).toBeDefined());
  view.unmount();
  window.history.replaceState(null, "", "/trials/t?analysis=attempt-2");
  finish();
  await new Promise((resolve) => setTimeout(resolve, 0));

  expect(new URLSearchParams(window.location.search).getAll("analysis")).toEqual(["attempt-2"]);
});



it.each(["contributor", "admin"] as const)("gates shared group analysis launches by target ownership for %s", async (role) => {
  identityStore.setIdentity(identityStore.PRESETS[role]);
  const original = vi.mocked(fetchRunGroups).getMockImplementation()!;
  vi.mocked(fetchRunGroups).mockImplementation(async (...args) => {
    const page = await original(...args);
    return { ...page, items: page.items.map((group) => ({ ...group, submittedBy: group.groupId === FIRST ? "dev-contributor" : "foreign-owner" })) };
  });
  onTestFinished(() => { vi.mocked(fetchRunGroups).mockImplementation(original); });
  mount();
  await openAnalyze();
  const count = role === "admin" ? 2 : 1;
  if (role === "contributor") expect(await screen.findByText("Analysis can be launched for 1 of 2 selected runs; shared reports remain available.")).toBeInTheDocument();
  await clickWhenEnabled(`Run SE Analyze (${count})`);
  await waitFor(() => expect(launchAnalysis).toHaveBeenCalledTimes(count));
  expect(launchAnalysis).toHaveBeenCalledWith({ kind: "run_group", groupId: FIRST }, undefined);
  if (role === "contributor") expect(launchAnalysis).not.toHaveBeenCalledWith({ kind: "run_group", groupId: SECOND }, undefined);
});

it("keeps shared reports comparable while no selected group can launch", async () => {
  const original = vi.mocked(fetchRunGroups).getMockImplementation()!;
  vi.mocked(fetchRunGroups).mockImplementation(async (...args) => {
    const page = await original(...args);
    return { ...page, items: page.items.map((group) => ({ ...group, submittedBy: "foreign-owner" })) };
  });
  onTestFinished(() => { vi.mocked(fetchRunGroups).mockImplementation(original); });
  mount();
  await openAnalyze();
  expect(await screen.findByRole("button", { name: "Run SE Analyze (0)" })).toBeDisabled();
  for (const control of screen.getAllByText("Analyze control")) expect(control).toHaveAttribute("data-launchable", "false");
  await waitFor(() => expect(screen.getByRole("button", { name: "Compare SE Analyze reports" })).toBeEnabled());
});


it("preserves a restored group snapshot while cleaning unavailable Analyze rows", async () => {
  const state = { geLeaderboardSelection: { [`ge.leaderboard-group:dev-contributor:${FIRST}`]: [groupsSummary.groups[0].group_id, null] }, other: "retained" };
  window.history.replaceState({ ...state, __NA: true, _N: true }, "", "/?view=analyze&compare=missing-row&baseline=missing-row");
  const original = window.history.replaceState.bind(window.history);
  const writes = vi.spyOn(window.history, "replaceState").mockImplementation((data, unused, url) => original(data, unused, url));
  onTestFinished(() => writes.mockRestore());
  mount("custom");
  await waitFor(() => expect(new URL(window.location.href).searchParams.getAll("compare")).not.toContain("missing-row"));
  expect(window.history.state).toMatchObject(state);
  expect(writes.mock.calls.every(([data]) => !data?.__NA && !data?._N)).toBe(true);
});


it("hands Task QA the displayed ready report when a URL pick belongs to another selected run", async () => {
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const low = groupPage.items.find((row) => row.configuration.reasoning_effort === "low")!;
  const runs = [xhigh.evidence[0].group_id, low.evidence[0].group_id];
  const [first, second] = [`${XHIGH_ROW}/run:${runs[0]}`, `${LOW_ROW}/run:${runs[1]}`];
  const original = vi.mocked(fetchAnalyses).getMockImplementation()!;
  vi.mocked(fetchAnalyses).mockImplementation(async (target, ...args) => {
    const analyses = await original(target, ...args);
    return analyses.map((analysis) => ({ ...analysis, analysisId: target.kind === "run_group" && target.groupId === runs[0] ? NEWER : OLDER }));
  });
  onTestFinished(() => { vi.mocked(fetchAnalyses).mockImplementation(original); });
  window.history.replaceState(null, "", `/?compare=${encodeURIComponent(first)}&compare=${encodeURIComponent(second)}&analysis=${encodeURIComponent(`${first}:${OLDER}`)}`);
  mount("custom");
  await userEvent.setup().click(screen.getByRole("tab", { name: "SE Analyze" }));
  await waitFor(() => expect(fetchAnalysis).toHaveBeenCalledWith(NEWER, expect.any(AbortSignal)));
  await waitFor(() => {
    const selection = JSON.parse(localStorage.getItem(`ge.task-qa-analyze:dev-contributor:${FIRST}`) ?? "null");
    expect(selection?.analysis_ids.sort()).toEqual([NEWER, OLDER].sort());
  });
});


it("hands Task QA no saved report while Metrics ignores an analysis URL pick", async () => {
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const run = `${XHIGH_ROW}/run:${xhigh.evidence[0].group_id}`;
  window.history.replaceState(null, "", `/?compare=${encodeURIComponent(run)}&analysis=${encodeURIComponent(`${run}:${OLDER}`)}`);
  mount("custom");
  await screen.findByRole("heading", { name: "Outcome and quality" });
  await waitFor(() => {
    const selection = JSON.parse(localStorage.getItem(`ge.task-qa-analyze:dev-contributor:${FIRST}`) ?? "null");
    expect(selection?.candidate_ids).toEqual([XHIGH_ROW]);
    expect(selection?.analysis_ids).toEqual([]);
  });
  expect(fetchAnalyses).not.toHaveBeenCalled();
});

it("keeps a saved run-level pick in the URL while Metrics shows its row, for SE Analyze", async () => {
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const run = `${XHIGH_ROW}/run:${xhigh.evidence[0].group_id}`;
  window.history.replaceState(null, "", `/?compare=${encodeURIComponent(run)}`);
  mount("custom");
  await screen.findByRole("heading", { name: "Outcome and quality" });
  // Review finding (PR 1175, fixed delay) does not apply: before the cleanup runs the URL still holds
  // the pick, so a slow run passes rather than flakes; the wait lets the cleanup that once dropped it run.
  await new Promise((done) => setTimeout(done, 50));
  expect(new URL(window.location.href).searchParams.getAll("compare")).toEqual([run]);
});


it("hands Task QA the ticked Standard rows with their grouping and no baseline", async () => {
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&compare=${LOW_ROW}&baseline=${LOW_ROW}`);
  mount("custom");
  const handed = () => JSON.parse(localStorage.getItem(`ge.task-qa-analyze:dev-contributor:${FIRST}`) ?? "null");
  await waitFor(() => expect(handed()).toMatchObject({ grouping: "standard", candidate_ids: [XHIGH_ROW, LOW_ROW] }));
  expect(handed()).not.toHaveProperty("baseline_id");
  expect(handed().group_id).toBe(groupsSummary.groups[0].group_id);
});

it("writes no baseline into a private benchmark's URL when a row is ticked", async () => {
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}`);
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("button", { name: "+ Add run group" }));
  await user.click(screen.getByRole("checkbox", { name: labelFor(BOARD_READ.board.configurations[1]) }));
  await waitFor(() => expect(new URLSearchParams(window.location.search).getAll("compare")).toHaveLength(2));
  expect(new URLSearchParams(window.location.search).has("baseline")).toBe(false);
});

it("links someone with no pick of their own to Settings instead of naming a refusal code", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { userId, role } = identityStore.PRESETS.admin;
  client.setQueryData(launchOptionsKey(userId, role), { plugin: "run-analysis", version: "0.6.0", targets: [], refusal: "not_picked" });
  mount("custom", client, identityStore.PRESETS.admin);
  expect(await screen.findByRole("link", { name: "Set up analysis" })).toHaveAttribute("href", "/settings?section=plugins&plugin=run-analysis");
  expect(screen.queryByText(/not picked/)).toBeNull();
});

it("reads the launch options under the key its Analyze controls share", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { userId, role } = identityStore.PRESETS.admin;
  client.setQueryData(launchOptionsKey(userId, role), { plugin: "run-analysis", version: "0.6.0", targets: [], refusal: null });
  vi.mocked(fetchAnalysisLaunchOptions).mockClear();
  mount("custom", client, identityStore.PRESETS.admin);
  await screen.findByRole("button", { name: "+ Add run group" });
  expect(fetchAnalysisLaunchOptions).not.toHaveBeenCalled();
});

/** Build one wire-shaped Zero completed round row for dataset Analyze tests. */
function zeroAnalyzeRound(roundId: string | null, modelName: string, completedAt = "2026-10-15T12:00:00Z", roundNumber = 3) {
  return {
    rowId: `row-${modelName}-${roundNumber}`,
    roundId,
    completedRound: { latestAnalysisId: null },
    publicRow: {
      configuration: {
        digest: `sha256:${"a".repeat(64)}`,
        model_provider: "openai",
        model_name: modelName,
        model_quantization: null,
        model_parameters: null,
        model_load_settings: null,
        harness: "codex",
        harness_version: "0.100.0",
        reasoning_effort: "high",
        effective_reasoning_effort: "high",
        agent_options: {},
        judges: [{ backend: "openai", model: "gpt-5", effort: "high", model_quantization: null, trial_count: 6 }],
      },
      contributor_shares: [{ user_id: "55555555-5555-4555-8555-555555555555", attributed: true, task_count: 6 }],
      round_number: roundNumber,
      score: 0.85,
      completed_at: completedAt,
      task_count: 6,
      retained_metrics: null,
      cost_usd: 0.4,
      cost_covered_tasks: 6,
      runtime_seconds: 12,
      runtime_covered_tasks: 6,
      attempt_count: 6,
      imported_task_count: 0,
      older_version_task_count: 0,
    },
  };
}

/** Build one published Zero `datasets.rounds` header for dataset Analyze tests. */
function zeroAnalyzeHeader(rows: ReturnType<typeof zeroAnalyzeRound>[], datasetId = FIRST) {
  return {
    datasetId,
    published: true,
    publicRows: true,
    storedAt: 1_790_000_000_000,
    taskCount: 6,
    completeRoundCount: rows.length,
    scoresUpdating: false,
    scoresStale: false,
    completedRows: rows,
    incompleteRows: [],
  };
}

it("drops a withdrawn replicated round across a pending run-group refetch while keeping eligible groups", async () => {
  const roundId = "66666666-6666-4666-8666-666666666666";
  const roundLabel = "zero-round-model · codex@0.100.0 · high · Round 3";
  synced.publishDatasetRounds(FIRST, zeroAnalyzeHeader([zeroAnalyzeRound(roundId, "zero-round-model")]) as never);
  const originalGroups = vi.mocked(fetchRunGroups).getMockImplementation()!;
  const originalLeaderboard = vi.mocked(fetchAllDatasetLeaderboard).getMockImplementation()!;
  const pendingGroups = Promise.withResolvers<Awaited<ReturnType<typeof fetchRunGroups>>>();
  let groupCalls = 0;
  vi.mocked(fetchRunGroups).mockImplementation((...args) => {
    groupCalls += 1;
    return groupCalls === 1 ? originalGroups(...args) : pendingGroups.promise;
  });
  vi.mocked(fetchAllDatasetLeaderboard).mockResolvedValue({
    items: [], total: 0, limit: 200, offset: 0, taskCount: 6,
    nearestIncompleteRound: null, incompleteRoundTotal: 0, incompleteRoundOffset: 0, building: true,
  });
  vi.mocked(fetchAnalyses).mockImplementation(async (target) => [{
    analysisId: target.kind === "round" ? target.roundId : target.kind === "run_group" ? target.groupId : FIRST,
    status: "ready", agent: "codex", producer: "run-analysis@0.4.0", createdAt: "2026-10-15T12:00:00Z",
  } as never]);
  onTestFinished(() => {
    vi.mocked(fetchRunGroups).mockImplementation(originalGroups);
    vi.mocked(fetchAllDatasetLeaderboard).mockImplementation(originalLeaderboard);
  });

  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&compare=${roundId}&baseline=${FIRST}`);
  const user = userEvent.setup();
  mount("dataset");
  await openAnalyze();

  expect(await screen.findByRole("heading", { name: roundLabel })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Run SE Analyze (2)" })).toBeEnabled();
  expect(fetchAllDatasetLeaderboard).not.toHaveBeenCalled();
  expect(fetchDatasetLeaderboard).not.toHaveBeenCalled();
  expect(synced.membersCalls).toBe(0);
  expect(synced.personNamesIds).toEqual([]);

  await user.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(groupCalls).toBe(2));

  act(() => { synced.publishDatasetRounds(FIRST, { zeroReadRevokedAt: 100 }); });
  await waitFor(() => expect(screen.queryByRole("heading", { name: roundLabel })).not.toBeInTheDocument());
  expect(screen.queryByRole("checkbox", { name: new RegExp(roundId) })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Run SE Analyze (1)" })).toBeEnabled();

  pendingGroups.resolve(await originalGroups({ kind: "dataset", id: FIRST }, { limit: 200, offset: 0 }));
  await waitFor(() => expect(fetchAllDatasetLeaderboard).toHaveBeenCalledTimes(1));
  expect(screen.queryByRole("heading", { name: roundLabel })).not.toBeInTheDocument();
  expect(screen.queryByRole("checkbox", { name: new RegExp(roundId) })).not.toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: new RegExp(FIRST) })).toBeChecked();
  expect(screen.getByRole("button", { name: "Run SE Analyze (1)" })).toBeEnabled();

  await user.click(screen.getByRole("button", { name: "Run SE Analyze (1)" }));
  await waitFor(() => expect(launchAnalysis).toHaveBeenCalledTimes(1));
  expect(launchAnalysis).toHaveBeenCalledWith({ kind: "run_group", groupId: FIRST }, undefined);
  expect(fetchDatasetLeaderboard).not.toHaveBeenCalled();
});

it("keeps Building off screen when eligible groups remain, filters null roundIds, and preserves saved picks while rounds are pending", async () => {
  const validRoundId = "77777777-7777-4777-8777-777777777777";
  const originalLeaderboard = vi.mocked(fetchAllDatasetLeaderboard).getMockImplementation()!;
  const originalGroups = vi.mocked(fetchRunGroups).getMockImplementation()!;
  vi.mocked(fetchAllDatasetLeaderboard).mockResolvedValue({
    items: [], total: 0, limit: 200, offset: 0, taskCount: 6,
    nearestIncompleteRound: null, incompleteRoundTotal: 0, incompleteRoundOffset: 0, building: true,
  });
  onTestFinished(() => {
    vi.mocked(fetchAllDatasetLeaderboard).mockImplementation(originalLeaderboard);
    vi.mocked(fetchRunGroups).mockImplementation(originalGroups);
  });

  // While rounds are ZERO_PENDING, eligible run groups stay visible and the saved round pick stays in the URL.
  const { ZERO_PENDING } = await import("@/lib/zero-connection");
  synced.publishDatasetRounds(FIRST, ZERO_PENDING);
  window.history.replaceState(null, "", `/?view=analyze&compare=${validRoundId}&baseline=${validRoundId}`);
  mount("dataset");
  await openAnalyze();
  expect(await screen.findByRole("checkbox", { name: new RegExp(FIRST) })).toBeInTheDocument();
  expect(screen.getByText("Loading runs…")).toBeInTheDocument();
  expect(new URLSearchParams(window.location.search).getAll("compare")).toEqual([validRoundId]);
  expect(new URLSearchParams(window.location.search).get("baseline")).toBe(validRoundId);

  // Deliver a header with one null-id row and one valid row; only the valid row is listed, sorted newest first.
  act(() => {
    synced.publishDatasetRounds(FIRST, zeroAnalyzeHeader([
      zeroAnalyzeRound(null, "unregistered-model", "2026-10-16T12:00:00Z", 1),
      zeroAnalyzeRound(validRoundId, "registered-model", "2026-10-15T12:00:00Z", 2),
    ]) as never);
  });
  expect(await screen.findByRole("checkbox", { name: new RegExp(validRoundId) })).toBeChecked();
  expect(screen.queryByText(/unregistered-model/)).not.toBeInTheDocument();

  // Falling back to REST Building while eligible groups exist hides Building message and keeps the saved URL pick.
  act(() => { synced.publishDatasetRounds(FIRST, { zeroReadRevokedAt: 200 }); });
  await waitFor(() => expect(fetchAllDatasetLeaderboard).toHaveBeenCalledTimes(1));
  expect(screen.queryByText(BUILDING_PAGE)).not.toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: new RegExp(FIRST) })).toBeInTheDocument();
  expect(new URLSearchParams(window.location.search).getAll("compare")).toEqual([validRoundId]);
});

it("keeps snapshot reads off Metrics and custom benchmarks, and handles Refresh, normalized 404, and 403", async () => {
  const originalLeaderboard = vi.mocked(fetchAllDatasetLeaderboard).getMockImplementation()!;
  const originalGroups = vi.mocked(fetchRunGroups).getMockImplementation()!;
  onTestFinished(() => {
    vi.mocked(fetchAllDatasetLeaderboard).mockImplementation(originalLeaderboard);
    vi.mocked(fetchRunGroups).mockImplementation(originalGroups);
  });

  // Custom benchmark never enables dataset rounds snapshot reads even on SE Analyze.
  const customView = mount("custom");
  await openAnalyze();
  expect(synced.datasetRoundsEnabled.size).toBe(0);
  expect(fetchAllDatasetLeaderboard).not.toHaveBeenCalled();
  customView.unmount();

  // Dataset Metrics stays disabled and does not leak a cached leaderboard 403 alert.
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const refused = Object.assign(new Error("Leaderboard access denied"), { status: 403 });
  vi.mocked(fetchAllDatasetLeaderboard).mockRejectedValueOnce(refused);
  const user = userEvent.setup();
  const datasetView = mount("dataset", client);
  await screen.findByRole("heading", { name: "Outcome and quality" });
  expect(synced.datasetRoundsEnabled.size).toBe(0);
  expect(fetchAllDatasetLeaderboard).not.toHaveBeenCalled();

  // Opening SE Analyze hits REST fallback, surfaces the 403 alert while keeping eligible run groups, and Refresh retries both.
  await openAnalyze();
  expect(await screen.findByRole("alert")).toHaveTextContent("Leaderboard access denied");
  expect(screen.getByRole("checkbox", { name: new RegExp(FIRST) })).toBeInTheDocument();
  expect(fetchAllDatasetLeaderboard).toHaveBeenCalledTimes(1);

  // Switching back to Metrics hides the dataset snapshot error alert.
  await user.click(screen.getByRole("tab", { name: "Metrics" }));
  expect(screen.queryByRole("alert")).toBeNull();

  // Returning to SE Analyze rechecks after the 403 (returning normalized 404 null), and Refresh retries again.
  vi.mocked(fetchRunGroups).mockResolvedValue({ items: [], total: 0, limit: 200, offset: 0 });
  vi.mocked(fetchAllDatasetLeaderboard).mockResolvedValue(null as never);
  await openAnalyze();
  expect(await screen.findByText("No fully completed, graded runs available to compare yet.")).toBeInTheDocument();
  expect(screen.queryByText(BUILDING_PAGE)).not.toBeInTheDocument();
  expect(fetchAllDatasetLeaderboard).toHaveBeenCalledTimes(2);
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(fetchAllDatasetLeaderboard).toHaveBeenCalledTimes(3));
  datasetView.unmount();
});

it("waits to auto-select a default candidate until both Analyze sources settle", async () => {
  const roundId = "88888888-8888-4888-8888-888888888888";
  const originalGroups = vi.mocked(fetchRunGroups).getMockImplementation()!;
  const pendingGroups = Promise.withResolvers<Awaited<ReturnType<typeof fetchRunGroups>>>();
  vi.mocked(fetchRunGroups).mockImplementationOnce(() => pendingGroups.promise);
  onTestFinished(() => { vi.mocked(fetchRunGroups).mockImplementation(originalGroups); });

  synced.publishDatasetRounds(FIRST, zeroAnalyzeHeader([zeroAnalyzeRound(roundId, "older-round", "2026-10-10T12:00:00Z", 1)]) as never);
  window.history.replaceState(null, "", "/?view=analyze");
  mount("dataset");
  await openAnalyze();

  expect(await screen.findByRole("checkbox", { name: new RegExp(roundId) })).not.toBeChecked();
  expect(fetchAnalyses).not.toHaveBeenCalled();

  pendingGroups.resolve(await originalGroups({ kind: "dataset", id: FIRST }, { limit: 200, offset: 0 }));
  await waitFor(() => expect(screen.getByRole("checkbox", { name: new RegExp(FIRST) })).toBeChecked());
  expect(screen.getByRole("checkbox", { name: new RegExp(roundId) })).not.toBeChecked();
  expect(vi.mocked(fetchAnalyses).mock.calls.some(([target]) => target.kind === "round")).toBe(false);
});

it("preserves a selected Zero round in URL and storage when switching to Metrics and back to SE Analyze", async () => {
  const roundId = "99999999-9999-4999-8999-999999999999";
  synced.publishDatasetRounds(FIRST, zeroAnalyzeHeader([zeroAnalyzeRound(roundId, "metrics-switch-round")]) as never);
  window.history.replaceState(null, "", `/?view=analyze&compare=${roundId}&baseline=${roundId}`);
  const user = userEvent.setup();
  mount("dataset");
  await openAnalyze();

  expect(await screen.findByRole("checkbox", { name: new RegExp(roundId) })).toBeChecked();
  expect(screen.getByRole("radio", { name: new RegExp(roundId) })).toBeChecked();

  // Switch to Standard Metrics: datasetRounds disables while runList remains cached; round selection must not be pruned.
  await user.click(screen.getByRole("tab", { name: "Metrics" }));
  await screen.findByRole("heading", { name: "Outcome and quality" });
  expect(new URLSearchParams(window.location.search).getAll("compare")).toEqual([roundId]);
  expect(new URLSearchParams(window.location.search).get("baseline")).toBe(roundId);

  // Returning to SE Analyze keeps the round checked and selected as baseline.
  await openAnalyze();
  expect(await screen.findByRole("checkbox", { name: new RegExp(roundId) })).toBeChecked();
  expect(screen.getByRole("radio", { name: new RegExp(roundId) })).toBeChecked();
});

it("draws a dataset group's delete and its confirm as buttons, the removing ones in the danger color", async () => {
  const user = userEvent.setup();
  mount("dataset");
  const [, own] = DATASET_GROUPS.groups;
  await user.selectOptions(await screen.findByRole("combobox", { name: "Leaderboard group" }), own.group_id);
  const remove = screen.getByRole("button", { name: "Delete group" });
  expect(remove).toHaveClass("bg-danger-soft", "text-danger-soft-foreground");
  await user.click(remove);
  expect(screen.getByRole("button", { name: `Delete “${own.name}”` })).toHaveClass("bg-danger", "text-danger-foreground");
  expect(screen.getByRole("button", { name: "Cancel" })).toHaveClass("bg-transparent", "text-muted");
});

/** The lineup's chips, by the names of their Remove buttons. */
async function lineupChips() {
  const lineup = await screen.findByRole("region", { name: "Lineup" });
  return within(lineup).queryAllByRole("button", { name: /^Remove / }).map((button) => button.getAttribute("aria-label"));
}

/** The contributor's remembered Analyze selection for FIRST, as its query string. */
const remembered = () => localStorage.getItem(`ge.analyze-selection:dev-contributor:custom:${FIRST}`);
/** The Task QA handoff Analyze saved for FIRST, or null. */
const savedHandoff = () => JSON.parse(localStorage.getItem(`ge.task-qa-analyze:dev-contributor:${FIRST}`) ?? "null");

it("opens a custom board on every run group it holds when nothing is chosen, while Task QA takes the first row", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  mount("custom");
  expect(await screen.findByText(/2 run groups: every chart compares them/)).toBeInTheDocument();
  expect(await lineupChips()).toHaveLength(2);
  expect(screen.getByRole("button", { name: "Export CSV (2)" })).toBeEnabled();
  // The intro ends at when it was calculated: with every group chosen it asks for no choice.
  expect(screen.getByText(/when this group's scores last changed\.$/)).toBeInTheDocument();
  await waitFor(() => expect(savedHandoff()?.candidate_ids).toEqual([XHIGH_ROW]));
  // The default is drawn, never written as the viewer's choice.
  expect(new URL(window.location.href).searchParams.has("compare")).toBe(false);
  expect(remembered()).toBeNull();
});

it("takes a removed chip from the groups shown and remembers the rest as the viewer's choice", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  const user = userEvent.setup();
  mount("custom");
  const lineup = await screen.findByRole("region", { name: "Lineup" });
  await user.click(await within(lineup).findByRole("button", { name: /^Remove .*xhigh/ }));
  await waitFor(() => expect(new URL(window.location.href).searchParams.getAll("compare")).toEqual([LOW_ROW]));
  expect(new URLSearchParams(remembered()!).getAll("compare")).toEqual([LOW_ROW]);
  expect(await lineupChips()).toEqual([expect.stringMatching(/low/)]);
  await waitFor(() => expect(savedHandoff()?.candidate_ids).toEqual([LOW_ROW]));
});

it("keeps Clear and Select all as the viewer's choice over the default", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  const user = userEvent.setup();
  mount("custom");
  const lineup = await screen.findByRole("region", { name: "Lineup" });
  await user.click(within(lineup).getByRole("button", { name: "+ Add run group" }));
  await user.click(within(lineup).getByRole("button", { name: "Clear" }));
  await waitFor(() => expect(new URL(window.location.href).searchParams.getAll("compare")).toEqual([""]));
  expect(await lineupChips()).toEqual([]);
  // A visit whose address names nothing keeps the cleared choice, not the default.
  cleanup();
  window.history.replaceState(null, "", "/?view=analyze");
  mount("custom");
  const reopened = await screen.findByRole("region", { name: "Lineup" });
  expect(await lineupChips()).toEqual([]);
  await user.click(within(reopened).getByRole("button", { name: "Select all 2" }));
  await waitFor(() => expect(new URL(window.location.href).searchParams.getAll("compare")).toEqual([XHIGH_ROW, LOW_ROW]));
  expect(await lineupChips()).toHaveLength(2);
});

it.each([
  ["a link", () => window.history.replaceState(null, "", `/?view=analyze&compare=${encodeURIComponent(LOW_ROW)}`)],
  ["a remembered choice", () => {
    localStorage.setItem(`ge.analyze-selection:dev-contributor:custom:${FIRST}`, new URLSearchParams({ compare: LOW_ROW }).toString());
    window.history.replaceState(null, "", "/?view=analyze");
  }],
])("opens a custom board on the one group %s names", async (_from, choose) => {
  choose();
  mount("custom");
  await screen.findByRole("region", { name: "Lineup" });
  expect(await lineupChips()).toEqual([expect.stringMatching(/low/)]);
  await waitFor(() => expect(savedHandoff()?.candidate_ids).toEqual([LOW_ROW]));
});

it("reads SE Analyze reports for the first row alone when nothing is chosen", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  const user = userEvent.setup();
  mount("custom");
  await screen.findByRole("region", { name: "Lineup" });
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  await waitFor(() => expect(savedHandoff()?.analysis_ids).toHaveLength(1));
  expect(savedHandoff().candidate_ids).toEqual([XHIGH_ROW]);
  expect(new Set(vi.mocked(fetchAnalyses).mock.calls.map(([target]) => JSON.stringify(target))).size).toBe(1);
});

it("resolves the default at once on a group with more rows than one page", async () => {
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : { ...groupPage, total: 51, limit: 50 });
  window.history.replaceState(null, "", "/?view=analyze");
  mount("custom");
  await waitFor(() => expect(savedHandoff()?.candidate_ids).toEqual([XHIGH_ROW]));
  expect(screen.queryByText(/Load the remaining pages/)).not.toBeInTheDocument();
});

/** Hold the router's params as they are, as between a click's write and the page's redraw. */
const holdRouter = () => { synced.heldSearch = window.location.search; };
/** The ids *field* names in the address. */
const addressed = (field: string) => new URLSearchParams(window.location.search).getAll(field).filter(Boolean);
/** Click *elements* in order with no redraw of a newer address between them. */
const clickBeforeRedraw = (...elements: HTMLElement[]) => { holdRouter(); act(() => { elements.forEach((element) => { fireEvent.click(element); }); }); };
/** The stored board's name for the recorded row at *effort*. */
const groupName = (effort: "xhigh" | "low") => labelFor({ model: groupPage.items.find((row) => row.configuration.reasoning_effort === effort)!.configuration.model_name, effort });
/** The lineup chip's × for the row at *effort*, once the board draws it. */
const chip = (effort: "xhigh" | "low") => screen.findByRole("button", { name: `Remove ${groupName(effort)}` });
/** The picker's box for the row at *effort*. */
const box = (effort: "xhigh" | "low") => screen.getByRole("checkbox", { name: groupName(effort) });
/** Open the board's picker. */
const openPicker = async () => { await userEvent.setup().click(await screen.findByRole("button", { name: "+ Add run group" })); };

it.each([["custom", "compare"], ["dataset", "lineup"]] as const)("keeps both removes clicked before the %s board redraws", async (kind, field) => {
  window.history.replaceState(null, "", `/?view=analyze&${field}=${XHIGH_ROW}&${field}=${LOW_ROW}`);
  mount(kind);
  clickBeforeRedraw(await chip("xhigh"), await chip("low"));
  expect(addressed(field)).toEqual([]);
});

it.each([["custom", "compare"], ["dataset", "lineup"]] as const)("keeps both picker adds clicked before the %s board redraws", async (kind, field) => {
  window.history.replaceState(null, "", `/?view=analyze&${field}=`);
  mount(kind);
  await openPicker();
  clickBeforeRedraw(box("xhigh"), box("low"));
  expect(addressed(field)).toEqual([XHIGH_ROW, LOW_ROW]);
});

it.each([["custom", "compare"], ["dataset", "lineup"]] as const)("keeps a remove and an add clicked before the %s board redraws", async (kind, field) => {
  window.history.replaceState(null, "", `/?view=analyze&${field}=${XHIGH_ROW}`);
  mount(kind);
  await openPicker();
  clickBeforeRedraw(await chip("xhigh"), box("low"));
  expect(addressed(field)).toEqual([LOW_ROW]);
});

it("lists a group once when its undrawn box is clicked twice", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  mount("custom");
  await openPicker();
  clickBeforeRedraw(box("low"), box("low"));
  expect(addressed("compare")).toEqual([LOW_ROW]);
});

it("leaves a group out when its × is clicked twice before a redraw", async () => {
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&compare=${LOW_ROW}`);
  mount("custom");
  const remove = await chip("xhigh");
  clickBeforeRedraw(remove, remove);
  expect(addressed("compare")).toEqual([LOW_ROW]);
});

it("builds the first click on the drawn default lineup and the next on what it wrote", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  mount("custom");
  clickBeforeRedraw(await chip("xhigh"), await chip("low"));
  expect(new URLSearchParams(window.location.search).getAll("compare")).toEqual([""]);
});

it("builds a first click on the stored selection while the address names none", async () => {
  localStorage.setItem(`ge.analyze-selection:dev-contributor:custom:${FIRST}`, `compare=${XHIGH_ROW}&compare=${LOW_ROW}`);
  window.history.replaceState(null, "", "/?view=analyze");
  mount("custom");
  const first = await chip("xhigh");
  window.history.replaceState(null, "", "/?view=analyze");
  clickBeforeRedraw(first);
  expect(addressed("compare")).toEqual([LOW_ROW]);
});

it("keeps a saved run pick as its row when another group is clicked", async () => {
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}/run:${FIRST}`);
  mount("custom");
  await openPicker();
  clickBeforeRedraw(box("low"));
  expect(addressed("compare")).toEqual([XHIGH_ROW, LOW_ROW]);
});

it("lets a lineup set from outside between two clicks win", async () => {
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&compare=${LOW_ROW}`);
  mount("custom");
  const [first, second] = [await chip("xhigh"), await chip("low")];
  clickBeforeRedraw(first);
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&compare=${LOW_ROW}`);
  act(() => { fireEvent.click(second); });
  expect(addressed("compare")).toEqual([XHIGH_ROW]);
});

const THIRD = "33333333-3333-4333-8333-333333333333";

/** Serve SE Analyze's run table as two rounds of one batch, `FIRST` and `SECOND`, and `THIRD` in a row of its own. */
function serveBatch() {
  const original = vi.mocked(fetchRunGroups).getMockImplementation()!;
  vi.mocked(fetchRunGroups).mockImplementation(async (...args) => {
    const page = await original(...args);
    const [one, two] = page.items;
    return { ...page, total: 3, items: [one, { ...two, children: one.children }, { ...two, groupId: THIRD }] };
  });
  onTestFinished(() => { vi.mocked(fetchRunGroups).mockImplementation(original); });
}

/** Open SE Analyze's run table on a public dataset with *ids* ticked, the first as baseline. */
async function openRuns(ids: string[], baseline = ids[0]) {
  serveBatch();
  window.history.replaceState(null, "", `/?view=analyze&${ids.map((id) => `compare=${id}`).join("&")}&baseline=${baseline}`);
  mount();
  await openAnalyze();
  await screen.findByRole("checkbox", { name: /^Select all 2 rounds/ });
}

/** The run table's box for one round. */
const round = (id: string) => screen.getByRole("checkbox", { name: new RegExp(`\\(${id}\\)$`) });
/** The run table's box for the whole batch. */
const batch = () => screen.getByRole("checkbox", { name: /^Select all 2 rounds/ });

it("keeps a run cleared and a batch ticked before the run table redraws", async () => {
  await openRuns([THIRD]);
  clickBeforeRedraw(round(THIRD), batch());
  expect(addressed("compare")).toEqual([FIRST, SECOND]);
});

it("keeps a batch cleared and a run cleared before the run table redraws", async () => {
  await openRuns([FIRST, SECOND, THIRD]);
  clickBeforeRedraw(batch(), round(THIRD));
  expect(addressed("compare")).toEqual([]);
});

it("lists a run once when its undrawn box is clicked twice", async () => {
  await openRuns([THIRD]);
  clickBeforeRedraw(round(FIRST), round(FIRST));
  expect(addressed("compare")).toEqual([THIRD, FIRST]);
});

it("keeps a baseline chosen just before a run is cleared", async () => {
  await openRuns([FIRST, SECOND, THIRD]);
  clickBeforeRedraw(screen.getByRole("radio", { name: new RegExp(`\\(${THIRD}\\)$`) }), round(SECOND));
  expect(addressed("compare")).toEqual([FIRST, THIRD]);
  expect(addressed("baseline")).toEqual([THIRD]);
});

it("keeps a run ticked just before a baseline is chosen", async () => {
  await openRuns([FIRST, THIRD]);
  await userEvent.click(screen.getByText(/Choose runs and baseline/));
  await userEvent.click(screen.getByText("2 rounds"));
  expectColumnHeaders(round(SECOND), ["Select", "Baseline", "Tasks / versions", "Configuration", "Completed", "Date", "Analysis"]);
  clickBeforeRedraw(round(SECOND), screen.getByRole("radio", { name: new RegExp(`\\(${THIRD}\\)$`) }));
  expect(addressed("compare")).toEqual([FIRST, THIRD, SECOND]);
  expect(addressed("baseline")).toEqual([THIRD]);
});

it("keeps the drawn baseline when a run is ticked beside a stale one in the address", /** A building rounds board leaves the address's baseline uncleared. */ async () => {
  const original = vi.mocked(fetchAllDatasetLeaderboard).getMockImplementation()!;
  vi.mocked(fetchAllDatasetLeaderboard).mockImplementation(async (...args) => ({ ...(await original(...args))!, building: true }));
  onTestFinished(() => { vi.mocked(fetchAllDatasetLeaderboard).mockImplementation(original); });
  await openRuns([SECOND, FIRST], "gone");
  expect(screen.getByRole("radio", { name: new RegExp(`\\(${FIRST}\\)$`) })).toBeChecked();
  fireEvent.click(round(THIRD));
  expect(addressed("baseline")).toEqual([FIRST]);
});

it("keeps the chosen baseline when an unticked run's radio is clicked before the redraw", async () => {
  await openRuns([FIRST, SECOND, THIRD], SECOND);
  clickBeforeRedraw(round(THIRD), screen.getByRole("radio", { name: new RegExp(`\\(${THIRD}\\)$`) }));
  expect(addressed("compare")).toEqual([FIRST, SECOND]);
  expect(addressed("baseline")).toEqual([SECOND]);
});

it("names no model for a team group that recorded none", async () => {
  const groups = await vi.mocked(fetchRunGroups).getMockImplementation()!(undefined as never);
  const target = { harness: "team-harness", harnessVersion: "1", modelName: null, modelProvider: null, reasoningEffort: null };
  vi.mocked(fetchRunGroups).mockResolvedValueOnce({ ...groups, total: 1, items: [{ ...groups.items[0], targets: [target] }] } as never);
  window.history.replaceState(null, "", "/?view=analyze");
  mount();
  await openAnalyze();

  expect(await screen.findByText("unknown provider · team-harness@1 · default effort")).toBeInTheDocument();
});

it("draws the Analyze workspace strip as bold tabs that arrows walk without switching", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  mount("custom");
  const [metrics, analysis] = within(await screen.findByRole("tablist", { name: "Analyze workspace" })).getAllByRole("tab");
  expect([metrics!.tabIndex, analysis!.tabIndex]).toEqual([0, -1]);
  expect(metrics).toHaveClass("font-bold", "border-accent");
  expect(analysis).toHaveClass("font-bold", "border-transparent");
  metrics!.focus();
  fireEvent.keyDown(metrics!, { key: "ArrowRight" });
  expect(analysis).toHaveFocus();
  expect(analysis).toHaveAttribute("aria-selected", "false");
});
