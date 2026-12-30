import { QueryClient } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { emitChange, FakeSource, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";
import * as zeroReads from "@/lib/zero-reads";
import { useMembersRefreshOnSettle } from "./custom-benchmarks-hooks";
import * as api from "./run-groups-client";

const BENCHMARK = "5d0c1e2f-0000-4000-8000-00000000c0de";
const SOURCE = { kind: "custom", id: BENCHMARK } as const;
const nth = /** Build a deterministic group id for index *n*. */ (n: number) =>
  `5d0c1e2f-0000-4000-8000-${String(n).padStart(12, "0")}`;
const listed = /** Build one withheld activity row for *groupId*. */ (groupId: string, submittedBy: string | null = "viewer") => ({
  groupId, submittedBy, active: null,
});
const emptyPage = /** Build an empty run-groups page response. */ (): api.RunGroupPage => ({
  items: [], total: 0, limit: 50, offset: 0,
});
const settle = /** Flush microtasks and 1 ms of fake time. */ () => act(async () => { await vi.advanceTimersByTimeAsync(1); });

beforeEach(() => { vi.useFakeTimers(); installFakeEventSource(); });
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe("useGroupActivity subscribe-first wait for withheld own run groups", () => {
  it("waits for ready before sending the first read, firing once instead of twice", async () => {
    const id = nth(1);
    vi.spyOn(zeroReads, "useZeroRunGroupActivity").mockReturnValue([listed(id)]);
    const fetch = vi.spyOn(api, "fetchRunGroups").mockResolvedValue(emptyPage());
    const { Wrapper } = liveWrapper(new QueryClient({ defaultOptions: { queries: { retry: false } } }));
    renderHook(() => useMembersRefreshOnSettle("viewer", SOURCE, BENCHMARK), { wrapper: Wrapper });
    await settle();
    expect(streamSubjects()).toEqual([`run_group:${id}`]);
    expect(fetch).not.toHaveBeenCalled();
    await act(async () => { markReady(); await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetch.mock.calls[0].slice(0, 2)).toEqual([SOURCE, { limit: 50, groupIds: [id] }]);
  });

  it("fires once at the 1 s deadline when ready never arrives, then catches up on late ready", async () => {
    const id = nth(1);
    vi.spyOn(zeroReads, "useZeroRunGroupActivity").mockReturnValue([listed(id)]);
    const fetch = vi.spyOn(api, "fetchRunGroups").mockResolvedValue(emptyPage());
    const { Wrapper } = liveWrapper(new QueryClient({ defaultOptions: { queries: { retry: false } } }));
    renderHook(() => useMembersRefreshOnSettle("viewer", SOURCE, BENCHMARK), { wrapper: Wrapper });
    await settle();
    expect(fetch).not.toHaveBeenCalled();
    await act(async () => { await vi.advanceTimersByTimeAsync(998); });
    expect(fetch).not.toHaveBeenCalled();
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(1);
    await act(async () => { markReady(); await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("holds both pages of 51 withheld groups until ready and fires exactly one read per page", async () => {
    const ids = Array.from({ length: 51 }, (_, index) => nth(index));
    vi.spyOn(zeroReads, "useZeroRunGroupActivity").mockReturnValue(ids.map((id) => listed(id)));
    const fetch = vi.spyOn(api, "fetchRunGroups").mockResolvedValue(emptyPage());
    const { Wrapper } = liveWrapper(new QueryClient({ defaultOptions: { queries: { retry: false } } }));
    renderHook(() => useMembersRefreshOnSettle("viewer", SOURCE, BENCHMARK), { wrapper: Wrapper });
    await settle();
    expect(streamSubjects()).toHaveLength(51);
    expect(fetch).not.toHaveBeenCalled();
    await act(async () => { markReady(); await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(fetch.mock.calls.map(([, page]) => page?.groupIds?.length)).toEqual([50, 1]);
  });

  it("holds only a newly added cold second page while keeping the warm first page active", async () => {
    const first50 = Array.from({ length: 50 }, (_, index) => nth(index));
    const extra = nth(50);
    const zero = vi.spyOn(zeroReads, "useZeroRunGroupActivity").mockReturnValue(first50.map((id) => listed(id)));
    const fetch = vi.spyOn(api, "fetchRunGroups").mockResolvedValue(emptyPage());
    const { Wrapper } = liveWrapper(new QueryClient({ defaultOptions: { queries: { retry: false } } }));
    const view = renderHook(() => useMembersRefreshOnSettle("viewer", SOURCE, BENCHMARK), { wrapper: Wrapper });
    await settle();
    await act(async () => { markReady(); await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(1);

    zero.mockReturnValue([...first50, extra].map((id) => listed(id)));
    view.rerender();
    await settle();
    expect(streamSubjects()).toHaveLength(51);
    expect(fetch).toHaveBeenCalledTimes(1);

    await act(async () => { emitChange([`run_group:${first50[0]}`]); await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(fetch.mock.calls[1][1]?.groupIds).toEqual(first50);

    await act(async () => { markReady(); await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(3);
    expect(fetch.mock.calls[2][1]?.groupIds).toEqual([extra]);
  });

  it("catches up on post-ready changes and stream reconnects", async () => {
    const id = nth(1);
    vi.spyOn(zeroReads, "useZeroRunGroupActivity").mockReturnValue([listed(id)]);
    const fetch = vi.spyOn(api, "fetchRunGroups").mockResolvedValue(emptyPage());
    const { Wrapper } = liveWrapper(new QueryClient({ defaultOptions: { queries: { retry: false } } }));
    renderHook(() => useMembersRefreshOnSettle("viewer", SOURCE, BENCHMARK), { wrapper: Wrapper });
    await settle();
    await act(async () => { markReady(); await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(1);

    await act(async () => { emitChange([`run_group:${id}`]); await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(2);

    await act(async () => {
      const stream = FakeSource.instances.at(-1);
      stream?.onerror?.();
      stream?.emit("ready");
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(fetch).toHaveBeenCalledTimes(3);
  });

  it("releases a cold page promptly when ready omits its subject", async () => {
    const id = nth(1);
    vi.spyOn(zeroReads, "useZeroRunGroupActivity").mockReturnValue([listed(id)]);
    const fetch = vi.spyOn(api, "fetchRunGroups").mockResolvedValue(emptyPage());
    const { Wrapper } = liveWrapper(new QueryClient({ defaultOptions: { queries: { retry: false } } }));
    renderHook(() => useMembersRefreshOnSettle("viewer", SOURCE, BENCHMARK), { wrapper: Wrapper });
    await settle();
    expect(fetch).not.toHaveBeenCalled();
    await act(async () => { markReady([]); await vi.advanceTimersByTimeAsync(1); });
    expect(fetch).toHaveBeenCalledTimes(1);
  });
});
