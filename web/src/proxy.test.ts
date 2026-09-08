import { NextRequest } from "next/server";
import { beforeEach, describe, expect, it, vi } from "vitest";

const authkitProxy = vi.fn<(options: Record<string, unknown>) => () => Response>(() => () => new Response(null));
vi.mock("@workos-inc/authkit-nextjs", () => ({ authkitProxy }));

/**
 * Devin (PR 239): the access token is consumed only server-side (`withAuth()` in
 * route handlers), so the proxy must never mirror it into a browser-readable
 * cookie via `eagerAuth`.
 */
describe("proxy", () => {
  beforeEach(() => {
    process.env.GE_IDENTITY__BACKEND = "oidc";
    process.env.GE_ENVIRONMENT_NAME = "local";
    authkitProxy.mockClear();
  });

  it("keeps the access token server-side: no eager auth cookie", async () => {
    const { proxy } = await import("./proxy");
    const request = new NextRequest("http://localhost:3000/tasks?page=2");
    proxy(request, {} as never);
    expect(authkitProxy).toHaveBeenCalledTimes(1);
    const [options] = authkitProxy.mock.calls[0];
    expect(options.redirectUri).toBe("http://localhost:3000/auth/callback");
    expect(options).not.toHaveProperty("eagerAuth");
  });
});
