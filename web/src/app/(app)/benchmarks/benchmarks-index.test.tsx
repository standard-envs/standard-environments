import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { DatasetSummary } from "@/data/dataset-client";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import { TEST_TAXONOMY, customBenchmark } from "@/data/custom-benchmarks.test-support";
import * as datasetApi from "@/data/dataset-client";
import * as dataHooks from "@/data/hooks";
import * as modelGroupsApi from "@/data/leaderboard-model-groups";
import * as searchV2Api from "@/data/search-v2-client";
import { RankedSearchError } from "@/data/search-v2-client";
import type { RankedDisplay } from "@/data/search-v2-zero";
import * as identityStore from "@/lib/identity-store";
import type { ZeroDatasetFacetCountsSnapshot, ZeroDatasetFacetsSnapshot, ZeroDatasetPublication } from "@/lib/zero-reads";
import { BUNDLED_TAXONOMY_REGISTRY } from "@/data/taxonomy-registry";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { openWithRetainedFailure } from "@/test/retained-failure";

import { publishedLine } from "./benchmarks-index";
import BenchmarksPage from "./page";

const zeroReplica = vi.hoisted(/** Control Zero Library rows, facets, counts, client connection, and ranked display without altering REST tests. */ () => ({
  list: undefined as ZeroDatasetPublication[] | undefined,
  facets: undefined as ZeroDatasetFacetsSnapshot | undefined,
  facetCounts: undefined as ZeroDatasetFacetCountsSnapshot | undefined,
  client: undefined as
    | {
      readonly connection: {
        readonly state: {
          readonly current: { readonly name: string; readonly reason?: unknown };
          subscribe(listener: (state: { readonly name: string; readonly reason?: unknown }) => void): () => void;
        };
      };
    }
    | undefined,
  revokedAt: undefined as number | undefined,
  rankedBenchmarks: undefined as
    | ((viewer: string, hits: readonly searchV2Api.BenchmarkHit[]) => {
      status: "pending" | "unavailable" | "withdrawn" | "live";
      items: searchV2Api.BenchmarkHit[];
    })
    | undefined,
}));

vi.mock("@/data/search-v2-zero", /** Control signed-in Zero ranked benchmark display in unit tests while defaulting to unavailable. */ () => ({
  useZeroRankedBenchmarks: (viewer: string, hits: readonly searchV2Api.BenchmarkHit[]) =>
    zeroReplica.rankedBenchmarks ? zeroReplica.rankedBenchmarks(viewer, hits) : { status: "unavailable", items: [] },
}));

vi.mock("@/lib/zero-reads", /** Stub only dataset Zero hooks and client status so existing REST tests stay unchanged. */ async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroDatasets: /** Expose mocked Zero rows to `useDatasets` without a live provider. */ (enabled: boolean) =>
    enabled ? zeroReplica.list : undefined,
  useZeroDatasetFacets: /** Expose mocked Zero facet snapshot to `useDatasetFacets` without a live provider. */ (enabled: boolean) =>
    enabled ? zeroReplica.facets : undefined,
  useZeroDatasetFacetCounts: /** Expose mocked Zero facet counts snapshot to `useDatasets` without a live provider. */ (
    _domainKey: string | null,
    _capabilityKey: string | null,
    enabled: boolean,
  ) => (enabled ? zeroReplica.facetCounts : undefined),
  useZeroReadClient: /** Expose mocked Zero connection client for `omitDisplayMetrics` checks. */ () => zeroReplica.client,
  useZeroReadRevokedAt: /** Expose mocked Zero revocation timestamp for `omitDisplayMetrics` checks. */ () => zeroReplica.revokedAt,
}));

/** Render the benchmark index with an inspectable query client. */
function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { ...render(<BenchmarksPage />, { wrapper: Wrapper }), client };
}

const APEX_AGENTS: DatasetSummary = {
  id: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
  org: "mercor",
  name: "apex-agents",
  version: "1.0.0",
  taskCount: 480,
  scoredRunCount: 3,
  licenseExpression: "CC-BY-4.0",
  sourceRevision: "abc1234",
  description: "Long-horizon tasks for autonomous workplace agents.",
  sourcePublishedAt: "2026-06-18T21:09:53Z",
  derived: false,
};

const AGENCY_BENCH: DatasetSummary = {
  id: "7c2a5b3d-5b2f-5b0f-9a3c-3a1a1c7eab22",
  org: "mercor",
  name: "agency-bench",
  version: "0.2.0",
  taskCount: 14,
  scoredRunCount: 3,
  licenseExpression: "CC-BY-4.0",
  sourceRevision: "def5678",
  description: "Backend, code, MCP, and research agency tasks.",
  sourcePublishedAt: "2026-01-19T10:43:31Z",
  derived: false,
};

const DERIVED: DatasetSummary = {
  id: datasetApi.DERIVED_CORPUS_ID,
  org: "mercor",
  name: "benchmark corpus",
  version: null,
  taskCount: 480,
  scoredRunCount: 0,
  licenseExpression: null,
  sourceRevision: null,
  description: null,
  sourcePublishedAt: null,
  derived: true,
};

function collection(...items: DatasetSummary[]) {
  return { items, total: items.length };
}

beforeEach(() => {
  zeroReplica.list = undefined;
  zeroReplica.facets = undefined;
  zeroReplica.facetCounts = undefined;
  zeroReplica.client = undefined;
  zeroReplica.revokedAt = undefined;
  zeroReplica.rankedBenchmarks = undefined;
  window.history.replaceState(null, "", "/benchmarks");
  vi.spyOn(datasetApi, "fetchDatasetFacets").mockResolvedValue({ domains: [], capabilities: [], categories: [] });
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks").mockResolvedValue([]);
  vi.spyOn(customBenchmarksApi, "fetchTaxonomyRegistry").mockResolvedValue(TEST_TAXONOMY);
  vi.spyOn(modelGroupsApi, "fetchModelGroupDefault").mockResolvedValue({ audience: null, settings_ids: {} });
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
});

