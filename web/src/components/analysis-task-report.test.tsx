import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState, type ReactNode } from "react";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";

import { AnalysisReport, reportFile, type OpenedFile } from "@/components/analysis-report";
import { CSV_COLUMN_LIMIT, matchUnitCsvRows, RESULT_PAGE } from "@/components/analysis-report-layout";
import { COMBINED_RENDER_BUDGET_BYTES } from "@/components/analysis-task-report";
import * as analysesApi from "@/data/analyses-client";
import type { ManifestEntry } from "@/data/dataset-client";

// The test about the row limit lowers it, so it draws a few rows instead of 505.
const rows = vi.hoisted(() => ({ page: undefined as number | undefined }));
vi.mock("@/components/analysis-report-layout", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/analysis-report-layout")>();
  return {
    ...actual,
    /** The real row limit, unless the running test lowered it. */
    get RESULT_PAGE() { return rows.page ?? actual.RESULT_PAGE; },
  };
});

const ANALYSIS_ID = "8b0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10";
const SINGLE_JOB_ID = "2a07e380-8e5d-4365-8277-771c07f81f06";

/** Build a retained manifest file entry at *path*. */
function file(path: string, sizeBytes: number | null = 10): ManifestEntry {
  return { path, directory: false, sizeBytes, digest: `sha256:${"a".repeat(64)}`, mode: "0644" };
}

/** Build a ready AnalysisDetail fixture with custom *files* and optional overrides. */
function makeDetail(
  files: readonly ManifestEntry[],
  overrides: Partial<analysesApi.AnalysisDetail> = {},
): analysesApi.AnalysisDetail {
  return {
    analysisId: ANALYSIS_ID,
    targetKind: "round",
    roundId: "3a1c9f0e-6b2d-4e8a-9c1f-7d5e4b3a2c10",
    roundRevision: 1,
    currentRevision: 2,
    stale: false,
    groupId: null,
    jobIds: [],
    trialIds: [],
    status: "ready",
    agent: null,
    error: null,
    canCancel: true,
    canDelete: false,
    tokens: null,
    fileCount: files.length,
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
    files,
    ...overrides,
  };
}

/** Build a single-job AnalysisDetail fixture for collapsed-view cases. */
function singleJobDetail(files: readonly ManifestEntry[]): analysesApi.AnalysisDetail {
  return makeDetail(files, {
    targetKind: "jobs",
    roundId: null,
    roundRevision: null,
    currentRevision: null,
    roundNumber: null,
    jobIds: [SINGLE_JOB_ID],
  });
}

/** Stateful wrapper driving AnalysisReport's opened-file selection inside QueryClientProvider. */
function ReportHarness({ detail }: { detail: analysesApi.AnalysisDetail }) {
  const [opened, setOpened] = useState<OpenedFile | null>(null);
  return <AnalysisReport analysisId={detail.analysisId} detail={detail} opened={opened} onOpen={setOpened} />;
}

