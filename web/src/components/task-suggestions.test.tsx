import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";

import { TaskSuggestions, indexedReportPath, taskReportPath, taskSlug } from "./task-suggestions";

const TASK_ID = "0a1b2c3d-1111-4222-8333-944445555666";

afterEach(() => vi.restoreAllMocks());

/** A manifest file entry at *path*. */
function file(path: string) {
  return { path, directory: false, sizeBytes: 10, digest: null, mode: null };
}

it("slugs a task name the way the plugin names its report", () => {
  expect(taskSlug("gws email/triage v2")).toBe("gws-email-triage-v2");
  expect(taskSlug("..odd..")).toBe("odd");
  expect(taskSlug("///")).toBe("unnamed");
});

it("reads the task's file from the report's own run.json, not its name", () => {
  const files = [file("SUMMARY.md"), file("sections/coding/tasks/renamed-on-disk.md")];
  const index = JSON.stringify({
    tasks: { [TASK_ID]: { slug: "renamed-on-disk", capability_key: "coding" } },
  });

  expect(indexedReportPath(index, files, TASK_ID)).toBe("sections/coding/tasks/renamed-on-disk.md");
  expect(indexedReportPath(index, files, "another-task")).toBeNull();
  expect(indexedReportPath("not json", files, TASK_ID)).toBeNull();
});

it("finds this task's own report when two task names share a slug", () => {
  const files = [
    file("SUMMARY.md"),
    file("sections/tool_api_use/tasks/gws-email-triage-extra.md"),
    file("sections/tool_api_use/tasks/gws-email-triage.md"),
    file("sections/tool_api_use/tasks/gws-email-triage-0a1b2c3d.md"),
  ];

  // The plugin keeps the plain slug for the first task and suffixes the next with its id.
  expect(taskReportPath(files, "gws-email-triage", "0a1b2c3d-1111-4222-8333-944445555666")).toBe(
    "sections/tool_api_use/tasks/gws-email-triage-0a1b2c3d.md",
  );
  expect(taskReportPath(files, "gws-email-triage", "ffffeeee-1111-4222-8333-944445555666")).toBe(
    "sections/tool_api_use/tasks/gws-email-triage.md",
  );
  expect(taskReportPath([file("SUMMARY.md")], "gws-email-triage", "0a1b2c3d")).toBeNull();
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
    status,
    jobId: null,
    agent: "claude-code",
    error: null,
    fileCount: status === "ready" ? 3 : null,
    producer: "run-analysis@0.3.0",
    model: null,
    author: "Ada",
    createdAt: "2026-10-11T08:00:00Z",
  };
}

/** Render the panel over a newer queued analysis and an older ready one with *files*. */
function renderPanel(files: string[]) {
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
    entryFile: "SUMMARY.md",
    files: files.map(file),
  } as analysesApi.AnalysisDetail);
  const read = vi.spyOn(analysesApi, "fetchAnalysisFile").mockImplementation(async (_id, path) => ({
    path,
    content: path === "SUMMARY.md" ? "# Summary\n\nTwo of three passed." : "**S1:** read the whole diff.",
    digest: `sha256:${"a".repeat(64)}`,
    sizeBytes: 10,
    mode: "0644",
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(
    <QueryClientProvider client={client}>
      <TaskSuggestions jobId="job-1" taskId={TASK_ID} taskName="review-depth" />
    </QueryClientProvider>,
  );
  return read;
}

it("shows this task's suggestions from the newest ready analysis", async () => {
  const user = userEvent.setup();
  const read = renderPanel(["SUMMARY.md", "sections/coding/tasks/review-depth.md"]);

  await user.click(await screen.findByText(/Suggestions from the .* analysis/));

  expect(await screen.findByText("read the whole diff.", { exact: false })).toBeInTheDocument();
  expect(read).toHaveBeenCalledWith(
    "22222222-2222-4222-8222-222222222222",
    "sections/coding/tasks/review-depth.md",
    expect.anything(),
  );
});

it("falls back to the summary when the analysis has no report for this task", async () => {
  renderPanel(["SUMMARY.md", "sections/coding/tasks/other-task.md"]);

  expect(await screen.findByText(/Suggestions from the .* analysis \(summary\)/)).toBeInTheDocument();
  expect(analysesApi.fetchAnalysisFile).toHaveBeenCalledWith(
    "22222222-2222-4222-8222-222222222222",
    "SUMMARY.md",
    expect.anything(),
  );
});
