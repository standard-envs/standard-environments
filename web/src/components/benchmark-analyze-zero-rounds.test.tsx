import { QueryClient } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { BenchmarkAnalyze } from "@/components/benchmark-analyze";
import type { Identity } from "@/contracts";
import * as analysesApi from "@/data/analyses-client";
import * as analyzeBoardApi from "@/data/analyze-board";
import { BUILDING_PAGE } from "@/data/custom-benchmark-leaderboard";
import * as customApi from "@/data/custom-benchmarks-client";
import * as datasetApi from "@/data/dataset-client";
import * as runGroupsApi from "@/data/run-groups-client";
import { IdentityProvider } from "@/lib/identity";
import * as identityStore from "@/lib/identity-store";
import { installFakeEventSource, LiveQueryProvider } from "@/lib/live-events.test-support";
import { ZeroReadProvider, zeroPackage } from "@/lib/zero-reads";
import { connectTo, listenerOf, resetSync, sync, syncJwt, zeroModule } from "@/lib/zero-reads.test-support";
import { resetVisibility, showDocument } from "@/test/visibility";

vi.mock("../../../services/zero/src/schema", async () => (await import("@/lib/zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../../services/zero/src/queries")>()),
  ...(await import("@/lib/zero-reads.test-support")).queriesModule,
}));
vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(window.location.search),
  useRouter: () => ({ replace: (url: string) => window.history.replaceState(null, "", url) }),
}));
vi.mock("@/components/analyze-control", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/components/analyze-control")>(),
  AnalyzeControl: ({ launchable, target }: { launchable?: boolean; target: unknown }) => (
    <span data-launchable={String(launchable)} data-target={JSON.stringify(target)}>Analyze control</span>
  ),
}));
vi.mock("@/components/analyze-board/echart", () => ({
  EChart: ({ label }: { label: string }) => <div role="img" aria-label={label} />,
}));
vi.mock("@/data/improvement-issues", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/data/improvement-issues")>();
  return { ...actual, issuesQuery: (...args: Parameters<typeof actual.issuesQuery>) => ({ ...actual.issuesQuery(...args), queryFn: async () => [] }) };
});

const DATASET_A = "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11";
const DATASET_B = "7c2a5b3d-5b2f-5b0f-9a3c-3a1a1c7eab22";
const GROUP_A = "11111111-1111-4111-8111-111111111111";
const GROUP_B = "22222222-2222-4222-8222-222222222222";
const ROUND_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const ROUND_A2 = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const ROUND_B = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
const VIEWER_A: Identity = { userId: "alice", role: "contributor", displayName: "Alice", canReview: false };
const VIEWER_B: Identity = { userId: "bob", role: "contributor", displayName: "Bob", canReview: false };

/** Current listener for one dataset's `datasets.rounds` view. */
const boardOf = (datasetId = DATASET_A) => listenerOf({ rounds: { datasetId } });

/** Build one completed run-group fixture for dataset SE Analyze tests. */
function makeRunGroup(groupId: string, submittedBy = "alice", createdAt = "2026-10-12T12:00:00Z") {
  return {
    groupId, submittedBy, createdAt,
    targets: [{ harness: "codex", harnessVersion: "1", modelName: "group-model", modelProvider: "openai", reasoningEffort: "high" }],
    environment: "docker", taskSetDigest: "sha256:abc",
    progress: { queuedCount: 0, runningCount: 0, terminalCount: 4, succeededCount: 4, failedCount: 0, cancelledCount: 0 },
    attempts: { completeCount: 4, scoredCount: 4, voidCount: 0, unscoredCount: 0, failedCount: 0, noAnswerCount: 0, refusalCount: 0, totalCount: 4 },
    children: [{ taskName: "code-review/ge-d02", taskVersion: 4, taskId: GROUP_A, jobId: `${groupId}-job`, currentJobId: `${groupId}-job`, status: "succeeded" }],
  };
}

