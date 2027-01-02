import { afterEach, expect, it, vi } from "vitest";
import { buildExport, csvCell, EXECUTION_COLUMNS, EXPORT_COLUMN_VERSION } from "./analysis-export";
import { configurationKey, type ExecutionMetrics } from "./observability";
import { snapshotReport } from "./run-observability";
import { fetchRunObservability } from "./test-support/run-observability";

const GROUP = "99999999-9999-4999-8999-999999999999";
const TASK = "11111111-1111-4111-8111-111111111111";
const FAILED_TASK = "66666666-6666-4666-8666-666666666666";
const TRIAL = "22222222-2222-4222-8222-222222222222";
const JOB = "33333333-3333-4333-8333-333333333333";
const FAILED_JOB = "55555555-5555-4555-8555-555555555555";
/** The task read's `digest` (TaskRead: Harbor's content digest, what trials join on). */
const FAILED_TASK_DIGEST = `sha256:${"b".repeat(64)}`;

// Shapes follow recorded run-group, lineage, job and trial API responses; only the answer-key
// text and ids are replaced.
vi.mock("./run-groups-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("./run-groups-client")>(),
  fetchRunGroup: vi.fn(async () => ({ environment: "gcpbatch", targets: [{ harness: "codex", harnessVersion: "0.162.1", modelName: "openrouter/anthropic/claude-haiku-5.5",
    modelProvider: "openai", reasoningEffort: "provider_default", judge: { backend: "claude-code", model: "claude-haiku-5-5", effort: null }, credentialSource: "platform" }] })),
  fetchRunGroupLineage: vi.fn(async () => ({ nextCursor: null, items: [
    { jobId: FAILED_JOB, taskId: FAILED_TASK, taskOrdinal: 0, targetOrdinal: 0, sampleOrdinal: 0, attemptNumber: 0, failureReason: "placement_no_capacity", reasonCode: null },
    { jobId: JOB, taskId: TASK, taskOrdinal: 1, targetOrdinal: 0, sampleOrdinal: 0, attemptNumber: 0, failureReason: null, reasonCode: null },
  ] })),
}));
afterEach(() => vi.unstubAllGlobals());

const PRIVATE_TEXT = "Private answer-key text, with a comma and \"quotes\"\nand a second line";
/** The scored multi-step trial: reward keys, a step that errored, estimated-only cost and gateway counts, as recorded. */
const trial = {
  trial_id: TRIAL, job_id: JOB, task_id: TASK, task_name: "code-review-team/vo-t03", agent_name: "codex", agent_version: "0.162.1",
  model_name: "openrouter/anthropic/claude-haiku-5.5", model_provider: "openai", resolved_model_name: null, reasoning_effort: "provider_default",
  reported_agent_version: null, credential_source: "platform", judge: { backend: "claude-code", model: "claude-haiku-5-5", effort: null },
  exception_type: null, started_at: "2026-10-13T00:31:32.339162Z", finished_at: "2026-10-13T01:07:50.020406Z",
  n_input_tokens: 12720379, n_cache_tokens: 0, n_output_tokens: 263669, cost_usd: null, cost_measurement_source: null, reward: 0.2222,
  attempt_outcome: null, attempt_failure: null,
  retained_metrics: { total_trajectories: 8, observed_trajectories: 8, estimated_cost_usd: 1.4038724, estimated_trajectories: 6,
    pricing_basis: "Current advertised catalog API token rates from the OpenRouter catalog", known_cost_usd: null, cost_usd_covered_trajectories: 0 },
  rewards: [["findings", 2], ["format", 1], ["recall", 0.2222], ["reward", 0.2222], ["security/reward", 1], ["security/findings", 2], ["validator/recall", 0.2222]]
    .map(([dimension, value]) => ({ dimension, value, status: "scored", error: null })),
  criterion_results: [["vo-t03-k01", 0, 2], ["vo-t03-k02", 1, 2]].map(([criterion_id, score, weight]) => ({ dimension: "validator/recall", criterion_id, criterion_name: criterion_id,
    score, weight, passed: score === 1, raw: score ? "yes" : "no", reasoning: null, description: PRIVATE_TEXT, status: "scored", error: null, attempts: null, kind: "agent",
    judge_agent: "claude-code", judge_model: "claude-haiku-5-5" })),
  harbor_payload: {
    environment_setup: { started_at: "2026-10-13T00:31:32.400191Z", finished_at: "2026-10-13T00:32:49.366538Z" },
    agent_setup: { started_at: "2026-10-13T00:32:49.366599Z", finished_at: "2026-10-13T00:33:00.973322Z" },
    _ge_gateway_usage: { scope: "job", requests: 224, spend_usd: 0, failed_requests: 64 },
    step_results: [
      { step_name: "security", agent_result: { cost_usd: null, n_cache_tokens: 0, n_input_tokens: 7912347, n_output_tokens: 226231 },
        exception_info: { exception_type: "ApiRateLimitError" }, agent_execution: { started_at: "2026-10-13T00:33:01.077192Z", finished_at: "2026-10-13T00:54:50.666307Z" },
        verifier: { started_at: "2026-10-13T00:54:53.852622Z", finished_at: "2026-10-13T00:54:54.434851Z" }, verifier_result: { rewards: { reward: 1, findings: 2 } } },
      { step_name: "validator", agent_result: { cost_usd: null, n_cache_tokens: 0, n_input_tokens: null, n_output_tokens: null },
        exception_info: null, agent_execution: null, verifier: null, verifier_result: { rewards: { format: 1, recall: 0.2222, reward: 0.2222, findings: 2 } } },
    ],
  },
};

/** Serve the recorded job and trial shapes; the failed slot's job has no trial. */
function serve(override: Record<string, unknown> = {}) {
  vi.stubGlobal("fetch", vi.fn(async (path: string) => new Response(JSON.stringify(
    path.includes(`/jobs/${FAILED_JOB}`) ? { trial_ids: [], status: "failed", environment: "gcpbatch",
      started_at: "2026-10-13T00:30:00Z", finished_at: "2026-10-13T00:31:30Z",
      // The snapshot's job read classifies placement_no_capacity through the retry registry.
      failure_kind: "capacity_unavailable", failure_class: "system", graded_trial_of: null }
      : path.includes("/jobs/") ? { trial_ids: [TRIAL], status: "succeeded", environment: "gcpbatch" }
        : path.includes("/tasks/") ? { org: "code-review-team", name: "vo-t02", digest: FAILED_TASK_DIGEST } : { ...trial, ...override },
  ), { status: 200 })));
}

