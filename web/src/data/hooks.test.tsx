import { focusManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  type AgentRosterEntry,
  type AgentVerdict,
  ComparisonGateRunError,
  type ModelEndpoint,
  type Page,
  type TaskSummary,
} from "@/contracts";

import * as fixtures from "./fixtures";
import { trialDetail } from "./trial.test-support";
import * as api from "./client";
import * as authoringApi from "./authoring-client";
import * as datasetApi from "./dataset-client";
import * as forkComparisonApi from "./fork-comparison-client";
import * as streamApi from "./trial-stream";
import { settingsLayout } from "./layouts";
import type { RunLaunchRequest } from "./run-setup";
import { LISTING_DEADLINE_MS } from "@/lib/harness-versions";
import { createQueryClient } from "@/lib/query-client";
import { MODULE_REGISTRY } from "@/modules/registry";

import { emitChange, installFakeEventSource, LiveQueryProvider, streamSubjects } from "@/lib/live-events.test-support";
import {
  queryKeys,
  summarizeArguments,
  transcriptFromAtif,
  useAgentRoster,
  useDatasetLeaderboard,
  useForkComparison,
  useLiveTranscript,
  usePickerRoster,
  usePlatformRun,
  useTaskList,
  useTaskRuns,
  useVault,
  useWorkspace,
  type NavigationIntents,
} from "./hooks";
/**
 * `useWorkspace` is the host's data layer: five queries, six mutations, and
 * the two envelopes `ModuleHost` consumes. The parts worth testing are the
 * ones a module can observe:
 *
 *   • `enabled` gating -- a task with no run must resolve `transcript` and
 *     `grade` to undefined *without* getting stuck loading, because a
 *     disabled query is pending forever;
 *   • the `actions` envelope's referential stability, which is what stops
 *     every module re-rendering on every mutation status transition;
 *   • invalidation -- a write has to be visible to the next read.
 */

function wrapper({ gcTime = 0 }: { gcTime?: number } = {}) {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime, staleTime: 0 },
      mutations: { retry: false },
    },
  });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <LiveQueryProvider client={client}>
      {children}
    </LiveQueryProvider>
  );
  return { client, Wrapper };
}

const intents: NavigationIntents = {
  openTrial: vi.fn(),
  openCriterion: vi.fn(),
};
const SUBMITTED_AT = "2026-08-19T09:00:00Z";

beforeEach(() => {
  window.localStorage.clear();
  installFakeEventSource();
});
afterEach(() => vi.unstubAllGlobals());

it.each([
  { change: "the second page fails once", kind: "unavailable" },
  { change: "a row is inserted between pages", kind: "inserted" },
  { change: "a queued row starts between pages", kind: "started" },
  { change: "a purge and queued launch keep the same total between pages", kind: "purged" },
  { change: "the same boundary moves on every read", kind: "unstable" },
] as const)("handles a task run history read when $change", async ({ kind }) => {
  const task = { ...fixtures.task, id: "22222222-2222-4222-8222-222222222222" };
  const first = {
    trial_id: "7111a3c9-7bea-4ca9-af72-7dc8013d7293",
    task_id: task.id,
    task_version: 2,
    agent_name: "codex",
    model_name: null,
    exception_type: null,
    started_at: "2026-11-20T12:00:00Z",
    finished_at: "2026-11-20T12:01:00Z",
    cost_usd: 1,
  };
  const older = {
    ...first,
    trial_id: "c367862a-2b74-4640-84ad-7750c18e9fcd",
    task_id: "a9c57292-94df-4693-a799-fee3d3c73b78",
    task_version: 1,
    started_at: "2026-10-01T12:00:00Z",
    finished_at: "2026-10-01T12:01:00Z",
  };
  const inserted = {
    ...first,
    trial_id: "bd6763a1-3ee2-44da-9a01-ced3ca3e5ff3",
    started_at: "2026-11-10T12:00:00Z",
    finished_at: "2026-11-10T12:01:00Z",
  };
  const started = {
    ...older,
    started_at: "2026-11-22T12:00:00Z",
    finished_at: null,
  };
  const queued = {
    ...first,
    trial_id: "c8440b30-60f1-4f05-bd8c-949ed2006439",
    started_at: null,
    finished_at: null,
  };
  const movesBoundary = kind === "purged" || kind === "unstable";
  const initialRows = movesBoundary ? [first, inserted, older] : [first, older];
  const limit = movesBoundary ? 2 : 1;
  const finalRows = {
    unavailable: [first, older],
    inserted: [first, inserted, older],
    started: [started, first],
    purged: [inserted, older, queued],
    unstable: [inserted, older, queued],
  }[kind];
  const trialOffsets: number[] = [];
  let restarted = false;
  let secondPageChanged = false;
  vi.stubGlobal("fetch", vi.fn(async (request: string) => {
    const url = new URL(request, "https://example.test");
    if (url.pathname.endsWith("/versions")) {
      return Response.json({ items: [], total: 0, limit: 50, offset: 0 });
    }
    const offset = Number(url.searchParams.get("offset"));
    trialOffsets.push(offset);
    if (offset === 0 && secondPageChanged) restarted = true;
    if (offset > 0 && !secondPageChanged) {
      secondPageChanged = true;
      if (kind === "unavailable") {
        return Response.json({ detail: "Service unavailable" }, { status: 503 });
      }
    }
    const changed = kind === "unstable" ? offset > 0 : secondPageChanged;
    const rows = changed ? finalRows : initialRows;
    return Response.json({ items: rows.slice(offset, offset + limit), total: rows.length, limit, offset });
  }));
  const client = createQueryClient();
  client.setQueryDefaults(queryKeys.taskRuns(task.id, "u1"), { retryDelay: movesBoundary ? 60_000 : 0, gcTime: 0 });
  const { result } = renderHook(() => useTaskRuns(task, "u1", true), {
    wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });

  await waitFor(() => expect(result.current.isPending).toBe(false));
  if (kind === "unstable") {
    expect(result.current.error?.message).toBe("Task run history changed while loading");
    expect(result.current.data).toBeUndefined();
  } else {
    expect(result.current.data?.items.map((run) => run.trialId)).toEqual(finalRows.map((run) => run.trial_id));
  }
  if (movesBoundary) expect(trialOffsets).toEqual([0, 1, 0, 1]);
  expect(restarted).toBe(true);
});

it("clears cached task runs after one forbidden read when visibility is revoked", async () => {
  const task = { ...fixtures.task, id: "22222222-2222-4222-8222-222222222222" };
  const key = queryKeys.taskRuns(task.id, "u1");
  const trialId = "7111a3c9-7bea-4ca9-af72-7dc8013d7293";
  const readTrials = vi.fn()
    .mockImplementation(async () => Response.json({ detail: "Trial history is forbidden" }, { status: 403 }))
    .mockImplementationOnce(async () => Response.json({
      items: [{
        trial_id: trialId, task_id: task.id, task_version: 2, agent_name: "codex",
        model_name: null, exception_type: null, started_at: null, finished_at: null, cost_usd: null,
      }],
      total: 1, limit: 50, offset: 0,
    }));
  vi.stubGlobal("fetch", vi.fn(async (request: string) =>
    new URL(request, "https://example.test").pathname.endsWith("/versions")
      ? Response.json({ items: [], total: 0, limit: 50, offset: 0 })
      : readTrials(),
  ));
  const client = createQueryClient();
  client.setQueryDefaults(key, { retryDelay: 0, gcTime: 0 });
  const { result } = renderHook(() => useTaskRuns(task, "u1", true), {
    wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  await waitFor(() => expect(result.current.data?.items[0].trialId).toBe(trialId));

  await act(async () => { await result.current.refetch(); });

  await waitFor(() => expect(result.current.error).toMatchObject({ status: 403 }));
  expect(readTrials).toHaveBeenCalledTimes(2);
  expect(result.current.data).toBeUndefined();
  expect(client.getQueryData(key)).toBeUndefined();
});

describe("queryKeys", () => {
  it("nests trial keys under the trial and criteria under the task", () => {
    expect(queryKeys.taskList("u1", 0, 50)).toEqual([
      "tasks",
      "u1",
      0,
      50,
      "",
      "",
      "",
    ]);
    expect(
      queryKeys.taskList("u1", 0, 50, {
        contributorId: "u1",
        provenance: "contributed",
      }),
    ).toEqual(["tasks", "u1", 0, 50, "u1", "contributed", ""]);
    expect(
      queryKeys.taskList("u1", 0, 50, {
        contributorId: "u1",
        provenance: "benchmark_reference",
        forked: true,
      }),
    ).toEqual(["tasks", "u1", 0, 50, "u1", "benchmark_reference", "forked"]);
    expect(queryKeys.task("t1")).toEqual(["task", "t1"]);
    expect(queryKeys.criteria("t1")).toEqual(["task", "t1", "criteria"]);
    expect(queryKeys.trials("t1")).toEqual(["task", "t1", "trials"]);
    expect(queryKeys.transcript("r1", "u1")).toEqual(["trial", "r1", "u1", "transcript"]);
    expect(queryKeys.grade("r1", "u1")).toEqual(["trial", "r1", "u1", "grade"]);
    expect(queryKeys.agents("u1")).toEqual(["agents", "u1"]);
    expect(queryKeys.credentials("u1")).toEqual(["credentials", "u1"]);
    expect(queryKeys.job("j1", "u1")).toEqual(["job", "j1", "u1"]);
    expect(queryKeys.draftAuthoring("d1", "u1")).toEqual([
      "draft",
      "d1",
      "u1",
      "authoring",
    ]);
    expect(queryKeys.forkComparisonDraft("d1", "u1")).toEqual([
      "draft",
      "d1",
      "u1",
      "comparison-draft",
    ]);
    expect(
      queryKeys.forkComparisonParent("t1", "sha256:parent", "u1"),
    ).toEqual(["task", "t1", "sha256:parent", "u1", "comparison-parent"]);
  });

  /** Invalidating the task must not blow away the criteria cache and vice versa. */
  it("keeps criteria under the task prefix so a task invalidation reaches it", () => {
    expect(queryKeys.criteria("t1").slice(0, 2)).toEqual(queryKeys.task("t1"));
  });
});

describe("useDatasetLeaderboard", () => {
  // The focus and rounds-header cases are in dataset-leaderboard-live.test.tsx.
  // Code review, PR 1140: a page read while a family was queued said "updating"
  // and was never read again, so the open page kept the pre-projection rows.
  it.each([
    [true, ["leaderboard:dataset-1", "scores"]],
    [false, ["leaderboard:dataset-1"]],
  ])("re-reads the leaderboard on the score drain while its scores are updating (%s)", async (updating, subjects) => {
    vi.useFakeTimers();
    try {
      const read = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue({ ...{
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
    }, scoresUpdating: updating });
      const { client, Wrapper } = wrapper({ gcTime: Infinity });
      const mounted = renderHook(
        () => useDatasetLeaderboard("dataset-1", "dev-contributor"),
        { wrapper: Wrapper },
      );
      await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
      expect(read).toHaveBeenCalledTimes(1);
      expect(streamSubjects()).toEqual(subjects);
      if (updating) {
        await act(async () => { emitChange(["scores"]); await vi.advanceTimersByTimeAsync(1); });
        expect(read).toHaveBeenCalledTimes(2);
      }
      mounted.unmount();
      client.clear();
    } finally {
      vi.useRealTimers();
    }
  });

  // Code review, PR 1140: with every completed round inline, progress is its own
  // query, so it must re-read with the completed page or its round state goes stale.
  it.each([
    ["the completed page", true, false],
    ["progress itself", false, true],
  ])("re-reads both sections on the score drain while %s says scores are updating", async (_name, completedUpdating, progressUpdating) => {
    vi.useFakeTimers();
    try {
      const completed = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue({ ...{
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
    }, scoresUpdating: completedUpdating });
      const progress = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue({ ...{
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
    }, scoresUpdating: progressUpdating });
      const { client, Wrapper } = wrapper({ gcTime: Infinity });
      const mounted = renderHook(
        () => useDatasetLeaderboard("dataset-1", "dev-contributor", true, {}, true),
        { wrapper: Wrapper },
      );
      await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
      expect(progress).toHaveBeenCalledTimes(1);
      expect(streamSubjects()).toEqual(["leaderboard:dataset-1", "scores"]);
      await act(async () => { emitChange(["scores"]); await vi.advanceTimersByTimeAsync(1); });
      expect(progress).toHaveBeenCalledTimes(2);
      // A finished last pending round adds one to the completed table, so that page re-reads even
      // when only progress reported the drain.
      expect(completed, "RED-WITNESS score drain: the completed page re-reads").toHaveBeenCalledTimes(2);
      mounted.unmount();
      client.clear();
    } finally {
      vi.useRealTimers();
    }
  });

  it("can fetch every completed round as one inline result", async () => {
    const fetchOne = vi.spyOn(datasetApi, "fetchDatasetLeaderboard");
    const fetchAll = vi
      .spyOn(datasetApi, "fetchAllDatasetLeaderboard")
      .mockResolvedValue(undefined);
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      () => useDatasetLeaderboard("dataset-1", "dev-contributor", true, {}, true),
      { wrapper: Wrapper },
    );
    try {
      await waitFor(() => expect(fetchAll).toHaveBeenCalledTimes(1));
      expect(fetchOne).not.toHaveBeenCalled();
    } finally {
      mounted.unmount();
      client.clear();
    }
  });

  it.each([false, true])("preserves refetch return and throwOnError=%s for progress failures", async (throwOnError) => {
    const page: datasetApi.DatasetLeaderboardPage = {
      items: [], total: 0, limit: 1000, offset: 0, taskCount: 480,
      incompleteRoundTotal: 0, incompleteRoundOffset: 0, nearestIncompleteRound: null,
    };
    const snapshot = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(page);
    const progress = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(page);
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(() => useDatasetLeaderboard("dataset-1", "dev-contributor", true, {}, true), { wrapper: Wrapper });
    try {
      await waitFor(() => expect(mounted.result.current.progressPending).toBe(false));
      const error = new Error("Progress temporarily unavailable");
      progress.mockRejectedValue(error);
      await act(async () => {
        const refresh = mounted.result.current.refetch({ throwOnError, cancelRefetch: false });
        if (throwOnError) await expect(refresh).rejects.toBe(error);
        else expect(await refresh).toMatchObject({ data: page, isSuccess: true });
      });
      expect(snapshot).toHaveBeenCalledTimes(2);
      expect(progress).toHaveBeenCalledTimes(2);
      await waitFor(() => expect(mounted.result.current.progressError).toBe(error));
      expect(mounted.result.current.data).toEqual(page);
    } finally {
      mounted.unmount(); client.clear();
    }
  });

  it("skips secondary progress reads while building, including on manual refetch", async () => {
    const building: datasetApi.DatasetLeaderboardPage = {
      items: [], total: 0, limit: 1000, offset: 0, taskCount: 0,
      incompleteRoundTotal: 0, incompleteRoundOffset: 0, nearestIncompleteRound: null,
      building: true,
    };
    const snapshot = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(building);
    const progress = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(building);
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      () => useDatasetLeaderboard("dataset-1", "dev-contributor", true, { incompleteOffset: 2 }, true),
      { wrapper: Wrapper },
    );
    try {
      await waitFor(() => expect(mounted.result.current.data?.building).toBe(true));
      expect(progress).not.toHaveBeenCalled();
      await act(async () => { await mounted.result.current.refetch(); });
      expect(snapshot).toHaveBeenCalledTimes(2);
      expect(progress).not.toHaveBeenCalled();
    } finally {
      mounted.unmount(); client.clear();
    }
  });

  it("propagates building=true from the progress query over a loaded completed snapshot", async () => {
    const completed: datasetApi.DatasetLeaderboardPage = {
      items: [{
        configuration: {
          digest: "sha256:a", modelProvider: "openai", modelName: "gpt-5", modelQuantization: null,
          harness: "codex", harnessVersion: "0.100.0", reasoningEffort: "high", agentOptions: {}, judges: [],
        },
        contributors: [], roundNumber: 1, score: 0.8, completedAt: "2026-12-01T00:00:00Z", taskCount: 4,
        costUsd: null, costCoveredTasks: 0, runtimeSeconds: null, runtimeCoveredTasks: 0,
        attemptCount: 4, importedTaskCount: 0, olderVersionTaskCount: 0,
        roundId: null, latestAnalysisId: null,
      }],
      total: 1, limit: 1000, offset: 0, taskCount: 4,
      incompleteRoundTotal: 0, incompleteRoundOffset: 0, nearestIncompleteRound: null,
      building: false,
    };
    const buildingProgress: datasetApi.DatasetLeaderboardPage = {
      items: [], total: 0, limit: 20, offset: 0, taskCount: 0,
      incompleteRoundTotal: 0, incompleteRoundOffset: 0, nearestIncompleteRound: null,
      building: true,
    };
    vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(completed);
    vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(buildingProgress);
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      () => useDatasetLeaderboard("dataset-1", "dev-contributor", true, {}, true),
      { wrapper: Wrapper },
    );
    try {
      await waitFor(() => expect(mounted.result.current.data?.building).toBe(true));
      expect(mounted.result.current.data?.items).toEqual([]);
      expect(mounted.result.current.data?.total).toBe(0);
    } finally {
      mounted.unmount(); client.clear();
    }
  });

  it("does not let an older, errored, or placeholder progress Building response hide a finished snapshot", async () => {
    let now = 1_000;
    const clock = vi.spyOn(Date, "now").mockImplementation(() => now);
    const completed: datasetApi.DatasetLeaderboardPage = {
      items: [{
        configuration: {
          digest: "sha256:a", modelProvider: "openai", modelName: "gpt-5", modelQuantization: null,
          harness: "codex", harnessVersion: "0.100.0", reasoningEffort: "high", agentOptions: {}, judges: [],
        },
        contributors: [], roundNumber: 1, score: 0.8, completedAt: "2026-12-01T00:00:00Z", taskCount: 4,
        costUsd: null, costCoveredTasks: 0, runtimeSeconds: null, runtimeCoveredTasks: 0,
        attemptCount: 4, importedTaskCount: 0, olderVersionTaskCount: 0,
        roundId: null, latestAnalysisId: null,
      }],
      total: 1, limit: 1000, offset: 0, taskCount: 4,
      incompleteRoundTotal: 0, incompleteRoundOffset: 0, nearestIncompleteRound: null,
      building: false,
    };
    const buildingProgress: datasetApi.DatasetLeaderboardPage = {
      items: [], total: 0, limit: 20, offset: 0, taskCount: 0,
      incompleteRoundTotal: 0, incompleteRoundOffset: 0, nearestIncompleteRound: null,
      building: true,
    };
    vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(completed);
    const progressRead = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockImplementation(async () => {
      now += 100;
      return buildingProgress;
    });
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      ({ heldRound }: { heldRound?: datasetApi.DatasetLeaderboardQuery["heldRound"] }) =>
        useDatasetLeaderboard("dataset-1", "dev-contributor", true, heldRound ? { heldRound } : {}, true),
      { wrapper: Wrapper, initialProps: { heldRound: undefined as datasetApi.DatasetLeaderboardQuery["heldRound"] } },
    );
    try {
      await waitFor(() => expect(mounted.result.current.data?.building).toBe(true));

      // A failed progress refresh must not keep hiding the completed snapshot or retry control.
      const error = new Error("Progress offline");
      progressRead.mockRejectedValueOnce(error);
      await act(async () => { await mounted.result.current.refreshProgress(); });
      await waitFor(() => expect(mounted.result.current.progressError).toBe(error));
      expect(mounted.result.current.data?.building).toBe(false);
      expect(mounted.result.current.data?.items).toHaveLength(1);

      // Recover progress back to Building, then switch heldRound while the new progress key is pending.
      progressRead.mockResolvedValueOnce(buildingProgress);
      now += 100;
      await act(async () => { await mounted.result.current.refreshProgress(); });
      await waitFor(() => expect(mounted.result.current.data?.building).toBe(true));

      progressRead.mockImplementationOnce(() => new Promise(() => {}));
      mounted.rerender({ heldRound: { config_digest: "sha256:a", round_pool: "default", round_number: 1 } });
      await waitFor(() => expect(mounted.result.current.progressPlaceholder).toBe(true));
      expect(mounted.result.current.data?.building).toBe(false);
      expect(mounted.result.current.data?.items).toHaveLength(1);

      // Switch back to the unheld key with Building cached, then advance completed past progress.
      mounted.rerender({ heldRound: undefined });
      await waitFor(() => expect(mounted.result.current.data?.building).toBe(true));

      now += 100;
      await act(async () => {
        await client.refetchQueries({
          queryKey: [...queryKeys.dataset("dataset-1", "dev-contributor"), "leaderboard", "snapshot"],
          exact: true,
        });
      });
      await waitFor(() => expect(mounted.result.current.data?.building).toBe(false));
      expect(mounted.result.current.data?.items).toHaveLength(1);
    } finally {
      clock.mockRestore();
      mounted.unmount();
      client.clear();
    }
  });

});

const COMPARISON_DRAFT_ID = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
const COMPARISON_PARENT_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const COMPARISON_PARENT_DIGEST = `sha256:${"a".repeat(64)}`;

function comparisonSide(label: string, digest: string) {
  return {
    label,
    digest,
    bundle: {
      instruction: "Same instruction",
      criteria: { aggregation: "weighted_mean" as const, criteria: [] },
      taskToml: `name = "${label}"`,
      apps: [],
    },
    instruments: {
      gate: { status: "not_measured" as const },
      criterionResults: { status: "not_measured" as const },
      hintCurve: { status: "not_measured" as const },
      failureAttribution: { status: "not_measured" as const },
    },
  };
}

function comparisonDraftSnapshot(
  revisionId = "36af7554-ad7d-4141-b9bb-d31b12933aa0",
  active = false,
) {
  return {
    draftId: COMPARISON_DRAFT_ID,
    parentTaskId: COMPARISON_PARENT_ID,
    parentDigest: COMPARISON_PARENT_DIGEST,
    fork: comparisonSide("acme/fork", `sha256:${"b".repeat(64)}`),
    gateRun: { revisionId, estimatedUsd: 0.5, active },
  };
}

function comparisonParentSnapshot() {
  return {
    taskId: COMPARISON_PARENT_ID,
    digest: COMPARISON_PARENT_DIGEST,
    parent: comparisonSide("acme/parent", COMPARISON_PARENT_DIGEST),
  };
}

