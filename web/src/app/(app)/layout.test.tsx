// @vitest-environment node
import type { ReactElement } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));
vi.mock("next/navigation", () => ({ redirect: vi.fn((url: string) => { throw new Error(`redirect:${url}`); }) }));
vi.mock("@/lib/auth-session", () => ({ optionalIdentity: vi.fn(), requestedPath: vi.fn() }));
vi.mock("@/components/app-shell", () => ({ AppShell: ({ children }: { children: unknown }) => children }));

import { optionalIdentity, requestedPath } from "@/lib/auth-session";
import { IdentityProvider, VISITOR } from "@/lib/identity";

import AppLayout from "./layout";

const ALICE = { userId: "ge-alice", displayName: "Alice", role: "contributor", canReview: false } as const;

beforeEach(() => vi.stubEnv("GE_IDENTITY__BACKEND", "oidc"));
afterEach(() => { vi.unstubAllEnvs(); vi.clearAllMocks(); });

async function layoutFor(path: string) {
  vi.mocked(requestedPath).mockResolvedValue(path);
  return (await AppLayout({ children: "page" })) as ReactElement<{ initialIdentity: unknown }>;
}

it.each(["/benchmarks", "/benchmarks/abc?view=runs"])("renders %s for a visitor with the visitor identity", async (path) => {
  vi.mocked(optionalIdentity).mockResolvedValue(null);
  const layout = await layoutFor(path);
  expect(layout.type).toBe(IdentityProvider);
  expect(layout.props.initialIdentity).toBe(VISITOR);
});

it("sends a visitor asking for a private page to sign in with that page as the return path", async () => {
  vi.mocked(optionalIdentity).mockResolvedValue(null);
  await expect(layoutFor("/tasks?tab=history")).rejects.toThrow("redirect:/auth/sign-in?returnTo=%2Ftasks%3Ftab%3Dhistory");
});

it("renders a signed-in user with their own identity on any page", async () => {
  vi.mocked(optionalIdentity).mockResolvedValue(ALICE);
  const layout = await layoutFor("/tasks");
  expect(layout.props.initialIdentity).toBe(ALICE);
  expect(requestedPath).not.toHaveBeenCalled();
});