/** Parse RFC 4180 text into rows of cells. */
function parse(text: string): string[][] {
  const rows: string[][] = [[]];
  let cell = "", quoted = false;
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (quoted) { if (c === '"' && text[i + 1] === '"') { cell += '"'; i++; } else if (c === '"') quoted = false; else cell += c; }
    else if (c === '"') quoted = true;
    else if (c === ",") { rows.at(-1)!.push(cell); cell = ""; }
    else if (c === "\n") { rows.at(-1)!.push(cell); cell = ""; rows.push([]); }
    else cell += c;
  }
  rows.pop();
  return rows;
}

/** Fetch the fixture run and export it, returning each file as header-keyed records. */
async function exported(includeCriterionText = false, override: Record<string, unknown> = {}) {
  serve(override);
  const report = await fetchRunObservability(GROUP, new AbortController().signal);
  const files = buildExport([report], { exportedAt: "2026-10-14T12:00:00.000Z", runIds: [GROUP], filter: "haiku", includeCriterionText, passLine: 1 });
  /** The named CSV file's rows, keyed by its header. */
  const table = (name: string) => { const [head, ...rows] = parse(files.find((f) => f.name === name)!.content); return rows.map((r) => Object.fromEntries(head.map((h, i) => [h, r[i]]))); };
  return { report, files, executions: table("executions.csv"), steps: table("steps.csv"), criteria: table("criteria.csv"),
    tasks: table("summary_tasks.csv"), configurations: table("summary_configurations.csv"), comparisons: table("comparisons.csv"),
    manifest: JSON.parse(files.find((f) => f.name === "manifest.json")!.content) };
}

it("splits system failures from the agent's and marks originals, then summarizes without the system failure", async () => {
  const { executions, tasks, configurations, comparisons, manifest } = await exported();
  const [failed, scored] = executions;
  expect([failed.failure_kind, failed.failure_class, failed.grading_kind]).toEqual(["capacity_unavailable", "system", ""]);
  expect([scored.failure_kind, scored.failure_class, scored.grading_kind, scored.graded_trial_of]).toEqual(["", "", "original", ""]);
  // The capacity failure is counted but left out of the rates; the one scored run misses the pass line of 1.
  expect(tasks.map((t) => [t.task_id, t.runs, t.passes, t.system_failures, t.mean_reward])).toEqual([[FAILED_TASK, "0", "0", "1", ""], [TASK, "1", "0", "0", "0.2222"]]);
  expect(configurations).toHaveLength(1);
  expect(configurations[0]).toMatchObject({ runs: "1", rounds: "1", pass_rate_mean: "0", reward_mean: "0.2222", reward_round_mean: "0.2222", reward_round_ci_low: "", system_failures: "1", agent_failures: "0" });
  expect(comparisons).toEqual([]);
  expect(manifest.statistics.pass_line).toBe(1);
  expect(Object.keys(manifest.files)).toEqual(expect.arrayContaining(["summary_tasks.csv", "summary_configurations.csv", "comparisons.csv", "judge_consistency.csv"]));
});

it("leaves a grading failure out of the summary files and counts it in its own column", async () => {
  const { executions, tasks, configurations, manifest } = await exported(false, { attempt_outcome: "failed", failure_class: "grader", reward: null, criterion_results: [],
    rewards: [{ dimension: "reward", value: null, status: "errored", error: "agent_failed" }] });
  expect([executions[1].status, executions[1].failure_class]).toEqual(["failed", "grader"]);
  expect(tasks.map((t) => [t.task_id, t.runs, t.mean_reward, t.agent_failures, t.system_failures, t.grading_failures])).toEqual([[FAILED_TASK, "0", "", "0", "1", "0"], [TASK, "0", "", "0", "0", "1"]]);
  expect(configurations[0]).toMatchObject({ runs: "0", pass_rate_mean: "", reward_mean: "", agent_failures: "0", system_failures: "1", grading_failures: "1" });
  // `failure_class` no longer means the billing class, a regrade counts and the means cover every task, so a reader can tell the files apart.
  expect(manifest.column_version).toBe(4);
});

it("gives each mean over every task apart from the round figures, which stay empty when few tasks ran in every round", async () => {
  const { report } = await exported();
  const original = report.executions.find((e) => e.trial_id === TRIAL)!;
  /** A model's listed trial on a task; a trial set carries no lineage, so its start minute orders it. */
  const row = (model: string, task: string, minute: number, reward: number) => ({ ...original, execution_id: `${model}-${task}-${minute}`, trial_id: `${model}-${task}-${minute}`, task_id: task, reward, rewards: { reward }, model,
    requested: { ...original.requested, model }, lineage: undefined, started_at: `2026-10-13T00:0${minute}:00Z` });
  // On each side a ran twice while b and c ran once, so one task of three is in every round.
  const executions = [row("sonnet", "a", 0, 0), row("sonnet", "a", 1, 0), row("sonnet", "b", 0, 1), row("sonnet", "c", 0, 1),
    row("opus", "a", 0, 1), row("opus", "a", 1, 0), row("opus", "b", 0, 1), row("opus", "c", 0, 0.5)];
  const files = buildExport([{ ...report, executions }], { exportedAt: "2026-10-14T12:00:00.000Z", runIds: [GROUP], filter: "", includeCriterionText: false, passLine: 1 });
  /** The named CSV file's header and first row. */
  const first = (name: string) => { const [head, cells] = parse(files.find((f) => f.name === name)!.content); return head.map((h, i) => [h, cells[i]]); };
  /** Empty cells under these column names. */
  const empty = (...names: string[]) => names.map((name) => [name, ""]);
  expect(first("summary_configurations.csv").slice(1, 18)).toEqual([["tasks", "3"], ["scored_tasks", "3"], ["runs", "4"], ["rounds", "2"], ["round_tasks", "1"],
    ["pass_rate_mean", String(2 / 3)], ["reward_mean", String(2 / 3)],
    ...empty(...["pass_rate", "reward"].flatMap((figure) => ["mean", "sd", "se", "ci_low", "ci_high"].map((part) => `${figure}_round_${part}`)))]);
  expect(first("comparisons.csv").slice(2)).toEqual([["shared_tasks", "3"], ["round_tasks", "1"], ["pass_rate_delta", String((0.5 - 1) / 3)], ["reward_delta", "0"],
    ...empty(...["pass_rate", "reward"].flatMap((figure) => ["delta", "se", "df", "ci_low", "ci_high", "excludes_zero"].map((part) => `${figure}_round_${part}`)))]);
});

