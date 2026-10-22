import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, onTestFinished, vi } from "vitest";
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
    { id: "baseline", label: "Model A", date: "2026-10-11T12:00:00Z", report: { schema: 1, extractor_version: 1, scope: "test", executions: rewards ? rewards.map((reward, i) => ({ ...row(`reward-${i}`, reward), metrics: { cost_usd: { value: i + 1, source: "indexed", covered: 1, eligible: 1 }, wall_seconds: { value: i + 10, source: "timestamps", covered: 1, eligible: 1 }, agent_execution_seconds: { value: i + 5, source: "result.agent_execution", covered: 1, eligible: 1 } } })) : [{ ...row("one", 0), criteria }, row("two", null, "failed")] } },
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
  expect(within(screen.getByRole("heading", { name: /^By run group/ }).closest("section")!).getByRole("group", { name: /^m · codex.* 0\.5 · 1\/1 scored$/ })).toBeInTheDocument();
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
    expect(screen.getByRole("group", { name: "Bug · recall / one 1" })).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "Bug · recall / two 0" })).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "Bug · precision / one 0.5" })).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: /Legacy bug/ })).not.toBeInTheDocument();
    expect(screen.getByText(/1 criterion scores lack dimension or criterion ID/)).toBeInTheDocument();
  } finally {
    if (groupBy) Object.defineProperty(Map, "groupBy", groupBy);
    else Reflect.deleteProperty(Map, "groupBy");
  }
});


it("includes rewards outside the unit interval in the distribution", () => {
  mount([], [-2, 0, 0.5, 1, 3, 100]);
  expect(screen.getByRole("group", { name: "Below 0 1" })).toBeInTheDocument();
  expect(screen.getByRole("group", { name: "Above 1 2" })).toBeInTheDocument();
  expect(screen.getByText(/6 scored executions · raw reward/, { selector: "p" })).toBeInTheDocument();
});


it.each([[-3, -1, 0, 2], [-2, -2], [0, 0]])("keeps raw reward points inside both scatter plots for %j", (...rewards) => {
  mount([], rewards);
  for (const label of ["Score versus Reported cost ($)", "Score versus Agent time (seconds)"]) {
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
])("keeps signed run group reward bars inside the track for $name", async ({ rewards }) => {
  const runs: ObservedRun[] = rewards.map((reward, i) => ({
    id: `run-${i}`, label: `Model ${i}`, date: `2026-10-${10 + i}T12:00:00Z`,
    report: { schema: 1, extractor_version: 1, scope: "test", executions: [{ ...row(`trial-${i}`, reward),
      metrics: { weighted_recall: { value: .5, source: "judge", covered: 1, eligible: 1 } } }] },
  }));
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={runs} baselineId="run-0" /></QueryClientProvider>);
  expect(screen.queryByRole("heading", { name: /^Task performance/ })).not.toBeInTheDocument();
  await userEvent.setup().click(screen.getByRole("tab", { name: "Compare runs" }));
  const rewardBars = screen.getByRole("heading", { name: /^By run group/ }).closest("section")!;
  const groups = within(rewardBars).getAllByRole("group");
  expect(groups).toHaveLength(rewards.length);
  groups.forEach((group, i) => {
    const bar = group.querySelector('span[style*="background"]') as HTMLElement;
    const width = parseFloat(bar.style.width);
    const left = parseFloat(bar.style.left);
    expect(Number.isFinite(width + left)).toBe(true);
    expect(left).toBeGreaterThanOrEqual(0);
    expect(left + width).toBeLessThanOrEqual(100.000001);
    if (rewards[i] == null) expect(group.getAttribute("aria-label")).toMatch(/ No data$/);
    if (!rewards[i]) expect(width).toBe(0);
    else expect(width).toBeGreaterThan(0);
  });
  if (rewards.includes(-2)) expect(within(rewardBars).getAllByRole("group")[0]).toHaveAccessibleName(/ -2 · 1\/1 scored$/);
  expect(screen.queryByRole("img", { name: /across selected runs/ })).not.toBeInTheDocument();
});

