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

const A = { groupId: "a", comparisonId: null };
const B = { groupId: "b", comparisonId: null };

it("keeps a group's key across a failed click, even after another group is run again", async () => {
  const rerun = vi
    .spyOn(runGroupsApi, "rerunRunGroup")
    .mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValue({} as runGroupsApi.RunGroup);
  const { result } = mount();

  await act(() => result.current.mutateAsync(A).catch(() => undefined));
  await act(() => result.current.mutateAsync(B));
  await act(() => result.current.mutateAsync(A));
  await act(() => result.current.mutateAsync(A));

  const keys = rerun.mock.calls.map(([groupId, key]) => `${groupId} ${key}`);
  // The retry of a repeats its key; once it lands, the next click is a new run.
  expect(keys[2]).toBe(keys[0]);
  expect(keys[3]).not.toBe(keys[0]);
  expect(keys[1]).toMatch(/^b rerun:b:/);
});

it("sends one key for a comparison from any sibling's row until its rerun lands", async () => {
  const rerun = vi
    .spyOn(runGroupsApi, "rerunRunGroup")
    .mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValue({} as runGroupsApi.RunGroup);
  // Each sibling's row has its own hook.
  const first = mount();
  const second = mount();

  await act(() =>
    first.result.current.mutateAsync({ groupId: "s1", comparisonId: "c" }).catch(() => undefined),
  );
  await act(() => second.result.current.mutateAsync({ groupId: "s2", comparisonId: "c" }));

  const [[, firstKey], [group, secondKey]] = rerun.mock.calls;
  expect(group).toBe("s2");
  expect(secondKey).toBe(firstKey);
  expect(firstKey).toMatch(/^rerun:c:/);
});

it("keeps a newer rerun's key when an older request for the same comparison lands late", async () => {
  const settle: Array<{ land: () => void; fail: () => void }> = [];
  const rerun = vi.spyOn(runGroupsApi, "rerunRunGroup").mockImplementation(
    () =>
      new Promise((resolve, reject) => {
        settle.push({
          land: () => resolve({} as runGroupsApi.RunGroup),
          fail: () => reject(new Error("offline")),
        });
      }),
  );
  const first = mount();
  const second = mount();
  const sibling = (groupId: string) => ({ groupId, comparisonId: "late" });

  // Two sibling rows send the same rerun; the first lands and the user starts another.
  const one = first.result.current.mutateAsync(sibling("s1"));
  const two = second.result.current.mutateAsync(sibling("s2"));
  await vi.waitFor(() => expect(settle).toHaveLength(2));
  await act(async () => {
    settle[0].land();
    await one;
  });
  const newer = first.result.current.mutateAsync(sibling("s1")).catch(() => undefined);
  await vi.waitFor(() => expect(settle).toHaveLength(3));
  // The older request lands while the newer one is still out, then the newer one fails.
  await act(async () => {
    settle[1].land();
    await two;
    settle[2].fail();
    await newer;
  });
  const retry = first.result.current.mutateAsync(sibling("s1"));
  await vi.waitFor(() => expect(settle).toHaveLength(4));
  await act(async () => {
    settle[3].land();
    await retry;
  });

  const sent = rerun.mock.calls.map(([, key]) => key);
  expect(sent[1]).toBe(sent[0]);
  expect(sent[2]).not.toBe(sent[0]);
  // The retry repeats the newer rerun's key: the late landing did not clear it.
  expect(sent[3]).toBe(sent[2]);
});
