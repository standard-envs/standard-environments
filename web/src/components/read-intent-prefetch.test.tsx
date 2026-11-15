import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { ReadIntentPrefetch } from "./read-intent-prefetch";

vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: "dev-admin" } }) }));
vi.mock("@/lib/zero-reads", () => ({ useZeroReadClient: () => null, zeroReadQueries: {} }));

const TRIAL = "3806df7b-7112-4f63-b9ae-315e40d8d529";

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); });

it("prefetches a hovered trial's page without its transcript pages", async () => {
  const urls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL) => {
    urls.push(String(url));
    return Response.json({ trial_id: TRIAL, parts: {} });
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><ReadIntentPrefetch /></QueryClientProvider>);
  const link = document.createElement("a");
  link.href = `/trials/${TRIAL}`;
  document.body.appendChild(link);

  link.dispatchEvent(new PointerEvent("pointerover", { bubbles: true }));

  await waitFor(() => expect(urls).toHaveLength(1));
  const read = new URL(urls[0]!, "http://app");
  expect(read.pathname).toMatch(new RegExp(`/trials/${TRIAL}/page$`));
  expect(read.searchParams.get("chunks")).toBe("false");
  client.clear();
});
