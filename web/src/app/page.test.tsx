// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
vi.mock("server-only", () => ({}));
vi.mock("@workos-inc/authkit-nextjs", () => ({ withAuth: vi.fn() }));
vi.mock("next/navigation", () => ({ redirect: vi.fn((url: string) => { throw new Error(`redirect:${url}`); }) }));
import { withAuth } from "@workos-inc/authkit-nextjs";
import Home from "./page";

afterEach(() => { vi.unstubAllEnvs(); });

it("sends a signed-out visitor to /benchmarks, whose layout asks for sign-in", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.mocked(withAuth).mockResolvedValue({ user: null } as never);
  await expect(Home()).rejects.toThrow("redirect:/benchmarks");
});

it("sends a signed-in user to benchmarks", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.mocked(withAuth).mockResolvedValue({ user: { id: "workos-alice" } } as never);
  await expect(Home()).rejects.toThrow("redirect:/benchmarks");
});

it("keeps the local stack on benchmarks", async () => {
  await expect(Home()).rejects.toThrow("redirect:/benchmarks");
});
