import { QueryClient, focusManager } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { useEffect, useLayoutEffect } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { IdentityProvider } from "@/lib/identity";
import { emitChange, installFakeEventSource, LiveQueryProvider, streamSubjects } from "@/lib/live-events.test-support";
import { ZERO_WAIT_DEADLINE_MS } from "@/lib/zero-connection";
import { useInvalidateZeroReadClient, useZeroReadClient, ZeroReadProvider, zeroPackage } from "@/lib/zero-reads";
import { connectTo, listenerOf, resetSync, sync, syncJwt, zeroModule } from "@/lib/zero-reads.test-support";
import { resetVisibility, showDocument } from "@/test/visibility";

import * as datasetApi from "./dataset-client";
import { useDatasetLeaderboard, useDatasetLeaderboardSnapshot } from "./hooks";

vi.mock("../../../services/zero/src/schema", async () => (await import("@/lib/zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async () => (await import("@/lib/zero-reads.test-support")).queriesModule);

const page = {
  items: [],
  total: 0,
  limit: 50,
  offset: 0,
  taskCount: 1,
  nearestIncompleteRound: null,
  incompleteRoundTotal: 0,
  incompleteRoundOffset: 0,
  scoresUpdating: false,
  scoresStale: false,
};

/** The two reads the hook makes with `allCompleted` set: the completed snapshot and the progress page. */
function reads() {
  return {
    completed: vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(page),
    progress: vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(page),
  };
}

/** The hook as `benchmarks-index` mounts it. */
function Leaderboard({ enabled = true }: { enabled?: boolean }) {
  useDatasetLeaderboard("dataset-1", "dev-contributor", enabled, {}, true);
  return null;
}

/** Show the merged page's Building state for the read-order test. */
function VisibleLeaderboard() {
  const data = useDatasetLeaderboard("dataset-1", "dev-contributor", true, {}, true).data;
  return <p>{data?.building ? "building" : "ready"}</p>;
}

/** Mount the hook under the app's live stream, with the app's query defaults
 *  except `retry`, which a test passes when it counts attempts. */
function mount(enabled = true, retries: { retry?: number; retryDelay?: number } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false, ...retries } },
  });
  const rendered = render(
    <LiveQueryProvider client={client}>
      <IdentityProvider initialIdentity={{ userId: "dev-contributor", role: "contributor", displayName: "Dev", canReview: false }}>
        <Leaderboard enabled={enabled} />
      </IdentityProvider>
    </LiveQueryProvider>,
  );
  return { client, ...rendered };
}

beforeEach(() => {
  installFakeEventSource();
  vi.stubGlobal("Worker", class {});
  vi.stubGlobal("BroadcastChannel", undefined);
  Object.defineProperty(navigator, "locks", { configurable: true, value: {} });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  resetVisibility();
  resetSync();
  Object.defineProperty(navigator, "locks", { configurable: true, value: undefined });
});

it("reads neither section again when the window regains focus on stale results", async () => {
  const { completed, progress } = reads();
  const { client } = mount();
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(1));
  expect(completed).toHaveBeenCalledTimes(1);
  for (const query of client.getQueryCache().findAll()) query.setState({ dataUpdatedAt: Date.now() - 120_000 });

  await act(async () => { focusManager.setFocused(false); focusManager.setFocused(true); });
  await act(async () => { await Promise.resolve(); });

  expect(completed).toHaveBeenCalledTimes(1);
  expect(progress).toHaveBeenCalledTimes(1);
});

it("reads both sections again when the dataset's rounds header is built", async () => {
  const { completed, progress } = reads();
  mount();
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(1));
  expect(streamSubjects()).toEqual(["leaderboard:dataset-1"]);
  expect(completed).toHaveBeenCalledTimes(1);
  expect(progress).toHaveBeenCalledTimes(1);

  await act(async () => { emitChange(["leaderboard:dataset-1"]); });

  await waitFor(() => expect(completed).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(2));
  // One event is one cache pass and one read of each section: let any further pass land, then count.
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 100)); });
  expect(completed).toHaveBeenCalledTimes(2);
  expect(progress).toHaveBeenCalledTimes(2);
});

it("sends the completed re-read after one failed progress refresh, without waiting for a second attempt", async () => {
  const { completed, progress } = reads();
  // The app's one retry, delayed past the test, so a second attempt would hold the next re-read.
  const { client } = mount(true, { retry: 1, retryDelay: 60_000 });
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(client.isFetching()).toBe(0));

  let fail!: (error: Error) => void;
  progress.mockImplementationOnce(() => new Promise((_, reject) => { fail = reject; }));
  await act(async () => { emitChange(["leaderboard:dataset-1"]); });
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(completed).toHaveBeenCalledTimes(2));
  // A second event lands while that progress read is still in flight.
  await act(async () => { emitChange(["leaderboard:dataset-1"]); });
  expect(completed).toHaveBeenCalledTimes(2);
  await act(async () => { fail(new Error("progress failed")); });

  await waitFor(() => expect(completed, "RED-WITNESS completed re-read held behind a progress retry").toHaveBeenCalledTimes(3));
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(3));
});

it("still tries the progress section twice on a first load", async () => {
  const { progress } = reads();
  progress.mockRejectedValueOnce(new Error("progress failed"));
  const { client } = mount(true, { retry: 1, retryDelay: 0 });

  await waitFor(() => expect(progress).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(progress).toHaveBeenCalledTimes(2);
});

it("asks the progress section once on a re-read after a failed first load", async () => {
  const { progress } = reads();
  progress.mockRejectedValue(new Error("progress failed"));
  const { client } = mount(true, { retry: 1, retryDelay: 0 });
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(client.isFetching()).toBe(0));

  await act(async () => { emitChange(["leaderboard:dataset-1"]); });
  await waitFor(() => expect(progress.mock.calls.length).toBeGreaterThan(2));
  await waitFor(() => expect(client.isFetching()).toBe(0));

  expect(progress, "RED-WITNESS a re-read after a failed first load tries once").toHaveBeenCalledTimes(3);
});

it("asks once on a re-read queued behind the first load, before the page renders its answer", async () => {
  const { progress } = reads();
  let answer!: (value: typeof page) => void;
  progress.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
  progress.mockRejectedValue(new Error("progress failed"));
  const { client } = mount(true, { retry: 1, retryDelay: 0 });
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(1));

  await act(async () => { emitChange(["leaderboard:dataset-1"]); });
  expect(progress).toHaveBeenCalledTimes(1);
  await act(async () => { answer(page); });
  await waitFor(() => expect(progress.mock.calls.length).toBeGreaterThan(1));
  await waitFor(() => expect(client.isFetching()).toBe(0));

  expect(progress, "RED-WITNESS a queued re-read tries once").toHaveBeenCalledTimes(2);
});

