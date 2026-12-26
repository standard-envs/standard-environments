import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, renderHook, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import * as api from "./runs-client";
import { useRunTrialSummaries } from "./runs-hooks";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

/** Exercise the real query cache without automatic retries. */
function setup(ids: string[], userId = "viewer", priorityIds?: string[]) {
  type Props = { requested: string[]; viewer: string; priority?: string[] };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const initialProps: Props = { requested: ids, viewer: userId, priority: priorityIds };
  return renderHook(({ requested, viewer, priority }: Props) => useRunTrialSummaries(viewer, requested, priority), {
    initialProps,
    wrapper: ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
}

/** Represent each mounted task table's independent summary query. */
function SummaryProbe({ id }: { id: string }) {
  const { summaries } = useRunTrialSummaries("viewer", [id]);
  return <output>{id in summaries ? "loaded" : "pending"}</output>;
}

/** Show all shares a bounded transport across independently mounted tables. */
it("coalesces 201 table queries into serial requests of at most 100 IDs", async () => {
  const ids = Array.from({ length: 201 }, (_, index) => `trial-${index}`);
  const pending: (() => void)[] = [];
  let inFlight = 0;
  let maximumInFlight = 0;
  const load = vi.spyOn(api, "fetchRunTrialSummaries").mockImplementation(() => {
    inFlight += 1;
    maximumInFlight = Math.max(maximumInFlight, inFlight);
    return new Promise((resolve) => pending.push(() => { inFlight -= 1; resolve({}); }));
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Draw one probe a table for the first *count* tables. */
  const tables = (count: number) => (
    <QueryClientProvider client={client}>{ids.slice(0, count).map((id) => <SummaryProbe key={id} id={id} />)}</QueryClientProvider>
  );
  const view = render(tables(200));
  await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
  // The last table opens while the first request is out, and still waits its turn.
  view.rerender(tables(201));
  for (const [index, size] of [100, 100, 1].entries()) {
    await waitFor(() => expect(load).toHaveBeenCalledTimes(index + 1));
    expect(load.mock.calls[index][0]).toHaveLength(size);
    await act(async () => pending[index]());
  }
  await waitFor(() => expect(screen.getAllByText("loaded")).toHaveLength(201));
  expect(load.mock.calls.flatMap(([requested]) => requested)).toEqual(ids);
  expect(maximumInFlight).toBe(1);
});

/** Shared reads outlive individual callers and discard cancelled work before fetching it. */
it("keeps an active subscriber's transport and skips a cancelled queued viewer", async () => {
  let resolve!: (value: Readonly<Record<string, api.RunTrialSummary>>) => void;
  const load = vi.spyOn(api, "fetchRunTrialSummaries").mockImplementation(() => new Promise((done) => { resolve = done; }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = renderHook(({ first, queued }) => ({
    first: useRunTrialSummaries("viewer", first),
    second: useRunTrialSummaries("viewer", ["shared", "second"]),
    queued: useRunTrialSummaries("other-viewer", queued),
  }), {
    initialProps: { first: ["shared", "first"], queued: ["queued"] },
    wrapper: ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
  expect(load.mock.calls[0][0]).toEqual(["shared", "first", "second"]);
  const signal = load.mock.calls[0][1]!;
  view.rerender({ first: [], queued: [] });
  expect(signal.aborted).toBe(false);
  await act(async () => resolve({}));
  await waitFor(() => expect(view.result.current.second.summaries).toEqual({ shared: null, second: null }));
  expect(load).toHaveBeenCalledTimes(1);
});

/** Cancelling every subscriber frees the shared transport for queued work. */
it("aborts a shared request only after both callers cancel and then loads the next viewer", async () => {
  const pending: ((value: Readonly<Record<string, api.RunTrialSummary>>) => void)[] = [];
  const load = vi.spyOn(api, "fetchRunTrialSummaries").mockImplementation((_ids, signal) => new Promise((resolve, reject) => {
    pending.push(resolve);
    signal!.addEventListener("abort", () => reject(signal!.reason), { once: true });
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = renderHook(({ first, second }) => ({
    first: useRunTrialSummaries("viewer", first),
    second: useRunTrialSummaries("viewer", second),
    next: useRunTrialSummaries("next-viewer", ["next"]),
  }), {
    initialProps: { first: ["first"], second: ["second"] },
    wrapper: ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
  expect(load.mock.calls[0][0]).toEqual(["first", "second"]);
  const signal = load.mock.calls[0][1]!;
  view.rerender({ first: [], second: ["second"] });
  expect(signal.aborted).toBe(false);
  view.rerender({ first: [], second: [] });
  expect(signal.aborted).toBe(true);
  await waitFor(() => expect(load).toHaveBeenCalledTimes(2));
  expect(load.mock.calls[1][0]).toEqual(["next"]);
  await act(async () => pending[1]({}));
  await waitFor(() => expect(view.result.current.next.summaries).toEqual({ next: null }));
});

/** A failed viewer's read never blocks another viewer or supplies that viewer's cache. */
it("separates viewers' batches and keeps draining after a visible failure", async () => {
  const pending: { resolve: (value: Readonly<Record<string, api.RunTrialSummary>>) => void; reject: (error: Error) => void }[] = [];
  const load = vi.spyOn(api, "fetchRunTrialSummaries").mockImplementation(() => new Promise((resolve, reject) => pending.push({ resolve, reject })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = renderHook(() => ({
    first: useRunTrialSummaries("first-viewer", ["same"]),
    second: useRunTrialSummaries("second-viewer", ["same"]),
  }), {
    wrapper: ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
  await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
  await act(async () => pending[0].reject(new Error("Visible failure")));
  await waitFor(() => expect(load).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(view.result.current.first.error?.message).toBe("Visible failure"));
  await act(async () => pending[1].resolve({}));
  await waitFor(() => expect(view.result.current.second.summaries).toEqual({ same: null }));
  expect(view.result.current.first.summaries).toEqual({});
  act(() => { void view.result.current.first.retry(); });
  await waitFor(() => expect(load).toHaveBeenCalledTimes(3));
  expect(load.mock.calls.map(([ids]) => ids)).toEqual([["same"], ["same"], ["same"]]);
  await act(async () => pending[2].resolve({}));
  await waitFor(() => expect(view.result.current.first.summaries).toEqual({ same: null }));
});

/** Loaded detail chunks remain visible while failed chunks retry. */
it("loads serial chunks of 100, retains completed details on failure and retries only missing IDs", async () => {
  const ids = Array.from({ length: 205 }, (_, index) => `trial-${index}`);
  const pending: { resolve: (value: Readonly<Record<string, api.RunTrialSummary>>) => void; reject: (error: Error) => void }[] = [];
  const load = vi.spyOn(api, "fetchRunTrialSummaries").mockImplementation(() => new Promise((resolve, reject) => pending.push({ resolve, reject })));
  const view = setup(ids);
  await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
  expect(load.mock.calls[0][0]).toEqual(ids.slice(0, 100));
  await act(async () => pending[0].resolve({}));
  await waitFor(() => expect(load).toHaveBeenCalledTimes(2));
  expect(Object.keys(view.result.current.summaries)).toHaveLength(100);
  expect(load.mock.calls[1][0]).toEqual(ids.slice(100, 200));
  await act(async () => pending[1].reject(new Error("Temporary failure")));
  await waitFor(() => expect(view.result.current.error?.message).toBe("Temporary failure"));
  expect(Object.keys(view.result.current.summaries)).toHaveLength(100);
  act(() => { void view.result.current.retry(); });
  await waitFor(() => expect(load).toHaveBeenCalledTimes(3));
  expect(load.mock.calls[2][0]).toEqual(ids.slice(100, 200));
  await act(async () => pending[2].resolve({}));
  await waitFor(() => expect(load).toHaveBeenCalledTimes(4));
  expect(load.mock.calls[3][0]).toEqual(ids.slice(200));
  await act(async () => pending[3].resolve({}));
  await waitFor(() => expect(Object.keys(view.result.current.summaries)).toHaveLength(205));
});

/** Priority rows show first while later serial chunks fail and retry without re-reading them. */
it("keeps priority details while remaining 100-ID chunks fail and retries only missing IDs", async () => {
  const ids = Array.from({ length: 205 }, (_, index) => `trial-${index}`);
  const pending: { resolve: (value: Readonly<Record<string, api.RunTrialSummary>>) => void; reject: (error: Error) => void }[] = [];
  const load = vi.spyOn(api, "fetchRunTrialSummaries").mockImplementation(() => new Promise((resolve, reject) => pending.push({ resolve, reject })));
  const view = setup(ids, "viewer", ids.slice(0, 4));
  await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
  expect(load.mock.calls[0][0]).toEqual(ids.slice(0, 4));
  await act(async () => pending[0].resolve({}));
  await waitFor(() => expect(load).toHaveBeenCalledTimes(2));
  expect(Object.keys(view.result.current.summaries)).toHaveLength(4);
  expect(load.mock.calls[1][0]).toEqual(ids.slice(4, 104));
  await act(async () => pending[1].reject(new Error("Remaining failure")));
  await waitFor(() => expect(view.result.current.error?.message).toBe("Remaining failure"));
  expect(Object.keys(view.result.current.summaries)).toHaveLength(4);
  act(() => { void view.result.current.retry(); });
  await waitFor(() => expect(load).toHaveBeenCalledTimes(3));
  expect(load.mock.calls[2][0]).toEqual(ids.slice(4, 104));
  await act(async () => pending[2].resolve({}));
  await waitFor(() => expect(load).toHaveBeenCalledTimes(4));
  expect(load.mock.calls[3][0]).toEqual(ids.slice(104, 204));
  await act(async () => pending[3].resolve({}));
  await waitFor(() => expect(load).toHaveBeenCalledTimes(5));
  expect(load.mock.calls[4][0]).toEqual(ids.slice(204));
  await act(async () => pending[4].resolve({}));
  await waitFor(() => expect(Object.keys(view.result.current.summaries)).toHaveLength(205));
});

/** Collapse cancels pending reads; reopening reuses only the same viewer's cache. */
it("cancels collapsed inventories and scopes retained details to the viewer", async () => {
  const signals: AbortSignal[] = [];
  const load = vi.spyOn(api, "fetchRunTrialSummaries").mockImplementation((_ids, signal) => {
    signals.push(signal!);
    return new Promise((_resolve, reject) => signal!.addEventListener("abort", () => reject(signal!.reason), { once: true }));
  });
  const view = setup(["one", "two", "three"]);
  await waitFor(() => expect(load).toHaveBeenCalledTimes(1));
  view.rerender({ requested: [], viewer: "viewer" });
  expect(signals[0].aborted).toBe(true);
  load.mockResolvedValue({});
  view.rerender({ requested: ["one"], viewer: "viewer" });
  await waitFor(() => expect(view.result.current.summaries).toEqual({ one: null }));
  view.rerender({ requested: [], viewer: "viewer" });
  view.rerender({ requested: ["one"], viewer: "viewer" });
  expect(view.result.current.summaries).toEqual({ one: null });
  expect(load).toHaveBeenCalledTimes(2);
  load.mockImplementation(() => new Promise(() => {}));
  view.rerender({ requested: ["one"], viewer: "other-viewer" });
  expect(view.result.current.summaries).toEqual({});
  await waitFor(() => expect(load).toHaveBeenCalledTimes(3));
});
