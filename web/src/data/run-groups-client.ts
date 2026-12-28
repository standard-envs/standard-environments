import { retainedMetricsSchema, type RetainedMetrics } from "@/lib/retained-metrics";
import { z } from "zod";
import type { startShBody } from "./start-env-client";
import type { CredentialSource, JudgeSelectors, LaunchOptions } from "@/contracts";

import {
  runStatusSchema,
  sandboxStageSchema,
  type RunStatus,
  type SandboxStage,
} from "./runs-client";
import {
  ApiRequestError,
  credentialSourceWireSchema,
  judgeSelectorsWireSchema,
  launchRequestError,
  requestErrorDetail,
  sandboxBody,
  type ProvisioningModel,
} from "./client";

import {
  runSkillOverlayFromWire,
  runSkillOverlayWireSchema,
  type RunSkillOverlay,
} from "./run-skill-overlay";

import { API_BASE_URL } from "@/lib/api-base";
import { unrecordedReasonCountWireSchema } from "@/lib/leaderboard-unrecorded";

export const RUN_GROUP_RETRY_REASONS = [
  "rate_limit",
  "transient_provider_5xx",
  "sandbox_startup_loss",
  "worker_lease_loss",
  // 182: registered for the agent and grader phases (a grader-stage retry
  // regrades the retained agent output instead of re-running the agent).
  "capacity_unavailable",
  // 445: any failed run an operator reruns; never an automatic reason.
  "platform_failure",
  // A void or failed trial of a succeeded job; operator-only.
  "void_trial",
  // A trial its group's cancel stopped; rerun only by retrying that group.
  "cancelled_trial",
  "authentication_failure",
  "configuration_failure",
  "schema_failure",
  "task_contract_failure",
] as const;

export type RunGroupRetryReason = (typeof RUN_GROUP_RETRY_REASONS)[number];

export const OPERATOR_RUN_GROUP_RETRY_REASONS = [
  "rate_limit",
  "transient_provider_5xx",
  "sandbox_startup_loss",
  "worker_lease_loss",
  "capacity_unavailable",
  "platform_failure",
  "void_trial",
  "cancelled_trial",
] as const satisfies readonly RunGroupRetryReason[];

export type OperatorRunGroupRetryReason =
  (typeof OPERATOR_RUN_GROUP_RETRY_REASONS)[number];

const NO_OUTCOMES = { scored: 0, void: 0, unscored: 0, failed: 0 };

const outcomeCountsWireSchema = z.object({
  scored: z.number().int().nonnegative().default(0),
  void: z.number().int().nonnegative().default(0),
  unscored: z.number().int().nonnegative().default(0),
  failed: z.number().int().nonnegative().default(0),
});

const voidTrialWireSchema = z.object({
  trial_id: z.string().uuid(),
  exception_type: z.string().nullable().default(null),
  outcome: z.enum(["void", "failed"]),
  rerun: z.boolean().default(false),
  regrade: z.boolean().default(false),
  regraded: z.boolean().default(false),
});

/** A trial that raised or failed to grade, named so it can be opened. */
export interface VoidTrial {
  readonly trialId: string;
  readonly exceptionType: string | null;
  readonly outcome: "void" | "failed";
  /** A replacement already stands for it. */
  readonly rerun: boolean;
  /** Its agent produced output, so it is regraded from its trial page, not rerun. */
  readonly regrade: boolean;
  /** A completed regrade superseded it; its new grade counts instead. */
  readonly regraded: boolean;
}

/** Trials by outcome class. */
export interface TrialOutcomeCounts {
  readonly scored: number;
  readonly void: number;
  readonly unscored: number;
  readonly failed: number;
}

/** A void or failed trial from its API wire shape. */
const voidTrialFromWire = (wire: z.infer<typeof voidTrialWireSchema>): VoidTrial => ({
  trialId: wire.trial_id,
  exceptionType: wire.exception_type,
  outcome: wire.outcome,
  rerun: wire.rerun,
  regrade: wire.regrade,
  regraded: wire.regraded,
});

const childWireSchema = z.object({
  task_id: z.string().uuid(),
  task_name: z.string().nullable().optional().default(null),
  task_version: z.number().int().positive().nullable().optional().default(null),
  draft_revision_sequence: z.number().int().positive().nullable().optional().default(null),
  job_id: z.string().uuid(),
  current_job_id: z.string().uuid().nullable().optional().default(null),
  // No default: absent (an API one release behind) is not a job that names no task.
  current_job_task_id: z.string().uuid().nullable().optional(),
  status: runStatusSchema.nullable(),
  error: z.string().nullable().default(null),
  failure_stage: z
    .enum(["agent", "grader"])
    .nullable()
    .optional()
    .default(null),
  failure_reason: z.string().nullable().optional().default(null),
  failure_trial_id: z.string().uuid().nullable().optional().default(null),
  stage: sandboxStageSchema.nullable().optional().default(null),
  phase: z.enum(["agent", "grader"]).nullable().optional().default(null),
  // Optional so an API one release behind still parses.
  outcomes: outcomeCountsWireSchema.nullable().optional().default(NO_OUTCOMES),
  void_trials: z.array(voidTrialWireSchema).optional().default([]),
});

const progressWireSchema = z.object({
  queued_count: z.number().int().nonnegative().nullable(),
  running_count: z.number().int().nonnegative().nullable(),
  terminal_count: z.number().int().nonnegative().nullable(),
  succeeded_count: z.number().int().nonnegative().nullable(),
  failed_count: z.number().int().nonnegative().nullable(),
  cancelled_count: z.number().int().nonnegative().nullable(),
  placing_count: z.number().int().nonnegative().nullable().default(0),
  acquiring_capacity_count: z.number().int().nonnegative().nullable().default(0),
  booting_count: z.number().int().nonnegative().nullable().default(0),
  grading_count: z.number().int().nonnegative().nullable().default(0),
  // 428: the same partition, split by which VM (agent or grader) is in that
  // stage, counted per current execution; a running grader is grader_running_count.
  agent_placing_count: z.number().int().nonnegative().nullable().default(0),
  agent_acquiring_capacity_count: z.number().int().nonnegative().nullable().default(0),
  agent_booting_count: z.number().int().nonnegative().nullable().default(0),
  agent_running_count: z.number().int().nonnegative().nullable().default(0),
  grader_placing_count: z.number().int().nonnegative().nullable().default(0),
  grader_acquiring_capacity_count: z.number().int().nonnegative().nullable().default(0),
  grader_booting_count: z.number().int().nonnegative().nullable().default(0),
  grader_running_count: z.number().int().nonnegative().nullable().default(0),
});

const workbenchTargetsSchema = z.object({
  tasks: z.array(z.string().uuid()),
  jobs: z.record(z.string().uuid(), z.string().uuid()),
});