it("counts a run by its listed regrade in the task, configuration and comparison files", async () => {
  const { report } = await exported();
  const original = report.executions.find((e) => e.trial_id === TRIAL)!;
  /** A listed trial, as a board's trial set projects it: no lineage, and the trial's own id. */
  const row = (id: string, reward: number, detail: object = {}, model = original.model) => ({ ...original, execution_id: id, trial_id: id, reward, rewards: { reward }, model,
    requested: { ...original.requested, model }, lineage: undefined, detail: { ...original.detail!, ...detail } });
  // The board lists the regrade and not the original it replaced, beside another configuration's run.
  const executions = [row("regrade", 1, { graded_trial_of: TRIAL, grading_purpose: "replace" }), row("other", 0.5, {}, "gpt-5.4")];
  const files = buildExport([{ ...report, executions }], { exportedAt: "2026-10-14T12:00:00.000Z", runIds: [GROUP], filter: "", includeCriterionText: false, passLine: 1 });
  /** The named CSV file's rows, keyed by its header. */
  const table = (name: string) => { const [head, ...rows] = parse(files.find((f) => f.name === name)!.content); return rows.map((r) => Object.fromEntries(head.map((h, i) => [h, r[i]]))); };
  expect(table("executions.csv").map((r) => [r.trial_id, r.grading_kind, r.reward])).toEqual([["regrade", "regrade", "1"], ["other", "original", "0.5"]]);
  expect(table("summary_tasks.csv").map((r) => [r.runs, r.mean_reward, r.regrades])).toEqual([["1", "1", "1"], ["1", "0.5", "0"]]);
  expect(table("summary_configurations.csv").map((r) => [r.runs, r.reward_mean, r.regrades])).toEqual([["1", "1", "1"], ["1", "0.5", "0"]]);
  expect(table("comparisons.csv").map((r) => [r.shared_tasks, r.reward_delta])).toEqual([["1", "-0.5"]]);
});

it.each([
  ["the board's order", true, Math.SQRT1_2], ["its own start when the API sends no order", false, Math.SQRT1_2 / 3],
])("places a trial set's attempts in rounds by %s", async (_, ordered, spread) => {
  // Three tasks ran twice, 1 then 0. The first attempt of one is listed by a regrade and of another by a retry, both later than every second attempt.
  const attempts = [["a1", 1, "09"], ["a2", 0, "05"], ["b1", 1, "10"], ["b2", 0, "06"], ["c1", 1, "00"], ["c2", 0, "07"]] as const;
  /** A UUID ending in these two hex digits. */
  const uuid = (end: string) => `22222222-2222-4222-8222-2222222222${end}`;
  const snapshot = { group: null, lineage: [], projections: {}, tasks: {},
    jobs: Object.fromEntries(attempts.map(([id]) => [uuid(`${id[1]}${id[0]}`), { trial_ids: [uuid(id)], status: "succeeded", environment: "gcpbatch", ...(id === "a1" ? { graded_trial_of: TRIAL, grading_purpose: "replace" } : {}) }])),
    trials: Object.fromEntries(attempts.map(([id, reward, hour]) => [uuid(id), { ...trial, trial_id: uuid(id), job_id: uuid(`${id[1]}${id[0]}`), task_id: uuid(`${id[0]}0`), reward, started_at: `2026-10-13T${hour}:00:00Z`,
      rewards: [{ dimension: "reward", value: reward, status: "scored", error: null }], harbor_payload: {} }])),
    ...(ordered ? { sample_order: ["c1", "a1", "b1", "a2", "b2", "c2"].map(uuid) } : {}) };
  const files = buildExport([await snapshotReport(snapshot, GROUP, "round", new AbortController().signal)], { exportedAt: "2026-10-14T12:00:00.000Z", runIds: [], filter: "", includeCriterionText: false, passLine: 1 });
  const [head, ...rows] = parse(files.find((f) => f.name === "summary_configurations.csv")!.content);
  expect(rows).toHaveLength(1);
  const [runs, rounds, average, sd] = ["runs", "rounds", "reward_mean", "reward_round_sd"].map((name) => Number(rows[0][head.indexOf(name)]));
  expect([runs, rounds, average, sd]).toEqual([6, 2, 0.5, expect.closeTo(spread)]);
});

it("keeps the rounds of two board rows apart when they share a configuration", async () => {
  /** One row's answer: its two tasks ran twice at this reward, listed in this order; `row` keeps its ids its own. */
  const answer = (row: string, reward: number, order: string[]) => {
    /** A UUID of this row ending in these two hex digits. */
    const uuid = (end: string) => `22222222-2222-4222-8222-22222222${row}${end}`;
    return snapshotReport({ group: null, lineage: [], projections: {}, tasks: {}, jobs: {}, sample_order: order.map(uuid),
      trials: Object.fromEntries(order.map((id) => [uuid(id), { ...trial, trial_id: uuid(id), task_id: `22222222-2222-4222-8222-2222222222${id[0]}0`, reward,
        rewards: [{ dimension: "reward", value: reward, status: "scored", error: null }], harbor_payload: {} }])) }, `row:${row}`, "round", new AbortController().signal);
  };
  const reports = [await answer("01", 1, ["a1", "a2", "b1", "b2"]), await answer("02", 0, ["b1", "b2", "a1", "a2"])];
  const files = buildExport(reports, { exportedAt: "2026-10-14T12:00:00.000Z", runIds: [], filter: "", includeCriterionText: false, passLine: 1 });
  const [head, ...rows] = parse(files.find((f) => f.name === "summary_configurations.csv")!.content);
  expect(rows).toHaveLength(1);
  // Rounds that mixed the two rows would each average 0.5, a spread of 0.
  expect(["runs", "rounds", "reward_mean", "reward_round_sd"].map((name) => Number(rows[0][head.indexOf(name)]))).toEqual([8, 4, 0.5, expect.closeTo(Math.sqrt(1 / 3))]);
});

