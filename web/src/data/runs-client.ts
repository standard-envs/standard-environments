import { humanPreferenceFromWire, humanPreferenceWireSchema, type HumanPreference } from "@/lib/human-preference";
import { retainedMetricsSchema, type RetainedMetrics } from "@/lib/retained-metrics";
import { detailMessage } from "./request-detail";
/**
 * The runs seam — list, active, and bounded per-task batch reads.
 *
 * Same conventions as `client.ts` and `dataset-client.ts`: zod at the wire,
 * snake→camel at the boundary, an `AbortSignal` on every read.
 *
 * **This file is deliberately the only thing that knows the runs wire.** The
 * endpoints are being written by the API lane (139-A) in parallel with this
 * page, so the schemas below are written against the contract in the plan
 * rather than against a deployed route. Every field name the server owns is
 * either in `runWireSchema` or in `RUN_PARAM`, so reconciling a renamed field
 * against the landed router is an edit to this file and no other.
 *
 * Two liberties are taken beyond the plan's stated filter list
 * (`status`, `task_id`, `dataset`, `agent`, `since`), both because the ticket
 * requires them and neither can be honestly faked client-side:
 *
 *   • `q` — the free-text search of item 6's "searchable" table. Sent as a
 *     server filter for the same reason the corpus browser sends its own `q`
 *     to `GET /tasks`: a client-side pass over one page would disagree with
 *     `total` and make the count a lie.
 *   • `submitted_by` — the "mine only" narrowing. `GET /runs` serves every
 *     run the caller may see — own runs at any status, plus everyone's runs
 *     on PUBLIC (benchmark or published) tasks at any status, and nothing at
 *     all from private or unpublished tasks (principal, 2026-08-27) — so "my
 *     runs" is a filter over that set, not the absence of one.
 *
 * `trial_ids` is read as optional. A run's ingested trial is what the row
 * links to; when the server does not carry one the row falls back to the task,
 * which is the honest degradation rather than a dead link.
 */

import { z } from "zod";

import {
  runSkillOverlayFromWire,
  runSkillOverlayWireSchema,
  type RunSkillOverlay,
} from "./run-skill-overlay";

import { API_BASE_URL } from "@/lib/api-base";
import { unrecordedReasonCountWireSchema } from "@/lib/leaderboard-unrecorded";
import { displayModelName } from "@/lib/self-hosted";
import type { ZeroRunActiveArgs, ZeroRunCursor, ZeroRunListArgs, ZeroRunRow } from "@/lib/zero-run-types";

/** What a live or pre-flight-held job is doing right now; one list for every wire. */
const knownSandboxStageSchema = z.enum([
  "checking_images",
  "preparing_runner",
  "publishing",
  "placing",
  "acquiring_capacity",
  "booting",
  "running",
  "grading",
]);
// Known tone-map keys stay strings; Job, Run and RunGroupChild add null at the wire.
// Unknown stages become null below, and stageTone accepts null with a fallback.
export type SandboxStage = z.infer<typeof knownSandboxStageSchema>;
/** Keep rows readable when a newer API adds a stage this bundle cannot display. */
export const sandboxStageSchema = z.union([
  knownSandboxStageSchema,
  z.string().transform(() => null),
]);

/**
 * Every query-parameter name the server owns, in one place.
 *
 * Reconciliation against the landed router is this object plus the wire
 * schema below — the pages and hooks name only the camel-cased keys.
 */
export const RUN_PARAM = {
  status: "status",
  taskId: "task_id",
  allVersions: "all_versions",
  dataset: "dataset",
  customBenchmark: "custom_benchmark",
  grouped: "grouped",
  gradedOnly: "graded_only",
  agent: "agent",
  since: "since",
  submittedBy: "submitted_by",
  q: "q",
  sort: "sort",
  order: "order",
  limit: "limit",
  offset: "offset",
  cursor: "cursor",
} as const;

export const RUN_STATUSES = [
  "pending",
  "running",
  "succeeded",
  "failed",
  "cancelled",
] as const;

export type RunStatus = (typeof RUN_STATUSES)[number];
export const runStatusSchema = z.enum(RUN_STATUSES);

/** The two statuses `GET /runs/active` serves, named once. */
export const ACTIVE_RUN_STATUSES: ReadonlySet<RunStatus> = new Set<RunStatus>([
  "pending",
  "running",
]);

export function isActiveRunStatus(status: RunStatus): boolean {
  return ACTIVE_RUN_STATUSES.has(status);
}

/** Every status a run ends in. */
export const FINISHED_RUN_STATUSES: readonly RunStatus[] = RUN_STATUSES.filter(
  (status) => !isActiveRunStatus(status),
);

/** The server's sort keys (`routers/runs.py`); the first sorted list we serve. */
export type RunSort = "submitted_at" | "status" | "reward";
export type RunSortOrder = "asc" | "desc";

/** The server's own ceiling (`settings.max_page_size`); more is refused. */
export const MAX_RUN_PAGE = 200;

/** The runs one page of the table shows; the Zero window is one longer, so the extra row tells a next page exists. */
export const RUN_PAGE_SIZE = 50;

/* Reconciled against the landed RunRead (integration, 2026-08-27): the API
   serves task_org / dataset_id+dataset_name / agents[] / models[] /
   best_reward; this seam folds them onto the page-facing Run shape. */
