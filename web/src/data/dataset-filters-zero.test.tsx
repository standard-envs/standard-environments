import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createQueryClient } from "@/lib/query-client";
import { ZERO_PENDING } from "@/lib/zero-connection";
import type { ZeroDatasetFacetCountsSnapshot, ZeroDatasetFacetsSnapshot, ZeroDatasetPublication } from "@/lib/zero-reads";
import * as datasetApi from "./dataset-client";
import { splitSearchWords } from "./dataset-facets-zero";
import { queryKeys, useDatasetFacets, useDatasets } from "./hooks";
import { BUNDLED_TAXONOMY_REGISTRY } from "./taxonomy-registry";

const replica = vi.hoisted(/** Hold mutable mocked Zero answers for Library list, facet summary, and facet count hooks. */ () => ({
  list: undefined as unknown,
  facets: undefined as unknown,
  facetCounts: undefined as unknown,
  searchWords: undefined as unknown,
  listEnabled: [] as boolean[],
  facetsEnabled: [] as boolean[],
  facetCountsCalls: [] as Array<{ domainKey: string | null; capabilityKey: string | null; enabled: boolean }>,
  searchWordsCalls: [] as Array<{ words: readonly string[]; enabled: boolean }>,
}));

vi.mock("@/lib/zero-reads", /** Replace only the dataset list, facets, and facet counts replica hooks. */ async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroDatasets: /** Return the controlled replica list answer. */ (enabled: boolean) => {
    replica.listEnabled.push(enabled);
    return enabled ? replica.list : undefined;
  },
  useZeroDatasetFacets: /** Return the controlled replica facets summary snapshot. */ (enabled: boolean) => {
    replica.facetsEnabled.push(enabled);
    return enabled ? replica.facets : undefined;
  },
  useZeroDatasetFacetCounts: /** Return the controlled replica single-select counts snapshot. */ (
    domainKey: string | null,
    capabilityKey: string | null,
    enabled: boolean,
  ) => {
    replica.facetCountsCalls.push({ domainKey, capabilityKey, enabled });
    return enabled ? replica.facetCounts : undefined;
  },
  useZeroDatasetSearchWords: /** Return the controlled per-word stored word-set matches. */ (words: readonly string[], enabled: boolean) => {
    replica.searchWordsCalls.push({ words, enabled });
    return enabled ? replica.searchWords : undefined;
  },
}));

const APEX_ID = "11111111-1111-4111-8111-111111111111";
const AGENCY_ID = "22222222-2222-4222-8222-222222222222";

/** Build one replicated canonical publication row with its legacy dataset relation. */
function zeroPublication(overrides: Partial<ZeroDatasetPublication> = {}): ZeroDatasetPublication {
  const datasetId = overrides.datasetId ?? APEX_ID;
  const name = overrides.name ?? "mercor/apex-agents";
  return {
    datasetId,
    name,
    version: "1.0.0",
    sourceRevisionKind: "release",
    sourceRevisionValue: "v1.0.0",
    converterName: "harbor-convert",
    converterVersion: "0.4.0",
    harborVersion: "0.2.1",
    sourceUpstream: "https://example.com/apex-agents",
    sourceDigest: "sha256:" + "a".repeat(64),
    sourcePublishedAt: Date.parse("2026-06-18T00:00:00Z"),
    licenseExpression: "Apache-2.0",
    licenseSource: "https://example.com/apex-agents/LICENSE",
    notices: ["Copyright 2026 Mercor"],
    createdAt: Date.parse("2026-07-01T12:00:00Z"),
    signedInScoredRunCount: 12,
    isCurrent: true,
    dataset: {
      datasetId,
      name,
      org: "mercor",
      taskCount: 48,
      description: "Financial analysis tasks.",
    },
    ...overrides,
  };
}

/** Build a healthy stored-facet summary Zero snapshot covering two current publications. */
function zeroFacetsSnapshot(overrides: Partial<ZeroDatasetFacetsSnapshot> = {}): ZeroDatasetFacetsSnapshot {
  const apex = zeroPublication({
    datasetId: APEX_ID,
    name: "mercor/apex-agents",
    dataset: { datasetId: APEX_ID, name: "mercor/apex-agents", org: "mercor", taskCount: 48, description: "Financial analysis tasks." },
  });
  const agency = zeroPublication({
    datasetId: AGENCY_ID,
    name: "gair/agency-bench",
    dataset: { datasetId: AGENCY_ID, name: "gair/agency-bench", org: "gair", taskCount: 24, description: "Clinical health workflows." },
  });
  return {
    publications: [apex, agency],
    pairs: [
      { pairId: 1, datasetId: APEX_ID, domainKey: "finance_accounting", domainLabel: "Finance & Accounting", capabilityKey: "data_analysis_modeling", capabilityLabel: "Data Analysis & Modeling" },
      { pairId: 2, datasetId: APEX_ID, domainKey: "finance_accounting", domainLabel: "Finance & Accounting", capabilityKey: "tool_api_use", capabilityLabel: "Tool & API Use" },
      { pairId: 3, datasetId: AGENCY_ID, domainKey: "health_medicine", domainLabel: "Health & Medicine", capabilityKey: "tool_api_use", capabilityLabel: "Tool & API Use" },
      { pairId: 4, datasetId: AGENCY_ID, domainKey: "software_computing", domainLabel: "Software & Computing", capabilityKey: "coding_software_maintenance", capabilityLabel: "Coding & Software Maintenance" },
    ],
    taxonomyVersion: BUNDLED_TAXONOMY_REGISTRY.version,
    summariesTaxonomyVersion: BUNDLED_TAXONOMY_REGISTRY.version,
    hasStaleMarks: false,
    hasSummaryStaleMarks: false,
    hasViewerOnlyStaleMarks: false,
    hasMalformedSummaries: false,
    viewerOnlyReady: true,
    viewerOnlyMemberCount: 0,
    ...overrides,
  };
}

