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
  const groupBy = Object.getOwnPropertyDescriptor(Map, "groupBy");
  Object.defineProperty(Map, "groupBy", { configurable: true, value: undefined });
  try {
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
  } finally {
    if (groupBy) Object.defineProperty(Map, "groupBy", groupBy);
    else Reflect.deleteProperty(Map, "groupBy");
  }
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

it.each([
  { rewards: [-2, 2], name: "mixed signed rewards" },
  { rewards: [-2, -2], name: "constant negative rewards" },
  { rewards: [-2, null, 2], name: "missing reward gap" },
  { rewards: [0, 0], name: "zero rewards" },
])("keeps reward trend points and connectors visible for $name", async ({ rewards }) => {
  const runs: ObservedRun[] = rewards.map((reward, i) => ({
    id: `run-${i}`, label: `Model ${i}`, date: `2026-10-${10 + i}T12:00:00Z`,
    report: { schema: 1, extractor_version: 1, scope: "test", executions: [{ ...row(`trial-${i}`, reward),
      metrics: { weighted_recall: { value: .5, source: "judge", covered: 1, eligible: 1 } } }] },
  }));
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={runs} baselineId="run-0" /></QueryClientProvider>);
  const taskBars = screen.getByRole("heading", { name: /^Task performance/ }).closest("section")!;
  const firstTaskBar = taskBars.querySelector('button[title] span[style*="background"]') as HTMLElement;
  expect(parseFloat(firstTaskBar.style.width)).toBeCloseTo(rewards[0] === 0 ? 0 : 100 * 2 / 3, 12);
  await userEvent.setup().click(screen.getByRole("tab", { name: "Compare runs" }));
  const rewardBars = screen.getByRole("heading", { name: /^Mean reward by run/ }).closest("section")!;
  const bars = [...rewardBars.querySelectorAll('button[title] span[style*="background"]')] as HTMLElement[];
  const measuredRewards = rewards.filter((r) => r != null);
  expect(bars).toHaveLength(measuredRewards.length);
  bars.forEach((bar, i) => {
    const width = parseFloat(bar.style.width);
    const left = parseFloat(bar.style.left);
    expect(Number.isFinite(width + left)).toBe(true);
    expect(left).toBeGreaterThanOrEqual(0);
    expect(left + width).toBeLessThanOrEqual(100.000001);
    if (measuredRewards[i] === 0) expect(width).toBe(0);
    else expect(width).toBeGreaterThan(0);
  });
  const chart = screen.getByRole("img", { name: "reward across selected runs" });
  const points = [...chart.querySelectorAll("circle")];
  expect(points).toHaveLength(rewards.filter((r) => r != null).length);
  const connectors = [...chart.querySelectorAll('line[stroke-width="2"]')];
  expect(connectors).toHaveLength(rewards.filter((r, i) => i > 0 && r != null && rewards[i - 1] != null).length);
  for (const position of [...points.map((point) => Number(point.getAttribute("cy"))), ...connectors.flatMap((line) => [Number(line.getAttribute("y1")), Number(line.getAttribute("y2"))])]) {
    expect(Number.isFinite(position)).toBe(true);
    expect(position).toBeGreaterThanOrEqual(35);
    expect(position).toBeLessThanOrEqual(185);
  }
  if (rewards.includes(-2)) expect(chart.querySelector('text[x="35"]')).toHaveTextContent("-2");
  if (rewards.includes(null)) expect(chart).toHaveTextContent("No data");
  const rates = screen.getByRole("img", { name: "weighted_recall across selected runs" });
  expect([...rates.querySelectorAll('text[x="35"]')].map((tick) => tick.textContent)).toEqual(["0%", "50%", "100%"]);
});

it("requires configuration choices before calculating mixed-model paired improvements", async () => {
  const baseRows = [{ ...row("a", 0), model: "model-a" }, { ...row("b", 1), model: "model-b" }];
  const candidateRows = [{ ...row("c", 0.75), model: "model-a" }, { ...row("d", 0.25), model: "model-b" }];
  const runs: ObservedRun[] = [baseRows, candidateRows].map((executions, i) => ({ id: i ? "candidate" : "baseline", label: "Mixed models", date: `2026-10-${11 + i}T12:00:00Z`, report: { schema: 1, extractor_version: 1, scope: "test", executions } }));
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={runs} baselineId="baseline" /></QueryClientProvider>);
  const user = userEvent.setup();
  await user.click(screen.getByRole("tab", { name: "Compare runs" }));
  expect(screen.getByText("Choose a configuration from each run to calculate paired changes.", { selector: "p" })).toBeInTheDocument();
  expect(screen.queryByText(/mean paired change/, { selector: "p" })).not.toBeInTheDocument();
  const baseChoice = screen.getByRole("combobox", { name: "Baseline configuration for candidate" });
  const candidateChoice = screen.getByRole("combobox", { name: "Candidate configuration for candidate" });
  await user.selectOptions(baseChoice, JSON.stringify({ harness: "codex", model: "model-a" }));
  await user.selectOptions(candidateChoice, JSON.stringify({ harness: "codex", model: "model-a" }));
  expect(screen.getByText(/1 shared scored tasks · 1 improved · 0 regressed · mean paired change 0.75/, { selector: "p" })).toBeInTheDocument();
  await user.selectOptions(baseChoice, JSON.stringify({ harness: "codex", model: "model-b" }));
  await user.selectOptions(candidateChoice, JSON.stringify({ harness: "codex", model: "model-b" }));
  expect(screen.getByText(/1 shared scored tasks · 0 improved · 1 regressed · mean paired change -0.75/, { selector: "p" })).toBeInTheDocument();
});
