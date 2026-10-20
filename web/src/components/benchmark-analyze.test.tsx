import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, onTestFinished, vi } from "vitest";
import * as identityStore from "@/lib/identity-store";
import { BenchmarkAnalyze } from "./benchmark-analyze";
import { deleteAnalysis, fetchAnalyses, fetchAnalysisFile, fetchAnalysis, launchAnalysis, launchComparison, previewAnalysisDeletion, type Analysis } from "@/data/analyses-client";
import { buildExport } from "@/data/analysis-export";
import { fetchRunGroup, fetchRunGroups } from "@/data/run-groups-client";
import { fetchCustomBenchmarkJson } from "@/data/custom-benchmarks-client";
import { fetchAllDatasetLeaderboard } from "@/data/dataset-client";
import { fetchRunObservability, fetchTrialSetObservability, loadRunTraces, ObservabilitySizeError } from "@/data/run-observability";
import { comparisonReplica, comparisonRow, COMPARISON_CANDIDATE } from "@/lib/zero-comparison.test-support";
import groupPage from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import groupsSummary from "@/data/__fixtures__/code-review-leaderboard-groups-summary.json";

const synced = vi.hoisted(() => ({ zero: undefined as unknown, invalidate: (client: { close: () => Promise<void> }) => { void client.close(); } }));
vi.mock("@/lib/zero-reads", () => ({ useInvalidateZeroReadClient: () => synced.invalidate, useZeroReadClient: () => synced.zero, zeroReadQueries: { comparisons: { page: (args: unknown) => args } } }));

const FIRST = "11111111-1111-4111-8111-111111111111";
/** Model rows of the recorded Group 2 page: gpt-6-luna at xhigh and at low. */
const XHIGH_ROW = "row:sha256:53109caf75f526c9ea3ae9d26f9cb9abf38a040f99a454907d5f7c29e396d337";
const LOW_ROW = "row:sha256:ad55d4efe660b640bb26265318a837946d24e3a3eeb1eb11bf3602372bf5a608";
const SECOND = "22222222-2222-4222-8222-222222222222";
const CAP_TITLE = "Metrics compares up to 8 at a time. Clear one to pick this.";

vi.mock("next/navigation", () => ({ useSearchParams: () => new URLSearchParams(window.location.search), useRouter: () => ({ replace: (url: string) => window.history.replaceState(null, "", url) }) }));
vi.mock("@/components/analyze-control", () => ({ AnalyzeControl: ({ launchable, target, onView, onPick, onLaunched }: { launchable?: boolean; target: unknown; onView?: () => void; onPick?: (id: string) => void; onLaunched?: () => void }) => <><span data-launchable={String(launchable)} data-target={JSON.stringify(target)}>Analyze control</span>{onView ? <button onClick={onView}>View analysis</button> : null}{onPick ? <button onClick={() => onPick("55555555-5555-4555-8555-555555555555")}>Pick older</button> : null}{onLaunched ? <button onClick={() => onLaunched()}>Launched</button> : null}</> }));
const CANCELLED = "44444444-4444-4444-8444-444444444444";
/** Slot counts as `RunGroupRead.progress` reports them; only the fields the Analyze tab reads. */
const progress = (succeeded: number, cancelled: number) => ({ queuedCount: 0, runningCount: 0, terminalCount: succeeded + cancelled, succeededCount: succeeded, failedCount: 0, cancelledCount: cancelled });
vi.mock("@/data/run-groups-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/run-groups-client")>(),
  fetchRunGroup: vi.fn(async (groupId: string) => ({ groupId, submittedBy: "dev-contributor" })),
  fetchRunGroups: vi.fn(async () => ({ total: 3, items: ([[FIRST, progress(6, 0)], [SECOND, progress(6, 0)], [CANCELLED, progress(0, 6)]] as const).map(([id, counts]) => ({
    groupId: id, submittedBy: "dev-contributor", createdAt: "2026-10-12T12:00:00Z", targets: [{ harness: "codex", harnessVersion: "1", modelName: "model", modelProvider: "openai", reasoningEffort: "high" }], environment: "docker", taskSetDigest: "sha256:abc", progress: counts,
    attempts: { completeCount: counts.succeededCount, scoredCount: counts.succeededCount, voidCount: 0, unscoredCount: 0, failedCount: 0, noAnswerCount: 0, totalCount: counts.terminalCount }, children: [{ taskName: "code-review/ge-d02", taskVersion: id === SECOND ? 5 : 4, taskId: FIRST, jobId: `${id}-job`, currentJobId: `${id}-job`, status: "succeeded" }],
  })) })),
}));
vi.mock("@/data/run-observability", async (importOriginal) => ({ ...await importOriginal<typeof import("@/data/run-observability")>(),
  fetchRunObservability: vi.fn(async () => ({ schema: 1, extractor_version: 1, scope: "indexed", executions: [] })), loadRunTraces: vi.fn(async (report) => report),
  fetchTrialSetObservability: vi.fn(async (id: string, trialIds: readonly string[]) => ({ schema: 1, extractor_version: 1, scope: "indexed", executions: trialIds.map((trial) => ({ execution_id: trial, trial_id: trial, task_id: FIRST, task_name: "org/task", capability: "Coding", harness: "codex", model: "gpt-6-luna", configuration: { harness_version: id }, outcome: "scored", reward: id === XHIGH_ROW ? .5 : 1, trace_status: "available", metrics: {}, tools: {}, findings: {}, criteria: [] })) })) }));
vi.mock("@/data/custom-benchmarks-client", async (importOriginal) => ({ ...await importOriginal<typeof import("@/data/custom-benchmarks-client")>(),
  // The recorded wire bodies, so the page schema parses what production sends.
  fetchCustomBenchmarkJson: vi.fn(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : groupPage) }));
vi.mock("@/data/analysis-export", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/data/analysis-export")>();
  return { ...actual, buildExport: vi.fn(actual.buildExport) };
});
vi.mock("@/data/dataset-client", async (importOriginal) => ({ ...await importOriginal<typeof import("@/data/dataset-client")>(), fetchAllDatasetLeaderboard: vi.fn(async () => ({ items: [] })) }));
vi.mock("@/data/analyses-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/analyses-client")>(),
  fetchAnalyses: vi.fn(async (target) => [{ analysisId: target.groupId, status: "ready", agent: "codex", producer: "run-analysis@0.4.0", createdAt: "2026-10-12T12:00:00Z" }]),
  // A ready analysis always names its entry file (`AnalysisDetail.entryFile`).
  fetchAnalysis: vi.fn(async () => ({ entryFile: "SUMMARY.md", files: [{ path: "SUMMARY.md" }, { path: "metrics.json" }] })),
  fetchAnalysisLaunchOptions: vi.fn(async () => ({ refusal: null })),
  launchAnalysis: vi.fn(async (target) => ({ status: "queued", analysisId: target.groupId })),
  launchComparison: vi.fn(async () => ({ analysisId: "33333333-3333-4333-8333-333333333333", status: "queued" })),
  previewAnalysisDeletion: vi.fn(),
  deleteAnalysis: vi.fn(),
  // The API returns each file with its path (`taskFileFromWire`), whatever file is asked for.
  fetchAnalysisFile: vi.fn(async (id, path) => ({ path, content: JSON.stringify({
    schema: 1, extractor_version: 1, scope: "benchmark executions; excludes analyst usage",
    executions: [{ execution_id: id, trial_id: id, task_id: FIRST, task_name: "org/task", capability: "Coding", harness: "codex", model: "model", configuration: {}, outcome: "scored", reward: id === FIRST ? 0.5 : 1, trace_status: "available", metrics: {}, tools: {}, findings: { weaknesses: ["Missed edge case"] } }],
  }) })),
}));

