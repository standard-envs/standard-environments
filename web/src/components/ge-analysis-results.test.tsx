import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { findingCounts, GEAnalysisResults } from "./ge-analysis-results";

vi.mock("@/data/analyses-client", () => ({
  fetchAnalysis: vi.fn(async () => ({ entryFile: "SUMMARY.md", files: [{ path: "SUMMARY.md" }, { path: "results.csv" }], producer: "run-analysis@0.3.0", createdAt: "2026-10-12T12:00:00Z" })),
  fetchAnalysisFile: vi.fn(async (_id, path) => ({ path, content: path === "SUMMARY.md" ? "# Existing master summary\nPreserve the analyst narrative." : "task_name,passed,error_type,weaknesses,improvement\ntask-a,True,,,Keep evidence checks\ntask-b,False,infra_error,Timeout; Timeout,Fix grader\ntask-c,,,," })),
}));
afterEach(cleanup);

it("reuses existing report findings without counting missing classifications as errors or passes", async () => {
  render(<QueryClientProvider client={new QueryClient()}><GEAnalysisResults analysisId="saved-report" /></QueryClientProvider>);
  expect(await screen.findByText("1/2")).toBeInTheDocument();
  expect(screen.getByRole("heading", { name: "Existing master summary" })).toBeInTheDocument();
  expect(within(screen.getByRole("region", { name: "Patterns" })).getByText("infra error")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Open complete GE Analyze report" })).toHaveAttribute("href", "/benchmarks/analyses/saved-report");
});

/** The report opens with how many executions passed and the commonest error cause. */
it("leads the report with the pass count and the most common error cause", async () => {
  render(<QueryClientProvider client={new QueryClient()}><GEAnalysisResults analysisId="saved-report" /></QueryClientProvider>);
  // results.csv writes passed=False for failed and ungraded attempts too, so the count is not "scored".
  const lead = await screen.findByText(/executions passed/);
  expect(lead).toHaveTextContent("1 of 2 executions passed. The most common error cause is infra error, recorded on 1 of 3 executions.");
});

/** Report prose sizing reaches the analyst's Markdown, never the report's own small captions. */
it("sizes only the analyst's Markdown as report prose, not the report's own captions", async () => {
  render(<QueryClientProvider client={new QueryClient()}><GEAnalysisResults analysisId="saved-report" /></QueryClientProvider>);
  const heading = await screen.findByRole("heading", { name: "Existing master summary" });
  expect(heading.closest(".report-prose")).not.toBeNull();
  expect(screen.getByText(/Categories are the analyst/).closest(".report-prose")).toBeNull();
});

/** Several reports on one page keep unique ids, so each section is named by its own heading. */
it("keeps each report's section labels pointing at its own headings when several reports render", async () => {
  render(<QueryClientProvider client={new QueryClient()}><GEAnalysisResults analysisId="saved-report" /><GEAnalysisResults analysisId="other-report" /></QueryClientProvider>);
  await waitFor(() => expect(screen.getAllByRole("region", { name: "Patterns" })).toHaveLength(2));
  const ids = [...document.querySelectorAll("[id]")].map((el) => el.id);
  expect(new Set(ids).size).toBe(ids.length);
  for (const region of document.querySelectorAll("section[aria-labelledby]")) {
    const label = document.getElementById(region.getAttribute("aria-labelledby")!);
    expect(region.contains(label)).toBe(true);
  }
});

it("counts each exact weakness at most once per execution", () => {
  expect(findingCounts([{ weaknesses: "Timeout; Timeout; Poor search" }, { weaknesses: "Timeout" }, {}], "weaknesses")).toEqual([["Timeout", 2], ["Poor search", 1]]);
});

it("opens a task's own report from its analysis_path row", async () => {
  const { fetchAnalysisFile } = await import("@/data/analyses-client");
  vi.mocked(fetchAnalysisFile).mockImplementation(async (_id, path) => ({ path, content: path === "SUMMARY.md" ? "# Master" : path === "sections/unclassified/tasks/task-b.md" ? "# Task B report\nThe grader timed out." : "task_name,passed,error_type,analysis_path\ntask-b,False,infra_error,sections/unclassified/tasks/task-b.md" }) as never);
  const user = userEvent.setup();
  render(<QueryClientProvider client={new QueryClient()}><GEAnalysisResults analysisId="saved-report" /></QueryClientProvider>);
  await user.click(await screen.findByRole("button", { name: /task-b/ }));
  expect(await screen.findByRole("heading", { name: "Task B report" })).toBeInTheDocument();
  expect(vi.mocked(fetchAnalysisFile)).toHaveBeenCalledWith("saved-report", "sections/unclassified/tasks/task-b.md", expect.anything());
});