it("keeps a current Building progress answer while a completed refetch is pending", async () => {
  const completed = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue({ ...page, building: false });
  const progress = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue({ ...page, building: true });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false } } });
  render(<LiveQueryProvider client={client}><IdentityProvider initialIdentity={{ userId: "dev-contributor", role: "contributor", displayName: "Dev", canReview: false }}><VisibleLeaderboard /></IdentityProvider></LiveQueryProvider>);
  await waitFor(() => expect(progress).toHaveBeenCalledTimes(1));
  expect(await screen.findByText("building")).toBeVisible();
  const pending = Promise.withResolvers<Awaited<ReturnType<typeof datasetApi.fetchAllDatasetLeaderboard>>>();
  completed.mockReturnValueOnce(pending.promise);
  await act(async () => { void client.refetchQueries({ queryKey: ["datasets", "dev-contributor", "dataset-1", "leaderboard", "snapshot"] }); });
  await waitFor(() => expect(completed).toHaveBeenCalledTimes(2));
  expect(screen.getByText("building"), "BUILDING_WHILE_COMPLETED_PENDING").toBeVisible();
  await act(async () => { pending.resolve({ ...page, building: false, total: 1 }); });
  await waitFor(() => expect(screen.getByText("ready")).toBeVisible());
});

it("hears no rounds header while the hook is disabled", async () => {
  const { completed } = reads();
  mount(false);
  await act(async () => { await Promise.resolve(); });

  expect(completed).not.toHaveBeenCalled();
  expect(streamSubjects()).toEqual([]);
});

const DATASET_A = "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11";
const DATASET_B = "7c2a5b3d-5b2f-5b0f-9a3c-3a1a1c7eab22";
const VIEWER_A = "alice";
const VIEWER_B = "bob";
const ROUND_ROW_A = "edd0bd3f-cd1b-43df-94b6-dd3528b9a7b9";
const HELD_KEY = {
  config_digest: `sha256:${"c".repeat(64)}`,
  round_pool: "community",
  round_number: 1,
} as const;

/** Build one REST leaderboard row with a distinguishable model name. */
function makeRestRow(modelName: string, roundNumber = 1): datasetApi.DatasetLeaderboardRow {
  return {
    configuration: {
      digest: `sha256:${"a".repeat(64)}`,
      modelProvider: "openai",
      modelName,
      modelQuantization: null,
      harness: "codex",
      harnessVersion: "0.100.0",
      reasoningEffort: "high",
      effectiveReasoningEffort: "high",
      agentOptions: {},
      judges: [{ backend: "openai", model: "gpt-5", effort: "high", modelQuantization: null, trialCount: 4 }],
    },
    contributors: [{ name: "Alice", taskCount: 4 }],
    roundNumber,
    score: 0.75,
    completedAt: "2026-12-01T01:30:00Z",
    taskCount: 4,
    retainedMetrics: null,
    costUsd: 0.4,
    costCoveredTasks: 4,
    runtimeSeconds: 12.5,
    runtimeCoveredTasks: 4,
    attemptCount: 4,
    importedTaskCount: 0,
    olderVersionTaskCount: 0,
    roundId: "11111111-1111-4111-8111-111111111111",
    latestAnalysisId: null,
  };
}

/** Build one REST incomplete progress row for cache-reset and hold assertions. */
function makeRestProgress(modelName: string): datasetApi.DatasetLeaderboardProgress {
  return {
    configuration: {
      digest: HELD_KEY.config_digest,
      modelProvider: "openai",
      modelName,
      modelQuantization: null,
      harness: "codex",
      harnessVersion: "0.100.0",
      reasoningEffort: "high",
      effectiveReasoningEffort: "high",
      agentOptions: {},
      credentialSource: "byo_api_key",
      judges: [],
    },
    contributors: [{ name: "Alice", taskCount: 2 }],
    roundNumber: 1,
    roundKey: HELD_KEY,
    coveredTaskCount: 2,
    olderVersionTaskCount: 0,
    taskCount: 4,
    latestCompletedAt: "2026-12-01T01:30:00Z",
    scoreSoFar: 0.75,
    missingTaskTotal: 1,
    missingTaskLimit: 20,
    missingTaskOffset: 0,
    missingTasks: [{ taskId: "22222222-2222-4222-8222-222222222222", name: "bench/task-0", taskVersion: 1 }],
  };
}

/** Build one wire-shaped published Zero completed row. */
function makeZeroCompletedRow(modelName: string, userId = "user-1", roundNumber = 1) {
  return {
    rowId: `row-${modelName}-${roundNumber}`,
    roundId: "11111111-1111-4111-8111-111111111111",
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
        judges: [{ backend: "openai", model: "gpt-5", effort: "high", model_quantization: null, trial_count: 4 }],
      },
      contributor_shares: [{ user_id: userId, attributed: true, task_count: 4 }],
      round_number: roundNumber,
      score: 0.75,
      completed_at: "2026-12-01T01:30:00Z",
      task_count: 4,
      retained_metrics: null,
      cost_usd: 0.4,
      cost_covered_tasks: 4,
      runtime_seconds: 12.5,
      runtime_covered_tasks: 4,
      attempt_count: 4,
      imported_task_count: 0,
      older_version_task_count: 0,
    },
  };
}

/** Build one wire-shaped published Zero header. */
function makeZeroHeader(datasetId: string, modelName: string, overrides: Record<string, unknown> = {}) {
  return {
    datasetId,
    published: true,
    publicRows: true,
    storedAt: 1_790_000_000_000,
    taskCount: 4,
    completeRoundCount: 1,
    scoresUpdating: false,
    scoresStale: false,
    completedRows: [makeZeroCompletedRow(modelName)],
    incompleteRows: [],
    ...overrides,
  };
}

/** Build one wire-shaped published Zero incomplete row. */
function makeZeroIncompleteRow(
  modelName: string,
  rowId = ROUND_ROW_A,
  missingOrdinals: readonly number[] | null = [2],
  userId: string | null = "user-1",
) {
  return {
    rowId,
    missingOrdinals,
    publicRow: {
      configuration: {
        digest: HELD_KEY.config_digest,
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
        credential_source: "byo_api_key",
        judges: [{ backend: "openai", model: "gpt-5", effort: "high", model_quantization: null, trial_count: 2, credential_source: null, credential_provider: null }],
      },
      contributor_shares: userId ? [{ user_id: userId, attributed: true, task_count: 2 }] : [{ user_id: null, attributed: false, task_count: 2 }],
      round_number: 1,
      round_key: HELD_KEY,
      covered_task_count: 2,
      older_version_task_count: 0,
      task_count: 4,
      latest_completed_at: "2026-12-01T01:30:00Z",
      score_so_far: 0.75,
    },
  };
}

/** Build one wire-shaped Zero canonical member row for `membersByOrdinals`. */
function makeZeroMember(ordinal: number, name = `task-${ordinal}`) {
  return {
    ordinal,
    taskId: `22222222-2222-4222-8222-${String(ordinal).padStart(12, "0")}`,
    org: "bench",
    name,
    version: 1,
  };
}

/** Enable the mocked Zero sync runtime for one test. */
function enableZeroRuntime() {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("viewer", sync.userId), permissions_generation: 4 })));
  vi.spyOn(zeroPackage, "load").mockResolvedValue(zeroModule as unknown as Awaited<ReturnType<typeof zeroPackage.load>>);
}

