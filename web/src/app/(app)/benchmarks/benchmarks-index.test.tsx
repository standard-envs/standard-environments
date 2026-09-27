import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { DatasetSummary } from "@/data/dataset-client";
import * as datasetApi from "@/data/dataset-client";
import type { Run } from "@/data/runs-client";
import * as runsApi from "@/data/runs-client";
import * as runGroupsApi from "@/data/run-groups-client";
import { IdentityProvider, VISITOR } from "@/lib/identity";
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

function completedRun(overrides: Partial<Run> = {}): Run {
  return {
    jobId: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
    taskId: "00000001-ccea-4887-b7f7-d8e53cd0d2f3",
    taskName: "world131-ib-05",
    org: "apex-agents",
    dataset: "apex-agents/apex-agents",
    agent: "codex",
    model: "openai/gpt-5.5",
    reasoningEfforts: ["xhigh"],
    status: "succeeded",
    cancelRequestedAt: null,
    reward: 0.73,
    costUsd: 18.5,
    lastError: null,
    failureStage: null,
    failureReason: null,
    failureRetryable: null,
    retryOfJobId: null,
    retryOfTrialId: null,
    replacedByJobId: null,
    replacedByJobStatus: null,
    submittedAt: "2026-09-22T09:00:00Z",
    startedAt: "2026-09-22T09:00:00Z",
    finishedAt: "2026-09-22T10:00:00Z",
    submittedBy: "dev-contributor",
    trialIds: ["9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f"],
    evaluationConfigurations: [],
    evaluationConfigurationUnresolvedCount: 1,
    ...overrides,
  };
}

