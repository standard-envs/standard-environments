import { QueryClient } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { reportFile } from "@/components/analysis-report";
import { COMBINED_RENDER_BUDGET_BYTES } from "@/components/analysis-task-report";
import * as analysesApi from "@/data/analyses-client";


import { emitChange, installFakeEventSource, LiveQueryProvider, streamSubjects } from "@/lib/live-events.test-support";

import { AnalysisView } from "./analysis-view";

const router = vi.hoisted(() => ({ replace: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => router }));

const ANALYSIS_ID = "8b0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10";

/** A manifest file entry at *path*. */
function file(path: string) {
  return { path, directory: false, sizeBytes: 10, digest: `sha256:${"a".repeat(64)}`, mode: "0644" };
}

/** A report laid out as run-analysis writes one (its 2026-10-07 pinchbench run). */
const DETAIL: analysesApi.AnalysisDetail = {
  analysisId: ANALYSIS_ID,
  targetKind: "round",
  roundId: "3a1c9f0e-6b2d-4e8a-9c1f-7d5e4b3a2c10",
  roundRevision: 1,
  currentRevision: 2,
  stale: true,
  groupId: null,
  jobIds: [],
  trialIds: [],
  status: "ready",
  agent: null,
  error: null,
  canCancel: true,
  canDelete: false,
  tokens: null,
  fileCount: 6,
  producer: "run-analysis@0.2.0",
  model: "claude-sonnet-5-5",
  author: "Ada",
  createdAt: "2026-10-08T18:00:00Z",
  datasetId: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
  customBenchmarkId: null,
  configDigest: `sha256:${"c".repeat(64)}`,
  roundNumber: 1,
  taskId: null,
  taskName: null,
  targetAgent: null,
  targetModel: null,
  entryFile: "SUMMARY.md",
  files: [
    file("SUMMARY.md"),
    file("results.csv"),
    { path: "sections", directory: true, sizeBytes: null, digest: null, mode: null },
    file("sections/tool_api_use/analysis.md"),
    file("sections/tool_api_use/summary.md"),
    file("sections/tool_api_use/tasks/gws-email-triage.md"),
  ],
};

const RESULTS_CSV =
  "task_name,capability_label,round,outcome,reward,error_type,failure_mode,strengths\n" +
  'pinchbench/blog,Communication & Support,1,scored,1.0,,,"clear, short"\n' +
  "pinchbench/gws-email-triage,Tool & API Use,1,failed,,infra_error,sandbox lost,\n";

const CONTENT: Record<string, string> = {
  "SUMMARY.md": "<!-- built-from: 9303d12f9b99e61d -->\n# Run analysis: master summary\n\nOf 147 tasks, 138 passed in the first round.",
  "results.csv": RESULTS_CSV,
  "sections/tool_api_use/summary.md": "# Tool & API Use\n\nOne task never passed.\n\n![tracker](https://example.invalid/pixel.png)",
};

/** Render the page over the fixture report, with the analysis client mocked, inside a fake live stream. */
function renderView(detail: analysesApi.AnalysisDetail = DETAIL) {
  installFakeEventSource();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <LiveQueryProvider client={client}>{children}</LiveQueryProvider>
  );
  vi.spyOn(analysesApi, "fetchAnalysis").mockResolvedValue(detail);
  vi.spyOn(analysesApi, "fetchAnalysisFiles").mockResolvedValue([...detail.files]);
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([
    detail,
    { ...DETAIL, analysisId: "1f2e3d4c-5b6a-4978-8a9b-0c1d2e3f4a5b", roundRevision: 1, createdAt: "2026-10-07T09:00:00Z" },
  ]);
  vi.spyOn(analysesApi, "fetchAnalysisFile").mockImplementation(async (_id, path) => ({
    path,
    content: CONTENT[path] ?? "",
    digest: `sha256:${"a".repeat(64)}`,
    sizeBytes: 10,
    mode: "0644",
  }));
  return render(<AnalysisView analysisId={ANALYSIS_ID} />, { wrapper: Wrapper });
}

