// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
import { closeEventStreamsForShutdown, resetEventStreamShutdownForTest } from "@/lib/api-transport";
import { GET, POST } from "./route";

afterEach(() => {
  resetEventStreamShutdownForTest();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

it("streams only the CLI request to the fixed API route", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const send = vi.fn(async (_url: URL, init: RequestInit) => new Response(init.body, {
    headers: { "content-type": "text/event-stream", "set-cookie": "sensitive" },
  }));
  vi.stubGlobal("fetch", send);
  const response = await POST(new Request("https://app.example/api/cli-proxy/abcd1234-1234-1234-1234-123456789abc/v1/messages?beta=true", {
    method: "POST", headers: {
      "x-ge-gateway-token": "hook", "x-ge-signature": "signature", "x-ge-credential": "credential",
      "x-ge-operation": "messages", "authorization": "Bearer private", "cookie": "private",
    }, body: "event",
  }));
  const [url, init] = send.mock.calls[0];
  expect(init.method).toBe("POST");
  expect(String(url)).toBe("http://127.0.0.1:8001/cli-proxy/abcd1234-1234-1234-1234-123456789abc/v1/messages?beta=true");
  const headers = new Headers(init.headers);
  expect(headers.has("x-ge-signature")).toBe(false);
  expect(headers.has("x-ge-operation")).toBe(false);
  expect(headers.has("x-ge-gateway-token")).toBe(false);
  expect(headers.get("authorization")).toBe("Bearer private");
  expect(headers.has("cookie")).toBe(false);
  expect(response.headers.has("set-cookie")).toBe(false);
  expect(await response.text()).toBe("event");
});

it("asks the API for the model list with GET, and for nothing else", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const send = vi.fn<(url: URL, init: RequestInit) => Promise<Response>>(async () => Response.json({ data: [] }));
  vi.stubGlobal("fetch", send);
  const base = "https://app.example/api/cli-proxy/abcd1234-1234-1234-1234-123456789abc/v1";
  const headers = { "authorization": "Bearer private" };
  const listed = await GET(new Request(`${base}/models?client_version=1.2.3`, { headers }));
  expect(await listed.json()).toEqual({ data: [] });
  const [url, init] = send.mock.calls[0];
  expect(String(url)).toBe("http://127.0.0.1:8001/cli-proxy/abcd1234-1234-1234-1234-123456789abc/v1/models?client_version=1.2.3");
  expect([init.method, init.body]).toEqual(["GET", null]);
  expect(new Headers(init.headers).get("authorization")).toBe("Bearer private");
  expect((await GET(new Request(`${base}/messages`, { headers }))).status).toBe(404);
  expect(send).toHaveBeenCalledOnce();
});

it("errors an open non-SSE cli-proxy response stream on shutdown and cancels upstream", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const beforeListeners = process.listenerCount("SIGTERM");
  const cancel = vi.fn();
  const upstream = new ReadableStream<Uint8Array>({ cancel });
  vi.stubGlobal("fetch", vi.fn(async () => new Response(upstream, { headers: { "content-type": "text/plain" } })));
  const response = await POST(new Request("https://app.example/api/cli-proxy/abcd1234-1234-1234-1234-123456789abc/v1/responses", {
    method: "POST", body: "event",
  }));
  expect(process.listenerCount("SIGTERM")).toBe(beforeListeners + 1);
  closeEventStreamsForShutdown();
  expect(cancel).toHaveBeenCalledOnce();
  await expect(response.body!.getReader().read()).rejects.toThrow();
  expect(process.listenerCount("SIGTERM")).toBe(beforeListeners);
});

it("closes an open SSE cli-proxy response stream on shutdown and cancels upstream", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const beforeListeners = process.listenerCount("SIGTERM");
  const cancel = vi.fn();
  const upstream = new ReadableStream<Uint8Array>({ cancel });
  vi.stubGlobal("fetch", vi.fn(async () => new Response(upstream, { headers: { "content-type": "text/event-stream" } })));
  const response = await POST(new Request("https://app.example/api/cli-proxy/abcd1234-1234-1234-1234-123456789abc/v1/responses", {
    method: "POST", body: "event",
  }));
  expect(process.listenerCount("SIGTERM")).toBe(beforeListeners + 1);
  closeEventStreamsForShutdown();
  expect(cancel).toHaveBeenCalledOnce();
  expect((await response.body!.getReader().read()).done).toBe(true);
  expect(process.listenerCount("SIGTERM")).toBe(beforeListeners);
});
