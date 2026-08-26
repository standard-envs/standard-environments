import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { DatasetSummary, SectorFacets } from "@/data/dataset-client";
import * as datasetApi from "@/data/dataset-client";
import * as identityStore from "@/lib/identity-store";

import BenchmarksPage from "./page";

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return render(<BenchmarksPage />, { wrapper: Wrapper });
}

const PUBLISHED: DatasetSummary = {
  id: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
  org: "mercor",
  name: "apex-agents",
  version: "1.0.0",
  taskCount: 480,
  licenseExpression: "CC-BY-4.0",
  sourceRevision: "abc1234",
  derived: false,
};

const DERIVED: DatasetSummary = {
  id: datasetApi.DERIVED_CORPUS_ID,
  org: "mercor",
  name: "benchmark corpus",
  version: null,
  taskCount: 480,
  licenseExpression: null,
  sourceRevision: null,
  derived: true,
};

function facets(overrides: Partial<SectorFacets> = {}): SectorFacets {
  return {
    items: [
      { sector: "Investment Banking", taskCount: 37 },
      { sector: "Management Consulting", taskCount: 29 },
    ],
    total: 480,
    derived: false,
    truncated: false,
    ...overrides,
  };
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("BenchmarksPage", () => {
  it("groups benchmarks under every sector their tasks cover", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue([PUBLISHED]);
    vi.spyOn(datasetApi, "fetchSectorFacets").mockResolvedValue(facets());

    renderPage();

    expect(await screen.findByText("Investment Banking")).toBeInTheDocument();
    expect(screen.getByText("Management Consulting")).toBeInTheDocument();
    // One benchmark, listed once per sector it covers.
    expect(screen.getAllByText("apex-agents")).toHaveLength(2);
    expect(screen.getByText("2 sectors · 1 benchmarks · 480 tasks")).toBeInTheDocument();
  });

  it("orders sectors by task count and links each row pre-filtered", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue([PUBLISHED]);
    vi.spyOn(datasetApi, "fetchSectorFacets").mockResolvedValue(facets());

    renderPage();

    const headings = await screen.findAllByRole("heading", { level: 2 });
    expect(headings.map((heading) => heading.textContent)).toEqual([
      "Investment Banking",
      "Management Consulting",
    ]);
    expect(screen.getAllByRole("link")[0]).toHaveAttribute(
      "href",
      "/benchmarks/6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11?sector=Investment%20Banking",
    );
  });

  it("states the ranking basis rather than implying a popularity signal", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue([PUBLISHED]);
    vi.spyOn(datasetApi, "fetchSectorFacets").mockResolvedValue(facets());

    renderPage();

    expect(
      await screen.findByText(/Ranked within each sector by task count/),
    ).toBeInTheDocument();
    expect(screen.getByText(/only the caller's own\s+trials/)).toBeInTheDocument();
  });

  it("names both gaps when the sector tally and the benchmark row are derived", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue([DERIVED]);
    vi.spyOn(datasetApi, "fetchSectorFacets").mockResolvedValue(
      facets({ derived: true }),
    );

    renderPage();

    expect(await screen.findByText("GET /tasks/facets?field=domain")).toBeInTheDocument();
    expect(screen.getByText("GET /datasets")).toBeInTheDocument();
    expect(screen.getAllByText("derived")).toHaveLength(2);
  });

  it("says the tally is partial when the derived walk hits its cap", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue([DERIVED]);
    vi.spyOn(datasetApi, "fetchSectorFacets").mockResolvedValue(
      facets({ derived: true, truncated: true }),
    );

    renderPage();

    expect(
      await screen.findByText(/Sector tally is partial/),
    ).toBeInTheDocument();
  });

  it("shows no gap panel when both endpoints answer", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue([PUBLISHED]);
    vi.spyOn(datasetApi, "fetchSectorFacets").mockResolvedValue(facets());

    renderPage();

    expect(await screen.findByText("Investment Banking")).toBeInTheDocument();
    expect(screen.queryByText("api gap")).not.toBeInTheDocument();
  });

  it("reports a failure as an alert rather than an empty corpus", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockRejectedValue(
      new Error("Dataset request failed with HTTP 503"),
    );
    vi.spyOn(datasetApi, "fetchSectorFacets").mockResolvedValue(facets());

    renderPage();

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Dataset request failed with HTTP 503",
    );
    expect(screen.queryByRole("heading", { level: 2 })).not.toBeInTheDocument();
  });

  it("says nothing is visible rather than rendering empty sections", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue([]);
    vi.spyOn(datasetApi, "fetchSectorFacets").mockResolvedValue(
      facets({ items: [], total: 0 }),
    );

    renderPage();

    expect(
      await screen.findByText("No published benchmarks are visible."),
    ).toBeInTheDocument();
  });

  it("shows each benchmark's own task count beside the sector's", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue([PUBLISHED]);
    vi.spyOn(datasetApi, "fetchSectorFacets").mockResolvedValue(facets());

    renderPage();

    const section = (await screen.findByText("Investment Banking")).closest(
      "section",
    ) as HTMLElement;
    expect(within(section).getByText("37 tasks")).toBeInTheDocument();
    expect(within(section).getByText("37 here")).toBeInTheDocument();
    expect(
      within(section).getByText(/480 tasks in the benchmark/),
    ).toBeInTheDocument();
  });
});
