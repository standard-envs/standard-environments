import { NextRequest } from "next/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const authHandler = vi.fn<(request: NextRequest, event: unknown) => Response>(() => new Response(null));
const authkitProxy = vi.fn<(options: Record<string, unknown>) => typeof authHandler>(() => authHandler);
vi.mock("@workos-inc/authkit-nextjs", () => ({ authkitProxy }));

// Devin (PR 239): the token is consumed server-side only (`withAuth()`), so the
// proxy must never mirror it into a browser-readable cookie via `eagerAuth`.
describe("proxy", () => {
  beforeEach(() => {
    vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
    vi.stubEnv("GE_ENVIRONMENT_NAME", "local");
    vi.stubEnv("GE_WEB_ORIGIN", "http://localhost:3000");
    authkitProxy.mockClear();
    authHandler.mockClear();
  });

  afterEach(() => vi.unstubAllEnvs());

  it.each(["/tasks/other?private=true", "https://attacker.invalid/stolen", "/auth/callback?code=forged"])("derives the protected return path from the request instead of spoofed headers: %s", async (spoofed) => {
    const { proxy } = await import("./proxy");
    const path = "/tasks/123?tab=history&filter=a%2Fb";
    const request = new NextRequest(`http://localhost:3000${path}`, { headers: { "x-ge-return-to": spoofed, "x-url": spoofed } });
    proxy(request, {} as never);
    expect(authHandler.mock.calls[0][0].headers.get("x-ge-return-to")).toBe(path);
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
