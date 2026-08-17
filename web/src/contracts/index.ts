/**
 * Domain vocabulary — Harbor's names, not parallel ones (SPEC D11).
 *
 * This package is deliberately dependency-free and side-effect-free: it is
 * the ONE thing both `src/data` (the API seam) and `src/modules` (the UI
 * modules) are allowed to share. Modules may import types from here; they
 * may never import the data layer itself. See src/modules/README.md.
 */

/* ── Identity (SPEC §6.2, D2) ─────────────────────────────────────────── */

export type Role = "contributor" | "lab" | "admin";

export interface Identity {
  /** Opaque internal id. Provider subjects live elsewhere, per SPEC D2. */
  readonly userId: string;
  readonly displayName: string;
  readonly role: Role;
  /** Reviewing is a capability, not a role (SPEC §6.2). */
  readonly canReview: boolean;
}

/* ── Tasks ────────────────────────────────────────────────────────────── */

export type TaskState =
  | "draft"
  | "validated"
  | "submitted"
  | "in_review"
  | "changes_requested"
  | "accepted"
  | "rejected";

/** One check in the validity gate (SPEC §3.4 — nop 0.0 / oracle 1.0). */
export interface GateCheck {
  readonly id: string;
  readonly label: string;
  readonly status: "pending" | "running" | "pass" | "fail";
  readonly detail?: string;
}

/** A catalog app installed into the agent container (SPEC §5.3). */
export interface AppRef {
  readonly id: string;
  readonly name: string;
  readonly image: string;
  readonly stateful: boolean;
}

export interface Task {
  readonly id: string;
  readonly org: string;
  readonly name: string;
  readonly version: string;
  /** Content digest — `sha256:<hex>`, per Harbor's DatasetTaskRef. */
  readonly digest: string;
  readonly title: string;
  readonly instruction: string;
  readonly domain: string;
  readonly state: TaskState;
  readonly harborVersion: string;
  readonly contributorId: string;
  readonly updatedAt: string;
  readonly apps: readonly AppRef[];
  readonly gate: readonly GateCheck[];
}

export interface TaskSummary {
  readonly id: string;
  readonly org: string;
  readonly name: string;
  readonly title: string;
  readonly domain: string;
  readonly state: TaskState;
  readonly version: string;
  readonly updatedAt: string;
  readonly criteriaCount: number;
  readonly lastScore: number | null;
}

/* ── Criteria (rewardkit `tests/`, SPEC §5.2) ─────────────────────────── */

/**
 * `programmatic` = a `.py` file calling rk built-ins or a custom `@criterion`.
 * `judge` = a `.toml` rubric driving an LLM or agent judge.
 */
export type CriterionKind = "programmatic" | "judge";

export interface JudgeRubric {
  /** `binary` or `likert`, per rewardkit's judge-criteria reference. */
  readonly type: "binary" | "likert";
  readonly judge: string;
  readonly prompt: string;
  readonly negated?: boolean;
}

export interface Criterion {
  readonly id: string;
  readonly statement: string;
  readonly kind: CriterionKind;
  readonly weight: number;
  /** Path inside the bundle's `tests/` tree, e.g. `tests/ledger/ties.py`. */
  readonly path: string;
  /**
   * Rewardkit subdirectory = named reward dimension. Top-level criteria
   * report a dimension of `""`.
   */
  readonly dimension: string;
  /** Built-in or custom reward function name (`rk.file_exists`, …). */
  readonly fn: string;
  /** Free-form per-function config, rendered as a key/value table. */
  readonly config: Readonly<Record<string, string | number | boolean>>;
  readonly rubric?: JudgeRubric;
  readonly shared?: boolean;
}

/** `tests/reward.toml` — how the dimension's criteria combine. */
export type Aggregation =
  | "weighted_mean"
  | "all_pass"
  | "any_pass"
  | "threshold"
  | "required_pass";

export interface CriteriaSet {
  readonly aggregation: Aggregation;
  readonly criteria: readonly Criterion[];
}

/* ── Trials + transcripts (Harbor TrialResult) ────────────────────────── */

export type StepKind = "setup" | "tool" | "think" | "final" | "error";

export interface TranscriptStep {
  readonly id: string;
  readonly kind: StepKind;
  readonly name: string;
  readonly detail: string;
  readonly durationMs: number;
  readonly tokens?: { readonly input: number; readonly output: number };
  readonly payload?: string;
}

export type TrialStatus = "queued" | "running" | "complete" | "error";

export interface Transcript {
  readonly trialId: string;
  readonly agent: string;
  readonly model: string;
  readonly status: TrialStatus;
  readonly startedAt: string;
  readonly durationMs: number;
  readonly costUsd: number;
  readonly steps: readonly TranscriptStep[];
}

/* ── Grades (rewardkit reward-details.json + our GT layer) ────────────── */

export interface GradeEntry {
  readonly criterionId: string;
  readonly score: number;
  readonly weight: number;
  /** Why it failed. Present only on failures — this is the actionable bit. */
  readonly failureReason?: string;
  /** Judge reasoning or a programmatic check's observation. */
  readonly note?: string;
  /** Human GT grade, when one has been captured (SPEC §5.2 calibration). */
  readonly groundTruth?: number;
}

export interface GradeReport {
  readonly trialId: string;
  readonly aggregation: Aggregation;
  /** Weighted total in [0,1]. */
  readonly total: number;
  readonly entries: readonly GradeEntry[];
}

export interface TrialSummary {
  readonly id: string;
  readonly taskId: string;
  readonly agent: string;
  readonly model: string;
  readonly status: TrialStatus;
  readonly score: number | null;
  readonly costUsd: number;
  readonly startedAt: string;
}
