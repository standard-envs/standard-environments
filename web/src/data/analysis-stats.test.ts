import { describe, expect, it } from "vitest";
import { estimate, judgeMeans, judgeName, passAtK, passHatK, summarize, tCritical, welch } from "./analysis-stats";
import { metricsReportSchema, type ExecutionMetrics } from "./observability";

// Reference values from scipy 1.14.1 (stats.t.ppf, stats.ttest_ind(equal_var=False)).
describe("Student's t", () => {
  it.each([[1, 12.706205], [2, 4.302653], [4, 2.776445], [9, 2.262157], [30, 2.042272], [1000, 1.962339], [7.3, 2.345067]])(
    "matches the 95%% two-sided critical value at df %s", (df, expected) => {
      expect(tCritical(df)).toBeCloseTo(expected, 3);
    });

  it("gives a 95% interval over three rounds with t at df 2", () => {
    const result = estimate([0.8, 0.84, 0.88]);
    expect(result.mean).toBeCloseTo(0.84, 9);
    expect(result.low).toBeCloseTo(0.740634, 4);
    expect(result.high).toBeCloseTo(0.939366, 4);
    expect(estimate([0.5])).toMatchObject({ mean: 0.5, low: null, high: null });
  });

  it("matches scipy's Welch test on unequal variances", () => {
    const result = welch([0.5, 0.6, 0.55, 0.65, 0.6], [0.7, 0.75, 0.8, 0.7, 0.75]);
    expect(result.delta).toBeCloseTo(0.16, 9);
    expect(result.df).toBeCloseTo(7.33945, 3);
    expect(result.low).toBeCloseTo(0.085919, 3);
    expect(result.high).toBeCloseTo(0.234081, 3);
    expect(result.excludesZero).toBe(true);
  });
});

describe("pass@k and pass^k", () => {
  it.each([
    // n, c, k, pass@k, pass^k
    [5, 0, 5, 0, 0],
    [5, 2, 5, 1, 0],
    [5, 5, 5, 1, 1],
    [10, 3, 2, 1 - 21 / 45, 3 / 45],
    [5, 3, 1, 0.6, 0.6],
  ])("n=%s c=%s k=%s", (n, c, k, at, hat) => {
    expect(passAtK(n, c, k)).toBeCloseTo(at, 9);
    expect(passHatK(n, c, k)).toBeCloseTo(hat, 9);
  });
});

/** An execution in the shape the run snapshot projects: one requested target, a repeat ordinal and a recorded reward. */
function execution(model: string, task: string, round: number, reward: number | null, extra: { outcome?: string; failure_class?: "system" | "grader" | "agent" | null; graded_trial_of?: string } = {}): ExecutionMetrics {
  return metricsReportSchema.parse({ schema: 1, extractor_version: 1, scope: "test", executions: [{
    execution_id: `${model}-${task}-${round}-${extra.graded_trial_of ?? ""}`, trial_id: `${model}-${task}-${round}`, task_id: task, task_name: task,
    capability: null, harness: "codex", model, outcome: extra.outcome ?? (reward == null ? "ungraded" : "scored"), reward,
    requested: { harness: "codex", model }, lineage: { run_group_id: "g", job_id: `j-${model}-${task}-${round}`, task_ordinal: 0, target_ordinal: 0, sample_ordinal: round, attempt_number: 0 },
    rewards: reward == null ? {} : { reward, recall: reward }, started_at: `2026-10-22T00:0${round}:00Z`,
    detail: { credential_source: null, reported_agent: null, reported_agent_version: null, resolved_model: null, estimated_cost_usd: null, estimate_coverage: null, pricing_basis: null,
      setup_seconds: null, agent_setup_seconds: null, verifier_seconds: null, gateway_requests: null, gateway_failed_requests: null, failure_reason: null,
      failure_class: extra.failure_class ?? null, graded_trial_of: extra.graded_trial_of ?? null },
    trace_status: "unavailable", metrics: {}, tools: {}, findings: {},
  }] }).executions[0];
}

