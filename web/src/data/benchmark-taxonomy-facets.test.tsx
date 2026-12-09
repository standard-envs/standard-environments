import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { ZERO_PENDING } from "@/lib/zero-connection";
import * as datasetApi from "./dataset-client";
import { queryKeys, useBenchmarkTaxonomyFacets } from "./hooks";

const { zeroFacets } = vi.hoisted(() => ({ zeroFacets: vi.fn() }));

vi.mock("@/lib/zero-reads", () => ({
  useZeroTaskFacets: (...args: unknown[]) => zeroFacets(...args),
  isZeroRevoked: (value: unknown) => typeof value === "object" && value !== null && "zeroReadRevokedAt" in value,
  useZeroReadRevokedAt: () => undefined,
  useZeroAgentVerdicts: () => undefined,
  useZeroDataset: () => undefined,
  useZeroDatasetFacetCounts: () => undefined,
  useZeroDatasetFacets: () => undefined,
  useZeroDatasets: () => undefined,
  useZeroTaskDisplay: () => undefined,
}));

const DATASET = "58000000-0000-4000-8000-000000000008";

/** Render the facet hook and show whether it is still waiting or what it settled. */
function renderFacets(datasetId: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Show the hook's pending flag or its settled list. */
  function Probe() {
    const read = useBenchmarkTaxonomyFacets(datasetId, "domain", "dev-contributor", true);
    return <span data-testid="out">{read.isPending && read.data === undefined ? "pending" : JSON.stringify(read.data)}</span>;
  }
  return render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>);
}

it("hides the filters while Zero is pending and does not read REST", () => {
  zeroFacets.mockReturnValue({ rows: ZERO_PENDING, held: false });
  const fetchFacets = vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets");
  const view = renderFacets(DATASET);
  expect(screen.getByTestId("out")).toHaveTextContent("pending");
  expect(fetchFacets).not.toHaveBeenCalled();
  view.unmount();
});

it("shows Zero's groups, nulls in the total, and does not read REST", () => {
  zeroFacets.mockReturnValue({
    rows: [
      { count: 4, domain: "billing" },
      { count: 4, domain: "auth" },
      { count: 3, domain: null },
    ],
    held: false,
  });
  const fetchFacets = vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets");
  const view = renderFacets(DATASET);
  expect(screen.getByTestId("out")).toHaveTextContent(JSON.stringify({
    items: [{ value: "auth", taskCount: 4 }, { value: "billing", taskCount: 4 }],
    total: 11,
    derived: false,
    truncated: false,
  }));
  expect(fetchFacets).not.toHaveBeenCalled();
  view.unmount();
});

it("reads REST when Zero is absent or the query was refused", async () => {
  const rest = { items: [{ value: "ops", taskCount: 2 }], total: 2, derived: false, truncated: false };
  const fetchFacets = vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockResolvedValue(rest);
  zeroFacets.mockReturnValue({ rows: undefined, held: false });
  const absent = renderFacets(DATASET);
  await waitFor(() => expect(fetchFacets).toHaveBeenCalledWith(DATASET, "domain", expect.any(AbortSignal)));
  absent.unmount();

  fetchFacets.mockClear();
  zeroFacets.mockReturnValue({ rows: { zeroReadRevokedAt: 1 }, held: false });
  const refused = renderFacets(DATASET);
  await waitFor(() => expect(fetchFacets).toHaveBeenCalledTimes(1));
  refused.unmount();
});

it("never returns a REST count cached before revocation, then shows the read after it", async () => {
  const cached = { items: [{ value: "auth", taskCount: 9 }], total: 9, derived: false, truncated: false };
  const fresh = { items: [{ value: "auth", taskCount: 2 }], total: 2, derived: false, truncated: false };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(queryKeys.benchmarkTaxonomyFacets(DATASET, "domain", "dev-contributor"), cached, { updatedAt: Date.now() });
  let resolveFresh: (value: typeof fresh) => void = () => undefined;
  const pending = new Promise<typeof fresh>((resolve) => { resolveFresh = resolve; });
  const fetchFacets = vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockImplementation(() => pending);
  zeroFacets.mockReturnValue({ rows: { zeroReadRevokedAt: 50 }, held: false });
  /** Show the hook's data, or hidden when that data is absent. */
  function Probe() {
    const read = useBenchmarkTaxonomyFacets(DATASET, "domain", "dev-contributor", true);
    return <span data-testid="out">{read.data === undefined ? "hidden" : JSON.stringify(read.data)}</span>;
  }
  const view = render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>);
  try {
    expect(screen.getByTestId("out")).toHaveTextContent("hidden");
    await waitFor(() => expect(fetchFacets).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("out")).toHaveTextContent("hidden");
    resolveFresh(fresh);
    await waitFor(() => expect(screen.getByTestId("out")).toHaveTextContent('"taskCount":2'));
  } finally {
    view.unmount();
    fetchFacets.mockRestore();
  }
});