it("preselects the only requested configuration when a failed launch slot sits beside scored trials", async () => {
  const requested = { harness: "codex", harness_version: "0.162.1", model: "alias", provider: "openai", execution_lane: "gcpbatch" };
  const reported = { agent_name: "codex", reported_agent_version: "0.162.2", resolved_model_name: "alias-2026-10" };
  const baseRows = [{ ...row("failed-slot", null, "failed"), task_id: "other-task", trial_id: null, requested }, { ...row("a", 0), requested, configuration: reported }];
  const candidateRows = [{ ...row("c", 0.5), requested, configuration: { ...reported, resolved_model_name: "alias-2026-11" } }];
  const runs: ObservedRun[] = [baseRows, candidateRows].map((executions, i) => ({ id: i ? "candidate" : "baseline", label: "One target", date: `2026-10-${11 + i}T12:00:00Z`, report: { schema: 1, extractor_version: 1, scope: "test", executions } }));
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={runs} baselineId="baseline" /></QueryClientProvider>);
  await userEvent.setup().click(screen.getByRole("tab", { name: "Compare runs" }));
  expect(screen.getByText(/1 shared scored tasks · 1 improved · 0 regressed · mean paired change 0.5/, { selector: "p" })).toBeInTheDocument();
  expect(screen.queryByText("Choose a configuration from each run to calculate paired changes.", { selector: "p" })).not.toBeInTheDocument();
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

/** A team code-review run shaped like recorded run 2e58999a: a failed launch slot, answer-key criteria and Codex tools. */
function teamRun(): ObservedRun {
  /** An indexed measurement, covered only when a value was recorded. */
  const measure = (value: number | null) => ({ value, source: "indexed", covered: value == null ? 0 : 1, eligible: 1 });
  /** A namespaced answer-key criterion for known bug `n`, scored found (1) or missed (0). */
  const bug = (n: number, score: number) => ({ dimension: "validator/recall", criterion_id: `vo-t01-k0${n}`, name: `vo-t01-k0${n}`, score, description: `Health check misses model ${n}` });
  /** A scored team trial that found the bugs marked 1 in `found`. */
  const trial = (id: string, found: number[]): ExecutionMetrics => ({ ...row(id, found.reduce((a, b) => a + b, 0) / 2), task_id: "task-vo", task_name: "code-review-team/vo-t01",
    criteria: [bug(1, found[0]), bug(2, found[1]), { dimension: "architecture/findings", criterion_id: "style", name: "Style", score: .5 }],
    tools: { exec: 2 }, inner_tools: { exec_command: 4 }, commands: { git: 3, cat: 1 },
    metrics: { weighted_recall: measure(.5), key_recall: measure(found.reduce((a, b) => a + b, 0) / 2), key_precision: measure(.25), key_f1: measure(.3), weighted_key_f1: measure(.3),
      known_bugs: measure(2), matched_bugs: measure(found.reduce((a, b) => a + b, 0)), submitted_findings: measure(4),
      input_tokens: measure(1000), cached_tokens: measure(800), output_tokens: measure(100), cost_usd: measure(.4), agent_execution_seconds: measure(600) } });
  return { id: "teamrun1", label: "gpt-6-luna", date: "2026-10-12T12:00:00Z", report: { schema: 1, extractor_version: 1, scope: "test", executions: [
    { ...row("slot", null, "failed"), trial_id: null, task_id: "task-vo", task_name: "code-review-team/vo-t01" }, trial("t1", [1, 0]), trial("t2", [0, 0]),
  ] } };
}

it("keeps generic criteria and tool evidence without interpreting answer-key fields as code review", () => {
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={[teamRun()]} baselineId="teamrun1" /></QueryClientProvider>);
  for (const title of [/^Review accuracy/, /^Known bugs found/, /^Failure patterns/]) {
    expect(screen.queryByRole("heading", { name: title })).not.toBeInTheDocument();
  }
  expect(screen.queryByRole("heading", { name: /^Task performance/ })).not.toBeInTheDocument();
  expect(screen.getByRole("group", { name: "Health check misses model 1 · validator/recall / vo-t01-k01 0.5" })).toBeInTheDocument();
  expect(screen.getByRole("group", { name: "Style · architecture/findings / style 0.5" })).toBeInTheDocument();
  expect(screen.getByRole("group", { name: "git 6" })).toBeInTheDocument();
  expect(screen.getByRole("group", { name: "exec_command 8" })).toBeInTheDocument();
});

it("sums programs named like object properties across trials", () => {
  const run = teamRun();
  // Built from entries: a literal `__proto__` key would set the prototype instead of a count.
  /** One trial's program counts, named like object properties. */
  const commands = () => Object.fromEntries([["toString", 2], ["__proto__", 1]]);
  run.report.executions = run.report.executions.map((e) => (e.trial_id ? { ...e, commands: commands() } : e));
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={[run]} baselineId="teamrun1" /></QueryClientProvider>);
  expect(screen.getByRole("group", { name: "toString 4" })).toBeInTheDocument();
  expect(screen.getByRole("group", { name: "__proto__ 2" })).toBeInTheDocument();
});

