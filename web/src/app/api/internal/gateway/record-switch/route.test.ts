// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
import { POST } from "./route";

// What `infra/litellm/callbacks/ge_callbacks.py` `ask_api_for_switch` sends.
const body = JSON.stringify({ user_id: "user-a" });
const url = "https://app.example/api/internal/gateway/record-switch";
afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

it("forwards the body and the hook token, with no cookie, to the API's record-switch route", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const fetch = vi.fn(async () => new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", fetch);
  const response = await POST(new Request(url, { method: "POST", headers: { "x-ge-gateway-token": "hook-token", Cookie: "wos-session=secret", "Content-Type": "application/json" }, body }));
  expect(response.status).toBe(204);
  const [target, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
  expect(target).toBe("http://127.0.0.1:8001/internal/gateway/record-switch");
  expect(init.headers).toStrictEqual({ "x-ge-gateway-token": "hook-token", "Content-Type": "application/json" });
  expect(Buffer.from(init.body as Uint8Array).toString()).toBe(body);
});

it.each([401, 503])("answers the callback with the API's own %i, which leaves the call unrecorded", async (status) => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  vi.stubGlobal("fetch", vi.fn(async () => new Response("detail", { status })));
  const response = await POST(new Request(url, { method: "POST", body }));
  expect(response.status).toBe(status);
});
