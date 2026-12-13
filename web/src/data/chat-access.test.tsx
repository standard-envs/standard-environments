import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import { DatasetRequestError } from "@/data/dataset-client";
import * as qaApi from "@/data/task-qa-client";
import { useChatAccess } from "./chat-access";
import { createQueryClient } from "@/lib/query-client";

vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({ identity: { userId: "dev-contributor", role: "contributor" } }),
}));

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

/** A fresh query cache for one hook render. */
function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>{children}</QueryClientProvider>;
}

it.each([
  [null, { known: true, shown: true, needsPick: false, closed: false, failed: false, keptOut: false }],
  ["not_picked", { known: true, shown: true, needsPick: true, closed: false, failed: false, keptOut: false }],
  ["not_set_up", { known: true, shown: true, needsPick: false, closed: false, failed: false, keptOut: false }],
  ["admins_only", { known: true, shown: false, needsPick: false, closed: false, failed: false, keptOut: true }],
  ["off", { known: true, shown: false, needsPick: false, closed: false, failed: false, keptOut: true }],
] as const)("reads a chat plugin's launch refusal %s as its access", async (refusal, access) => {
  const options = vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "benchmark-builder", version: "0.2.0", targets: [], refusal });
  vi.spyOn(qaApi, "hasSavedConversations").mockResolvedValue(false);

  const { result } = renderHook(() => useChatAccess("benchmark-builder"), { wrapper });

  expect(result.current).toEqual({ known: false, shown: false, needsPick: false, closed: false, failed: false, keptOut: false });
  await waitFor(() => expect(result.current).toEqual(access));
  expect(options).toHaveBeenCalledWith(expect.anything(), "benchmark-builder", true);
});

it("says the answer failed instead of staying unknown", async () => {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockRejectedValue(new Error("503"));

  const { result } = renderHook(() => useChatAccess("benchmark-builder"), { wrapper });

  await waitFor(() => expect(result.current).toEqual({ known: false, shown: false, needsPick: false, closed: false, failed: true, keptOut: false }));
});

it("reads a plugin this deployment does not ship (404) as a known answer that hides the entry point", async () => {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockRejectedValue(new DatasetRequestError("unknown_plugin", 404));

  const { result } = renderHook(() => useChatAccess("trace-to-skill"), { wrapper });

  await waitFor(() => expect(result.current).toEqual({ known: true, shown: false, needsPick: false, closed: false, failed: false, keptOut: false }));
});

it("hides previously shown access when a refetch finds the plugin absent, without retrying", async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(new Response(JSON.stringify({ plugin: "trace-to-skill", version: "0.2.0", targets: [], refusal: null }), { status: 200 }))
    .mockResolvedValue(new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", fetch);
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retryDelay: 0 } });
  const { result } = renderHook(() => useChatAccess("trace-to-skill"), {
    wrapper: ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });

  await waitFor(() => expect(result.current.shown).toBe(true));
  await act(async () => { await client.refetchQueries({ queryKey: ["analyses", "launch-options"] }); });
  await waitFor(() => expect(result.current).toEqual({ known: true, shown: false, needsPick: false, closed: false, failed: false, keptOut: false }));
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch.mock.calls[1][0]).toBe("/api/ge/analyses/launch-options?plugin=trace-to-skill&empty_if_absent=true");
});

it("keeps a caller the switch shuts out in, closed, while they have conversations to read", async () => {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "task-qa", version: "0.2.0", targets: [], refusal: "admins_only" });
  const saved = vi.spyOn(qaApi, "hasSavedConversations").mockResolvedValue(true);

  const { result } = renderHook(() => useChatAccess("task-qa", "bench-1"), { wrapper });

  await waitFor(() => expect(result.current).toEqual({ known: true, shown: true, needsPick: false, closed: true, failed: false, keptOut: true }));
  expect(saved).toHaveBeenCalledWith(expect.anything(), "task-qa", "bench-1");
});

it("asks about saved conversations only of a caller the switch shuts out", async () => {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "task-qa", version: "0.2.0", targets: [], refusal: "not_picked" });
  const saved = vi.spyOn(qaApi, "hasSavedConversations").mockResolvedValue(true);

  const { result } = renderHook(() => useChatAccess("task-qa"), { wrapper });

  await waitFor(() => expect(result.current.known).toBe(true));
  expect(saved).not.toHaveBeenCalled();
});

it("says the check failed when a shut-out caller's saved conversations cannot be read", async () => {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "task-qa", version: "0.2.0", targets: [], refusal: "off" });
  vi.spyOn(qaApi, "hasSavedConversations").mockRejectedValue(new Error("503"));

  const { result } = renderHook(() => useChatAccess("task-qa"), { wrapper });

  await waitFor(() => expect(result.current).toEqual({ known: false, shown: false, needsPick: false, closed: false, failed: true, keptOut: true }));
});