/** Studio load settings by the API's names: text, or an argument list. */
const loadSettingsWireSchema = z.record(
  z.string(),
  z.union([z.string(), z.array(z.string())]),
);

export const evaluationConfigurationWireSchema = z.object({
  digest: z.string().regex(/^sha256:[0-9a-f]{64}$/),
  model_provider: z.string(),
  model_name: z.string(),
  model_quantization: z.string().nullable().default(null),
  model_parameters: z.record(z.string(), z.number()).nullable().default(null),
  model_load_settings: loadSettingsWireSchema.nullable().default(null),
  harness: z.string(),
  harness_version: z.string(),
  reasoning_effort: z.string(),
  // What to show for the request; absent from a page stored before the API sent it.
  effective_reasoning_effort: z.string().optional(),
  agent_options: z.record(z.string(), z.unknown()),
  judge: z.object({
    backend: z.string(),
    model: z.string(),
    effort: z.string(),
    model_quantization: z.string().nullable().default(null),
  }),
});

/** What an imported attempt's own record says; only its owner is sent one. */
const importedRunWireSchema = z.object({
  trial_id: z.string().uuid(),
  source_trial_id: z.string().uuid().nullable().default(null),
  // Text, not an enum: a label this bundle does not know still shows.
  label: z.string().nullable().default(null),
  version: z.number().int().nullable().default(null),
  executed: z.string().nullable().default(null),
  earned: z.number().nullable().default(null),
  available: z.number().nullable().default(null),
  models: z.array(z.string()).default([]),
  usage_usd: z.number().nullable().default(null),
  unpriced: z.number().int().nullable().default(null),
  comparison: z.string().nullable().default(null),
});

const trialSummaryWireSchema = z.object({
  started_at: z.string().datetime({ offset: true }).nullable(),
  finished_at: z.string().datetime({ offset: true }).nullable(),
  agent: z.string(),
  agent_version: z.string().nullable(),
  model: z.string().nullable(),
  reasoning_efforts: z.array(z.string()),
  n_input_tokens: z.number().nullable().optional(),
  n_cache_tokens: z.number().nullable().optional(),
  n_output_tokens: z.number().nullable().optional(),
  cost_usd: z.number().nullable(),
  retained_metrics: retainedMetricsSchema.nullable(),
  imported: importedRunWireSchema.nullable().optional(),
});

/** A visible authoritative trial's retained evidence, independent of its job totals. */
export type RunTrialSummary = z.infer<typeof trialSummaryWireSchema>;

const runWireSchema = z.object({
  job_id: z.string().uuid(),
  task_id: z.string().uuid().nullable().default(null),
  task_name: z.string().nullable().default(null),
  task_version: z.number().int().nullable().default(null),
  task_org: z.string().nullable().default(null),
  dataset_id: z.string().uuid().nullable().default(null),
  dataset_name: z.string().nullable().default(null),
  agents: z.array(z.string()).default([]),
  models: z.array(z.string()).default([]),
  reasoning_efforts: z.array(z.string()).default([]),
  model_quantization: z.string().nullable().default(null),
  model_sampling: z
    .record(z.string(), z.union([z.number(), z.string()]))
    .nullable()
    .default(null),
  model_load_settings: loadSettingsWireSchema.default({}),
  model_parallel_slots: z.number().int().positive().nullable().default(null),
  model_reasoning: z
    .object({
      supports: z.boolean().nullable().default(null),
      default_effort: z.string().nullable().default(null),
    })
    .nullable()
    .default(null),
  continuation: z
    .object({
      applied: z.array(z.string()).default([]),
      unsupported: z.array(z.string()).default([]),
    })
    .nullable()
    .default(null),
  skill_overlay: runSkillOverlayWireSchema.nullable().default(null),
  status: runStatusSchema,
  stage: sandboxStageSchema.nullable().optional().default(null),
  cancel_requested_at: z
    .string()
    .datetime({ offset: true })
    .nullable()
    .default(null),
  best_reward: z.number().nullable().default(null),
  has_dimension_scores: z.boolean().default(false),
  solved: z.boolean().nullable().default(null),
  human_preference: humanPreferenceWireSchema.nullable().default(null),
  n_input_tokens: z.number().nullable().default(null),
  n_cache_tokens: z.number().nullable().default(null),
  n_output_tokens: z.number().nullable().default(null),
  retained_metrics: retainedMetricsSchema.nullable().default(null),
  cost_usd: z.number().nullable().default(null),
  /**
   * Fully public on a public run (principal ruling 5, 2026-08-27): error text
   * and cost included, on a run against a benchmark or published task. A run
   * on a private or unpublished task is not served to strangers at all, so
   * there is no case where this arrives redacted-but-present by design. The
   * client renders whatever arrives and invents nothing.
   */
  last_error: z.string().nullable().default(null),
  failure_stage: z.enum(["agent", "grader"]).nullable().default(null),
  failure_reason: z.string().nullable().default(null),
  // Omitted only on pre-backfill rows; explicit null means no safe correlated trial.
  failure_trial_id: z.string().uuid().nullable().optional(),
  failure_retryable: z.boolean().nullable().default(null),
  can_retry_agent: z.boolean().optional(),
  retry_of_job_id: z.string().uuid().nullable().default(null),
  retry_of_trial_id: z.string().uuid().nullable().default(null),
  replaced_by_job_id: z.string().uuid().nullable().default(null),
  replaced_by_job_status: runStatusSchema.nullable().default(null),
  submitted_at: z.string().datetime({ offset: true }),
  started_at: z.string().datetime({ offset: true }).nullable().default(null),
  finished_at: z.string().datetime({ offset: true }).nullable().default(null),
  submitted_by: z.string().nullable().default(null),
  imported: importedRunWireSchema.nullable().default(null),
  trial_ids: z.array(z.string().uuid()).default([]),
  trial_rewards: z.record(z.string(), z.number().nullable()).default({}),
  trial_summaries: z.record(z.string(), trialSummaryWireSchema).default({}),
  trial_summaries_deferred: z.boolean().default(false),
  evaluation_configurations: z.array(evaluationConfigurationWireSchema).default([]),
  evaluation_configuration_unresolved_count: z.number().int().nonnegative().default(0),
  evaluation_configuration_unrecorded: z.array(unrecordedReasonCountWireSchema).default([]),
});