/** Current listener for a dataset's `datasets.rounds` view. */
const boardOf = (datasetId = DATASET_A) => listenerOf({ rounds: { datasetId } });

/** Current listener for `canonicalBenchmarks.membersByOrdinals`. */
const membersOf = (datasetId = DATASET_A, ordinals: number[] = [2]) => listenerOf({ membersByOrdinals: { datasetId, ordinals } });

/** Current listener for `people.names`. */
const namesOf = (userIds: string[]) => listenerOf({ userIds });

/** Render `useDatasetLeaderboard` inside the real live and Zero providers and report its state. */
function renderZeroLeaderboard(
  client: QueryClient,
  initial: {
    datasetId?: string;
    viewer?: string;
    enabled?: boolean;
    query?: datasetApi.DatasetLeaderboardQuery;
    allCompleted?: boolean;
  } = {},
) {
  const holder: {
    current?: ReturnType<typeof useDatasetLeaderboard>;
    client?: ReturnType<typeof useZeroReadClient>;
    invalidate?: ReturnType<typeof useInvalidateZeroReadClient>;
  } = {};
  /** Expose the live hook state and render a compact text witness for assertions. */
  function Probe({
    datasetId = DATASET_A,
    viewer = VIEWER_A,
    enabled = true,
    query = {},
    allCompleted = true,
  }: typeof initial) {
    const result = useDatasetLeaderboard(datasetId, viewer, enabled, query, allCompleted);
    const zeroClient = useZeroReadClient();
    const invalidate = useInvalidateZeroReadClient();
    useEffect(() => {
      holder.current = result;
      holder.client = zeroClient;
      holder.invalidate = invalidate;
    });
    const summary = result.isPending
      ? "pending"
      : result.error
        ? `error:${result.error.message}`
        : result.data === null
          ? "unavailable"
          : result.data?.building
            ? "building"
            : `rows:${result.data?.items.map((r) => r.configuration.modelName).join(",") ?? ""}|prog:${result.data?.nearestIncompleteRound?.configuration.modelName ?? "none"}`;
    return <span data-testid="state">{summary}</span>;
  }
  /** Wrap the probe with the requested viewer identity. */
  const tree = (props: typeof initial) => {
    const viewer = props.viewer ?? VIEWER_A;
    sync.userId = viewer;
    return (
      <LiveQueryProvider client={client}>
        <IdentityProvider initialIdentity={{ userId: viewer, role: "contributor", displayName: viewer, canReview: false, email: `${viewer}@example.test` }}>
          <ZeroReadProvider>
            <Probe {...props} />
          </ZeroReadProvider>
        </IdentityProvider>
      </LiveQueryProvider>
    );
  };
  const view = render(tree(initial));
  return {
    ...view,
    get current() { return holder.current!; },
    get zeroClient() { return holder.client; },
    get invalidate() { return holder.invalidate!; },
    update: (next: typeof initial) => view.rerender(tree(next)),
  };
}

it("wipes warm cache, inactive offsets, held placeholder, and aborts in-flight REST on Zero withdrawal before Building and republish", async () => {
  enableZeroRuntime();
  connectTo("offline");
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false } },
  });
  const warmSnapshot: datasetApi.DatasetLeaderboardPage = { ...page, items: [makeRestRow("stale-warm")], total: 1, taskCount: 4 };
  const warmProgress: datasetApi.DatasetLeaderboardPage = {
    ...page, taskCount: 4, incompleteRoundTotal: 2, incompleteRoundOffset: 0, nearestIncompleteRound: makeRestProgress("held-stale"),
  };
  const unrelatedSnapshot: datasetApi.DatasetLeaderboardPage = { ...page, items: [makeRestRow("other-dataset")], total: 1 };
  const otherViewerSnapshot: datasetApi.DatasetLeaderboardPage = { ...page, items: [makeRestRow("other-viewer")], total: 1 };

  // Seed warm snapshot, inactive offset 1, held placeholder, plus unrelated dataset and viewer caches.
  client.setQueryData(["datasets", VIEWER_A, DATASET_A, "leaderboard", "snapshot"], warmSnapshot, { updatedAt: 0 });
  client.setQueryData(["datasets", VIEWER_A, DATASET_A, "leaderboard", "progress", 1, 20, 0, null], warmProgress, { updatedAt: 0 });
  client.setQueryData(["datasets", VIEWER_A, DATASET_A, "leaderboard", "progress", 0, 20, 0, HELD_KEY], warmProgress, { updatedAt: 0 });
  client.setQueryData(["datasets", VIEWER_A, DATASET_B, "leaderboard", "snapshot"], unrelatedSnapshot);
  client.setQueryData(["datasets", VIEWER_B, DATASET_A, "leaderboard", "snapshot"], otherViewerSnapshot);

  let resolveOldSnapshot!: (value: datasetApi.DatasetLeaderboardPage) => void;
  let resolveOldProgress!: (value: datasetApi.DatasetLeaderboardPage) => void;
  let resolveFreshSnapshot!: (value: datasetApi.DatasetLeaderboardPage) => void;
  let snapshotAborted = false;
  let progressAborted = false;

  const completedSpy = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard")
    .mockImplementationOnce((_id, signal) => new Promise((resolve) => {
      signal?.addEventListener("abort", () => { snapshotAborted = true; });
      resolveOldSnapshot = resolve;
    }))
    .mockImplementationOnce(() => new Promise((resolve) => { resolveFreshSnapshot = resolve; }));

  const progressSpy = vi.spyOn(datasetApi, "fetchDatasetLeaderboard")
    .mockImplementationOnce((_id, signal) => new Promise((resolve) => {
      signal?.addEventListener("abort", () => { progressAborted = true; });
      resolveOldProgress = resolve;
    }));

  // Mount while offline so stale warm REST cache starts both snapshot and progress fetches (with held placeholder active).
  const view = renderZeroLeaderboard(client, {
    datasetId: DATASET_A,
    viewer: VIEWER_A,
    query: { incompleteOffset: 0, missingLimit: 20, missingOffset: 0, heldRound: null as unknown as undefined },
  });
  await waitFor(() => expect(completedSpy).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(progressSpy).toHaveBeenCalledTimes(1));

  // Connect Zero and let a complete header take over.
  await act(async () => { connectTo("connected"); });
  await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: DATASET_A } }))).toBe(true));
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "zero-live-1"), "complete"); });
  act(() => { namesOf(["user-1"])([{ userId: "user-1", displayName: "Alice", role: "contributor" }], "complete"); });
  expect(screen.getByTestId("state")).toHaveTextContent("rows:zero-live-1|prog:none");

  // Withdraw the published header: immediate absence, aborted pre-withdrawal signals, and full scope reset.
  act(() => { boardOf(DATASET_A)(undefined, "complete"); });
  expect(screen.getByTestId("state")).toHaveTextContent("pending");
  expect(view.current.data).toBeUndefined();

  await waitFor(() => {
    expect(snapshotAborted).toBe(true);
    expect(progressAborted).toBe(true);
    expect(completedSpy).toHaveBeenCalledTimes(2);
  });
  expect(client.getQueryData(["datasets", VIEWER_A, DATASET_A, "leaderboard", "progress", 1, 20, 0, null])).toBeUndefined();
  expect(client.getQueryData(["datasets", VIEWER_A, DATASET_A, "leaderboard", "progress", 0, 20, 0, HELD_KEY])).toBeUndefined();
  expect(client.getQueryData(["datasets", VIEWER_A, DATASET_B, "leaderboard", "snapshot"])).toEqual(unrelatedSnapshot);
  expect(client.getQueryData(["datasets", VIEWER_B, DATASET_A, "leaderboard", "snapshot"])).toEqual(otherViewerSnapshot);

  // Resolving pre-withdrawal REST promises must never paint stale rows.
  await act(async () => {
    resolveOldSnapshot({ ...page, items: [makeRestRow("late-old-snapshot")], total: 1 });
    resolveOldProgress({ ...page, nearestIncompleteRound: makeRestProgress("late-old-progress"), incompleteRoundTotal: 1 });
    await Promise.resolve();
  });
  expect(screen.getByTestId("state")).toHaveTextContent("pending");

  // Fresh post-withdrawal REST returns Building with no extra progress fetch.
  await act(async () => { resolveFreshSnapshot({ ...page, building: true }); });
  await waitFor(() => expect(screen.getByTestId("state")).toHaveTextContent("building"));
  expect(progressSpy).toHaveBeenCalledTimes(1);

  // Zero republishes fresh rows directly over Building.
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "republished-2"), "complete"); });
  expect(screen.getByTestId("state")).toHaveTextContent("rows:republished-2|prog:none");
});

