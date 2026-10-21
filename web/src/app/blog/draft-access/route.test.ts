// @vitest-environment node
// Test and hook callbacks (test, it, afterEach) take no docstring: the test title, or the hook, says what they do.
import { afterEach, expect, it, vi } from "vitest";

vi.mock("@workos-inc/authkit-nextjs", () => ({ withAuth: vi.fn() }));

const cookieStore = new Map<string, string>();
vi.mock("next/headers", () => ({
  cookies: vi.fn(async () => ({
    get: (name: string) => (cookieStore.has(name) ? { name, value: cookieStore.get(name)! } : undefined),
  })),
}));

vi.mock("@/lib/api-transport", () => ({
  forwardAuthenticatedRequest: vi.fn(),
  forwardDevHeaderRequest: vi.fn(),
}));

import { withAuth } from "@workos-inc/authkit-nextjs";
import { NextRequest } from "next/server";
import { forwardAuthenticatedRequest, forwardDevHeaderRequest } from "@/lib/api-transport";
import { GET } from "./route";

afterEach(() => {
  vi.unstubAllEnvs();
  cookieStore.clear();
  vi.clearAllMocks();
});

const token = { token: "header.claims.signature", expires_at: 1792646079 };

/** Configures the production-shaped WorkOS identity and origins. */
function oidc() {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.stubEnv("GE_ENVIRONMENT_NAME", "production");
  vi.stubEnv("GE_WEB_ORIGIN", "https://dev.general-environments.ai");
  vi.stubEnv("GE_API_INTERNAL_URL", "https://api.internal.example");
}

/** A GET to this route on the app, with `query` and from `origin`. */
const at = (query: string, origin = "https://dev.general-environments.ai") => new NextRequest(`${origin}/blog/draft-access${query}`);

it("hands a signed-in admin or dev back to the public site's access link with the API's token", async () => {
  oidc();
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "u" }, accessToken: "at" } as never);
  vi.mocked(forwardAuthenticatedRequest).mockResolvedValue(Response.json(token));
  const res = await GET(at("?return=%2Fblog%2Fdrafts%2Fevaluation-refinement-loops%2F"));
  expect(res.status).toBe(307);
  expect(res.headers.get("location")).toBe(
    "https://general-environments.ai/blog/drafts/_access?return=%2Fblog%2Fdrafts%2Fevaluation-refinement-loops%2F#t=header.claims.signature",
  );
  expect(res.headers.get("cache-control")).toBe("no-store");
  const [call, path, , accessToken] = vi.mocked(forwardAuthenticatedRequest).mock.calls[0];
  expect([call.method, path, accessToken]).toEqual(["POST", ["blog", "draft-access"], "at"]);
  // The bridge refuses a POST whose Origin is not the app's; this one is the server's own.
  expect(call.headers.get("origin")).toBe("https://dev.general-environments.ai");
});

it("sends a signed-out visitor to sign in, coming back to this handoff", async () => {
  oidc();
  vi.mocked(withAuth).mockResolvedValue({ user: null } as never);
  const res = await GET(at("?return=%2Fblog%2Fdrafts%2F"));
  expect(res.headers.get("location")).toBe(
    "https://dev.general-environments.ai/auth/start?returnTo=%2Fblog%2Fdraft-access%3Freturn%3D%252Fblog%252Fdrafts%252F",
  );
  expect(forwardAuthenticatedRequest).not.toHaveBeenCalled();
});

it("sends a session the API no longer accepts back through sign-in", async () => {
  oidc();
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "u" }, accessToken: "stale" } as never);
  vi.mocked(forwardAuthenticatedRequest).mockResolvedValue(Response.json({ detail: "Sign-in required" }, { status: 401 }));
  const res = await GET(at("?return=%2Fblog%2Fdrafts%2F"));
  expect(res.headers.get("location")).toBe(
    "https://dev.general-environments.ai/auth/start?returnTo=%2Fblog%2Fdraft-access%3Freturn%3D%252Fblog%252Fdrafts%252F%26retry%3D1",
  );
});

it("stops after one fresh sign-in the API still refuses, instead of looping", async () => {
  oidc();
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "u" }, accessToken: "fresh" } as never);
  vi.mocked(forwardAuthenticatedRequest).mockResolvedValue(Response.json({ detail: "no valid identity" }, { status: 401 }));
  const res = await GET(at("?return=%2Fblog%2Fdrafts%2F&retry=1"));
  expect(res.status).toBe(401);
  expect(res.headers.get("location")).toBeNull();
  expect(await res.text()).toContain("sign out and sign in again");
});

it("tells a signed-in user with another role that drafts are for admins and devs", async () => {
  oidc();
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "u" }, accessToken: "at" } as never);
  vi.mocked(forwardAuthenticatedRequest).mockResolvedValue(Response.json({ detail: "no" }, { status: 403 }));
  const res = await GET(at("?return=%2Fblog%2Fdrafts%2F"));
  expect(res.status).toBe(403);
  expect(await res.text()).toContain("Drafts are visible to admins and devs only.");
});

it("only ever returns to a /blog/drafts/ path", async () => {
  oidc();
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "u" }, accessToken: "at" } as never);
  for (const target of ["https://evil.example/", "//evil.example", "/benchmarks", "/blog/drafts/../../x"]) {
    vi.mocked(forwardAuthenticatedRequest).mockResolvedValue(Response.json(token));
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
  expect(vi.mocked(forwardDevHeaderRequest).mock.calls[0][3]).toBe("dev-admin");
  expect(vi.mocked(forwardDevHeaderRequest).mock.calls[0][0].headers.get("origin")).toBe("http://localhost:3000");
});

it("refuses a development identity to a caller that is not on loopback", async () => {
  cookieStore.set("ge-dev-user-default", "dev-admin");
  const res = await GET(at("?return=%2Fblog%2Fdrafts%2F", "http://drafts.example.test"));
  expect(res.status).toBe(403);
  expect(forwardDevHeaderRequest).not.toHaveBeenCalled();
});
