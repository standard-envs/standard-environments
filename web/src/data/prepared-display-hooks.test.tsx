import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { ReactNode } from "react";

import { usePreparedDisplay } from "./prepared-display-hooks";

const replica = vi.hoisted(() => ({ row: undefined as unknown }));
vi.mock("@/lib/zero-reads", () => ({ useZeroTrialDisplay: () => replica.row }));

afterEach(() => { vi.unstubAllGlobals(); replica.row = undefined; });

it("loads the first chunk page and waits for viewer intent before requesting the next", async () => {
  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (!url.includes("/chunks?")) return Response.json({ state: "ready", revision: "r1", metadata: { schema_version: "ATIF-v1.5", agent: { name: "codex" }, step_count: 20 }, chunk_count: 20, total_bytes: 2000, reason: null });
    const offset = Number(new URL(url, "https://example.test").searchParams.get("offset"));
    return Response.json({ state: "ready", revision: "r1", chunks: Array.from({ length: 8 }, (_, index) => ({ chunk_index: offset + index, step_index: offset + index, part_index: 0, part_count: 1, content: JSON.stringify({ step_id: offset + index + 1, source: "agent", message: `step ${offset + index + 1}` }) })), next_offset: offset + 8 });
  });
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Supply the real query cache while keeping the optional replica off. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(() => usePreparedDisplay("trial", "alice", true), { wrapper: Wrapper });
  await waitFor(() => expect(hook.result.current.loadedSteps).toBe(8));
  expect(fetch).toHaveBeenCalledTimes(2);
  act(() => hook.result.current.loadMore());
  await waitFor(() => expect(hook.result.current.loadedSteps).toBe(16));
  expect(fetch).toHaveBeenCalledTimes(3);
  hook.unmount();
  client.clear();
});

it("hides cached bodies and reauthorizes when a previously visible replica row is revoked", async () => {
  replica.row = { state: "ready", revision: "r1", metadata: { schema_version: "ATIF-v1.5", agent: { name: "codex" }, step_count: 1 }, chunkCount: 1, totalBytes: 100, reason: null };
  const fetch = vi.fn(async (input: RequestInfo | URL) => String(input).includes("/chunks?")
    ? Response.json({ state: "ready", revision: "r1", chunks: [{ chunk_index: 0, step_index: 0, part_index: 0, part_count: 1, content: JSON.stringify({ step_id: 1, source: "agent", message: "private evidence" }) }], next_offset: null })
    : new Response(null, { status: 403 }));
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Keep the same browser cache while the replicated authorization changes. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(() => usePreparedDisplay("trial", "alice", true), { wrapper: Wrapper });
  await waitFor(() => expect(hook.result.current.loadedSteps).toBe(1));
  replica.row = { zeroReadRevokedAt: Date.now() };
  hook.rerender();
  expect(hook.result.current.trajectory).toBeNull();
  await waitFor(() => expect(hook.result.current.error?.message).toContain("403"));
  expect(hook.result.current.loadedSteps).toBe(0);
  expect(client.getQueryCache().findAll({ queryKey: ["prepared-display", "alice", "trial", "agent/trajectory.json", "r1", "chunks"] })).toHaveLength(0);
  hook.unmount();
  client.clear();
});

it("hides a cached trajectory when REST authorization is revoked with sync disabled", async () => {
  let denied = false;
  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    if (denied) return new Response(null, { status: 403 });
    return String(input).includes("/chunks?")
      ? Response.json({ state: "ready", revision: "r1", chunks: [{ chunk_index: 0, step_index: 0, part_index: 0, part_count: 1, content: JSON.stringify({ step_id: 1, source: "agent", message: "private evidence" }) }], next_offset: null })
      : Response.json({ state: "ready", revision: "r1", metadata: { schema_version: "ATIF-v1.5", agent: { name: "codex" }, step_count: 1 }, chunk_count: 1, total_bytes: 100, reason: null });
  });
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Reuse the cached body while rechecking the authoritative REST route. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(() => usePreparedDisplay("trial", "alice", true), { wrapper: Wrapper });
  await waitFor(() => expect(hook.result.current.loadedSteps).toBe(1));
  denied = true;
  await act(async () => { await client.invalidateQueries({ queryKey: ["prepared-display", "alice", "trial", "agent/trajectory.json", "metadata"] }); });
  await waitFor(() => expect(hook.result.current.error?.message).toContain("403"));
  expect(hook.result.current.trajectory).toBeNull();
  hook.unmount();
  client.clear();
});

it.each([200, 403, 404])("reauthorizes an already-enabled REST read after replica invalidation; status=%s", async (status) => {
  const metadata = { state: "ready", revision: "r1", metadata: { schema_version: "ATIF-v1.5", agent: { name: "codex" }, step_count: 1 }, chunk_count: 1, total_bytes: 100, reason: null };
  let revoked = false;
  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    if (String(input).includes("/chunks?")) return Response.json({ state: "ready", revision: "r1", chunks: [{ chunk_index: 0, step_index: 0, part_index: 0, part_count: 1, content: JSON.stringify({ step_id: 1, source: "agent", message: "authorized evidence" }) }], next_offset: null });
    return revoked && status !== 200 ? new Response(null, { status }) : Response.json(metadata);
  });
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Keep REST enabled while the replica invalidates the previously observed authorization. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(() => usePreparedDisplay("trial", "alice", true), { wrapper: Wrapper });
  await waitFor(() => expect(hook.result.current.loadedSteps).toBe(1));
  revoked = true;
  replica.row = { zeroReadRevokedAt: Date.now() };
  hook.rerender();
  expect(hook.result.current.trajectory).toBeNull();
  await waitFor(() => expect(fetch.mock.calls.filter(([url]) => !String(url).includes("/chunks?"))).toHaveLength(2));
  if (status !== 200) {
    await waitFor(() => expect(hook.result.current.error?.message).toContain(status === 404 ? "no longer available" : String(status)));
    expect(hook.result.current.trajectory).toBeNull();
  } else {
    await waitFor(() => expect(hook.result.current.loadedSteps).toBe(1));
    expect(hook.result.current.error).toBeNull();
  }
  expect(hook.result.current.isPending).toBe(false);
  hook.rerender();
  expect(fetch.mock.calls.filter(([url]) => !String(url).includes("/chunks?"))).toHaveLength(2);
  hook.unmount();
  client.clear();
});
