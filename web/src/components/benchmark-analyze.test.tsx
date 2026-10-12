import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { BenchmarkAnalyze } from "./benchmark-analyze";
import { launchAnalysis, launchComparison } from "@/data/analyses-client";

const FIRST = "11111111-1111-4111-8111-111111111111";
const SECOND = "22222222-2222-4222-8222-222222222222";

vi.mock("next/navigation", () => ({ useSearchParams: () => new URLSearchParams(window.location.search) }));
vi.mock("@/components/analyze-control", () => ({ AnalyzeControl: () => <span>Analyze control</span> }));
vi.mock("@/data/run-groups-client", () => ({
  fetchRunGroups: vi.fn(async () => ({ total: 2, items: [FIRST, SECOND].map((id) => ({
    groupId: id, createdAt: "2026-10-12T12:00:00Z", targets: [{ harness: "codex", harnessVersion: "1", modelName: "model", modelProvider: "openai", reasoningEffort: "high" }], environment: "docker", taskSetDigest: "sha256:abc",
  })) })),
}));
vi.mock("@/data/dataset-client", () => ({ fetchAllDatasetLeaderboard: vi.fn(async () => ({ items: [] })) }));
vi.mock("@/data/analyses-client", () => ({
  fetchAnalyses: vi.fn(async (target) => [{ analysisId: target.groupId, status: "ready", createdAt: "2026-10-12T12:00:00Z" }]),
  fetchAnalysis: vi.fn(async () => ({ files: [{ path: "metrics.json" }] })),
  fetchAnalysisLaunchOptions: vi.fn(async () => ({ refusal: null })),
  launchAnalysis: vi.fn(async (target) => ({ status: "queued", analysisId: target.groupId })),
  launchComparison: vi.fn(async () => ({ analysisId: "33333333-3333-4333-8333-333333333333", status: "queued" })),
  fetchAnalysisFile: vi.fn(async (id) => ({ content: JSON.stringify({
    schema: 1, extractor_version: 1, scope: "benchmark executions; excludes analyst usage",
    executions: [{ execution_id: id, trial_id: id, task_id: FIRST, task_name: "org/task", capability: "Coding", harness: "codex", model: "model", configuration: {}, outcome: "scored", reward: id === FIRST ? 0.5 : 1, trace_status: "available", metrics: {}, tools: {}, findings: { weaknesses: ["Missed edge case"] } }],
  }) })),
}));

beforeEach(() => {
  vi.clearAllMocks();
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&compare=${SECOND}&baseline=${FIRST}`);
});
afterEach(cleanup);

/** Mount the real comparison view with isolated query state. */
function mount() {
  return render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })}><BenchmarkAnalyze source={{ kind: "custom", id: FIRST }} /></QueryClientProvider>);
}

it("loads selected reports, shows matched improvements, and launches one analysis per target", async () => {
  const user = userEvent.setup();
  mount();
  await screen.findByText(/1 matched tasks · 1 improved/);
  expect(screen.getAllByText("Missed edge case", { exact: false })).toHaveLength(2);
  expect(screen.getByRole("radio", { name: `Baseline ${FIRST}` })).toBeChecked();
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  await user.click(screen.getByRole("button", { name: "Run GE Analyze (2)" }));
  await waitFor(() => expect(launchAnalysis).toHaveBeenCalledTimes(2));
  expect(launchAnalysis).toHaveBeenCalledWith({ kind: "run_group", groupId: FIRST }, undefined);
  expect(launchAnalysis).toHaveBeenCalledWith({ kind: "run_group", groupId: SECOND }, undefined);
  expect(screen.queryByRole("link", { name: "Edit prompts" })).not.toBeInTheDocument();
  expect(launchComparison).not.toHaveBeenCalled();
});

it("carries the earlier recommendations into each follow-up analysis", async () => {
  window.history.replaceState(null, "", `${window.location.href}&previous_analysis=${FIRST}`);
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("tab", { name: "GE Analyze" }));
  await user.click(await screen.findByRole("button", { name: "Run GE Analyze (2)" }));
  await waitFor(() => expect(launchAnalysis).toHaveBeenCalledTimes(2));
  expect(launchAnalysis).toHaveBeenCalledWith({ kind: "run_group", groupId: SECOND }, FIRST);
});