const runPageWireSchema = z.object({
  items: z.array(runWireSchema),
  total: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
  next_cursor: z.string().nullish(),
});

const configurationTotalWireSchema = z.object({
  task_id: z.string().uuid(),
  configuration_digest: z.string(),
  trial_count: z.number().int().nonnegative(),
  graded_count: z.number().int().nonnegative(),
  success_count: z.number().int().nonnegative(),
  best_reward: z.number().nullable(),
  best_trial_id: z.string().uuid().nullable(),
  pass_at_k: z.record(z.string(), z.number()),
});

const taskRunBatchWireSchema = z.object({
  tasks: z.array(z.object({
    task_id: z.string().uuid(),
    items: z.array(runWireSchema),
    has_more: z.boolean(),
    limit: z.number().int().positive(),
    offset: z.number().int().nonnegative(),
    configurations: z.array(configurationTotalWireSchema).default([]),
    individual_trials: z.array(z.string().uuid()).default([]),
    split_configurations: z.record(z.string(), z.string().nullable()).default({}),
    grade_counts: z.record(z.string(), z.number().int()).default({}),
    scores_updating: z.boolean().default(false),
    scores_stale: z.boolean().default(false),
  })),
});

/** An imported attempt's own facts, beside its run's. */
export interface ImportedRun {
  /** Its one trial, named even after a regrade empties the run's `trialIds`. */
  readonly trialId: string;
  /** The imported trial this one regrades. */
  readonly sourceTrialId: string | null;
  /** Why it is not an ordinary graded attempt: control, partial, regrade or ungraded. */
  readonly label: string | null;
  /** The digest of the task that ran, shown when no version has it. */
  readonly executed: string | null;
  readonly earned: number | null;
  readonly available: number | null;
  /** Spend the import recorded, for display only: never part of `costUsd`. */
  readonly usageUsd: number | null;
  readonly unpriced: number | null;
  /** The key of the totals it compares under; read it through `importedComparison`. */
  readonly comparison: string | null;
}

export interface Run {
  readonly jobId: string;
  readonly taskId: string | null;
  readonly taskName: string | null;
  /** Which version of the task ran; runs listed across versions show it. Null on an import no version matches. */
  readonly taskVersion: number | null;
  readonly org: string | null;
  /** The benchmark this run's task belongs to; the first aggregation level. */
  readonly dataset: string | null;
  readonly agent: string | null;
  readonly model: string | null;
  /** Submitted, registry-validated agent effort; independent of comparability. */
  readonly reasoningEfforts?: readonly string[];
  /** A self-hosted run's build and stated reasoning, frozen at submission. */
  readonly modelQuantization?: string;
  readonly modelReasoning?: SelfHostedReasoning;
  /** A self-hosted run's sampling, frozen at submission; absent is the server default. */
  readonly modelSampling?: Readonly<Record<string, number | string>>;
  /** A Studio run's load settings and lanes, frozen at submission. */
  readonly modelLoadSettings?: LoadSettings;
  readonly modelParallelSlots?: number;
  /** Set when the run continued until budget; absent is a single-turn run. */
  readonly continuation?: {
    readonly applied: readonly string[];
    readonly unsupported: readonly string[];
  };
  /** The uploaded skills the run injected; absent ran the image's own. */
  readonly skillOverlay?: RunSkillOverlay;
  readonly status: RunStatus;
  /** What a live or pre-flight-held job is doing right now (427, 422). */
  readonly stage?: SandboxStage | null;
  readonly cancelRequestedAt: string | null;
  /** A null overall reward can coexist with scored team dimensions. */
  readonly reward: number | null;
  readonly hasDimensionScores?: boolean;
  /** Whether any trial `reward` is drawn from is solved by its task's pass measure (RunRead.solved). */
  readonly solved?: boolean | null;
  /** The launch's declared result role and saved preference counts; null when no run group launched it. */
  readonly humanPreference?: HumanPreference | null;
  readonly retainedMetrics?: RetainedMetrics | null;
  readonly inputTokens?: number | null;
  readonly cachedTokens?: number | null;
  readonly outputTokens?: number | null;
  readonly costUsd: number | null;
  readonly lastError: string | null;
  readonly failureStage: "agent" | "grader" | null;
  readonly failureReason: string | null;
  readonly failureTrialId?: string | null;
  readonly failureRetryable: boolean | null;
  readonly canRetryAgent?: boolean;
  readonly retryOfJobId: string | null;
  readonly retryOfTrialId: string | null;
  readonly replacedByJobId: string | null;
  readonly replacedByJobStatus: RunStatus | null;
  readonly submittedAt: string;
  readonly startedAt: string | null;
  readonly finishedAt: string | null;
  /** Who submitted it. Compared against the viewer to decide "own run". */
  readonly submittedBy: string | null;
  /** Set when the run was imported rather than run here. */
  readonly imported?: ImportedRun;
  readonly trialIds: readonly string[];
  /** On task pages, grades shown separately and the digests of a mixed run's trials. */
  readonly individualTrials?: readonly string[];
  readonly splitConfigurations?: Readonly<Record<string, string | null>>;
  readonly trialRewards?: Readonly<Record<string, number | null>>;
  readonly trialSummaries?: Readonly<Record<string, RunTrialSummary>>;
  readonly trialSummariesDeferred?: boolean;
  readonly evaluationConfigurations?: readonly EvaluationConfiguration[];
  readonly evaluationConfigurationUnresolvedCount?: number;
}