describe("useForkComparison", () => {
  it("re-reads only the mutable draft snapshot on the viewer's job changes and stops after the active gate clears", async () => {
    vi.useFakeTimers();
    try {
      const draft = vi
        .spyOn(forkComparisonApi, "loadForkDraftSnapshot")
        .mockResolvedValueOnce(comparisonDraftSnapshot(undefined, true))
        .mockResolvedValue(comparisonDraftSnapshot(undefined, false));
      const parent = vi
        .spyOn(forkComparisonApi, "loadForkParentSnapshot")
        .mockResolvedValue(comparisonParentSnapshot());
      const { client, Wrapper } = wrapper({ gcTime: Infinity });
      const mounted = renderHook(
        () => useForkComparison(COMPARISON_DRAFT_ID, "dev-contributor"),
        { wrapper: Wrapper },
      );

      await vi.waitFor(() =>
        expect(mounted.result.current.resources.forkComparison).toBeDefined(),
      );
      expect(draft).toHaveBeenCalledTimes(1);
      expect(parent).toHaveBeenCalledTimes(1);
      const parentQuery = client.getQueryCache().find({
        queryKey: queryKeys.forkComparisonParent(
          COMPARISON_PARENT_ID,
          COMPARISON_PARENT_DIGEST,
          "dev-contributor",
        ),
      });
      expect((parentQuery?.options as unknown as { staleTime?: number }).staleTime).toBe(60_000);

      await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
      expect(draft).toHaveBeenCalledTimes(1);
      expect(streamSubjects()).toEqual(["user:dev-contributor"]);

      await act(async () => { emitChange(["user:dev-contributor"]); await vi.advanceTimersByTimeAsync(1); });
      await vi.waitFor(() => expect(draft).toHaveBeenCalledTimes(2));
      expect(parent).toHaveBeenCalledTimes(1);
      expect(mounted.result.current.resources.forkComparison?.gateRun.active).toBe(false);
      await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
      expect(streamSubjects()).toEqual([]);
      expect(draft).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps listening after a start until its job is seen running, then until it clears", async () => {
    vi.useFakeTimers();
    try {
      const draft = vi
        .spyOn(forkComparisonApi, "loadForkDraftSnapshot")
        .mockResolvedValueOnce(comparisonDraftSnapshot())
        .mockResolvedValueOnce(comparisonDraftSnapshot())
        .mockResolvedValueOnce(comparisonDraftSnapshot(undefined, true))
        .mockResolvedValue(comparisonDraftSnapshot());
      const parent = vi
        .spyOn(forkComparisonApi, "loadForkParentSnapshot")
        .mockResolvedValue(comparisonParentSnapshot());
      vi.spyOn(forkComparisonApi, "runForkGate").mockResolvedValue();
      const { Wrapper } = wrapper({ gcTime: Infinity });
      const mounted = renderHook(
        () => useForkComparison(COMPARISON_DRAFT_ID, "dev-contributor"),
        { wrapper: Wrapper },
      );
      await vi.waitFor(() =>
        expect(mounted.result.current.resources.forkComparison).toBeDefined(),
      );
      expect(streamSubjects()).toEqual([]);

      await act(async () => {
        await mounted.result.current.actions["draft.runGate"]?.();
      });
      expect(draft).toHaveBeenCalledTimes(2);
      expect(mounted.result.current.resources.forkComparison?.gateRun.active).toBe(false);
      await act(async () => { await vi.advanceTimersByTimeAsync(1); });
      expect(streamSubjects()).toEqual(["user:dev-contributor"]);

      await act(async () => { emitChange(["user:dev-contributor"]); await vi.advanceTimersByTimeAsync(1); });
      await vi.waitFor(() => expect(draft).toHaveBeenCalledTimes(3));
      expect(mounted.result.current.resources.forkComparison?.gateRun.active).toBe(true);
      // Running outlasts the start's grace: the active gate itself keeps the page listening.
      await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
      expect(streamSubjects()).toEqual(["user:dev-contributor"]);

      await act(async () => { emitChange(["user:dev-contributor"]); await vi.advanceTimersByTimeAsync(1); });
      await vi.waitFor(() => expect(draft).toHaveBeenCalledTimes(4));
      expect(mounted.result.current.resources.forkComparison?.gateRun.active).toBe(false);
      await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
      expect(draft).toHaveBeenCalledTimes(4);
      expect(streamSubjects()).toEqual([]);
      expect(parent).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("stops listening at the start's grace deadline when the gate is never seen running", async () => {
    vi.useFakeTimers();
    try {
      const draft = vi
        .spyOn(forkComparisonApi, "loadForkDraftSnapshot")
        .mockResolvedValue(comparisonDraftSnapshot());
      const parent = vi
        .spyOn(forkComparisonApi, "loadForkParentSnapshot")
        .mockResolvedValue(comparisonParentSnapshot());
      vi.spyOn(forkComparisonApi, "runForkGate").mockResolvedValue();
      const { Wrapper } = wrapper({ gcTime: Infinity });
      const mounted = renderHook(
        () => useForkComparison(COMPARISON_DRAFT_ID, "dev-contributor"),
        { wrapper: Wrapper },
      );
      await vi.waitFor(() =>
        expect(mounted.result.current.resources.forkComparison).toBeDefined(),
      );

      await act(async () => {
        await mounted.result.current.actions["draft.runGate"]?.();
        await vi.advanceTimersByTimeAsync(1);
      });
      expect(streamSubjects()).toEqual(["user:dev-contributor"]);
      await act(async () => { await vi.advanceTimersByTimeAsync(8_100); });
      expect(streamSubjects()).toEqual([]);
      await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
      expect(draft).toHaveBeenCalledTimes(2);
      expect(parent).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("binds a gate run to the current cached draft revision", async () => {
    vi.spyOn(forkComparisonApi, "loadForkDraftSnapshot").mockResolvedValue(
      comparisonDraftSnapshot(),
    );
    vi.spyOn(forkComparisonApi, "loadForkParentSnapshot").mockResolvedValue(
      comparisonParentSnapshot(),
    );
    const run = vi.spyOn(forkComparisonApi, "runForkGate").mockResolvedValue();
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      () => useForkComparison(COMPARISON_DRAFT_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );
    await waitFor(() =>
      expect(mounted.result.current.resources.forkComparison).toBeDefined(),
    );
    const currentRevision = "66666666-6666-4666-8666-666666666666";
    client.setQueryData(
      queryKeys.forkComparisonDraft(COMPARISON_DRAFT_ID, "dev-contributor"),
      comparisonDraftSnapshot(currentRevision),
    );

    await act(async () => {
      await mounted.result.current.actions["draft.runGate"]?.();
    });

    expect(run).toHaveBeenCalledWith(
      COMPARISON_DRAFT_ID,
      currentRevision,
      0.5,
    );
  });

  it("refreshes the draft comparison after a stale-revision refusal", async () => {
    const currentRevision = "66666666-6666-4666-8666-666666666666";
    const draft = vi
      .spyOn(forkComparisonApi, "loadForkDraftSnapshot")
      .mockResolvedValueOnce(comparisonDraftSnapshot())
      .mockResolvedValue(comparisonDraftSnapshot(currentRevision));
    const parent = vi
      .spyOn(forkComparisonApi, "loadForkParentSnapshot")
      .mockResolvedValue(comparisonParentSnapshot());
    vi.spyOn(forkComparisonApi, "runForkGate").mockRejectedValue(
      new ComparisonGateRunError(
        "Draft revision is stale.",
        "stale_revision",
        "Reloaded the comparison to the current draft revision. Retry the gate.",
      ),
    );
    const { Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      () => useForkComparison(COMPARISON_DRAFT_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );
    await waitFor(() =>
      expect(mounted.result.current.resources.forkComparison).toBeDefined(),
    );

    await act(async () => {
      await expect(
        mounted.result.current.actions["draft.runGate"]?.(),
      ).rejects.toMatchObject({ code: "stale_revision" });
    });

    await waitFor(() => expect(draft).toHaveBeenCalledTimes(2));
    expect(
      mounted.result.current.resources.forkComparison?.gateRun.revisionId,
    ).toBe(currentRevision);
    expect(parent).toHaveBeenCalledTimes(1);
  });

  it("invalidates the ordinary draft authoring cache after gate success", async () => {
    vi.spyOn(forkComparisonApi, "loadForkDraftSnapshot").mockResolvedValue(
      comparisonDraftSnapshot(),
    );
    vi.spyOn(forkComparisonApi, "loadForkParentSnapshot").mockResolvedValue(
      comparisonParentSnapshot(),
    );
    vi.spyOn(forkComparisonApi, "runForkGate").mockResolvedValue();
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const authoringKey = queryKeys.draftAuthoring(
      COMPARISON_DRAFT_ID,
      "dev-contributor",
    );
    client.setQueryData(authoringKey, { revisionId: "stale" });
    const mounted = renderHook(
      () => useForkComparison(COMPARISON_DRAFT_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );
    await waitFor(() =>
      expect(mounted.result.current.resources.forkComparison).toBeDefined(),
    );

    await act(async () => {
      await mounted.result.current.actions["draft.runGate"]?.();
    });

    expect(client.getQueryState(authoringKey)?.isInvalidated).toBe(true);
  });
});

describe("usePlatformRun", () => {
  const pendingJob: api.PlatformJob = {
    id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
    submittedAt: SUBMITTED_AT,
    kind: "harbor_run",
    status: "pending",
    environment: "docker",
    cancelRequestedAt: null,
    estimatedUsd: 1,
    trialIds: [],
    liveTrialIds: [],
  };

  it("re-enters one exact grouped job without task-level active discovery", async () => {
    const exactJob = { ...pendingJob, taskId: fixtures.TASK_ID };
    const active = vi.spyOn(api, "fetchActiveJob");
    const fetchJob = vi.spyOn(api, "fetchJob").mockResolvedValue(exactJob);
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () =>
        usePlatformRun(
          fixtures.TASK_ID,
          "dev-contributor",
          pendingJob.id,
        ),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(mounted.result.current.job).toEqual(exactJob));
    expect(fetchJob).toHaveBeenCalledWith(pendingJob.id);
    expect(active).not.toHaveBeenCalled();
  });

  it("ignores a cached task-level job during exact re-entry and cancellation", async () => {
    const cachedJob = {
      ...pendingJob,
      id: "36af7554-ad7d-4141-b9bb-d31b12933aa0",
      taskId: fixtures.TASK_ID,
    };
    const exactJob = { ...pendingJob, taskId: fixtures.TASK_ID };
    const active = vi.spyOn(api, "fetchActiveJob");
    vi.spyOn(api, "fetchJob").mockResolvedValue(exactJob);
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    const cancel = vi
      .spyOn(api, "cancelRun")
      .mockResolvedValue({ ...exactJob, cancelRequestedAt: SUBMITTED_AT });
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    client.setQueryData(
      queryKeys.activeRun(fixtures.TASK_ID, "dev-contributor"),
      { active: cachedJob, trackedJobId: cachedJob.id, latestSeen: cachedJob },
    );
    const mounted = renderHook(
      () =>
        usePlatformRun(
          fixtures.TASK_ID,
          "dev-contributor",
          exactJob.id,
        ),
      { wrapper: Wrapper },
    );

    expect(mounted.result.current.job).toBeUndefined();
    await waitFor(() => expect(mounted.result.current.job).toEqual(exactJob));
    await act(async () => {
      await mounted.result.current.cancel();
    });

    expect(cancel).toHaveBeenCalledWith(exactJob.id);
    expect(cancel).not.toHaveBeenCalledWith(cachedJob.id);
    expect(active).not.toHaveBeenCalled();
  });

  it("refuses an exact job whose task does not match the route", async () => {
    vi.spyOn(api, "fetchActiveJob");
    vi.spyOn(api, "fetchJob").mockResolvedValue({
      ...pendingJob,
      taskId: "36af7554-ad7d-4141-b9bb-d31b12933aa0",
    });
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () =>
        usePlatformRun(
          fixtures.TASK_ID,
          "dev-contributor",
          pendingJob.id,
        ),
      { wrapper: Wrapper },
    );

    await waitFor(() =>
      expect(mounted.result.current.unavailableReason).toBe(
        "This run does not belong to the requested task.",
      ),
    );
    expect(mounted.result.current.job).toBeUndefined();
    expect(mounted.result.current.canStart).toBe(false);
  });

  it("surfaces an unauthorized exact job without falling back to active discovery", async () => {
    const active = vi.spyOn(api, "fetchActiveJob");
    vi.spyOn(api, "fetchJob").mockRejectedValue(
      new api.ApiRequestError(`no job ${pendingJob.id}`, 404),
    );
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () =>
        usePlatformRun(
          fixtures.TASK_ID,
          "dev-contributor",
          pendingJob.id,
        ),
      { wrapper: Wrapper },
    );

    await waitFor(() =>
      expect(mounted.result.current.unavailableReason).toBe(
        `no job ${pendingJob.id}`,
      ),
    );
    expect(mounted.result.current.job).toBeUndefined();
    expect(active).not.toHaveBeenCalled();
  });

  it("rejects exact jobs belonging to another draft revision", async () => {
    vi.spyOn(api, "fetchJob").mockResolvedValue({ ...pendingJob, draftRevisionId: "different-revision" });
    const { Wrapper } = wrapper();
    const mounted = renderHook(() => usePlatformRun({
      draftId: "bc5c2804-e7c5-416f-b13f-5b6e61ef25cd",
      revisionId: "a21c4102-86f0-408d-b39e-00b0a4f3aa42",
    }, "dev-contributor", pendingJob.id), { wrapper: Wrapper });
    await waitFor(() => expect(mounted.result.current.error?.message).toBe(
      "This run does not belong to the requested draft revision.",
    ));
    expect(mounted.result.current.job).toBeUndefined();
  });

  it("launches and restores an authored run in the exact draft revision scope", async () => {
    const active = vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    const start = vi.spyOn(api, "startRun").mockResolvedValue(pendingJob);
    vi.spyOn(api, "fetchJob").mockResolvedValue(pendingJob);
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () =>
        usePlatformRun(
          {
            draftId: "bc5c2804-e7c5-416f-b13f-5b6e61ef25cd",
            revisionId: "a21c4102-86f0-408d-b39e-00b0a4f3aa42",
          },
          "dev-contributor",
        ),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(mounted.result.current.canStart).toBe(true));

    await act(async () => {
      await mounted.result.current.start({
        selection: "codex",
        model: "openai/gpt-5.4",
      });
    });

    expect(active).toHaveBeenCalledWith(
      { draftRevisionId: "a21c4102-86f0-408d-b39e-00b0a4f3aa42" },
      expect.any(AbortSignal),
    );
    expect(start).toHaveBeenCalledWith(
      expect.objectContaining({
        draftId: "bc5c2804-e7c5-416f-b13f-5b6e61ef25cd",
        expectedRevisionId: "a21c4102-86f0-408d-b39e-00b0a4f3aa42",
      }),
      expect.anything(),
    );
  });

  it("launches with every field the run setup holds", async () => {
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    vi.spyOn(api, "fetchJob").mockResolvedValue(pendingJob);
    const start = vi.spyOn(api, "startRun").mockResolvedValue(pendingJob);
    const { Wrapper } = wrapper();
    const mounted = renderHook(() => usePlatformRun(fixtures.TASK_ID, "dev-contributor"), { wrapper: Wrapper });
    await waitFor(() => expect(mounted.result.current.canStart).toBe(true));
    // Required, so a field added to the request fails the type check until it is listed here.
    const held: Required<Omit<RunLaunchRequest, "selection" | "model">> = {
      agentOptions: { reasoning_effort: "high" },
      credentialId: "9a9e3327-38ae-451e-a486-cebc7ce60ff5",
      judgeCredentialId: "d13b3791-bba3-4ba8-a328-ad21f0696510",
      env: { REWARDKIT_JUDGE: "codex" },
      sandbox: "gcpbatch",
      sandboxDiskGb: 80,
      sandboxProvisioningModel: "SPOT",
      gateway: "litellm",
      compaction: { codex: true },
      startEnv: { JUDGE: { value: "claude-code" } },
      startArgs: ["--preflight"],
      teamSeats: {},
    };

    await act(async () => {
      await mounted.result.current.start({ selection: "codex", model: "openai/gpt-5.4", ...held });
    });

    expect(start.mock.calls[0]?.[0]).toEqual({
      taskId: fixtures.TASK_ID,
      agent: "codex",
      model: "openai/gpt-5.4",
      ...held,
    });
  });

  it("tracks a launched job through server authority without browser storage", async () => {
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    const active = vi
      .spyOn(api, "fetchActiveJob")
      .mockResolvedValueOnce(null)
      .mockResolvedValue(pendingJob);
    vi.spyOn(api, "startRun").mockResolvedValue(pendingJob);
    vi.spyOn(api, "fetchJob").mockResolvedValue(pendingJob);
    const storageWrite = vi.spyOn(Storage.prototype, "setItem");
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(mounted.result.current.canStart).toBe(true));

    await act(async () => {
      await mounted.result.current.start({ selection: "codex" });
    });
    await waitFor(() =>
      expect(mounted.result.current.job?.id).toBe(pendingJob.id),
    );

    expect(active).toHaveBeenCalledWith(
      fixtures.TASK_ID,
      expect.any(AbortSignal),
    );
    expect(storageWrite).not.toHaveBeenCalled();
    expect(window.localStorage.length).toBe(0);
  });

  it("restores an active principal-task job with a fresh query client", async () => {
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    const active = vi.spyOn(api, "fetchActiveJob").mockResolvedValue(pendingJob);
    vi.spyOn(api, "fetchJob").mockResolvedValue(pendingJob);
    window.localStorage.setItem("legacy-run-pointer", "untrusted");
    const firstTab = wrapper();
    const first = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: firstTab.Wrapper },
    );
    await waitFor(() => expect(first.result.current.job?.id).toBe(pendingJob.id));
    first.unmount();

    const reloadedTab = wrapper();
    const reloaded = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: reloadedTab.Wrapper },
    );

    await waitFor(() =>
      expect(reloaded.result.current.job?.id).toBe(pendingJob.id),
    );
    expect(active).toHaveBeenCalledTimes(2);
    expect(window.localStorage.getItem("legacy-run-pointer")).toBe("untrusted");
  });

  it("never lets a delayed older server response replace the newer active job", async () => {
    const older = {
      ...pendingJob,
      id: "36af7554-ad7d-4141-b9bb-d31b12933aa0",
      submittedAt: "2026-08-19T10:00:00Z",
    };
    const newer = {
      ...pendingJob,
      id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
      submittedAt: "2026-08-19T10:01:00Z",
    };
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    const active = vi.spyOn(api, "fetchActiveJob").mockResolvedValue(older);
    vi.spyOn(api, "fetchJob").mockImplementation(async (id) =>
      id === newer.id ? newer : older,
    );
    const cancel = vi
      .spyOn(api, "cancelRun")
      .mockResolvedValue({ ...newer, status: "cancelled" });
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    client.setQueryData(
      queryKeys.activeRun(fixtures.TASK_ID, "dev-contributor"),
      { active: newer, trackedJobId: newer.id },
    );
    const mounted = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(active).toHaveBeenCalled());
    expect(mounted.result.current.job?.id).toBe(newer.id);
    await act(async () => {
      await mounted.result.current.cancel();
    });
    expect(cancel).toHaveBeenCalledWith(newer.id);

    active.mockResolvedValue(null);
    await act(async () => {
      await client.invalidateQueries({
        queryKey: queryKeys.activeRun(fixtures.TASK_ID, "dev-contributor"),
      });
    });
    active.mockResolvedValue(older);
    await act(async () => {
      await client.invalidateQueries({
        queryKey: queryKeys.activeRun(fixtures.TASK_ID, "dev-contributor"),
      });
    });
    expect(
      client.getQueryData<{ active: api.PlatformJob | null }>(
        queryKeys.activeRun(fixtures.TASK_ID, "dev-contributor"),
      )?.active,
    ).toBeNull();
    expect(mounted.result.current.job?.id).toBe(newer.id);
  });

  it("a delayed old POST response refetches and keeps the newer server job", async () => {
    const older = {
      ...pendingJob,
      id: "36af7554-ad7d-4141-b9bb-d31b12933aa0",
      submittedAt: "2026-08-19T10:00:00Z",
    };
    const newer = {
      ...pendingJob,
      id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
      submittedAt: "2026-08-19T10:01:00Z",
    };
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    const active = vi
      .spyOn(api, "fetchActiveJob")
      .mockResolvedValueOnce(null)
      .mockResolvedValue(newer);
    let resolveOlder!: (job: api.PlatformJob) => void;
    vi.spyOn(api, "startRun").mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveOlder = resolve;
        }),
    );
    vi.spyOn(api, "fetchJob").mockImplementation(async (id) =>
      id === newer.id ? newer : older,
    );
    const cancel = vi
      .spyOn(api, "cancelRun")
      .mockResolvedValue({ ...newer, status: "cancelled" });
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(mounted.result.current.canStart).toBe(true));

    let delayed!: Promise<api.PlatformJob>;
    act(() => {
      delayed = mounted.result.current.start({ selection: "codex" });
    });
    await waitFor(() => expect(resolveOlder).toBeTypeOf("function"));
    await act(async () => {
      await client.invalidateQueries({
        queryKey: queryKeys.activeRun(fixtures.TASK_ID, "dev-contributor"),
      });
    });
    await waitFor(() => expect(mounted.result.current.job?.id).toBe(newer.id));
    await act(async () => {
      resolveOlder(older);
      await delayed;
    });

    expect(active.mock.calls.length).toBeGreaterThanOrEqual(3);
    expect(mounted.result.current.job?.id).toBe(newer.id);
    await act(async () => {
      await mounted.result.current.cancel();
    });
    expect(cancel).toHaveBeenCalledWith(newer.id);
    expect(window.localStorage.length).toBe(0);
  });

  it("isolates active jobs when the identity changes", async () => {
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    // Identity travels through the bridge cookie, not this call's arguments
    // (403); the test simulates the server's per-identity answer directly.
    let identity = "dev-contributor";
    vi.spyOn(api, "fetchActiveJob").mockImplementation(async () =>
      identity === "dev-contributor" ? pendingJob : null,
    );
    vi.spyOn(api, "fetchJob").mockResolvedValue(pendingJob);
    const cancel = vi
      .spyOn(api, "cancelRun")
      .mockResolvedValue({ ...pendingJob, status: "cancelled" });
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      ({ user }) => usePlatformRun(fixtures.TASK_ID, user),
      {
        wrapper: Wrapper,
        initialProps: { user: "dev-contributor" },
      },
    );
    await waitFor(() =>
      expect(mounted.result.current.job?.id).toBe(pendingJob.id),
    );

    identity = "dev-lab";
    mounted.rerender({ user: "dev-lab" });
    await waitFor(() => expect(mounted.result.current.job).toBeUndefined());
    await act(async () => {
      await mounted.result.current.cancel();
    });
    expect(cancel).not.toHaveBeenCalled();

    identity = "dev-contributor";
    mounted.rerender({ user: "dev-contributor" });
    await waitFor(() =>
      expect(mounted.result.current.job?.id).toBe(pendingJob.id),
    );
  });

  it("keeps an authoritative terminal result while the active scope clears and reruns", async () => {
    const succeeded = {
      ...pendingJob,
      status: "succeeded" as const,
      trialIds: ["36af7554-ad7d-4141-b9bb-d31b12933aa0"],
    };
    const next = {
      ...pendingJob,
      id: "11111111-1111-4111-8111-111111111111",
      submittedAt: "2026-08-19T10:01:00Z",
    };
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    const active = vi.spyOn(api, "fetchActiveJob").mockResolvedValue(pendingJob);
    vi.spyOn(api, "fetchJob").mockImplementation(async (id) =>
      id === pendingJob.id ? succeeded : next,
    );
    vi.spyOn(api, "startRun").mockResolvedValue(next);
    const { client, Wrapper } = wrapper();
    const mounted = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );
    await waitFor(() =>
      expect(mounted.result.current.job?.status).toBe("succeeded"),
    );

    active.mockResolvedValue(null);
    await act(async () => {
      await client.invalidateQueries({
        queryKey: queryKeys.activeRun(fixtures.TASK_ID, "dev-contributor"),
      });
    });
    expect(mounted.result.current.job?.trialIds).toEqual(succeeded.trialIds);

    active.mockResolvedValue(next);
    await act(async () => {
      await mounted.result.current.start({ selection: "codex" });
    });
    await waitFor(() => expect(mounted.result.current.job?.id).toBe(next.id));
  });

  it("surfaces an ambiguous active scope and disables launch", async () => {
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    vi.spyOn(api, "fetchActiveJob").mockRejectedValue(
      new api.ApiRequestError(
        "multiple active jobs exist for this principal and task",
        409,
      ),
    );
    const start = vi.spyOn(api, "startRun");
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(mounted.result.current.error).toBeInstanceOf(Error));
    expect(mounted.result.current.canStart).toBe(false);
    expect(mounted.result.current.unavailableReason).toBe(
      "multiple active jobs exist for this principal and task",
    );
    expect(start).not.toHaveBeenCalled();
  });

  it("cancels the last authoritative active job during a transient lookup failure", async () => {
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    const active = vi.spyOn(api, "fetchActiveJob").mockResolvedValue(pendingJob);
    vi.spyOn(api, "fetchJob").mockResolvedValue(pendingJob);
    const cancel = vi
      .spyOn(api, "cancelRun")
      .mockResolvedValue({ ...pendingJob, cancelRequestedAt: SUBMITTED_AT });
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(mounted.result.current.job?.id).toBe(pendingJob.id));

    active.mockRejectedValue(new Error("active lookup temporarily unavailable"));
    await act(async () => {
      await client.invalidateQueries({
        queryKey: queryKeys.activeRun(fixtures.TASK_ID, "dev-contributor"),
      });
    });
    await waitFor(() =>
      expect(mounted.result.current.error?.message).toBe(
        "active lookup temporarily unavailable",
      ),
    );

    await act(async () => {
      await mounted.result.current.cancel();
    });

    expect(cancel).toHaveBeenCalledWith(pendingJob.id);
  });

  it("exposes an honest disabled reason until the route task resolves in the API", async () => {
    vi.spyOn(api, "resolveLaunchTaskId").mockRejectedValue(
      new Error("task not found"),
    );
    vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
    const start = vi.spyOn(api, "startRun");
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() =>
      expect(mounted.result.current.isResolvingTask).toBe(false),
    );
    expect(mounted.result.current.canStart).toBe(false);
    expect(mounted.result.current.unavailableReason).toBe("task not found");
    expect(start).not.toHaveBeenCalled();
  });
});

describe("useAgentRoster", () => {
  it("isolates the roster cache when the viewer identity changes", async () => {
    // Identity travels through the bridge cookie, not this call's arguments
    // (403); the test simulates the server's per-identity answer directly.
    let identity = "dev-contributor";
    const roster = vi.spyOn(api, "fetchAgentVerdicts").mockImplementation(
      async () => ({
        verdicts: [
          {
            name: identity === "dev-contributor" ? "codex" : "claude-code",
            state: "available",
            credentialKinds: ["oauth_subscription"],
            routing: {
              classification: "subscription-cli",
              acceptedProviders: [],
              credentialChannel: "undetermined",
              evidenceFreshness: "unavailable",
            },
          } as unknown as AgentVerdict,
        ],
        unreadable: [],
      }),
    );
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      ({ devUserId }) => useAgentRoster(devUserId),
      { initialProps: { devUserId: "dev-contributor" }, wrapper: Wrapper },
    );

    await waitFor(() =>
      expect(mounted.result.current.data?.verdicts[0]?.name).toBe("codex"),
    );
    identity = "dev-reviewer";
    mounted.rerender({ devUserId: "dev-reviewer" });
    await waitFor(() =>
      expect(mounted.result.current.data?.verdicts[0]?.name).toBe("claude-code"),
    );

    expect(roster.mock.calls.length).toBe(2);
    expect(
      client.getQueryData(queryKeys.agents("dev-contributor")),
    ).toMatchObject({ verdicts: [{ name: "codex" }] });
    expect(client.getQueryData(queryKeys.agents("dev-reviewer"))).toMatchObject({
      verdicts: [{ name: "claude-code" }],
    });
  });
});

