// @vitest-environment node
import type { ReactElement } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));
vi.mock("next/navigation", () => ({ redirect: vi.fn((url: string) => { throw new Error(`redirect:${url}`); }) }));
vi.mock("@workos-inc/authkit-nextjs", () => ({ withAuth: vi.fn(), signOut: vi.fn() }));
const returnTo = { path: "/tasks" };
vi.mock("next/headers", () => ({ headers: vi.fn(async () => new Headers({ "x-ge-return-to": returnTo.path })) }));
vi.mock("@/components/app-shell", () => ({ AppShell: ({ children }: { children: unknown }) => children, AccountRecoveryShell: () => null }));

import { signOut, withAuth } from "@workos-inc/authkit-nextjs";
import { IdentityProvider } from "@/lib/identity";
import { ViewerQueryClient } from "@/lib/viewer-cache";
import { AccountRecoveryShell } from "@/components/app-shell";

import AppLayout from "./layout";

beforeEach(() => vi.stubEnv("GE_IDENTITY__BACKEND", "oidc"));
afterEach(() => { vi.unstubAllEnvs(); vi.unstubAllGlobals(); vi.clearAllMocks(); });

async function layoutFor(path: string) {
  returnTo.path = path;
  return (await AppLayout({ children: "page" })) as ReactElement<{ initialIdentity: unknown; children: ReactElement }>;
}

it.each([
  ["/benchmarks", "%2Fbenchmarks"],
  ["/benchmarks/abc?view=runs", "%2Fbenchmarks%2Fabc%3Fview%3Druns"],
  ["/tasks?tab=history", "%2Ftasks%3Ftab%3Dhistory"],
])("sends a signed-out visitor from %s to sign-in with that page as the return path", async (path, encoded) => {
  vi.mocked(withAuth).mockResolvedValue({ user: null } as never);
  await expect(layoutFor(path)).rejects.toThrow(`redirect:/auth/sign-in?returnTo=${encoded}`);
});

it("renders a signed-in user with their own identity on any page", async () => {
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice" }, accessToken: "secret", sessionId: "session_1" } as never);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
    user_id: "ge-alice", role: "contributor", capabilities: [], display_name: "Alice",
  }))));
  const layout = await layoutFor("/benchmarks");
  expect(layout.type).toBe(IdentityProvider);
  expect(layout.props.initialIdentity).toEqual({ userId: "ge-alice", role: "contributor", displayName: "Alice", canReview: false, email: null });
  expect(layout.props.children.type).toBe(ViewerQueryClient);
});

it("keeps the requested page's neutral shell available when account verification times out", async () => {
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice" }, accessToken: "secret" } as never);
  vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new DOMException("Timed out", "TimeoutError")));
  const layout = await layoutFor("/benchmarks");
  expect(layout.type).toBe(AccountRecoveryShell);
  expect(layout.props).toMatchObject({ notice: "Account verification is temporarily unavailable. Reload to try again." });
  expect(layout.props.children).toBeUndefined();
  expect(signOut).not.toHaveBeenCalled();
  const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({ user_id: "ge-alice", role: "contributor", capabilities: [], display_name: "Alice" })));
  vi.stubGlobal("fetch", fetcher);
  const recovered = await layoutFor("/benchmarks");
  expect(recovered.type).toBe(IdentityProvider);
  expect(recovered.props.initialIdentity).toMatchObject({ userId: "ge-alice" });
});

it.each([new TypeError("fetch failed"), new DOMException("Aborted", "AbortError")])("shows the recovery shell on network failure (%s)", async (error) => {
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice" }, accessToken: "secret" } as never);
  vi.stubGlobal("fetch", vi.fn().mockRejectedValue(error));
  expect((await layoutFor("/tasks")).type).toBe(AccountRecoveryShell);
});

it("shows the recovery shell for an unavailable API, not for a forbidden account", async () => {
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice" }, accessToken: "secret" } as never);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status: 503 })));
  expect((await layoutFor("/tasks")).type).toBe(AccountRecoveryShell);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status: 403 })));
  await expect(layoutFor("/tasks")).rejects.toThrow("could not be verified");
});

it("does not turn WorkOS failures or invalid GE principal responses into recovery shells", async () => {
  vi.mocked(withAuth).mockRejectedValue(new Error("AuthKit failed"));
  await expect(layoutFor("/benchmarks")).rejects.toThrow("AuthKit failed");
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice" }, accessToken: "secret" } as never);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("{}")));
  await expect(layoutFor("/benchmarks")).rejects.toMatchObject({ name: "ZodError" });
});

it("hands a session GE rejects to the unverified route instead of signing out during render", async () => {
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice" }, accessToken: "secret", sessionId: "session_1" } as never);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("untrusted detail", { status: 401 })));
  await expect(layoutFor("/tasks")).rejects.toThrow("redirect:/auth/unverified");
  expect(signOut).not.toHaveBeenCalled();
});