export interface SelfHostedReasoning {
  readonly supports: boolean | null;
  readonly defaultEffort: string | null;
}

/** Studio load settings by the API's names: text, or an argument list. */
export type LoadSettings = Readonly<Record<string, string | readonly string[]>>;

export interface EvaluationConfiguration {
  readonly digest: string;
  readonly modelProvider: string;
  readonly modelName: string;
  readonly modelQuantization: string | null;
  /** A self-hosted model's frozen sampling and context window, by name. */
  readonly modelParameters?: Readonly<Record<string, number>> | null;
  /** A Studio model's KV cache type and extra arguments, when its load set either. */
  readonly modelLoadSettings?: LoadSettings | null;
  readonly harness: string;
  readonly harnessVersion: string;
  /** The request; match on it, and print `effortLabel` of this configuration instead. */
  readonly reasoningEffort: string;
  /** The level to show for the request: what the run group's logs say it ran at. */
  readonly effectiveReasoningEffort?: string;
  readonly agentOptions: Readonly<Record<string, unknown>>;
  readonly judge: {
    readonly backend: string;
    readonly model: string;
    readonly effort: string;
    readonly modelQuantization: string | null;
  };
}

/** Map the shared model fields without requiring evidence from a judge. */
export function evaluationModelConfigurationFromWire(
  wire: Omit<z.infer<typeof evaluationConfigurationWireSchema>, "judge">,
): Omit<EvaluationConfiguration, "judge"> {
  return {
    digest: wire.digest,
    modelProvider: wire.model_provider,
    modelName: wire.model_name,
    modelQuantization: wire.model_quantization,
    modelParameters: wire.model_parameters,
    modelLoadSettings: wire.model_load_settings,
    harness: wire.harness,
    harnessVersion: wire.harness_version,
    reasoningEffort: wire.reasoning_effort,
    effectiveReasoningEffort: wire.effective_reasoning_effort,
    agentOptions: wire.agent_options,
  };
}

/** Map a run's model configuration and its required judge. */
export function evaluationConfigurationFromWire(
  wire: z.infer<typeof evaluationConfigurationWireSchema>,
): EvaluationConfiguration {
  return {
    ...evaluationModelConfigurationFromWire(wire),
    judge: {
      backend: wire.judge.backend,
      model: wire.judge.model,
      effort: wire.judge.effort,
      modelQuantization: wire.judge.model_quantization,
    },
  };
}

export interface RunPage {
  readonly items: readonly Run[];
  /** REST's count of the list; a window read from Zero holds none and states the rows through its last one. */
  readonly total: number;
  readonly limit: number;
  readonly offset: number;
  /** The cursor row the next page starts after; only a window read from Zero holds one, and its presence is what says a next page exists. */
  readonly next?: ZeroRunCursor;
  /** REST's `/runs/active` cursor for the page after this one; null or absent on the last page. */
  readonly nextCursor?: string | null;
}

/** One task version's configuration totalled by the server over every visible run. */
export interface ConfigurationTotal {
  readonly taskId: string;
  readonly configurationDigest: string;
  readonly trialCount: number;
  readonly gradedCount: number;
  readonly successCount: number;
  readonly bestReward: number | null;
  readonly bestTrialId: string | null;
  /** Harbor's pass@k ladder, keyed by k. */
  readonly passAtK: Readonly<Record<string, number>>;
}

export interface TaskRunBatchPage {
  readonly items: readonly Run[];
  readonly hasMore: boolean;
  readonly limit: number;
  readonly offset: number;
  readonly configurations: readonly ConfigurationTotal[];
  /** Trials on this page graded more than once. */
  readonly gradeCounts: Readonly<Record<string, number>>;
  readonly scoresUpdating: boolean;
  readonly scoresStale: boolean;
}

/** The key a configuration total and a table group share. */
export function configurationTotalKey(taskId: string, digest: string): string {
  return `${taskId} ${digest}`;
}