it("keeps completed rows visible while missing-task members load and falls back cleanly on mismatched ordinals", async () => {
  enableZeroRuntime();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false } } });
  const staleProgress: datasetApi.DatasetLeaderboardPage = {
    ...page, taskCount: 4, incompleteRoundTotal: 1, incompleteRoundOffset: 0, nearestIncompleteRound: makeRestProgress("stale-rest-prog"),
  };
  client.setQueryData(["datasets", VIEWER_A, DATASET_A, "leaderboard", "progress", 0, 20, 0, null], staleProgress);

  const completedSpy = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue({ ...page, items: [makeRestRow("rest-fresh")], total: 1, taskCount: 4 });
  const progressSpy = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue({
    ...page, taskCount: 4, incompleteRoundTotal: 1, incompleteRoundOffset: 0, nearestIncompleteRound: makeRestProgress("rest-fresh-prog"),
  });

  const view = renderZeroLeaderboard(client);
  await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: DATASET_A } }))).toBe(true));

  // Header arrives with an incomplete row: completed rows and progress shell render with progressPending, empty missingTasks, and zero REST calls.
  act(() => {
    boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "zero-complete", {
      incompleteRows: [makeZeroIncompleteRow("zero-inc", ROUND_ROW_A, [2, 5])],
    }), "complete");
  });
  expect(screen.getByTestId("state")).toHaveTextContent("rows:zero-complete|prog:zero-inc");
  expect(view.current.data?.nearestIncompleteRound?.missingTasks).toEqual([]);
  expect(view.current.progressPending).toBe(true);
  expect(completedSpy).not.toHaveBeenCalled();
  expect(progressSpy).not.toHaveBeenCalled();
  expect(streamSubjects()).toEqual([]);

  // Delivering the exact requested ordinals populates the missing tasks from Zero.
  act(() => { membersOf(DATASET_A, [2, 5])([makeZeroMember(2), makeZeroMember(5)], "complete"); });
  expect(screen.getByTestId("state")).toHaveTextContent("rows:zero-complete|prog:zero-inc");
  expect(view.current.data?.nearestIncompleteRound?.missingTasks.map((t) => t.name)).toEqual(["bench/task-2", "bench/task-5"]);
  expect(view.current.progressPending).toBe(false);
  expect(completedSpy).not.toHaveBeenCalled();

  // A mismatched/short ordinal reply drops Zero and resets stale REST progress before loading fresh REST.
  act(() => { membersOf(DATASET_A, [2, 5])([makeZeroMember(2)], "complete"); });
  await waitFor(() => expect(screen.getByTestId("state")).toHaveTextContent("rows:rest-fresh|prog:rest-fresh-prog"));
  expect(completedSpy).toHaveBeenCalledTimes(1);
  expect(progressSpy).toHaveBeenCalledTimes(1);
});

it("clamps vanished incomplete offsets on Zero and skips second REST offset fetch when aborted", async () => {
  enableZeroRuntime();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false } } });
  const view = renderZeroLeaderboard(client, { query: { incompleteOffset: 3, missingLimit: 20, missingOffset: 20 } });
  await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: DATASET_A } }))).toBe(true));

  act(() => {
    boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "zero-clamped", {
      incompleteRows: [makeZeroIncompleteRow("only-inc", ROUND_ROW_A, [7])],
    }), "complete");
  });
  act(() => { membersOf(DATASET_A, [7])([makeZeroMember(7)], "complete"); });
  expect(screen.getByTestId("state")).toHaveTextContent("rows:zero-clamped|prog:only-inc");
  expect(view.current.data?.incompleteRoundOffset).toBe(0);
  expect(view.current.data?.nearestIncompleteRound?.missingTaskOffset).toBe(0);

  // Switch to REST fallback and verify an aborted first progress fetch never starts the offset-clamped second fetch.
  const firstProgress = Promise.withResolvers<datasetApi.DatasetLeaderboardPage>();
  vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue({ ...page, items: [makeRestRow("rest-1")], total: 1 });
  const progressSpy = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockImplementationOnce(() => firstProgress.promise);
  act(() => { connectTo("offline"); });
  await waitFor(() => expect(progressSpy).toHaveBeenCalledTimes(1));

  // Cancel DATASET_A before resolving its first progress response with missing nearestIncompleteRound.
  await act(async () => {
    await client.cancelQueries({ queryKey: ["datasets", VIEWER_A, DATASET_A, "leaderboard"] });
    firstProgress.resolve({ ...page, incompleteRoundTotal: 1, incompleteRoundOffset: 3, nearestIncompleteRound: null });
    await Promise.resolve();
  });
  expect(progressSpy.mock.calls.filter(([id]) => id === DATASET_A)).toHaveLength(1);
});

