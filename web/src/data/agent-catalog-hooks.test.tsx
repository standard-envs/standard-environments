import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { ZERO_PENDING } from "@/lib/zero-connection";
import * as api from "./agent-catalog-client";
import { useAgentCatalog } from "./agent-catalog-hooks";

const replica = vi.hoisted(() => ({ answer: undefined as unknown }));
vi.mock("@/lib/zero-reads", () => ({
  useZeroHarnessCatalog: () => replica.answer,
  isZeroRevoked: (value: unknown) => typeof value === "object" && value !== null && "zeroReadRevokedAt" in value,
}));

const item = {
  id: "claude-code", name: "Claude Code", origin: "harbor_native", status: "discovered",
  original_unavailable: "Original is not available", adapter_unavailable: null,
};
const fixture = { schema_version: 1, items: [item] };
const cached = { schemaVersion: 1 as const, items: [] };

/** Give the hook a real query cache without timers or retry traffic. */
function clientWithCache() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["agent-catalog", "alice"], cached);
  /** Provide the test-owned query client. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }
  return { client, Wrapper };
}

afterEach(() => { cleanup(); vi.restoreAllMocks(); replica.answer = undefined; });

it("shows the complete live catalog and updates it without a REST call", () => {
  replica.answer = { id: "deployment", catalog: fixture };
  const fetch = vi.spyOn(api, "fetchAgentCatalog").mockResolvedValue(cached);
  const { client, Wrapper } = clientWithCache();
  client.setQueryData(["agent-catalog", "alice"], cached, { updatedAt: 1 });
  const hook = renderHook(() => useAgentCatalog("alice"), { wrapper: Wrapper });
  expect(hook.result.current.data?.items[0]).toMatchObject({ id: "claude-code", originalUnavailable: "Original is not available", adapterUnavailable: null });
  expect(hook.result.current.isPending).toBe(false);
  expect(fetch).not.toHaveBeenCalled();
  replica.answer = { id: "deployment", catalog: { ...fixture, items: [{ ...item, name: "Changed name" }] } };
  hook.rerender();
  expect(hook.result.current.data?.items[0]?.name).toBe("Changed name");
  expect(fetch).not.toHaveBeenCalled();
});

it.each([ZERO_PENDING, { zeroReadRevokedAt: 1 }])("masks cached REST while Zero waits or refuses: %s", async (answer) => {
  replica.answer = answer;
  const fetch = vi.spyOn(api, "fetchAgentCatalog").mockResolvedValue(cached);
  const { client, Wrapper } = clientWithCache();
  client.setQueryData(["agent-catalog", "alice"], cached, { updatedAt: 1 });
  const { result } = renderHook(() => useAgentCatalog("alice"), { wrapper: Wrapper });
  await result.current.refetch();
  expect(result.current.data).toBeUndefined();
  expect(fetch).not.toHaveBeenCalled();
  expect(result.current.isPending).toBe(answer === ZERO_PENDING);
  expect(result.current.canRetry).toBe(false);
});

it.each([undefined, { id: "deployment", catalog: { schema_version: 2, items: [] } }])("falls back only for an absent or unreadable replica: %s", async (answer) => {
  replica.answer = answer;
  const value = { schemaVersion: 1 as const, items: [] };
  const fetch = vi.spyOn(api, "fetchAgentCatalog").mockResolvedValue(value);
  const { client, Wrapper } = clientWithCache();
  client.removeQueries();
  const { result } = renderHook(() => useAgentCatalog("alice"), { wrapper: Wrapper });
  await waitFor(() => expect(result.current.data).toEqual(value));
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(result.current.canRetry).toBe(true);
});

it("never shows an unavailable catalog from a stale REST answer", async () => {
  replica.answer = undefined;
  const fetch = vi.spyOn(api, "fetchAgentCatalog").mockRejectedValue(Object.assign(new Error("Catalog unavailable"), { status: 503 }));
  const { client, Wrapper } = clientWithCache();
  client.setQueryData(["agent-catalog", "alice"], cached, { updatedAt: 1 });
  const { result } = renderHook(() => useAgentCatalog("alice"), { wrapper: Wrapper });
  await waitFor(() => expect(result.current.isError).toBe(true));
  expect(result.current.error?.message).toBe("Catalog unavailable");
  expect(result.current.data).toBeUndefined();
  expect(fetch).toHaveBeenCalledTimes(1);
});


it("does not expose cached rows or fetch for a disabled catalog", () => {
  replica.answer = { id: "deployment", catalog: fixture };
  const fetch = vi.spyOn(api, "fetchAgentCatalog").mockResolvedValue(cached);
  const { Wrapper } = clientWithCache();
  const { result } = renderHook(() => useAgentCatalog("alice", false), { wrapper: Wrapper });
  expect(result.current.data).toBeUndefined();
  expect(fetch).not.toHaveBeenCalled();
});
