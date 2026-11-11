// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
import { POST } from "./route";

// What `infra/litellm/callbacks/ge_callbacks.py` `ask_api_to_hold` sends.
const body = JSON.stringify({ user_id: "user-a", name: "anthro_4" });
const url = "https://app.example/api/internal/gateway/saved-keys";
afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

it("forwards the body and the hook token, with no cookie or authorization, and returns the upstream status", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const fetch = vi.fn(async () => new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", fetch);
  const response = await POST(new Request(url, { method: "POST", headers: { "x-ge-gateway-token": "hook-token", Cookie: "wos-session=secret", Authorization: "Bearer a.b.c", "Content-Type": "application/json" }, body }));
  expect(response.status).toBe(204);
  const [target, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
  expect(target).toBe("http://127.0.0.1:8001/internal/gateway/saved-keys");
  expect(init).toMatchObject({ method: "POST", redirect: "error" });
  expect(init.headers).toStrictEqual({ "x-ge-gateway-token": "hook-token", "Content-Type": "application/json" });
  expect(Buffer.from(init.body as Uint8Array).toString()).toBe(body);
});

it.each([401, 404, 503])("answers the hook with the API's own %i, which it turns into a refusal or a retry", async (status) => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  vi.stubGlobal("fetch", vi.fn(async () => new Response("detail", { status })));
  const response = await POST(new Request(url, { method: "POST", body }));
  expect(response.status).toBe(status);
  expect(await response.text()).toBe("");
});

it("answers 503 when the API cannot be reached, so the call says try again", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  vi.stubGlobal("fetch", vi.fn(async () => { throw new Error("connection refused"); }));
  const response = await POST(new Request(url, { method: "POST", body }));
  expect(response.status).toBe(503);
});