it("guards explicit refetch and refreshProgress during reset, on Zero, and after scope change", async () => {
  enableZeroRuntime();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false } } });
  const completedSpy = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue({ ...page, items: [makeRestRow("rest-a")], total: 1 });
  const progressSpy = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue({ ...page, incompleteRoundTotal: 1, nearestIncompleteRound: makeRestProgress("rest-p") });

  const view = renderZeroLeaderboard(client);
  await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: DATASET_A } }))).toBe(true));
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "zero-live"), "complete"); });
  expect(screen.getByTestId("state")).toHaveTextContent("rows:zero-live|prog:none");

  // Explicit refetch and refreshProgress are no-ops while Zero is live.
  await act(async () => {
    await view.current.refetch();
    await view.current.refreshProgress();
  });
  expect(completedSpy).not.toHaveBeenCalled();
  expect(progressSpy).not.toHaveBeenCalled();

  // During withdrawal reset, explicit refetches do not fire before reset finishes.
  const cancelHold = Promise.withResolvers<void>();
  const cancelSpy = vi.spyOn(client, "cancelQueries").mockReturnValueOnce(cancelHold.promise);
  act(() => { boardOf(DATASET_A)(undefined, "complete"); });
  await act(async () => {
    await view.current.refetch();
    await view.current.refreshProgress();
  });
  expect(completedSpy).not.toHaveBeenCalled();
  cancelSpy.mockRestore();
  await act(async () => { cancelHold.resolve(); await Promise.resolve(); });
  await waitFor(() => expect(progressSpy).toHaveBeenCalledTimes(1));
  expect(completedSpy).toHaveBeenCalledTimes(1);

  // Awaited refetch must not continue to progress.refetch if the dataset changes while completed.refetch is in flight.
  const delayedRefetch = Promise.withResolvers<datasetApi.DatasetLeaderboardPage>();
  completedSpy.mockImplementationOnce(() => delayedRefetch.promise);
  const refreshPromise = view.current.refetch();
  await waitFor(() => expect(completedSpy).toHaveBeenCalledTimes(2));
  view.update({ datasetId: DATASET_B });
  await act(async () => {
    delayedRefetch.resolve({ ...page, items: [makeRestRow("late-refetch")], total: 1 });
    await refreshPromise;
  });
  // Only DATASET_A's initial progress call ran; the obsolete continuation was skipped.
  expect(progressSpy).toHaveBeenCalledTimes(1);
});

it.each(["dataset", "viewer"] as const)("discards delayed Zero and REST replies across %s switches and switching back", async (dimension) => {
  enableZeroRuntime();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false } } });
  const delayedRest = Promise.withResolvers<datasetApi.DatasetLeaderboardPage>();
  const completedSpy = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard")
    .mockImplementationOnce(() => delayedRest.promise)
    .mockResolvedValue({ ...page, items: [makeRestRow("fresh-b")], total: 1 });
  vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(page);

  const view = renderZeroLeaderboard(client, { datasetId: DATASET_A, viewer: VIEWER_A });
  await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: DATASET_A } }))).toBe(true));
  const oldBoard = boardOf(DATASET_A);
  act(() => {
    oldBoard(makeZeroHeader(DATASET_A, "old-a", {
      incompleteRows: [makeZeroIncompleteRow("old-inc", ROUND_ROW_A, [2])],
    }), "complete");
  });
  const oldMembers = membersOf(DATASET_A, [2]);

  // Switch scope while old ordinal window is pending.
  const nextProps = dimension === "dataset"
    ? { datasetId: DATASET_B, viewer: VIEWER_A }
    : { datasetId: DATASET_A, viewer: VIEWER_B };
  view.update(nextProps);
  await act(async () => {});
  const nextDataset = nextProps.datasetId;
  await waitFor(() => expect(sync.views.filter((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: nextDataset } })).length)
    .toBeGreaterThanOrEqual(dimension === "dataset" ? 1 : 2));

  act(() => { boardOf(nextDataset)(makeZeroHeader(nextDataset, "new-scope"), "complete"); });
  expect(screen.getByTestId("state")).toHaveTextContent("rows:new-scope|prog:none");

  // Releasing old header and old ordinal window callbacks must not disturb the new scope.
  act(() => {
    oldBoard(makeZeroHeader(DATASET_A, "stale-late-a"), "complete");
    oldMembers([makeZeroMember(2, "stale-task")], "complete");
  });
  expect(screen.getByTestId("state")).toHaveTextContent("rows:new-scope|prog:none");

  // Switching back to original scope waits for a fresh complete reply and ignores the old listener.
  view.update({ datasetId: DATASET_A, viewer: VIEWER_A });
  await act(async () => {});
  expect(screen.getByTestId("state")).toHaveTextContent("pending");
  act(() => { oldBoard(makeZeroHeader(DATASET_A, "stale-back"), "complete"); });
  expect(screen.getByTestId("state")).toHaveTextContent("pending");
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "fresh-back"), "complete"); });
  expect(screen.getByTestId("state")).toHaveTextContent("rows:fresh-back|prog:none");

  // Trigger REST on offline, switch away before it resolves, then resolve old REST promise.
  act(() => { connectTo("offline"); });
  await waitFor(() => expect(completedSpy).toHaveBeenCalledTimes(1));
  view.update(nextProps);
  await waitFor(() => expect(screen.getByTestId("state")).toHaveTextContent("rows:fresh-b|prog:none"));
  await act(async () => {
    delayedRest.resolve({ ...page, items: [makeRestRow("leaked-old-rest")], total: 1 });
    await Promise.resolve();
  });
  expect(screen.getByTestId("state")).toHaveTextContent("rows:fresh-b|prog:none");
});

