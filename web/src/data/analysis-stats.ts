import { configurationKey, type ExecutionMetrics } from "./observability";
import { passes as verdict } from "./runs-client";
import { coversHalf } from "@/components/analyze-board/board-model";
import { effortLabel } from "@/lib/effort-label";
import { displayModelName } from "@/lib/self-hosted";

/** The default pass line: full marks, or the task's recorded pass verdict (`passed`); partial credit
 *  still counts in the mean reward. */
export const DEFAULT_PASS_LINE = 1;

/** A typed pass line as a number; text that is not one yet (empty, "0.") keeps the default. */
export function parsePassLine(text: string): number {
  const value = Number.parseFloat(text);
  // Not clamped to 0–1: nothing bounds a stored reward (a verifier may write any number), so a line above
  // 1 can be a real threshold; the manifest records the line used, and the field's 0–1 only sets the spinner.
  return Number.isFinite(value) ? value : DEFAULT_PASS_LINE;
}

/** A mean up to this far under a moved line passes, because of float rounding: the API's `FLAT` (`analyze_statistics.py`). */
const FLAT = 1e-9;

/** Whether a counted attempt passes: at the default line its task's pass verdict when one was recorded,
 *  as the leaderboard counts it; a moved line thresholds the mean reward. */
function passed(reward: number, solved: boolean | null | undefined, passLine: number): boolean {
  return passLine === DEFAULT_PASS_LINE ? verdict(reward, solved) : reward >= passLine - FLAT;
}

/** Two-sided 95% intervals throughout. */
const TAIL = 0.05;

/** A mean and its 95% Student's t interval; CI cells are null below two observations. */
export interface Estimate { mean: number | null; sd: number | null; se: number | null; low: number | null; high: number | null; n: number }

/** One configuration's attempts on one task, with pass@k and pass^k at the configuration's common k. */
export interface TaskSummary {
  configuration: string; taskId: string; taskName: string | null; runs: number; passes: number; meanReward: number | null; sdReward: number | null;
  k: number; passAtK: number | null; passHatK: number | null; systemFailures: number; gradingFailures: number; agentFailures: number; ungraded: number; regrades: number; retried: number;
  rewardMeans: Record<string, number | null>;
}

/** One configuration: pass@1, pass@k, pass^k and mean reward over its scored tasks, and `passRate` and `reward` over
 *  rounds on the `roundTasks` every round ran, empty when those are under half of the scored ones. */
export interface ConfigurationSummary {
  configuration: string; tasks: number; scoredTasks: number; runs: number; meanReward: number | null; roundTasks: number; passRate: Estimate; reward: Estimate; k: number;
  passAt1: number | null; passAtK: number | null; passHatK: number | null; systemFailures: number; gradingFailures: number; agentFailures: number; ungraded: number; regrades: number; retried: number;
}

/** Candidate minus baseline: each delta over every task both have a counted run on, and `passRate` and `reward` by
 *  Welch's t over rounds on the `roundTasks` every round of both ran, empty when those are under half of the shared ones. */
export interface Comparison {
  baseline: string; candidate: string; sharedTasks: number; passRateDelta: number | null; rewardDelta: number | null; roundTasks: number; passRate: Difference; reward: Difference;
}
export interface Difference { delta: number | null; se: number | null; df: number | null; low: number | null; high: number | null; excludesZero: boolean | null }