/** Build one wire-shaped Zero completed round row. */
function makeZeroRow(roundId: string, modelName: string, roundNumber = 1, completedAt = "2026-10-15T12:00:00Z") {
  return {
    rowId: `row-${modelName}-${roundNumber}`,
    roundId,
    completedRound: { latestAnalysisId: null },
    publicRow: {
      configuration: {
        digest: `sha256:${"a".repeat(64)}`, model_provider: "openai", model_name: modelName,
        model_quantization: null, model_parameters: null, model_load_settings: null,
        harness: "codex", harness_version: "0.100.0", reasoning_effort: "high", effective_reasoning_effort: "high",
        agent_options: {}, judges: [{ backend: "openai", model: "gpt-5", effort: "high", model_quantization: null, trial_count: 4 }],
      },
      contributor_shares: [{ user_id: "55555555-5555-4555-8555-555555555555", attributed: true, task_count: 4 }],
      round_number: roundNumber, score: 0.85, completed_at: completedAt, task_count: 4, retained_metrics: null,
      cost_usd: 0.4, cost_covered_tasks: 4, runtime_seconds: 12, runtime_covered_tasks: 4,
      attempt_count: 4, imported_task_count: 0, older_version_task_count: 0,
    },
  };
}

/** Build one wire-shaped published Zero header. */
function makeZeroHeader(datasetId: string, rows: ReturnType<typeof makeZeroRow>[]) {
  return {
    datasetId, published: true, publicRows: true, storedAt: 1_790_000_000_000,
    taskCount: 4, completeRoundCount: rows.length, scoresUpdating: false, scoresStale: false,
    completedRows: rows, incompleteRows: [],
  };
}

/** Build one REST dataset leaderboard snapshot page. */
function makeRestPage(items: datasetApi.DatasetLeaderboardRow[] = [], building = false): datasetApi.DatasetLeaderboardPage {
  return {
    items, total: items.length, limit: 1000, offset: 0, taskCount: 4,
    nearestIncompleteRound: null, incompleteRoundTotal: 0, incompleteRoundOffset: 0,
    scoresUpdating: false, scoresStale: false, building,
  };
}

/** Build one REST completed round row. */
function makeRestRow(roundId: string, modelName: string, roundNumber = 1): datasetApi.DatasetLeaderboardRow {
  return {
    configuration: {
      digest: `sha256:${"a".repeat(64)}`, modelProvider: "openai", modelName, modelQuantization: null,
      harness: "codex", harnessVersion: "0.100.0", reasoningEffort: "high", effectiveReasoningEffort: "high",
      agentOptions: {}, judges: [{ backend: "openai", model: "gpt-5", effort: "high", modelQuantization: null, trialCount: 4 }],
    },
    contributors: [{ name: "Alice", taskCount: 4 }], roundNumber, score: 0.85, completedAt: "2026-10-15T12:00:00Z",
    taskCount: 4, retainedMetrics: null, costUsd: 0.4, costCoveredTasks: 4, runtimeSeconds: 12, runtimeCoveredTasks: 4,
    attemptCount: 4, importedTaskCount: 0, olderVersionTaskCount: 0, roundId, latestAnalysisId: null,
  };
}

/** Mount `BenchmarkAnalyze` under the real `ZeroReadProvider`. */
function mountReal(datasetId = DATASET_A, identity: Identity = VIEWER_A, client = new QueryClient({
  defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false } },
})) {
  const ui = (id: string, who: Identity) => (
    <LiveQueryProvider client={client}>
      <IdentityProvider initialIdentity={who}>
        <ZeroReadProvider>
          <BenchmarkAnalyze source={{ kind: "dataset", id }} hasPrompts />
        </ZeroReadProvider>
      </IdentityProvider>
    </LiveQueryProvider>
  );
  const view = render(ui(datasetId, identity));
  return { client, view, rerenderWith: (id: string, who: Identity) => view.rerender(ui(id, who)) };
}