it("handles disconnect/reconnect partial hold, fixed-clock double withdrawal, provider revocation, and offline remount", async () => {
  enableZeroRuntime();
  vi.spyOn(Date, "now").mockReturnValue(1_800_000_000_000);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false } } });
  const completedSpy = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard")
    .mockResolvedValueOnce({ ...page, items: [makeRestRow("after-disconnect")], total: 1 })
    .mockResolvedValueOnce({ ...page, items: [makeRestRow("after-withdraw-1")], total: 1 })
    .mockResolvedValueOnce({ ...page, items: [makeRestRow("after-withdraw-2")], total: 1 })
    .mockResolvedValueOnce({ ...page, items: [makeRestRow("after-provider-rev")], total: 1 })
    .mockResolvedValueOnce({ ...page, items: [makeRestRow("after-remount-offline")], total: 1 });
  vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(page);

  // Seed warm cache before Zero takes over.
  client.setQueryData(["datasets", VIEWER_A, DATASET_A, "leaderboard", "snapshot"], { ...page, items: [makeRestRow("pre-zero-warm")], total: 1 });

  const view = renderZeroLeaderboard(client);
  await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: DATASET_A } }))).toBe(true));
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "zero-1"), "complete"); });
  expect(screen.getByTestId("state")).toHaveTextContent("rows:zero-1|prog:none");

  // Disconnect resets pre-Zero warm cache and loads fresh REST.
  act(() => { connectTo("offline"); });
  expect(screen.getByTestId("state")).toHaveTextContent("pending");
  await waitFor(() => expect(screen.getByTestId("state")).toHaveTextContent("rows:after-disconnect|prog:none"));
  expect(completedSpy).toHaveBeenCalledTimes(1);

  // Reconnect holds REST through cached/partial reply until a complete Zero answer arrives.
  act(() => { connectTo("connected"); });
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "partial-ignored"), "cached"); });
  expect(screen.getByTestId("state")).toHaveTextContent("rows:after-disconnect|prog:none");
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "zero-2"), "complete"); });
  expect(screen.getByTestId("state")).toHaveTextContent("rows:zero-2|prog:none");

  // Same-tick withdrawal #1 at fixed Date.now(): clears cache and runs fresh REST.
  act(() => { boardOf(DATASET_A)(undefined, "complete"); });
  await waitFor(() => expect(screen.getByTestId("state")).toHaveTextContent("rows:after-withdraw-1|prog:none"));
  expect(completedSpy).toHaveBeenCalledTimes(2);

  // Republish and same-tick withdrawal #2 at identical Date.now(): distinct boundary triggers a fresh reset.
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "zero-3"), "complete"); });
  expect(screen.getByTestId("state")).toHaveTextContent("rows:zero-3|prog:none");
  act(() => { boardOf(DATASET_A)(undefined, "complete"); });
  await waitFor(() => expect(screen.getByTestId("state")).toHaveTextContent("rows:after-withdraw-2|prog:none"));
  expect(completedSpy).toHaveBeenCalledTimes(3);

  // Republish, then provider revocation: immediately masks and fetches fresh REST.
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "zero-4"), "complete"); });
  expect(screen.getByTestId("state")).toHaveTextContent("rows:zero-4|prog:none");
  act(() => { view.invalidate(view.zeroClient!); });
  expect(screen.getByTestId("state")).toHaveTextContent("pending");
  await waitFor(() => expect(screen.getByTestId("state")).toHaveTextContent("rows:after-provider-rev|prog:none"));
  expect(completedSpy).toHaveBeenCalledTimes(4);

  // Unmount while Zero is live, then remount while offline with warm pre-Zero cache: must reset and fetch fresh REST.
  view.unmount();
  const viewsBefore = sync.views.filter((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: DATASET_A } })).length;
  const second = renderZeroLeaderboard(client);
  await waitFor(() => expect(sync.views.filter((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: DATASET_A } })).length).toBeGreaterThan(viewsBefore));
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "zero-5"), "complete"); });
  expect(screen.getByTestId("state")).toHaveTextContent("rows:zero-5|prog:none");
  second.unmount();

  client.setQueryData(["datasets", VIEWER_A, DATASET_A, "leaderboard", "snapshot"], { ...page, items: [makeRestRow("stale-before-remount")], total: 1 });
  connectTo("offline");
  renderZeroLeaderboard(client);
  await waitFor(() => expect(screen.getByTestId("state")).toHaveTextContent("rows:after-remount-offline|prog:none"));
  expect(completedSpy).toHaveBeenCalledTimes(5);
});

it("handles superseded resets, 403 refusal, normalized 404, and 503 failure with recovery", async () => {
  enableZeroRuntime();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false } } });
  const firstCancel = Promise.withResolvers<void>();
  const cancelSpy = vi.spyOn(client, "cancelQueries").mockReturnValueOnce(firstCancel.promise);
  const forbidden = Object.assign(new Error("Forbidden"), { status: 403 });
  const completedSpy = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard")
    .mockRejectedValueOnce(forbidden)
    .mockResolvedValueOnce(undefined)
    .mockRejectedValueOnce(new Error("503 Service Unavailable"))
    .mockResolvedValueOnce({ ...page, items: [makeRestRow("recovered")], total: 1 });
  const progressSpy = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(page);

  const view = renderZeroLeaderboard(client);
  await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: DATASET_A } }))).toBe(true));
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "zero-initial"), "complete"); });

  // Withdrawal #1 holds on cancelQueries; republish + withdrawal #2 supersedes it before #1 completes.
  act(() => { boardOf(DATASET_A)(undefined, "complete"); });
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "zero-brief"), "complete"); });
  act(() => { boardOf(DATASET_A)(undefined, "complete"); });
  cancelSpy.mockRestore();
  await act(async () => { firstCancel.resolve(); await Promise.resolve(); });

  // First fresh REST returns 403 -> surfaces error with no leaked rows and no progress fetch.
  await waitFor(() => expect(screen.getByTestId("state")).toHaveTextContent("error:Forbidden"));
  expect(completedSpy).toHaveBeenCalledTimes(1);
  expect(progressSpy).not.toHaveBeenCalled();

  // Retry returns normalized 404 (undefined -> null) -> unavailable with no progress fetch.
  await act(async () => { await view.current.refetch(); });
  await waitFor(() => expect(screen.getByTestId("state")).toHaveTextContent("unavailable"));
  expect(progressSpy).not.toHaveBeenCalled();

  // Next retry fails with transient 503 -> surfaces error; following retry recovers cleanly.
  await act(async () => { await view.current.refetch(); });
  await waitFor(() => expect(screen.getByTestId("state")).toHaveTextContent("error:503 Service Unavailable"));
  await act(async () => { await view.current.refetch(); });
  await waitFor(() => expect(screen.getByTestId("state")).toHaveTextContent("rows:recovered|prog:none"));
});

it.each(["no-url", "skew", "hidden", "slow", "no-row"] as const)("falls back to REST on %s with conditional scores wake only while updating", async (mode) => {
  if (mode === "slow") vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  if (mode !== "no-url") enableZeroRuntime();
  if (mode === "hidden") { sync.connection = "connecting"; showDocument("hidden"); }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false } } });
  const completedSpy = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard")
    .mockResolvedValueOnce({ ...page, items: [makeRestRow(`rest-${mode}`)], total: 1, scoresUpdating: true })
    .mockResolvedValue({ ...page, items: [makeRestRow(`settled-${mode}`)], total: 1, scoresUpdating: false });
  vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue({ ...page, scoresUpdating: false });

  renderZeroLeaderboard(client);
  if (mode !== "no-url") {
    await act(async () => { await Promise.resolve(); });
    await act(async () => { await Promise.resolve(); });
  }
  if (mode === "skew") {
    await waitFor(() => expect(sync.options.length).toBeGreaterThan(0));
    act(() => { (sync.options[0].onUpdateNeeded as () => void)(); });
  }
  if (mode === "slow") {
    expect(screen.getByTestId("state")).toHaveTextContent("pending");
    await act(async () => { await vi.advanceTimersByTimeAsync(ZERO_WAIT_DEADLINE_MS); });
    vi.useRealTimers();
  }
  if (mode === "no-row") {
    await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: DATASET_A } }))).toBe(true));
    act(() => { boardOf(DATASET_A)(undefined, "complete"); });
  }

  await waitFor(() => expect(screen.getByTestId("state")).toHaveTextContent(`rows:rest-${mode}|prog:none`));
  expect(completedSpy).toHaveBeenCalledTimes(1);
  if (mode === "hidden") {
    // Hidden tabs keep their fallback on REST; once visible again, the live stream subscribes and settles on `scores`.
    act(() => { showDocument("visible"); });
    await waitFor(() => expect(streamSubjects()).toEqual([`leaderboard:${DATASET_A}`, "scores"]));
  } else {
    // On REST fallback while scoresUpdating is true, subscribe to both dataset and scores wakes.
    expect(streamSubjects()).toEqual([`leaderboard:${DATASET_A}`, "scores"]);
  }

  // Once settled, scores wake drops while the single dataset wake stays.
  await act(async () => { emitChange(["scores"]); });
  await waitFor(() => expect(screen.getByTestId("state")).toHaveTextContent(`rows:settled-${mode}|prog:none`));
  expect(streamSubjects()).toEqual([`leaderboard:${DATASET_A}`]);
});

