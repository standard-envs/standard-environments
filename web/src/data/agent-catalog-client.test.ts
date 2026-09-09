import { afterEach, describe, expect, it, vi } from "vitest";

import { fetchAgentCatalog } from "./agent-catalog-client";

afterEach(() => vi.unstubAllGlobals());

const ENTRY = {
  id: "archipelago/loop", name: "Archipelago Loop", family: "Archipelago",
  origin: "benchmark_native", status: "adapting",
  upstream_url: "https://github.com/Mercor-Intelligence/archipelago",
  upstream_revision: "reviewed-commit", source_paths: ["agents/runner/agents/loop.py"],
  benchmark_ids: ["apex-agents"], blockers: ["Runtime proof pending"],
  runtime_requirements: ["MCP endpoints"], docs_path: "okf/agents/archipelago.md", evidence: [],
  variants: ["loop", "react"],
};

describe("fetchAgentCatalog", () => {
  it("uses the authenticated bridge without browser identity headers and preserves cancellation and metadata", async () => {
    const fetcher = vi.fn().mockResolvedValue(Response.json({ schema_version: 1, items: [ENTRY] }));
    vi.stubGlobal("fetch", fetcher);
    const signal = new AbortController().signal;

    const catalog = await fetchAgentCatalog(signal);

    expect(fetcher).toHaveBeenCalledWith("/api/ge/agents/catalog", {
      method: "GET", signal,
    });
    expect(catalog.items[0]).toMatchObject({
      id: ENTRY.id, status: "adapting", upstreamRevision: "reviewed-commit",
      sourcePaths: ENTRY.source_paths, blockers: ENTRY.blockers, benchmarkIds: ENTRY.benchmark_ids,
      variants: ENTRY.variants,
    });
    expect(catalog.items[0]).not.toHaveProperty("state");
  });

  it("accepts optional native metadata", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({ schema_version: 1, items: [
      { id: "codex", name: "Codex", origin: "harbor_native", status: "discovered" },
    ] })));
    expect((await fetchAgentCatalog()).items[0]).toMatchObject({
      family: "Harbor", upstreamUrl: null, evidence: [], blockers: [],
    });
  });

  it("surfaces denied and unavailable endpoints without returning an empty catalog", async () => {
    for (const status of [403, 404, 500]) {
      vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({ detail: "Catalog unavailable" }, { status })));
      await expect(fetchAgentCatalog()).rejects.toThrow("Catalog unavailable");
    }
  });

  it("rejects malformed responses and unsupported schema versions", async () => {
    for (const body of [{ schema_version: 2, items: [] }, { schema_version: 1, items: [{ ...ENTRY, status: "ready" }] }]) {
      vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json(body)));
      await expect(fetchAgentCatalog()).rejects.toThrow();
    }
  });
});