describe("summarize", () => {
  it("counts agent failures as misses and a regraded run by its regrade, and leaves system failures and ungraded runs out", () => {
    const rows = [
      { ...execution("luna", "t1", 0, 1, { graded_trial_of: "luna-t1-0" }), trial_id: "regrade" },
      execution("luna", "t1", 1, 0.5), execution("luna", "t1", 2, 1),
      execution("luna", "t2", 0, 0, { outcome: "failed", failure_class: "agent" }),
      execution("luna", "t2", 1, null, { outcome: "failed", failure_class: "system" }),
      execution("luna", "t2", 2, 1), execution("luna", "t2", 3, null),
    ];
    const { tasks, configurations } = summarize(rows);
    const t1 = tasks.find((t) => t.taskId === "t1")!, t2 = tasks.find((t) => t.taskId === "t2")!;
    expect([t1.runs, t1.passes, t1.regrades]).toEqual([3, 2, 1]);
    expect([t2.runs, t2.passes, t2.agentFailures, t2.systemFailures, t2.ungraded]).toEqual([2, 1, 1, 1, 1]);
    // One k per configuration: the fewest counted runs on any task.
    expect(t1.k).toBe(2);
    expect(t1.passHatK).toBeCloseTo(1 / 3, 9);
    expect(t2.passAtK).toBe(1);
    const [luna] = configurations;
    expect([luna.runs, luna.systemFailures, luna.agentFailures, luna.regrades]).toEqual([5, 1, 1, 1]);
    expect(luna.passAt1).toBeCloseTo((2 / 3 + 1 / 2) / 2, 9);
    // t2 has no counted attempt in round 1 (its system failure is left out), so per-round
    // figures use t1 alone: rounds 0, 1 and 2 pass, miss, pass.
    expect(luna.passRate.n).toBe(3);
    expect(luna.passRate.mean).toBeCloseTo(2 / 3, 9);
  });

  it("leaves a grading failure and a void attempt out of every figure and counts each", () => {
    const scored = [execution("luna", "t1", 0, 1), execution("luna", "t1", 1, 0.5)];
    const rows = [...scored, execution("luna", "t1", 2, null, { outcome: "failed", failure_class: "grader" }),
      execution("luna", "t1", 3, null, { outcome: "failed", failure_class: null })];
    const [task] = summarize(rows).tasks, [luna] = summarize(rows).configurations;
    expect([task.runs, task.meanReward, task.gradingFailures, task.ungraded, task.agentFailures, task.systemFailures]).toEqual([2, 0.75, 1, 1, 0, 0]);
    expect([luna.gradingFailures, luna.ungraded]).toEqual([1, 1]);
    const [alone] = summarize(scored).configurations;
    expect([luna.passRate, luna.reward, luna.passAtK, luna.passHatK]).toEqual([alone.passRate, alone.reward, alone.passAtK, alone.passHatK]);
  });

  it("counts a trial's pass verdict at the default line and its mean at a moved one", () => {
    // A grader whose `reward` is a mean and whose pass verdict is its own key (all_pass).
    const rows = [0, 1].map((round) => ({ ...execution("luna", "t1", round, 0.8), solved: true }));
    expect([summarize(rows).tasks[0].passes, summarize(rows, 0.9).tasks[0].passes]).toEqual([2, 0]);
  });

  it("treats each exported run group of one configuration as its own round", () => {
    // Three run groups of one attempt each: every attempt has repeat ordinal 0 in its own group.
    const rows = ["g1", "g2", "g3"].flatMap((group, at) => ["t1", "t2"].map((task) => {
      const e = execution("luna", task, 0, [1, 0.5, 1][at]);
      return { ...e, execution_id: `${group}-${task}`, lineage: { ...e.lineage!, run_group_id: group } };
    }));
    const [luna] = summarize(rows).configurations;
    expect(luna.passRate.n).toBe(3);
    expect(luna.reward.mean).toBeCloseTo((1 + 0.5 + 1) / 3, 9);
    expect(luna.reward.low).not.toBeNull();
  });

  it("averages each round over the tasks counted in every round, so a dropped hard task cannot lift a round", () => {
    const rows = [
      execution("luna", "easy", 0, 1), execution("luna", "easy", 1, 1), execution("luna", "easy", 2, 1),
      execution("luna", "hard", 0, 0), execution("luna", "hard", 2, 0),
      execution("luna", "hard", 1, null, { outcome: "failed", failure_class: "system" }),
    ];
    const [luna] = summarize(rows).configurations;
    // Before: round 1 held only the easy task and read 1.0 against 0.5 elsewhere, an interval made of task mix.
    expect(luna.passRate.n).toBe(3);
    expect(luna.passRate.sd).toBe(0);
  });

  it.each(["system", "grader", null] as const)("keeps an attempt's place when an earlier %s failure of its task is left out and no ordinal was recorded", (failure_class) => {
    /** An attempt with no recorded repeat ordinal, started at this minute. */
    const unordered = (task: string, minute: number, reward: number | null, extra = {}) => {
      const e = execution("luna", task, minute, reward, extra);
      return { ...e, lineage: { ...e.lineage!, sample_ordinal: null } };
    };
    const rows = [
      unordered("a", 0, 1), unordered("a", 1, 0),
      unordered("b", 0, null, { outcome: "failed", failure_class }), unordered("b", 1, 1), unordered("b", 2, 0),
    ];
    // b's later attempts stay in rounds 1 and 2 rather than sliding into a's rounds 0 and 1, so no
    // task is counted in every round and there is no per-round figure to pair up.
    const [luna] = summarize(rows).configurations;
    expect(luna.passRate.n).toBe(0);
  });

  it("gives a replacement its replaced attempt's place when no ordinal was recorded", () => {
    /** An attempt with no recorded repeat ordinal, started at this minute. */
    const unordered = (task: string, minute: number, reward: number | null, current = true) => {
      const e = execution("luna", task, minute, reward);
      return { ...e, lineage: { ...e.lineage!, sample_ordinal: null, is_current: current } };
    };
    // a's first job (minutes 0-1) was retried; its replacement (minutes 2-3) holds rounds 0 and 1.
    const rows = [unordered("a", 0, 0, false), unordered("a", 1, 0, false), unordered("a", 2, 1), unordered("a", 3, 0),
      unordered("b", 0, 1), unordered("b", 1, 1)];
    const [luna] = summarize(rows).configurations;
    expect(luna.passRate.n).toBe(2);
    expect(luna.passRate.mean).toBeCloseTo((1 + 0.5) / 2, 9);
  });

  it("counts only the tasks the comparison used", () => {
    // a is complete in both rounds on both sides; b ran only in round 0 on each side.
    const rows = ["luna", "sol"].flatMap((m) => [execution(m, "a", 0, 1), execution(m, "a", 1, 0), execution(m, "b", 0, 1)]);
    const [comparison] = summarize(rows).comparisons;
    expect(comparison.sharedTasks).toBe(1);
  });

  it("compares both configurations on one task set complete in every round on both sides", () => {
    // Baseline has easy in every round and hard only in round 0; candidate the reverse.
    const rows = [
      ...[0, 1, 2].map((r) => execution("luna", "easy", r, 1)), execution("luna", "hard", 0, 0),
      ...[0, 1, 2].map((r) => execution("sol", "hard", r, 0)), execution("sol", "easy", 0, 1),
    ];
    // No task is complete on both sides, so there is no comparison rather than easy against hard.
    expect(summarize(rows).comparisons).toEqual([]);
  });

  it("counts a retried slot once, by its current attempt", () => {
    // Production shape: an operator retry of runner_image_preparation_failed, which the payer rule
    // calls the agent's; the failed attempt is no longer current in the run group's lineage.
    const failed = execution("luna", "t1", 0, null, { outcome: "failed", failure_class: "agent" });
    const retry = execution("luna", "t1", 0, 1);
    const rows = [{ ...failed, execution_id: "first", lineage: { ...failed.lineage!, is_current: false } },
      { ...retry, execution_id: "retry", lineage: { ...retry.lineage!, attempt_number: 1, is_current: true } }];
    const { tasks, configurations } = summarize(rows);
    expect([tasks[0].runs, tasks[0].passes, tasks[0].agentFailures, tasks[0].retried]).toEqual([1, 1, 0, 1]);
    expect(configurations[0].passRate.mean).toBe(1);
  });

  it("keeps run groups apart when a job's trials carry no repeat ordinal", () => {
    // Production shape: one job runs all of a task's samples, so its slots disagree and the ordinal is null.
    const rows = ["g1", "g2"].flatMap((group) => [0, 1].map((order) => {
      const e = execution("luna", "t1", order, 1);
      return { ...e, execution_id: `${group}-${order}`, trial_id: `${group}-${order}`, lineage: { ...e.lineage!, run_group_id: group, sample_ordinal: null } };
    }));
    expect(summarize(rows).configurations[0].passRate.n).toBe(4);
  });

  it("measures judge consistency over repeat judgings of the same agent output", () => {
    /** A judging of trial `root` with this reward and one binary answer-key criterion score. */
    const judging = (root: string, at: number, reward: number, criterion: number) => {
      const e = execution("luna", root, 0, reward, at ? { graded_trial_of: root } : {});
      return { ...e, execution_id: `${root}-${at}`, trial_id: at ? `${root}-regrade-${at}` : root,
        criterion_results: [{ dimension: "recall", criterion_id: "bug-1", weight: 1, score: criterion, status: "scored",
          kind: null, judge_agent: null, judge_model: null, attempts: null, description: null }] };
    };
    const rows = [
      // Five judgings, 3 pass and 2 fail: one flip, pairwise disagreement 2·3·2/(5·4) = 0.6.
      ...[1, 1, 1, 0.5, 0.5].map((r, at) => judging("flips", at, r, r === 1 ? 1 : 0)),
      // Five judgings that agree: no flip, disagreement 0, delta 0.
      ...[0, 1, 2, 3, 4].map((at) => judging("steady", at, 1, 1)),
      judging("once", 0, 1, 1),  // judged once: not an example
    ];
    const [luna] = summarize(rows).judge;
    expect([luna.examples, luna.judgings]).toEqual([2, 10]);
    expect(luna.flipRate).toBe(0.5);
    expect(luna.pairwiseDisagreement).toBeCloseTo((0.6 + 0) / 2, 9);
    // Mean |difference| over the 10 pairs of the first output: 6 pairs differ by 0.5.
    expect(luna.pairwiseDelta).toBeCloseTo((6 * 0.5 / 10 + 0) / 2, 9);
    expect([luna.criteria, luna.criterionFlipRate]).toEqual([2, 0.5]);
    expect(luna.criterionPairwiseDisagreement).toBeCloseTo(0.3, 9);
  });

  it("compares configurations by Welch's t over rounds on the tasks both ran", () => {
    const rows = [0, 1, 2, 3, 4].flatMap((round) => [
      execution("luna", "t1", round, [0.5, 0.6, 0.55, 0.65, 0.6][round]), execution("sol", "t1", round, [0.7, 0.75, 0.8, 0.7, 0.75][round]),
      execution("sol", "only-sol", round, 1),
    ]);
    const { comparisons } = summarize(rows, 1, new Map());
    expect(comparisons).toHaveLength(1);
    expect(comparisons[0].sharedTasks).toBe(1);
    expect(comparisons[0].reward.delta).toBeCloseTo(0.16, 9);
    expect(comparisons[0].reward.low).toBeCloseTo(0.085919, 3);
    expect(comparisons[0].passRate.delta).toBe(0);
  });
});

