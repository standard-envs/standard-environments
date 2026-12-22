// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";

vi.mock("@workos-inc/authkit-nextjs", () => ({ authkit: vi.fn(), withAuth: vi.fn() }));

const cookieStore = new Map<string, string>();
vi.mock("next/headers", () => ({
  cookies: vi.fn(async () => ({
    get: (name: string) => (cookieStore.has(name) ? { name, value: cookieStore.get(name)! } : undefined),
  })),
}));

vi.mock("@/lib/api-transport", async (original) => ({
  isUploadRoute: (await original<typeof import("@/lib/api-transport")>()).isUploadRoute,
  presentedApiKey: (await original<typeof import("@/lib/api-transport")>()).presentedApiKey,
  forwardApiKeyRequest: vi.fn(async () => new Response("key-ok")),
  forwardAuthenticatedRequest: vi.fn(async () => new Response("oidc-ok")),
  forwardDevHeaderRequest: vi.fn(async () => new Response("dev-ok")),
}));

import { authkit, withAuth } from "@workos-inc/authkit-nextjs";
import { NextRequest } from "next/server";
import { forwardApiKeyRequest, forwardAuthenticatedRequest, forwardDevHeaderRequest } from "@/lib/api-transport";
import { GET } from "./route";

afterEach(() => {
  vi.unstubAllEnvs();
  cookieStore.clear();
  vi.clearAllMocks();
});

function request(path: string, origin = "http://localhost:3000", authorization?: string) {
  const headers = authorization ? { authorization } : undefined;
  return { request: new NextRequest(`${origin}/api/ge/${path}`, { headers }), context: { params: Promise.resolve({ path: path.split("/") }) } };
}

/** What `authkit()` hands back: the session and the headers it would set. */
function cookieSession(session: { user: unknown; accessToken?: string }, setCookies: string[] = []) {
  const headers = new Headers();
  for (const cookie of setCookies) headers.append("Set-Cookie", cookie);
  return { session, headers } as never;
}

it("forwards through the OIDC bridge with the session's bearer token", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice" }, accessToken: "verified-token" } as never);
  const { request: req, context } = request("tasks");

  const response = await GET(req, context);

  expect(await response.text()).toBe("oidc-ok");
  expect(forwardAuthenticatedRequest).toHaveBeenCalledWith(req, ["tasks"], expect.anything(), "verified-token");
  expect(forwardDevHeaderRequest).not.toHaveBeenCalled();
});

it.each(["datasets", "datasets/abc/leaderboard", "runs"])(
  "answers 401 to %s with no WorkOS session and calls no forwarder",
  async (path) => {
    vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
    vi.mocked(withAuth).mockResolvedValue({ user: null } as never);
    const { request: req, context } = request(path);

    const response = await GET(req, context);

    expect(response.status).toBe(401);
    expect(response.headers.get("cache-control")).toBe("no-store");
    expect(await response.json()).toEqual({ detail: "Sign-in required" });
    expect(forwardAuthenticatedRequest).not.toHaveBeenCalled();
    expect(forwardDevHeaderRequest).not.toHaveBeenCalled();
  },
);

it("forwards through the dev bridge with the cookie-selected fixture, not a browser header (ticket 403)", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  vi.stubEnv("GE_ENVIRONMENT_NAME", "local");
  cookieStore.set("ge-dev-user-3000", "dev-admin");
  const { request: req, context } = request("tasks");

  const response = await GET(req, context);

  expect(await response.text()).toBe("dev-ok");
  expect(forwardDevHeaderRequest).toHaveBeenCalledWith(req, ["tasks"], expect.anything(), "dev-admin");
  expect(forwardAuthenticatedRequest).not.toHaveBeenCalled();
  expect(withAuth).not.toHaveBeenCalled();
});

it("defaults to dev-contributor when no dev identity cookie is set", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  vi.stubEnv("GE_ENVIRONMENT_NAME", "local");
  const { request: req, context } = request("tasks");

  await GET(req, context);

  expect(forwardDevHeaderRequest).toHaveBeenCalledWith(req, ["tasks"], expect.anything(), "dev-contributor");
});

it("reads the identity chosen on its own port, never another stack's or the old shared cookie", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  vi.stubEnv("GE_ENVIRONMENT_NAME", "local");
  cookieStore.set("ge-dev-user", "dev-dev");
  cookieStore.set("ge-dev-user-3000", "dev-admin");
  cookieStore.set("ge-dev-user-3030", "dev-lab");
  const main = request("tasks");
  const worktree = request("tasks", "http://127.0.0.1:3030");
  const fresh = request("tasks", "http://localhost:3040");

  await GET(main.request, main.context);
  await GET(worktree.request, worktree.context);
  await GET(fresh.request, fresh.context);

  expect(vi.mocked(forwardDevHeaderRequest).mock.calls.map((call) => call[3])).toEqual([
    "dev-admin",
    "dev-lab",
    "dev-contributor",
  ]);
});