it("gives configurations that differ only in judge distinct Compare labels", async () => {
  const original = vi.mocked(loadRunTraces).getMockImplementation()!;
  vi.mocked(loadRunTraces).mockImplementation(async (report) => report);
  onTestFinished(() => { vi.mocked(loadRunTraces).mockImplementation(original); });
  const judged = (id: string, judge: string): ExecutionMetrics => ({ ...row(id, .5), configuration: { judge },
    metrics: { cost_usd: { value: .1, source: "indexed", covered: 1, eligible: 1 } } });
  const run: ObservedRun = { id: "judgesrun", label: "Model A", date: "2026-10-11T12:00:00Z", report: { schema: 1, extractor_version: 1, scope: "test", executions: [judged("j1", "claude-haiku-5-5"), judged("j2", "gpt-6-luna")] } };
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={[run]} baselineId="judgesrun" /></QueryClientProvider>);
  await userEvent.setup().click(screen.getByRole("tab", { name: "Compare runs" }));
  const cost = within(screen.getByRole("tablist", { name: "Cost per run · configuration" }).closest("section")!);
  const labels = cost.getAllByRole("group").map((b) => b.getAttribute("aria-label") ?? b.textContent ?? "").filter((label) => label.startsWith("m · codex@"));
  expect(labels).toHaveLength(2);
  expect(new Set(labels).size).toBe(2);
  expect(labels.join(" ")).toContain("judge: claude-haiku-5-5");
  expect(labels.join(" ")).not.toContain("config 2");
});

it("keeps comparisons generic even when a run has recall and findings rewards", async () => {
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={[teamRun()]} baselineId="teamrun1" /></QueryClientProvider>);
  await userEvent.setup().click(screen.getByRole("tab", { name: "Compare runs" }));
  expect(screen.queryByRole("heading", { name: /^Review accuracy/ })).not.toBeInTheDocument();
  expect(screen.getByRole("heading", { name: /^By run group/ })).toBeInTheDocument();
});

it("shows a self-hosted trace model by its bare name in the Harbor metadata", () => {
  const original = vi.mocked(loadRunTraces).getMockImplementation()!;
  vi.mocked(loadRunTraces).mockImplementation(async (report) => report);
  onTestFinished(() => { vi.mocked(loadRunTraces).mockImplementation(original); });
  // self_hosted_canonical_model writes self-hosted/<server model id>.
  const run: ObservedRun = { id: "selfhosted", label: "Model A", date: "2026-10-11T12:00:00Z", report: { schema: 1, extractor_version: 1, scope: "test", executions: [
    { ...row("traced", 1), trace_metadata: { schema_version: "ATIF-v1.7", agent: "claude-code", version: "2", model: "self-hosted/unsloth/NVIDIA-Nemotron-3.5-GGUF" } },
  ] } };
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={[run]} baselineId="selfhosted" /></QueryClientProvider>);
  expect(screen.getByText("ATIF-v1.7 · claude-code@2 · NVIDIA-Nemotron-3.5-GGUF")).toBeInTheDocument();
});

it("does not count a partial cost subtotal as measured in the total-cost coverage", async () => {
  const original = vi.mocked(loadRunTraces).getMockImplementation()!;
  vi.mocked(loadRunTraces).mockImplementation(async (report) => report);
  onTestFinished(() => { vi.mocked(loadRunTraces).mockImplementation(original); });
  const run: ObservedRun = { id: "partialcost", label: "Model A", date: "2026-10-11T12:00:00Z", report: { schema: 1, extractor_version: 1, scope: "test", executions: [
    { ...row("partial-cost", 1), metrics: { cost_usd: { value: .2, source: "trajectory.steps", covered: 1, eligible: 3 } } },
  ] } };
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={[run]} baselineId="partialcost" /></QueryClientProvider>);
  await userEvent.setup().click(screen.getByRole("tab", { name: "Total cost" }));
  const cost = within(screen.getByRole("tablist", { name: "Cost per task" }).closest("section")!);
  expect(cost.getByText(/0\/1 measured/)).toBeInTheDocument();
  expect(cost.queryByText(/1\/1 measured/)).not.toBeInTheDocument();
});

it("shows a bare placeholder, not '— s', for an execution with no agent time", async () => {
  mount();
  await userEvent.setup().click(screen.getByRole("tab", { name: "Trial explorer" }));
  const cells = [...screen.getAllByRole("table")[0].querySelectorAll("td")].map((td) => td.textContent);
  expect(cells).not.toContain("— s");
  expect(cells.filter((text) => text === "—").length).toBeGreaterThan(0);
});