export interface RunQuery {
  readonly status?: RunStatus | readonly RunStatus[];
  readonly taskId?: string;
  /** With `taskId`: the runs of every version of that task. */
  readonly allVersions?: boolean;
  readonly dataset?: string;
  readonly customBenchmark?: string;
  readonly grouped?: boolean;
  readonly gradedOnly?: boolean;
  readonly agent?: string;
  readonly since?: string;
  readonly submittedBy?: string;
  readonly q?: string;
  readonly sort?: RunSort;
  readonly order?: RunSortOrder;
  readonly limit?: number;
  readonly offset?: number;
  /** The `next_cursor` the page before gave: the page starts after the run it names. Only `/runs/active` reads it. */
  readonly cursor?: string;
}

export class RunRequestError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "RunRequestError";
  }
}

/**
 * Statuses that mean the route is not deployed yet.
 *
 * A *list* endpoint never 404s for an empty filter — an empty result is `200`
 * with `items: []` — so collapsing 404 here cannot hide "no runs match".
 * While the router is in flight this is what puts an `UnavailablePanel` on
 * screen naming the endpoint instead of a red error the reader cannot act on.
 */
const ROUTE_ABSENT: ReadonlySet<number> = new Set([404, 405, 501]);

/** A runs refusal as readable text, validation messages included, else its HTTP status. */
function errorDetail(payload: unknown, status: number): string {
  return detailMessage(payload) ?? `Runs request failed with HTTP ${status}`;
}

async function runsJson(
  path: string,
  signal?: AbortSignal,
  init: RequestInit = {},
): Promise<unknown> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    ...init,
    method: init.method ?? "GET",
    signal,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new RunRequestError(
      errorDetail(payload, response.status),
      response.status,
    );
  }
  return payload;
}

/**
 * `undefined` means "this route is not deployed"; everything else throws. `requireCursor`
 * refuses an answer without `next_cursor`, so an older server cannot end a walk early.
 */
async function runsPage(
  path: string,
  signal?: AbortSignal,
  requireCursor = false,
): Promise<RunPage | undefined> {
  let payload: unknown;
  try {
    payload = await runsJson(path, signal);
  } catch (error) {
    if (error instanceof RunRequestError && ROUTE_ABSENT.has(error.status)) {
      return undefined;
    }
    throw error;
  }
  const wire = runPageWireSchema.parse(payload);
  if (requireCursor && wire.next_cursor === undefined) {
    throw new Error("GET /runs/active sent no next_cursor: the API is older than this client");
  }
  return {
    items: wire.items.map(runFromWire),
    total: wire.total,
    limit: wire.limit,
    offset: wire.offset,
    ...(wire.next_cursor === undefined ? {} : { nextCursor: wire.next_cursor }),
  };
}

/** An import's own record as a run row or a trial summary carries it; undefined for a hosted one. */
export function importedFromWire(wire: z.infer<typeof importedRunWireSchema> | null | undefined): ImportedRun | undefined {
  return wire ? {
    trialId: wire.trial_id,
    sourceTrialId: wire.source_trial_id,
    label: wire.label,
    executed: wire.executed,
    earned: wire.earned,
    available: wire.available,
    usageUsd: wire.usage_usd,
    unpriced: wire.unpriced,
    comparison: wire.comparison,
  } : undefined;
}

function runFromWire(wire: z.infer<typeof runWireSchema>): Run {
  const { imported } = wire;
  return {
    jobId: wire.job_id,
    taskId: wire.task_id,
    taskName: wire.task_name,
    // An import is filed under the pushed task, so only its own record says which version ran.
    taskVersion: imported ? imported.version : wire.task_version,
    org: wire.task_org,
    /* Group by the human name, fall back to the id — a run whose task left
       its dataset still lands in a bucket rather than vanishing. */
    dataset: wire.dataset_name ?? wire.dataset_id,
    agent: wire.agents.join(RUN_LIST_JOIN) || null,
    model: (imported?.models.length ? imported.models : wire.models).join(RUN_LIST_JOIN) || null,
    reasoningEfforts: wire.reasoning_efforts,
    modelQuantization: wire.model_quantization ?? undefined,
    modelSampling: wire.model_sampling ?? undefined,
    modelLoadSettings:
      Object.keys(wire.model_load_settings).length > 0
        ? wire.model_load_settings
        : undefined,
    modelParallelSlots: wire.model_parallel_slots ?? undefined,
    modelReasoning: wire.model_reasoning
      ? {
          supports: wire.model_reasoning.supports,
          defaultEffort: wire.model_reasoning.default_effort,
        }
      : undefined,
    continuation: wire.continuation ?? undefined,
    skillOverlay: runSkillOverlayFromWire(wire.skill_overlay) ?? undefined,
    status: wire.status,
    stage: wire.stage ?? null,
    cancelRequestedAt: wire.cancel_requested_at,
    reward: wire.best_reward,
    hasDimensionScores: wire.has_dimension_scores,
    solved: wire.solved,
    humanPreference: humanPreferenceFromWire(wire.human_preference),
    retainedMetrics: wire.retained_metrics,
    inputTokens: wire.n_input_tokens,
    cachedTokens: wire.n_cache_tokens,
    outputTokens: wire.n_output_tokens,
    costUsd: wire.cost_usd,
    lastError: wire.last_error,
    failureStage: wire.failure_stage,
    failureReason: wire.failure_reason,
    failureTrialId: wire.failure_trial_id,
    failureRetryable: wire.failure_retryable,
    canRetryAgent: wire.can_retry_agent,
    retryOfJobId: wire.retry_of_job_id,
    retryOfTrialId: wire.retry_of_trial_id,
    replacedByJobId: wire.replaced_by_job_id,
    replacedByJobStatus: wire.replaced_by_job_status,
    submittedAt: wire.submitted_at,
    startedAt: wire.started_at,
    finishedAt: wire.finished_at,
    submittedBy: wire.submitted_by,
    imported: importedFromWire(imported),
    trialIds: wire.trial_ids,
    trialRewards: wire.trial_rewards,
    trialSummaries: wire.trial_summaries,
    trialSummariesDeferred: wire.trial_summaries_deferred,
    evaluationConfigurations: wire.evaluation_configurations.map(
      evaluationConfigurationFromWire,
    ),
    evaluationConfigurationUnresolvedCount: wire.evaluation_configuration_unresolved_count,
  };
}

