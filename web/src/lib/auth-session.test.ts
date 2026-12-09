// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
vi.mock("server-only", () => ({}));
vi.mock("@workos-inc/authkit-nextjs", () => ({ withAuth: vi.fn(), signOut: vi.fn() }));
vi.mock("next/headers", () => ({ headers: vi.fn(async () => new Headers({ "x-ge-return-to": "/tasks/123?tab=history" })) }));
vi.mock("next/navigation", () => ({ redirect: vi.fn((url: string) => { throw new Error(`redirect:${url}`); }) }));
import { signOut, withAuth } from "@workos-inc/authkit-nextjs";
import { authenticatedIdentity, IdentityUnavailableError } from "./auth-session";

afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

it("starts login in a route handler instead of mutating cookies during page render", async () => {
  vi.mocked(withAuth).mockResolvedValue({ user: null } as never);
  await expect(authenticatedIdentity()).rejects.toThrow("redirect:/auth/sign-in?returnTo=%2Ftasks%2F123%3Ftab%3Dhistory");
});

it("loads GE permissions server-side and never passes tokens into the client identity", async () => {
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice", email: "alice@example.test" }, accessToken: "secret-session-token" } as never);
  const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({
    user_id: "ge-alice", role: "contributor", capabilities: ["can_review"], display_name: "Alice",
  })));
  vi.stubGlobal("fetch", fetcher);
  const identity = await authenticatedIdentity();
  expect(identity).toEqual({ userId: "ge-alice", role: "contributor", canReview: true, displayName: "Alice", email: "alice@example.test" });
  expect(JSON.stringify(identity)).not.toContain("secret-session-token");
  expect(fetcher.mock.calls[0][1]).toMatchObject({ headers: { Authorization: "Bearer secret-session-token" }, cache: "no-store", redirect: "error" });
});

it("takes no name from the WorkOS session when GE holds none", async () => {
  vi.mocked(withAuth).mockResolvedValue({
    user: { id: "workos-alice", firstName: "Alice", lastName: "Liddell", email: "alice@example.com" },
    accessToken: "secret",
  } as never);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
    user_id: "ge-alice", role: "contributor", capabilities: [], display_name: null,
  }))));
  expect((await authenticatedIdentity()).displayName).toBe("");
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

it("distinguishes a timeout reading the principal body from a malformed response", async () => {
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice" }, accessToken: "secret" } as never);
  const response = new Response();
  vi.spyOn(response, "text").mockRejectedValue(new DOMException("Aborted", "AbortError"));
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response));
  await expect(authenticatedIdentity()).rejects.toBeInstanceOf(IdentityUnavailableError);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("not JSON")));
  await expect(authenticatedIdentity()).rejects.toBeInstanceOf(SyntaxError);
});

it("hands a session GE rejects to the unverified route instead of signing out during render (ticket 403)", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice" }, accessToken: "secret", sessionId: "session_1" } as never);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("untrusted detail", { status: 401 })));
  await expect(authenticatedIdentity()).rejects.toThrow("redirect:/auth/unverified");
  expect(signOut).not.toHaveBeenCalled();
});