it("keeps the derived corpus on REST", async () => {
  const rest = { items: [], total: 0, derived: true, truncated: false };
  const fetchFacets = vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockResolvedValue(rest);
  zeroFacets.mockClear();
  const view = renderFacets(datasetApi.DERIVED_CORPUS_ID);
  expect(zeroFacets).toHaveBeenCalledWith(undefined, false);
  await waitFor(() => expect(fetchFacets).toHaveBeenCalledWith(datasetApi.DERIVED_CORPUS_ID, "domain", expect.any(AbortSignal)));
  view.unmount();
});

it("narrows Zero and REST facet queries by the other filter only", async () => {
  const rest = { items: [{ value: "Analysis & Reasoning", taskCount: 69 }], total: 79, derived: false, truncated: false };
  const fetchFacets = vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockResolvedValue(rest);
  zeroFacets.mockReset();
  zeroFacets.mockReturnValue({ rows: undefined, held: false });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Probe category facets narrowed by domain. */
  function Probe() {
    const read = useBenchmarkTaxonomyFacets(DATASET, "category", "dev-contributor", true, {
      domain: "Law & Public Policy",
      category: "Analysis & Reasoning",
    });
    return <span data-testid="out">{JSON.stringify(read.data)}</span>;
  }
  const view = render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>);
  try {
    expect(zeroFacets).toHaveBeenCalledWith(
      { datasetId: DATASET, field: "category", domain: "Law & Public Policy" },
      true,
    );
    await waitFor(() => expect(fetchFacets).toHaveBeenCalledWith(
      DATASET,
      "category",
      expect.any(AbortSignal),
      { domain: "Law & Public Policy" },
    ));
  } finally {
    view.unmount();
    fetchFacets.mockRestore();
  }
});

it("marks held Zero groups as placeholderData and clears placeholderData when fresh Zero groups arrive", async () => {
  const restNarrowed = { items: [{ value: "Law & Public Policy", taskCount: 69 }], total: 73, derived: false, truncated: false };
  let resolveUnfiltered: (value: typeof restNarrowed) => void = () => undefined;
  const fetchFacets = vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockImplementation((_id, _field, _signal, filters) =>
    filters?.category
      ? Promise.resolve(restNarrowed)
      : new Promise<typeof restNarrowed>((resolve) => { resolveUnfiltered = resolve; }),
  );
  zeroFacets.mockReturnValue({ rows: undefined, held: false });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Render the domain facets and report placeholder state plus total. */
  function Probe({ category }: { category?: string }) {
    const read = useBenchmarkTaxonomyFacets(DATASET, "domain", "dev-contributor", true, category ? { category } : undefined);
    return <span data-testid="out">{`${read.isPlaceholderData}:${read.data?.total ?? "none"}`}</span>;
  }
  const view = render(<QueryClientProvider client={client}><Probe category="Analysis & Reasoning" /></QueryClientProvider>);
  try {
    await waitFor(() => expect(screen.getByTestId("out")).toHaveTextContent("false:73"));
    view.rerender(<QueryClientProvider client={client}><Probe /></QueryClientProvider>);
    await waitFor(() => expect(screen.getByTestId("out")).toHaveTextContent("true:73"));

    // Held Zero groups must still report isPlaceholderData: true so callers do not treat stale counts as current.
    zeroFacets.mockReturnValue({ rows: [{ count: 69, domain: "Law & Public Policy" }, { count: 4, domain: null }], held: true });
    view.rerender(<QueryClientProvider client={client}><Probe /></QueryClientProvider>);
    expect(screen.getByTestId("out")).toHaveTextContent("true:73");

    // Once fresh unfiltered Zero groups arrive, placeholderData clears even while an earlier REST read was placeholder.
    zeroFacets.mockReturnValue({ rows: [{ count: 79, domain: "Law & Public Policy" }, { count: 161, domain: null }], held: false });
    view.rerender(<QueryClientProvider client={client}><Probe /></QueryClientProvider>);
    expect(screen.getByTestId("out")).toHaveTextContent("false:240");
    resolveUnfiltered({ items: [], total: 240, derived: false, truncated: false });
  } finally {
    view.unmount();
    fetchFacets.mockRestore();
  }
});