describe("useVault", () => {
  // The vault now reads the agent roster too, for the add form's provider
  // options. Unmocked it reaches real `fetch` and the test hangs rather than
  // failing, which reads like a deadlock in the hook under test.
  beforeEach(() => {
    vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [], unreadable: [] });
  });

  it("re-reads a passive same-user vault on its credential event without focus or local mutation", async () => {
    const active = {
      id: "d13b3791-bba3-4ba8-a328-ad21f0696510",
      provider: "openai" as const,
      kind: "api_key" as const,
      health: "valid" as const,
      label: "codex_key",
      fingerprint: "fp",
      hint: "sk-…safe",
      credentialSource: "byo_api_key" as const,
      usable: true,
      listsModels: true,
      isDefault: false,
      createdAt: "2026-11-18T00:00:00Z",
    };
    const loads = vi
      .spyOn(api, "fetchCredentials")
      .mockResolvedValueOnce([active])
      .mockResolvedValueOnce([]);
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(() => useVault("dev-contributor"), { wrapper: Wrapper });

    try {
      await waitFor(() => expect(mounted.result.current.resources.credentials).toEqual([active]));
      await waitFor(() => expect(streamSubjects()).toContain("credentials:dev-contributor"));

      await act(async () => {
        emitChange(["credentials:dev-reviewer"]);
        await Promise.resolve();
      });
      expect(loads).toHaveBeenCalledTimes(1);
      expect(mounted.result.current.resources.credentials).toEqual([active]);
      expect(client.getMutationCache().getAll()).toHaveLength(0);

      await act(async () => {
        emitChange(["credentials:dev-contributor"]);
      });
      await waitFor(() => expect(loads).toHaveBeenCalledTimes(2));
      await waitFor(() => expect(mounted.result.current.resources.credentials).toEqual([]));
      expect(client.getMutationCache().getAll()).toHaveLength(0);
    } finally {
      mounted.unmount();
      client.clear();
    }
  });

  it("isolates credential metadata by identity and aborts the old request", async () => {
    // Identity travels through the bridge cookie, not this call's arguments
    // (403); the test simulates the server's per-identity answer directly.
    let identity = "dev-contributor";
    const loads = vi.spyOn(api, "fetchCredentials").mockImplementation(
      async () => [
        {
          id: identity === "dev-contributor"
            ? "d13b3791-bba3-4ba8-a328-ad21f0696510"
            : "9a9e3327-38ae-451e-a486-cebc7ce60ff5",
          provider: "openrouter",
          kind: "api_key",
          health: "unknown" as const,
          label: identity,
          fingerprint: "metadata",
          hint: "sk-or-v1…safe",
          credentialSource: "byo_api_key",
          isDefault: false,
          usable: true,
          createdAt: "2026-08-24T12:00:00Z",
        },
      ],
    );
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(({ user }) => useVault(user), {
      initialProps: { user: "dev-contributor" },
      wrapper: Wrapper,
    });
    await waitFor(() =>
      expect(mounted.result.current.resources.credentials?.[0]?.label).toBe(
        "dev-contributor",
      ),
    );

    identity = "dev-reviewer";
    mounted.rerender({ user: "dev-reviewer" });
    await waitFor(() =>
      expect(mounted.result.current.resources.credentials?.[0]?.label).toBe(
        "dev-reviewer",
      ),
    );

    expect(loads.mock.calls.length).toBe(2);
    expect(client.getQueryData(queryKeys.credentials("dev-contributor"))).toBeDefined();
    expect(client.getQueryData(queryKeys.credentials("dev-reviewer"))).toBeDefined();
  });

  it("returns usage rows and reads the credential list again", async () => {
    const loads = vi.spyOn(api, "fetchCredentials").mockResolvedValue([
      {
        id: "d13b3791-bba3-4ba8-a328-ad21f0696510",
        provider: "openrouter",
        kind: "api_key",
        health: "unknown" as const,
        label: "router",
        fingerprint: "metadata",
        hint: "sk-or-v1…safe",
        credentialSource: "byo_api_key",
        isDefault: false,
        usable: true,
        createdAt: "2026-08-24T12:00:00Z",
      },
    ]);
    const reported = [
      {
        credentialId: "d13b3791-bba3-4ba8-a328-ad21f0696510",
        status: "ok" as const,
        detail: "",
        windows: [],
        checkedAt: "2026-11-06T13:00:00Z",
      },
    ];
    vi.spyOn(api, "checkCredentialUsage").mockResolvedValue(reported);
    const { Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(() => useVault("dev-contributor"), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(mounted.result.current.isLoading).toBe(false));
    const before = loads.mock.calls.length;

    let rows: unknown;
    await act(async () => {
      rows = await mounted.result.current.actions["credentials.checkUsage"]?.();
    });

    expect(rows).toEqual(reported);
    await waitFor(() => expect(loads.mock.calls.length).toBeGreaterThan(before));
  });

  it("queues one sign-in's model refresh and re-reads the agent roster", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    const queued = [{ harness: "codex", version: "0.159.3" }];
    const refresh = vi.spyOn(api, "refreshCredentialModels").mockResolvedValue(queued);
    const { Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      () => useVault("dev-contributor", { agentRoster: true }),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(api.fetchAgentVerdicts).toHaveBeenCalled());
    const before = vi.mocked(api.fetchAgentVerdicts).mock.calls.length;

    let rows: unknown;
    await act(async () => {
      rows = await mounted.result.current.actions["credentials.refreshModels"]?.("cred-1");
    });

    expect(refresh).toHaveBeenCalledWith("cred-1");
    expect(rows).toEqual(queued);
    await waitFor(() =>
      expect(vi.mocked(api.fetchAgentVerdicts).mock.calls.length).toBeGreaterThan(before),
    );
  });

  it("shows the server's stored answers after a check, not the check's own reply", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    // A secret replaced while the check ran: the server hides the old key's answer.
    const stored = vi.spyOn(api, "fetchStoredCredentialUsage").mockResolvedValue([]);
    vi.spyOn(api, "checkCredentialUsage").mockResolvedValue([
      {
        credentialId: "d13b3791-bba3-4ba8-a328-ad21f0696510",
        status: "ok" as const,
        detail: "",
        windows: [],
        checkedAt: "2026-11-11T19:00:00Z",
      },
    ]);
    const { Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      () => useVault("dev-contributor", { credentialUsage: true }),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(stored).toHaveBeenCalledTimes(1));

    await act(async () => {
      await mounted.result.current.actions["credentials.checkUsage"]?.();
    });

    expect(stored).toHaveBeenCalledTimes(2);
    expect(mounted.result.current.resources.credentialUsage).toEqual([]);
  });

  it("re-reads the stored answers after an edit", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    vi.spyOn(api, "updateCredential").mockResolvedValue(undefined as never);
    const stored = vi.spyOn(api, "fetchStoredCredentialUsage").mockResolvedValue([]);
    const { Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      () => useVault("dev-contributor", { credentialUsage: true }),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(stored).toHaveBeenCalledTimes(1));

    await act(async () => {
      await mounted.result.current.actions["credentials.update"]?.(
        "d13b3791-bba3-4ba8-a328-ad21f0696510",
        { secret: "sk-or-v1-replaced" },
      );
    });

    expect(stored).toHaveBeenCalledTimes(2);
  });

  it("asks for the named key's model lists and re-reads nothing, since a good list keeps serving", async () => {
    const loads = vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    const refresh = vi
      .spyOn(api, "refreshCredentialModels")
      .mockResolvedValue([{ harness: "codex", version: "0.159.3" }]);
    const { Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(() => useVault("dev-contributor"), { wrapper: Wrapper });
    await waitFor(() => expect(mounted.result.current.isLoading).toBe(false));

    await act(async () => {
      await mounted.result.current.actions["credentials.refreshModels"]?.(
        "d13b3791-bba3-4ba8-a328-ad21f0696510",
      );
    });

    expect(refresh).toHaveBeenCalledExactlyOnceWith("d13b3791-bba3-4ba8-a328-ad21f0696510");
    expect(loads).toHaveBeenCalledTimes(1);
  });

  /** Verify an empty refreshModels reply re-reads credentials so external revocation shows. */
  async function verifyEmptyRefreshRereadsRevokedCredential(): Promise<void> {
    const live = {
      id: "d13b3791-bba3-4ba8-a328-ad21f0696510",
      provider: "openai" as const,
      kind: "api_key" as const,
      health: "valid" as const,
      label: "codex_key",
      fingerprint: "fp",
      hint: "sk-…safe",
      credentialSource: "byo_api_key" as const,
      usable: true,
      listsModels: true,
      isDefault: false,
      createdAt: "2026-11-18T00:00:00Z",
    };
    const loads = vi
      .spyOn(api, "fetchCredentials")
      .mockResolvedValueOnce([live])
      .mockResolvedValueOnce([{ ...live, revokedAt: "2026-11-19T12:00:00Z", usable: false, health: "revoked" }]);
    vi.spyOn(api, "refreshCredentialModels").mockResolvedValue([]);
    const { Wrapper } = wrapper({ gcTime: Infinity });

    /** Mount useVault against the contributor fixture. */
    function useContributorVault() {
      return useVault("dev-contributor");
    }

    const mounted = renderHook(useContributorVault, { wrapper: Wrapper });

    /** Wait until initial vault loading settles. */
    function assertLoaded(): void {
      expect(mounted.result.current.isLoading).toBe(false);
    }

    await waitFor(assertLoaded);

    /** Invoke credentials.refreshModels for the live credential. */
    async function triggerRefresh(): Promise<void> {
      await mounted.result.current.actions["credentials.refreshModels"]?.(live.id);
    }

    await act(triggerRefresh);

    expect(loads).toHaveBeenCalledTimes(2);

    /** Assert the refreshed credential picked up revokedAt from GET /settings/credentials. */
    function assertRevoked(): void {
      expect(mounted.result.current.resources.credentials?.[0]?.revokedAt).toBe(
        "2026-11-19T12:00:00Z",
      );
    }

    await waitFor(assertRevoked);
  }

  it("re-reads credentials when refreshModels queues nothing so a credential revoked elsewhere updates", verifyEmptyRefreshRereadsRevokedCredential);

  it("reports a failed stored-usage read apart from the credential list", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    vi.spyOn(api, "fetchStoredCredentialUsage").mockRejectedValue(new Error("503"));
    const { Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      () => useVault("dev-contributor", { credentialUsage: true }),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(mounted.result.current.credentialUsageError?.message).toBe("503"));
    expect(mounted.result.current.error).toBeNull();
    expect(mounted.result.current.resources.credentials).toEqual([]);
  });

  it("never places registration secret variables in the TanStack mutation cache", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    vi.spyOn(api, "addCredential").mockResolvedValue({
      id: "d13b3791-bba3-4ba8-a328-ad21f0696510",
      provider: "openrouter",
      kind: "api_key",
      health: "unknown" as const,
      label: "router",
      fingerprint: "metadata",
      hint: "sk-or-v1…safe",
      credentialSource: "byo_api_key",
      isDefault: false,
      usable: true,
      createdAt: "2026-08-24T12:00:00Z",
    });
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(() => useVault("dev-contributor"), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(mounted.result.current.isLoading).toBe(false));
    const secret = "sk-or-v1-cache-canary-secret";

    await act(async () => {
      await mounted.result.current.actions["credentials.add"]?.({
        provider: "openrouter",
        kind: "api_key",
        label: "router",
        secret,
      });
    });

    expect(JSON.stringify(client.getQueryCache().getAll())).not.toContain(secret);
    expect(JSON.stringify(client.getMutationCache().getAll())).not.toContain(secret);
  });

  it("keeps stored credentials usable when credential option discovery fails", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([
      {
        id: "d13b3791-bba3-4ba8-a328-ad21f0696510",
        provider: "openrouter",
        kind: "api_key",
        health: "unknown",
        label: "existing key",
        fingerprint: "metadata",
        hint: "sk-or-v1…safe",
        credentialSource: "byo_api_key",
        isDefault: false,
        usable: true,
        createdAt: "2026-08-24T12:00:00Z",
      },
    ]);
    vi.spyOn(api, "fetchCredentialOptions").mockRejectedValue(
      new Error("credential options unavailable"),
    );
    vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
    const { Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      () => useVault("dev-contributor", { credentialOptions: true }),
      { wrapper: Wrapper },
    );

    await waitFor(() =>
      expect(mounted.result.current.resources.credentials).toHaveLength(1),
    );
    await waitFor(() =>
      expect(mounted.result.current.resources.credentialOptions).toEqual([]),
    );
    await waitFor(() => expect(mounted.result.current.isLoading).toBe(false));
    expect(mounted.result.current.error).toBeNull();
  });

  it("reads self-hosted servers on their owner event and not on stale focus", /** Restore focus while the query is stale, then send an owner notice. */ async () => {
    const user = "dev-contributor";
    const endpoint: ModelEndpoint = {
      id: "1a2b3c4d-0000-4000-8000-000000000001",
      label: "workstation",
      access: "relay",
      hasUpstreamKey: false,
      anthropicDialect: false,
      status: "connected",
      createdAt: "2026-09-02T10:00:00Z",
      models: [],
    };
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    const list = vi.spyOn(api, "fetchEndpoints").mockResolvedValue([endpoint]);
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const defaults = client.getDefaultOptions();
    client.setDefaultOptions({
      ...defaults,
      queries: { ...defaults.queries, refetchOnWindowFocus: false },
    });
    const mounted = renderHook(() => useVault(user), { wrapper: Wrapper });

    try {
      await waitFor(() => expect(mounted.result.current.resources.endpoints).toEqual([endpoint]));
      await waitFor(() => expect(streamSubjects()).toContain(`endpoints:${user}`));
      const disconnected = { ...endpoint, status: "disconnected" } as const;
      list.mockResolvedValue([disconnected]);

      await act(async () => {
        focusManager.setFocused(false);
        focusManager.setFocused(true);
      });
      expect(list).toHaveBeenCalledTimes(1);
      expect(mounted.result.current.resources.endpoints).toEqual([endpoint]);

      await act(async () => { emitChange([`endpoints:${user}`]); });
      await waitFor(() => expect(mounted.result.current.resources.endpoints).toEqual([disconnected]));
      expect(list).toHaveBeenCalledTimes(2);
    } finally {
      mounted.unmount();
      client.clear();
      focusManager.setFocused(undefined);
    }
  });

  it("re-reads the servers after a refresh, so a failed probe states its reason", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    const endpoint = (probeReason?: string): ModelEndpoint => ({
      id: "1a2b3c4d-0000-4000-8000-000000000001",
      label: "workstation",
      access: "relay",
      hasUpstreamKey: false,
      anthropicDialect: false,
      status: "connected",
      createdAt: "2026-09-02T10:00:00Z",
      ...(probeReason ? { probeReason } : {}),
      models: [],
    });
    const list = vi
      .spyOn(api, "fetchEndpoints")
      .mockResolvedValueOnce([endpoint()])
      .mockResolvedValue([endpoint("provider_unavailable")]);
    vi.spyOn(api, "refreshEndpoint").mockResolvedValue(
      endpoint("provider_unavailable"),
    );
    const { Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(() => useVault("dev-contributor"), {
      wrapper: Wrapper,
    });
    await waitFor(() =>
      expect(mounted.result.current.resources.endpoints).toHaveLength(1),
    );
    expect(mounted.result.current.resources.endpoints?.[0]?.probeReason).toBeUndefined();

    await act(async () => {
      await mounted.result.current.actions["endpoints.refresh"]?.(
        "1a2b3c4d-0000-4000-8000-000000000001",
      );
    });

    await waitFor(() =>
      expect(mounted.result.current.resources.endpoints?.[0]?.probeReason).toBe(
        "provider_unavailable",
      ),
    );
    expect(list.mock.calls.length).toBeGreaterThan(1);
  });

  it("re-reads the servers after a refused refresh, which commits partial state", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    const endpoint = (probeReason?: string): ModelEndpoint => ({
      id: "1a2b3c4d-0000-4000-8000-000000000001",
      label: "workstation",
      access: "relay",
      hasUpstreamKey: false,
      anthropicDialect: false,
      status: "connected",
      createdAt: "2026-09-02T10:00:00Z",
      ...(probeReason ? { probeReason } : {}),
      models: [],
    });
    const list = vi
      .spyOn(api, "fetchEndpoints")
      .mockResolvedValueOnce([endpoint()])
      .mockResolvedValue([endpoint("partial_commit")]);
    vi.spyOn(api, "refreshEndpoint").mockRejectedValue(
      new Error("the gateway did not confirm Inkling-2-Mini-GGUF; refresh again"),
    );
    const { Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(() => useVault("dev-contributor"), {
      wrapper: Wrapper,
    });
    await waitFor(() =>
      expect(mounted.result.current.resources.endpoints).toHaveLength(1),
    );
    const readsBefore = list.mock.calls.length;

    await act(async () => {
      await expect(
        mounted.result.current.actions["endpoints.refresh"]?.(
          "1a2b3c4d-0000-4000-8000-000000000001",
        ),
      ).rejects.toThrow("did not confirm");
    });

    await waitFor(() => expect(list.mock.calls.length).toBeGreaterThan(readsBefore));
    await waitFor(() =>
      expect(mounted.result.current.resources.endpoints?.[0]?.probeReason).toBe(
        "partial_commit",
      ),
    );
  });

  it("re-reads the servers after a refused revoke, which commits partial state", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    const endpoint = (status: ModelEndpoint["status"]): ModelEndpoint => ({
      id: "1a2b3c4d-0000-4000-8000-000000000001",
      label: "workstation",
      access: "relay",
      hasUpstreamKey: false,
      anthropicDialect: false,
      status,
      createdAt: "2026-09-02T10:00:00Z",
      models: [],
    });
    const list = vi
      .spyOn(api, "fetchEndpoints")
      .mockResolvedValueOnce([endpoint("connected")])
      .mockResolvedValue([endpoint("disconnected")]);
    vi.spyOn(api, "revokeEndpoint").mockRejectedValue(
      new Error("gateway refused revoke"),
    );
    const { Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(() => useVault("dev-contributor"), {
      wrapper: Wrapper,
    });
    await waitFor(() =>
      expect(mounted.result.current.resources.endpoints).toHaveLength(1),
    );
    const readsBefore = list.mock.calls.length;

    await act(async () => {
      await expect(
        mounted.result.current.actions["endpoints.revoke"]?.(
          "1a2b3c4d-0000-4000-8000-000000000001",
        ),
      ).rejects.toThrow("gateway refused revoke");
    });

    await waitFor(() => expect(list.mock.calls.length).toBeGreaterThan(readsBefore));
    await waitFor(() =>
      expect(mounted.result.current.resources.endpoints?.[0]?.status).toBe(
        "disconnected",
      ),
    );
  });

  it("re-reads the servers after a refused sampling save, which hides the model", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    const endpoint: ModelEndpoint = {
      id: "1a2b3c4d-0000-4000-8000-000000000001",
      label: "workstation",
      access: "relay",
      hasUpstreamKey: false,
      anthropicDialect: false,
      status: "connected",
      createdAt: "2026-09-02T10:00:00Z",
      models: [],
    };
    const list = vi.spyOn(api, "fetchEndpoints").mockResolvedValue([endpoint]);
    vi.spyOn(api, "setEndpointModelSampling").mockRejectedValue(
      new Error("the gateway did not confirm sampling"),
    );
    const { Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(() => useVault("dev-contributor"), {
      wrapper: Wrapper,
    });
    await waitFor(() =>
      expect(mounted.result.current.resources.endpoints).toHaveLength(1),
    );
    const readsBefore = list.mock.calls.length;

    await act(async () => {
      await expect(
        mounted.result.current.actions["endpoints.setSampling"]?.(
          endpoint.id,
          "sh-1a2b3c4d-model",
          { temperature: 0.6 },
        ),
      ).rejects.toThrow("did not confirm");
    });

    await waitFor(() => expect(list.mock.calls.length).toBeGreaterThan(readsBefore));
  });

  it("refreshes the endpoint list once a Studio load poll reaches loaded (PR 409 finding 2)", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    const studioModel = (loaded: boolean): ModelEndpoint["models"][number] => ({
      modelId: "qwen/qwen3.8-27b",
      displayName: "Qwen 3.8 27B",
      gatewayAlias: "sh-1a2b3c4d-qwen-qwen3.8-27b",
      harborModelName: "openai/sh-1a2b3c4d-qwen-qwen3.8-27b",
      supportsTools: null,
      supportsVision: null,
      supportsReasoning: null,
      contextLength: 40553,
      loaded,
      modelFormat: "gguf",
      quantization: "UD-IQ1_M",
      declaredQuantization: null,
      quantizationSource: "probed",
      trainingContextLength: 262144,
      parameterCount: null,
      sizeBytes: null,
      parallelSlots: 4,
      speculativeDecoding: true,
      serverBuild: null,
      judgeCertified: false,
      seenAt: "2026-09-02T10:00:00Z",
      loadOptions: {
        nativeContextLength: 262144,
        contextLength: 40553,
        parallelSlots: 4,
        ggufVariant: "UD-IQ1_M",
        speculativeDecoding: true,
        serverBuild: null,
      },
    });
    const studioEndpoint = (loaded: boolean): ModelEndpoint => ({
      id: "1a2b3c4d-0000-4000-8000-000000000001",
      label: "studio box",
      access: "relay",
      hasUpstreamKey: true,
      anthropicDialect: true,
      status: "connected",
      createdAt: "2026-09-02T10:00:00Z",
      models: [studioModel(loaded)],
    });
    vi.spyOn(api, "fetchEndpoints")
      .mockResolvedValueOnce([studioEndpoint(false)])
      .mockResolvedValue([studioEndpoint(true)]);
    const progress = vi.spyOn(api, "studioLoadProgress").mockResolvedValue({
      state: "loaded",
      phase: null,
      fraction: null,
      bytesLoaded: null,
      bytesTotal: null,
      error: null,
      startedAt: null,
    });
    const { Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(() => useVault("dev-contributor"), {
      wrapper: Wrapper,
    });
    await waitFor(() =>
      expect(mounted.result.current.resources.endpoints?.[0]?.models[0]?.loaded).toBe(
        false,
      ),
    );

    await act(async () => {
      await mounted.result.current.actions["endpoints.loadProgress"]?.(
        "1a2b3c4d-0000-4000-8000-000000000001",
        "sh-1a2b3c4d-qwen-qwen3.8-27b",
      );
    });

    expect(progress).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(mounted.result.current.resources.endpoints?.[0]?.models[0]?.loaded).toBe(
        true,
      ),
    );
  });

  it("refreshes the endpoint list when a Studio load poll reports idle (PR 409 round 3)", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    const studioModel = (loaded: boolean): ModelEndpoint["models"][number] => ({
      modelId: "qwen/qwen3.8-27b",
      displayName: "Qwen 3.8 27B",
      gatewayAlias: "sh-1a2b3c4d-qwen-qwen3.8-27b",
      harborModelName: "openai/sh-1a2b3c4d-qwen-qwen3.8-27b",
      supportsTools: null,
      supportsVision: null,
      supportsReasoning: null,
      contextLength: 40553,
      loaded,
      modelFormat: "gguf",
      quantization: "UD-IQ1_M",
      declaredQuantization: null,
      quantizationSource: "probed",
      trainingContextLength: 262144,
      parameterCount: null,
      sizeBytes: null,
      parallelSlots: 4,
      speculativeDecoding: true,
      serverBuild: null,
      judgeCertified: false,
      seenAt: "2026-09-02T10:00:00Z",
      loadOptions: {
        nativeContextLength: 262144,
        contextLength: 40553,
        parallelSlots: 4,
        ggufVariant: "UD-IQ1_M",
        speculativeDecoding: true,
        serverBuild: null,
      },
    });
    const studioEndpoint = (loaded: boolean): ModelEndpoint => ({
      id: "1a2b3c4d-0000-4000-8000-000000000001",
      label: "studio box",
      access: "relay",
      hasUpstreamKey: true,
      anthropicDialect: true,
      status: "connected",
      createdAt: "2026-09-02T10:00:00Z",
      models: [studioModel(loaded)],
    });
    vi.spyOn(api, "fetchEndpoints")
      .mockResolvedValueOnce([studioEndpoint(true)])
      .mockResolvedValue([studioEndpoint(false)]);
    const progress = vi.spyOn(api, "studioLoadProgress").mockResolvedValue({
      state: "idle",
      phase: null,
      fraction: null,
      bytesLoaded: null,
      bytesTotal: null,
      error: null,
      startedAt: null,
    });
    const { Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(() => useVault("dev-contributor"), {
      wrapper: Wrapper,
    });
    await waitFor(() =>
      expect(mounted.result.current.resources.endpoints?.[0]?.models[0]?.loaded).toBe(
        true,
      ),
    );

    await act(async () => {
      await mounted.result.current.actions["endpoints.loadProgress"]?.(
        "1a2b3c4d-0000-4000-8000-000000000001",
        "sh-1a2b3c4d-qwen-qwen3.8-27b",
      );
    });

    expect(progress).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(mounted.result.current.resources.endpoints?.[0]?.models[0]?.loaded).toBe(
        false,
      ),
    );
  });
  it("supplies the roster only when asked, so the settings page pays for it and the launcher does not", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
    const roster = vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({
      verdicts: [
        {
          name: "goose",
          state: "available",
          credentialKinds: [],
          routing: {
            classification: "shared-routing",
            acceptedProviders: [],
            credentialChannel: "harbor_env",
            selfHostedSmokeProven: true,
            evidenceFreshness: "fresh",
          },
        },
      ],
      unreadable: [],
    });
    const { Wrapper } = wrapper({ gcTime: Infinity });

    const silent = renderHook(() => useVault("dev-contributor"), {
      wrapper: Wrapper,
    });
    await waitFor(() =>
      expect(silent.result.current.resources.endpoints).toEqual([]),
    );
    expect(roster).not.toHaveBeenCalled();
    expect("agentRoster" in silent.result.current.resources).toBe(false);

    const asked = renderHook(
      () => useVault("dev-contributor", { agentRoster: true }),
      { wrapper: Wrapper },
    );
    await waitFor(() =>
      expect(asked.result.current.resources.agentRoster).toHaveLength(1),
    );
    expect(asked.result.current.resources.agentRoster?.[0]?.name).toBe("goose");
  });

  it("supplies every resource the settings layout's modules require (PR 348 regression)", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    vi.spyOn(api, "fetchCredentialOptions").mockResolvedValue([]);
    vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
    const { Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      () =>
        useVault("dev-contributor", { credentialOptions: true, agentRoster: true }),
      { wrapper: Wrapper },
    );
    await waitFor(() =>
      expect(mounted.result.current.resources.endpoints).toEqual([]),
    );
    await waitFor(() =>
      expect(mounted.result.current.resources.agentRoster).toEqual([]),
    );

    const supplied = new Set(
      Object.entries(mounted.result.current.resources)
        .filter(([, value]) => value !== undefined)
        .map(([key]) => key),
    );
    for (const instance of settingsLayout.slots.main.instances) {
      const manifest = MODULE_REGISTRY[instance.moduleId];
      expect(manifest, instance.moduleId).toBeDefined();
      for (const key of manifest!.requires) {
        expect(supplied.has(key), `${instance.moduleId} requires ${key}`).toBe(true);
      }
    }
  });
});