it("renders valid empty Zero board and skips people.names when no attributed contributor ids exist", async () => {
  enableZeroRuntime();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false } } });
  const completedSpy = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard");

  const view = renderZeroLeaderboard(client);
  await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: DATASET_A } }))).toBe(true));

  act(() => {
    boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "unused", {
      completedRows: [],
      completeRoundCount: 0,
      incompleteRows: [],
    }), "complete");
  });
  expect(screen.getByTestId("state")).toHaveTextContent("rows:|prog:none");
  expect(view.current.data?.total).toBe(0);
  expect(view.current.data?.building).toBe(false);
  expect(completedSpy).not.toHaveBeenCalled();
  expect(sync.queries.filter((q) => typeof q === "object" && q !== null && "userIds" in q)).toEqual([]);
});

it("keeps over 1,000 Zero completed rows unclipped when allCompleted is true even with query.limit set", async () => {
  enableZeroRuntime();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false } } });
  const completedSpy = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard");
  const view = renderZeroLeaderboard(client, { query: { limit: 500, offset: 0 }, allCompleted: true });
  await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: DATASET_A } }))).toBe(true));

  const manyRows = Array.from({ length: 1002 }, (_, i) => makeZeroCompletedRow("gpt-5", "user-1", i + 1));
  act(() => {
    boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "gpt-5", { completedRows: manyRows, completeRoundCount: 1002 }), "complete");
  });
  expect(view.current.data?.items).toHaveLength(1002);
  expect(view.current.data?.total).toBe(1002);
  expect(completedSpy).not.toHaveBeenCalled();
});

it("keeps REST enabled across completed retry after a progress 403 until progress succeeds and Zero takes over", async () => {
  enableZeroRuntime();
  sync.connection = "disconnected";
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false } } });
  const denied = Object.assign(new Error("Progress forbidden"), { status: 403 });
  let progressCalls = 0;
  let progressAborted = false;
  const completedRetry = Promise.withResolvers<datasetApi.DatasetLeaderboardPage>();
  const progressRetry = Promise.withResolvers<datasetApi.DatasetLeaderboardPage>();
  let completedCalls = 0;
  const completedSpy = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockImplementation(() => {
    completedCalls += 1;
    if (completedCalls === 1) return Promise.resolve({ ...page, items: [makeRestRow("rest-v1")], total: 1, taskCount: 4 });
    return completedRetry.promise;
  });
  const progressSpy = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockImplementation((_id, signal) => {
    progressCalls += 1;
    if (progressCalls === 1) return Promise.reject(denied);
    signal?.addEventListener("abort", () => { progressAborted = true; });
    return progressRetry.promise;
  });

  const view = renderZeroLeaderboard(client, { allCompleted: true });
  await waitFor(() => expect(view.current.isError).toBe(true));
  expect(view.current.error?.message).toBe("Progress forbidden");
  expect(completedSpy).toHaveBeenCalledTimes(1);
  expect(progressSpy).toHaveBeenCalledTimes(1);

  // Zero connects with a valid header while progress still holds its persistent 403 refusal.
  act(() => { connectTo("connected"); });
  await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: DATASET_A } }))).toBe(true));
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "zero-after-recovery"), "complete"); });
  expect(view.current.isError).toBe(true);
  expect(view.current.data).toBeUndefined();

  // Completed retry succeeds BEFORE progress retry settles: REST must stay enabled so progress is not cancelled and can clear its 403.
  const refetchDone = view.current.refetch();
  await act(async () => {
    completedRetry.resolve({ ...page, items: [makeRestRow("rest-v2")], total: 1, taskCount: 4 });
    await Promise.resolve();
  });
  await waitFor(() => expect(progressSpy).toHaveBeenCalledTimes(2));
  expect(progressAborted).toBe(false);

  await act(async () => {
    progressRetry.resolve({ ...page, nearestIncompleteRound: makeRestProgress("rest-prog"), incompleteRoundTotal: 1, taskCount: 4 });
    await refetchDone;
  });
  await waitFor(() => expect(view.current.isError).toBe(false));
  expect(view.current.data?.items[0]?.configuration.modelName).toBe("zero-after-recovery");
});

it("prefers the access refusal error over an unrelated 503 on the sibling section", async () => {
  enableZeroRuntime();
  sync.connection = "disconnected";
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false } } });
  const denied = Object.assign(new Error("Progress forbidden"), { status: 403 });
  const outage = Object.assign(new Error("Upstream 503"), { status: 503 });
  let completedCalls = 0;
  vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockImplementation(async () => {
    completedCalls += 1;
    if (completedCalls === 1) return { ...page, items: [makeRestRow("rest-v1")], total: 1, taskCount: 4 };
    throw outage;
  });
  vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockRejectedValue(denied);

  const view = renderZeroLeaderboard(client, { allCompleted: true });
  await waitFor(() => expect(view.current.isError).toBe(true));
  expect(view.current.error?.message).toBe("Progress forbidden");

  await act(async () => { await view.current.refetch(); });
  expect(view.current.isError).toBe(true);
  expect(view.current.data).toBeUndefined();
  expect(view.current.error?.message).toBe("Progress forbidden");
});

it("skips progress refetch continuation when Zero takes ownership before passive effects run", async () => {
  enableZeroRuntime();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false } } });
  const deferredCompleted = Promise.withResolvers<datasetApi.DatasetLeaderboardPage>();
  let completedCalls = 0;
  vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockImplementation(() => {
    completedCalls += 1;
    if (completedCalls === 1) return Promise.resolve({ ...page, items: [makeRestRow("rest-v1")], total: 1, taskCount: 4 });
    return deferredCompleted.promise;
  });
  const progressSpy = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue({ ...page, taskCount: 4 });

  const holder: { current?: ReturnType<typeof useDatasetLeaderboard> } = {};
  let resolvedInLayout = false;
  /** Resolve the pending completed refetch during layout commit (before passive useEffect runs) once Zero takes over. */
  function Harness() {
    const result = useDatasetLeaderboard(DATASET_A, VIEWER_A, true, {}, true);
    const model = result.data?.items[0]?.configuration.modelName;
    useLayoutEffect(() => {
      holder.current = result;
      if (model === "zero-owned" && !resolvedInLayout) {
        resolvedInLayout = true;
        deferredCompleted.resolve({ ...page, items: [makeRestRow("rest-v2")], total: 1, taskCount: 4 });
      }
    });
    return <p>{model ?? "none"}</p>;
  }
  render(
    <LiveQueryProvider client={client}>
      <IdentityProvider initialIdentity={{ userId: VIEWER_A, role: "contributor", displayName: "Alice", canReview: false }}>
        <ZeroReadProvider><Harness /></ZeroReadProvider>
      </IdentityProvider>
    </LiveQueryProvider>,
  );

  await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: DATASET_A } }))).toBe(true));
  act(() => { boardOf(DATASET_A)(undefined, "complete"); });
  await waitFor(() => expect(progressSpy).toHaveBeenCalledTimes(1));

  const refetchDone = holder.current!.refetch();
  await waitFor(() => expect(completedCalls).toBe(2));
  const actEnv = globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean };
  const prevAct = actEnv.IS_REACT_ACT_ENVIRONMENT;
  actEnv.IS_REACT_ACT_ENVIRONMENT = false;
  try {
    boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "zero-owned"), "complete");
    await refetchDone;
  } finally {
    actEnv.IS_REACT_ACT_ENVIRONMENT = prevAct;
  }
  await act(async () => { await Promise.resolve(); });

  expect(resolvedInLayout).toBe(true);
  expect(progressSpy).toHaveBeenCalledTimes(1);
  expect(holder.current!.data?.items[0]?.configuration.modelName).toBe("zero-owned");
});

