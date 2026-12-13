// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
import { POST } from "./route";

const url = "https://app.example/api/stripe/webhook";
const signature = "t=1700000000,v1=first,v1=second";

afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

it("forwards exact bytes and the whole Stripe signature with no browser credentials", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const body = new TextEncoder().encode('{\n  "type": "checkout.session.completed", "name": "Café"\n}');
  const cancel = vi.fn();
  const upstream = new ReadableStream({
    start(controller) { controller.enqueue(new TextEncoder().encode("detail")); },
    cancel,
  });
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(new Response(upstream, { status: 401 }));
  vi.stubGlobal("fetch", fetch);
  const response = await POST(new Request(url, {
    method: "POST",
    headers: { "Stripe-Signature": signature, Cookie: "session=browser", Authorization: "Bearer browser" },
    body,
  }));

  expect(response.status).toBe(401);
  expect(await response.text()).toBe("");
  expect(cancel).toHaveBeenCalledOnce();
  expect(fetch).toHaveBeenCalledOnce();
  const [target, init] = fetch.mock.calls[0];
  expect(target).toBe("http://127.0.0.1:8001/stripe/webhook");
  expect(init).toMatchObject({
    body, method: "POST", redirect: "error", cache: "no-store",
    headers: { "Content-Type": "application/json", "Stripe-Signature": signature },
  });
  expect(init?.headers).toStrictEqual({ "Content-Type": "application/json", "Stripe-Signature": signature });
});

it("returns a retryable status when the API is unreachable", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("connection refused")));
  const response = await POST(new Request(url, { method: "POST", body: "{}" }));
  expect(response.status).toBe(503);
});