/** Stub every non-leaderboard endpoint BenchmarkAnalyze reads on mount. */
function stubCommonApis() {
  vi.spyOn(customApi, "fetchCustomBenchmarkJson").mockImplementation(async (path: string) => {
    if (path.endsWith("/leaderboard/model-groups/default")) return { audience: null, settings_ids: {} };
    if (/^\/datasets\/[^/]+\/leaderboard\/groups$/.test(path)) return {
      version: "groups-v1", archived: false, tasks: [], run_groups: [], task_versions: [1],
      harness_versions: {}, harness_models: {}, groups: [],
    };
    return {};
  });
  vi.spyOn(analyzeBoardApi, "fetchAnalyzeBoard").mockResolvedValue({} as never);
  vi.spyOn(analyzeBoardApi, "fetchAnalyzeBoardStatus").mockResolvedValue({} as never);
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
  vi.spyOn(analysesApi, "fetchBenchmarkAnalyses").mockResolvedValue([]);
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "run-analysis", version: "0.6.0", targets: [], refusal: null } as never);
  vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue({ items: [makeRunGroup(GROUP_A)], total: 1, limit: 200, offset: 0 } as never);
}

/** Stub Zero client availability and mint endpoint for real-provider tests. */
function enableZero() {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  vi.spyOn(zeroPackage, "load").mockResolvedValue(zeroModule as unknown as Awaited<ReturnType<typeof zeroPackage.load>>);
  vi.stubGlobal("fetch", vi.fn(async () => {
    const who = identityStore.getSnapshot().userId;
    return Response.json({ token: syncJwt("viewer", who), permissions_generation: 4 });
  }));
}

beforeEach(() => {
  installFakeEventSource();
  vi.stubGlobal("Worker", class {});
  vi.stubGlobal("BroadcastChannel", undefined);
  Object.defineProperty(navigator, "locks", { configurable: true, value: {} });
  Object.defineProperty(Element.prototype, "scrollIntoView", { configurable: true, value: vi.fn() });
  localStorage.clear();
  identityStore.setIdentity(VIEWER_A);
  window.history.replaceState(null, "", "/?view=analyze");
  showDocument("visible");
  stubCommonApis();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
  resetVisibility();
  resetSync();
  Object.defineProperty(navigator, "locks", { configurable: true, value: undefined });
});

