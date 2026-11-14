import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import { ZERO_PENDING } from "@/lib/zero-connection";
import * as zeroReads from "@/lib/zero-reads";
import * as api from "./run-groups-client";
import {
  useExecutionLanes,
  useRunGroup,
  useRunGroupCohort,
  useRunGroupLineage,
  useRunGroupRetryState,
  useRunGroupRetryStates,
  useRunGroups,
} from "./run-groups-hooks";

const GROUP = "0b6c4f0e-7a1d-4c3e-9d2a-5f8e1b2c3d4e";
const SOURCE = { kind: "custom", id: "5d0c1e2f-0000-4000-8000-00000000c0de" } as const;
const working = { groupId: GROUP, progress: { queuedCount: 1, runningCount: 0 } };

beforeEach(() => { vi.useFakeTimers(); installFakeEventSource(); });
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe("run group reads wait for their run group's changes", () => {
  it("waits for a connected replica's answer before reading the run group page over REST", async () => {
    const fetch = vi.spyOn(api, "fetchRunGroups").mockResolvedValue({ items: [], total: 0, limit: 50, offset: 0 } as unknown as api.RunGroupPage);
    const zero = vi.spyOn(zeroReads, "useZeroRunGroupList").mockReturnValue(ZERO_PENDING);
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRunGroups("dev-contributor", SOURCE, { limit: 50, offset: 0 }), { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(fetch).not.toHaveBeenCalled();
    expect(view.result.current.data).toBeUndefined();
    // The replica answered that it holds no rows for this source: REST answers once.
    zero.mockReturnValue(undefined);
    view.rerender();
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(1);
    view.unmount();
  });

  it("keeps the page REST filled while a reconnecting replica is pending again", async () => {
    const page = { items: [working], total: 1, limit: 50, offset: 0 } as unknown as api.RunGroupPage;
    vi.spyOn(api, "fetchRunGroups").mockResolvedValue(page);
    const zero = vi.spyOn(zeroReads, "useZeroRunGroupList").mockReturnValue(undefined);
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRunGroups("dev-contributor", SOURCE, { limit: 50, offset: 0 }), { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(view.result.current.data).toEqual(page);
    zero.mockReturnValue(ZERO_PENDING);
    view.rerender();
    expect(view.result.current.data).toEqual(page);
    view.unmount();
  });

  it.each([
    ["the run group page", () => vi.spyOn(api, "fetchRunGroups").mockResolvedValue({ items: [working], total: 1, limit: 50, offset: 0 } as unknown as api.RunGroupPage),
      () => useRunGroups("dev-contributor", SOURCE, { limit: 50, offset: 0 }), [`run_group:${GROUP}`, "user_runs:dev-contributor"]],
    ["one run group", () => vi.spyOn(api, "fetchRunGroup").mockResolvedValue(working as unknown as api.RunGroup),
      () => useRunGroup("dev-contributor", GROUP), [`run_group:${GROUP}`]],
    ["its cohort", () => vi.spyOn(api, "fetchRunGroupCohort").mockResolvedValue({ contributorCount: 1, runCount: 1, limit: 50, offset: 0, members: [] } as unknown as api.RunGroupCohort),
      () => useRunGroupCohort("dev-contributor", GROUP, true), [`run_group:${GROUP}`]],
    ["its lineage", () => vi.spyOn(api, "fetchRunGroupLineage").mockResolvedValue({ items: [{ status: "running", isCurrent: true }] } as unknown as api.RunGroupLineagePage),
      () => useRunGroupLineage("dev-contributor", GROUP, { limit: 20, cursor: null }, true), [`run_group:${GROUP}`]],
    ["its retry state", () => vi.spyOn(api, "fetchRunGroupRetryState").mockResolvedValue({ activeCount: 1, pendingCount: 0 } as unknown as api.RunGroupOperatorRetryState),
      () => useRunGroupRetryState("dev-contributor", GROUP, true), [`run_group_retry:${GROUP}`]],
  ] as const)("re-reads %s on a change event, never on a timer", async (_name, spy, hook, subjects) => {
    const fetch = spy();
    const { Wrapper } = liveWrapper();
    const view = renderHook(hook as () => unknown, { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(streamSubjects()).toEqual(subjects);
    await act(async () => { emitChange([subjects[0]]); await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(2);
    view.unmount();
  });

  it.each([
    ["the run group page", (group: object) => vi.spyOn(api, "fetchRunGroups").mockResolvedValueOnce({ items: [group], total: 1, limit: 50, offset: 0 } as unknown as api.RunGroupPage)
      .mockResolvedValue({ items: [working], total: 1, limit: 50, offset: 0 } as unknown as api.RunGroupPage),
      () => useRunGroups("dev-contributor", SOURCE, { limit: 50, offset: 0 })],
    ["one run group", (group: object) => vi.spyOn(api, "fetchRunGroup").mockResolvedValueOnce(group as unknown as api.RunGroup)
      .mockResolvedValue(working as unknown as api.RunGroup),
      () => useRunGroup("dev-contributor", GROUP)],
  ] as const)("re-reads %s once when its oldest stockout mark ages out, which no write announces", async (_name, spy, hook) => {
    const stockout = { machineType: "n2-standard-4", region: "us-central1", zones: ["us-central1-a"], lastSeenAt: "2026-11-03T12:00:00Z", expiresInSeconds: 90 };
    const fetch = spy({ ...working, stockout });
    const { Wrapper } = liveWrapper();
    renderHook(hook as () => unknown, { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(89_000); });
    expect(fetch).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    expect(fetch).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(600_000); });
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("subscribes nothing for a disabled cohort", async () => {
    const fetch = vi.spyOn(api, "fetchRunGroupCohort");
    const { Wrapper } = liveWrapper();
    renderHook(() => useRunGroupCohort("dev-contributor", GROUP, false), { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
    expect(fetch).not.toHaveBeenCalled();
    expect(streamSubjects()).toEqual([]);
  });

  it("reads lane readiness once on open and again on window focus, never on a timer", async () => {
    const fetch = vi.spyOn(api, "fetchRunGroupLaneReadiness").mockResolvedValue({ lanes: [] } as unknown as api.RunGroupLaneReadiness);
    const { Wrapper } = liveWrapper();
    renderHook(() => useExecutionLanes("dev-contributor"), { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
    expect(fetch).toHaveBeenCalledTimes(1);
    await act(async () => { window.dispatchEvent(new Event("visibilitychange")); window.dispatchEvent(new Event("focus")); await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(2);
  });
});

describe("retry state reads wait for what can change a retry state", () => {
  const GROUPS = ["0b6c4f0e-0000-4c3e-9d2a-00000000000a", "0b6c4f0e-0000-4c3e-9d2a-00000000000b", "0b6c4f0e-0000-4c3e-9d2a-00000000000c"];
  /** Answer each group's retry-state read after *ms*, as a busy database does, counting reads per group. */
  function slowRetryStates(ms: number) {
    const reads = new Map<string, number>();
    vi.spyOn(api, "fetchRunGroupRetryState").mockImplementation(async (groupId: string) => {
      reads.set(groupId, (reads.get(groupId) ?? 0) + 1);
      await new Promise((resolve) => setTimeout(resolve, ms));
      return { activeCount: 1, pendingCount: 0, newerVersionTaskIds: [] } as unknown as api.RunGroupOperatorRetryState;
    });
    return reads;
  }

  it("re-reads only the group whose retry state changed, however fast its changes arrive", async () => {
    // 2026-11-14: a campaign viewer's groups re-read together in a loop, 6,219 reads in 50 minutes.
    const reads = slowRetryStates(2_000);
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRunGroupRetryStates("dev-contributor", GROUPS, true), { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(2_001); });
    expect([...reads.values()]).toEqual([1, 1, 1]);
    const [first, second] = [0, 1].map((index) => streamSubjects().find((subject) => subject.endsWith(GROUPS[index])));
    // One change a second for the first group, for ten seconds: the server's batched cadence.
    for (let tick = 0; tick < 10; tick += 1) {
      await act(async () => { emitChange([first!]); await vi.advanceTimersByTimeAsync(1_000); });
    }
    await act(async () => { await vi.advanceTimersByTimeAsync(4_000); });
    // One read at a time: reads start at 0, 2, 4, 6 and 8 s, each with a change waiting, and one
    // more at 10 s for the change at 9 s; a change during a read asks for one read after it.
    expect([...reads.values()]).toEqual([1 + 6, 1, 1]);
    // The second group's change re-reads that group alone.
    await act(async () => { emitChange([second!]); await vi.advanceTimersByTimeAsync(2_001); });
    expect([...reads.values()]).toEqual([1 + 6, 2, 1]);
    view.unmount();
  });

  it.each([
    ["the campaign's groups", () => useRunGroupRetryStates("dev-contributor", GROUPS, true)],
    ["a Runs row", () => useRunGroupRetryState("dev-contributor", GROUPS[0], true)],
  ] as const)("leaves %s alone on a running group's routine changes, and re-reads on a retry-state change", async (_name, hook) => {
    const reads = slowRetryStates(0);
    const { Wrapper } = liveWrapper();
    const view = renderHook(hook as () => unknown, { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(reads.get(GROUPS[0])).toBe(1);
    // A stage move, a placement or stockout mark, a cost or token tick: `run_group:` alone.
    for (let second = 0; second < 30; second += 1) {
      await act(async () => { emitChange([`run_group:${GROUPS[0]}`]); await vi.advanceTimersByTimeAsync(1_000); });
    }
    expect(reads.get(GROUPS[0])).toBe(1);
    // A slot ending failed, a retry decided or landing, a cancel or reopen: re-read at once.
    await act(async () => { emitChange([`run_group_retry:${GROUPS[0]}`]); await vi.advanceTimersByTimeAsync(1); });
    expect(reads.get(GROUPS[0])).toBe(2);
    view.unmount();
  });
});