it("executions.csv has one row per execution, a failed launch slot included, with configuration cells from the requested target", async () => {
  const { executions, report } = await exported();
  expect(executions.map((r) => [r.job_id, r.status])).toEqual([[FAILED_JOB, "failed"], [JOB, "scored"]]);
  const [failed, scored] = executions;
  // A failed slot has no trial, so its task digest comes from the task read, like its name.
  expect(failed.task_digest).toBe(FAILED_TASK_DIGEST);
  // A job that started and failed before a trial keeps its own times (JobSubmissionRead).
  expect(failed).toMatchObject({ started_at: "2026-10-13T00:30:00.000Z", finished_at: "2026-10-13T00:31:30.000Z", wall_seconds: "90" });
  // Its auth route is the launch target's (run_groups sets it from the job's credential source).
  expect([failed.auth_route, scored.auth_route]).toEqual(["platform", "platform"]);
  expect(failed).toMatchObject({ trial_id: "", task_name: "code-review-team/vo-t02", failure_reason: "placement_no_capacity", harness: "codex", harness_version: "0.162.1",
    model: "openrouter/anthropic/claude-haiku-5.5", provider: "openai", reasoning_effort: "provider_default", judge_backend: "claude-code", judge_model: "claude-haiku-5-5", execution_lane: "gcpbatch", reward: "" });
  for (const column of ["harness", "harness_version", "model", "provider", "reasoning_effort", "judge_backend", "judge_model", "judge_effort", "execution_lane"]) expect(failed[column], column).toBe(scored[column]);
  expect(new Set(report.executions.map(configurationKey)).size).toBe(1);
  expect(scored).toMatchObject({ trial_id: TRIAL, reward: "0.2222", "reward.findings": "2", "reward.format": "1", "reward.recall": "0.2222", input_tokens: "12720379", cached_tokens: "0",
    output_tokens: "263669", auth_route: "platform", wall_seconds: "2177.681", setup_seconds: "76.966", agent_setup_seconds: "11.607", gateway_requests: "224", gateway_failed_requests: "64", step_count: "2" });
  expect(scored).not.toHaveProperty("reward.reward");
});

it("a requested target without a model leaves model empty; only a row with no target falls back to what was observed", () => {
  /** The executions.csv column named `name`. */
  const column = (name: string) => EXECUTION_COLUMNS.find((c) => c.name === name)!;
  /** A scored row whose agent reported codex on `observed`, with the given requested target. */
  const row = (requested?: Record<string, unknown>) => ({ execution_id: "e", trial_id: "t", task_id: "k", task_name: null, capability: null, harness: "codex",
    model: "observed", outcome: "scored", reward: 1, trace_status: "unavailable", configuration: {}, metrics: {}, tools: {}, findings: {}, requested }) as ExecutionMetrics;
  expect([column("harness").read(row({ harness: "codex" })), column("model").read(row({ harness: "codex" }))]).toEqual(["codex", null]);
  expect([column("harness").read(row()), column("model").read(row())]).toEqual(["codex", "observed"]);
});

it("a row with no requested target exports the settings its job and trial recorded", () => {
  /** The executions.csv column named `name`. */
  const column = (name: string) => EXECUTION_COLUMNS.find((c) => c.name === name)!;
  // A job spanning several targets has no requested target; its frozen job settings and the trial's own fields are on configuration.
  const row = { execution_id: "e", trial_id: "t", task_id: "k", task_name: null, capability: null, harness: "codex", model: "observed", outcome: "scored", reward: 1,
    trace_status: "unavailable", metrics: {}, tools: {}, findings: {}, criteria: [], configuration: { execution_lane: "gcpbatch", model_quantization: "Q4_K_M", reasoning_effort: "high",
      agent_version: "0.162.1", model_provider: "openai", judge: { backend: "claude-code", model: "claude-haiku-5-5", effort: null } } } as ExecutionMetrics;
  expect(["execution_lane", "model_quantization", "reasoning_effort", "harness_version", "provider", "judge_backend", "judge_model"].map((name) => column(name).read(row)))
    .toEqual(["gcpbatch", "Q4_K_M", "high", "0.162.1", "openai", "claude-code", "claude-haiku-5-5"]);
});

it("keeps a grading error's cause: on its criterion row, and as the execution's message", async () => {
  // The trial read returns status and error on each reward and criterion result (trialWireSchema).
  const rewards = [{ dimension: "recall", value: null, status: "errored", error: "judge timed out" }];
  const criterion_results = [{ dimension: "recall", criterion_id: "k1", criterion_name: "k1", score: null, weight: 1, passed: null, raw: null, reasoning: null,
    description: null, status: "errored", error: "judge timed out", attempts: 2, kind: "agent", judge_agent: "claude-code", judge_model: "claude-haiku-5-5" }];
  const { executions, criteria } = await exported(false, { rewards, criterion_results });
  expect(executions.find((r) => r.trial_id)!.error_message).toBe("recall: judge timed out");
  expect(criteria[0]).toMatchObject({ status: "errored", error: "judge timed out" });
});

