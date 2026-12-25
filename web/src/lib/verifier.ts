/**
 * Verifier artifacts and the validity gate, as view models (SPEC §5.2, §3.4).
 *
 * Two separate things live here because they answer two halves of one
 * question a reader always asks together: *what did this run score*, and *is
 * this task gradeable at all*. A score without its gate is uninterpretable —
 * SPEC §8.4e is explicit that "nothing else on the ladder is interpretable"
 * until the oracle passes.
 */

import type {
  GateError,
  GateOutcome,
  GateResult,
  RewardDetails,
  RewardDimension,
  RewardSummary,
} from "@/contracts/atif";

/* ─────────────────────────────────────────────────────────────────────────
   reward-details.json → per-criterion outcomes
   ───────────────────────────────────────────────────────────────────────── */

export interface DerivedCriterion {
  readonly id: string;
  /** rewardkit's slug, e.g. `states_the_2025_cpam_for_as_reported_is`. */
  readonly name: string;
  /** The human sentence, falling back to the slug when the author omitted it. */
  readonly label: string;
  readonly score: number;
  /** The judge's literal answer. Kept beside `score` so disagreement shows. */
  readonly raw: string | null;
  readonly weight: number;
  readonly reasoning: string | null;
  readonly passed: boolean;
  /** score × weight — what this criterion actually contributed. */
  readonly contribution: number;
}

export interface DerivedDimension {
  readonly name: string;
  /** As reported by rewardkit. */
  readonly score: number;
  /** `agent`, `llm`, or a programmatic kind. Drives the provenance line. */
  readonly kind: string | null;
  readonly judgeAgent: string | null;
  readonly judgeModel: string | null;
  /** The verifier's remark when it scored without criteria (e.g. judge not invoked). */
  readonly note: string | null;
  /** True when the verifier says it never judged: no agent output to grade. */
  readonly notJudged: boolean;
  readonly criteria: readonly DerivedCriterion[];
  readonly passedCount: number;
  readonly totalWeight: number;
  /**
   * The weighted mean of this dimension's own criteria.
   *
   * Recomputed rather than trusted: a reported score that does not equal its
   * own criteria is either a different aggregation mode or a grader bug, and
   * both are things a reviewer needs told. `agrees` is the flag; neither
   * number is silently preferred over the other.
   */
  readonly recomputedScore: number | null;
  readonly agrees: boolean;
}

export interface DerivedVerdict {
  readonly dimensions: readonly DerivedDimension[];
  /** The aggregate from `reward.json`. `null` when the trial voided. */
  readonly reward: number | null;
  readonly criteriaCount: number;
  readonly passedCount: number;
  /** False when only `reward.json` survived — scores with no explanation. */
  readonly hasDetails: boolean;
  /** True when `reward-details.json` exists but no entry is dimension-shaped
   *  (419) — a task-specific report, not the platform's `{dim: {score}}`. */
  readonly foreignDetails: boolean;
  /** True when any dimension's reported score disagrees with its criteria. */
  readonly hasDisagreement: boolean;
}

function optionalString(value: unknown): boolean {
  return value === undefined || value === null || typeof value === "string";
}

function isCriterionShaped(value: unknown): boolean {
  if (typeof value !== "object" || value === null) return false;
  const criterion = value as Record<string, unknown>;
  // `id` and `name` render as React children (Codex P2, PR 415 r4).
  return (
    typeof criterion.id === "string" &&
    typeof criterion.name === "string" &&
    typeof criterion.value === "number" &&
    typeof criterion.weight === "number" &&
    optionalString(criterion.description) &&
    optionalString(criterion.reasoning)
  );
}

/** A dimension carries a numeric `score` and only the field shapes
 *  `deriveDimension` reads (419; Codex P2, PR 415); anything else is a task's own report. */
function isDimensionShaped(value: unknown): value is RewardDimension {
  if (typeof value !== "object" || value === null) return false;
  const dimension = value as Record<string, unknown>;
  const criteria = dimension.criteria;
  return (
    typeof dimension.score === "number" &&
    (criteria === undefined ||
      criteria === null ||
      (Array.isArray(criteria) && criteria.every(isCriterionShaped))) &&
    optionalString(dimension.kind) &&
    optionalString(dimension.note) &&
    isJudgeShaped(dimension.judge)
  );
}

/** Identify a recorded criterion error in either representation. */
function isErrored(error: unknown): boolean {
  return typeof error === "string" && error.trim().length > 0;
}

/** Use the same diagnostic wording for retained and indexed criteria. */
function erroredNote(name: string, error: unknown): string {
  return `${name} errored: ${typeof error === "string" && error ? error : "no score"}`;
}

