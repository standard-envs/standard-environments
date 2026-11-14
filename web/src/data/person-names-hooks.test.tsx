import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import * as client from "./person-names-client";
import { usePersonNames } from "./person-names-hooks";

afterEach(() => vi.restoreAllMocks());

/** A fresh query client around each hook render. */
function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>;
}

/** The map `fetchPersonNames` returns for the given names. */
function named(...entries: [string, string][]) {
  return new Map(entries.map(([id, name]) => [id, { name, role: "contributor" as const }]));
}

/** Names already shown stay while a larger id set loads, and the hook is not settled until it arrives. */
it("keeps the names it has while a new set of ids loads", async () => {
  let release: (names: ReturnType<typeof named>) => void = () => undefined;
  const spy = vi
    .spyOn(client, "fetchPersonNames")
    .mockResolvedValueOnce(named(["a", "Alice"]))
    .mockImplementationOnce(() => new Promise((resolve) => { release = resolve; }));
  const { result, rerender } = renderHook(({ ids }) => usePersonNames(ids), {
    wrapper,
    initialProps: { ids: ["a"] },
  });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));

  rerender({ ids: ["a", "b"] });
  await waitFor(() => expect(spy).toHaveBeenCalledTimes(2));

  expect(result.current.data?.get("a")?.name).toBe("Alice");
  expect(result.current.isSuccess).toBe(false);

  await act(async () => release(named(["a", "Alice"], ["b", "Bob"])));
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  expect(result.current.data?.get("b")?.name).toBe("Bob");
});