it("wipes warm snapshot and progress cache, aborts pre-Zero in-flight REST, and republishes fresh rows", async () => {
  enableZero();
  const warmSnapKey = ["datasets", "alice", DATASET_A, "leaderboard", "snapshot"];
  const warmProgKey = ["datasets", "alice", DATASET_A, "leaderboard", "progress", 1, 20, 0, null];
  const warmHeldKey = ["datasets", "alice", DATASET_A, "leaderboard", "progress", 0, 20, 0, { config_digest: "d", round_pool: "community", round_number: 1 }];
  const otherKey = ["datasets", "alice", DATASET_B, "leaderboard", "snapshot"];

  const signals: AbortSignal[] = [];
  const preZeroRest = Promise.withResolvers<datasetApi.DatasetLeaderboardPage>();
  const postWithdrawRest = Promise.withResolvers<datasetApi.DatasetLeaderboardPage>();
  const snapSpy = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockImplementation((_id, signal) => {
    if (signal) signals.push(signal);
    return signals.length === 1 ? preZeroRest.promise : postWithdrawRest.promise;
  });
  const progSpy = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(makeRestPage());

  const { client } = mountReal(DATASET_A);
  client.setQueryData(warmSnapKey, makeRestPage([makeRestRow(ROUND_A, "stale-warm-model")]), { updatedAt: Date.now() - 60_000 });
  client.setQueryData(warmProgKey, makeRestPage());
  client.setQueryData(warmHeldKey, makeRestPage());
  client.setQueryData(otherKey, makeRestPage([makeRestRow(ROUND_B, "other-dataset-model")]));

  // Start disconnected so an in-flight REST snapshot starts, then connect Zero and let Zero take over.
  sync.connection = "disconnected";
  fireEvent.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  await waitFor(() => expect(sync.options.length).toBeGreaterThan(0));
  await waitFor(() => expect(snapSpy).toHaveBeenCalledTimes(1));
  expect(signals[0]?.aborted).toBe(false);

  act(() => { connectTo("connected"); });
  await waitFor(() => expect(boardOf(DATASET_A)).toBeDefined());
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, [makeZeroRow(ROUND_A, "live-v1-model")]), "complete"); });
  expect(await screen.findByRole("checkbox", { name: /live-v1-model/ })).toBeInTheDocument();
  expect(signals[0]?.aborted).toBe(true);
  expect(progSpy).not.toHaveBeenCalled();

  // Withdraw: drops round at once, wipes all DATASET_A leaderboard entries (including inactive/held), preserves DATASET_B.
  act(() => { boardOf(DATASET_A)(undefined, "complete"); });
  expect(screen.queryByRole("checkbox", { name: /live-v1-model/ })).not.toBeInTheDocument();
  expect(screen.queryByRole("checkbox", { name: /stale-warm-model/ })).not.toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: new RegExp(GROUP_A) })).toBeInTheDocument();
  await waitFor(() => {
    expect(client.getQueryData(warmProgKey)).toBeUndefined();
    expect(client.getQueryData(warmHeldKey)).toBeUndefined();
    expect(client.getQueryData(otherKey)).toBeDefined();
    expect(snapSpy).toHaveBeenCalledTimes(2);
  });

  // Resolving stale pre-Zero REST cannot bring back old rows; fresh REST returns Building.
  await act(async () => { preZeroRest.resolve(makeRestPage([makeRestRow(ROUND_A, "zombie-pre-zero-model")])); });
  expect(screen.queryByRole("checkbox", { name: /zombie-pre-zero-model/ })).not.toBeInTheDocument();
  await act(async () => { postWithdrawRest.resolve(makeRestPage([], true)); });
  await waitFor(() => expect(screen.queryByText("Loading runs…")).not.toBeInTheDocument());
  expect(screen.queryByRole("checkbox", { name: /live-v1-model/ })).not.toBeInTheDocument();

  // Republish v2 on Zero; new round appears immediately with no progress, member, or names views.
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, [makeZeroRow(ROUND_A2, "live-v2-model", 2)]), "complete"); });
  expect(await screen.findByRole("checkbox", { name: /live-v2-model/ })).toBeInTheDocument();
  expect(sync.views.some((v) => v.query && typeof v.query === "object" && "membersByOrdinals" in v.query)).toBe(false);
  expect(sync.views.some((v) => v.query && typeof v.query === "object" && "userIds" in v.query)).toBe(false);
  expect(progSpy).not.toHaveBeenCalled();
});

it("renders over 1,000 completed Zero rounds unclipped in SE Analyze", async () => {
  enableZero();
  vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue({ items: [], total: 0, limit: 200, offset: 0 } as never);
  const snapSpy = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(makeRestPage());

  const rows = Array.from({ length: 1002 }, (_, i) =>
    makeZeroRow(`00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`, `model-${i + 1}`, i + 1, "2026-10-15T12:00:00Z"),
  );
  mountReal(DATASET_A);
  fireEvent.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  await waitFor(() => expect(boardOf(DATASET_A)).toBeDefined());
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, rows), "complete"); });
  await waitFor(() => expect(document.querySelectorAll('input[type="checkbox"]').length).toBe(1002));
  expect(document.querySelector('input[aria-label*="model-1002"]')).not.toBeNull();
  expect(snapSpy).not.toHaveBeenCalled();
});

