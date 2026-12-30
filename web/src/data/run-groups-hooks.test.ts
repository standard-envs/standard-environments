import { focusManager, type QueryClient } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { emitChange, FakeSource, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { createQueryClient } from "@/lib/query-client";
import { ZERO_PENDING } from "@/lib/zero-connection";
import * as zeroReads from "@/lib/zero-reads";
import { ApiRequestError } from "./client";
import * as api from "./run-groups-client";
import {
  useExecutionLanes,
  useRunGroup,
  useRunGroupCohort,
  useRunGroupLineage,
  useRunGroupRetryState,
  useRunGroups,
  useViewerRunGroups,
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

  it("reads nothing, over Zero or REST, for a disabled run group page", /** A disabled page opens no Zero view, no REST read and no live subject. */ async () => {
    const fetch = vi.spyOn(api, "fetchRunGroups").mockResolvedValue({ items: [working], total: 1, limit: 50, offset: 0 } as unknown as api.RunGroupPage);
    // A replica that will not answer is what sends an enabled page to REST.
    const zero = vi.spyOn(zeroReads, "useZeroRunGroupList").mockReturnValue(undefined);
    const { Wrapper } = liveWrapper();
    const view = renderHook(() => useRunGroups("dev-contributor", SOURCE, { limit: 50, offset: 0 }, false), { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(zero).toHaveBeenCalledWith(SOURCE, false);
    expect(fetch).not.toHaveBeenCalled();
    expect(streamSubjects()).toEqual([]);
    expect(view.result.current.data).toBeUndefined();
    view.unmount();
  });

  it("returns no cached REST page once the run group page is disabled", /** A gate that closes hides what REST filled before. */ async () => {
    vi.spyOn(api, "fetchRunGroups").mockResolvedValue({ items: [working], total: 1, limit: 50, offset: 0 } as unknown as api.RunGroupPage);
    vi.spyOn(zeroReads, "useZeroRunGroupList").mockReturnValue(undefined);
    const { Wrapper } = liveWrapper();
    const view = renderHook(({ enabled }) => useRunGroups("dev-contributor", SOURCE, { limit: 50, offset: 0 }, enabled), {
      wrapper: Wrapper,
      initialProps: { enabled: true },
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(view.result.current.data?.items).toHaveLength(1);
    view.rerender({ enabled: false });
    expect(view.result.current.data).toBeUndefined();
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

  it("leaves lane readiness alone on repeated window focus", /** Count reads over five visits after opening the picker. */ async () => {
    const fetch = vi.spyOn(api, "fetchRunGroupLaneReadiness").mockResolvedValue({ lanes: [] });
    const { Wrapper } = liveWrapper();
    const view = renderHook(/** Open the contributor's lane picker. */ () => useExecutionLanes("dev-contributor"), { wrapper: Wrapper });
    await act(/** Flush the opening readiness result. */ async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(1);
    try {
      for (let visit = 0; visit < 5; visit += 1) {
        await act(/** Blur the window for two minutes, then focus it again. */ async () => {
          focusManager.setFocused(false);
          await vi.advanceTimersByTimeAsync(120_000);
          focusManager.setFocused(true);
          await vi.advanceTimersByTimeAsync(1);
        });
      }
    } finally {
      view.unmount();
      focusManager.setFocused(undefined);
    }
    console.info(`lane readiness browser counts: open=1, additional reads across five focus cycles=${fetch.mock.calls.length - 1}`);
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("rereads lane readiness on a committed readiness notice", /** Check that a readiness notice replaces the pending GCP Batch verdict. */ async () => {
    const lane = {
      provider: "gcpbatch", label: "GCP Batch", description: "private VM pair",
      acceptsDrafts: true, sizesBootDisk: true, canPrepare: false,
    };
    const pending = { lanes: [{ ...lane, ready: false, reason: "not ready: no check recorded" }] };
    const fetch = vi.spyOn(api, "fetchRunGroupLaneReadiness").mockResolvedValue(pending);
    const { Wrapper } = liveWrapper();
    const view = renderHook(/** Subscribe the open picker to readiness. */ () => useExecutionLanes("dev-contributor"), { wrapper: Wrapper });
    await act(/** Flush the opening readiness result. */ async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(view.result.current.data?.lanes[0].ready).toBe(false);
    expect(streamSubjects()).toContain("lane_readiness");
    await act(/** Confirm the subscription and flush its catch-up read. */ async () => { markReady(); await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(2);
    await act(/** Deliver an unrelated score notice before publishing readiness. */ async () => { emitChange(["scores"]); await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(2);
    fetch.mockResolvedValue({ lanes: [{ ...lane, ready: true, reason: null }] });
    await act(/** Deliver the readiness notice and flush the resulting read. */ async () => { emitChange(["lane_readiness"]); await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(3);
    expect(view.result.current.data?.lanes[0].ready).toBe(true);
  });

  it("leaves a disabled readiness picker unsubscribed", /** Check for both an absent fetch and an empty subject list. */ async () => {
    const fetch = vi.spyOn(api, "fetchRunGroupLaneReadiness").mockResolvedValue({ lanes: [] });
    const { Wrapper } = liveWrapper();
    renderHook(/** Mount a view whose lane picker cannot open. */ () => useExecutionLanes("dev-contributor", { enabled: false }), { wrapper: Wrapper });
    await act(/** Give an unexpected readiness read time to start. */ async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).not.toHaveBeenCalled();
    expect(streamSubjects()).toEqual([]);
  });

  it.each([[403, 0], [503, 1]])(
    "makes %i readiness status retryable on the heartbeat only for server errors",
    /** Compare recovery after an authorization refusal and a server failure. */
    async (status, retries) => {
      const fetch = vi.fn()
        .mockResolvedValueOnce(Response.json({ detail: "readiness unavailable" }, { status }))
        .mockResolvedValue(Response.json({ lanes: [] }));
      vi.stubGlobal("fetch", fetch);
      const { Wrapper } = liveWrapper();
      const view = renderHook(/** Open the picker against the failing endpoint. */ () => useExecutionLanes("dev-contributor"), { wrapper: Wrapper });
      await act(/** Flush the initial readiness error. */ async () => { await vi.advanceTimersByTimeAsync(1); });
      expect(view.result.current.error?.message).toContain("readiness unavailable");
      const stream = FakeSource.instances.at(-1);
      expect(stream).toBeDefined();

      await act(/** Send one heartbeat and let any eligible retry settle. */ async () => { stream?.emit("heartbeat"); await vi.advanceTimersByTimeAsync(1); });
      expect(fetch).toHaveBeenCalledTimes(1 + retries);
      if (retries) expect(view.result.current.data).toEqual({ lanes: [] });
    },
  );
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

  it.each([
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

describe("the viewer's own withheld rows are drawn from the API", () => {
  const PAGE = { limit: 50, offset: 0 } as const;
  const MINE = "0b6c4f0e-0000-4c3e-9d2a-00000000000a";
  const THEIRS = "0b6c4f0e-0000-4c3e-9d2a-00000000000b";
  const OPEN = "0b6c4f0e-0000-4c3e-9d2a-00000000000c";
  /** A stored row as the replica delivers it, or the API's own read of the group when *stored* is false. */
  const row = (groupId: string, submittedBy: string, trialDataVisible: boolean, stored = true) => ({
    groupId, submittedBy, trialDataVisible, progress: { queuedCount: null, runningCount: null }, stockout: null,
    ...(stored ? { summaryFacts: { hasNonterminalChild: false, hasAnalyzableSlots: false } } : {}),
  }) as unknown as api.RunGroup;
  const page = (items: api.RunGroup[]): api.RunGroupPage => ({ items, total: items.length, limit: 50, offset: 0 });
  /** Let the replica hold *rows* for the benchmark. */
  function stored(...rows: api.RunGroup[]) {
    vi.spyOn(api, "fromStoredSummary").mockImplementation((summary) => summary as api.RunGroup);
    return vi.spyOn(zeroReads, "useZeroRunGroupList").mockReturnValue(rows.map((summary) => ({ groupId: summary.groupId, summary })));
  }
  /** Mount the page's rows for *viewer*. */
  function mount(viewer = "me", client?: QueryClient) {
    const { Wrapper } = liveWrapper(client);
    return renderHook(({ user }) => useViewerRunGroups(user, SOURCE, PAGE), { wrapper: Wrapper, initialProps: { user: viewer } });
  }
  /** Let a started read land. */
  const settle = () => act(async () => { await vi.advanceTimersByTimeAsync(1); });
  /** Mark the open live stream ready and let the released read land. */
  const settleReady = async () => {
    await settle();
    await act(async () => {
      if (FakeSource.instances.some((source) => !source.closed)) markReady();
      await vi.advanceTimersByTimeAsync(1);
    });
    await settle();
  };

  it("waits for the live stream before sending the cold own-group read, firing once when ready arrives before 1 s", async () => {
    const mine = row(MINE, "me", false);
    const full = row(MINE, "me", true, false);
    stored(mine);
    const fetch = vi.spyOn(api, "fetchRunGroups").mockResolvedValue(page([full]));
    const view = mount();
    await settle();
    expect(streamSubjects()).toEqual([`run_group:${MINE}`]);
    expect(fetch).not.toHaveBeenCalled();
    expect(view.result.current.data?.items).toEqual([mine]);
    await act(async () => { markReady(); await vi.advanceTimersByTimeAsync(1); });
    await settle();
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(view.result.current.data?.items).toEqual([full]);
  });

  it("fires the cold own-group read once at the 1 s deadline if ready never arrives, then catches up on late ready", async () => {
    const mine = row(MINE, "me", false);
    const full = row(MINE, "me", true, false);
    stored(mine);
    const fetch = vi.spyOn(api, "fetchRunGroups").mockResolvedValue(page([full]));
    mount();
    await settle();
    expect(streamSubjects()).toEqual([`run_group:${MINE}`]);
    expect(fetch).not.toHaveBeenCalled();
    await act(async () => { await vi.advanceTimersByTimeAsync(998); });
    expect(fetch).not.toHaveBeenCalled();
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(1);
    await act(async () => { markReady(); await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("catches up on stream reconnect after the initial ready", async () => {
    const mine = row(MINE, "me", false);
    const full = row(MINE, "me", true, false);
    stored(mine);
    const fetch = vi.spyOn(api, "fetchRunGroups").mockResolvedValue(page([full]));
    mount();
    await settleReady();
    expect(fetch).toHaveBeenCalledTimes(1);
    await act(async () => {
      const stream = FakeSource.instances.at(-1);
      stream?.onerror?.();
      stream?.emit("ready");
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("reads only the withheld rows the viewer submitted, and leaves every other row as stored", async () => {
    const [mine, theirs, open] = [row(MINE, "me", false), row(THEIRS, "you", false), row(OPEN, "me", true)];
    const full = row(MINE, "me", true, false);
    stored(theirs, mine, open);
    const fetch = vi.spyOn(api, "fetchRunGroups").mockResolvedValue(page([full]));
    const view = mount();
    expect(view.result.current.data?.items).toEqual([theirs, mine, open]);
    await settleReady();
    expect(fetch.mock.calls.map(([source, asked]) => [source, asked])).toEqual([[SOURCE, { limit: 50, groupIds: [MINE] }]]);
    expect(view.result.current.data).toEqual({ ...page([theirs, full, open]), total: 3 });
  });

  it("reads nothing for a reader who submitted none of the withheld rows", async () => {
    const rows = [row(MINE, "me", false), row(OPEN, "me", true)];
    stored(...rows);
    const fetch = vi.spyOn(api, "fetchRunGroups");
    const view = mount("sharee");
    await settle();
    expect(fetch).not.toHaveBeenCalled();
    expect(streamSubjects()).toEqual([]);
    expect(view.result.current.data?.items).toEqual(rows);
  });

  it("reads nothing more for a page the API already answered", async () => {
    vi.spyOn(zeroReads, "useZeroRunGroupList").mockReturnValue(undefined);
    const fetch = vi.spyOn(api, "fetchRunGroups").mockResolvedValue(page([row(MINE, "me", false, false)]));
    mount();
    await settle();
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["someone else submitted it", row(MINE, "you", true, false)],
    ["it is withheld there too", row(MINE, "me", false, false)],
  ])("keeps the stored row when the API says %s", async (_name, answer) => {
    const mine = row(MINE, "me", false);
    stored(mine);
    vi.spyOn(api, "fetchRunGroups").mockResolvedValue(page([answer]));
    const view = mount();
    await settleReady();
    expect(view.result.current.data?.items).toEqual([mine]);
  });

  it("drops the laid-over rows in the render that changes account", async () => {
    const mine = row(MINE, "me", false);
    const full = row(MINE, "me", true, false);
    stored(mine);
    const fetch = vi.spyOn(api, "fetchRunGroups").mockResolvedValue(page([full]));
    const view = mount();
    await settleReady();
    expect(view.result.current.data?.items).toEqual([full]);
    view.rerender({ user: "sharee" });
    expect(view.result.current.data?.items).toEqual([mine]);
    await settle();
    expect(view.result.current.data?.items).toEqual([mine]);
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("re-reads when one of those groups changes, and never on a timer or the viewer's other runs", async () => {
    stored(row(MINE, "me", false), row(OPEN, "me", true));
    const fetch = vi.spyOn(api, "fetchRunGroups").mockResolvedValue(page([row(MINE, "me", true, false)]));
    mount();
    await settleReady();
    expect(streamSubjects()).toEqual([`run_group:${MINE}`]);
    await act(async () => { emitChange(["user_runs:me", `run_group:${OPEN}`]); await vi.advanceTimersByTimeAsync(600_000); });
    expect(fetch).toHaveBeenCalledTimes(1);
    await act(async () => { emitChange([`run_group:${MINE}`]); await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it.each([
    ["keeps the rows already read", undefined],
    ["drops rows a refused re-read closed", new ApiRequestError("Run groups request failed with HTTP 403", 403)],
  ])("%s while another own row joins them", async (_name, refusal) => {
    const [mine, second] = [row(MINE, "me", false), row(THEIRS, "me", false)];
    const full = row(MINE, "me", true, false);
    const replica = stored(mine);
    const fetch = vi.spyOn(api, "fetchRunGroups").mockResolvedValueOnce(page([full]));
    const view = mount();
    await settleReady();
    if (refusal) {
      fetch.mockRejectedValueOnce(refusal);
      await act(async () => { emitChange([`run_group:${MINE}`]); await vi.advanceTimersByTimeAsync(1); });
    }
    fetch.mockReturnValue(new Promise(() => undefined));
    replica.mockReturnValue([second, mine].map((summary) => ({ groupId: summary.groupId, summary })));
    view.rerender({ user: "me" });
    await settleReady();
    expect(view.result.current.data?.items).toEqual([second, refusal ? mine : full]);
  });

  it.each([403, 404])("drops the laid-over rows at once when their re-read answers %i", async (status) => {
    const mine = row(MINE, "me", false);
    const full = row(MINE, "me", true, false);
    stored(mine);
    const fetch = vi.spyOn(api, "fetchRunGroups").mockResolvedValueOnce(page([full]));
    const view = mount("me", createQueryClient());
    await settleReady();
    expect(view.result.current.data?.items).toEqual([full]);
    fetch.mockRejectedValue(new ApiRequestError(`Run groups request failed with HTTP ${status}`, status));
    await act(async () => { emitChange([`run_group:${MINE}`]); await vi.advanceTimersByTimeAsync(1); });
    expect(view.result.current.data?.items).toEqual([mine]);
  });

  it("names a failed read and keeps the stored rows on the page", async () => {
    const mine = row(MINE, "me", false);
    stored(mine);
    vi.spyOn(api, "fetchRunGroups").mockRejectedValue(new Error("Run groups request failed with HTTP 500"));
    const view = mount();
    await settleReady();
    expect(view.result.current.error?.message).toBe("Run groups request failed with HTTP 500");
    expect(view.result.current.data?.items).toEqual([mine]);
  });
});