/** RewardKit's list form (one detail per retry) is one dimension with pooled
 *  criteria, as reward_details.py reads it; its score is the summary's (Codex P2, PR 415 r5). */
function normalizedDimension(value: unknown, summaryScore: unknown): RewardDimension | null {
  if (value && typeof value === "object" && !Array.isArray(value)) {
    const raw = value as Record<string, unknown>;
    if (Array.isArray(raw.criteria)) {
      const errors = raw.criteria.filter((item) => item && typeof item === "object" && (isErrored(item.error) || item.value === null));
      if (errors.length) {
        const notes = errors.map((item) => erroredNote(typeof item.name === "string" ? item.name : "Criterion", item.error));
        value = { ...raw,
          criteria: raw.criteria.filter((item) => !errors.includes(item)),
          note: [typeof raw.note === "string" ? raw.note : "", ...notes].filter(Boolean).join("; "),
        };
      }
    }
  }
  if (isDimensionShaped(value)) return value;
  // A list item without `criteria` is a task's own record (pi's case_outcomes), not a retry.
  const judged = (item: unknown): item is RewardDimension =>
    isDimensionShaped(item) && Array.isArray(item.criteria);
  if (!Array.isArray(value) || value.length === 0 || !value.every(judged)) return null;
  const last = value[value.length - 1] as RewardDimension;
  return {
    ...value[0],
    ...last,
    score: typeof summaryScore === "number" ? summaryScore : last.score,
    criteria: value.flatMap((item) => (item as RewardDimension).criteria ?? []),
  };
}

/** `judge.agent` / `judge.model` reach EntityChip as strings (Codex P2, PR 415 r3). */
function isJudgeShaped(value: unknown): boolean {
  if (value === undefined || value === null) return true;
  if (typeof value !== "object") return false;
  const judge = value as Record<string, unknown>;
  return optionalString(judge.agent) && optionalString(judge.model);
}

/** A plain object: not null and not a list. */
function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** A RewardKit 0.2 group detail, whose checks sit under `components[].detail`. */
function isGroup(value: unknown): value is Record<string, unknown> & { components: unknown[] } {
  return isRecord(value) && value.kind === "group" && Array.isArray(value.components);
}

/** One dimension's leaf details, as ingest's `detail_leaves` takes them: a detail, a list
 *  of them, or a group's `components[].detail`, nested as deep as it goes. */
function detailLeaves(value: unknown): unknown[] {
  if (Array.isArray(value)) return value.flatMap(detailLeaves);
  if (!isGroup(value)) return [value];
  return value.components.flatMap((component) => isRecord(component) ? detailLeaves(component.detail) : []);
}

/** A leaf detail's `criteria` list, or null when it has none. */
function criteriaOf(leaf: unknown): unknown[] | null {
  return isRecord(leaf) && Array.isArray(leaf.criteria) ? leaf.criteria : null;
}

/** One dimension's details with each id-less criterion named by `parse_reward_details`' rule. */
function identifyLeaves(leaves: readonly unknown[], keepRepeatedNames: boolean): unknown[] {
  const all = leaves.flatMap((leaf) => criteriaOf(leaf) ?? []).filter(isRecord);
  const declared = new Set(all.map((criterion) => criterion.id).filter((id) => typeof id === "string"));
  const reserved = new Set<unknown>([...declared, ...all.map((criterion) => criterion.name)]);
  const occurrences = new Map<string, number>();
  const seen = new Set<string>();
  return leaves.map((leaf) => {
    const criteria = criteriaOf(leaf);
    if (!criteria) return leaf;
    const explicit = new Set(criteria.filter(isRecord).map((criterion) => criterion.id));
    const identified = criteria.flatMap((criterion) => {
      if (!isRecord(criterion)) return [criterion];
      const { id, name } = criterion;
      if (typeof id === "string") seen.add(id);
      if ((id !== undefined && id !== null) || typeof name !== "string") return [criterion];
      if (!keepRepeatedNames) {
        if (explicit.has(name) || seen.has(name)) return [];
        seen.add(name);
      }
      // A name a later leaf declares as an id is suffixed for every agent, so the two stay apart.
      let index = (occurrences.get(name) ?? 0) + 1;
      let key = name;
      if (index > 1 || declared.has(name)) {
        index = Math.max(index, 2);
        while (reserved.has(`${name}#${index}`)) index += 1;
        key = `${name}#${index}`;
      }
      occurrences.set(name, index);
      return [{ ...criterion, id: key }];
    });
    return { ...(leaf as object), criteria: identified };
  });
}

