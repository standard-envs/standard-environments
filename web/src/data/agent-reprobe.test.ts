import { afterEach, expect, it, vi } from "vitest";

import { reprobeAgentEndpoints } from "./client";

afterEach(/** Restore the browser fetch after each test. */ () => vi.unstubAllGlobals());

// Review finding (PR #3475): each test title documents its callback, as in the Zero handler tests.
it("posts the viewer-wide reprobe request", async () => {
  const fetcher = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", fetcher);
  await reprobeAgentEndpoints();
  expect(new URL(String(fetcher.mock.calls[0]?.[0]), "http://localhost").pathname).toBe("/api/ge/agents/reprobe");
  expect(fetcher.mock.calls[0]?.[1]).toEqual({ method: "POST" });
});

it("rejects a failed reprobe response so the caller can retry", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status: 503 })));
  await expect(reprobeAgentEndpoints()).rejects.toThrow("Endpoint re-probe failed (503).");
});