describe("useTaskList", () => {
  it("resolves the list", async () => {
    vi.spyOn(api, "fetchTaskList").mockResolvedValue(
      taskSummaryPage(0, "Visible task"),
    );
    const { Wrapper } = wrapper();
    const { result } = renderHook(
      () => useTaskList("dev-contributor", 0, 50),
      { wrapper: Wrapper },
    );

    expect(result.current.isPending).toBe(true);
    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.data?.items).toHaveLength(1);
  });

  it("retains bounded pages for back-navigation without refetching", async () => {
    const pages = [taskSummaryPage(0, "Page zero"), taskSummaryPage(1, "Page one")];
    const load = vi.spyOn(api, "fetchTaskList").mockImplementation(
      (async (offset = 0) => pages[offset] ?? pages[0]) as unknown as typeof api.fetchTaskList,
    );
    const useBoundedTaskList = useTaskList as unknown as (
      devUserId: string,
      offset: number,
      limit: number,
    ) => { data?: Page<TaskSummary>; isPending: boolean };
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      ({ offset }) => useBoundedTaskList("dev-contributor", offset, 1),
      { initialProps: { offset: 0 }, wrapper: Wrapper },
    );
    await waitFor(() => expect(mounted.result.current.data?.offset).toBe(0));

    mounted.rerender({ offset: 1 });
    await waitFor(() => expect(mounted.result.current.data?.offset).toBe(1));
    mounted.rerender({ offset: 0 });

    expect(mounted.result.current.data?.offset).toBe(0);
    await act(async () => Promise.resolve());

    expect({
      calls: load.mock.calls.map((call) => call.slice(0, 2)),
      currentOffset: mounted.result.current.data?.offset,
      cachedTaskPages: client
        .getQueryCache()
        .findAll({ queryKey: ["tasks"] })
        .map((query) => query.queryKey),
    }).toEqual({
      calls: [
        [0, 1],
        [1, 1],
      ],
      currentOffset: 0,
      cachedTaskPages: [
        ["tasks", "dev-contributor", 0, 1, "", "", ""],
        ["tasks", "dev-contributor", 1, 1, "", "", ""],
      ],
    });
  });

  it("isolates delayed fork-source pages by identity", async () => {
    // Identity travels through the bridge cookie, not fetchTaskList's arguments (403);
    // the test tracks the in-flight identity itself and keys the request queue by it.
    let identity = "dev-contributor";
    const requests: Array<{
      identity: string;
      resolve: (page: Page<TaskSummary>) => void;
    }> = [];
    vi.spyOn(api, "fetchTaskList").mockImplementation(
      (() =>
        new Promise<Page<TaskSummary>>((resolve) => {
          requests.push({ identity, resolve });
        })) as unknown as typeof api.fetchTaskList,
    );
    const useIdentityTaskList = useTaskList as unknown as (
      devUserId: string,
      offset: number,
      limit: number,
    ) => { data?: Page<TaskSummary> };
    const { Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      ({ devUserId }) => useIdentityTaskList(devUserId, 0, 50),
      {
        initialProps: { devUserId: "dev-contributor" },
        wrapper: Wrapper,
      },
    );
    await waitFor(() => expect(requests).toHaveLength(1));

    identity = "dev-lab";
    mounted.rerender({ devUserId: "dev-lab" });
    await act(async () => {
      await Promise.resolve();
    });
    if (requests[1]) {
      await act(async () => {
        requests[1]?.resolve(taskSummaryPage(0, "New identity row"));
      });
      await waitFor(() =>
        expect(mounted.result.current.data?.items[0]?.title).toBe(
          "New identity row",
        ),
      );
    }
    await act(async () => {
      requests[0]?.resolve(taskSummaryPage(0, "Old identity row"));
    });

    expect({
      calls: requests.map((request) => request.identity),
      rendered: mounted.result.current.data?.items[0]?.title,
    }).toEqual({
      calls: ["dev-contributor", "dev-lab"],
      rendered: "New identity row",
    });
  });
});

function taskSummaryPage(offset: number, title: string): Page<TaskSummary> {
  return {
    items: [
      {
        id:
          offset === 0
            ? "138920ac-ccea-4887-b7f7-d8e53cd0d2f3"
            : "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
        org: "acme",
        name: offset === 0 ? "page-zero" : "page-one",
        title,
        domain: "finance",
        state: "accepted",
        version: "1",
        updatedAt: "2026-08-21T12:00:00Z",
        criteriaCount: 0,
        lastScore: null,
        provenance: "contributed",
      },
    ],
    total: 2,
    limit: 1,
    offset,
  };
}

describe("useWorkspace with a trial", () => {
  it("renders the task while a transcript read is still pending", async () => {
    vi.spyOn(api, "fetchTranscript").mockReturnValue(new Promise(() => {}));
    const { Wrapper } = wrapper();
    const mounted = renderHook(() => useWorkspace(fixtures.TASK_ID, fixtures.TRIAL_ID, intents), { wrapper: Wrapper });
    await waitFor(() => expect(mounted.result.current.resources.task).toBeDefined());
    expect(mounted.result.current.isLoading).toBe(false);
    expect(mounted.result.current.transcriptRead?.isPending).toBe(true);
    expect(mounted.result.current.error).toBeNull();
  });

  it("fills every resource in the envelope", async () => {
    const { Wrapper } = wrapper();
    const { result } = renderHook(
      () => useWorkspace(fixtures.TASK_ID, fixtures.TRIAL_ID, intents),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.isLoading).toBe(false));

    const { resources } = result.current;
    expect(resources.task?.id).toBe(fixtures.TASK_ID);
    expect(resources.criteria?.criteria.length).toBeGreaterThan(0);
    // No module reads a run list from the envelope: the task page's Runs section reads its own.
    expect(resources.trials).toBeUndefined();
    expect(resources.transcript?.trialId).toBe(fixtures.TRIAL_ID);
    expect(resources.grade?.trialId).toBe(fixtures.TRIAL_ID);
    expect(result.current.error).toBeNull();
  });

  it("reports loading while the first fetch is in flight", () => {
    const { Wrapper } = wrapper();
    const { result } = renderHook(
      () => useWorkspace(fixtures.TASK_ID, fixtures.TRIAL_ID, intents),
      { wrapper: Wrapper },
    );
    expect(result.current.isLoading).toBe(true);
  });
});

/** A finished trial as GET /trials/<id> returns it when the agent failed (trial 15514d03, 2026-10-12). */
function failedTrialWire(overrides: Record<string, unknown> = {}) {
  const errored = (dimension: string) => ({
    dimension,
    value: null,
    status: "errored",
    error: "agent_environment_error",
    attempts: 1,
    kind: "agent_failed",
  });
  return {
    trial_id: "15514d03-1e75-4d6f-997a-c2b2bc9a9f05",
    job_id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
    trial_name: "widget__failed",
    trial_uri: null,
    task_id: fixtures.TASK_ID,
    task_name: "bookkeeping/q3-ledger-reconcile",
    task_checksum: null,
    task_digest: fixtures.task.digest,
    dataset_source: null,
    agent_name: "codex",
    agent_version: "1.2.3",
    model_name: "gpt-5.2",
    model_provider: "openai",
    credential_source: "byo_api_key",
    verifier_environment_mode: "separate",
    exception_type: null,
    attempt_outcome: "failed",
    started_at: "2026-08-19T10:00:00Z",
    finished_at: "2026-08-19T10:01:00Z",
    n_input_tokens: 0,
    n_cache_tokens: 0,
    n_output_tokens: 0,
    cost_usd: 0,
    cost_measurement_source: "harbor_context",
    submitted_by: "dev-admin",
    redacted: false,
    can_analyze: false,
    artifacts_digest: null,
    rewards: ["findings", "format", "recall", "reward"].map(errored),
    criterion_results: [],
    harbor_payload: {},
    ...overrides,
  };
}

describe("useWorkspace with a trial that has no grade or transcript", () => {
  /** Mirrors providers.tsx (retry: 1); a rejected query then stays pending through its retry. */
  function retryingWrapper() {
    const client = new QueryClient({
      defaultOptions: {
        queries: { retry: 1, retryDelay: 600_000, gcTime: 0, staleTime: 0 },
      },
    });
    const Wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    return Wrapper;
  }

  /** Stubs the trial detail with `wire` (read on every request) and a hidden stream. */
  function serveTrial(wire: Record<string, unknown>) {
    // A hidden stream (404) is the stream's own absence; resolving would make the hook reconnect in a loop.
    vi.spyOn(streamApi, "streamTrial").mockRejectedValue(
      new streamApi.TrialStreamError("no stream", 404, false),
    );
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        return url.split("?")[0].endsWith(`/trials/${wire.trial_id}`)
          ? Response.json(wire)
          : new Response(JSON.stringify({ detail: "not found" }), {
              status: 404,
              headers: { "content-type": "application/json" },
            });
      }),
    );
  }

  it("settles for a finished trial whose every reward dimension errored", async () => {
    const wire = failedTrialWire();
    serveTrial(wire);
    const mounted = renderHook(
      () => useWorkspace(undefined, wire.trial_id as string, intents, "dev-admin"),
      { wrapper: retryingWrapper() },
    );

    await waitFor(() => expect(mounted.result.current.isLoading).toBe(false));
    expect(mounted.result.current.error).toBeNull();
    expect(mounted.result.current.resources.grade).toBeUndefined();
    await waitFor(() => expect(mounted.result.current.resources.transcript?.status).toBe("error"));
  });

  it("settles for a trial that never started and has no transcript", async () => {
    const wire = failedTrialWire({
      started_at: null,
      finished_at: null,
      attempt_outcome: null,
      rewards: [],
    });
    serveTrial(wire);
    const mounted = renderHook(
      () => useWorkspace(undefined, wire.trial_id as string, intents, "dev-admin"),
      { wrapper: retryingWrapper() },
    );

    await waitFor(() => expect(mounted.result.current.isLoading).toBe(false));
    expect(mounted.result.current.error).toBeNull();
    expect(mounted.result.current.resources.grade).toBeUndefined();
    expect(mounted.result.current.resources.transcript).toBeUndefined();
  });
});

