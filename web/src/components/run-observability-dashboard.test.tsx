import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { RunObservabilityDashboard, type ObservedRun } from "./run-observability-dashboard";
import type { ExecutionMetrics } from "@/data/observability";

vi.mock("@/data/run-observability", () => ({ loadRunTraces: vi.fn(async (report) => ({ ...report, executions: report.executions.map((e: ExecutionMetrics) => ({ ...e, trace_status: "available", trace_steps: [{ turn: 1, input_tokens: 100, output_tokens: 10, cached_tokens: 50, cost_usd: .000393096 }], metrics: { ...e.metrics, cost_usd: { value: .000393096, source: "harbor_context", covered: 1, eligible: 1 } } })) })) }));
import { loadRunTraces } from "@/data/run-observability";
afterEach(() => { cleanup(); vi.clearAllMocks(); });

/** Represent recorded failures separately from scored zeroes and missing costs. */
function row(id: string, reward: number | null, outcome = "scored"): ExecutionMetrics {
  return { execution_id: id, trial_id: id, task_id: "immutable-task", task_name: "org/task", capability: "Review", configuration: {}, harness: "codex", model: "m", outcome, reward, metrics: {}, tools: {}, findings: {}, criteria: [], trace_status: "unavailable" };
}

/** Mount with independent query caches for each test. */
function mount(criteria: ExecutionMetrics["criteria"] = [], rewards?: number[]) {
  const runs: ObservedRun[] = [
    { id: "baseline", label: "Model A", date: "2026-10-11T12:00:00Z", report: { schema: 1, extractor_version: 1, scope: "test", executions: rewards ? rewards.map((reward, i) => ({ ...row(`reward-${i}`, reward), metrics: { cost_usd: { value: i + 1, source: "indexed", covered: 1, eligible: 1 }, wall_seconds: { value: i + 10, source: "timestamps", covered: 1, eligible: 1 } } })) : [{ ...row("one", 0), criteria }, row("two", null, "failed")] } },
    { id: "candidate", label: "Model B", date: "2026-10-12T12:00:00Z", report: { schema: 1, extractor_version: 1, scope: "test", executions: [row("three", .5)] } },
  ];
  return render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={runs} baselineId="baseline" /></QueryClientProvider>);
}

it("drills from the outcome chart into failed trial evidence", async () => {
  const user = userEvent.setup();
  mount();
  expect(screen.getByText("1 scored / 2 executions")).toBeInTheDocument();
  expect(screen.getByText("Score and reported cost ($) must both be recorded.")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "failed 1" }));
  expect(screen.getByRole("tab", { name: "Trial explorer" })).toHaveAttribute("aria-selected", "true");
  expect(screen.getByRole("link", { name: "org/task" })).toHaveAttribute("href", "/trials/two");
});

it("compares shared scored tasks without counting execution failures as zeros", async () => {
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("tab", { name: "Compare runs" }));
  expect(screen.getByText(/1 shared scored tasks · 1 improved · 0 regressed · mean paired change 0.5/, { selector: "p" })).toBeInTheDocument();
  expect(screen.getByRole("img", { name: "reward across selected runs" })).toBeInTheDocument();
});

it("automatically enriches every selected run and exposes token lines and subcent costs", async () => {
  const user = userEvent.setup();
  mount();
  await waitFor(() => expect(loadRunTraces).toHaveBeenCalledTimes(2));
  await user.click(screen.getByRole("tab", { name: "Compare runs" }));
  expect(await screen.findByRole("img", { name: "input_tokens by agent turn for selected runs" })).toBeInTheDocument();
  await user.selectOptions(screen.getByRole("combobox", { name: "Token metric" }), "output_tokens");
  expect(screen.getByRole("img", { name: "output_tokens by agent turn for selected runs" })).toBeInTheDocument();
  expect(screen.getAllByText("$0.000393").length).toBeGreaterThan(0);
  expect(screen.getByRole("button", { name: /Calculation: Each line is one run/ })).toBeInTheDocument();
});


it("aggregates criteria by dimension and id, leaving identityless legacy scores unavailable", () => {
  mount([
    { dimension: "recall", criterion_id: "one", name: "Bug", score: 1 },
    { dimension: "recall", criterion_id: "two", name: "Bug", score: 0 },
    { dimension: "precision", criterion_id: "one", name: "Bug", score: 0.5 },
    { name: "Legacy bug", score: 1 },
  ]);
  expect(screen.getByRole("button", { name: "Bug · recall / one 1" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Bug · recall / two 0" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Bug · precision / one 0.5" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /Legacy bug/ })).not.toBeInTheDocument();
  expect(screen.getByText(/1 criterion scores lack dimension or criterion ID/)).toBeInTheDocument();
});


it("includes rewards outside the unit interval in the distribution", () => {
  mount([], [-2, 0, 0.5, 1, 3, 100]);
  expect(screen.getByRole("button", { name: "Below 0 1" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Above 1 2" })).toBeInTheDocument();
  expect(screen.getByText(/6 scored executions · raw reward/, { selector: "p" })).toBeInTheDocument();
});


it.each([[-3, -1, 0, 2], [-2, -2], [0, 0]])("keeps raw reward points inside both scatter plots for %j", (...rewards) => {
  mount([], rewards);
  for (const label of ["Score versus Reported cost ($)", "Score versus Trial duration (seconds)"]) {
    const chart = screen.getByRole("img", { name: label });
    const points = [...chart.querySelectorAll("circle")];
    expect(points).toHaveLength(rewards.length);
    points.forEach((point) => {
      const cy = Number(point.getAttribute("cy"));
      expect(Number.isFinite(cy)).toBe(true);
      expect(cy).toBeGreaterThanOrEqual(25);
      expect(cy).toBeLessThanOrEqual(200);
    });
    if (rewards.includes(-3)) {
      expect(points[0].getAttribute("cy")).toBe("200");
      expect(points[3].getAttribute("cy")).toBe("25");
      expect(chart.textContent).toContain("-3");
    }
  }
});