/** The comparison an import counts under, by the server's sample rule (`scored_import`); null when it only stands alone. */
export function importedComparison(run: Run): string | null {
  // Review finding shown invalid: `trialIds` holds only authoritative trials, and `outcome_class` is always
  // scored here. An exception fails the run unless its grade counts, and then none is stored; a reward error
  // leaves no points and so no comparison; a failed attempt loses its reward (`results.py`, `read_attempt`).
  const counts = run.trialIds.length > 0 && run.status === "succeeded" && run.reward !== null && run.solved != null;
  return counts ? run.imported?.comparison ?? null : null;
}

/** A stored run row read as the run REST returns for it; `canRetryAgent` stays unknown here, as the row holds no viewer. */
export function runFromZeroRow(stored: ZeroRunRow): Run {
  const run = runFromWire(runWireSchema.parse(stored.row));
  const part = stored.preferenceParts?.[0];
  const preference = part && z.object({ human_preference: humanPreferenceWireSchema.nullable() }).parse(part.preference);
  return { ...run, ...(preference ? { humanPreference: humanPreferenceFromWire(preference.human_preference) } : {}), canRetryAgent: undefined };
}

/** The cursor a page after this stored row starts from: the row's id and the values every sort reads. */
export function zeroRunCursor({ jobId, submittedAt, statusRank, hasReward, bestReward }: ZeroRunRow): ZeroRunCursor {
  return { jobId, submittedAt, statusRank, hasReward, bestReward };
}

/** Each REST sort key as the stored columns name it. */
const ZERO_SORT = { submitted_at: "submittedAt", status: "status", reward: "reward" } as const satisfies Record<RunSort, string>;

/** The scope REST narrows by, as Zero takes it; undefined where REST must answer (both benchmarks, every version of a task, an id that is not a UUID). */
function zeroScope(query: RunQuery): NonNullable<ZeroRunListArgs["scope"]> | undefined {
  const { taskId, allVersions, dataset, customBenchmark, grouped } = query;
  const ids = [taskId, dataset, customBenchmark].filter((id): id is string => !!id);
  if ((taskId && allVersions) || (dataset && customBenchmark) || !ids.every((id) => z.string().uuid().safeParse(id).success)) return undefined;
  const scope: NonNullable<ZeroRunListArgs["scope"]> = {};
  if (taskId) scope.taskId = taskId;
  if (dataset) scope.datasetId = dataset;
  if (customBenchmark) scope.customBenchmarkId = customBenchmark;
  if (grouped !== undefined) scope.grouped = grouped;
  return scope;
}

/** What `runs.list` takes for one page of a RunQuery after the cursor row; undefined where the replica takes no such query (a search, another page size, an offset, a `since` it would refuse). */
export function runListZeroArgs(query: RunQuery, start?: ZeroRunCursor): ZeroRunListArgs | undefined {
  const scope = zeroScope(query);
  const since = query.since ? Date.parse(query.since) : undefined;
  if (!scope || query.q || query.offset || (query.limit ?? RUN_PAGE_SIZE) !== RUN_PAGE_SIZE || (since !== undefined && Number.isNaN(since))) return undefined;
  const args: ZeroRunListArgs = { scope };
  const statuses = [query.status ?? []].flat();
  if (statuses.length) args.statuses = statuses;
  if (since !== undefined) args.since = since;
  if (query.submittedBy) args.submittedBy = query.submittedBy;
  if (query.agent) args.agent = query.agent;
  if (query.gradedOnly) args.gradedOnly = true;
  if (query.sort) args.sort = ZERO_SORT[query.sort];
  if (query.order) args.order = query.order;
  if (start) args.start = start;
  return args;
}

/** Whether the query reads one page of the runs in flight: a page size, an offset or a cursor, none of which the replica lists. */
function pagesInFlight(query: RunQuery): boolean {
  return query.limit !== undefined || Boolean(query.offset) || query.cursor !== undefined;
}

/** What `runs.active` takes for a RunQuery, the fields `/runs/active` reads; undefined where the replica takes no such query (a search, a page size, an offset or a cursor). */
export function runActiveZeroArgs(query: RunQuery): ZeroRunActiveArgs | undefined {
  const scope = zeroScope(query);
  if (!scope || query.q || pagesInFlight(query)) return undefined;
  return query.submittedBy ? { scope, submittedBy: query.submittedBy } : { scope };
}

