// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));
vi.mock("next/server", () => ({ connection: vi.fn(async () => undefined) }));

import { connection } from "next/server";
import { SIGN_IN_UNAVAILABLE } from "./auth-config";
import { authenticatedIdentity } from "./auth-session";

afterEach(() => vi.clearAllMocks());

it("refuses instead of naming a viewer, as this build signs nobody in", async () => {
  await expect(authenticatedIdentity()).rejects.toThrow(SIGN_IN_UNAVAILABLE);
});

it("waits for a real request first, so a page prerendered with OIDC configured never reaches the refusal", async () => {
  const prerender = new Error("prerendering stops here");
  vi.mocked(connection).mockRejectedValueOnce(prerender);
  await expect(authenticatedIdentity()).rejects.toBe(prerender);
});