beforeEach(() => {
  synced.zero = undefined;
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  // jsdom has no layout; viewing a GE Analyze report scrolls it into view.
  Object.defineProperty(Element.prototype, "scrollIntoView", { configurable: true, value: vi.fn() });
  localStorage.clear();
  vi.clearAllMocks();
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : groupPage);
  vi.mocked(fetchRunObservability).mockImplementation(async (id) => ({ schema: 1, extractor_version: 1, scope: "indexed", executions: [{ execution_id: id, trial_id: id, task_id: FIRST, task_name: "org/task", capability: "Coding", harness: "codex", model: "model", configuration: {}, outcome: "scored", reward: id === FIRST ? .5 : 1, trace_status: "unavailable", metrics: {}, tools: {}, findings: {}, criteria: [] }] }));
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&compare=${SECOND}&baseline=${FIRST}`);
});
afterEach(() => { cleanup(); vi.unstubAllEnvs(); });

/** Mount the real comparison view with isolated query state. */
function mount(kind: "custom" | "dataset" = "dataset", client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })) {
  return render(<BenchmarkAnalyze source={{ kind, id: FIRST }} hasPrompts />, {
    wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
}

/** Loaded parent submitters authorize model rows without extra ownership reads. */
it("uses the parent run list for model-row ownership without fetching each full run", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const ids = [...new Set([...groupPage.items, ...groupPage.incomplete].flatMap((row) => row.evidence.map((item) => item.group_id)))];
  client.setQueryData(["run-groups", "dev-contributor", `custom:${FIRST}`, 50, 0], {
    total: ids.length, items: ids.map((groupId) => ({ groupId, submittedBy: "dev-contributor" })),
  });
  const user = userEvent.setup();
  mount("custom", client);
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
  await waitFor(() => expect(screen.getAllByText("Analyze control").every((control) => control.getAttribute("data-launchable") === "true")).toBe(true));
  expect(fetchRunGroup).not.toHaveBeenCalled();
  expect(fetchRunGroups).not.toHaveBeenCalled();
});

/** Admin launch rights require no per-run ownership fetches. */
it("allows admins to launch model-row analyses without fetching run ownership", async () => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
  await waitFor(() => expect(screen.getAllByText("Analyze control").every((control) => control.getAttribute("data-launchable") === "true")).toBe(true));
  expect(fetchRunGroup).not.toHaveBeenCalled();
});

/** Cached immutable submitters stay reusable beyond live run-detail freshness. */
it("keeps immutable off-page ownership cached after other run details become stale", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const ids = [...new Set([...groupPage.items, ...groupPage.incomplete].flatMap((row) => row.evidence.map((item) => item.group_id)))];
  for (const groupId of ids) client.setQueryData(["run-group", "dev-contributor", groupId], {
    groupId, submittedBy: "dev-contributor",
  }, { updatedAt: Date.now() - 60_000 });
  const user = userEvent.setup();
  mount("custom", client);
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
  await waitFor(() => expect(screen.getAllByText("Analyze control").every((control) => control.getAttribute("data-launchable") === "true")).toBe(true));
  expect(fetchRunGroup).not.toHaveBeenCalled();
});

/** Foreign submitters stay blocked while only missing owners require a read. */
it("keeps foreign cached owners blocked and reads only missing owners", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const ids = [...new Set([...groupPage.items, ...groupPage.incomplete].flatMap((row) => row.evidence.map((item) => item.group_id)))];
  const missing = ids[0];
  client.setQueryData(["run-groups", "dev-contributor", `custom:${FIRST}`, 50, 0], {
    total: ids.length, items: ids.slice(1).map((groupId) => ({ groupId, submittedBy: "foreign-owner" })),
  });
  const user = userEvent.setup();
  mount("custom", client);
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
  await waitFor(() => expect(screen.getAllByText("Analyze control").some((control) => control.getAttribute("data-launchable") === "true")).toBe(true));
  expect(screen.getAllByText("Analyze control").filter((control) => control.getAttribute("data-launchable") === "true")).toHaveLength(1);
  expect(fetchRunGroup).toHaveBeenCalledExactlyOnceWith(missing, expect.anything());
});

/** Report selection and rendered results share one ready detail read. */
it("reuses a ready report detail between report selection and its rendered results", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
  await user.click((await screen.findAllByRole("button", { name: "View analysis" }))[0]);
  await screen.findByRole("link", { name: "Open complete GE Analyze report" });
  expect(fetchAnalysis).toHaveBeenCalledTimes(1);
});

/** Public round selection must load its snapshot and render its recorded metrics. */
it("labels, filters and loads public rounds by their recorded configuration", async () => {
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
  const original = vi.mocked(fetchRunObservability).getMockImplementation()!;
  vi.mocked(fetchRunObservability).mockImplementation(async (id, signal, kind) => {
    const indexed = await original(id, signal, kind);
    return id === roundId ? { ...indexed, executions: indexed.executions.map((entry) => ({
      ...entry, harness: "round-harness", model: "round-model", reward: .73,
      configuration: { agent_version: "2.3.4", reasoning_effort: "medium" },
    })) } : indexed;
  });
  onTestFinished(() => { vi.mocked(fetchRunObservability).mockImplementation(original); });
  const user = userEvent.setup();
  const view = mount("dataset");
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
  // Next rerenders search-param consumers after navigation; the history-only mock needs that signal.
  view.rerender(<BenchmarkAnalyze source={{ kind: "dataset", id: FIRST }} hasPrompts />);
  await waitFor(() => expect(fetchRunObservability).toHaveBeenCalledWith(
    roundId, expect.any(AbortSignal), "round",
  ));
  await user.selectOptions(screen.getByRole("combobox", { name: "Inspect run" }), roundId);
  await waitFor(() => expect(screen.getAllByText("0.73").some((node) => node.closest("details") === null)).toBe(true));
  expect(screen.getAllByText("0.73").find((node) => node.closest("details") === null)).toBeVisible();
});

it("loads a saved report's multi-step traces with the steps the live projection recorded", async () => {
  // The saved metrics.json rows (fetchAnalysisFile above) carry no steps, as ra_metrics writes them.
  const steps = ["security", "tests"].map((step_name) => ({ step_name, status: "scored", exception_type: null, input_tokens: null, cached_tokens: null,
    output_tokens: null, cost_usd: null, agent_seconds: null, verifier_seconds: null, rewards: {} }));
  vi.mocked(fetchRunObservability).mockImplementation(async () => ({ schema: 1, extractor_version: 1, scope: "indexed", executions: [{
    execution_id: FIRST, trial_id: FIRST, task_id: FIRST, task_name: "org/task", capability: null, harness: "codex", model: "model", configuration: {},
    outcome: "scored", reward: 0.5, trace_status: "unavailable", metrics: {}, tools: {}, findings: {}, criteria: [], steps }] }) as never);
  onTestFinished(() => { vi.mocked(fetchRunObservability).mockImplementation(async () => ({ schema: 1, extractor_version: 1, scope: "indexed", executions: [] }) as never); });
  mount();
  await screen.findByText(/1 matched tasks/);
  await waitFor(() => expect(loadRunTraces).toHaveBeenCalledWith(
    expect.objectContaining({ executions: expect.arrayContaining([expect.objectContaining({ trial_id: FIRST, steps })]) }), expect.anything(), expect.any(Function)));
});

it("keeps showing a saved report when the live read that adds its steps fails", async () => {
  vi.mocked(fetchRunObservability).mockImplementation(async () => { throw new Error("trial read failed"); });
  onTestFinished(() => { vi.mocked(fetchRunObservability).mockImplementation(async () => ({ schema: 1, extractor_version: 1, scope: "indexed", executions: [] }) as never); });
  mount();
  // The saved metrics.json still renders; only the step paths are missing.
  expect(await screen.findByText(/1 matched tasks/)).toBeInTheDocument();
});

it("reloads a saved report's traces once Refresh fills in the steps an earlier live read could not", async () => {
  const steps = ["security", "tests"].map((step_name) => ({ step_name, status: "scored", exception_type: null, input_tokens: null, cached_tokens: null,
    output_tokens: null, cost_usd: null, agent_seconds: null, verifier_seconds: null, rewards: {} }));
  /** The live projection with no executions, as the module mock starts. */
  const empty = async () => ({ schema: 1, extractor_version: 1, scope: "indexed", executions: [] });
  vi.mocked(fetchRunObservability).mockImplementation(async () => { throw new Error("trial read failed"); });
  onTestFinished(() => { vi.mocked(fetchRunObservability).mockImplementation(empty as never); });
  const user = userEvent.setup();
  mount();
  await screen.findByText(/1 matched tasks/);
  vi.mocked(fetchRunObservability).mockImplementation(async () => ({ schema: 1, extractor_version: 1, scope: "indexed", executions: [{
    execution_id: FIRST, trial_id: FIRST, task_id: FIRST, task_name: "org/task", capability: null, harness: "codex", model: "model", configuration: {},
    outcome: "scored", reward: 0.5, trace_status: "unavailable", metrics: {}, tools: {}, findings: {}, criteria: [], steps }] }) as never);
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(loadRunTraces).toHaveBeenCalledWith(
    expect.objectContaining({ executions: expect.arrayContaining([expect.objectContaining({ trial_id: FIRST, steps })]) }), expect.anything(), expect.any(Function)));
});

it("reloads a saved report's traces when Refresh brings newer step records", async () => {
  /** The live projection of FIRST's trial with the given step names. */
  const live = (names: string[]) => async () => ({ schema: 1, extractor_version: 1, scope: "indexed", executions: [{
    execution_id: FIRST, trial_id: FIRST, task_id: FIRST, task_name: "org/task", capability: null, harness: "codex", model: "model", configuration: {},
    outcome: "scored", reward: 0.5, trace_status: "unavailable", metrics: {}, tools: {}, findings: {}, criteria: [],
    steps: names.map((step_name) => ({ step_name, status: "scored", exception_type: null, input_tokens: null, cached_tokens: null,
      output_tokens: null, cost_usd: null, agent_seconds: null, verifier_seconds: null, rewards: {} })) }] });
  vi.mocked(fetchRunObservability).mockImplementation(live(["security"]) as never);
  onTestFinished(() => { vi.mocked(fetchRunObservability).mockImplementation(async () => ({ schema: 1, extractor_version: 1, scope: "indexed", executions: [] }) as never); });
  const user = userEvent.setup();
  mount();
  await screen.findByText(/1 matched tasks/);
  vi.mocked(fetchRunObservability).mockImplementation(live(["security", "tests"]) as never);
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(loadRunTraces).toHaveBeenCalledWith(
    expect.objectContaining({ executions: expect.arrayContaining([expect.objectContaining({ trial_id: FIRST,
      steps: [expect.objectContaining({ step_name: "security" }), expect.objectContaining({ step_name: "tests" })] })]) }), expect.anything(), expect.any(Function)));
});

it("loads selected reports, shows matched improvements, and launches one analysis per target", async () => {
  const user = userEvent.setup();
  mount();
  await screen.findByText(/1 matched tasks · 1 improved/);
  expect(fetchAnalysisFile).not.toHaveBeenCalled();
  expect(screen.getByRole("radio", { name: new RegExp(FIRST) })).toBeChecked();
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  await user.click(screen.getByRole("button", { name: "Run GE Analyze (2)" }));
  await waitFor(() => expect(launchAnalysis).toHaveBeenCalledTimes(2));
  expect(launchAnalysis).toHaveBeenCalledWith({ kind: "run_group", groupId: FIRST }, undefined);
  expect(launchAnalysis).toHaveBeenCalledWith({ kind: "run_group", groupId: SECOND }, undefined);
  expect(screen.queryByRole("link", { name: "Edit prompts" })).not.toBeInTheDocument();
  expect(launchComparison).not.toHaveBeenCalled();
});

it("leaves out a run group whose every slot was cancelled, even when the URL selects it", async () => {
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&compare=${SECOND}&compare=${CANCELLED}&baseline=${FIRST}`);
  const user = userEvent.setup();
  mount();
  await screen.findByText(/1 matched tasks · 1 improved/);
  expect(screen.getByText(/Choose runs and baseline · 2 selected/)).toBeInTheDocument();
  expect(screen.queryByRole("radio", { name: new RegExp(CANCELLED) })).not.toBeInTheDocument();
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  await user.click(screen.getByRole("button", { name: "Run GE Analyze (2)" }));
  await waitFor(() => expect(launchAnalysis).toHaveBeenCalledTimes(2));
  expect(launchAnalysis).not.toHaveBeenCalledWith({ kind: "run_group", groupId: CANCELLED }, undefined);
});

