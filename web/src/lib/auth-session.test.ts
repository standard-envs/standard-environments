// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
vi.mock("server-only", () => ({}));
vi.mock("@workos-inc/authkit-nextjs", () => ({ withAuth: vi.fn(), signOut: vi.fn() }));
vi.mock("next/headers", () => ({ headers: vi.fn(async () => new Headers({ "x-ge-return-to": "/tasks/123?tab=history" })) }));
vi.mock("next/navigation", () => ({ redirect: vi.fn((url: string) => { throw new Error(`redirect:${url}`); }) }));
import { signOut, withAuth } from "@workos-inc/authkit-nextjs";
import { authenticatedIdentity, optionalIdentity } from "./auth-session";

afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

it("starts login in a route handler instead of mutating cookies during page render", async () => {
  vi.mocked(withAuth).mockResolvedValue({ user: null } as never);
  await expect(authenticatedIdentity()).rejects.toThrow("redirect:/auth/sign-in?returnTo=%2Ftasks%2F123%3Ftab%3Dhistory");
});

it("loads GE permissions server-side and never passes tokens into the client identity", async () => {
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice" }, accessToken: "secret-session-token" } as never);
  const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({
    user_id: "ge-alice", role: "contributor", capabilities: ["can_review"], display_name: "Alice",
  })));
  vi.stubGlobal("fetch", fetcher);
  const identity = await authenticatedIdentity();
  expect(identity).toEqual({ userId: "ge-alice", role: "contributor", canReview: true, displayName: "Alice" });
  expect(JSON.stringify(identity)).not.toContain("secret-session-token");
  expect(fetcher.mock.calls[0][1]).toMatchObject({ headers: { Authorization: "Bearer secret-session-token" }, cache: "no-store", redirect: "error" });
});

it("accepts a dev the owner promoted", async () => {
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-bob" }, accessToken: "secret" } as never);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
    user_id: "ge-bob", role: "dev", capabilities: [], display_name: "Bob",
  }))));
  expect(await authenticatedIdentity()).toMatchObject({ userId: "ge-bob", role: "dev" });
});

it.each([403, 503])("does not fall back to a development account when API returns %s", async (status) => {
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice" }, accessToken: "secret" } as never);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("untrusted detail", { status })));
  await expect(authenticatedIdentity()).rejects.toThrow("could not be verified");
});

it("ends the WorkOS session on a 401 instead of bouncing to sign-in, which AuthKit would answer with the same session (ticket 403)", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.stubEnv("GE_WEB_ORIGIN", "https://ge.test");
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice" }, accessToken: "secret" } as never);
  vi.mocked(signOut).mockImplementation(async (options) => { throw new Error(`signout:${options?.returnTo}`); });
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("untrusted detail", { status: 401 })));
  await expect(authenticatedIdentity()).rejects.toThrow("signout:https://ge.test/auth/signed-out?reason=unverified");
});

it("answers null for a visitor instead of redirecting to sign-in", async () => {
  vi.mocked(withAuth).mockResolvedValue({ user: null } as never);
  const fetcher = vi.fn();
  vi.stubGlobal("fetch", fetcher);
  await expect(optionalIdentity()).resolves.toBeNull();
  expect(fetcher).not.toHaveBeenCalled();
});
