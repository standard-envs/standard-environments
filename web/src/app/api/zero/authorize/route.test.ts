// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
import { POST } from "./route";

const token = "Bearer header.payload.signature";
const resources = [{ kind: "task", id: "00000000-0000-4000-8000-000000000001" }];
afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

it("forwards only the scoped bearer and resource IDs without a WorkOS session", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const fetch = vi.fn(async () => Response.json({ user_id: "alice", allowed: resources, epoch: 1 }));
  vi.stubGlobal("fetch", fetch);
  const response = await POST(new Request("https://app.example/api/zero/authorize", { method: "POST", headers: { Authorization: token, Cookie: "wos-session=secret", "X-GE-Role": "admin" }, body: JSON.stringify({ resources }) }));
  expect(response.status).toBe(200);
  expect(response.headers.get("cache-control")).toBe("no-store");
  expect(fetch).toHaveBeenCalledWith("http://127.0.0.1:8001/sync/authorize", expect.objectContaining({ method: "POST", headers: { Authorization: token, "Content-Type": "application/json" }, body: JSON.stringify({ resources }) }));
});

it("rejects unauthenticated requests and bounds bytes and resource counts before forwarding", async () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  expect((await POST(new Request("https://app.example/api/zero/authorize", { method: "POST", body: "{}" }))).status).toBe(401);
  for (const [body, status] of [[JSON.stringify({ resources: Array(101).fill(resources[0]) }), 400], ["x".repeat(262145), 413]] as const) {
    expect((await POST(new Request("https://app.example/api/zero/authorize", { method: "POST", headers: { Authorization: token }, body }))).status).toBe(status);
  }
  expect(fetch).not.toHaveBeenCalled();
});
