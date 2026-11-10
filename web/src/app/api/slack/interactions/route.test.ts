// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
import { POST } from "./route";

// Slack's own "Verifying requests" example: a form-encoded body and its two signing headers.
const body = new TextEncoder().encode("payload=%7B%22type%22%3A%22block_actions%22%7D");
const signed = { "X-Slack-Signature": "v0=a2114d57b48eac39b9ad189dd8316235a7b4a8d21a10bd27519666489c69b503", "X-Slack-Request-Timestamp": "1531420618" };
const url = "https://app.example/api/slack/interactions";
afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

it("forwards the raw bytes and Slack's two signing headers, with no cookie, and returns the upstream status", async () => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  const fetch = vi.fn(async () => new Response("", { status: 200 }));
  vi.stubGlobal("fetch", fetch);
  const response = await POST(new Request(url, { method: "POST", headers: { ...signed, Cookie: "wos-session=secret", "Content-Type": "application/x-www-form-urlencoded" }, body }));
  expect(response.status).toBe(200);
  const [target, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
  expect(target).toBe("http://127.0.0.1:8001/plugin-events/slack");
  expect(init).toMatchObject({ method: "POST", redirect: "error" });
  expect(init.headers).toStrictEqual({ "Content-Type": "application/x-www-form-urlencoded", "x-slack-signature": signed["X-Slack-Signature"], "x-slack-request-timestamp": signed["X-Slack-Request-Timestamp"] });
  expect(Buffer.from(init.body as Uint8Array).equals(Buffer.from(body))).toBe(true);
});

it.each([401, 404])("answers Slack with the API's own %i", async (status) => {
  vi.stubEnv("GE_API_INTERNAL_URL", "http://127.0.0.1:8001");
  vi.stubGlobal("fetch", vi.fn(async () => new Response("detail", { status })));
  expect((await POST(new Request(url, { method: "POST", body }))).status).toBe(status);
});