it("labels a partially timed multi-step trial with its step coverage instead of a bare total", async () => {
  const run: ObservedRun = { id: "partial", label: "Model A", date: "2026-10-11T12:00:00Z", report: { schema: 1, extractor_version: 1, scope: "test", executions: [
    { ...row("partial-trial", 1), metrics: { agent_execution_seconds: { value: 320, source: "result.step_results.agent_execution", covered: 1, eligible: 2 } } },
  ] } };
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={[run]} baselineId="partial" /></QueryClientProvider>);
  await userEvent.setup().click(screen.getByRole("tab", { name: "Trial explorer" }));
  const cells = [...screen.getAllByRole("table")[0].querySelectorAll("td")].map((td) => td.textContent);
  expect(cells).toContain("5:20 · 1/2 steps");
});

it("labels input as split-unknown, not as uncached, when cached tokens are not reported", () => {
  const measure = { source: "indexed", covered: 1, eligible: 1 };
  const run: ObservedRun = { id: "nocache", label: "Model A", date: "2026-10-11T12:00:00Z", report: { schema: 1, extractor_version: 1, scope: "test", executions: [
    { ...row("no-cache", 1), metrics: { input_tokens: { value: 1000, ...measure }, output_tokens: { value: 100, ...measure } } },
  ] } };
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={[run]} baselineId="nocache" /></QueryClientProvider>);
  const tokens = screen.getByRole("tablist", { name: "Tokens per task" }).closest("section")!;
  expect(within(tokens).getByLabelText("org/task Input (cache split not reported) 1,000")).toBeInTheDocument();
  expect(within(tokens).queryByLabelText(/Input \(not cached\)/)).not.toBeInTheDocument();
});

it("leaves review accuracy out of runs without an answer key", () => {
  mount();
  expect(screen.queryByRole("heading", { name: /^Review accuracy/ })).not.toBeInTheDocument();
  expect(screen.queryByRole("heading", { name: /^Known bugs found/ })).not.toBeInTheDocument();
});

it("reports cost, time and tokens per task and per run with Artificial Analysis-style tabs", async () => {
  const original = vi.mocked(loadRunTraces).getMockImplementation()!;
  vi.mocked(loadRunTraces).mockImplementation(async (report) => report);
  onTestFinished(() => { vi.mocked(loadRunTraces).mockImplementation(original); });
  const user = userEvent.setup();
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={[teamRun()]} baselineId="teamrun1" /></QueryClientProvider>);
  expect(screen.getByText("Cost per execution").closest("div")).toHaveTextContent("$0.4000");
  expect(screen.getByText("Agent time per execution").closest("div")).toHaveTextContent("10:00");
  const tokens = screen.getByRole("tablist", { name: "Tokens per task" }).closest("section")!;
  expect(within(tokens).getByLabelText("code-review-team/vo-t01 Cached input 800")).toBeInTheDocument();
  expect(within(tokens).getByLabelText("code-review-team/vo-t01 Input (not cached) 200")).toBeInTheDocument();
  await user.click(within(tokens).getByRole("tab", { name: "Cache hit rate" }));
  expect(within(tokens).getByRole("group", { name: "code-review-team/vo-t01 80% · 2/3 measured" })).toBeInTheDocument();
  await user.click(within(tokens).getByRole("tab", { name: "Input vs. output" }));
  expect(within(tokens).getByRole("img", { name: "Output tokens versus Input tokens" }).querySelectorAll("circle")).toHaveLength(2);
  const cost = screen.getByRole("tablist", { name: "Cost per task" }).closest("section")!;
  await user.click(within(cost).getByRole("tab", { name: "Total cost" }));
  expect(within(cost).getByRole("group", { name: "code-review-team/vo-t01 $0.8000 · 2/3 measured" })).toBeInTheDocument();
  await user.click(screen.getByRole("tab", { name: "Compare runs" }));
  const time = screen.getByRole("tablist", { name: "Time per run · configuration" }).closest("section")!;
  expect(within(time).getByRole("group", { name: /^m · codex@.*10:00 · 2\/3 measured$/ })).toBeInTheDocument();
});

/** Judge differences remain identifiable when choosing paired configurations. */
it("disambiguates matching model and harness labels in paired selectors", async () => {
  const user = userEvent.setup();
  const runs: ObservedRun[] = ["baseline", "candidate"].map((id) => ({ id, label: id, date: "2026-10-12T12:00:00Z", report: {
    schema: 1, extractor_version: 1, scope: "indexed", executions: ["judge-a", "judge-b"].map((judge) => ({ ...row(`${id}-${judge}`, .5), configuration: { judge } })),
  } }));
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={runs} baselineId="baseline" /></QueryClientProvider>);
  await user.click(screen.getByRole("tab", { name: "Compare runs" }));
  const select = screen.getByRole("combobox", { name: "Baseline configuration for candidate" });
  expect(within(select).getByRole("option", { name: /judge: judge-a/ })).toBeInTheDocument();
  expect(within(select).getByRole("option", { name: /judge: judge-b/ })).toBeInTheDocument();
});

