// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
import { authConfiguration, openSignUpEnabled, safeReturnPath, signInHref, signUpHref, workosEnabled } from "./auth-config";

afterEach(() => vi.unstubAllEnvs());

it.each(["//attacker.test", "/\\attacker.test", "https://attacker.test", "/auth/sign-in", "/\nattacker"])("rejects unsafe return path %s", (path) => {
  expect(safeReturnPath(path)).toBe("/benchmarks");
});

it.each([null, ""])("defaults a missing return path %s to benchmarks", (path) => {
  expect(safeReturnPath(path)).toBe("/benchmarks");
});

it.each(["/benchmarks?domain=finance", "/runs?group=7"])("retains a local return path %s", (path) => {
  expect(safeReturnPath(path)).toBe(path);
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

it("sends a signed-out caller to the sign-in screen with the page they wanted", () => {
  expect(signInHref("/runs?group=7")).toBe("/auth/sign-in?returnTo=%2Fruns%3Fgroup%3D7");
});

it("starts sign-up with a safe return path", () => {
  expect(signUpHref("/runs?group=7")).toBe("/auth/start?screen=sign-up&returnTo=%2Fruns%3Fgroup%3D7");
  expect(signUpHref("//attacker.test")).toBe("/auth/start?screen=sign-up&returnTo=%2Fbenchmarks");
});

it.each([
  [undefined, false],
  ["", false],
  ["false", false],
  ["FALSE", false],
  ["yes", false],
  ["1", false],
  ["true", true],
  [" TRUE ", true],
] as const)("reads GE_WEB_OPEN_SIGN_UP=%j as %s", (value, expected) => {
  vi.stubEnv("GE_WEB_OPEN_SIGN_UP", value);
  expect(openSignUpEnabled()).toBe(expected);
});