it("a root criterion whose prefix names a step stays unassigned unless that step recorded its key", async () => {
  /** A scored criterion on dimension `dimension`. */
  const criterion = (dimension: string) => ({ dimension, criterion_id: dimension, criterion_name: dimension, score: 1, weight: 1, passed: true, raw: "yes", reasoning: null,
    description: null, status: "scored", error: null, attempts: null, kind: "agent", judge_agent: "claude-code", judge_model: "claude-haiku-5-5" });
  // Harbor keeps root dimensions verbatim (reward_details.merge_reward_detail_document); the fixture's security step recorded only reward and findings.
  const { criteria } = await exported(false, { criterion_results: [criterion("security/quality"), criterion("security/findings")] });
  expect(criteria.map((c) => [c.dimension, c.step])).toEqual([["security/quality", ""], ["security/findings", "security"]]);
  // An errored step criterion has no numeric key in the step's rewards (RewardKit drops it), so its prefix decides.
  const errored = { ...criterion("validator/coverage"), score: null, passed: null, status: "errored", error: "judge timed out" };
  expect((await exported(false, { criterion_results: [errored] })).criteria[0]).toMatchObject({ step: "validator", status: "errored" });
});

it("names the dimension the primary reward came from beside it", async () => {
  // The trial read sets reward_dimension when no literal `reward` dimension exists (trial_projection.pick_reward).
  const { executions } = await exported(false, { reward: 0.7, reward_dimension: "judge/quality" });
  const row = executions.find((r) => r.trial_id)!;
  expect([row.reward, row.reward_dimension]).toEqual(["0.7", "judge/quality"]);
  expect(Object.keys(row).indexOf("reward_dimension")).toBe(Object.keys(row).indexOf("reward") + 1);
});

it("round is one-based, as the run history shows it (sampleOrdinal + 1)", () => {
  const round = EXECUTION_COLUMNS.find((c) => c.name === "round")!;
  /** A scored row with the given lineage. */
  const row = (lineage?: Record<string, unknown>) => ({ execution_id: "e", trial_id: "t", task_id: "k", task_name: null, capability: null, harness: null, model: null,
    outcome: "scored", reward: 1, trace_status: "unavailable", metrics: {}, tools: {}, findings: {}, lineage }) as ExecutionMetrics;
  expect([round.read(row({ sample_ordinal: 0 })), round.read(row({ sample_ordinal: 2 })), round.read(row())]).toEqual([1, 3, null]);
});

it("a slash reward name is a step's only when it starts with a recorded step name", async () => {
  const rewards = [["reward", 0.2222], ["judge/quality", 0.7], ["security/reward", 1], ["validator/recall", 0.2222]]
    .map(([dimension, value]) => ({ dimension, value, status: "scored", error: null }));
  const { executions } = await exported(false, { rewards });
  const row = executions.find((r) => r.trial_id)!;
  expect(row["reward.judge/quality"]).toBe("0.7");
  expect(row).not.toHaveProperty("reward.security/reward");
});

it("a criterion's step is its dimension prefix only when that step was recorded", async () => {
  const { criteria } = await exported(false, { criterion_results: [["judge/quality", "q1"], ["validator/recall", "k1"]].map(([dimension, criterion_id]) => ({
    dimension, criterion_id, criterion_name: criterion_id, score: 1, weight: 1, passed: true, raw: "yes", reasoning: null, description: null, status: "scored",
    error: null, attempts: null, kind: "agent", judge_agent: "claude-code", judge_model: "claude-haiku-5-5" })) });
  expect(criteria.map((c) => [c.dimension, c.step])).toEqual([["judge/quality", ""], ["validator/recall", "validator"]]);
});

it("unknown measurements are empty cells, never 0, null or undefined", async () => {
  const { files, executions } = await exported(false, { n_cache_tokens: null, n_output_tokens: null, started_at: null, harbor_payload: null });
  expect(executions[1]).toMatchObject({ cost_usd: "", cached_tokens: "", output_tokens: "", started_at: "", agent_seconds: "", setup_seconds: "", gateway_requests: "", input_tokens: "12720379" });
  expect(files.filter((f) => f.name.endsWith(".csv")).map((f) => f.content).join("")).not.toMatch(/\bnull\b|\bundefined\b|NaN/);
  expect(EXECUTION_COLUMNS.map((c) => c.name)).toContain("cost_usd");
});

it("estimated cost has its own column with its basis and cost_usd stays empty", async () => {
  const { executions } = await exported();
  expect(executions[1]).toMatchObject({ cost_usd: "", cost_source: "", estimated_cost_usd: "1.4038724", estimate_coverage: "6/8",
    pricing_basis: "Current advertised catalog API token rates from the OpenRouter catalog" });
  const recorded = await exported(false, { cost_usd: 0.5, cost_measurement_source: "model_gateway_snapshot" });
  expect(recorded.executions[1]).toMatchObject({ cost_usd: "0.5", cost_source: "model_gateway_snapshot" });
});

it("steps.csv has one row per execution step with recorded tokens and no cost when none was recorded", async () => {
  const { steps } = await exported();
  expect(steps).toHaveLength(2);
  expect(steps[0]).toMatchObject({ job_id: JOB, step_name: "security", status: "errored", exception_type: "ApiRateLimitError", reward: "1", "reward.findings": "2", input_tokens: "7912347",
    cached_tokens: "0", output_tokens: "226231", cost_usd: "", agent_seconds: "1309.589", verifier_seconds: "0.582", turns: "", tool_calls: "" });
  expect(steps[1]).toMatchObject({ step_name: "validator", status: "scored", reward: "0.2222", input_tokens: "", agent_seconds: "", "reward.format": "1" });
});

it("a step with a recorded grading error is errored, even beside a scored dimension", async () => {
  // Ingest stores a step's reward-errors.json outcome as a `<step>/<dimension>` errored row (collect_reward_errors).
  const rewards = [...(["reward", "validator/reward", "validator/format"] as const).map((dimension) => ({ dimension, value: 1 as number | null, status: "scored", error: null as string | null })),
    { dimension: "validator/recall", value: null, status: "errored", error: "judge timed out" }];
  const { steps } = await exported(false, { rewards });
  expect(steps.find((s) => s.step_name === "validator")).toMatchObject({ status: "errored" });
});

it("verifier_seconds takes Harbor's whole-run interval first, and is empty when only some steps recorded one", async () => {
  // The fixture's validator step recorded no verifier interval, so the step sum is incomplete.
  const partial = await exported(false);
  expect(partial.executions.find((r) => r.trial_id)!.verifier_seconds).toBe("");
  const whole = await exported(false, { harbor_payload: { ...trial.harbor_payload,
    verifier: { started_at: "2026-10-13T00:54:53Z", finished_at: "2026-10-13T00:55:03Z" } } });
  expect(whole.executions.find((r) => r.trial_id)!.verifier_seconds).toBe("10");
});

