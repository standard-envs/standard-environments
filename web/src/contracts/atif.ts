/**
 * ATIF-v1.7 — the Agent Trajectory Interchange Format (SPEC §8.4i, D21).
 *
 * Typed from real artifacts, not from the RFC prose, because the two agents
 * we have real runs for disagree inside the format's latitude and a viewer
 * that assumes either one breaks on the other:
 *
 *   • `observation` is a structured object from codex 0.147.0 and a JSON
 *     *string* from claude-code 2.1.234. Both parse; only one is an object.
 *   • per-step `metrics.cost_usd` is present on codex and absent on
 *     claude-code, which reports cost only in `final_metrics`.
 *   • `source: "system"` appears in codex trajectories and never in
 *     claude-code's.
 *   • `message` is a plain string in every real trajectory we hold — SPEC
 *     §8.4i calls this "the common case", so it is typed as the required
 *     shape and structured payloads arrive as an enrichment via `tool_calls`.
 *
 * Everything optional here is optional because some real agent omitted it.
 * Nothing is optional defensively.
 */

/** The roles a launch declares for its machine result; `execution_integrity`: people rank the outputs. */
export const MACHINE_RESULT_ROLES = ["task_score", "execution_integrity"] as const;
export type MachineResultRole = (typeof MACHINE_RESULT_ROLES)[number];

/** Who produced a step. `system`/`user` set the scene; `agent` is the run. */
export type AtifSource = "system" | "user" | "agent";

export interface AtifToolCall {
  readonly tool_call_id: string;
  readonly function_name: string;
  /** Already-parsed arguments. Shapes are per-tool and never uniform. */
  readonly arguments?: Readonly<Record<string, unknown>>;
  readonly extra?: Readonly<Record<string, unknown>> | null;
}

/** One tool result, keyed back to the call that produced it. */
export interface AtifObservationResult {
  readonly source_call_id: string;
  readonly content: string;
  readonly extra?: Readonly<Record<string, unknown>> | null;
}

/**
 * Codex writes this object; claude-code writes the same object JSON-encoded
 * into a string. `parseObservation` in `lib/atif.ts` normalises both.
 */
export type AtifObservation =
  | { readonly results?: readonly AtifObservationResult[] }
  | string
  | null;

export interface AtifStepMetrics {
  readonly prompt_tokens?: number | null;
  readonly completion_tokens?: number | null;
  readonly cached_tokens?: number | null;
  readonly cost_usd?: number | null;
  readonly extra?: Readonly<Record<string, unknown>> | null;
}

export interface AtifStep {
  /** Monotonic within a trajectory. The dedupe/resume key for live tailing. */
  readonly step_id: number;
  readonly source: AtifSource;
  /** ISO-8601, UTC. Absent on some steps of a trajectory still being written. */
  readonly timestamp?: string | null;
  readonly message?: string | null;
  /** The model's thinking, when the harness exposes it (414). */
  readonly reasoning_content?: string | null;
  readonly model_name?: string | null;
  readonly llm_call_count?: number | null;
  readonly tool_calls?: readonly AtifToolCall[] | null;
  readonly observation?: AtifObservation;
  readonly metrics?: AtifStepMetrics | null;
  readonly is_copied_context?: boolean | null;
  readonly extra?: Readonly<Record<string, unknown>> | null;
}

export interface AtifAgent {
  readonly name: string;
  readonly version?: string | null;
  readonly model_name?: string | null;
  readonly extra?: Readonly<Record<string, unknown>> | null;
}

export interface AtifFinalMetrics {
  readonly total_prompt_tokens?: number | null;
  readonly total_completion_tokens?: number | null;
  readonly total_cached_tokens?: number | null;
  readonly total_cost_usd?: number | null;
  readonly total_steps?: number | null;
  readonly extra?: Readonly<Record<string, unknown>> | null;
}

export interface AtifTrajectory {
  readonly extra?: Readonly<Record<string, unknown>> | null;
  readonly schema_version: string;
  readonly session_id?: string | null;
  readonly agent: AtifAgent;
  readonly steps: readonly AtifStep[];
  /** Absent while a trial is still running — its presence *is* completion. */
  readonly final_metrics?: AtifFinalMetrics | null;
}

/* ── verifier artifacts (rewardkit) ───────────────────────────────────── */

/**
 * One criterion's outcome from `reward-details.json`.
 *
 * `value` is the numeric score, `raw` the judge's literal answer ("yes"/"no").
 * Keeping both is not redundancy — a judge that answered "no" for a criterion
 * scoring 1.0 is a calibration bug, and collapsing them hides it.
 */
export interface RewardCriterion {
  readonly id: string;
  readonly name: string;
  readonly value: number;
  readonly raw?: string | number | null;
  readonly weight: number;
  readonly description?: string | null;
  readonly reasoning?: string | null;
}

export interface RewardJudge {
  readonly agent?: string | null;
  readonly model?: string | null;
  readonly timeout?: number | null;
  readonly mode?: string | null;
  readonly isolated?: boolean | null;
  readonly mcp_servers?: readonly unknown[] | null;
}

/** One named reward dimension — a `tests/` subdirectory, per SPEC §5.2. */
export interface RewardDimension {
  readonly score: number;
  readonly criteria?: readonly RewardCriterion[] | null;
  /** `agent` | `llm` | a programmatic kind. Drives how provenance renders. */
  readonly kind?: string | null;
  readonly judge?: RewardJudge | null;
  readonly judge_output?: string | null;
  /** The verifier's own remark, e.g. "no agent output; judge not invoked". */
  readonly note?: string | null;
}

/** `reward-details.json` — dimension name → its resolved detail. */
export type RewardDetails = Readonly<Record<string, RewardDimension>>;

