import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createQueryClient } from "@/lib/query-client";
import { ZERO_PENDING } from "@/lib/zero-connection";
import type { ZeroDatasetFacetsSnapshot, ZeroDatasetPublication } from "@/lib/zero-reads";
import * as datasetApi from "./dataset-client";
import { splitSearchWords } from "./dataset-facets-zero";
import { queryKeys, useDataset, useDatasetFacets, useDatasets } from "./hooks";
import { BUNDLED_TAXONOMY_REGISTRY } from "./taxonomy-registry";

const replica = vi.hoisted(/** Hold mutable mocked Zero answers for list, detail, and facet hooks. */ () => ({
  list: undefined as unknown,
  detail: undefined as unknown,
  facets: undefined as unknown,
  listEnabled: [] as boolean[],
  facetsEnabled: [] as boolean[],
  detailCalls: [] as Array<{ datasetId: string | undefined; enabled: boolean }>,
}));

vi.mock("@/lib/zero-reads", /** Replace only the dataset replica hooks. */ async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroDatasets: /** Return the controlled replica list answer. */ (enabled: boolean) => {
    replica.listEnabled.push(enabled);
    return enabled ? replica.list : undefined;
  },
  useZeroDataset: /** Return the controlled replica detail answer. */ (datasetId: string | undefined, enabled: boolean) => {
    replica.detailCalls.push({ datasetId, enabled });
    return enabled ? replica.detail : undefined;
  },
  useZeroDatasetFacets: /** Return the controlled replica facets snapshot. */ (enabled: boolean) => {
    replica.facetsEnabled.push(enabled);
    return enabled ? replica.facets : undefined;
  },
}));

const APEX_ID = "11111111-1111-4111-8111-111111111111";
const AGENCY_ID = "22222222-2222-4222-8222-222222222222";
const ALPHA_ID = "25555555-2555-4255-8255-255555555555";
const UNDATED_ID = "33333333-3333-4333-8333-333333333333";
const OLD_APEX_ID = "44444444-4444-4444-8444-444444444444";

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
  replica.detail = undefined;
  replica.facets = undefined;
  replica.listEnabled = [];
  replica.facetsEnabled = [];
  replica.detailCalls = [];
});

afterEach(/** Restore spies after each test. */ () => {
  vi.restoreAllMocks();
});

