import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import * as runGroupsApi from "@/data/run-groups-client";

import { useRunAgain } from "./use-run-again";

afterEach(() => vi.restoreAllMocks());

/** The hook under a fresh query client, with the keys each rerun was sent under. */
function mount() {
  const client = new QueryClient();
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(() => useRunAgain(() => Promise.resolve()), { wrapper });
}

it("keeps a group's key across a failed click, even after another group is run again", async () => {
  const rerun = vi
    .spyOn(runGroupsApi, "rerunRunGroup")
    .mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValue({} as runGroupsApi.RunGroup);
  const { result } = mount();

  await act(() => result.current.mutateAsync("a").catch(() => undefined));
  await act(() => result.current.mutateAsync("b"));
  await act(() => result.current.mutateAsync("a"));
  await act(() => result.current.mutateAsync("a"));

  const keys = rerun.mock.calls.map(([groupId, key]) => `${groupId} ${key}`);
  // The retry of a repeats its key; once it lands, the next click is a new run.
  expect(keys[2]).toBe(keys[0]);
  expect(keys[3]).not.toBe(keys[0]);
  expect(keys[1]).toMatch(/^b rerun:b:/);
});