it("moves the baseline to the first remaining run when the URL names a cancelled group as baseline", async () => {
  window.history.replaceState(null, "", `/?view=analyze&compare=${CANCELLED}&compare=${FIRST}&compare=${SECOND}&baseline=${CANCELLED}&baseline_configuration=stale`);
  mount();
  await screen.findByText(/1 matched tasks · 1 improved/);
  expect(screen.getByRole("radio", { name: new RegExp(FIRST) })).toBeChecked();
  // The fallback is written back like a manual baseline change: the old run's configuration no longer applies.
  await waitFor(() => expect(new URLSearchParams(window.location.search).get("baseline")).toBe(FIRST));
  expect(new URLSearchParams(window.location.search).has("baseline_configuration")).toBe(false);
});

it("carries the earlier recommendations into each follow-up analysis", async () => {
  window.history.replaceState(null, "", `${window.location.href}&previous_analysis=${FIRST}`);
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  await user.click(await screen.findByRole("button", { name: "Run GE Analyze (2)" }));
  await waitFor(() => expect(launchAnalysis).toHaveBeenCalledTimes(2));
  expect(launchAnalysis).toHaveBeenCalledWith({ kind: "run_group", groupId: SECOND }, FIRST);
});

it("does not compare older reports using live metrics as a substitute", async () => {
  vi.mocked(fetchAnalysis).mockResolvedValueOnce({ entryFile: "SUMMARY.md", files: [] } as never).mockResolvedValueOnce({ entryFile: "SUMMARY.md", files: [] } as never);
  const user = userEvent.setup();
  mount();
  await screen.findAllByText(/indexed/);
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  expect(screen.getByRole("button", { name: "Compare GE Analyze reports" })).toBeDisabled();
});

it("pins the chosen baseline when saving a comparison", async () => {
  window.history.replaceState(null, "", `/?compare=${FIRST}&compare=${SECOND}&baseline=${SECOND}`);
  const user = userEvent.setup();
  mount();
  await screen.findByText(/1 matched tasks/);
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  await user.click(screen.getByRole("button", { name: "Compare GE Analyze reports" }));
  await waitFor(() => expect(launchComparison).toHaveBeenCalledWith([SECOND, FIRST], SECOND));
  expect(new URLSearchParams(window.location.search).get("comparison")).toBe("33333333-3333-4333-8333-333333333333");
});

it("does not apply a report's recommendations back to its source run", async () => {
  window.history.replaceState(null, "", `${window.location.href}&previous_analysis=${FIRST}`);
  const user = userEvent.setup();
  mount();
  await screen.findByText(/1 matched tasks/);
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  vi.mocked(fetchAnalysis).mockResolvedValueOnce({ groupId: FIRST, entryFile: "SUMMARY.md", files: [] } as never);
  await user.click(screen.getByRole("button", { name: "Run GE Analyze (2)" }));
  await waitFor(() => expect(launchAnalysis).toHaveBeenCalledTimes(2));
  expect(launchAnalysis).toHaveBeenCalledWith({ kind: "run_group", groupId: FIRST }, undefined);
  expect(launchAnalysis).toHaveBeenCalledWith({ kind: "run_group", groupId: SECOND }, FIRST);
});


it("opens the existing Prompts workspace with the displayed report's recommendations", async () => {
  const user = userEvent.setup();
  mount();
  await screen.findByText(/1 matched tasks/);
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  await user.click(screen.getAllByRole("button", { name: "Use recommendations" })[1]);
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
  const user = userEvent.setup();
  mount();
  await screen.findByText(/1 matched tasks/);
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  await user.click(screen.getByRole("button", { name: "Compare GE Analyze reports" }));
  await waitFor(() => expect(launchComparison).toHaveBeenCalledWith([FIRST, SECOND], FIRST));
  expect(fetchAnalysis).not.toHaveBeenCalledWith("uploaded", expect.anything());
});

it("does not enable comparison from uploaded reports alone", async () => {
  vi.mocked(fetchAnalyses).mockImplementationOnce(async () => [{ analysisId: "uploaded", status: "ready", agent: null, producer: "run-analysis@0.4.0" }] as never);
  const user = userEvent.setup();
  mount();
  expect(await screen.findAllByText("indexed. Means include all scored attempts; leaderboard attempt selection may differ.")).toHaveLength(2);
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  expect(screen.getByRole("button", { name: "Compare GE Analyze reports" })).toBeDisabled();
});

