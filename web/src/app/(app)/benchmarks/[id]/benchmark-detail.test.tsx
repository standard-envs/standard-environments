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

const APEX_AGENTS_ID = "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11";
const AGENCY_BENCH_ID = "7c2a5b3d-5b2f-5b0f-9a3c-3a1a1c7eab22";

const APEX_SECTORS: SectorFacets = {
  items: [
    { sector: "Investment Banking", taskCount: 37 },
    { sector: "Management Consulting", taskCount: 29 },
  ],
  total: 480,
  derived: false,
  truncated: false,
};

const AGENCY_SECTORS: SectorFacets = {
  items: [{ sector: "Legal", taskCount: 14 }],
  total: 14,
  derived: true,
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

/**
 * The live shape: the corpus tags a task with its *own* org, which is not
 * necessarily the org its benchmark publishes under. `GET /datasets` serves
 * gair's publication as `org: "gair"` while its tasks are tagged
 * `agencybench` — the divergence that made a publication-org prefix the wrong
 * join for scoping runs.
 */
function task(index: number, org = "apex-agents"): CorpusTask {
  return {
    id: `0000000${index}-ccea-4887-b7f7-d8e53cd0d2f3`,
    org,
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
    provenance: "benchmark_reference",
  };
}

function corpusPage(offset: number, index: number, total = 480): CorpusTaskPage {
  return { items: [task(index)], total, limit: 50, offset };
}

function datasetDetail(
  id: string,
  org: string,
  name: string,
): datasetApi.DatasetDetail {
  return {
    id,
    org,
    name,
    version: "1.0.0",
    taskCount: 14,
    licenseExpression: "UNKNOWN",
    sourceRevision: "a45098c",
    derived: false,
    provenance: {
      sourceUpstream: `urn:ge:harbor-dataset:${name}`,
      sourceRevisionKind: "sha256",
      sourceRevisionValue: "a45098c",
      sourceDigest: null,
      converterName: "ge-harbor-dataset-curate",
      converterVersion: "1.0.0",
      harborVersion: "0.21.0",
      licenseExpression: "UNKNOWN",
      licenseSource: null,
      notices: [],
      createdAt: "2026-08-26T18:54:31.968066Z",
    },
  };
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(datasetApi, "fetchBenchmarkSectorFacets").mockResolvedValue(
    APEX_SECTORS,
  );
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

    renderDetail(APEX_AGENTS_ID);

    expect(
      await screen.findByText(`GET /datasets/${APEX_AGENTS_ID}`),
    ).toBeInTheDocument();
  });

  it("renders the publication's provenance instead of the gap when it exists", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue({
      id: APEX_AGENTS_ID,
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

    renderDetail(APEX_AGENTS_ID);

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

describe("BenchmarkDetail scoping", () => {
  it("scopes the task list to this benchmark's own dataset id", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const load = vi
      .spyOn(datasetApi, "fetchCorpusTaskPage")
      .mockResolvedValue(corpusPage(0, 1));

    renderDetail(APEX_AGENTS_ID);
    await screen.findByText("Task 1");

    expect(load.mock.calls[0]?.[1]).toMatchObject({ datasetId: APEX_AGENTS_ID });
  });

  it("leaves the derived corpus row unscoped — it already is the whole corpus", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    const load = vi
      .spyOn(datasetApi, "fetchCorpusTaskPage")
      .mockResolvedValue(corpusPage(0, 1));

    renderDetail(datasetApi.DERIVED_CORPUS_ID);
    await screen.findByText("Task 1");

    expect(load.mock.calls[0]?.[1]).not.toHaveProperty("datasetId");
  });

  it("asks for this benchmark's own sector tally, not the global one", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(corpusPage(0, 1));
    const facets = vi
      .spyOn(datasetApi, "fetchBenchmarkSectorFacets")
      .mockResolvedValue(APEX_SECTORS);

    renderDetail(APEX_AGENTS_ID);
    await screen.findByText("Task 1");

    expect(facets).toHaveBeenCalledWith(
      APEX_AGENTS_ID,
      expect.any(String),
      expect.anything(),
    );
  });

  it("never shows one benchmark's sectors on another benchmark's page", async () => {
    // agencybench-style fixture: a 14-task benchmark whose only sector is
    // Legal. It must not surface apex-agents' "Investment Banking · 37" (a
    // count that belongs to a 480-task benchmark), and its own 14 must never
    // be read as apex-agents' count either.
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1, 14),
    );
    vi.spyOn(datasetApi, "fetchBenchmarkSectorFacets").mockImplementation(
      async (datasetId) =>
        datasetId === AGENCY_BENCH_ID ? AGENCY_SECTORS : APEX_SECTORS,
    );

    renderDetail(AGENCY_BENCH_ID);

    expect(await screen.findByRole("button", { name: "Legal · 14" })).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Investment Banking/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Management Consulting/ }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "all · 14" })).toBeInTheDocument();
  });

  it("sums a benchmark's own per-sector counts to its own total", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1, 14),
    );
    vi.spyOn(datasetApi, "fetchBenchmarkSectorFacets").mockResolvedValue(
      AGENCY_SECTORS,
    );

    renderDetail(AGENCY_BENCH_ID);

    const chip = await screen.findByRole("button", { name: "Legal · 14" });
    expect(chip).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "all · 14" })).toBeInTheDocument();
  });

  it("shows tasks without the sector layer when the benchmark has no sector data", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(corpusPage(0, 1));
    vi.spyOn(datasetApi, "fetchBenchmarkSectorFacets").mockResolvedValue({
      items: [],
      total: 0,
      derived: true,
      truncated: false,
    });

    renderDetail(APEX_AGENTS_ID);

    expect(await screen.findByText("Task 1")).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Sectors" })).not.toBeInTheDocument();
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

describe("BenchmarkDetail slug", () => {
  it("never doubles the org prefix when name already carries it", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue({
      id: AGENCY_BENCH_ID,
      org: "gair",
      name: "gair/agencybench",
      version: "1.0.0",
      taskCount: 14,
      licenseExpression: "UNKNOWN",
      sourceRevision: "a45098c",
      derived: false,
      provenance: {
        sourceUpstream: "urn:ge:harbor-dataset:gair/agencybench",
        sourceRevisionKind: "sha256",
        sourceRevisionValue: "a45098c",
        sourceDigest: null,
        converterName: "ge-harbor-dataset-curate",
        converterVersion: "1.0.0",
        harborVersion: "0.21.0",
        licenseExpression: "UNKNOWN",
        licenseSource: null,
        notices: [],
        createdAt: "2026-08-26T18:54:31.968066Z",
      },
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1, 14),
    );

    renderDetail(AGENCY_BENCH_ID);

    expect(await screen.findByText("gair/agencybench")).toBeInTheDocument();
    expect(screen.queryByText("gair/gair/agencybench")).not.toBeInTheDocument();
  });
});

