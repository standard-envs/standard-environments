// @vitest-environment node
import { afterEach, beforeEach, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));
vi.mock("@workos-inc/authkit-nextjs", () => ({ withAuth: vi.fn(), signOut: vi.fn() }));

import { signOut, withAuth } from "@workos-inc/authkit-nextjs";
import { GET } from "./route";

const SESSION = { user: { id: "workos-alice" }, accessToken: "secret", sessionId: "session_1" };

beforeEach(() => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.stubEnv("GE_ENVIRONMENT_NAME", "local");
  vi.stubEnv("GE_WEB_ORIGIN", "https://ge.test");
});
afterEach(() => { vi.unstubAllEnvs(); vi.unstubAllGlobals(); vi.clearAllMocks(); });

it("ends a session GE rejects and returns to the signed-out page", async () => {
  vi.mocked(withAuth).mockResolvedValue(SESSION as never);
  vi.mocked(signOut).mockImplementation(async (options) => { throw new Error(`signout:${options?.returnTo}`); });
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("untrusted detail", { status: 401 })));
  await expect(GET()).rejects.toThrow("signout:https://ge.test/auth/signed-out?reason=unverified");
});

it("does not sign out an account GE still verifies", async () => {
  vi.mocked(withAuth).mockResolvedValue(SESSION as never);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
    user_id: "ge-alice", role: "contributor", capabilities: [], display_name: "Alice",
  }))));
  const response = await GET();
  expect(signOut).not.toHaveBeenCalled();
  expect(response.status).toBe(307);
  expect(response.headers.get("location")).toBe("https://ge.test/benchmarks");
  expect(response.headers.get("cache-control")).toBe("no-store");
});

it("does not sign out an account when the recheck cannot reach GE", async () => {
  vi.mocked(withAuth).mockResolvedValue(SESSION as never);
  vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new DOMException("Timed out", "TimeoutError")));
  await expect(GET()).rejects.toThrow("could not be verified");
  expect(signOut).not.toHaveBeenCalled();
});

it("sends a request with no session to sign-in", async () => {
  vi.mocked(withAuth).mockResolvedValue({ user: null } as never);
  const fetcher = vi.fn();
  vi.stubGlobal("fetch", fetcher);
  const response = await GET();
  expect(response.headers.get("location")).toBe("https://ge.test/auth/sign-in");
  expect(fetcher).not.toHaveBeenCalled();
  expect(signOut).not.toHaveBeenCalled();
});

it("is not a route in development identity mode", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  expect((await GET()).status).toBe(404);
  expect(withAuth).not.toHaveBeenCalled();
});
