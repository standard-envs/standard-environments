import { QueryClient, QueryClientProvider, defaultScheduler, notifyManager } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";

import type { DatasetSummary } from "@/data/dataset-client";
import type { Credential } from "@/contracts";
import * as analysesApi from "@/data/analyses-client";
import * as clientApi from "@/data/client";
import type { JudgeSourceCatalog } from "@/data/client";
import { buttonVariants } from "@/components/ui/button";
import { BUILDING_PAGE } from "@/data/custom-benchmark-leaderboard";
import * as datasetApi from "@/data/dataset-client";
import * as modelGroupsApi from "@/data/leaderboard-model-groups";
import { GROUP_OWNERS } from "@/data/leaderboard-group-owners";
import * as runGroupsApi from "@/data/run-groups-client";
import * as runsApi from "@/data/runs-client";
import * as trialStreamApi from "@/data/trial-stream";
import * as identityStore from "@/lib/identity-store";
import { IdentityProvider } from "@/lib/identity";
import { emitChange, FakeSource, installFakeEventSource, LiveQueryProvider, streamSubjects } from "@/lib/live-events.test-support";
import { ZeroReadProvider, zeroPackage } from "@/lib/zero-reads";
import { connectTo, listenerOf, resetSync, sync, syncJwt, zeroModule } from "@/lib/zero-reads.test-support";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { openWithRetainedFailure } from "@/test/retained-failure";

import { BenchmarkLeaderboard } from "./benchmark-leaderboard";

vi.mock("../../../services/zero/src/schema", async () => (await import("@/lib/zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../../services/zero/src/queries")>()),
  ...(await import("@/lib/zero-reads.test-support")).queriesModule,
}));

/** The classes the shared small button carries, so a clickable without them reads as text. */
const BUTTON_CLASSES = buttonVariants({ size: "sm" }).split(" ");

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

/** Render one benchmark's leaderboard with an inspectable query client. */
function renderLeaderboard() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  /** Gives the rendered leaderboard the test's query client. */
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { ...render(<BenchmarkLeaderboard datasetId={APEX_AGENTS.id} />, { wrapper: Wrapper }), client };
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

beforeEach(() => {
  vi.spyOn(modelGroupsApi, "fetchModelGroupDefault").mockResolvedValue({ audience: null, settings_ids: {} });
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  vi.restoreAllMocks();
  resetSync();
  localStorage.clear();
});