export const groupWireSchema = z.object({
  workbench_targets: workbenchTargetsSchema.nullish(),
  group_id: z.string().uuid(),
  dataset_id: z.string().uuid().nullable(),
  custom_benchmark_id: z.string().uuid().nullable().default(null),
  dataset_manifest_digest: z.string(),
  task_set_digest: z.string(),
  comparison_fingerprint: z
    .object({ version: z.string().min(1), digest: z.string().min(1) })
    .nullable(),
  comparison_id: z.string().uuid().nullable().optional().default(null),
  selected_task_count: z.number().int().positive(),
  total_task_count: z.number().int().positive().nullable(),
  target_count: z.number().int().positive(),
  n_attempts: z.number().int().positive(),
  planned_trial_count: z.number().int().positive(),
  submitted_by: z.string(),
  created_at: z.string().datetime({ offset: true }),
  cancel_requested_at: z.string().datetime({ offset: true }).nullable().optional().default(null),
  paused_at: z.string().datetime({ offset: true }).nullable().optional().default(null),
  environment: z.string(),
  trial_data_visible: z.boolean().optional().default(false),
  root_error: z.string().nullable().default(null),
  root_error_trial_id: z.string().uuid().nullable().optional().default(null),
  root_error_task_id: z.string().uuid().nullable().optional().default(null),
  max_concurrency: z.number().int().positive().nullable().optional().default(null),
  targets: z.array(
    z.object({
      harness: z.string(),
      harness_version: z.string().nullable().optional().default(null),
      model_name: z.string().nullable(),
      reasoning_effort: z.string().nullable().default(null),
      model_provider: z.string().nullable().default(null),
      credential_source: credentialSourceWireSchema.nullable().default(null),
      judge: judgeSelectorsWireSchema.nullable().default(null),
      lineup_digest: z.string().nullable().optional().default(null),
      seat_summary: z.array(z.object({
        seat_name: z.string(), role: z.string().nullable(), cli: z.string(), model: z.string().nullable(),
        reasoning: z.string().nullable(), harness_version: z.string().nullable(), gateway: z.string().nullable(),
        is_scripted: z.boolean(),
      })).optional().default([]),
    }),
  ),
  skill_overlay: runSkillOverlayWireSchema.nullable().optional().default(null),
  children: z.array(childWireSchema),
  progress: progressWireSchema,
  attempts: z.object({
    complete_count: z.number().int().nonnegative().nullable(),
    scored_count: z.number().int().nonnegative().nullable(),
    void_count: z.number().int().nonnegative().nullable(),
    unscored_count: z.number().int().nonnegative().nullable(),
    failed_count: z.number().int().nonnegative().nullable().optional().default(0),
    no_answer_count: z.number().int().nonnegative().nullable().optional().default(0),
    refusal_count: z.number().int().nonnegative().nullable().optional().default(0),
    total_count: z.number().int().nonnegative(),
  }),
  leaderboard_unrecorded: z.array(unrecordedReasonCountWireSchema).default([]),
  elapsed_seconds: z.number().nonnegative().nullable(),
  retained_metrics: retainedMetricsSchema.nullable().default(null),
  cost_usd: z.number().nonnegative().nullable(),
  harbor_aggregates: z.array(
    z.object({
      task_id: z.string().uuid(),
      job_id: z.string().uuid(),
      eval_name: z.string(),
      metrics: z.array(z.record(z.string(), z.number())),
      pass_at_k: z.record(z.string(), z.number()),
    }),
  ),
  quota_paced: z
    .object({
      metric: z.string().nullable(),
      headroom: z.number(),
      limit: z.number(),
      wave_size: z.number().int().nonnegative(),
      group_size: z.number().int().positive(),
      quota_console_url: z.string().nullable(),
    })
    .nullable()
    .optional()
    .default(null),
  stockout: z
    .object({
      machine_type: z.string(),
      region: z.string(),
      zones: z.array(z.string()),
      last_seen_at: z.string(),
      expires_in_seconds: z.number().optional(),
    })
    .nullable()
    .optional()
    .default(null),
});

const pageWireSchema = z.object({
  items: z.array(groupWireSchema),
  total: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
});

