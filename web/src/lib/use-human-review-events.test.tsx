import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { type ReactNode } from "react";
import { beforeEach, expect, it, vi } from "vitest";
import { humanReviewKeys } from "@/data/human-reviews-client";
import { useHumanReviewEvents } from "./use-human-review-events";

const sync = vi.hoisted(() => ({
  listener: undefined as undefined | ((value: { groupId: string; revision: number } | undefined, type: string) => void),
  materialize: vi.fn(), unsubscribe: vi.fn(), destroy: vi.fn(),
}));
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: "reviewer" } }) }));
vi.mock("@/lib/zero-reads", () => ({
  useZeroReadClient: () => sync,
  zeroReadQueries: { runGroups: { reviewEvents: (input: unknown) => input } },
}));

/** Mount the event hook beside an inspectable private query cache. */
function setup(enabled = true) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  /** Supply the same cache through subscription updates. */
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const cancel = vi.spyOn(client, "cancelQueries");
  const mounted = renderHook(({ on }) => useHumanReviewEvents("group", on), { wrapper, initialProps: { on: enabled } });
  return { client, invalidate, cancel, ...mounted };
}

beforeEach(() => {
  vi.clearAllMocks(); sync.listener = undefined;
  sync.materialize.mockImplementation(() => ({
    addListener: (listener: typeof sync.listener) => { sync.listener = listener; return sync.unsubscribe; }, destroy: sync.destroy,
  }));
});

it("invalidates the identity-scoped group prefix only when an authorized revision changes", () => {
  const view = setup();
  expect(sync.materialize).toHaveBeenCalledWith({ groupId: "group" }, { ttl: 60 });
  act(() => sync.listener?.({ groupId: "foreign", revision: 99 }, "complete"));
  expect(view.invalidate).not.toHaveBeenCalled();
  act(() => sync.listener?.({ groupId: "group", revision: 1 }, "complete"));
  expect(view.invalidate).toHaveBeenCalledExactlyOnceWith({ queryKey: humanReviewKeys.group("reviewer", "group") });
  act(() => sync.listener?.({ groupId: "group", revision: 1 }, "complete"));
  expect(view.invalidate).toHaveBeenCalledTimes(1);
  act(() => sync.listener?.({ groupId: "group", revision: 2 }, "complete"));
  expect(view.invalidate).toHaveBeenCalledTimes(2);
  expect(view.result.current).toBe(false);
});

it("cancels and clears every review/document cache on revocation while preserving other scopes", () => {
  const view = setup();
  const key = humanReviewKeys.group("reviewer", "group");
  view.client.setQueryData(key, { tasks: [] });
  view.client.setQueryData([...key, "task", "document", "candidate", "revised"], "retained document");
  view.client.setQueryData(humanReviewKeys.group("other-reviewer", "group"), "other identity");
  view.client.setQueryData(humanReviewKeys.group("reviewer", "other-group"), "other group");
  act(() => sync.listener?.({ groupId: "group", revision: 1 }, "complete"));
  act(() => sync.listener?.(undefined, "unknown"));
  expect(view.result.current).toBe(false);
  expect(view.client.getQueriesData({ queryKey: key })).toHaveLength(2);
  act(() => sync.listener?.(undefined, "complete"));
  expect(view.result.current).toBe(true);
  expect(view.cancel).toHaveBeenCalledWith({ queryKey: key });
  expect(view.client.getQueriesData({ queryKey: key })).toHaveLength(0);
  expect(view.client.getQueryData(humanReviewKeys.group("other-reviewer", "group"))).toBe("other identity");
  expect(view.client.getQueryData(humanReviewKeys.group("reviewer", "other-group"))).toBe("other group");
  act(() => sync.listener?.({ groupId: "group", revision: 2 }, "complete"));
  expect(view.result.current).toBe(false);
});

it("clears cached private documents when the first complete event read is denied", () => {
  const view = setup();
  const key = humanReviewKeys.group("reviewer", "group");
  view.client.setQueryData([...key, "task", "document", "candidate", "revised"], "cached document");
  act(() => sync.listener?.(undefined, "unknown"));
  expect(view.result.current).toBe(false);
  act(() => sync.listener?.(undefined, "complete"));
  expect(view.result.current).toBe(true);
  expect(view.client.getQueriesData({ queryKey: key })).toHaveLength(0);
});

it("subscribes only when enabled and stops reacting after cleanup", () => {
  const view = setup(false);
  expect(sync.materialize).not.toHaveBeenCalled();
  view.rerender({ on: true });
  expect(sync.materialize).toHaveBeenCalledTimes(1);
  const listener = sync.listener;
  view.unmount();
  expect(sync.unsubscribe).toHaveBeenCalledOnce();
  expect(sync.destroy).toHaveBeenCalledOnce();
  act(() => listener?.({ groupId: "group", revision: 3 }, "complete"));
  expect(view.invalidate).not.toHaveBeenCalled();
});