/** Loading and failed trace reads must stay visible and recover through retry. */
it("reports indexed loading and retries failed trace reads", async () => {
  const report = { schema: 1 as const, extractor_version: 1 as const, scope: "test", executions: [row("retry", 1)] };
  const runs = [{ id: "retry-run", label: "Readable run", date: "2026-10-12T12:00:00Z", report, loading: true }];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Change indexed readiness without replacing the query cache under test. */
  const tree = (loading: boolean) => <QueryClientProvider client={client}><RunObservabilityDashboard runs={runs.map((run) => ({ ...run, loading }))} baselineId="retry-run" /></QueryClientProvider>;
  const view = render(tree(true));
  expect(screen.getByRole("status")).toHaveTextContent("Loading trace metrics");
  vi.mocked(loadRunTraces).mockResolvedValueOnce({ ...report, executions: [{ ...row("retry", 1), trace_error: "Trace read failed" }] });
  view.rerender(tree(false));
  expect(await screen.findByRole("alert")).toHaveTextContent("Some metrics could not be loaded. Available measurements remain visible.");
  const calls = vi.mocked(loadRunTraces).mock.calls.length;
  await userEvent.setup().click(screen.getByRole("button", { name: "Retry metrics" }));
  await waitFor(() => expect(loadRunTraces).toHaveBeenCalledTimes(calls + 1));
  client.clear();
});

/** Keyboard focus must identify the disclosure containing the complete configuration. */
it("associates full configuration labels with keyboard-focusable disclosures", async () => {
  const { ObservabilityLabel } = await import("./observability-label");
  render(<ObservabilityLabel label="Model · Harness version · high reasoning" />);
  await userEvent.setup().tab();
  const tooltip = screen.getByRole("tooltip");
  expect(document.activeElement).toHaveAttribute("aria-describedby", tooltip.id);
  expect(tooltip).toHaveTextContent("Model · Harness version · high reasoning");
  expect(tooltip).toHaveClass("group-focus-within:block");
});

/** Admission limits must explain unavailable charts while preserving raw evidence access. */
it("shows trace and run size refusals with access to raw evidence", async () => {
  const message = "Some traces are malformed or exceed chart limits. Raw evidence remains available.";
  const runMessage = "This run is too large for interactive charts. Raw trial evidence remains available.";
  const report = { schema: 1 as const, extractor_version: 1 as const, scope: "test", executions: [{ ...row("large", 1), trace_error: message }] };
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={[{ id: "large-run", label: "Readable run", date: "2026-10-12T12:00:00Z", report, error: runMessage }]} baselineId="large-run" /></QueryClientProvider>);
  expect(screen.getByRole("alert")).toHaveTextContent(message);
  expect(screen.getByRole("alert")).toHaveTextContent(runMessage);
});

/** The selected-run context supplies distinguishing settings to every run label. */
it("shows singleton-run quantization differences in the selector and resource charts", async () => {
  const runs: ObservedRun[] = ["q4", "q8"].map((model_quantization, index) => ({
    id: `configuration-${index}`, label: "same-model", date: "2026-10-12T12:00:00Z",
    report: { schema: 1, extractor_version: 1, scope: "test", executions: [{
      ...row(`quantized-${index}`, .5), configuration: { model_quantization },
    }] },
  }));
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={runs} baselineId={runs[0].id} /></QueryClientProvider>);
  const selector = screen.getByRole("combobox", { name: "Inspect run" });
  expect(within(selector).getByRole("option", { name: /model quantization: q4/ })).toBeInTheDocument();
  expect(within(selector).getByRole("option", { name: /model quantization: q8/ })).toBeInTheDocument();
  const user = userEvent.setup();
  await user.click(screen.getByRole("tab", { name: "Compare runs" }));
  const cost = within(screen.getByRole("tablist", { name: "Cost per run · configuration" }).closest("section")!);
  expect(await cost.findByRole("group", { name: /model quantization: q4/ })).toBeVisible();
  expect(cost.getByRole("group", { name: /model quantization: q8/ })).toBeVisible();
  await user.click(cost.getByRole("tab", { name: "Cost distribution" }));
  const distribution = within(cost.getByRole("group", { name: "Cost distribution" }));
  expect(distribution.getAllByText(/model quantization: q4/).length).toBeGreaterThan(0);
  expect(distribution.getAllByText(/model quantization: q8/).length).toBeGreaterThan(0);
});