describe("regrades on a board's list", () => {
  /** A listed attempt: a trial set carries no lineage, so its start minute orders it. */
  const listed = (model: string, task: string, minute: number, reward: number | null, extra: Parameters<typeof execution>[4] = {}): ExecutionMetrics =>
    ({ ...execution(model, task, minute, reward, extra), lineage: undefined });
  /** A listed regrade of trial `of`: its own trial, started at this minute; with no reward, a failed one of this class. */
  const regrade = (of: string, minute: number, reward: number | null, failure_class: "grader" | null = "grader"): ExecutionMetrics => ({
    ...listed("luna", of.split("-")[1], minute, reward, { graded_trial_of: of, ...(reward == null ? { outcome: "failed", failure_class } : {}) }), trial_id: `${of}-regrade-${minute}` });

  it("counts a regraded run by its regrade in the task, configuration and comparison rows", () => {
    // The board lists the regrade in place of the original, luna-t1-0.
    const rows = [regrade("luna-t1-0", 3, 1), listed("luna", "t1", 4, 0.5), listed("sol", "t1", 0, 0.5), listed("sol", "t1", 1, 0.5)];
    const { tasks: [task], configurations: [luna], comparisons: [comparison] } = summarize(rows);
    expect([task.runs, task.passes, task.meanReward, task.rewardMeans.recall, task.regrades]).toEqual([2, 1, 0.75, 0.75, 1]);
    expect([luna.runs, luna.reward.mean, luna.reward.n, luna.regrades]).toEqual([2, 0.75, 2, 1]);
    expect([comparison.sharedTasks, comparison.reward.delta]).toEqual([1, -0.25]);
  });

  it("counts a failed and a void regrade beside their failed original, each in its own column", () => {
    const rows = [listed("luna", "t1", 0, null, { outcome: "failed", failure_class: "grader" }), regrade("luna-t1-0", 1, null), regrade("luna-t1-0", 2, null, null)];
    const [task] = summarize(rows).tasks;
    expect([task.runs, task.meanReward, task.gradingFailures, task.ungraded, task.agentFailures, task.regrades]).toEqual([0, null, 2, 1, 0, 2]);
  });

  it("counts a run once when a later regrade of it failed", () => {
    const [task] = summarize([regrade("luna-t1-0", 3, 1), regrade("luna-t1-0", 4, null)]).tasks;
    expect([task.runs, task.meanReward, task.gradingFailures, task.regrades]).toEqual([1, 1, 1, 2]);
  });

  it("leaves out an attempt a retry replaced and counts the retry by its regrade", () => {
    // The board names the replaced attempt, luna-t1-0, beside the regrade that stands for its retry, luna-t1-1.
    const replaced = { ...listed("luna", "t1", 0, 0), lineage: { run_group_id: "", job_id: "", is_current: false } };
    const [task] = summarize([replaced, regrade("luna-t1-1", 3, 1)]).tasks;
    expect([task.runs, task.meanReward, task.retried, task.regrades]).toEqual([1, 1, 1, 1]);
  });

  it.each([
    ["its original", listed("luna", "a", 0, 1)], ["an earlier regrade", regrade("luna-a-0", 0, 1)],
  ])("gives a failed regrade beside %s no round of its own, so later attempts keep theirs", (_, first) => {
    const rows = [first, regrade("luna-a-0", 1, null), listed("luna", "a", 2, 0), listed("luna", "b", 0, 1), listed("luna", "b", 1, 1)];
    // Both tasks hold rounds 0 and 1; a round for the failed regrade would leave a with rounds 0 and 2.
    const [luna] = summarize(rows).configurations;
    expect([luna.passRate.n, luna.passRate.mean]).toEqual([2, 0.75]);
  });

  /** The row at this place in the board's order, or at none. */
  const placed = (e: ExecutionMetrics, sample_place?: number): ExecutionMetrics => ({ ...e, detail: { ...e.detail!, sample_place } });

  it("keeps a regraded run in its own round by the board's order", () => {
    // Both tasks ran twice, 1 then 0; the regrade of a's first attempt started after a's second.
    const [luna] = summarize([placed(regrade("luna-a-0", 9, 1), 0), placed(listed("luna", "a", 5, 0), 2), placed(listed("luna", "b", 0, 1), 1), placed(listed("luna", "b", 6, 0), 3)]).configurations;
    expect([luna.reward.n, luna.reward.mean, luna.reward.sd]).toEqual([2, 0.5, expect.closeTo(Math.SQRT1_2)]);
  });

  it("puts an attempt the board's order leaves out after the task's others, however the rows arrive", () => {
    // a's first attempt has no place, so a reads 0 then 1 against b's 1 then 0: both rounds average 0.5.
    const rows = [listed("luna", "a", 0, 1), placed(listed("luna", "a", 5, 0), 0), placed(listed("luna", "b", 0, 1), 1), placed(listed("luna", "b", 6, 0), 2)];
    for (const listing of [rows, [...rows].reverse()]) expect(summarize(listing).configurations[0].reward.sd).toBeCloseTo(0);
  });

  it("keeps two board rows of one configuration in rounds of their own, however the rows arrive", () => {
    // Each row ran both tasks twice, all 1 or all 0. A place counts within its own row, so sorting all by place reads a as 1, 1, 0, 0 and b as 0, 0, 1, 1.
    /** The attempt as read with this board row. */
    const of = (sample_list: string, e: ExecutionMetrics): ExecutionMetrics => ({ ...e, detail: { ...e.detail!, sample_list } });
    const rows = [
      ...[listed("luna", "a", 0, 1), listed("luna", "a", 1, 1), listed("luna", "b", 2, 1), listed("luna", "b", 3, 1)].map((e, place) => of("row:1", placed(e, place))),
      ...[listed("luna", "b", 4, 0), listed("luna", "b", 5, 0), listed("luna", "a", 6, 0), listed("luna", "a", 7, 0)].map((e, place) => of("row:2", placed(e, place)))];
    for (const listing of [rows, [...rows].reverse()]) {
      const { reward } = summarize(listing).configurations[0];
      expect([reward.n, reward.mean, reward.sd]).toEqual([4, 0.5, expect.closeTo(Math.sqrt(1 / 3))]);
    }
  });
});

