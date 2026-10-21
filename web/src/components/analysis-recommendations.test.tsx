import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AnalysisRecommendations } from "./analysis-recommendations";

vi.mock("next/navigation", () => ({ useSearchParams: () => new URLSearchParams("previous_analysis=baseline") }));
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: "alice" } }) }));
vi.mock("@/data/analyses-client", () => ({
  fetchAnalysisFile: vi.fn(async (_id: string, path: string) => ({
    path,
    content: JSON.stringify({
      suggestions: [
        { id: "s1", task: "task-a", configuration: "codex · gpt-6-luna · low", where: "instruction", change: "Name the output file", expect: "Fewer missing files" },
        { id: "s2", task: "task-a", configuration: "codex · gpt-6-luna · max", where: "instruction", change: "Cap the retries", expect: "Shorter runs" },
      ],
    }),
  })),
}));
afterEach(cleanup);

/** Review (Codex, PR 1139): a task analyzed under two configurations labels each suggestion with its own. */
it("labels each recommendation with the configuration that produced it", async () => {
  render(<QueryClientProvider client={new QueryClient()}><AnalysisRecommendations /></QueryClientProvider>);
  expect(await screen.findByText("task-a · codex · gpt-6-luna · low · instruction")).toBeInTheDocument();
  expect(screen.getByText("task-a · codex · gpt-6-luna · max · instruction")).toBeInTheDocument();
});
