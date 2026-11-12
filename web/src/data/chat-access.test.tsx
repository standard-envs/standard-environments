import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import { useChatAccess } from "./chat-access";

vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({ identity: { userId: "dev-contributor", role: "contributor" } }),
}));

afterEach(() => vi.restoreAllMocks());

/** A fresh query cache for one hook render. */
function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>{children}</QueryClientProvider>;
}

it.each([
  [null, { known: true, shown: true, needsPick: false }],
  ["not_picked", { known: true, shown: true, needsPick: true }],
  ["not_set_up", { known: true, shown: true, needsPick: false }],
  ["admins_only", { known: true, shown: false, needsPick: false }],
  ["off", { known: true, shown: false, needsPick: false }],
] as const)("reads a chat plugin's launch refusal %s as its access", async (refusal, access) => {
  const options = vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "benchmark-builder", version: "0.2.0", targets: [], refusal });

  const { result } = renderHook(() => useChatAccess("benchmark-builder"), { wrapper });

  expect(result.current).toEqual({ known: false, shown: false, needsPick: false });
  await waitFor(() => expect(result.current).toEqual(access));
  expect(options).toHaveBeenCalledWith(expect.anything(), "benchmark-builder");
});
