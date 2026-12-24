// @vitest-environment node
// Test and hook callbacks (test, it, afterEach) take no docstring: the test title, or the hook, says what they do.
import { afterEach, expect, it, vi } from "vitest";

const cookieStore = new Map<string, string>();
vi.mock("next/headers", () => ({
  cookies: vi.fn(async () => ({
    get: (name: string) => (cookieStore.has(name) ? { name, value: cookieStore.get(name)! } : undefined),
  })),
}));

vi.mock("@/lib/api-transport", () => ({ forwardDevHeaderRequest: vi.fn() }));

import { NextRequest } from "next/server";
import { forwardDevHeaderRequest } from "@/lib/api-transport";
import { SIGN_IN_UNAVAILABLE } from "@/lib/auth-config";
import { GET } from "./route";

afterEach(() => {
  vi.unstubAllEnvs();
  cookieStore.clear();
  vi.clearAllMocks();
});

const token = { token: "header.claims.signature", expires_at: 1792646079 };

/** A GET to this route on the app, with `query` and from `origin`. */
const at = (query: string, origin = "http://localhost:3000") => new NextRequest(`${origin}/blog/draft-access${query}`);

it("refuses when OIDC is configured, and never falls back to the development user", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  cookieStore.set("ge-dev-user-3000", "dev-admin");
  const res = await GET(at("?return=%2Fblog%2Fdrafts%2F"));
  expect(res.status).toBe(503);
  expect(res.headers.get("cache-control")).toBe("no-store");
  expect(await res.text()).toBe(SIGN_IN_UNAVAILABLE);
  expect(forwardDevHeaderRequest).not.toHaveBeenCalled();
});

it("tells a user with another role that drafts are for admins and devs", async () => {
  vi.mocked(forwardDevHeaderRequest).mockResolvedValue(Response.json({ detail: "no" }, { status: 403 }));
  const res = await GET(at("?return=%2Fblog%2Fdrafts%2F"));
  expect(res.status).toBe(403);
  expect(await res.text()).toContain("Drafts are visible to admins and devs only.");
});

it("only ever returns to a /blog/drafts/ path", async () => {
  for (const target of ["https://evil.example/", "//evil.example", "/benchmarks", "/blog/drafts/../../x"]) {
    vi.mocked(forwardDevHeaderRequest).mockResolvedValue(Response.json(token));
    const res = await GET(at(`?return=${encodeURIComponent(target)}`));
    expect(res.headers.get("location"), target).toMatch(/\?return=%2Fblog%2Fdrafts%2F#t=/);
  }
});

it("asks the API as the selected development user on a loopback dev server", async () => {
  vi.stubEnv("GE_PUBLIC_SITE_ORIGIN", "http://localhost:8788");
  cookieStore.set("ge-dev-user-3000", "dev-admin");
  vi.mocked(forwardDevHeaderRequest).mockResolvedValue(Response.json(token));
  const res = await GET(at("?return=%2Fblog%2Fdrafts%2F", "http://localhost:3000"));
  expect(res.headers.get("location")).toBe("http://localhost:8788/blog/drafts/_access?return=%2Fblog%2Fdrafts%2F#t=header.claims.signature");
  expect(res.status).toBe(307);
  expect(res.headers.get("cache-control")).toBe("no-store");
  const [call, path, , user] = vi.mocked(forwardDevHeaderRequest).mock.calls[0];
  expect([call.method, path, user]).toEqual(["POST", ["blog", "draft-access"], "dev-admin"]);
  // The bridge refuses a POST whose Origin is not the app's; this one is the server's own.
  expect(call.headers.get("origin")).toBe("http://localhost:3000");
});

it("refuses a development identity to a caller that is not on loopback", async () => {
  cookieStore.set("ge-dev-user-default", "dev-admin");
  const res = await GET(at("?return=%2Fblog%2Fdrafts%2F", "http://drafts.example.test"));
  expect(res.status).toBe(403);
  expect(forwardDevHeaderRequest).not.toHaveBeenCalled();
});
