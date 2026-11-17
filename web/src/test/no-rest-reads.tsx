import { render, waitFor } from "@testing-library/react";
import type { ReactElement } from "react";
import { expect, vi } from "vitest";

/** Render *ui* with `fetch` spied, wait until *settled* stops throwing, and fail if any GET to `/api/ge` went out. */
export async function expectNoRestReads(ui: ReactElement, settled: () => void | Promise<void>): Promise<void> {
  const reads: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(typeof input === "string" || input instanceof URL ? input : input.url, window.location.href);
    const method = init?.method ?? (input instanceof Request ? input.method : "GET");
    if (method.toUpperCase() === "GET" && url.pathname.startsWith("/api/ge")) reads.push(url.pathname);
    return new Response("{}", { status: 200, headers: { "content-type": "application/json" } });
  }));
  try {
    render(ui);
    await waitFor(settled);
  } finally {
    vi.unstubAllGlobals();
  }
  expect(reads, "GET reads to /api/ge").toEqual([]);
}