it("retains the settled Zero counts through a narrowed REST handoff, then shows the fresh result", async () => {
  const fresh = { items: [{ value: "auth", taskCount: 2 }], total: 2, derived: false, truncated: false };
  let resolveRest: (value: typeof fresh) => void = () => undefined;
  const fetchFacets = vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockImplementation(
    () => new Promise((resolve) => { resolveRest = resolve; }),
  );
  zeroFacets.mockReturnValue({ rows: [{ count: 9, domain: "auth" }], held: false });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Expose the currently shown total and whether its answer belongs to the active filter. */
  function Probe({ category }: { category?: string }) {
    const read = useBenchmarkTaxonomyFacets(DATASET, "domain", "dev-contributor", true, category ? { category } : undefined);
    return <span data-testid="out">{`${read.isPlaceholderData}:${read.data?.total ?? "none"}`}</span>;
  }
  const view = render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>);
  try {
    expect(screen.getByTestId("out")).toHaveTextContent("false:9");
    expect(fetchFacets).not.toHaveBeenCalled();
    zeroFacets.mockReturnValue({ rows: undefined, held: false });
    view.rerender(<QueryClientProvider client={client}><Probe category="reasoning" /></QueryClientProvider>);
    await waitFor(() => expect(fetchFacets).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("out")).toHaveTextContent("true:9");
    resolveRest(fresh);
    await waitFor(() => expect(screen.getByTestId("out")).toHaveTextContent("false:2"));
  } finally {
    view.unmount();
    fetchFacets.mockRestore();
  }
});

it.each(["error", "revocation", "scope", "disabled"] as const)("clears retained Zero counts on %s during REST handoff", async (boundary) => {
  let rejectRest: (error: Error) => void = () => undefined;
  const fetchFacets = vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockImplementation(
    () => new Promise((_resolve, reject) => { rejectRest = reject; }),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Expose facet data and error state, with independent identity and activation controls. */
  function Probe({ category, viewer = "dev-contributor", enabled = true }: { category?: string; viewer?: string; enabled?: boolean }) {
    const read = useBenchmarkTaxonomyFacets(DATASET, "domain", viewer, enabled, category ? { category } : undefined);
    return <span data-testid="out">{`${read.isError}:${read.data?.total ?? "none"}`}</span>;
  }
  zeroFacets.mockReturnValue({ rows: [{ count: 9, domain: "auth" }], held: false });
  const view = render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>);
  try {
    expect(screen.getByTestId("out")).toHaveTextContent("false:9");
    zeroFacets.mockReturnValue({ rows: undefined, held: false });
    view.rerender(<QueryClientProvider client={client}><Probe category="reasoning" /></QueryClientProvider>);
    await waitFor(() => expect(fetchFacets).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("out")).toHaveTextContent("false:9");
    if (boundary === "error") {
      rejectRest(new Error("facet read failed"));
      await waitFor(() => expect(screen.getByTestId("out")).toHaveTextContent("true:none"));
    } else {
      if (boundary === "revocation") zeroFacets.mockReturnValue({ rows: { zeroReadRevokedAt: 50 }, held: false });
      view.rerender(<QueryClientProvider client={client}><Probe category="reasoning" viewer={boundary === "scope" ? "another-viewer" : undefined} enabled={boundary !== "disabled"} /></QueryClientProvider>);
      expect(screen.getByTestId("out")).toHaveTextContent("false:none");
    }
  } finally {
    view.unmount();
    fetchFacets.mockRestore();
  }
});