describe("BenchmarkDetail imported-task attribution", () => {
  it("renders no status chip for an imported benchmark task", async () => {
    // The API serves `state: "draft"` on every benchmark_reference row (an
    // ingest default, not a real review state) — status/lifecycle applies
    // only to user-authored work, so this must render nothing rather than a
    // misleading "draft" chip.
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail(APEX_AGENTS_ID);

    await screen.findByText("Task 1");
    expect(screen.queryByText("accepted")).not.toBeInTheDocument();
    expect(screen.queryByText("draft")).not.toBeInTheDocument();
  });

  it("links each row through the API's own task_id, not a manifest digest", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    renderDetail(APEX_AGENTS_ID);

    const row = task(1);
    expect(row.id).not.toBe(row.digest);
    expect(
      await screen.findByRole("link", { name: "Inspect" }),
    ).toHaveAttribute("href", `/tasks/${row.id}/inspect`);
    expect(screen.getByRole("link", { name: "Run" })).toHaveAttribute(
      "href",
      `/tasks/${row.id}`,
    );
  });
});

/**
 * The bench folded in (principal ruling, 2026-08-26). The runs are a fact
 * about *this* benchmark, so the tab must never show another benchmark's
 * trials — and must say so plainly when there are none rather than falling
 * back to the whole corpus.
 */