it.each(["http://192.168.1.10:3000", "https://ge.test", "http://[::1]:3000"])("serves the dev bridge to loopback callers only: %s (TM-01)", async (origin) => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  vi.stubEnv("GE_ENVIRONMENT_NAME", "local");
  cookieStore.set(`ge-dev-user-${new URL(origin).port || "default"}`, "dev-admin");
  const { request: req, context } = request("tasks", origin);

  const response = await GET(req, context);

  if (origin.includes("[::1]")) {
    expect(await response.text()).toBe("dev-ok");
  } else {
    expect(response.status).toBe(403);
    expect(forwardDevHeaderRequest).not.toHaveBeenCalled();
  }
});

it("fails closed rather than serving the dev bridge outside local", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  vi.stubEnv("GE_ENVIRONMENT_NAME", "production");
  const { request: req, context } = request("tasks");

  await expect(GET(req, context)).rejects.toThrow("local-only");
  expect(forwardDevHeaderRequest).not.toHaveBeenCalled();
});

it("forwards a CLI's ge-sk key when there is no WorkOS session (TM-01)", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.mocked(authkit).mockResolvedValue(cookieSession({ user: null }, ["wos-auth-verifier=pkce"]));
  const { request: req, context } = request("bundles", undefined, "Bearer ge-sk-0123456789ab.secret");

  const response = await GET(req, context);

  expect(await response.text()).toBe("key-ok");
  expect(forwardApiKeyRequest).toHaveBeenCalledWith(req, ["bundles"], expect.anything(), "ge-sk-0123456789ab.secret");
  expect(forwardAuthenticatedRequest).not.toHaveBeenCalled();
  expect(response.headers.get("set-cookie")).toBeNull();
});

it("answers 401 to a non-key bearer with no session", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.mocked(withAuth).mockResolvedValue({ user: null } as never);
  const { request: req, context } = request("tasks", undefined, "Bearer eyJhbGciOi.jwt.token");

  const response = await GET(req, context);

  expect(response.status).toBe(401);
  expect(forwardApiKeyRequest).not.toHaveBeenCalled();
});

it("keeps the session's identity when a browser also sends a key", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice" }, accessToken: "verified-token" } as never);
  const { request: req, context } = request("tasks", undefined, "Bearer ge-sk-0123456789ab.secret");

  await GET(req, context);

  expect(forwardAuthenticatedRequest).toHaveBeenCalledWith(req, ["tasks"], expect.anything(), "verified-token");
  expect(forwardApiKeyRequest).not.toHaveBeenCalled();
});

it("never forwards a key on the dev bridge", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  vi.stubEnv("GE_ENVIRONMENT_NAME", "local");
  const { request: req, context } = request("tasks", undefined, "Bearer ge-sk-0123456789ab.secret");

  await GET(req, context);

  expect(forwardApiKeyRequest).not.toHaveBeenCalled();
  expect(forwardDevHeaderRequest).toHaveBeenCalled();
});

it.each(["bundles", "skill-overlays", "rounds/r1/analyses", "docs/images", "sandbox-setups", "sandbox-setups/s1/revisions"])(
  "reads the session of an upload the proxy skips from its cookie, not the proxy's headers: %s",
  async (path) => {
    vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
    vi.mocked(authkit).mockResolvedValue(cookieSession({ user: { id: "workos-alice" }, accessToken: "verified-token" }));
    const { request: req, context } = request(path);

    const response = await GET(req, context);

    expect(await response.text()).toBe("oidc-ok");
    expect(authkit).toHaveBeenCalledWith(req, { redirectUri: "http://localhost:3000/auth/callback" });
    expect(forwardAuthenticatedRequest).toHaveBeenCalledWith(req, path.split("/"), expect.anything(), "verified-token");
    expect(withAuth).not.toHaveBeenCalled();
  },
);

it("hands an upload's refreshed session cookie back to the browser", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.mocked(authkit).mockResolvedValue(cookieSession(
    { user: { id: "workos-alice" }, accessToken: "refreshed-token" }, ["wos-session=resealed; Path=/; HttpOnly"],
  ));
  const { request: req, context } = request("bundles");

  const response = await GET(req, context);

  expect(forwardAuthenticatedRequest).toHaveBeenCalledWith(req, ["bundles"], expect.anything(), "refreshed-token");
  expect(response.headers.getSetCookie()).toEqual(["wos-session=resealed; Path=/; HttpOnly"]);
});

it("answers 401 to an upload with neither a cookie session nor a key", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.mocked(authkit).mockResolvedValue(cookieSession({ user: null }, ["wos-auth-verifier=pkce"]));
  const { request: req, context } = request("bundles");

  const response = await GET(req, context);

  expect(response.status).toBe(401);
  expect(response.headers.get("set-cookie")).toBeNull();
  expect(forwardAuthenticatedRequest).not.toHaveBeenCalled();
  expect(forwardApiKeyRequest).not.toHaveBeenCalled();
});

it("hands a failed refresh's cleared session cookie back with the 401, but no sign-in verifier", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.mocked(authkit).mockResolvedValue(cookieSession(
    { user: null }, ["wos-session=; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Path=/", "wos-auth-verifier-1a2b3c4d=sealed; Path=/"],
  ));
  const { request: req, context } = request("bundles");

  const response = await GET(req, context);

  expect(response.status).toBe(401);
  expect(response.headers.getSetCookie()).toEqual(["wos-session=; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Path=/"]);
});