it("a failed single-step trial's step row is errored and keeps its recorded exception", async () => {
  const { steps } = await exported(false, { harbor_payload: null, exception_type: "AgentTimeoutError" });
  expect(steps).toHaveLength(1);
  expect(steps[0]).toMatchObject({ step_name: "", status: "errored", exception_type: "AgentTimeoutError" });
});

it("a root reward whose prefix names a step stays the trial's unless that step recorded it", async () => {
  // Harbor keeps root dimensions verbatim and prefixes only a step's own (reward_dimensions.collect_reward_dimensions).
  const rewards = [["reward", 0.2222], ["security/quality", 0.7], ["security/reward", 1]]
    .map(([dimension, value]) => ({ dimension, value, status: "scored", error: null }));
  const { executions } = await exported(false, { rewards });
  const row = executions.find((r) => r.trial_id)!;
  // The fixture's security step recorded only reward and findings, so security/quality is a root dimension.
  expect(row["reward.security/quality"]).toBe("0.7");
  // An inherited object key is not a reward the step recorded.
  const own = await exported(false, { rewards: [{ dimension: "security/toString", value: 0.4, status: "scored", error: null }] });
  expect(own.executions.find((r) => r.trial_id)!["reward.security/toString"]).toBe("0.4");
  expect(row).not.toHaveProperty("reward.security/reward");
});

it("a trial without recorded steps exports as one unnamed step of its own totals", async () => {
  // A single-step trial's own dimensions, one with a slash that names no step.
  const rewards = [["findings", 2], ["format", 1], ["recall", 0.2222], ["reward", 0.2222], ["judge/quality", 0.7]]
    .map(([dimension, value]) => ({ dimension, value, status: "scored", error: null }));
  const { steps, executions } = await exported(false, { harbor_payload: null, rewards });
  expect(steps).toHaveLength(1);
  // Its one step carries the trial's own reward dimensions, as a multi-step row carries its step's.
  expect(steps[0]).toMatchObject({ step_name: "", status: "scored", reward: "0.2222", "reward.recall": "0.2222", "reward.findings": "2", "reward.format": "1",
    "reward.judge/quality": "0.7", input_tokens: "12720379" });
  expect(executions.find((r) => r.trial_id === steps[0].trial_id)!.step_count).toBe("1");
});

it("criteria.csv omits the answer-key text by default and adds it when asked", async () => {
  const without = await exported();
  expect(without.criteria).toHaveLength(2);
  expect(Object.keys(without.criteria[0])).not.toContain("criterion_text");
  expect(without.files.map((f) => f.content).join("")).not.toContain("Private answer-key");
  expect(without.criteria[1]).toMatchObject({ criterion_id: "vo-t03-k02", step: "validator", dimension: "validator/recall", weight: "2", value: "1", status: "scored", judge_agent: "claude-code", judge_model: "claude-haiku-5-5" });
  const withText = await exported(true);
  expect(withText.criteria[0].criterion_text).toBe(PRIVATE_TEXT);
});

it("another judge's grading is its own executions.csv row and feeds judge_means.csv, never the summaries", async () => {
  const { report, configurations } = await exported();
  const original = report.executions.find((e) => e.trial_id === TRIAL)!;
  // run-observability's projection of an additional job: its own trial, in the graded run's slot.
  const grading = { ...original, execution_id: "other-judge", trial_id: "other-judge", reward: 1,
    configuration: { ...original.configuration, judge: { backend: "codex", model: "gpt-5.4", effort: null } },
    detail: { ...original.detail!, graded_trial_of: TRIAL, grading_purpose: "additional" as const } };
  const files = buildExport([{ ...report, gradings: [grading] }], { exportedAt: "2026-10-14T12:00:00.000Z", runIds: [GROUP], filter: "", includeCriterionText: false, passLine: 1 });
  /** The named CSV file's rows, keyed by its header. */
  const table = (name: string, source = files) => { const [head, ...rows] = parse(source.find((f) => f.name === name)!.content); return rows.map((r) => Object.fromEntries(head.map((h, i) => [h, r[i]]))); };
  const rows = table("executions.csv");
  expect(rows.map((r) => [r.trial_id, r.grading_kind, r.grading_purpose, r.graded_trial_of])).toEqual([
    ["", "", "", ""], [TRIAL, "original", "", ""], ["other-judge", "regrade", "additional", TRIAL]]);
  // The grading's row names the judge that produced it, while the original keeps its own.
  expect(rows.slice(1).map((r) => [r.trial_id, r.judge_backend, r.judge_model])).toEqual([
    [TRIAL, rows[1].judge_backend, rows[1].judge_model], ["other-judge", "codex", "gpt-5.4"]]);
  expect(rows[1].judge_model).not.toBe("gpt-5.4");
  expect(table("summary_configurations.csv")).toEqual(configurations);
  expect(table("judge_means.csv").map((r) => [r.judge, r.gradings, r.mean_reward])).toEqual([["claude-code · claude-haiku-5-5", "1", "0.2222"], ["codex · gpt-5.4", "1", "1"]]);
  expect(table("judge_consistency.csv")[0]).toMatchObject({ examples: "1", judgings: "2", verdict_flip_rate: "1" });

  const matchingLabel = "claude-haiku-5-5 · task_default · medium";
  /** Create a grading fixture with the supplied recorded judge route. */
  const makeGrading = (id: string, backend: string) => ({ ...grading, execution_id: id, trial_id: id, configuration: { ...grading.configuration, judge: { backend, model: "task_default", effort: "medium" } } });
  const sameLabelFiles = buildExport([{ ...report, gradings: [
    makeGrading("byok-route", "openai/byok/anthropic/claude-haiku-5-5"), makeGrading("direct-route", "anthropic/claude-haiku-5-5"),
  ] }], { exportedAt: "2026-10-14T12:00:00.000Z", runIds: [GROUP], filter: "", includeCriterionText: false, passLine: 1 });
  expect(table("judge_means.csv", sameLabelFiles).filter((r) => r.judge === matchingLabel).map((r) => [r.judge_backend, r.judge_model, r.judge_effort, r.gradings, r.mean_reward])).toEqual([
    ["openai/byok/anthropic/claude-haiku-5-5", "task_default", "medium", "1", "1"],
    ["anthropic/claude-haiku-5-5", "task_default", "medium", "1", "1"],
  ]);
});