beforeEach(() => {
  window.history.replaceState(null, "", "/benchmarks");
  vi.spyOn(datasetApi, "fetchDatasetFacets").mockResolvedValue({ domains: [], capabilities: [], categories: [] });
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

  it("shows a license chip only when there is something true to say (ticket 134)", async () => {
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(
      APEX_AGENTS,
      { ...AGENCY_BENCH, name: "unknown-license", licenseExpression: "UNKNOWN" },
    ));

    renderPage();

    expect(await screen.findByText("CC-BY-4.0")).toBeInTheDocument();
    expect(screen.queryByText("UNKNOWN")).not.toBeInTheDocument();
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

  it("keeps complete snapshot rankings separate from completed run activity", async () => {
    const user = userEvent.setup();
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    const leaderboardPage: datasetApi.DatasetLeaderboardPage = {
      total: 1,
      limit: 20,
      offset: 0,
      taskCount: 480,
      items: [{
        configuration: {
          digest: `sha256:${"a".repeat(64)}`,
          modelProvider: "openai",
          modelName: "gpt-5.5",
          modelQuantization: "fp8",
          harness: "codex",
          harnessVersion: "1.2.3",
          reasoningEffort: "xhigh",
          agentOptions: { max_turns: 12 },
          judge: {
            backend: "codex",
            model: "gpt-5.2",
            effort: "high",
            modelQuantization: null,
          },
        },
        roundNumber: 1,
        score: 0.73,
        completedAt: "2026-09-22T10:00:00Z",
        taskCount: 480,
        costUsd: 18.5,
        costCoveredTasks: 470,
        runtimeSeconds: 3600,
        runtimeCoveredTasks: 480,
        attemptCount: 482,
        importedTaskCount: 0,
      }],
    };
    vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(leaderboardPage);
    const activityPage: runsApi.RunPage = {
      total: 22,
      limit: 20,
      offset: 0,
      items: [
        completedRun({
          jobId: "4990fc52-2a51-4a02-9a8a-0b4f4f3e2c11",
          taskId: "00000002-ccea-4887-b7f7-d8e53cd0d2f3",
          taskName: "world132-ib-06",
          agent: "claude-code",
          model: "anthropic/claude-sonnet-5",
          reasoningEfforts: ["provider_default"],
          reward: 0.72,
          costUsd: null,
          startedAt: null,
          finishedAt: null,
          trialIds: ["a9e0665a-8b89-48f0-9d46-15ae31c9f440"],
          evaluationConfigurationUnresolvedCount: 0,
        }),
        completedRun(),
      ],
    };
    const activity = vi.spyOn(runsApi, "fetchRuns").mockImplementation(
      async (query) => ({ ...activityPage, offset: query?.offset ?? 0 }),
    );

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));

    expect(await screen.findByRole("table", { name: "Benchmark leaderboard" })).toBeInTheDocument();
    expect(screen.getByRole("table", { name: "Completed graded run activity" })).toBeInTheDocument();
    expect(screen.getByText("0.730")).toBeInTheDocument();
    expect(screen.getByText("openai/gpt-5.5 · fp8")).toBeInTheDocument();
    expect(screen.getByText("codex/gpt-5.2 · high")).toBeInTheDocument();
    expect(screen.getByText("max_turns=12")).toBeInTheDocument();
    expect(screen.getByText("1–1 of 1 complete snapshots")).toBeInTheDocument();
    expect(screen.getByText("provider default")).toBeInTheDocument();
    expect(screen.getByText("anthropic/claude-sonnet-5")).toBeInTheDocument();
    expect(screen.getByText("apex-agents/world131-ib-05")).toBeInTheDocument();
    expect(screen.getByText("$18.50")).toBeInTheDocument();
    expect(screen.getByText("60m 0s")).toBeInTheDocument();
    expect(screen.getByText("1–2 of 22")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Next activity" }));
    await vi.waitFor(() => expect(activity).toHaveBeenLastCalledWith(
      expect.objectContaining({
        dataset: APEX_AGENTS.id,
        gradedOnly: true,
        sort: "submitted_at",
        order: "desc",
        limit: 20,
        offset: 20,
      }),
      expect.anything(),
    ));
    expect(await screen.findByText("21–22 of 22")).toBeInTheDocument();
  });

  it("shows the compatibility fallback when the leaderboard route is absent", async () => {
    const user = userEvent.setup();
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(undefined);
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(undefined);

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));

    expect(await screen.findByText("Leaderboard unavailable.")).toBeInTheDocument();
    expect(screen.getByText("Completed graded run activity unavailable.")).toBeInTheDocument();
  });

  it("shows a leaderboard request error inline", async () => {
    const user = userEvent.setup();
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockRejectedValue(
      new Error("leaderboard failed"),
    );
    vi.spyOn(runsApi, "fetchRuns").mockRejectedValue(
      new Error("activity failed"),
    );

    renderPage();
    await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));

    expect(await screen.findAllByRole("alert")).toHaveLength(2);
    expect(screen.getAllByRole("alert")[0]).toHaveTextContent("leaderboard failed");
    expect(screen.getAllByRole("alert")[1]).toHaveTextContent("activity failed");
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
    expect(screen.queryByRole("button", { name: "Show leaderboard" })).not.toBeInTheDocument();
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

describe("BenchmarksPage for a visitor", () => {
  it("shows the leaderboard and run activity, sends task links to sign-in and makes no member reads", async () => {
    const user = userEvent.setup();
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue(collection(APEX_AGENTS));
    vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue({
      total: 0, limit: 20, offset: 0, taskCount: 480, items: [],
    });
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue({ total: 1, limit: 20, offset: 0, items: [completedRun()] });
    const corpus = vi.spyOn(datasetApi, "fetchCorpusTaskPage");
    const active = vi.spyOn(runsApi, "fetchActiveRuns");
    const batch = vi.spyOn(runsApi, "fetchTaskRunBatch");
    const groups = vi.spyOn(runGroupsApi, "fetchRunGroups");
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });

    render(
      <QueryClientProvider client={client}>
        <IdentityProvider initialIdentity={VISITOR}>
          <BenchmarksPage />
        </IdentityProvider>
      </QueryClientProvider>,
    );
    await user.click(await screen.findByRole("button", { name: "Show leaderboard" }));

    const task = await screen.findByRole("link", { name: "apex-agents/world131-ib-05" });
    expect(task).toHaveAttribute(
      "href",
      `/auth/sign-in?returnTo=${encodeURIComponent("/tasks/00000001-ccea-4887-b7f7-d8e53cd0d2f3/inspect")}`,
    );
    expect(corpus).not.toHaveBeenCalled();
    expect(active).not.toHaveBeenCalled();
    expect(batch).not.toHaveBeenCalled();
    expect(groups).not.toHaveBeenCalled();
  });
});