/** Every isolated measurement stays visible even when no line segment can represent it. */
it.each([
  { name: "single turn", values: [100], isolated: [1] },
  { name: "gap-isolated zero", values: [10, 20, null, 0, null, 30, 40], isolated: [4] },
])("shows token markers for $name while retaining point details", async ({ values, isolated }) => {
  const original = vi.mocked(loadRunTraces).getMockImplementation()!;
  vi.mocked(loadRunTraces).mockImplementation(async (report) => report);
  onTestFinished(() => { vi.mocked(loadRunTraces).mockImplementation(original); });
  const runs: ObservedRun[] = [{
    id: "tokens", label: "Token model", date: "2026-10-12T12:00:00Z",
    report: { schema: 1, extractor_version: 1, scope: "test", executions: [{
      ...row("token-trial", 1), trace_status: "available",
      trace_steps: values.map((value, i) => ({ turn: i + 1, input_tokens: value, output_tokens: null, cached_tokens: null, cost_usd: null })),
    }] },
  }];
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={runs} baselineId="tokens" /></QueryClientProvider>);
  await userEvent.setup().click(screen.getByRole("tab", { name: "Compare runs" }));
  const chart = screen.getByRole("img", { name: "input_tokens by agent turn for selected runs" });
  const points = [...chart.querySelectorAll("circle")];
  expect(points).toHaveLength(values.filter((value) => value != null).length);
  for (const turn of isolated) {
    const point = within(chart).getByLabelText(new RegExp(`turn ${turn}: ${values[turn - 1]} tokens, 1 trials`));
    expect(point).toHaveClass("opacity-100");
    expect(point).not.toHaveClass("opacity-0");
    expect(point).toHaveAttribute("tabindex", "0");
    expect(point.querySelector("title")).toHaveTextContent(`Turn ${turn}: ${values[turn - 1]} tokens`);
    expect(point.querySelector("title")).toHaveTextContent("1 measured trials");
  }
  for (const point of points.filter((point) => !isolated.some((turn) => point.getAttribute("aria-label")?.includes(`turn ${turn}:`)))) {
    expect(point).toHaveClass("opacity-0", "hover:opacity-100", "focus:opacity-100");
  }
  expect(chart.querySelector("path")?.getAttribute("d")?.match(/M/g)).toHaveLength(values.length === 1 ? 1 : 3);
});

/** Verify partial token subtotals do not enter complete-execution outcome shares. */
it("uses complete token counts for outcome shares and labels means per execution", async () => {
  const original = vi.mocked(loadRunTraces).getMockImplementation()!;
  vi.mocked(loadRunTraces).mockImplementation(async (report) => report);
  onTestFinished(() => { vi.mocked(loadRunTraces).mockImplementation(original); });
  /** A token measurement whose completeness is independent of its numeric value. */
  const measure = (value: number, covered = 1, eligible = 1) => ({ value, covered, eligible, source: "step totals" });
  const run: ObservedRun = { id: "coverage", label: "Coverage", date: "2026-10-15T12:00:00Z", report: { schema: 1, extractor_version: 1, scope: "test", executions: [
    { ...row("complete", 1), metrics: { input_tokens: measure(90), output_tokens: measure(10) } },
    { ...row("partial", 0), metrics: { input_tokens: measure(900, 1, 2), output_tokens: measure(100) } },
    { ...row("failed", null, "failed"), metrics: { input_tokens: measure(10), output_tokens: measure(90) } },
  ] } };
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={[run]} baselineId={run.id} /></QueryClientProvider>);
  expect(screen.getByText("Tokens per execution")).toBeInTheDocument();
  await userEvent.setup().click(screen.getByRole("tab", { name: "Compare runs" }));
  const panel = screen.getByRole("heading", { name: /^Token spend versus evaluation outcome/ }).closest("section")!;
  expect(within(panel).getByText("0%")).toBeInTheDocument();
  expect(within(panel).getByText("50%")).toBeInTheDocument();
  expect(within(panel).getByText("2/3 attempts")).toBeInTheDocument();
});

/** Verify task-local criterion identities and signed score rendering. */
it("keeps task-local criterion IDs separate and plots negative recorded scores", () => {
  const run = teamRun();
  run.report.executions = [
    { ...row("a", -2), task_id: "task-a", task_name: "org/a", criteria: [{ dimension: "quality", criterion_id: "correct", name: "Correctness", score: -2 }] },
    { ...row("b", 1), task_id: "task-b", task_name: "org/b", criteria: [{ dimension: "quality", criterion_id: "correct", name: "Correctness", score: 1 }] },
  ];
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={[run]} baselineId={run.id} /></QueryClientProvider>);
  const negative = screen.getByRole("group", { name: "Correctness · quality / correct -2" });
  expect(screen.getByRole("group", { name: "Correctness · quality / correct 1" })).toBeInTheDocument();
  expect(negative).toHaveAttribute("title", "org/a: 1 recorded criterion scores across 1 executions");
  const fill = negative.querySelector('span[style*="background"]') as HTMLElement;
  expect(parseFloat(fill.style.width)).toBeGreaterThan(0);
});