it.each(["custom", "dataset"] as const)("describes the actual %s metrics scope", async (kind) => {
  mount(kind);
  expect(screen.getByText(/trace behavior load automatically/)).toBeInTheDocument();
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
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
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

it("exports a row's executions under the run and job its leaderboard evidence names", async () => {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const user = userEvent.setup();
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&baseline=${XHIGH_ROW}`);
  mount("custom");
  await user.click(await screen.findByRole("button", { name: "Export CSV (1)" }));
  await waitFor(() => expect(buildExport).toHaveBeenCalled());
  const executions = vi.mocked(buildExport).mock.calls.at(-1)![0].flatMap((report) => report.executions);
  expect(executions.map((e) => [e.trial_id, e.lineage?.run_group_id, e.lineage?.job_id]).sort())
    .toEqual(xhigh.evidence.map((item) => [item.trial_id, item.group_id, item.job_id]).sort());
});

it("exports only the ticked model rows of a custom benchmark, adding criterion text only when asked", async () => {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  // Hold the one-second revoke instead of racing a real timer; every other timer runs as usual.
  const realSetTimeout = globalThis.setTimeout;
  let revoke: (() => void) | undefined;
  const timers = vi.spyOn(globalThis, "setTimeout").mockImplementation(((handler: () => void, delay?: number, ...rest: unknown[]) => {
    if (delay === 1000 && String(handler).includes("revokeObjectURL")) { revoke = handler; return 0; }
    return realSetTimeout(handler, delay, ...rest);
  }) as unknown as typeof setTimeout);
  onTestFinished(() => { timers.mockRestore(); });
  const user = userEvent.setup();
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&compare=${LOW_ROW}&baseline=${XHIGH_ROW}`);
  mount("custom");
  await screen.findByText(/1 matched tasks/);
  await user.click(screen.getByRole("button", { name: "Export CSV (2)" }));
  await waitFor(() => expect(click).toHaveBeenCalledTimes(1));
  // The export's own reports, one per ticked run (the dashboard's loads would satisfy a fetch count).
  expect(vi.mocked(buildExport).mock.calls[0][0]).toHaveLength(2);
  expect(buildExport).toHaveBeenLastCalledWith(expect.any(Array), expect.objectContaining({ runIds: ["a6f63170-5bc1-4773-8131-f7fdfbb0e7d2", "2bb1c913-8002-4c1a-bafc-d2b12f5deedf"], includeCriterionText: false }));
  // The blob URL outlives click() so a browser that starts the download late still gets it.
  expect(revoke).toBeDefined();
  expect(URL.revokeObjectURL).not.toHaveBeenCalled();
  revoke!();
  expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:export");
  expect(vi.mocked(buildExport).mock.results[0].value.map((f: { name: string }) => f.name)).toEqual(["executions.csv", "steps.csv", "criteria.csv", "manifest.json"]);
  await user.click(screen.getByRole("checkbox", { name: "Include criterion text" }));
  await user.click(screen.getByRole("button", { name: "Export CSV (2)" }));
  await waitFor(() => expect(buildExport).toHaveBeenLastCalledWith(expect.any(Array), expect.objectContaining({ includeCriterionText: true })));
  click.mockRestore();
});

it("leaves an unticked row's id and report out of the export", async () => {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  // Both rows are listed; only the first is ticked.
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&baseline=${XHIGH_ROW}`);
  const user = userEvent.setup();
  mount("custom");
  expect(await screen.findByRole("checkbox", { name: "Select gpt-6-luna · codex@0.162.1 · low" })).not.toBeChecked();
  await user.click(screen.getByRole("button", { name: "Export CSV (1)" }));
  await waitFor(() => expect(click).toHaveBeenCalledTimes(1));
  expect(buildExport).toHaveBeenLastCalledWith(expect.any(Array), expect.objectContaining({ runIds: ["a6f63170-5bc1-4773-8131-f7fdfbb0e7d2"] }));
  expect(vi.mocked(buildExport).mock.lastCall![0]).toHaveLength(1);
  click.mockRestore();
});

it("exports from the traces the dashboard already loaded when both read live data", async () => {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  // No saved report, so the dashboard shows the same live indexed data the export reads.
  const original = vi.mocked(fetchAnalyses).getMockImplementation()!;
  onTestFinished(() => { vi.mocked(fetchAnalyses).mockImplementation(original); });
  vi.mocked(fetchAnalyses).mockImplementation(async () => []);
  const user = userEvent.setup();
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&compare=${LOW_ROW}&baseline=${XHIGH_ROW}`);
  mount("custom");
  const exportButton = await screen.findByRole("button", { name: "Export CSV (2)" });
  await waitFor(() => expect(loadRunTraces).toHaveBeenCalledTimes(2));
  await user.click(exportButton);
  await waitFor(() => expect(click).toHaveBeenCalledTimes(1));
  expect(loadRunTraces).toHaveBeenCalledTimes(2);
  click.mockRestore();
});

it("says why an export failed and lets the user try again", async () => {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  vi.mocked(buildExport).mockImplementationOnce(() => { throw new Error("trace read failed"); });
  const user = userEvent.setup();
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&compare=${LOW_ROW}&baseline=${XHIGH_ROW}`);
  mount("custom");
  await screen.findByText(/1 matched tasks/);
  await user.click(screen.getByRole("button", { name: "Export CSV (2)" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("trace read failed");
  expect(click).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Export CSV (2)" })).toBeEnabled();
  click.mockRestore();
});

it("lists one row per model and reasoning setting of the selected group, without reading the run list", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  mount("custom");
  for (const effort of ["xhigh", "low", "medium"]) expect(await screen.findByRole("checkbox", { name: `Select gpt-6-luna · codex@0.162.1 · ${effort}` })).toBeInTheDocument();
  expect(screen.getByRole("combobox", { name: "Leaderboard group" })).toHaveValue("00000000-0000-0000-0000-000000000000");
  expect(fetchRunGroups).not.toHaveBeenCalled();
});

it("reads a selected row's metrics once, from the exact trials its leaderboard row pools", async () => {
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&baseline=${XHIGH_ROW}`);
  mount("custom");
  await waitFor(() => expect(fetchTrialSetObservability).toHaveBeenCalledWith(XHIGH_ROW, ["4d772b63-31f6-4ce0-8138-0fd53e5eca41", "5c709912-3064-4a45-b55e-7d462a101531", "b857c25e-edad-48db-b1f4-a30736aff633"], expect.anything()));
  expect(fetchTrialSetObservability).toHaveBeenCalledTimes(1);
  expect(fetchRunObservability).not.toHaveBeenCalled();
});

it("keeps one multi-target run's appearances in different rows separately selectable", async () => {
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const shared = xhigh.evidence[0].group_id;
  // One run group that launched both targets pools into both model rows.
  const page = { ...groupPage, items: groupPage.items.map((row) => row === xhigh ? row : { ...row, evidence: row.evidence.map((item) => ({ ...item, group_id: shared })) }) };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : page);
  onTestFinished(() => { vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : groupPage); });
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  const run = `run ${shared.slice(0, 8)}`;
  await user.click(await screen.findByRole("checkbox", { name: `Select gpt-6-luna · codex@0.162.1 · xhigh · ${run}` }));
  expect(screen.getByRole("checkbox", { name: `Select gpt-6-luna · codex@0.162.1 · xhigh · ${run}` })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: `Select gpt-6-luna · codex@0.162.1 · low · ${run}` })).not.toBeChecked();
  await waitFor(() => expect(fetchTrialSetObservability).toHaveBeenCalledTimes(1));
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

it("keeps a row ticked on one page selected after paging to the next", async () => {
  const low = groupPage.items.find((row) => row.configuration.reasoning_effort === "low")!;
  const nextRow = { ...low, configuration_id: "page-two-row", configuration: { ...low.configuration, reasoning_effort: "max" } };
  const pageTwo = { ...groupPage, items: [nextRow], incomplete: [], offset: 50, total: 51, limit: 50 };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : path.includes("offset=50") ? pageTwo : { ...groupPage, total: 51, limit: 50 });
  onTestFinished(() => { vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : groupPage); });
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("checkbox", { name: "Select gpt-6-luna · codex@0.162.1 · xhigh" }));
  await user.click(within(await screen.findByRole("navigation", { name: "Model row pages" })).getByRole("button", { name: "Next" }));
  await user.click(await screen.findByRole("checkbox", { name: "Select gpt-6-luna · codex@0.162.1 · max" }));
  await waitFor(() => expect(new URL(window.location.href).searchParams.getAll("compare")).toEqual([XHIGH_ROW, "row:page-two-row"]));
});

/** Rows ticked on pages not loaded yet still count against the Metrics cap. */
it("counts selections on unloaded leaderboard pages in the cap header", async () => {
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : { ...groupPage, total: 51, limit: 50 });
  onTestFinished(() => { vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : groupPage); });
  const elsewhere = Array.from({ length: 7 }, (_, index) => `row:sha256:page-two-${index}`);
  window.history.replaceState(null, "", `/?view=analyze&${[XHIGH_ROW, ...elsewhere].map((id) => `compare=${encodeURIComponent(id)}`).join("&")}`);
  mount("custom");
  const low = await screen.findByRole("checkbox", { name: "Select gpt-6-luna · codex@0.162.1 · low" });
  expect(screen.getByText("Load the remaining pages to resolve selected rows before updating the Task QA selection.")).toBeInTheDocument();
  expect(within(screen.getByRole("region", { name: "Model rows" })).getByRole("columnheader", { name: /^Select/ })).toHaveTextContent("Select8/8");
  expect(low).toBeDisabled();
});

it("keeps refreshed selections unresolved until every leaderboard page confirms a row is absent", async () => {
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  let first: typeof groupPage = { ...groupPage, total: 51, limit: 50 };
  const second = { ...groupPage, items: [], incomplete: [], offset: 50, total: 51, limit: 50 };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : path.includes("offset=50") ? second : first);
  onTestFinished(() => { vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : groupPage); });
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("checkbox", { name: "Select gpt-6-luna · codex@0.162.1 · xhigh" }));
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

