import { QueryClient, QueryClientProvider, defaultScheduler, notifyManager } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";

import type { DatasetSummary } from "@/data/dataset-client";
import type { Credential } from "@/contracts";
import * as analysesApi from "@/data/analyses-client";
import * as clientApi from "@/data/client";
import type { JudgeSourceCatalog } from "@/data/client";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import { BUILDING_PAGE } from "@/data/custom-benchmark-leaderboard";
import { TEST_TAXONOMY, customBenchmark } from "@/data/custom-benchmarks.test-support";
import * as datasetApi from "@/data/dataset-client";
import * as modelGroupsApi from "@/data/leaderboard-model-groups";
import * as runGroupsApi from "@/data/run-groups-client";
import * as runsApi from "@/data/runs-client";
import * as trialStreamApi from "@/data/trial-stream";
import * as identityStore from "@/lib/identity-store";
import { emitChange, FakeSource, installFakeEventSource, LiveQueryProvider, streamSubjects } from "@/lib/live-events.test-support";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { openWithRetainedFailure } from "@/test/retained-failure";

import { publishedLine } from "./benchmarks-index";
import BenchmarksPage from "./page";

/** Provide independent score/progress endpoints from the same benchmark fixture. */
function mockLeaderboard() {
  const read = vi.fn<typeof datasetApi.fetchDatasetLeaderboard>();
  let initial: datasetApi.DatasetLeaderboardPage | undefined;
  let initialProgress = true;
  vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockImplementation(async (id, signal) => {
    initial = await read(id, signal, { limit: 1000, offset: 0 });
    return initial ? { ...initial, nearestIncompleteRound: null, incompleteRoundTotal: 0 } : initial;
  });
  vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockImplementation(async (id, signal, query) => {
    if (initialProgress) { initialProgress = false; return initial; }
    return read(id, signal, query);
  });
  return read;
}

/** Render the benchmark index with an inspectable query client. */
function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { ...render(<BenchmarksPage />, { wrapper: Wrapper }), client };
}

const APEX_AGENTS: DatasetSummary = {
  id: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
  org: "mercor",
  name: "apex-agents",
  version: "1.0.0",
  taskCount: 480,
  scoredRunCount: 3,
  licenseExpression: "CC-BY-4.0",
  sourceRevision: "abc1234",
  description: "Long-horizon tasks for autonomous workplace agents.",
  sourcePublishedAt: "2026-06-18T21:09:53Z",
  derived: false,
};

const AGENCY_BENCH: DatasetSummary = {
  id: "7c2a5b3d-5b2f-5b0f-9a3c-3a1a1c7eab22",
  org: "mercor",
  name: "agency-bench",
  version: "0.2.0",
  taskCount: 14,
  scoredRunCount: 3,
  licenseExpression: "CC-BY-4.0",
  sourceRevision: "def5678",
  description: "Backend, code, MCP, and research agency tasks.",
  sourcePublishedAt: "2026-01-19T10:43:31Z",
  derived: false,
};

const DERIVED: DatasetSummary = {
  id: datasetApi.DERIVED_CORPUS_ID,
  org: "mercor",
  name: "benchmark corpus",
  version: null,
  taskCount: 480,
  scoredRunCount: 0,
  licenseExpression: null,
  sourceRevision: null,
  description: null,
  sourcePublishedAt: null,
  derived: true,
};

function collection(...items: DatasetSummary[]) {
  return { items, total: items.length };
}

beforeEach(() => {
  window.history.replaceState(null, "", "/benchmarks");
  vi.spyOn(datasetApi, "fetchDatasetFacets").mockResolvedValue({ domains: [], capabilities: [], categories: [] });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks").mockResolvedValue([]);
  vi.spyOn(customBenchmarksApi, "fetchTaxonomyRegistry").mockResolvedValue(TEST_TAXONOMY);
  vi.spyOn(modelGroupsApi, "fetchModelGroupDefault").mockResolvedValue({ audience: null, settings_ids: {} });
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
});