/** Verify empty execution sets remain unknown instead of reporting zero coverage. */
it("does not turn absent execution coverage into zero percent", async () => {
  const run = teamRun();
  run.report.executions = [];
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={[run]} baselineId={run.id} /></QueryClientProvider>);
  await userEvent.setup().click(screen.getByText("Observability · telemetry coverage"));
  const panel = screen.getByRole("heading", { name: /^Telemetry coverage/ }).closest("details")!;
  expect(within(panel).getByText("No recorded observations for this chart.")).toBeInTheDocument();
  expect(within(panel).queryByRole("group", { name: /input tokens/ })).not.toBeInTheDocument();
  expect(screen.queryByRole("heading", { name: /^Criterion performance/ })).not.toBeInTheDocument();
});

/** The telemetry coverage chart sits on paper like every other Metrics chart. */
it("puts the telemetry coverage chart on paper", async () => {
  const run = teamRun();
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={[run]} baselineId={run.id} /></QueryClientProvider>);
  await userEvent.setup().click(screen.getByText("Observability · telemetry coverage"));
  expect(screen.getByRole("heading", { name: /^Telemetry coverage/ }).closest(".paper")).not.toBeNull();
});

/** Keep diagnostics available without competing with recorded evaluation results. */
it("puts telemetry completeness in a collapsed disclosure at the bottom", async () => {
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={[teamRun()]} baselineId="teamrun1" /></QueryClientProvider>);
  const summary = screen.getByText("Observability · telemetry coverage");
  const disclosure = summary.closest("details")!;
  expect(disclosure).not.toHaveAttribute("open");
  expect(disclosure.nextElementSibling).toHaveTextContent("Missing measurements stay unknown");
  expect(screen.getByRole("heading", { name: /^Telemetry coverage/ })).not.toBeVisible();
  await userEvent.setup().click(summary);
  expect(disclosure).toHaveAttribute("open");
  expect(within(disclosure).getByRole("group", { name: "input tokens 66.67% · 2/3 complete" })).toBeInTheDocument();
  expect(within(disclosure).getByText(/Coverage describes available evidence/)).toBeInTheDocument();
});

it("caps the criterion and tool panels' height and scrolls the rest, like the run tables", () => {
  mount([{ dimension: "recall", criterion_id: "one", name: "Bug", score: 1 }]);
  for (const name of [/^Criterion performance/, /^Tool activity/]) {
    const panel = screen.getByRole("heading", { name }).closest("section")!;
    expect(within(panel).getByTestId("panel-scroll")).toHaveClass("max-h-[min(26rem,55vh)]", "overflow-y-auto");
  }
});

it("labels model rows, which have no submission time, by name instead of an invalid date", async () => {
  const user = userEvent.setup();
  const runs: ObservedRun[] = [
    { id: "row:high", label: "gpt-6-luna · codex@0.162.1 · high", date: "", report: { schema: 1, extractor_version: 1, scope: "test", executions: [row("one", .2)] } },
    { id: "row:xhigh", label: "gpt-6-luna · codex@0.162.1 · xhigh", date: "", report: { schema: 1, extractor_version: 1, scope: "test", executions: [row("two", .3)] } },
  ];
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={runs} baselineId="row:high" /></QueryClientProvider>);
  await user.click(screen.getByRole("tab", { name: "Compare runs" }));
  expect(screen.getByRole("heading", { name: /^By run group/ })).toBeInTheDocument();
  expect(document.body.textContent).not.toMatch(/Invalid Date/);
});