describe("BenchmarksPage", () => {
  it("renders one card per benchmark, not grouped by sector", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      APEX_AGENTS,
      AGENCY_BENCH,
    ));

    renderPage();

    const headings = await screen.findAllByRole("heading", { level: 2 });
    expect(headings.map((heading) => heading.textContent)).toEqual([
      "Apex Agents",
      "Agency Bench",
    ]);
    // No sector-first grouping — there is nothing tallying "domain" here.
    expect(screen.queryByRole("group", { name: "Sectors" })).not.toBeInTheDocument();
    expect(screen.queryByText("uncategorized")).not.toBeInTheDocument();
  });

  /** The public catalog never requests the owner's private collections. */
  it("keeps private collections out of the public benchmark library", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    const privateList = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks")
      .mockResolvedValue([customBenchmark({ name: "Skill2Env hosted acceptance", taskCount: 0 })]);

    renderPage();

    expect(await screen.findByText("Apex Agents")).toBeInTheDocument();
    expect(privateList).not.toHaveBeenCalled();
    expect(screen.queryByRole("region", { name: "Mine" })).not.toBeInTheDocument();
    expect(screen.queryByText("Skill2Env hosted acceptance")).not.toBeInTheDocument();
    expect(screen.queryByText(/only you can see/)).not.toBeInTheDocument();
    expect(screen.getByText("1 benchmarks")).toBeInTheDocument();
  });

  it("puts the benchmark count on the result line beside Refresh now, not in the page header (STA-291)", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));

    renderPage();

    const count = await screen.findByText("1 benchmarks");
    expect(document.querySelector(".workspace-header")).toBeNull();
    expect(screen.getByRole("heading", { level: 1, name: "Benchmark Library" })).toHaveClass("sr-only");
    expect(count.parentElement).toContainElement(screen.getByRole("button", { name: "Refresh now" }));
    expect(count.compareDocumentPosition(screen.getByText("Apex Agents")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("keeps the benchmark count when the cards come live from Zero, which has no Refresh now (STA-291)", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    const real = dataHooks.useDatasets;
    vi.spyOn(dataHooks, "useDatasets").mockImplementation(
      (...args) => ({ ...real(...args), fromZero: true }) as ReturnType<typeof dataHooks.useDatasets>,
    );

    renderPage();

    const count = await screen.findByText("1 benchmarks");
    expect(screen.queryByRole("button", { name: "Refresh now" })).not.toBeInTheDocument();
    expect(count.compareDocumentPosition(screen.getByText("Apex Agents")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("still says how many benchmarks a search found when it found none (STA-291)", async () => {
    window.history.replaceState(null, "", "/benchmarks?q=nomatch");
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection());
    vi.spyOn(searchV2Api, "searchBenchmarks").mockResolvedValue({
      items: [],
      total: 0,
      facets: { domains: {}, capabilities: {} },
      revision: {
        binding: { manifest_digest: "sha256:empty", content_generation: 1, access_generation: 1 },
        rebuild_reason: null,
      },
      next_cursor: null,
    });

    renderPage();

    const count = await screen.findByText("0 benchmarks found");
    expect(count.closest(".workspace-header")).toBeNull();
  });

  it("derives a pretty display name from the benchmark slug", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));

    renderPage();

    expect(await screen.findByText("Apex Agents")).toBeInTheDocument();
    expect(screen.getByText("mercor/apex-agents · v1.0.0")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Apex Agents" })).toHaveAttribute("title", "Apex Agents");
  });

  it("keeps a description the card clips to two lines whole in its title", async () => {
    const long = "A broad suite of long-horizon, multi-step tasks that ask an autonomous agent to plan, call tools, read documents and produce a finished deliverable, graded against a hidden rubric.";
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection({ ...APEX_AGENTS, description: long }));

    renderPage();

    expect(await screen.findByText(long)).toHaveAttribute("title", long);
  });

  it("shows a license chip only when there is something true to say (ticket 134)", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      APEX_AGENTS,
      { ...AGENCY_BENCH, name: "unknown-license", licenseExpression: "UNKNOWN" },
    ));

    renderPage();

    expect(await screen.findByText("CC-BY-4.0")).toBeInTheDocument();
    expect(screen.queryByText("UNKNOWN")).not.toBeInTheDocument();
  });

  it("wraps cards as the available space changes, keeping empty columns", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(AGENCY_BENCH));

    renderPage();

    const grid = (await screen.findByRole("article")).parentElement as HTMLElement;
    expect(grid).toHaveClass("grid", "grid-cols-[repeat(auto-fill,minmax(min(100%,20rem),1fr))]");
  });

  it("keys the license and derived chips apart when a license reads \"derived\" (STA-290)", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(
      collection({ ...AGENCY_BENCH, licenseExpression: "derived", derived: true }),
    );
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});

    renderPage();

    const card = within(await screen.findByRole("article"));
    expect(card.getAllByText("derived")).toHaveLength(2);
    expect(errors.mock.calls.flat().join(" ")).not.toMatch(/same key/);
  });

  it("lets a long license truncate inside its chip and keeps the whole text in a title (STA-290)", async () => {
    const license = `LicenseRef-${"long-license-text-".repeat(6)}end`;
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection({ ...AGENCY_BENCH, licenseExpression: license }));

    renderPage();

    const label = await screen.findByText(license);
    const chip = label.parentElement as HTMLElement;
    expect(label).toHaveClass("truncate");
    expect(chip).toHaveAttribute("title", license);
    expect(chip).toHaveClass("min-w-0");
    expect(chip.parentElement).toHaveClass("min-w-0", "max-w-1/2");
    expect(chip.parentElement).not.toHaveClass("shrink-0");
  });

  it("shows each benchmark's own total task count, never another's", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      APEX_AGENTS,
      AGENCY_BENCH,
    ));

    renderPage();

    // agencybench (14 tasks total) must never show apex-agents' 480, or any
    // count crossed from the other benchmark, and vice versa.
    const agencyCard = (await screen.findByText("Agency Bench")).closest("a");
    expect(agencyCard).not.toBeNull();
    expect(agencyCard).toHaveTextContent("14 tasks");
    expect(agencyCard).not.toHaveTextContent("480");

    const apexCard = screen.getByText("Apex Agents").closest("a");
    expect(apexCard).not.toBeNull();
    expect(apexCard).toHaveTextContent("480 tasks");
    expect(apexCard).not.toHaveTextContent("14 tasks");
  });

  it("shows each benchmark's successfully scored run count", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      { ...APEX_AGENTS, scoredRunCount: 7 },
      { ...AGENCY_BENCH, scoredRunCount: 0 },
    ));

    renderPage();

    expect(await screen.findByText("7 scored runs")).toBeInTheDocument();
    expect(screen.getByText("0 scored runs")).toBeInTheDocument();
  });

  it("keeps the leaderboard off the card: it offers Start A Campaign and no leaderboard button", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));

    renderPage();

    const card = await screen.findByRole("article");
    expect(within(card).getByRole("button", { name: "Start A Campaign" })).toBeInTheDocument();
    expect(within(card).queryByRole("button", { name: /leaderboard/i })).not.toBeInTheDocument();
  });

  it("uses the server total instead of the number of loaded cards", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue({
      items: [APEX_AGENTS],
      total: 73,
    });

    renderPage();

    expect(await screen.findByText("73 benchmarks")).toBeInTheDocument();
    expect(screen.queryByText("1 benchmark")).not.toBeInTheDocument();
  });

  it("shows the server total and makes the final publication reachable", async () => {
    const items = Array.from({ length: 73 }, (_, index) => ({
      ...APEX_AGENTS,
      id: `dataset-${index.toString().padStart(2, "0")}`,
      name: `benchmark-${index.toString().padStart(2, "0")}`,
    }));
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue({ items, total: 73 });

    renderPage();

    expect(await screen.findByText("73 benchmarks")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Benchmark 72" })).toBeInTheDocument();
  });

  it("renders the server-provided activity and publication order", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      APEX_AGENTS,
      {
        ...AGENCY_BENCH,
        id: "8d3b6c4e-6c3f-6c1f-ab4d-4b2b2d8fbc33",
        name: "zebra-suite",
        scoredRunCount: 8,
      },
      AGENCY_BENCH,
    ));

    renderPage();
    await screen.findByText("Zebra Suite");

    const headings = screen.getAllByRole("heading", { level: 2 });
    expect(headings.map((heading) => heading.textContent)).toEqual([
      "Apex Agents",
      "Zebra Suite",
      "Agency Bench",
    ]);
    expect(
      screen.queryByRole("combobox", { name: "Sort benchmarks" }),
    ).not.toBeInTheDocument();
  });

  it("links each card straight to its own detail page, no sector query", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));

    renderPage();

    // The Library | Community switch links too; the card is the link that names its benchmark.
    expect(await screen.findByRole("link", { name: /Apex Agents/ })).toHaveAttribute(
      "href",
      "/benchmarks/6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
    );
    expect(screen.getByRole("link", { name: "Community" })).toHaveAttribute("href", "/benchmarks/custom");
  });

  it("never doubles the org prefix when name already carries it", async () => {
    // Live wire shape (`GET /datasets`, verified): `org` and `name` both
    // qualify the same benchmark — org: "gair", name: "gair/agencybench" —
    // so the slug line must show `name` as-is, not `${org}/${name}`.
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      {
        id: "3610d952-ff91-4008-8d96-d6517423aee7",
        org: "gair",
        name: "gair/agencybench",
        version: "1.0.0",
        taskCount: 14,
        scoredRunCount: 0,
        licenseExpression: "UNKNOWN",
        sourceRevision: "a45098c",
        description: "Agency benchmark.",
        sourcePublishedAt: null,
        derived: false,
      },
    ));

    renderPage();

    expect(await screen.findByText("AgencyBench")).toBeInTheDocument();
    expect(screen.getByText("gair/agencybench · v1.0.0")).toBeInTheDocument();
    expect(screen.queryByText("gair/gair/agencybench")).not.toBeInTheDocument();
  });

  it("never uses Lite as the AgencyBench card title", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      { ...AGENCY_BENCH, org: "gair", name: "lite" },
    ));

    renderPage();

    expect(await screen.findByText("AgencyBench")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Lite" })).not.toBeInTheDocument();
  });

  it("keeps the benchmark family in qualified lite-edition titles", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      {
        ...APEX_AGENTS,
        org: "aa-briefcase",
        name: "aa-briefcase/lite",
      },
    ));

    renderPage();

    expect(await screen.findByText("AA Briefcase Lite")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Lite" })).not.toBeInTheDocument();
  });

  it("shows the publication date immediately above the description", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      APEX_AGENTS,
      AGENCY_BENCH,
    ));

    renderPage();

    const description = await screen.findByText(
      "Long-horizon tasks for autonomous workplace agents.",
    );
    // 21:09 UTC is Jun 18 in New York and already Jun 19 in Tokyo.
    expect(publishedLine("2026-06-18T21:09:53Z", "America/New_York")).toBe("Published Jun 18, 2026");
    expect(publishedLine("2026-06-18T21:09:53Z", "Asia/Tokyo")).toBe("Published Jun 19, 2026");
    const tasksPublished = publishedLine("2026-06-18T21:09:53Z");
    const agencyPublished = publishedLine("2026-01-19T10:43:31Z");
    expect(screen.getByText(tasksPublished)).toBeInTheDocument();
    expect(
      screen.getByText(tasksPublished).compareDocumentPosition(description) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    const agencyDescription = screen.getByText(
      "Backend, code, MCP, and research agency tasks.",
    );
    expect(screen.getByText(agencyPublished)).toBeInTheDocument();
    expect(
      screen
        .getByText(agencyPublished)
        .compareDocumentPosition(agencyDescription) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("names the gap when the benchmark row is derived from the task index", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(DERIVED));

    renderPage();

    expect(await screen.findByText("GET /datasets")).toBeInTheDocument();
    expect(screen.getByText("derived")).toBeInTheDocument();
    expect(within(screen.getByRole("article")).queryByRole("button")).not.toBeInTheDocument();
  });

  it("keeps cached benchmark cards visible after a refresh failure and allows recovery", async () => {
    const user = userEvent.setup();
    const read = vi.spyOn(datasetApi, "fetchDatasets")
      .mockResolvedValueOnce(collection(APEX_AGENTS))
      .mockRejectedValueOnce(new Error("Benchmark refresh unavailable"))
      .mockResolvedValue(collection(APEX_AGENTS, AGENCY_BENCH));
    const { client } = renderPage();
    expect(await screen.findByRole("heading", { name: "Apex Agents" })).toBeInTheDocument();
    await act(async () => { await client.refetchQueries({ queryKey: ["datasets"] }); });
    expect(await screen.findByRole("alert")).toHaveTextContent("Benchmark refresh unavailable Showing saved results.");
    expect(screen.getByRole("heading", { name: "Apex Agents" })).toBeInTheDocument();
    expect(screen.getByText("1 benchmarks")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Refresh now" }));
    expect(await screen.findByRole("heading", { name: "Agency Bench" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByText("2 benchmarks")).toBeInTheDocument();
    expect(read).toHaveBeenCalledTimes(3);
  });

  it("omits REST freshness controls for Zero-backed cards and keeps them on REST", /** Guard `fromZero` suppression of `<BenchmarkFreshness>` at the index level. */ async () => {
    const fetch = vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    const fetchFacets = vi.spyOn(datasetApi, "fetchDatasetFacets").mockResolvedValue({ domains: [], capabilities: [], categories: [] });
    const zeroRow: ZeroDatasetPublication = {
      datasetId: APEX_AGENTS.id,
      name: "mercor/apex-agents",
      version: "1.0.0",
      sourceRevisionKind: "release",
      sourceRevisionValue: "abc1234",
      converterName: "harbor-convert",
      converterVersion: "0.4.0",
      harborVersion: "0.2.1",
      sourceUpstream: "https://example.com/apex-agents",
      sourceDigest: null,
      sourcePublishedAt: Date.parse("2026-06-18T21:09:53Z"),
      licenseExpression: "CC-BY-4.0",
      licenseSource: null,
      notices: [],
      createdAt: Date.parse("2026-07-01T12:00:00Z"),
      signedInScoredRunCount: 3,
      isCurrent: true,
      dataset: {
        datasetId: APEX_AGENTS.id,
        name: "mercor/apex-agents",
        org: "mercor",
        taskCount: 480,
        description: APEX_AGENTS.description,
      },
    };
    zeroReplica.list = [zeroRow];
    zeroReplica.facets = {
      publications: [zeroRow],
      pairs: [
        { pairId: 1, datasetId: APEX_AGENTS.id, domainKey: "finance_accounting", domainLabel: "Finance & Accounting", capabilityKey: "tool_api_use", capabilityLabel: "Tool & API Use" },
      ],
      taxonomyVersion: BUNDLED_TAXONOMY_REGISTRY.version,
      summariesTaxonomyVersion: BUNDLED_TAXONOMY_REGISTRY.version,
      hasStaleMarks: false,
      hasSummaryStaleMarks: false,
      hasViewerOnlyStaleMarks: false,
      hasMalformedSummaries: false,
      viewerOnlyReady: true,
      viewerOnlyMemberCount: 0,
    };
    zeroReplica.facetCounts = {
      publications: [zeroRow],
      counts: [
        { countId: 1, datasetId: APEX_AGENTS.id, domainKey: "finance_accounting", capabilityKey: null, taskCount: 120 },
      ],
      countsTaxonomyVersion: BUNDLED_TAXONOMY_REGISTRY.version,
      hasStaleMarks: false,
      hasCountStaleMarks: false,
      hasViewerOnlyStaleMarks: false,
      viewerOnlyReady: true,
      viewerOnlyMemberCount: 0,
    };

    const user = userEvent.setup();
    const zeroView = renderPage();
    expect(await screen.findByRole("heading", { level: 2, name: "Apex Agents" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Refresh now" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("combobox", { name: "Domain" }));
    await user.click(screen.getByRole("option", { name: /Finance & Accounting/ }));
    expect(await screen.findByText(/120 matching tasks/)).toBeInTheDocument();
    expect(fetch).not.toHaveBeenCalled();
    expect(fetchFacets).not.toHaveBeenCalled();
    zeroView.unmount();

    zeroReplica.list = undefined;
    zeroReplica.facets = undefined;
    zeroReplica.facetCounts = undefined;
    renderPage();
    expect(await screen.findByRole("heading", { level: 2, name: "Apex Agents" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh now" })).toBeInTheDocument();
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetchFacets).toHaveBeenCalledTimes(1);
  });

  it("reports a failure as an alert rather than an empty index", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockRejectedValue(
      new Error("Dataset request failed with HTTP 503"),
    );

    renderPage();

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Dataset request failed with HTTP 503",
    );
    expect(screen.queryByRole("heading", { level: 2 })).not.toBeInTheDocument();
  });

  it("says nothing is visible rather than rendering an empty grid", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection());

    renderPage();

    expect(
      await screen.findByText("No published benchmarks are visible."),
    ).toBeInTheDocument();
  });
});

describe("BenchmarksPage Search v2", () => {
  const revision = {
    binding: { manifest_digest: "sha256:v2", content_generation: 4, access_generation: 2 },
    rebuild_reason: null,
  } as const;

  it("keeps unfiltered /benchmarks on Zero with zero calls to searchBenchmarks", async () => {
    const ranked = vi.spyOn(searchV2Api, "searchBenchmarks");
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));

    renderPage();

    expect(await screen.findByRole("heading", { level: 2, name: "Apex Agents" })).toBeInTheDocument();
    expect(ranked).not.toHaveBeenCalled();
  });

  it("preserves ranked relevance order, renders match and empirical badges, and paginates with Load more benchmarks", async () => {
    const user = userEvent.setup();
    window.history.replaceState(null, "", "/benchmarks?q=finance");
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      { ...APEX_AGENTS, scoredRunCount: 99 },
      { ...AGENCY_BENCH, scoredRunCount: 1 },
    ));
    const search = vi.spyOn(searchV2Api, "searchBenchmarks")
      .mockResolvedValueOnce({
        items: [
          {
            dataset_id: AGENCY_BENCH.id,
            matching_task_count: 9,
            visible_member_count: 14,
            reason: { kind: "exact", fields: ["name"] },
            empirical_metrics: {
              source: "internal_ge",
              model_count: 4,
              strongest_score: 0.5,
              weakest_score: 0.1,
              mean_score: 0.28,
              difficulty_band: "hard",
              typical_runtime_sec: 12,
              scored_task_count: 10,
              total_task_count: 14,
            },
          },
        ],
        total: 2,
        facets: { domains: { finance_accounting: 2 }, capabilities: { tool_api_use: 1 } },
        revision,
        next_cursor: "page-2",
      })
      .mockResolvedValueOnce({
        items: [
          {
            dataset_id: APEX_AGENTS.id,
            matching_task_count: 0,
            visible_member_count: 480,
            reason: { kind: "direct", fields: ["description"] },
            empirical_metrics: null,
          },
        ],
        total: 2,
        facets: { domains: { finance_accounting: 2 }, capabilities: { tool_api_use: 1 } },
        revision,
        next_cursor: null,
      });

    renderPage();

    expect(await screen.findByText("2 benchmarks found")).toBeInTheDocument();
    expect(screen.getByText("Exact match")).toBeInTheDocument();
    expect(screen.getByText("Empirical: hard")).toBeInTheDocument();
    expect(screen.getByText("9 matching of 14 tasks")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Load more benchmarks" }));
    await waitFor(() => expect(screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent)).toEqual([
      "Agency Bench",
      "Apex Agents",
    ]));
    expect(screen.getByText("480 tasks")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "View 0 matching tasks" })).toBeNull();
    expect(screen.getAllByText(/^Empirical:/)).toHaveLength(1);
    expect(search).toHaveBeenNthCalledWith(2, expect.objectContaining({ q: "finance", cursor: "page-2" }), expect.any(Object));
  });

  it("renders a minimal fallback card without invented counts or campaign actions when a ranked hit is absent from catalog", async () => {
    const missingId = "99999999-9999-4999-8999-999999999999";
    window.history.replaceState(null, "", "/benchmarks?q=newsuite");
    vi.spyOn(datasetApi, "fetchDatasets").mockRejectedValue(new Error("Catalog unavailable"));
    vi.spyOn(searchV2Api, "searchBenchmarks").mockResolvedValue({
      items: [{
        dataset_id: missingId,
        matching_task_count: 3,
        visible_member_count: 12,
        reason: { kind: "member", fields: ["keywords"] },
        empirical_metrics: null,
      }],
      total: 1,
      facets: { domains: {}, capabilities: {} },
      revision,
      next_cursor: null,
    });

    renderPage();

    const card = await screen.findByRole("article");
    expect(within(card).getByRole("heading", { level: 2, name: missingId })).toBeInTheDocument();
    expect(within(card).getByRole("link", { name: new RegExp(missingId) })).toHaveAttribute("href", `/benchmarks/${missingId}`);
    expect(within(card).getByText("3 matching tasks")).toBeInTheDocument();
    expect(within(card).queryByRole("link", { name: "View 3 matching tasks" })).toHaveAttribute("href", `/benchmarks/tasks?q=newsuite&dataset_id=${missingId}`);
    expect(within(card).getByText("3 matching of 12 tasks")).toBeInTheDocument();
    expect(within(card).queryByText(`/${missingId}`)).not.toBeInTheDocument();
    expect(within(card).queryByText(/scored runs/)).not.toBeInTheDocument();
    expect(within(card).queryByText("No description yet.")).not.toBeInTheDocument();
    expect(within(card).queryByRole("button", { name: "Start A Campaign" })).not.toBeInTheDocument();
    expect(await screen.findByRole("alert")).toHaveTextContent("Benchmark metadata could not be loaded.");
  });

  it("waits for pending catalog hydration before rendering ranked cards instead of flashing raw IDs", async () => {
    window.history.replaceState(null, "", "/benchmarks?q=finance");
    let resolveCatalog!: (value: datasetApi.DatasetCollection) => void;
    vi.spyOn(datasetApi, "fetchDatasets").mockImplementation(
      /** Hold catalog hydration pending until the test releases it. */
      () => new Promise((resolve) => { resolveCatalog = resolve; }),
    );
    vi.spyOn(searchV2Api, "searchBenchmarks").mockResolvedValue({
      items: [{
        dataset_id: APEX_AGENTS.id,
        matching_task_count: 5,
        visible_member_count: 480,
        reason: { kind: "exact", fields: ["name"] },
        empirical_metrics: null,
      }],
      total: 1,
      facets: { domains: {}, capabilities: {} },
      revision,
      next_cursor: null,
    });

    renderPage();

    await waitFor(() => expect(resolveCatalog).toBeDefined());
    expect(screen.getByText("loading…")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { level: 2, name: APEX_AGENTS.id })).not.toBeInTheDocument();

    await act(async () => { resolveCatalog(collection(APEX_AGENTS)); });
    expect(await screen.findByRole("heading", { level: 2, name: "Apex Agents" })).toBeInTheDocument();
  });

  it("falls back to legacy catalog with status banner on 503 search_unavailable for plain keywords and recovers on Retry", async () => {
    const user = userEvent.setup();
    window.history.replaceState(null, "", "/benchmarks?q=finance");
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    vi.spyOn(searchV2Api, "searchBenchmarks")
      .mockRejectedValueOnce(new RankedSearchError("Search index unavailable", 503, "search_unavailable"))
      .mockResolvedValueOnce({
        items: [{
          dataset_id: APEX_AGENTS.id,
          matching_task_count: 4,
          visible_member_count: 480,
          reason: { kind: "exact", fields: ["name"] },
          empirical_metrics: null,
        }],
        total: 1,
        facets: { domains: {}, capabilities: {} },
        revision,
        next_cursor: null,
      });

    renderPage();

    expect(await screen.findByRole("status")).toHaveTextContent(
      "Ranked search is temporarily unavailable. Showing standard catalog matching.",
    );
    expect(await screen.findByRole("heading", { level: 2, name: "Apex Agents" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Exact match")).toBeInTheDocument();
    expect(screen.queryByText(/Showing standard catalog matching/)).not.toBeInTheDocument();
  });

  it("blocks unfiltered fallback on 503 when advanced filters are active and lets the user clear them", async () => {
    const user = userEvent.setup();
    window.history.replaceState(null, "", "/benchmarks?app_slug=slack");
    const legacyFetch = vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    vi.spyOn(searchV2Api, "searchBenchmarks").mockRejectedValue(
      new RankedSearchError("Search index unavailable", 503, "search_unavailable"),
    );

    renderPage();

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Ranked search is temporarily unavailable. Advanced filters require the search index.");
    expect(legacyFetch).not.toHaveBeenCalled();
    expect(screen.queryByRole("heading", { level: 2, name: "Apex Agents" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Clear advanced filters" }));
    expect(window.location.search).toBe("");
    expect(await screen.findByRole("heading", { level: 2, name: "Apex Agents" })).toBeInTheDocument();
  });

  it("restarts from page 1 with a status banner on 409 stale_cursor during Load more", async () => {
    const user = userEvent.setup();
    window.history.replaceState(null, "", "/benchmarks?q=finance");
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS, AGENCY_BENCH));
    vi.spyOn(searchV2Api, "searchBenchmarks")
      .mockResolvedValueOnce({
        items: [{ dataset_id: APEX_AGENTS.id, matching_task_count: 1, visible_member_count: 480, reason: { kind: "direct", fields: ["name"] }, empirical_metrics: null }],
        total: 2,
        facets: { domains: {}, capabilities: {} },
        revision,
        next_cursor: "stale-cursor",
      })
      .mockRejectedValueOnce(new RankedSearchError("Restart paging", 409, "stale_cursor"))
      .mockResolvedValueOnce({
        items: [{ dataset_id: AGENCY_BENCH.id, matching_task_count: 2, visible_member_count: 14, reason: { kind: "exact", fields: ["name"] }, empirical_metrics: null }],
        total: 1,
        facets: { domains: {}, capabilities: {} },
        revision,
        next_cursor: null,
      });

    renderPage();

    expect(await screen.findByRole("heading", { level: 2, name: "Apex Agents" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Load more benchmarks" }));
    expect(await screen.findByRole("status")).toHaveTextContent("Results updated; restarted from page 1.");
    expect(await screen.findByRole("heading", { level: 2, name: "Agency Bench" })).toBeInTheDocument();
  });

  it("clears retained cards and renders an alert on 401 unauthorized", async () => {
    window.history.replaceState(null, "", "/benchmarks?q=finance");
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    vi.spyOn(searchV2Api, "searchBenchmarks").mockRejectedValue(
      new RankedSearchError("Invalid credential", 401, "unauthorized"),
    );

    renderPage();

    expect(await screen.findByRole("alert")).toHaveTextContent("Invalid credential");
    expect(screen.queryByRole("heading", { level: 2 })).not.toBeInTheDocument();
  });

  it("keeps fallback cards and advanced-filter alert visible while a 503 retry is pending", async () => {
    const user = userEvent.setup();
    window.history.replaceState(null, "", "/benchmarks?q=finance");
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    let resolveRetry!: (value: searchV2Api.RankedPage<searchV2Api.BenchmarkHit>) => void;
    vi.spyOn(searchV2Api, "searchBenchmarks")
      .mockRejectedValueOnce(new RankedSearchError("Search index unavailable", 503, "search_unavailable"))
      .mockImplementationOnce(() => new Promise((resolve) => { resolveRetry = resolve; }));

    const first = renderPage();
    expect(await screen.findByRole("status")).toHaveTextContent("Showing standard catalog matching.");
    expect(await screen.findByRole("heading", { level: 2, name: "Apex Agents" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(resolveRetry).toBeDefined());
    expect(screen.getByRole("status")).toHaveTextContent("Showing standard catalog matching.");
    expect(screen.getByRole("heading", { level: 2, name: "Apex Agents" })).toBeInTheDocument();
    expect(screen.queryByText("loading…")).not.toBeInTheDocument();

    await act(async () => {
      resolveRetry({
        items: [{
          dataset_id: APEX_AGENTS.id,
          matching_task_count: 4,
          visible_member_count: 480,
          reason: { kind: "exact", fields: ["name"] },
          empirical_metrics: null,
        }],
        total: 1,
        facets: { domains: {}, capabilities: {} },
        revision,
        next_cursor: null,
      });
    });
    expect(await screen.findByText("Exact match")).toBeInTheDocument();
    first.unmount();

    window.history.replaceState(null, "", "/benchmarks?app_slug=slack");
    let resolveAdvancedRetry!: (value: searchV2Api.RankedPage<searchV2Api.BenchmarkHit>) => void;
    vi.spyOn(searchV2Api, "searchBenchmarks")
      .mockRejectedValueOnce(new RankedSearchError("Search index unavailable", 503, "search_unavailable"))
      .mockImplementationOnce(() => new Promise((resolve) => { resolveAdvancedRetry = resolve; }));
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("Advanced filters require the search index.");
    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(resolveAdvancedRetry).toBeDefined());
    expect(screen.getByRole("alert")).toHaveTextContent("Advanced filters require the search index.");
    expect(screen.getByRole("button", { name: "Clear advanced filters" })).toBeInTheDocument();
    expect(screen.queryByText("loading…")).not.toBeInTheDocument();
  });

  it("uses live Zero ranked empirical metrics for signed-in viewers while preserving server order", async () => {
    window.history.replaceState(null, "", "/benchmarks?q=finance");
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS, AGENCY_BENCH));
    vi.spyOn(searchV2Api, "searchBenchmarks").mockResolvedValue({
      items: [
        {
          dataset_id: AGENCY_BENCH.id,
          matching_task_count: 9,
          visible_member_count: 14,
          reason: { kind: "exact", fields: ["name"] },
          empirical_metrics: null,
        },
        {
          dataset_id: APEX_AGENTS.id,
          matching_task_count: 2,
          visible_member_count: 480,
          reason: { kind: "direct", fields: ["description"] },
          empirical_metrics: {
            source: "public_leaderboard",
            model_count: 3,
            strongest_score: 0.4,
            weakest_score: 0.1,
            mean_score: 0.25,
            difficulty_band: "hard",
            typical_runtime_sec: 15,
            scored_task_count: 10,
            total_task_count: 480,
          },
        },
      ],
      total: 2,
      facets: { domains: {}, capabilities: {} },
      revision,
      next_cursor: null,
    });
    zeroReplica.rankedBenchmarks = (_viewer, hits) => ({
      status: "live",
      items: hits.map((hit) => hit.dataset_id === AGENCY_BENCH.id
        ? {
          ...hit,
          empirical_metrics: {
            source: "internal_ge",
            model_count: 5,
            strongest_score: 0.9,
            weakest_score: 0.7,
            mean_score: 0.8,
            difficulty_band: "easy",
            typical_runtime_sec: 8,
            scored_task_count: 14,
            total_task_count: 14,
          },
        }
        : { ...hit, empirical_metrics: null }),
    });

    renderPage();

    expect(await screen.findByText("Empirical: easy")).toBeInTheDocument();
    expect(screen.queryByText("Empirical: hard")).not.toBeInTheDocument();
    expect(screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent)).toEqual([
      "Agency Bench",
      "Apex Agents",
    ]);
  });

  it("waits while signed-in Zero ranked display is pending and keeps HTTP fallback for anonymous viewers", async () => {
    window.history.replaceState(null, "", "/benchmarks?q=finance");
    let resolveCatalog!: (value: datasetApi.DatasetCollection) => void;
    let resolveSearch!: (value: searchV2Api.RankedPage<searchV2Api.BenchmarkHit>) => void;
    vi.spyOn(datasetApi, "fetchDatasets").mockImplementationOnce(
      () => new Promise((resolve) => { resolveCatalog = resolve; }),
    ).mockResolvedValue(collection(APEX_AGENTS));
    const page: searchV2Api.RankedPage<searchV2Api.BenchmarkHit> = {
      items: [{
        dataset_id: APEX_AGENTS.id,
        matching_task_count: 4,
        visible_member_count: 480,
        reason: { kind: "exact", fields: ["name"] },
        empirical_metrics: {
          source: "public_leaderboard",
          model_count: 2,
          strongest_score: 0.4,
          weakest_score: 0.1,
          mean_score: 0.25,
          difficulty_band: "hard",
          typical_runtime_sec: 12,
          scored_task_count: 10,
          total_task_count: 480,
        },
      }],
      total: 1,
      facets: { domains: {}, capabilities: {} },
      revision,
      next_cursor: null,
    };
    vi.spyOn(searchV2Api, "searchBenchmarks")
      .mockImplementationOnce(() => new Promise((resolve) => { resolveSearch = resolve; }))
      .mockResolvedValue(page);
    zeroReplica.rankedBenchmarks = () => ({ status: "pending", items: [] });

    const pendingView = renderPage();
    await waitFor(() => expect(resolveSearch).toBeDefined());
    await act(async () => { resolveSearch(page); });
    await waitFor(() => expect(resolveCatalog).toBeDefined());
    await act(async () => {
      resolveCatalog(collection(APEX_AGENTS));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(screen.getByText("loading…")).toBeInTheDocument();
    expect(screen.queryByText("Empirical: hard")).not.toBeInTheDocument();
    pendingView.unmount();

    identityStore.setIdentity({ ...identityStore.PRESETS.contributor, userId: "" });
    zeroReplica.rankedBenchmarks = () => ({ status: "withdrawn", items: [] });
    renderPage();
    expect(await screen.findByRole("heading", { level: 2, name: "Apex Agents" })).toBeInTheDocument();
    expect(screen.getByText("Empirical: hard")).toBeInTheDocument();
  });

  it("omits withdrawn publications from signed-in ranked results, hides speculative totals while paging, and keeps Load more reachable", async () => {
    const user = userEvent.setup();
    window.history.replaceState(null, "", "/benchmarks?q=finance");
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(AGENCY_BENCH, APEX_AGENTS));
    vi.spyOn(searchV2Api, "searchBenchmarks")
      .mockResolvedValueOnce({
        items: [
          { dataset_id: AGENCY_BENCH.id, matching_task_count: 9, visible_member_count: 14, reason: { kind: "exact", fields: ["name"] }, empirical_metrics: null },
          { dataset_id: APEX_AGENTS.id, matching_task_count: 2, visible_member_count: 480, reason: { kind: "direct", fields: ["name"] }, empirical_metrics: null },
        ],
        total: 5,
        facets: { domains: {}, capabilities: {} },
        revision,
        next_cursor: "page-2",
      })
      .mockResolvedValueOnce({
        items: [
          { dataset_id: APEX_AGENTS.id, matching_task_count: 2, visible_member_count: 480, reason: { kind: "direct", fields: ["name"] }, empirical_metrics: null },
        ],
        total: 5,
        facets: { domains: {}, capabilities: {} },
        revision,
        next_cursor: null,
      });
    zeroReplica.rankedBenchmarks = (_viewer, hits) => ({
      status: "withdrawn",
      items: hits.filter((hit) => hit.dataset_id === AGENCY_BENCH.id),
    });

    const partial = renderPage();
    expect(await screen.findByRole("heading", { level: 2, name: "Agency Bench" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { level: 2, name: "Apex Agents" })).not.toBeInTheDocument();
    // While more cursor pages exist under withdrawal, omit speculative count rather than overcounting unloaded pages.
    expect(screen.queryByText(/benchmarks found/)).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Load more benchmarks" }));
    // Once all pages are loaded (!hasNextPage), show exact remaining visible count.
    expect(await screen.findByText("1 benchmarks found")).toBeInTheDocument();
    partial.unmount();

    // When every hit on page 1 is withdrawn but next_cursor exists, keep Load more reachable to fetch page 2.
    vi.spyOn(searchV2Api, "searchBenchmarks")
      .mockResolvedValueOnce({
        items: [{ dataset_id: AGENCY_BENCH.id, matching_task_count: 9, visible_member_count: 14, reason: { kind: "exact", fields: ["name"] }, empirical_metrics: null }],
        total: 2,
        facets: { domains: {}, capabilities: {} },
        revision,
        next_cursor: "page-2",
      })
      .mockResolvedValueOnce({
        items: [{ dataset_id: APEX_AGENTS.id, matching_task_count: 2, visible_member_count: 480, reason: { kind: "direct", fields: ["name"] }, empirical_metrics: null }],
        total: 2,
        facets: { domains: {}, capabilities: {} },
        revision,
        next_cursor: null,
      });
    zeroReplica.rankedBenchmarks = (_viewer, hits) => ({
      status: "withdrawn",
      items: hits.filter((hit) => hit.dataset_id === APEX_AGENTS.id),
    });
    renderPage();
    expect(await screen.findByRole("button", { name: "Load more benchmarks" })).toBeInTheDocument();
    expect(screen.queryByText(/benchmarks found/)).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { level: 2 })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Load more benchmarks" }));
    expect(await screen.findByRole("heading", { level: 2, name: "Apex Agents" })).toBeInTheDocument();
    expect(screen.getByText("1 benchmarks found")).toBeInTheDocument();
  });

  it("holds the ranked Library pager through Zero hydration and honors withdrawals offline", /** Hide a withdrawn publication after disconnect. */ async () => {
    window.history.replaceState(null, "", "/benchmarks?q=finance");
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(AGENCY_BENCH, APEX_AGENTS));
    const first = { dataset_id: AGENCY_BENCH.id, matching_task_count: 1, visible_member_count: 14, reason: { kind: "member" as const } };
    const second = { ...first, dataset_id: APEX_AGENTS.id };
    const page = { total: 3, facets: {}, revision };
    vi.spyOn(searchV2Api, "searchBenchmarks")
      .mockResolvedValueOnce({ ...page, items: [first], next_cursor: "more" })
      .mockResolvedValueOnce({ ...page, items: [second], next_cursor: "last" });
    zeroReplica.rankedBenchmarks = /** Wait on the larger read. */ (_, hits) =>
      hits.length === 1 ? { status: "live", items: [first] } : { status: "pending", items: [] };
    const view = renderPage();
    const more = await screen.findByRole("button", { name: "Load more benchmarks" });
    await userEvent.setup().click(more);
    expect(await screen.findByText("loading…")).toBeVisible();
    expect(more).toHaveFocus();
    expect(more).toHaveAttribute("aria-disabled", "true");
    expect(screen.queryByRole("heading", { level: 2 })).toBeNull();
    zeroReplica.rankedBenchmarks = /** Withdraw the first publication. */ () => ({ status: "withdrawn", items: [second] });
    view.rerender(<BenchmarksPage />);
    expect(screen.getByRole("heading", { name: "Apex Agents" })).toBeVisible();
    expect(more).toHaveFocus();
    zeroReplica.rankedBenchmarks = undefined;
    view.rerender(<BenchmarksPage />);
    expect(screen.queryByRole("heading", { name: "Agency Bench" })).toBeNull();
    expect(screen.queryByText("3 benchmarks found")).toBeNull();
    expect(screen.getByRole("heading", { name: "Apex Agents" })).toBeVisible();
  });

  it("keeps restored publications visible offline and counts the latest survivors", /** Reconcile full and partial restoration. */ async () => {
    window.history.replaceState(null, "", "/benchmarks?q=finance");
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(AGENCY_BENCH, APEX_AGENTS));
    const agency = { dataset_id: AGENCY_BENCH.id, matching_task_count: 1, visible_member_count: 14, reason: { kind: "member" as const } };
    const apex = { ...agency, dataset_id: APEX_AGENTS.id, visible_member_count: 480 };
    const items = [agency, apex];
    vi.spyOn(searchV2Api, "searchBenchmarks").mockResolvedValue({ items, total: 2, next_cursor: null, facets: {}, revision });
    zeroReplica.rankedBenchmarks = /** Start with one publication missing. */ () => ({ status: "withdrawn", items: [apex] });
    const view = renderPage();
    /** Change the replica answer while keeping the same search. */
    function update(status: RankedDisplay<searchV2Api.BenchmarkHit>["status"], visible: searchV2Api.BenchmarkHit[] = []) {
      zeroReplica.rankedBenchmarks = /** Return the current publication list. */ () => ({ status, items: visible });
      view.rerender(<BenchmarksPage />);
    }
    expect(await screen.findByRole("heading", { name: "Apex Agents" })).toBeVisible();
    update("live", items);
    expect(screen.getByRole("heading", { name: "Agency Bench" })).toBeVisible();
    update("unavailable");
    expect(screen.getByRole("heading", { name: "Agency Bench" })).toBeVisible();
    expect(screen.getByText("2 benchmarks found")).toBeVisible();
    update("withdrawn");
    update("withdrawn", [agency]);
    update("pending");
    expect(screen.queryByRole("heading", { level: 2 })).toBeNull();
    update("unavailable");
    expect(screen.getByRole("heading", { name: "Agency Bench" })).toBeVisible();
    expect(screen.queryByRole("heading", { name: "Apex Agents" })).toBeNull();
    expect(screen.getByText("1 benchmarks found")).toBeVisible();
  });

  it("sends omitDisplayMetrics only when signed in with a connected unrevoked Zero client and refetches metrics on disconnect", async () => {
    window.history.replaceState(null, "", "/benchmarks?q=finance");
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    let connName = "connected";
    const listeners = new Set<(state: { readonly name: string; readonly reason?: unknown }) => void>();
    const fakeClient = {
      connection: {
        state: {
          get current() { return { name: connName }; },
          subscribe(listener: (state: { readonly name: string; readonly reason?: unknown }) => void) {
            listeners.add(listener);
            return () => { listeners.delete(listener); };
          },
        },
      },
    };
    zeroReplica.client = fakeClient;
    zeroReplica.rankedBenchmarks = (_viewer, hits) => connName === "connected"
      ? {
        status: "live",
        items: hits.map((hit) => ({
          ...hit,
          empirical_metrics: {
            source: "internal_ge",
            model_count: 3,
            strongest_score: 0.9,
            weakest_score: 0.7,
            mean_score: 0.8,
            difficulty_band: "easy",
            typical_runtime_sec: 10,
            scored_task_count: 10,
            total_task_count: 480,
          },
        })),
      }
      : { status: "unavailable", items: [] };
    const search = vi.spyOn(searchV2Api, "searchBenchmarks")
      .mockResolvedValueOnce({
        items: [{ dataset_id: APEX_AGENTS.id, matching_task_count: 4, visible_member_count: 480, reason: { kind: "exact", fields: ["name"] }, empirical_metrics: null }],
        total: 1,
        facets: { domains: {}, capabilities: {} },
        revision,
        next_cursor: null,
      })
      .mockResolvedValue({
        items: [{
          dataset_id: APEX_AGENTS.id,
          matching_task_count: 4,
          visible_member_count: 480,
          reason: { kind: "exact", fields: ["name"] },
          empirical_metrics: {
            source: "internal_ge",
            model_count: 3,
            strongest_score: 0.4,
            weakest_score: 0.1,
            mean_score: 0.25,
            difficulty_band: "hard",
            typical_runtime_sec: 12,
            scored_task_count: 10,
            total_task_count: 480,
          },
        }],
        total: 1,
        facets: { domains: {}, capabilities: {} },
        revision,
        next_cursor: null,
      });

    const first = renderPage();
    expect(await screen.findByText("Empirical: easy")).toBeInTheDocument();
    expect(search).toHaveBeenNthCalledWith(
      1,
      expect.objectContaining({ q: "finance", omitDisplayMetrics: true }),
      expect.any(Object),
    );

    act(() => {
      connName = "disconnected";
      for (const listener of [...listeners]) listener({ name: "disconnected" });
    });
    expect(await screen.findByText("Empirical: hard")).toBeInTheDocument();
    expect(search).toHaveBeenCalledTimes(2);
    expect(search.mock.calls[1]![0]).not.toHaveProperty("omitDisplayMetrics", true);
    first.unmount();

    connName = "connected";
    zeroReplica.revokedAt = 1;
    const revokedView = renderPage();
    expect(await screen.findByRole("heading", { level: 2, name: "Apex Agents" })).toBeInTheDocument();
    expect(search.mock.calls[2]![0]).not.toHaveProperty("omitDisplayMetrics", true);
    revokedView.unmount();

    zeroReplica.revokedAt = undefined;
    identityStore.setIdentity({ ...identityStore.PRESETS.contributor, userId: "" });
    renderPage();
    expect(await screen.findByRole("heading", { level: 2, name: "Apex Agents" })).toBeInTheDocument();
    expect(search.mock.calls[3]![0]).not.toHaveProperty("omitDisplayMetrics", true);
  });

  it("clears retained browse facets when a legacy facet read fails with 401/403", async () => {
    const user = userEvent.setup();
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    vi.spyOn(datasetApi, "fetchDatasetFacets")
      .mockResolvedValueOnce({
        domains: [{ key: "finance_accounting", label: "Finance & Accounting", value: "finance_accounting", benchmark_count: 1 }],
        capabilities: [],
        categories: [],
      })
      .mockRejectedValueOnce(Object.assign(new Error("Unauthorized"), { status: 401 }));

    const { client } = renderPage();
    const domain = screen.getByRole("combobox", { name: "Domain" });
    await waitFor(() => expect(domain).toBeEnabled());
    await user.click(domain);
    expect(screen.getByRole("option", { name: /Finance & Accounting/ })).toBeInTheDocument();

    await act(async () => { await client.refetchQueries({ queryKey: ["datasets"] }); });
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Domain and capability options could not be loaded."));
    expect(screen.queryByRole("option", { name: /Finance & Accounting/ })).not.toBeInTheDocument();
  });
});

it("sends its page_load once the library is on screen, and not before", async () => {
  vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
  visitFresh("/benchmarks");
  renderPage();
  expect(loads()).toEqual([]);
  await screen.findByRole("heading", { level: 2, name: "Apex Agents" });
  await waitFor(() => expect(loads()).toMatchObject([{ path: "/benchmarks", view: null }]));
});

/** How each row of the shared mark table puts the library in its state. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "rows cached with a retained access failure": async () => {
    vi.spyOn(datasetApi, "fetchDatasets")
      .mockResolvedValueOnce(collection(APEX_AGENTS))
      .mockRejectedValue(Object.assign(new Error("Not allowed"), { status: 403 }));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    await openWithRetainedFailure({
      ui: <QueryClientProvider client={client}><BenchmarksPage /></QueryClientProvider>,
      client,
      key: ["datasets"],
      url: "/benchmarks",
      loaded: () => screen.findByRole("heading", { level: 2, name: "Apex Agents" }),
      failed: () => screen.findByRole("alert"),
    });
  },
  "rows cached with a retained ordinary failure": async () => {
    vi.spyOn(datasetApi, "fetchDatasets")
      .mockResolvedValueOnce(collection(APEX_AGENTS))
      .mockRejectedValue(Object.assign(new Error("Server error"), { status: 500 }));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    await openWithRetainedFailure({
      ui: <QueryClientProvider client={client}><BenchmarksPage /></QueryClientProvider>,
      client,
      key: ["datasets"],
      url: "/benchmarks",
      loaded: () => screen.findByRole("heading", { level: 2, name: "Apex Agents" }),
      failed: () => screen.findByRole("alert"),
    });
  },
  "rows with no failure": async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    renderPage();
    await screen.findByRole("heading", { level: 2, name: "Apex Agents" });
  },
};

it("has an arrangement for every benchmarks-index row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("benchmarks-index").map((row) => row.state).sort());
});

it.each(markCases("benchmarks-index"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh("/benchmarks");
  await MARK_STATES[state]();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});