it("exports a run once when its model row is ticked beside it", async () => {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const run = `${XHIGH_ROW}/run:${xhigh.evidence[0].group_id}`;
  const user = userEvent.setup();
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&compare=${encodeURIComponent(run)}&baseline=${XHIGH_ROW}`);
  mount("custom");
  await user.click(await screen.findByRole("button", { name: "Export CSV (2)" }));
  await waitFor(() => expect(buildExport).toHaveBeenCalled());
  const trials = vi.mocked(buildExport).mock.calls.at(-1)![0].flatMap((report) => report.executions.map((e) => e.trial_id));
  expect(trials).toHaveLength(new Set(trials).size);
  expect(new Set(trials)).toEqual(new Set(xhigh.evidence.map((item) => item.trial_id)));
});

it("names the provider when two rows differ only by it", async () => {
  const low = groupPage.items.find((row) => row.configuration.reasoning_effort === "low")!;
  const other = { ...low, configuration_id: "other-provider", configuration: { ...low.configuration, model_provider: "azure" } };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : { ...groupPage, items: [...groupPage.items, other] });
  onTestFinished(() => { vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : groupPage); });
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  mount("custom");
  const provider = String(low.configuration.model_provider);
  expect(await screen.findByRole("checkbox", { name: `Select gpt-6-luna · codex@0.162.1 · low · ${provider}` })).toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: "Select gpt-6-luna · codex@0.162.1 · low · azure" })).toBeInTheDocument();
});

it("puts GE analyze and a row's report on every row, with nothing to select or baseline", async () => {
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&baseline=${XHIGH_ROW}`);
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
  await waitFor(() => expect(screen.getAllByText("Analyze control")).toHaveLength(groupPage.items.length + groupPage.incomplete.length));
  expect(screen.queryByRole("checkbox", { name: /^Select / })).toBeNull();
  expect(screen.queryByRole("radio", { name: /^Baseline / })).toBeNull();
  expect(screen.queryByRole("button", { name: /Run GE Analyze/ })).toBeNull();
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  // A one-run row is that run, so the reports made on it before rows existed still show.
  const targets = screen.getAllByText("Analyze control").map((control) => JSON.parse(control.getAttribute("data-target")!));
  expect(targets).toContainEqual({ kind: "run_group", groupId: xhigh.evidence[0].group_id });
  await waitFor(() => expect(document.querySelectorAll("[data-launchable='true']")).toHaveLength(targets.length));
});

it("analyzes a row pooled from several runs by its jobs, launchable only when the viewer submitted every run", async () => {
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const other = { group_id: "c2b1d0e4-8d7a-4b5f-9e2c-1a3b4c5d6e7f", job_id: "d3c2b1a0-9e8d-4c7b-8a6f-5e4d3c2b1a09" };
  const page = { ...groupPage, items: groupPage.items.map((row) => row !== xhigh ? row : { ...row, evidence: row.evidence.map((item, index) => index === 2 ? { ...item, ...other } : item) }) };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : page);
  onTestFinished(() => { vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : groupPage); });
  vi.mocked(fetchRunGroup).mockImplementation(async (groupId: string) => ({ groupId, submittedBy: groupId === other.group_id ? "someone-else" : "dev-contributor" }) as never);
  onTestFinished(() => { vi.mocked(fetchRunGroup).mockImplementation(async (groupId: string) => ({ groupId, submittedBy: "dev-contributor" }) as never); });
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
  const target = JSON.stringify({ kind: "jobs", jobIds: [xhigh.evidence[0].job_id, other.job_id], trialIds: xhigh.evidence.map((item) => item.trial_id).sort() });
  const pooled = await waitFor(() => screen.getAllByText("Analyze control").find((control) => control.getAttribute("data-target") === target)!);
  await waitFor(() => expect(fetchRunGroup).toHaveBeenCalledWith(other.group_id, expect.anything()));
  expect(pooled).toHaveAttribute("data-launchable", "false");
});

it("analyzes a run that feeds several rows by each row's own trials, not the whole run or its jobs", async () => {
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const shared = xhigh.evidence[0].group_id;
  // One run group that launched both targets pools into both model rows.
  const page = { ...groupPage, items: groupPage.items.map((row) => row === xhigh ? row : { ...row, evidence: row.evidence.map((item) => ({ ...item, group_id: shared })) }) };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : page);
  onTestFinished(() => { vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : groupPage); });
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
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
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
  const handedOff = () => JSON.parse(localStorage.getItem(`ge.task-qa-analyze:dev-contributor:${FIRST}`) ?? "null")?.analysis_ids;
  await waitFor(() => expect(handedOff()).toEqual([NEWER]));
  const index = screen.getAllByText("Analyze control").findIndex((control) => control.getAttribute("data-target")!.includes(low.evidence[0].group_id));
  await user.click(screen.getAllByRole("button", { name: "View analysis" })[index]);
  expect(await screen.findByRole("heading", { name: "gpt-6-luna · codex@0.162.1 · low" })).toBeInTheDocument();
  await waitFor(() => expect(fetchAnalyses).toHaveBeenCalledWith({ kind: "run_group", groupId: low.evidence[0].group_id }, expect.anything()));
  expect(handedOff()).toEqual([NEWER]);
  expect(xhigh.evidence[0].group_id).not.toBe(low.evidence[0].group_id);
});

it("shows no report below the GE Analyze table until a row's View analysis is clicked, whatever Metrics selected", async () => {
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&baseline=${XHIGH_ROW}`);
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
  await screen.findAllByText("Analyze control");
  expect(screen.queryByRole("heading", { name: "gpt-6-luna · codex@0.162.1 · xhigh" })).toBeNull();
  expect(screen.queryByText(/No completed GE Analyze report yet/)).toBeNull();
});

it("closes a viewed report when the workspace tab changes", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
  await user.click((await screen.findAllByRole("button", { name: "View analysis" }))[0]);
  const heading = await screen.findByRole("heading", { name: /gpt-6-luna · codex@0\.162\.1/ });
  await user.click(screen.getByRole("tab", { name: "Metrics" }));
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  await screen.findAllByText("Analyze control");
  expect(screen.queryByRole("heading", { name: heading.textContent! })).toBeNull();
});

it("lets no row claim a whole run when the group spans more than one leaderboard page", async () => {
  const page = { ...groupPage, total: groupPage.items.length + 50, limit: 50 };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : page);
  onTestFinished(() => { vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : groupPage); });
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
  const targets = (await screen.findAllByText("Analyze control")).map((control) => JSON.parse(control.getAttribute("data-target")!));
  expect(targets.length).toBeGreaterThan(0);
  for (const target of targets) expect(target.kind).toBe("jobs");
});

it("shows a row's newest report when it is viewed again after a launch added one", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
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
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  await view();
  await waitFor(() => expect(fetchAnalysis).toHaveBeenCalledWith(NEWER, expect.anything()));
});

it("reloads the open row's report when that row launches a new analysis", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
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
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
  await user.click((await screen.findAllByRole("button", { name: "View analysis" }))[0]);
  const heading = await screen.findByRole("heading", { name: /gpt-6-luna · codex@0\.162\.1/ });
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(screen.queryByRole("heading", { name: heading.textContent! })).toBeNull());
});

it("shows the analysis picked on a row below the table and keeps the pick in the URL", async () => {
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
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
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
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
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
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

it("lets only a run's submitter launch GE Analyze on a run inside a row", async () => {
  const run = "a6f63170-5bc1-4773-8131-f7fdfbb0e7d2";
  const pick = `row:sha256:53109caf75f526c9ea3ae9d26f9cb9abf38a040f99a454907d5f7c29e396d337/run:${run}`;
  window.history.replaceState(null, "", `/?view=analyze&compare=${pick}&baseline=${pick}`);
  const { unmount } = mount("custom");
  await waitFor(() => expect(document.querySelector("[data-launchable='true']")).not.toBeNull());
  unmount();
  vi.mocked(fetchRunGroup).mockResolvedValueOnce({ groupId: run, submittedBy: "someone-else" } as never);
  mount("custom");
  await waitFor(() => expect(document.querySelector("[data-launchable='false']")).not.toBeNull());
  expect(document.querySelector("[data-launchable='true']")).toBeNull();
});

it("offers no export on a public dataset leaderboard", async () => {
  mount("dataset");
  await screen.findByText(/1 matched tasks/);
  expect(screen.queryByRole("button", { name: /Export CSV/ })).not.toBeInTheDocument();
});

it("shows missing capability metadata as unavailable instead of an Unclassified aggregate", async () => {
  vi.mocked(fetchAnalysisFile).mockResolvedValueOnce({ content: JSON.stringify({schema: 1, extractor_version: 1, scope: "indexed capability test", executions: [{execution_id: FIRST, task_id: FIRST, trial_id: FIRST, task_name: "task", capability: null, harness: "codex", model: "model", outcome: "scored", reward: 1, trace_status: "unavailable", metrics: {}, tools: {}, findings: {}}]}) } as never);
  vi.mocked(fetchRunObservability).mockResolvedValueOnce({ schema: 1, extractor_version: 1, scope: "indexed capability test", executions: [{ execution_id: FIRST, trial_id: FIRST, task_id: FIRST, task_name: "task", capability: null, harness: "codex", model: "model", configuration: {}, outcome: "scored", reward: 1, trace_status: "unavailable", metrics: {}, tools: {}, findings: {}, criteria: [] }] });
  mount();
  expect(await screen.findByText("Capability metadata unavailable for 1 executions.")).toBeInTheDocument();
  expect(screen.queryByRole("cell", { name: "Unclassified" })).not.toBeInTheDocument();
});

it("shows a run's agent time subtotal as a clock duration", async () => {
  /** A saved metrics.json for run *id*: one scored execution with 965.9 s of agent time. */
  const report = (id: string) => ({ content: JSON.stringify({ schema: 1, extractor_version: 1, scope: "agent time", executions: [{ execution_id: id, trial_id: id, task_id: FIRST, task_name: "org/task", capability: "Coding", harness: "codex", model: "model", configuration: {}, outcome: "scored", reward: 1, trace_status: "available", metrics: { agent_execution_seconds: { value: 965.9, source: "harbor", covered: 1, eligible: 1 } }, tools: {}, findings: {} }] }) });
  vi.mocked(fetchRunObservability).mockImplementation(async (id) => ({ ...JSON.parse(report(id).content), executions: JSON.parse(report(id).content).executions.map((e: object) => ({ ...e, criteria: [] })) }));
  mount();
  expect(await screen.findAllByText("Agent time: 16:06 (1/1 complete)")).not.toHaveLength(0);
  expect(screen.queryByText(/Agent time: 965\.9/)).not.toBeInTheDocument();
});


/** An admission refusal must not trigger an unbounded saved-report read. */
it.each([true, false])("shows a snapshot size refusal without saved-report fallback; saved report: %s", async (savedExists) => {
  const original = vi.mocked(fetchAnalyses).getMockImplementation()!;
  if (!savedExists) vi.mocked(fetchAnalyses).mockResolvedValue([]);
  onTestFinished(() => { vi.mocked(fetchAnalyses).mockImplementation(original); });
  const refusal = new ObservabilitySizeError();
  vi.mocked(fetchRunObservability).mockRejectedValue(refusal);
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&baseline=${FIRST}`);

  mount();

  expect((await screen.findAllByText(refusal.message)).length).toBeGreaterThan(0);
  expect(fetchAnalyses).not.toHaveBeenCalled();
  expect(fetchAnalysis).not.toHaveBeenCalled();
  expect(fetchAnalysisFile).not.toHaveBeenCalled();
  expect(screen.queryByText(/1 matched tasks/)).not.toBeInTheDocument();
});