it("manifest.json lists the runs, filters, column version and per-file columns and row counts", async () => {
  const { manifest } = await exported(true);
  expect(manifest).toMatchObject({ column_version: EXPORT_COLUMN_VERSION, exported_at: "2026-10-14T12:00:00.000Z", run_group_ids: [GROUP], filters: { run_filter: "haiku", include_criterion_text: true } });
  expect(manifest.files["executions.csv"]).toMatchObject({ rows: 2 });
  expect(manifest.files["executions.csv"].columns).toEqual(expect.arrayContaining(["reward.findings", "estimated_cost_usd"]));
  expect(manifest.files["criteria.csv"].columns).toContain("criterion_text");
  expect(manifest.files["steps.csv"]).toMatchObject({ rows: 2 });
});

it("text cells a spreadsheet would run as formulas get a leading quote, numbers stay unchanged", () => {
  expect(csvCell('=HYPERLINK("http://x","go")')).toBe(`"'=HYPERLINK(""http://x"",""go"")"`);
  expect([csvCell("-cmd"), csvCell("+1"), csvCell("@SUM(A1)"), csvCell("\tx"), csvCell("\rx")]).toEqual(["'-cmd", "'+1", "'@SUM(A1)", "'\tx", "\"'\rx\""]);
  expect([csvCell(-0.09), csvCell("a-b"), csvCell("a,b")]).toEqual(["-0.09", "a-b", '"a,b"']);
});

it("leading spaces do not hide a formula from the guard; plain text with inner spaces is untouched", () => {
  expect(csvCell(" =1+1")).toBe("' =1+1");
  expect(csvCell("\n@SUM(A1)")).toBe(`"'\n@SUM(A1)"`);
  expect(csvCell("a = b")).toBe("a = b");
});

it("csv escaping keeps commas, quotes and newlines inside one cell", () => {
  expect(csvCell("a,b")).toBe('"a,b"');
  expect(csvCell('say "hi"')).toBe('"say ""hi"""');
  expect(csvCell("one\ntwo")).toBe('"one\ntwo"');
  expect([csvCell(null), csvCell(undefined), csvCell(Number.NaN), csvCell(0), csvCell(false)]).toEqual(["", "", "", "0", "false"]);
});

it("appends additive ATIF v2 analytics columns while keeping v1 rows empty and preserving indexed values", async () => {
  const V2_TRIAL = "77777777-7777-4777-8777-777777777777";
  const V2_JOB = "88888888-8888-4888-8888-888888888888";
  const snapshot = {
    group: null, lineage: [], tasks: {},
    jobs: {
      [JOB]: { status: "succeeded", trial_ids: [TRIAL], environment: "gcpbatch" },
      [V2_JOB]: { status: "succeeded", trial_ids: [V2_TRIAL], environment: "gcpbatch" },
    },
    trials: {
      [TRIAL]: trial,
      [V2_TRIAL]: {
        ...trial, trial_id: V2_TRIAL, job_id: V2_JOB,
        n_cache_write_tokens: 4200, n_reasoning_tokens: 950, ttft_p50_ms: 180.5, ttft_p90_ms: 610.25,
        harbor_payload: {
          ...trial.harbor_payload,
          step_results: [
            { ...trial.harbor_payload.step_results[0], agent_result: { ...trial.harbor_payload.step_results[0].agent_result, n_cache_write_tokens: 3000, n_reasoning_tokens: 700 } },
            trial.harbor_payload.step_results[1],
          ],
        },
      },
    },
    projections: {
      [V2_TRIAL]: {
        trace_status: "available",
        trace_metadata: { schema_version: "ATIF-v2.0", agent: "codex", version: "0.180.0", model: "gpt-6", document_type: "trajectories",
          repo: "standard-envs/demo", branch: "main", commit: "abc1234", sandbox_mode: "docker" },
        trace_steps: [{ turn: 1, input_tokens: 1000, output_tokens: 200, cached_tokens: 500, cost_usd: 0.02,
          cache_write_tokens: 400, reasoning_tokens: 150, ttft_ms: 180.5, duration_ms: 2100, tool_duration_ms: 450, tool_errors: 1, compaction: false, cost_source: "reported", model: "gpt-6", at: "2026-10-13T00:34:00Z" }],
        metrics: {
          steps: { value: 1, source: "primary ATIF trace", covered: 1, eligible: 1 },
          tool_calls: { value: 5, source: "primary ATIF trace", covered: 1, eligible: 1 },
          // Trace values must not overwrite covered indexed values.
          cache_write_tokens: { value: 9999, source: "ATIF step metrics extra", covered: 1, eligible: 1 },
          ttft_p50_ms: { value: 999, source: "the CLI's saved session", covered: 1, eligible: 1 },
          tool_errors: { value: 1, source: "ATIF v2 actions", covered: 5, eligible: 5 },
          tool_duration_ms: { value: 1250, source: "ATIF v2 actions", covered: 5, eligible: 5 },
          compaction_count: { value: 2, source: "ATIF v2 steps", covered: 1, eligible: 1 },
        },
        tools: { exec: 5 },
        action_counts: { shell: 3, file_edit: 2 },
        exit_codes: { "0": 2, "1": 1 },
      },
    },
  };
  const report = await snapshotReport(snapshot, GROUP, "round", new AbortController().signal);
  const files = buildExport([report], { exportedAt: "2026-10-14T12:00:00.000Z", runIds: [], filter: "", includeCriterionText: false, passLine: 1 });
  /** The named CSV file's rows, keyed by its header. */
  const table = (name: string) => { const [head, ...rows] = parse(files.find((f) => f.name === name)!.content); return { head, rows: rows.map((r) => Object.fromEntries(head.map((h, i) => [h, r[i]]))) }; };
  const exec = table("executions.csv");
  const stepTable = table("steps.csv");
  const v1 = exec.rows.find((r) => r.trial_id === TRIAL)!;
  const v2 = exec.rows.find((r) => r.trial_id === V2_TRIAL)!;
  const additive = ["cache_write_tokens", "reasoning_tokens", "ttft_p50_ms", "ttft_p90_ms", "tool_errors", "tool_error_rate",
    "tool_duration_ms", "compaction_count", "action_types", "action_counts", "exit_codes", "repo", "branch", "commit", "sandbox_mode"];
  expect(exec.head.slice(exec.head.indexOf("step_count") + 1, exec.head.indexOf("step_count") + 1 + additive.length)).toEqual(additive);
  for (const col of additive) expect(v1[col], `v1 ${col}`).toBe("");
  expect(v2).toMatchObject({
    cache_write_tokens: "4200", reasoning_tokens: "950", ttft_p50_ms: "180.5", ttft_p90_ms: "610.25",
    tool_errors: "1", tool_error_rate: "0.2", tool_duration_ms: "1250", compaction_count: "2",
    action_types: "file_edit,shell", action_counts: '{"file_edit":2,"shell":3}', exit_codes: '{"0":2,"1":1}',
    repo: "standard-envs/demo", branch: "main", commit: "abc1234", sandbox_mode: "docker",
  });
  expect(stepTable.rows.find((s) => s.trial_id === TRIAL && s.step_name === "security")).toMatchObject({ cache_write_tokens: "", reasoning_tokens: "" });
  expect(stepTable.rows.find((s) => s.trial_id === V2_TRIAL && s.step_name === "security")).toMatchObject({ cache_write_tokens: "3000", reasoning_tokens: "700" });
});

