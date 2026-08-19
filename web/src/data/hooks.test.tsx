import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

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
import {
  platformRunStorageKey,
  readPlatformRunJobId,
  rememberPlatformRunJob,
} from "./platform-run-store";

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
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { client, Wrapper };
}

const intents: NavigationIntents = {
  openTrial: vi.fn(),
  openCriterion: vi.fn(),
};

beforeEach(() => {
  window.localStorage.clear();
});

function dispatchCrossTabRunStore(
  taskId: string,
  devUserId: string,
  newValue: string | null,
) {
  const key = platformRunStorageKey(taskId, devUserId);
  const oldValue = window.localStorage.getItem(key);
  if (newValue === null) {
    window.localStorage.removeItem(key);
  } else {
    window.localStorage.setItem(key, newValue);
  }
  window.dispatchEvent(
    new StorageEvent("storage", {
      key,
      oldValue,
      newValue,
      storageArea: window.localStorage,
    }),
  );
}

describe("queryKeys", () => {
  it("nests trial keys under the trial and criteria under the task", () => {
    expect(queryKeys.taskList()).toEqual(["tasks"]);
    expect(queryKeys.task("t1")).toEqual(["task", "t1"]);
    expect(queryKeys.criteria("t1")).toEqual(["task", "t1", "criteria"]);
    expect(queryKeys.trials("t1")).toEqual(["task", "t1", "trials"]);
    expect(queryKeys.transcript("r1", "u1")).toEqual(["trial", "r1", "u1", "transcript"]);
    expect(queryKeys.grade("r1", "u1")).toEqual(["trial", "r1", "u1", "grade"]);
    expect(queryKeys.agents()).toEqual(["agents"]);
    expect(queryKeys.job("j1", "u1")).toEqual(["job", "j1", "u1"]);
  });

  /** Invalidating the task must not blow away the criteria cache and vice versa. */
  it("keeps criteria under the task prefix so a task invalidation reaches it", () => {
    expect(queryKeys.criteria("t1").slice(0, 2)).toEqual(queryKeys.task("t1"));
  });
});