describe("BenchmarkLeaderboard", () => {
  it("lets lab viewers save their own dataset model groups while public setup stays read-only", /** Verify the dataset audience contract through the real leaderboard. */ async () => {
    const user = userEvent.setup();
    identityStore.setIdentity(identityStore.PRESETS.lab);
    localStorage.setItem(`ge.leaderboard-grouping:${identityStore.PRESETS.lab.userId}:dataset:${APEX_AGENTS.id}`, JSON.stringify({ mode: "models", opening: JSON.stringify([null, null]) }));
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

    renderLeaderboard();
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

  it("shows only the aggregate leaderboard rows, with the closest incomplete round beside them", async () => {
    vi.stubGlobal("innerWidth", 240);
    onTestFinished(() => { vi.unstubAllGlobals(); });
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      return { left: 220, top: 10, bottom: 20, height: this.tagName === "THEAD" ? 30 : 60 } as DOMRect;
    });
    const user = userEvent.setup();
    vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
      plugin: "run-analysis",
      version: "0.3.0",
      targets: ["round", "run_group", "jobs"],
      refusal: null,
    });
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

    renderLeaderboard();

    expect(await screen.findByRole("table", { name: "Benchmark leaderboard" })).toBeInTheDocument();
    const table = screen.getByRole("table", { name: "Benchmark leaderboard" });
    await user.click(screen.getByText("Columns", { selector: "summary" }));
    await user.click(screen.getByRole("checkbox", { name: "Judge" }));
    expect(within(table).queryByRole("columnheader", { name: "Judge" })).not.toBeInTheDocument();
    expect(within(table).queryByText("gpt-5.2")).not.toBeInTheDocument();
    expect(within(table).getByText("0.730")).toBeInTheDocument();
    await user.click(screen.getByRole("checkbox", { name: "Judge" }));
    expect(within(table).getByRole("columnheader", { name: "Judge" })).toBeInTheDocument();
    expect(within(table).getByText("gpt-5.2").parentElement).toHaveAttribute("aria-label", "codex/gpt-5.2 · high (480)");
    expect(within(table).getByText("gpt-5.2").parentElement).not.toHaveAttribute("title");
    await user.click(within(table).getByText("gpt-5.2"));
    expect(screen.getByRole("tooltip")).toHaveTextContent("codex/gpt-5.2 · high (480)");
    expect(table).not.toContainElement(screen.getByRole("tooltip"));
    expect(screen.getByRole("tooltip")).toHaveStyle({ left: "0px", maxWidth: "240px" });
    expect(screen.getByRole("tooltip")).toHaveClass("break-words");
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
        "gpt-5.5 · fp8 · temperature 0.7 · cache_type_kv q4_0 · llama_extra_args sha256:9dc40f1f0d99",
      ),
    ).toBeInTheDocument();
    expect(
      await screen.findByText(
        /^claude-sonnet-5 · context_length 128000 · temperature 0\.6 · cache_type_kv q8_0 · claude-code 2\.1\.266/,
      ),
    ).toBeInTheDocument();
    expect(within(table).getByText("gpt-5.2")).toBeInTheDocument();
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
    expect(within(table).getByText("Ada")).toBeInTheDocument();
    expect(within(table).queryByText("Ada · 480")).not.toBeInTheDocument();
    const analysis = screen.getByRole("link", { name: "View analysis" });
    expect(analysis).toHaveAttribute("href", "/benchmarks/analyses/8b0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10");
    expect(analysis).toHaveClass(...BUTTON_CLASSES);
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
    const basis = "Frozen catalog token rates (observed 2026-10-01); context tiers and non-token fees excluded";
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

    renderLeaderboard();
    const table = await screen.findByRole("table", { name: "Benchmark leaderboard" });
    const costCell = within(table).getByText("$209.5700 · 480/480");
    expect(costCell).toHaveAttribute("title", basis);
    expect(within(table).queryByText(/estimated/)).not.toBeInTheDocument();
  });

  it("keeps completed scores when progress fails and retries only round progress", async () => {
    const user = userEvent.setup();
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

    renderLeaderboard();
    const retry = await screen.findByRole("button", { name: "Retry progress" });
    expect(retry).toHaveClass(...BUTTON_CLASSES);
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
    installFakeEventSource();
    onTestFinished(() => { vi.unstubAllGlobals(); });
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
    render(<LiveQueryProvider client={client}><BenchmarkLeaderboard datasetId={APEX_AGENTS.id} /></LiveQueryProvider>);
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
    render(<LiveQueryProvider client={client}><BenchmarkLeaderboard datasetId={APEX_AGENTS.id} /></LiveQueryProvider>);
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

  it("clears a shared filter while Library Standard is building", async () => {
    window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS.id}?view=leaderboard&kind=team`);
    onTestFinished(() => window.history.replaceState(null, "", "/"));
    const snapshot = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockImplementation(async (_id, _signal, filters) =>
      settledBoard({ building: filters?.competitor_kind === "team" }));
    vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(settledBoard());
    renderLeaderboard();

    expect(await screen.findByText(BUILDING_PAGE)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(await screen.findByText("No completed benchmark rounds yet.")).toBeVisible();
    expect(snapshot.mock.lastCall?.[2]).toBeUndefined();
  });

  it("clears a grouping-only link while Library Standard is building without workflow metadata", async () => {
    window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS.id}?view=leaderboard&group_by=role`);
    onTestFinished(() => window.history.replaceState(null, "", "/"));
    vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(settledBoard({ building: true }));
    renderLeaderboard();

    expect(await screen.findByText(BUILDING_PAGE)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Clear grouping" }));
    expect(window.location.search).toBe("?view=leaderboard");
    expect(screen.getByText(BUILDING_PAGE)).toBeVisible();
  });

  it.each([
    { button: "Next incomplete round", incompleteOffset: 1, missingOffset: 0 },
    { button: "Next missing tasks", incompleteOffset: 0, missingOffset: 20 },
  ])("keeps the failed page selected after $button and retries that page", async ({ button, incompleteOffset, missingOffset }) => {
    const user = userEvent.setup();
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

    renderLeaderboard();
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

    renderLeaderboard();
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
    /** The progress of round 1 with 236 of 240 tasks covered and four still missing. */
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
    /** Opens the leaderboard with *progress* as its nearest incomplete round. */
    const showRound = async (
      progress: datasetApi.DatasetLeaderboardProgress = completionProgress(),
    ) => {
      const read = mockLeaderboard();
      read.mockResolvedValue({
        total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
        incompleteRoundTotal: 1, incompleteRoundOffset: 0,
        nearestIncompleteRound: progress,
      });
      const { client } = renderLeaderboard();
      return { read, client };
    };
    // Review finding (file length) shown invalid: length alone is not a defect here, so the
    // held-round tests stay beside the other BenchmarkLeaderboard tests for the component they cover.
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
      await showRound();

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
      await showRound({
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
      await showRound();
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
      await showRound();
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
      await showRound();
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
      await showRound();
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
      await showRound();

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
      const page = await showRound(keyedProgress(1, 236));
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
      const page = await showRound(keyedProgress(1, 236));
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
      const page = await showRound(keyedProgress(1, 236));
      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));
      await screen.findByRole("group", { name: "Confirm round completion" });

      roundOneAt = 1;
      await reorderingWake(page, 236);
      await user.click(screen.getByRole("button", { name: "Launch 4 tasks" }));

      const round = screen.getByRole("region", { name: "Incomplete benchmark round" });
      expect(await within(round).findByRole("status")).toHaveTextContent("Launched 4 re-runs for this round.");
      expect(plan).toHaveBeenLastCalledWith(expect.objectContaining({ incompleteOffset: 1 }), null, null, null);
    });

    it("keeps a launching Library round through shared filter navigation", async () => {
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
        kind: "ready", missingTaskCount: 4, regrades: [], requests: [{ idempotency_key: "complete-round:filter", selection: { mode: "subset", task_ids: ["t1", "t2", "t3", "t4"] } }],
      });
      const result = Promise.withResolvers<runGroupsApi.RunGroup>();
      const submit = vi.spyOn(runGroupsApi, "submitRunGroupBody").mockReturnValue(result.promise);
      const workflows: datasetApi.DatasetLeaderboardPage["workflows"] = {
        modes: ["team", "mixed", "single"], roles: [], label_keys: [], steps: [], counts: { single: 1, team: 1 },
      };
      const groupId = "11111111-1111-4111-8111-111111111111";
      const first = keyedProgress(1, 236);
      vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(settledBoard({ workflows }));
      const progress = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockImplementation(async (_id, _signal, query) =>
        settledBoard({ incompleteRoundTotal: 1, nearestIncompleteRound: query?.filters?.competitor_kind === "team" ? keyedProgress(2, 238) : first }));
      onTestFinished(() => window.history.replaceState(null, "", "/"));
      renderLeaderboard();

      fireEvent.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));
      fireEvent.click(await screen.findByRole("button", { name: "Launch 4 tasks" }));
      await waitFor(() => expect(submit).toHaveBeenCalledTimes(1), { timeout: 400 });
      act(() => {
        window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS.id}?view=leaderboard&kind=team`);
        window.dispatchEvent(new PopStateEvent("popstate"));
      });
      await act(async () => result.resolve({ groupId } as runGroupsApi.RunGroup));

      expect(await screen.findByRole("link", { name: "Open run group" }, { timeout: 400 })).toHaveAttribute("href", `/benchmarks/${APEX_AGENTS.id}?view=runs&group=${groupId}`);
      expect(progress.mock.lastCall?.[2]?.filters).toBeUndefined();
      fireEvent.click(screen.getByRole("button", { name: "Done" }));
      expect(await screen.findByRole("button", { name: "Complete this round (2 tasks)" })).toBeVisible();
      expect(progress.mock.lastCall?.[2]?.filters?.competitor_kind).toBe("team");
    });

    it("pages a held round's missing tasks after a wake moves it", async () => {
      const user = userEvent.setup();
      vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue(subsetPlan("complete-round:paged"));
      const page = await showRound(keyedProgress(1, 216));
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
      const page = await showRound(keyedProgress(1, 216));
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
      const page = await showRound(keyedProgress(1, 236));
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
      const page = await showRound(keyedProgress(1, 236));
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
      const page = await showRound(keyedProgress(1, 236));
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
      const page = await showRound(keyedProgress(1, 236));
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
      const { client } = renderLeaderboard();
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
      const { client } = renderLeaderboard();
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
      const { client } = renderLeaderboard();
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
      const { client } = renderLeaderboard();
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
      // Two incomplete rounds; each read answers the round at the place it asks for.
      mockLeaderboard().mockImplementation(async (_id, _signal, query) => {
        const offset = query?.incompleteOffset ?? 0;
        return {
          total: 0, limit: 500, offset: 0, taskCount: 240, items: [],
          incompleteRoundTotal: 2, incompleteRoundOffset: offset,
          nearestIncompleteRound: offset === 0 ? keyedProgress(1, 236) : keyedProgress(2, 230),
        };
      });
      renderLeaderboard();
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
      await showRound();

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
      await showRound();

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
      await showRound();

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
      await showRound();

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
    /** The completion progress with two tasks still missing from the round. */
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
      await showRound(twoMissing());

      await user.click(await screen.findByRole("button", { name: "Complete this round (2 tasks)" }));
      const tasks = await screen.findByRole("list", { name: "Tasks to complete" });
      const items = within(tasks).getAllByRole("listitem");
      expect(items.map((item) => item.textContent)).toEqual([
        "regradecodebase-navigation",
        "re-rungh-issue-triage",
      ]);
      expect(screen.getByRole("group", { name: "Confirm round completion" })).toHaveTextContent(
        "model · lockedgpt-6.1-sol · codex 0.159.2 · high · byo_oauth",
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
      await showRound();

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
      await showRound(twoMissing());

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
      await showRound(twoMissing());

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
      await showRound(twoMissing());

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
      await showRound(twoMissing());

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
      await showRound(twoMissing());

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
      await showRound();

      await user.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));

      expect(await screen.findByRole("alert")).toHaveTextContent(
        "needs your own openai subscription credential",
      );
      expect(submit).not.toHaveBeenCalled();
    });
  });

  it("resets missing-task pagination when a new round replaces the same offset", async () => {
    const user = userEvent.setup();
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
    /** The progress of round *roundNumber* over 480 tasks, listing *missingTasks* from *missingTaskOffset*. */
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
    /** A leaderboard page with no rows whose nearest incomplete round is *nearestIncompleteRound*. */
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

    renderLeaderboard();
    await user.click(await screen.findByRole("button", { name: "Next missing tasks" }));

    await waitFor(() => {
      expect(leaderboard).toHaveBeenLastCalledWith(
        APEX_AGENTS.id,
        expect.any(AbortSignal),
        expect.objectContaining({ incompleteOffset: 0, missingOffset: 0 }),
      );
    });
  });

  it("resets missing-task pagination when another pool's round has the same digest and number (STA-290)", async () => {
    const user = userEvent.setup();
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
    /** Round 1 of *pool* over 480 tasks with 21 missing, listing *missingTasks* from *missingTaskOffset*. */
    const progress = (
      pool: string,
      missingTaskOffset: number,
      missingTasks: datasetApi.DatasetLeaderboardProgress["missingTasks"],
    ): datasetApi.DatasetLeaderboardProgress => ({
      configuration,
      contributors: [],
      roundNumber: 1,
      coveredTaskCount: 459,
      olderVersionTaskCount: 0,
      taskCount: 480,
      latestCompletedAt: "2026-09-23T10:00:00Z",
      missingTaskTotal: 21,
      missingTaskLimit: 20,
      missingTaskOffset,
      missingTasks,
      roundKey: { config_digest: configuration.digest, round_pool: pool, round_number: 1 },
    });
    /** A leaderboard page with no rows whose nearest incomplete round is *nearestIncompleteRound*. */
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
      .mockResolvedValueOnce(page(progress("community", 0, [missingTask])))
      .mockResolvedValueOnce(page(progress("lab", 20, [])))
      .mockResolvedValue(page(progress("lab", 0, [missingTask])));

    renderLeaderboard();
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
    /** The progress of round 1 over 480 tasks with *missingTaskTotal* missing, listing *missingTasks* from *missingTaskOffset*. */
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
    /** A leaderboard page with no rows whose nearest incomplete round is *nearestIncompleteRound*. */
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

    renderLeaderboard();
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
    mockLeaderboard().mockResolvedValue(undefined);

    renderLeaderboard();

    expect(await screen.findByText("Leaderboard unavailable.")).toBeInTheDocument();
  });

  it("shows a leaderboard request error inline", async () => {
    mockLeaderboard().mockRejectedValue(
      new Error("leaderboard failed"),
    );

    renderLeaderboard();

    expect(await screen.findAllByRole("alert")).toHaveLength(1);
    expect(screen.getByRole("alert")).toHaveTextContent("leaderboard failed");
  });

  it("offers Try again when the first read fails, and shows the board once a retry answers", async () => {
    const user = userEvent.setup();
    mockLeaderboard().mockRejectedValueOnce(new Error("leaderboard failed")).mockResolvedValue(settledBoard());

    renderLeaderboard();

    expect(await screen.findByRole("alert")).toHaveTextContent("leaderboard failed");
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("No completed benchmark rounds yet.")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});

/** A settled page of completed rounds, empty unless *over* says otherwise. */
function settledBoard(over: Partial<datasetApi.DatasetLeaderboardPage> = {}): datasetApi.DatasetLeaderboardPage {
  return {
    total: 0, limit: 500, offset: 0, taskCount: 480, items: [],
    incompleteRoundTotal: 0, incompleteRoundOffset: 0, nearestIncompleteRound: null, ...over,
  };
}

/** Open the leaderboard with its board cached and the reread failing with *status*, as a fresh page view. */
async function openRetained(status: number, message: string): Promise<void> {
  mockLeaderboard().mockResolvedValueOnce(settledBoard()).mockRejectedValue(Object.assign(new Error(message), { status }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await openWithRetainedFailure({
    ui: <QueryClientProvider client={client}><BenchmarkLeaderboard datasetId={APEX_AGENTS.id} /></QueryClientProvider>,
    client,
    key: ["datasets"],
    url: `/benchmarks/${APEX_AGENTS.id}?view=leaderboard`,
    loaded: () => screen.findByText("No completed benchmark rounds yet."),
    failed: () => screen.findByRole("alert"),
  });
}

/** How each row of the mark table is arranged: the completed-rounds read answers as the row names. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "leaderboard pending": async () => {
    mockLeaderboard().mockReturnValue(new Promise(() => undefined));
    renderLeaderboard();
    await screen.findByText("Loading leaderboard…");
  },
  "leaderboard read failed": async () => {
    mockLeaderboard().mockRejectedValue(new Error("leaderboard failed"));
    renderLeaderboard();
    await screen.findByRole("alert");
  },
  "leaderboard building": async () => {
    mockLeaderboard().mockResolvedValue(settledBoard({ building: true }));
    renderLeaderboard();
    await screen.findByText(BUILDING_PAGE);
  },
  "leaderboard read": async () => {
    mockLeaderboard().mockResolvedValue(settledBoard());
    renderLeaderboard();
    await screen.findByText("No completed benchmark rounds yet.");
  },
  "leaderboard cached with a retained access failure": () => openRetained(403, "Not allowed"),
  "leaderboard cached with a retained ordinary failure": () => openRetained(500, "Server error"),
};

it("has an arrangement for every benchmark-leaderboard row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("benchmark-leaderboard").map((row) => row.state).sort());
});

it.each(markCases("benchmark-leaderboard"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh(`/benchmarks/${APEX_AGENTS.id}?view=leaderboard`);
  await MARK_STATES[state]!();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});

describe("BenchmarkLeaderboard Zero reads", () => {
  const ROUND_KEY_A = { config_digest: `sha256:${"a".repeat(64)}`, round_pool: "community", round_number: 1 };
  const ROUND_KEY_B = { config_digest: `sha256:${"b".repeat(64)}`, round_pool: "community", round_number: 1 };
  const JUDGE = { backend: "openai", model: "gpt-5", effort: "high", model_quantization: null, trial_count: 4 };

  /** Build a wire-shaped Zero completed row. */
  function zeroCompleted(modelName: string, roundNumber = 1) {
    return {
      rowId: `c-${modelName}-${roundNumber}`,
      roundId: null,
      completedRound: null,
      publicRow: {
        configuration: {
          digest: `sha256:${"a".repeat(64)}`, model_provider: "openai", model_name: modelName,
          model_quantization: null, model_parameters: null, model_load_settings: null,
          harness: "codex", harness_version: "0.100.0", reasoning_effort: "high", effective_reasoning_effort: "high",
          agent_options: {}, judges: [JUDGE],
        },
        contributor_shares: [{ user_id: "user-1", attributed: true, task_count: 4 }],
        round_number: roundNumber, score: 0.8, completed_at: "2026-12-01T01:30:00Z", task_count: 4,
        retained_metrics: null, cost_usd: 0.4, cost_covered_tasks: 4, runtime_seconds: 12, runtime_covered_tasks: 4,
        attempt_count: 4, imported_task_count: 0, older_version_task_count: 0,
      },
    };
  }

  /** Build a wire-shaped Zero incomplete row with missing ordinals. */
  function zeroIncomplete(rowId: string, roundKey: typeof ROUND_KEY_A, covered: number, missingOrdinals: number[]) {
    return {
      rowId,
      missingOrdinals,
      publicRow: {
        configuration: {
          digest: roundKey.config_digest, model_provider: "openai", model_name: "gpt-5",
          model_quantization: null, model_parameters: null, model_load_settings: null,
          harness: "codex", harness_version: "0.159.2", reasoning_effort: "high", effective_reasoning_effort: "high",
          agent_options: {}, credential_source: "byo_api_key",
          judges: [{ ...JUDGE, trial_count: covered, credential_source: null, credential_provider: null }],
        },
        contributor_shares: [{ user_id: null, attributed: false, task_count: covered }],
        round_number: roundKey.round_number, round_key: roundKey,
        covered_task_count: covered, older_version_task_count: 0, task_count: 240,
        latest_completed_at: "2026-12-01T01:30:00Z", score_so_far: 0.75,
      },
    };
  }

  /** Build a Zero canonical member row for `membersByOrdinals`. */
  function zeroMember(ordinal: number) {
    return {
      ordinal,
      taskId: `22222222-2222-4222-8222-${String(ordinal).padStart(12, "0")}`,
      org: "bench",
      name: `task-${ordinal}`,
      version: 1,
    };
  }

  /** Mount `BenchmarkLeaderboard` with real Zero and live providers enabled. */
  function renderWithZero() {
    installFakeEventSource();
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
    sync.userId = "dev-contributor";
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("viewer", "dev-contributor"), permissions_generation: 4 })));
    vi.spyOn(zeroPackage, "load").mockResolvedValue(zeroModule as unknown as Awaited<ReturnType<typeof zeroPackage.load>>);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    return {
      client,
      ...render(
        <LiveQueryProvider client={client}>
          <IdentityProvider initialIdentity={{ userId: "dev-contributor", role: "contributor", displayName: "Dev", canReview: false, email: "dev@example.test" }}>
            <ZeroReadProvider>
              <BenchmarkLeaderboard datasetId={APEX_AGENTS.id} />
            </ZeroReadProvider>
          </IdentityProvider>
        </LiveQueryProvider>,
      ),
    };
  }

  /** Current Zero listener for `datasets.rounds` on `APEX_AGENTS`. */
  const boardListener = () => listenerOf({ rounds: { datasetId: APEX_AGENTS.id } });
  /** Current Zero listener for `canonicalBenchmarks.membersByOrdinals` on `APEX_AGENTS`. */
  const membersListener = (ordinals: number[]) => listenerOf({ membersByOrdinals: { datasetId: APEX_AGENTS.id, ordinals } });
  /** Current Zero listener for `people.names`. */
  const namesListener = (userIds: string[]) => listenerOf({ userIds });

  it("activates declared team and multi-step workflows on an empty Zero board without inventing steps", async () => {
    vi.spyOn(GROUP_OWNERS.dataset, "summary").mockResolvedValue({ archived: false, groups: [], workflows: {
      modes: ["team", "multi_step"], roles: [], label_keys: [], steps: [], counts: { single: 0, team: 0, unresolved: 0 },
    } });
    renderWithZero();
    await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: APEX_AGENTS.id } }))).toBe(true));
    act(() => boardListener()({ datasetId: APEX_AGENTS.id, published: true, publicRows: true, storedAt: 1_790_000_000_000,
      taskCount: 12, completeRoundCount: 0, scoresUpdating: false, scoresStale: false, completedRows: [], incompleteRows: [] }, "complete"));
    expect(await screen.findByText("No completed benchmark rounds yet.")).toBeInTheDocument();
    const workflow = await screen.findByRole("region", { name: "Workflow leaderboard" }, { timeout: 300 });
    expect(workflow).toHaveTextContent("Team leaderboard");
    expect(workflow).toHaveTextContent("Multi-step");
    expect(within(workflow).queryByLabelText("Step")).not.toBeInTheDocument();
  });

  it("shows a completed Library team's stored rank and roster", async () => {
    vi.spyOn(GROUP_OWNERS.dataset, "summary").mockResolvedValue({ archived: false, groups: [] });
    renderWithZero();
    await waitFor(() => expect(sync.views.some((view) => JSON.stringify(view.query) === JSON.stringify({ rounds: { datasetId: APEX_AGENTS.id } }))).toBe(true));
    const row = zeroCompleted("gpt-5");
    const team = { label: "Builder and reviewer", launcher: "package", seats: [{ name: "builder-01", role: "builder" }] };
    act(() => boardListener()({
      datasetId: APEX_AGENTS.id, published: true, publicRows: true, storedAt: 1_790_000_000_000,
      taskCount: 4, completeRoundCount: 1, scoresUpdating: false, scoresStale: false, incompleteRows: [],
      completedRows: [{ ...row, rank: 7, publicRow: { ...row.publicRow, competitor_kind: "team", team, workflow_enriched: true } }],
    }, "complete"));

    const table = await screen.findByRole("table", { name: "Benchmark leaderboard" });
    expect(within(table).getByRole("columnheader", { name: "Rank" })).toBeVisible();
    expect(within(within(table).getByRole("row", { name: /Builder and reviewer/ })).getByRole("cell", { name: "7" })).toBeVisible();
    fireEvent.click(within(table).getByRole("button", { name: /member.*Builder and reviewer/ }));
    expect(within(screen.getByRole("table", { name: "Builder and reviewer roster" })).getByText("builder-01")).toBeVisible();
  });

  it("fits four direct rows across the grouped Library table bodies", async () => {
    window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS.id}?view=leaderboard&group_by=role`);
    onTestFinished(() => window.history.replaceState(null, "", "/"));
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({ height: 20 } as DOMRect);
    vi.spyOn(GROUP_OWNERS.dataset, "summary").mockResolvedValue({ archived: false, groups: [] });
    renderWithZero();
    await waitFor(() => expect(sync.views.some((view) => JSON.stringify(view.query) === JSON.stringify({ rounds: { datasetId: APEX_AGENTS.id } }))).toBe(true));
    const rows = ["builder", "reviewer", "reviewer", "reviewer"].map((role, index) => {
      const row = zeroCompleted("gpt-5", index + 1);
      const team = { label: `Team ${index + 1}`, launcher: "package", seats: [{ name: `${role}-01`, role }] };
      return { ...row, rank: index + 1, publicRow: { ...row.publicRow, competitor_kind: "team", team, workflow_enriched: true } };
    });
    act(() => boardListener()({
      datasetId: APEX_AGENTS.id, published: true, publicRows: true, storedAt: 1_790_000_000_000,
      taskCount: 4, completeRoundCount: rows.length, scoresUpdating: false, scoresStale: false, incompleteRows: [], completedRows: rows,
    }, "complete"));

    const table = await screen.findByRole("table", { name: "Benchmark leaderboard" });
    expect(within(table).getByRole("rowheader", { name: "builder · 1 lineup" })).toBeVisible();
    expect(screen.getByRole("region", { name: "Benchmark leaderboard rounds" })).toHaveStyle({ maxHeight: "100px" });
  });

  it("uses the overall score for an unsupported step on a stored Library leaderboard", async () => {
    window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS.id}?view=leaderboard&step=retired&min_score=0.5`);
    onTestFinished(() => window.history.replaceState(null, "", "/"));
    const rest = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard");
    vi.spyOn(GROUP_OWNERS.dataset, "summary").mockResolvedValue({ archived: false, groups: [] });
    renderWithZero();
    await waitFor(() => expect(sync.views.some((view) => JSON.stringify(view.query) === JSON.stringify({ rounds: { datasetId: APEX_AGENTS.id } }))).toBe(true));
    const row = zeroCompleted("gpt-5");
    act(() => boardListener()({
      datasetId: APEX_AGENTS.id, published: true, publicRows: true, storedAt: 1_790_000_000_000,
      taskCount: 4, completeRoundCount: 1, scoresUpdating: false, scoresStale: false, incompleteRows: [],
      completedRows: [{ ...row, publicRow: { ...row.publicRow, competitor_kind: "single", step_scores: { review: 0.8 }, workflow_enriched: true } }],
    }, "complete"));

    expect(await screen.findByRole("cell", { name: "0.800" })).toBeVisible();
    expect(screen.getByRole("combobox", { name: "Step" })).toHaveValue("");
    expect(rest).not.toHaveBeenCalled();
  });

  it("clears a dataset workflow scope when the served Zero header is withdrawn", async () => {
    window.history.replaceState(null, "", "/?view=leaderboard");
    vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(undefined);
    vi.spyOn(GROUP_OWNERS.dataset, "summary").mockResolvedValue({ archived: false, groups: [], workflows: {
      modes: ["team"], roles: [], label_keys: [], steps: [], counts: { single: 0, team: 0, unresolved: 0 },
    } });
    renderWithZero();
    await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: APEX_AGENTS.id } }))).toBe(true));
    try {
      act(() => boardListener()({ datasetId: APEX_AGENTS.id, published: true, publicRows: true, storedAt: 1_790_000_000_000,
        taskCount: 12, completeRoundCount: 0, scoresUpdating: false, scoresStale: false, completedRows: [], incompleteRows: [] }, "complete"));
      fireEvent.change(await screen.findByLabelText("Group by"), { target: { value: "role" } });
      expect(window.location.search).toBe("?view=leaderboard&group_by=role");
      act(() => boardListener()(undefined, "complete"));
      expect(await screen.findByText("Leaderboard unavailable.")).toBeInTheDocument();
      expect(window.location.search).toBe("?view=leaderboard");
    } finally { window.history.replaceState(null, "", "/"); }
  });

  it("renders Zero rows, top-N header count, live ScoresStatus transitions, and missing-task paging with 0 REST calls", async () => {
    const user = userEvent.setup();
    const snapshotSpy = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard");
    const progressSpy = vi.spyOn(datasetApi, "fetchDatasetLeaderboard");
    renderWithZero();

    await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: APEX_AGENTS.id } }))).toBe(true));
    const ordinals = Array.from({ length: 22 }, (_, i) => i + 1);
    const baseHeader = {
      datasetId: APEX_AGENTS.id, published: true, publicRows: true, storedAt: 1_790_000_000_000, taskCount: 240,
      completeRoundCount: 1002, scoresUpdating: false, scoresStale: true,
      completedRows: [zeroCompleted("gpt-5", 1), zeroCompleted("gpt-5", 2)],
      incompleteRows: [zeroIncomplete("inc-1", ROUND_KEY_A, 218, ordinals), zeroIncomplete("inc-2", ROUND_KEY_B, 217, [23])],
    };
    act(() => { boardListener()(baseHeader, "complete"); });
    act(() => {
      namesListener(["user-1"])([{ userId: "user-1", displayName: "Alice", role: "contributor" }], "complete");
      membersListener(ordinals.slice(0, 20))(ordinals.slice(0, 20).map(zeroMember), "complete");
    });

    expect(screen.getAllByRole("row")).toHaveLength(3);
    expect(screen.getByText("Showing the top 2 of 1,002 completed rounds inline.")).toBeInTheDocument();
    expect(screen.getByText("Scores may be stale: their last update failed.")).toBeInTheDocument();
    expect(snapshotSpy).not.toHaveBeenCalled();
    expect(progressSpy).not.toHaveBeenCalled();

    // Both flags true keeps stale precedence; stale->false with updating->true shows updating; both false clears.
    act(() => { boardListener()({ ...baseHeader, completeRoundCount: 2, scoresStale: true, scoresUpdating: true }, "complete"); });
    expect(screen.queryByText(/Showing the top/)).not.toBeInTheDocument();
    expect(screen.getByText("Scores may be stale: their last update failed.")).toBeInTheDocument();
    act(() => { boardListener()({ ...baseHeader, completeRoundCount: 2, scoresStale: false, scoresUpdating: true }, "complete"); });
    expect(screen.getByText("Scores are still updating.")).toBeInTheDocument();
    act(() => { boardListener()({ ...baseHeader, completeRoundCount: 2, scoresStale: false, scoresUpdating: false }, "complete"); });
    expect(screen.queryByText(/Scores (may be stale|are still updating)/)).not.toBeInTheDocument();

    // Missing-task paging keeps the incomplete-round panel and totals mounted while the next slice loads (no stale page-1 tasks).
    await user.click(screen.getByText("22 missing tasks"));
    await user.click(screen.getByRole("button", { name: "Next missing tasks" }));
    expect(screen.getByRole("region", { name: "Incomplete benchmark round" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Next incomplete round" })).toBeEnabled();
    expect(screen.getByText("Loading round progress…")).toBeInTheDocument();
    expect(screen.queryByText("bench/task-1")).not.toBeInTheDocument();
    act(() => { membersListener([21, 22])([zeroMember(21), zeroMember(22)], "complete"); });
    expect(screen.getByText("bench/task-21")).toBeInTheDocument();
    expect(screen.getByText("bench/task-22")).toBeInTheDocument();
    expect(snapshotSpy).not.toHaveBeenCalled();
    expect(progressSpy).not.toHaveBeenCalled();
  });

  it("keeps Complete confirm open on ordinary Zero reorder and clears it cleanly on withdrawal (including after heldGone)", async () => {
    const user = userEvent.setup();
    vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
      kind: "ready", missingTaskCount: 2, regrades: [],
      requests: [{ idempotency_key: "complete-round:zero", run: { max_concurrency: 2 } }],
    });
    const snapshotSpy = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(settledBoard({ building: true }));
    const progressSpy = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(settledBoard());
    renderWithZero();

    await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: APEX_AGENTS.id } }))).toBe(true));
    const incA = zeroIncomplete("inc-a", ROUND_KEY_A, 238, [1, 2]);
    const incB = zeroIncomplete("inc-b", ROUND_KEY_B, 239, [3]);
    const header = {
      datasetId: APEX_AGENTS.id, published: true, publicRows: true, storedAt: 1_790_000_000_000, taskCount: 240,
      completeRoundCount: 1, scoresUpdating: false, scoresStale: false,
      completedRows: [zeroCompleted("gpt-5")],
      incompleteRows: [incA],
    };
    act(() => { boardListener()(header, "complete"); });
    act(() => { membersListener([1, 2])([zeroMember(1), zeroMember(2)], "complete"); });

    // Open Complete confirmation -> holds ROUND_KEY_A.
    await user.click(await screen.findByRole("button", { name: "Complete this round (2 tasks)" }));
    expect(await screen.findByRole("group", { name: "Confirm round completion" })).toBeInTheDocument();

    // Ordinary Zero reorder puts incB ahead of incA: confirmation stays open and tracks incA at offset 1.
    act(() => { boardListener()({ ...header, incompleteRows: [incB, incA] }, "complete"); });
    expect(screen.getByRole("group", { name: "Confirm round completion" })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Incomplete benchmark round" })).toHaveTextContent("238/240 tasks complete · 2 remaining");

    // Ordinary update removes incA (`heldGone = true`), then Zero withdraws: confirm unmounts cleanly and Building shows.
    act(() => { boardListener()({ ...header, incompleteRows: [incB] }, "complete"); });
    act(() => { membersListener([3])([zeroMember(3)], "complete"); });
    expect(screen.getByRole("group", { name: "Confirm round completion" })).toBeInTheDocument();

    act(() => { boardListener()(undefined, "complete"); });
    expect(screen.queryByRole("group", { name: "Confirm round completion" })).not.toBeInTheDocument();
    expect(await screen.findByText(BUILDING_PAGE)).toBeInTheDocument();
    expect(snapshotSpy).toHaveBeenCalledTimes(1);
    expect(progressSpy).not.toHaveBeenCalled();

    // Republish shows incB fresh without clinging to the old held round.
    act(() => { boardListener()({ ...header, incompleteRows: [incB] }, "complete"); });
    act(() => { membersListener([3])([zeroMember(3)], "complete"); });
    expect(screen.queryByText(BUILDING_PAGE)).not.toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Confirm round completion" })).not.toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Incomplete benchmark round" })).toHaveTextContent("239/240 tasks complete · 1 remaining");
  });

  it("renders unavailable on normalized 404, error alert on 403, and falls back to REST on disconnect", async () => {
    const forbidden = Object.assign(new Error("Forbidden"), { status: 403 });
    const snapshotSpy = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard")
      .mockResolvedValueOnce(undefined)
      .mockRejectedValueOnce(forbidden)
      .mockResolvedValueOnce(settledBoard());
    vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(settledBoard());
    renderWithZero();

    await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: APEX_AGENTS.id } }))).toBe(true));
    const header = {
      datasetId: APEX_AGENTS.id, published: true, publicRows: true, storedAt: 1_790_000_000_000, taskCount: 240,
      completeRoundCount: 0, scoresUpdating: false, scoresStale: false, completedRows: [], incompleteRows: [],
    };
    act(() => { boardListener()(header, "complete"); });
    expect(await screen.findByText("No completed benchmark rounds yet.")).toBeInTheDocument();

    // Withdraw -> normalized 404 shows unavailable.
    act(() => { boardListener()(undefined, "complete"); });
    expect(await screen.findByText("Leaderboard unavailable.")).toBeInTheDocument();

    // Republish -> disconnect -> 403 renders error alert and Try again recovers.
    act(() => { boardListener()(header, "complete"); });
    expect(await screen.findByText("No completed benchmark rounds yet.")).toBeInTheDocument();
    act(() => { connectTo("offline"); });
    expect(await screen.findByRole("alert")).toHaveTextContent("Forbidden");
    await userEvent.setup().click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("No completed benchmark rounds yet.")).toBeInTheDocument();
    expect(snapshotSpy).toHaveBeenCalledTimes(3);
  });
});

it.each(["retired", "review"])("normalizes the shared Library %s step after its snapshot declares step names", async (requested) => {
  window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS.id}?view=leaderboard&step=${requested}&min_score=0.25`);
  onTestFinished(() => window.history.replaceState(null, "", "/"));
  const workflows: datasetApi.DatasetLeaderboardPage["workflows"] = {
    modes: ["single", "multi_step"], roles: [], label_keys: [], steps: ["review"], counts: { single: 1 },
  };
  const snapshot = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(settledBoard({ workflows }));
  const progress = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(settledBoard({ workflows }));
  renderLeaderboard();

  await screen.findByRole("combobox", { name: "Step" });
  const expectedStep = requested === "review" ? "review" : undefined;
  await waitFor(() => {
    const completedFilters = snapshot.mock.lastCall?.[2];
    const progressFilters = progress.mock.lastCall?.[2]?.filters;
    expect(completedFilters?.step).toBe(expectedStep);
    expect(completedFilters?.min_score).toBe(0.25);
    expect(progressFilters?.step).toBe(expectedStep);
    expect(progressFilters?.min_score).toBe(0.25);
  });
});