/** `reward.json` — every dimension plus the aggregate under `reward`. */
export type RewardSummary = Readonly<Record<string, number>>;

/* ── the vendored record (see scripts/extract-trials.mjs) ─────────────── */

export interface RealTrialRecord {
  readonly id: string;
  readonly trialName: string;
  readonly taskName: string | null;
  readonly taskChecksum: string | null;
  readonly taskId: string | null;
  readonly taskDigest: string | null;
  readonly jobName: string;
  readonly startedAt: string | null;
  readonly finishedAt: string | null;
  readonly exceptionType: string | null;
  readonly trajectory: AtifTrajectory;
  readonly reward: RewardSummary | null;
  readonly rewardDetails: RewardDetails | null;
}

/** The bundled index. Small enough to ship; records are fetched on demand. */
export interface RealTrialIndexEntry {
  readonly id: string;
  readonly trialName: string;
  readonly taskName: string | null;
  readonly taskChecksum: string | null;
  readonly taskId: string | null;
  readonly taskDigest: string | null;
  readonly jobName: string;
  readonly agent: string;
  readonly agentVersion: string | null;
  readonly model: string | null;
  readonly schemaVersion: string | null;
  readonly stepCount: number;
  readonly toolCallCount: number;
  readonly startedAt: string | null;
  readonly finishedAt: string | null;
  readonly exceptionType: string | null;
  readonly reward: number | null;
  readonly dimensions: Readonly<Record<string, number>>;
  readonly costUsd: number | null;
  readonly bytes: number;
  readonly sha256: string;
}

/* ── the validity gate (SPEC §3.4, services/api ValidityGateRead) ─────── */

/**
 * Mirrors the server enum verbatim. SPEC's own note on it is the reason this
 * is not re-derived in the client: "deriving it three times is how three
 * surfaces end up disagreeing about whether a void trial is a zero".
 */
export type GateOutcome =
  | "void"
  | "not_run"
  | "nop_positive"
  | "oracle_below_one"
  | "checks_failed"
  | "passing";

/** Why the gate produced no trial at all. Harness-attributable, per §8.4d. */
export type GateError =
  | "reward_file_missing"
  | "image_unresolvable"
  | "verifier_failed"
  | "artifact_missing"
  | "judge_unavailable"
  | "timeout"
  | "container_crashed"
  | "credentials_failed"
  | "harness_error";

/**
 * `null` on a reward means the rung has not run, which is not the same as
 * having run and scored zero. Rendering NULL as 0.0 is the specific bug the
 * server's own docstring warns clients against.
 */
export interface GateResult {
  readonly taskId: string;
  readonly digest: string;
  readonly nopReward: number | null;
  readonly oracleReward: number | null;
  readonly nopExceptions: number | null;
  readonly oracleExceptions: number | null;
  /**
   * Public diagnostics are categorical by design. Internal runner/verifier
   * messages and quality notes may contain paths or credentials, so this
   * static-browser contract carries their enum/boolean shape and never their
   * raw text. The live API's safe schema-diagnostic categories are authoring
   * feedback and are deliberately not vendored into this snapshot.
   */
  readonly canaryPresent: boolean;
  readonly schemaValid: boolean;
  readonly qualityCheckPassed: boolean;
  readonly gateError: GateError | null;
  readonly checkedAt: string | null;
  readonly outcome: GateOutcome;
  readonly passed: boolean;
}

/* ── host-supplied envelopes (see src/modules/types.ts ResourceMap) ────── */

/** One trial's verifier output, exactly as the two files carry it. */
export interface VerifierArtifacts {
  readonly detailsError?: string | null;
  readonly evidenceInvalid?: boolean;
  readonly trialId: string;
  /** The task's declared grading method, not proof of which checks ran. */
  readonly gradingType?: string | null;
  readonly reward: RewardSummary | null;
  readonly rewardDetails: RewardDetails | null;
  /** Harbor exception type when the trial raised. Void iff reward is null. */
  readonly exceptionType: string | null;
  /** Why a trial scored 0: `no_answer`, the agent gave no output (166); `refusal`, the model refused the task. */
  readonly scoreReason?: "no_answer" | "refusal" | null;
  /** True when that no-answer still counts as a 0 because the agent produced output. */
  readonly noAnswerCounts?: boolean;
  /** 166: the platform failed the attempt before scoring (phase, code, detail). */
  readonly attemptFailure?: {
    readonly phase: "agent" | "verifier" | null;
    readonly code: string;
    readonly message: string | null;
    readonly retryable: boolean;
  } | null;
  /** A failed attempt's message (its submitter, or an admin unless owner-only), else its code's
   *  sentence; null when the code has none. */
  readonly failureReason?: string | null;
  /** Set when these results come from a succeeded regrade of the trial asked for. */
  readonly regrade?: { readonly jobId: string | null } | null;
  /** The launch's declared result role; the regraded trial's, when this is its regrade. */
  readonly machineResultRole?: MachineResultRole | null;
  /** Whether a review round can show this output: the launch kept a review and
   *  preparation has not ruled the run out. */
  readonly reviewEnabled?: boolean;
}

/**
 * Every graded trial of one task, across agents.
 *
 * Failure-mode analysis and the hint ladder both need the *spread*, not a
 * single run — SPEC §8.4d: "this is why failure-mode analysis runs over a
 * job (many trials, ideally several models) rather than a single run".
 */
export interface GradedTrial {
  readonly trialId: string;
  readonly agent: string;
  readonly model: string | null;
  readonly reward: RewardSummary | null;
  readonly rewardDetails: RewardDetails | null;
  readonly exceptionType: string | null;
}

export interface TaskTrials {
  readonly taskName: string;
  readonly trials: readonly GradedTrial[];
}