const cohortWireSchema = z.object({
  comparison_fingerprint: z.object({
    version: z.string().min(1),
    digest: z.string().min(1),
  }),
  contributor_count: z.number().int().positive(),
  run_count: z.number().int().positive(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
  members: z.array(
    z.object({
      group_id: z.string().uuid(),
      submitted_by: z.string(),
      created_at: z.string().datetime({ offset: true }),
    }),
  ),
});

const cohortIneligibleWireSchema = z.object({ ineligible_reason: z.string() }).strict();

const laneWireSchema = z.object({
  provider: z.string().min(1),
  label: z.string().min(1),
  description: z.string(),
  accepts_drafts: z.boolean(),
  sizes_boot_disk: z.boolean().default(false),
  takes_provisioning_model: z.boolean().default(false),
  supports_team_harness: z.boolean().default(false),
  supports_start_sh: z.boolean().default(false),
  ready: z.boolean(),
  can_prepare: z.boolean().optional().default(false),
  reason: z.string().nullable(),
});

const laneReadinessWireSchema = z.object({
  lanes: z.array(laneWireSchema),
});

export const lineageWireSchema = z.object({
  slot_id: z.string().uuid(),
  task_id: z.string().uuid(),
  task_ordinal: z.number().int().nonnegative(),
  target_ordinal: z.number().int().nonnegative(),
  sample_ordinal: z.number().int().nonnegative(),
  attempt_number: z.number().int().nonnegative(),
  job_id: z.string().uuid(),
  job_task_id: z.string().uuid().nullable().optional(),
  predecessor_job_id: z.string().uuid().nullable(),
  status: runStatusSchema,
  reason_code: z.enum(RUN_GROUP_RETRY_REASONS).nullable(),
  failure_reason: z.string().nullable(),
  operator_retry_reason: z.enum(OPERATOR_RUN_GROUP_RETRY_REASONS).nullable(),
  next_attempt_at: z.string().datetime({ offset: true }).nullable(),
  automatic_retry_decision: z.string().nullable(),
  automatic_retry_state: z.enum(["pending", "evaluated", "not_applicable"]),
  automatic_retry_error: z.string().nullable(),
  automatic_retry_evaluated_at: z.string().datetime({ offset: true }).nullable(),
  is_current: z.boolean(),
  job_outcomes: outcomeCountsWireSchema.optional().default(NO_OUTCOMES),
  void_trials: z.array(voidTrialWireSchema).optional().default([]),
  job_slot_count: z.number().int().positive().optional().default(1),
});

const lineagePageWireSchema = z.object({
  workbench_targets: workbenchTargetsSchema.optional(),
  items: z.array(lineageWireSchema),
  total: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
  next_cursor: z.string().nullable(),
});

const operatorRetryWireSchema = z.object({
  group_id: z.string().uuid(),
  affected_count: z.number().int().nonnegative(),
  created_count: z.number().int().nonnegative(),
  skipped_count: z.number().int().nonnegative(),
  replayed: z.boolean(),
  replacement_job_ids: z.array(z.string().uuid()),
  // 458: optional so an API one release behind still parses.
  skipped_reasons: z.record(z.string(), z.number().int().nonnegative()).optional().default({}),
  skipped_details: z.record(z.string(), z.number().int().nonnegative()).optional().default({}),
});

/** The newer task versions a retry state and a stored group row both carry; absent reads as none. */
const newerVersionTaskIdsWireSchema = z.array(z.string()).optional().default([]);

const operatorRetryStateWireSchema = z.object({
  can_run_again: z.boolean().optional().default(false),
  active_count: z.number().int().nonnegative(),
  pending_count: z.number().int().nonnegative(),
  retryable_count: z.number().int().nonnegative(),
  unavailable_count: z.number().int().nonnegative(),
  // 445: optional so an API one release behind still parses.
  recoverable_count: z.number().int().nonnegative().optional().default(0),
  regradable_count: z.number().int().nonnegative().optional().default(0),
  regrade_skipped_details: z.record(z.string(), z.number().int().nonnegative()).optional().default({}),
  regrade_on_newest: z.boolean().optional().default(false),
  void_rerun_count: z.number().int().nonnegative().optional().default(0),
  newer_version_task_ids: newerVersionTaskIdsWireSchema,
  retryable_estimated_usd: z.string().optional().default("0"),
});

const resultRecoveryWireSchema = z.object({
  group_id: z.string().uuid(),
  recovered_job_ids: z.array(z.string().uuid()),
});

export type { SandboxStage };

/** Which VM `stage` describes (428): a run group's agent and grader VMs each
 *  run their own placing/acquiring-capacity/booting/running journey. */
export type SandboxPhase = "agent" | "grader";

export interface RunGroupChild {
  readonly taskId: string;
  readonly taskName?: string | null;
  readonly taskVersion?: number | null;
  readonly draftRevisionSequence?: number | null;
  readonly jobId: string;
  /** The one current execution behind `status`; null when several are current. */
  readonly currentJobId: string | null;
  /** The task `currentJobId` ran, which a regrade on a newer version moves; null
   * once that version is deleted. */
  readonly currentJobTaskId?: string | null;
  readonly status: RunStatus | null;
  /** What a running child is doing right now; null when not running. */
  readonly stage?: SandboxStage | null;
  /** Which VM `stage` describes; null when `stage` is null. */
  readonly phase?: SandboxPhase | null;
  readonly error?: string | null;
  /** STA-67: the failed execution's own stage and reason (e.g. grader, verifier_not_scored). */
  readonly failureStage?: "agent" | "grader" | null;
  readonly failureReason?: string | null;
  /** STA-67: the trial whose stored text carries *error*; the only trial when one. */
  readonly failureTrialId?: string | null;
  /** The task's trials by outcome, net of reruns. */
  readonly outcomes?: TrialOutcomeCounts | null;
  /** The task's void trials not yet rerun. */
  readonly voidTrials?: readonly VoidTrial[];
}

export interface RunGroupProgress {
  readonly queuedCount: number | null;
  readonly runningCount: number | null;
  /** Partition of runningCount by sandbox stage; the rest are running agents. */
  readonly placingCount: number | null;
  readonly acquiringCapacityCount: number | null;
  readonly bootingCount: number | null;
  readonly gradingCount: number | null;
  /** 428: stage counts per current execution, split by which VM is in that
   *  stage; one task can report both its agent and its grader. */
  readonly agentPlacingCount: number | null;
  readonly agentAcquiringCapacityCount: number | null;
  readonly agentBootingCount: number | null;
  readonly agentRunningCount: number | null;
  readonly graderPlacingCount: number | null;
  readonly graderAcquiringCapacityCount: number | null;
  readonly graderBootingCount: number | null;
  readonly graderRunningCount: number | null;
  readonly terminalCount: number | null;
  readonly succeededCount: number | null;
  readonly failedCount: number | null;
  readonly cancelledCount: number | null;
}

/** Where a run group's tasks come from: a canonical publication or a custom benchmark. */
export type BenchmarkSource =
  | { readonly kind: "dataset"; readonly id: string }
  | { readonly kind: "custom"; readonly id: string };

/** A canonical publication as a run source. */
export function datasetSource(id: string): BenchmarkSource {
  return { kind: "dataset", id };
}

/** One of the caller's custom benchmarks as a run source. */
export function customBenchmarkSource(id: string): BenchmarkSource {
  return { kind: "custom", id };
}

/** The one request field that names the source; the other stays absent. */
export function sourceField(
  source: BenchmarkSource,
): { dataset_id: string } | { custom_benchmark_id: string } {
  return source.kind === "dataset"
    ? { dataset_id: source.id }
    : { custom_benchmark_id: source.id };
}

/** The benchmark page a source links to. */
export function sourceHref(source: BenchmarkSource): string {
  const id = encodeURIComponent(source.id);
  return source.kind === "dataset" ? `/benchmarks/${id}` : `/benchmarks/custom/${id}`;
}

/** Cache and storage key; a dataset keeps its bare id so existing keys hold. */
export function sourceKey(source: BenchmarkSource): string {
  return source.kind === "dataset" ? source.id : `custom:${source.id}`;
}

/** The source a stored run group ran over. */
export function runGroupSource(group: RunGroup): BenchmarkSource {
  return group.customBenchmarkId
    ? customBenchmarkSource(group.customBenchmarkId)
    : datasetSource(group.datasetId ?? "");
}

/** Whether a run group ran over this source. */
export function groupBelongsTo(group: RunGroup, source: BenchmarkSource): boolean {
  return source.kind === "dataset"
    ? group.datasetId === source.id
    : group.customBenchmarkId === source.id;
}

export interface RunGroup {
  readonly workbenchTargets?: z.infer<typeof workbenchTargetsSchema>;
  readonly groupId: string;
  readonly datasetId: string | null;
  readonly customBenchmarkId: string | null;
  readonly datasetManifestDigest: string;
  readonly taskSetDigest: string;
  readonly comparisonFingerprint: {
    readonly version: string;
    readonly digest: string;
  } | null;
  /** Shared by the sibling groups one comparison created. */
  readonly comparisonId: string | null;
  /** The uploaded skills every child injects; null runs the image's own. */
  readonly skillOverlay?: RunSkillOverlay | null;
  readonly selectedTaskCount: number;
  readonly totalTaskCount: number | null;
  readonly targetCount: number;
  readonly nAttempts: number;
  readonly plannedTrialCount: number;
  readonly submittedBy: string;
  readonly createdAt: string;
  /** Set by a group cancel: queued trials stopped; launched ones finish and grade. */
  readonly cancelRequestedAt?: string | null;
  /** Set while paused: queued trials and retries wait until a resume. */
  readonly pausedAt?: string | null;
  readonly environment: string;
  /** False when the read withholds values the viewer cannot derive from every trial. */
  readonly trialDataVisible: boolean;
  readonly rootError?: string | null;
  // Review (2026-11-19), shown invalid: a leading issue number is this file's
  // doc-comment idiom (`/** 458: …` below), which Code rule 1 says to match.
  /** #2281: the failed trial *rootError* came from, whose build log the error box opens. */
  readonly rootErrorTrialId?: string | null;
  /** STA-67: the failed child *rootError* came from; its trace names the task. */
  readonly rootErrorTaskId?: string | null;
  /** A user-set cap on concurrent trials for a subscription-routed run
   *  (429); pair with `progress.runningCount` for "N of M running". */
  readonly maxConcurrency?: number | null;
  readonly targets: readonly {
    readonly harness: string;
    /** The CLI release frozen at launch; null for an unpinned target. */
    readonly harnessVersion?: string | null;
    readonly modelName: string | null;
    /** Harbor's agent kwarg for this target's effort option (430). */
    readonly reasoningEffort: string | null;
    readonly modelProvider: string | null;
    /** The launch snapshot's credential tier; null until the worker launches. */
    readonly credentialSource: CredentialSource | null;
    readonly judge: JudgeSelectors | null;
    readonly lineupDigest?: string | null;
    readonly seatSummary?: readonly {
      readonly seatName: string; readonly role: string | null; readonly cli: string;
      readonly model: string | null; readonly reasoning: string | null;
      readonly harnessVersion: string | null; readonly gateway: string | null; readonly isScripted: boolean;
    }[];
  }[];
  readonly children: readonly RunGroupChild[];
  readonly progress: RunGroupProgress;
  readonly attempts: {
    readonly completeCount: number | null;
    readonly scoredCount: number | null;
    readonly voidCount: number | null;
    readonly unscoredCount: number | null;
    /** Attempts that failed before scoring (166); distinct from void. */
    readonly failedCount: number | null;
    /** Scored zeros the verifier never judged: no agent output (166). */
    readonly noAnswerCount: number | null;
    /** Scored attempts whose model refused the task. */
    readonly refusalCount: number | null;
    readonly totalCount: number;
  };
  readonly elapsedSeconds: number | null;
  readonly retainedMetrics?: RetainedMetrics | null;
  readonly costUsd: number | null;
  readonly harborAggregates: readonly {
    readonly taskId: string;
    readonly jobId: string;
    readonly evalName: string;
    readonly metrics: readonly Readonly<Record<string, number>>[];
    readonly passAtK: Readonly<Record<string, number>>;
  }[];
  /** Null when the group's placement decision has a full fit, or none yet (180). */
  readonly quotaPaced: {
    readonly metric: string | null;
    readonly headroom: number;
    readonly limit: number;
    readonly waveSize: number;
    readonly groupSize: number;
    readonly quotaConsoleUrl: string | null;
  } | null;
  /** Recent stock-outs in the decided region for the decided shape, else null. */
  readonly stockout: {
    readonly machineType: string;
    readonly region: string;
    readonly zones: readonly string[];
    readonly lastSeenAt: string;
    /** Seconds from the read until the oldest mark ages out; absent from an older API. */
    readonly expiresInSeconds?: number;
  } | null;
  /** Set on a group read from its stored Zero row, which carries no children: the two facts
   *  a collapsed row would otherwise derive from them. */
  readonly summaryFacts?: { readonly hasNonterminalChild: boolean; readonly hasAnalyzableSlots: boolean };
}

/** False only when every slot was cancelled, no retained trial completed and no slot was retried. */
export function hasAnalyzableSlots(group: Pick<RunGroup, "progress" | "attempts" | "children" | "summaryFacts" | "trialDataVisible">): boolean {
  if (!group.trialDataVisible) return false;
  if (group.summaryFacts) return group.summaryFacts.hasAnalyzableSlots;
  const p = group.progress;
  // `progress` folds each task's current executions into one status (cancelled outranks succeeded),
  // so completed trials and retried slots, whose earlier attempts stay in the lineage, are read separately.
  const retried = group.children.some((child) => child.currentJobId !== null && child.currentJobId !== child.jobId);
  return retried || (group.attempts.completeCount ?? 0) > 0 || (p.cancelledCount ?? 0) === 0
    || (p.succeededCount ?? 0) + (p.failedCount ?? 0) + (p.queuedCount ?? 0) + (p.runningCount ?? 0) > 0;
}

export interface RunGroupPage {
  readonly items: readonly RunGroup[];
  readonly total: number;
  readonly limit: number;
  readonly offset: number;
}

export interface RunGroupCohort {
  readonly fingerprint: {
    readonly version: string;
    readonly digest: string;
  };
  readonly contributorCount: number;
  readonly runCount: number;
  readonly limit: number;
  readonly offset: number;
  readonly members: readonly {
    readonly groupId: string;
    readonly submittedBy: string;
    readonly createdAt: string;
  }[];
}

/** One execution lane from the server registry; the UI never hard-codes them. */
export interface RunGroupLane {
  readonly provider: string;
  readonly label: string;
  readonly description: string;
  /** False when the lane structurally refuses an unreviewed draft subject
   *  (229d) -- the draft workbench must not offer it. */
  readonly acceptsDrafts: boolean;
  /** True when the lane boots a VM disk a launch may size (415). */
  readonly sizesBootDisk?: boolean;
  /** True when a launch may pick the lane's VM provisioning. */
  readonly takesProvisioningModel?: boolean;
  readonly supportsTeamHarness?: boolean;
  /** Whether a version that starts its own agents can run here. */
  readonly supportsStartSh?: boolean;
  readonly ready: boolean;
  readonly canPrepare?: boolean;
  readonly reason: string | null;
}

/** A finished group the cohort does not count, with the API's reason. */
export interface RunGroupCohortIneligible {
  readonly ineligibleReason: string;
}

export interface RunGroupLaneReadiness {
  readonly lanes: readonly RunGroupLane[];
}

export interface RunGroupAttemptExecution {
  readonly slotId: string;
  readonly taskId: string;
  readonly taskOrdinal: number;
  readonly targetOrdinal: number;
  readonly sampleOrdinal: number;
  readonly attemptNumber: number;
  readonly jobId: string;
  /** The task `jobId` ran (a newer-version regrade's differs from `taskId`); null
   * once that version is deleted. */
  readonly jobTaskId?: string | null;
  readonly predecessorJobId: string | null;
  readonly status: RunStatus;
  readonly reasonCode: RunGroupRetryReason | null;
  readonly failureReason: string | null;
  readonly operatorRetryReason: OperatorRunGroupRetryReason | null;
  readonly nextAttemptAt: string | null;
  readonly automaticRetryDecision: string | null;
  readonly automaticRetryState: "pending" | "evaluated" | "not_applicable";
  readonly automaticRetryError: string | null;
  readonly automaticRetryEvaluatedAt: string | null;
  readonly isCurrent: boolean;
  /** The execution's job: its trials by outcome, every void one, and the slots it ran. */
  readonly jobOutcomes: TrialOutcomeCounts;
  readonly voidTrials: readonly VoidTrial[];
  readonly jobSlotCount: number;
}

export interface RunGroupLineagePage {
  readonly workbenchTargets?: z.infer<typeof workbenchTargetsSchema>;
  readonly items: readonly RunGroupAttemptExecution[];
  readonly total: number;
  readonly limit: number;
  readonly nextCursor: string | null;
}

export interface RunGroupOperatorRetryResult {
  readonly groupId: string;
  readonly affectedCount: number;
  readonly createdCount: number;
  readonly skippedCount: number;
  readonly replayed: boolean;
  readonly replacementJobIds: readonly string[];
  /** 458: refusal reason to slot count; empty on an idempotent replay. */
  readonly skippedReasons: Readonly<Record<string, number>>;
  /** Each refusal's own text to its slot count; empty on an idempotent replay. */
  readonly skippedDetails: Readonly<Record<string, number>>;
}

export interface RunGroupOperatorRetryState {
  readonly canRunAgain: boolean;
  readonly activeCount: number;
  readonly pendingCount: number;
  readonly retryableCount: number;
  readonly unavailableCount: number;
  readonly recoverableCount: number;
  /** 458: the estimated cost of replacing every retryable slot. */
  readonly retryableEstimatedUsd: string;
  /** The retryable runs a regrade would grade again without running the agent. */
  readonly regradableCount: number;
  /** The runs Regrade withholds from that count, by the refusal a press would name. */
  readonly regradeSkippedDetails: Readonly<Record<string, number>>;
  /** Whether no such run grades an older version than its benchmark has. */
  readonly regradeOnNewest: boolean;
  /** The void or failed trials of succeeded jobs a rerun replaces; in `retryableCount`. */
  readonly voidRerunCount: number;
  /** The newer task ids Use latest version would run, in benchmark member order. */
  readonly newerVersionTaskIds: readonly string[];
}

/** What a rerun runs: the whole stored launch, or only failed tasks with a newer version. */
export type RunGroupRerunScope = "all" | "newer_versions";

/** A Use latest version press's idempotency key and the newer task ids it was made for. */
export interface LatestVersionKey {
  readonly key: string;
  readonly taskIds: string;
}

/** The key a Use latest version press sends: the kept one while it names the same newer
 *  tasks, so a lost response replays its run, else a fresh key for the tasks named now. */
export function latestVersionKey(kept: LatestVersionKey | undefined, taskIds: readonly string[]): LatestVersionKey {
  const named = [...taskIds].sort().join(" ");
  return kept?.taskIds === named ? kept : { key: crypto.randomUUID(), taskIds: named };
}

export interface RetryRunGroupFailuresInput {
  readonly idempotencyKey: string;
  readonly reasonCodes: readonly OperatorRunGroupRetryReason[];
  readonly maxReplacements: number;
  /** Omitted for a rerun; `regrade` grades the retained agent output again. */
  readonly action?: "regrade";
}

export interface SubmitRunGroupInput {
  readonly source: BenchmarkSource;
  readonly selection:
    | { readonly mode: "all" }
    | { readonly mode: "subset"; readonly taskIds: readonly string[] };
  readonly idempotencyKey: string;
  readonly run: {
    readonly agents?: readonly string[];
    /** Harness -> picked CLI release; a harness left out takes the newest. */
    readonly harnessVersions?: Readonly<Record<string, string>>;
    readonly models?: readonly string[];
    /** Launch options for the single native agent, applied to every child job. */
    readonly agentOptions?: LaunchOptions;
    readonly targets?: readonly {
      readonly harness: string;
      readonly providerModelId: string;
    }[];
    readonly teamLineup?: {
      readonly seats?: Readonly<Record<string, { readonly credential_id?: string; readonly harness?: string; readonly provider_model_id?: string; readonly gateway?: "litellm"; readonly options?: LaunchOptions; readonly compaction?: boolean }>>;
      readonly authored?: boolean;
      readonly profiles?: Readonly<Record<string, { readonly source: string; readonly model?: string; readonly reasoning?: string }>>;
      readonly uniform?: readonly string[];
      readonly mixed?: readonly Readonly<Record<string, string>>[];
      readonly axes?: readonly { readonly seats: readonly string[]; readonly choices: readonly string[] }[];
    };
    readonly profileCredentials?: Readonly<Record<string, string>>;
    readonly gateway?: "litellm";
    readonly nAttempts: number;
    /** User-set cap on concurrent trials for a run riding a subscription
     *  CLI's own rate limiter (429); every lane honours it. */
    readonly maxConcurrency?: number;
    /** Harness -> true compacts that agent at 90% of the window; left out is off. */
    readonly compaction?: Readonly<Record<string, true>>;
    /** 194: sent explicitly; server default is 1 when this is omitted. */
    readonly automaticRetryMaxRetries?: number;
    readonly credentialId?: string;
    readonly judgeCredentialId?: string;
    readonly env?: Readonly<Record<string, string>>;
    /** A lane provider from `fetchRunGroupLaneReadiness`. */
    readonly sandbox: string;
    /** GCP Batch boot disk in GB (415); absent takes the worker default. */
    readonly sandboxDiskGb?: number;
    /** Absent takes the deployment's default. */
    readonly sandboxProvisioningModel?: ProvisioningModel;
    /** Uploaded skills every child injects in place of the image's own. */
    readonly skillOverlayId?: string;
    readonly useActiveSkill?: boolean;
    /** Task version id -> how its own start.sh runs; it names every selected version or none. */
    readonly startSh?: Readonly<Record<string, NonNullable<ReturnType<typeof startShBody>>>>;
    /** Member task id -> the caller's draft revision that runs in its slot instead. */
    readonly taskDrafts?: Readonly<
      Record<string, { readonly draftId: string; readonly expectedRevisionId: string }>
    >;
  };
}

/** Remove trial-derived values before a list or old REST response reaches the UI. */
function withholdTrialData(group: RunGroup): RunGroup {
  return {
    ...group,
    trialDataVisible: false,
    rootError: null,
    rootErrorTrialId: null,
    rootErrorTaskId: null,
    children: group.children.map((child) => ({
      ...child,
      status: null,
      stage: null,
      phase: null,
      error: null,
      failureStage: null,
      failureReason: null,
      failureTrialId: null,
      outcomes: null,
      voidTrials: [],
    })),
    attempts: {
      ...group.attempts,
      completeCount: null,
      scoredCount: null,
      voidCount: null,
      unscoredCount: null,
      failedCount: null,
      noAnswerCount: null,
      refusalCount: null,
    },
    progress: {
      ...group.progress,
      queuedCount: null,
      runningCount: null,
      placingCount: null,
      acquiringCapacityCount: null,
      bootingCount: null,
      gradingCount: null,
      agentPlacingCount: null,
      agentAcquiringCapacityCount: null,
      agentBootingCount: null,
      agentRunningCount: null,
      graderPlacingCount: null,
      graderAcquiringCapacityCount: null,
      graderBootingCount: null,
      graderRunningCount: null,
      terminalCount: null,
      succeededCount: null,
      failedCount: null,
      cancelledCount: null,
    },
    elapsedSeconds: null,
    retainedMetrics: null,
    costUsd: null,
    harborAggregates: [],
    quotaPaced: null,
    stockout: null,
    ...(group.summaryFacts
      ? { summaryFacts: { hasNonterminalChild: false, hasAnalyzableSlots: false } }
      : {}),
  };
}

/** Map a run group's wire fields to its UI representation. */
export function fromWire(wire: z.infer<typeof groupWireSchema>): RunGroup {
  const group: RunGroup = {
    groupId: wire.group_id,
    datasetId: wire.dataset_id,
    customBenchmarkId: wire.custom_benchmark_id,
    datasetManifestDigest: wire.dataset_manifest_digest,
    taskSetDigest: wire.task_set_digest,
    comparisonFingerprint: wire.comparison_fingerprint,
    comparisonId: wire.comparison_id,
    workbenchTargets: wire.workbench_targets ?? undefined,
    skillOverlay: runSkillOverlayFromWire(wire.skill_overlay),
    selectedTaskCount: wire.selected_task_count,
    totalTaskCount: wire.total_task_count,
    targetCount: wire.target_count,
    nAttempts: wire.n_attempts,
    plannedTrialCount: wire.planned_trial_count,
    submittedBy: wire.submitted_by,
    createdAt: wire.created_at,
    cancelRequestedAt: wire.cancel_requested_at,
    pausedAt: wire.paused_at,
    environment: wire.environment,
    trialDataVisible: wire.trial_data_visible,
    rootError: wire.root_error,
    rootErrorTrialId: wire.root_error_trial_id,
    rootErrorTaskId: wire.root_error_task_id,
    maxConcurrency: wire.max_concurrency,
    targets: wire.targets.map((target) => ({
      harness: target.harness,
      harnessVersion: target.harness_version,
      modelName: target.model_name,
      reasoningEffort: target.reasoning_effort,
      modelProvider: target.model_provider,
      credentialSource: target.credential_source,
      judge: target.judge,
      lineupDigest: target.lineup_digest,
      seatSummary: target.seat_summary.map((seat) => ({
        seatName: seat.seat_name, role: seat.role, cli: seat.cli, model: seat.model,
        reasoning: seat.reasoning, harnessVersion: seat.harness_version, gateway: seat.gateway,
        isScripted: seat.is_scripted,
      })),
    })),
    children: wire.children.map((child) => ({
      taskId: child.task_id,
      taskName: child.task_name,
      taskVersion: child.task_version,
      draftRevisionSequence: child.draft_revision_sequence,
      jobId: child.job_id,
      currentJobId: child.current_job_id ?? null,
      currentJobTaskId: child.current_job_task_id,
      status: child.status,
      stage: child.stage ?? null,
      phase: child.phase ?? null,
      error: child.error,
      failureStage: child.failure_stage,
      failureReason: child.failure_reason,
      failureTrialId: child.failure_trial_id,
      outcomes: child.outcomes,
      voidTrials: child.void_trials.map(voidTrialFromWire),
    })),
    progress: {
      queuedCount: wire.progress.queued_count,
      runningCount: wire.progress.running_count,
      placingCount: wire.progress.placing_count,
      acquiringCapacityCount: wire.progress.acquiring_capacity_count,
      bootingCount: wire.progress.booting_count,
      gradingCount: wire.progress.grading_count,
      agentPlacingCount: wire.progress.agent_placing_count,
      agentAcquiringCapacityCount: wire.progress.agent_acquiring_capacity_count,
      agentBootingCount: wire.progress.agent_booting_count,
      agentRunningCount: wire.progress.agent_running_count,
      graderPlacingCount: wire.progress.grader_placing_count,
      graderAcquiringCapacityCount: wire.progress.grader_acquiring_capacity_count,
      graderBootingCount: wire.progress.grader_booting_count,
      graderRunningCount: wire.progress.grader_running_count,
      terminalCount: wire.progress.terminal_count,
      succeededCount: wire.progress.succeeded_count,
      failedCount: wire.progress.failed_count,
      cancelledCount: wire.progress.cancelled_count,
    },
    attempts: {
      completeCount: wire.attempts.complete_count,
      scoredCount: wire.attempts.scored_count,
      voidCount: wire.attempts.void_count,
      unscoredCount: wire.attempts.unscored_count,
      failedCount: wire.attempts.failed_count,
      noAnswerCount: wire.attempts.no_answer_count,
      refusalCount: wire.attempts.refusal_count,
      totalCount: wire.attempts.total_count,
    },
    elapsedSeconds: wire.elapsed_seconds,
    retainedMetrics: wire.retained_metrics,
    costUsd: wire.cost_usd,
    harborAggregates: wire.harbor_aggregates.map((aggregate) => ({
      taskId: aggregate.task_id,
      jobId: aggregate.job_id,
      evalName: aggregate.eval_name,
      metrics: aggregate.metrics,
      passAtK: aggregate.pass_at_k,
    })),
    quotaPaced: wire.quota_paced
      ? {
          metric: wire.quota_paced.metric,
          headroom: wire.quota_paced.headroom,
          limit: wire.quota_paced.limit,
          waveSize: wire.quota_paced.wave_size,
          groupSize: wire.quota_paced.group_size,
          quotaConsoleUrl: wire.quota_paced.quota_console_url,
        }
      : null,
    stockout: wire.stockout
      ? {
          machineType: wire.stockout.machine_type,
          region: wire.stockout.region,
          zones: wire.stockout.zones,
          lastSeenAt: wire.stockout.last_seen_at,
          expiresInSeconds: wire.stockout.expires_in_seconds,
        }
      : null,
  };
  // Review finding (restore details from a marker-less response) shown invalid: an old
  // server may return private trial data, so keep REST parsing fail-closed.
  return group.trialDataVisible ? group : withholdTrialData(group);
}

const storedSummarySchema = z.object({
  has_nonterminal_child: z.boolean(),
  has_analyzable_slots: z.boolean(),
  stockout: z
    .object({
      machine_type: z.string(),
      region: z.string(),
      marks: z.array(z.object({ zone: z.string(), observed_at: z.string() })),
      ttl_seconds: z.number(),
    })
    .nullable()
    .optional()
    .default(null),
}).passthrough();

/** The marks still alive at *now* (ms), reported as observed: `stockout_read` in the API. */
function agedStockout(stockout: NonNullable<z.infer<typeof storedSummarySchema>["stockout"]>, now: number) {
  // Review finding (PR 1567, clock skew): this ages marks on the browser's clock, so one minutes
  // off shows a stockout early or late. The warning only advises and may lag as a derived display;
  // a synced clock sits well inside a mark's 30-minute life, so no server time is carried.
  const ttl = stockout.ttl_seconds * 1000;
  const live = stockout.marks
    .filter((mark) => Date.parse(mark.observed_at) + ttl > now)
    .sort((a, b) => (a.zone < b.zone ? -1 : a.zone > b.zone ? 1 : 0));
  if (!live.length) return null;
  const seen = live.map((mark) => Date.parse(mark.observed_at));
  return {
    machine_type: stockout.machine_type,
    region: stockout.region,
    zones: live.map((mark) => mark.zone),
    last_seen_at: live[seen.indexOf(Math.max(...seen))].observed_at,
    expires_in_seconds: (Math.min(...seen) + ttl - now) / 1000,
  };
}

/** The part of a stored campaign group row the campaign page reads. */
const storedNewerSchema = z.object({
  trial_data_visible: z.boolean().optional().default(false),
  newer_version_task_ids: newerVersionTaskIdsWireSchema,
});

/** The newer task versions a stored group row names; none when it stores none. */
export function storedNewerVersions(summary: unknown): readonly string[] {
  const stored = storedNewerSchema.safeParse(summary);
  return stored.success && stored.data.trial_data_visible
    ? stored.data.newer_version_task_ids
    : [];
}

/** A group from its stored Zero row as of *now* (ms): no children, the stockout aged as REST
 *  ages it; null when the row does not parse, so REST answers instead. */
export function fromStoredSummary(summary: unknown, now: number): RunGroup | null {
  const stored = storedSummarySchema.safeParse(summary);
  if (!stored.success) return null;
  const { stockout, has_nonterminal_child, has_analyzable_slots, ...rest } = stored.data;
  const wire = groupWireSchema.safeParse({
    ...rest,
    skill_overlay: null,
    children: [],
    harbor_aggregates: [],
    stockout: stockout && agedStockout(stockout, now),
  });
  if (!wire.success) return null;
  const group = fromWire(wire.data);
  return {
    ...group,
    summaryFacts: {
      hasNonterminalChild: group.trialDataVisible && has_nonterminal_child,
      hasAnalyzableSlots: group.trialDataVisible && has_analyzable_slots,
    },
  };
}

/** One page of a source's groups over REST; *groupIds* narrows it to those the viewer may list. */
export async function fetchRunGroups(
  source: BenchmarkSource,
  page: { readonly limit?: number; readonly offset?: number; readonly groupIds?: readonly string[] } = {},
  signal?: AbortSignal,
): Promise<RunGroupPage> {
  const params = new URLSearchParams({
    ...sourceField(source),
    limit: String(Math.min(page.limit ?? 50, 200)),
    offset: String(page.offset ?? 0),
  });
  for (const groupId of page.groupIds ?? []) params.append("group_id", groupId);
  const response = await fetch(`${API_BASE_URL}/run-groups?${params}`, {
    signal,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiRequestError(`Run groups request failed with HTTP ${response.status}`, response.status);
  }
  const wire = pageWireSchema.parse(payload);
  return {
    items: wire.items.map(fromWire),
    total: wire.total,
    limit: wire.limit,
    offset: wire.offset,
  };
}

export async function fetchRunGroupLaneReadiness(
  signal?: AbortSignal,
): Promise<RunGroupLaneReadiness> {
  const response = await fetch(`${API_BASE_URL}/run-groups/readiness`, {
    signal,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiRequestError(
      requestErrorDetail(payload, response.status, "Run group"),
      response.status,
    );
  }
  const wire = laneReadinessWireSchema.parse(payload);
  return {
    lanes: wire.lanes.map((lane) => ({
      provider: lane.provider,
      label: lane.label,
      description: lane.description,
      acceptsDrafts: lane.accepts_drafts,
      sizesBootDisk: lane.sizes_boot_disk,
      takesProvisioningModel: lane.takes_provisioning_model,
      supportsTeamHarness: lane.supports_team_harness,
      supportsStartSh: lane.supports_start_sh,
      ready: lane.ready,
      canPrepare: lane.can_prepare,
      reason: lane.reason,
    })),
  };
}

export async function fetchRunGroup(
  groupId: string,
  signal?: AbortSignal,
): Promise<RunGroup> {
  const response = await fetch(`${API_BASE_URL}/run-groups/${groupId}`, {
    signal,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiRequestError(requestErrorDetail(payload, response.status, "Run group"), response.status);
  }
  return fromWire(groupWireSchema.parse(payload));
}

export async function fetchRunGroupCohort(
  groupId: string,
  page: { readonly limit?: number; readonly offset?: number } = {},
  signal?: AbortSignal,
): Promise<RunGroupCohort | RunGroupCohortIneligible> {
  const params = new URLSearchParams({
    limit: String(Math.min(page.limit ?? 50, 200)),
    offset: String(page.offset ?? 0),
    include_ineligible: "true",
  });
  const response = await fetch(
    `${API_BASE_URL}/run-groups/${groupId}/cohort?${params}`,
    { signal },
  );
  const payload: unknown = await response.json().catch(() => null);
  // Older APIs return 409 for this state.
  if (response.status === 409) {
    return { ineligibleReason: requestErrorDetail(payload, 409, "Run group") };
  }
  if (!response.ok) {
    throw new ApiRequestError(requestErrorDetail(payload, response.status, "Run group"), response.status);
  }
  if (payload !== null && typeof payload === "object" && "ineligible_reason" in payload) {
    return { ineligibleReason: cohortIneligibleWireSchema.parse(payload).ineligible_reason };
  }
  const wire = cohortWireSchema.parse(payload);
  return {
    fingerprint: {
      version: wire.comparison_fingerprint.version,
      digest: wire.comparison_fingerprint.digest,
    },
    contributorCount: wire.contributor_count,
    runCount: wire.run_count,
    limit: wire.limit,
    offset: wire.offset,
    members: wire.members.map((member) => ({
      groupId: member.group_id,
      submittedBy: member.submitted_by,
      createdAt: member.created_at,
    })),
  };
}

export async function fetchRunGroupLineage(
  groupId: string,
  page: { readonly limit?: number; readonly cursor?: string | null } = {},
  signal?: AbortSignal,
): Promise<RunGroupLineagePage> {
  const params = new URLSearchParams({
    limit: String(Math.min(page.limit ?? 50, 200)),
  });
  if (page.cursor) params.set("cursor", page.cursor);
  const response = await fetch(
    `${API_BASE_URL}/run-groups/${groupId}/lineage?${params}`,
    { signal },
  );
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiRequestError(`Run-group lineage request failed with HTTP ${response.status}`, response.status);
  }
  const wire = lineagePageWireSchema.parse(payload);
  return {
    workbenchTargets: wire.workbench_targets,
    items: wire.items.map((item) => ({
      slotId: item.slot_id,
      taskId: item.task_id,
      taskOrdinal: item.task_ordinal,
      targetOrdinal: item.target_ordinal,
      sampleOrdinal: item.sample_ordinal,
      attemptNumber: item.attempt_number,
      jobId: item.job_id,
      jobTaskId: item.job_task_id,
      predecessorJobId: item.predecessor_job_id,
      status: item.status,
      reasonCode: item.reason_code,
      failureReason: item.failure_reason,
      operatorRetryReason: item.operator_retry_reason,
      nextAttemptAt: item.next_attempt_at,
      automaticRetryDecision: item.automatic_retry_decision,
      automaticRetryState: item.automatic_retry_state,
      automaticRetryError: item.automatic_retry_error,
      automaticRetryEvaluatedAt: item.automatic_retry_evaluated_at,
      isCurrent: item.is_current,
      jobOutcomes: item.job_outcomes,
      voidTrials: item.void_trials.map(voidTrialFromWire),
      jobSlotCount: item.job_slot_count,
    })),
    total: wire.total,
    limit: wire.limit,
    nextCursor: wire.next_cursor,
  };
}

export async function fetchRunGroupRetryState(
  groupId: string,
  signal?: AbortSignal,
): Promise<RunGroupOperatorRetryState> {
  const response = await fetch(`${API_BASE_URL}/run-groups/${groupId}/retry-state`, {
    signal,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiRequestError(`Run-group retry state request failed with HTTP ${response.status}`, response.status);
  }
  const wire = operatorRetryStateWireSchema.parse(payload);
  return {
    canRunAgain: wire.can_run_again,
    activeCount: wire.active_count,
    pendingCount: wire.pending_count,
    retryableCount: wire.retryable_count,
    unavailableCount: wire.unavailable_count,
    recoverableCount: wire.recoverable_count,
    retryableEstimatedUsd: wire.retryable_estimated_usd,
    regradableCount: wire.regradable_count,
    regradeSkippedDetails: wire.regrade_skipped_details,
    regradeOnNewest: wire.regrade_on_newest,
    voidRerunCount: wire.void_rerun_count,
    newerVersionTaskIds: wire.newer_version_task_ids,
  };
}

/** One launch's `run` body, as the single-group, comparison and campaign routes take it. */
export function runBody(run: SubmitRunGroupInput["run"]) {
  return {
    ...(run.agents ? { agents: run.agents } : {}),
    ...(run.harnessVersions &&
    Object.keys(run.harnessVersions).length > 0
      ? { harness_versions: run.harnessVersions }
      : {}),
    ...(run.models ? { models: run.models } : {}),
    ...(run.agentOptions && Object.keys(run.agentOptions).length > 0
      ? { agent_options: run.agentOptions }
      : {}),
    ...(run.targets
      ? {
          targets: run.targets.map((target) => ({
            harness: target.harness,
            provider_model_id: target.providerModelId,
          })),
        }
      : {}),
    ...(run.teamLineup ? { team_lineup: run.teamLineup } : {}),
    ...(run.startSh ? { start_sh: run.startSh } : {}),
    ...(run.profileCredentials ? { profile_credentials: run.profileCredentials } : {}),
    ...(run.gateway ? { gateway: run.gateway } : {}),
    n_attempts: run.nAttempts,
    ...(run.maxConcurrency !== undefined
      ? { max_concurrency: run.maxConcurrency }
      : {}),
    ...(run.compaction && Object.keys(run.compaction).length > 0
      ? { compaction: run.compaction }
      : {}),
    automatic_retry: {
      max_retries: run.automaticRetryMaxRetries ?? 1,
    },
    ...(run.credentialId
      ? { credential_id: run.credentialId }
      : {}),
    ...(run.judgeCredentialId
      ? { judge_credential_id: run.judgeCredentialId }
      : {}),
    ...(run.env ? { env: run.env } : {}),
    ...(run.skillOverlayId ? { skill_overlay_id: run.skillOverlayId } : {}),
    ...(run.useActiveSkill ? { use_active_skill: true } : {}),
    ...(run.taskDrafts && Object.keys(run.taskDrafts).length > 0
      ? {
          task_drafts: Object.fromEntries(
            Object.entries(run.taskDrafts).map(([taskId, draft]) => [
              taskId,
              { draft_id: draft.draftId, expected_revision_id: draft.expectedRevisionId },
            ]),
          ),
        }
      : {}),
    sandbox: sandboxBody(run.sandbox, run.sandboxDiskGb, run.sandboxProvisioningModel),
  };
}

function selectionBody(selection: SubmitRunGroupInput["selection"]) {
  return selection.mode === "all"
    ? { mode: "all" }
    : { mode: "subset", task_ids: selection.taskIds };
}

/** What a comparison sets out to test; the server drops what its launcher cannot read. */
export interface ComparisonOrigin {
  readonly analysisId?: string;
  readonly issueId?: string;
}

export interface SubmitComparisonInput {
  readonly qaProposalId?: string;
  readonly origin?: ComparisonOrigin;
  readonly source: BenchmarkSource;
  readonly selection: SubmitRunGroupInput["selection"];
  readonly idempotencyKey: string;
  /** One launch per compared version; the server creates all of them or none. */
  readonly runs: readonly SubmitRunGroupInput["run"][];
}

export interface RunGroupComparison {
  readonly comparisonId: string;
  readonly groups: readonly RunGroup[];
}

const comparisonWireSchema = z.object({
  comparison_id: z.string().uuid(),
  groups: z.array(groupWireSchema).min(1),
});

/** Launch one comparison's sibling runs; `origin` names the report and issue they test. */
export async function submitComparison(
  input: SubmitComparisonInput,
): Promise<RunGroupComparison> {
  const response = await fetch(`${API_BASE_URL}/run-groups/comparisons`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      ...sourceField(input.source),
      selection: selectionBody(input.selection),
      idempotency_key: input.idempotencyKey,
      runs: input.runs.map(runBody),
      ...(input.qaProposalId ? { qa_proposal_id: input.qaProposalId } : {}),
      ...(input.origin ? { origin: { analysis_id: input.origin.analysisId, issue_id: input.origin.issueId } } : {}),
    }),
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw launchRequestError(payload, response.status, "Run group");
  }
  const wire = comparisonWireSchema.parse(payload);
  return { comparisonId: wire.comparison_id, groups: wire.groups.map(fromWire) };
}

export async function submitRunGroup(
  input: SubmitRunGroupInput,
): Promise<RunGroup> {
  return submitRunGroupBody({
    ...sourceField(input.source),
    selection: selectionBody(input.selection),
    idempotency_key: input.idempotencyKey,
    run: runBody(input.run),
  });
}

/** Post one run-group body as given; round completion sends the server's unchanged. */
export async function submitRunGroupBody(
  body: Record<string, unknown>,
): Promise<RunGroup> {
  const response = await fetch(`${API_BASE_URL}/run-groups`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw launchRequestError(payload, response.status, "Run group");
  }
  return fromWire(groupWireSchema.parse(payload));
}

/** One of a group's control actions; each returns the group as it now reads. */
async function controlRunGroup(
  groupId: string,
  action: "cancel" | "pause" | "resume",
): Promise<RunGroup> {
  const response = await fetch(`${API_BASE_URL}/run-groups/${groupId}/${action}`, {
    method: "POST",
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(requestErrorDetail(payload, response.status, "Run group"));
  }
  return fromWire(groupWireSchema.parse(payload));
}

/** Queued trials stop; launched trials finish and grade. */
export async function cancelRunGroup(groupId: string): Promise<RunGroup> {
  return controlRunGroup(groupId, "cancel");
}

/** Queued trials and retries wait; launched trials finish and grade. */
export async function pauseRunGroup(groupId: string): Promise<RunGroup> {
  return controlRunGroup(groupId, "pause");
}

/** A paused group's queued trials launch again. */
export async function resumeRunGroup(groupId: string): Promise<RunGroup> {
  return controlRunGroup(groupId, "resume");
}

/** A rerun HTTP error with its status, so a caller can tell a refusal from a lost response. */
export class RerunHttpError extends Error {
  /** A refusal's message and HTTP status. */
  constructor(message: string, readonly status: number) {
    super(message);
    this.name = "RerunHttpError";
  }
}

/** A new group from this group's stored launch over its current tasks, the failed ones
 * with a newer version, or one named newer task; the same key replays the same rerun. */
export async function rerunRunGroup(
  groupId: string,
  idempotencyKey: string,
  scope?: RunGroupRerunScope,
  newerTaskId?: string,
): Promise<RunGroup> {
  const response = await fetch(`${API_BASE_URL}/run-groups/${groupId}/rerun`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      idempotency_key: idempotencyKey,
      ...(scope === undefined ? {} : { scope }),
      ...(newerTaskId === undefined ? {} : { newer_task_id: newerTaskId }),
    }),
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new RerunHttpError(
      requestErrorDetail(payload, response.status, "Run group"),
      response.status,
    );
  }
  return fromWire(groupWireSchema.parse(payload));
}

/** 445: read finished results again for runs whose result processing failed; no VM runs. */
export async function recoverRunGroupResults(groupId: string): Promise<readonly string[]> {
  const response = await fetch(`${API_BASE_URL}/run-groups/${groupId}/recover-results`, {
    method: "POST",
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(requestErrorDetail(payload, response.status, "Run group"));
  }
  return resultRecoveryWireSchema.parse(payload).recovered_job_ids;
}

export async function retryRunGroupFailures(
  groupId: string,
  input: RetryRunGroupFailuresInput,
): Promise<RunGroupOperatorRetryResult> {
  const response = await fetch(`${API_BASE_URL}/run-groups/${groupId}/retry`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      idempotency_key: input.idempotencyKey,
      reason_codes: input.reasonCodes,
      max_replacements: input.maxReplacements,
      action: input.action,
    }),
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(requestErrorDetail(payload, response.status, "Run group"));
  }
  const wire = operatorRetryWireSchema.parse(payload);
  return {
    groupId: wire.group_id,
    affectedCount: wire.affected_count,
    createdCount: wire.created_count,
    skippedCount: wire.skipped_count,
    replayed: wire.replayed,
    replacementJobIds: wire.replacement_job_ids,
    skippedReasons: wire.skipped_reasons,
    skippedDetails: wire.skipped_details,
  };
}