describe("usePlatformRun", () => {
  it("preserves a newer cross-tab job when the stale request returns 404", async () => {
    const staleJobId = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
    const newestJob = {
      id: "11111111-1111-4111-8111-111111111111",
      kind: "harbor_run",
      status: "pending" as const,
      cancelRequestedAt: null,
      estimatedUsd: 1.5,
      trialIds: [] as readonly string[],
    };
    rememberPlatformRunJob(fixtures.TASK_ID, "dev-contributor", staleJobId);
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    let rejectStale!: (error: Error) => void;
    vi.spyOn(api, "fetchJob").mockImplementation(
      (jobId) =>
        jobId === staleJobId
          ? new Promise((_resolve, reject) => {
              rejectStale = reject;
            })
          : Promise.resolve(newestJob),
    );
    const cancelRun = vi
      .spyOn(api, "cancelRun")
      .mockResolvedValue({ ...newestJob, status: "cancelled" });
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(rejectStale).toBeTypeOf("function"));

    // Another tab commits J3, but its storage event remains queued while the
    // already-issued J2 request returns 404 in this tab.
    rememberPlatformRunJob(fixtures.TASK_ID, "dev-contributor", newestJob.id);
    await act(async () => {
      rejectStale(new api.ApiRequestError(`no job ${staleJobId}`, 404));
      await Promise.resolve();
    });
    const activeKey = queryKeys.activeRun(fixtures.TASK_ID, "dev-contributor");
    await waitFor(() => expect(client.getQueryData(activeKey)).toBeNull());

    expect(readPlatformRunJobId(fixtures.TASK_ID, "dev-contributor")).toBe(
      newestJob.id,
    );

    await act(async () => {
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: platformRunStorageKey(fixtures.TASK_ID, "dev-contributor"),
          oldValue: JSON.stringify({ version: 2, jobId: staleJobId }),
          newValue: JSON.stringify({ version: 2, jobId: newestJob.id }),
          storageArea: window.localStorage,
        }),
      );
      await Promise.resolve();
    });
    await waitFor(() => expect(mounted.result.current.job).toEqual(newestJob));
    await act(async () => {
      await mounted.result.current.cancel();
    });
    expect(cancelRun).toHaveBeenCalledWith(newestJob.id, "dev-contributor");
  });

  it("rereads current storage instead of regressing to a queued stale event", async () => {
    const staleJobId = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
    const newestJob = {
      id: "11111111-1111-4111-8111-111111111111",
      kind: "harbor_run",
      status: "pending" as const,
      cancelRequestedAt: null,
      estimatedUsd: 1.5,
      trialIds: [] as readonly string[],
    };
    rememberPlatformRunJob(fixtures.TASK_ID, "dev-contributor", newestJob.id);
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    const fetchJob = vi.spyOn(api, "fetchJob").mockResolvedValue(newestJob);
    const cancelRun = vi
      .spyOn(api, "cancelRun")
      .mockResolvedValue({ ...newestJob, status: "cancelled" });
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(mounted.result.current.job).toEqual(newestJob));
    const activeKey = queryKeys.activeRun(fixtures.TASK_ID, "dev-contributor");
    const storageKey = window.localStorage.key(0) as string;

    await act(async () => {
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: storageKey,
          oldValue: null,
          newValue: JSON.stringify({
            version: 2,
            jobId: staleJobId,
          }),
          storageArea: window.localStorage,
        }),
      );
      await Promise.resolve();
    });

    expect(client.getQueryData(activeKey)).toBe(newestJob.id);
    expect(fetchJob).not.toHaveBeenCalledWith(staleJobId, "dev-contributor");
    await act(async () => {
      await mounted.result.current.cancel();
    });
    expect(cancelRun).toHaveBeenCalledWith(newestJob.id, "dev-contributor");
  });

  it("adopts, replaces, and removes a paid job launched in another tab", async () => {
    const firstJob = {
      id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
      kind: "harbor_run",
      status: "pending" as const,
      cancelRequestedAt: null,
      estimatedUsd: 1.5,
      trialIds: [] as readonly string[],
    };
    const replacementJob = {
      ...firstJob,
      id: "36af7554-ad7d-4141-b9bb-d31b12933aa0",
    };
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    const fetchJob = vi.spyOn(api, "fetchJob").mockImplementation(async (id) =>
      id === firstJob.id ? firstJob : replacementJob,
    );
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );
    await waitFor(() =>
      expect(
        client.getQueryData(queryKeys.activeRun(fixtures.TASK_ID, "dev-contributor")),
      ).toBeNull(),
    );

    dispatchCrossTabRunStore(
      fixtures.TASK_ID,
      "dev-contributor",
      JSON.stringify({
        version: 2,
        jobId: firstJob.id,
      }),
    );

    await waitFor(() => expect(mounted.result.current.job).toEqual(firstJob));
    expect(fetchJob).toHaveBeenCalledWith(firstJob.id, "dev-contributor");

    dispatchCrossTabRunStore(
      fixtures.TASK_ID,
      "dev-contributor",
      JSON.stringify({
        version: 2,
        jobId: replacementJob.id,
      }),
    );

    await waitFor(() =>
      expect(mounted.result.current.job).toEqual(replacementJob),
    );
    expect(fetchJob).toHaveBeenCalledWith(replacementJob.id, "dev-contributor");

    dispatchCrossTabRunStore(fixtures.TASK_ID, "dev-contributor", null);
    await waitFor(() => expect(mounted.result.current.job).toBeUndefined());
  });

  it("ignores unrelated cross-tab changes and fails closed on malformed state", async () => {
    const job = {
      id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
      kind: "harbor_run",
      status: "succeeded" as const,
      cancelRequestedAt: null,
      estimatedUsd: 1.5,
      trialIds: [] as readonly string[],
    };
    rememberPlatformRunJob(fixtures.TASK_ID, "dev-contributor", job.id);
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    const fetchJob = vi.spyOn(api, "fetchJob").mockResolvedValue(job);
    const { Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(mounted.result.current.job).toEqual(job));

    window.dispatchEvent(
      new StorageEvent("storage", {
        key: null,
        oldValue: null,
        newValue: null,
        storageArea: window.sessionStorage,
      }),
    );
    await act(async () => Promise.resolve());
    expect(mounted.result.current.job).toEqual(job);

    dispatchCrossTabRunStore(
      "different-task",
      "dev-lab",
      JSON.stringify({
        version: 2,
        jobId: "36af7554-ad7d-4141-b9bb-d31b12933aa0",
      }),
    );
    await act(async () => Promise.resolve());
    expect(mounted.result.current.job).toEqual(job);
    expect(fetchJob).toHaveBeenCalledTimes(1);

    dispatchCrossTabRunStore(
      fixtures.TASK_ID,
      "dev-contributor",
      "{not valid platform run state",
    );
    await waitFor(() => expect(mounted.result.current.job).toBeUndefined());
    expect(
      window.localStorage.getItem(
        platformRunStorageKey(fixtures.TASK_ID, "dev-contributor"),
      ),
    ).toBeNull();
  });

  it("unsubscribes from cross-tab run updates on unmount", async () => {
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    vi.spyOn(api, "fetchJob");
    const { client, Wrapper } = wrapper({ gcTime: Infinity });
    const mounted = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );
    const activeKey = queryKeys.activeRun(fixtures.TASK_ID, "dev-contributor");
    await waitFor(() => expect(client.getQueryData(activeKey)).toBeNull());
    mounted.unmount();

    dispatchCrossTabRunStore(
      fixtures.TASK_ID,
      "dev-contributor",
      JSON.stringify({
        version: 2,
        jobId: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
      }),
    );

    expect(client.getQueryData(activeKey)).toBeNull();
  });

  it("forgets a persisted job the current principal cannot read", async () => {
    const jobId = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
    rememberPlatformRunJob(fixtures.TASK_ID, "dev-lab", jobId);
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    vi.spyOn(api, "fetchJob").mockRejectedValue(
      new api.ApiRequestError(`no job ${jobId}`, 404),
    );
    const { client, Wrapper } = wrapper();
    const { result } = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-lab"),
      { wrapper: Wrapper },
    );

    await waitFor(() =>
      expect(readPlatformRunJobId(fixtures.TASK_ID, "dev-lab")).toBeUndefined(),
    );
    expect(
      client.getQueryData(queryKeys.activeRun(fixtures.TASK_ID, "dev-lab")),
    ).toBeNull();
    expect(result.current.job).toBeUndefined();
  });

  it("retains the active job after a non-404 fetch error", async () => {
    const jobId = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
    rememberPlatformRunJob(fixtures.TASK_ID, "dev-contributor", jobId);
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    vi.spyOn(api, "fetchJob").mockRejectedValue(
      new api.ApiRequestError("temporary failure", 503),
    );
    const { client, Wrapper } = wrapper();
    const { result } = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.error).toBeInstanceOf(Error));
    expect(readPlatformRunJobId(fixtures.TASK_ID, "dev-contributor")).toBe(jobId);
    expect(
      client.getQueryData(
        queryKeys.activeRun(fixtures.TASK_ID, "dev-contributor"),
      ),
    ).toBe(jobId);
  });

  it("restores the principal task job across a shared-client remount", async () => {
    const pending = {
      id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
      kind: "harbor_run",
      status: "pending" as const,
      cancelRequestedAt: null,
      estimatedUsd: 1.5,
      trialIds: [] as readonly string[],
    };
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    vi.spyOn(api, "startRun").mockResolvedValue(pending);
    vi.spyOn(api, "fetchJob").mockResolvedValue(pending);
    const { Wrapper } = wrapper({ gcTime: Infinity });
    const first = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );
    await act(async () => {
      await first.result.current.start("codex");
    });
    await waitFor(() => expect(first.result.current.job?.id).toBe(pending.id));
    first.unmount();
    // Prove this remount uses the shared QueryClient, independently of the
    // browser-reload coverage for localStorage below the hook boundary.
    window.localStorage.clear();

    const remounted = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(remounted.result.current.job?.id).toBe(pending.id));
  });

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
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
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

  it("exposes an honest disabled reason until the route task resolves in the API", async () => {
    vi.spyOn(api, "resolveLaunchTaskId").mockRejectedValue(
      new Error("task not found"),
    );
    const start = vi.spyOn(api, "startRun");
    const { Wrapper } = wrapper();
    const { result } = renderHook(
      () => usePlatformRun(fixtures.TASK_ID, "dev-contributor"),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.isResolvingTask).toBe(false));
    expect(result.current.canStart).toBe(false);
    expect(result.current.unavailableReason).toBe("task not found");
    expect(start).not.toHaveBeenCalled();
  });

  it("does not expose or reuse a launched job after the principal changes", async () => {
    const pending = {
      id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
      kind: "harbor_run",
      status: "pending" as const,
      cancelRequestedAt: null,
      estimatedUsd: 1,
      trialIds: [] as readonly string[],
    };
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    vi.spyOn(api, "startRun").mockResolvedValue(pending);
    vi.spyOn(api, "fetchJob").mockResolvedValue(pending);
    const { client, Wrapper } = wrapper();
    const { result, rerender } = renderHook(
      ({ user }) => usePlatformRun(fixtures.TASK_ID, user),
      { wrapper: Wrapper, initialProps: { user: "dev-contributor" } },
    );
    await act(async () => { await result.current.start("codex"); });
    await waitFor(() => expect(result.current.job?.id).toBe(pending.id));

    rerender({ user: "dev-lab" });

    expect(result.current.job).toBeUndefined();
    expect(client.getQueryState(queryKeys.job(pending.id, "dev-lab"))).toBeUndefined();
    expect(client.getQueryState(queryKeys.job(pending.id, "dev-contributor"))).toBeDefined();
  });

  it("tracks concurrent cross-principal launches when responses finish out of order", async () => {
    const jobs = {
      "dev-contributor": {
        id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
        kind: "harbor_run",
        status: "pending" as const,
        cancelRequestedAt: null,
        estimatedUsd: 1,
        trialIds: [] as readonly string[],
      },
      "dev-lab": {
        id: "36af7554-ad7d-4141-b9bb-d31b12933aa0",
        kind: "harbor_run",
        status: "pending" as const,
        cancelRequestedAt: null,
        estimatedUsd: 1,
        trialIds: [] as readonly string[],
      },
    };
    const resolvers = new Map<string, (job: api.PlatformJob) => void>();
    vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(fixtures.TASK_ID);
    vi.spyOn(api, "startRun").mockImplementation(
      ({ devUserId }) =>
        new Promise((resolve) => resolvers.set(devUserId, resolve)),
    );
    vi.spyOn(api, "fetchJob").mockImplementation(async (id) =>
      id === jobs["dev-contributor"].id
        ? jobs["dev-contributor"]
        : jobs["dev-lab"],
    );
    const cancelRun = vi.spyOn(api, "cancelRun").mockImplementation(
      async (id, user) => ({
        ...(user === "dev-contributor"
          ? jobs["dev-contributor"]
          : jobs["dev-lab"]),
        id,
        status: "cancelled",
      }),
    );
    const { Wrapper } = wrapper();
    const { result, rerender } = renderHook(
      ({ user }) => usePlatformRun(fixtures.TASK_ID, user),
      { wrapper: Wrapper, initialProps: { user: "dev-contributor" } },
    );

    let launchA!: Promise<api.PlatformJob>;
    act(() => { launchA = result.current.start("codex"); });
    await waitFor(() => expect(resolvers.has("dev-contributor")).toBe(true));
    rerender({ user: "dev-lab" });
    let launchB!: Promise<api.PlatformJob>;
    act(() => { launchB = result.current.start("codex"); });
    await waitFor(() => expect(resolvers.has("dev-lab")).toBe(true));
    await act(async () => {
      resolvers.get("dev-lab")?.(jobs["dev-lab"]);
      await launchB;
    });
    await waitFor(() => expect(result.current.job?.id).toBe(jobs["dev-lab"].id));
    await act(async () => {
      resolvers.get("dev-contributor")?.(jobs["dev-contributor"]);
      await launchA;
    });

    expect(result.current.job?.id).toBe(jobs["dev-lab"].id);
    await act(async () => { await result.current.cancel(); });
    rerender({ user: "dev-contributor" });
    await waitFor(() =>
      expect(result.current.job?.id).toBe(jobs["dev-contributor"].id),
    );
    await act(async () => { await result.current.cancel(); });
    expect(cancelRun.mock.calls.map(([id, user]) => [id, user])).toEqual([
      [jobs["dev-lab"].id, "dev-lab"],
      [jobs["dev-contributor"].id, "dev-contributor"],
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
