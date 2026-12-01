import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";

import { TaskSuggestions, indexedReportPath } from "./task-suggestions";

const TASK_ID = "0a1b2c3d-1111-4222-8333-944445555666";

afterEach(() => vi.restoreAllMocks());

/** A manifest file entry at *path*. */
function file(path: string) {
  return { path, directory: false, sizeBytes: 10, digest: null, mode: null };
}

it("reads the task's file from the path the report's run.json names", () => {
  const files = [file("SUMMARY.md"), file("sections/coding/tasks/renamed-on-disk.md")];
  const index = JSON.stringify({ tasks: { [TASK_ID]: { report: "sections/coding/tasks/renamed-on-disk.md" } } });

  expect(indexedReportPath(index, files, TASK_ID)).toBe("sections/coding/tasks/renamed-on-disk.md");
  expect(indexedReportPath(index, files, "another-task")).toBeNull();
  expect(indexedReportPath("not json", files, TASK_ID)).toBeNull();
  const unlisted = JSON.stringify({ tasks: { [TASK_ID]: { report: "sections/coding/tasks/gone.md" } } });
  expect(indexedReportPath(unlisted, files, TASK_ID)).toBeNull();
});

/** A jobs analysis of one run, as the client maps it. */
function jobsAnalysis(analysisId: string, status: analysesApi.AnalysisStatus): analysesApi.Analysis {
  return {
    analysisId,
    targetKind: "jobs",
    roundId: null,
    roundRevision: null,
    currentRevision: null,
    stale: false,
    groupId: null,
    jobIds: ["job-1"],
    trialIds: [],
    status,
    agent: "claude-code",
    error: null,
    canCancel: true,
    canDelete: false,
    tokens: null,
    fileCount: status === "ready" ? 3 : null,
    producer: "run-analysis@0.3.0",
    model: null,
    author: "Ada",
    createdAt: "2026-10-11T08:00:00Z",
  };
}

/** Render the panel over a newer queued analysis and an older ready one with *files*,
 *  whose run.json names *report* as this task's file. */
function renderPanel(files: string[], report: string | null) {
  const ready = jobsAnalysis("22222222-2222-4222-8222-222222222222", "ready");
  vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([
    jobsAnalysis("11111111-1111-4111-8111-111111111111", "queued"),
    ready,
  ]);
  vi.spyOn(analysesApi, "fetchAnalysis").mockResolvedValue({
    ...ready,
    datasetId: null,
    customBenchmarkId: null,
    configDigest: null,
    roundNumber: null,
    taskId: null,
    taskName: null,
    targetAgent: null,
    targetModel: null,
    entryFile: "SUMMARY.md",
    files: files.map(file),
  } as analysesApi.AnalysisDetail);
  const read = vi.spyOn(analysesApi, "fetchAnalysisFile").mockImplementation(async (_id, path) => ({
    path,
    content:
      path === "run.json"
        ? JSON.stringify({ tasks: { [TASK_ID]: report === null ? {} : { report } } })
        : path === "SUMMARY.md"
          ? "# Summary\n\nTwo of three passed."
          : "**S1:** read the whole diff.",
    digest: `sha256:${"a".repeat(64)}`,
    sizeBytes: 10,
    mode: "0644",
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(
    <QueryClientProvider client={client}>
      <TaskSuggestions jobId="job-1" taskId={TASK_ID} />
    </QueryClientProvider>,
  );
  return read;
}

it("shows this task's suggestions from the newest ready analysis", async () => {
  const user = userEvent.setup();
  const read = renderPanel(
    ["SUMMARY.md", "run.json", "sections/coding/tasks/review-depth.md"],
    "sections/coding/tasks/review-depth.md",
  );

  await user.click(await screen.findByText(/Suggestions from the .* analysis/));

  expect(await screen.findByText("read the whole diff.", { exact: false })).toBeInTheDocument();
  expect(read).toHaveBeenCalledWith(
    "22222222-2222-4222-8222-222222222222",
    "sections/coding/tasks/review-depth.md",
    expect.anything(),
  );
});

it("falls back to the summary when the analysis has no report for this task", async () => {
  renderPanel(["SUMMARY.md", "run.json", "sections/coding/tasks/other-task.md"], null);

  expect(await screen.findByText(/Suggestions from the .* analysis \(summary\)/)).toBeInTheDocument();
  expect(analysesApi.fetchAnalysisFile).toHaveBeenCalledWith(
    "22222222-2222-4222-8222-222222222222",
    "SUMMARY.md",
    expect.anything(),
  );
});
