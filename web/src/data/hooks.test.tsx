import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

import * as fixtures from "./fixtures";
import * as api from "./client";
import {
  queryKeys,
  useAgentRoster,
  usePlatformRun,
  useTaskList,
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

function wrapper() {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0, staleTime: 0 },
      mutations: { retry: false },
    },
  });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { client, Wrapper };
}

const intents: NavigationIntents = {
  openTrial: vi.fn(),
  openCriterion: vi.fn(),
};

describe("queryKeys", () => {
  it("nests trial keys under the trial and criteria under the task", () => {
    expect(queryKeys.taskList()).toEqual(["tasks"]);
    expect(queryKeys.task("t1")).toEqual(["task", "t1"]);
    expect(queryKeys.criteria("t1")).toEqual(["task", "t1", "criteria"]);
    expect(queryKeys.trials("t1")).toEqual(["task", "t1", "trials"]);
    expect(queryKeys.transcript("r1")).toEqual(["trial", "r1", "transcript"]);
    expect(queryKeys.grade("r1")).toEqual(["trial", "r1", "grade"]);
    expect(queryKeys.agents()).toEqual(["agents"]);
    expect(queryKeys.job("j1")).toEqual(["job", "j1"]);
  });

  /** Invalidating the task must not blow away the criteria cache and vice versa. */
  it("keeps criteria under the task prefix so a task invalidation reaches it", () => {
    expect(queryKeys.criteria("t1").slice(0, 2)).toEqual(queryKeys.task("t1"));
  });
});

describe("usePlatformRun", () => {
  it("starts through the client and polls the returned job until terminal", async () => {
    const pending = {
      id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
      kind: "harbor_run",
      status: "pending" as const,
      cancelRequestedAt: null,
      estimatedUsd: 1.5,
      trialIds: [] as readonly string[],
    };
    const succeeded = {
      ...pending,
      status: "succeeded" as const,
      trialIds: ["36af7554-ad7d-4141-b9bb-d31b12933aa0"],
    };
    const start = vi.spyOn(api, "startRun").mockResolvedValue(pending);
    const fetchJob = vi
      .spyOn(api, "fetchJob")
      .mockResolvedValueOnce({ ...pending, status: "running" })
      .mockResolvedValue(succeeded);
    const { Wrapper } = wrapper();
    const { result } = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await act(async () => {
      await result.current.start("codex");
    });

    expect(start).toHaveBeenCalledWith(
      {
        taskId: fixtures.TASK_ID,
        agent: "codex",
        devUserId: "dev-contributor",
      },
      expect.any(Object),
    );
    await waitFor(
      () => expect(result.current.job?.status).toBe("succeeded"),
      { timeout: 2_500 },
    );
    expect(fetchJob).toHaveBeenCalledTimes(2);
    expect(result.current.job?.trialIds).toEqual([
      "36af7554-ad7d-4141-b9bb-d31b12933aa0",
    ]);
  });
});

describe("useAgentRoster", () => {
  it("resolves independently from the workspace replay cache", async () => {
    const { Wrapper } = wrapper();
    const { result } = renderHook(() => useAgentRoster(), { wrapper: Wrapper });

    expect(result.current.isPending).toBe(true);
    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.data?.some((agent) => agent.state === "unavailable")).toBe(
      true,
    );
  });
});

describe("useTaskList", () => {
  it("resolves the list", async () => {
    const { Wrapper } = wrapper();
    const { result } = renderHook(() => useTaskList(), { wrapper: Wrapper });

    expect(result.current.isPending).toBe(true);
    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.data?.length).toBe(fixtures.taskList.length);
  });
});

describe("useWorkspace with a trial", () => {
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
    expect(resources.trials?.length).toBe(fixtures.trials.length);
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
        "criteria.remove",
        "criteria.setStatement",
        "criteria.setWeight",
        "grade.setGroundTruth",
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
