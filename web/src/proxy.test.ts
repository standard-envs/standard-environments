import { unstable_doesMiddlewareMatch } from "next/experimental/testing/server";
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

describe("proxy matcher", () => {
  it.each([
    ["/api/ge/harnesses/versions", false],
    ["/api/ge/harnesses/versions/v1", true],
    ["/api/ge/mcp-catalog/servers", false],
    ["/api/ge/mcp-catalog/servers/x", true],
    ["/api/ge/mcp-catalog", true],
    ["/api/ge/bundles", false],
    ["/api/ge/skill-overlays", false],
    ["/api/ge/docs/images", false],
    ["/api/ge/docs/images/a123", true],
    ["/api/ge/rounds/r1/analyses", false],
    ["/api/ge/analyses", false],
    ["/api/ge/analyses/a1", true],
    // No longer an upload route: its only caller was the removed Skill2Env tile, and no CLI or
    // key client posts there (cli/ never named it), so the API route can stay until its removal PR.
    ["/api/ge/skill2env/sources/upload", true],
    ["/api/ge/uploads/s1/files/3", false],
    ["/api/ge/uploads/s1/files/x", true],
    ["/api/ge/uploads/s1/files/3/more", true],
    ["/api/ge/workflows/w1/batches", false],
    ["/api/ge/workflows/w1/batches/2", true],
    ["/api/ge/workflows/w1/end", true],
    ["/api/ge/sandbox-setups", false],
    ["/api/ge/sandbox-setups/s1", true],
    ["/api/ge/sandbox-setups/s1/revisions", false],
    ["/api/ge/sandbox-setups/s1/revisions/1", true],
    ["/api/ge/sandbox-setups/s1/images", true],
    ["/api/ge/uploads", true],
    ["/api/ge/uploads/s1/finalize", true],
    ["/api/ge/bundles/abc", true],
    ["/api/ge/rounds/r1/analyses/a1", true],
    ["/api/ge/tasks", true],
    ["/api/ge/xbundles", true],
    ["/tasks", true],
    ["/icons", true],
    ["/opengraph-image/x", true],
    ["/", true],
  ])("skips exactly the bridge's upload routes, which Next would truncate: %s", async (url, matched) => {
    const { config } = await import("./proxy");
    const { isUploadRoute } = await import("@/lib/api-transport");
    expect(unstable_doesMiddlewareMatch({ config, url })).toBe(matched);
    expect(url.startsWith("/api/ge/") && isUploadRoute(url.slice("/api/ge/".length).split("/"))).toBe(!matched);
  });

  it.each([["/api/zero/authorize", true], ["/api/zero/token", true], ["/api/ge/sync/token", true]] as const)("exempts no Zero path now the authorization bridge is gone: %s", async (url, matched) => {
    const { config } = await import("./proxy");
    expect(unstable_doesMiddlewareMatch({ config, url })).toBe(matched);
  });

  it.each([["/api/blog/review/session", false], ["/api/blog/reviews/rounds", false], ["/api/blog/comments", false], ["/api/blogx/comments", true], ["/api/ge/blog/reviews", true]] as const)("exempts the public site's blog bridge, which brings its own token: %s", async (url, matched) => {
    const { config } = await import("./proxy");
    expect(unstable_doesMiddlewareMatch({ config, url })).toBe(matched);
  });

  it.each([["/api/workos/webhook", false], ["/api/workos/webhookx", true], ["/api/workos/webhook/more", true], ["/api/workos/other", true]] as const)("exempts only the WorkOS webhook relay, which WorkOS reaches with a signature and no session: %s", async (url, matched) => {
    const { config } = await import("./proxy");
    expect(unstable_doesMiddlewareMatch({ config, url })).toBe(matched);
  });

  it.each([
    ["/api/stripe/webhook", false],
    ["/api/stripe/webhookx", true],
    ["/api/stripe/webhook/more", true],
    ["/api/stripe/other", true],
  ] as const)("exempts the exact signed Stripe webhook route: %s", async (url, matched) => {
    const { config } = await import("./proxy");
    expect(unstable_doesMiddlewareMatch({ config, url })).toBe(matched);
  });

  it.each([["/api/slack/interactions", false], ["/api/slack/interactionsx", true], ["/api/slack/other", true]] as const)("exempts only the Slack button relay, which Slack reaches with a signature and no session: %s", async (url, matched) => {
    const { config } = await import("./proxy");
    expect(unstable_doesMiddlewareMatch({ config, url })).toBe(matched);
  });

  it.each([["/api/github/review-runners", false], ["/api/github/review-runnersx", true], ["/api/github/review-runners/more", true], ["/api/github/other", true]] as const)("exempts only the review runners' relay, which GitHub reaches with a signature and no session: %s", async (url, matched) => {
    const { config } = await import("./proxy");
    expect(unstable_doesMiddlewareMatch({ config, url })).toBe(matched);
  });

  it.each([["/api/github/repo-sources", false], ["/api/github/repo-sourcesx", true], ["/api/github/repo-sources/more", true]] as const)("exempts only the repo-sources relay, which GitHub reaches with a signature and no session: %s", async (url, matched) => {
    const { config } = await import("./proxy");
    expect(unstable_doesMiddlewareMatch({ config, url })).toBe(matched);
  });

  it.each([
    ["/api/internal/gateway/saved-keys", false],
    ["/api/internal/gateway/tailnet", true],
    ["/api/cli-proxy/abcd1234-1234-1234-1234-123456789abc/v1/messages", false],
    ["/api/cli-proxy/abcd1234-1234-1234-1234-123456789abc/v1beta/models/gemini-3.8-flash:generateContent", false],
    ["/api/cli-proxy/abcd1234-1234-1234-1234-123456789abc/v1beta/models/gemini-3.8-flash:streamGenerateContent", false],
    ["/api/cli-proxy/abcd1234-1234-1234-1234-123456789abc/v1beta/models/gemini-3.8-flash:countTokens", false],
    ["/api/cli-proxy/abcd1234-1234-1234-1234-123456789abc/v1beta/models/gemini-3.8-flash:embedContent", true],
    ["/api/cli-proxy/abcd1234-1234-1234-1234-123456789abc/v1beta/models/a/b:generateContent", true],
    ["/api/internal/gateway/tailnetx", true],
    ["/api/internal/gateway/saved-keysx", true],
    ["/api/internal/gateway/record-switch", false],
    ["/api/internal/gateway/record-switchx", true],
    ["/api/internal/gateway/other", true],
    ["/api/internal/refinement/jobs", false],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/github-token", false],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/finish", false],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/roles/some-role_2/access", false],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/roles/some-role_2/sign-in", false],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/roles/some-role_2", true],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/roles/a/b/access", true],
    ["/api/internal/refinement/workflows/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/github-token", false],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/notices", false],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/run", false],
    ["/api/internal/refinement/notices", false],
    ["/api/internal/refinement/notices/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10", true],
    ["/api/internal/refinement/workflows/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/notices", true],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10", true],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/other", true],
    ["/api/internal/refinement/gateway/saved-keys", true],
    ["/api/internal/refinement", true],
    ["/api/internal/refinementx/jobs", true],
  ] as const)("exempts only the relays that bring their own token and no session: %s", async (url, matched) => {
    const { config } = await import("./proxy");
    expect(unstable_doesMiddlewareMatch({ config, url })).toBe(matched);
  });

  it.each(["/favicon.ico", "/icon", "/opengraph-image"])("skips the public brand image a signed-out crawler fetches: %s", async (url) => {
    const { config } = await import("./proxy");
    expect(unstable_doesMiddlewareMatch({ config, url })).toBe(false);
  });

  it("pins the static proxy matcher to CORE_PROXY_EXCLUSIONS and composes extra exclusions", /** Verify the static matcher matches the shared builder and extra private exclusions skip only their routes. */ async () => {
    const { config } = await import("./proxy");
    const { CORE_PROXY_EXCLUSIONS, buildProxyMatcher } = await import("@/lib/proxy-matcher");
    expect(new Set(CORE_PROXY_EXCLUSIONS).size).toBe(CORE_PROXY_EXCLUSIONS.length);
    expect(config.matcher).toEqual([buildProxyMatcher()]);
    const composed = { matcher: [buildProxyMatcher(["api/private/probe$"])] };
    expect(unstable_doesMiddlewareMatch({ config: composed, url: "/api/private/probe" })).toBe(false);
    expect(unstable_doesMiddlewareMatch({ config: composed, url: "/api/private/probe/more" })).toBe(true);
    expect(unstable_doesMiddlewareMatch({ config: composed, url: "/api/private/other" })).toBe(true);
    expect(unstable_doesMiddlewareMatch({ config, url: "/api/private/probe" })).toBe(true);
  });
});