/** Oversized links must not start snapshots; reducing selection resumes bounded loading. */
// Custom benchmarks list leaderboard rows through the same selection limit.
it("bounds aggregate Metrics selections", async () => {
  const kind = "dataset" as const;
  const original = vi.mocked(fetchRunGroups).getMockImplementation()!;
  const page = await original({ kind, id: FIRST }, { limit: 200, offset: 0 }, new AbortController().signal);
  const items = Array.from({ length: 10 }, (_, index) => ({ ...page.items[0], groupId: `selected-${index}` }));
  vi.mocked(fetchRunGroups).mockResolvedValue({ ...page, items, total: items.length });
  onTestFinished(() => { vi.mocked(fetchRunGroups).mockImplementation(original); });
  window.history.replaceState(null, "", `/?view=analyze&${items.slice(0, 9).map((item) => `compare=${item.groupId}`).join("&")}`);
  const view = mount(kind);
  expect(await screen.findByRole("alert")).toHaveTextContent("Select 8 or fewer to load Metrics");
  expect(fetchRunObservability).not.toHaveBeenCalled();
  expect(loadRunTraces).not.toHaveBeenCalled();
  expect(fetchAnalyses).not.toHaveBeenCalled();
  const user = userEvent.setup();
  await user.click(screen.getByText(/Choose runs and baseline/));
  await user.click(screen.getByText("10 rounds"));
  expect(screen.getByRole("checkbox", { name: /selected-9/ })).toBeDisabled();
  await user.click(screen.getByRole("checkbox", { name: /selected-8/ }));
  view.rerender(<BenchmarkAnalyze source={{ kind, id: FIRST }} hasPrompts />);
  await waitFor(() => expect(fetchRunObservability).toHaveBeenCalledTimes(8));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: /selected-8/ })).toBeDisabled();
  expect(new URLSearchParams(window.location.search).getAll("compare")).toHaveLength(8);
  expect(screen.getByRole("checkbox", { name: /selected-9/ }).parentElement).toHaveAttribute("title", CAP_TITLE);
  expect(screen.getByRole("checkbox", { name: /selected-9/ })).toHaveAccessibleDescription(CAP_TITLE);
  // Eight picked plus the batch's two others overshoots by two, so one removal cannot pick them all.
  expect(screen.getByRole("checkbox", { name: /Select all 10 rounds/ }).parentElement).toHaveAttribute("title", "Metrics compares up to 8 at a time. Clear 2 to pick these.");
  expect(screen.getByRole("columnheader", { name: /^Select/ })).toHaveTextContent("Select8/8");
  expect(within(screen.getByRole("region", { name: "Runs" })).getByRole("checkbox", { name: /selected-9/ })).toBeInTheDocument();
  expect(screen.getByRole("region", { name: "Runs" }).querySelector("thead")).toHaveClass("sticky", "top-0");
});

/** A custom benchmark's model rows show the same cap and scroll inside a four-row viewport. */
it("explains the Metrics cap on custom model rows, and GE Analyze has no selection to cap", async () => {
  const [base] = groupPage.items;
  const items = Array.from({ length: 9 }, (_, index) => ({ ...base, configuration_id: `sha256:cap-${index}`,
    configuration: { ...base.configuration, reasoning_effort: `effort-${index}` } }));
  const page = { ...groupPage, items, total: items.length };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : page);
  onTestFinished(() => { vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path: string) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : groupPage); });
  window.history.replaceState(null, "", `/?view=analyze&${items.slice(0, 8).map((item) => `compare=row:${item.configuration_id}`).join("&")}`);
  mount("custom");
  const ninth = await screen.findByRole("checkbox", { name: "Select gpt-6-luna · codex@0.162.1 · effort-8" });
  expect(ninth).toBeDisabled();
  expect(ninth.parentElement).toHaveAttribute("title", CAP_TITLE);
  expect(ninth).toHaveAccessibleDescription(CAP_TITLE);
  const region = screen.getByRole("region", { name: "Model rows" });
  expect(within(region).getByRole("columnheader", { name: /^Select/ })).toHaveTextContent("Select8/8");
  expect(region.querySelector("thead")).toHaveClass("sticky", "top-0");
  expect(screen.queryByText(/Compare up to 8/)).not.toBeInTheDocument();
  await userEvent.setup().click(screen.getByRole("tab", { name: "GE Analyze" }));
  // Each GE Analyze row launches and views its own analysis, so there is nothing to tick or cap.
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
  await screen.findByRole("alert");
  await userEvent.setup().click(screen.getByRole("tab", { name: "GE Analyze" }));
  if (savedExists) await waitFor(() => expect(screen.getAllByRole("button", { name: "Use recommendations" })).toHaveLength(9));
  else await waitFor(() => expect(screen.getAllByText(/No completed GE Analyze report yet/)).toHaveLength(9));
  // Each shown report reads its own summary; no saved metrics and no report-files panel load.
  expect(vi.mocked(fetchAnalysisFile).mock.calls.map(([, path]) => path)).toEqual(savedExists ? Array(9).fill("SUMMARY.md") : []);
  expect(fetchRunObservability).not.toHaveBeenCalled();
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
  await screen.findByText(/Choose runs and baseline · 1 selected/);
  expect(screen.queryByRole("checkbox", { name: new RegExp(SECOND) })).not.toBeInTheDocument();
  expect(screen.queryByRole("checkbox", { name: new RegExp(CANCELLED) })).not.toBeInTheDocument();
  await waitFor(() => expect(new URLSearchParams(window.location.search).getAll("compare")).toEqual([FIRST]));
  expect(new URLSearchParams(window.location.search).get("baseline")).toBe(FIRST);
});