describe("BenchmarksPage", () => {
  it("renders one card per benchmark, not grouped by sector", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      APEX_AGENTS,
      AGENCY_BENCH,
    ));

    renderPage();

    const headings = await screen.findAllByRole("heading", { level: 2 });
    expect(headings.map((heading) => heading.textContent)).toEqual([
      "Apex Agents",
      "Agency Bench",
    ]);
    // No sector-first grouping — there is nothing tallying "domain" here.
    expect(screen.queryByRole("group", { name: "Sectors" })).not.toBeInTheDocument();
    expect(screen.queryByText("uncategorized")).not.toBeInTheDocument();
  });

  /** The public catalog never requests the owner's private collections. */
  it("keeps private collections out of the public benchmark library", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    const privateList = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks")
      .mockResolvedValue([customBenchmark({ name: "Skill2Env hosted acceptance", taskCount: 0 })]);

    renderPage();

    expect(await screen.findByText("Apex Agents")).toBeInTheDocument();
    expect(privateList).not.toHaveBeenCalled();
    expect(screen.queryByRole("region", { name: "Mine" })).not.toBeInTheDocument();
    expect(screen.queryByText("Skill2Env hosted acceptance")).not.toBeInTheDocument();
    expect(screen.queryByText(/only you can see/)).not.toBeInTheDocument();
    expect(screen.getByText("1 benchmarks")).toBeInTheDocument();
  });

  it("derives a pretty display name from the benchmark slug", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));

    renderPage();

    expect(await screen.findByText("Apex Agents")).toBeInTheDocument();
    expect(screen.getByText("mercor/apex-agents · v1.0.0")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Apex Agents" })).toHaveAttribute("title", "Apex Agents");
  });

  it("shows a license chip only when there is something true to say (ticket 134)", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      APEX_AGENTS,
      { ...AGENCY_BENCH, name: "unknown-license", licenseExpression: "UNKNOWN" },
    ));

    renderPage();

    expect(await screen.findByText("CC-BY-4.0")).toBeInTheDocument();
    expect(screen.queryByText("UNKNOWN")).not.toBeInTheDocument();
  });

  it("shows each benchmark's own total task count, never another's", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      APEX_AGENTS,
      AGENCY_BENCH,
    ));

    renderPage();

    // agencybench (14 tasks total) must never show apex-agents' 480, or any
    // count crossed from the other benchmark, and vice versa.
    const agencyCard = (await screen.findByText("Agency Bench")).closest("a");
    expect(agencyCard).not.toBeNull();
    expect(agencyCard).toHaveTextContent("14 tasks");
    expect(agencyCard).not.toHaveTextContent("480");

    const apexCard = screen.getByText("Apex Agents").closest("a");
    expect(apexCard).not.toBeNull();
    expect(apexCard).toHaveTextContent("480 tasks");
    expect(apexCard).not.toHaveTextContent("14 tasks");
  });

  it("shows each benchmark's successfully scored run count", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      { ...APEX_AGENTS, scoredRunCount: 7 },
      { ...AGENCY_BENCH, scoredRunCount: 0 },
    ));

    renderPage();

    expect(await screen.findByText("7 scored runs")).toBeInTheDocument();
    expect(screen.getByText("0 scored runs")).toBeInTheDocument();
  });

  it("lets lab viewers save their own dataset model groups while public setup stays read-only", /** Verify the dataset audience contract through the real library card. */ async () => {
    const user = userEvent.setup();
    identityStore.setIdentity(identityStore.PRESETS.lab);
    localStorage.setItem(`ge.leaderboard-grouping:${identityStore.PRESETS.lab.userId}:dataset:${APEX_AGENTS.id}`, "models");
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    const settings: modelGroupsApi.ModelGroupSettings = {
      version: "v1", groups: [], task_ids: [], archived: false, editable: true, unavailable: false, task_count: 1,
      tasks: [{ task_id: AGENCY_BENCH.id, task_name: "Visible task", org: "ge", versions: [1] }],
      task_versions: [1], harness_versions: { codex: ["1"] },
      models: [{ model_provider: "openai", model_name: "gpt-test", reasoning_effort: null }],
    };
    const readSummary = vi.spyOn(modelGroupsApi, "fetchModelGroupSummary").mockResolvedValue(settings);
    vi.spyOn(modelGroupsApi, "fetchModelGroupSettings").mockResolvedValue(settings);
    vi.spyOn(modelGroupsApi, "fetchModelGroupPage").mockResolvedValue({
      items: [], total: 0, limit: 50, offset: 0, revision: "tasks", revisions: [], incomplete: [], unresolved_group_ids: [], building: false,
      partitions: [], exclusions: {}, source_unavailable: false, ignore_task_versions: false,
    });
    const save = vi.spyOn(modelGroupsApi, "saveModelGroupSettings").mockResolvedValue(settings);

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));
    const create = await screen.findByRole("button", { name: "Create model group" });
    expect(create).toBeEnabled();
    await user.click(create);
    await user.type(await screen.findByLabelText("Group name"), " personal");
    await user.click(screen.getByRole("button", { name: "Save model groups" }));
    await waitFor(/** Await the personal setup write with its original optimistic token. */ () => expect(save).toHaveBeenCalledWith("dataset", APEX_AGENTS.id, "custom", {
      version: "v1", task_ids: [AGENCY_BENCH.id],
      groups: [expect.objectContaining({ name: "Model group 1 personal", model_provider: "openai", model_name: "gpt-test" })],
    }));
    await waitFor(/** Wait until the saved draft closes before switching audiences. */ () => expect(screen.queryByRole("region", { name: "Model group editor" })).not.toBeInTheDocument());
    await user.selectOptions(screen.getByLabelText("Model group audience"), "public");
    await waitFor(/** Wait for the public-audience settings request. */ () => expect(readSummary).toHaveBeenCalledWith("dataset", APEX_AGENTS.id, "public", expect.any(AbortSignal)));
    expect(screen.getByRole("button", { name: "Create model group" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Edit shared tasks" })).toBeDisabled();
    expect(save).toHaveBeenCalledTimes(1);
  });

  it("shows only the aggregate leaderboard on a benchmark card", async () => {
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      return { height: this.tagName === "THEAD" ? 30 : 60 } as DOMRect;
    });
    const user = userEvent.setup();
    vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
      plugin: "run-analysis",
      version: "0.3.0",
      targets: ["round", "run_group", "jobs"],
      refusal: null,
    });
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    let leaderboardPage: datasetApi.DatasetLeaderboardPage = {
      total: 1_001,
      limit: 20,
      offset: 0,
      taskCount: 480,
      incompleteRoundTotal: 2,
      incompleteRoundOffset: 0,
      nearestIncompleteRound: {
        configuration: {
          digest: `sha256:${"b".repeat(64)}`,
          modelProvider: "anthropic",
          modelName: "claude-sonnet-5",
          modelQuantization: null,
          // What split this round from another on the same model.
          modelParameters: { context_length: 128000, temperature: 0.6 },
          modelLoadSettings: { cache_type_kv: "q8_0" },
          harness: "claude-code",
          harnessVersion: "2.1.266",
          reasoningEffort: "xhigh",
          agentOptions: { reasoning_effort: "xhigh" },
          credentialSource: "byo_oauth",
          judges: [{
            backend: "claude-code",
            model: "claude-haiku-4-5-20251001",
            effort: "provider_default",
            modelQuantization: null,
            credentialSource: "byo_api_key",
            credentialProvider: "anthropic",
            trialCount: 479,
          }],
        },
        contributors: [
          { name: "Ada", taskCount: 300 },
          { name: "Contributor", taskCount: 179 },
        ],
        roundNumber: 2,
        coveredTaskCount: 479,
        olderVersionTaskCount: 3,
        taskCount: 480,
        latestCompletedAt: "2026-09-23T10:00:00Z",
        scoreSoFar: 0.684,
        missingTaskTotal: 1,
        missingTaskLimit: 20,
        missingTaskOffset: 0,
        missingTasks: [{
          taskId: "d0be0102-a79e-4db0-aea4-c4017e65d3c7",
          name: "128-jr-1-f7f95d92",
          taskVersion: 1,
        }],
      },
      items: [{
        configuration: {
          digest: `sha256:${"a".repeat(64)}`,
          modelProvider: "openai",
          modelName: "gpt-5.5",
          modelQuantization: "fp8",
          modelParameters: { temperature: 0.7 },
          modelLoadSettings: {
            cache_type_kv: "q4_0",
            llama_extra_args: "sha256:9dc40f1f0d99",
          },
          harness: "codex",
          harnessVersion: "1.2.3",
          reasoningEffort: "xhigh",
          agentOptions: { max_turns: 12 },
          judges: [{
            backend: "codex",
            model: "gpt-5.2",
            effort: "high",
            modelQuantization: null,
            trialCount: 480,
          }],
        },
        contributors: [{ name: "Ada", taskCount: 480 }],
        roundNumber: 1,
        score: 0.73,
        completedAt: "2026-09-22T10:00:00Z",
        taskCount: 480,
        costUsd: 18.5,
        costCoveredTasks: 470,
        runtimeSeconds: 3600,
        runtimeCoveredTasks: 480,
        attemptCount: 482,
        importedTaskCount: 0,
        olderVersionTaskCount: 2,
        roundId: "3a1c9f0e-6b2d-4e8a-9c1f-7d5e4b3a2c10",
        latestAnalysisId: "8b0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10",
      }],
    };
    const leaderboard = mockLeaderboard().mockImplementation(
      async (_datasetId, _signal, query) => ({
        ...leaderboardPage,
        incompleteRoundOffset: query?.incompleteOffset ?? 0,
      }),
    );
    const activity = vi.spyOn(runsApi, "fetchRuns");

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));

    expect(await screen.findByRole("table", { name: "Benchmark leaderboard" })).toBeInTheDocument();
    expect(leaderboard).toHaveBeenCalledWith(
      APEX_AGENTS.id,
      expect.any(AbortSignal),
      expect.objectContaining({ limit: 1000, offset: 0 }),
    );
    expect(screen.queryByRole("table", { name: "Completed graded run activity" })).not.toBeInTheDocument();
    expect(screen.getByText("0.730")).toBeInTheDocument();
    expect(screen.getByText(/attested · 2\/480 on an older task version/)).toBeInTheDocument();
    // A round's frozen values follow its model, so two rounds that differ only in
    // them do not read alike.
    expect(
      screen.getByText(
        "openai/gpt-5.5 · fp8 · temperature 0.7 · cache_type_kv q4_0 · llama_extra_args sha256:9dc40f1f0d99",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        /anthropic\/claude-sonnet-5 · context_length 128000 · temperature 0\.6 · cache_type_kv q8_0 · claude-code 2\.1\.266/,
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("codex/gpt-5.2 · high (480)")).toBeInTheDocument();
    expect(screen.getByText("max_turns=12")).toBeInTheDocument();
    expect(screen.queryByRole("navigation", { name: "Completed round pages" })).not.toBeInTheDocument();
    expect(screen.getByText("Showing the top 1 of 1,001 completed rounds inline.")).toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: "Incomplete round pages" })).toHaveTextContent(
      "1 of 2 incomplete rounds",
    );
    expect(screen.getByRole("button", { name: "Previous incomplete round" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Next incomplete round" })).toBeEnabled();
    expect(screen.getByText("$18.50 · 470/480")).toBeInTheDocument();
    expect(screen.getByText("1:00:00 · 480/480")).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Incomplete benchmark round" })).toHaveTextContent(
      "479/480 tasks complete · 1 remaining · 3 counted from an older task version",
    );
    expect(screen.getByRole("region", { name: "Incomplete benchmark round" })).toHaveTextContent(
      "Mean so far 0.6840",
    );
    expect(screen.getByRole("region", { name: "Incomplete benchmark round" })).toHaveTextContent(
      'Judge: claude-code/claude-haiku-4-5-20251001 · default effort (479) · Options: reasoning_effort="xhigh"',
    );
    expect(screen.getByRole("region", { name: "Incomplete benchmark round" })).toHaveTextContent(
      "Credential route: byo_oauth · Judge route: byo_api_key (anthropic)",
    );
    expect(screen.getByRole("region", { name: "Incomplete benchmark round" })).toHaveTextContent(
      "Closest incomplete round",
    );
    expect(screen.getByRole("region", { name: "Incomplete benchmark round" })).toHaveTextContent(
      "Contributors: Ada · 300, Contributor · 179",
    );
    expect(screen.getByText("Ada · 480")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "View analysis" })).toHaveAttribute(
      "href",
      "/benchmarks/analyses/8b0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10",
    );
    // A contributor may also launch a fresh analysis of the round in the app.
    expect(await screen.findByRole("button", { name: "SE analyze" })).toBeEnabled();
    expect(screen.getByText("1–1 of 1 missing tasks")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "128-jr-1-f7f95d92" })).toHaveAttribute(
      "href",
      "/tasks/d0be0102-a79e-4db0-aea4-c4017e65d3c7",
    );
    leaderboardPage = {
      ...leaderboardPage,
      items: Array.from({ length: 5 }, (_, index) => ({
        ...leaderboardPage.items[0], roundId: `round-${index}`, roundNumber: index + 1,
      })),
    };
    await user.click(screen.getByRole("button", { name: "Next incomplete round" }));
    expect(leaderboard).toHaveBeenLastCalledWith(
      APEX_AGENTS.id,
      expect.any(AbortSignal),
      expect.objectContaining({ incompleteOffset: 1, missingOffset: 0 }),
    );
    const viewport = screen.getByRole("region", { name: "Benchmark leaderboard rounds" });
    expect(within(viewport).getAllByRole("row")).toHaveLength(2);
    await user.click(within(screen.getByRole("region", { name: "Completed benchmark rounds" })).getByRole("button", { name: "Refresh now" }));
    await waitFor(() => expect(within(viewport).getAllByRole("row")).toHaveLength(6));
    expect(viewport).toHaveAttribute("tabindex", "0");
    expect(viewport).toHaveStyle({ maxHeight: "270px" });
    expect(within(viewport).getByRole("columnheader", { name: "Mean score" }).closest("thead")).toHaveClass("sticky", "top-0");
    expect(within(viewport).getByRole("table", { name: "Benchmark leaderboard" })).toBeInTheDocument();
    expect(activity).not.toHaveBeenCalled();
  });

  it("prints a completed benchmark round's estimated cost without estimated verbiage while keeping pricing basis in the title", /** CompleteSnapshotLeaderboard omits 'estimated' beside the figure, as Model groups does. */ async () => {
    const user = userEvent.setup();
    const basis = "Frozen catalog token rates (observed 2026-10-01); context tiers and non-token fees excluded";
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    mockLeaderboard().mockImplementation(
      /** Return one completed 480-task round whose cost comes from retained catalog estimates. */
      async (_datasetId, _signal, query) => ({
        total: 1, limit: 1000, offset: 0, taskCount: 480,
        incompleteRoundTotal: 0, incompleteRoundOffset: query?.incompleteOffset ?? 0, nearestIncompleteRound: null,
        items: [{
          configuration: {
            digest: `sha256:${"b".repeat(64)}`, modelProvider: "anthropic", modelName: "claude-opus-5-5",
            modelQuantization: null, harness: "claude-code", harnessVersion: "2.1.323",
            reasoningEffort: "high", agentOptions: {}, judges: [],
          },
          contributors: [{ name: "Ada", taskCount: 480 }], roundNumber: 1, score: 0.711,
          completedAt: "2026-11-18T10:00:00Z", taskCount: 480, costUsd: null, costCoveredTasks: 480,
          retainedMetrics: {
            total_trajectories: 480, observed_trajectories: 480,
            known_prompt_tokens: 100000, prompt_tokens_covered_trajectories: 480,
            known_cached_tokens: 0, cached_tokens_covered_trajectories: 480,
            known_completion_tokens: 20000, completion_tokens_covered_trajectories: 480,
            known_cost_usd: null, cost_usd_covered_trajectories: 0,
            estimated_cost_usd: 209.57, estimated_trajectories: 480, pricing_basis: basis,
          },
          runtimeSeconds: 3600, runtimeCoveredTasks: 480, attemptCount: 480,
          importedTaskCount: 0, olderVersionTaskCount: 0, roundId: null, latestAnalysisId: null,
        }],
      }),
    );

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));
    const table = await screen.findByRole("table", { name: "Benchmark leaderboard" });
    const costCell = within(table).getByText("$209.5700 · 480/480");
    expect(costCell).toHaveAttribute("title", basis);
    expect(within(table).queryByText(/estimated/)).not.toBeInTheDocument();
  });

  it("keeps completed scores when progress fails and retries only round progress", async () => {
    const user = userEvent.setup();
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    const configuration: datasetApi.DatasetLeaderboardProgressConfiguration = {
      digest: `sha256:${"a".repeat(64)}`, modelProvider: "openai", modelName: "gpt-6.1-sol",
      modelQuantization: null, harness: "codex", harnessVersion: "0.159.2",
      reasoningEffort: "high", agentOptions: {}, credentialSource: "byo_oauth", judges: [],
    };
    const completed: datasetApi.DatasetLeaderboardPage = {
      total: 1, limit: 1000, offset: 0, taskCount: 480,
      incompleteRoundTotal: 0, incompleteRoundOffset: 0, nearestIncompleteRound: null,
      items: [{
        configuration, contributors: [], roundNumber: 1, score: 0.73,
        completedAt: "2026-10-01T10:00:00Z", taskCount: 480, costUsd: 18.5,
        costCoveredTasks: 480, runtimeSeconds: 3600, runtimeCoveredTasks: 480,
        attemptCount: 480, importedTaskCount: 0, olderVersionTaskCount: 0,
        roundId: null, latestAnalysisId: null,
      }],
    };
    const snapshot = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(completed);
    const progress = vi.spyOn(datasetApi, "fetchDatasetLeaderboard")
      .mockRejectedValueOnce(new Error("Progress service unavailable"))
      .mockResolvedValue({
        ...completed, total: 0, items: [], incompleteRoundTotal: 1,
        nearestIncompleteRound: {
          configuration, contributors: [], roundNumber: 2, coveredTaskCount: 479,
          olderVersionTaskCount: 0, taskCount: 480, latestCompletedAt: "2026-10-02T10:00:00Z",
          missingTaskTotal: 1, missingTaskLimit: 20, missingTaskOffset: 0,
          missingTasks: [{ taskId: "remaining-task", name: "Remaining task", taskVersion: 1 }],
        },
      });

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));
    const retry = await screen.findByRole("button", { name: "Retry progress" });
    expect(screen.getByRole("status")).toHaveTextContent("Could not refresh round progress.");
    expect(within(screen.getByRole("table", { name: "Benchmark leaderboard" })).getByText("0.730")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Incomplete benchmark round" })).not.toBeInTheDocument();
    expect(progress).toHaveBeenCalledTimes(1);
    expect(progress).toHaveBeenLastCalledWith(APEX_AGENTS.id, expect.any(AbortSignal), expect.objectContaining({ section: "progress" }));

    await user.click(retry);
    expect(await screen.findByRole("region", { name: "Incomplete benchmark round" })).toHaveTextContent("479/480 tasks complete · 1 remaining");
    expect(screen.getByRole("link", { name: "Remaining task" })).toHaveAttribute("href", "/tasks/remaining-task");
    expect(screen.queryByRole("button", { name: "Retry progress" })).not.toBeInTheDocument();
    expect(within(screen.getByRole("table", { name: "Benchmark leaderboard" })).getByText("0.730")).toBeInTheDocument();
    expect(progress).toHaveBeenCalledTimes(2);
    expect(snapshot).toHaveBeenCalledTimes(1);

    snapshot.mockResolvedValue({ ...completed, items: completed.items.map((row) => ({ ...row, score: 0.81 })) });
    progress.mockResolvedValue({
      ...completed, items: [], total: 0, incompleteRoundTotal: 1,
      nearestIncompleteRound: {
        configuration, contributors: [], roundNumber: 3, coveredTaskCount: 476,
        olderVersionTaskCount: 0, taskCount: 480, latestCompletedAt: "2026-10-03T10:00:00Z",
        missingTaskTotal: 4, missingTaskLimit: 20, missingTaskOffset: 0, missingTasks: [],
      },
    });
    await user.click(within(screen.getByRole("region", { name: "Completed benchmark rounds" })).getByRole("button", { name: "Refresh now" }));
    expect(await screen.findByText("0.810")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("region", { name: "Incomplete benchmark round" })).toHaveTextContent("476/480 tasks complete · 4 remaining"));
    expect(progress).toHaveBeenCalledTimes(3);
    expect(snapshot).toHaveBeenCalledTimes(2);
  });

  it.each(["event", "heartbeat"])("shows the progress notice after one failed refresh and clears it on the next %s", async (wake) => {
    const user = userEvent.setup();
    installFakeEventSource();
    onTestFinished(() => { vi.unstubAllGlobals(); });
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    const configuration: datasetApi.DatasetLeaderboardProgressConfiguration = {
      digest: `sha256:${"a".repeat(64)}`, modelProvider: "openai", modelName: "gpt-6.1-sol",
      modelQuantization: null, harness: "codex", harnessVersion: "0.159.2",
      reasoningEffort: "high", agentOptions: {}, credentialSource: "byo_oauth", judges: [],
    };
    const completed: datasetApi.DatasetLeaderboardPage = {
      total: 0, limit: 1000, offset: 0, taskCount: 480, items: [],
      incompleteRoundTotal: 0, incompleteRoundOffset: 0, nearestIncompleteRound: null,
    };
    /** The progress page of one incomplete round with `covered` of its 480 tasks complete. */
    const round = (roundNumber: number, covered: number): datasetApi.DatasetLeaderboardPage => ({
      ...completed, incompleteRoundTotal: 1,
      nearestIncompleteRound: {
        configuration, contributors: [], roundNumber, coveredTaskCount: covered,
        olderVersionTaskCount: 0, taskCount: 480, latestCompletedAt: "2026-10-02T10:00:00Z",
        missingTaskTotal: 480 - covered, missingTaskLimit: 20, missingTaskOffset: 0, missingTasks: [],
      },
    });
    vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(completed);
    const progress = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(round(2, 479));
    // The app's one retry, delayed past the test: a refresh that retried would show no notice here.
    const client = new QueryClient({ defaultOptions: { queries: { retry: 1, retryDelay: 60_000, gcTime: 0 } } });
    render(<LiveQueryProvider client={client}><BenchmarksPage /></LiveQueryProvider>);
    await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));
    const held = await screen.findByRole("region", { name: "Incomplete benchmark round" });
    expect(held).toHaveTextContent("479/480 tasks complete · 1 remaining");
    const subject = `leaderboard:${APEX_AGENTS.id}`;
    await waitFor(() => expect(streamSubjects()).toContain(subject));

    progress.mockRejectedValueOnce(new Error("Progress service unavailable")).mockResolvedValue(round(3, 476));
    await act(async () => { emitChange([subject]); });
    await waitFor(() => expect(screen.queryByRole("button", { name: "Retry progress" }), "RED-WITNESS one failed refresh shows the notice").not.toBeNull());
    expect(screen.getByRole("status")).toHaveTextContent("Could not refresh round progress.");
    expect(screen.getByRole("region", { name: "Incomplete benchmark round" })).toHaveTextContent("479/480 tasks complete · 1 remaining");

    await act(async () => {
      if (wake === "event") emitChange([subject]);
      else FakeSource.instances.filter((source) => !source.closed).at(-1)!.emit("heartbeat");
    });
    await waitFor(() => expect(screen.getByRole("region", { name: "Incomplete benchmark round" })).toHaveTextContent("476/480 tasks complete · 4 remaining"));
    expect(screen.queryByRole("button", { name: "Retry progress" })).not.toBeInTheDocument();
    expect(progress).toHaveBeenCalledTimes(3);
  });

  it("shows Building without requesting progress and refreshes when the dataset's live subject fires", async () => {
    installFakeEventSource();
    const user = userEvent.setup();
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    const building: datasetApi.DatasetLeaderboardPage = {
      total: 0, limit: 1000, offset: 0, taskCount: 0, items: [],
      incompleteRoundTotal: 0, incompleteRoundOffset: 0, nearestIncompleteRound: null,
      building: true,
    };
    const built: datasetApi.DatasetLeaderboardPage = {
      ...building, taskCount: 480, building: false,
    };
    const snapshot = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(building);
    const progress = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(built);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    render(<LiveQueryProvider client={client}><BenchmarksPage /></LiveQueryProvider>);
    await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));
    expect(await screen.findByText(BUILDING_PAGE)).toBeInTheDocument();
    expect(screen.queryByText("No completed benchmark rounds yet.")).not.toBeInTheDocument();
    expect(progress).not.toHaveBeenCalled();

    const subject = `leaderboard:${APEX_AGENTS.id}`;
    await waitFor(() => expect(streamSubjects()).toContain(subject));
    snapshot.mockResolvedValue(built);
    await act(async () => { emitChange([subject]); });
    expect(await screen.findByText("No completed benchmark rounds yet.")).toBeInTheDocument();
    expect(screen.queryByText(BUILDING_PAGE)).not.toBeInTheDocument();
    expect(progress).toHaveBeenCalledTimes(1);
  });

  it.each([
    { button: "Next incomplete round", incompleteOffset: 1, missingOffset: 0 },
    { button: "Next missing tasks", incompleteOffset: 0, missingOffset: 20 },
  ])("keeps the failed page selected after $button and retries that page", async ({ button, incompleteOffset, missingOffset }) => {
    const user = userEvent.setup();
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    const snapshot: datasetApi.DatasetLeaderboardPage = {
      total: 0, limit: 1000, offset: 0, taskCount: 480, items: [],
      incompleteRoundTotal: 0, incompleteRoundOffset: 0, nearestIncompleteRound: null,
    };
    vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(snapshot);
    let rejectPage = true;
    const progress = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockImplementation(async (_id, _signal, query) => {
      const roundOffset = query?.incompleteOffset ?? 0;
      const taskOffset = query?.missingOffset ?? 0;
      if ((roundOffset || taskOffset) && rejectPage) { rejectPage = false; throw new Error("Progress page unavailable"); }
      return {
        ...snapshot, incompleteRoundTotal: 2, incompleteRoundOffset: roundOffset,
        nearestIncompleteRound: {
          configuration: {
            digest: `sha256:${"a".repeat(64)}`, modelProvider: "openai", modelName: "gpt-6.1-sol",
            modelQuantization: null, harness: "codex", harnessVersion: "0.159.2",
            reasoningEffort: "high", agentOptions: {}, credentialSource: "byo_oauth", judges: [],
          },
          contributors: [], roundNumber: roundOffset + 1, coveredTaskCount: 459, olderVersionTaskCount: 0,
          taskCount: 480, latestCompletedAt: "2026-10-02T10:00:00Z", missingTaskTotal: 21,
          missingTaskLimit: 20, missingTaskOffset: taskOffset,
          missingTasks: [{ taskId: `missing-${taskOffset}`, name: `Missing task ${taskOffset}`, taskVersion: 1 }],
        },
      };
    });

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));
    await user.click(await screen.findByRole("button", { name: button }));
    const retry = await screen.findByRole("button", { name: "Retry progress" });
    expect(progress).toHaveBeenCalledTimes(2);
    expect(progress).toHaveBeenLastCalledWith(APEX_AGENTS.id, expect.any(AbortSignal), expect.objectContaining({ incompleteOffset, missingOffset }));
    await user.click(retry);
    const region = await screen.findByRole("region", { name: "Incomplete benchmark round" });
    expect(region).toHaveTextContent(`${incompleteOffset + 1} of 2 incomplete rounds`);
    expect(within(region).getByRole("link", { name: `Missing task ${missingOffset}` })).toBeInTheDocument();
    expect(progress).toHaveBeenCalledTimes(3);
    expect(progress).toHaveBeenLastCalledWith(APEX_AGENTS.id, expect.any(AbortSignal), expect.objectContaining({ incompleteOffset, missingOffset }));
    expect(screen.queryByRole("button", { name: "Retry progress" })).not.toBeInTheDocument();
  });

  it("recovers when the selected incomplete round completes during a refetch", async () => {
    const user = userEvent.setup();
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    const configuration = {
      digest: `sha256:${"b".repeat(64)}`,
      modelProvider: "anthropic",
      modelName: "claude-sonnet-5",
      modelQuantization: null,
      harness: "claude-code",
      harnessVersion: "2.1.266",
      reasoningEffort: "xhigh",
      agentOptions: {},
      credentialSource: "byo_oauth" as const,
      judges: [{
        backend: "claude-code",
        model: "claude-haiku-4-5-20251001",
        effort: "provider_default",
        modelQuantization: null,
        credentialSource: "byo_oauth" as const,
        credentialProvider: "anthropic",
        trialCount: 1,
      }],
    };
    const progress: datasetApi.DatasetLeaderboardProgress = {
      configuration,
      contributors: [],
      roundNumber: 1,
      coveredTaskCount: 479,
      olderVersionTaskCount: 0,
      taskCount: 480,
      latestCompletedAt: "2026-09-23T10:00:00Z",
      missingTaskTotal: 1,
      missingTaskLimit: 20,
      missingTaskOffset: 0,
      missingTasks: [{
        taskId: "d0be0102-a79e-4db0-aea4-c4017e65d3c7",
        name: "128-jr-1-f7f95d92",
        taskVersion: 1,
      }],
    };
    const leaderboard = mockLeaderboard()
      .mockResolvedValueOnce({
        total: 0, limit: 500, offset: 0, taskCount: 480, items: [],
        incompleteRoundTotal: 2, incompleteRoundOffset: 0,
        nearestIncompleteRound: progress,
      })
      .mockResolvedValueOnce({
        total: 0, limit: 500, offset: 0, taskCount: 480, items: [],
        incompleteRoundTotal: 1, incompleteRoundOffset: 0,
        nearestIncompleteRound: progress,
      })
      .mockResolvedValue({
        total: 0, limit: 500, offset: 0, taskCount: 480, items: [],
        incompleteRoundTotal: 1, incompleteRoundOffset: 0,
        nearestIncompleteRound: progress,
      });

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));
    await user.click(await screen.findByRole("button", { name: "Next incomplete round" }));

    expect(await screen.findByRole("region", { name: "Incomplete benchmark round" }))
      .toHaveTextContent("1 of 1 incomplete rounds");
    await waitFor(() => {
      expect(leaderboard).toHaveBeenLastCalledWith(
        APEX_AGENTS.id,
        expect.any(AbortSignal),
        expect.objectContaining({ incompleteOffset: 0, missingOffset: 0 }),
      );
    });
  });

  describe("Complete this round", () => {
    const completionProgress = (): datasetApi.DatasetLeaderboardProgress => ({
      configuration: {
        digest: `sha256:${"c".repeat(64)}`,
        modelProvider: "openai",
        modelName: "gpt-6.1-sol",
        modelQuantization: null,
        harness: "codex",
        harnessVersion: "0.159.2",
        reasoningEffort: "high",
        agentOptions: { reasoning_effort: "high" },
        credentialSource: "byo_oauth" as const,
        judges: [{
          backend: "claude-code",
          model: "claude-haiku-4-5-20251001",
          effort: "provider_default",
          modelQuantization: null,
          credentialSource: "byo_oauth" as const,
          credentialProvider: "anthropic",
          trialCount: 1,
        }],
      },
      contributors: [{ name: "Ada", taskCount: 236 }],
      roundNumber: 1,
      coveredTaskCount: 236,
      olderVersionTaskCount: 0,
      taskCount: 240,
      latestCompletedAt: "2026-10-01T10:00:00Z",
      missingTaskTotal: 4,
      missingTaskLimit: 20,
      missingTaskOffset: 0,
      missingTasks: [],
    });
    const showRound = async (
      user: ReturnType<typeof userEvent.setup>,
      progress: datasetApi.DatasetLeaderboardProgress = completionProgress(),
    ) => {
      vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
      const read = mockLeaderboard();
      read.mockResolvedValue({
        total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
        incompleteRoundTotal: 1, incompleteRoundOffset: 0,
        nearestIncompleteRound: progress,
      });
      const { client } = renderPage();
      await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));
      return { read, client };
    };
    // Review finding (file length) shown invalid: length alone is not a defect here, so the
    // held-round tests stay beside the other BenchmarksPage tests for the page they cover.
    /** Round `roundNumber` with `covered` tasks done, keyed as the API sends every round. */
    const keyedProgress = (roundNumber: number, covered: number): datasetApi.DatasetLeaderboardProgress => {
      const progress = completionProgress();
      return {
        ...progress, roundNumber, coveredTaskCount: covered, missingTaskTotal: progress.taskCount - covered,
        roundKey: { config_digest: progress.configuration.digest, round_pool: "community", round_number: roundNumber },
      };
    };
    /** Delivers a `leaderboard:<dataset>` wake to the page, which re-reads with the read mock's answer. */
    const deliverWake = async (client: QueryClient) => {
      const leaderboardKey = ["datasets", identityStore.PRESETS.contributor.userId, APEX_AGENTS.id, "leaderboard"];
      // Queued, then delivered inside act, so the re-read reaches the page before the test asserts.
      const callbacks: Array<() => void> = [];
      notifyManager.setScheduler((callback) => callbacks.push(callback));
      try {
        await act(() => client.invalidateQueries({ queryKey: leaderboardKey }, { cancelRefetch: false }));
      } finally {
        notifyManager.setScheduler(defaultScheduler);
      }
      expect(callbacks).not.toHaveLength(0);
      act(() => { for (const callback of callbacks.splice(0)) callback(); });
    };
    /** A `leaderboard:<dataset>` wake whose re-read puts round 2 first among two incomplete rounds;
     *  with `heldCovered`, a read naming round 1's key gets round 1 second, as the API answers. */
    const reorderingWake = async ({ read, client }: Awaited<ReturnType<typeof showRound>>, heldCovered?: number) => {
      read.mockImplementation(async (_id, _signal, query) => {
        const held = heldCovered !== undefined && query?.heldRound?.round_number === 1;
        const progress = held ? keyedProgress(1, heldCovered) : keyedProgress(2, 238);
        const missingOffset = query?.missingOffset ?? 0;
        return {
          total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
          incompleteRoundTotal: 2, incompleteRoundOffset: held ? 1 : 0,
          nearestIncompleteRound: heldCovered === undefined ? progress : {
            ...progress, missingTaskOffset: missingOffset,
            missingTasks: [{ taskId: `round-${progress.roundNumber}-${missingOffset}`, name: `Round ${progress.roundNumber} task ${missingOffset}`, taskVersion: 1 }],
          },
        };
      });
      await deliverWake(client);
    };

    it("shows completion as the round's primary action beside its progress", async () => {
      const user = userEvent.setup();
      await showRound(user);

      const action = await screen.findByRole("button", { name: "Complete this round (4 tasks)" });
      const progress = screen.getByText("236/240 tasks complete · 4 remaining");

      expect(progress.nextElementSibling).toContainElement(action);
      expect(action).toHaveClass("bg-accent", "text-accent-fg");
    });

    it("names no agent route when the round's trials ran on more than one", async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
        kind: "ready", missingTaskCount: 4, regrades: [],
        requests: [{ idempotency_key: "complete-round:mixed", run: { max_concurrency: 2 } }],
      });
      const progress = completionProgress();
      await showRound(user, {
        ...progress,
        configuration: { ...progress.configuration, credentialSource: null },
      });

      const round = await screen.findByRole("region", { name: "Incomplete benchmark round" });
      expect(round).toHaveTextContent("Judge route: byo_oauth (anthropic)");
      expect(round).not.toHaveTextContent("Credential route");

      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));

      expect(await screen.findByLabelText("Round model (locked)")).not.toHaveTextContent("null");
    });

    it("posts the cap set in the confirm, pre-filled from the plan", async () => {
      const user = userEvent.setup();
      const request = { idempotency_key: "complete-round:cap", run: { max_concurrency: 2 } };
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
        kind: "ready", missingTaskCount: 4, requests: [request], regrades: [],
      });
      const submit = vi.spyOn(runGroupsApi, "submitRunGroupBody").mockResolvedValue(
        { groupId: "11111111-1111-4111-8111-111111111111" } as runGroupsApi.RunGroup,
      );
      await showRound(user);
      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));

      const cap = await screen.findByRole("spinbutton", { name: "Tasks at a time" });
      expect(cap).toHaveValue(2);
      await user.clear(cap);
      await user.type(cap, "3");
      await user.click(screen.getByRole("button", { name: "Launch 4 tasks" }));

      expect(submit).toHaveBeenCalledWith({ ...request, run: { max_concurrency: 3 } });
    });

    it("launches every task at once when the cap is cleared", async () => {
      const user = userEvent.setup();
      const request = { idempotency_key: "complete-round:uncapped", run: { max_concurrency: 2 } };
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
        kind: "ready", missingTaskCount: 4, requests: [request], regrades: [],
      });
      const submit = vi.spyOn(runGroupsApi, "submitRunGroupBody").mockResolvedValue(
        { groupId: "11111111-1111-4111-8111-111111111111" } as runGroupsApi.RunGroup,
      );
      await showRound(user);
      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));

      await user.clear(await screen.findByRole("spinbutton", { name: "Tasks at a time" }));
      await user.click(screen.getByRole("button", { name: "Launch 4 tasks" }));

      expect(submit).toHaveBeenCalledWith({ ...request, run: { max_concurrency: null } });
    });

    it("offers no spend limit on a gateway round and posts the plan unchanged", async () => {
      const user = userEvent.setup();
      const request = {
        idempotency_key: "complete-round:gateway",
        run: { gateway: "litellm", max_concurrency: null },
      };
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
        kind: "ready", missingTaskCount: 4, requests: [request], regrades: [],
      });
      const submit = vi.spyOn(runGroupsApi, "submitRunGroupBody").mockResolvedValue(
        { groupId: "11111111-1111-4111-8111-111111111111" } as runGroupsApi.RunGroup,
      );
      await showRound(user);
      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));

      expect(await screen.findByRole("spinbutton", { name: "Tasks at a time" })).toHaveValue(null);
      expect(screen.queryByRole("spinbutton", { name: "Max spend per task" })).toBeNull();
      await user.click(screen.getByRole("button", { name: "Launch 4 tasks" }));

      expect(submit).toHaveBeenCalledWith(request);
    });

    it("refuses a cap that is not a positive whole number", async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
        kind: "ready", missingTaskCount: 4, requests: [{ run: { max_concurrency: null } }], regrades: [],
      });
      const submit = vi.spyOn(runGroupsApi, "submitRunGroupBody");
      await showRound(user);
      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));

      await user.type(await screen.findByRole("spinbutton", { name: "Tasks at a time" }), "0");

      expect(screen.getByRole("alert")).toHaveTextContent("Enter a positive whole number, or leave it blank");
      expect(screen.getByRole("button", { name: "Launch 4 tasks" })).toBeDisabled();
      expect(submit).not.toHaveBeenCalled();
    });

    it("confirms the round's exact configuration, then posts the server-built request", async () => {
      const user = userEvent.setup();
      const request = {
        idempotency_key: "complete-round:abc",
        selection: { mode: "subset", task_ids: ["t1", "t2", "t3", "t4"] },
        run: { harness_versions: { codex: "0.159.2" } },
      };
      const preview = vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
        kind: "ready", missingTaskCount: 4, requests: [request], regrades: [],
      });
      const submit = vi.spyOn(runGroupsApi, "submitRunGroupBody").mockResolvedValue(
        { groupId: "11111111-1111-4111-8111-111111111111" } as runGroupsApi.RunGroup,
      );
      await showRound(user);

      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));

      expect(preview).toHaveBeenCalledWith(
        { kind: "dataset", datasetId: APEX_AGENTS.id, configDigest: `sha256:${"c".repeat(64)}`, incompleteOffset: 0 },
        null,
        null,
        null,
      );
      expect(await screen.findByRole("group", { name: "Confirm round completion" })).toHaveTextContent(
        "Launches the 4 tasks this round is missing with its model locked (codex 0.159.2, high) on your own credential.",
      );
      expect(submit).not.toHaveBeenCalled();

      await user.click(screen.getByRole("button", { name: "Launch 4 tasks" }));

      expect(submit).toHaveBeenCalledWith(request);
      expect(await screen.findByRole("status")).toHaveTextContent("Launched 4 re-runs for this round.");
      expect(screen.getByRole("link", { name: "Open run group" })).toHaveAttribute(
        "href",
        `/benchmarks/${APEX_AGENTS.id}?view=runs&group=11111111-1111-4111-8111-111111111111`,
      );
    });

    it("keeps an open confirm and its cap when a wake reorders the incomplete rounds", async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
        kind: "ready", missingTaskCount: 4, regrades: [],
        requests: [{ idempotency_key: "complete-round:held", run: { max_concurrency: 2 } }],
      });
      const page = await showRound(user, keyedProgress(1, 236));
      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));
      const cap = await screen.findByRole("spinbutton", { name: "Tasks at a time" });
      await user.clear(cap);
      await user.type(cap, "3");

      await reorderingWake(page);

      const round = screen.getByRole("region", { name: "Incomplete benchmark round" });
      expect(within(round).getByRole("group", { name: "Confirm round completion" })).toBeInTheDocument();
      expect(within(round).getByRole("spinbutton", { name: "Tasks at a time" })).toHaveValue(3);
      expect(round).toHaveTextContent("236/240 tasks complete · 4 remaining");
      // Cancel releases the round, and the page shows what the wake read.
      await user.click(within(round).getByRole("button", { name: "Cancel" }));
      expect(await screen.findByText("238/240 tasks complete · 2 remaining")).toBeInTheDocument();
    });

    it("keeps a launch's status and run link when a wake reorders the rounds mid-launch", async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
        kind: "ready", missingTaskCount: 4, regrades: [],
        requests: [{ idempotency_key: "complete-round:launching", selection: { mode: "subset", task_ids: ["t1", "t2", "t3", "t4"] } }],
      });
      let accept!: (group: runGroupsApi.RunGroup) => void;
      const submit = vi.spyOn(runGroupsApi, "submitRunGroupBody").mockImplementation(
        () => new Promise((resolve) => { accept = resolve; }),
      );
      const page = await showRound(user, keyedProgress(1, 236));
      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));
      await user.click(await screen.findByRole("button", { name: "Launch 4 tasks" }));
      await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));

      await reorderingWake(page);
      await act(async () => accept({ groupId: "11111111-1111-4111-8111-111111111111" } as runGroupsApi.RunGroup));

      const round = screen.getByRole("region", { name: "Incomplete benchmark round" });
      expect(within(round).getByRole("status")).toHaveTextContent("Launched 4 re-runs for this round.");
      expect(within(round).getByRole("link", { name: "Open run group" })).toHaveAttribute(
        "href",
        `/benchmarks/${APEX_AGENTS.id}?view=runs&group=11111111-1111-4111-8111-111111111111`,
      );
      // Done releases the round and offers the round the wake put first.
      await user.click(within(round).getByRole("button", { name: "Done" }));
      expect(await screen.findByRole("button", { name: "Complete this round (2 tasks)" })).toBeInTheDocument();
    });

    /** A ready plan re-running the round's four missing tasks under `key`. */
    const subsetPlan = (key: string): datasetApi.RoundCompletion => ({
      kind: "ready", missingTaskCount: 4, regrades: [],
      requests: [{ idempotency_key: key, selection: { mode: "subset", task_ids: ["t1", "t2", "t3", "t4"] } }],
    });

    it("launches a held round at the place a wake moved it to", async () => {
      const user = userEvent.setup();
      // The API plans a round only at its current place in the incomplete rounds.
      let roundOneAt = 0;
      const plan = vi.spyOn(datasetApi, "fetchRoundCompletion").mockImplementation(async (target) => (
        target.kind === "dataset" && target.incompleteOffset === roundOneAt
          ? subsetPlan("complete-round:moved")
          : { kind: "refused", reason: "The incomplete rounds changed; refresh the leaderboard.", judgeReplaceable: false }
      ));
      vi.spyOn(runGroupsApi, "submitRunGroupBody").mockResolvedValue(
        { groupId: "11111111-1111-4111-8111-111111111111" } as runGroupsApi.RunGroup,
      );
      const page = await showRound(user, keyedProgress(1, 236));
      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));
      await screen.findByRole("group", { name: "Confirm round completion" });

      roundOneAt = 1;
      await reorderingWake(page, 236);
      await user.click(screen.getByRole("button", { name: "Launch 4 tasks" }));

      const round = screen.getByRole("region", { name: "Incomplete benchmark round" });
      expect(await within(round).findByRole("status")).toHaveTextContent("Launched 4 re-runs for this round.");
      expect(plan).toHaveBeenLastCalledWith(expect.objectContaining({ incompleteOffset: 1 }), null, null, null);
    });

    it("pages a held round's missing tasks after a wake moves it", async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue(subsetPlan("complete-round:paged"));
      const page = await showRound(user, keyedProgress(1, 216));
      await user.click(await screen.findByRole("button", { name: "Complete this round (24 tasks)" }));
      await screen.findByRole("group", { name: "Confirm round completion" });

      await reorderingWake(page, 216);
      const round = screen.getByRole("region", { name: "Incomplete benchmark round" });
      await user.click(within(round).getByRole("button", { name: "Next missing tasks" }));

      // The pager's list and the confirm's list both show the held round's next page.
      expect(await within(round).findAllByRole("link", { name: "Round 1 task 20" })).toHaveLength(2);
      expect(within(round).getByRole("group", { name: "Confirm round completion" })).toBeInTheDocument();
    });

    it("returns to the closest round on Cancel after paging a held round's missing tasks", /** Confirm releasing via Cancel skips stale placeholder offset reconcile. */ async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue(subsetPlan("complete-round:cancelled"));
      const page = await showRound(user, keyedProgress(1, 216));
      await user.click(await screen.findByRole("button", { name: "Complete this round (24 tasks)" }));
      await screen.findByRole("group", { name: "Confirm round completion" });
      // After the wake round 2 is closest; each read answers the round at its key or the place it asks for.
      page.read.mockImplementation(/** Answer keyed reads with round 1 at offset 1 and unheld reads by offset. */ async (_id, _signal, query) => {
        const offset = query?.heldRound?.round_number === 1 ? 1 : query?.incompleteOffset ?? 0;
        const progress = offset === 1 ? keyedProgress(1, 216) : keyedProgress(2, 238);
        const missingOffset = query?.missingOffset ?? 0;
        return {
          total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
          incompleteRoundTotal: 2, incompleteRoundOffset: offset,
          nearestIncompleteRound: {
            ...progress, missingTaskOffset: missingOffset,
            missingTasks: [{ taskId: `round-${progress.roundNumber}-${missingOffset}`, name: `Round ${progress.roundNumber} task ${missingOffset}`, taskVersion: 1 }],
          },
        };
      });
      await deliverWake(page.client);
      const round = screen.getByRole("region", { name: "Incomplete benchmark round" });
      await user.click(within(round).getByRole("button", { name: "Next missing tasks" }));
      await within(round).findAllByRole("link", { name: "Round 1 task 20" });

      // The unheld page at this missing-task place was never read, so the held answer is only a placeholder.
      await user.click(within(round).getByRole("button", { name: "Cancel" }));
      expect(await screen.findByText("238/240 tasks complete · 2 remaining")).toBeInTheDocument();
    });

    it("keeps a refused launch's reason on its held round until Done", async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion")
        .mockResolvedValueOnce(subsetPlan("complete-round:refused"))
        .mockResolvedValue({ kind: "refused", reason: "A live campaign already holds this round.", judgeReplaceable: false });
      const page = await showRound(user, keyedProgress(1, 236));
      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));
      await screen.findByRole("group", { name: "Confirm round completion" });

      await reorderingWake(page, 236);
      await user.click(screen.getByRole("button", { name: "Launch 4 tasks" }));

      const round = screen.getByRole("region", { name: "Incomplete benchmark round" });
      expect(await within(round).findByRole("alert")).toHaveTextContent("A live campaign already holds this round.");
      expect(round).toHaveTextContent("236/240 tasks complete · 4 remaining");
      // Done releases the round, as after a launch, and offers the round the wake put first.
      await user.click(within(round).getByRole("button", { name: "Done" }));
      expect(await screen.findByRole("button", { name: "Complete this round (2 tasks)" })).toBeInTheDocument();
    });

    it("keeps a failed launch's error on its held round until Done", async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue(subsetPlan("complete-round:failed"));
      let fail!: (error: Error) => void;
      const submit = vi.spyOn(runGroupsApi, "submitRunGroupBody").mockImplementation(
        () => new Promise((_resolve, reject) => { fail = reject; }),
      );
      const page = await showRound(user, keyedProgress(1, 236));
      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));
      await user.click(await screen.findByRole("button", { name: "Launch 4 tasks" }));
      await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));

      await reorderingWake(page, 236);
      await act(async () => fail(new Error("The run service is unavailable.")));

      const round = screen.getByRole("region", { name: "Incomplete benchmark round" });
      expect(await within(round).findByRole("alert")).toHaveTextContent("The run service is unavailable.");
      expect(round).toHaveTextContent("236/240 tasks complete · 4 remaining");
      // Done releases the round and offers the round the wake put first.
      await user.click(within(round).getByRole("button", { name: "Done" }));
      expect(await screen.findByRole("button", { name: "Complete this round (2 tasks)" })).toBeInTheDocument();
    });

    it("keeps a launch's status when a wake finds its round complete", async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue(subsetPlan("complete-round:completed"));
      vi.spyOn(runGroupsApi, "submitRunGroupBody").mockResolvedValue(
        { groupId: "11111111-1111-4111-8111-111111111111" } as runGroupsApi.RunGroup,
      );
      const page = await showRound(user, keyedProgress(1, 236));
      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));
      await user.click(await screen.findByRole("button", { name: "Launch 4 tasks" }));
      await within(screen.getByRole("region", { name: "Incomplete benchmark round" })).findByRole("status");

      // Round 1 is no longer incomplete, so a read naming its key gets round 2 alone.
      page.read.mockResolvedValue({
        total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
        incompleteRoundTotal: 1, incompleteRoundOffset: 0,
        nearestIncompleteRound: keyedProgress(2, 238),
      });
      await deliverWake(page.client);

      const round = screen.getByRole("region", { name: "Incomplete benchmark round" });
      expect(within(round).getByRole("status")).toHaveTextContent("Launched 4 re-runs for this round.");
      expect(within(round).getByRole("link", { name: "Open run group" })).toHaveAttribute(
        "href",
        `/benchmarks/${APEX_AGENTS.id}?view=runs&group=11111111-1111-4111-8111-111111111111`,
      );
      await user.click(within(round).getByRole("button", { name: "Done" }));
      expect(await screen.findByRole("button", { name: "Complete this round (2 tasks)" })).toBeInTheDocument();
    });

    it("offers the new first incomplete round on Next when a wake completes a held round", /** Advancing past a completed held round at offset 0 must not skip the round that shifted into offset 0. */ async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue(subsetPlan("complete-round:completed-next"));
      const page = await showRound(user, keyedProgress(1, 236));
      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));
      await screen.findByRole("group", { name: "Confirm round completion" });

      // Round 1 completes, leaving round 2 at offset 0 and round 3 at offset 1.
      page.read.mockImplementation(/** Answer remaining incomplete rounds at offsets 0 and 1. */ async (_id, _signal, query) => {
        const offset = query?.incompleteOffset ?? 0;
        return {
          total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
          incompleteRoundTotal: 2, incompleteRoundOffset: offset,
          nearestIncompleteRound: offset === 0 ? keyedProgress(2, 238) : keyedProgress(3, 230),
        };
      });
      await deliverWake(page.client);

      const pager = screen.getByRole("navigation", { name: "Incomplete round pages" });
      await user.click(within(pager).getByRole("button", { name: "Next incomplete round" }));
      expect(await screen.findByText("238/240 tasks complete · 2 remaining")).toBeInTheDocument();
      expect(screen.queryByRole("group", { name: "Confirm round completion" })).not.toBeInTheDocument();
    });

    it("releases a completed held round onto its vacated offset when Cancel runs", /** Releasing a held round that completed at offset 1 must keep offset 1 on the round now there. */ async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue(subsetPlan("complete-round:completed-cancel"));
      vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
      let completed = false;
      const read = mockLeaderboard().mockImplementation(/** Answer three rounds before completion, then two after round 2 completes. */ async (_id, _signal, query) => {
        const offset = query?.incompleteOffset ?? 0;
        if (!completed) {
          const rounds = [keyedProgress(1, 239), keyedProgress(2, 236), keyedProgress(3, 230)];
          return {
            total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
            incompleteRoundTotal: 3, incompleteRoundOffset: offset,
            nearestIncompleteRound: rounds[offset] ?? rounds[0],
          };
        }
        const remaining = [keyedProgress(1, 239), keyedProgress(3, 230)];
        const clamped = Math.min(offset, remaining.length - 1);
        return {
          total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
          incompleteRoundTotal: 2, incompleteRoundOffset: clamped,
          nearestIncompleteRound: remaining[clamped],
        };
      });
      const { client } = renderPage();
      await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));
      const pager = await screen.findByRole("navigation", { name: "Incomplete round pages" });
      await user.click(within(pager).getByRole("button", { name: "Next incomplete round" }));
      expect(await screen.findByText("236/240 tasks complete · 4 remaining")).toBeInTheDocument();
      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));
      await screen.findByRole("group", { name: "Confirm round completion" });

      completed = true;
      await deliverWake(client);
      const round = screen.getByRole("region", { name: "Incomplete benchmark round" });
      await user.click(within(round).getByRole("button", { name: "Cancel" }));

      expect(await screen.findByText("230/240 tasks complete · 10 remaining")).toBeInTheDocument();
      expect(read).toHaveBeenLastCalledWith(APEX_AGENTS.id, expect.any(AbortSignal), expect.objectContaining({ incompleteOffset: 1 }));
    });

    it("keeps a held round's moved live offset on Next after a later wake completes it", /** A held round that moves during one wake and completes during a later wake must advance Next to its last live offset. */ async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue(subsetPlan("complete-round:moved-completed-next"));
      vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
      let stage: "initial" | "moved" | "completed" = "initial";
      mockLeaderboard().mockImplementation(/** Advance held round 1 from offset 0 to offset 1 before completing it. */ async (_id, _signal, query) => {
        const offset = query?.incompleteOffset ?? 0;
        if (stage === "initial") {
          const rounds = [keyedProgress(1, 236), keyedProgress(2, 234), keyedProgress(3, 230)];
          return {
            total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
            incompleteRoundTotal: 3, incompleteRoundOffset: offset,
            nearestIncompleteRound: rounds[offset] ?? rounds[0],
          };
        }
        if (stage === "moved") {
          const rounds = [keyedProgress(2, 238), keyedProgress(1, 236), keyedProgress(3, 230)];
          const matchedOffset = query?.heldRound ? 1 : offset;
          return {
            total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
            incompleteRoundTotal: 3, incompleteRoundOffset: matchedOffset,
            nearestIncompleteRound: rounds[matchedOffset] ?? rounds[0],
          };
        }
        const remaining = [keyedProgress(2, 238), keyedProgress(3, 230)];
        const clamped = Math.min(offset, remaining.length - 1);
        return {
          total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
          incompleteRoundTotal: 2, incompleteRoundOffset: clamped,
          nearestIncompleteRound: remaining[clamped],
        };
      });
      const { client } = renderPage();
      await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));
      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));
      await screen.findByRole("group", { name: "Confirm round completion" });

      stage = "moved";
      await deliverWake(client);
      expect(await screen.findByText("2 of 3 incomplete rounds")).toBeInTheDocument();

      stage = "completed";
      await deliverWake(client);
      const pager = screen.getByRole("navigation", { name: "Incomplete round pages" });
      await user.click(within(pager).getByRole("button", { name: "Next incomplete round" }));

      expect(await screen.findByText("230/240 tasks complete · 10 remaining")).toBeInTheDocument();
      expect(screen.queryByRole("group", { name: "Confirm round completion" })).not.toBeInTheDocument();
    });

    it("releases a moved and completed held round onto its vacated offset when Cancel runs", /** Canceling a held round that moved to offset 1 and later completed must keep offset 1. */ async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue(subsetPlan("complete-round:moved-completed-cancel"));
      vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
      let stage: "initial" | "moved" | "completed" = "initial";
      const read = mockLeaderboard().mockImplementation(/** Advance held round 1 from offset 0 to offset 1 before completing it. */ async (_id, _signal, query) => {
        const offset = query?.incompleteOffset ?? 0;
        if (stage === "initial") {
          const rounds = [keyedProgress(1, 236), keyedProgress(2, 234), keyedProgress(3, 230)];
          return {
            total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
            incompleteRoundTotal: 3, incompleteRoundOffset: offset,
            nearestIncompleteRound: rounds[offset] ?? rounds[0],
          };
        }
        if (stage === "moved") {
          const rounds = [keyedProgress(2, 238), keyedProgress(1, 236), keyedProgress(3, 230)];
          const matchedOffset = query?.heldRound ? 1 : offset;
          return {
            total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
            incompleteRoundTotal: 3, incompleteRoundOffset: matchedOffset,
            nearestIncompleteRound: rounds[matchedOffset] ?? rounds[0],
          };
        }
        const remaining = [keyedProgress(2, 238), keyedProgress(3, 230)];
        const clamped = Math.min(offset, remaining.length - 1);
        return {
          total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
          incompleteRoundTotal: 2, incompleteRoundOffset: clamped,
          nearestIncompleteRound: remaining[clamped],
        };
      });
      const { client } = renderPage();
      await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));
      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));
      await screen.findByRole("group", { name: "Confirm round completion" });

      stage = "moved";
      await deliverWake(client);
      expect(await screen.findByText("2 of 3 incomplete rounds")).toBeInTheDocument();

      stage = "completed";
      await deliverWake(client);
      const round = screen.getByRole("region", { name: "Incomplete benchmark round" });
      await user.click(within(round).getByRole("button", { name: "Cancel" }));

      expect(await screen.findByText("230/240 tasks complete · 10 remaining")).toBeInTheDocument();
      expect(read).toHaveBeenLastCalledWith(APEX_AGENTS.id, expect.any(AbortSignal), expect.objectContaining({ incompleteOffset: 1 }));
    });

    it("keeps offset 0 when Previous runs after a moved held round completes", /** Clicking Previous on a moved-and-completed held round must stay on offset 0 rather than letting unmount cleanup write the vacated offset back. */ async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue(subsetPlan("complete-round:moved-completed-prev"));
      vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
      let stage: "initial" | "moved" | "completed" = "initial";
      const read = mockLeaderboard().mockImplementation(/** Move held round 1 from offset 0 to 1, then leave rounds 2 and 3 at offsets 0 and 1. */ async (_id, _signal, query) => {
        const offset = query?.incompleteOffset ?? 0;
        if (stage === "initial") {
          const rounds = [keyedProgress(1, 236), keyedProgress(2, 234), keyedProgress(3, 230)];
          return {
            total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
            incompleteRoundTotal: 3, incompleteRoundOffset: offset,
            nearestIncompleteRound: rounds[offset] ?? rounds[0],
          };
        }
        if (stage === "moved") {
          const rounds = [keyedProgress(2, 238), keyedProgress(1, 236), keyedProgress(3, 230)];
          const matchedOffset = query?.heldRound ? 1 : offset;
          return {
            total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
            incompleteRoundTotal: 3, incompleteRoundOffset: matchedOffset,
            nearestIncompleteRound: rounds[matchedOffset] ?? rounds[0],
          };
        }
        const remaining = [keyedProgress(2, 238), keyedProgress(3, 230)];
        const clamped = Math.min(offset, remaining.length - 1);
        return {
          total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
          incompleteRoundTotal: 2, incompleteRoundOffset: clamped,
          nearestIncompleteRound: remaining[clamped],
        };
      });
      const { client } = renderPage();
      await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));
      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));
      await screen.findByRole("group", { name: "Confirm round completion" });

      stage = "moved";
      await deliverWake(client);
      expect(await screen.findByText("2 of 3 incomplete rounds")).toBeInTheDocument();

      stage = "completed";
      await deliverWake(client);
      const pager = screen.getByRole("navigation", { name: "Incomplete round pages" });
      await user.click(within(pager).getByRole("button", { name: "Previous incomplete round" }));

      expect(await screen.findByText("238/240 tasks complete · 2 remaining")).toBeInTheDocument();
      expect(screen.queryByRole("group", { name: "Confirm round completion" })).not.toBeInTheDocument();
      expect(read).toHaveBeenLastCalledWith(APEX_AGENTS.id, expect.any(AbortSignal), expect.objectContaining({ incompleteOffset: 0 }));
    });

    it("releases a held round when the viewer pages to another incomplete round", async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue(subsetPlan("complete-round:paged-away"));
      vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
      // Two incomplete rounds; each read answers the round at the place it asks for.
      mockLeaderboard().mockImplementation(async (_id, _signal, query) => {
        const offset = query?.incompleteOffset ?? 0;
        return {
          total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
          incompleteRoundTotal: 2, incompleteRoundOffset: offset,
          nearestIncompleteRound: offset === 0 ? keyedProgress(1, 236) : keyedProgress(2, 230),
        };
      });
      renderPage();
      await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));
      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));
      await screen.findByRole("group", { name: "Confirm round completion" });

      const pager = screen.getByRole("navigation", { name: "Incomplete round pages" });
      await user.click(within(pager).getByRole("button", { name: "Next incomplete round" }));

      expect(await screen.findByRole("button", { name: "Complete this round (10 tasks)" })).toBeInTheDocument();
      const round = screen.getByRole("region", { name: "Incomplete benchmark round" });
      expect(round).toHaveTextContent("230/240 tasks complete · 10 remaining");
      expect(within(round).queryByRole("group", { name: "Confirm round completion" })).not.toBeInTheDocument();
    });

    it("names the owner's keys when the plan replays a gateway run on no credential", async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
        kind: "ready",
        missingTaskCount: 4,
        requests: [{ run: { gateway: "litellm", credential_id: null } }],
        regrades: [],
      });
      await showRound(user);

      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));

      const confirm = await screen.findByRole("group", { name: "Confirm round completion" });
      expect(confirm).toHaveTextContent("on the owner's keys.");
      expect(confirm).not.toHaveTextContent(/platform/i);
      expect(confirm).not.toHaveTextContent("on your own credential");
    });

    it("names no payer when the plan replays a self-hosted model", async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
        kind: "ready",
        missingTaskCount: 4,
        requests: [{
          run: {
            gateway: "litellm",
            credential_id: null,
            targets: [{ harness: "codex", provider_model_id: "sh-a08ef901-unsloth-qwen3.8" }],
          },
        }],
        regrades: [],
      });
      await showRound(user);

      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));

      const confirm = await screen.findByRole("group", { name: "Confirm round completion" });
      expect(confirm).toHaveTextContent(/with its model locked \([^)]+\)\./);
      expect(confirm).not.toHaveTextContent("owner's keys");
      expect(confirm).not.toHaveTextContent("on your own credential");
      expect(confirm).not.toHaveTextContent(/platform/i);
    });

    it("reports how many groups launched when a later group fails", async () => {
      const user = userEvent.setup();
      const requests = [{ idempotency_key: "complete-round:a:0" }, { idempotency_key: "complete-round:b:0" }];
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
        kind: "ready", missingTaskCount: 4, requests, regrades: [],
      });
      const submit = vi.spyOn(runGroupsApi, "submitRunGroupBody")
        .mockResolvedValueOnce({ groupId: "11111111-1111-4111-8111-111111111111" } as runGroupsApi.RunGroup)
        .mockRejectedValueOnce(new Error("spend ceiling reached"));
      await showRound(user);

      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));
      await user.click(await screen.findByRole("button", { name: "Launch 4 tasks" }));

      expect(submit.mock.calls.map(([body]) => body)).toEqual(requests);
      expect(await screen.findByRole("alert")).toHaveTextContent(
        "spend ceiling reached (1 of 2 groups launched)",
      );
    });

    it("re-plans before launching and asks again when the round changed meanwhile", async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion")
        .mockResolvedValueOnce({ kind: "ready", missingTaskCount: 4, requests: [{ idempotency_key: "k:4" }], regrades: [] })
        .mockResolvedValueOnce({ kind: "ready", missingTaskCount: 3, requests: [{ idempotency_key: "k:3" }], regrades: [] });
      const submit = vi.spyOn(runGroupsApi, "submitRunGroupBody");
      await showRound(user);

      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));
      await user.click(await screen.findByRole("button", { name: "Launch 4 tasks" }));

      expect(submit).not.toHaveBeenCalled();
      expect(await screen.findByRole("group", { name: "Confirm round completion" })).toHaveTextContent(
        "The round changed since you opened this. Launches the 3 tasks this round is missing",
      );
      expect(screen.getByRole("button", { name: "Launch 3 tasks" })).toBeInTheDocument();
    });

    const FINISHED = "0d6f3c1e-9a2b-4c7d-8e5f-1a2b3c4d5e6f";
    const UNSTARTED = "7e8f9a0b-1c2d-4e3f-8a5b-6c7d8e9f0a1b";
    const FINISHED_TRIAL = "5a4b3c2d-1e0f-4a9b-8c7d-6e5f4a3b2c1d";
    const JUDGE_CREDENTIAL_ID = "9b8a7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d";
    const twoMissing = (): datasetApi.DatasetLeaderboardProgress => ({
      ...completionProgress(),
      missingTaskTotal: 2,
      coveredTaskCount: 238,
      olderVersionTaskCount: 0,
      missingTasks: [
        { taskId: FINISHED, name: "codebase-navigation", taskVersion: 1 },
        { taskId: UNSTARTED, name: "gh-issue-triage", taskVersion: 1 },
      ],
    });

    it("re-runs or regrades each missing task, the model locked, under the round's judge", async () => {
      // 2026-10-08: codebase-navigation's agent finished; only its grading failed.
      const user = userEvent.setup();
      const request = {
        idempotency_key: "complete-round:mixed",
        selection: { mode: "subset", task_ids: ["gh-issue-triage"] },
        run: {},
      };
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
        kind: "ready",
        missingTaskCount: 2,
        requests: [request],
        regrades: [{ taskId: FINISHED, trialId: FINISHED_TRIAL }],
      });
      const submit = vi.spyOn(runGroupsApi, "submitRunGroupBody").mockResolvedValue(
        { groupId: "11111111-1111-4111-8111-111111111111" } as runGroupsApi.RunGroup,
      );
      const regrade = vi.spyOn(trialStreamApi, "retryTrialGrading").mockResolvedValue("job");
      await showRound(user, twoMissing());

      await user.click(await screen.findByRole("button", { name: "Complete this round (2 tasks)" }));
      const tasks = await screen.findByRole("list", { name: "Tasks to complete" });
      const items = within(tasks).getAllByRole("listitem");
      expect(items.map((item) => item.textContent)).toEqual([
        "regradecodebase-navigation",
        "re-rungh-issue-triage",
      ]);
      expect(screen.getByRole("group", { name: "Confirm round completion" })).toHaveTextContent(
        "model · lockedopenai/gpt-6.1-sol · codex 0.159.2 · high · byo_oauth",
      );
      await user.click(screen.getByRole("button", { name: "Launch 2 tasks" }));

      expect(submit).toHaveBeenCalledWith(request);
      expect(regrade).toHaveBeenCalledWith(FINISHED_TRIAL, {});
      expect(await screen.findByRole("status")).toHaveTextContent("Launched 1 re-run and 1 regrade for this round.");
    });

    it("counts the tasks the requests select, not ones a completion still runs", async () => {
      const user = userEvent.setup();
      const request = {
        idempotency_key: "complete-round:in-flight",
        selection: { mode: "subset", task_ids: ["t1", "t2", "t3"] },
        run: {},
      };
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
        kind: "ready", missingTaskCount: 4, requests: [request], regrades: [],
      });
      vi.spyOn(runGroupsApi, "submitRunGroupBody").mockResolvedValue(
        { groupId: "11111111-1111-4111-8111-111111111111" } as runGroupsApi.RunGroup,
      );
      await showRound(user);

      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));
      await user.click(await screen.findByRole("button", { name: "Launch 4 tasks" }));

      expect(await screen.findByRole("status")).toHaveTextContent("Launched 3 re-runs for this round.");
    });

    it("counts only what started when every regrade is refused", async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
        kind: "ready",
        missingTaskCount: 1,
        requests: [],
        regrades: [{ taskId: FINISHED, trialId: FINISHED_TRIAL }],
      });
      vi.spyOn(trialStreamApi, "retryTrialGrading").mockRejectedValue(
        new Error("retained agent outputs are invalid"),
      );
      await showRound(user, twoMissing());

      await user.click(await screen.findByRole("button", { name: /Complete this round/ }));
      await user.click(await screen.findByRole("button", { name: "Launch 1 task" }));

      expect(await screen.findByRole("status")).toHaveTextContent("Nothing launched for this round.");
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Regrade refused for codebase-navigation: retained agent outputs are invalid",
      );
    });

    /** The launcher's judge picker offering one codex judge on the caller's key. */
    const stubJudgePicker = () => {
      const judgeSources: readonly JudgeSourceCatalog[] = [{
        id: "codex",
        state: "live",
        models: [{ slug: "gpt-5.6-sol", efforts: ["low"], defaultEffort: "low" }],
        label: "codex — Codex CLI",
        credentialProvider: "openai",
        credentialKinds: ["oauth_subscription", "api_key"],
        credentialRequired: true,
      }];
      const credential: Credential = {
        id: JUDGE_CREDENTIAL_ID,
        provider: "openai",
        kind: "oauth_subscription",
        label: "judge",
        fingerprint: `sha256:${JUDGE_CREDENTIAL_ID}`,
        hint: "auth.json",
        credentialSource: "byo_oauth",
        health: "valid",
        usable: true,
        isDefault: true,
        createdAt: "2026-08-31T12:00:00Z",
        defaultMaxConcurrency: 2,
      };
      vi.spyOn(clientApi, "fetchJudgeCatalog").mockResolvedValue(judgeSources);
      vi.spyOn(clientApi, "fetchCredentials").mockResolvedValue([credential]);
      vi.spyOn(clientApi, "fetchEndpoints").mockResolvedValue([]);
    };

    it("offers another judge when only the round's judge route refuses", async () => {
      // Browser check 2026-10-08: the plan was refused before a judge could be picked.
      const user = userEvent.setup();
      stubJudgePicker();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockImplementation(
        async (_target, judge) => judge
          ? { kind: "ready", missingTaskCount: 2, requests: [{ idempotency_key: "with-judge" }], regrades: [] }
          : {
              kind: "refused",
              reason: "completing this round needs your own anthropic subscription credential for the judge; add one in Settings",
              judgeReplaceable: true,
            },
      );
      const submit = vi.spyOn(runGroupsApi, "submitRunGroupBody").mockResolvedValue(
        { groupId: "11111111-1111-4111-8111-111111111111" } as runGroupsApi.RunGroup,
      );
      await showRound(user, twoMissing());

      await user.click(await screen.findByRole("button", { name: "Complete this round (2 tasks)" }));
      const confirm = await screen.findByRole("group", { name: "Confirm round completion" });
      expect(
        within(confirm).getByText(/for the judge; add one in Settings, or choose another judge\.$/),
      ).toHaveAttribute("role", "alert");
      expect(within(confirm).getByRole("radio", { name: "Choose another judge" })).toBeChecked();
      expect(within(confirm).getByRole("button", { name: "Launch 2 tasks" })).toBeDisabled();
      await user.selectOptions(await screen.findByRole("combobox", { name: "judge" }), "codex");
      await user.selectOptions(
        await screen.findByRole("combobox", { name: /^judge model/ }),
        "gpt-5.6-sol",
      );
      const launch = screen.getByRole("button", { name: "Launch 2 tasks" });
      await waitFor(() => expect(launch).toBeEnabled());
      await user.click(launch);

      expect(submit).toHaveBeenCalledWith({ idempotency_key: "with-judge" });
    });

    it("closes the confirm sentence on an own credential while only the judge route refuses", /** No plan names a payer yet, so the sentence keeps its default. */ async () => {
      const user = userEvent.setup();
      stubJudgePicker();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
        kind: "refused",
        reason: "completing this round needs your own anthropic subscription credential for the judge; add one in Settings",
        judgeReplaceable: true,
      });
      await showRound(user, twoMissing());

      await user.click(await screen.findByRole("button", { name: "Complete this round (2 tasks)" }));

      expect(await screen.findByRole("group", { name: "Confirm round completion" })).toHaveTextContent(
        /with its model locked \([^)]+\) on your own credential\./,
      );
    });

    it("drops a chosen judge the server refuses at launch, so a retry asks anew", /** Review 1444: a judge key revoked in another tab refused every retry with the picker hidden. */ async () => {
      const user = userEvent.setup();
      stubJudgePicker();
      let revoked = false;
      const plan = vi.spyOn(datasetApi, "fetchRoundCompletion").mockImplementation(
        async (_target, judge) => judge && revoked
          ? { kind: "refused", reason: "the chosen judge credential is not one of your live credentials", judgeReplaceable: false }
          : { kind: "ready", missingTaskCount: 2, requests: [{ idempotency_key: judge ? "with-judge" : "round-judge" }], regrades: [] },
      );
      await showRound(user, twoMissing());

      await user.click(await screen.findByRole("button", { name: "Complete this round (2 tasks)" }));
      await user.click(await screen.findByRole("radio", { name: "Choose another judge" }));
      await user.selectOptions(await screen.findByRole("combobox", { name: "judge" }), "codex");
      await user.selectOptions(await screen.findByRole("combobox", { name: /^judge model/ }), "gpt-5.6-sol");
      await waitFor(() => expect(plan.mock.lastCall?.[1]).toEqual(expect.objectContaining({ credentialId: JUDGE_CREDENTIAL_ID })));
      revoked = true;
      await user.click(screen.getByRole("button", { name: "Launch 2 tasks" }));
      expect(await screen.findByText("the chosen judge credential is not one of your live credentials")).toHaveAttribute("role", "alert");
      await user.click(screen.getByRole("button", { name: "Complete this round (2 tasks)" }));

      await waitFor(() => expect(plan.mock.lastCall?.[1]).toBeNull());
      expect(await screen.findByRole("group", { name: "Confirm round completion" })).toBeInTheDocument();
    });

    it("re-plans under a chosen judge and regrades with the same judge", async () => {
      const user = userEvent.setup();
      stubJudgePicker();
      const plan = vi.spyOn(datasetApi, "fetchRoundCompletion").mockImplementation(
        async (_target, judge) => ({
          kind: "ready",
          missingTaskCount: 2,
          requests: [{ idempotency_key: judge ? "with-judge" : "round-judge" }],
          regrades: [{ taskId: FINISHED, trialId: FINISHED_TRIAL }],
        }),
      );
      const submit = vi.spyOn(runGroupsApi, "submitRunGroupBody").mockResolvedValue(
        { groupId: "11111111-1111-4111-8111-111111111111" } as runGroupsApi.RunGroup,
      );
      const regrade = vi.spyOn(trialStreamApi, "retryTrialGrading").mockResolvedValue("job");
      await showRound(user, twoMissing());

      await user.click(await screen.findByRole("button", { name: "Complete this round (2 tasks)" }));
      await user.click(await screen.findByRole("radio", { name: "Choose another judge" }));
      await user.selectOptions(await screen.findByRole("combobox", { name: "judge" }), "codex");
      await user.selectOptions(
        await screen.findByRole("combobox", { name: /^judge model/ }),
        "gpt-5.6-sol",
      );
      const chosen = {
        env: { REWARDKIT_JUDGE: "codex", REWARDKIT_MODEL: "gpt-5.6-sol" },
        credentialId: JUDGE_CREDENTIAL_ID,
      };
      await waitFor(() => {
        expect(plan).toHaveBeenLastCalledWith(
          {
            kind: "dataset",
            datasetId: APEX_AGENTS.id,
            configDigest: `sha256:${"c".repeat(64)}`,
            incompleteOffset: 0,
          },
          expect.objectContaining({ credentialId: JUDGE_CREDENTIAL_ID }),
          null,
          null,
        );
      });
      const judge = plan.mock.lastCall?.[1];
      expect(judge?.env).toMatchObject(chosen.env);
      await user.click(await screen.findByRole("button", { name: "Launch 2 tasks" }));

      expect(submit).toHaveBeenCalledWith({ idempotency_key: "with-judge" });
      expect(regrade).toHaveBeenCalledWith(FINISHED_TRIAL, {
        env: judge?.env,
        judgeCredentialId: JUDGE_CREDENTIAL_ID,
      });
    });

    it("shows why a round cannot be completed exactly and launches nothing", async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
        kind: "refused",
        reason: "completing this round needs your own openai subscription credential for the agent; add one in Settings",
        judgeReplaceable: false,
      });
      const submit = vi.spyOn(runGroupsApi, "submitRunGroupBody");
      await showRound(user);

      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));

      expect(await screen.findByRole("alert")).toHaveTextContent(
        "needs your own openai subscription credential",
      );
      expect(submit).not.toHaveBeenCalled();
    });
  });

  it("resets missing-task pagination when a new round replaces the same offset", async () => {
    const user = userEvent.setup();
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    const configuration = {
      digest: `sha256:${"b".repeat(64)}`,
      modelProvider: "anthropic",
      modelName: "claude-sonnet-5",
      modelQuantization: null,
      harness: "claude-code",
      harnessVersion: "2.1.266",
      reasoningEffort: "xhigh",
      agentOptions: {},
      credentialSource: "byo_oauth" as const,
      judges: [{
        backend: "claude-code",
        model: "claude-haiku-4-5-20251001",
        effort: "provider_default",
        modelQuantization: null,
        credentialSource: "byo_oauth" as const,
        credentialProvider: "anthropic",
        trialCount: 1,
      }],
    };
    const missingTask = {
      taskId: "d0be0102-a79e-4db0-aea4-c4017e65d3c7",
      name: "128-jr-1-f7f95d92",
      taskVersion: 1,
    };
    const progress = (
      roundNumber: number,
      missingTaskOffset: number,
      missingTasks: datasetApi.DatasetLeaderboardProgress["missingTasks"],
    ): datasetApi.DatasetLeaderboardProgress => ({
      configuration,
      contributors: [],
      roundNumber,
      coveredTaskCount: roundNumber === 1 ? 459 : 479,
      olderVersionTaskCount: 0,
      taskCount: 480,
      latestCompletedAt: "2026-09-23T10:00:00Z",
      missingTaskTotal: roundNumber === 1 ? 21 : 1,
      missingTaskLimit: 20,
      missingTaskOffset,
      missingTasks,
    });
    const page = (nearestIncompleteRound: datasetApi.DatasetLeaderboardProgress) => ({
      total: 0,
      limit: 500,
      offset: 0,
      taskCount: 480,
      items: [],
      incompleteRoundTotal: 1,
      incompleteRoundOffset: 0,
      nearestIncompleteRound,
    });
    const leaderboard = mockLeaderboard()
      .mockResolvedValueOnce(page(progress(1, 0, [missingTask])))
      .mockResolvedValueOnce(page(progress(2, 20, [])))
      .mockResolvedValue(page(progress(2, 0, [missingTask])));

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));
    await user.click(await screen.findByRole("button", { name: "Next missing tasks" }));

    await waitFor(() => {
      expect(leaderboard).toHaveBeenLastCalledWith(
        APEX_AGENTS.id,
        expect.any(AbortSignal),
        expect.objectContaining({ incompleteOffset: 0, missingOffset: 0 }),
      );
    });
  });

  it("clamps an emptied last missing-task page after progress refreshes", async () => {
    const user = userEvent.setup();
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    const configuration = {
      digest: `sha256:${"b".repeat(64)}`,
      modelProvider: "anthropic",
      modelName: "claude-sonnet-5",
      modelQuantization: null,
      harness: "claude-code",
      harnessVersion: "2.1.266",
      reasoningEffort: "xhigh",
      agentOptions: {},
      credentialSource: "byo_oauth" as const,
      judges: [{
        backend: "claude-code",
        model: "claude-haiku-4-5-20251001",
        effort: "provider_default",
        modelQuantization: null,
        credentialSource: "byo_oauth" as const,
        credentialProvider: "anthropic",
        trialCount: 1,
      }],
    };
    const missingTask = {
      taskId: "d0be0102-a79e-4db0-aea4-c4017e65d3c7",
      name: "128-jr-1-f7f95d92",
      taskVersion: 1,
    };
    const progress = (
      missingTaskTotal: number,
      missingTaskOffset: number,
      missingTasks: datasetApi.DatasetLeaderboardProgress["missingTasks"],
    ): datasetApi.DatasetLeaderboardProgress => ({
      configuration,
      contributors: [],
      roundNumber: 1,
      coveredTaskCount: 480 - missingTaskTotal,
      olderVersionTaskCount: 0,
      taskCount: 480,
      latestCompletedAt: "2026-09-23T10:00:00Z",
      missingTaskTotal,
      missingTaskLimit: 20,
      missingTaskOffset,
      missingTasks,
    });
    const page = (nearestIncompleteRound: datasetApi.DatasetLeaderboardProgress) => ({
      total: 0,
      limit: 500,
      offset: 0,
      taskCount: 480,
      items: [],
      incompleteRoundTotal: 1,
      incompleteRoundOffset: 0,
      nearestIncompleteRound,
    });
    const leaderboard = mockLeaderboard()
      .mockResolvedValueOnce(page(progress(21, 0, [missingTask])))
      .mockResolvedValueOnce(page(progress(20, 20, [])))
      .mockResolvedValue(page(progress(20, 0, [missingTask])));

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));
    await user.click(await screen.findByRole("button", { name: "Next missing tasks" }));

    await waitFor(() => {
      expect(leaderboard).toHaveBeenLastCalledWith(
        APEX_AGENTS.id,
        expect.any(AbortSignal),
        expect.objectContaining({ incompleteOffset: 0, missingOffset: 0 }),
      );
    });
  });

  it("shows the compatibility fallback when the leaderboard route is absent", async () => {
    const user = userEvent.setup();
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    mockLeaderboard().mockResolvedValue(undefined);

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));

    expect(await screen.findByText("Leaderboard unavailable.")).toBeInTheDocument();
  });

  it("gives an open leaderboard its card's whole row, and only that card", async () => {
    const user = userEvent.setup();
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS, AGENCY_BENCH));
    mockLeaderboard().mockResolvedValue(undefined);

    renderPage();
    const [apexCard, agencyCard] = await screen.findAllByRole("article");
    expect(apexCard).not.toHaveClass("lg:col-span-3");
    await user.click(within(apexCard).getByRole("button", { name: "Show leaderboard" }));

    expect(apexCard).toHaveClass("sm:col-span-2", "lg:col-span-3");
    expect(agencyCard).not.toHaveClass("lg:col-span-3");
    await user.click(within(apexCard).getByRole("button", { name: "Hide leaderboard" }));
    expect(apexCard).not.toHaveClass("lg:col-span-3");
  });

  it("shows a leaderboard request error inline", async () => {
    const user = userEvent.setup();
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    mockLeaderboard().mockRejectedValue(
      new Error("leaderboard failed"),
    );

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));

    expect(await screen.findAllByRole("alert")).toHaveLength(1);
    expect(screen.getByRole("alert")).toHaveTextContent("leaderboard failed");
  });

  it("uses the server total instead of the number of loaded cards", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue({
      items: [APEX_AGENTS],
      total: 73,
    });

    renderPage();

    expect(await screen.findByText("73 benchmarks")).toBeInTheDocument();
    expect(screen.queryByText("1 benchmark")).not.toBeInTheDocument();
  });

  it("shows the server total and makes the final publication reachable", async () => {
    const items = Array.from({ length: 73 }, (_, index) => ({
      ...APEX_AGENTS,
      id: `dataset-${index.toString().padStart(2, "0")}`,
      name: `benchmark-${index.toString().padStart(2, "0")}`,
    }));
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue({ items, total: 73 });

    renderPage();

    expect(await screen.findByText("73 benchmarks")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Benchmark 72" })).toBeInTheDocument();
  });

  it("renders the server-provided activity and publication order", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      APEX_AGENTS,
      {
        ...AGENCY_BENCH,
        id: "8d3b6c4e-6c3f-6c1f-ab4d-4b2b2d8fbc33",
        name: "zebra-suite",
        scoredRunCount: 8,
      },
      AGENCY_BENCH,
    ));

    renderPage();
    await screen.findByText("Zebra Suite");

    const headings = screen.getAllByRole("heading", { level: 2 });
    expect(headings.map((heading) => heading.textContent)).toEqual([
      "Apex Agents",
      "Zebra Suite",
      "Agency Bench",
    ]);
    expect(
      screen.queryByRole("combobox", { name: "Sort benchmarks" }),
    ).not.toBeInTheDocument();
  });

  it("links each card straight to its own detail page, no sector query", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));

    renderPage();

    // The Library | Community switch links too; the card is the link that names its benchmark.
    expect(await screen.findByRole("link", { name: /Apex Agents/ })).toHaveAttribute(
      "href",
      "/benchmarks/6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
    );
    expect(screen.getByRole("link", { name: "Community" })).toHaveAttribute("href", "/benchmarks/custom");
  });

  it("never doubles the org prefix when name already carries it", async () => {
    // Live wire shape (`GET /datasets`, verified): `org` and `name` both
    // qualify the same benchmark — org: "gair", name: "gair/agencybench" —
    // so the slug line must show `name` as-is, not `${org}/${name}`.
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      {
        id: "3610d952-ff91-4008-8d96-d6517423aee7",
        org: "gair",
        name: "gair/agencybench",
        version: "1.0.0",
        taskCount: 14,
        scoredRunCount: 0,
        licenseExpression: "UNKNOWN",
        sourceRevision: "a45098c",
        description: "Agency benchmark.",
        sourcePublishedAt: null,
        derived: false,
      },
    ));

    renderPage();

    expect(await screen.findByText("AgencyBench")).toBeInTheDocument();
    expect(screen.getByText("gair/agencybench · v1.0.0")).toBeInTheDocument();
    expect(screen.queryByText("gair/gair/agencybench")).not.toBeInTheDocument();
  });

  it("never uses Lite as the AgencyBench card title", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      { ...AGENCY_BENCH, org: "gair", name: "lite" },
    ));

    renderPage();

    expect(await screen.findByText("AgencyBench")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Lite" })).not.toBeInTheDocument();
  });

  it("keeps the benchmark family in qualified lite-edition titles", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      {
        ...APEX_AGENTS,
        org: "aa-briefcase",
        name: "aa-briefcase/lite",
      },
    ));

    renderPage();

    expect(await screen.findByText("AA Briefcase Lite")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Lite" })).not.toBeInTheDocument();
  });

  it("shows the publication date immediately above the description", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      APEX_AGENTS,
      AGENCY_BENCH,
    ));

    renderPage();

    const description = await screen.findByText(
      "Long-horizon tasks for autonomous workplace agents.",
    );
    // 21:09 UTC is Jun 18 in New York and already Jun 19 in Tokyo.
    expect(publishedLine("2026-06-18T21:09:53Z", "America/New_York")).toBe("Published Jun 18, 2026");
    expect(publishedLine("2026-06-18T21:09:53Z", "Asia/Tokyo")).toBe("Published Jun 19, 2026");
    const tasksPublished = publishedLine("2026-06-18T21:09:53Z");
    const agencyPublished = publishedLine("2026-01-19T10:43:31Z");
    expect(screen.getByText(tasksPublished)).toBeInTheDocument();
    expect(
      screen.getByText(tasksPublished).compareDocumentPosition(description) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    const agencyDescription = screen.getByText(
      "Backend, code, MCP, and research agency tasks.",
    );
    expect(screen.getByText(agencyPublished)).toBeInTheDocument();
    expect(
      screen
        .getByText(agencyPublished)
        .compareDocumentPosition(agencyDescription) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("names the gap when the benchmark row is derived from the task index", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(DERIVED));

    renderPage();

    expect(await screen.findByText("GET /datasets")).toBeInTheDocument();
    expect(screen.getByText("derived")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Show leaderboard" })).not.toBeInTheDocument();
  });

  it("keeps cached benchmark cards visible after a refresh failure and allows recovery", async () => {
    const user = userEvent.setup();
    const read = vi.spyOn(datasetApi, "fetchDatasets")
      .mockResolvedValueOnce(collection(APEX_AGENTS))
      .mockRejectedValueOnce(new Error("Benchmark refresh unavailable"))
      .mockResolvedValue(collection(APEX_AGENTS, AGENCY_BENCH));
    const { client } = renderPage();
    expect(await screen.findByRole("heading", { name: "Apex Agents" })).toBeInTheDocument();
    await act(async () => { await client.refetchQueries({ queryKey: ["datasets"] }); });
    expect(await screen.findByRole("alert")).toHaveTextContent("Benchmark refresh unavailable Showing saved results.");
    expect(screen.getByRole("heading", { name: "Apex Agents" })).toBeInTheDocument();
    expect(screen.getByText("1 benchmarks")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Refresh now" }));
    expect(await screen.findByRole("heading", { name: "Agency Bench" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByText("2 benchmarks")).toBeInTheDocument();
    expect(read).toHaveBeenCalledTimes(3);
  });

  it("reports a failure as an alert rather than an empty index", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockRejectedValue(
      new Error("Dataset request failed with HTTP 503"),
    );

    renderPage();

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Dataset request failed with HTTP 503",
    );
    expect(screen.queryByRole("heading", { level: 2 })).not.toBeInTheDocument();
  });

  it("says nothing is visible rather than rendering an empty grid", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection());

    renderPage();

    expect(
      await screen.findByText("No published benchmarks are visible."),
    ).toBeInTheDocument();
  });
});

