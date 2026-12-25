// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
import { MAX_BODY_BYTES } from "@/lib/request-limits";
import { POST } from "./route";

// The fields of GitHub's `workflow_job` delivery the API reads, with the two headers GitHub sends beside it.
const body = new TextEncoder().encode(JSON.stringify({ action: "queued", workflow_job: { id: 4242, labels: ["self-hosted", "review", "review-812-1"], runner_name: null }, repository: { full_name: "acme/widgets" }, installation: { id: 77 } }));
const sent = { "X-Hub-Signature-256": "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17", "X-GitHub-Event": "workflow_job" };
const url = "https://app.example/api/github/review-runners";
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
  expect(target).toBe("http://127.0.0.1:8001/github/review-runners");
  expect(init).toMatchObject({ method: "POST", redirect: "error" });
  expect(init.headers).toStrictEqual({ "Content-Type": "application/json", "x-hub-signature-256": sent["X-Hub-Signature-256"], "x-github-event": "workflow_job", "x-github-delivery": "72d3162e" });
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
