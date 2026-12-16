import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";
import type { ZeroGatewayCallDeletion } from "@/lib/zero-reads";
import { useGatewayCallDeletion, useRequestGatewayCallDeletion } from "./api-keys-hooks";

const replica = vi.hoisted(() => ({ rows: undefined as ReturnType<typeof import("@/lib/zero-reads").useZeroGatewayCallDeletion>, revokedAt: undefined as number | undefined }));
vi.mock("@/lib/zero-reads", async (original) => ({
  ...await original<typeof import("@/lib/zero-reads")>(),
  useZeroGatewayCallDeletion: () => replica.rows,
  useZeroReadRevokedAt: () => replica.revokedAt,
}));

/** A separate browser tab's cache. */
function wrapper(client = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  /** Mount the hooks with their tab's cache. */
  function Tab({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }
  return Tab;
}

/** The request status returned by either REST endpoint. */
function status(generation: number | null, pending = false) {
  return { requested: generation !== null, pending, generation };
}

/** A complete owner row from the replica. */
function row(generation: number, pending: boolean, userId = "alice"): ZeroGatewayCallDeletion[] {
  return [{ userId, generation, pending }];
}

/** Use the actual read and mutation together, as the page does. */
function useDeletion(userId = "alice") {
  return { read: useGatewayCallDeletion(userId), write: useRequestGatewayCallDeletion(userId) };
}

beforeEach(() => { replica.rows = []; replica.revokedAt = undefined; });
afterEach(() => { vi.unstubAllGlobals(); });

it("keeps a worker completion that arrives before the POST response", async () => {
  let release!: (response: Response) => void;
  const fetchMock = vi.fn(() => new Promise<Response>(resolve => { release = resolve; }));
  vi.stubGlobal("fetch", fetchMock);
  const hook = renderHook(() => useDeletion(), { wrapper: wrapper() });
  expect(hook.result.current.read.data).toEqual(status(null));
  act(() => hook.result.current.write.mutate());
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
  replica.rows = row(8, false);
  hook.rerender();
  expect(hook.result.current.read.data).toEqual(status(8));
  await act(async () => release(Response.json(status(7, true))));
  await waitFor(() => expect(hook.result.current.write.isSuccess).toBe(true));
  expect(hook.result.current.read.data).toEqual(status(8));
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("holds a POST generation over an older replica, then follows settlement and a late requeue", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json(status(0, true))));
  const hook = renderHook(() => useDeletion(), { wrapper: wrapper() });
  act(() => hook.result.current.write.mutate());
  await waitFor(() => expect(hook.result.current.read.data).toEqual(status(0, true)));
  replica.rows = row(1, false);
  hook.rerender();
  expect(hook.result.current.read.data).toEqual(status(1));
  replica.rows = row(2, true);
  hook.rerender();
  expect(hook.result.current.read.data).toEqual(status(2, true));
  replica.rows = row(1, false);
  hook.rerender();
  expect(hook.result.current.read.data).toEqual(status(2, true));
});

it("converges two tabs' reverse-order responses on the newest generation", async () => {
  const releases: Array<(value: Response) => void> = [];
  const fetchMock = vi.fn(() => new Promise<Response>(resolve => { releases.push(resolve); }));
  vi.stubGlobal("fetch", fetchMock);
  const first = renderHook(() => useDeletion(), { wrapper: wrapper() });
  const second = renderHook(() => useDeletion(), { wrapper: wrapper() });
  act(() => first.result.current.write.mutate());
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
  act(() => second.result.current.write.mutate());
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  await act(async () => releases[1](Response.json(status(1, true))));
  replica.rows = row(2, false);
  first.rerender();
  second.rerender();
  await act(async () => releases[0](Response.json(status(0, true))));
  await waitFor(() => expect(first.result.current.write.isSuccess).toBe(true));
  expect(first.result.current.read.data).toEqual(status(2));
  expect(second.result.current.read.data).toEqual(status(2));
});

it("does not show another owner's row or a stale POST after switching account", async () => {
  let release!: (value: Response) => void;
  const oldRequest = new Promise<Response>(resolve => { release = resolve; });
  const fetchMock = vi.fn((_url, init?: RequestInit) => init?.method === "POST" ? oldRequest : Promise.resolve(Response.json(status(null))));
  vi.stubGlobal("fetch", fetchMock);
  replica.rows = row(5, false);
  const hook = renderHook(({ owner }) => useDeletion(owner), { wrapper: wrapper(), initialProps: { owner: "alice" } });
  act(() => hook.result.current.write.mutate());
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
  hook.rerender({ owner: "bob" });
  expect(hook.result.current.read.data?.generation).not.toBe(5);
  replica.rows = row(0, true, "bob");
  hook.rerender({ owner: "bob" });
  await act(async () => release(Response.json(status(6, true))));
  await waitFor(() => expect(hook.result.current.write.isSuccess).toBe(true));
  expect(hook.result.current.read.data).toEqual(status(0, true));
});