it("shows each run group once per bar, baseline first, with no date ordering or token-history duplicates", async () => {
  const user = userEvent.setup();
  // benchmark-analyze.tsx model rows pool runs and carry date "".
  const runs: ObservedRun[] = [
    { id: "row:luna", label: "gpt-6-luna · codex@0.162.1 · xhigh", date: "", report: { schema: 1, extractor_version: 1, scope: "test", executions: [{ ...row("one", .2), model: "gpt-6-luna", metrics: { input_tokens: { value: 1200, source: "indexed", covered: 1, eligible: 1 } } }] } },
    { id: "row:haiku", label: "claude-haiku-5-5 · claude-code@2.1.0 · high", date: "", report: { schema: 1, extractor_version: 1, scope: "test", executions: [{ ...row("two", .3), harness: "claude-code", model: "claude-haiku-5-5" }] } },
  ];
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={runs} baselineId="row:haiku" /></QueryClientProvider>);
  await user.click(screen.getByRole("tab", { name: "Compare runs" }));
  const panel = screen.getByRole("heading", { name: /^By run group/ }).closest("section")!;
  expect(within(panel).queryByRole("img")).not.toBeInTheDocument();
  const bars = within(panel).getAllByRole("group").map((g) => g.getAttribute("aria-label"));
  expect(bars).toHaveLength(2);
  expect(bars[0]).toMatch(/^claude-haiku-5-5 · claude-code.* 0\.3 · 1\/1 scored$/);
  expect(bars[1]).toMatch(/^gpt-6-luna · codex.* 0\.2 · 1\/1 scored$/);
  expect(within(panel).getAllByText("gpt-6-luna")).toHaveLength(1);
  await user.selectOptions(within(panel).getByRole("combobox", { name: "Plot" }), "input_tokens");
  expect(within(panel).getByRole("group", { name: /gpt-6-luna.* 1,200 · 1\/1 complete$/ })).toBeInTheDocument();
  const empty = within(panel).getByRole("group", { name: /claude-haiku-5-5.* No data$/ });
  expect(empty.getAttribute("title")).toMatch(/^claude-haiku-5-5.*: no data$/);
  expect(screen.queryByRole("heading", { name: /history|^Mean reward by run/ })).not.toBeInTheDocument();
  expect(document.body.textContent).not.toMatch(/submission order|by run date/);
});

it("shows reliability across rounds with intervals, pass@k and failures by class, and Welch's change on paired runs", async () => {
  const user = userEvent.setup();
  /** One task's attempt in a recorded round, in the shape the run snapshot projects. */
  const attempt = (run: string, round: number, reward: number | null, extra: Partial<ExecutionMetrics> = {}): ExecutionMetrics => ({
    ...row(`${run}-${round}`, reward), lineage: { run_group_id: run, job_id: `${run}-${round}`, task_ordinal: 0, target_ordinal: 0, sample_ordinal: round, attempt_number: 0 }, ...extra });
  /** A version-1 metrics report holding these executions. */
  const report = (executions: ExecutionMetrics[]) => ({ schema: 1 as const, extractor_version: 1 as const, scope: "test", executions });
  const runs: ObservedRun[] = [
    { id: "baseline", label: "Model A", date: "2026-10-11T12:00:00Z", report: report([.5, .6, .55, .65, .6].map((r, i) => attempt("baseline", i, r))) },
    { id: "candidate", label: "Model B", date: "2026-10-12T12:00:00Z", report: report([
      ...[.7, .75, .8, .7, 1].map((r, i) => attempt("candidate", i, r)),
      attempt("candidate", 5, null, { outcome: "failed", detail: { failure_kind: "capacity_unavailable", failure_class: "system" } as ExecutionMetrics["detail"] }),
    ]) },
  ];
  render(<QueryClientProvider client={new QueryClient()}><RunObservabilityDashboard runs={runs} baselineId="baseline" /></QueryClientProvider>);
  await user.click(screen.getByRole("tab", { name: "Compare runs" }));
  const panel = screen.getByRole("heading", { name: /^Reliability across rounds/ }).closest("section")!;
  // Rows follow run order after the header: baseline, then candidate.
  const candidate = within(panel).getAllByRole("row")[2];
  const cells = within(candidate).getAllByRole("cell").map((c) => c.textContent);
  // Five counted rounds; the capacity failure is counted apart and left out of the rates.
  expect(cells[1]).toBe("5");
  expect(cells[2]).toMatch(/^0\.79 \(0\.\d+ to 0\.\d+\)$/);
  expect(cells[4]).toBe("1 · 0 (k=5)");
  expect(cells[5]).toBe("0 · 1");
  // Reruns judge a new agent output each time, so no output was judged twice.
  expect(cells[6]).toBe("needs repeat judgings");
  const paired = screen.getByRole("heading", { name: /→/ }).closest("section")!;
  expect(within(paired).getByText(/^Mean reward change: \+0\.21 \(95% CI .* to .*\) · beyond round-to-round noise$/)).toBeInTheDocument();
  // The field can be cleared and retyped; at 0.75 three candidate rounds pass and no baseline round does.
  await user.clear(within(panel).getByRole("spinbutton", { name: "Pass line" }));
  await user.type(within(panel).getByRole("spinbutton", { name: "Pass line" }), "0.75");
  expect(within(paired).getByText(/^Pass rate change \(pass line 0\.75\): \+0\.6 /)).toBeInTheDocument();
});