/** Build a healthy narrowed single-select counts Zero snapshot covering two current publications. */
function zeroFacetCountsSnapshot(overrides: Partial<ZeroDatasetFacetCountsSnapshot> = {}): ZeroDatasetFacetCountsSnapshot {
  const apex = zeroPublication({
    datasetId: APEX_ID,
    name: "mercor/apex-agents",
    dataset: { datasetId: APEX_ID, name: "mercor/apex-agents", org: "mercor", taskCount: 48, description: "Financial analysis tasks." },
  });
  const agency = zeroPublication({
    datasetId: AGENCY_ID,
    name: "gair/agency-bench",
    dataset: { datasetId: AGENCY_ID, name: "gair/agency-bench", org: "gair", taskCount: 24, description: "Clinical health workflows." },
  });
  return {
    publications: [apex, agency],
    counts: [
      { countId: 1, datasetId: APEX_ID, domainKey: "finance_accounting", capabilityKey: null, taskCount: 30 },
      { countId: 2, datasetId: APEX_ID, domainKey: null, capabilityKey: "tool_api_use", taskCount: 18 },
      { countId: 3, datasetId: APEX_ID, domainKey: "finance_accounting", capabilityKey: "tool_api_use", taskCount: 14 },
      { countId: 4, datasetId: AGENCY_ID, domainKey: "health_medicine", capabilityKey: null, taskCount: 12 },
      { countId: 5, datasetId: AGENCY_ID, domainKey: null, capabilityKey: "tool_api_use", taskCount: 9 },
      { countId: 6, datasetId: AGENCY_ID, domainKey: "health_medicine", capabilityKey: "tool_api_use", taskCount: 7 },
    ],
    countsTaxonomyVersion: BUNDLED_TAXONOMY_REGISTRY.version,
    hasStaleMarks: false,
    hasCountStaleMarks: false,
    hasViewerOnlyStaleMarks: false,
    viewerOnlyReady: true,
    viewerOnlyMemberCount: 0,
    ...overrides,
  };
}

/** Provide a fresh React Query client with retries disabled. */
function makeWrapper() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Render children inside the isolated query client. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }
  return { client, Wrapper };
}

beforeEach(/** Reset controlled replica state before each test. */ () => {
  replica.list = undefined;
  replica.facets = undefined;
  replica.facetCounts = undefined;
  replica.searchWords = new Map();
  replica.listEnabled = [];
  replica.facetsEnabled = [];
  replica.facetCountsCalls = [];
  replica.searchWordsCalls = [];
});

afterEach(/** Restore spies after each test. */ () => {
  vi.restoreAllMocks();
});