describe("other judges", () => {
  const JUDGES = { codex: { backend: "codex", model: "gpt-5.4", effort: null }, claude: { backend: "claude", model: "sonnet", effort: null }, agy: { backend: "agy", model: "gemini", effort: null } };
  /** A run of `model` (agent provider `provider`) graded by its launch judge, as the run-group snapshot projects it. */
  const run = (model: string, provider: string, task: string, reward: number) => {
    const e = execution(model, task, 0, reward);
    return { ...e, requested: { ...e.requested, provider }, configuration: { judge: JUDGES.codex, model_provider: provider } };
  };
  /** Another judge's grading of `of`: its own trial, in the graded run's slot, marked additional. */
  const grading = (of: ExecutionMetrics, judge: keyof typeof JUDGES, reward: number): ExecutionMetrics => ({
    ...of, execution_id: `${of.trial_id}-${judge}`, trial_id: `${of.trial_id}-${judge}`, reward, configuration: { ...of.configuration, judge: JUDGES[judge] },
    detail: { ...of.detail!, graded_trial_of: of.trial_id, grading_purpose: "additional" } });
  const runs = [run("luna", "openai", "t1", 1), run("luna", "openai", "t2", 0.5), run("opus", "anthropic", "t1", 0.5), run("opus", "anthropic", "t2", 0.5)];
  const gradings = [
    grading(runs[0], "claude", 0.5), grading(runs[1], "claude", 0.5), grading(runs[2], "claude", 1), grading(runs[3], "claude", 1),
    grading(runs[0], "agy", 0.5), grading(runs[2], "agy", 0.5),
  ];

  it("leaves every rate and count as the launch judge scored it", () => {
    const alone = summarize(runs), judged = summarize(runs, 1, new Map(), gradings);
    expect(judged.configurations).toEqual(alone.configurations);
    expect(judged.tasks).toEqual(alone.tasks);
    expect(judged.comparisons).toEqual(alone.comparisons);
  });

  it("counts another judge's grading as a repeat judging of the same output", () => {
    const [luna, opus] = summarize(runs, 1, new Map(), gradings).judge;
    expect([luna.examples, luna.judgings, luna.flipRate]).toEqual([2, 5, 0.5]);
    expect([opus.examples, opus.judgings, opus.flipRate]).toEqual([2, 5, 1]);
  });

  it("gives each configuration's mean under each judge that graded it", () => {
    const means = judgeMeans(runs, gradings).map((m) => [m.configuration.includes("luna") ? "luna" : "opus", m.judge, m.gradings, m.meanReward]);
    expect(means).toEqual([
      ["luna", "codex · gpt-5.4", 2, 0.75], ["opus", "codex · gpt-5.4", 2, 0.5],
      ["luna", "claude · sonnet", 2, 0.5], ["opus", "claude · sonnet", 2, 1],
      ["luna", "agy · gemini", 1, 0.5], ["opus", "agy · gemini", 1, 0.5],
    ]);
  });

  it("keeps two efforts of one judge model apart, named as the trial page names them", () => {
    const high = { ...grading(runs[0], "claude", 1), configuration: { ...runs[0].configuration, judge: { ...JUDGES.claude, effort: "high" } } };
    const judges = judgeMeans([runs[0]], [grading(runs[0], "claude", 0.5), high]).map((m) => m.judge);
    expect(judges).toEqual(["codex · gpt-5.4", "claude · sonnet", "claude · sonnet · high"]);
    expect(judgeName(undefined)).toBe("task default judge");
  });

  it("hides a BYOK route prefix from recorded judge labels", () => {
    expect(judgeName({
      backend: "openai/byok/anthropic/claude-haiku-5-5",
      model: "task_default",
      effort: "medium",
    })).toBe("claude-haiku-5-5 · task_default · medium");
  });

  it("keeps distinct recorded judge routes separate when their display labels match", () => {
    const byok = {
      ...runs[0],
      configuration: {
        ...runs[0].configuration,
        judge: {
          backend: "openai/byok/anthropic/claude-haiku-5-5",
          model: "task_default",
          effort: "medium",
        },
      },
    };
    const direct = {
      ...byok,
      execution_id: "direct-judge",
      trial_id: "direct-judge",
      configuration: {
        ...byok.configuration,
        judge: {
          backend: "anthropic/claude-haiku-5-5",
          model: "task_default",
          effort: "medium",
        },
      },
    };
    expect(judgeMeans([byok, direct]).map(({ judge, gradings }) => [judge, gradings])).toEqual([
      ["claude-haiku-5-5 · task_default · medium", 1],
      ["claude-haiku-5-5 · task_default · medium", 1],
    ]);
  });

  it("keeps the launch judge's grade of an output an operator Regrade re-judged", () => {
    // The Regrade took the slot (the original is no longer current) but judged the same output.
    const original = { ...runs[0], lineage: { ...runs[0].lineage!, is_current: false } };
    const regrade = { ...grading(runs[0], "claude", 0), lineage: { ...runs[0].lineage!, is_current: true },
      detail: { ...runs[0].detail!, graded_trial_of: runs[0].trial_id, grading_purpose: "replace" as const } };
    expect(judgeMeans([original, regrade]).map((m) => [m.judge, m.meanReward])).toEqual([["codex · gpt-5.4", 1], ["claude · sonnet", 0]]);
  });

});