/** Task revisions are visible and searchable without inspecting UUIDs or raw JSON. */
it("shows and filters the task versions actually run", async () => {
  const user = userEvent.setup();
  mount();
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
  await screen.findByText(/Choose runs and baseline · 0 selected/);
  view.unmount();
  window.history.replaceState(null, "", "/?view=analyze");
  const restored = mount();
  await waitFor(() => expect(new URLSearchParams(window.location.search).has("compare")).toBe(true));
  expect(new URLSearchParams(window.location.search).get("compare")).toBe("");
  restored.unmount();
  window.history.replaceState(null, "", `/?view=analyze&compare=${SECOND}&baseline=${SECOND}`);
  mount();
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
  await screen.findByText(/Choose runs and baseline · 1 selected/);
  expect(Object.keys(localStorage).filter((key) => key.startsWith("ge.analyze-selection:"))).toEqual([]);
  view.unmount();
  window.history.replaceState(null, "", `/?compare=${FIRST}&baseline=${FIRST}`);
  mount();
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
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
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
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  await user.click(await screen.findByText(/All analyses of this run/));
  const radios = await screen.findAllByRole("radio", { name: /Show the analysis from/ });
  expect(radios[0]).toBeChecked();
  await user.click(radios[1]);
  expect(new URLSearchParams(window.location.search).getAll("analysis")).toEqual([`${FIRST}:${OLDER}`]);
  await waitFor(() => expect(vi.mocked(fetchAnalysis).mock.calls.some(([id]) => id === OLDER)).toBe(true));
});

it("keeps the analyses list open after a pick", async () => {
  twoAnalyses();
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&baseline=${FIRST}`);
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  await user.click(await screen.findByText(/All analyses of this run/));
  const radios = await screen.findAllByRole("radio", { name: /Show the analysis from/ });
  await user.click(radios[1]);
  expect(screen.getByText(/All analyses of this run/).closest("details")).toHaveAttribute("open");
});

it("drops a picked older analysis once GE Analyze is launched again, so the new report shows", async () => {
  twoAnalyses();
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&baseline=${FIRST}&analysis=${FIRST}:${OLDER}`);
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  await screen.findByRole("radio", { name: /Show the analysis from/, checked: true });
  const listed = vi.mocked(fetchAnalyses).getMockImplementation()!;
  const launchedAt = "2026-10-15T19:00:00Z";
  vi.mocked(fetchAnalyses).mockImplementation(async (...args) => [
    ...(vi.mocked(launchAnalysis).mock.calls.length ? [{ analysisId: "cccccccc-cccc-4ccc-8ccc-cccccccccccc", targetKind: "run_group", status: "ready", agent: "codex", producer: "run-analysis@0.4.2", model: "gpt-6.1-sol", createdAt: launchedAt, canDelete: true, tokens: null } as unknown as Analysis] : []),
    ...await listed(...args),
  ]);
  await user.click(await screen.findByText(/All analyses of this run/));
  await user.click(screen.getByRole("button", { name: /Run GE Analyze/ }));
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
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  await screen.findByRole("radio", { name: /Show the analysis from/, checked: true });
  await user.click(screen.getByRole("button", { name: /Run GE Analyze/ }));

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
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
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
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  await user.click(await screen.findByRole("button", { name: /Run GE Analyze/ }));

  await waitFor(() => expect(vi.mocked(launchAnalysis)).toHaveBeenCalled());
  await waitFor(() => expect(new URLSearchParams(window.location.search).getAll("analysis")).toEqual([]));
});