/** Render AnalysisReport over *detail* and mock fetchAnalysisFile from *fixtures* or *handler*. */
function renderReport(
  detail: analysesApi.AnalysisDetail,
  fixtures: Record<string, string> | ((path: string) => Promise<string> | string),
) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const fetched: string[] = [];
  vi.spyOn(analysesApi, "fetchAnalysisFile").mockImplementation(async (_id, path) => {
    fetched.push(path);
    const content = typeof fixtures === "function" ? await fixtures(path) : (fixtures[path] ?? "");
    return { path, content, digest: `sha256:${"a".repeat(64)}`, sizeBytes: 100, mode: "0644" };
  });
  return { ...render(<ReportHarness detail={detail} />, { wrapper: Wrapper }), fetched };
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("CombinedTaskReport and single-task layout", () => {
  it("collapses an already-stored single-task report into one view with table, summary, attempt, and collapsible JSON", async () => {
    const user = userEvent.setup();
    const base = "sections/coding_software_maintenance/tasks/remotion-video-gen/codex-gpt-6.2-sol-high-d8e77ca9";
    const summaryPath = `${base}/summary.md`;
    const attemptPath = `${base}/attempt-1.md`;
    const detail = singleJobDetail([file("SUMMARY.md"), file("results.csv"), file(attemptPath), file(summaryPath)]);
    renderReport(detail, {
      "SUMMARY.md": `# Run analysis: dev-admin/remotion-video-gen\n\n## The analysis\n\n- \`${summaryPath}\`\n`,
      "results.csv":
        "task_name,configuration,attempt_number,outcome,reward,passed,pass_rule,own_score,grader_gap,grader_rating,worst_tier,error_type,failure_mode,analysis_path,attempt_path\n" +
        `dev-admin/remotion-video-gen,codex · gpt-6.2-sol · high,1,scored,0.00775,True,reward above 0; no pass bar was set,0.1,0.09225,good,1,,,${summaryPath},${attemptPath}\n`,
      [summaryPath]: "# Task\n\n## What the task asks\n\nBuild a generator.\n\n```json\n{\"task_id\": \"t1\"}\n```\n",
      [attemptPath]:
        "# Attempt 1\n\n## Failure analysis\n\nMissed ref.\n\n```json\n{\"probe\": \"failed\"}\n```\n\n## Typed fields\n\n```json\n{\"execution_id\": \"e1\", \"own_score\": 0.1}\n```\n",
    });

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
    expect(summaryTable).toHaveTextContent("good (gap 0.09)");
    expect(summaryTable).toHaveTextContent("Tier 1");

    const textSummaryHeading = await screen.findByRole("heading", { name: "What the task asks" });
    const attemptHeading = await screen.findByRole("heading", { name: "Failure analysis" });
    expect(Boolean(summaryTable.compareDocumentPosition(textSummaryHeading) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
    expect(Boolean(textSummaryHeading.compareDocumentPosition(attemptHeading) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);

    // Inline prose JSON stays visible while trailing typed fields collapse behind a button toggle.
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
    const base = "sections/tool_api_use/tasks/alpha/codex-sol-11111111";
    const summaryPath = `${base}/summary.md`;
    const [a1Path, a2Path, a10Path] = [`${base}/attempt-1.md`, `${base}/attempt-2.md`, `${base}/attempt-10.md`];
    const detail = makeDetail([
      file("SUMMARY.md"),
      file("results.csv"),
      file("sections/tool_api_use/summary.md"),
      file("sections/tool_api_use/analysis.md"),
      file(a10Path),
      file(a1Path),
      file(a2Path),
      file(summaryPath),
    ]);
    renderReport(detail, {
      "SUMMARY.md": "# Master summary",
      "results.csv":
        "task_name,configuration,attempt_number,outcome,reward,passed,own_score,grader_rating,worst_tier,analysis_path,attempt_path\n" +
        `org/alpha,codex · sol,1,scored,0.2,False,0.2,good,1,${summaryPath},${a1Path}\n` +
        `org/alpha,codex · sol,2,scored,0.8,True,0.8,great,,${summaryPath},${a2Path}\n`,
      [summaryPath]: "# org/alpha\n\n## Overview\n\nCombined overview.",
      [a1Path]: "## Attempt one body",
      [a2Path]: "## Attempt two body",
      [a10Path]: "## Attempt ten body",
    });

    const nav = await screen.findByRole("navigation", { name: "Analysis files" });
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

  it("preserves SUMMARY.md when Tasks not analyzed or extra CSV rows are present", async () => {
    const base = "sections/coding_software_maintenance/tasks/alpha/codex-sol-11111111";
    const summaryPath = `${base}/summary.md`;
    const attemptPath = `${base}/attempt-1.md`;
    const detail = singleJobDetail([file("SUMMARY.md"), file("results.csv"), file(summaryPath), file(attemptPath)]);

    const first = renderReport(detail, {
      "SUMMARY.md": `# Run analysis: org/alpha\n\n## Tasks not analyzed\n\n- \`${summaryPath}\`: rejected\n`,
      "results.csv": "task_name,configuration,attempt_number,outcome,reward,passed,analysis_path,attempt_path\norg/alpha,codex,0,scored,1.0,True,,\n",
      [summaryPath]: "# Rejected draft",
    });
    expect(await screen.findByRole("heading", { name: "Tasks not analyzed" })).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Run summary" })).toBeNull();
    first.unmount();

    renderReport(detail, {
      "SUMMARY.md": "# Run analysis: two tasks\n\n## Master overview\n",
      "results.csv":
        "task_name,configuration,attempt_number,outcome,reward,passed,analysis_path,attempt_path\n" +
        `org/alpha,codex,1,scored,1.0,True,${summaryPath},${attemptPath}\n` +
        "org/beta,codex,1,failed,0.0,False,,\n",
      [summaryPath]: "# Single task body",
    });
    expect(await screen.findByRole("heading", { name: "Master overview" })).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Run summary" })).toBeNull();
  });

  it("keeps malformed or non-object trailing JSON fences visible as ordinary prose", async () => {
    const user = userEvent.setup();
    const detail = makeDetail([file("SUMMARY.md"), file("sections/tool_api_use/analysis.md")]);
    renderReport(detail, {
      "SUMMARY.md": "# Summary\n\n```json\n[1, 2, 3]\n```\n",
      "sections/tool_api_use/analysis.md": "# Analysis\n\n```json\n{not valid json\n```\n",
    });

    expect(await screen.findByText("[1, 2, 3]")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Typed fields (JSON)" })).toBeNull();

    const nav = await screen.findByRole("navigation", { name: "Analysis files" });
    await user.click(within(nav).getByText("tool api use"));
    await user.click(within(nav).getByRole("button", { name: "Analysis" }));
    expect(await screen.findByText("{not valid json")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Typed fields (JSON)" })).toBeNull();
  });

  it("uses report-local attempt numbers and paginates attempt fetches", async () => {
    const user = userEvent.setup();
    const base = "sections/tool_api_use/tasks/alpha/codex-sol-11111111";
    const attempts = Array.from({ length: 7 }, (_, i) => `${base}/attempt-${i + 1}.md`);
    const detail = makeDetail([
      file("SUMMARY.md"),
      file("results.csv"),
      file("sections/tool_api_use/summary.md"),
      file(`${base}/summary.md`),
      ...attempts.map((p) => file(p)),
    ]);
    const fixtures: Record<string, string> = {
      "SUMMARY.md": "# Master",
      "results.csv":
        "task_name,configuration,attempt_number,outcome,reward,passed,pass_rule,error_type,failure_mode,analysis_path,attempt_path\n" +
        `org/alpha,codex · sol,0,failed,0.4,False,reward >= 0.8,infra_error,sandbox timeout,${base}/summary.md,${base}/attempt-2.md\n` +
        `org/alpha,codex · sol,0,scored,0.9,True,reward >= 0.8,,,${base}/summary.md,${base}/attempt-1.md\n`,
      [`${base}/summary.md`]: "## Unit overview",
      ...Object.fromEntries(attempts.map((p) => [p, `## Body for ${p.split("/").pop()}`])),
    };
    const { fetched } = renderReport(detail, fixtures);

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
    expect(rows[1]).toHaveTextContent("infra_error · sandbox timeout");
    expect(table).toHaveTextContent("reward >= 0.8");

    expect(await screen.findByRole("heading", { name: "Body for attempt-5.md" })).toBeInTheDocument();
    expect(fetched).not.toContain(`${base}/attempt-6.md`);
    expect(fetched).not.toContain(`${base}/attempt-7.md`);

    await user.click(screen.getByRole("button", { name: "Show 2 more attempts (2 remaining)" }));
    expect(await screen.findByRole("heading", { name: "Body for attempt-6.md" })).toBeInTheDocument();
    expect(await screen.findByRole("heading", { name: "Body for attempt-7.md" })).toBeInTheDocument();
  });

  it("shows alerts when results.csv or a combined Markdown section fails to load", async () => {
    const user = userEvent.setup();
    const base = "sections/tool_api_use/tasks/alpha/codex-sol-11111111";
    const summaryPath = `${base}/summary.md`;
    const attemptPath = `${base}/attempt-1.md`;
    const detail = makeDetail([
      file("SUMMARY.md"),
      file("results.csv"),
      file("sections/tool_api_use/summary.md"),
      file(summaryPath),
      file(attemptPath),
    ]);
    const fixtures: Record<string, string> = {
      "SUMMARY.md": "# Master",
      [summaryPath]: "## Summary prose",
    };
    renderReport(detail, async (path) => {
      if (path === "results.csv" || path === attemptPath) throw new Error("storage unavailable");
      return fixtures[path] ?? "";
    });

    const nav = await screen.findByRole("navigation", { name: "Analysis files" });
    await user.click(within(nav).getByText("tool api use"));
    await user.click(within(nav).getByText("1 task reports"));
    await user.click(within(nav).getByRole("button", { name: /alpha/ }));

    const alerts = await screen.findAllByRole("alert");
    const messages = alerts.map((node) => node.textContent);
    expect(messages).toContain("results.csv could not be read.");
    expect(messages).toContain(`${attemptPath} could not be read.`);
  });

  it("fetches a cited late attempt without prefix fan-out and scrolls back to top on Summary click", async () => {
    const user = userEvent.setup();
    const base = "sections/coding_software_maintenance/tasks/alpha/codex-sol-11111111";
    const attempts = Array.from({ length: 7 }, (_, i) => `${base}/attempt-${i + 1}.md`);
    const detail = singleJobDetail([
      file("SUMMARY.md"),
      file("results.csv"),
      file(`${base}/summary.md`),
      ...attempts.map((p) => file(p)),
    ]);
    const fixtures: Record<string, string> = {
      "SUMMARY.md": "# Run analysis: org/alpha",
      "results.csv": `task_name,configuration,attempt_number,outcome,reward,passed,analysis_path,attempt_path\norg/alpha,codex,0,scored,0.9,True,${base}/summary.md,${base}/attempt-1.md\n`,
      [`${base}/summary.md`]: "See [late attempt](attempt-7.md).",
      ...Object.fromEntries(attempts.map((p) => [p, `## Body for ${p.split("/").pop()}`])),
    };
    const scrolled: Element[] = [];
    Element.prototype.scrollIntoView = function mockScroll(this: Element) {
      scrolled.push(this);
    };
    const { fetched } = renderReport(detail, fixtures);

    const summaryTable = await screen.findByRole("table", { name: "Run summary" });
    await user.click(await screen.findByRole("button", { name: "late attempt" }));
    expect(await screen.findByRole("heading", { name: "Body for attempt-7.md" })).toBeInTheDocument();
    expect(fetched).not.toContain(`${base}/attempt-6.md`);
    expect(scrolled).toHaveLength(1);
    expect(scrolled[0].getAttribute("data-attempt-path")).toBe(`${base}/attempt-7.md`);

    await user.click(screen.getByRole("button", { name: "Show 1 more attempt (1 remaining)" }));
    expect(await screen.findByRole("heading", { name: "Body for attempt-6.md" })).toBeInTheDocument();
    expect(scrolled).toHaveLength(1);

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
    const caveat = "jobs 2a07e380. 4 files, 0.2 MB downloaded; 3 files left on the platform (archives and files it does not serve).";
    const detail = singleJobDetail([file("SUMMARY.md"), file("results.csv"), file(summaryPath), file(attemptPath)]);
    renderReport(detail, {
      "SUMMARY.md": `# Run analysis: org/alpha\n\nScope: ${caveat}\n`,
      "results.csv": `task_name,configuration,attempt_number,outcome,reward,passed,analysis_path,attempt_path\norg/alpha,codex,0,scored,1.0,True,${summaryPath},${attemptPath}\n`,
      [summaryPath]: "## Summary prose",
      [attemptPath]: "## Attempt 1 prose",
    });

    expect(await screen.findByRole("note")).toHaveTextContent(caveat);
  });

  it("enforces the combined byte budget from both manifest sizeBytes and post-fetch UTF-8 byte lengths", async () => {
    const user = userEvent.setup();
    const base = "sections/coding_software_maintenance/tasks/alpha/codex-sol-11111111";
    const summaryPath = `${base}/summary.md`;
    const attempt1 = `${base}/attempt-1.md`;
    const attempt2 = `${base}/attempt-2.md`;
    const csv =
      "task_name,configuration,attempt_number,outcome,reward,passed,analysis_path,attempt_path\n" +
      `org/alpha,codex,0,scored,1.0,True,${summaryPath},${attempt1}\n` +
      `org/alpha,codex,1,scored,0.5,False,${summaryPath},${attempt2}\n`;

    // Stage 1: manifest sizeBytes defers fetching oversized attempts before network calls.
    const largeBytes = COMBINED_RENDER_BUDGET_BYTES - 100;
    const preFetchDetail = singleJobDetail([
      file("SUMMARY.md"),
      file("results.csv"),
      file(summaryPath, largeBytes),
      file(attempt1, largeBytes),
      file(attempt2, largeBytes),
    ]);
    const preFetch = renderReport(preFetchDetail, {
      "SUMMARY.md": "# Run analysis: org/alpha",
      "results.csv": csv,
      [summaryPath]: "## Task overview",
      [attempt1]: "## Large attempt one",
      [attempt2]: "## Large attempt two",
    });
    expect(await screen.findByRole("heading", { name: "Task overview" })).toBeInTheDocument();
    expect(preFetch.fetched).not.toContain(attempt1);
    expect(preFetch.fetched).not.toContain(attempt2);
    await user.click(screen.getByRole("button", { name: "Load attempt 1" }));
    expect(await screen.findByRole("heading", { name: "Large attempt one" })).toBeInTheDocument();
    expect(preFetch.fetched).toContain(attempt1);
    expect(preFetch.fetched).not.toContain(attempt2);
    preFetch.unmount();

    // Stage 2: when manifest sizeBytes is null, post-fetch UTF-8 byte length defers rendering.
    // 450,000 three-byte UTF-8 characters = 1.35 MB (> half of 2 MiB) despite .length < 1 MiB.
    const multiByteBody = "€".repeat(450_000);
    const postFetchDetail = singleJobDetail([
      file("SUMMARY.md", null),
      file("results.csv", null),
      file(summaryPath, null),
      file(attempt1, null),
    ]);
    renderReport(postFetchDetail, {
      "SUMMARY.md": "# Run analysis: org/alpha",
      "results.csv": csv,
      [summaryPath]: `## Multibyte overview\n\n${multiByteBody}`,
      [attempt1]: `## Deferred multibyte attempt\n\n${multiByteBody}`,
    });
    expect(await screen.findByRole("heading", { name: "Multibyte overview" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Deferred multibyte attempt" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Load attempt 1" }));
    expect(await screen.findByRole("heading", { name: "Deferred multibyte attempt" })).toBeInTheDocument();
  });

  it("paginates the compact Run summary table at 500 rows and resets state when analysisId changes", async () => {
    expect(RESULT_PAGE).toBe(500);
    rows.page = 3;
    onTestFinished(() => { rows.page = undefined; });
    const user = userEvent.setup();
    const base = "sections/coding_software_maintenance/tasks/alpha/codex-sol-11111111";
    const summaryPath = `${base}/summary.md`;
    const attemptPath = `${base}/attempt-1.md`;
    const rowLines = Array.from(
      { length: 5 },
      (_, i) => `org/alpha,codex,${i + 1},scored,1.0,True,${summaryPath},${attemptPath}`,
    );
    const bigCsv = `task_name,configuration,attempt_number,outcome,reward,passed,analysis_path,attempt_path\n${rowLines.join("\n")}\n`;
    const detail = singleJobDetail([file("SUMMARY.md"), file("results.csv"), file(summaryPath), file(attemptPath)]);
    const { rerender } = renderReport(detail, {
      "SUMMARY.md": "# Run analysis: org/alpha",
      "results.csv": bigCsv,
      [summaryPath]: "## Summary prose",
      [attemptPath]: "## Attempt prose",
    });

    const table = await screen.findByRole("table", { name: "Run summary" });
    expect(within(table).getAllByRole("row")).toHaveLength(4);
    await user.click(screen.getByRole("button", { name: "Show 2 more of 5" }));
    expect(within(table).getAllByRole("row")).toHaveLength(6);

    const nextDetail = { ...detail, analysisId: "9c1e3f7b-2d4e-5f6a-0b8c-7d6e5f4a3b21" };
    rerender(<ReportHarness detail={nextDetail} />);
    const resetTable = await screen.findByRole("table", { name: "Run summary" });
    expect(within(resetTable).getAllByRole("row")).toHaveLength(4);
  });

  it("rejects untrusted results.csv headers wider than CSV_COLUMN_LIMIT without allocating row objects", () => {
    const unit = {
      label: "alpha",
      path: "sections/tool_api_use/tasks/alpha/summary.md",
      summaryPath: "sections/tool_api_use/tasks/alpha/summary.md",
      attempts: [{ number: 1, path: "sections/tool_api_use/tasks/alpha/attempt-1.md" }],
    };
    const wideHeader = Array.from({ length: CSV_COLUMN_LIMIT + 5 }, (_, i) => `c${i}`).join(",");
    const wideRow = Array.from({ length: CSV_COLUMN_LIMIT + 5 }, () => "x").join(",");
    expect(matchUnitCsvRows(`${wideHeader}\n${wideRow}\n`, unit)).toEqual({ matched: [], total: 0 });
  });
});