describe("useWorkspace grade and queued trials", () => {
  /** Mirrors providers.tsx (retry: 1); a rejected query then stays pending through its retry. */
  function retryingWrapper() {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: 1, retryDelay: 600_000, gcTime: 0, staleTime: 0 } },
    });
    const Wrapper = ({ children }: { children: ReactNode }) => (
      <LiveQueryProvider client={client}>
        {children}
      </LiveQueryProvider>
    );
    return Wrapper;
  }

  /** Serves whatever trial `current()` returns at request time, and a hidden stream. */
  function serveCurrent(current: () => Record<string, unknown>) {
    vi.spyOn(streamApi, "streamTrial").mockRejectedValue(
      new streamApi.TrialStreamError("no stream", 404, false),
    );
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const wire = current();
        return String(input).split("?")[0].endsWith(`/trials/${wire.trial_id}`)
          ? Response.json(wire)
          : new Response(JSON.stringify({ detail: "not found" }), {
              status: 404,
              headers: { "content-type": "application/json" },
            });
      }),
    );
  }

  it("settles while a failing grade request is still retrying", async () => {
    const wire = failedTrialWire();
    serveCurrent(() => wire);
    vi.spyOn(api, "fetchGrade").mockRejectedValue(new Error("grade service down"));
    const mounted = renderHook(
      () => useWorkspace(undefined, wire.trial_id as string, intents, "dev-admin"),
      { wrapper: retryingWrapper() },
    );

    await waitFor(() => expect(mounted.result.current.isLoading).toBe(false));
    await waitFor(() => expect(mounted.result.current.resources.transcript?.status).toBe("error"));
    expect(mounted.result.current.resources.grade).toBeUndefined();
  });

  it("re-reads a queued trial when it starts, never on a timer", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let wire = failedTrialWire({
        started_at: null,
        finished_at: null,
        attempt_outcome: null,
        rewards: [],
      });
      serveCurrent(() => wire);
      const mounted = renderHook(
        () => useWorkspace(undefined, wire.trial_id as string, intents, "dev-admin"),
        { wrapper: retryingWrapper() },
      );
      await waitFor(() => expect(mounted.result.current.isLoading).toBe(false));
      expect(mounted.result.current.resources.transcript).toBeUndefined();

      wire = { ...wire, started_at: "2026-08-19T10:00:00Z" };
      await act(async () => {
        await vi.advanceTimersByTimeAsync(120_000);
      });
      expect(mounted.result.current.resources.transcript).toBeUndefined();
      const subject = `trial:${wire.trial_id as string}`;
      expect(streamSubjects()).toContain(subject);
      await act(async () => {
        emitChange([subject]);
        await vi.advanceTimersByTimeAsync(1);
      });
      await waitFor(() =>
        expect(mounted.result.current.resources.transcript?.status).toBe("running"),
      );
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("useWorkspace without a trial", () => {
  /**
   * The bug this prevents: a disabled query is `isPending` forever, so a naive
   * `queries.some(q => q.isPending)` leaves the workbench on "loading
   * workspace…" for any task that has never been run.
   */
  it("settles rather than hanging on the disabled trial queries", async () => {
    const { Wrapper } = wrapper();
    const { result } = renderHook(
      () => useWorkspace(fixtures.TASK_ID, undefined, intents),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.resources.task).toBeDefined();
    expect(result.current.resources.transcript).toBeUndefined();
    expect(result.current.resources.grade).toBeUndefined();
  });

  it("never issues the trial requests at all", async () => {
    const { client, Wrapper } = wrapper();
    const { result } = renderHook(
      () => useWorkspace(fixtures.TASK_ID, undefined, intents),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(client.getQueryState(queryKeys.transcript(""))?.status).toBe("pending");
    expect(client.getQueryState(queryKeys.transcript(""))?.fetchStatus).toBe("idle");
  });
});

describe("useWorkspace authoring mode", () => {
  it("loads the real revision-scoped workspace and replaces its cache after a write", async () => {
    const initial: authoringApi.AuthoringWorkspace = {
      draftId: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
      revisionId: "36af7554-ad7d-4141-b9bb-d31b12933aa0",
      task: { ...fixtures.task, instruction: "Server instruction" },
      criteria: { ...fixtures.criteria, criteria: [...fixtures.criteria.criteria] },
    };
    const updated: authoringApi.AuthoringWorkspace = {
      ...initial,
      revisionId: "6b914e4b-d3ca-439f-b208-1d37e5d3a5d2",
      task: { ...initial.task, instruction: "Saved instruction" },
    };
    const load = vi
      .spyOn(authoringApi, "loadAuthoringWorkspace")
      .mockResolvedValue(initial);
    const write = vi
      .spyOn(authoringApi, "writeAuthoringInstruction")
      .mockResolvedValue(updated);
    const fixtureTask = vi.spyOn(api, "fetchTask");
    const fixtureCriteria = vi.spyOn(api, "fetchCriteria");
    const { client, Wrapper } = wrapper();
    const mounted = renderHook(
      () =>
        useWorkspace(
          fixtures.TASK_ID,
          undefined,
          intents,
          "dev-contributor",
          "authoring",
        ),
      { wrapper: Wrapper },
    );

    await waitFor(() =>
      expect(mounted.result.current.resources.task?.instruction).toBe(
        "Server instruction",
      ),
    );
    expect(load).toHaveBeenCalledWith(fixtures.TASK_ID);
    expect(fixtureTask).not.toHaveBeenCalled();
    expect(fixtureCriteria).not.toHaveBeenCalled();

    await act(async () => {
      await mounted.result.current.actions["task.setInstruction"]?.(
        "Saved instruction",
      );
    });

    expect(write).toHaveBeenCalledWith(
      initial,
      "Saved instruction",
    );
    await waitFor(() =>
      expect(mounted.result.current.resources.task?.instruction).toBe(
        "Saved instruction",
      ),
    );
    expect(
      client.getQueryData(
        queryKeys.authoringWorkspace(fixtures.TASK_ID, "dev-contributor"),
      ),
    ).toEqual(updated);
  });

  it("keeps draft authoring cache unchanged when an instruction save rejects", async () => {
    const initial: authoringApi.AuthoringWorkspace = {
      draftId: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
      revisionId: "36af7554-ad7d-4141-b9bb-d31b12933aa0",
      task: { ...fixtures.task, instruction: "Server instruction" },
      criteria: { ...fixtures.criteria, criteria: [...fixtures.criteria.criteria] },
    };
    vi.spyOn(authoringApi, "loadAuthoringWorkspace").mockResolvedValue(initial);
    vi.spyOn(authoringApi, "writeAuthoringInstruction").mockRejectedValue(
      new Error("revision conflict"),
    );
    const { client, Wrapper } = wrapper();
    const mounted = renderHook(
      () =>
        useWorkspace(
          fixtures.TASK_ID,
          undefined,
          intents,
          "dev-contributor",
          "authoring",
        ),
      { wrapper: Wrapper },
    );
    const key = queryKeys.authoringWorkspace(
      fixtures.TASK_ID,
      "dev-contributor",
    );

    await waitFor(() =>
      expect(mounted.result.current.resources.task?.instruction).toBe(
        "Server instruction",
      ),
    );
    await act(async () => {
      await expect(
        mounted.result.current.actions["task.setInstruction"]?.(
          "Unsaved newer instruction",
        ),
      ).rejects.toThrow("revision conflict");
    });

    expect(client.getQueryData(key)).toEqual(initial);
    expect(mounted.result.current.resources.task?.instruction).toBe(
      "Server instruction",
    );
  });
});

describe("useWorkspace with a live trial", () => {
  const liveRef = "7db115b0-5575-4d8a-a6f1-dd2481988ceb:codex-0";
  const INGESTED_TRIAL = "9685c7af-2e5b-49d0-8eb9-e7fe3c5d7979";

  /** Provide recorded metadata once a stream names its ingested trial. */
  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(null, { status: 404 })));
    vi.spyOn(api, "fetchApiTrial").mockImplementation(
      /** Return the detail for the id authorized by the query. */
      async (id) => trialDetail(id),
    );
  });

  it("streams preview data, resumes its cursor, and replaces it with terminal ATIF", async () => {
    const fetchTranscript = vi.spyOn(api, "fetchTranscript").mockResolvedValue({
      ...fixtures.transcript, trialId: "36af7554-ad7d-4141-b9bb-d31b12933aa0", agentVersion: "0.145.0",
    });
    const fetchGrade = vi.spyOn(api, "fetchGrade");
    let calls = 0;
    const stream = vi
      .spyOn(streamApi, "streamTrial")
      .mockImplementation(async (_reference, onEvent, _signal, cursor) => {
        calls += 1;
        if (calls === 1) {
          expect(cursor).toBeUndefined();
          await onEvent({
            type: "state",
            data: {
              stream_ref: liveRef,
              trial_name: "codex-0",
              agent_name: "codex",
              model_name: "gpt-5.2",
              state: "running",
              last_step_id: 0,
              estimated_cost_usd: 0.25,
            },
          });
          await onEvent({
            type: "step",
            id: 1,
            data: { step_id: 1, source: "agent", message: "working" },
          });
          throw new streamApi.TrialStreamError("disconnected", null, true);
        }
        expect(cursor).toBe(1);
        await onEvent({
          type: "complete",
          data: {
            state: "complete",
            trial_id: "36af7554-ad7d-4141-b9bb-d31b12933aa0",
            trajectory: {
              schema_version: "ATIF-v1.7",
              agent: { name: "codex", model_name: "gpt-5.2" },
              steps: [
                {
                  step_id: 1,
                  source: "agent",
                  timestamp: "2026-08-19T09:00:00Z",
                  message: "d".repeat(40_000),
                  tool_calls: [
                    {
                      tool_call_id: "terminal-1",
                      function_name: "finish",
                      arguments: {},
                    },
                  ],
                },
              ],
              final_metrics: { total_cost_usd: 0.3 },
            },
          },
        });
      });
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useWorkspace(fixtures.TASK_ID, liveRef, intents, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() =>
      expect(mounted.result.current.resources.transcript).toMatchObject({
        trialId: "36af7554-ad7d-4141-b9bb-d31b12933aa0",
        agentVersion: "0.145.0",
        status: "complete",
        costUsd: 0.3,
        costMeasurementSource: "atif_final_metrics",
        tokens: { input: null, cache: null, output: null },
        steps: [{ kind: "final", detail: "d".repeat(40_000) }, { kind: "tool", name: "finish" }],
        finalAnswer: "d".repeat(40_000),
      }),
    );
    expect(stream).toHaveBeenCalledTimes(2);
    expect(
      JSON.stringify(mounted.result.current.resources.transcript),
    ).not.toContain("working");
    // The recorded row is looked up only under the ingested id the terminal event named.
    await waitFor(() => expect(fetchTranscript.mock.calls.map(([id]) => id)).toEqual([
      "36af7554-ad7d-4141-b9bb-d31b12933aa0",
    ]));
    expect(fetchGrade).not.toHaveBeenCalled();
    expect(mounted.result.current.resources.grade).toBeUndefined();
  });

  it("labels a completed team preview without implying a missing agent transcript", async () => {
    vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      await onEvent({ type: "state", data: {
        stream_ref: liveRef, trial_name: "team", agent_name: "team-harness", state: "running", last_step_id: 0,
      } });
      await onEvent({ type: "step", id: 1, data: { step_id: 1, source: "agent", message: "team started" } });
      await onEvent({ type: "complete", data: { state: "complete", trial_id: null, trajectory: null } });
    });
    const { Wrapper } = wrapper();
    const { result } = renderHook(() => useWorkspace(undefined, liveRef, intents, "dev-contributor"), { wrapper: Wrapper });
    await waitFor(() => expect(result.current.resources.transcript?.status).toBe("complete"));
    expect(result.current.resources.transcript?.steps).toMatchObject([
      { id: "1", detail: "team started" }, { kind: "setup", name: "Team summary", detail: expect.stringContaining("preview") },
    ]);
  });

  it("keeps the team label when the recorded fallback names a different agent", async () => {
    vi.spyOn(streamApi, "fetchRecordedTrajectory").mockResolvedValue({
      kind: "trajectory",
      trajectory: { schema_version: "ATIF-v1.7", agent: { name: "recorder" },
        steps: [{ step_id: 1, source: "agent", message: "recorded activity" }] },
    });
    vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      await onEvent({ type: "state", data: {
        stream_ref: liveRef, trial_name: "team", agent_name: "team-harness", state: "running", last_step_id: 0,
      } });
      await onEvent({ type: "complete", data: { state: "complete", trial_id: INGESTED_TRIAL, trajectory: null } });
    });
    const { Wrapper } = wrapper();
    const { result } = renderHook(() => useLiveTranscript(liveRef, "dev-contributor"), { wrapper: Wrapper });
    await waitFor(() => expect(result.current.transcript?.agent).toBe("recorder"));
    expect(result.current.transcript?.steps).toMatchObject([
      { detail: "recorded activity" }, { name: "Team summary", detail: expect.stringContaining("recorded transcript") },
    ]);
  });

  it("recognizes stored seats after completion without restarting the stream", async () => {
    const detail = trialDetail(INGESTED_TRIAL, { agent_name: "custom" });
    detail.team_members = api.trialWireSchema.parse({
      ...detail, team_members: [{ seat_name: "reviewer", lifecycle_status: "completed" }],
    }).team_members;
    vi.spyOn(api, "fetchApiTrial").mockResolvedValue(detail);
    vi.spyOn(api, "fetchTranscript").mockResolvedValue({
      ...fixtures.transcript, trialId: INGESTED_TRIAL, agent: "custom", steps: [], costUsd: 0.42,
    });
    vi.spyOn(streamApi, "fetchRecordedTrajectory").mockResolvedValue(null);
    const stream = vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      await onEvent({ type: "complete", data: { state: "complete", trial_id: INGESTED_TRIAL, trajectory: null } });
    });
    const { Wrapper } = wrapper({ gcTime: 60_000 });
    const { result, rerender } = renderHook((id) => useWorkspace(undefined, id, intents, "dev-contributor"),
      { initialProps: liveRef, wrapper: Wrapper });
    await waitFor(() => expect(result.current.resources.transcript?.status).toBe("complete"));
    rerender(INGESTED_TRIAL);
    await waitFor(() => expect(result.current.recordedTrial?.team_members[0]?.seat_name).toBe("reviewer"));
    expect(result.current.resources.transcript).toMatchObject({
      costUsd: 0.42, steps: [{ kind: "setup", name: "Team summary" }],
    });
    expect(stream).toHaveBeenCalledTimes(1);
  });

  it("keeps the recorded version check when terminal ATIF replaces the transcript (Codex, PR 492)", async () => {
    const trialId = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
    vi.spyOn(api, "fetchApiTrial").mockResolvedValue(trialDetail(trialId, { finished_at: null }));
    vi.spyOn(api, "fetchTranscript").mockResolvedValue({
      ...fixtures.transcript,
      trialId,
      agentVersion: "2.1.280",
      reportedAgentVersion: "2.1.279",
      agentVersionCheck: "mismatch",
    });
    vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      await onEvent({
        type: "complete",
        data: {
          state: "complete",
          trial_id: trialId,
          trajectory: {
            schema_version: "ATIF-v1.7",
            agent: { name: "claude-code", model_name: "claude-sonnet-5" },
            steps: [{ step_id: 1, source: "agent", message: "streamed-final" }],
          },
        },
      });
    });
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useWorkspace(fixtures.TASK_ID, trialId, intents, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() =>
      expect(JSON.stringify(mounted.result.current.resources.transcript)).toContain(
        "streamed-final",
      ),
    );
    await waitFor(() =>
      expect(mounted.result.current.resources.transcript).toMatchObject({
        agentVersion: "2.1.280",
        reportedAgentVersion: "2.1.279",
        agentVersionCheck: "mismatch",
      }),
    );
  });

  it("retains compact trial metadata and discards a closed legacy fallback body", async () => {
    const trialId = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
    vi.spyOn(api, "fetchTranscript").mockResolvedValue({ ...fixtures.transcript, trialId, steps: [] });
    vi.spyOn(streamApi, "streamTrial").mockImplementation(() => new Promise(() => {}));
    vi.spyOn(streamApi, "fetchRecordedTrajectory").mockResolvedValue({
      kind: "trajectory",
      trajectory: { schema_version: "ATIF-v1.7", agent: { name: "codex" }, steps: [{ step_id: 1, source: "agent", message: "x".repeat(1_000) }] },
    });
    const { client, Wrapper } = wrapper({ gcTime: 5 * 60_000 });
    const mounted = renderHook(() => useWorkspace(fixtures.TASK_ID, trialId, intents, "dev-contributor"), { wrapper: Wrapper });
    await waitFor(() => expect(mounted.result.current.resources.transcript?.steps.length).toBeGreaterThan(0));
    const key = queryKeys.transcript(trialId, "dev-contributor");
    expect(client.getQueryData(key)).toBeDefined();

    mounted.unmount();

    await waitFor(() => expect(client.getQueryCache().find({ queryKey: [...key, "fallback"], exact: true })).toBeUndefined());
    expect(client.getQueryData<{ steps: unknown[] }>(key)?.steps).toEqual([]);
  });

  it("passes the query's cancel signal to the recorded-trajectory read", async () => {
    const trialId = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
    vi.spyOn(api, "fetchTranscript").mockResolvedValue({ ...fixtures.transcript, trialId, steps: [] });
    vi.spyOn(streamApi, "streamTrial").mockImplementation(() => new Promise(() => {}));
    const fetchRecorded = vi.spyOn(streamApi, "fetchRecordedTrajectory").mockResolvedValue(null);
    const { Wrapper } = wrapper();
    renderHook(() => useWorkspace(fixtures.TASK_ID, trialId, intents, "dev-contributor"), { wrapper: Wrapper });
    await waitFor(() => expect(fetchRecorded).toHaveBeenCalledWith(trialId, expect.any(AbortSignal), undefined, trialDetail(trialId)));
  });

  it("shows the recorded version once a live reference's trial is ingested (code review 64bb60d71)", async () => {
    const reference = "0f5d7f5e-2d2b-4a8e-9d7c-6c1f4b3a2e10:or_clarify_032__Ab3dE";
    const trialId = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
    let ingest!: () => void;
    const fetchTranscript = vi.spyOn(api, "fetchTranscript").mockReturnValue(
      new Promise((resolve) => {
        ingest = () =>
          resolve({
            ...fixtures.transcript,
            trialId,
            agentVersion: "2.1.280",
            reportedAgentVersion: "2.1.280",
            agentVersionCheck: "match",
          });
      }),
    );
    vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      await onEvent({
        type: "complete",
        data: {
          state: "complete",
          trial_id: trialId,
          trajectory: {
            schema_version: "ATIF-v1.7",
            agent: { name: "claude-code", model_name: "claude-sonnet-5" },
            steps: [{ step_id: 1, source: "agent", message: "streamed-final" }],
          },
        },
      });
    });
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useWorkspace(fixtures.TASK_ID, reference, intents, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(fetchTranscript).toHaveBeenCalled());
    // The finished stream stays on screen while the recorded row loads.
    await waitFor(() => expect(mounted.result.current.isLoading).toBe(false));
    await act(async () => ingest());
    await waitFor(() =>
      expect(mounted.result.current.resources.transcript).toMatchObject({
        agentVersion: "2.1.280",
        agentVersionCheck: "match",
      }),
    );
    expect(fetchTranscript).toHaveBeenCalledWith(trialId, "dev-contributor", trialDetail(trialId));
    expect(JSON.stringify(mounted.result.current.resources.transcript)).toContain(
      "streamed-final",
    );
  });

  it("keeps an unpinned trial's recorded version when terminal ATIF replaces the transcript (CodeRabbit, PR 499)", async () => {
    const trialId = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
    vi.spyOn(api, "fetchApiTrial").mockResolvedValue(trialDetail(trialId, { finished_at: null }));
    vi.spyOn(api, "fetchTranscript").mockResolvedValue({
      ...fixtures.transcript,
      trialId,
      agentVersion: "2.1.279",
      reportedAgentVersion: "2.1.279",
      agentVersionCheck: null,
    });
    vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      await onEvent({
        type: "complete",
        data: {
          state: "complete",
          trial_id: trialId,
          trajectory: {
            schema_version: "ATIF-v1.7",
            agent: { name: "claude-code", model_name: "claude-sonnet-5" },
            steps: [{ step_id: 1, source: "agent", message: "streamed-final" }],
          },
        },
      });
    });
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useWorkspace(fixtures.TASK_ID, trialId, intents, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() =>
      expect(JSON.stringify(mounted.result.current.resources.transcript)).toContain(
        "streamed-final",
      ),
    );
    await waitFor(() =>
      expect(mounted.result.current.resources.transcript).toMatchObject({
        agentVersion: "2.1.279",
        reportedAgentVersion: "2.1.279",
      }),
    );
  });

  it("drops events from the prior identity immediately after an identity switch", async () => {
    // Identity travels through the bridge cookie, not streamTrial's arguments (403);
    // each identity's stream is a distinct call, keyed by call order, not a `user` arg.
    const listeners: ((event: streamApi.TrialStreamEvent) => void | Promise<void>)[] = [];
    vi.spyOn(streamApi, "streamTrial").mockImplementation(
      async (_reference, onEvent, signal) => {
        listeners.push(onEvent);
        await new Promise<void>((resolve) =>
          signal?.addEventListener("abort", () => resolve(), { once: true }),
        );
      },
    );
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      ({ user }) => useWorkspace(fixtures.TASK_ID, liveRef, intents, user),
      { wrapper: Wrapper, initialProps: { user: "dev-contributor" } },
    );
    await waitFor(() => expect(listeners[0]).toBeDefined());
    await act(async () => {
      await listeners[0]?.({
        type: "step",
        id: 1,
        data: { step_id: 1, source: "agent", message: "old-user-content" },
      });
    });
    await waitFor(() =>
      expect(mounted.result.current.resources.transcript?.steps[0]?.detail).toBe(
        "old-user-content",
      ),
    );

    mounted.rerender({ user: "dev-lab" });
    await waitFor(() => expect(listeners[1]).toBeDefined());
    expect(mounted.result.current.resources.transcript).toBeUndefined();
    await act(async () => {
      await listeners[0]?.({
        type: "complete",
        data: {
          state: "complete",
          trial_id: null,
          trajectory: {
            schema_version: "ATIF-v1.7",
            agent: { name: "codex" },
            steps: [
              { step_id: 1, source: "agent", message: "stale-private-content" },
            ],
          },
        },
      });
      await listeners[1]?.({
        type: "step",
        id: 1,
        data: { step_id: 1, source: "agent", message: "new-user-content" },
      });
    });

    await waitFor(() =>
      expect(mounted.result.current.resources.transcript?.steps[0]?.detail).toBe(
        "new-user-content",
      ),
    );
    expect(
      JSON.stringify(mounted.result.current.resources.transcript),
    ).not.toContain("stale-private-content");
  });

  it("merges a burst of live steps once, not once per frame", async () => {
    const frames = 2_000;
    const original = Array.prototype.sort;
    const originalEvery = Array.prototype.every;
    let sorts = 0;
    let merges = 0;
    vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      // A counting wrapper: vi.spyOn on sort recurses through the spy's own arrays.
      Array.prototype.sort = function (this: unknown[], compare?: (a: unknown, b: unknown) => number) {
        sorts += 1;
        return original.call(this, compare);
      };
      // Each merge checks its run with one `every`, so this counts merges.
      Array.prototype.every = function (this: unknown[], ...args: Parameters<unknown[]["every"]>) {
        merges += 1;
        return originalEvery.apply(this, args);
      } as typeof originalEvery;
      try {
        for (let id = 1; id <= frames; id += 1) {
          await onEvent({ type: "step", id, data: { step_id: id, source: "agent", message: `m${id}` } });
        }
      } finally {
        Array.prototype.sort = original;
        Array.prototype.every = originalEvery;
      }
      await new Promise(() => undefined);
    });
    const { Wrapper } = wrapper();
    const live = renderHook(() => useLiveTranscript(liveRef, "dev-contributor"), { wrapper: Wrapper });

    await waitFor(() => expect(live.result.current.transcript?.steps.length).toBe(frames));
    expect(sorts).toBeLessThan(10);
    expect(merges).toBeLessThan(10);
  });

  it("stops after a non-retryable hidden stream without fixture fallback", async () => {
    const stream = vi.spyOn(streamApi, "streamTrial").mockRejectedValue(
      new streamApi.TrialStreamError("hidden", 404, false),
    );
    const fetchTranscript = vi.spyOn(api, "fetchTranscript");
    const fetchGrade = vi.spyOn(api, "fetchGrade");
    const { Wrapper } = wrapper();
    const live = renderHook(() => useLiveTranscript(liveRef, "dev-contributor"), {
      wrapper: Wrapper,
    });
    const mounted = renderHook(
      () => useWorkspace(fixtures.TASK_ID, liveRef, intents, "dev-contributor"),
      { wrapper: Wrapper },
    );

    // The stream failure is reported where it happened...
    await waitFor(() => expect(live.result.current.error).toBeInstanceOf(Error));
    // ...and is NOT page-fatal (ticket 137.3). A dead socket used to blank the
    // trial page through `useWorkspace.error`; only a task that will not load
    // does that now.
    await waitFor(() => expect(mounted.result.current.isLoading).toBe(false));
    expect(mounted.result.current.error).toBeNull();
    expect(mounted.result.current.resources.transcript).toBeUndefined();
    expect(stream).toHaveBeenCalledTimes(2);
    expect(fetchTranscript).not.toHaveBeenCalled();
    expect(fetchGrade).not.toHaveBeenCalled();
  });

  it("keeps a fatal disconnect over buffered steps instead of a later running preview", async () => {
    vi.useFakeTimers();
    vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      await onEvent({
        type: "step",
        id: 1,
        data: { step_id: 1, source: "agent", message: "buffered answer" },
      });
      throw new streamApi.TrialStreamError("stream refused", 403, false);
    });
    const { Wrapper } = wrapper();
    const mounted = renderHook(() => useLiveTranscript(liveRef, "dev-contributor"), {
      wrapper: Wrapper,
    });
    await act(async () => Promise.resolve());
    await act(async () => vi.advanceTimersByTimeAsync(200));

    const steps = mounted.result.current.transcript?.steps ?? [];
    expect(steps.some((step) => step.detail?.includes("buffered answer"))).toBe(true);
    expect(steps.at(-1)?.name).toBe("Live stream disconnected");

    mounted.unmount();
    vi.useRealTimers();
  });

  it("backs off repeated state-only reconnects instead of retrying at 10 Hz", async () => {
    vi.useFakeTimers();
    const stream = vi
      .spyOn(streamApi, "streamTrial")
      .mockImplementation(async (_reference, onEvent) => {
        await onEvent({
          type: "state",
          data: {
            stream_ref: liveRef,
            trial_name: "codex-0",
            agent_name: "codex",
            state: "running",
            last_step_id: 0,
          },
        });
        throw new streamApi.TrialStreamError("disconnected", null, true);
      });
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useLiveTranscript(liveRef, "dev-contributor"),
      { wrapper: Wrapper },
    );
    await act(async () => Promise.resolve());
    expect(stream).toHaveBeenCalledTimes(1);

    await act(async () => vi.advanceTimersByTimeAsync(100));
    expect(stream).toHaveBeenCalledTimes(2);
    await act(async () => vi.advanceTimersByTimeAsync(100));
    expect(stream).toHaveBeenCalledTimes(2);
    await act(async () => vi.advanceTimersByTimeAsync(100));
    expect(stream).toHaveBeenCalledTimes(3);

    mounted.unmount();
    vi.useRealTimers();
  });

  describe("degraded preview", () => {
    const paused: streamApi.LiveTrialState = {
      stream_ref: liveRef, trial_name: "codex-0", agent_name: "codex", model_name: null,
      state: "degraded", last_step_id: 2, detail: "live preview paused", live_tier: "raw",
      estimated_cost_usd: null, total_tokens: null, trial_id: null,
    };
    const running = { ...paused, state: "running", detail: null } as const;
    const repeated = "10:00:01  lead  checkpoint ok\n";

    /** An agent message can repeat under a new id. */
    function step(id: number, message = repeated): streamApi.TrialStreamEvent {
      return { type: "step", id, data: { step_id: id, timestamp: null, source: "agent", message } };
    }

    /** Deliver frames independently of the preview batch and the end of the connection. */
    function openPreview() {
      vi.useFakeTimers();
      const connection = Promise.withResolvers<void>();
      const stream = vi.spyOn(streamApi, "streamTrial").mockReturnValue(connection.promise);
      const { result } = renderHook(() => useLiveTranscript(liveRef, "dev-contributor"));
      const receive = stream.mock.calls[0]![1];
      /** Deliver one group of parsed frames in wire order. */
      const send = (...frames: streamApi.TrialStreamEvent[]) => act(async () => {
        for (const frame of frames) await receive(frame);
      });
      return { result, send, disconnect: connection.reject };
    }

    afterEach(() => { vi.useRealTimers(); });

    it("updates one notice when just the detail changes", async () => {
      const { result, send } = openPreview();
      await send(step(1), step(2), { type: "state", data: running },
        { type: "state", data: paused }, { type: "degraded", data: paused });
      await send({ type: "state", data: { ...paused, detail: "waiting for output" } });
      expect(result.current.transcript).toMatchObject({
        status: "running",
        steps: [{ id: "1" }, { id: "2" }, { id: "notice:degraded", kind: "setup", detail: "waiting for output" }],
      });
      expect(result.current.steps?.map((s) => [s.step_id, s.message])).toEqual([[1, repeated], [2, repeated]]);
    });

    it("keeps one notice through a step batch and clears it on recovery", async () => {
      const { result, send } = openPreview();
      await send(step(1), step(2), { type: "state", data: paused }, { type: "degraded", data: paused });
      await send(step(3, "more\n"));
      expect(result.current.steps).toHaveLength(2);
      await act(async () => vi.advanceTimersByTimeAsync(50));
      expect(result.current.steps?.map((s) => [s.step_id, s.message])).toEqual([
        [1, repeated], [2, repeated], [3, "more\n"],
      ]);
      expect(result.current.transcript?.steps).toMatchObject([
        { id: "1" }, { id: "2" }, { id: "3" }, { id: "notice:degraded", detail: "live preview paused" },
      ]);
      await send(step(4, "back\n"), { type: "state", data: { ...running, last_step_id: 4 } });
      await act(async () => vi.advanceTimersByTimeAsync(50));
      expect(result.current.transcript?.steps.map((s) => s.id)).toEqual(["1", "2", "3", "4"]);
    });

    it("shows a late viewer the degraded state before the announcement and drops it on completion", async () => {
      const { result, send } = openPreview();
      await send(step(1), step(2), { type: "state", data: { ...paused, detail: null } });
      expect(result.current.transcript?.steps.at(-1)).toMatchObject({
        id: "notice:degraded", detail: "Live preview temporarily unavailable.",
      });
      await send({ type: "complete", data: { state: "complete", trial_id: null, trajectory: null } });
      await act(async () => vi.advanceTimersByTimeAsync(50));
      expect(result.current.transcript).toMatchObject({
        status: "complete", steps: [{ id: "1" }, { id: "2" }, { id: "notice:no-structured-trajectory" }],
      });
    });

    it("forgets the previous execution before the new steps or state arrive", async () => {
      const { result, send } = openPreview();
      await send(step(1), step(2), { type: "degraded", data: paused }, step(3, "old\n"), { type: "reset" });
      await act(async () => vi.advanceTimersByTimeAsync(50));
      expect(result.current).toMatchObject({ steps: [], transcript: { agent: "unknown", steps: [] } });
      await send(step(1, "retry\n"));
      await act(async () => vi.advanceTimersByTimeAsync(50));
      expect(result.current.transcript).toMatchObject({ agent: "unknown", steps: [{ id: "1" }] });
      await send({ type: "state", data: { ...running, last_step_id: 1 } });
      expect(result.current.transcript).toMatchObject({ agent: "codex", steps: [{ id: "1" }] });
      expect(result.current.steps).toMatchObject([{ step_id: 1, message: "retry\n" }]);
    });

    it("shows the disconnect over retained output when a degraded stream is lost", async () => {
      const { result, send, disconnect } = openPreview();
      await send(step(1), step(2), { type: "state", data: paused }, { type: "degraded", data: paused });
      await act(async () => disconnect(new streamApi.TrialStreamError("stream refused", 403, false)));
      expect(result.current.transcript?.steps).toMatchObject([
        { id: "1" }, { id: "2" }, { id: "notice:disconnected", detail: "stream refused" },
      ]);
    });

    it("keeps a disconnect immediately after reset free of the old execution", async () => {
      const { result, send, disconnect } = openPreview();
      await send(step(1), step(2), { type: "degraded", data: paused }, { type: "reset" });
      await act(async () => disconnect(new streamApi.TrialStreamError("stream refused", 403, false)));
      await act(async () => vi.advanceTimersByTimeAsync(50));
      expect(result.current).toMatchObject({
        steps: [], partial: true,
        transcript: { agent: "unknown", steps: [{ id: "notice:disconnected", detail: "stream refused" }] },
      });
    });
  });

  it("reconnects after a degraded preview and replaces it on completion", async () => {
    vi.useFakeTimers();
    let calls = 0;
    const stream = vi
      .spyOn(streamApi, "streamTrial")
      .mockImplementation(async (_reference, onEvent, _signal, cursor) => {
        calls += 1;
        if (calls === 1) {
          expect(cursor).toBeUndefined();
          await onEvent({
            type: "degraded",
            data: {
              stream_ref: liveRef,
              trial_name: "codex-0",
              agent_name: "codex",
              state: "degraded",
              last_step_id: 0,
              detail: "native preview temporarily unavailable",
            },
          });
          throw new streamApi.TrialStreamError("disconnected", null, true);
        }
        expect(cursor).toBeUndefined();
        await onEvent({
          type: "state",
          data: {
            stream_ref: liveRef,
            trial_name: "codex-0",
            agent_name: "codex",
            state: "running",
            last_step_id: 0,
          },
        });
        await onEvent({
          type: "complete",
          data: {
            state: "complete",
            trial_id: "36af7554-ad7d-4141-b9bb-d31b12933aa0",
            trajectory: {
              schema_version: "ATIF-v1.7",
              agent: { name: "codex" },
              steps: [{ step_id: 1, source: "agent", message: "recovered" }],
            },
          },
        });
      });
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useLiveTranscript(liveRef, "dev-contributor"),
      { wrapper: Wrapper },
    );
    await act(async () => Promise.resolve());
    expect(mounted.result.current.transcript).toMatchObject({
      status: "running",
      steps: [
        expect.objectContaining({ detail: "native preview temporarily unavailable" }),
      ],
    });

    await act(async () => vi.advanceTimersByTimeAsync(100));

    expect(stream).toHaveBeenCalledTimes(2);
    expect(mounted.result.current.transcript).toMatchObject({
      trialId: "36af7554-ad7d-4141-b9bb-d31b12933aa0",
      status: "complete",
      steps: [expect.objectContaining({ detail: "recovered" })],
    });
    mounted.unmount();
    vi.useRealTimers();
  });

  it("pairs calls sharing one id with their results in order, without shifting queues", () => {
    const pairs = 1_000;
    // A counting wrapper: a vi.spyOn on shift recurses through the spy's own arrays.
    const original = Array.prototype.shift;
    let shifts = 0;
    Array.prototype.shift = function (this: unknown[]) {
      shifts += 1;
      return original.call(this);
    };
    try {
      const transcript = transcriptFromAtif(
        liveRef,
        {
          schema_version: "ATIF-v1.7",
          agent: { name: "codex" },
          steps: [
            {
              step_id: 1,
              source: "agent",
              tool_calls: Array.from({ length: pairs }, () => ({
                tool_call_id: "same", function_name: "calc", arguments: {},
              })),
              observation: {
                results: Array.from({ length: pairs }, (_, i) => ({
                  source_call_id: "same", content: `result-${i}`,
                })),
              },
            },
          ],
        },
        "running",
      );
      Array.prototype.shift = original;
      expect(shifts).toBeLessThan(10);
      const tools = transcript.steps.filter((step) => step.kind === "tool");
      expect(tools).toHaveLength(pairs);
      expect(JSON.stringify(tools[0])).toContain("result-0");
      expect(JSON.stringify(tools[pairs - 1])).toContain(`result-${pairs - 1}`);
    } finally {
      Array.prototype.shift = original;
    }
  });

  it("preserves keyed, encoded, and unkeyed tool observations", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "codex" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            tool_calls: [
              { tool_call_id: "c1", function_name: "calc", arguments: {} },
            ],
            observation: {
              results: [{ source_call_id: "c1", content: "object-result-42" }],
            },
          },
          {
            step_id: 2,
            source: "agent",
            observation:
              '{"results":[{"source_call_id":"c2","content":"encoded-result"}]}',
          },
          {
            step_id: 3,
            source: "agent",
            observation: "unkeyed-result",
          },
        ],
      },
      "running",
    );

    expect(JSON.stringify(transcript)).toContain("object-result-42");
    expect(JSON.stringify(transcript)).toContain("encoded-result");
    expect(JSON.stringify(transcript)).toContain("unkeyed-result");
  });

  it("redacts credential-shaped and keyed values before rendering live ATIF", () => {
    const secret = `sk-ant-api03-${"Z".repeat(40)}`;
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "codex" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            message: `exporting ${secret}`,
            tool_calls: [
              {
                tool_call_id: "c1",
                function_name: "bash",
                arguments: {
                  env: { headers: [`Authorization: ${secret}`] },
                  api_key: "short-opaque-value",
                },
              },
            ],
            observation: {
              results: [
                { source_call_id: "c1", content: `echo ${secret}` },
              ],
            },
          },
        ],
      },
      "running",
    );
    const rendered = JSON.stringify(transcript);

    // Arguments are masked as data here; message and result text is masked
    // when a viewer row mounts (module.test.tsx), so the raw text arrives whole.
    expect(transcript.steps[1]?.input).not.toContain(secret);
    expect(rendered).not.toContain("short-opaque-value");
    expect(rendered).toContain("redacted:anthropic-api-key");
    expect(rendered).toContain("redacted:keyed-secret");
    expect(transcript.steps[0]?.detail).toBe(`exporting ${secret}`);
  });

  /**
   * The raw streaming floor (ticket 137.1).
   *
   * Raw-ness is read off the trajectory's shape, never off the agent's name:
   * `agent_name !== "codex" → unsupported` is the dead-end this ticket exists
   * to retire, and keying the terminal pane on the name would bring it back
   * wearing different clothes.
   */
  it("orders live steps by step_id even when a batch lands late", async () => {
    vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      await onEvent({
        type: "state",
        data: {
          stream_ref: liveRef,
          trial_name: "pi-0",
          agent_name: "pi",
          model_name: "m",
          state: "running",
          last_step_id: 0,
          live_tier: "incremental",
        },
      });
      await onEvent({ type: "step", id: 2, data: { step_id: 2, source: "agent", message: "second" } });
      await onEvent({ type: "step", id: 1, data: { step_id: 1, source: "agent", message: "first" } });
      await onEvent({ type: "step", id: 2, data: { step_id: 2, source: "agent", message: "second again" } });
      await new Promise(() => {});
    });
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useLiveTranscript(liveRef, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() =>
      expect(mounted.result.current.transcript?.steps.map((s) => s.detail)).toEqual([
        "first",
        "second again",
      ]),
    );
    expect(mounted.result.current.transcript?.liveTier).toBe("incremental");
    expect(mounted.result.current.transcript?.phase).toBe("agent");
    mounted.unmount();
  });

  it("drops the dead execution's steps when the stream resets (448)", async () => {
    vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      for (const id of [1, 2, 3]) {
        await onEvent({ type: "step", id, data: { step_id: id, source: "agent", message: `first run ${id}` } });
      }
      await onEvent({ type: "reset" });
      await onEvent({ type: "step", id: 1, data: { step_id: 1, source: "agent", message: "retry 1" } });
      await new Promise(() => {});
    });
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useLiveTranscript(liveRef, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() =>
      expect(mounted.result.current.transcript?.steps.map((s) => s.detail)).toEqual([
        "retry 1",
      ]),
    );
    mounted.unmount();
  });

  it("gives every tool call its own row, with its input, result and failure tone", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "antigravity-cli" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            reasoning_content: "look first",
            message: "Checking.",
            tool_calls: [
              {
                tool_call_id: "a",
                function_name: "list_files",
                arguments: { Arguments: { path: "/" }, ServerName: "fs", ToolName: "list_files" },
              },
              { tool_call_id: "b", function_name: "run_command", arguments: { command: "ls -la\n", cwd: "/app" } },
            ],
            observation: {
              results: [
                { source_call_id: "a", content: "[error] Internal error: pattern missing" },
                { source_call_id: "b", content: "total 0\n" },
              ],
            },
          },
        ],
      },
      "complete",
    );

    expect(transcript.steps.map((s) => [s.kind, s.name])).toEqual([
      ["reasoning", "thinking"],
      ["final", "Final answer"],
      ["tool", "list_files"],
      ["tool", "run_command"],
    ]);
    const [, , listFiles, runCommand] = transcript.steps;
    expect(listFiles).toMatchObject({ detail: "path=/", failed: true, stepId: 1 });
    expect(listFiles?.result).toContain("pattern missing");
    expect(runCommand).toMatchObject({ detail: "ls -la  cwd=/app", failed: false });
    expect(runCommand?.input).toBe('ls -la\n\n{"cwd":"/app"}');
  });

  it("attaches a response's tokens to one row when it was only tool calls (Codex, PR 420)", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "antigravity-cli" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            metrics: { prompt_tokens: 900, completion_tokens: 60 },
            tool_calls: [
              { tool_call_id: "a", function_name: "read", arguments: { path: "/a" } },
              { tool_call_id: "b", function_name: "read", arguments: { path: "/b" } },
              { tool_call_id: "c", function_name: "read", arguments: { path: "/c" } },
            ],
            observation: {
              results: [
                { source_call_id: "a", content: "1" },
                { source_call_id: "b", content: "2" },
                { source_call_id: "c", content: "3" },
              ],
            },
          },
        ],
      },
      "complete",
    );

    expect(transcript.steps.map((s) => s.tokens)).toEqual([
      { input: 900, output: 60 },
      undefined,
      undefined,
    ]);
  });

  it("marks a result failed on the projector's [error] mark only, never on a word in ordinary output (Codex, PR 420)", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "claude-code" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            tool_calls: [
              { tool_call_id: "a", function_name: "grep", arguments: { pattern: "denied" } },
              { tool_call_id: "b", function_name: "bash", arguments: { command: "make" } },
            ],
            observation: {
              results: [
                {
                  source_call_id: "a",
                  content: 'src/auth.ts:12: throw new Error("permission denied");\n{"error": null}',
                },
                { source_call_id: "b", content: "[error] make: *** No rule to make target" },
              ],
            },
          },
        ],
      },
      "complete",
    );

    expect(transcript.steps.map((s) => [s.name, s.failed])).toEqual([
      ["grep", false],
      ["bash", true],
    ]);
  });

  it("gives an observation-only step's first result row the step's duration and tokens (Codex, PR 420 r5)", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "pi" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            timestamp: "2026-09-17T10:00:00Z",
            metrics: { prompt_tokens: 10, completion_tokens: 5 },
            observation: {
              results: [
                { source_call_id: "", content: "first" },
                { source_call_id: "", content: "second" },
              ],
            },
          },
          { step_id: 2, source: "agent", message: "done", timestamp: "2026-09-17T10:00:02Z" },
        ],
      },
      "complete",
    );

    const rows = transcript.steps.filter((s) => s.kind === "tool");
    expect(rows.map((r) => [r.durationMs, r.tokens])).toEqual([
      [2000, { input: 10, output: 5 }],
      [0, undefined],
    ]);
  });

  it("finds a closing failure mark without splitting a newline-heavy result into lines (Codex, PR 420 r7)", () => {
    const body = "\n".repeat(4 * 1024 * 1024) + "[error] tool reported failure\n";
    // The display bound is 200k characters; a split of the whole result would
    // allocate one string per line of a body that is legal up to 64 MiB.
    const split = String.prototype.split;
    const splitLengths: number[] = [];
    const spy = vi
      .spyOn(String.prototype, "split")
      .mockImplementation(function (this: string, ...args: unknown[]) {
        splitLengths.push(this.length);
        return (split as (...a: unknown[]) => string[]).apply(this, args);
      });
    try {
      const transcript = transcriptFromAtif(
        liveRef,
        {
          schema_version: "ATIF-v1.7",
          agent: { name: "claude-code" },
          steps: [
            {
              step_id: 1,
              source: "agent",
              tool_calls: [{ tool_call_id: "a", function_name: "bash", arguments: { command: "make" } }],
              observation: { results: [{ source_call_id: "a", content: body }] },
            },
          ],
        },
        "complete",
      );

      expect(transcript.steps.map((s) => s.failed)).toEqual([true]);
    } finally {
      spy.mockRestore();
    }
    expect(Math.max(0, ...splitLengths)).toBeLessThan(1024 * 1024);
  });

  it("marks a Goose result failed on the projector's [tool error] mark (Codex, PR 420 r5)", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "goose" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            tool_calls: [
              { tool_call_id: "a", function_name: "shell", arguments: { command: "make" } },
              { tool_call_id: "b", function_name: "shell", arguments: { command: "ls" } },
            ],
            observation: {
              results: [
                { source_call_id: "a", content: "[tool error] make: *** No rule to make target" },
                { source_call_id: "b", content: "a tool error is mentioned here, not marked" },
              ],
            },
          },
        ],
      },
      "complete",
    );

    expect(transcript.steps.map((s) => s.failed)).toEqual([true, false]);
  });

  it("keeps a trajectory that only reasons and answers structured, reasoning row included (Codex, PR 420)", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "pi" },
        steps: [
          { step_id: 1, source: "user", message: "What is 2+2?" },
          { step_id: 2, source: "agent", reasoning_content: "arithmetic", message: "4" },
        ],
      },
      "complete",
    );

    expect(transcript.liveTier).not.toBe("raw");
    expect(transcript.steps.map((s) => [s.kind, s.detail])).toEqual([
      ["setup", "Context collapsed"],
      ["reasoning", "arithmetic"],
      ["final", "4"],
    ]);
  });

  it("leaves a keyed observation that names another call as its own row, never the lone call's result (Codex, PR 420)", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "claude-code" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            tool_calls: [{ tool_call_id: "a", function_name: "bash", arguments: { command: "ls" } }],
            observation: { results: [{ source_call_id: "zzz", content: "stale" }] },
          },
          {
            step_id: 2,
            source: "agent",
            tool_calls: [{ tool_call_id: "b", function_name: "bash", arguments: { command: "pwd" } }],
            observation: { results: [{ source_call_id: "", content: "/app" }] },
          },
        ],
      },
      "complete",
    );

    expect(transcript.steps.map((s) => [s.name, s.detail, s.result])).toEqual([
      ["bash", "ls", undefined],
      ["Tool result", "zzz", "[zzz] stale"], // the recorded view prefixes a keyed result
      ["bash", "pwd", "/app"],
    ]);
  });

  it("recognises the claude-code projector's trailing error note (Codex, PR 420 r2)", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "claude-code" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            tool_calls: [{ tool_call_id: "a", function_name: "Bash", arguments: { command: "make" } }],
            observation: {
              results: [
                { source_call_id: "a", content: "make: *** [all] Error 2\n\n[error] tool reported failure" },
              ],
            },
          },
        ],
      },
      "complete",
    );

    expect(transcript.steps[0]).toMatchObject({ name: "Bash", failed: true });
  });

  it("attaches a response's duration to the row that carries its tokens, once (Codex, PR 420 r2)", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "antigravity-cli" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            timestamp: "2026-09-16T10:00:00Z",
            reasoning_content: "plan",
            tool_calls: [
              { tool_call_id: "a", function_name: "read", arguments: { path: "/a" } },
              { tool_call_id: "b", function_name: "read", arguments: { path: "/b" } },
            ],
            observation: {
              results: [
                { source_call_id: "a", content: "1" },
                { source_call_id: "b", content: "2" },
              ],
            },
          },
          { step_id: 2, source: "agent", timestamp: "2026-09-16T10:00:02Z", message: "done" },
        ],
      },
      "complete",
    );

    expect(transcript.steps.map((s) => [s.kind, s.durationMs])).toEqual([
      ["reasoning", 2000],
      ["tool", 0],
      ["tool", 0],
      ["final", 0],
    ]);
  });

  it("keeps the agent's own whitespace in narration and reasoning (Codex, PR 420 r2)", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "pi" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            reasoning_content: "  two spaces in\n",
            message: "    indented = True\n",
          },
        ],
      },
      "complete",
    );

    expect(transcript.steps.map((s) => s.detail)).toEqual(["  two spaces in\n", "    indented = True\n"]);
    expect(transcript.finalAnswer).toBe("    indented = True\n");
  });

  it("carries the terminal frame's attempt failure onto the live transcript (Codex, PR 420 r2)", async () => {
    const failure = { phase: "agent" as const, code: "agent_never_reached_model", message: "gateway returned 502", retryable: true };
    vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      await onEvent({
        type: "state",
        data: {
          stream_ref: liveRef,
          trial_name: "pi-0",
          agent_name: "pi",
          model_name: "m",
          state: "running",
          last_step_id: 0,
          live_tier: "incremental",
        },
      });
      await onEvent({
        type: "failed",
        data: {
          state: "failed",
          detail: "gateway returned 502",
          trial_id: INGESTED_TRIAL,
          attempt_failure: failure,
          trajectory: {
            schema_version: "ATIF-v1.7",
            agent: { name: "pi" },
            steps: [{ step_id: 1, source: "agent", message: "hello" }],
          },
        },
      });
    });
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useLiveTranscript(liveRef, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(mounted.result.current.transcript?.status).toBe("error"));
    expect(mounted.result.current.transcript?.attemptFailure).toEqual(failure);
    mounted.unmount();
  });

  it("names the phase the newest phase-bearing step reports, not always agent (Codex, PR 420 r2)", async () => {
    vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      await onEvent({
        type: "state",
        data: {
          stream_ref: liveRef,
          trial_name: "pi-0",
          agent_name: "pi",
          model_name: "m",
          state: "running",
          last_step_id: 0,
          live_tier: "incremental",
        },
      });
      await onEvent({ type: "step", id: 1, data: { step_id: 1, source: "agent", message: "working" } });
      await onEvent({
        type: "step",
        id: 2,
        data: { step_id: 2, source: "agent", message: "PASSED", extra: { phase: "verifier" } },
      });
      await new Promise(() => {});
    });
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useLiveTranscript(liveRef, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(mounted.result.current.transcript?.steps).toHaveLength(2));
    expect(mounted.result.current.transcript?.phase).toBe("verifier");
    mounted.unmount();
  });

  it("keeps every row of a 3,000-row trajectory, the first request included", () => {
    const n = 3_000;
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "claude-code" },
        steps: [
          { step_id: 1, source: "user", message: "the request" },
          ...Array.from({ length: n }, (_, i) => ({
            step_id: i + 2,
            source: "agent" as const,
            tool_calls: [{ tool_call_id: `c${i}`, function_name: "read", arguments: { path: `/${i}` } }],
            observation: { results: [{ source_call_id: `c${i}`, content: `r${i}` }] },
          })),
        ],
      },
      "complete",
    );

    expect(transcript.steps).toHaveLength(n + 1);
    expect(transcript.steps[0]?.name).toBe("User request");
    expect(transcript.steps.at(-1)?.result).toContain(`r${n - 1}`);
    expect(JSON.stringify(transcript.steps)).not.toContain("not shown");
  });

  it("expands every call and every unmatched result of one step", () => {
    const calls = 700;
    const loose = 600;
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "claude-code" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            tool_calls: Array.from({ length: calls }, (_, i) => ({
              tool_call_id: `c${i}`,
              function_name: "read",
              arguments: { path: `/${i}` },
            })),
            observation: {
              results: [
                ...Array.from({ length: calls }, (_, i) => ({ source_call_id: `c${i}`, content: `r${i}` })),
                ...Array.from({ length: loose }, (_, i) => ({ source_call_id: "", content: `loose${i}` })),
              ],
            },
          },
        ],
      },
      "complete",
    );

    const tools = transcript.steps.filter((s) => s.kind === "tool");
    expect(tools).toHaveLength(calls + loose);
    expect(tools[calls - 1]?.result).toContain(`r${calls - 1}`);
    expect(tools.at(-1)?.result).toContain(`loose${loose - 1}`);
    expect(JSON.stringify(transcript.steps)).not.toContain("not shown");
  });

  it("streams verifier stdout inline as output, its phase announcement as context (Codex, PR 420 r3)", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7-preview",
        agent: { name: "claude-code" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            message: "done",
            tool_calls: [{ tool_call_id: "a", function_name: "bash", arguments: { command: "ls" } }],
            observation: { results: [{ source_call_id: "a", content: "x" }] },
          },
          {
            step_id: 2,
            source: "system",
            message: "Verifier started.",
            extra: { phase: "verifier", status: "running", kind: "phase" },
          },
          {
            step_id: 3,
            source: "system",
            message: "PASSED 3 tests\n",
            extra: { phase: "verifier", status: "running", channel: "stdout" },
          },
        ],
      },
      "running",
    );

    expect(transcript.steps.map((s) => [s.kind, s.name])).toEqual([
      ["think", "Agent"],
      ["tool", "bash"],
      ["setup", "System context"],
      ["output", "verifier"],
    ]);
    expect(transcript.steps[3]).toMatchObject({ detail: "PASSED 3 tests\n", payload: "PASSED 3 tests\n" });
  });

  it("keeps the tail's arrival times on the terminal trajectory's unstamped steps (Codex, PR 420 r3)", async () => {
    vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      await onEvent({
        type: "state",
        data: {
          stream_ref: liveRef,
          trial_name: "pi-0",
          agent_name: "pi",
          model_name: "m",
          state: "running",
          last_step_id: 0,
          live_tier: "incremental",
        },
      });
      await onEvent({
        type: "step",
        id: 1,
        data: { step_id: 1, source: "agent", message: "one", timestamp: "2026-09-17T10:00:00Z" },
      });
      await onEvent({
        type: "step",
        id: 2,
        data: { step_id: 2, source: "agent", message: "two", timestamp: "2026-09-17T10:00:02Z" },
      });
      await onEvent({
        type: "complete",
        data: {
          state: "complete",
          trial_id: INGESTED_TRIAL,
          trajectory: {
            schema_version: "ATIF-v1.7",
            agent: { name: "pi" },
            steps: [
              { step_id: 1, source: "agent", message: "one" },
              { step_id: 2, source: "agent", message: "two" },
            ],
          },
        },
      });
    });
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useLiveTranscript(liveRef, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(mounted.result.current.transcript?.status).toBe("complete"));
    expect(mounted.result.current.transcript?.steps.map((s) => s.durationMs)).toEqual([2000, 0]);
    expect(mounted.result.current.transcript?.durationMs).toBe(2000);
    mounted.unmount();
  });

  it("projects a structureless agent trajectory to raw output steps", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7-preview",
        agent: { name: "antigravity-cli" },
        steps: [
          { step_id: 1, source: "user", message: "the task" },
          { step_id: 2, source: "agent", message: "reading files\n" },
          { step_id: 3, source: "agent", message: "patching\n" },
        ],
      },
      "running",
    );

    expect(transcript.steps.map((s) => s.kind)).toEqual([
      "setup",
      "output",
      "output",
    ]);
    // Both fields carry the whole chunk: `detail` is what the terminal pane
    // prints, `payload` is what a step-row renderer would expand.
    expect(transcript.steps[1]).toMatchObject({
      detail: "reading files\n",
      payload: "reading files\n",
    });
  });

  it("retains complete oversized evidence in an authoritative trajectory", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7-preview",
        agent: { name: "grok-build" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            message: "Checking the workspace.",
            tool_calls: [
              {
                tool_call_id: "shell-1",
                function_name: "run_terminal_command",
                arguments: { command: "pwd" },
              },
            ],
            observation: {
              results: [
                {
                  source_call_id: "shell-1",
                  content: "x".repeat(40_000),
                },
              ],
            },
          },
        ],
      },
      "running",
    );

    expect(transcript.steps).toEqual([
      expect.objectContaining({ kind: "think", name: "Agent", detail: "Checking the workspace." }),
      expect.objectContaining({ kind: "tool", name: "run_terminal_command", detail: "pwd" }),
    ]);
    expect(transcript.steps[1]?.result).toContain("x".repeat(40_000));
    expect(JSON.stringify(transcript.steps)).not.toContain("omitted from preview");
  });

  it("retains every redacted caller-visible field in an authoritative trajectory", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "grok-build" },
        steps: [
          { step_id: 1, source: "system", message: "c".repeat(40_000) },
          {
            step_id: 2,
            source: "agent",
            message: "n".repeat(40_000),
            tool_calls: [
              {
                tool_call_id: "tool-1",
                function_name: "t".repeat(40_000),
                arguments: {},
              },
            ],
          },
        ],
      },
      "running",
    );

    expect(transcript.steps[0]?.payload).toBe("c".repeat(40_000));
    expect(transcript.steps[1]?.detail).toBe("n".repeat(40_000));
    expect(transcript.steps[2]?.name).toBe("t".repeat(40_000));
    expect(JSON.stringify(transcript.steps)).not.toContain("omitted from preview");
  });

  /**
   * The promoted final answer (ticket 140.A).
   *
   * The `kind: "final"` row only ever appears when the last agent step made no
   * tool call, so a run that ends by writing a file had no visible answer at
   * all. `finalAnswer` is the last agent *message*, whatever else that step did.
   */
  it("surfaces the last agent message as the final answer, tool calls or not", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "codex" },
        steps: [
          { step_id: 1, source: "agent", message: "## Reconciled\n4 rows unmatched" },
          {
            step_id: 2,
            source: "agent",
            tool_calls: [
              { tool_call_id: "c1", function_name: "write_file", arguments: {} },
            ],
          },
        ],
      },
      "complete",
    );

    expect(transcript.finalAnswer).toBe("## Reconciled\n4 rows unmatched");
    // The timeline is unchanged: promotion adds a field, it does not restage
    // the rows a reader already knows how to read.
    expect(transcript.steps.map((s) => s.kind)).toEqual(["think", "tool"]);
  });

  // A closing step that carries only usage, as the projector writes it for an agy
  // response with no content or a log whose only usage is a lone `run_result`.
  const answerStep = {
    step_id: 19,
    source: "agent",
    message: "Created /app/summary.csv with three data rows.",
  } as const;
  const usageOnlyStep = {
    step_id: 22,
    source: "agent",
    message: "",
    llm_call_count: 1,
    metrics: {
      prompt_tokens: 32_760,
      completion_tokens: 954,
      cached_tokens: 14_499,
      total_tokens: 33_714,
    },
  } as const;

  it("keeps the answer the final row when a usage-only step closes the run", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "antigravity-cli" },
        steps: [
          {
            step_id: 18,
            source: "agent",
            message: "Created the file and verified it.",
            tool_calls: [{ tool_call_id: "c1", function_name: "submit_and_exit", arguments: {} }],
            observation: { results: [{ source_call_id: "c1", content: "recorded" }] },
          },
          answerStep,
          usageOnlyStep,
        ],
      },
      "complete",
    );

    expect(transcript.steps.map((s) => s.kind)).toEqual(["think", "tool", "final"]);
    expect(transcript.steps.at(-1)?.detail).toBe(answerStep.message);
  });

  it("lets a closing step that only holds a result demote the answer before it", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "antigravity-cli" },
        steps: [
          answerStep,
          {
            step_id: 20,
            source: "agent",
            observation: { results: [{ source_call_id: "c9", content: "exit 0" }] },
          },
        ],
      },
      "complete",
    );

    expect(transcript.steps.map((s) => s.kind)).toEqual(["think", "tool"]);
    expect(transcript.steps.at(-1)?.result).toBe("[c9] exit 0");
    expect(transcript.finalAnswer).toBe(answerStep.message);
  });

  it("still lets a closing step that only reasons demote the answer before it", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "antigravity-cli" },
        steps: [
          answerStep,
          { step_id: 20, source: "agent", reasoning_content: "checking once more" },
        ],
      },
      "complete",
    );

    expect(transcript.steps.map((s) => s.kind)).toEqual(["think", "reasoning"]);
    expect(transcript.finalAnswer).toBe(answerStep.message);
  });

  it("promotes nothing while the trial is still running", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "codex" },
        steps: [
          { step_id: 1, source: "agent", message: "still working" },
          {
            step_id: 2,
            source: "agent",
            tool_calls: [{ tool_call_id: "c1", function_name: "bash", arguments: {} }],
          },
        ],
      },
      "running",
    );

    expect(transcript.finalAnswer).toBeUndefined();
  });

  it("promotes nothing on the raw floor, where the pane is the whole output", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7-preview",
        agent: { name: "antigravity-cli" },
        steps: [{ step_id: 1, source: "agent", message: "patching\n" }],
      },
      "complete",
    );

    expect(transcript.finalAnswer).toBeUndefined();
    expect(transcript.steps[0]?.kind).toBe("output");
  });

  it("hands the promoted final answer to the viewer whole, to be masked when it mounts", () => {
    const secret = `sk-ant-api03-${"W".repeat(40)}`;
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "codex" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            tool_calls: [{ tool_call_id: "c1", function_name: "bash", arguments: {} }],
          },
          { step_id: 2, source: "agent", message: `done, used ${secret}` },
        ],
      },
      "complete",
    );

    expect(transcript.finalAnswer).toBe(`done, used ${secret}`);
  });

  it("keeps step rows once a trajectory shows any structure", () => {
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "antigravity-cli" },
        steps: [
          { step_id: 1, source: "agent", message: "thinking" },
          {
            step_id: 2,
            source: "agent",
            tool_calls: [
              { tool_call_id: "c1", function_name: "bash", arguments: {} },
            ],
          },
        ],
      },
      "complete",
    );

    expect(transcript.steps.map((s) => s.kind)).toEqual(["think", "tool"]);
  });

  it("hands raw output to the viewer whole, which masks it when it mounts", () => {
    const secret = `sk-ant-api03-${"Q".repeat(40)}`;
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7-preview",
        agent: { name: "antigravity-cli" },
        steps: [{ step_id: 1, source: "agent", message: `export KEY=${secret}` }],
      },
      "running",
    );

    expect(transcript.steps[0]?.detail).toBe(`export KEY=${secret}`);
    expect(transcript.steps[0]?.kind).toBe("output");
  });

  /**
   * A gap in the stream is not a verdict on the trial (ticket 137.2). Both of
   * these used to append `kind: "error"` — the ✗ that made every antigravity
   * run on the trial page read as a failed trial.
   */
  it("renders a degraded stream as a neutral notice, still running", async () => {
    vi.spyOn(streamApi, "streamTrial").mockImplementation(
      async (_reference, onEvent) => {
        await onEvent({
          type: "state",
          data: {
            stream_ref: liveRef,
            trial_name: "codex-0",
            agent_name: "antigravity-cli",
            state: "running",
            last_step_id: 0,
          },
        });
        await onEvent({
          type: "degraded",
          data: {
            stream_ref: liveRef,
            trial_name: "codex-0",
            agent_name: "antigravity-cli",
            state: "degraded",
            last_step_id: 0,
            detail: "native tail limit exceeded",
          },
        });
        await new Promise(() => {});
      },
    );
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useLiveTranscript(liveRef, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() =>
      expect(mounted.result.current.transcript?.steps).toHaveLength(1),
    );
    expect(mounted.result.current.transcript).toMatchObject({
      status: "running",
      steps: [
        {
          kind: "setup",
          name: "Live preview degraded",
          detail: "native tail limit exceeded",
        },
      ],
    });
    mounted.unmount();
  });

  it("does not turn a legacy unsupported stream into a failed trial", async () => {
    vi.spyOn(streamApi, "streamTrial").mockImplementation(
      async (_reference, onEvent) => {
        await onEvent({
          type: "unsupported",
          data: {
            stream_ref: liveRef,
            trial_name: "codex-0",
            agent_name: "claude-code",
            state: "unsupported",
            last_step_id: 0,
            detail: null,
          },
        });
      },
    );
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useLiveTranscript(liveRef, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() =>
      expect(mounted.result.current.transcript).toBeDefined(),
    );
    // The worker could not project this agent's log. The trial itself is still
    // running, so the status comes from the job and never from the gap.
    expect(mounted.result.current.transcript?.status).toBe("running");
    expect(mounted.result.current.transcript?.steps).toEqual([
      expect.objectContaining({ kind: "setup", name: "Live preview ended" }),
    ]);
    expect(
      mounted.result.current.transcript?.steps.some((s) => s.kind === "error"),
    ).toBe(false);
    mounted.unmount();
  });

  it("falls back to the recorded transcript when complete carries no trajectory (419)", async () => {
    const fetchRecorded = vi
      .spyOn(streamApi, "fetchRecordedTrajectory")
      .mockResolvedValue({
        kind: "trajectory",
        trajectory: {
          schema_version: "ATIF-v1.7",
          agent: { name: "pi", model_name: "pi-0.85.1" },
          steps: [
            {
              step_id: 1,
              source: "agent",
              timestamp: "2026-09-16T17:19:00Z",
              message: "recorded transcript text",
            },
          ],
          final_metrics: null,
        },
      });
    vi.spyOn(streamApi, "streamTrial").mockImplementation(
      async (_reference, onEvent) => {
        await onEvent({
          type: "state",
          data: {
            stream_ref: liveRef,
            trial_name: "pi-0",
            agent_name: "pi",
            state: "running",
            last_step_id: 0,
          },
        });
        // 419: a raw-floor agent (no ATIF projector) still ends `complete`.
        await onEvent({
          type: "complete",
          data: { state: "complete", trial_id: INGESTED_TRIAL, trajectory: null },
        });
      },
    );
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useLiveTranscript(liveRef, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() =>
      expect(mounted.result.current.transcript?.status).toBe("complete"),
    );
    // The recorded transcript lives under the ingested UUID, not the live ref.
    expect(fetchRecorded).toHaveBeenCalledWith(INGESTED_TRIAL, expect.any(AbortSignal));
    await waitFor(() =>
      expect(mounted.result.current.transcript?.steps).toEqual(
        expect.arrayContaining([
          expect.objectContaining({ detail: "recorded transcript text" }),
          expect.objectContaining({
            kind: "setup",
            name: "No structured trajectory",
          }),
        ]),
      ),
    );
    expect(
      mounted.result.current.transcript?.steps.some((s) => s.kind === "error"),
    ).toBe(false);
    mounted.unmount();
  });

  it("keeps the live preview when the opted-in recorded read answers 204 on completion", async () => {
    const previews: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (!String(url).includes("/artifacts/")) return new Response(null, { status: 404 });
      previews.push(String(url));
      return new Response(null, { status: 204 });
    }));
    vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      await onEvent({
        type: "state",
        data: { stream_ref: liveRef, trial_name: "pi-0", agent_name: "pi", state: "running", last_step_id: 0 },
      });
      await onEvent({ type: "complete", data: { state: "complete", trial_id: INGESTED_TRIAL, trajectory: null } });
    });
    const { Wrapper } = wrapper();
    const mounted = renderHook(() => useLiveTranscript(liveRef, "dev-contributor"), { wrapper: Wrapper });

    await waitFor(() => expect(previews).toHaveLength(1));

    expect(previews[0]).toMatch(/\/trials\/[^/]+\/artifacts\/agent\/trajectory\.json\?empty_if_unavailable=true$/);
    expect(mounted.result.current.transcript?.status).toBe("complete");
    expect(mounted.result.current.transcript?.steps.some((s) => s.kind === "error")).toBe(false);
    expect(mounted.result.current.transcript?.steps).toEqual(
      expect.arrayContaining([expect.objectContaining({ kind: "setup", name: "No structured trajectory" })]),
    );
    mounted.unmount();
  });

  it("reads an opted-in 204 recorded fallback as no steps, with no read error", async () => {
    const trialId = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
    const previews: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (!String(url).includes("/artifacts/")) return new Response(null, { status: 404 });
      previews.push(String(url));
      return new Response(null, { status: 204 });
    }));
    vi.spyOn(api, "fetchTranscript").mockResolvedValue({ ...fixtures.transcript, trialId, steps: [] });
    vi.spyOn(streamApi, "streamTrial").mockImplementation(() => new Promise(() => {}));
    const { Wrapper } = wrapper();
    const mounted = renderHook(() => useWorkspace(fixtures.TASK_ID, trialId, intents, "dev-contributor"), { wrapper: Wrapper });

    await waitFor(() => expect(previews).toHaveLength(1));
    await waitFor(() => expect(mounted.result.current.transcriptRead?.isPending).toBe(false));

    expect(previews[0]).toMatch(/\/artifacts\/agent\/trajectory\.json\?empty_if_unavailable=true$/);
    expect(mounted.result.current.transcriptRead?.error).toBeNull();
    expect(mounted.result.current.resources.transcript?.steps).toEqual([]);
    expect(previews).toHaveLength(1);
    mounted.unmount();
  });

  it("publishes completion before the recorded transcript arrives (Codex P2, PR 415 r2)", async () => {
    let resolveFetch!: (
      value: Awaited<ReturnType<typeof streamApi.fetchRecordedTrajectory>>,
    ) => void;
    const fetchRecorded = vi
      .spyOn(streamApi, "fetchRecordedTrajectory")
      .mockReturnValue(
        new Promise((resolve) => {
          resolveFetch = resolve;
        }),
      );
    vi.spyOn(streamApi, "streamTrial").mockImplementation(
      async (_reference, onEvent) => {
        await onEvent({
          type: "state",
          data: {
            stream_ref: liveRef,
            trial_name: "pi-0",
            agent_name: "pi",
            state: "running",
            last_step_id: 0,
          },
        });
        await onEvent({
          type: "complete",
          data: { state: "complete", trial_id: INGESTED_TRIAL, trajectory: null },
        });
      },
    );
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useLiveTranscript(liveRef, "dev-contributor"),
      { wrapper: Wrapper },
    );

    // The job's terminal word stands on its own while the artifact request is in flight.
    await waitFor(() =>
      expect(mounted.result.current.transcript?.status).toBe("complete"),
    );
    expect(fetchRecorded).toHaveBeenCalledWith(INGESTED_TRIAL, expect.any(AbortSignal));
    const recorded = () =>
      mounted.result.current.transcript?.steps.some(
        (step) => step.detail === "recorded transcript text",
      );
    expect(recorded()).toBe(false);

    resolveFetch({
      kind: "trajectory",
      trajectory: {
        schema_version: "ATIF-v1.7",
        agent: { name: "pi", model_name: "pi-0.85.1" },
        steps: [
          {
            step_id: 1,
            source: "agent",
            timestamp: "2026-09-16T17:19:00Z",
            message: "recorded transcript text",
          },
        ],
        final_metrics: null,
      },
    });
    await waitFor(() => expect(recorded()).toBe(true));
    expect(mounted.result.current.transcript?.status).toBe("complete");
    mounted.unmount();
  });

  it("cancels the recorded-trajectory read when the view unmounts", async () => {
    const fetchRecorded = vi
      .spyOn(streamApi, "fetchRecordedTrajectory")
      .mockReturnValue(new Promise(() => {}));
    vi.spyOn(streamApi, "streamTrial").mockImplementation(
      async (_reference, onEvent) => {
        await onEvent({
          type: "state",
          data: { stream_ref: liveRef, trial_name: "pi-0", agent_name: "pi", state: "running", last_step_id: 0 },
        });
        await onEvent({
          type: "complete",
          data: { state: "complete", trial_id: INGESTED_TRIAL, trajectory: null },
        });
      },
    );
    const { Wrapper } = wrapper();
    const mounted = renderHook(() => useLiveTranscript(liveRef, "dev-contributor"), { wrapper: Wrapper });
    await waitFor(() => expect(fetchRecorded).toHaveBeenCalled());
    const signal = fetchRecorded.mock.calls[0][1];
    expect(signal?.aborted).toBe(false);
    mounted.unmount();
    expect(signal?.aborted).toBe(true);
  });

  it("shows the live preview, not a failed /trials lookup, when complete has no trial id yet (Codex P2, PR 415)", async () => {
    const fetchRecorded = vi
      .spyOn(streamApi, "fetchRecordedTrajectory")
      .mockRejectedValue(new Error("HTTP 422"));
    vi.spyOn(streamApi, "streamTrial").mockImplementation(
      async (_reference, onEvent) => {
        await onEvent({
          type: "state",
          data: {
            stream_ref: liveRef,
            trial_name: "pi-0",
            agent_name: "pi",
            state: "running",
            last_step_id: 0,
          },
        });
        await onEvent({
          type: "complete",
          data: { state: "complete", trial_id: null, trajectory: null },
        });
      },
    );
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useLiveTranscript(liveRef, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() =>
      expect(mounted.result.current.transcript?.status).toBe("complete"),
    );
    expect(fetchRecorded).not.toHaveBeenCalled();
    expect(mounted.result.current.transcript?.steps).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          kind: "setup",
          name: "No structured trajectory",
          detail: expect.stringContaining("live preview"),
        }),
      ]),
    );
    mounted.unmount();
  });
});