/** A group as one detail: its own score, its checks, and a kind or judge only where every checked leaf has the same. */
function groupDetail(group: Record<string, unknown>, leaves: readonly unknown[]): unknown {
  const judged = leaves.filter((leaf) => criteriaOf(leaf)) as RewardDimension[];
  const first = judged[0];
  const oneKind = judged.every((leaf) => leaf.kind === first?.kind);
  const oneJudge = judged.every(({ judge }) => judge?.agent === first?.judge?.agent && judge?.model === first?.judge?.model);
  return {
    ...group,
    kind: oneKind ? first?.kind : undefined,
    judge: oneJudge ? first?.judge : undefined,
    criteria: judged.flatMap((leaf) => criteriaOf(leaf) ?? []),
  };
}

/** Name the id-less criteria of a report's dimensions that have no stored rows, so they can be read.
 *  A dimension with rows is left as written: no name given here is matched against a stored id. */
export function identifyCriteria(
  report: RewardDetails | null,
  agentName: string | null | undefined,
  stored: RewardDetails | null,
): RewardDetails | null {
  if (!report) return report;
  const keepRepeatedNames = agentName === "team-harness";
  return Object.fromEntries(Object.entries(report as Record<string, unknown>).map(([dimension, value]) => {
    if (stored && Object.hasOwn(stored, dimension)) return [dimension, value];
    const leaves = identifyLeaves(detailLeaves(value), keepRepeatedNames);
    let next = 0;
    const details = (Array.isArray(value) ? value : [value]).flatMap((item) => {
      const own = leaves.slice(next, (next += detailLeaves(item).length));
      return isGroup(item) ? [groupDetail(item, own)] : own;
    });
    return [dimension, Array.isArray(value) ? details : details[0]];
  })) as RewardDetails;
}

const EPSILON = 1e-4;

function asRaw(value: string | number | null | undefined): string | null {
  if (value === null || value === undefined) return null;
  return String(value);
}

function deriveDimension(
  name: string,
  dimension: RewardDimension,
  scoreReason: string | null = null,
): DerivedDimension {
  const criteria: DerivedCriterion[] = (dimension.criteria ?? []).map((criterion) => ({
    id: criterion.id,
    name: criterion.name,
    label: criterion.description?.trim() || criterion.name,
    score: criterion.value,
    raw: asRaw(criterion.raw),
    weight: criterion.weight,
    reasoning: criterion.reasoning?.trim() || null,
    passed: criterion.value >= 1,
    contribution: criterion.value * criterion.weight,
  }));

  const totalWeight = criteria.reduce((n, c) => n + c.weight, 0);
  const recomputedScore =
    totalWeight > 0 ? criteria.reduce((n, c) => n + c.contribution, 0) / totalWeight : null;

  return {
    name,
    score: dimension.score,
    kind: dimension.kind ?? null,
    judgeAgent: dimension.judge?.agent ?? null,
    judgeModel: dimension.judge?.model ?? null,
    note: dimension.note?.trim() || null,
    // Only a criteria-less, zero-scored dimension is "not judged"; the trial
    // reason authoritative for those, the note regex for pre-`score_reason` rows.
    notJudged:
      criteria.length === 0 &&
      dimension.score === 0 &&
      (scoreReason !== null
        ? scoreReason === "no_answer"
        : /judge not invoked|no agent output/i.test(dimension.note ?? "")),
    criteria,
    passedCount: criteria.filter((c) => c.passed).length,
    totalWeight,
    recomputedScore,
    agrees: recomputedScore === null || Math.abs(recomputedScore - dimension.score) < EPSILON,
  };
}

/** One stored `trial_criterion_results` row, as the trial read carries it. */
export interface StoredCriterion {
  readonly dimension: string;
  readonly criterion_id: string;
  readonly criterion_name: string | null;
  readonly score: number | null;
  readonly weight: number | null;
  readonly raw: string | null;
  readonly reasoning: string | null;
  readonly description: string | null;
  readonly error: string | null;
  readonly kind: string | null;
  readonly judge_agent: string | null;
  readonly judge_model: string | null;
}

/** 451: the details document rebuilt from stored criteria, for a grader that
 *  wrote no `reward-details.json`. `null` when no row binds to a scored dimension. */
