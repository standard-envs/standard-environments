// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
import { authConfiguration, safeReturnPath, workosEnabled } from "./auth-config";

afterEach(() => vi.unstubAllEnvs());

it.each(["//attacker.test", "/\\attacker.test", "https://attacker.test", "/auth/sign-in", "/\nattacker"])("rejects unsafe return path %s", (path) => {
  expect(safeReturnPath(path)).toBe("/tasks");
});

it("retains a local task return path", () => {
  expect(safeReturnPath("/tasks/123?tab=run")).toBe("/tasks/123?tab=run");
});

it("fails closed for an unknown backend", () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "workoss");
  expect(workosEnabled).toThrow("Unsupported");
});

it("rejects development identity outside the local environment", () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  vi.stubEnv("GE_ENVIRONMENT_NAME", "production");
  expect(workosEnabled).toThrow("local-only");
});

it.each(["http://public.test", "https://secret:password@api.test", "https://api.test/path", "https://api.test/?token=secret"])("rejects unsafe server origin %s", (origin) => {
  vi.stubEnv("GE_API_INTERNAL_URL", origin);
  expect(authConfiguration).toThrow();
});
