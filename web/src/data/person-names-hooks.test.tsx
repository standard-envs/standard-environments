import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { ZeroReadProvider } from "@/lib/zero-reads";
import { resetSync, sync } from "@/lib/zero-reads.test-support";
import { fallbacks, visitFresh } from "@/test/beacons";

import * as client from "./person-names-client";
import { usePersonNames } from "./person-names-hooks";

vi.mock("@/lib/identity", async () => (await import("@/lib/zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", async () => (await import("@/lib/zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async () => (await import("@/lib/zero-reads.test-support")).queriesModule);
vi.mock("@rocicorp/zero", async () => (await import("@/lib/zero-reads.test-support")).zeroModule);

afterEach(() => { vi.restoreAllMocks(); resetSync(); });

/** A fresh query client around each hook render. */
function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>;
}

/** A fresh query client and the real replica provider over the fake replica. */
function replicaWrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient()}><ZeroReadProvider>{children}</ZeroReadProvider></QueryClientProvider>;
}

/** Give the app a sync URL and a token to connect the fake replica with. */
function stubReplica() {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt" })));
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

/** With a connected replica the names are its rows: a rename arrives on the open view and REST is never asked. */
it("reads names from a connected replica and follows a rename, with no names request", async () => {
  stubReplica();
  const rest = vi.spyOn(client, "fetchPersonNames");
  const { result, rerender } = renderHook(({ ids }) => usePersonNames(ids), { wrapper: replicaWrapper, initialProps: { ids: [] as string[] } });
  await waitFor(() => expect(sync.options).toHaveLength(1));
  expect(sync.queries).toHaveLength(0);

  rerender({ ids: ["b", "a", "a", "gone"] });
  expect(result.current.isSuccess).toBe(false);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ userIds: ["a", "b", "gone"] });
  const unnamed = { userId: "b", displayName: null, role: "lab" };
  act(() => sync.listeners[0]([{ userId: "a", displayName: "Alice", role: "contributor" }, unnamed], "complete"));
  expect(result.current.isSuccess).toBe(true);
  expect(result.current.data).toEqual(new Map([["a", { name: "Alice", role: "contributor" }], ["b", { name: null, role: "lab" }]]));

  act(() => sync.listeners[0]([{ userId: "a", displayName: "Alicia", role: "admin" }, unnamed], "complete"));
  expect(result.current.data?.get("a")).toEqual({ name: "Alicia", role: "admin" });
  expect(rest).not.toHaveBeenCalled();
});

/** A growing id set keeps the replica's names shown, unsettled, until the new set's own complete answer. */
it("keeps the replica's names while a new set of ids waits on it", async () => {
  stubReplica();
  const rest = vi.spyOn(client, "fetchPersonNames");
  const { result, rerender } = renderHook(({ ids }) => usePersonNames(ids), { wrapper: replicaWrapper, initialProps: { ids: ["a"] } });
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([{ userId: "a", displayName: "Alice", role: "contributor" }], "complete"));

  rerender({ ids: ["a", "b"] });
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(result.current.data?.get("a")?.name).toBe("Alice");
  expect(result.current.isSuccess).toBe(false);

  act(() => sync.listeners[1]([{ userId: "a", displayName: "Alice", role: "contributor" }, { userId: "b", displayName: "Bob", role: "contributor" }], "complete"));
  expect(result.current.isSuccess).toBe(true);
  expect(result.current.data?.get("b")?.name).toBe("Bob");
  expect(rest).not.toHaveBeenCalled();
});

/** A replica that will not answer sends the read to REST, and the fallback is logged once with its reason. */
it("reads names over REST and logs why when the replica will not answer", async () => {
  visitFresh("/runs");
  stubReplica();
  sync.connection = "disconnected";
  const rest = vi.spyOn(client, "fetchPersonNames").mockResolvedValue(named(["a", "Alice"]));
  const { result } = renderHook(() => usePersonNames(["a"]), { wrapper: replicaWrapper });

  await waitFor(() => expect(result.current.data?.get("a")?.name).toBe("Alice"));
  expect(result.current.isSuccess).toBe(true);
  expect(rest).toHaveBeenCalledTimes(1);
  expect(fallbacks()).toEqual(["people.names: not-answering"]);
});