export function rewardDetailsFromCriteria(
  rows: readonly StoredCriterion[],
  reward: Readonly<Record<string, number>> | null,
): RewardDetails | null {
  const details: Record<string, RewardDimension> = {};
  for (const row of rows) {
    const score = reward?.[row.dimension];
    if (typeof score !== "number") continue;
    const dimension = details[row.dimension] ?? {
      score,
      kind: row.kind,
      judge: { agent: row.judge_agent, model: row.judge_model },
      criteria: [],
    };
    // An errored criterion was never judged: it is a note, not a failed criterion.
    if (row.score === null || isErrored(row.error)) {
      const name = row.criterion_name ?? row.criterion_id;
      const errored = erroredNote(name, row.error);
      details[row.dimension] = {
        ...dimension,
        note: dimension.note ? `${dimension.note}; ${errored}` : errored,
      };
      continue;
    }
    details[row.dimension] = {
      ...dimension,
      criteria: [
        ...(dimension.criteria ?? []),
        {
          id: row.criterion_id,
          name: row.criterion_name ?? row.criterion_id,
          value: row.score,
          weight: row.weight ?? 1,
          raw: row.raw,
          description: row.description,
          reasoning: row.reasoning,
        },
      ],
    };
  }
  return Object.keys(details).length > 0 ? details : null;
}

/** Retain indexed criteria when a report omits a dimension or individual result. */
export function mergeRewardDetails(
  report: RewardDetails | null,
  stored: RewardDetails | null,
): RewardDetails | null {
  if (!stored) return report;
  if (!report) return stored;
  const merged: Record<string, unknown> = { ...stored, ...report };
  for (const [name, value] of Object.entries(stored)) {
    const indexed = normalizedDimension(value, undefined);
    const recorded = normalizedDimension(report[name], undefined);
    if (!indexed) continue;
    if (!recorded) {
      merged[name] = indexed;
      continue;
    }
    const criteria = new Map((indexed.criteria ?? []).map((item) => [item.id, item]));
    for (const item of recorded.criteria ?? []) {
      const previous = criteria.get(item.id);
      criteria.set(item.id, {
        ...previous, ...item,
        description: item.description ?? previous?.description,
        reasoning: item.reasoning ?? previous?.reasoning,
      });
    }
    merged[name] = { ...indexed, ...recorded, criteria: [...criteria.values()] };
  }
  return merged as RewardDetails;
}

/**
 * `reward.json` + `reward-details.json` → everything the verifier panel draws.
 *
 * `reward` is pulled out of the summary by name because rewardkit writes the
 * aggregate alongside the dimensions in the same flat object, and treating it
 * as a dimension would double-count it in every total on screen.
 */
export function deriveVerdict(
  reward: RewardSummary | null,
  details: RewardDetails | null,
  scoreReason: string | null = null,
): DerivedVerdict {
  const entries = Object.entries(details ?? {});
  const dimensions = entries
    .map(([name, value]) => [name, normalizedDimension(value, reward?.[name])] as const)
    .filter((entry): entry is readonly [string, RewardDimension] => entry[1] !== null)
    .map(([name, dimension]) => deriveDimension(name, dimension, scoreReason))
    .sort((a, b) => a.name.localeCompare(b.name));

  const criteria = dimensions.flatMap((d) => d.criteria);

  return {
    dimensions,
    reward: reward?.reward ?? null,
    criteriaCount: criteria.length,
    passedCount: criteria.filter((c) => c.passed).length,
    hasDetails: dimensions.length > 0,
    foreignDetails: entries.length > 0 && dimensions.length === 0,
    hasDisagreement: dimensions.some((d) => !d.agrees),
  };
}

/* ─────────────────────────────────────────────────────────────────────────
   The validity gate as a ladder (SPEC §3.4, §8.4e)
   ───────────────────────────────────────────────────────────────────────── */

export type RungStatus = "pass" | "fail" | "void" | "not_run";

export interface GateRung {
  readonly id: "nop" | "oracle";
  readonly label: string;
  /** What the rung has to produce for the task to be gradeable. */
  readonly expected: number;
  /** The server row's reward. `null` when the rung voided or did not run. */
  readonly observed: number | null;
  readonly status: RungStatus;
  readonly note: string;
}

export interface PresentedGate {
  /** A missing row is not the same state as a row whose outcome is not_run. */
  readonly availability: "available" | "unavailable";
  readonly rungs: readonly GateRung[];
  /** Copied verbatim from the server. Never inferred from the rung columns. */
  readonly outcome: GateOutcome | null;
  /** The one sentence that explains `outcome`, for the badge's tooltip. */
  readonly reading: string;
  /** Harness codes seen across the rungs, for §8.4d's harness bucket. */
  readonly gateErrors: readonly GateError[];
}

const GATE_OUTCOMES: ReadonlySet<string> = new Set([
  "void",
  "not_run",
  "nop_positive",
  "oracle_below_one",
  "checks_failed",
  "passing",
]);