it("leaves the pick of a run that is not selected when the selected runs relaunch", async () => {
  twoAnalyses();
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&baseline=${FIRST}&analysis=${SECOND}:${NEWER}&analysis=${FIRST}:${OLDER}`);
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  await user.click(await screen.findByRole("button", { name: /Run GE Analyze/ }));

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
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  await user.click(await screen.findByRole("button", { name: /Run GE Analyze/ }));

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
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  await user.click(await screen.findByRole("button", { name: /Run GE Analyze/ }));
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
  const user = userEvent.setup();
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  const count = role === "admin" ? 2 : 1;
  if (role === "contributor") expect(await screen.findByText("Analysis can be launched for 1 of 2 selected runs; shared reports remain available.")).toBeInTheDocument();
  await user.click(await screen.findByRole("button", { name: `Run GE Analyze (${count})` }));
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
  await userEvent.setup().click(screen.getByRole("tab", { name: "GE Analyze" }));
  expect(await screen.findByRole("button", { name: "Run GE Analyze (0)" })).toBeDisabled();
  for (const control of screen.getAllByText("Analyze control")) expect(control).toHaveAttribute("data-launchable", "false");
  await waitFor(() => expect(screen.getByRole("button", { name: "Compare GE Analyze reports" })).toBeEnabled());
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
  await userEvent.setup().click(screen.getByRole("tab", { name: "GE Analyze" }));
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
  await waitFor(() => expect(fetchTrialSetObservability).toHaveBeenCalled());
  await waitFor(() => {
    const selection = JSON.parse(localStorage.getItem(`ge.task-qa-analyze:dev-contributor:${FIRST}`) ?? "null");
    expect(selection?.candidate_ids).toEqual([run]);
    expect(selection?.analysis_ids).toEqual([]);
  });
  expect(fetchAnalyses).not.toHaveBeenCalled();
});

/** A warm replica replaces rows and indexed metrics even when every replaced GET is stalled. */
it("renders bare Analyze from a ready synced page and streams numeric updates without REST refetch", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze");
  const replica = comparisonReplica((args) => comparisonRow(args, 120, 81, 1, "dev-contributor"));
  synced.zero = replica;
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(() => new Promise(() => {}));
  vi.mocked(fetchTrialSetObservability).mockImplementation(() => new Promise(() => {}));
  mount("custom");
  expect(await screen.findByLabelText("Leaderboard group")).toHaveValue(groupsSummary.groups[0].group_id);
  expect(await screen.findByText("Input tokens (includes cache): 120 (1/1 complete)")).toBeInTheDocument();
  expect(screen.getByText("Output tokens: 0 (1/1 complete)")).toBeInTheDocument();
  expect(screen.getByText("Reported cost subtotal ($): Unknown (0/1 complete)")).toBeInTheDocument();
  expect(screen.getByText(/of 81/)).toBeInTheDocument();
  expect(fetchCustomBenchmarkJson).not.toHaveBeenCalled();
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
  expect(replica.requests).toHaveLength(1);
  expect(replica.requests[0].candidateIds).toBeNull();
  expect(new URLSearchParams(window.location.search).has("compare")).toBe(false);
  act(() => replica.publish((args) => ({ ...comparisonRow(args, 120, 81, 1, "dev-contributor"), generation: 2 })));
  expect(screen.getByText("Input tokens (includes cache): 120 (1/1 complete)")).toBeInTheDocument();
  act(() => replica.publish((args) => comparisonRow(args, 240, 82, 2, "dev-contributor")));
  expect(screen.getByText("Input tokens (includes cache): 120 (1/1 complete)")).toBeInTheDocument();
  expect(await screen.findByText("Input tokens (includes cache): 240 (1/1 complete)")).toBeInTheDocument();
  expect(screen.getByText(/of 82/)).toBeInTheDocument();
  expect(fetchCustomBenchmarkJson).not.toHaveBeenCalled();
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
  act(() => replica.publish(() => undefined));
  expect(screen.queryByText("Input tokens (includes cache): 240 (1/1 complete)")).not.toBeInTheDocument();
  expect(screen.queryByText(/of 82/)).not.toBeInTheDocument();
  await waitFor(() => expect(fetchCustomBenchmarkJson).toHaveBeenCalled());
});

/** An explicit supported selection is the same bounded key in the subscription and Metrics projector. */
it("projects explicitly selected synced Metrics without calling trial observability", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", `/?view=analyze&compare=${COMPARISON_CANDIDATE}`);
  const replica = comparisonReplica((args) => comparisonRow(args, 300, 81, 1, "dev-contributor"));
  synced.zero = replica;
  mount("custom");
  expect(await screen.findByText("Input tokens (includes cache): 300 (1/1 complete)")).toBeInTheDocument();
  expect(replica.requests.some((args) => JSON.stringify(args.candidateIds) === JSON.stringify([COMPARISON_CANDIDATE]))).toBe(true);
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
});

/** Choosing another row keeps its authorized page visible while only the new metrics selection warms. */
it("retains the synced page through a cold selection and replaces only selected Metrics", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze");
  const replica = comparisonReplica((args) => args.candidateIds === null ? comparisonRow(args, 120, 81, 1, "dev-contributor") : undefined);
  synced.zero = replica;
  const mounted = mount("custom");
  expect(await screen.findByText("Input tokens (includes cache): 120 (1/1 complete)")).toBeInTheDocument();
  window.history.replaceState(null, "", `/?view=analyze&compare=${LOW_ROW}`);
  mounted.rerender(<BenchmarkAnalyze source={{ kind: "custom", id: FIRST }} hasPrompts />);
  expect(screen.getByRole("table", { name: "Model rows" })).toBeInTheDocument();
  expect(screen.getByText(/of 81/)).toBeInTheDocument();
  expect(fetchCustomBenchmarkJson).not.toHaveBeenCalled();
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
  act(() => replica.publish((args) => {
    const row = comparisonRow(args, args.candidateIds === null ? 120 : 360, 81, 2, "dev-contributor");
    return args.candidateIds === null ? row : { ...row, document: { ...row.document,
      metrics: { [LOW_ROW]: row.document.metrics[COMPARISON_CANDIDATE] } } };
  }));
  expect(await screen.findByText("Input tokens (includes cache): 360 (1/1 complete)")).toBeInTheDocument();
  expect(screen.queryByText("Input tokens (includes cache): 120 (1/1 complete)")).not.toBeInTheDocument();
  expect(screen.getByRole("table", { name: "Model rows" })).toBeInTheDocument();
  expect(screen.getByText(/of 81/)).toBeInTheDocument();
  expect(fetchCustomBenchmarkJson).not.toHaveBeenCalled();
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
});

/** A ready page without a retained selection's snapshot must load its exact evidence through REST. */
it.each(["model row", "run"])("loads retained off-page %s Metrics before the cold-read timeout", async (kind) => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const low = groupPage.items.find((row) => row.configuration.reasoning_effort === "low")!;
  const runId = xhigh.evidence[0].group_id;
  const candidateId = kind === "run" ? `${XHIGH_ROW}/run:${runId}` : XHIGH_ROW;
  const trials = xhigh.evidence.filter((item) => kind !== "run" || item.group_id === runId).map((item) => item.trial_id).sort();
  const realSetTimeout = globalThis.setTimeout;
  const timers = vi.spyOn(globalThis, "setTimeout").mockImplementation(((handler: () => void, delay?: number, ...rest: unknown[]) => {
    if (delay === 750) return 0;
    return realSetTimeout(handler, delay, ...rest);
  }) as unknown as typeof setTimeout);
  const original = vi.mocked(fetchTrialSetObservability).getMockImplementation()!;
  vi.mocked(fetchTrialSetObservability).mockImplementation(async (_id, trialIds) => ({ schema: 1, extractor_version: 1, scope: "indexed", executions: trialIds.map((trial) => ({
    execution_id: trial, trial_id: trial, task_id: FIRST, task_name: "org/task", capability: "Coding", harness: "codex", model: "gpt-6-luna", configuration: {},
    outcome: "scored", reward: 1, trace_status: "available", metrics: { input_tokens: { value: 7, source: "harbor", covered: 1, eligible: 1 } }, tools: {}, findings: {}, criteria: [],
  })) }));
  onTestFinished(() => { timers.mockRestore(); vi.mocked(fetchTrialSetObservability).mockImplementation(original); });
  const replica = comparisonReplica((args) => {
    const row = comparisonRow(args, 120, 51, 1, "dev-contributor");
    return { ...row, document: { ...row.document, page: { ...row.document.page, limit: 50,
      items: args.offset === 50 ? [low] : [xhigh], incomplete: [] }, metrics: {} } };
  });
  synced.zero = replica;
  const mounted = mount("custom");
  await userEvent.setup().click(within(await screen.findByRole("navigation", { name: "Model row pages" })).getByRole("button", { name: "Next" }));
  await screen.findByRole("checkbox", { name: "Select gpt-6-luna · codex@0.162.1 · low" });
  window.history.replaceState(null, "", `/?view=analyze&compare=${encodeURIComponent(candidateId)}`);
  mounted.rerender(<BenchmarkAnalyze source={{ kind: "custom", id: FIRST }} hasPrompts />);
  await waitFor(() => expect(fetchTrialSetObservability).toHaveBeenCalledWith(candidateId, trials, expect.any(AbortSignal)));
  expect(await screen.findByText(`Input tokens (includes cache): ${trials.length * 7} (${trials.length}/${trials.length} complete)`)).toBeInTheDocument();
  expect(fetchTrialSetObservability).toHaveBeenCalledTimes(1);
  expect(fetchCustomBenchmarkJson).not.toHaveBeenCalled();
  expect(replica.requests.at(-1)).toMatchObject({ offset: 50, candidateIds: [candidateId] });
});

/** A published generation invalidates visited offsets before they can feed Metrics or Task QA. */
it.each(["mounted", "first-seen"])("discards accumulated live pages when a new generation reaches a %s offset", async (transition) => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}`);
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const low = groupPage.items.find((row) => row.configuration.reasoning_effort === "low")!;
  let generation = 1;
  /** Publish the recorded rows at separate offsets, then drop the old first-page evidence. */
  const published = (args: Parameters<typeof comparisonRow>[0]) => {
    const row = comparisonRow(args, 120, 51, generation, "dev-contributor");
    return { ...row, updatedAt: generation * 1000 + (args.offset ?? 0), document: { ...row.document, page: { ...row.document.page, limit: 50,
      items: args.offset === 50 ? [low] : generation === 1 ? [xhigh] : [], incomplete: [] }, metrics: {} } };
  };
  const replica = comparisonReplica(published); synced.zero = replica;
  const user = userEvent.setup();
  mount("custom");
  if (transition === "first-seen") generation = 2;
  await user.click(within(await screen.findByRole("navigation", { name: "Model row pages" })).getByRole("button", { name: "Next" }));
  await screen.findByRole("checkbox", { name: "Select gpt-6-luna · codex@0.162.1 · low" });
  if (transition === "mounted") {
    expect(screen.queryByText("Load the remaining pages to resolve selected rows before updating the Task QA selection.")).not.toBeInTheDocument();
    act(() => { generation = 2; replica.publish(published); });
  }
  expect(await screen.findByText("Load the remaining pages to resolve selected rows before updating the Task QA selection.")).toBeInTheDocument();
  expect(new URL(window.location.href).searchParams.getAll("compare")).toContain(XHIGH_ROW);
  await user.click(within(screen.getByRole("navigation", { name: "Model row pages" })).getByRole("button", { name: "Previous" }));
  await waitFor(() => expect(new URL(window.location.href).searchParams.getAll("compare")).not.toContain(XHIGH_ROW));
});

/** Source publications keep an unchanged viewed report and its existing authorized query state. */
it("keeps an open GE Analyze report through an unchanged-evidence live publication without extra REST", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const replica = comparisonReplica((args) => comparisonRow(args, 120, groupPage.total, 1, "dev-contributor"));
  synced.zero = replica;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const user = userEvent.setup();
  mount("custom", client);
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
  await user.click((await screen.findAllByRole("button", { name: "View analysis" }))[0]);
  const heading = await screen.findByRole("heading", { name: "gpt-6-luna · codex@0.162.1 · xhigh" });
  await screen.findByRole("button", { name: "Use recommendations" });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  const reads = [vi.mocked(fetchAnalyses).mock.calls.length, vi.mocked(fetchAnalysis).mock.calls.length, vi.mocked(fetchAnalysisFile).mock.calls.length];
  const reportKeys = client.getQueriesData({ queryKey: ["analyze-metrics"] }).map(([key]) => key);
  await act(async () => replica.publish((args) => comparisonRow(args, 240, groupPage.total, 2, "dev-contributor")));
  expect(heading).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Use recommendations" })).toBeInTheDocument();
  expect(client.getQueriesData({ queryKey: ["analyze-metrics"] }).map(([key]) => key)).toEqual(reportKeys);
  expect([vi.mocked(fetchAnalyses).mock.calls.length, vi.mocked(fetchAnalysis).mock.calls.length, vi.mocked(fetchAnalysisFile).mock.calls.length]).toEqual(reads);
  expect(fetchCustomBenchmarkJson).not.toHaveBeenCalled();
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
});

/** A changed trial set cannot retain the previous row's Metrics while its replacement projects. */
it("hides old synced Metrics when a source publication changes the row trial evidence", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze");
  const replica = comparisonReplica((args) => comparisonRow(args, 120, 81, 1, "dev-contributor"));
  synced.zero = replica;
  mount("custom");
  await screen.findByText("Input tokens (includes cache): 120 (1/1 complete)");
  act(() => replica.publish((args) => {
    const row = comparisonRow(args, 240, 81, 2, "dev-contributor");
    return { ...row, document: { ...row.document, page: { ...row.document.page, items: row.document.page.items.map((item, index) => index === 0
      ? { ...item, evidence: item.evidence.map((evidence, offset) => offset === 0 ? { ...evidence, trial_id: "66666666-6666-4666-8666-666666666666" } : evidence) } : item) } } };
  }));
  expect(screen.queryByText("Input tokens (includes cache): 120 (1/1 complete)")).not.toBeInTheDocument();
  expect(await screen.findByText("Input tokens (includes cache): 240 (1/1 complete)")).toBeInTheDocument();
  expect(fetchCustomBenchmarkJson).not.toHaveBeenCalled();
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
});
