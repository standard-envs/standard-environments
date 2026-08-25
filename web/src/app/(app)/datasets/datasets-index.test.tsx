import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { DatasetSummary } from "@/data/dataset-client";
import * as datasetApi from "@/data/dataset-client";
import * as identityStore from "@/lib/identity-store";

import DatasetsPage from "./page";

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return render(<DatasetsPage />, { wrapper: Wrapper });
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

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("DatasetsPage", () => {
  it("lists a published dataset with no gap panel", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue([PUBLISHED]);

    renderPage();

    expect(await screen.findByText("apex-agents")).toBeInTheDocument();
    expect(screen.getByText("480")).toBeInTheDocument();
    expect(screen.getByText("CC-BY-4.0")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /apex-agents/ })).toHaveAttribute(
      "href",
      "/datasets/6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
    );
    expect(screen.queryByText("api gap")).not.toBeInTheDocument();
  });

  it("marks a derived row and names the endpoint that would replace it", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue([DERIVED]);

    renderPage();

    expect(await screen.findByText("benchmark corpus")).toBeInTheDocument();
    // The real total still shows: the fallback counts tasks, it does not guess.
    expect(screen.getByText("480")).toBeInTheDocument();
    expect(screen.getByText("derived")).toBeInTheDocument();
    expect(screen.getByText("api gap")).toBeInTheDocument();
    expect(screen.getByText("GET /datasets")).toBeInTheDocument();
  });

  it("reports a failure as an alert rather than an empty corpus", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockRejectedValue(
      new Error("Dataset request failed with HTTP 503"),
    );

    renderPage();

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Dataset request failed with HTTP 503",
    );
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("says nothing is visible rather than rendering a bare table", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue([]);

    renderPage();

    expect(
      await screen.findByText("No published datasets are visible."),
    ).toBeInTheDocument();
  });
});
