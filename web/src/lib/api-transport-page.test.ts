// @vitest-environment node
import { describe, expect, it, vi } from "vitest";
import { forwardApiKeyRequest, forwardAuthenticatedRequest, forwardBearerRequest, forwardDevHeaderRequest } from "./api-transport";

const configuration = { origin: "https://ge.test", upstream: "https://api.internal.test" };

type Bridge = (request: Request, fetcher: typeof fetch) => Promise<Response>;
/** Each bridge as its route calls it, so one case runs against all four forward functions. */
const BRIDGES: Record<string, Bridge> = {
  authenticated: (request, fetcher) => forwardAuthenticatedRequest(request, ["runs"], configuration, "token", fetcher),
  "api key": (request, fetcher) => forwardApiKeyRequest(request, ["runs"], configuration, "ge-sk-0123456789ab.secret", fetcher),
  "dev header": (request, fetcher) => forwardDevHeaderRequest(request, ["runs"], configuration, "dev-admin", fetcher),
  bearer: (request, fetcher) => forwardBearerRequest(request, ["runs"], configuration, null, fetcher),
};

/** The headers one bridge sent upstream for a request with these headers. */
async function sent(bridge: Bridge, headers: Record<string, string>): Promise<Headers> {
  const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response("{}"));
  await bridge(new Request("https://ge.test/api/ge/runs?limit=50", { headers }), fetcher);
  return new Headers(fetcher.mock.calls[0][1]?.headers);
}

describe.each(Object.entries(BRIDGES))("the %s bridge", (_name, bridge) => {
  it("forwards the pathname and view of the page that asked", async () => {
    const headers = await sent(bridge, { referer: "https://ge.test/benchmarks/custom/abc?view=leaderboard" });
    expect([headers.get("x-ge-page"), headers.get("x-ge-view")]).toEqual(["/benchmarks/custom/abc", "leaderboard"]);
  });

  it("forwards a Settings section as the view", async () => {
    const headers = await sent(bridge, { referer: "https://ge.test/settings?section=plugins" });
    expect([headers.get("x-ge-page"), headers.get("x-ge-view")]).toEqual(["/settings", "plugins"]);
  });

  it("forwards neither with no Referer, and never the browser's own labels", async () => {
    const headers = await sent(bridge, { "x-ge-page": "/forged", "x-ge-view": "forged" });
    expect([headers.get("x-ge-page"), headers.get("x-ge-view")]).toEqual([null, null]);
  });

  it("forwards no other query parameter of the page", async () => {
    const headers = await sent(bridge, { referer: "https://ge.test/runs?q=private-search&status=failed&view=runs#frag" });
    expect([...headers.values()].join(" ")).not.toMatch(/private-search|failed|frag|status/);
    expect([headers.get("x-ge-page"), headers.get("x-ge-view")]).toEqual(["/runs", "runs"]);
  });
});