describe("AnalysisView", () => {
  it("hides a BYOK route prefix from the analysis model label", async () => {
    renderView({
      ...DETAIL,
      model: "openai/byok/anthropic/claude-haiku-5-5",
    });
    const description = await screen.findByText(/run-analysis@0\.2\.0/);
    expect(description).toHaveTextContent("analyst: anthropic/claude-haiku-5-5");
    expect(description).not.toHaveTextContent("openai/byok/");
  });

  it(
    "shows evaluated task and model in a single-run header and labels the analyst model",
    /** Verify single-run header title, task-job back link, and labeled analyst model. */
    async () => {
      const taskId = "8ca7e721-7925-43ec-8b50-3c368cdccfc8";
      const jobId = "2a07e380-8e5d-4365-8277-771c07f81f06";
      renderView({
        ...DETAIL,
        targetKind: "jobs",
        roundId: null,
        roundRevision: null,
        currentRevision: null,
        roundNumber: null,
        stale: false,
        jobIds: [jobId],
        model: "xai/grok-4.7",
        taskId,
        taskName: "dev-admin/remotion-video-gen-patched-fork",
        targetAgent: "codex",
        targetModel: "gpt-6.2-sol",
      });
      expect(
        await screen.findByRole("heading", { name: "dev-admin/remotion-video-gen-patched-fork · codex · gpt-6.2-sol" }),
      ).toBeInTheDocument();
      expect(screen.getByRole("link", { name: "task / analysis" })).toHaveAttribute(
        "href",
        `/tasks/${taskId}?job=${jobId}`,
      );
      expect(screen.getByText(/run-analysis@0\.2\.0/)).toHaveTextContent("analyst: xai/grok-4.7");
    },
  );

  it(
    "shows run count for multi-job single-task analyses and links back to the task",
    /** Verify multi-job single-task heading shows run count and links to the task page. */
    async () => {
      const taskId = "8ca7e721-7925-43ec-8b50-3c368cdccfc8";
      renderView({
        ...DETAIL,
        targetKind: "jobs",
        roundId: null,
        roundRevision: null,
        currentRevision: null,
        roundNumber: null,
        stale: false,
        jobIds: ["2a07e380-8e5d-4365-8277-771c07f81f06", "5acc1423-d9f3-4a1c-bfb7-8888d946b610"],
        taskId,
        taskName: "dev-admin/remotion-video-gen-patched-fork",
        targetAgent: null,
        targetModel: null,
      });
      expect(
        await screen.findByRole("heading", { name: "dev-admin/remotion-video-gen-patched-fork (2 runs)" }),
      ).toBeInTheDocument();
      expect(screen.getByRole("link", { name: "task / analysis" })).toHaveAttribute("href", `/tasks/${taskId}`);
    },
  );

  it(
    "keeps task name and falls back to /tasks when a targeted task was deleted",
    /** Verify deleted tasks preserve their stored name while linking back to /tasks. */
    async () => {
      renderView({
        ...DETAIL,
        targetKind: "jobs",
        roundId: null,
        roundRevision: null,
        currentRevision: null,
        roundNumber: null,
        stale: false,
        jobIds: ["2a07e380-8e5d-4365-8277-771c07f81f06"],
        taskId: null,
        taskName: "dev-admin/deleted-task",
        targetAgent: "codex",
        targetModel: "gpt-6.2-sol",
      });
      expect(await screen.findByRole("heading", { name: "dev-admin/deleted-task · codex · gpt-6.2-sol" })).toBeInTheDocument();
      expect(screen.getByRole("link", { name: "evaluations / analysis" })).toHaveAttribute("href", "/tasks");
    },
  );

  it(
    "shows uniform evaluated config on multi-task jobs analyses",
    /** Verify multi-task jobs analyses show their shared harness and display model name. */
    async () => {
      renderView({
        ...DETAIL,
        targetKind: "jobs",
        roundId: null,
        roundRevision: null,
        currentRevision: null,
        roundNumber: null,
        stale: false,
        jobIds: ["2a07e380-8e5d-4365-8277-771c07f81f06", "5acc1423-d9f3-4a1c-bfb7-8888d946b610"],
        taskId: null,
        taskName: null,
        targetAgent: "codex",
        targetModel: "openai/byok/openai/gpt-6.2-sol",
      });
      expect(
        await screen.findByRole("heading", { name: "Analysis of 2 task runs · codex · openai/gpt-6.2-sol" }),
      ).toBeInTheDocument();
      expect(screen.getByRole("link", { name: "evaluations / analysis" })).toHaveAttribute("href", "/tasks");
    },
  );

  it("opens retained Markdown citations and CSV links inside the report", async () => {
    const user = userEvent.setup();
    renderView();
    vi.mocked(analysesApi.fetchAnalysisFile).mockImplementation(async (_id, path) => ({
      path, content: path === "SUMMARY.md"
        ? "[Capability evidence](sections/tool_api_use/summary.md)"
        : path.endsWith("summary.md")
          ? "# Cited evidence\n[Results](../../results.csv)\n[External](https://example.org/report)"
          : RESULTS_CSV,
      digest: `sha256:${"a".repeat(64)}`, sizeBytes: 10, mode: "0644",
    }));
    await user.click(await screen.findByRole("button", { name: "Capability evidence" }));
    expect(await screen.findByRole("heading", { name: "Cited evidence" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "External" })).toHaveAttribute("href", "https://example.org/report");
    await user.click(screen.getByRole("button", { name: "Results" }));
    expect(await screen.findByText("pinchbench/blog")).toBeInTheDocument();
    expect(analysesApi.fetchAnalysisFile).toHaveBeenCalledWith(ANALYSIS_ID, "results.csv", expect.any(AbortSignal));
  });

  it("scrolls to cited headings after loading and on repeated same-file clicks", async () => {
    const user = userEvent.setup();
    const scroll = vi.fn();
    Object.defineProperty(Element.prototype, "scrollIntoView", { configurable: true, value: scroll });
    renderView();
    vi.mocked(analysesApi.fetchAnalysisFile).mockImplementation(async (_id, path) => ({
      path, content: path === "SUMMARY.md"
        ? "[Details](sections/tool_api_use/summary.md#evidence-1)"
        : "## Evidence\nFirst section.\n## Evidence\nSecond section.\n[Again](#evidence-1)\n[Unicode](#caf%C3%A9)\n###### Café",
      digest: `sha256:${"a".repeat(64)}`, sizeBytes: 10, mode: "0644",
    }));
    await user.click(await screen.findByRole("button", { name: "Details" }));
    await waitFor(() => expect(scroll).toHaveBeenCalled());
    expect(scroll.mock.instances.at(-1)).toBe(screen.getAllByRole("heading", { name: "Evidence" })[1]);
    scroll.mockClear();
    await user.click(screen.getByRole("button", { name: "Again" }));
    await waitFor(() => expect(scroll).toHaveBeenCalledTimes(1));
    expect(scroll.mock.instances[0]).toBe(screen.getAllByRole("heading", { name: "Evidence" })[1]);
    await user.click(screen.getByRole("button", { name: "Unicode" }));
    await waitFor(() => expect(scroll.mock.instances.at(-1)).toBe(screen.getByRole("heading", { name: "Café" })));
  });

  it("does not rescan a large manifest for each citation", async () => {
    let pathReads = 0;
    const files = [file("SUMMARY.md")];
    const citations: string[] = [];
    for (let index = 0; index < 200; index++) {
      const path = `sections/tools/tasks/task-${index}.md`;
      const entry = file(path);
      Object.defineProperty(entry, "path", {
        /** Count manifest reads to detect repeated scans while rendering citations. */
        get: () => { pathReads++; return path; },
      });
      files.push(entry);
      citations.push(`[Citation ${index}](${path})`);
    }
    renderView({ ...DETAIL, files });
    vi.mocked(analysesApi.fetchAnalysisFile).mockResolvedValue({
      path: "SUMMARY.md", content: citations.join("\n\n"),
      digest: `sha256:${"a".repeat(64)}`, sizeBytes: 10, mode: "0644",
    });
    expect(await screen.findByRole("button", { name: "Citation 199" })).toBeInTheDocument();
    expect(pathReads).toBeLessThan(10000);
  });

  it.each(["100%", "a?b", "a#b"])("opens citations from literal manifest directory %s", async (directory) => {
    const entryFile = `sections/${directory}/summary.md`;
    const destination = `sections/${directory}/analysis.md`;
    renderView({ ...DETAIL, entryFile, files: [file(entryFile), file(destination)] });
    vi.mocked(analysesApi.fetchAnalysisFile).mockImplementation(async (_id, path) => ({
      path, content: "[Details](analysis.md)",
      digest: `sha256:${"a".repeat(64)}`, sizeBytes: 10, mode: "0644",
    }));
    await userEvent.setup().click(await screen.findByRole("button", { name: "Details" }));
    expect(analysesApi.fetchAnalysisFile).toHaveBeenCalledWith(ANALYSIS_ID, destination, expect.any(AbortSignal));
  });

  // A relative link resolves against this page's URL, where no report file lives (the
  // SE Analyze results.csv bug, 2026-10-18), so a file the viewer cannot open is text.
  it.each(["extra.csv", "RESULTS.CSV", "nested/results.csv"])("shows unsupported CSV %s as text, not a link", async (path) => {
    renderView({ ...DETAIL, files: [...DETAIL.files, file(path)] });
    vi.mocked(analysesApi.fetchAnalysisFile).mockResolvedValue({
      path: "SUMMARY.md", content: `[Supplement](${path})`,
      digest: `sha256:${"a".repeat(64)}`, sizeBytes: 10, mode: "0644",
    });
    expect(await screen.findByText("Supplement")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Supplement" })).toBeNull();
  });

  it.each([
    ["sections/tool_api_use/%73ummary.md#evidence", "button"],
    ["sections/missing.md", "text"],
    ["sections", "text"],
    ["https://example.org/sections/tool_api_use/summary.md", "link"],
    ["//example.org/sections/tool_api_use/summary.md", "link"],
    ["sections/%ZZ.md", "text"],
  ] as const)("resolves only retained report files: %s", async (href, kind) => {
    renderView();
    vi.mocked(analysesApi.fetchAnalysisFile).mockResolvedValue({
      path: "SUMMARY.md", content: `[Evidence](${href})`,
      digest: `sha256:${"a".repeat(64)}`, sizeBytes: 10, mode: "0644",
    });
    const citation = kind === "text" ? await screen.findByText("Evidence") : await screen.findByRole(kind, { name: "Evidence" });
    expect(citation).toBeInTheDocument();
    if (kind === "text") expect(citation.closest("a, button")).toBeNull();
    if (kind === "button") {
      await userEvent.setup().click(citation);
      expect(analysesApi.fetchAnalysisFile).toHaveBeenCalledWith(
        ANALYSIS_ID, "sections/tool_api_use/summary.md", expect.any(AbortSignal),
      );
    }
  });

  it("opens a refinement report without querying an empty jobs target", async () => {
    renderView({ ...DETAIL, targetKind: "refinement", producer: "trace-to-skill@0.5.0", jobIds: [], roundId: null });
    expect(await screen.findByRole("heading", { name: "Skill refinement" })).toBeInTheDocument();
    expect(analysesApi.fetchAnalyses).not.toHaveBeenCalled();
    expect(screen.getByRole("link", { name: "plugins / skill refinement" })).toHaveAttribute("href", "/settings?section=plugins&plugin=trace-to-skill");
    expect(screen.getByText(/trace-to-skill@0\.5\.0/)).toHaveTextContent("model: claude-sonnet-5-5");
  });

  it("opens an event run without querying an empty jobs target", async () => {
    renderView({ ...DETAIL, targetKind: "event", producer: "alert-triage@0.1.4", jobIds: [], roundId: null });
    expect(await screen.findByRole("heading", { name: "Event run" })).toBeInTheDocument();
    expect(analysesApi.fetchAnalyses).not.toHaveBeenCalled();
    expect(screen.getByRole("link", { name: "plugins / event run" })).toHaveAttribute("href", "/settings?section=plugins&plugin=alert-triage");
    expect(screen.getByText(/alert-triage@0\.1\.4/)).toHaveTextContent("model: claude-sonnet-5-5");
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    delete (Element.prototype as Partial<Element>).scrollIntoView;
    CONTENT["results.csv"] = RESULTS_CSV;
  });

  it.each([
    { customBenchmarkId: null, datasetId: null, href: "/tasks" },
    { customBenchmarkId: "private-benchmark", datasetId: null, href: `/benchmarks/custom/private-benchmark?view=analyze&comparison=${ANALYSIS_ID}` },
    { customBenchmarkId: null, datasetId: "public-benchmark", href: `/benchmarks/public-benchmark?view=analyze&comparison=${ANALYSIS_ID}` },
  ])("links a comparison back to its available source ($href)", async ({ customBenchmarkId, datasetId, href }) => {
    renderView({ ...DETAIL, targetKind: "comparison", roundId: null, roundRevision: null, currentRevision: null,
      roundNumber: null, configDigest: null, stale: false, customBenchmarkId, datasetId,
      sourceAnalysisIds: ["11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"],
      baselineAnalysisId: "11111111-1111-4111-8111-111111111111" });
    expect(await screen.findByRole("link", { name: "benchmark / comparison" })).toHaveAttribute("href", href);
    expect(screen.getByRole("heading", { name: "Comparison analysis" })).toBeInTheDocument();
  });

  // Review (PR 928), shown invalid: it() callbacks carry no docstring; the test name is its description, as in every web test.
  it("lets its launcher delete the analysis from the header and returns to the benchmark", async () => {
    const user = userEvent.setup();
    vi.spyOn(analysesApi, "previewAnalysisDeletion").mockResolvedValue({ analysisIds: [], previewToken: "t", comparisons: 1, clearedFollowups: 0 });
    const remove = vi.spyOn(analysesApi, "deleteAnalysis").mockResolvedValue([ANALYSIS_ID]);
    renderView({ ...DETAIL, canDelete: true, customBenchmarkId: "private-benchmark" });

    await user.click(await screen.findByRole("button", { name: `Actions for analysis ${ANALYSIS_ID.slice(0, 8)}` }));
    await user.click(screen.getByRole("menuitem", { name: "Delete analysis…" }));
    expect(await screen.findByText("Delete this analysis and the 1 comparison built on it?")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Delete analysis" }));

    expect(remove).toHaveBeenCalledWith(ANALYSIS_ID, "t");
    expect(router.replace).toHaveBeenCalledWith(expect.stringContaining("/benchmarks/"));
  });

  it.each([
    { customBenchmarkId: "private-benchmark", datasetId: null, href: "/benchmarks/custom/private-benchmark?view=analyze" },
    { customBenchmarkId: null, datasetId: "public-benchmark", href: "/benchmarks/public-benchmark?view=analyze" },
    { customBenchmarkId: null, datasetId: null, href: "/tasks" },
  ])("returns from a deleted comparison without selecting it ($href)", async ({ customBenchmarkId, datasetId, href }) => {
    const user = userEvent.setup();
    router.replace.mockClear();
    vi.spyOn(analysesApi, "previewAnalysisDeletion").mockResolvedValue({ analysisIds: [], previewToken: "t", comparisons: 0, clearedFollowups: 0 });
    vi.spyOn(analysesApi, "deleteAnalysis").mockResolvedValue([ANALYSIS_ID]);
    renderView({ ...DETAIL, targetKind: "comparison", roundId: null, roundRevision: null, currentRevision: null,
      roundNumber: null, configDigest: null, stale: false, customBenchmarkId, datasetId, canDelete: true,
      sourceAnalysisIds: ["11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"],
      baselineAnalysisId: "11111111-1111-4111-8111-111111111111" });

    await user.click(await screen.findByRole("button", { name: `Actions for analysis ${ANALYSIS_ID.slice(0, 8)}` }));
    await user.click(screen.getByRole("menuitem", { name: "Delete analysis…" }));
    await user.click(await screen.findByRole("button", { name: "Delete analysis" }));

    expect(router.replace).toHaveBeenLastCalledWith(href);
  });

  it("offers no delete to a viewer who may not delete it", async () => {
    renderView();
    await screen.findByRole("heading", { name: /Analysis/ });
    expect(screen.queryByRole("button", { name: /Actions for analysis/ })).not.toBeInTheDocument();
  });

  it("renders saved comparison pairs with source configurations, scores and candidate filtering", async () => {
    const user = userEvent.setup();
    const configuration = JSON.stringify({ harness: "codex", model: "model-alias", resolved_model_name: "revision-1" });
    const columns = ["baseline_analysis_id", "candidate_analysis_id", "baseline_configuration", "candidate_configuration", "task_id", "baseline", "candidate", "delta"];
    const rows = [
      ["baseline-report", "candidate-one", configuration, configuration, "task-one", "0.25", "0.75", "0.5"],
      ["baseline-report", "candidate-two", configuration, configuration, "task-two", "1", "0.5", "-0.5"],
    ];
    CONTENT["results.csv"] = [columns, ...rows].map((row) => row.map((value) => `"${value.replaceAll('"', '""')}"`).join(",")).join("\n");
    renderView({ ...DETAIL, targetKind: "comparison" });
    const nav = await screen.findByRole("navigation", { name: "Analysis files" });
    await user.click(within(nav).getByRole("button", { name: "Results table" }));
    const table = await screen.findByRole("table", { name: "Analysis results" });
    expect(within(table).getAllByRole("columnheader").map((header) => header.textContent)).toEqual(columns.map((name) => name.replaceAll("_", " ")));
    expect(within(table).getByText("task-one")).toBeInTheDocument();
    expect(within(table).getByText("0.250")).toBeInTheDocument();
    expect(within(table).getByText("0.750")).toBeInTheDocument();
    expect(within(table).getByText("-0.500")).toBeInTheDocument();
    expect(within(table).getAllByText(configuration)).toHaveLength(4);
    expect(screen.queryByLabelText("outcome")).not.toBeInTheDocument();
    await user.selectOptions(screen.getByLabelText("candidate analysis id"), "candidate-two");
    expect(within(table).getAllByRole("row")).toHaveLength(2);
    expect(within(table).queryByText("task-one")).not.toBeInTheDocument();
    expect(screen.getByText("1 of 2 matched task pairs")).toBeInTheDocument();
  });

  /** results.csv renders on the same report sheet as the Markdown files. */
  it("puts the results table on the same report sheet as the Markdown files", async () => {
    const user = userEvent.setup();
    renderView();
    const summarySheet = (await screen.findByText("Of 147 tasks, 138 passed in the first round.")).closest(".paper-report");
    expect(summarySheet).not.toBeNull();
    const nav = await screen.findByRole("navigation", { name: "Analysis files" });
    await user.click(within(nav).getByRole("button", { name: "Results table" }));
    const table = await screen.findByRole("table", { name: "Analysis results" });
    expect(table.closest(".paper-report")?.className).toBe(summarySheet!.className);
  });

  it("mounts a published results table a page at a time", async () => {
    // Review (Codex, PR 783): a report's CSV is untrusted and may hold huge row counts.
    const user = userEvent.setup();
    const rows = Array.from({ length: 1200 }, (_, at) => `pinchbench/t${at},Tool & API Use,1,scored,1.0,,,`);
    CONTENT["results.csv"] = `task_name,capability_label,round,outcome,reward,error_type,failure_mode,strengths\n${rows.join("\n")}\n`;
    renderView();
    const nav = await screen.findByRole("navigation", { name: "Analysis files" });

    await user.click(within(nav).getByRole("button", { name: "Results table" }));
    const table = await screen.findByRole("table", { name: "Analysis results" });
    expect(within(table).getAllByRole("row")).toHaveLength(501);
    await user.click(screen.getByRole("button", { name: "Show 500 more of 1200" }));
    expect(within(table).getAllByRole("row")).toHaveLength(1001);
  });

  it("opens on the summary, says the round moved on, and lists the sections", async () => {
    renderView();

    expect(await screen.findByText("Of 147 tasks, 138 passed in the first round.")).toBeInTheDocument();
    expect(screen.getByText("round now at revision 2")).toBeInTheDocument();
    expect(screen.queryByText(/built-from/)).not.toBeInTheDocument();
    const others = await screen.findByRole("navigation", { name: "Other analyses of this target" });
    expect(within(others).getAllByRole("link")).toHaveLength(1);
    expect(within(others).getByRole("link")).toHaveAttribute(
      "href",
      "/benchmarks/analyses/1f2e3d4c-5b6a-4978-8a9b-0c1d2e3f4a5b",
    );
    const nav = screen.getByRole("navigation", { name: "Analysis files" });
    expect(within(nav).getByText("tool api use")).toBeInTheDocument();
    expect(within(nav).getByText("1 task reports")).toBeInTheDocument();
    expect(within(nav).getByRole("button", { name: "gws-email-triage" })).not.toBeVisible();
  });

  it("folds each section to one line, and shows rewards without the round column", async () => {
    // The principal (2026-10-08): the page "looks a little busy".
    const user = userEvent.setup();
    CONTENT["results.csv"] =
      "task_name,capability_label,round,outcome,reward,error_type,failure_mode\n" +
      "pinchbench/csv-cities-density,Data Analysis & Modeling,1,scored,0.8702857142857143,,\n";
    renderView();
    const nav = await screen.findByRole("navigation", { name: "Analysis files" });

    expect(within(nav).getAllByRole("button", { name: "Summary" })[1]).not.toBeVisible();
    expect(within(nav).getByRole("button", { name: "Analysis" })).not.toBeVisible();
    await user.click(within(nav).getByRole("button", { name: "Results table" }));
    const table = await screen.findByRole("table", { name: "Analysis results" });
    expect(within(table).queryByRole("columnheader", { name: "round" })).toBeNull();
    expect(within(table).getByText("0.870")).toBeInTheDocument();
  });

  it("offers a filter only for a column with few distinct values", async () => {
    // Review (Codex, PR 783): one <option> per distinct value of an untrusted CSV.
    const user = userEvent.setup();
    const rows = Array.from({ length: 300 }, (_, at) => `pinchbench/t${at},Tool & API Use,1,outcome-${at},1.0,,,`);
    CONTENT["results.csv"] = `task_name,capability_label,round,outcome,reward,error_type,failure_mode,strengths\n${rows.join("\n")}\n`;
    renderView();
    const nav = await screen.findByRole("navigation", { name: "Analysis files" });

    await user.click(within(nav).getByRole("button", { name: "Results table" }));
    await screen.findByRole("table", { name: "Analysis results" });
    expect(screen.queryByLabelText("outcome")).toBeNull();
    expect(screen.getByLabelText("capability label")).toBeInTheDocument();
  });

  it("opens a section, and the results table filters by outcome", async () => {
    const user = userEvent.setup();
    renderView();
    const nav = await screen.findByRole("navigation", { name: "Analysis files" });

    await user.click(within(nav).getByText("tool api use"));
    await user.click(within(nav).getAllByRole("button", { name: "Summary" })[1]);
    expect(await screen.findByText("One task never passed.")).toBeInTheDocument();
    // Security review (2026-10-08): anyone signed in publishes, so a report's images never load.
    expect(document.querySelector("img")).toBeNull();
    expect(screen.getByText("[image: tracker]")).toBeInTheDocument();

    await user.click(within(nav).getByRole("button", { name: "Results table" }));
    const table = await screen.findByRole("table", { name: "Analysis results" });
    expect(within(table).getAllByRole("row")).toHaveLength(3);
    await user.selectOptions(screen.getByLabelText("outcome"), "failed");
    expect(within(table).getAllByRole("row")).toHaveLength(2);
    expect(within(table).getByText("infra_error")).toBeInTheDocument();
    expect(screen.getByText("1 of 2 executions")).toBeInTheDocument();
  });

  it("says a launched analysis is still running and loads no file", async () => {
    renderView({ ...DETAIL, status: "queued", agent: "claude-code", files: [] });

    expect(await screen.findByRole("status")).toHaveTextContent("running on claude-code");
    expect(screen.queryByRole("navigation", { name: "Analysis files" })).toBeNull();
    expect(analysesApi.fetchAnalysisFile).not.toHaveBeenCalled();
  });

  it("cancels a running analysis from its page", async () => {
    const user = userEvent.setup();
    const cancel = vi.spyOn(analysesApi, "cancelAnalysis").mockResolvedValue({ ...DETAIL, status: "queued" });
    renderView({ ...DETAIL, status: "queued", agent: "claude-code", files: [] });

    await user.click(await screen.findByRole("button", { name: "Cancel" }));

    expect(cancel).toHaveBeenCalledWith(DETAIL.analysisId);
  });

  it("offers no Cancel on a public round analysis to a reader who did not launch it", async () => {
    renderView({ ...DETAIL, status: "queued", agent: "claude-code", files: [], canCancel: false });

    expect(await screen.findByRole("status")).toHaveTextContent("running on claude-code");
    expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
  });

  it("shows the token counts a plugin run's CLI reported", async () => {
    renderView({ ...DETAIL, tokens: { input: 12000, cachedInput: 8000, output: 900 } });

    expect(await screen.findByText(/12,000 in · 900 out tokens/)).toBeInTheDocument();
  });

  it("says a cancelled analysis has no report", async () => {
    renderView({ ...DETAIL, status: "cancelled", files: [] });

    expect(await screen.findByRole("status")).toHaveTextContent("cancelled before its report was filed");
    expect(analysesApi.fetchAnalysisFile).not.toHaveBeenCalled();
  });

  it("says why a launched analysis ended without a report", async () => {
    renderView({ ...DETAIL, status: "failed", error: "agent exited 1", files: [] });

    expect(await screen.findByRole("alert")).toHaveTextContent("agent exited 1");
    expect(analysesApi.fetchAnalysisFile).not.toHaveBeenCalled();
  });

  it("titles a run group analysis and links back to its custom benchmark", async () => {
    const benchmarkId = "2c3d4e5f-6a7b-4c8d-9e0f-1a2b3c4d5e6f";
    renderView({
      ...DETAIL,
      targetKind: "run_group",
      roundId: null,
      roundRevision: null,
      stale: false,
      groupId: "7e8f9a0b-1c2d-4e3f-8a5b-6c7d8e9f0a1b",
      datasetId: null,
      customBenchmarkId: benchmarkId,
    });

    expect(await screen.findByRole("heading", { name: "Run group analysis" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "benchmark / run analysis" })).toHaveAttribute(
      "href",
      `/benchmarks/custom/${benchmarkId}`,
    );
    expect(screen.queryByText(/^revision \d+$/)).toBeNull();
  });

  it("fills in a queued analysis on its change once it publishes, without a reload or a timer", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderView({ ...DETAIL, status: "queued", agent: "claude-code", files: [] });
      expect(await screen.findByRole("status")).toHaveTextContent("running on claude-code");
      vi.mocked(analysesApi.fetchAnalysis).mockResolvedValue(DETAIL);
      const reads = vi.mocked(analysesApi.fetchAnalysis).mock.calls.length;

      await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
      expect(analysesApi.fetchAnalysis).toHaveBeenCalledTimes(reads);
      const [subject] = streamSubjects();
      expect(subject).toMatch(/^analysis:/);
      await act(async () => { emitChange([subject!]); });

      expect(await screen.findByText(/Of 147 tasks, 138 passed/)).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("lists only analyses of the same job set as this target's others", async () => {
    const jobs = { ...DETAIL, targetKind: "jobs" as const, roundId: null, roundRevision: null, stale: false };
    renderView({ ...jobs, jobIds: ["job-a", "job-b"] });
    vi.mocked(analysesApi.fetchAnalyses).mockResolvedValue([
      { ...jobs, analysisId: "11111111-1111-4111-8111-111111111111", jobIds: ["job-b", "job-a"] },
      { ...jobs, analysisId: "22222222-2222-4222-8222-222222222222", jobIds: ["job-a"] },
      { ...jobs, analysisId: "33333333-3333-4333-8333-333333333333", jobIds: ["job-a", "job-c"] },
    ]);

    const nav = await screen.findByRole("navigation", { name: "Other analyses of this target" });
    const links = within(nav).getAllByRole("link").map((link) => link.getAttribute("href"));
    expect(links).toEqual(["/benchmarks/analyses/11111111-1111-4111-8111-111111111111"]);
  });

  it("preserves trialIds so a trial-scoped jobs report links its exact siblings and hides empty-trial reports", async () => {
    const jobs = { ...DETAIL, targetKind: "jobs" as const, roundId: null, roundRevision: null, stale: false };
    renderView({ ...jobs, jobIds: ["job-a", "job-b"], trialIds: ["trial-1", "trial-2"] });
    vi.mocked(analysesApi.fetchAnalyses).mockResolvedValue([
      { ...jobs, analysisId: "11111111-1111-4111-8111-111111111111", jobIds: ["job-b", "job-a"], trialIds: ["trial-2", "trial-1"] },
      { ...jobs, analysisId: "22222222-2222-4222-8222-222222222222", jobIds: ["job-a", "job-b"], trialIds: [] },
      { ...jobs, analysisId: "33333333-3333-4333-8333-333333333333", jobIds: ["job-a", "job-b"], trialIds: ["trial-1"] },
    ]);

    const nav = await screen.findByRole("navigation", { name: "Other analyses of this target" });
    const links = within(nav).getAllByRole("link").map((link) => link.getAttribute("href"));
    expect(links).toEqual(["/benchmarks/analyses/11111111-1111-4111-8111-111111111111"]);
  });

  it("opens the next analysis on its own entry file, not the last one's section", async () => {
    const user = userEvent.setup();
    const view = renderView();
    const nav = await screen.findByRole("navigation", { name: "Analysis files" });
    await user.click(within(nav).getByText("tool api use"));
    await user.click(within(nav).getAllByRole("button", { name: "Summary" })[1]);
    await screen.findByText("One task never passed.");
    const other = { ...DETAIL, analysisId: "1f2e3d4c-5b6a-4978-8a9b-0c1d2e3f4a5b", files: [file("SUMMARY.md")] };
    vi.mocked(analysesApi.fetchAnalysis).mockResolvedValue(other);
    vi.mocked(analysesApi.fetchAnalysisFile).mockClear();

    view.rerender(<AnalysisView analysisId={other.analysisId} />);

    await screen.findByText(/Of 147 tasks, 138 passed/);
    const paths = vi.mocked(analysesApi.fetchAnalysisFile).mock.calls.filter(([id]) => id === other.analysisId);
    expect(paths.map(([, path]) => path)).toEqual(["SUMMARY.md"]);
  });

  it("links the target's other analyses while this one is still running (Codex, PR 819)", async () => {
    renderView({ ...DETAIL, status: "queued", agent: "claude-code", files: [] });

    const nav = await screen.findByRole("navigation", { name: "Other analyses of this target" });
    expect(within(nav).getByRole("link")).toHaveAttribute(
      "href",
      "/benchmarks/analyses/1f2e3d4c-5b6a-4978-8a9b-0c1d2e3f4a5b",
    );
  });

  it("collapses an already-stored single-task report into one view with tight table, summary, attempt, and collapsible JSON", async () => {
    const user = userEvent.setup();
    const summaryPath = "sections/coding_software_maintenance/tasks/remotion-video-gen/codex-gpt-6.2-sol-high-d8e77ca9/summary.md";
    const attemptPath = "sections/coding_software_maintenance/tasks/remotion-video-gen/codex-gpt-6.2-sol-high-d8e77ca9/attempt-1.md";
    const singleDetail: analysesApi.AnalysisDetail = {
      ...DETAIL,
      targetKind: "jobs",
      roundId: null,
      roundRevision: null,
      currentRevision: null,
      roundNumber: null,
      stale: false,
      jobIds: ["2a07e380-8e5d-4365-8277-771c07f81f06"],
      files: [
        file("SUMMARY.md"),
        file("results.csv"),
        file(attemptPath),
        file(summaryPath),
      ],
    };
    const storedSummary =
      "# Run analysis: dev-admin/remotion-video-gen\n\n## Results\n\n| Measure | Count |\n|---|---|\n| Tasks | 1 |\n\n## The analysis\n\n- `" +
      summaryPath +
      "`\n";
    const storedCsv =
      "task_name,configuration,attempt_number,outcome,reward,passed,pass_rule,own_score,grader_gap,grader_rating,worst_tier,error_type,failure_mode,analysis_path,attempt_path\n" +
      `dev-admin/remotion-video-gen,codex · gpt-6.2-sol · high,1,scored,0.00775,True,reward above 0; no pass bar was set,0.1,0.09225,good,1,,,${summaryPath},${attemptPath}\n`;
    const taskSummaryMd =
      "# dev-admin/remotion-video-gen · codex · gpt-6.2-sol · high\n\n## What the task asks\n\nBuild a Remotion generator.\n\n```json\n{\"task_id\": \"t1\", \"realism\": []}\n```\n";
    const attemptMd =
      "# dev-admin/remotion-video-gen · codex · gpt-6.2-sol · high · attempt 1\n\n## Failure analysis\n\nEstimated timeline instead of reference.\n\n```json\n{\"probe\": \"failed\"}\n```\n\n## Typed fields\n\n```json\n{\"execution_id\": \"e1\", \"own_score\": 0.1}\n```\n";
    const fixtures: Record<string, string> = {
      "SUMMARY.md": storedSummary,
      "results.csv": storedCsv,
      [summaryPath]: taskSummaryMd,
      [attemptPath]: attemptMd,
    };
    renderView(singleDetail);
    vi.mocked(analysesApi.fetchAnalysisFile).mockImplementation(async (_id, path) => ({
      path,
      content: fixtures[path] ?? "",
      digest: `sha256:${"a".repeat(64)}`,
      sizeBytes: 100,
      mode: "0644",
    }));

    const nav = await screen.findByRole("navigation", { name: "Analysis files" });
    expect(within(nav).queryByText("coding software maintenance")).toBeNull();
    expect(within(nav).queryByText(/task reports/)).toBeNull();
    expect(within(nav).getByRole("button", { name: "Summary" })).toBeInTheDocument();
    expect(within(nav).getByRole("button", { name: "Results table" })).toBeInTheDocument();

    const summaryTable = await screen.findByRole("table", { name: "Run summary" });
    expect(summaryTable).toHaveTextContent("dev-admin/remotion-video-gen");
    expect(summaryTable).toHaveTextContent("0.008");
    expect(summaryTable).toHaveTextContent("Pass");
    expect(summaryTable).toHaveTextContent("reward above 0; no pass bar was set");
    expect(summaryTable).toHaveTextContent("good");
    expect(summaryTable).toHaveTextContent("Tier 1");

    const textSummaryHeading = await screen.findByRole("heading", { name: "What the task asks" });
    const attemptHeading = await screen.findByRole("heading", { name: "Failure analysis" });
    expect(Boolean(summaryTable.compareDocumentPosition(textSummaryHeading) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
    expect(Boolean(textSummaryHeading.compareDocumentPosition(attemptHeading) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);

    // Inline prose JSON stays visible while trailing typed fields stay collapsed behind a button toggle.
    expect(screen.getByText(/"probe": "failed"/)).toBeInTheDocument();
    const toggles = screen.getAllByRole("button", { name: "Typed fields (JSON)" });
    expect(toggles).toHaveLength(2);
    expect(toggles[0]).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText(/"execution_id": "e1"/)).toBeNull();
    await user.click(toggles[1]);
    expect(toggles[1]).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText(/"execution_id": "e1"/)).toBeInTheDocument();
  });

  it("groups each task's summary and numeric attempts into one combined task view in group reports", async () => {
    const user = userEvent.setup();
    const t1Summary = "sections/tool_api_use/tasks/alpha/codex-sol-11111111/summary.md";
    const t1Attempt1 = "sections/tool_api_use/tasks/alpha/codex-sol-11111111/attempt-1.md";
    const t1Attempt2 = "sections/tool_api_use/tasks/alpha/codex-sol-11111111/attempt-2.md";
    const t1Attempt10 = "sections/tool_api_use/tasks/alpha/codex-sol-11111111/attempt-10.md";
    const groupDetail: analysesApi.AnalysisDetail = {
      ...DETAIL,
      files: [
        file("SUMMARY.md"),
        file("results.csv"),
        file("sections/tool_api_use/summary.md"),
        file("sections/tool_api_use/analysis.md"),
        file(t1Attempt10),
        file(t1Attempt1),
        file(t1Attempt2),
        file(t1Summary),
      ],
    };
    const groupCsv =
      "task_name,configuration,attempt_number,outcome,reward,passed,own_score,grader_rating,worst_tier,analysis_path,attempt_path\n" +
      `org/alpha,codex · sol,1,scored,0.2,False,0.2,good,1,${t1Summary},${t1Attempt1}\n` +
      `org/alpha,codex · sol,2,scored,0.8,True,0.8,great,,${t1Summary},${t1Attempt2}\n`;
    const fixtureContent: Record<string, string> = {
      "SUMMARY.md": "# Master summary",
      "results.csv": groupCsv,
      [t1Summary]: "# org/alpha\n\n## Overview\n\nCombined overview.",
      [t1Attempt1]: "## Attempt one body\n\nFirst run.",
      [t1Attempt2]: "## Attempt two body\n\nSecond run.",
      [t1Attempt10]: "## Attempt ten body\n\nTenth run.",
    };
    renderView(groupDetail);
    vi.mocked(analysesApi.fetchAnalysisFile).mockImplementation(async (_id, path) => ({
      path,
      content: fixtureContent[path] ?? "",
      digest: `sha256:${"a".repeat(64)}`,
      sizeBytes: 100,
      mode: "0644",
    }));

    const nav = await screen.findByRole("navigation", { name: "Analysis files" });
    expect(within(nav).getByText("1 task reports")).toBeInTheDocument();
    await user.click(within(nav).getByText("tool api use"));
    await user.click(within(nav).getByText("1 task reports"));
    await user.click(within(nav).getByRole("button", { name: /alpha/ }));

    const overview = await screen.findByRole("heading", { name: "Overview" });
    const a1 = await screen.findByRole("heading", { name: "Attempt one body" });
    const a2 = await screen.findByRole("heading", { name: "Attempt two body" });
    const a10 = await screen.findByRole("heading", { name: "Attempt ten body" });
    expect(Boolean(overview.compareDocumentPosition(a1) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
    expect(Boolean(a1.compareDocumentPosition(a2) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
    expect(Boolean(a2.compareDocumentPosition(a10) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
    expect(screen.getByRole("table", { name: "Run summary" })).toHaveTextContent("org/alpha");
  });

  it("preserves SUMMARY.md warnings for rejected or partial single-task reports", async () => {
    const summaryPath = "sections/coding_software_maintenance/tasks/alpha/codex-sol-11111111/summary.md";
    const attemptPath = "sections/coding_software_maintenance/tasks/alpha/codex-sol-11111111/attempt-1.md";
    const partialDetail: analysesApi.AnalysisDetail = {
      ...DETAIL,
      targetKind: "jobs",
      roundId: null,
      roundNumber: null,
      stale: false,
      jobIds: ["2a07e380-8e5d-4365-8277-771c07f81f06"],
      files: [file("SUMMARY.md"), file("results.csv"), file(summaryPath), file(attemptPath)],
    };
    const partialSummary =
      "# Run analysis: org/alpha\n\n## The analysis\n\n(none is valid)\n\n## Tasks not analyzed\n\n- `" +
      summaryPath +
      "`: rejected\n";
    const partialCsv =
      "task_name,configuration,attempt_number,outcome,reward,passed,pass_rule,analysis_path,attempt_path\n" +
      "org/alpha,codex · sol,0,scored,1.0,True,reward >= 0.5,,\n";
    renderView(partialDetail);
    vi.mocked(analysesApi.fetchAnalysisFile).mockImplementation(async (_id, path) => ({
      path,
      content: path === "SUMMARY.md" ? partialSummary : path === "results.csv" ? partialCsv : "# Rejected draft",
      digest: `sha256:${"a".repeat(64)}`,
      sizeBytes: 100,
      mode: "0644",
    }));

    expect(await screen.findByRole("heading", { name: "Tasks not analyzed" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Rejected draft" })).toBeNull();
    expect(screen.queryByRole("table", { name: "Run summary" })).toBeNull();
  });

  it("keeps malformed or non-object trailing JSON fences visible as ordinary prose", async () => {
    const malformedDetail: analysesApi.AnalysisDetail = {
      ...DETAIL,
      files: [file("SUMMARY.md"), file("sections/tool_api_use/analysis.md")],
    };
    const user = userEvent.setup();
    renderView(malformedDetail);
    vi.mocked(analysesApi.fetchAnalysisFile).mockImplementation(async (_id, path) => ({
      path,
      content:
        path === "SUMMARY.md"
          ? "# Summary\n\n```json\n[1, 2, 3]\n```\n"
          : "# Analysis\n\n```json\n{not valid json\n```\n",
      digest: `sha256:${"a".repeat(64)}`,
      sizeBytes: 100,
      mode: "0644",
    }));

    expect(await screen.findByText("[1, 2, 3]")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Typed fields (JSON)" })).toBeNull();

    const nav = await screen.findByRole("navigation", { name: "Analysis files" });
    await user.click(within(nav).getByText("tool api use"));
    await user.click(within(nav).getByRole("button", { name: "Analysis" }));
    expect(await screen.findByText("{not valid json")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Typed fields (JSON)" })).toBeNull();
  });

  it("uses report-local attempt numbers, paginates attempt fetches, and alerts on CSV errors", async () => {
    const user = userEvent.setup();
    const base = "sections/tool_api_use/tasks/alpha/codex-sol-11111111";
    const attempts = Array.from({ length: 7 }, (_, i) => `${base}/attempt-${i + 1}.md`);
    const manyDetail: analysesApi.AnalysisDetail = {
      ...DETAIL,
      files: [
        file("SUMMARY.md"),
        file("results.csv"),
        file("sections/tool_api_use/summary.md"),
        file(`${base}/summary.md`),
        ...attempts.map((p) => file(p)),
      ],
    };
    const csvRows =
      "task_name,configuration,attempt_number,outcome,reward,passed,pass_rule,analysis_path,attempt_path\n" +
      `org/alpha,codex · sol,0,scored,0.4,False,reward >= 0.8,${base}/summary.md,${base}/attempt-2.md\n` +
      `org/alpha,codex · sol,0,scored,0.9,True,reward >= 0.8,${base}/summary.md,${base}/attempt-1.md\n`;
    const fetched: string[] = [];
    renderView(manyDetail);
    vi.mocked(analysesApi.fetchAnalysisFile).mockImplementation(async (_id, path) => {
      fetched.push(path);
      return {
        path,
        content:
          path === "SUMMARY.md"
            ? "# Master"
            : path === "results.csv"
              ? csvRows
              : path === `${base}/summary.md`
                ? "## Unit overview"
                : `## Body for ${path.split("/").pop()}`,
        digest: `sha256:${"a".repeat(64)}`,
        sizeBytes: 100,
        mode: "0644",
      };
    });

    const nav = await screen.findByRole("navigation", { name: "Analysis files" });
    await user.click(within(nav).getByText("tool api use"));
    await user.click(within(nav).getByText("1 task reports"));
    await user.click(within(nav).getByRole("button", { name: /alpha/ }));

    const table = await screen.findByRole("table", { name: "Run summary" });
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows[0]).toHaveTextContent("1");
    expect(rows[0]).toHaveTextContent("Pass");
    expect(rows[1]).toHaveTextContent("2");
    expect(rows[1]).toHaveTextContent("Fail");
    expect(table).toHaveTextContent("reward >= 0.8");

    // Only the first 5 attempts are fetched initially; attempt 6 and 7 load on demand.
    expect(await screen.findByRole("heading", { name: "Body for attempt-5.md" })).toBeInTheDocument();
    expect(fetched).not.toContain(`${base}/attempt-6.md`);
    expect(fetched).not.toContain(`${base}/attempt-7.md`);

    await user.click(screen.getByRole("button", { name: "Show 2 more attempts (2 remaining)" }));
    expect(await screen.findByRole("heading", { name: "Body for attempt-6.md" })).toBeInTheDocument();
    expect(await screen.findByRole("heading", { name: "Body for attempt-7.md" })).toBeInTheDocument();
  });

  it("shows an alert when results.csv fails to load in a combined task view", async () => {
    const user = userEvent.setup();
    const base = "sections/tool_api_use/tasks/alpha/codex-sol-11111111";
    const errDetail: analysesApi.AnalysisDetail = {
      ...DETAIL,
      files: [
        file("SUMMARY.md"),
        file("results.csv"),
        file("sections/tool_api_use/summary.md"),
        file(`${base}/summary.md`),
        file(`${base}/attempt-1.md`),
      ],
    };
    renderView(errDetail);
    vi.mocked(analysesApi.fetchAnalysisFile).mockImplementation(async (_id, path) => {
      if (path === "results.csv") throw new Error("storage unavailable");
      return {
        path,
        content: path === "SUMMARY.md" ? "# Master" : "## Section prose",
        digest: `sha256:${"a".repeat(64)}`,
        sizeBytes: 100,
        mode: "0644",
      };
    });

    const nav = await screen.findByRole("navigation", { name: "Analysis files" });
    await user.click(within(nav).getByText("tool api use"));
    await user.click(within(nav).getByText("1 task reports"));
    await user.click(within(nav).getByRole("button", { name: /alpha/ }));

    expect(await screen.findByRole("alert")).toHaveTextContent("results.csv could not be read.");
  });

  it("keeps SUMMARY.md when results.csv contains rows outside the sole manifested task unit", async () => {
    const summaryPath = "sections/coding_software_maintenance/tasks/alpha/codex-sol-11111111/summary.md";
    const attemptPath = "sections/coding_software_maintenance/tasks/alpha/codex-sol-11111111/attempt-1.md";
    const mismatchDetail: analysesApi.AnalysisDetail = {
      ...DETAIL,
      targetKind: "jobs",
      roundId: null,
      roundNumber: null,
      stale: false,
      jobIds: ["2a07e380-8e5d-4365-8277-771c07f81f06"],
      files: [file("SUMMARY.md"), file("results.csv"), file(summaryPath), file(attemptPath)],
    };
    const csvWithOtherTask =
      "task_name,configuration,attempt_number,outcome,reward,passed,pass_rule,analysis_path,attempt_path\n" +
      `org/alpha,codex · sol,1,scored,1.0,True,reward >= 0.5,${summaryPath},${attemptPath}\n` +
      "org/beta,codex · sol,1,failed,0.0,False,reward >= 0.5,,\n";
    renderView(mismatchDetail);
    vi.mocked(analysesApi.fetchAnalysisFile).mockImplementation(async (_id, path) => ({
      path,
      content:
        path === "SUMMARY.md"
          ? "# Run analysis: two tasks\n\n## Overview\n\nMaster overview stays visible."
          : path === "results.csv"
            ? csvWithOtherTask
            : "# Single task body",
      digest: `sha256:${"a".repeat(64)}`,
      sizeBytes: 100,
      mode: "0644",
    }));

    expect(await screen.findByRole("heading", { name: "Overview" })).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Run summary" })).toBeNull();
  });

  it("fetches a cited late attempt without fetching skipped prefix attempts or replaying scroll on expand", async () => {
    const user = userEvent.setup();
    const base = "sections/tool_api_use/tasks/alpha/codex-sol-11111111";
    const attempts = Array.from({ length: 7 }, (_, i) => `${base}/attempt-${i + 1}.md`);
    const manyDetail: analysesApi.AnalysisDetail = {
      ...DETAIL,
      files: [
        file("SUMMARY.md"),
        file("results.csv"),
        file("sections/tool_api_use/summary.md"),
        file(`${base}/summary.md`),
        ...attempts.map((p) => file(p)),
      ],
    };
    const fetched: string[] = [];
    const scrollSpy = vi.fn();
    Element.prototype.scrollIntoView = scrollSpy;
    renderView(manyDetail);
    vi.mocked(analysesApi.fetchAnalysisFile).mockImplementation(async (_id, path) => {
      fetched.push(path);
      return {
        path,
        content:
          path === "SUMMARY.md"
            ? "# Master"
            : path === "results.csv"
              ? `task_name,configuration,attempt_number,outcome,reward,passed,analysis_path,attempt_path\norg/alpha,codex,0,scored,0.9,True,${base}/summary.md,${base}/attempt-1.md\n`
              : path === `${base}/summary.md`
                ? "See [late attempt](attempt-7.md)."
                : `## Body for ${path.split("/").pop()}`,
        digest: `sha256:${"a".repeat(64)}`,
        sizeBytes: 100,
        mode: "0644",
      };
    });

    const nav = await screen.findByRole("navigation", { name: "Analysis files" });
    await user.click(within(nav).getByText("tool api use"));
    await user.click(within(nav).getByText("1 task reports"));
    await user.click(within(nav).getByRole("button", { name: /alpha/ }));

    const citeButton = await screen.findByRole("button", { name: "late attempt" });
    await user.click(citeButton);

    expect(await screen.findByRole("heading", { name: "Body for attempt-7.md" })).toBeInTheDocument();
    expect(fetched).not.toContain(`${base}/attempt-6.md`);
    expect(scrollSpy).toHaveBeenCalledTimes(2);

    await user.click(screen.getByRole("button", { name: "Show 1 more attempt (1 remaining)" }));
    expect(await screen.findByRole("heading", { name: "Body for attempt-6.md" })).toBeInTheDocument();
    expect(scrollSpy).toHaveBeenCalledTimes(2);
  });

  it("scrolls to the top of the combined sheet when clicking Summary on a collapsed single-task report", async () => {
    const user = userEvent.setup();
    const base = "sections/coding_software_maintenance/tasks/alpha/codex-sol-11111111";
    const summaryPath = `${base}/summary.md`;
    const attemptPath = `${base}/attempt-1.md`;
    const singleDetail: analysesApi.AnalysisDetail = {
      ...DETAIL,
      targetKind: "jobs",
      roundId: null,
      roundNumber: null,
      stale: false,
      jobIds: ["2a07e380-8e5d-4365-8277-771c07f81f06"],
      files: [file("SUMMARY.md"), file("results.csv"), file(summaryPath), file(attemptPath)],
    };
    const fixtures: Record<string, string> = {
      "SUMMARY.md": "# Run analysis: org/alpha",
      "results.csv": `task_name,configuration,attempt_number,outcome,reward,passed,analysis_path,attempt_path\norg/alpha,codex,0,scored,1.0,True,${summaryPath},${attemptPath}\n`,
      [summaryPath]: "See [attempt one](attempt-1.md).",
      [attemptPath]: "## Attempt 1 body",
    };
    const scrolled: Element[] = [];
    Element.prototype.scrollIntoView = function mockScroll(this: Element) {
      scrolled.push(this);
    };
    renderView(singleDetail);
    vi.mocked(analysesApi.fetchAnalysisFile).mockImplementation(async (_id, path) => ({
      path,
      content: fixtures[path] ?? "",
      digest: `sha256:${"a".repeat(64)}`,
      sizeBytes: 100,
      mode: "0644",
    }));

    const summaryTable = await screen.findByRole("table", { name: "Run summary" });
    await user.click(await screen.findByRole("button", { name: "attempt one" }));
    expect(scrolled).toHaveLength(1);
    expect(scrolled[0].getAttribute("data-attempt-path")).toBe(attemptPath);

    const nav = screen.getByRole("navigation", { name: "Analysis files" });
    await user.click(within(nav).getByRole("button", { name: "Summary" }));
    expect(scrolled).toHaveLength(2);
    expect(scrolled[1].contains(summaryTable)).toBe(true);
  });

  it("rejects root-relative and backslash-rooted report citations even when the path is retained", () => {
    const retained = new Set(["SUMMARY.md", "sections/tool_api_use/summary.md"]);
    expect(reportFile("/sections/tool_api_use/summary.md", "SUMMARY.md", retained)).toBeNull();
    expect(reportFile("\\sections\\tool_api_use\\summary.md", "SUMMARY.md", retained)).toBeNull();
    expect(reportFile("sections/tool_api_use/summary.md", "SUMMARY.md", retained)).toEqual({
      path: "sections/tool_api_use/summary.md",
      fragment: "",
    });
  });

  it("preserves the SUMMARY.md evidence-coverage caveat on collapsed single-task reports", async () => {
    const base = "sections/coding_software_maintenance/tasks/alpha/codex-sol-11111111";
    const summaryPath = `${base}/summary.md`;
    const attemptPath = `${base}/attempt-1.md`;
    const singleDetail: analysesApi.AnalysisDetail = {
      ...DETAIL,
      targetKind: "jobs",
      roundId: null,
      roundNumber: null,
      stale: false,
      jobIds: ["2a07e380-8e5d-4365-8277-771c07f81f06"],
      files: [file("SUMMARY.md"), file("results.csv"), file(summaryPath), file(attemptPath)],
    };
    const caveat = "jobs 2a07e380. 4 files, 0.2 MB downloaded; 3 files left on the platform (archives and files it does not serve).";
    const fixtures: Record<string, string> = {
      "SUMMARY.md": `# Run analysis: org/alpha\n\nScope: ${caveat}\n`,
      "results.csv": `task_name,configuration,attempt_number,outcome,reward,passed,analysis_path,attempt_path\norg/alpha,codex,0,scored,1.0,True,${summaryPath},${attemptPath}\n`,
      [summaryPath]: "## Summary prose",
      [attemptPath]: "## Attempt 1 prose",
    };
    renderView(singleDetail);
    vi.mocked(analysesApi.fetchAnalysisFile).mockImplementation(async (_id, path) => ({
      path,
      content: fixtures[path] ?? "",
      digest: `sha256:${"a".repeat(64)}`,
      sizeBytes: 100,
      mode: "0644",
    }));

    expect(await screen.findByRole("note")).toHaveTextContent(caveat);
  });

  it("defers oversized attempts past the combined byte budget until clicked", async () => {
    const user = userEvent.setup();
    const base = "sections/coding_software_maintenance/tasks/alpha/codex-sol-11111111";
    const summaryPath = `${base}/summary.md`;
    const attempt1 = `${base}/attempt-1.md`;
    const attempt2 = `${base}/attempt-2.md`;
    const largeBytes = COMBINED_RENDER_BUDGET_BYTES - 100;
    const singleDetail: analysesApi.AnalysisDetail = {
      ...DETAIL,
      targetKind: "jobs",
      roundId: null,
      roundNumber: null,
      stale: false,
      jobIds: ["2a07e380-8e5d-4365-8277-771c07f81f06"],
      files: [
        file("SUMMARY.md"),
        file("results.csv"),
        { ...file(summaryPath), sizeBytes: largeBytes },
        { ...file(attempt1), sizeBytes: largeBytes },
        { ...file(attempt2), sizeBytes: largeBytes },
      ],
    };
    const fixtures: Record<string, string> = {
      "SUMMARY.md": "# Run analysis: org/alpha",
      "results.csv":
        `task_name,configuration,attempt_number,outcome,reward,passed,analysis_path,attempt_path\n` +
        `org/alpha,codex,0,scored,1.0,True,${summaryPath},${attempt1}\n` +
        `org/alpha,codex,1,scored,0.5,False,${summaryPath},${attempt2}\n`,
      [summaryPath]: "## Task overview",
      [attempt1]: "## Large attempt one",
      [attempt2]: "## Large attempt two",
    };
    const fetched: string[] = [];
    renderView(singleDetail);
    vi.mocked(analysesApi.fetchAnalysisFile).mockImplementation(async (_id, path) => {
      fetched.push(path);
      return {
        path,
        content: fixtures[path] ?? "",
        digest: `sha256:${"a".repeat(64)}`,
        sizeBytes: 100,
        mode: "0644",
      };
    });

    expect(await screen.findByRole("heading", { name: "Task overview" })).toBeInTheDocument();
    expect(fetched).not.toContain(attempt1);
    expect(fetched).not.toContain(attempt2);

    await user.click(screen.getByRole("button", { name: "Load attempt 1" }));
    expect(await screen.findByRole("heading", { name: "Large attempt one" })).toBeInTheDocument();
    expect(fetched).toContain(attempt1);
    expect(fetched).not.toContain(attempt2);
  });
});
