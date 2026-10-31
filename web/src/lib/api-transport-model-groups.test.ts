// @vitest-environment node
import { describe, expect, it, vi } from "vitest";

import { forwardApiKeyRequest, forwardAuthenticatedRequest, forwardDevHeaderRequest } from "./api-transport";

const configuration = { origin: "https://ge.test", upstream: "https://api.internal.test" };
const requestBytes = 5 * 1024 * 1024;
const lanes = [
  ["custom-benchmarks", ""], ["datasets", "custom"], ["datasets", "public"],
] as const;
const actions = [["POST", "preview"], ["PUT", "settings"]] as const;
const cases = lanes.flatMap(([owner, kind]) => {
  /** Pair each audience with both model setup mutations. */
  return actions.map(([method, suffix]) => {
    /** Retain the method and suffix together for exact route matching. */
    return { owner, kind, method, suffix };
  });
});
const bridges = [forwardAuthenticatedRequest, forwardDevHeaderRequest];

/** Consume the forwarded stream exactly as an upstream fetch would before responding. */
function upstream() {
  return vi.fn<typeof fetch>().mockImplementation(async (_url, init) => {
    /** Read the forwarded bytes before returning an upstream result. */
    await new Response(init?.body).arrayBuffer();
    return new Response(null, { status: 204 });
  });
}

describe("model-group request boundaries", () => {
  /** Cover all model setup audiences without changing other body policies. */
  it.each(cases)("bounds $owner $kind $method $suffix before and during forwarding", async ({ owner, kind, method, suffix }) => {
    /** Check declared and actual bytes for both session and development bridges. */
    for (const bridge of bridges) {
      for (const declared of ["oversized", "missing", "forged"]) {
        const fetcher = upstream();
        let pulled = 0;
        const body = new ReadableStream<Uint8Array>({
          pull(controller) {
            /** Cross the limit in a second chunk without constructing a larger buffer. */
            pulled += 1;
            controller.enqueue(new Uint8Array(pulled === 1 ? requestBytes : 1));
            if (pulled === 2) controller.close();
          },
        });
        const headers = new Headers({ origin: configuration.origin });
        if (declared !== "missing") headers.set("content-length", declared === "oversized" ? String(requestBytes + 1) : "1");
        const request = new Request(`https://ge.test/api/ge/${owner}/owner/leaderboard/model-groups/${suffix}?kind=${kind}`, {
          method, headers, body, duplex: "half",
        } as RequestInit);
        const response = await bridge(request, [owner, "owner", "leaderboard", "model-groups", suffix], configuration, "identity", fetcher);
        expect(response.status).toBe(413);
        if (declared === "oversized") expect(fetcher).not.toHaveBeenCalled();
        else expect(fetcher).toHaveBeenCalledOnce();
        await body.cancel().catch(() => {
          /** A forwarded stream is already closed or held by the upstream reader. */
          return undefined;
        });
      }
    }
  });

  it.each(cases)("forwards ordinary $owner $kind $method $suffix bodies unchanged", async ({ owner, kind, method, suffix }) => {
    /** Keep ordinary request bytes and audience query parameters intact. */
    const payload = JSON.stringify({ version: "current", task_ids: [], groups: [] });
    for (const bridge of bridges) {
      const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url, init) => {
        /** Inspect the exact payload and audience sent to the API. */
        expect(await new Response(init?.body).text()).toBe(payload);
        expect(new URL(String(url)).searchParams.get("kind")).toBe(kind);
        return new Response(null, { status: 204 });
      });
      const request = new Request(`https://ge.test/?kind=${kind}`, {
        method, headers: { origin: configuration.origin }, body: payload,
      });
      const response = await bridge(request, [owner, "owner", "leaderboard", "model-groups", suffix], configuration, "identity", fetcher);
      expect(response.status).toBe(204);
    }
  });

  it("keeps Standard settings and unrelated model-group methods at their existing cap", async () => {
    /** Restrict the new cap to the existing model preview and save mutations. */
    for (const [method, group, suffix] of [["PUT", "settings", ""], ["POST", "model-groups", "settings"], ["PUT", "model-groups", "preview"]]) {
      const path = ["datasets", "owner", "leaderboard", group, ...(suffix ? [suffix] : [])];
      const request = new Request("https://ge.test/", {
        method, headers: { origin: configuration.origin, "content-length": String(requestBytes + 1) }, body: "unchanged",
      });
      expect((await forwardAuthenticatedRequest(request, path, configuration, "identity", upstream())).status).toBe(204);
    }
  });

  it("retains the API-key bridge's stricter one MiB cap", async () => {
    /** Keep unverified API-key requests under the existing smaller budget. */
    const fetcher = upstream();
    const request = new Request("https://ge.test/", {
      method: "POST", headers: { "content-length": String(1024 * 1024 + 1) }, body: "body",
    });
    expect((await forwardApiKeyRequest(request, ["datasets", "owner", "leaderboard", "model-groups", "preview"], configuration, "key", fetcher)).status).toBe(413);
    expect(fetcher).not.toHaveBeenCalled();
  });
});
