import { afterEach, describe, expect, it, vi } from "vitest";

import { agentCatalogFromWire, fetchAgentCatalog } from "./agent-catalog-client";

afterEach(() => vi.unstubAllGlobals());

const ENTRY = {
  id: "archipelago-loop",
  name: "Archipelago Loop",
  family: "archipelago",
  origin: "benchmark_native",
  description:
    "Direct Harbor loop policy with bounded turns and usage accounting; it uses Harbor shell execution when task MCP is absent, or a nonempty task-provided stdio MCP catalog when configured.",
  upstream_url: "https://github.com/Mercor-Intelligence/archipelago",
  upstream_revision: "5782671c5bfefb154fd13210b21705feb29e38f0",
  source_paths: ["agents/runner/agents/loop_agent/main.py"],
  license: "Apache-2.0",
  benchmark_ids: ["apex-agents"],
  status: "adapting",
  blockers: [
    "Direct registry admission and bounded real-model/GUI qualification remain pending.",
  ],
  runtime_requirements: [
    "Harbor BaseAgent direct policy",
    "Harbor shell execution when task MCP is absent, or a nonempty task-provided stdio MCP catalog",
    "Configured model route",
  ],
  docs_path: "okf/agents/README.md",
  evidence: [
    "https://github.com/Mercor-Intelligence/archipelago/blob/5782671c5bfefb154fd13210b21705feb29e38f0/agents/runner/agents/loop_agent/main.py",
  ],
  variants: [],
};

describe("fetchAgentCatalog", () => {
  it("uses the authenticated bridge without browser identity headers and preserves cancellation and metadata", async () => {
    const fetcher = vi.fn().mockResolvedValue(
      Response.json({ schema_version: 1, items: [ENTRY] }),
    );
    vi.stubGlobal("fetch", fetcher);
    const signal = new AbortController().signal;

    const catalog = await fetchAgentCatalog(signal);

    expect(fetcher).toHaveBeenCalledWith("/api/ge/agents/catalog", {
      method: "GET",
      signal,
    });
    expect(catalog.items[0]).toMatchObject({
      id: ENTRY.id,
      status: "adapting",
      upstreamRevision: ENTRY.upstream_revision,
      sourcePaths: ENTRY.source_paths,
      blockers: ENTRY.blockers,
      benchmarkIds: ENTRY.benchmark_ids,
      runtimeRequirements: ENTRY.runtime_requirements,
      docsPath: ENTRY.docs_path,
      license: ENTRY.license,
      variants: ENTRY.variants,
    });
    expect(catalog.items[0]).not.toHaveProperty("state");
  });

  it("decodes source availability identically for both catalog transports", async () => {
    const payload = { schema_version: 1, items: [{ ...ENTRY, original_unavailable: "Not public", adapter_unavailable: null }] };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json(payload)));
    const row = agentCatalogFromWire(payload);
    expect(row.items[0]).toMatchObject({ originalUnavailable: "Not public", adapterUnavailable: null });
    expect(await fetchAgentCatalog()).toEqual(row);
  });

  it("accepts optional native metadata", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        Response.json({
          schema_version: 1,
          items: [
            {
              id: "codex",
              name: "codex",
              origin: "harbor_native",
              status: "discovered",
            },
          ],
        }),
      ),
    );

    expect((await fetchAgentCatalog()).items[0]).toMatchObject({
      family: "Harbor",
      upstreamUrl: null,
      evidence: [],
      blockers: [],
    });
  });

  it("surfaces denied and unavailable endpoints without returning an empty catalog", async () => {
    for (const status of [403, 404, 500]) {
      vi.stubGlobal(
        "fetch",
        vi.fn().mockResolvedValue(
          Response.json({ detail: "Catalog unavailable" }, { status }),
        ),
      );

      await expect(fetchAgentCatalog()).rejects.toMatchObject({ message: "Catalog unavailable", status });
    }
  });

  it("rejects malformed responses and unsupported schema versions", async () => {
    for (const body of [
      { schema_version: 2, items: [] },
      {
        schema_version: 1,
        items: [{ ...ENTRY, status: "ready" }],
      },
      {
        schema_version: 1,
        items: [{ ...ENTRY, id: "Invalid ID" }],
      },
    ]) {
      vi.stubGlobal(
        "fetch",
        vi.fn().mockResolvedValue(Response.json(body)),
      );

      await expect(fetchAgentCatalog()).rejects.toThrow();
    }
  });
});