it("discards delayed dataset and viewer callbacks/promises across scope switches and switching back", async () => {
  enableZero();
  const delayedGroupA = Promise.withResolvers<Awaited<ReturnType<typeof runGroupsApi.fetchRunGroups>>>();
  vi.spyOn(runGroupsApi, "fetchRunGroups").mockImplementation((source) =>
    source.id === DATASET_A ? delayedGroupA.promise : Promise.resolve({ items: [makeRunGroup(GROUP_B)], total: 1, limit: 200, offset: 0 } as never),
  );
  vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(makeRestPage());

  const { rerenderWith } = mountReal(DATASET_A, VIEWER_A);
  fireEvent.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  await waitFor(() => expect(boardOf(DATASET_A)).toBeDefined());
  const cbA = boardOf(DATASET_A);

  // Switch dataset A -> B before A answers; deliver B, then release delayed A callback and delayed A run-group promise.
  rerenderWith(DATASET_B, VIEWER_A);
  await waitFor(() => expect(boardOf(DATASET_B)).toBeDefined());
  const cbBViewerA = boardOf(DATASET_B);
  act(() => { cbBViewerA(makeZeroHeader(DATASET_B, [makeZeroRow(ROUND_B, "dataset-b-model")]), "complete"); });
  expect(await screen.findByRole("checkbox", { name: /dataset-b-model/ })).toBeInTheDocument();

  await act(async () => {
    cbA(makeZeroHeader(DATASET_A, [makeZeroRow(ROUND_A, "stale-dataset-a-model")]), "complete");
    delayedGroupA.resolve({ items: [makeRunGroup(GROUP_A)], total: 1, limit: 200, offset: 0 } as never);
  });
  expect(screen.queryByRole("checkbox", { name: /stale-dataset-a-model/ })).not.toBeInTheDocument();
  expect(screen.queryByRole("checkbox", { name: new RegExp(GROUP_A) })).not.toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: /dataset-b-model/ })).toBeInTheDocument();

  // Switch viewer A -> B on DATASET_B; release viewer A's callback after viewer B connects.
  const clientsBefore = sync.options.length;
  act(() => { identityStore.setIdentity(VIEWER_B); });
  rerenderWith(DATASET_B, VIEWER_B);
  await waitFor(() => expect(sync.options.length).toBeGreaterThan(clientsBefore));
  await waitFor(() => expect(boardOf(DATASET_B)).not.toBe(cbBViewerA));
  act(() => { boardOf(DATASET_B)(makeZeroHeader(DATASET_B, [makeZeroRow(ROUND_A2, "viewer-b-model")]), "complete"); });
  expect(await screen.findByRole("checkbox", { name: /viewer-b-model/ })).toBeInTheDocument();
  act(() => { cbBViewerA(makeZeroHeader(DATASET_B, [makeZeroRow(ROUND_A, "stale-viewer-a-model")]), "complete"); });
  expect(screen.queryByRole("checkbox", { name: /stale-viewer-a-model/ })).not.toBeInTheDocument();

  // Switch back to DATASET_A / VIEWER_A and confirm fresh view serves cleanly.
  const clientsBeforeBack = sync.options.length;
  act(() => { identityStore.setIdentity(VIEWER_A); });
  rerenderWith(DATASET_A, VIEWER_A);
  await waitFor(() => expect(sync.options.length).toBeGreaterThan(clientsBeforeBack));
  await waitFor(() => expect(boardOf(DATASET_A)).not.toBe(cbA));
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, [makeZeroRow(ROUND_A, "back-to-a-model")]), "complete"); });
  expect(await screen.findByRole("checkbox", { name: /back-to-a-model/ })).toBeInTheDocument();
  expect(screen.queryByRole("checkbox", { name: /dataset-b-model/ })).not.toBeInTheDocument();
});