/** What REST's 422 says for both benchmark filters, which no route lists. */
const BOTH_BENCHMARKS = new RunRequestError("filter by dataset or custom_benchmark, not both", 422);
/** The page the table lists is always 50 runs, so another size is no query to ask. */
const LIST_PAGE_SIZE = new Error(`The runs list shows ${RUN_PAGE_SIZE} runs a page.`);
/** A page after the first starts after the last run of the page before it, or is REST's page after one REST gave. */
const LIST_PAGE_START = new Error("A page after the first starts after the last run of the page before.");
/** The runs in flight are one set, with no page size or offset. */
const ACTIVE_PAGED = new Error("The runs in flight are listed all at once.");

/** Why the page asks nothing for a list query: both benchmarks, or, with a replica to list its filters, another page size or a later page given no start; a `null` start is REST's. */
export function runListRefusal(query: RunQuery, start: ZeroRunCursor | null | undefined, replica: boolean): Error | undefined {
  if (query.dataset && query.customBenchmark) return BOTH_BENCHMARKS;
  // With no replica REST is the only reader, page size and offset included.
  if (!replica) return undefined;
  // A search, every version of a task and the like are the filters REST still answers, page and all.
  if (!runListZeroArgs({ ...query, limit: undefined, offset: undefined })) return undefined;
  if ((query.limit ?? RUN_PAGE_SIZE) !== RUN_PAGE_SIZE) return LIST_PAGE_SIZE;
  // A null start is the page after one REST gave, as a mounted replica's fallback pages (a row it cannot parse, a revoked window).
  return query.offset && start === undefined ? LIST_PAGE_START : undefined;
}

/** Why the page asks nothing for an in-flight query: both benchmarks, or, with a replica to list its scope, a page size, an offset or a cursor. */
export function runActiveRefusal(query: RunQuery, replica: boolean): Error | undefined {
  if (query.dataset && query.customBenchmark) return BOTH_BENCHMARKS;
  return replica && zeroScope(query) && !query.q && pagesInFlight(query) ? ACTIVE_PAGED : undefined;
}

/** The filters `GET /runs` reads, as the server reads them. */
function runFilterParams(query: RunQuery): URLSearchParams {
  const params = new URLSearchParams();
  for (const status of [query.status ?? []].flat()) params.append(RUN_PARAM.status, status);
  if (query.taskId) params.set(RUN_PARAM.taskId, query.taskId);
  if (query.taskId && query.allVersions) params.set(RUN_PARAM.allVersions, "true");
  if (query.dataset) params.set(RUN_PARAM.dataset, query.dataset);
  if (query.customBenchmark) {
    params.set(RUN_PARAM.customBenchmark, query.customBenchmark);
  }
  if (query.grouped !== undefined) {
    params.set(RUN_PARAM.grouped, String(query.grouped));
  }
  if (query.gradedOnly) params.set(RUN_PARAM.gradedOnly, "true");
  if (query.agent) params.set(RUN_PARAM.agent, query.agent);
  if (query.since) params.set(RUN_PARAM.since, query.since);
  if (query.submittedBy) params.set(RUN_PARAM.submittedBy, query.submittedBy);
  if (query.q) params.set(RUN_PARAM.q, query.q);
  return params;
}

/** Exported so the page and its tests build the same string the server reads. */
export function runQueryString(query: RunQuery): string {
  const params = runFilterParams(query);
  if (query.sort) params.set(RUN_PARAM.sort, query.sort);
  if (query.order) params.set(RUN_PARAM.order, query.order);
  params.set(RUN_PARAM.limit, String(Math.min(query.limit ?? RUN_PAGE_SIZE, MAX_RUN_PAGE)));
  params.set(RUN_PARAM.offset, String(query.offset ?? 0));
  return params.toString();
}

/** The `/runs/active` query: the filters both routes read, plus the cursor only that route reads. */
function activeQueryString(query: RunQuery): string {
  const params = new URLSearchParams(runQueryString(query));
  if (query.cursor) params.set(RUN_PARAM.cursor, query.cursor);
  return params.toString();
}

/**
 * One page of the runs this viewer may see.
 *
 * Filtering, sorting, and paging are all the server's — the client owns the
 * controls and nothing else, so `total` never disagrees with what is on
 * screen.
 */
export function fetchRuns(
  query: RunQuery = {},
  signal?: AbortSignal,
): Promise<RunPage | undefined> {
  return runsPage(`/runs?${runQueryString(query)}`, signal);
}

/** Load one bounded chunk of explicitly expanded trial details. */
export async function fetchRunTrialSummaries(
  trialIds: readonly string[], signal?: AbortSignal,
): Promise<Readonly<Record<string, RunTrialSummary>>> {
  return z.record(z.string(), trialSummaryWireSchema).parse(await runsJson("/runs/trial-summaries", signal, {
    method: "POST", headers: { "content-type": "application/json" },
    body: JSON.stringify({ trial_ids: trialIds }),
  }));
}