it("sends its page_load once the library is on screen, and not before", async () => {
  vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
  visitFresh("/benchmarks");
  renderPage();
  expect(loads()).toEqual([]);
  await screen.findByRole("heading", { level: 2, name: "Apex Agents" });
  await waitFor(() => expect(loads()).toMatchObject([{ path: "/benchmarks", view: null }]));
});

/** How each row of the shared mark table puts the library in its state. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "rows cached with a retained access failure": async () => {
    vi.spyOn(datasetApi, "fetchDatasets")
      .mockResolvedValueOnce(collection(APEX_AGENTS))
      .mockRejectedValue(Object.assign(new Error("Not allowed"), { status: 403 }));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    await openWithRetainedFailure({
      ui: <QueryClientProvider client={client}><BenchmarksPage /></QueryClientProvider>,
      client,
      key: ["datasets"],
      url: "/benchmarks",
      loaded: () => screen.findByRole("heading", { level: 2, name: "Apex Agents" }),
      failed: () => screen.findByRole("alert"),
    });
  },
  "rows cached with a retained ordinary failure": async () => {
    vi.spyOn(datasetApi, "fetchDatasets")
      .mockResolvedValueOnce(collection(APEX_AGENTS))
      .mockRejectedValue(Object.assign(new Error("Server error"), { status: 500 }));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    await openWithRetainedFailure({
      ui: <QueryClientProvider client={client}><BenchmarksPage /></QueryClientProvider>,
      client,
      key: ["datasets"],
      url: "/benchmarks",
      loaded: () => screen.findByRole("heading", { level: 2, name: "Apex Agents" }),
      failed: () => screen.findByRole("alert"),
    });
  },
  "rows with no failure": async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    renderPage();
    await screen.findByRole("heading", { level: 2, name: "Apex Agents" });
  },
};

it("has an arrangement for every benchmarks-index row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("benchmarks-index").map((row) => row.state).sort());
});

it.each(markCases("benchmarks-index"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh("/benchmarks");
  await MARK_STATES[state]();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});