describe("useDatasets Library search and taxonomy filters over Zero", /** Cover metadata search, single-select taxonomy counts, pending masking, and REST fallbacks. */ () => {
  it("uses REST for task-text search, multi-select taxonomy filters, and when Zero cannot answer", /** Verify REST fallback for searchTasks, multi-select taxonomy, and unavailable replica. */ async () => {
    replica.list = [zeroPublication()];
    replica.facetCounts = zeroFacetCountsSnapshot();
    const restCollection: datasetApi.DatasetCollection = {
      items: [{
        id: AGENCY_ID,
        org: "gair",
        name: "gair/agencybench",
        version: "1.0",
        taskCount: 30,
        scoredRunCount: 4,
        matchingTaskCount: 2,
        licenseExpression: "MIT",
        sourceRevision: "v1.0",
        description: null,
        sourcePublishedAt: null,
        derived: false,
      }],
      total: 1,
    };
    const fetch = vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(restCollection);
    const { Wrapper } = makeWrapper();

    const taskSearch = renderHook(
      /** Task-text search stays on Tantivy REST. */ () => useDatasets("dev-contributor", { q: "agency", searchTasks: true }),
      { wrapper: Wrapper },
    );
    await waitFor(/** Wait for task-text search REST answer. */ () => expect(taskSearch.result.current.data?.items[0]?.id).toBe(AGENCY_ID));
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(replica.listEnabled.at(-1)).toBe(false);
    expect(replica.facetCountsCalls.at(-1)).toEqual({ domainKey: null, capabilityKey: null, enabled: false });

    const multiDomain = renderHook(
      /** Multi-select taxonomy falls back to REST. */ () => useDatasets("dev-contributor", { domain: ["Finance & Accounting", "Health & Medicine"] }),
      { wrapper: Wrapper },
    );
    await waitFor(/** Wait for multi-select REST answer. */ () => expect(multiDomain.result.current.data?.items[0]?.id).toBe(AGENCY_ID));
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(replica.listEnabled.at(-1)).toBe(false);
    expect(replica.facetCountsCalls.at(-1)).toEqual({ domainKey: null, capabilityKey: null, enabled: false });

    const multiCap = renderHook(
      /** Two distinct capabilities across capability+category fall back to REST. */ () =>
        useDatasets("dev-contributor", { capability: ["Tool & API Use"], category: "Data Analysis & Modeling" }),
      { wrapper: Wrapper },
    );
    await waitFor(/** Wait for multi-capability REST answer. */ () => expect(multiCap.result.current.data?.items[0]?.id).toBe(AGENCY_ID));
    expect(fetch).toHaveBeenCalledTimes(3);

    replica.list = undefined;
    const fallback = renderHook(/** Fall back to REST when replica is absent. */ () => useDatasets("dev-contributor"), { wrapper: Wrapper });
    await waitFor(/** Wait for fallback REST answer. */ () => expect(fallback.result.current.data?.items[0]?.id).toBe(AGENCY_ID));
    expect(fetch).toHaveBeenCalledTimes(4);
  });

  it("answers metadata search from Zero with 0 REST calls and matchingTaskCount=null", /** Verify metadata-only q search matches every word across name, org, and description locally without REST. */ () => {
    const PARTIAL_ID = "00000000-0000-4000-8000-000000000003";
    replica.list = [
      zeroPublication({
        datasetId: APEX_ID,
        name: "mercor/apex-agents",
        signedInScoredRunCount: 12,
        dataset: { datasetId: APEX_ID, name: "mercor/apex-agents", org: "mercor", taskCount: 48, description: "Financial analysis tasks." },
      }),
      zeroPublication({
        datasetId: PARTIAL_ID,
        name: "gair/coding-bench",
        signedInScoredRunCount: 8,
        dataset: { datasetId: PARTIAL_ID, name: "gair/coding-bench", org: "gair", taskCount: 16, description: "Software coding tasks." },
      }),
      zeroPublication({
        datasetId: AGENCY_ID,
        name: "gair/agency-bench",
        signedInScoredRunCount: 5,
        dataset: { datasetId: AGENCY_ID, name: "gair/agency-bench", org: "gair", taskCount: 24, description: "Clinical health workflows." },
      }),
    ];
    const fetch = vi.spyOn(datasetApi, "fetchDatasets");
    const { Wrapper } = makeWrapper();

    const meta = renderHook(
      /** Multi-word case-insensitive search requires every word, excluding partial single-word matches. */ () => useDatasets("dev-contributor", { q: "GAIR clinical" }),
      { wrapper: Wrapper },
    );
    expect(meta.result.current.fromZero).toBe(true);
    expect(meta.result.current.data?.items.map(/** Extract matching ids. */ (item) => item.id)).toEqual([AGENCY_ID]);
    expect(meta.result.current.data?.items[0]?.matchingTaskCount).toBeNull();

    // Whitespace-only q with searchTasks=true behaves as unfiltered Zero read.
    const blankTaskSearch = renderHook(
      /** Blank q with searchTasks=true stays on Zero unfiltered list. */ () => useDatasets("dev-contributor", { q: "   ", searchTasks: true }),
      { wrapper: Wrapper },
    );
    expect(blankTaskSearch.result.current.fromZero).toBe(true);
    expect(blankTaskSearch.result.current.data?.total).toBe(3);
    expect(fetch).not.toHaveBeenCalled();
  });

  it("finds a benchmark by its stored word set over Zero with 0 REST calls, each word from metadata or the word set", /** Verify the page's one search matches task text and MCP names from Zero. */ () => {
    replica.list = [
      zeroPublication(),
      zeroPublication({
        datasetId: AGENCY_ID,
        name: "gair/agency-bench",
        dataset: { datasetId: AGENCY_ID, name: "gair/agency-bench", org: "gair", taskCount: 24, description: "Clinical health workflows." },
      }),
    ];
    replica.searchWords = new Map([["playwright", new Set([AGENCY_ID])], ["gair", new Set<string>()]]);
    const fetch = vi.spyOn(datasetApi, "fetchDatasets");
    const { Wrapper } = makeWrapper();

    const search = renderHook(
      /** "gair" matches Agency's org; "playwright" only its stored word set. */ () => useDatasets("dev-contributor", { q: "gair Playwright" }),
      { wrapper: Wrapper },
    );
    expect(search.result.current.fromZero).toBe(true);
    expect(search.result.current.data?.items.map(/** Extract matching ids. */ (item) => item.id)).toEqual([AGENCY_ID]);
    expect(search.result.current.data?.items[0]?.matchingTaskCount).toBeNull();
    expect(replica.searchWordsCalls.at(-1)).toEqual({ words: ["gair", "playwright"], enabled: true });
    expect(fetch).not.toHaveBeenCalled();
  });

  it("stays pending without REST while a word's stored word-set read is ZERO_PENDING", /** Verify a pending word read masks REST like the list read. */ () => {
    replica.list = [zeroPublication()];
    replica.searchWords = ZERO_PENDING;
    const fetch = vi.spyOn(datasetApi, "fetchDatasets");
    const { Wrapper } = makeWrapper();

    const pending = renderHook(/** Search while the word read is pending. */ () => useDatasets("dev-contributor", { q: "playwright" }), { wrapper: Wrapper });
    expect(pending.result.current.isPending).toBe(true);
    expect(pending.result.current.data).toBeUndefined();
    expect(fetch).not.toHaveBeenCalled();
  });

  it("masks cached REST cards and stays pending while single-select taxonomy Zero snapshot is ZERO_PENDING", /** Verify taxonomy-card ZERO_PENDING guard suppresses REST and cached data until Zero settles. */ () => {
    replica.facetCounts = ZERO_PENDING;
    const fetch = vi.spyOn(datasetApi, "fetchDatasets");
    const { client, Wrapper } = makeWrapper();
    const filters: datasetApi.DatasetFilters = { domain: "Finance & Accounting" };
    client.setQueryData<datasetApi.DatasetCollection>([...queryKeys.datasets("dev-contributor"), filters], {
      items: [{
        id: AGENCY_ID,
        org: "gair",
        name: "gair/agencybench",
        version: "1.0",
        taskCount: 30,
        scoredRunCount: 4,
        matchingTaskCount: 1,
        licenseExpression: "MIT",
        sourceRevision: "v1.0",
        description: null,
        sourcePublishedAt: null,
        derived: false,
      }],
      total: 1,
    });

    const hook = renderHook(/** Wait while single-select taxonomy Zero snapshot connects. */ () => useDatasets("dev-contributor", filters), { wrapper: Wrapper });
    expect(hook.result.current.isPending).toBe(true);
    expect(hook.result.current.data).toBeUndefined();
    expect(hook.result.current.fromZero).toBe(false);
    expect(fetch).not.toHaveBeenCalled();

    replica.facetCounts = zeroFacetCountsSnapshot();
    hook.rerender();
    expect(hook.result.current.isPending).toBe(false);
    expect(hook.result.current.fromZero).toBe(true);
    expect(hook.result.current.data?.items.map(/** Extract id and matching count. */ (item) => [item.id, item.matchingTaskCount])).toEqual([
      [APEX_ID, 30],
    ]);
    expect(replica.facetCountsCalls.at(-1)).toEqual({ domainKey: "finance_accounting", capabilityKey: null, enabled: true });
    expect(fetch).not.toHaveBeenCalled();
  });

  it("answers single-select taxonomy filters from Zero stored facet counts with exact matchingTaskCount and 0 REST calls", /** Verify single domain, single capability/category, pair, metadata+taxonomy, zero-hit, and guard fallbacks. */ async () => {
    replica.facetCounts = zeroFacetCountsSnapshot();
    const fetch = vi.spyOn(datasetApi, "fetchDatasets");
    const { Wrapper } = makeWrapper();

    // Single domain by label (and duplicate key+label spelling deduplicates to single-select).
    const byDomain = renderHook(
      /** Filter by single domain with duplicate label/key spellings. */ () =>
        useDatasets("dev-contributor", { domain: ["Finance & Accounting", "finance_accounting"] }),
      { wrapper: Wrapper },
    );
    expect(byDomain.result.current.fromZero).toBe(true);
    expect(byDomain.result.current.data?.items.map(/** Extract id and matching count. */ (i) => [i.id, i.matchingTaskCount])).toEqual([
      [APEX_ID, 30],
    ]);

    // Single capability via deprecated category alias (ordered by shared run count, date, then name).
    const byCap = renderHook(
      /** Filter by single capability label via category. */ () => useDatasets("dev-contributor", { category: "Tool & API Use" }),
      { wrapper: Wrapper },
    );
    expect(byCap.result.current.fromZero).toBe(true);
    expect(byCap.result.current.data?.items.map(/** Extract id and matching count. */ (i) => [i.id, i.matchingTaskCount])).toEqual([
      [AGENCY_ID, 9],
      [APEX_ID, 18],
    ]);

    // Single domain + single capability + metadata q combined.
    const byPairAndMeta = renderHook(
      /** Combine single domain, single capability, and metadata keyword. */ () =>
        useDatasets("dev-contributor", { q: "clinical", domain: "Health & Medicine", capability: "Tool & API Use" }),
      { wrapper: Wrapper },
    );
    expect(byPairAndMeta.result.current.fromZero).toBe(true);
    expect(byPairAndMeta.result.current.data?.items.map(/** Extract id and matching count. */ (i) => [i.id, i.matchingTaskCount])).toEqual([
      [AGENCY_ID, 7],
    ]);

    // Zero-hit single domain returns empty Zero collection with 0 REST calls.
    const zeroHit = renderHook(
      /** Zero-hit domain answers empty from Zero. */ () => useDatasets("dev-contributor", { domain: "Cybersecurity" }),
      { wrapper: Wrapper },
    );
    expect(zeroHit.result.current.fromZero).toBe(true);
    expect(zeroHit.result.current.data).toEqual({ items: [], total: 0 });
    expect(fetch).not.toHaveBeenCalled();

    // Rolling deploy (null countsTaxonomyVersion), stale marks, count stale marks, or viewerOnlyMemberCount > 0 fall back to REST.
    const restFallback: datasetApi.DatasetCollection = { items: [], total: 0 };
    fetch.mockResolvedValue(restFallback);

    replica.facetCounts = zeroFacetCountsSnapshot({ countsTaxonomyVersion: null });
    const unbuilt = renderHook(/** Unbuilt counts stamp falls back to REST. */ () => useDatasets("dev-contributor", { domain: "Health & Medicine" }), { wrapper: Wrapper });
    await waitFor(/** Unbuilt counts triggers REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(1));
    expect(unbuilt.result.current.fromZero).toBe(false);

    replica.facetCounts = zeroFacetCountsSnapshot({ hasStaleMarks: true });
    const stale = renderHook(/** Stale marks fall back to REST. */ () => useDatasets("dev-contributor", { domain: "Finance & Accounting" }), { wrapper: Wrapper });
    await waitFor(/** Stale marks trigger REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(2));
    expect(stale.result.current.fromZero).toBe(false);

    replica.facetCounts = zeroFacetCountsSnapshot({ hasCountStaleMarks: true });
    const countStale = renderHook(/** Count-only stale marks fall back to REST for cards even if pair marks were drained. */ () => useDatasets("dev-contributor", { domain: "Finance & Accounting" }), { wrapper: Wrapper });
    await waitFor(/** Count-only stale marks trigger REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(3));
    expect(countStale.result.current.fromZero).toBe(false);

    replica.facetCounts = zeroFacetCountsSnapshot({ viewerOnlyMemberCount: 1 });
    const privateMember = renderHook(/** Viewer-only member count > 0 falls back to REST. */ () => useDatasets("dev-contributor", { capability: "Tool & API Use" }), { wrapper: Wrapper });
    await waitFor(/** Non-benchmark member triggers REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(4));
    expect(privateMember.result.current.fromZero).toBe(false);

    replica.facetCounts = zeroFacetCountsSnapshot({ viewerOnlyReady: false });
    const unreadyViewerOnly = renderHook(/** Unbuilt viewer-only counts fall back to REST. */ () => useDatasets("dev-contributor", { capability: "Tool & API Use" }), { wrapper: Wrapper });
    await waitFor(/** Unready viewer-only stamp triggers REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(5));
    expect(unreadyViewerOnly.result.current.fromZero).toBe(false);

    replica.facetCounts = zeroFacetCountsSnapshot({ hasViewerOnlyStaleMarks: true });
    const staleViewerOnly = renderHook(/** Stale viewer-only marks fall back to REST. */ () => useDatasets("dev-contributor", { capability: "Tool & API Use" }), { wrapper: Wrapper });
    await waitFor(/** Viewer-only stale mark triggers REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(6));
    expect(staleViewerOnly.result.current.fromZero).toBe(false);
  });
});

describe("useDatasetFacets over Zero", /** Cover stored-pair Library facets, cross-axis filters, and REST fallbacks. */ () => {
  it("computes cold-open facets, metadata narrowing, cross-axis counts, and zero-count selected terms with 0 REST calls", /** Verify exact facet aggregation parity without calling REST. */ () => {
    replica.facets = zeroFacetsSnapshot();
    const fetch = vi.spyOn(datasetApi, "fetchDatasetFacets");
    const { Wrapper } = makeWrapper();

    const cold = renderHook(/** Read unfiltered cold-open facets. */ () => useDatasetFacets("dev-contributor"), { wrapper: Wrapper });
    expect(cold.result.current.isPending).toBe(false);
    expect(cold.result.current.data).toEqual({
      domains: [
        { key: "finance_accounting", label: "Finance & Accounting", value: "Finance & Accounting", benchmark_count: 1 },
        { key: "health_medicine", label: "Health & Medicine", value: "Health & Medicine", benchmark_count: 1 },
        { key: "software_computing", label: "Software & Computing", value: "Software & Computing", benchmark_count: 1 },
      ],
      capabilities: [
        { key: "tool_api_use", label: "Tool & API Use", value: "Tool & API Use", benchmark_count: 2 },
        { key: "coding_software_maintenance", label: "Coding & Software Maintenance", value: "Coding & Software Maintenance", benchmark_count: 1 },
        { key: "data_analysis_modeling", label: "Data Analysis & Modeling", value: "Data Analysis & Modeling", benchmark_count: 1 },
      ],
      categories: [
        { key: "tool_api_use", label: "Tool & API Use", value: "Tool & API Use", benchmark_count: 2 },
        { key: "coding_software_maintenance", label: "Coding & Software Maintenance", value: "Coding & Software Maintenance", benchmark_count: 1 },
        { key: "data_analysis_modeling", label: "Data Analysis & Modeling", value: "Data Analysis & Modeling", benchmark_count: 1 },
      ],
    });

    // Cross-axis selection: selecting Capability by label narrows Domains; missing selected Domain appends with count 0.
    const cross = renderHook(
      /** Read facets with cross-axis capability label, metadata keyword, and zero-match domain. */
      () => useDatasetFacets("dev-contributor", { q: "clinical", domain: ["mathematics"], category: "Tool & API Use" }),
      { wrapper: Wrapper },
    );
    expect(cross.result.current.data?.domains).toEqual([
      { key: "health_medicine", label: "Health & Medicine", value: "Health & Medicine", benchmark_count: 1 },
      { key: "mathematics", label: "Mathematics", value: "Mathematics", benchmark_count: 0 },
    ]);
    expect(cross.result.current.data?.capabilities).toEqual([
      { key: "tool_api_use", label: "Tool & API Use", value: "Tool & API Use", benchmark_count: 0 },
    ]);
    // 99 ASCII chars + 1 supplementary emoji = 100 code points (101 UTF-16 code units): must stay one chunk without splitting surrogates.
    const hundredCodePoints = "a".repeat(99) + "😀";
    expect(splitSearchWords(hundredCodePoints)).toEqual([hundredCodePoints]);
    expect(fetch).not.toHaveBeenCalled();
  });

  it("splits a query on the whitespace Python's str.split uses, as split_words does", /** Verify NEL and separators split and a BOM does not. */ () => {
    expect(splitSearchWords("Play\u0085Wright\u001cmcp")).toEqual(["play", "wright", "mcp"]);
    expect(splitSearchWords("a\ufeffb c")).toEqual(["a\ufeffb", "c"]);
  });

  it("splits a Library keyword on the storage separator", /** The browser sends only searchable words to Zero. */ () => {
    expect(splitSearchWords("\u0000Playwright\u0000MCP\u0000playwright")).toEqual(["playwright", "mcp"]);
    expect(splitSearchWords("\u0000 \t")).toEqual([]);
  });

  it("narrows facets to benchmarks a stored word set matched, with 0 REST calls", /** Verify facets under a word-set search count only matched benchmarks. */ () => {
    replica.facets = zeroFacetsSnapshot();
    replica.searchWords = new Map([["playwright", new Set([AGENCY_ID])]]);
    const fetch = vi.spyOn(datasetApi, "fetchDatasetFacets");
    const { Wrapper } = makeWrapper();

    const search = renderHook(/** Facets for a word only Agency's word set holds. */ () => useDatasetFacets("dev-contributor", { q: "playwright" }), { wrapper: Wrapper });
    expect(search.result.current.data?.domains).toEqual([
      { key: "health_medicine", label: "Health & Medicine", value: "Health & Medicine", benchmark_count: 1 },
      { key: "software_computing", label: "Software & Computing", value: "Software & Computing", benchmark_count: 1 },
    ]);
    expect(fetch).not.toHaveBeenCalled();
  });

  it("masks cached REST facets while ZERO_PENDING and falls back to REST on stale marks, version skew, viewer-only members, task search, or signed-out visitors", /** Verify every health guard falls back to REST cleanly. */ async () => {
    const restFacets: datasetApi.DatasetFacets = {
      domains: [{ key: "health_medicine", label: "Health & Medicine", value: "Health & Medicine", benchmark_count: 3 }],
      capabilities: [],
      categories: [],
    };
    const fetch = vi.spyOn(datasetApi, "fetchDatasetFacets").mockResolvedValue(restFacets);
    const { client, Wrapper } = makeWrapper();
    client.setQueryData<datasetApi.DatasetFacets>([...queryKeys.datasets("dev-contributor"), "facets", {}], restFacets);

    replica.facets = ZERO_PENDING;
    const pending = renderHook(/** Wait while Zero connects. */ () => useDatasetFacets("dev-contributor"), { wrapper: Wrapper });
    expect(pending.result.current.isPending).toBe(true);
    expect(pending.result.current.data).toBeUndefined();
    expect(fetch).not.toHaveBeenCalled();

    // Stale marks fall back to REST.
    replica.facets = zeroFacetsSnapshot({ hasStaleMarks: true });
    pending.rerender();
    await waitFor(/** Stale marks trigger REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(1));
    expect(pending.result.current.data).toEqual(restFacets);
    pending.unmount();

    // Summary-only stale marks, unbuilt summary stamp, and malformed summaries fall back to REST.
    replica.facets = zeroFacetsSnapshot({ hasSummaryStaleMarks: true });
    const summaryStale = renderHook(/** Summary-only stale marks fall back to REST. */ () => useDatasetFacets("dev-contributor", { q: "sumstale" }), { wrapper: Wrapper });
    await waitFor(/** Summary stale marks trigger REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(2));
    summaryStale.unmount();

    replica.facets = zeroFacetsSnapshot({ summariesTaxonomyVersion: null });
    const unbuiltSummary = renderHook(/** Missing summary taxonomy stamp falls back to REST. */ () => useDatasetFacets("dev-contributor", { q: "unbuiltsum" }), { wrapper: Wrapper });
    await waitFor(/** Missing summary stamp triggers REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(3));
    unbuiltSummary.unmount();

    replica.facets = zeroFacetsSnapshot({ hasMalformedSummaries: true });
    const malformedSummary = renderHook(/** Malformed summary JSONB falls back to REST. */ () => useDatasetFacets("dev-contributor", { q: "malformed" }), { wrapper: Wrapper });
    await waitFor(/** Malformed summary triggers REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(4));
    malformedSummary.unmount();

    // Taxonomy version skew falls back to REST.
    replica.facets = zeroFacetsSnapshot({ taxonomyVersion: "v999" });
    const skewed = renderHook(/** Version skew falls back to REST. */ () => useDatasetFacets("dev-contributor", { q: "skew" }), { wrapper: Wrapper });
    await waitFor(/** Version skew triggers REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(5));
    skewed.unmount();

    // Viewer-only non-benchmark canonical members fall back to REST.
    replica.facets = zeroFacetsSnapshot({ viewerOnlyMemberCount: 1 });
    const privateMembers = renderHook(/** Private canonical members fall back to REST. */ () => useDatasetFacets("dev-contributor", { q: "priv" }), { wrapper: Wrapper });
    await waitFor(/** Private canonical members trigger REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(6));
    privateMembers.unmount();

    // Unready viewer-only counts or viewer-only stale marks fall back to REST.
    replica.facets = zeroFacetsSnapshot({ viewerOnlyReady: false });
    const unreadyViewerOnly = renderHook(/** Unready viewer-only counts fall back to REST. */ () => useDatasetFacets("dev-contributor", { q: "unready" }), { wrapper: Wrapper });
    await waitFor(/** Unready viewer-only stamp triggers REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(7));
    unreadyViewerOnly.unmount();

    replica.facets = zeroFacetsSnapshot({ hasViewerOnlyStaleMarks: true });
    const staleViewerOnly = renderHook(/** Viewer-only stale marks fall back to REST. */ () => useDatasetFacets("dev-contributor", { q: "vostale" }), { wrapper: Wrapper });
    await waitFor(/** Viewer-only stale mark triggers REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(8));
    staleViewerOnly.unmount();

    // Task-text search (`q && searchTasks`) stays on Tantivy REST.
    replica.facets = zeroFacetsSnapshot();
    const taskSearch = renderHook(/** Task-text search stays on Tantivy REST. */ () => useDatasetFacets("dev-contributor", { q: "health", searchTasks: true }), { wrapper: Wrapper });
    await waitFor(/** Task-text search reads REST directly. */ () => expect(fetch).toHaveBeenCalledTimes(9));
    expect(replica.facetsEnabled.at(-1)).toBe(false);
    taskSearch.unmount();

    // Signed-out visitors stay on REST.
    const visitor = renderHook(/** Visitor reads REST facets directly. */ () => useDatasetFacets(""), { wrapper: Wrapper });
    await waitFor(/** Signed-out visitor reads REST directly. */ () => expect(fetch).toHaveBeenCalledTimes(10));
    expect(replica.facetsEnabled.at(-1)).toBe(false);
    visitor.unmount();
  });

  it("refreshes cached REST facets after live Zero disconnects without adding GETs when Zero is off", /** Losing live Zero facets must bypass the 30 s REST cache while Zero-off stays cached. */ async () => {
    const staleFacets: datasetApi.DatasetFacets = {
      domains: [{ key: "finance_accounting", label: "Finance & Accounting", value: "Finance & Accounting", benchmark_count: 1 }],
      capabilities: [],
      categories: [],
    };
    const freshFacets: datasetApi.DatasetFacets = {
      domains: [{ key: "finance_accounting", label: "Finance & Accounting", value: "Finance & Accounting", benchmark_count: 4 }],
      capabilities: [],
      categories: [],
    };
    const fetch = vi.spyOn(datasetApi, "fetchDatasetFacets")
      .mockResolvedValueOnce(staleFacets)
      .mockResolvedValue(freshFacets);
    const client = createQueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    /** Provide production 30 s staleTime defaults. */
    function ProdWrapper({ children }: { children: ReactNode }) {
      return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    }

    replica.facets = undefined;
    const first = renderHook(/** Read REST facets when Zero is off. */ () => useDatasetFacets("dev-contributor"), { wrapper: ProdWrapper });
    await waitFor(/** Wait for initial REST facets. */ () => expect(first.result.current.data?.domains[0]?.benchmark_count).toBe(1));
    first.unmount();
    const second = renderHook(/** Remount while Zero stays off. */ () => useDatasetFacets("dev-contributor"), { wrapper: ProdWrapper });
    expect(second.result.current.data?.domains[0]?.benchmark_count).toBe(1);
    expect(fetch).toHaveBeenCalledTimes(1);

    replica.facets = zeroFacetsSnapshot();
    second.rerender();
    expect(second.result.current.data?.domains).toHaveLength(3);
    expect(invalidate).not.toHaveBeenCalled();

    replica.facets = undefined;
    second.rerender();
    await waitFor(/** Losing Zero refetches REST facets instead of keeping the pre-Zero cache. */ () => expect(fetch).toHaveBeenCalledTimes(2));
    await waitFor(/** Fresh REST facets replace the pre-Zero count. */ () => expect(second.result.current.data?.domains[0]?.benchmark_count).toBe(4));
    expect(invalidate).not.toHaveBeenCalled();

    // Unusable Zero snapshots (e.g. viewer-only private members) must not re-arm REST refetches on unrelated emissions.
    replica.facets = zeroFacetsSnapshot({ viewerOnlyMemberCount: 1 });
    second.rerender();
    await Promise.resolve();
    expect(fetch).toHaveBeenCalledTimes(2);
    replica.facets = zeroFacetsSnapshot({ viewerOnlyMemberCount: 1 });
    second.rerender();
    await Promise.resolve();
    expect(fetch).toHaveBeenCalledTimes(2);
    client.clear();
  });

  it("refreshes cached REST cards after live Zero taxonomy falls back on stale counts without re-arming on unusable emissions", /** Verify live-to-rejected taxonomy fallback bypasses the 30 s REST cache once and ignores later unusable snapshots. */ async () => {
    const filters: datasetApi.DatasetFilters = { domain: "Finance & Accounting" };
    const staleCollection: datasetApi.DatasetCollection = {
      items: [{
        id: AGENCY_ID, org: "gair", name: "gair/agency-bench", version: "1.0.0",
        taskCount: 24, scoredRunCount: 5, matchingTaskCount: 1,
        licenseExpression: "Apache-2.0", sourceRevision: "v1.0.0",
        description: "Cached REST.", sourcePublishedAt: null, derived: false,
      }],
      total: 1,
    };
    const freshCollection: datasetApi.DatasetCollection = {
      items: [{
        id: APEX_ID, org: "mercor", name: "mercor/apex-agents", version: "1.0.0",
        taskCount: 48, scoredRunCount: 12, matchingTaskCount: 30,
        licenseExpression: "Apache-2.0", sourceRevision: "v1.0.0",
        description: "Fresh REST.", sourcePublishedAt: null, derived: false,
      }],
      total: 1,
    };
    const fetch = vi.spyOn(datasetApi, "fetchDatasets")
      .mockResolvedValueOnce(staleCollection)
      .mockResolvedValue(freshCollection);
    const client = createQueryClient();
    /** Provide production 30 s staleTime defaults. */
    function ProdWrapper({ children }: { children: ReactNode }) {
      return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    }

    replica.facetCounts = undefined;
    const view = renderHook(/** Read taxonomy cards from REST while Zero is off. */ () => useDatasets("dev-contributor", filters), { wrapper: ProdWrapper });
    await waitFor(/** Wait for initial cached REST cards. */ () => expect(view.result.current.data?.items[0]?.id).toBe(AGENCY_ID));
    expect(fetch).toHaveBeenCalledTimes(1);

    replica.facetCounts = zeroFacetCountsSnapshot();
    view.rerender();
    expect(view.result.current.fromZero).toBe(true);
    expect(view.result.current.data?.items[0]?.id).toBe(APEX_ID);

    replica.facetCounts = zeroFacetCountsSnapshot({ hasCountStaleMarks: true });
    view.rerender();
    await waitFor(/** Guard rejection after live Zero refetches REST once instead of serving stale cached REST. */ () => expect(fetch).toHaveBeenCalledTimes(2));
    await waitFor(/** Fresh REST cards replace the pre-Zero cache. */ () => expect(view.result.current.data?.items[0]?.description).toBe("Fresh REST."));

    replica.facetCounts = zeroFacetCountsSnapshot({ viewerOnlyMemberCount: 1 });
    view.rerender();
    await Promise.resolve();
    expect(fetch).toHaveBeenCalledTimes(2);
    replica.facetCounts = zeroFacetCountsSnapshot({ viewerOnlyMemberCount: 1 });
    view.rerender();
    await Promise.resolve();
    expect(fetch).toHaveBeenCalledTimes(2);
    client.clear();
  });
});

describe("Library search on the pinned Python 3.13 word rule", /** Cards, facets and word reads lower and split as `split_words` does. */ () => {
  const CE_ID = "33333333-3333-4333-8333-333333333333";
  const CF_ID = "44444444-4444-4444-8444-444444444444";
  const SIGMA_ID = "55555555-5555-4555-8555-555555555555";

  /** One live publication whose name and description are *text*. */
  function namedPublication(datasetId: string, text: string): ZeroDatasetPublication {
    return zeroPublication({
      datasetId,
      name: `lab/${text}`,
      dataset: { datasetId, name: `lab/${text}`, org: "lab", taskCount: 3, description: `Notes on ${text}.` },
    });
  }

  /** One publication per A7 form: Python 3.13 keeps U+A7CE and U+A7CF apart, native Node 24 lowers the first to the second. */
  const a7Pair = () => [namedPublication(CE_ID, "\ua7ce"), namedPublication(CF_ID, "\ua7cf")];

  it("matches each A7 form only to its own benchmark in cards, facets and the word read", /** Query either form and get only its id and facet count. */ () => {
    replica.list = a7Pair();
    replica.facets = zeroFacetsSnapshot({
      publications: a7Pair(),
      pairs: [
        { pairId: 1, datasetId: CE_ID, domainKey: "health_medicine", domainLabel: "Health & Medicine", capabilityKey: null, capabilityLabel: null },
        { pairId: 2, datasetId: CF_ID, domainKey: "software_computing", domainLabel: "Software & Computing", capabilityKey: null, capabilityLabel: null },
      ],
    });
    const fetchCards = vi.spyOn(datasetApi, "fetchDatasets");
    const fetchFacets = vi.spyOn(datasetApi, "fetchDatasetFacets");
    const { Wrapper } = makeWrapper();

    for (const [form, id, domain] of [["\ua7ce", CE_ID, "health_medicine"], ["\ua7cf", CF_ID, "software_computing"]] as const) {
      const cards = renderHook(/** Cards for one A7 form. */ () => useDatasets("dev-contributor", { q: form }), { wrapper: Wrapper });
      expect(cards.result.current.fromZero).toBe(true);
      expect(cards.result.current.data?.items.map(/** Matching ids. */ (item) => item.id)).toEqual([id]);
      expect(replica.searchWordsCalls.at(-1)).toEqual({ words: [form], enabled: true });
      const facets = renderHook(/** Facets for one A7 form. */ () => useDatasetFacets("dev-contributor", { q: form }), { wrapper: Wrapper });
      expect(facets.result.current.data?.domains.map(/** Key and count. */ (item) => [item.key, item.benchmark_count])).toEqual([[domain, 1]]);
    }
    expect(fetchCards).not.toHaveBeenCalled();
    expect(fetchFacets).not.toHaveBeenCalled();
  });

  it("lowers a final sigma as Python does beside a letter Unicode 15.1 leaves uncased", /** `AΣ` before U+A7CE lowers to `aς`, not native `aσ`. */ () => {
    replica.list = [namedPublication(SIGMA_ID, "AΣ\ua7ce"), namedPublication(CF_ID, "\ua7cf")];
    const fetch = vi.spyOn(datasetApi, "fetchDatasets");
    const { Wrapper } = makeWrapper();

    const typed = renderHook(/** The spelling stored in the name. */ () => useDatasets("dev-contributor", { q: "AΣ\ua7ce" }), { wrapper: Wrapper });
    expect(replica.searchWordsCalls.at(-1)).toEqual({ words: ["aς\ua7ce"], enabled: true });
    expect(typed.result.current.data?.items.map(/** Matching ids. */ (item) => item.id)).toEqual([SIGMA_ID]);
    const lowered = renderHook(/** Python's lowercase of that spelling. */ () => useDatasets("dev-contributor", { q: "aς\ua7ce" }), { wrapper: Wrapper });
    expect(lowered.result.current.data?.items.map(/** Matching ids. */ (item) => item.id)).toEqual([SIGMA_ID]);
    expect(fetch).not.toHaveBeenCalled();
  });

  it("decides task search and keyword presence from the words, for cards and facets", /** Separators alone filter nothing; a lone U+FEFF is a word. */ async () => {
    replica.list = [zeroPublication(), namedPublication(CE_ID, "\ufeff")];
    replica.facets = zeroFacetsSnapshot();
    const restCards: datasetApi.DatasetCollection = { items: [], total: 0 };
    const fetchCards = vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(restCards);
    const fetchFacets = vi.spyOn(datasetApi, "fetchDatasetFacets").mockResolvedValue({ domains: [], capabilities: [], categories: [] });
    const { Wrapper } = makeWrapper();

    const blankCards = renderHook(/** NUL and U+0085 with the task flag. */ () => useDatasets("dev-contributor", { q: "\u0000\u0085", searchTasks: true }), { wrapper: Wrapper });
    expect(blankCards.result.current.fromZero).toBe(true);
    expect(blankCards.result.current.data?.total).toBe(2);
    const blankFacets = renderHook(/** The same query's facets. */ () => useDatasetFacets("dev-contributor", { q: "\u0000\u0085", searchTasks: true }), { wrapper: Wrapper });
    expect(blankFacets.result.current.data?.domains.length).toBeGreaterThan(0);
    expect(fetchCards).not.toHaveBeenCalled();
    expect(fetchFacets).not.toHaveBeenCalled();

    const bom = renderHook(/** A lone U+FEFF is one word. */ () => useDatasets("dev-contributor", { q: "\ufeff" }), { wrapper: Wrapper });
    expect(replica.searchWordsCalls.at(-1)).toEqual({ words: ["\ufeff"], enabled: true });
    expect(bom.result.current.data?.items.map(/** Matching ids. */ (item) => item.id)).toEqual([CE_ID]);

    const bomTasks = renderHook(/** That word with the task flag reads REST. */ () => useDatasets("dev-contributor", { q: "\ufeff", searchTasks: true }), { wrapper: Wrapper });
    const bomTaskFacets = renderHook(/** And so do its facets. */ () => useDatasetFacets("dev-contributor", { q: "\ufeff", searchTasks: true }), { wrapper: Wrapper });
    await waitFor(/** REST answers the task search. */ () => expect(bomTasks.result.current.data).toEqual(restCards));
    await waitFor(/** REST answers its facets. */ () => expect(bomTaskFacets.result.current.isSuccess).toBe(true));
    expect(fetchCards).toHaveBeenCalledWith(expect.any(AbortSignal), { q: "\ufeff", searchTasks: true });
    expect(fetchFacets).toHaveBeenCalledWith({ q: "\ufeff", searchTasks: true }, expect.any(AbortSignal));
  });

  it("keeps each spelling's REST read apart for signed-out visitors", /** Lowercasing is for matching only, never the cache key or the request. */ async () => {
    const fetch = vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue({ items: [], total: 0 });
    const { Wrapper } = makeWrapper();

    const upper = renderHook(/** Spelled with a capital. */ () => useDatasets("", { q: "Ab" }), { wrapper: Wrapper });
    await waitFor(/** First REST answer. */ () => expect(upper.result.current.isSuccess).toBe(true));
    const lower = renderHook(/** Spelled in lowercase. */ () => useDatasets("", { q: "ab" }), { wrapper: Wrapper });
    await waitFor(/** Second REST answer. */ () => expect(lower.result.current.isSuccess).toBe(true));
    expect(fetch.mock.calls.map(/** The q each read sent. */ (call) => call[1]?.q)).toEqual(["Ab", "ab"]);
  });
});
