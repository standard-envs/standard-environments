import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ZERO_PENDING } from "@/lib/zero-connection";
import { useAgentCatalog } from "./agent-catalog-hooks";

const zero = vi.hoisted(/** What the replica answers the catalog read with. */ () => ({ rows: undefined as unknown }));
vi.mock("@/lib/zero-reads", /** The replica's catalog read, as each test sets it. */ () => ({
  useZeroHarnessCatalog: /** Answer with the rows the test set. */ () => zero.rows,
}));

const ITEM = {
  id: "claude-code", name: "claude-code", family: "harbor", origin: "harbor_native",
  description: "Original source is not cataloged here. The Harbor adapter is available.",
  upstream_url: "https://github.com/example/harbor", upstream_revision: "abc", source_paths: [], license: "MIT",
  benchmark_ids: [], status: "discovered", blockers: [], runtime_requirements: [], evidence: [], docs_path: "docs.md", variants: [],
};
const REASON = "Original implementation source is not available here.";
let fetcher: ReturnType<typeof vi.fn>;

beforeEach(/** Serve REST's answer, recording each request. */ () => {
  fetcher = vi.fn(async () => Response.json({ schema_version: 1, items: [{ ...ITEM, name: "From REST" }] }));
  vi.stubGlobal("fetch", fetcher);
});
afterEach(/** Restore fetch. */ () => vi.unstubAllGlobals());

/** Read the catalog hook inside a fresh query client. */
function readCatalog() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return renderHook(() => useAgentCatalog("owner"), {
    wrapper: /** Provide the query client. */ ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
}

it("answers from the stored rows and never asks REST", /** A synced catalog makes no /agents/catalog request. */ async () => {
  zero.rows = [{ id: "claude-code", position: 0, item: ITEM, originalUnavailable: REASON, adapterUnavailable: null }];
  const { result } = readCatalog();
  expect(result.current.isPending).toBe(false);
  expect(result.current.data?.items).toMatchObject([{ id: "claude-code", originalUnavailable: REASON, adapterUnavailable: null }]);
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(fetcher).not.toHaveBeenCalled();
});

it("waits for a replica that will answer, asking REST nothing meanwhile", /** A pending replica keeps the page loading. */ async () => {
  zero.rows = ZERO_PENDING;
  const { result } = readCatalog();
  expect(result.current.isPending).toBe(true);
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(fetcher).not.toHaveBeenCalled();
});

it.each([
  ["no replica", undefined],
  ["a withdrawn replica", { zeroReadRevokedAt: 1 }],
  ["a row the wire shape refuses", [{ id: "claude-code", position: 0, item: { ...ITEM, status: "unknown" } }]],
])("asks REST with %s", /** Without usable rows, REST answers as before. */ async (_, rows) => {
  zero.rows = rows;
  const { result } = readCatalog();
  await waitFor(/** REST's entry is shown. */ () => expect(result.current.data?.items[0]?.name).toBe("From REST"));
  expect(fetcher).toHaveBeenCalledWith("/api/ge/agents/catalog", expect.anything());
});