it("handles partial TTFT coverage, tool_error_rate parity, unavailable/empty maps, single-step tokens and CSV formula protection", async () => {
  const { report } = await exported();
  const base = report.executions.find((e) => e.trial_id === TRIAL)!;
  const makeRow = (id: string, overrides: Partial<ExecutionMetrics>): ExecutionMetrics => ({
    ...base, execution_id: id, trial_id: id, steps: undefined, detail: { ...base.detail! }, metrics: { ...base.metrics }, ...overrides,
  });
  const executions: ExecutionMetrics[] = [
    // Partial session TTFT (3/5 timed calls) still exports (metric_registry._ttft), explicit tool_error_rate wins, action_types fallback deduplicates & sorts.
    makeRow("partial-ttft", {
      trace_status: "available",
      metrics: {
        ...base.metrics,
        cache_write_tokens: { value: 100, source: "trace", covered: 1, eligible: 2 },
        reasoning_tokens: { value: 250, source: "indexed trial", covered: 1, eligible: 1 },
        ttft_p50_ms: { value: 240, source: "the CLI's saved session", covered: 3, eligible: 5 },
        ttft_p90_ms: { value: 510, source: "the CLI's saved session", covered: 3, eligible: 5 },
        tool_errors: { value: 2, source: "trace", covered: 4, eligible: 4 },
        tool_error_rate: { value: 0.25, source: "trace", covered: 4, eligible: 4 },
      },
      action_counts: {},
      action_types: ["web", "shell", "web", ""],
      exit_codes: {},
      detail: { ...base.detail!, branch: "-release", repo: "=SUM(A1)" },
    }),
    // Zero-covered tool_errors and partial tool_errors stay empty; zero errors over positive calls is "0"; unavailable trace hides maps.
    makeRow("zero-and-unavailable", {
      trace_status: "unavailable",
      metrics: {
        ...base.metrics,
        cache_write_tokens: { value: 0, source: "indexed trial", covered: 1, eligible: 1 },
        ttft_p50_ms: { value: 0, source: "the CLI's saved session", covered: 0, eligible: 2 },
        tool_errors: { value: 0, source: "trace", covered: 0, eligible: 0 },
      },
      action_counts: { shell: 3 },
      exit_codes: { "0": 3 },
    }),
    makeRow("zero-errors-nonzero-calls", {
      trace_status: "available",
      metrics: { ...base.metrics, tool_errors: { value: 0, source: "trace", covered: 4, eligible: 4 } },
      action_counts: { shell: 0, file_edit: 2 },
    }),
  ];
  const files = buildExport([{ ...report, executions }], { exportedAt: "2026-10-14T12:00:00.000Z", runIds: [GROUP], filter: "", includeCriterionText: false, passLine: 1 });
  const rawExec = files.find((f) => f.name === "executions.csv")!.content;
  const table = (name: string) => { const [head, ...rows] = parse(files.find((f) => f.name === name)!.content); return rows.map((r) => Object.fromEntries(head.map((h, i) => [h, r[i]]))); };
  const rows = table("executions.csv");
  const steps = table("steps.csv");
  expect(rows.find((r) => r.trial_id === "partial-ttft")).toMatchObject({
    cache_write_tokens: "", reasoning_tokens: "250", ttft_p50_ms: "240", ttft_p90_ms: "510",
    tool_errors: "2", tool_error_rate: "0.25", action_types: "shell,web", action_counts: "", exit_codes: "",
    branch: "'-release", repo: "'=SUM(A1)",
  });
  expect(rawExec).toContain("'=SUM(A1)");
  expect(rows.find((r) => r.trial_id === "zero-and-unavailable")).toMatchObject({
    cache_write_tokens: "0", ttft_p50_ms: "", tool_errors: "0", tool_error_rate: "", action_types: "", action_counts: "", exit_codes: "",
  });
  expect(rows.find((r) => r.trial_id === "zero-errors-nonzero-calls")).toMatchObject({
    tool_errors: "0", tool_error_rate: "0", action_types: "file_edit", action_counts: '{"file_edit":2,"shell":0}',
  });
  // Unnamed single-step fallback row carries complete cache_write_tokens and reasoning_tokens into steps.csv.
  expect(steps.find((s) => s.trial_id === "partial-ttft")).toMatchObject({ step_name: "", cache_write_tokens: "", reasoning_tokens: "250" });
  expect(steps.find((s) => s.trial_id === "zero-and-unavailable")).toMatchObject({ step_name: "", cache_write_tokens: "0", reasoning_tokens: "" });
});