describe("errors", () => {
  it("surfaces a failed query as an Error on the workspace", async () => {
    const { Wrapper } = wrapper();
    const { result } = renderHook(
      () => useWorkspace("tsk_does_not_exist", undefined, intents),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.error).not.toBeNull());
    expect(result.current.error?.message).toContain("tsk_does_not_exist");
  });
});

describe("the actions envelope", () => {
  it("exposes every write and both navigation intents", async () => {
    const { Wrapper } = wrapper();
    const { result } = renderHook(
      () => useWorkspace(fixtures.TASK_ID, fixtures.TRIAL_ID, intents),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(result.current.isLoading).toBe(false));

    expect(Object.keys(result.current.actions).sort()).toEqual(
      [
        "authoringDocument.setInstruction",
        "criteria.remove",
        "criteria.setStatement",
        "criteria.setWeight",
        "grade.setGroundTruth",
        "task.runGate",
        "task.setInstruction",
        "task.setTitle",
        "ui.openCriterion",
        "ui.openTrial",
      ].sort(),
    );
  });

  it("passes navigation intents through untouched", async () => {
    const { Wrapper } = wrapper();
    const { result } = renderHook(
      () => useWorkspace(fixtures.TASK_ID, fixtures.TRIAL_ID, intents),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.actions["ui.openTrial"]).toBe(intents.openTrial);
  });

  /**
   * The comment in `hooks.ts` claims binding `mutateAsync` up front keeps the
   * envelope stable across mutation status transitions. That claim is the
   * difference between every module re-rendering on every keystroke and not.
   */
  it("keeps the same envelope identity across a mutation's lifecycle", async () => {
    const { Wrapper } = wrapper();
    const { result } = renderHook(
      () => useWorkspace(fixtures.TASK_ID, fixtures.TRIAL_ID, intents),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(result.current.isLoading).toBe(false));

    const before = result.current.actions;
    await act(async () => {
      await before["task.setTitle"]?.("Stability check");
    });
    await waitFor(() =>
      expect(result.current.resources.task?.title).toBe("Stability check"),
    );

    expect(result.current.actions).toBe(before);
  });
});