/** The standard normal quantile (Acklam's rational approximation, |error| < 1.2e-9). */
function normalQuantile(p: number): number {
  const a = [-39.69683028665376, 220.9460984245205, -275.9285104469687, 138.357751867269, -30.66479806614716, 2.506628277459239];
  const b = [-54.47609879822406, 161.5858368580409, -155.6989798598866, 66.80131188771972, -13.28068155288572];
  const c = [-0.007784894002430293, -0.3223964580411365, -2.400758277161838, -2.549732539343734, 4.374664141464968, 2.938163982698783];
  const d = [0.007784695709041462, 0.3224671290700398, 2.445134137142996, 3.754408661907416];
  const tail = (q: number) => (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1);
  if (p < 0.02425) return tail(Math.sqrt(-2 * Math.log(p)));
  if (p > 1 - 0.02425) return -tail(Math.sqrt(-2 * Math.log(1 - p)));
  const q = p - 0.5, r = q * q;
  return ((((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q) / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1);
}

/** The two-sided Student's t critical value for tail probability `p` and `df` degrees of freedom
 *  (exact for df 1 and 2, Hill's 1970 algorithm 396 otherwise; fractional df allowed for Welch). */
export function tCritical(df: number, p = TAIL): number {
  if (df === 1) return Math.tan((Math.PI * (1 - p)) / 2);
  if (df === 2) return Math.sqrt(2 / (p * (2 - p)) - 2);
  const a = 1 / (df - 0.5), b = 48 / (a * a);
  let c = ((20700 * a / b - 98) * a - 16) * a + 96.36;
  const d = ((94.5 / (b + c) - 3) / b + 1) * Math.sqrt((a * Math.PI) / 2) * df;
  let y = Math.pow(d * p, 2 / df);
  if (y > 0.05 + a) {
    const x = normalQuantile(p / 2);
    y = x * x;
    if (df < 5) c += 0.3 * (df - 4.5) * (x + 0.6);
    c = (((0.05 * d * x - 5) * x - 7) * x - 2) * x + b + c;
    y = (((((0.4 * y + 6.3) * y + 36) * y + 94.5) / c - y - 3) / b + 1) * x;
    y = a * y * y;
    y = y > 0.002 ? Math.exp(y) - 1 : 0.5 * y * y + y;
  } else {
    y = ((1 / (((df + 6) / (df * y) - 0.089 * d - 0.822) * (df + 2) * 3) + 0.5 / (df + 4)) * y - 1) * (df + 1) / (df + 2) + 1 / y;
  }
  return Math.sqrt(df * y);
}

/** The arithmetic mean, null for no values. */
const mean = (values: readonly number[]) => (values.length ? values.reduce((s, v) => s + v, 0) / values.length : null);
/** Sample standard deviation (n − 1), null below two values. */
function sd(values: readonly number[]): number | null {
  const m = mean(values);
  return values.length < 2 || m == null ? null : Math.sqrt(values.reduce((s, v) => s + (v - m) ** 2, 0) / (values.length - 1));
}

/** Mean, SD, SE and 95% Student's t interval of independent observations (here: one per round). */
export function estimate(values: readonly number[]): Estimate {
  const m = mean(values), s = sd(values), n = values.length;
  if (m == null || s == null) return { mean: m, sd: s, se: null, low: null, high: null, n };
  const se = s / Math.sqrt(n), half = tCritical(n - 1) * se;
  return { mean: m, sd: s, se, low: m - half, high: m + half, n };
}

/** Welch's difference of means (b − a) with its 95% interval; null cells below two observations a side. */
export function welch(a: readonly number[], b: readonly number[]): Difference {
  const [ma, mb, sa, sb] = [mean(a), mean(b), sd(a), sd(b)];
  if (ma == null || mb == null) return { delta: null, se: null, df: null, low: null, high: null, excludesZero: null };
  const delta = mb - ma;
  if (sa == null || sb == null) return { delta, se: null, df: null, low: null, high: null, excludesZero: null };
  const [va, vb] = [sa * sa / a.length, sb * sb / b.length], se = Math.sqrt(va + vb);
  // Both sides identical in every round: no spread, so the difference is exact.
  if (se === 0) return { delta, se, df: null, low: delta, high: delta, excludesZero: delta !== 0 };
  const df = (va + vb) ** 2 / (va * va / (a.length - 1) + vb * vb / (b.length - 1));
  const half = tCritical(df) * se;
  return { delta, se, df, low: delta - half, high: delta + half, excludesZero: delta - half > 0 || delta + half < 0 };
}

/** pass@k for one task with `c` passes in `n` runs (Chen et al. 2021): 1 − C(n−c, k)/C(n, k). */
export function passAtK(n: number, c: number, k: number): number {
  if (n - c < k) return 1;
  let miss = 1;
  for (let j = n - c + 1; j <= n; j += 1) miss *= 1 - k / j;
  return 1 - miss;
}

/** pass^k for one task (Yao et al. 2025): C(c, k)/C(n, k), the chance k runs all pass. */
export function passHatK(n: number, c: number, k: number): number {
  let all = 1;
  for (let j = 0; j < k; j += 1) all *= (c - j) / (n - j);
  return Math.max(all, 0);
}

/** An attempt's role in the statistics: counted with its reward, or left out with a reason. */
type Role = { kind: "counted"; reward: number; solved: boolean | null } | { kind: "system" | "grader" | "ungraded" | "retried" };
function roleOf(e: ExecutionMetrics): Role {
  // A slot a later retry replaced counts once, by its current attempt.
  if (e.lineage?.is_current === false) return { kind: "retried" };
  // A regrade counts by its own outcome: past the replaced attempts above, the board's list (`authoritative_trial` in
  // trial_policy.py) holds no grade a complete regrade replaced, so nothing here picks between two grades of a run.
  // Review finding (a partly graded regrade counts beside its scored original) does not hold: a board lists a scored trial only
  // with a complete grade from a succeeded job, which is what replaces the original, and a failed or void regrade never counts.
  if (e.outcome === "failed") {
    const failure = e.detail?.failure_class;
    // A void trial records no failed attempt, and the boards count it in no rate.
    if (failure === null) return { kind: "ungraded" };
    // Review finding (a failed row with no failure_class scores 0) does not hold: when the API sends none, `failureOf` in
    // run-observability.ts fills in the job's class, else the agent's, so the field is never missing here.
    // Review finding (a failed regrade of class `agent` scores 0 beside its original) does not hold: a board lists only trials,
    // `graded_trial_of` needs the job's `retry_of_trial_id`, and `class_of_failure` then returns only system or grader.
    return failure === "system" || failure === "grader" ? { kind: failure } : { kind: "counted", reward: 0, solved: false };
  }
  if (e.outcome === "scored" && e.reward != null) return { kind: "counted", reward: e.reward, solved: e.solved ?? null };
  return { kind: "ungraded" };
}

/** Two attempts by board row, then by the board's order, in which a regrade and a retry keep the place of the run they
 *  stand for; one the order leaves out comes after its row's rest, and 0 is two such attempts of one row. */
function sampleOrder(x: ExecutionMetrics, y: ExecutionMetrics): number {
  // Rows that differ only in a setting the configuration leaves out, such as an agent option, share it; each has its own places.
  const row = (x.detail?.sample_list ?? "").localeCompare(y.detail?.sample_list ?? "");
  const [a, b] = [x.detail?.sample_place ?? Infinity, y.detail?.sample_place ?? Infinity];
  return row || (a === b ? 0 : a - b);
}

/** Each counted attempt with its round: one per run group and repeat ordinal, so several run groups of one
 *  configuration are successive rounds; with no recorded ordinal, the attempt's order among its task's attempts. */
function rounds(executions: readonly ExecutionMetrics[]): { e: ExecutionMetrics; reward: number; solved: boolean | null; round: string }[] {
  const places = new Map<string, Map<string, number>>();
  return [...executions]
    .sort((x, y) => sampleOrder(x, y) || (x.started_at ?? "").localeCompare(y.started_at ?? ""))
    .flatMap((e) => {
      // A replaced attempt takes no place, and a run takes one however many of its grades are listed;
      // an attempt left out of the rates keeps its place, so it cannot shift the next.
      const role = roleOf(e);
      if (role.kind === "retried") return [];
      const runs = places.get(e.task_id) ?? places.set(e.task_id, new Map()).get(e.task_id)!;
      // Review finding (key by `execution_id`, as two rows can share a trial id) does not hold: a listed trial's
      // `execution_id` is its trial id (run-observability.ts), so either key gives the same places.
      const run = e.detail?.graded_trial_of ?? e.trial_id ?? e.execution_id;
      const order = runs.get(run) ?? runs.set(run, runs.size).get(run)!;
      if (role.kind !== "counted") return [];
      const ordinal = e.lineage?.sample_ordinal;
      return [{ e, reward: role.reward, solved: role.solved, round: ordinal != null ? `${e.lineage!.run_group_id}:${ordinal}` : `:${order}` }];
    });
}

/** How many executions take this role in the statistics. */
const count = (executions: readonly ExecutionMetrics[], kind: Role["kind"]) => executions.filter((e) => roleOf(e).kind === kind).length;
/** Items by key, in first-seen order; each item is appended in place, once. */
function groupBy<T>(items: readonly T[], key: (item: T) => string): Map<string, T[]> {
  const groups = new Map<string, T[]>();
  for (const item of items) {
    const k = key(item), bucket = groups.get(k);
    if (bucket) bucket.push(item); else groups.set(k, [item]);
  }
  return groups;
}

/** Counted attempts by round, restricted to the given tasks (all of them when none are given). */
function byRound(executions: readonly ExecutionMetrics[], tasks?: ReadonlySet<string>) {
  return [...groupBy(rounds(executions).filter((r) => !tasks || tasks.has(r.e.task_id)), (r) => r.round).values()];
}

/** The tasks counted in every round, so a task dropped from one round cannot move that round's figure. */
function completeTasks(executions: readonly ExecutionMetrics[], tasks?: ReadonlySet<string>): Set<string> {
  const groups = byRound(executions, tasks).map((rs) => new Set(rs.map((r) => r.e.task_id)));
  return new Set([...new Set(groups.flatMap((ids) => [...ids]))].filter((t) => groups.every((ids) => ids.has(t))));
}

/** Per-round pass rates and mean rewards over the tasks counted in every round (within `tasks` when given). */
function perRound(executions: readonly ExecutionMetrics[], passLine: number, tasks?: ReadonlySet<string>) {
  const common = completeTasks(executions, tasks);
  const values = byRound(executions, common).filter((rs) => rs.length);
  return { tasks: common.size, passRates: values.map((rs) => rs.filter((r) => passed(r.reward, r.solved, passLine)).length / rs.length), rewards: values.map((rs) => mean(rs.map((r) => r.reward))!) };
}

/** Per-task, per-configuration and pairwise statistics for the given executions. `labels` names each
 *  configuration key; system and grading failures and ungraded attempts are counted but left out of rates. */
export function summarize(executions: readonly ExecutionMetrics[], passLine = DEFAULT_PASS_LINE, labels: ReadonlyMap<string, string> = new Map(),
  gradings: readonly ExecutionMetrics[] = []) {
  const name = (key: string) => labels.get(key) ?? key;
  const configurations = groupBy(executions, configurationKey);
  const tasks: TaskSummary[] = [], summaries: ConfigurationSummary[] = [], sides: Side[] = [];
  for (const [key, own] of configurations) {
    const byTask = groupBy(own, (e) => e.task_id);
    const counted = [...byTask.values()].map((rows) => rounds(rows));
    // One k for the whole configuration, so pass@k compares across its tasks.
    const k = Math.min(...counted.map((rs) => rs.length).filter((n) => n > 0), Number.POSITIVE_INFINITY);
    const common = Number.isFinite(k) ? k : 0;
    const taskRows = [...byTask.entries()].map(([taskId, rows], at): TaskSummary => {
      const rs = counted[at], passes = rs.filter((r) => passed(r.reward, r.solved, passLine)).length;
      const keys = [...new Set(rows.flatMap((e) => Object.keys(e.rewards ?? {}).filter((d) => !d.includes("/"))))].sort();
      return {
        configuration: name(key), taskId, taskName: rows.find((e) => e.task_name)?.task_name ?? null, runs: rs.length, passes,
        meanReward: mean(rs.map((r) => r.reward)), sdReward: sd(rs.map((r) => r.reward)), k: common,
        passAtK: rs.length && common ? passAtK(rs.length, passes, common) : null, passHatK: rs.length && common ? passHatK(rs.length, passes, common) : null,
        systemFailures: count(rows, "system"), gradingFailures: count(rows, "grader"), agentFailures: rows.filter((e) => e.outcome === "failed" && roleOf(e).kind === "counted").length,
        ungraded: count(rows, "ungraded"), regrades: rows.filter((e) => e.detail?.graded_trial_of).length, retried: count(rows, "retried"),
        rewardMeans: Object.fromEntries(keys.map((d) => [d, mean(rows.filter((e) => roleOf(e).kind === "counted").flatMap((e) => (e.rewards?.[d] != null ? [e.rewards[d]!] : [])))])),
      };
    });
    tasks.push(...taskRows);
    const scored = taskRows.filter((t) => t.runs > 0);
    sides.push({ configuration: name(key), rows: own, scored: new Map(scored.map((t) => [t.taskId, t])) });
    const { tasks: roundTasks, passRates, rewards } = perRound(own, passLine);
    /** The estimate over rounds, with its count of rounds alone when their tasks are under half of the scored ones. */
    const overRounds = (values: readonly number[]) => (coversHalf(roundTasks, scored.length) ? estimate(values) : { ...estimate([]), n: values.length });
    summaries.push({
      configuration: name(key), tasks: byTask.size, scoredTasks: scored.length, runs: scored.reduce((s, t) => s + t.runs, 0), meanReward: mean(scored.map((t) => t.meanReward!)),
      roundTasks, passRate: overRounds(passRates), reward: overRounds(rewards), k: common,
      passAt1: mean(scored.map((t) => t.passes / t.runs)), passAtK: mean(scored.flatMap((t) => (t.passAtK != null ? [t.passAtK] : []))),
      passHatK: mean(scored.flatMap((t) => (t.passHatK != null ? [t.passHatK] : []))),
      systemFailures: taskRows.reduce((s, t) => s + t.systemFailures, 0), gradingFailures: taskRows.reduce((s, t) => s + t.gradingFailures, 0), agentFailures: taskRows.reduce((s, t) => s + t.agentFailures, 0),
      ungraded: taskRows.reduce((s, t) => s + t.ungraded, 0), regrades: taskRows.reduce((s, t) => s + t.regrades, 0),
      retried: taskRows.reduce((s, t) => s + t.retried, 0),
    });
  }
  // Another judge's gradings join the configuration of the run they grade: repeat judgings, never rates.
  const judged = new Map([...configurations].map(([key, own]) => [key, [...own]]));
  for (const [key, rows] of gradingsByConfiguration(executions, gradings)) (judged.get(key) ?? judged.set(key, []).get(key)!).push(...rows);
  return { tasks, configurations: summaries, comparisons: compareAll(sides, passLine), judge: judgeConsistency(judged, passLine, name) };
}

/** The configuration a row counts under: the run whose trial it grades when it grades one of `executions`, else its own. */
function gradedConfiguration(executions: readonly ExecutionMetrics[]): (e: ExecutionMetrics) => string {
  const keyOfTrial = new Map(executions.flatMap((e) => (e.trial_id ? [[e.trial_id, configurationKey(e)] as const] : [])));
  return (e) => keyOfTrial.get(e.detail?.graded_trial_of ?? "") ?? configurationKey(e);
}

/** Each grading under the configuration of the execution whose trial it grades, else its own. */
function gradingsByConfiguration(executions: readonly ExecutionMetrics[], gradings: readonly ExecutionMetrics[]): Map<string, ExecutionMetrics[]> {
  return groupBy(gradings, gradedConfiguration(executions));
}

/** A recorded judge's backend, model, and effort selectors. */
type RecordedJudge = { backend?: unknown; model?: unknown; effort?: unknown };

/** A recorded judge as "backend · model · effort", leaving out what it did not name; the one name every page shows. */
export function judgeName(judge: RecordedJudge | null | undefined): string {
  if (typeof judge?.backend !== "string") return "task default judge";
  return [displayModelName(judge.backend), displayModelName(judge.model), typeof judge.effort === "string" ? effortLabel({ reasoningEffort: judge.effort }) : judge.effort].filter((part): part is string => typeof part === "string" && part !== "").join(" · ");
}

/** The judge a grading recorded, named by `judgeName`. */
export function judgeLabel(e: ExecutionMetrics): string {
  return judgeName(recordedJudge(e));
}

/** The judge fields recorded for this execution. */
function recordedJudge(e: ExecutionMetrics): RecordedJudge {
  return (e.configuration?.judge as RecordedJudge | undefined) ?? {};
}

/** The aggregation key uses the recorded judge fields, not their display labels. */
function judgeIdentityKey(e: ExecutionMetrics): string {
  const judge = recordedJudge(e);
  return JSON.stringify([judge.backend, judge.model, judge.effort]);
}

/** Every grading with a score: current slot trials and their regrades, and other judges' gradings. */
function judgedRows(executions: readonly ExecutionMetrics[], gradings: readonly ExecutionMetrics[]): ExecutionMetrics[] {
  const current = executions.filter((e) => e.lineage?.is_current !== false);
  // A replaced attempt drops out, unless a current Regrade re-judged its same output.
  const regraded = new Set(current.flatMap((e) => (e.detail?.graded_trial_of ? [e.detail.graded_trial_of] : [])));
  return [...executions.filter((e) => e.lineage?.is_current !== false || regraded.has(e.trial_id ?? "")), ...gradings].filter((e) => e.trial_id && e.outcome === "scored" && e.reward != null);
}

/** One configuration's mean reward under one judge, over every output that judge scored. */
export interface JudgeMean {
  configuration: string; judge: string;
  judgeBackend: unknown; judgeModel: unknown; judgeEffort: unknown;
  gradings: number; meanReward: number | null;
}

/** Mean reward per configuration and judge: the launch judge's grades and every other judge's grades of the same runs. */
export function judgeMeans(executions: readonly ExecutionMetrics[], gradings: readonly ExecutionMetrics[] = [], labels: ReadonlyMap<string, string> = new Map()): JudgeMean[] {
  const keyOf = gradedConfiguration(executions);
  const rows = groupBy(judgedRows(executions, gradings), (e) => `${keyOf(e)}\u0000${judgeIdentityKey(e)}`);
  return [...rows.values()].map((own) => {
    const judge = recordedJudge(own[0]);
    return { configuration: labels.get(keyOf(own[0])) ?? keyOf(own[0]), judge: judgeLabel(own[0]), judgeBackend: judge.backend, judgeModel: judge.model, judgeEffort: judge.effort, gradings: own.length, meanReward: mean(own.map((e) => e.reward!)) };
  });
}

/** One configuration's judge consistency over agent outputs judged two or more times (an original, its regrades, other judges' gradings). */
export interface JudgeConsistency {
  configuration: string; examples: number; judgings: number; flipRate: number | null; pairwiseDisagreement: number | null;
  pairwiseDelta: number | null; criteria: number; criterionFlipRate: number | null; criterionPairwiseDisagreement: number | null;
}

/** Verdict flip (more than one verdict) and pairwise disagreement 2s(n−s)/(n(n−1)) for n verdicts with s passes. */
function verdicts(passes: readonly boolean[]): { flip: number; disagreement: number } {
  const n = passes.length, s = passes.filter(Boolean).length;
  return { flip: s > 0 && s < n ? 1 : 0, disagreement: (2 * s * (n - s)) / (n * (n - 1)) };
}

/** Mean absolute difference over every pair of repeat scores. */
function pairwiseDelta(scores: readonly number[]): number {
  let total = 0, pairs = 0;
  for (let r = 0; r < scores.length; r += 1) for (let t = r + 1; t < scores.length; t += 1) { total += Math.abs(scores[r] - scores[t]); pairs += 1; }
  return total / pairs;
}

/** Judge consistency per configuration: each agent output (a trial, its regrades, other judges' gradings) judged two or
 *  more times is one example; reward verdicts use the pass line, criterion verdicts full marks on that criterion. */
function judgeConsistency(configurations: ReadonlyMap<string, ExecutionMetrics[]>, passLine: number, name: (key: string) => string): JudgeConsistency[] {
  return [...configurations].map(([key, own]) => {
    const judged = own.filter((e) => e.trial_id && e.outcome === "scored" && e.reward != null);
    const examples = [...groupBy(judged, (e) => e.detail?.graded_trial_of ?? e.trial_id!).values()].filter((rows) => rows.length > 1);
    const rewards = examples.map((rows) => rows.map((e) => e.reward!));
    const reward = examples.map((rows) => verdicts(rows.map((e) => passed(e.reward!, e.solved, passLine))));
    const criteria = examples.flatMap((rows) => [...groupBy(rows.flatMap((e) => (e.criterion_results ?? [])
      .filter((c) => c.status === "scored" && c.score != null)), (c) => `${c.dimension}\u0000${c.criterion_id}`).values()]
      .filter((cs) => cs.length > 1).map((cs) => verdicts(cs.map((c) => c.score! >= 1))));
    return {
      configuration: name(key), examples: examples.length, judgings: examples.reduce((s, rows) => s + rows.length, 0),
      flipRate: mean(reward.map((v) => v.flip)), pairwiseDisagreement: mean(reward.map((v) => v.disagreement)),
      pairwiseDelta: mean(rewards.map(pairwiseDelta)), criteria: criteria.length,
      criterionFlipRate: mean(criteria.map((v) => v.flip)), criterionPairwiseDisagreement: mean(criteria.map((v) => v.disagreement)),
    };
  });
}

/** One configuration in a comparison: its attempts, and its summary of each task with a counted run. */
interface Side { configuration: string; rows: readonly ExecutionMetrics[]; scored: ReadonlyMap<string, TaskSummary> }

/** Candidate − baseline for one pair: task by task over every shared task, and over rounds on those complete on both sides. */
function compare(baseline: Side, candidate: Side, passLine: number): Comparison {
  const shared = new Set([...baseline.scored.keys()].filter((task) => candidate.scored.has(task)));
  /** The mean over the shared tasks of candidate − baseline in one task figure. */
  const delta = (of: (t: TaskSummary) => number) => mean([...shared].map((task) => of(candidate.scored.get(task)!) - of(baseline.scored.get(task)!)));
  // One task set, complete on both sides, so the comparison cannot pit one side's easy task against the other's hard one.
  const [onA, onB] = [completeTasks(baseline.rows, shared), completeTasks(candidate.rows, shared)];
  const common = new Set([...onA].filter((task) => onB.has(task)));
  const [x, y] = [perRound(baseline.rows, passLine, common), perRound(candidate.rows, passLine, common)];
  /** Welch's difference over rounds, empty when their tasks are under half of the shared ones. */
  const overRounds = (a: readonly number[], b: readonly number[]) => (coversHalf(common.size, shared.size) ? welch(a, b) : welch([], []));
  return {
    baseline: baseline.configuration, candidate: candidate.configuration, sharedTasks: shared.size, passRateDelta: delta((t) => t.passes / t.runs), rewardDelta: delta((t) => t.meanReward!),
    roundTasks: common.size, passRate: overRounds(x.passRates, y.passRates), reward: overRounds(x.rewards, y.rewards),
  };
}

/** Every pair of configurations, in first-seen order, that share a task with a counted run. */
function compareAll(sides: readonly Side[], passLine: number): Comparison[] {
  return sides.flatMap((a, at) => sides.slice(at + 1).map((b) => compare(a, b, passLine)).filter((c) => c.sharedTasks));
}