it("re-reads an unavailable replica's status only on live events and keeps a newer replica over a late GET", async () => {
  installFakeEventSource();
  replica.rows = undefined;
  let current = status(0, true);
  const fetchMock = vi.fn(async () => Response.json(current));
  vi.stubGlobal("fetch", fetchMock);
  const { Wrapper } = liveWrapper();
  const hook = renderHook(() => useDeletion(), { wrapper: Wrapper });
  await waitFor(() => expect(hook.result.current.read.data).toEqual(status(0, true)));
  await waitFor(() => expect(streamSubjects()).toEqual(["gateway_call_deletion:alice"]));
  act(() => markReady());
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  current = status(1);
  act(() => emitChange(["gateway_call_deletion:alice"]));
  await waitFor(() => expect(hook.result.current.read.data).toEqual(status(1)));
  expect(fetchMock).toHaveBeenCalledTimes(3);
  replica.rows = row(2, true);
  hook.rerender();
  expect(hook.result.current.read.data).toEqual(status(2, true));
  replica.rows = undefined;
  hook.rerender();
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(4));
  expect(hook.result.current.read.data).toEqual(status(2, true));
});


it("masks the held status after revocation and does not restore it from a late POST", async () => {
  let release!: (value: Response) => void;
  const oldRequest = new Promise<Response>(resolve => { release = resolve; });
  const fetchMock = vi.fn((_url, init?: RequestInit) => init?.method === "POST" ? oldRequest : Promise.resolve(Response.json({ detail: "Not authorized" }, { status: 403 })));
  vi.stubGlobal("fetch", fetchMock);
  replica.rows = row(5, false);
  const hook = renderHook(() => useDeletion(), { wrapper: wrapper() });
  act(() => hook.result.current.write.mutate());
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
  replica.revokedAt = Date.now();
  replica.rows = { zeroReadRevokedAt: replica.revokedAt };
  hook.rerender();
  expect(hook.result.current.read.data).toBeUndefined();
  await waitFor(() => expect(hook.result.current.read.isError).toBe(true));
  await act(async () => release(Response.json(status(6, true))));
  await waitFor(() => expect(hook.result.current.write.isSuccess).toBe(true));
  expect(hook.result.current.read.data).toBeUndefined();
});

it("confirms REST access when the replica recovers before the revocation reset completes", async () => {
  let release!: (value: Response) => void;
  const fetchMock = vi.fn(() => new Promise<Response>(resolve => { release = resolve; }));
  vi.stubGlobal("fetch", fetchMock);
  replica.rows = row(5, true);
  const hook = renderHook(() => useDeletion(), { wrapper: wrapper() });
  expect(hook.result.current.read.data).toEqual(status(5, true));
  expect(fetchMock).not.toHaveBeenCalled();

  replica.revokedAt = Date.now();
  replica.rows = row(6, false);
  hook.rerender();
  expect(hook.result.current.read.data).toBeUndefined();
  expect(hook.result.current.read.isLoading).toBe(true);
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
  expect(hook.result.current.read.data).toBeUndefined();

  await act(async () => release(Response.json(status(6))));
  await waitFor(() => expect(hook.result.current.read.data).toEqual(status(6)));
  expect(hook.result.current.read.isLoading).toBe(false);
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("keeps REST recovery enabled and blocks mutation cache writes after a 403 query is removed from cache", async () => {
  installFakeEventSource();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const responses: Array<(value: Response) => void> = [];
  const fetchMock = vi.fn((_url, init?: RequestInit) => {
    if (init?.method === "POST") return Promise.resolve(Response.json(status(9, true)));
    return new Promise<Response>((resolve) => { responses.push(resolve); });
  });
  vi.stubGlobal("fetch", fetchMock);
  replica.rows = undefined;

  const { Wrapper } = liveWrapper(client);
  const first = renderHook(() => useDeletion(), { wrapper: Wrapper });
  try {
    await waitFor(() => expect(responses).toHaveLength(1));
    await act(async () => responses[0]!(Response.json({ detail: "Forbidden" }, { status: 403 })));
    await waitFor(() => expect(first.result.current.read.isError).toBe(true));
    first.unmount();

    // Remove the refused query (as GC or a reset does), then remount with a live Zero row and no provider revocation.
    client.removeQueries({ queryKey: ["gateway-call-deletion", "alice"] });
    replica.rows = row(5, false);

    const second = renderHook(() => useDeletion(), { wrapper: Wrapper });
    try {
      expect(second.result.current.read.data).toBeUndefined();
      // A POST mutation must not write to the refused key even after the cached Query object was removed.
      act(() => second.result.current.write.mutate());
      await waitFor(() => expect(second.result.current.write.isSuccess).toBe(true));
      expect(client.getQueryData(["gateway-call-deletion", "alice"])).toBeUndefined();

      // REST recovery must stay enabled so a fresh 200 lifts the persistent refusal.
      await waitFor(() => expect(responses).toHaveLength(2));
      await act(async () => responses[1]!(Response.json(status(5, false))));
      await waitFor(() => expect(second.result.current.read.data).toEqual(status(5, false)));
    } finally {
      second.unmount();
    }
  } finally {
    client.clear();
  }
});
