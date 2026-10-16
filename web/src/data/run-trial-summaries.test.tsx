import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import * as api from "./runs-client";
import { useRunTrialSummaries } from "./runs-hooks";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

/** Exercise the real query cache without automatic retries. */
function setup(ids: string[], userId = "viewer") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  return renderHook(({ requested, viewer }) => useRunTrialSummaries(viewer, requested), {
    initialProps: { requested: ids, viewer: userId },
    wrapper: ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
}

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

/** Collapse cancels pending reads; reopening reuses only the same viewer's cache. */
it("cancels collapsed inventories and scopes retained details to the viewer", async () => {
  const signals: AbortSignal[] = [];
  const load = vi.spyOn(api, "fetchRunTrialSummaries").mockImplementation((_ids, signal) => {
    signals.push(signal!);
    return new Promise(() => {});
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