describe("BenchmarkDetail results tab", () => {
  /** The task names the bundled trial snapshot actually records. */
  const SNAPSHOT_TASKS = [
    "world-133-ge-task-3",
    "world126-efa-04",
    "world131-ib-05",
    "world226-rm-07",
    "world226-ta-01",
    "world416-bb-01",
    "world425-jcf-01",
  ];

  /**
   * Membership is its own request, not a read of the task table — mocked as
   * its own function for the same reason. `fetchBenchmarkTaskNames` walks the
   * corpus at the server's page ceiling; that walk is covered against a
   * stubbed wire in `dataset-client.test.ts`.
   */
  function mockMembership(memberTags: readonly string[]) {
    vi.spyOn(datasetApi, "fetchBenchmarkTaskNames").mockResolvedValue({
      names: new Set(
        memberTags.flatMap((org) =>
          SNAPSHOT_TASKS.map((name) => `${org}/${name}`),
        ),
      ),
      truncated: false,
    });
  }

  async function openResults(datasetId: string) {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );
    renderDetail(datasetId);
    await screen.findByRole("tab", { name: "Results" });
    await userEvent.click(screen.getByRole("tab", { name: "Results" }));
  }

  it("shows only the trials belonging to the benchmark on screen", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(
      datasetDetail(APEX_AGENTS_ID, "apex-agents", "apex-agents/apex-agents"),
    );
    mockMembership(["apex-agents"]);

    await openResults(APEX_AGENTS_ID);

    // The bundled snapshot holds 7 tasks and 14 trials.
    expect(
      await screen.findByText("apex-agents/world131-ib-05"),
    ).toBeInTheDocument();
    expect(screen.getByText("7 tasks · 14 trials")).toBeInTheDocument();
    // The header's task-window count belongs to the Tasks view; with the
    // Results panel reporting its own tally, showing both reads as a bug.
    expect(screen.queryByText(/of \d+$/)).not.toBeInTheDocument();
  });

  /**
   * The regression Devin's finding implies. gair publishes as `org: "gair"`
   * while its tasks are tagged otherwise, so scoping by the publication org
   * showed it an empty tab over real runs. Membership decides instead, and it
   * must not consult the publication org at all — which is what this asserts
   * by giving a gair-published benchmark a membership list tagged with a
   * different org entirely. (The snapshot only holds apex-agents-tagged
   * runs, so the divergence is exercised on the publication side.)
   */
  it("shows a benchmark's trials when its publication org differs from its tasks' tag", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(
      datasetDetail(AGENCY_BENCH_ID, "gair", "gair/agencybench"),
    );
    mockMembership(["apex-agents"]);

    await openResults(AGENCY_BENCH_ID);

    expect(
      await screen.findByText("apex-agents/world131-ib-05"),
    ).toBeInTheDocument();
    expect(screen.queryByText("No runs recorded yet.")).not.toBeInTheDocument();
  });

  it("says no runs are recorded for a benchmark that owns none", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(
      datasetDetail(AGENCY_BENCH_ID, "gair", "gair/agencybench"),
    );
    // Membership this benchmark really owns, and no trial names any of it.
    mockMembership(["agencybench"]);

    await openResults(AGENCY_BENCH_ID);

    expect(await screen.findByText("No runs recorded yet.")).toBeInTheDocument();
    expect(
      screen.queryByText("apex-agents/world131-ib-05"),
    ).not.toBeInTheDocument();
  });

  it("shows nothing rather than every trial when membership comes back empty", async () => {
    // Unknown membership must not fall back to the corpus: that would file
    // apex-agents' runs under whichever benchmark happened to be open.
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    mockMembership([]);

    await openResults(AGENCY_BENCH_ID);

    expect(await screen.findByText("No runs recorded yet.")).toBeInTheDocument();
    expect(
      screen.queryByText("apex-agents/world131-ib-05"),
    ).not.toBeInTheDocument();
  });

  it("says so rather than showing an empty state when membership cannot be read", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
    vi.spyOn(datasetApi, "fetchBenchmarkTaskNames").mockRejectedValue(
      new Error("membership unavailable"),
    );

    await openResults(APEX_AGENTS_ID);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "membership unavailable",
    );
    expect(screen.queryByText("No runs recorded yet.")).not.toBeInTheDocument();
  });

  /**
   * Provenance is a fact about the publication, not about either view of it.
   * It briefly sat inside the Tasks branch, which hid the licence, upstream,
   * converter, and Harbor version from anyone reading the runs.
   */
  it("keeps the publication's provenance visible on both tabs", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(
      datasetDetail(APEX_AGENTS_ID, "apex-agents", "apex-agents/apex-agents"),
    );
    mockMembership(["apex-agents"]);

    renderDetail(APEX_AGENTS_ID);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(
      corpusPage(0, 1),
    );

    // Present on Tasks, the default view.
    expect(await screen.findByText("harbor")).toBeInTheDocument();
    expect(screen.getByText("0.21.0")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("tab", { name: "Results" }));

    await screen.findByText("apex-agents/world131-ib-05");
    expect(screen.getByText("harbor")).toBeInTheDocument();
    expect(screen.getByText("0.21.0")).toBeInTheDocument();
    expect(
      screen.getByText("urn:ge:harbor-dataset:apex-agents/apex-agents"),
    ).toBeInTheDocument();
  });

  it("keeps the task list one click away, not replaced", async () => {
    vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(
      datasetDetail(APEX_AGENTS_ID, "apex-agents", "apex-agents/apex-agents"),
    );
    mockMembership(["apex-agents"]);

    await openResults(APEX_AGENTS_ID);
    await screen.findByText("apex-agents/world131-ib-05");
    expect(screen.queryByText("Task 1")).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("tab", { name: "Tasks" }));
    expect(await screen.findByText("Task 1")).toBeInTheDocument();
  });
});