const additionalGradingWireSchema = z.object({
  group_id: z.string().uuid(),
  dry_run: z.boolean(),
  replayed: z.boolean(),
  to_grade_count: z.number().int().nonnegative(),
  queued_count: z.number().int().nonnegative(),
  skipped_count: z.number().int().nonnegative(),
  refused_count: z.number().int().nonnegative(),
  job_ids: z.array(z.string().uuid()),
  skipped_reasons: z.record(z.string(), z.number().int().nonnegative()),
  refused_reasons: z.record(z.string(), z.number().int().nonnegative()),
  estimated_usd: z.string(),
});

export interface AddJudgeInput {
  idempotencyKey: string;
  /** The judge's reviewed selectors, `REWARDKIT_JUDGE` included. */
  env: Record<string, string>;
  judgeCredentialId?: string;
  /** Count and estimate only; queues nothing. */
  dryRun: boolean;
}

export interface AddJudgeResult {
  groupId: string;
  dryRun: boolean;
  replayed: boolean;
  toGradeCount: number;
  queuedCount: number;
  skippedCount: number;
  refusedCount: number;
  jobIds: string[];
  skippedReasons: Record<string, number>;
  refusedReasons: Record<string, number>;
  estimatedUsd: string;
}

/** Add a judge to one run group (`POST /run-groups/{id}/additional-gradings`): it grades the
 *  group's scored trials again without rerunning agents and never changes the counted score. */
export async function addJudgeToRunGroup(groupId: string, input: AddJudgeInput): Promise<AddJudgeResult> {
  const response = await fetch(`${API_BASE_URL}/run-groups/${groupId}/additional-gradings`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      idempotency_key: input.idempotencyKey,
      env: input.env,
      judge_credential_id: input.judgeCredentialId,
      dry_run: input.dryRun,
    }),
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(requestErrorDetail(payload, response.status, "Run group"));
  }
  const wire = additionalGradingWireSchema.parse(payload);
  return {
    groupId: wire.group_id, dryRun: wire.dry_run, replayed: wire.replayed, toGradeCount: wire.to_grade_count,
    queuedCount: wire.queued_count, skippedCount: wire.skipped_count, refusedCount: wire.refused_count, jobIds: wire.job_ids,
    skippedReasons: wire.skipped_reasons, refusedReasons: wire.refused_reasons, estimatedUsd: wire.estimated_usd,
  };
}