/** Previews only the selected terminal jobs and binds the server's guarded deletion token. */
export async function previewOwnerRunDeletion(jobIds: string[]) {
  return z
    .object({
      preview_token: z.string(),
      job_ids: z.array(z.string()),
      expires_at: z.string(),
    })
    .parse(await runsJson("/runs/delete/preview", undefined, {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ job_ids: jobIds }),
    }));
}

/** Deletes only the previewed owner jobs; failed outcomes remain visible for retry. */
export async function deleteOwnerRuns(previewToken: string) {
  return z
    .object({
      purge_id: z.string(),
      deleted_job_ids: z.array(z.string()),
      failed_job_ids: z.array(z.string()),
    })
    .parse(await runsJson("/runs/delete", undefined, {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ preview_token: previewToken }),
    }));
}

/** A graded page for many tasks, served by one database-backed request. */
export async function fetchTaskRunBatch(
  taskIds: readonly string[],
  limit: number,
  signal?: AbortSignal,
  offset = 0,
): Promise<ReadonlyMap<string, TaskRunBatchPage> | undefined> {
  let payload: unknown;
  try {
    payload = await runsJson("/runs/by-tasks", signal, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ task_ids: taskIds, limit, offset }),
    });
  } catch (error) {
    if (error instanceof RunRequestError && ROUTE_ABSENT.has(error.status)) {
      return undefined;
    }
    throw error;
  }
  const wire = taskRunBatchWireSchema.parse(payload);
  return new Map(
    wire.tasks.map((page) => [page.task_id, {
      items: page.items.map((item) => ({
        ...runFromWire(item),
        individualTrials: item.trial_ids.filter((id) => page.individual_trials.includes(id)),
        splitConfigurations: page.split_configurations,
      })),
      hasMore: page.has_more,
      limit: page.limit,
      offset: page.offset,
      configurations: page.configurations.map((total) => ({
        taskId: total.task_id,
        configurationDigest: total.configuration_digest,
        trialCount: total.trial_count,
        gradedCount: total.graded_count,
        successCount: total.success_count,
        bestReward: total.best_reward,
        bestTrialId: total.best_trial_id,
        passAtK: total.pass_at_k,
      })),
      gradeCounts: page.grade_counts,
      scoresUpdating: page.scores_updating,
      scoresStale: page.scores_stale,
    }]),
  );
}

/**
 * Every pending or running run visible to this viewer, others' included.
 *
 * "For user runs they should be global while running" (principal, item 3):
 * a stranger's running job on a public task is an activity row — status,
 * task, agent — and the server decides how much of it to serve. A run on a
 * private or unpublished task is never global, at any status. The client
 * never widens either rule.
 */
export function fetchActiveRuns(
  query: RunQuery = {},
  signal?: AbortSignal,
): Promise<RunPage | undefined> {
  /* /runs/active ignores sort/order/status/since — send only what it reads
     (PR 102). */
  const active: RunQuery = {
    taskId: query.taskId,
    dataset: query.dataset,
    customBenchmark: query.customBenchmark,
    grouped: query.grouped,
    submittedBy: query.submittedBy,
    q: query.q,
    limit: query.limit,
    offset: query.offset,
    cursor: query.cursor,
  };
  // A limit, an offset or a cursor each reads one page; the caller continues from that page's nextCursor.
  if (pagesInFlight(query)) {
    return runsPage(`/runs/active?${activeQueryString(active)}`, signal, true);
  }
  return everyActiveRun(active, signal);
}

/** The whole in-flight set, as Zero's `runs.active` lists it, read in pages of the server's largest; a run met twice counts once. */
async function everyActiveRun(active: RunQuery, signal?: AbortSignal): Promise<RunPage | undefined> {
  const items: Run[] = [];
  const seen = new Set<string>();
  // Each page starts after the run the server's `next_cursor` names; a null cursor is the last page.
  // Review (#2004, Codex security), shown invalid: bounding this read is a cap with no recorded incident, which Code rule 12
  // forbids; Zero's `runs.active` lists the same whole set, so the fallback adds no reach the replica lacks.
  // Review (round 1), shown invalid: the cursor always advances (it names the last row fetched, and the next page
  // starts strictly after it), so a repeated cursor needs a server defect; an abort reaches the fetch through `signal`.
  let cursor: string | undefined;
  for (;;) {
    const page = await runsPage(`/runs/active?${activeQueryString({ ...active, limit: MAX_RUN_PAGE, cursor })}`, signal, true);
    if (!page) return undefined;
    for (const run of page.items) {
      if (seen.has(run.jobId)) continue;
      seen.add(run.jobId);
      items.push(run);
    }
    if (!page.nextCursor) return { items, total: items.length, limit: items.length, offset: 0 };
    cursor = page.nextCursor;
  }
}

/** How a run row joins several agents or models into one label. */
const RUN_LIST_JOIN = " + ";

/** A run's model label with each self-hosted member shown by its bare name. */
export function displayRunModels(model: string | null | undefined): string | null {
  return model ? model.split(RUN_LIST_JOIN).map((name) => displayModelName(name)).join(RUN_LIST_JOIN) : null;
}

/** Whether a graded run shows as passing: its task's pass measure when the API says,
 *  else full marks (a grader with no pass dimension, or a bundled corpus run). */
export function passes(reward: number, solved: boolean | null | undefined): boolean {
  return solved ?? reward >= 1;
}
