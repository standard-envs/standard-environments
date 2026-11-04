import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import * as api from "./run-groups-client";
import {
  runGroupLineagePollingInterval,
  runGroupRetryStatePollingInterval,
  runGroupsPollingInterval,
  useRunGroup,
  useRunGroupCohort,
} from "./run-groups-hooks";

function wrapper() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  const Wrapper = ({ children }: { children: ReactNode }) =>
    createElement(QueryClientProvider, { client }, children);
  return { Wrapper };
}

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("run group polling cadence", () => {
  it.each([
    ["queued", [{ progress: { queuedCount: 1, runningCount: 0 } }], 5_000],
    ["running", [{ progress: { queuedCount: 0, runningCount: 1 } }], 5_000],
    ["empty", [], 30_000],
    ["terminal", [{ progress: { queuedCount: 0, runningCount: 0 } }], 30_000],
    // A paused queue cannot advance; its launched trials still can.
    [
      "paused queued",
      [{ pausedAt: "2026-11-03T16:00:00Z", progress: { queuedCount: 3, runningCount: 0 } }],
      30_000,
    ],
    [
      "paused running",
      [{ pausedAt: "2026-11-03T16:00:00Z", progress: { queuedCount: 3, runningCount: 1 } }],
      5_000,
    ],
  ] as const)("polls a %s page at the bounded cadence", (_name, items, interval) => {
    expect(runGroupsPollingInterval(items)).toBe(interval);
  });
});

describe("pinned run group polling cadence", () => {
  it("keeps a paused group's queue off the active cadence", async () => {
    vi.useFakeTimers();
    const fetched = vi.spyOn(api, "fetchRunGroup").mockResolvedValue({
      pausedAt: "2026-11-03T16:00:00Z",
      progress: { queuedCount: 2, runningCount: 0 },
    } as unknown as Awaited<ReturnType<typeof api.fetchRunGroup>>);
    const { Wrapper } = wrapper();

    renderHook(() => useRunGroup("dev-contributor", "group-id"), { wrapper: Wrapper });

    await vi.waitFor(() => expect(fetched).toHaveBeenCalledTimes(1));
    await act(async () => vi.advanceTimersByTimeAsync(5_100));
    expect(fetched).toHaveBeenCalledTimes(1);
  });
});

describe("run group cohort polling cadence", () => {
  it("refreshes a cohort after its initial successful response", async () => {
    vi.useFakeTimers();
    const cohort = vi
      .spyOn(api, "fetchRunGroupCohort")
      .mockResolvedValueOnce({
        fingerprint: { version: "v1", digest: "sha256:first" },
        contributorCount: 1,
        runCount: 1,
        limit: 50,
        offset: 0,
        members: [],
      })
      .mockResolvedValue({
        fingerprint: { version: "v1", digest: "sha256:first" },
        contributorCount: 2,
        runCount: 2,
        limit: 50,
        offset: 0,
        members: [],
      });
    const { Wrapper } = wrapper();

    const mounted = renderHook(
      () => useRunGroupCohort("dev-contributor", "group-id", true),
      { wrapper: Wrapper },
    );

    await vi.waitFor(() => expect(mounted.result.current.data).toMatchObject({ runCount: 1 }));
    await act(async () => vi.advanceTimersByTimeAsync(30_100));
    await vi.waitFor(() => expect(mounted.result.current.data).toMatchObject({ runCount: 2 }));
    expect(cohort).toHaveBeenCalledTimes(2);
  });
});

describe("operator retry state polling cadence", () => {
  it.each([
    ["active", true, { activeCount: 1, pendingCount: 0 }, 5_000],
    ["pending failure evaluation", true, { activeCount: 0, pendingCount: 1 }, 5_000],
    ["evaluated failure", true, { activeCount: 0, pendingCount: 0 }, false],
    ["disabled", false, { activeCount: 1, pendingCount: 1 }, false],
  ] as const)("%s summary uses the expected cadence", (_name, enabled, state, interval) => {
    expect(runGroupRetryStatePollingInterval(state, enabled)).toBe(interval);
  });

  it("stops polling a held paused group's retry state", () => {
    expect(
      runGroupRetryStatePollingInterval({ activeCount: 2, pendingCount: 1 }, true, true),
    ).toBe(false);
  });
});

describe("run group lineage polling cadence", () => {
  it.each([
    ["pending", true, [{ status: "pending", isCurrent: true }], 5_000],
    ["running", true, [{ status: "running", isCurrent: true }], 5_000],
    ["terminal", true, [{ status: "succeeded", isCurrent: true }], 30_000],
    ["empty", true, [], 30_000],
    ["disabled", false, [{ status: "running", isCurrent: true }], false],
  ] as const)(
    "%s lineage uses the expected bounded cadence",
    (_name, enabled, items, interval) => {
      expect(runGroupLineagePollingInterval(items, enabled)).toBe(interval);
    },
  );

  it("keeps a held paused group's queued lineage off the active cadence", () => {
    const queued = [{ status: "pending", isCurrent: true }] as const;
    expect(runGroupLineagePollingInterval(queued, true, true)).toBe(30_000);
  });

  it("ignores an active status retained on a superseded execution", () => {
    expect(
      runGroupLineagePollingInterval(
        [{ status: "running", isCurrent: false }],
        true,
      ),
    ).toBe(30_000);
  });
});