describe("useDatasets over Zero", /** Cover Library card reads over Zero and REST fallback. */ () => {
  it("renders current Library cards ordered by shared count, source date nulls last, and name with 0 REST calls", /** Verify Zero ordering, historical filtering, and live count updates. */ () => {
    replica.list = [
      zeroPublication({
        datasetId: UNDATED_ID,
        name: "acme/zeta",
        signedInScoredRunCount: 5,
        sourcePublishedAt: null,
        dataset: { datasetId: UNDATED_ID, name: "acme/zeta", org: "acme", taskCount: 10, description: null },
      }),
      zeroPublication({
        datasetId: AGENCY_ID,
        name: "gair/agencybench",
        signedInScoredRunCount: 5,
        sourcePublishedAt: Date.parse("2026-05-01T00:00:00Z"),
        dataset: { datasetId: AGENCY_ID, name: "gair/agencybench", org: "gair", taskCount: 30, description: "Agency tasks." },
      }),
      zeroPublication({
        datasetId: ALPHA_ID,
        name: "acme/alpha",
        signedInScoredRunCount: 5,
        sourcePublishedAt: Date.parse("2026-05-01T00:00:00Z"),
        dataset: { datasetId: ALPHA_ID, name: "acme/alpha", org: "acme", taskCount: 15, description: "Alpha tasks." },
      }),
      zeroPublication({
        datasetId: APEX_ID,
        name: "mercor/apex-agents",
        signedInScoredRunCount: 12,
      }),
    ];
    const fetch = vi.spyOn(datasetApi, "fetchDatasets");
    const { Wrapper } = makeWrapper();

    const hook = renderHook(/** Read unfiltered Library cards. */ () => useDatasets("dev-contributor"), { wrapper: Wrapper });

    expect(hook.result.current.isPending).toBe(false);
    expect(hook.result.current.fromZero).toBe(true);
    expect(hook.result.current.data?.total).toBe(4);
    expect(hook.result.current.data?.items.map(/** Extract ordered ids. */ (item) => item.id)).toEqual([
      APEX_ID,
      ALPHA_ID,
      AGENCY_ID,
      UNDATED_ID,
    ]);
    expect(hook.result.current.data?.items[0]).toEqual({
      id: APEX_ID,
      org: "mercor",
      name: "mercor/apex-agents",
      version: "1.0.0",
      taskCount: 48,
      scoredRunCount: 12,
      matchingTaskCount: null,
      licenseExpression: "Apache-2.0",
      sourceRevision: "v1.0.0",
      description: "Financial analysis tasks.",
      sourcePublishedAt: "2026-06-18T00:00:00.000Z",
      derived: false,
    });
    expect(fetch).not.toHaveBeenCalled();

    // Live shared count update reorders cards with zero REST calls.
    replica.list = [
      zeroPublication({
        datasetId: AGENCY_ID,
        name: "gair/agencybench",
        signedInScoredRunCount: 25,
        dataset: { datasetId: AGENCY_ID, name: "gair/agencybench", org: "gair", taskCount: 30, description: "Agency tasks." },
      }),
      zeroPublication({ datasetId: APEX_ID, signedInScoredRunCount: 12 }),
    ];
    hook.rerender();
    expect(hook.result.current.data?.items.map(/** Extract reordered ids. */ (item) => item.id)).toEqual([
      AGENCY_ID,
      APEX_ID,
    ]);
    expect(hook.result.current.data?.items[0]?.scoredRunCount).toBe(25);
    expect(fetch).not.toHaveBeenCalled();
  });

  it("treats a completed empty Zero list as an answer and waits while ZERO_PENDING without calling REST", /** Verify ZERO_PENDING masks cached REST data and empty Zero answers cleanly. */ () => {
    replica.list = ZERO_PENDING;
    const fetch = vi.spyOn(datasetApi, "fetchDatasets");
    const { client, Wrapper } = makeWrapper();
    client.setQueryData<datasetApi.DatasetCollection>([...queryKeys.datasets("dev-contributor"), {}], {
      items: [{
        id: AGENCY_ID,
        org: "gair",
        name: "gair/agencybench",
        version: "1.0",
        taskCount: 30,
        scoredRunCount: 4,
        matchingTaskCount: null,
        licenseExpression: "MIT",
        sourceRevision: "v1.0",
        description: null,
        sourcePublishedAt: null,
        derived: false,
      }],
      total: 1,
    });

    const hook = renderHook(/** Wait on pending replica. */ () => useDatasets("dev-contributor"), { wrapper: Wrapper });
    expect(hook.result.current.isPending).toBe(true);
    expect(hook.result.current.data).toBeUndefined();
    expect(fetch).not.toHaveBeenCalled();

    replica.list = [];
    hook.rerender();
    expect(hook.result.current.isPending).toBe(false);
    expect(hook.result.current.data).toEqual({ items: [], total: 0 });
    expect(fetch).not.toHaveBeenCalled();
  });

  it("uses REST for task-text search, multi-select taxonomy filters, and when Zero cannot answer", /** Verify REST fallback for searchTasks, multi-select taxonomy, and unavailable replica. */ async () => {
    replica.list = [zeroPublication()];
    replica.facets = zeroFacetsSnapshot();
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
    expect(replica.facetsEnabled.at(-1)).toBe(false);

    const multiDomain = renderHook(
      /** Multi-select taxonomy falls back to REST. */ () => useDatasets("dev-contributor", { domain: ["Finance & Accounting", "Health & Medicine"] }),
      { wrapper: Wrapper },
    );
    await waitFor(/** Wait for multi-select REST answer. */ () => expect(multiDomain.result.current.data?.items[0]?.id).toBe(AGENCY_ID));
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(replica.listEnabled.at(-1)).toBe(false);
    expect(replica.facetsEnabled.at(-1)).toBe(false);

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

  it("answers metadata search from Zero with 0 REST calls and matchingTaskCount=null", /** Verify metadata-only q search matches name, org, and description locally without REST. */ () => {
    replica.list = [
      zeroPublication({
        datasetId: APEX_ID,
        name: "mercor/apex-agents",
        signedInScoredRunCount: 12,
        dataset: { datasetId: APEX_ID, name: "mercor/apex-agents", org: "mercor", taskCount: 48, description: "Financial analysis tasks." },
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
      /** Multi-word case-insensitive search across org and description. */ () => useDatasets("dev-contributor", { q: "GAIR clinical" }),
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
    expect(blankTaskSearch.result.current.data?.total).toBe(2);
    expect(fetch).not.toHaveBeenCalled();
  });

  it("answers single-select taxonomy filters from Zero stored facet counts with exact matchingTaskCount and 0 REST calls", /** Verify single domain, single capability/category, pair, metadata+taxonomy, and zero-hit filters over Zero. */ async () => {
    replica.facets = zeroFacetsSnapshot();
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

    // Rolling deploy (null countsTaxonomyVersion), stale marks, or viewerOnlyMemberCount > 0 fall back to REST.
    const restFallback: datasetApi.DatasetCollection = { items: [], total: 0 };
    fetch.mockResolvedValue(restFallback);

    replica.facets = zeroFacetsSnapshot({ countsTaxonomyVersion: null });
    const unbuilt = renderHook(/** Unbuilt counts stamp falls back to REST. */ () => useDatasets("dev-contributor", { domain: "Health & Medicine" }), { wrapper: Wrapper });
    await waitFor(/** Unbuilt counts triggers REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(1));
    expect(unbuilt.result.current.fromZero).toBe(false);

    replica.facets = zeroFacetsSnapshot({ hasStaleMarks: true });
    const stale = renderHook(/** Stale marks fall back to REST. */ () => useDatasets("dev-contributor", { domain: "Finance & Accounting" }), { wrapper: Wrapper });
    await waitFor(/** Stale marks trigger REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(2));
    expect(stale.result.current.fromZero).toBe(false);

    replica.facets = zeroFacetsSnapshot({ hasCountStaleMarks: true });
    const countStale = renderHook(/** Count-only stale marks fall back to REST for cards even if pair marks were drained. */ () => useDatasets("dev-contributor", { domain: "Finance & Accounting" }), { wrapper: Wrapper });
    await waitFor(/** Count-only stale marks trigger REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(3));
    expect(countStale.result.current.fromZero).toBe(false);

    replica.facets = zeroFacetsSnapshot({ viewerOnlyMemberCount: 1 });
    const privateMember = renderHook(/** Viewer-only member count > 0 falls back to REST. */ () => useDatasets("dev-contributor", { capability: "Tool & API Use" }), { wrapper: Wrapper });
    await waitFor(/** Non-benchmark member triggers REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(4));
    expect(privateMember.result.current.fromZero).toBe(false);
  });

  it("reads REST with public counts for signed-out visitors even when Zero is healthy", /** Verify signed-out visitors bypass Zero and receive REST public counts. */ async () => {
    replica.list = [zeroPublication({ signedInScoredRunCount: 42 })];
    const publicCollection: datasetApi.DatasetCollection = {
      items: [{
        id: APEX_ID,
        org: "mercor",
        name: "mercor/apex-agents",
        version: "1.0.0",
        taskCount: 48,
        scoredRunCount: 3,
        matchingTaskCount: null,
        licenseExpression: "Apache-2.0",
        sourceRevision: "v1.0.0",
        description: "Financial analysis tasks.",
        sourcePublishedAt: "2026-06-18T00:00:00.000Z",
        derived: false,
      }],
      total: 1,
    };
    const fetch = vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(publicCollection);
    const { Wrapper } = makeWrapper();

    const hook = renderHook(/** Signed-out visitor has empty userId. */ () => useDatasets(""), { wrapper: Wrapper });
    await waitFor(/** Visitor receives REST public count. */ () => expect(hook.result.current.data?.items[0]?.scoredRunCount).toBe(3));
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(replica.listEnabled.length).toBeGreaterThan(0);
    expect(replica.listEnabled.every(/** Every render disables Zero for a signed-out visitor. */ (enabled) => !enabled)).toBe(true);
    expect(hook.result.current.fromZero).toBe(false);
  });

  it("refreshes cached REST Library cards after live Zero disconnects without adding GETs when Zero is off", /** Losing live Zero must invalidate the pre-Zero 30 s cache, while Zero-off stays cached. */ async () => {
    const staleCollection: datasetApi.DatasetCollection = {
      items: [{
        id: APEX_ID,
        org: "mercor",
        name: "mercor/apex-agents",
        version: "1.0.0",
        taskCount: 48,
        scoredRunCount: 1,
        matchingTaskCount: null,
        licenseExpression: "Apache-2.0",
        sourceRevision: "v1.0.0",
        description: "Financial analysis tasks.",
        sourcePublishedAt: "2026-06-18T00:00:00.000Z",
        derived: false,
      }],
      total: 1,
    };
    const freshCollection: datasetApi.DatasetCollection = {
      items: [{ ...staleCollection.items[0]!, scoredRunCount: 9 }],
      total: 1,
    };
    const fetch = vi.spyOn(datasetApi, "fetchDatasets")
      .mockResolvedValueOnce(staleCollection)
      .mockResolvedValue(freshCollection);
    const client = createQueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    /** Provide production 30 s staleTime defaults. */
    function ProdWrapper({ children }: { children: ReactNode }) {
      return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    }

    // Zero off: first REST load is cached across remount with no extra GET.
    replica.list = undefined;
    const first = renderHook(/** Read REST when Zero is off. */ () => useDatasets("dev-contributor"), { wrapper: ProdWrapper });
    await waitFor(/** Wait for initial REST answer. */ () => expect(first.result.current.data?.items[0]?.scoredRunCount).toBe(1));
    first.unmount();
    const second = renderHook(/** Remount while Zero stays off. */ () => useDatasets("dev-contributor"), { wrapper: ProdWrapper });
    expect(second.result.current.data?.items[0]?.scoredRunCount).toBe(1);
    expect(fetch).toHaveBeenCalledTimes(1);

    // Zero takes over with newer live data (without clearing shared BenchmarkCacheProvider via invalidateQueries), then disconnects -> must refetch REST immediately.
    replica.list = [zeroPublication({ signedInScoredRunCount: 9 })];
    second.rerender();
    expect(second.result.current.fromZero).toBe(true);
    expect(second.result.current.data?.items[0]?.scoredRunCount).toBe(9);
    expect(invalidate).not.toHaveBeenCalled();

    replica.list = undefined;
    second.rerender();
    await waitFor(/** Losing Zero refetches REST instead of serving the pre-Zero cache. */ () => expect(fetch).toHaveBeenCalledTimes(2));
    await waitFor(/** Fresh REST response replaces the stale pre-Zero count. */ () => expect(second.result.current.data?.items[0]?.scoredRunCount).toBe(9));
    expect(invalidate).not.toHaveBeenCalled();

    // Late REST fallback resolving after Zero reconnects must not erase the newer Zero marker.
    let resolveLate!: (value: datasetApi.DatasetCollection) => void;
    fetch.mockImplementationOnce(/** Hold the disconnect REST call in flight until Zero reconnects. */ () =>
      new Promise<datasetApi.DatasetCollection>(/** Capture resolver to settle the stale REST read later. */ (resolve) => {
        resolveLate = resolve;
      }),
    );
    fetch.mockResolvedValue({ items: [{ ...staleCollection.items[0]!, scoredRunCount: 15 }], total: 1 });

    replica.list = [zeroPublication({ signedInScoredRunCount: 12 })];
    second.rerender();
    replica.list = undefined;
    second.rerender();
    await waitFor(/** Disconnect starts the third REST fetch. */ () => expect(fetch).toHaveBeenCalledTimes(3));
    replica.list = [zeroPublication({ signedInScoredRunCount: 15 })];
    second.rerender();
    // Disconnect a second time before the older REST fallback settles.
    replica.list = undefined;
    second.rerender();
    await waitFor(/** A second disconnect starts a fresh fourth REST fetch instead of reusing the pre-reconnect request. */ () => expect(fetch).toHaveBeenCalledTimes(4));
    resolveLate({ items: [{ ...staleCollection.items[0]!, scoredRunCount: 12 }], total: 1 });
    await waitFor(/** Fresh REST response catches up to 15 and is not overwritten by the late 12-count response. */ () => expect(second.result.current.data?.items[0]?.scoredRunCount).toBe(15));
    client.clear();
  });

  it("refreshes cached REST Library cards when Zero delivers an incomplete row", /** Incomplete Zero fallback must bypass the 30 s REST cache too. */ async () => {
    const staleCollection: datasetApi.DatasetCollection = {
      items: [{
        id: APEX_ID,
        org: "mercor",
        name: "mercor/apex-agents",
        version: "1.0.0",
        taskCount: 48,
        scoredRunCount: 1,
        matchingTaskCount: null,
        licenseExpression: "Apache-2.0",
        sourceRevision: "v1.0.0",
        description: "Financial analysis tasks.",
        sourcePublishedAt: "2026-06-18T00:00:00.000Z",
        derived: false,
      }],
      total: 1,
    };
    const freshCollection: datasetApi.DatasetCollection = {
      items: [{ ...staleCollection.items[0]!, scoredRunCount: 7 }],
      total: 1,
    };
    const newerCollection: datasetApi.DatasetCollection = {
      items: [{ ...staleCollection.items[0]!, scoredRunCount: 11 }],
      total: 1,
    };
    let resolveInFlight!: (value: datasetApi.DatasetCollection) => void;
    const fetch = vi.spyOn(datasetApi, "fetchDatasets")
      .mockImplementationOnce(/** Hold the initial REST read in flight while an incomplete Zero row arrives. */ () =>
        new Promise<datasetApi.DatasetCollection>(/** Capture resolver for the initial REST read. */ (resolve) => {
          resolveInFlight = resolve;
        }),
      )
      .mockResolvedValueOnce(freshCollection)
      .mockResolvedValue(newerCollection);
    const client = createQueryClient();
    /** Provide production 30 s staleTime defaults. */
    function ProdWrapper({ children }: { children: ReactNode }) {
      return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    }

    replica.list = undefined;
    const hook = renderHook(/** Start initial REST read first. */ () => useDatasets("dev-contributor"), { wrapper: ProdWrapper });
    await waitFor(/** Wait for the initial REST request to start. */ () => expect(fetch).toHaveBeenCalledTimes(1));

    // Incomplete Zero row arriving while REST is in flight must trigger a follow-up REST read after settlement.
    replica.list = [zeroPublication({ dataset: null })];
    hook.rerender();
    resolveInFlight(staleCollection);
    await waitFor(/** Superseded in-flight REST read triggers a fresh second read after settling. */ () => expect(fetch).toHaveBeenCalledTimes(2));
    await waitFor(/** Rendered cards catch up to the post-Zero REST response. */ () => expect(hook.result.current.data?.items[0]?.scoredRunCount).toBe(7));

    // Another incomplete Zero row while REST is cached and idle also bypasses the 30 s cache.
    replica.list = [zeroPublication({ dataset: null })];
    hook.rerender();
    await waitFor(/** Idle cached REST also refetches on a new incomplete Zero row. */ () => expect(fetch).toHaveBeenCalledTimes(3));
    await waitFor(/** Rendered cards update from the third REST read. */ () => expect(hook.result.current.data?.items[0]?.scoredRunCount).toBe(11));
    client.clear();
  });

  it("stops retrying a failed REST fallback without looping, retries once on a newer incomplete Zero row, and recovers on explicit retry", /** Verify failed post-Zero REST fallbacks do not loop while still recovering on new Zero epochs or explicit refetch. */ async () => {
    const staleCollection: datasetApi.DatasetCollection = {
      items: [{
        id: APEX_ID,
        org: "mercor",
        name: "mercor/apex-agents",
        version: "1.0.0",
        taskCount: 48,
        scoredRunCount: 1,
        matchingTaskCount: null,
        licenseExpression: "Apache-2.0",
        sourceRevision: "v1.0.0",
        description: "Financial analysis tasks.",
        sourcePublishedAt: "2026-06-18T00:00:00.000Z",
        derived: false,
      }],
      total: 1,
    };
    const fetch = vi.spyOn(datasetApi, "fetchDatasets")
      .mockResolvedValueOnce(staleCollection)
      .mockRejectedValueOnce(new Error("temporary outage"))
      .mockResolvedValueOnce({ items: [{ ...staleCollection.items[0]!, scoredRunCount: 7 }], total: 1 })
      .mockRejectedValueOnce(new Error("second outage"))
      .mockResolvedValue({ items: [{ ...staleCollection.items[0]!, scoredRunCount: 11 }], total: 1 });
    const client = new QueryClient({
      defaultOptions: { queries: { staleTime: 30_000, refetchOnWindowFocus: false, retry: false } },
    });
    /** Provide production 30 s staleTime with instant error settlement for unit tests. */
    function FastErrorWrapper({ children }: { children: ReactNode }) {
      return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    }

    replica.list = undefined;
    const hook = renderHook(/** Seed initial REST cache. */ () => useDatasets("dev-contributor"), { wrapper: FastErrorWrapper });
    await waitFor(/** Wait for initial REST cache to populate. */ () => expect(hook.result.current.data?.items[0]?.scoredRunCount).toBe(1));

    // Failed REST fallback after an incomplete Zero row surfaces the error without looping on idle rerenders.
    replica.list = [zeroPublication({ dataset: null })];
    hook.rerender();
    await waitFor(/** Incomplete Zero row triggers one REST attempt that fails. */ () => expect(hook.result.current.isError).toBe(true));
    expect(fetch).toHaveBeenCalledTimes(2);
    hook.rerender();
    await Promise.resolve();
    expect(fetch).toHaveBeenCalledTimes(2);

    // A newer incomplete Zero row after the REST error triggers one fresh REST retry and recovers.
    replica.list = [zeroPublication({ dataset: null })];
    hook.rerender();
    await waitFor(/** New Zero epoch retries REST once after the previous error. */ () => expect(fetch).toHaveBeenCalledTimes(3));
    await waitFor(/** Recovery response replaces the error state with count 7. */ () => {
      expect(hook.result.current.isError).toBe(false);
      expect(hook.result.current.data?.items[0]?.scoredRunCount).toBe(7);
    });

    // A failed disconnect fallback also stays idle until an explicit refetch recovers.
    replica.list = [zeroPublication({ signedInScoredRunCount: 11 })];
    hook.rerender();
    replica.list = undefined;
    hook.rerender();
    await waitFor(/** Disconnect fallback fails once without looping. */ () => expect(hook.result.current.isError).toBe(true));
    expect(fetch).toHaveBeenCalledTimes(4);
    hook.rerender();
    await Promise.resolve();
    expect(fetch).toHaveBeenCalledTimes(4);

    await hook.result.current.refetch();
    await waitFor(/** Explicit retry recovers cleanly to count 11. */ () => {
      expect(hook.result.current.isError).toBe(false);
      expect(hook.result.current.data?.items[0]?.scoredRunCount).toBe(11);
    });
    expect(fetch).toHaveBeenCalledTimes(5);
    client.clear();
  });
});

describe("useDataset over Zero", /** Cover canonical benchmark detail header reads over Zero and REST fallback. */ () => {
  it("renders canonical header and provenance from Zero with 0 REST calls, including historical publications", /** Verify full Zero provenance mapping for a historical publication UUID. */ () => {
    replica.detail = zeroPublication({ datasetId: OLD_APEX_ID, isCurrent: false, signedInScoredRunCount: 7 });
    const fetch = vi.spyOn(datasetApi, "fetchDataset");
    const { Wrapper } = makeWrapper();

    const hook = renderHook(/** Read canonical header by UUID. */ () => useDataset(OLD_APEX_ID, "dev-contributor"), { wrapper: Wrapper });
    expect(hook.result.current.isPending).toBe(false);
    expect(hook.result.current.data).toEqual({
      id: OLD_APEX_ID,
      org: "mercor",
      name: "mercor/apex-agents",
      version: "1.0.0",
      taskCount: 48,
      scoredRunCount: 7,
      matchingTaskCount: null,
      licenseExpression: "Apache-2.0",
      sourceRevision: "v1.0.0",
      description: "Financial analysis tasks.",
      sourcePublishedAt: "2026-06-18T00:00:00.000Z",
      derived: false,
      provenance: {
        sourceUpstream: "https://example.com/apex-agents",
        sourceRevisionKind: "release",
        sourceRevisionValue: "v1.0.0",
        sourceDigest: "sha256:" + "a".repeat(64),
        converterName: "harbor-convert",
        converterVersion: "0.4.0",
        harborVersion: "0.2.1",
        licenseExpression: "Apache-2.0",
        licenseSource: "https://example.com/apex-agents/LICENSE",
        notices: ["Copyright 2026 Mercor"],
        createdAt: "2026-07-01T12:00:00.000Z",
      },
    });
    expect(fetch).not.toHaveBeenCalled();
  });

  it("waits on ZERO_PENDING, falls back to REST on missing row or missing dataset join, and keeps signed-out visitors on REST", /** Verify ZERO_PENDING masks cached REST detail and missing rows fall back cleanly. */ async () => {
    replica.detail = ZERO_PENDING;
    const restDetail: datasetApi.DatasetDetail = {
      id: APEX_ID,
      org: "mercor",
      name: "mercor/apex-agents",
      version: "1.0.0",
      taskCount: 48,
      scoredRunCount: 2,
      matchingTaskCount: null,
      licenseExpression: "Apache-2.0",
      sourceRevision: "v1.0.0",
      description: "Financial analysis tasks.",
      sourcePublishedAt: "2026-06-18T00:00:00.000Z",
      derived: false,
      provenance: {
        sourceUpstream: "https://example.com/apex-agents",
        sourceRevisionKind: "release",
        sourceRevisionValue: "v1.0.0",
        sourceDigest: null,
        converterName: "harbor-convert",
        converterVersion: "0.4.0",
        harborVersion: "0.2.1",
        licenseExpression: "Apache-2.0",
        licenseSource: null,
        notices: [],
        createdAt: "2026-07-01T12:00:00.000Z",
      },
    };
    const fetch = vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(restDetail);
    const { client, Wrapper } = makeWrapper();
    client.setQueryData<datasetApi.DatasetDetail>(queryKeys.dataset(APEX_ID, "dev-contributor"), restDetail);

    const hook = renderHook(/** Wait while replica connects. */ () => useDataset(APEX_ID, "dev-contributor"), { wrapper: Wrapper });
    expect(hook.result.current.isPending).toBe(true);
    expect(hook.result.current.data).toBeUndefined();
    expect(fetch).not.toHaveBeenCalled();

    // Missing related dataset falls back to REST instead of rendering blank org/taskCount.
    replica.detail = zeroPublication({ dataset: null });
    hook.rerender();
    await waitFor(/** Wait for REST fallback detail. */ () => expect(hook.result.current.data?.scoredRunCount).toBe(2));
    expect(fetch).toHaveBeenCalledTimes(1);

    // Signed-out visitor skips Zero and receives REST public count.
    replica.detail = zeroPublication({ signedInScoredRunCount: 99 });
    const visitor = renderHook(/** Visitor reads REST public detail. */ () => useDataset(APEX_ID, ""), { wrapper: Wrapper });
    await waitFor(/** Visitor receives REST public count. */ () => expect(visitor.result.current.data?.scoredRunCount).toBe(2));
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(replica.detailCalls.at(-1)).toEqual({ datasetId: APEX_ID, enabled: false });
  });

  it("refreshes a cached REST detail header after live Zero disconnects without adding GETs when Zero is off", /** Losing live Zero must invalidate the pre-Zero 30 s detail cache, while Zero-off stays cached. */ async () => {
    const staleDetail: datasetApi.DatasetDetail = {
      id: APEX_ID,
      org: "mercor",
      name: "mercor/apex-agents",
      version: "1.0.0",
      taskCount: 48,
      scoredRunCount: 1,
      matchingTaskCount: null,
      licenseExpression: "Apache-2.0",
      sourceRevision: "v1.0.0",
      description: "Financial analysis tasks.",
      sourcePublishedAt: "2026-06-18T00:00:00.000Z",
      derived: false,
      provenance: {
        sourceUpstream: "https://example.com/apex-agents",
        sourceRevisionKind: "release",
        sourceRevisionValue: "v1.0.0",
        sourceDigest: null,
        converterName: "harbor-convert",
        converterVersion: "0.4.0",
        harborVersion: "0.2.1",
        licenseExpression: "Apache-2.0",
        licenseSource: null,
        notices: [],
        createdAt: "2026-07-01T12:00:00.000Z",
      },
    };
    const freshDetail: datasetApi.DatasetDetail = { ...staleDetail, scoredRunCount: 9 };
    const fetch = vi.spyOn(datasetApi, "fetchDataset")
      .mockResolvedValueOnce(staleDetail)
      .mockResolvedValue(freshDetail);
    const client = createQueryClient();
    /** Provide production 30 s staleTime defaults. */
    function ProdWrapper({ children }: { children: ReactNode }) {
      return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    }

    replica.detail = undefined;
    const first = renderHook(/** Read REST detail when Zero is off. */ () => useDataset(APEX_ID, "dev-contributor"), { wrapper: ProdWrapper });
    await waitFor(/** Wait for initial REST detail. */ () => expect(first.result.current.data?.scoredRunCount).toBe(1));
    first.unmount();
    const second = renderHook(/** Remount while Zero stays off. */ () => useDataset(APEX_ID, "dev-contributor"), { wrapper: ProdWrapper });
    expect(second.result.current.data?.scoredRunCount).toBe(1);
    expect(fetch).toHaveBeenCalledTimes(1);

    replica.detail = zeroPublication({ signedInScoredRunCount: 9 });
    second.rerender();
    expect(second.result.current.data?.scoredRunCount).toBe(9);

    replica.detail = undefined;
    second.rerender();
    await waitFor(/** Losing Zero refetches REST instead of serving the stale cached detail. */ () => expect(fetch).toHaveBeenCalledTimes(2));
    await waitFor(/** Fresh REST detail replaces the stale pre-Zero count. */ () => expect(second.result.current.data?.scoredRunCount).toBe(9));

    // Late detail REST fallback resolving after Zero reconnects must not erase the newer marker.
    let resolveLate!: (value: datasetApi.DatasetDetail) => void;
    fetch.mockImplementationOnce(/** Hold the detail fallback in flight until Zero reconnects. */ () =>
      new Promise<datasetApi.DatasetDetail>(/** Capture resolver to settle the stale detail REST read later. */ (resolve) => {
        resolveLate = resolve;
      }),
    );
    fetch.mockResolvedValue({ ...staleDetail, scoredRunCount: 15 });

    replica.detail = zeroPublication({ signedInScoredRunCount: 12 });
    second.rerender();
    replica.detail = undefined;
    second.rerender();
    await waitFor(/** Disconnect starts the third detail REST fetch. */ () => expect(fetch).toHaveBeenCalledTimes(3));
    replica.detail = zeroPublication({ signedInScoredRunCount: 15 });
    second.rerender();
    // Disconnect a second time before the older detail REST fallback settles.
    replica.detail = undefined;
    second.rerender();
    await waitFor(/** A second disconnect starts a fresh fourth detail REST fetch instead of reusing the pre-reconnect request. */ () => expect(fetch).toHaveBeenCalledTimes(4));
    resolveLate({ ...staleDetail, scoredRunCount: 12 });
    await waitFor(/** Fresh REST detail catches up to 15 and is not overwritten by the late 12-count detail. */ () => expect(second.result.current.data?.scoredRunCount).toBe(15));
    client.clear();
  });

  it("refreshes cached REST detail when Zero delivers an incomplete row", /** Incomplete Zero detail fallback must bypass the 30 s REST cache too. */ async () => {
    const staleDetail: datasetApi.DatasetDetail = {
      id: APEX_ID,
      org: "mercor",
      name: "mercor/apex-agents",
      version: "1.0.0",
      taskCount: 48,
      scoredRunCount: 1,
      matchingTaskCount: null,
      licenseExpression: "Apache-2.0",
      sourceRevision: "v1.0.0",
      description: "Financial analysis tasks.",
      sourcePublishedAt: "2026-06-18T00:00:00.000Z",
      derived: false,
      provenance: {
        sourceUpstream: "https://example.com/apex-agents",
        sourceRevisionKind: "release",
        sourceRevisionValue: "v1.0.0",
        sourceDigest: null,
        converterName: "harbor-convert",
        converterVersion: "0.4.0",
        harborVersion: "0.2.1",
        licenseExpression: "Apache-2.0",
        licenseSource: null,
        notices: [],
        createdAt: "2026-07-01T12:00:00.000Z",
      },
    };
    let resolveInFlight!: (value: datasetApi.DatasetDetail) => void;
    const fetch = vi.spyOn(datasetApi, "fetchDataset")
      .mockImplementationOnce(/** Hold the initial detail REST read in flight while an incomplete Zero row arrives. */ () =>
        new Promise<datasetApi.DatasetDetail>(/** Capture resolver for the initial detail REST read. */ (resolve) => {
          resolveInFlight = resolve;
        }),
      )
      .mockResolvedValueOnce({ ...staleDetail, scoredRunCount: 7 })
      .mockResolvedValue({ ...staleDetail, scoredRunCount: 11 });
    const client = createQueryClient();
    /** Provide production 30 s staleTime defaults. */
    function ProdWrapper({ children }: { children: ReactNode }) {
      return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    }

    replica.detail = undefined;
    const hook = renderHook(/** Start initial detail REST read first. */ () => useDataset(APEX_ID, "dev-contributor"), { wrapper: ProdWrapper });
    await waitFor(/** Wait for initial detail REST request to start. */ () => expect(fetch).toHaveBeenCalledTimes(1));

    // Incomplete Zero detail arriving while REST is in flight must trigger a follow-up REST read after settlement.
    replica.detail = zeroPublication({ dataset: null });
    hook.rerender();
    resolveInFlight(staleDetail);
    await waitFor(/** Superseded in-flight detail REST read triggers a fresh second read after settling. */ () => expect(fetch).toHaveBeenCalledTimes(2));
    await waitFor(/** Rendered detail catches up to the post-Zero REST response. */ () => expect(hook.result.current.data?.scoredRunCount).toBe(7));

    // Another incomplete Zero detail while REST is cached and idle also bypasses the 30 s cache.
    replica.detail = zeroPublication({ dataset: null });
    hook.rerender();
    await waitFor(/** Idle cached REST detail also refetches on a new incomplete Zero row. */ () => expect(fetch).toHaveBeenCalledTimes(3));
    await waitFor(/** Rendered detail updates from the third REST read. */ () => expect(hook.result.current.data?.scoredRunCount).toBe(11));
    client.clear();
  });
});

/** Build a healthy stored-facet Zero snapshot covering two current publications. */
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
    counts: [
      { countId: 1, datasetId: APEX_ID, domainKey: "finance_accounting", capabilityKey: null, taskCount: 30 },
      { countId: 2, datasetId: APEX_ID, domainKey: null, capabilityKey: "tool_api_use", taskCount: 18 },
      { countId: 3, datasetId: APEX_ID, domainKey: "finance_accounting", capabilityKey: "tool_api_use", taskCount: 14 },
      { countId: 4, datasetId: AGENCY_ID, domainKey: "health_medicine", capabilityKey: null, taskCount: 12 },
      { countId: 5, datasetId: AGENCY_ID, domainKey: null, capabilityKey: "tool_api_use", taskCount: 9 },
      { countId: 6, datasetId: AGENCY_ID, domainKey: "health_medicine", capabilityKey: "tool_api_use", taskCount: 7 },
    ],
    taxonomyVersion: BUNDLED_TAXONOMY_REGISTRY.version,
    countsTaxonomyVersion: BUNDLED_TAXONOMY_REGISTRY.version,
    hasStaleMarks: false,
    hasCountStaleMarks: false,
    viewerOnlyMemberCount: 0,
    ...overrides,
  };
}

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

    // Count-only stale marks leave pair-based Library facets on Zero (only count-backed card filters fall back).
    replica.facets = zeroFacetsSnapshot({ hasCountStaleMarks: true });
    const countStaleFacets = renderHook(/** Facets stay on Zero when only count stale marks remain. */ () => useDatasetFacets("dev-contributor"), { wrapper: Wrapper });
    expect(countStaleFacets.result.current.data?.domains).toHaveLength(3);
    expect(fetch).not.toHaveBeenCalled();
    countStaleFacets.unmount();

    // Stale marks fall back to REST.
    replica.facets = zeroFacetsSnapshot({ hasStaleMarks: true });
    pending.rerender();
    await waitFor(/** Stale marks trigger REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(1));
    expect(pending.result.current.data).toEqual(restFacets);
    pending.unmount();

    // Taxonomy version skew falls back to REST.
    replica.facets = zeroFacetsSnapshot({ taxonomyVersion: "v999" });
    const skewed = renderHook(/** Version skew falls back to REST. */ () => useDatasetFacets("dev-contributor", { q: "skew" }), { wrapper: Wrapper });
    await waitFor(/** Version skew triggers REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(2));
    skewed.unmount();

    // Viewer-only non-benchmark canonical members fall back to REST.
    replica.facets = zeroFacetsSnapshot({ viewerOnlyMemberCount: 1 });
    const privateMembers = renderHook(/** Private canonical members fall back to REST. */ () => useDatasetFacets("dev-contributor", { q: "priv" }), { wrapper: Wrapper });
    await waitFor(/** Private canonical members trigger REST fallback. */ () => expect(fetch).toHaveBeenCalledTimes(3));
    privateMembers.unmount();

    // Task-text search (`q && searchTasks`) stays on REST in PR1.
    replica.facets = zeroFacetsSnapshot();
    const taskSearch = renderHook(/** Task-text search stays on REST until PR2. */ () => useDatasetFacets("dev-contributor", { q: "health", searchTasks: true }), { wrapper: Wrapper });
    await waitFor(/** Task-text search reads REST directly. */ () => expect(fetch).toHaveBeenCalledTimes(4));
    expect(replica.facetsEnabled.at(-1)).toBe(false);
    taskSearch.unmount();

    // Signed-out visitors stay on REST.
    const visitor = renderHook(/** Visitor reads REST facets directly. */ () => useDatasetFacets(""), { wrapper: Wrapper });
    await waitFor(/** Signed-out visitor reads REST directly. */ () => expect(fetch).toHaveBeenCalledTimes(5));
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
});
