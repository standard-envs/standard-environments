// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
import { authConfiguration, isPublicPath, safeReturnPath, signInHref, workosEnabled } from "./auth-config";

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

it.each(["GE_WEB_ORIGIN", "GE_API_INTERNAL_URL"] as const)("requires explicit %s outside local development", (name) => {
  vi.stubEnv("GE_ENVIRONMENT_NAME", "production");
  vi.stubEnv("GE_WEB_ORIGIN", "https://app.test");
  vi.stubEnv("GE_API_INTERNAL_URL", "https://api.test");
  vi.stubEnv(name, undefined);
  expect(authConfiguration).toThrow(`${name} is required`);
  vi.stubEnv(name, " ");
  expect(authConfiguration).toThrow(`${name} is required`);
});

it("retains loopback defaults for local development", () => {
  vi.stubEnv("GE_ENVIRONMENT_NAME", "local");
  vi.stubEnv("GE_WEB_ORIGIN", undefined);
  vi.stubEnv("GE_API_INTERNAL_URL", undefined);
  expect(authConfiguration()).toEqual({ origin: "http://localhost:3000", upstream: "http://localhost:8001" });
});

it("accepts explicit deployment origins", () => {
  vi.stubEnv("GE_ENVIRONMENT_NAME", "production");
  vi.stubEnv("GE_WEB_ORIGIN", "https://app.test");
  vi.stubEnv("GE_API_INTERNAL_URL", "https://api.test");
  expect(authConfiguration()).toEqual({ origin: "https://app.test", upstream: "https://api.test" });
});

it.each(["/benchmarks", "/benchmarks/abc-123", "/benchmarks/abc?view=runs"])("lets a visitor open %s", (path) => {
  expect(isPublicPath(path)).toBe(true);
});

it.each(["/", "/tasks", "/runs", "/benchmarks-admin", "/benchmarks/abc/tasks", "/settings"])("keeps %s behind sign-in", (path) => {
  expect(isPublicPath(path)).toBe(false);
});

it("sends a visitor to the sign-in screen with the page they wanted", () => {
  expect(signInHref("/runs?group=7")).toBe("/auth/sign-in?returnTo=%2Fruns%3Fgroup%3D7");
});
