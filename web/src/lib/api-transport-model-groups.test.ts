// @vitest-environment node
import { describe, expect, it, vi } from "vitest";

import { forwardApiKeyRequest, forwardAuthenticatedRequest, forwardDevHeaderRequest } from "./api-transport";

const configuration = { origin: "https://ge.test", upstream: "https://api.internal.test" };
const requestBytes = 5 * 1024 * 1024;
const lanes = [
  ["custom-benchmarks", ""], ["datasets", "custom"], ["datasets", "public"],
] as const;
const actions = [["POST", "preview"], ["PUT", "settings"]] as const;
const cases = lanes.flatMap(
  /** Expands each audience across every model setup mutation. */
  ([owner, kind]) => {
    return actions.map(
      /** Retains the route fields for exact matching. */
      ([method, suffix]) => {
        return { owner, kind, method, suffix };
      },
    );
  },
);
const bridges = [forwardAuthenticatedRequest, forwardDevHeaderRequest];

/** Consume the forwarded stream exactly as an upstream fetch would before responding. */
function upstream() {
  return vi.fn<typeof fetch>().mockImplementation(
    /** Reads forwarded bytes before returning an upstream result. */
    async (_url, init) => {
      await new Response(init?.body).arrayBuffer();
      return new Response(null, { status: 204 });
    },
  );
}

describe(
  "model-group request boundaries",
  /** Groups the admission and forwarding boundary cases. */
  () => {
    it.each(cases)(
      "bounds $owner $kind $method $suffix before and during forwarding",
      /** Checks declared and streamed byte limits for both trusted bridges. */
      async ({ owner, kind, method, suffix }) => {
        for (const bridge of bridges) {
          for (const declared of ["oversized", "missing", "forged"]) {
            const fetcher = upstream();
            let pulled = 0;
            const body = new ReadableStream<Uint8Array>({
              /** Emits two chunks so streaming enforcement crosses the cap. */
              pull(controller) {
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
            await body.cancel().catch(
              /** Ignores cancellation after the upstream reader has taken the stream. */
              () => {
                return undefined;
              },
            );
          }
        }
      },
    );

    it.each(cases)(
      "forwards ordinary $owner $kind $method $suffix bodies unchanged",
      /** Preserves ordinary request bytes and audience query parameters. */
      async ({ owner, kind, method, suffix }) => {
        const payload = JSON.stringify({ version: "current", task_ids: [], groups: [] });
        for (const bridge of bridges) {
          const fetcher = vi.fn<typeof fetch>().mockImplementation(
            /** Checks the exact payload and audience sent to the API. */
            async (url, init) => {
              expect(await new Response(init?.body).text()).toBe(payload);
              expect(new URL(String(url)).searchParams.get("kind")).toBe(kind);
              return new Response(null, { status: 204 });
            },
          );
          const request = new Request(`https://ge.test/?kind=${kind}`, {
            method, headers: { origin: configuration.origin }, body: payload,
          });
          const response = await bridge(request, [owner, "owner", "leaderboard", "model-groups", suffix], configuration, "identity", fetcher);
          expect(response.status).toBe(204);
        }
      },
    );

    it(
      "keeps Standard settings and unrelated model-group methods at their existing cap",
      /** Keeps the new cap on model preview and save mutations. */
      async () => {
        for (const [method, group, suffix] of [["PUT", "settings", ""], ["POST", "model-groups", "settings"], ["PUT", "model-groups", "preview"]]) {
          const path = ["datasets", "owner", "leaderboard", group, ...(suffix ? [suffix] : [])];
          const request = new Request("https://ge.test/", {
            method, headers: { origin: configuration.origin, "content-length": String(requestBytes + 1) }, body: "unchanged",
          });
          expect((await forwardAuthenticatedRequest(request, path, configuration, "identity", upstream())).status).toBe(204);
        }
      },
    );

    it(
      "retains the API-key bridge's stricter one MiB cap",
      /** Retains the smaller body budget for unverified API-key requests. */
      async () => {
        const fetcher = upstream();
        const request = new Request("https://ge.test/", {
          method: "POST", headers: { "content-length": String(1024 * 1024 + 1) }, body: "body",
        });
        expect((await forwardApiKeyRequest(request, ["datasets", "owner", "leaderboard", "model-groups", "preview"], configuration, "key", fetcher)).status).toBe(413);
        expect(fetcher).not.toHaveBeenCalled();
      },
    );
  },
);
