// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
import { MAX_GITHUB_WEBHOOK_BYTES } from "@/lib/request-limits";
import { POST } from "./route";

// A default-branch push, with the two headers GitHub sends beside it.
const body = new TextEncoder().encode(JSON.stringify({ ref: "refs/heads/main", repository: { id: 7, default_branch: "main" }, installation: { id: 77 } }));
const sent = { "X-Hub-Signature-256": "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17", "X-GitHub-Event": "push" };
const url = "https://app.example/api/github/repo-sources";
afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

it("forwards the raw bytes, the signature, the event name and the delivery id, with no cookie or authorization, and returns the upstream status", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const fetch = vi.fn(async () => new Response("{\"detail\":\"ignored\"}", { status: 202 }));
  vi.stubGlobal("fetch", fetch);
  const response = await POST(new Request(url, { method: "POST", headers: { ...sent, Cookie: "wos-session=secret", Authorization: "Bearer a.b.c", "X-GitHub-Delivery": "72d3162e", "Content-Type": "application/json" }, body }));
  expect(response.status).toBe(202);
  expect(await response.text()).toBe("");
  expect(fetch).toHaveBeenCalledTimes(1);
  const [target, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
  expect(target).toBe("http://127.0.0.1:8001/repo-sources/github/webhook");
  expect(init).toMatchObject({ method: "POST", redirect: "error" });
  expect(init.headers).toStrictEqual({ "Content-Type": "application/json", "x-hub-signature-256": sent["X-Hub-Signature-256"], "x-github-event": "push", "x-github-delivery": "72d3162e" });
  expect(init.signal).toBeInstanceOf(AbortSignal);
  expect(Buffer.from(init.body as Uint8Array).equals(Buffer.from(body))).toBe(true);
});

it.each([401, 404])("answers GitHub with the API's own %i, so a bad signature or an unset setting reads as one", async (status) => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  vi.stubGlobal("fetch", vi.fn(async () => new Response("detail", { status })));
  const response = await POST(new Request(url, { method: "POST", body }));
  expect(response.status).toBe(status);
  expect(await response.text()).toBe("");
});

it("accepts a push above the shared 256 KiB limit and refuses one over GitHub's 25 MB cap", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const fetch = vi.fn(async () => new Response(null, { status: 202 }));
  vi.stubGlobal("fetch", fetch);
  const large = new Uint8Array(300 * 1024);
  expect((await POST(new Request(url, { method: "POST", headers: sent, body: large }))).status).toBe(202);
  expect(fetch).toHaveBeenCalledTimes(1);
  const refused = vi.fn();
  vi.stubGlobal("fetch", refused);
  const declared = new Request(url, { method: "POST", headers: { "Content-Length": String(MAX_GITHUB_WEBHOOK_BYTES + 1) }, body: "{}" });
  expect((await POST(declared)).status).toBe(413);
  expect(refused).not.toHaveBeenCalled();
});

it("refuses a streamed body over 25 MB even without Content-Length", async () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const chunk = new Uint8Array(1024 * 1024);
  const stream = new ReadableStream({
    start(controller) {
      for (let index = 0; index <= MAX_GITHUB_WEBHOOK_BYTES / chunk.byteLength; index += 1) controller.enqueue(chunk);
      controller.close();
    },
  });
  const request = new Request(url, {
    method: "POST",
    body: stream,
    duplex: "half",
  } as RequestInit & { duplex: "half" });
  expect((await POST(request)).status).toBe(413);
  expect(fetch).not.toHaveBeenCalled();
});

it("releases the upstream body it does not forward, so an error answer frees its connection", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const cancel = vi.fn();
  const upstream = new ReadableStream({ start(controller) { controller.enqueue(new TextEncoder().encode("detail")); }, cancel });
  vi.stubGlobal("fetch", vi.fn(async () => new Response(upstream, { status: 401 })));
  const response = await POST(new Request(url, { method: "POST", headers: sent, body }));
  expect(response.status).toBe(401);
  expect(cancel).toHaveBeenCalledTimes(1);
});

it("answers 503 when the API cannot be reached, so the delivery is recorded as failed", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  vi.stubGlobal("fetch", vi.fn(async () => { throw new Error("connection refused"); }));
  const response = await POST(new Request(url, { method: "POST", headers: sent, body }));
  expect(response.status).toBe(503);
  expect(await response.text()).toBe("");
});
