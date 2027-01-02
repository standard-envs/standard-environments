import { unstable_doesMiddlewareMatch } from "next/experimental/testing/server";
import { afterEach, describe, expect, it, vi } from "vitest";

import { SIGN_IN_UNAVAILABLE } from "@/lib/auth-config";

describe("proxy", () => {
  afterEach(() => vi.unstubAllEnvs());

  it("lets a request through under the local development identity", async () => {
    vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
    vi.stubEnv("GE_ENVIRONMENT_NAME", "local");
    const { proxy } = await import("./proxy");
    expect(proxy().headers.get("x-middleware-next")).toBe("1");
  });

  it("refuses when OIDC is configured, as this build signs nobody in", async () => {
    vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
    const { proxy } = await import("./proxy");
    const response = proxy();
    expect(response.status).toBe(503);
    expect(response.headers.get("x-middleware-next")).toBeNull();
    expect(response.headers.get("cache-control")).toBe("no-store");
    expect(await response.text()).toBe(SIGN_IN_UNAVAILABLE);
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
    ["/api/ge/bundles/start-sheet", false],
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
    ["/api/ge/refinement/eval-artifacts/state-packs/demo.v1/save", false],
    ["/api/ge/refinement/eval-artifacts/state-packs/demo.v1/delete", true],
    ["/api/ge/refinement/eval-artifacts/state-items/demo.v1/save", false],
    ["/api/ge/refinement/eval-artifacts/state-items/demo.v1/save/more", true],
    ["/api/ge/refinement/eval-artifacts/state-items/demo.v1/delete", true],
    ["/api/ge/refinement/eval-artifacts/eval-plans/demo/save", true],
    ["/api/ge/workflows/w1/batches", false],
    ["/api/ge/workflows/w1/batches/2", true],
    ["/api/ge/workflows/w1/end", true],
    ["/api/ge/sandbox-setups", false],
    ["/api/ge/sandbox-setups/s1", true],
    ["/api/ge/sandbox-setups/s1/revisions", false],
    ["/api/ge/sandbox-setups/s1/revisions/1", true],
    ["/api/ge/sandbox-setups/s1/images", true],
    ["/api/ge/sandboxes/s1/carry-in", false],
    ["/api/ge/sandboxes", true],
    ["/api/ge/sandboxes/s1", true],
    ["/api/ge/sandboxes/s1/carry-in/extra", true],
    ["/api/ge/sandboxes/s1/delete", true],
    ["/api/ge/sandboxes/s1/ttl", true],
    ["/api/ge/refinement/eval-artifacts/state-packs/pack.v1/uploads", true],
    ["/api/ge/refinement/eval-artifacts/state-packs/pack.v1/uploads/u1/target", true],
    ["/api/ge/refinement/eval-artifacts/state-packs/pack.v1/uploads/u1/finalize", true],
    ["/api/ge/refinement/eval-artifacts/state-packs/pack.v1/uploads/u1/cancel", true],
    ["/api/ge/refinement/eval-artifacts/state-packs/pack.v1/uploads/u1/files/0", true],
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
    ["/api/internal/refinement/workflows/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/agent", false],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/notices", false],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/run", false],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/linear", false],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/linear/more", true],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/mcp", false],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/mcp/more", true],
    ["/api/internal/refinement/workflows/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/mcp", true],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/eval-inputs", false],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/eval-inputs/more", true],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/database", false],
    ["/api/internal/refinement/jobs/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/session", false],
    ["/api/internal/refinement/workflows/0b9c7a52-6d0e-4a55-9d0c-2f6f0d1f7f10/database", true],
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