function isGateOutcome(value: unknown): value is GateOutcome {
  return typeof value === "string" && GATE_OUTCOMES.has(value);
}

function buildRung(
  id: "nop" | "oracle",
  expected: number,
  reward: number | null,
  exceptions: number | null,
): GateRung {
  const label = id === "nop" ? "nop — do nothing" : "oracle — run solution/solve.sh";
  if (exceptions !== null && exceptions > 0) {
    return {
      id,
      label,
      expected,
      observed: null,
      status: "void",
      note: `${exceptions} exception${exceptions === 1 ? "" : "s"} — no trustworthy score`,
    };
  }
  if (reward === null) {
    return {
      id,
      label,
      expected,
      observed: null,
      status: "not_run",
      note: exceptions === null ? "never run" : "no reward recorded",
    };
  }
  if (exceptions === null) {
    return {
      id,
      label,
      expected,
      observed: null,
      status: "void",
      note: "reward present without exception count — incomplete server evidence",
    };
  }

  const status: RungStatus = Math.abs(reward - expected) < EPSILON ? "pass" : "fail";
  const note =
    status === "pass"
      ? `server recorded ${reward.toFixed(1)} with zero exceptions`
      : id === "nop"
        ? "an untouched environment already scores — the task measures nothing"
        : "the reference solution does not satisfy the criteria";

  return { id, label, expected, observed: reward, status, note };
}

/** Present the server's gate row without recalculating its authoritative outcome. */
export function presentGate(result: GateResult | null): PresentedGate {
  if (result === null) {
    return {
      availability: "unavailable",
      outcome: null,
      rungs: [buildRung("nop", 0, null, null), buildRung("oracle", 1, null, null)],
      reading: "No authoritative validity-gate row is available for this task version.",
      gateErrors: [],
    };
  }
  if (!isGateOutcome(result.outcome)) {
    return {
      availability: "unavailable",
      outcome: null,
      rungs: [buildRung("nop", 0, null, null), buildRung("oracle", 1, null, null)],
      reading: "The server returned an unsupported validity-gate outcome.",
      gateErrors: [],
    };
  }

  const nop = buildRung("nop", 0, result.nopReward, result.nopExceptions);
  const oracle = buildRung("oracle", 1, result.oracleReward, result.oracleExceptions);
  let reading: string;
  switch (result.outcome) {
    case "passing":
      reading =
        nop.status === "pass" && oracle.status === "pass"
          ? "nop scores 0.0 and the oracle scores 1.0 — a solution path exists and the task is gradeable."
          : "The server recorded this gate as passing; its rung evidence is incomplete.";
      break;
    case "nop_positive":
      reading =
        nop.status === "fail"
          ? `The nop rung scored ${nop.observed?.toFixed(2)}: a do-nothing agent already scores, so the task measures nothing.`
          : "The server recorded a positive nop blocker; no trustworthy nop score is available to cite.";
      break;
    case "oracle_below_one":
      reading =
        oracle.status === "fail"
          ? `The oracle rung scored ${oracle.observed?.toFixed(2)}; the reference solution does not satisfy the criteria.`
          : "The server recorded an oracle blocker; no trustworthy oracle score is available to cite.";
      break;
    case "void":
      reading = "The server recorded a void gate. Harness failures are not scores and remain excluded from metrics.";
      break;
    case "checks_failed":
      {
        const failedChecks = [
          !result.canaryPresent ? "canary missing" : null,
          !result.schemaValid ? "schema invalid" : null,
          !result.qualityCheckPassed ? "quality check not established" : null,
        ].filter((check): check is string => check !== null);
        reading = failedChecks.length
          ? `The server's validity checks did not pass: ${failedChecks.join(", ")}. Rung scores alone cannot establish this task as gradeable.`
          : "The server recorded failed validity checks, but its categorical check flags are inconsistent. Rung scores alone cannot establish this task as gradeable.";
      }
      break;
    case "not_run":
      reading = "The authoritative gate row has not run. Nothing about this task's validity is established yet.";
      break;
  }

  return {
    availability: "available",
    outcome: result.outcome,
    rungs: [nop, oracle],
    reading,
    gateErrors: result.gateError === null ? [] : [result.gateError],
  };
}

/** Tone for a gate outcome. One mapping, so no two surfaces disagree. */
export const GATE_OUTCOME_TONE: Readonly<Record<GateOutcome, "ok" | "err" | "warn" | "neutral">> = {
  passing: "ok",
  nop_positive: "err",
  oracle_below_one: "err",
  void: "warn",
  checks_failed: "warn",
  not_run: "neutral",
};
