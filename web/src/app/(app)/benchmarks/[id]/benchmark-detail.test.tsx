import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type {
  CorpusQuery,
  CorpusTask,
  CorpusTaskPage,
  SectorFacets,
} from "@/data/dataset-client";
import * as datasetApi from "@/data/dataset-client";
import * as identityStore from "@/lib/identity-store";

import { BenchmarkDetail } from "./benchmark-detail";

const SECTORS: SectorFacets = {
  items: [
    { sector: "Investment Banking", taskCount: 37 },
    { sector: "Management Consulting", taskCount: 29 },
  ],
  total: 480,
  derived: false,
  truncated: false,
};

function renderDetail(
  datasetId = datasetApi.DERIVED_CORPUS_ID,
  initialSector = "",
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return render(
    <BenchmarkDetail datasetId={datasetId} initialSector={initialSector} />,
    { wrapper: Wrapper },
  );
}

function task(index: number): CorpusTask {
  return {
    id: `0000000${index}-ccea-4887-b7f7-d8e53cd0d2f3`,
    org: "mercor",
    name: `apex-${index}`,
    title: `Task ${index}`,
    domain: "finance",
    difficulty: "hard",
    state: "accepted",
    version: 1,
    digest: `sha256:${String(index).repeat(64).slice(0, 64)}`,
    tags: ["ledger"],
    appSlugs: ["sheets"],
    createdAt: "2026-08-21T12:00:00Z",
  };
}

function corpusPage(offset: number, index: number): CorpusTaskPage {
  return { items: [task(index)], total: 480, limit: 50, offset };
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(datasetApi, "fetchSectorFacets").mockResolvedValue(SECTORS);
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("BenchmarkDetail", () => {
  it("shows the real window against the corpus total", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail();

    expect(await screen.findByText("1–1 of 480")).toBeInTheDocument();
    expect(screen.getByText("Task 1")).toBeInTheDocument();
  });

  it("links each row to the read-only inspector and to the workbench for a run", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail();

    expect(await screen.findByRole("link", { name: "Inspect" })).toHaveAttribute(
      "href",
      "/tasks/00000001-ccea-4887-b7f7-d8e53cd0d2f3/inspect",
    );
    expect(screen.getByRole("link", { name: "Run" })).toHaveAttribute(
      "href",
      "/tasks/00000001-ccea-4887-b7f7-d8e53cd0d2f3",
    );
  });

  it("pages through the corpus and keeps the window honest", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
      async (_devUserId, query) =>
        (query?.offset ?? 0) === 0 ? corpusPage(0, 1) : corpusPage(50, 2),
    );
    const user = userEvent.setup();

    renderDetail();

    expect(await screen.findByText("Task 1")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Previous page" })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Next page" }));

    expect(await screen.findByText("Task 2")).toBeInTheDocument();
    expect(screen.getByText("51–51 of 480")).toBeInTheDocument();
    expect(screen.queryByText("Task 1")).not.toBeInTheDocument();
  });

  it("sends search to the server and returns to the first page", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const load = vi
      .spyOn(datasetApi, "fetchCorpusTaskPage")
      .mockImplementation(async (_devUserId, query) =>
        corpusPage(query?.offset ?? 0, 1),
      );
    const user = userEvent.setup();

    renderDetail();
    expect(await screen.findByText("Task 1")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Next page" }));
    await screen.findByText("51–51 of 480");

    await user.type(screen.getByLabelText("Search"), "led");

    await waitFor(() => {
      const last = load.mock.calls.at(-1)?.[1] as CorpusQuery | undefined;
      expect(last).toMatchObject({ q: "led", offset: 0 });
    });
  });

  it("names the provenance gap when the dataset route is absent", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail("6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11");

    expect(
      await screen.findByText("GET /datasets/6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11"),
    ).toBeInTheDocument();
  });

  it("renders the publication's provenance instead of the gap when it exists", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue({
      id: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
      org: "mercor",
      name: "apex-agents",
      version: "1.0.0",
      taskCount: 480,
      licenseExpression: "CC-BY-4.0",
      sourceRevision: "abc1234",
      derived: false,
      provenance: {
        sourceUpstream: "https://example.invalid/apex",
        sourceRevisionKind: "git_commit",
        sourceRevisionValue: "abc1234",
        sourceDigest: null,
        converterName: "ge-adapter-apex",
        converterVersion: "0.4.0",
        harborVersion: "1.2.3",
        licenseExpression: "CC-BY-4.0",
        licenseSource: "https://example.invalid/licence",
        notices: [],
        createdAt: "2026-08-25T00:00:00Z",
      },
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail("6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11");

    expect(await screen.findByText("mercor/apex-agents")).toBeInTheDocument();
    expect(screen.getByText("ge-adapter-apex 0.4.0")).toBeInTheDocument();
    expect(screen.queryByText("api gap")).not.toBeInTheDocument();
  });

  it("says nothing matched rather than showing an empty table", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [],
      total: 0,
      limit: 50,
      offset: 0,
    });

    renderDetail();

    expect(await screen.findByText("No tasks match this filter.")).toBeInTheDocument();
  });
});

describe("BenchmarkDetail sectors", () => {
  it("renders one toggle chip per sector, with its task count", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(corpusPage(0, 1));

    renderDetail();

    expect(
      await screen.findByRole("button", { name: "Investment Banking · 37" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Management Consulting · 29" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "all · 480" })).toBeInTheDocument();
  });

  it("sends a chosen sector to the server as the domain filter", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const load = vi
      .spyOn(datasetApi, "fetchCorpusTaskPage")
      .mockImplementation(async (_devUserId, query) =>
        corpusPage(query?.offset ?? 0, 1),
      );
    const user = userEvent.setup();

    renderDetail();
    await screen.findByText("Task 1");
    await user.click(screen.getByRole("button", { name: "Investment Banking · 37" }));

    await waitFor(() => {
      const last = load.mock.calls.at(-1)?.[1] as CorpusQuery | undefined;
      expect(last).toMatchObject({ domain: "Investment Banking", offset: 0 });
    });
  });

  it("pre-selects the sector the index linked with", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const load = vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail(datasetApi.DERIVED_CORPUS_ID, "Management Consulting");

    await screen.findByText("Task 1");
    expect(load.mock.calls[0]?.[1]).toMatchObject({
      domain: "Management Consulting",
    });
    expect(
      screen.getByRole("button", { name: "Management Consulting · 29" }),
    ).toHaveAttribute("aria-pressed", "true");
  });

  it("clears the filter when the selected sector is clicked again", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const load = vi
      .spyOn(datasetApi, "fetchCorpusTaskPage")
      .mockImplementation(async (_devUserId, query) =>
        corpusPage(query?.offset ?? 0, 1),
      );
    const user = userEvent.setup();

    renderDetail(datasetApi.DERIVED_CORPUS_ID, "Investment Banking");
    await screen.findByText("Task 1");

    await user.click(screen.getByRole("button", { name: "Investment Banking · 37" }));

    await waitFor(() => {
      const last = load.mock.calls.at(-1)?.[1] as CorpusQuery | undefined;
      expect(last?.domain).toBeUndefined();
    });
  });
});
