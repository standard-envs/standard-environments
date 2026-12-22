// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
import { closeEventStreamsForShutdown, resetEventStreamShutdownForTest } from "@/lib/api-transport";
import { POST } from "./route";

afterEach(() => {
  resetEventStreamShutdownForTest();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

it("streams native Gemini requests with x-goog-api-key and strips cookies", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const send = vi.fn(async (_url: URL, init: RequestInit) => new Response(init.body, {
    headers: { "content-type": "text/event-stream", "set-cookie": "session=secret" },
  }));
  vi.stubGlobal("fetch", send);
  const response = await POST(new Request(
    "https://app.example/api/cli-proxy/abcd1234-1234-1234-1234-123456789abc/v1beta/models/gemini-3.8-flash:streamGenerateContent?alt=sse",
    {
      method: "POST",
      headers: {
        "x-goog-api-key": "signed-grant",
        "x-ge-signature": "spoof",
        "cookie": "session=secret",
      },
      body: '{"contents":[]}',
    },
  ));
  const [url, init] = send.mock.calls[0];
  expect(String(url)).toBe(
    "http://127.0.0.1:8001/cli-proxy/abcd1234-1234-1234-1234-123456789abc/v1beta/models/gemini-3.8-flash:streamGenerateContent?alt=sse",
  );
  const headers = new Headers(init.headers);
  expect(headers.get("x-goog-api-key")).toBe("signed-grant");
  expect(headers.has("x-ge-signature")).toBe(false);
  expect(headers.has("cookie")).toBe(false);
  expect(response.headers.has("set-cookie")).toBe(false);
  expect(await response.text()).toBe('{"contents":[]}');
});

it("rejects query-string key credentials and unsupported actions before upstream", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const send = vi.fn();
  vi.stubGlobal("fetch", send);
  for (const query of ["?key=leaked", "?access_token=leaked", "?api_key=leaked"]) {
    const queryKey = await POST(new Request(
      `https://app.example/api/cli-proxy/abcd1234-1234-1234-1234-123456789abc/v1beta/models/gemini-3.8-flash:generateContent${query}`,
      { method: "POST", body: '{"contents":[]}' },
    ));
    expect(queryKey.status).toBe(403);
  }
  const badAction = await POST(new Request(
    "https://app.example/api/cli-proxy/abcd1234-1234-1234-1234-123456789abc/v1beta/models/gemini-3.8-flash:embedContent",
    { method: "POST", body: '{"contents":[]}' },
  ));
  expect(badAction.status).toBe(404);
  const traversal = await POST(new Request(
    "https://app.example/api/cli-proxy/abcd1234-1234-1234-1234-123456789abc/v1beta/models/gemini..bad:generateContent",
    { method: "POST", body: '{"contents":[]}' },
  ));
  expect(traversal.status).toBe(404);
  expect(send).not.toHaveBeenCalled();
});

it("closes an open Gemini SSE response stream on shutdown and cancels upstream", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const beforeListeners = process.listenerCount("SIGTERM");
  const cancel = vi.fn();
  const upstream = new ReadableStream<Uint8Array>({ cancel });
  vi.stubGlobal("fetch", vi.fn(async () => new Response(upstream, { headers: { "content-type": "text/event-stream" } })));
  const response = await POST(new Request(
    "https://app.example/api/cli-proxy/abcd1234-1234-1234-1234-123456789abc/v1beta/models/gemini-3.8-flash:streamGenerateContent?alt=sse",
    { method: "POST", body: '{"contents":[]}' },
  ));
  expect(process.listenerCount("SIGTERM")).toBe(beforeListeners + 1);
  closeEventStreamsForShutdown();
  expect(cancel).toHaveBeenCalledOnce();
  expect((await response.body!.getReader().read()).done).toBe(true);
  expect(process.listenerCount("SIGTERM")).toBe(beforeListeners);
});