describe("invalidation", () => {
  it("makes a criteria write visible to the next read", async () => {
    const { Wrapper } = wrapper();
    const { result } = renderHook(
      () => useWorkspace(fixtures.TASK_ID, fixtures.TRIAL_ID, intents),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(result.current.isLoading).toBe(false));

    const target = result.current.resources.criteria?.criteria[0];
    expect(target).toBeDefined();

    await act(async () => {
      await result.current.actions["criteria.setWeight"]?.(target?.id as string, 7);
    });

    await waitFor(() =>
      expect(
        result.current.resources.criteria?.criteria.find((c) => c.id === target?.id)
          ?.weight,
      ).toBe(7),
    );
  });

  it("refreshes the live preview workspace after a gate run", async () => {
    const load = vi
      .spyOn(authoringApi, "loadTaskPreviewWorkspace")
      .mockResolvedValue({ task: fixtures.task, criteria: fixtures.criteria });
    vi.spyOn(api, "startGateRun").mockResolvedValue();
    const runs = vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({
      items: [],
    });
    const { Wrapper } = wrapper();
    const { result } = renderHook(
      () => {
        const workspace = useWorkspace(
          "22222222-2222-4222-8222-222222222222",
          undefined,
          intents,
          "u1",
        );
        // The task page's Runs section, mounted beside the workspace it refreshes.
        useTaskRuns({ ...fixtures.task, id: "22222222-2222-4222-8222-222222222222" }, "u1", true);
        return workspace;
      },
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(load).toHaveBeenCalledTimes(1);

    await act(async () => {
      await result.current.actions["task.runGate"]?.();
    });

    /* The live workbench displays the preview-workspace query; a gate run
       must invalidate that root, not only "task" (Devin, PR 101). */
    await waitFor(() => expect(load.mock.calls.length).toBeGreaterThan(1));
    /* The runs column refetches too: its key nests under the "task" root,
       which prefix-matching invalidation reaches (Devin, PR 101 r12). */
    await waitFor(() => expect(runs.mock.calls.length).toBeGreaterThan(1));
  });

  it("makes a ground-truth write visible on the grade report", async () => {
    const { Wrapper } = wrapper();
    const { result } = renderHook(
      () => useWorkspace(fixtures.TASK_ID, fixtures.TRIAL_ID, intents),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(result.current.isLoading).toBe(false));

    await act(async () => {
      await result.current.actions["grade.setGroundTruth"]?.("no_orphans", 0.5);
    });

    await waitFor(() =>
      expect(
        result.current.resources.grade?.entries.find(
          (e) => e.criterionId === "no_orphans",
        )?.groundTruth,
      ).toBe(0.5),
    );
  });
});

describe("a huge single step", () => {
  const liveRef = "7db115b0-5575-4d8a-a6f1-dd2481988ceb:codex-0";

  it("reaches the renderer whole: a 25 MB goose-shaped step is not cut (181)", () => {
    const text = "x".repeat(25 * 1024 * 1024);
    const transcript = transcriptFromAtif(
      "36af7554-ad7d-4141-b9bb-d31b12933aa0",
      {
        schema_version: "ATIF-v1.2",
        agent: { name: "goose" },
        steps: [{ step_id: 1, source: "agent", message: text }],
      },
      "complete",
    );

    expect(transcript.steps).toHaveLength(1);
    expect(transcript.steps[0]?.detail).toBe(text);
  });

  it("carries the 121,527-byte user request and 95,521-byte tool result of the live example whole", () => {
    const request = "r".repeat(121_527);
    const result = "o".repeat(95_521);
    const transcript = transcriptFromAtif(
      liveRef,
      {
        schema_version: "ATIF-v1.7-preview",
        agent: { name: "goose" },
        steps: [
          { step_id: 1, source: "user", message: request },
          {
            step_id: 2,
            source: "agent",
            tool_calls: [{ tool_call_id: "c1", function_name: "shell", arguments: { command: "ls" } }],
            observation: { results: [{ source_call_id: "c1", content: result }] },
          },
        ],
      },
      "running",
    );

    expect(transcript.steps[0]?.payload).toBe(request);
    expect(transcript.steps[1]?.result).toBe(`[c1] ${result}`);
    expect(JSON.stringify(transcript.steps)).not.toContain("omitted from");
  });
});

describe("usePickerRoster", () => {
  const row = (name: string, choices: string[] = []) => ({
    name,
    state: "available" as const,
    credentialKinds: [],
    routing: {
      classification: "subscription-cli",
      acceptedProviders: [],
      credentialChannel: "undetermined",
      evidenceFreshness: "fresh",
    },
    modelCatalog: { state: "credential_derived" as const, choices },
  });

  const verdict = (name: string) =>
    Object.fromEntries(
      Object.entries(row(name)).filter(([key]) => key !== "modelCatalog"),
    ) as unknown as AgentVerdict;

  it("tries a versioned 422 once and a 502 or 503 twice in both card reads", async () => {
    vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [], unreadable: [] });
    for (const [status, expected] of [[422, 1], [502, 2], [503, 2]] as const) {
      const refusal = new api.ApiRequestError("listing refused", status);
      const models = vi.spyOn(api, "fetchAgentModels").mockRejectedValue(refusal);
      const client = createQueryClient();
      client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retryDelay: 0 } });
      const Wrapper = ({ children }: { children: ReactNode }) => (
        <LiveQueryProvider client={client}>{children}</LiveQueryProvider>
      );
      const picked = renderHook(
        () => usePickerRoster("dev-contributor", [{ harness: "codex", harnessVersion: "9.9.9" }]),
        { wrapper: Wrapper },
      );
      await waitFor(() => expect(picked.result.current.rowErrors.get("codex@9.9.9")).toBe(refusal));
      expect(models).toHaveBeenCalledTimes(expected);
      picked.unmount();
      models.mockClear();
      const explicit = renderHook(() => usePickerRoster("dev-contributor", []), { wrapper: Wrapper });
      await act(async () => {
        await expect(explicit.result.current.loadAgentModels("codex", "", "9.9.9")).rejects.toBe(refusal);
      });
      expect(models).toHaveBeenCalledTimes(expected);
      explicit.unmount();
      models.mockRestore();
    }
  });

  it("preserves the actual start order when a later pick shares an in-flight roster read", async () => {
    vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [], unreadable: [] });
    let answer!: (value: AgentRosterEntry) => void;
    const models = vi.spyOn(api, "fetchAgentModels").mockImplementation(
      () => new Promise<AgentRosterEntry>((resolve) => { answer = resolve; }),
    );
    const { Wrapper } = wrapper({ gcTime: 60_000 });
    const mounted = renderHook(() => usePickerRoster("dev-contributor", []), { wrapper: Wrapper });
    let first!: Promise<AgentRosterEntry>;
    await act(async () => { first = mounted.result.current.loadAgentModels("codex"); });
    expect(models).toHaveBeenCalledTimes(1);
    const newerCredentialRead = api.nextPickerReadSequence();
    let rows!: AgentRosterEntry[];
    await act(async () => {
      const second = mounted.result.current.loadAgentModels("codex");
      answer(row("codex") as unknown as AgentRosterEntry);
      rows = await Promise.all([first, second]);
    });
    expect(models).toHaveBeenCalledTimes(1);
    expect(rows[0]?.clientReadSequence).toBe(rows[1]?.clientReadSequence);
    expect(rows[0]?.clientReadSequence).toBeLessThan(newerCredentialRead);
  });

  it("keeps the verdict list apart from each picked agent's full row, read fresh on every pick", async () => {
    vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({
      verdicts: [verdict("codex"), verdict("aider")],
      unreadable: [],
    });
    const models = vi
      .spyOn(api, "fetchAgentModels")
      .mockResolvedValue(row("codex", ["openai/gpt-5.6-sol"]) as never);
    const { Wrapper } = wrapper({ gcTime: 60_000 });
    const mounted = renderHook(
      ({ picked }: { picked: readonly string[] }) =>
        usePickerRoster("dev-contributor", picked.map((harness) => ({ harness }))),
      { wrapper: Wrapper, initialProps: { picked: [] as readonly string[] } },
    );
    await waitFor(() => expect(mounted.result.current.verdicts).toHaveLength(2));
    expect(models).not.toHaveBeenCalled();
    expect(mounted.result.current.rows.size).toBe(0);

    let loaded: unknown;
    await act(async () => {
      loaded = await mounted.result.current.loadAgentModels("codex");
    });
    expect(loaded).toMatchObject({ name: "codex" });
    mounted.rerender({ picked: ["codex"] });

    await waitFor(() =>
      expect(mounted.result.current.rows.get("codex")).toMatchObject({
        modelCatalog: { choices: ["openai/gpt-5.6-sol"] },
      }),
    );
    expect([...mounted.result.current.rows.keys()]).toEqual(["codex"]);
    expect(mounted.result.current.verdicts[0]).not.toHaveProperty("modelCatalog");
    expect(models.mock.calls.map(([name]) => name)).not.toContain("aider");

    const before = models.mock.calls.length;
    await act(async () => {
      await mounted.result.current.loadAgentModels("codex");
    });
    expect(models.mock.calls.length).toBeGreaterThan(before);
  });

  it("reads a picked agent once per pick, and a later pick re-reads no other agent", async () => {
    vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({
      verdicts: [verdict("codex"), verdict("aider")],
      unreadable: [],
    });
    const models = vi
      .spyOn(api, "fetchAgentModels")
      .mockImplementation(async (name) => row(name, ["one"]) as never);
    const { Wrapper } = wrapper({ gcTime: 60_000 });
    const mounted = renderHook(
      ({ picked }: { picked: readonly string[] }) =>
        usePickerRoster("dev-contributor", picked.map((harness) => ({ harness }))),
      { wrapper: Wrapper, initialProps: { picked: [] as readonly string[] } },
    );
    await waitFor(() => expect(mounted.result.current.verdicts).toHaveLength(2));

    // The selector reads the row, then the target lands and the hook observes it.
    await act(async () => {
      await mounted.result.current.loadAgentModels("codex");
    });
    mounted.rerender({ picked: ["codex"] });
    await waitFor(() => expect(mounted.result.current.rows.has("codex")).toBe(true));
    await act(async () => {
      await mounted.result.current.loadAgentModels("aider");
    });
    mounted.rerender({ picked: ["codex", "aider"] });
    await waitFor(() => expect(mounted.result.current.rows.has("aider")).toBe(true));
    await act(async () => new Promise((settle) => setTimeout(settle, 20)));

    expect(models.mock.calls.map(([name]) => name)).toEqual(["codex", "aider"]);
  });

  it("reports a picked agent whose full read failed and never hands its verdict to the gate", async () => {
    vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({
      verdicts: [verdict("codex")],
      unreadable: [],
    });
    vi.spyOn(api, "fetchAgentModels").mockRejectedValue(
      new Error("codex's roster row is unreadable (routing.classification: Invalid option)."),
    );
    const { Wrapper } = wrapper({ gcTime: 60_000 });
    const mounted = renderHook(() => usePickerRoster("dev-contributor", [{ harness: "codex" }]), {
      wrapper: Wrapper,
    });

    await waitFor(() =>
      expect(mounted.result.current.rowErrors.get("codex")?.message).toMatch(
        /codex's roster row is unreadable/,
      ),
    );
    expect(mounted.result.current.rows.has("codex")).toBe(false);
    expect(mounted.result.current.verdicts.map((agent) => agent.name)).toEqual(["codex"]);
  });

  it("stops re-reading an agent once it is no longer picked (CodeRabbit, PR 554)", async () => {
    vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({
      verdicts: [verdict("codex")],
      unreadable: [],
    });
    const models = vi
      .spyOn(api, "fetchAgentModels")
      .mockResolvedValue(row("codex", ["openai/gpt-5.6-sol"]) as never);
    const { client, Wrapper } = wrapper({ gcTime: 60_000 });
    const mounted = renderHook(
      ({ picked }: { picked: readonly string[] }) =>
        usePickerRoster("dev-contributor", picked.map((harness) => ({ harness }))),
      { wrapper: Wrapper, initialProps: { picked: ["codex"] as readonly string[] } },
    );
    await waitFor(() => expect(models).toHaveBeenCalledTimes(1));
    await act(async () => {
      await mounted.result.current.loadAgentModels("codex");
    });
    mounted.rerender({ picked: [] });
    const settled = models.mock.calls.length;

    // A credential or endpoint write invalidates the whole roster key.
    await act(async () => {
      await client.invalidateQueries({ queryKey: queryKeys.agents("dev-contributor") });
    });

    expect(models).toHaveBeenCalledTimes(settled);
  });

  it("reads a picked release with its version and holds it apart from the default card (AE2)", async () => {
    vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({
      verdicts: [verdict("codex")],
      unreadable: [],
    });
    const models = vi
      .spyOn(api, "fetchAgentModels")
      .mockImplementation(async (name, _signal, version) => ({
        ...row(name, [version ? "openai/gpt-5.4" : "openai/gpt-6.1-sol"]),
        ...(version ? { listedVersion: version } : {}),
      }) as never);
    const { Wrapper } = wrapper({ gcTime: 60_000 });
    const mounted = renderHook(
      () =>
        usePickerRoster("dev-contributor", [
          { harness: "codex" },
          { harness: "codex", harnessVersion: "0.158.0" },
        ]),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(mounted.result.current.rows.size).toBe(2));
    expect(mounted.result.current.rows.get("codex")?.modelCatalog.choices).toEqual([
      "openai/gpt-6.1-sol",
    ]);
    expect(mounted.result.current.rows.get("codex@0.158.0")?.modelCatalog.choices).toEqual([
      "openai/gpt-5.4",
    ]);
    expect(models.mock.calls.map(([name, , version]) => [name, version ?? ""]).sort()).toEqual([
      ["codex", ""],
      ["codex", "0.158.0"],
    ]);
  });

  it("reports a refused version without reading a fallback row for consumers of the roster", async () => {
    vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({
      verdicts: [verdict("codex")],
      unreadable: [],
    });
    const refusal = new api.ApiRequestError("codex has no release '9.9.9'", 422);
    const models = vi.spyOn(api, "fetchAgentModels").mockImplementation(async (name, _signal, version) => {
      if (version) throw refusal;
      return row(name, ["openai/gpt-5.4"]) as never;
    });
    const { Wrapper } = wrapper({ gcTime: 60_000 });
    const { result } = renderHook(
      () => usePickerRoster("dev-contributor", [{ harness: "codex", harnessVersion: "9.9.9" }]),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.rowErrors.get("codex@9.9.9")).toBe(refusal));
    expect(models.mock.calls.map(([, , version]) => version)).toEqual(["9.9.9"]);
  });

  it("names each card's native sign-in on its row read, and a new sign-in reads again (#1784)", async () => {
    vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({
      verdicts: [verdict("codex"), verdict("goose")],
      unreadable: [],
    });
    const models = vi
      .spyOn(api, "fetchAgentModels")
      .mockImplementation(async (name) => row(name, ["one"]) as never);
    const { Wrapper } = wrapper({ gcTime: 60_000 });
    const mounted = renderHook(
      ({ credentialId }: { credentialId: string }) =>
        usePickerRoster("dev-contributor", [
          { harness: "codex", credentialId },
          // A gateway pick's key funds a route; it names no choice's list.
          { harness: "goose", credentialId: "byok-key", gateway: "litellm" },
        ]),
      { wrapper: Wrapper, initialProps: { credentialId: "sign-in-a" } },
    );
    await waitFor(() => expect(mounted.result.current.rows.size).toBe(2));

    mounted.rerender({ credentialId: "sign-in-b" });
    await waitFor(() => expect(models).toHaveBeenCalledTimes(3));

    expect(models.mock.calls.map(([name, , , , named]) => [name, named])).toEqual([
      ["codex", ["sign-in-a"]],
      ["goose", []],
      ["codex", ["sign-in-b"]],
    ]);
  });

  it("keeps a card's row when it takes the preferred sign-in, reading nothing again (#1784 review)", async () => {
    vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({
      verdicts: [verdict("codex")],
      unreadable: [],
    });
    const models = vi.spyOn(api, "fetchAgentModels").mockImplementation(
      async (name) => ({ ...row(name, ["one"]), satisfyingCredentialId: "sign-in-a" }) as never,
    );
    const { Wrapper } = wrapper({ gcTime: 60_000 });
    const mounted = renderHook(
      ({ credentialId }: { credentialId?: string }) =>
        usePickerRoster("dev-contributor", [{ harness: "codex", credentialId }]),
      { wrapper: Wrapper, initialProps: {} as { credentialId?: string } },
    );
    await waitFor(() => expect(mounted.result.current.rows.size).toBe(1));

    mounted.rerender({ credentialId: "sign-in-a" });

    expect(mounted.result.current.rows.get("codex")?.modelCatalog.choices).toEqual(["one"]);
    await act(async () => {});
    expect(models).toHaveBeenCalledTimes(1);
  });

  it("never replaces the preferred sign-in's own newer row with an unnamed read (#1784 review)", async () => {
    vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [verdict("codex")], unreadable: [] });
    const { client, Wrapper } = wrapper({ gcTime: 60_000 });
    const ownKey = queryKeys.agentModels("dev-contributor", "codex", "", false, "sign-in-a");
    vi.spyOn(api, "fetchAgentModels").mockImplementation(async (name) => {
      // The sign-in's own read lands while the unnamed one is out.
      client.setQueryData(ownKey, { ...row("codex", ["fresh"]), satisfyingCredentialId: "sign-in-a" });
      return { ...row(name, ["old"]), satisfyingCredentialId: "sign-in-a" } as never;
    });
    const { result } = renderHook(() => usePickerRoster("dev-contributor", []), { wrapper: Wrapper });

    await act(() => result.current.loadAgentModels("codex"));

    expect(client.getQueryData<AgentRosterEntry>(ownKey)?.modelCatalog.choices).toEqual(["fresh"]);
  });

  it("replaces the preferred sign-in's row kept from before an unnamed read (#1784 review)", async () => {
    vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [verdict("codex")], unreadable: [] });
    vi.spyOn(api, "fetchAgentModels").mockImplementation(
      async (name) => ({ ...row(name, ["new"]), satisfyingCredentialId: "sign-in-a" }) as never,
    );
    const { client, Wrapper } = wrapper({ gcTime: 60_000 });
    const ownKey = queryKeys.agentModels("dev-contributor", "codex", "", false, "sign-in-a");
    // A removed card's row, still cached when the harness is picked again.
    client.setQueryData(
      ownKey,
      { ...row("codex", ["kept"]), satisfyingCredentialId: "sign-in-a" },
      { updatedAt: Date.now() - 60_000 },
    );
    const { result } = renderHook(() => usePickerRoster("dev-contributor", []), { wrapper: Wrapper });

    await act(() => result.current.loadAgentModels("codex"));

    expect(client.getQueryData<AgentRosterEntry>(ownKey)?.modelCatalog.choices).toEqual(["new"]);
  });

  it("does not return relist; Settings queues the listing", () => {
    vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({ verdicts: [], unreadable: [] });
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => usePickerRoster("dev-contributor", [{ harness: "codex", credentialId: "sign-in-a" }]),
      { wrapper: Wrapper },
    );

    expect(mounted.result.current).not.toHaveProperty("relist");
  });

  it("re-reads a card waiting on a listing when the sign-in's listing is stored, and stalls it at the deadline", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({
      verdicts: [verdict("codex")],
      unreadable: [],
    });
    const models = vi.spyOn(api, "fetchAgentModels").mockResolvedValue(listingRow() as never);
    const { client, Wrapper } = wrapper({ gcTime: 60_000 });
    const key = queryKeys.agentModels("dev-contributor", "codex");
    client.setQueryData(key, { ...listingRow(), listingWait: { since: Date.now(), stalled: false } });
    const mounted = renderHook(() => usePickerRoster("dev-contributor", [{ harness: "codex" }]), {
      wrapper: Wrapper,
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    const reads = models.mock.calls.length;
    expect(streamSubjects()).toEqual(["credentials:dev-contributor", "endpoints:dev-contributor", "listings:dev-contributor", "platform_models"]);
    await act(async () => { emitChange(["listings:dev-contributor"]); await vi.advanceTimersByTimeAsync(1); });
    expect(models).toHaveBeenCalledTimes(reads + 1);
    await act(async () => { await vi.advanceTimersByTimeAsync(LISTING_DEADLINE_MS); });
    expect(mounted.result.current.rows.get("codex")?.listingWait?.stalled).toBe(true);
    // A listing stored after the deadline reads nothing.
    await act(async () => { emitChange(["listings:dev-contributor"]); await vi.advanceTimersByTimeAsync(1); });
    expect(models).toHaveBeenCalledTimes(reads + 1);
    vi.useRealTimers();
  });

const listingRow = () => ({
    ...row("codex"),
    modelCatalog: {
      state: "credential_derived" as const,
      choices: [],
      freshness: "unavailable" as const,
      reason: "listing" as const,
      userListed: true,
    },
  });

  it("keeps a card's listing wait when a pick re-reads the same row (L5 review #1)", async () => {
    vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({
      verdicts: [verdict("codex")],
      unreadable: [],
    });
    vi.spyOn(api, "fetchAgentModels").mockResolvedValue(listingRow() as never);
    const { client, Wrapper } = wrapper({ gcTime: 60_000 });
    // The card has waited since 0; a re-read must neither drop nor restart that wait.
    client.setQueryData(queryKeys.agentModels("dev-contributor", "codex"), {
      ...listingRow(),
      listingWait: { since: 0, stalled: false },
    });
    const mounted = renderHook(
      () => usePickerRoster("dev-contributor", [{ harness: "codex" }]),
      { wrapper: Wrapper },
    );

    await act(async () => {
      await mounted.result.current.loadAgentModels("codex");
    });

    expect(mounted.result.current.rows.get("codex")?.listingWait?.since).toBe(0);
  });

  it("stalls and stops polling at the deadline even when reads keep failing (L5 review #3)", async () => {
    vi.useFakeTimers();
    try {
      vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({
        verdicts: [verdict("codex")],
        unreadable: [],
      });
      const models = vi
        .spyOn(api, "fetchAgentModels")
        .mockResolvedValueOnce(listingRow() as never)
        .mockRejectedValue(new Error("api unreachable"));
      const { Wrapper } = wrapper({ gcTime: 600_000 });
      const mounted = renderHook(
        () => usePickerRoster("dev-contributor", [{ harness: "codex" }]),
        { wrapper: Wrapper },
      );
      await vi.waitFor(() =>
        expect(mounted.result.current.rows.get("codex")?.listingWait?.stalled).toBe(false),
      );

      for (let elapsed = 0; elapsed < 130_000; elapsed += 3_100) {
        await act(async () => {
          await vi.advanceTimersByTimeAsync(3_100);
        });
      }

      expect(mounted.result.current.rows.get("codex")?.listingWait?.stalled).toBe(true);
      const settled = models.mock.calls.length;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
      });
      expect(models).toHaveBeenCalledTimes(settled);
    } finally {
      vi.useRealTimers();
    }
  });

  it("re-reads a card on its sign-in's listing events while the main VM lists it, and stops once listed", async () => {
    vi.useFakeTimers();
    try {
      vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({
        verdicts: [verdict("codex")],
        unreadable: [],
      });
      const listing = {
        ...row("codex"),
        modelCatalog: {
          state: "credential_derived" as const,
          choices: [],
          freshness: "unavailable" as const,
          reason: "listing" as const,
          userListed: true,
        },
      };
      const models = vi
        .spyOn(api, "fetchAgentModels")
        .mockResolvedValueOnce(listing as never)
        .mockResolvedValueOnce(listing as never)
        .mockResolvedValue(row("codex", ["openai/gpt-6.1-sol"]) as never);
      const { Wrapper } = wrapper({ gcTime: 60_000 });
      const mounted = renderHook(
        () => usePickerRoster("dev-contributor", [{ harness: "codex" }]),
        { wrapper: Wrapper },
      );

      await vi.waitFor(() =>
        expect(mounted.result.current.rows.get("codex")?.listingWait?.stalled).toBe(false),
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(60_000);
      });
      expect(models).toHaveBeenCalledTimes(1);
      expect(streamSubjects()).toEqual(["credentials:dev-contributor", "endpoints:dev-contributor", "listings:dev-contributor", "platform_models"]);
      for (let read = 0; read < 2; read += 1) {
        await act(async () => {
          emitChange(["listings:dev-contributor"]);
          await vi.advanceTimersByTimeAsync(1);
        });
      }
      await vi.waitFor(() =>
        expect(mounted.result.current.rows.get("codex")?.modelCatalog.choices).toEqual([
          "openai/gpt-6.1-sol",
        ]),
      );
      expect(mounted.result.current.rows.get("codex")).not.toHaveProperty("listingWait");
      const settled = models.mock.calls.length;

      await act(async () => {
        await vi.advanceTimersByTimeAsync(10_000);
      });
      expect(models).toHaveBeenCalledTimes(settled);
      expect(settled).toBe(3);
      await act(async () => {
        emitChange(["listings:dev-contributor"]);
        await vi.advanceTimersByTimeAsync(1);
      });
      expect(models).toHaveBeenCalledTimes(settled);
    } finally {
      vi.useRealTimers();
    }
  });

  it("restarts a stalled listing for the sign-in a non-empty refresh queued", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
    vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({
      verdicts: [verdict("codex"), verdict("claude")],
      unreadable: [],
    });
    let codexStored = false;
    vi.spyOn(api, "fetchAgentModels").mockImplementation(async (name) => {
      if (name === "codex" && codexStored) {
        return { ...row("codex", ["gpt"]), satisfyingCredentialId: "cred-1" } as never;
      }
      return {
        ...row(name),
        satisfyingCredentialId: name === "claude" ? "other-cred" : "cred-1",
        modelCatalog: {
          state: "credential_derived" as const,
          choices: [],
          freshness: "unavailable" as const,
          reason: "listing" as const,
          userListed: true,
        },
      } as never;
    });
    vi.spyOn(api, "refreshCredentialModels").mockResolvedValue([
      { harness: "codex", version: "0.159.3" },
    ]);
    const { client, Wrapper } = wrapper({ gcTime: 60_000 });
    const stalled = (name: string, credentialId: string) =>
      ({
        ...row(name),
        satisfyingCredentialId: credentialId,
        modelCatalog: {
          state: "credential_derived" as const,
          choices: [],
          freshness: "unavailable" as const,
          reason: "listing" as const,
          userListed: true,
        },
        listingWait: { since: 0, stalled: true },
      }) as AgentRosterEntry;
    const codexKey = queryKeys.agentModels("dev-contributor", "codex", "", false, "cred-1");
    const claudeKey = queryKeys.agentModels("dev-contributor", "claude", "", false, "other-cred");
    const unnamedKey = queryKeys.agentModels("dev-contributor", "codex", "", false, "");
    const prefixKey = queryKeys.agentModels("dev-contributor", "codex", "", false, "cred-10");
    client.setQueryData(codexKey, stalled("codex", "cred-1"));
    client.setQueryData(claudeKey, stalled("claude", "other-cred"));
    client.setQueryData(unnamedKey, stalled("codex", "cred-1"));
    client.setQueryData(prefixKey, stalled("codex", "cred-10"));
    const vault = renderHook(() => useVault("dev-contributor"), { wrapper: Wrapper });
    const picker = renderHook(
      () =>
        usePickerRoster("dev-contributor", [
          { harness: "codex", credentialId: "cred-1" },
          { harness: "claude", credentialId: "other-cred" },
        ]),
      { wrapper: Wrapper },
    );
    await waitFor(() => {
      expect(picker.result.current.rows.get("codex")?.listingWait?.stalled).toBe(true);
      expect(picker.result.current.rows.get("claude")?.listingWait?.stalled).toBe(true);
    });
    const reads = vi.mocked(api.fetchAgentModels).mock.calls.length;
    await act(async () => emitChange(["listings:dev-contributor"]));
    expect(api.fetchAgentModels).toHaveBeenCalledTimes(reads);

    await act(async () => {
      await vault.result.current.actions["credentials.refreshModels"]?.("cred-1");
    });

    await waitFor(() =>
      expect(picker.result.current.rows.get("codex")?.listingWait?.stalled).toBe(false),
    );
    expect(streamSubjects()).toContain("listings:dev-contributor");
    const unnamed = client.getQueryData<AgentRosterEntry>(unnamedKey);
    expect(unnamed?.listingWait?.stalled).toBe(false);
    expect(unnamed?.listingWait?.since).not.toBe(0);
    expect(client.getQueryData<AgentRosterEntry>(prefixKey)?.listingWait).toEqual({
      since: 0,
      stalled: true,
    });
    expect(picker.result.current.rows.get("claude")?.listingWait).toEqual({
      since: 0,
      stalled: true,
    });

    codexStored = true;
    await act(async () => {
      emitChange(["listings:dev-contributor"]);
    });
    await waitFor(() =>
      expect(picker.result.current.rows.get("codex")?.modelCatalog.choices).toEqual(["gpt"]),
    );
    expect(picker.result.current.rows.get("codex")).not.toHaveProperty("listingWait");
    expect(picker.result.current.rows.get("claude")?.listingWait?.stalled).toBe(true);
  });

  it("leaves a stalled listing stalled when the refresh queue is empty", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
    vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({
      verdicts: [verdict("codex")],
      unreadable: [],
    });
    vi.spyOn(api, "fetchAgentModels").mockResolvedValue({
      ...row("codex"),
      satisfyingCredentialId: "cred-1",
      modelCatalog: {
        state: "credential_derived" as const,
        choices: [],
        freshness: "unavailable" as const,
        reason: "listing" as const,
        userListed: true,
      },
    } as never);
    vi.spyOn(api, "refreshCredentialModels").mockResolvedValue([]);
    const { client, Wrapper } = wrapper({ gcTime: 60_000 });
    const codexKey = queryKeys.agentModels("dev-contributor", "codex", "", false, "cred-1");
    client.setQueryData(codexKey, {
      ...row("codex"),
      satisfyingCredentialId: "cred-1",
      modelCatalog: {
        state: "credential_derived" as const,
        choices: [],
        freshness: "unavailable" as const,
        reason: "listing" as const,
        userListed: true,
      },
      listingWait: { since: 0, stalled: true },
    } as AgentRosterEntry);
    const vault = renderHook(() => useVault("dev-contributor"), { wrapper: Wrapper });
    const picker = renderHook(
      () => usePickerRoster("dev-contributor", [{ harness: "codex", credentialId: "cred-1" }]),
      { wrapper: Wrapper },
    );
    await waitFor(() =>
      expect(picker.result.current.rows.get("codex")?.listingWait?.stalled).toBe(true),
    );
    const reads = vi.mocked(api.fetchAgentModels).mock.calls.length;
    await act(async () => emitChange(["listings:dev-contributor"]));
    expect(api.fetchAgentModels).toHaveBeenCalledTimes(reads);

    await act(async () => {
      await vault.result.current.actions["credentials.refreshModels"]?.("cred-1");
    });

    expect(client.getQueryData<AgentRosterEntry>(codexKey)?.listingWait).toEqual({
      since: 0,
      stalled: true,
    });
    expect(picker.result.current.rows.get("codex")?.listingWait).toEqual({
      since: 0,
      stalled: true,
    });
    const settled = vi.mocked(api.fetchAgentModels).mock.calls.length;
    await act(async () => emitChange(["listings:dev-contributor"]));
    expect(api.fetchAgentModels).toHaveBeenCalledTimes(settled);
  });

  it("re-reads an invalidated row when returning past the restarted 120s deadline, without re-reading a just-read row", async () => {
    vi.useFakeTimers();
    try {
      vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
      vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
      vi.spyOn(api, "fetchAgentVerdicts").mockResolvedValue({
        verdicts: [verdict("codex")],
        unreadable: [],
      });
      const listing = {
        ...listingRow(),
        satisfyingCredentialId: "cred-1",
      };
      let codexStored = false;
      const models = vi.spyOn(api, "fetchAgentModels").mockImplementation(async () => {
        if (codexStored) {
          return { ...row("codex", ["gpt"]), satisfyingCredentialId: "cred-1" } as never;
        }
        return listing as never;
      });
      vi.spyOn(api, "refreshCredentialModels").mockResolvedValue([
        { harness: "codex", version: "0.159.3" },
      ]);
      const { Wrapper } = wrapper({ gcTime: 5 * 60_000 });
      const vault = renderHook(() => useVault("dev-contributor"), { wrapper: Wrapper });
      const firstMount = renderHook(
        () => usePickerRoster("dev-contributor", [{ harness: "codex", credentialId: "cred-1" }]),
        { wrapper: Wrapper },
      );

      await vi.waitFor(() =>
        expect(firstMount.result.current.rows.get("codex")?.listingWait?.stalled).toBe(false),
      );
      expect(models).toHaveBeenCalledTimes(1);

      // A row the pick has just read is not re-read on mount before invalidation.
      firstMount.unmount();
      const freshRemount = renderHook(
        () => usePickerRoster("dev-contributor", [{ harness: "codex", credentialId: "cred-1" }]),
        { wrapper: Wrapper },
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1);
      });
      expect(models).toHaveBeenCalledTimes(1);

      // Let the initial 120s deadline stall, then unmount and refresh while away.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(120_000);
      });
      expect(freshRemount.result.current.rows.get("codex")?.listingWait?.stalled).toBe(true);
      freshRemount.unmount();

      codexStored = true;
      await act(async () => {
        await vault.result.current.actions["credentials.refreshModels"]?.("cred-1");
      });

      // Returning after the restarted 120s deadline (before 5-min GC) must refetch once.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(121_000);
      });
      const returned = renderHook(
        () => usePickerRoster("dev-contributor", [{ harness: "codex", credentialId: "cred-1" }]),
        { wrapper: Wrapper },
      );
      await vi.waitFor(() =>
        expect(returned.result.current.rows.get("codex")?.modelCatalog.choices).toEqual(["gpt"]),
      );
      expect(models).toHaveBeenCalledTimes(2);
      expect(returned.result.current.rows.get("codex")).not.toHaveProperty("listingWait");
    } finally {
      vi.useRealTimers();
    }
  });
});

