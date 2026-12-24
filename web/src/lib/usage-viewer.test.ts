// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";

const cookieStore = new Map<string, string>();
vi.mock("next/headers", () => ({
  cookies: vi.fn(async () => ({
    get: (name: string) => (cookieStore.has(name) ? { name, value: cookieStore.get(name)! } : undefined),
  })),
}));

import { devUserCookieName } from "@/lib/identity-store";
import { usageViewer } from "./usage-viewer";

afterEach(() => {
  vi.unstubAllEnvs();
  cookieStore.clear();
});

/** A beacon as the browser posts it, to the host it addressed. */
const beacon = (host: string) => new Request(`http://${host}/api/usage/page-views`, { method: "POST", headers: { host } });

it("names the role switcher's user on the local dev bridge", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  cookieStore.set(devUserCookieName("3092"), "dev-admin");

  expect(await usageViewer(beacon("localhost:3092"))).toBe("dev-admin");
  expect(await usageViewer(beacon("localhost:3000"))).toBe("dev-contributor");
});

it("names nobody for a caller that is not on loopback", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");

  expect(await usageViewer(beacon("ge.example.com"))).toBeNull();
});

it("never falls back to the development user when OIDC is configured", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  cookieStore.set(devUserCookieName("3092"), "dev-admin");

  expect(await usageViewer(beacon("localhost:3092"))).toBeNull();
});
