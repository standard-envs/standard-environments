import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { DatasetSummary } from "@/data/dataset-client";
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

const APEX_AGENTS: DatasetSummary = {
  id: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
  org: "mercor",
  name: "apex-agents",
  version: "1.0.0",
  taskCount: 480,
  completedRunCount: 3,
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
  completedRunCount: 3,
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
  completedRunCount: 0,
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
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  vi.restoreAllMocks();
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

  it("derives a pretty display name from the benchmark slug", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));

    renderPage();

    expect(await screen.findByText("Apex Agents")).toBeInTheDocument();
    expect(screen.getByText("mercor/apex-agents · v1.0.0")).toBeInTheDocument();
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

  it("shows each benchmark's completed platform-run count", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      { ...APEX_AGENTS, completedRunCount: 7 },
      { ...AGENCY_BENCH, completedRunCount: 0 },
    ));

    renderPage();

    expect(await screen.findByText("7 completed runs")).toBeInTheDocument();
    expect(screen.getByText("0 completed runs")).toBeInTheDocument();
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
      {
        ...AGENCY_BENCH,
        id: "8d3b6c4e-6c3f-6c1f-ab4d-4b2b2d8fbc33",
        name: "zebra-suite",
        completedRunCount: 8,
      },
      APEX_AGENTS,
      AGENCY_BENCH,
    ));

    renderPage();
    await screen.findByText("Zebra Suite");

    const headings = screen.getAllByRole("heading", { level: 2 });
    expect(headings.map((heading) => heading.textContent)).toEqual([
      "Zebra Suite",
      "Apex Agents",
      "Agency Bench",
    ]);
    expect(
      screen.queryByRole("combobox", { name: "Sort benchmarks" }),
    ).not.toBeInTheDocument();
  });

  it("preserves newest-first server order when benchmarks have no completed runs", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      {
        ...APEX_AGENTS,
        name: "zebra-suite",
        completedRunCount: 0,
        sourcePublishedAt: "2026-06-18T21:09:53Z",
      },
      {
        ...AGENCY_BENCH,
        name: "alpha-suite",
        completedRunCount: 0,
        sourcePublishedAt: "2026-01-19T10:43:31Z",
      },
    ));

    renderPage();
    await screen.findByText("Zebra Suite");

    expect(
      screen.getAllByRole("heading", { level: 2 }).map((heading) => heading.textContent),
    ).toEqual(["Zebra Suite", "Alpha Suite"]);
  });

  it("preserves the server name order for undated zero-run benchmarks", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      {
        ...AGENCY_BENCH,
        name: "alpha-suite",
        completedRunCount: 0,
        sourcePublishedAt: null,
      },
      {
        ...APEX_AGENTS,
        name: "zebra-suite",
        completedRunCount: 0,
        sourcePublishedAt: null,
      },
    ));

    renderPage();
    await screen.findByText("Zebra Suite");

    expect(
      screen.getAllByRole("heading", { level: 2 }).map((heading) => heading.textContent),
    ).toEqual(["Alpha Suite", "Zebra Suite"]);
  });

  it("links each card straight to its own detail page, no sector query", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));

    renderPage();

    expect(await screen.findByRole("link")).toHaveAttribute(
      "href",
      "/benchmarks/6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
    );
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
        completedRunCount: 0,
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
    expect(screen.getByText("Published Jun 18, 2026")).toBeInTheDocument();
    expect(
      screen.getByText("Published Jun 18, 2026").compareDocumentPosition(description) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    const agencyDescription = screen.getByText(
      "Backend, code, MCP, and research agency tasks.",
    );
    expect(screen.getByText("Published Jan 19, 2026")).toBeInTheDocument();
    expect(
      screen
        .getByText("Published Jan 19, 2026")
        .compareDocumentPosition(agencyDescription) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("names the gap when the benchmark row is derived from the task index", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(DERIVED));

    renderPage();

    expect(await screen.findByText("GET /datasets")).toBeInTheDocument();
    expect(screen.getByText("derived")).toBeInTheDocument();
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
