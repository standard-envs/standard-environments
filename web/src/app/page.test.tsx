// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
vi.mock("next/navigation", () => ({ redirect: vi.fn((url: string) => { throw new Error(`redirect:${url}`); }) }));
import Home from "./page";

afterEach(() => { vi.unstubAllEnvs(); });

it.each(["oidc", "dev_header"])("sends every visitor to /benchmarks, whose layout asks for sign-in: %s", async (backend) => {
  vi.stubEnv("GE_IDENTITY__BACKEND", backend);
  await expect(Home()).rejects.toThrow("redirect:/benchmarks");
});