it("handles same-tick double withdrawal, superseded reset, disconnect/reconnect, failed fresh REST recovery, and offline remount", async () => {
  enableZero();
  vi.spyOn(Date, "now").mockReturnValue(1_790_000_000_000);
  vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue({ items: [], total: 0, limit: 200, offset: 0 } as never);
  let restCalls = 0;
  const supersededRest = Promise.withResolvers<datasetApi.DatasetLeaderboardPage>();
  const snapSpy = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockImplementation(async () => {
    restCalls += 1;
    if (restCalls === 1) throw new Error("transient 503");
    if (restCalls === 2) return makeRestPage([], true);
    if (restCalls === 3) return supersededRest.promise;
    if (restCalls === 4) return makeRestPage([makeRestRow(ROUND_A2, "rest-after-disconnect")]);
    return makeRestPage([makeRestRow(ROUND_B, "rest-after-remount")]);
  });

  const { client, view } = mountReal(DATASET_A);
  fireEvent.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  await waitFor(() => expect(boardOf(DATASET_A)).toBeDefined());
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, [makeZeroRow(ROUND_A, "tick-v1")]), "complete"); });
  expect(await screen.findByRole("checkbox", { name: /tick-v1/ })).toBeInTheDocument();

  // First withdrawal: fresh REST fails (503) -> error alert shown, then republish recovers.
  act(() => { boardOf(DATASET_A)(undefined, "complete"); });
  expect(await screen.findByRole("alert")).toHaveTextContent("transient 503");
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, [makeZeroRow(ROUND_A, "tick-v2")]), "complete"); });
  expect(await screen.findByRole("checkbox", { name: /tick-v2/ })).toBeInTheDocument();

  // Second withdrawal in the EXACT same millisecond: still wipes and triggers fresh REST Building.
  act(() => { boardOf(DATASET_A)(undefined, "complete"); });
  expect(await screen.findByText(BUILDING_PAGE)).toBeInTheDocument();
  expect(snapSpy).toHaveBeenCalledTimes(2);

  // Superseded reset: withdraw -> start fresh REST -> republish before REST settles -> republish wins cleanly.
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, [makeZeroRow(ROUND_A, "tick-v3")]), "complete"); });
  expect(await screen.findByRole("checkbox", { name: /tick-v3/ })).toBeInTheDocument();
  act(() => { boardOf(DATASET_A)(undefined, "complete"); });
  await waitFor(() => expect(snapSpy).toHaveBeenCalledTimes(3));
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, [makeZeroRow(ROUND_A, "tick-v4")]), "complete"); });
  expect(await screen.findByRole("checkbox", { name: /tick-v4/ })).toBeInTheDocument();
  await act(async () => { supersededRest.resolve(makeRestPage([makeRestRow(ROUND_A, "stale-superseded")])); });
  expect(screen.queryByRole("checkbox", { name: /stale-superseded/ })).not.toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: /tick-v4/ })).toBeInTheDocument();

  // Disconnect -> fresh REST takes over; reconnect -> Zero answers; unmount & remount offline -> prior-Zero wipes warm cache.
  act(() => { connectTo("disconnected"); });
  expect(await screen.findByRole("checkbox", { name: /rest-after-disconnect/ })).toBeInTheDocument();
  expect(snapSpy).toHaveBeenCalledTimes(4);

  act(() => { connectTo("connected"); });
  await waitFor(() => expect(boardOf(DATASET_A)).toBeDefined());
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, [makeZeroRow(ROUND_A, "before-unmount")]), "complete"); });
  expect(await screen.findByRole("checkbox", { name: /before-unmount/ })).toBeInTheDocument();
  client.setQueryData(["datasets", "alice", DATASET_A, "leaderboard", "snapshot"], makeRestPage([makeRestRow(ROUND_A, "stale-before-unmount")]));
  view.unmount();

  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "");
  mountReal(DATASET_A, VIEWER_A, client);
  fireEvent.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  expect(await screen.findByRole("checkbox", { name: /rest-after-remount/ })).toBeInTheDocument();
  expect(screen.queryByRole("checkbox", { name: /stale-before-unmount/ })).not.toBeInTheDocument();
  expect(snapSpy).toHaveBeenCalledTimes(5);
});