it("preserves recorded partial usage when terminal playback replaces the transcript", async () => {
  const trialId = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
  vi.spyOn(api, "fetchApiTrial").mockResolvedValue(trialDetail(trialId));
  const retainedMetrics = { total_trajectories: 8, observed_trajectories: 8, known_prompt_tokens: 600, prompt_tokens_covered_trajectories: 6, known_cached_tokens: null, cached_tokens_covered_trajectories: 0, known_completion_tokens: 60, completion_tokens_covered_trajectories: 6, known_cost_usd: null, cost_usd_covered_trajectories: 0, estimated_cost_usd: 0.5, estimated_trajectories: 6, pricing_basis: "Frozen catalog token rates" };
  vi.spyOn(api, "fetchTranscript").mockResolvedValue({ ...fixtures.transcript, trialId, costUsd: null, retainedMetrics });
  vi.spyOn(streamApi, "streamTrial").mockImplementation(async (_reference, onEvent) => {
    await onEvent({ type: "complete", data: { state: "complete", trial_id: trialId, trajectory: { schema_version: "ATIF-v1.7", agent: { name: "codex" }, steps: [{ step_id: 1, source: "agent", message: "recorded playback" }] } } });
  });
  const { Wrapper } = wrapper();
  const mounted = renderHook(() => useWorkspace(fixtures.TASK_ID, trialId, intents, "dev-contributor"), { wrapper: Wrapper });
  await waitFor(() => expect(mounted.result.current.resources.transcript?.retainedMetrics).toEqual(retainedMetrics));
});

/** Replays one finished-trial step with a live cost estimate, then keeps the stream open. */
function replayingStream(trialId: string) {
  vi.spyOn(streamApi, "streamTrial").mockImplementation(
    /** A replay that has sent one step and is still sending. */
    async (_reference, onEvent) => {
      await onEvent({
        type: "state",
        data: { stream_ref: `${trialId}:t`, trial_name: "t", agent_name: "codex", state: "running", last_step_id: 1, estimated_cost_usd: 9.99 },
      });
      await onEvent({ type: "step", id: 1, data: { step_id: 1, source: "agent", message: "replayed" } });
      await new Promise(() => {});
    },
  );
}

it.each([
  ["error", "error"],
  ["complete", "complete"],
  ["running", "running"],
] as const)(
  "shows a recorded %s trial as %s and streams only unfinished evidence",
  /** The status the merged transcript carries mid-replay for one recorded status. */
  async (recorded, shown) => {
    const trialId = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
    vi.spyOn(api, "fetchApiTrial").mockResolvedValue(trialDetail(trialId, { finished_at: recorded === "running" ? null : "2026-08-27T10:01:00Z" }));
    vi.spyOn(api, "fetchTranscript").mockResolvedValue({ ...fixtures.transcript, trialId, status: recorded });
    replayingStream(trialId);
    const { Wrapper } = wrapper();
    const mounted = renderHook(() => useWorkspace(fixtures.TASK_ID, trialId, intents, "dev-contributor"), { wrapper: Wrapper });

    if (recorded === "running") await waitFor(() => expect(JSON.stringify(mounted.result.current.resources.transcript)).toContain("replayed"));
    else await waitFor(() => expect(api.fetchTranscript).toHaveBeenCalled());
    await waitFor(() => expect(mounted.result.current.resources.transcript?.status).toBe(shown));
    if (shown !== "running") {
      expect(mounted.result.current.resources.transcript?.phase ?? null).toBeNull();
      expect(streamApi.streamTrial).not.toHaveBeenCalled();
    }
  },
);

it("shows a finished trial's recorded cost, not the replay's estimate", async () => {
  const trialId = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
  vi.spyOn(api, "fetchApiTrial").mockResolvedValue(trialDetail(trialId));
  vi.spyOn(api, "fetchTranscript").mockResolvedValue({ ...fixtures.transcript, trialId, status: "error", costUsd: 0.15, retainedMetrics: undefined });
  replayingStream(trialId);
  const { Wrapper } = wrapper();
  const mounted = renderHook(() => useWorkspace(fixtures.TASK_ID, trialId, intents, "dev-contributor"), { wrapper: Wrapper });

  await waitFor(() => expect(mounted.result.current.resources.transcript?.costUsd).toBe(0.15));
  expect(streamApi.streamTrial).not.toHaveBeenCalled();
});

it("summarizes a huge argument without splitting the whole value into lines", () => {
  const command = "\n" + "echo line\n".repeat(200_000);
  const split = vi.spyOn(String.prototype, "split");
  try {
    expect(summarizeArguments({ command, path: "/tmp/x" })).toBe("echo line  path=/tmp/x");
    const largest = Math.max(0, ...split.mock.contexts.map((text) => String(text).length));
    expect(largest).toBeLessThan(10_000);
  } finally {
    split.mockRestore();
  }
});

/** STA-1462: the one mark a session reader sets on a step the user cancelled. */
describe("a cancelled step", () => {
  const aborted = { stop_reason: "aborted" } as const;
  const call = { tool_call_id: "c1", function_name: "bash", arguments: {} } as const;
  /** A finished live session's transcript over *steps*. */
  const view = (steps: Parameters<typeof transcriptFromAtif>[1]["steps"]) =>
    transcriptFromAtif(
      "made-up-session",
      { schema_version: "ATIF-v1.7-preview", agent: { name: "pi" }, steps },
      "complete",
      null,
      { structured: true },
    );

  it("labels a cancelled reply and does not call it the final answer", () => {
    const transcript = view([
      { step_id: 1, source: "user", message: "go" },
      { step_id: 2, source: "agent", message: "word-001 word-002", extra: aborted },
    ]);

    expect(transcript.steps[1]).toMatchObject({ kind: "think", name: "Agent", cancelled: true });
    expect(transcript.finalAnswer).toBeUndefined();
  });

  it("labels a cancelled raw chunk, as a saved text-only Pi trial holds it", () => {
    const transcript = transcriptFromAtif(
      "made-up-trial",
      {
        schema_version: "ATIF-v1.7",
        agent: { name: "pi" },
        steps: [
          { step_id: 1, source: "user", message: "go" },
          { step_id: 2, source: "agent", message: "word-001", extra: aborted },
        ],
      },
      "complete",
    );

    expect(transcript.steps[1]).toMatchObject({ kind: "output", cancelled: true });
  });

  it("keeps a reply after the cancel as the final answer", () => {
    const transcript = view([
      { step_id: 1, source: "agent", message: "cut", extra: aborted },
      { step_id: 2, source: "user", message: "again" },
      { step_id: 3, source: "agent", message: "done" },
    ]);

    expect(transcript.steps.at(-1)).toMatchObject({ kind: "final", name: "Final answer" });
    expect(transcript.steps.at(-1)?.cancelled).toBeUndefined();
    expect(transcript.finalAnswer).toBe("done");
  });

  it("leaves no final answer when a later record of the turn is cancelled", () => {
    const transcript = view([
      { step_id: 1, source: "agent", message: "Running it.", tool_calls: [call] },
      { step_id: 2, source: "system", message: "made-up stop notice", extra: aborted },
    ]);

    expect(transcript.steps.map((s) => [s.kind, s.cancelled])).toEqual([
      ["think", undefined],
      ["tool", undefined],
      ["setup", true],
    ]);
    expect(transcript.finalAnswer).toBeUndefined();
  });

  it("gives a reply cancelled before any text its own row", () => {
    const transcript = view([
      { step_id: 1, source: "user", message: "go" },
      {
        step_id: 2,
        source: "agent",
        message: "",
        metrics: { prompt_tokens: 5, completion_tokens: 1 },
        extra: aborted,
      },
    ]);

    expect(transcript.steps).toHaveLength(2);
    expect(transcript.steps[1]).toMatchObject({
      kind: "think",
      name: "Agent",
      detail: "",
      cancelled: true,
      tokens: { input: 5, output: 1 },
    });
  });

  it("labels a step once: on its narration, else on its first row", () => {
    const transcript = view([
      { step_id: 1, source: "agent", reasoning_content: "hm", message: "Running.", tool_calls: [call], extra: aborted },
      { step_id: 2, source: "agent", tool_calls: [call, { ...call, tool_call_id: "c2" }], extra: aborted },
      { step_id: 3, source: "agent", reasoning_content: "hm", extra: aborted },
    ]);

    expect(transcript.steps.filter((s) => s.cancelled).map((s) => s.id)).toEqual([
      "1:message",
      "2:call:0",
      "3:reasoning",
    ]);
  });
});

/** STA-1462 follow-up: a call whose result never arrived shows no result, not ok. */
describe("a missing tool result", () => {
  const call = { tool_call_id: "c1", function_name: "bash", arguments: {} } as const;
  const flagged = { tool_result_missing: true } as const;
  const view = (observation: Parameters<typeof transcriptFromAtif>[1]["steps"][number]["observation"]) =>
    transcriptFromAtif(
      "made-up-session",
      {
        schema_version: "ATIF-v1.7-preview",
        agent: { name: "codex" },
        steps: [{ step_id: 1, source: "agent", message: "", tool_calls: [call], observation }],
      },
      "complete",
      null,
      { structured: true },
    );

  it.each([
    ["object", { results: [{ source_call_id: "c1", content: "[no output recorded]", extra: flagged }] }],
    ["JSON string", JSON.stringify({ results: [{ source_call_id: "c1", content: "[no output recorded]", extra: flagged }] })],
  ])("leaves a flagged result without a result (%s)", (_kind, observation) => {
    const row = view(observation).steps.find((s) => s.kind === "tool");
    expect(row).toBeDefined();
    expect(row?.result).toBeUndefined();
    expect(row?.failed).toBeUndefined();
  });

  it("keeps a real result with empty text as today", () => {
    const row = view({
      results: [{ source_call_id: "c1", content: "[no output recorded]" }],
    }).steps.find((s) => s.kind === "tool");
    expect(row?.result).toBe("[c1] [no output recorded]");
    expect(row?.failed).toBe(false);
  });

  it("lets missing win over tool_result_is_error", () => {
    const row = view({
      results: [
        {
          source_call_id: "c1",
          content: "[no output recorded]",
          extra: { tool_result_missing: true, tool_result_is_error: true },
        },
      ],
    }).steps.find((s) => s.kind === "tool");
    expect(row?.result).toBeUndefined();
    expect(row?.failed).toBeUndefined();
  });
});

/** GROK-FAIL (STA-1490): readers such as Grok mark failures with extra.tool_result_is_error. */
describe("a flagged failed tool result", () => {
  const call = { tool_call_id: "c1", function_name: "bash", arguments: {} } as const;
  const view = (
    step: Parameters<typeof transcriptFromAtif>[1]["steps"][number],
  ) =>
    transcriptFromAtif(
      "made-up-session",
      {
        schema_version: "ATIF-v1.7-preview",
        agent: { name: "grok" },
        steps: [step],
      },
      "complete",
      null,
      { structured: true },
    );

  it("marks a paired result failed from the flag alone", () => {
    const row = view({
      step_id: 1,
      source: "agent",
      message: "",
      tool_calls: [call],
      observation: {
        results: [
          {
            source_call_id: "c1",
            content: "[exit_code] 3",
            extra: { tool_result_is_error: true },
          },
        ],
      },
    }).steps.find((s) => s.kind === "tool");
    expect(row?.result).toBe("[c1] [exit_code] 3");
    expect(row?.failed).toBe(true);
  });

  it("marks a result with no call failed from the flag alone", () => {
    const row = view({
      step_id: 1,
      source: "agent",
      observation: {
        results: [
          {
            source_call_id: "",
            content: "[exit_code] 3",
            extra: { tool_result_is_error: true },
          },
        ],
      },
    }).steps.find((s) => s.kind === "tool");
    expect(row?.result).toBe("[exit_code] 3");
    expect(row?.failed).toBe(true);
  });

  it("keeps a plain result with flag false ok", () => {
    const row = view({
      step_id: 1,
      source: "agent",
      message: "",
      tool_calls: [call],
      observation: {
        results: [
          {
            source_call_id: "c1",
            content: "[exit_code] 0",
            extra: { tool_result_is_error: false },
          },
        ],
      },
    }).steps.find((s) => s.kind === "tool");
    expect(row?.result).toBe("[c1] [exit_code] 0");
    expect(row?.failed).toBe(false);
  });
});
