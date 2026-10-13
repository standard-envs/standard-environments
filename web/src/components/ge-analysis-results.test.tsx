import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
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
  expect(screen.getByText("infra error")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Open complete GE Analyze report" })).toHaveAttribute("href", "/benchmarks/analyses/saved-report");
});

it("counts each exact weakness at most once per execution", () => {
  expect(findingCounts([{ weaknesses: "Timeout; Timeout; Poor search" }, { weaknesses: "Timeout" }, {}], "weaknesses")).toEqual([["Timeout", 2], ["Poor search", 1]]);
});