it.each([
  { button: "Next incomplete round", pagedTask: "Review task 2:0" },
  { button: "Next missing tasks", pagedTask: "Review task 1:20" },
])("restarts Library Standard pagination after $button when the selected step is retired", async ({ button, pagedTask }) => {
  window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS.id}?view=leaderboard&step=review&min_score=0.25`);
  onTestFinished(() => window.history.replaceState(null, "", "/"));
  const workflows: datasetApi.DatasetLeaderboardPage["workflows"] = {
    modes: ["single", "multi_step"], roles: [], label_keys: [], steps: ["review"], counts: { single: 2 },
  };
  const snapshot = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(settledBoard({ workflows }));
  const progress = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockImplementation(async (_id, _signal, query) => {
    const incompleteRoundOffset = query?.incompleteOffset ?? 0;
    const missingTaskOffset = query?.missingOffset ?? 0;
    const roundNumber = incompleteRoundOffset + 1;
    const name = `${query?.filters?.step ? "Review" : "Overall"} task ${roundNumber}:${missingTaskOffset}`;
    return settledBoard({
      incompleteRoundTotal: 2, incompleteRoundOffset,
      nearestIncompleteRound: {
        configuration: {
          digest: `sha256:${"a".repeat(64)}`, modelProvider: "openai", modelName: "gpt-6.1-sol",
          modelQuantization: null, harness: "codex", harnessVersion: "0.159.2",
          reasoningEffort: "high", agentOptions: {}, credentialSource: "byo_oauth", judges: [],
        },
        contributors: [], roundNumber, coveredTaskCount: 459, olderVersionTaskCount: 0,
        taskCount: 480, latestCompletedAt: "2026-10-02T10:00:00Z", missingTaskTotal: 21,
        missingTaskLimit: 20, missingTaskOffset,
        missingTasks: [{ taskId: `missing-${roundNumber}-${missingTaskOffset}`, name, taskVersion: 1 }],
      },
    });
  });
  const { client } = renderLeaderboard();

  const missing = await screen.findByText("21 missing tasks", { selector: "summary" });
  missing.closest("details")!.open = true;
  fireEvent.click(screen.getByRole("button", { name: button }));
  const paged = await screen.findByRole("link", { name: pagedTask });
  paged.closest("details")!.open = true;
  expect(paged).toBeVisible();
  snapshot.mockResolvedValue(settledBoard({ workflows: { ...workflows, steps: ["verify"] } }));
  await act(async () => { await client.invalidateQueries({ predicate: ({ queryKey }) => queryKey.includes("snapshot") }); });

  const overall = await screen.findByRole("link", { name: /^Overall task/ });
  overall.closest("details")!.open = true;
  expect(overall).toBeVisible();
  expect(overall).toHaveTextContent("Overall task 1:0");
  expect(progress.mock.lastCall?.[2]).toMatchObject({ incompleteOffset: 0, missingOffset: 0, filters: { min_score: 0.25 } });
  expect(progress.mock.lastCall?.[2]?.filters?.step).toBeUndefined();
});
