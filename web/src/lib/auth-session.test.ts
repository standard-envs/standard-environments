// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
vi.mock("server-only", () => ({}));
vi.mock("@workos-inc/authkit-nextjs", () => ({ withAuth: vi.fn(), signOut: vi.fn() }));
vi.mock("next/headers", () => ({ headers: vi.fn(async () => new Headers({ "x-ge-return-to": "/tasks/123?tab=history" })) }));
vi.mock("next/navigation", () => ({ redirect: vi.fn((url: string) => { throw new Error(`redirect:${url}`); }) }));
import { signOut, withAuth } from "@workos-inc/authkit-nextjs";
import { authenticatedIdentity } from "./auth-session";

afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

it("starts login in a route handler instead of mutating cookies during page render", async () => {
  vi.mocked(withAuth).mockResolvedValue({ user: null } as never);
  await expect(authenticatedIdentity()).rejects.toThrow("redirect:/auth/sign-in?returnTo=%2Ftasks%2F123%3Ftab%3Dhistory");
});

it("loads GE permissions server-side and never passes tokens into the client identity", async () => {
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice", email: "alice@example.com" }, accessToken: "secret-session-token" } as never);
  const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({
    user_id: "ge-alice", role: "contributor", capabilities: ["can_review"], display_name: "Alice",
  })));
  vi.stubGlobal("fetch", fetcher);
  const identity = await authenticatedIdentity();
  // The sign-in email comes from the verified WorkOS session, not from GE's answer.
  expect(identity).toEqual({ userId: "ge-alice", role: "contributor", canReview: true, displayName: "Alice", email: "alice@example.com" });
  expect(JSON.stringify(identity)).not.toContain("secret-session-token");
  expect(fetcher.mock.calls[0][1]).toMatchObject({ headers: { Authorization: "Bearer secret-session-token" }, cache: "no-store", redirect: "error" });
});

/** A WorkOS session with no email gives the identity `email: null`, not a missing key. */
it("reports no sign-in email when the WorkOS session carries none", async () => {
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice" }, accessToken: "secret" } as never);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
    user_id: "ge-alice", role: "contributor", capabilities: [], display_name: "Alice",
  }))));
  expect((await authenticatedIdentity()).email).toBeNull();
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

it("hands a session GE rejects to the unverified route instead of signing out during render (ticket 403)", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice" }, accessToken: "secret", sessionId: "session_1" } as never);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("untrusted detail", { status: 401 })));
  await expect(authenticatedIdentity()).rejects.toThrow("redirect:/auth/unverified");
  expect(signOut).not.toHaveBeenCalled();
});
