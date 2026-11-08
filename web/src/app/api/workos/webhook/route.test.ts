// @vitest-environment node
import { readFileSync } from "node:fs";
import { afterEach, expect, it, vi } from "vitest";
import { MAX_BODY_BYTES } from "@/lib/request-limits";
import { POST } from "./route";

// The real Staging delivery (services/api/tests/fixtures/workos_webhooks/README.md): header format and bytes.
const fixtures = "../../../../../../services/api/tests/fixtures/workos_webhooks/";
const body = readFileSync(new URL(`${fixtures}user_deleted.json`, import.meta.url));
const signature = readFileSync(new URL(`${fixtures}user_deleted.sig`, import.meta.url), "utf8").trim();
const url = "https://app.example/api/workos/webhook";
afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

it("forwards the raw bytes and the signature, with no cookie or authorization, and returns the upstream status", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const fetch = vi.fn(async () => new Response("{\"detail\":\"ignored\"}", { status: 200 }));
  vi.stubGlobal("fetch", fetch);
  const response = await POST(new Request(url, { method: "POST", headers: { "Workos-Signature": signature, Cookie: "wos-session=secret", Authorization: "Bearer a.b.c", "Content-Type": "application/json" }, body }));
  expect(response.status).toBe(200);
  expect(await response.text()).toBe("");
  expect(fetch).toHaveBeenCalledTimes(1);
  const [target, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
  expect(target).toBe("http://127.0.0.1:8001/workos/webhook");
  expect(init).toMatchObject({ method: "POST", redirect: "error" });
  expect(init.headers).toStrictEqual({ "WorkOS-Signature": signature, "Content-Type": "application/json" });
  expect(init.signal).toBeInstanceOf(AbortSignal);
  expect(Buffer.from(init.body as Uint8Array).equals(body)).toBe(true);
});

it.each([401, 404])("answers WorkOS with the API's own %i, so a bad signature or an unset secret reads as one", async (status) => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  vi.stubGlobal("fetch", vi.fn(async () => new Response("detail", { status })));
  const response = await POST(new Request(url, { method: "POST", body }));
  expect(response.status).toBe(status);
  expect(await response.text()).toBe("");
});

it("refuses a body over the shared limit before the API sees any of it", async () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const declared = new Request(url, { method: "POST", headers: { "Content-Length": String(MAX_BODY_BYTES + 1) }, body: "{}" });
  expect((await POST(declared)).status).toBe(413);
  const streamed = new Request(url, { method: "POST", body: "x".repeat(MAX_BODY_BYTES + 1) });
  expect((await POST(streamed)).status).toBe(413);
  expect(fetch).not.toHaveBeenCalled();
});

it("releases the upstream body it does not forward, so an error answer frees its connection", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const cancel = vi.fn();
  const upstream = new ReadableStream({ start(controller) { controller.enqueue(new TextEncoder().encode("detail")); }, cancel });
  vi.stubGlobal("fetch", vi.fn(async () => new Response(upstream, { status: 401 })));
  const response = await POST(new Request(url, { method: "POST", headers: { "Workos-Signature": signature }, body }));
  expect(response.status).toBe(401);
  expect(cancel).toHaveBeenCalledTimes(1);
});

it("answers 503 when the API cannot be reached, so WorkOS retries the delivery", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  vi.stubGlobal("fetch", vi.fn(async () => { throw new Error("connection refused"); }));
  const response = await POST(new Request(url, { method: "POST", headers: { "Workos-Signature": signature }, body }));
  expect(response.status).toBe(503);
  expect(await response.text()).toBe("");
});