it.each([
  { label: "incompleteOffset", next: { query: { incompleteOffset: 1 }, allCompleted: true } },
  { label: "heldRound", next: { query: { heldRound: HELD_KEY }, allCompleted: true } },
  { label: "allCompleted", next: { query: {}, allCompleted: false } },
] as const)("skips obsolete progress refetch continuation when $label changes while completed refetch is pending", async ({ next }) => {
  enableZeroRuntime();
  sync.connection = "disconnected";
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 30_000, refetchOnWindowFocus: false } } });
  const deferredCompleted = Promise.withResolvers<datasetApi.DatasetLeaderboardPage>();
  let completedCalls = 0;
  vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockImplementation(() => {
    completedCalls += 1;
    if (completedCalls === 1) return Promise.resolve({ ...page, items: [makeRestRow("rest-v1")], total: 1, taskCount: 4 });
    return deferredCompleted.promise;
  });
  const progressSpy = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue({ ...page, taskCount: 4 });
  /** Count only `section: "progress"` requests so non-snapshot mode (`allCompleted: false`) is distinguished cleanly. */
  const progressCalls = () => progressSpy.mock.calls.filter(([, , q]) => q?.section === "progress").length;

  const view = renderZeroLeaderboard(client, { query: {}, allCompleted: true });
  await waitFor(() => expect(progressCalls()).toBe(1));

  // Start an explicit REST refetch, then switch progressKey/allCompleted before completed resolves.
  const refetchDone = view.current.refetch();
  await waitFor(() => expect(completedCalls).toBe(2));
  act(() => { view.update({ query: next.query, allCompleted: next.allCompleted }); });
  if (next.allCompleted) await waitFor(() => expect(progressCalls()).toBe(2));
  const callsBeforeResolve = progressCalls();

  await act(async () => {
    deferredCompleted.resolve({ ...page, items: [makeRestRow("rest-v2")], total: 1, taskCount: 4 });
    await refetchDone;
  });

  // Resolving the obsolete completed refetch must not issue a progress refetch for the previous query/mode.
  expect(progressCalls()).toBe(callsBeforeResolve);
});

it("keeps a stable Zero snapshot data reference across rerenders in useDatasetLeaderboardSnapshot", async () => {
  enableZeroRuntime();
  const seen: unknown[] = [];
  /** Capture each rendered `data` identity for a live Zero snapshot read. */
  function Probe({ tick }: { tick: number }) {
    const snap = useDatasetLeaderboardSnapshot(DATASET_A, VIEWER_A, true);
    seen.push({ tick, data: snap.data });
    return <p>{snap.data?.items[0]?.configuration.modelName ?? "pending"}</p>;
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrap = (tick: number) => (
    <LiveQueryProvider client={client}>
      <IdentityProvider initialIdentity={{ userId: VIEWER_A, role: "contributor", displayName: "Alice", canReview: false }}>
        <ZeroReadProvider><Probe tick={tick} /></ZeroReadProvider>
      </IdentityProvider>
    </LiveQueryProvider>
  );
  const view = render(wrap(0));
  await waitFor(() => expect(boardOf(DATASET_A)).toBeDefined());
  act(() => { boardOf(DATASET_A)(makeZeroHeader(DATASET_A, "stable-model"), "complete"); });
  expect(await screen.findByText("stable-model")).toBeInTheDocument();
  const before = (seen.at(-1) as { data: unknown }).data;
  view.rerender(wrap(1));
  const after = (seen.at(-1) as { data: unknown }).data;
  expect(after).toBe(before);
});

it("selects filtered round contributors and gap members before paging the Zero header", async () => {
  enableZeroRuntime();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  const rest = reads();
  const view = renderZeroLeaderboard(client, { query: { filters: { competitor_kind: "team" } } });
  await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: DATASET_A } }))).toBe(true));
  act(() => boardOf()(makeZeroHeader(DATASET_A, "legacy"), "complete"));
  expect(screen.getByTestId("state")).toHaveTextContent("building");
  expect(rest.completed).not.toHaveBeenCalled();
  const solo = makeZeroCompletedRow("solo", "user-1");
  const done = makeZeroCompletedRow("done", "user-2");
  const first = makeZeroIncompleteRow("first");
  const partial = makeZeroIncompleteRow("partial", "edd0bd3f-cd1b-43df-94b6-dd3528b9a7ba", [3], "user-2");
  const team = { workflow_enriched: true, competitor_kind: "team", step_scores: { build: 0.7 },
    team: { label: "Astra", seats: [{ name: "developer", model: "Astra", role: "builder", labels: { rung: "high" },
      cli: "codex", effective_reasoning: "medium" }] } };
  act(() => boardOf()(makeZeroHeader(DATASET_A, "unused", {
    completeRoundCount: 2,
    completedRows: [{ ...solo, publicRow: { ...solo.publicRow, competitor_kind: "single", workflow_enriched: true } },
      { ...done, publicRow: { ...done.publicRow, ...team } }],
    incompleteRows: [{ ...first, publicRow: { ...first.publicRow, competitor_kind: "single", workflow_enriched: true } },
      { ...partial, publicRow: { ...partial.publicRow, ...team } }],
  }), "complete"));
  expect(screen.getByTestId("state")).toHaveTextContent("rows:done|prog:partial");
  act(() => {
    membersOf(DATASET_A, [3])([makeZeroMember(3)], "complete");
    namesOf(["user-2"])([{ userId: "user-2", displayName: "Alice", role: "contributor" }], "complete");
  });
  expect(view.current.data).toMatchObject({ total: 1, items: [{ rank: 2, contributors: [{ name: "Alice" }] }],
    nearestIncompleteRound: { missingTasks: [{ name: "bench/task-3" }] } });
  for (const filters of [{ step: "build", min_score: 0.7 }, ...[
    { seat: ["developer"] }, { role: ["builder"] }, { labels: { rung: ["high"] } },
    { model: ["Astra"] }, { reasoning: ["medium"] }, { harness: ["codex"] },
  ].map(predicate => ({ seat_filters: [predicate] }))]) {
    view.update({ query: { filters } });
    expect(view.current.data).toMatchObject({ total: 1, items: [{ rank: 2 }], incompleteRoundTotal: 1 });
  }
  expect(rest.completed).not.toHaveBeenCalled();
  expect(rest.progress).not.toHaveBeenCalled();
});
