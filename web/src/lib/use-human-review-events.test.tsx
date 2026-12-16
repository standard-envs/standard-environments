import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { type ReactNode } from "react";
import { beforeEach, expect, it, vi } from "vitest";
import { humanReviewKeys } from "@/data/human-reviews-client";
import { useHumanReviewEvents } from "./use-human-review-events";
import { ZERO_QUERY_TTL } from "./zero-connection";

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
  const mounted = renderHook(({ on }) => useHumanReviewEvents("group", on), { wrapper, initialProps: { on: enabled } });
  return { client, invalidate, ...mounted };
}

beforeEach(() => {
  vi.clearAllMocks(); sync.listener = undefined;
  sync.materialize.mockImplementation(() => ({
    addListener: (listener: typeof sync.listener) => { sync.listener = listener; return sync.unsubscribe; }, destroy: sync.destroy,
  }));
});

it("invalidates the identity-scoped group prefix only when an authorized revision changes", () => {
  const view = setup();
  expect(sync.materialize).toHaveBeenCalledWith({ groupId: "group" }, { ttl: ZERO_QUERY_TTL });
  act(() => sync.listener?.({ groupId: "foreign", revision: 99 }, "complete"));
  expect(view.invalidate).not.toHaveBeenCalled();
  act(() => sync.listener?.({ groupId: "group", revision: 1 }, "complete"));
  expect(view.invalidate).toHaveBeenCalledExactlyOnceWith({ queryKey: humanReviewKeys.group("reviewer", "group") });
  act(() => sync.listener?.({ groupId: "group", revision: 1 }, "complete"));
  expect(view.invalidate).toHaveBeenCalledTimes(1);
  act(() => sync.listener?.({ groupId: "group", revision: 2 }, "complete"));
  expect(view.invalidate).toHaveBeenCalledTimes(2);
});

it("treats a group with no event row as no events, not as lost access", () => {
  const view = setup();
  const cached = humanReviewKeys.task("reviewer", "group", "task");
  view.client.setQueryData(cached, "kept");
  act(() => sync.listener?.(undefined, "complete"));
  expect(view.invalidate).not.toHaveBeenCalled();
  expect(view.client.getQueryData(cached)).toBe("kept");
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
