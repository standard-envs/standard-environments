import { humanPreferenceWireSchema } from "@/lib/human-preference";
import { unrecordedReasonWireSchema } from "@/lib/leaderboard-unrecorded";
import { retainedMetricsSchema } from "@/lib/retained-metrics";
import { detailMessage } from "./request-detail";

let pickerReadSequence = 0;

/** Order actual picker reads, including roster requests shared by the query cache. */
export function nextPickerReadSequence(): number {
  return ++pickerReadSequence;
}
/**
 * The API seam.
 *
 * Every function here is the shape of an eventual `openapi-fetch` call
 * against the FastAPI server (SPEC §6.1, §7). Task authoring reads still
 * resolve fixtures behind a small delay; job launch/status are the first real
 * HTTP slice. Swapping the remaining fixtures stays a change to this file only
 * because the hooks, host, and modules do not know where data comes from.
 *
 * Mutations mutate the in-memory store so optimistic paths and invalidation
 * behave like the real thing.
 */

import type {
  AgentCatalogModel,
  AgentModelCatalog,
  AgentRosterEntry,
  AgentCredentialOption,
  AgentVerdict,
  AgentVerdictList,
  CatalogFreshness,
  CatalogUnavailableReason,
  CliListing,
  Credential,
  CredentialDraft,
  SavedTailnet,
  TailnetChange,
  CredentialKind,
  CredentialPatch,
  CredentialOption,
  CredentialStatedBalance,
  CredentialUsage,
  CriteriaSet,
  EndpointCreated,
  EndpointDraft,
  EndpointPatch,
  ForkOrigin,
  GradeReport,
  LaunchOptions,
  ModelEndpoint,
  Page,
  RunTargetSelection,
  StudioLoadRequest,
  StudioLoadStatus,
  Task,
  TaskProvenance,
  TaskSummary,
  Transcript,
  TrialSummary,
  UnreadableAgent,
} from "@/contracts";

import { MIN_CREDENTIAL_LENGTH, TASK_VISIBILITIES } from "@/contracts";
import { z } from "zod";

import * as fixtures from "./fixtures";

const LATENCY_MS = 120;
import { API_BASE_URL } from "@/lib/api-base";
import { tokenCount } from "@/lib/atif";
import { modelOrFallback, readRunEnding, TEAM_HARNESS } from "@/lib/team-run";
import { sandboxStageSchema, type SandboxStage } from "./runs-client";
import { startShBody, type StartEnv } from "./start-env-client";
import { type Choices, wireLineup } from "./team-plans-client";

export type PlatformJobStatus =
  | "pending"
  | "running"
  | "succeeded"
  | "failed"
  | "cancelled";

/** Whether a job status is still queued or running, so a view showing it polls. */
export function isActiveStatus(status: PlatformJobStatus | string | null | undefined): boolean {
  return status === "pending" || status === "running";
}

export interface PlatformJob {
  readonly submittedBy?: string | null;
  readonly id: string;
  readonly taskId?: string;
  readonly navigationTaskId?: string | null;
  readonly draftRevisionId?: string;
  readonly submittedAt: string;
  readonly kind: string;
  readonly status: PlatformJobStatus;
  /** What a live job is doing right now, as the runs list reports it. */
  readonly stage?: SandboxStage | null;
  /** Execution lane (121): a registered provider, e.g. "docker", "gcpbatch". */
  readonly environment: string;
  readonly cancelRequestedAt: string | null;
  readonly estimatedUsd: number | null;
  readonly trialIds: readonly string[];
  readonly liveTrialIds: readonly string[];
  readonly lastError?: string;
  /** The trial this run graded again; absent or null for a run of its own. */
  readonly retryOfTrialId?: string | null;
}

export type RunSubject =
  | { readonly taskId: string }
  | {
      readonly draftId: string;
      readonly expectedRevisionId: string;
    };

export type ActiveRunSubject = string | { readonly draftRevisionId: string };

export type StartRunInput = RunSubject & {
  /** Legacy single-agent path. */
  readonly agent?: string;
  readonly model?: string;
  /** Launch options for the single native agent, keyed by Harbor kwarg; the
   *  server admits them against the agent's declared schema (layer 2). */
  readonly agentOptions?: LaunchOptions;
  /** Ordered live-catalog path; credential identity is coherent at request level. */
  readonly targets?: readonly Pick<
    RunTargetSelection,
    "harness" | "providerModelId"
  >[];
  readonly gateway?: "litellm";
  readonly credentialId?: string;
  /** The rubric's LLM judge is never inferred, only named (services/credentials
      doctrine) — without this, a judge-graded trial finishes unscored. */
  readonly judgeCredentialId?: string;
  /** Approved per-job selectors only (REWARDKIT_JUDGE=…); the server refuses
      anything outside the reviewed set. */
  readonly env?: Record<string, string>;
  /** Execution lane (121): the worker's own lane, or a GCP Batch VM pair. */
  readonly sandbox?: SandboxProvider;
  /** Harness -> true compacts that agent at 90% of the window; left out is off. */
  readonly compaction?: Readonly<Record<string, true>>;
  /** GCP Batch boot disk in GB (415); the worker default applies when absent. */
  readonly sandboxDiskGb?: number;
  readonly sandboxProvisioningModel?: ProvisioningModel;
  /** The `.env` of a run of the version's own start.sh; absent for an ordinary run. */
  readonly startEnv?: StartEnv;
  /** Exact arguments for `start.sh`; omitted for default Harbor flags. */
  readonly startArgs?: readonly string[];
  /** Named overrides for a team job or start.sh. An empty map keeps the authored lineup. */
  readonly teamSeats?: Choices["seats"];
};

/** A lane provider from the server registry (`fetchRunGroupLaneReadiness`). */
export type SandboxProvider = string;

/** A Batch VM's `sandbox.provisioning_model`. */
export type ProvisioningModel = "STANDARD" | "SPOT";

/** The `sandbox` request body: a lane, plus a boot disk (415) or VM provisioning only when named. */
export function sandboxBody(
  provider: SandboxProvider,
  diskGb?: number,
  provisioningModel?: ProvisioningModel,
): { provider: string; disk_gb?: number; provisioning_model?: ProvisioningModel } {
  return {
    provider,
    ...(diskGb !== undefined ? { disk_gb: diskGb } : {}),
    ...(provisioningModel !== undefined ? { provisioning_model: provisioningModel } : {}),
  };
}

export class ApiRequestError extends Error {
  constructor(
    message: string,
    readonly status: number,
    /** The API's `Retry-After`, in milliseconds, when it sent one (424, Codex r8). */
    readonly retryAfterMs?: number,
  ) {
    super(message);
    this.name = "ApiRequestError";
  }
}

export interface HarnessVersionRefusal {
  readonly harness: string;
  readonly version: string;
  /** One-based index in the POSTed comparison runs, when present. */
  readonly comparisonRun?: number;
}

/** A launch refusal that identifies one rejected harness release. */
export class HarnessVersionRequestError extends ApiRequestError {
  /** Preserve the display message and the release used to locate its card. */
  constructor(message: string, status: number, readonly refusal: HarnessVersionRefusal) {
    super(message, status);
    this.name = "HarnessVersionRequestError";
  }
}

const harnessVersionRefusalWireSchema = z.object({
  detail: z.string(),
  harness_version_refusal: z.object({
    code: z.literal("uncataloged_harness_version"),
    harness: z.string().min(1),
    version: z.string().min(1),
    comparison_run: z.number().int().positive().optional(),
  }),
});

/** Keep a refused launch's display message and the release it identifies. */
export function launchRequestError(
  payload: unknown,
  status: number,
  subject: "Run group" | "Campaign",
): ApiRequestError {
  const release = status === 409 ? harnessVersionRefusalWireSchema.safeParse(payload) : null;
  if (release?.success) {
    const { harness, version, comparison_run } = release.data.harness_version_refusal;
    return new HarnessVersionRequestError(release.data.detail, status, {
      harness,
      version,
      ...(comparison_run !== undefined ? { comparisonRun: comparison_run } : {}),
    });
  }
  return new ApiRequestError(requestErrorDetail(payload, status, subject), status);
}

const jobWireSchema = z.object({
  submitted_by: z.string().nullable().optional(),
  job_id: z.string().uuid(),
  task_id: z.string().uuid().nullable().default(null),
  navigation_task_id: z.string().uuid().nullable().optional().catch(undefined),
  submitted_at: z.string().datetime({ offset: true }),
  kind: z.string().min(1),
  status: z.enum(["pending", "running", "succeeded", "failed", "cancelled"]),
  stage: sandboxStageSchema.nullable().optional().default(null),
  environment: z.string().min(1).default("docker"),
  cancel_requested_at: z.string().nullable().default(null),
  estimated_usd: z.number().nonnegative().nullable().default(null),
  trial_ids: z.array(z.string().uuid()).default([]),
  live_trial_ids: z.array(z.string().min(1)).default([]),
  last_error: z.string().nullable().optional(),
  draft_revision_id: z.string().uuid().nullable().optional(),
  retry_of_trial_id: z.string().uuid().nullable().default(null),
});

const taskIdentityWireSchema = z.object({ task_id: z.string().uuid() });

/** Exported so any wire schema that promotes a launch-snapshot credential
 *  source (430: run-group targets, trial judge selectors) shares one enum. */
export const credentialSourceWireSchema = z.enum([
  "platform",
  "byo_oauth",
  "byo_api_key",
  "unknown",
]);
/** One job's reviewed judge selectors, as `JudgeSelectorsRead` serializes
 *  them (430) -- shared by the trial and run-group target wire schemas. */
export const judgeSelectorsWireSchema = z.object({
  backend: z.string().min(1),
  model: z.string().nullable().default(null),
  effort: z.string().nullable().default(null),
});

/** Exported so the corpus browser can read a task's runs off `GET /trials`. */
export const trialWireSchema = z.object({
  task_name: z.string().nullable().optional().default(null),
  /* The trial's run-folder directory, which a job-relative file path starts with. */
  trial_name: z.string().nullable().optional().default(null),
  trial_id: z.string().uuid(),
  /* The run (job) the trial belongs to; GE analyze on the trial page analyzes it. */
  job_id: z.string().uuid().nullable().optional().default(null),
  task_id: z.string().uuid().nullable(),
  navigation_task_id: z.string().uuid().nullable().optional(),
  readable_job_id: z.string().uuid().nullable().optional(),
  /* The task version the trial ran on; the trial list fills it and the single-trial read leaves it null. */
  task_version: z.number().int().positive().nullable().optional().default(null),
  agent_name: z.string().min(1),
  model_name: z.string().nullable(),
  /* 191: the model the CLI actually ran, read from its trajectory at ingest. */
  resolved_model_name: z.string().nullable().optional().default(null),
  reasoning_effort: z.string().nullable().optional().default(null),
  /* What to show for it: the level this trial's own log states when it was not asked. */
  effective_reasoning_effort: z.string().nullable().optional().default(null),
  verifier_environment_mode: z.string().nullable().optional().default(null),
  task_digest: z.string().nullable().optional().default(null),
  /* Harbor's agent_info.version: a pinned release, else the version it detected. */
  agent_version: z.string().nullable().optional().default(null),
  /* The CLI's own trajectory report, checked against a pinned release. */
  reported_agent_version: z.string().nullable().optional().default(null),
  agent_version_check: z
    .enum(["match", "mismatch", "unverified"])
    .nullable()
    .optional()
    .default(null),
  model_provider: z.string().nullable().default(null),
  /* 430: the launch snapshot's credential tier; `unknown` when unrecorded. */
  credential_source: credentialSourceWireSchema.optional().default("unknown"),
  /* 430: this trial's own job REWARDKIT_JUDGE/_MODEL selectors, when it ran one. */
  judge: judgeSelectorsWireSchema.nullable().optional().default(null),
  /* 1777: why no leaderboard can record this trial; null when one can. */
  leaderboard_unrecorded: unrecordedReasonWireSchema.nullable().optional().default(null),
  exception_type: z.string().nullable(),
  /* 166: the platform's attempt classification. `failed` means the agent
     phase never produced a gradable answer; its rewards are errored. */
  attempt_outcome: z.enum(["failed"]).nullable().optional().default(null),
  /* Why a trial scored 0: the agent gave no final output and the verifier never judged
     it (166), or the model refused the task. */
  score_reason: z.enum(["no_answer", "refusal"]).nullable().optional().default(null),
  attempt_failure: z
    .object({
      phase: z.enum(["agent", "verifier"]),
      code: z.string(),
      message: z.string().nullable().optional().default(null),
      retryable: z.boolean(),
    })
    .nullable()
    .optional()
    .default(null),
  started_at: z.string().datetime({ offset: true }).nullable(),
  finished_at: z.string().datetime({ offset: true }).nullable(),
  retained_metrics: retainedMetricsSchema.nullable().default(null),
  cost_usd: z.number().nonnegative().nullable(),
  // No `.int()`: zod 4 fails the whole read for a count past the exact integer range.
  // `tokenCount` turns such a count, a negative or a fraction into null for every reader of this schema.
  n_input_tokens: z.number().nullable().default(null).transform(tokenCount),
  n_cache_tokens: z.number().nullable().default(null).transform(tokenCount),
  n_output_tokens: z.number().nullable().default(null).transform(tokenCount),
  n_reasoning_tokens: z.number().nullable().default(null).transform(tokenCount),
  cost_measurement_source: z
    .enum(["harbor_context", "atif_final_metrics", "model_gateway_snapshot"])
    .nullable()
    .default(null),
  redacted: z.boolean().optional(),
  can_analyze: z.boolean().default(false),
  // The list's row facts (TrialRead); null where that read does not say.
  job_status: z.string().nullable().optional().default(null),
  analysis_running: z.boolean().nullable().optional().default(null),
  analysis_history_readable: z.boolean().nullable().optional().default(null),
  agent_phase_folder: z.boolean().default(false),
  // Null on the public view of someone else's trial (TrialRead.submitted_by).
  submitted_by: z.string().nullable().optional().default(null),
  // The summary score both reads send; null when nothing scored (TrialRead.reward).
  reward: z.number().nullable().optional().default(null),
  reward_dimension: z.string().nullable().optional().default(null),
  // Whether the task's pass measure marks the trial solved (TrialRead.solved).
  solved: z.boolean().nullable().optional().default(null),
  // The launch's declared result role and saved preference counts (TrialRead.human_preference).
  human_preference: humanPreferenceWireSchema.nullable().optional().default(null),
  // The LIST endpoint (`GET /trials?task_id=`) omits rewards entirely; only
  // the detail serves them. Defaulting keeps one schema honest for both.
  rewards: z
    .array(
      z.object({
        dimension: z.string().min(1),
        value: z.number().nullable(),
        status: z.enum(["scored", "errored"]),
        error: z.string().nullable(),
      }),
    )
    .default([]),
  criterion_results: z
    .array(
      z.object({
        dimension: z.string().min(1),
        criterion_id: z.string().min(1),
        criterion_name: z.string().nullable(),
        score: z.number().nullable(),
        weight: z.number().nonnegative().nullable(),
        passed: z.boolean().nullable(),
        raw: z.string().nullable(),
        reasoning: z.string().nullable(),
        description: z.string().nullable(),
        status: z.enum(["scored", "errored"]),
        error: z.string().nullable(),
        attempts: z.number().int().nonnegative().nullable(),
        kind: z.string().nullable(),
        judge_agent: z.string().nullable(),
        judge_model: z.string().nullable(),
      }),
    )
    .default([]),
  // Each team seat's stored evidence (TrialDetail.team_members); empty for a trial with one agent.
  team_members: z
    .array(
      z.object({
        seat_name: z.string().min(1),
        role: z.string().nullable().default(null),
        planned_cli: z.string().nullable().default(null),
        planned_model: z.string().nullable().default(null),
        planned_reasoning: z.string().nullable().default(null),
        observed_cli: z.string().nullable().default(null),
        observed_model: z.string().nullable().default(null),
        observed_reasoning: z.string().nullable().default(null),
        // Any state, shown as sent: a closed enum would fail the whole page on a new one.
        lifecycle_status: z.string().min(1),
        assigned: z.boolean().nullable().default(null),
        // Direct messages the seat received; no harness reports a count of assignments.
        assignment_count: z.number().nullable().default(null),
        startup_error: z.string().nullable().default(null),
        n_steps: z.number().nullable().default(null),
        n_input_tokens: z.number().nullable().default(null).transform(tokenCount),
        n_cache_tokens: z.number().nullable().default(null).transform(tokenCount),
        n_output_tokens: z.number().nullable().default(null).transform(tokenCount),
        // Never negative: ingest drops such a cost and `cost_usd_nonnegative` refuses it.
        cost_usd: z.number().nonnegative().nullable().default(null),
        unpriced_requests: z.number().nullable().default(null),
      }),
    )
    .default([]),
  // The import's own record, present for its submitter only; absent on older servers.
  imported: z
    .object({
      trial_id: z.string().uuid(),
      source_trial_id: z.string().uuid().nullable().default(null),
      label: z.enum(["control", "partial", "regrade", "ungraded"]).nullable().default(null),
      version: z.number().int().nullable().default(null),
      executed: z.string().nullable().default(null),
      grader: z.string().nullable().default(null),
      earned: z.number().nullable().default(null),
      available: z.number().nullable().default(null),
      models: z.array(z.string()).default([]),
      usage_usd: z.number().nullable().default(null),
      unpriced: z.number().int().nullable().default(null),
      comparison: z.string().nullable().default(null),
      revision: z.string().nullable().default(null),
      seats: z
        .record(
          z.string(),
          z.object({
            role: z.string().nullable().default(null),
            cli: z.string().nullable().default(null),
            model: z.string().nullable().default(null),
            effort: z.string().nullable().default(null),
            reasoning_effort: z.string().nullable().default(null),
            version: z.string().nullable().default(null),
          }),
        )
        .default({}),
    })
    .nullable()
    .default(null),
});

/**
 * Any non-empty provider string, not a closed enum.
 *
 * This schema is reached from `agentRosterWireSchema` as well as the credential
 * list, and the server's `CredentialProvider` grows. A closed enum meant the
 * first provider added server-side would fail validation and take the whole
 * agent roster down with it, which is a worse failure than an unstyled row.
 */
export const credentialProviderWireSchema = z.string().min(1);
export const credentialKindWireSchema = z.enum([
  "oauth_subscription",
  "api_proxy",
  "api_key",
  "admin_key",
]);
const catalogReasonWireSchema = z.enum([
  "credential_unusable",
  "harbor_unavailable",
  "provider_timeout",
  "provider_rate_limited",
  "provider_unavailable",
  "invalid_response",
  "response_too_large",
  "connector_replaced",
  "cache_expired",
  "platform_key_missing",
  "listing_unsupported",
  "platform_key_unusable",
  "listing",
  "listing_timed_out",
]);
const nullableDecimal = z.string().nullable();
const agentModelPriceWireSchema = z.object({
  input_usd_per_token: z.string(),
  output_usd_per_token: z.string(),
  request_usd: nullableDecimal,
  image_usd: nullableDecimal,
  web_search_usd: nullableDecimal,
  internal_reasoning_usd: nullableDecimal,
  input_cache_read_usd_per_token: nullableDecimal,
  input_cache_write_usd_per_token: nullableDecimal,
  currency: z.literal("USD"),
  token_unit: z.literal("token"),
  request_unit: z.literal("request"),
  image_unit: z.literal("image"),
  observed_at: z.string().datetime({ offset: true }),
});
const agentCatalogModelWireSchema = z.object({
  provider_model_id: z.string().min(1),
  harbor_model_name: z.string().min(1),
  display_name: z.string().min(1),
  /* Null for subscription-CLI catalogs: the subscription pays, not the
     token, and requiring these emptied the whole picker (Devin, PR 103). */
  context_length: z.number().int().nonnegative().nullable().optional(),
  context_windows: z.array(z.number().int().positive()).default([]),
  input_modalities: z.array(z.string()).default([]),
  output_modalities: z.array(z.string()).default([]),
  supported_parameters: z.array(z.string()).default([]),
  price: agentModelPriceWireSchema.nullable().optional(),
  efforts: z.array(z.string()).default([]),
  default_effort: z.string().nullable().optional(),
  is_free: z.boolean(),
  available: z.boolean(),
  availability_reason: catalogReasonWireSchema.nullable().optional(),
  provider: z.string().min(1).nullable().optional(),
});
const agentModelCatalogWireSchema = z.object({
  state: z.enum([
    "runtime_default",
    "credential_derived",
    "gateway_proven",
    "unknown",
  ]),
  choices: z.array(z.string()),
  freshness: z.enum(["fresh", "stale", "unavailable"]).nullable().optional(),
  reason: catalogReasonWireSchema.nullable().optional(),
  models: z.array(agentCatalogModelWireSchema).optional(),
  // The page's `shared_models[models_ref]` carries the list once (PR 236).
  models_ref: z.string().min(1).nullable().optional(),
  observed_at: z.string().datetime({ offset: true }).nullable().optional(),
  fresh_until: z.string().datetime({ offset: true }).nullable().optional(),
  stale_until: z.string().datetime({ offset: true }).nullable().optional(),
  provider_total: z.number().int().nonnegative().optional(),
  truncated: z.boolean().optional(),
  user_listed: z.boolean().optional(),
  listed_release: z.string().min(1).nullable().optional(),
});
const harnessRoutingWireSchema = z.object({
  classification: z.enum([
    "shared-routing",
    "adapter-routing",
    "subscription-cli",
    "credentialless",
    "unproven",
  ]),
  routing_mechanism: z.enum([
    "direct_litellm",
    "resolved_model_connection",
    "agent_env",
    "external_cli",
    "credentialless",
    "undetermined",
  ]),
  accepted_providers: z.array(z.string().min(1)),
  model_name_separator: z.string().min(1).nullable(),
  credential_channel: z.enum([
    "model_connection",
    "harbor_env",
    "os_environ",
    "scoped_env",
    "undetermined",
  ]),
  source_sha256: z.string().min(1).nullable(),
  gateway_blocker: z.string().min(1).nullable(),
  gateway_smoke_proven: z.boolean(),
  gateway_smoke_model: z.string().min(1).nullable(),
  self_hosted_smoke_proven: z.boolean().default(false),
  self_hosted_smoke_model: z.string().min(1).nullable().optional(),
  evidence_freshness: z.enum(["fresh", "stale", "unavailable"]),
  evidence_error: z.string().min(1).nullable(),
});
const agentCredentialOptionWireSchema = z.object({
  credential_id: z.string().uuid(),
  provider: credentialProviderWireSchema.optional(),
  kind: credentialKindWireSchema,
  source: credentialSourceWireSchema,
  label: z.string().min(1),
  preferred: z.boolean(),
  default_max_concurrency: z.number().int().positive().nullable().optional(),
});
const agentCredentialChoiceWireSchema = agentCredentialOptionWireSchema.extend({
  model_catalog: agentModelCatalogWireSchema,
});
const launchOptionWireSchema = z.object({
  name: z.string().min(1),
  kind: z.enum(["str", "int", "bool", "enum"]),
  choices: z.array(z.string()).default([]),
  default: z.union([z.string(), z.number(), z.boolean()]).nullable().optional(),
  source: z.enum(["cli_flag", "env_var", "agent_option"]),
  catalog_field: z.string().nullable().optional(),
  gateway_providers: z.array(z.string()).default([]),
  required: z.boolean().optional(),
});
// The list read's row. Not strict, so the placeholder model keys a deferred
// read still sends are dropped and no catalog rule can run on a verdict.
const agentVerdictWireSchema = z.object({
  name: z.string().min(1),
  state: z.enum(["available", "unavailable"]),
  credential_provider: credentialProviderWireSchema.nullable(),
  credential_kinds: z.array(credentialKindWireSchema),
  satisfying_credential_id: z.string().uuid().nullable(),
  satisfying_credential_source: credentialSourceWireSchema.nullable(),
  credential_choices: z.array(agentCredentialOptionWireSchema).default([]),
  credential_choice_required: z.boolean().default(false),
  launch_options: z.array(launchOptionWireSchema).default([]),
  compaction: z.boolean().default(false),
  compaction_least_context: z.number().int().nonnegative().default(0),
  compaction_most_context: z.number().int().positive().nullable().default(null),
  reason: z.string().min(1).nullable(),
  routing: harnessRoutingWireSchema,
});
// The model data only a full read carries; a new lazily loaded field goes here.
// No OpenRouter metadata refine (review, PR 563): the server serves full OpenRouter
// rows without it on purpose (two keys, no default: test_agents_roster.py
// `test_several_openrouter_keys_without_a_default_offer_a_choice`), and only
// `_live_catalog` writes a catalog with `models`, always with its freshness.
const agentRosterWireSchema = agentVerdictWireSchema.extend({
  credential_choices: z.array(agentCredentialChoiceWireSchema).default([]),
  named_proxies: z.array(agentCredentialChoiceWireSchema).default([]),
  harness_versions: z
    .object({
      versions: z.array(z.string().min(1)),
      newest_version: z.string().min(1).nullable(),
      synced_at: z.string().nullable(),
    })
    .nullable()
    .optional(),
  model_catalog: agentModelCatalogWireSchema,
  gateway_models: agentModelCatalogWireSchema.nullable().optional(),
  self_hosted_models: agentModelCatalogWireSchema.nullable().optional(),
  // `funding_route` still arrives and is ignored: a route is on the caller's own key
  // exactly when it names a credential.
  model_routes: z
    .array(
      z.object({
        provider: credentialProviderWireSchema.nullable().optional(),
        credential_id: z.string().uuid().nullable().optional(),
        credential_label: z.string().min(1).nullable().optional(),
        gateway: z.literal("litellm"),
        catalog: agentModelCatalogWireSchema,
      }),
    )
    .default([]),
});
const sharedModelsWireSchema = z
  .record(z.string(), z.array(agentCatalogModelWireSchema))
  .default(() => ({}));
// Rows are parsed one by one, so one row a newer API shapes differently costs
// that agent, never the whole list.
const agentRosterPageWireSchema = z.object({
  items: z.array(z.unknown()),
  total: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
  shared_models: sharedModelsWireSchema,
});
// A saved plugin pick's stored card: the row its `GET /agents` sends, and the
// viewer's own keys that read named.
const agentPickCardWireSchema = z.object({
  row: agentRosterWireSchema,
  shared_models: sharedModelsWireSchema,
  credential_ids: z.array(z.string()),
});
const workflowPickCardWireSchema = z.object({ workflow: agentPickCardWireSchema });

// Not strict: a tab on an older bundle must survive a key a newer API adds (442).
export const credentialWireSchema = z
  .object({
    credential_id: z.string().uuid(),
    provider: credentialProviderWireSchema,
    kind: credentialKindWireSchema,
    label: z.string().min(1),
    fingerprint: z.string().min(1),
    hint: z.string().min(1),
    credential_source: credentialSourceWireSchema,
    // `.catch`, as with the provider: an unknown health value degrades to
    // "unknown", a state the UI already renders.
    health: z
      .enum([
        "valid",
        "expiring_soon",
        "expired",
        "revoked",
        "unsupported",
        "unknown",
      ])
      .catch("unknown"),
    usable: z.boolean(),
    is_default: z.boolean(),
    unusable_reason: z.string().min(1).nullable(),
    default_max_concurrency: z.number().int().positive().nullable().optional(),
    gateway_env: z.record(z.string(), z.string()).nullable().optional(),
    lists_models: z.boolean().optional(),
    proxy_url: z.string().nullable().optional(),
    tailnet_id: z.string().nullable().optional(),
    admin_credential_id: z.string().uuid().nullable().optional(),
    stated_balance: z.string().nullable().optional(),
    stated_balance_on: z.string().nullable().optional(),
    created_at: z.string().datetime({ offset: true }),
    last_used_at: z.string().datetime({ offset: true }).nullable(),
    expires_at: z.string().datetime({ offset: true }).nullable(),
    revoked_at: z.string().datetime({ offset: true }).nullable(),
  });

const digestWireSchema = z.string().regex(/^sha256:[0-9a-f]{64}$/);

const taxonomyAssignmentWireSchema = z.object({
  key: z.string().min(1),
  label: z.string(),
  primary: z.boolean(),
});

/** The API's pre-run check on one task version. */
const runReadinessWireSchema = z.object({
  runnable: z.boolean(),
  admission: z.string(),
  reason: z.string().nullish(),
});

/** `ForkOriginRead`: a fork's origin version and the origin's newer accepted one, if any. */
export const forkOriginWireSchema = z.object({
  version: z.number().int().positive(),
  latest_version: z.number().int().positive().nullable(),
  // Defaulted so an API one release behind, which sends none, still parses.
  can_update: z.boolean().default(false),
});

/** Maps a task read's `fork_origin`; null when the API sends none. */
export function forkOriginFromWire(
  wire: z.infer<typeof forkOriginWireSchema> | null | undefined,
): ForkOrigin | null {
  return wire
    ? { version: wire.version, latestVersion: wire.latest_version, canUpdate: wire.can_update }
    : null;
}

/**
 * Exported so the corpus browser can map the same rows into a wider shape
 * without a second copy of the wire contract. `fetchTaskList` narrows to
 * `TaskSummary` for the flat contributor table; `dataset-client.ts` keeps the
 * tags, difficulty, and digests that a dataset listing shows.
 */
export const taskReadWireSchema = z.object({
  task_id: z.string().uuid(),
  org: z.string().min(1),
  name: z.string().min(1),
  version: z.number().int().nonnegative(),
  digest: digestWireSchema,
  archive_digest: digestWireSchema.nullable(),
  state: z.enum([
    "draft",
    "validated",
    "submitted",
    "in_review",
    "changes_requested",
    "accepted",
    "rejected",
  ]),
  provenance: z.enum(["contributed", "benchmark_reference"]),
  visibility: z.enum(TASK_VISIBILITIES),
  contributor_id: z.string().min(1),
  forked_from_digest: digestWireSchema.nullable(),
  title: z.string(),
  summary: z.string().nullable(),
  domain: z.string().min(1).nullable(),
  category: z.string().min(1).nullable(),
  domains: z.array(taxonomyAssignmentWireSchema).default([]),
  capabilities: z.array(taxonomyAssignmentWireSchema).default([]),
  difficulty: z.string().nullable(),
  tags: z.array(z.string()),
  profile_version: z.string().nullable(),
  task_format_version: z.string().nullable(),
  has_structured_prompt: z.boolean(),
  has_golden_trajectory: z.boolean(),
  app_slugs: z.array(z.string()),
  /** Absent until the API reports a pre-run check (`RunReadinessRead`); an absent field leaves every task selectable, which is the intended default. */
  run_readiness: runReadinessWireSchema.nullish(),
  /** The published benchmark a fork's lineage leads to; null on anything else. */
  source_benchmark: z.string().min(1).nullish(),
  fork_origin: forkOriginWireSchema.nullish(),
  /** Opt-in viewer counts on an authorized dataset-scoped task page. */
  member_counts: z.object({
    run_count: z.number().int().nonnegative(), graded_trial_count: z.number().int().nonnegative(),
  }).nullish(),
  created_at: z.string().datetime({ offset: true }),
  superseded_by_task_id: z.string().uuid().nullable(),
});

export const taskPageWireSchema = z.object({
  items: z.array(taskReadWireSchema),
  total: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
});

export function isApiTrialId(value: string): boolean {
  return z.string().uuid().safeParse(value).success;
}

async function apiJson(path: string): Promise<unknown> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: "GET",
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new ApiRequestError(jobErrorDetail(payload, response.status), response.status);
  return payload;
}

/** Prove that a fixture-backed route names a task the launch API can read. */
export async function resolveLaunchTaskId(taskId: string): Promise<string> {
  if (!isApiTrialId(taskId)) {
    throw new Error(
      `Task ${taskId} is preview-only and has no API task mapping; launch is unavailable.`,
    );
  }
  const wire = taskIdentityWireSchema.parse(await apiJson(`/tasks/${taskId}`));
  return wire.task_id;
}

async function parsedJobResponse(response: Response): Promise<PlatformJob> {
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = jobErrorDetail(payload, response.status);
    throw new ApiRequestError(detail, response.status);
  }
  const wire = jobWireSchema.parse(payload);
  return {
    id: wire.job_id,
    ...(wire.task_id ? { taskId: wire.task_id } : {}),
    ...(wire.navigation_task_id !== undefined ? { navigationTaskId: wire.navigation_task_id } : {}),
    ...(wire.draft_revision_id
      ? { draftRevisionId: wire.draft_revision_id }
      : {}),
    submittedAt: wire.submitted_at,
    submittedBy: wire.submitted_by,
    kind: wire.kind,
    status: wire.status,
    stage: wire.stage,
    environment: wire.environment,
    cancelRequestedAt: wire.cancel_requested_at,
    estimatedUsd: wire.estimated_usd,
    trialIds: wire.trial_ids,
    liveTrialIds: wire.live_trial_ids,
    retryOfTrialId: wire.retry_of_trial_id,
    ...(wire.last_error ? { lastError: wire.last_error } : {}),
  };
}

async function jobRequest(
  path: string,
  init: RequestInit,
): Promise<PlatformJob> {
  return parsedJobResponse(await fetch(`${API_BASE_URL}${path}`, init));
}

function jobErrorDetail(payload: unknown, status: number): string {
  return requestErrorDetail(payload, status, "Job");
}

/** An API refusal as readable text from its detail, with a subject and status fallback. */
export function requestErrorDetail(
  payload: unknown,
  status: number,
  subject:
    | "Job"
    | "Task"
    | "Credential"
    | "Model catalog"
    | "Harness releases"
    | "Endpoint"
    | "Gate run"
    | "Harbor checks"
    | "Run group"
    | "Task QA"
    | "Custom benchmark"
    | "Skill overlay"
    | "Repository"
    | "Grading retry"
    | "Human review"
    | "Campaign"
    | "Activity"
    | "Documentation",
): string {
  return detailMessage(payload) ?? `${subject} request failed with HTTP ${status}`;
}

/** Launch a single agent, an ordered target matrix or a team lineup. */
export async function startRun(input: StartRunInput): Promise<PlatformJob> {
  const startSh = startShBody(input.startEnv, input.startArgs);
  const hasTargets = Boolean(input.targets?.length);
  if (hasTargets && !input.credentialId && input.gateway !== "litellm") {
    throw new Error("An ordered target matrix requires one credential.");
  }
  if (!hasTargets && !input.agent && !input.teamSeats) {
    throw new Error("A legacy run requires one agent.");
  }
  const subject =
    "taskId" in input
      ? {
          task_id: await resolveLaunchTaskId(input.taskId),
        }
      : {
          draft_id: input.draftId,
          expected_revision_id: input.expectedRevisionId,
        };
  return jobRequest("/jobs", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      ...subject,
      ...(hasTargets
        ? {
            targets: input.targets?.map((target) => ({
              harness: target.harness,
              provider_model_id: target.providerModelId,
            })),
          }
        : input.agent && {
            agents: [input.agent],
            ...(input.model ? { models: [input.model] } : {}),
          }),
      ...(input.agentOptions && Object.keys(input.agentOptions).length > 0
        ? { agent_options: input.agentOptions }
        : {}),
      ...(input.credentialId ? { credential_id: input.credentialId } : {}),
      ...(input.gateway ? { gateway: input.gateway } : {}),
      ...(input.judgeCredentialId
        ? { judge_credential_id: input.judgeCredentialId }
        : {}),
      ...(input.env ? { env: input.env } : {}),
      ...(input.sandbox
        ? { sandbox: sandboxBody(input.sandbox, input.sandboxDiskGb, input.sandboxProvisioningModel) }
        : {}),
      ...(input.compaction && Object.keys(input.compaction).length > 0
        ? { compaction: input.compaction }
        : {}),
      ...(startSh ? { start_sh: startSh } : {}),
      ...(input.teamSeats ? { team_lineup: wireLineup(input.teamSeats) } : {}),
    }),
  });
}

/** Read durable state; TanStack Query owns how often this is called. */
export function fetchJob(jobId: string, options?: { includeNavigationTask?: boolean }): Promise<PlatformJob> {
  const path = options?.includeNavigationTask
    ? `/jobs/${jobId}?include_navigation_task=true`
    : `/jobs/${jobId}`;
  return jobRequest(path, {
    method: "GET",
  });
}

/** Resolve the server-owned active job pointer for exactly one user/task scope. */
export async function fetchActiveJob(
  subject: ActiveRunSubject,
  signal?: AbortSignal,
): Promise<PlatformJob | null> {
  const query =
    typeof subject === "string"
      ? `task_id=${encodeURIComponent(subject)}`
      : `draft_revision_id=${encodeURIComponent(subject.draftRevisionId)}`;
  const response = await fetch(
    `${API_BASE_URL}/jobs/active?${query}&empty_if_idle=true`,
    {
      method: "GET",
      signal,
    },
  );
  // 204 is the idle answer this client asks for; 404 is an older deployment's.
  if (response.status === 204 || response.status === 404) return null;
  return parsedJobResponse(response);
}

/** Queue the validity-gate ladder (nop -> oracle) for one task. 202 on queue;
    the result lands on GET /tasks/{id} under validity_gate. */
export async function startGateRun(taskId: string): Promise<void> {
  const response = await fetch(
    `${API_BASE_URL}/tasks/${encodeURIComponent(taskId)}/gate`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    },
  );
  if (!response.ok) {
    const payload: unknown = await response.json().catch(() => null);
    throw new Error(requestErrorDetail(payload, response.status, "Gate run"));
  }
}

export function cancelRun(jobId: string): Promise<PlatformJob> {
  return jobRequest(`/jobs/${jobId}/cancel`, {
    method: "POST",
  });
}

export function retryAgentRun(jobId: string): Promise<PlatformJob> {
  return jobRequest(`/jobs/${jobId}/retry-agent`, {
    method: "POST",
  });
}

function delay<T>(value: T): Promise<T> {
  return new Promise((resolve) => setTimeout(() => resolve(value), LATENCY_MS));
}

/** Mutable dev store. Replaced wholesale by the server. */
const store = {
  task: { ...fixtures.task } as Task,
  criteria: {
    ...fixtures.criteria,
    criteria: [...fixtures.criteria.criteria],
  } as CriteriaSet,
  grade: {
    ...fixtures.grade,
    entries: [...fixtures.grade.entries],
  } as GradeReport,
};

export interface TaskListFilters {
  /* Narrows to one contributor's rows — "My tasks" passes the caller's own id. */
  readonly contributorId?: string;
  readonly provenance?: TaskProvenance;
  /* True lists only forks, by lineage, so a fork its author shared stays listed. */
  readonly forked?: boolean;
}

/** One page of the task list; a failed read throws `ApiRequestError` with its HTTP status. */
export async function fetchTaskList(
  offset = 0,
  limit = 50,
  signal?: AbortSignal,
  filters?: TaskListFilters,
): Promise<Page<TaskSummary>> {
  const params = new URLSearchParams({
    offset: String(offset),
    limit: String(limit),
  });
  if (filters?.contributorId)
    params.set("contributor_id", filters.contributorId);
  if (filters?.provenance) params.set("provenance", filters.provenance);
  if (filters?.forked !== undefined) params.set("forked", String(filters.forked));
  const response = await fetch(`${API_BASE_URL}/tasks?${params.toString()}`, {
    method: "GET",
    signal,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiRequestError(requestErrorDetail(payload, response.status, "Task"), response.status);
  }
  const wire = taskPageWireSchema.parse(payload);
  if (wire.offset !== offset || wire.limit !== limit) {
    throw new Error("Task page does not match the requested window");
  }
  return {
    ...wire,
    items: wire.items.map((task) => ({
      id: task.task_id,
      org: task.org,
      name: task.name,
      title: task.title,
      domain: task.domain,
      category: task.category,
      state: task.state,
      version: String(task.version),
      updatedAt: task.created_at,
      criteriaCount: null,
      lastScore: null,
      provenance: task.provenance,
    })),
  };
}

export async function fetchTask(taskId: string): Promise<Task> {
  if (taskId !== store.task.id) {
    const summary = fixtures.taskList.find((t) => t.id === taskId);
    if (!summary) throw new Error(`Task ${taskId} not found`);
    // Other rows in the list are index-only in the fixtures; render the one
    // fully-authored task's shape with the summary's identity.
    return delay({
      ...store.task,
      id: summary.id,
      org: summary.org,
      name: summary.name,
      title: summary.title,
      state: summary.state,
      version: summary.version,
    });
  }
  return delay(store.task);
}

export async function fetchCriteria(_taskId: string): Promise<CriteriaSet> {
  void _taskId;
  return delay(store.criteria);
}

export async function fetchTrials(
  _taskId: string,
): Promise<readonly TrialSummary[]> {
  void _taskId;
  return delay(fixtures.trials);
}

const judgeSourceWireSchema = z.object({
  id: z.string(),
  state: z.enum(["live", "static", "unavailable"]),
  reason: z.string().nullable().optional(),
  models: z
    .array(
      z.object({
        slug: z.string(),
        efforts: z.array(z.string()).default([]),
        default_effort: z.string().nullable().optional(),
      }),
    )
    .default([]),
  label: z.string().default(""),
  credential_provider: z.string().default(""),
  credential_required: z.boolean().default(true),
  judge_route_prefix: z.string().min(1).nullable().optional(),
  own_key_route_prefix: z.string().min(1).nullable().optional(),
  credential_kinds: z.array(credentialKindWireSchema).default([]),
  disabled_reason: z.string().nullable().optional(),
  effort_selector: z.string().min(1).nullable().optional(),
  effort_values: z.array(z.string()).default([]),
  default_effort: z.string().min(1).nullable().optional(),
});

const judgeCatalogWireSchema = z.object({
  sources: z.array(judgeSourceWireSchema),
});

export interface JudgeSourceCatalog {
  /** Observer-local wait for the selected credential's stored list. */
  readonly listingWait?: { readonly since: number; readonly stalled: boolean };
  readonly id: string;
  readonly state: "live" | "static" | "unavailable";
  readonly reason?: string;
  readonly models: readonly {
    slug: string;
    efforts: readonly string[];
    defaultEffort?: string;
  }[];
  readonly label: string;
  readonly credentialProvider: string;
  /** False for rows the platform gateway key alone reaches (self-hosted). */
  readonly credentialRequired: boolean;
  /** `REWARDKIT_JUDGE` prefix for provider-route judges, from the provider row. */
  readonly judgeRoutePrefix?: string;
  /** The prefix a picked saved API key uses: every key judges through the gateway. */
  readonly ownKeyRoutePrefix?: string;
  /** The stored credential kinds this row can run on; empty when it takes none.
   *  Required: the picker lists no credential for a source that names no kind. */
  readonly credentialKinds: readonly CredentialKind[];
  readonly disabledReason?: string;
  /** The env selector carrying this judge's level; absent when it takes none. */
  readonly effortSelector?: string;
  /** The levels a model listing none of its own runs at; empty for agy, whose slugs
   *  carry theirs. */
  readonly effortValues?: readonly string[];
  /** The level a launch naming none gives this judge, where its model takes it. */
  readonly defaultEffort?: string;
}

/** Every judge source with its models and metadata, from the provider table
    (138.A); a picked judge credential lists the sources it can enumerate. */
export async function fetchJudgeCatalog(
  signal?: AbortSignal,
  credentialId = "",
): Promise<readonly JudgeSourceCatalog[]> {
  const query = credentialId
    ? `?${new URLSearchParams({ credential_id: credentialId })}`
    : "";
  const response = await fetch(`${API_BASE_URL}/judges/models${query}`, {
    method: "GET",
    cache: "no-store",
    signal,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new ApiRequestError(jobErrorDetail(payload, response.status), response.status);
  return judgeCatalogWireSchema.parse(payload).sources.map(judgeSourceFromWire);
}

/** One stored judge source as Zero sends it, with the shared model list it names. */
export interface StoredJudgeSource {
  readonly credentialKey: string;
  readonly sourceId: string;
  readonly position: number;
  readonly sharedProviderId: string | null;
  readonly source: unknown;
  readonly sharedModels?: { readonly models: unknown };
}

/** `fetchJudgeCatalog`'s answer from the viewer's stored rows (`JudgeCatalogProjection.for_credential`);
 *  undefined when they hold no whole catalog or one this page cannot read, so REST answers. */
export function judgeCatalogFromStored(
  rows: readonly StoredJudgeSource[],
  credentialId = "",
): readonly JudgeSourceCatalog[] | undefined {
  const picked = new Map(rows
    .filter((row) => row.credentialKey !== "" && row.credentialKey === credentialId)
    .map((row) => [row.sourceId, row]));
  const shown = rows.filter((row) => row.credentialKey === "")
    .sort((a, b) => a.position - b.position)
    .map((row) => picked.get(row.sourceId) ?? row);
  if (shown.length === 0 || shown.some((row) => row.sharedProviderId && !row.sharedModels)) return undefined;
  const parsed = judgeCatalogWireSchema.safeParse({
    sources: shown.map(({ source, sharedModels }) =>
      sharedModels ? { ...(source as object), models: sharedModels.models } : source),
  });
  return parsed.success ? parsed.data.sources.map(judgeSourceFromWire) : undefined;
}

/** One wire judge source in the client contract. */
function judgeSourceFromWire(source: z.infer<typeof judgeSourceWireSchema>): JudgeSourceCatalog {
  return {
    id: source.id,
    state: source.state,
    ...(source.reason ? { reason: source.reason } : {}),
    models: source.models.map((model) => ({
      slug: model.slug,
      efforts: model.efforts,
      ...(model.default_effort ? { defaultEffort: model.default_effort } : {}),
    })),
    label: source.label || source.id,
    credentialProvider: source.credential_provider,
    credentialRequired: source.credential_required,
    ...(source.judge_route_prefix
      ? { judgeRoutePrefix: source.judge_route_prefix }
      : {}),
    ...(source.own_key_route_prefix
      ? { ownKeyRoutePrefix: source.own_key_route_prefix }
      : {}),
    credentialKinds: source.credential_kinds,
    ...(source.disabled_reason
      ? { disabledReason: source.disabled_reason }
      : {}),
    ...(source.effort_selector ? { effortSelector: source.effort_selector } : {}),
    effortValues: source.effort_values,
    ...(source.default_effort ? { defaultEffort: source.default_effort } : {}),
  };
}

/** Convert one wire catalog model row into the client contract, renaming
 *  snake_case wire fields and defaulting absent optional arrays. */
function catalogModelFromWire(
  model: z.infer<typeof agentCatalogModelWireSchema>,
): AgentCatalogModel {
  return {
    providerModelId: model.provider_model_id,
    harborModelName: model.harbor_model_name,
    displayName: model.display_name,
    contextLength: model.context_length ?? null,
    contextWindows: model.context_windows,
    inputModalities: model.input_modalities,
    outputModalities: model.output_modalities,
    supportedParameters: model.supported_parameters,
    price: model.price
      ? {
          inputUsdPerToken: model.price.input_usd_per_token,
          outputUsdPerToken: model.price.output_usd_per_token,
          requestUsd: model.price.request_usd,
          imageUsd: model.price.image_usd,
          webSearchUsd: model.price.web_search_usd,
          internalReasoningUsd: model.price.internal_reasoning_usd,
          inputCacheReadUsdPerToken: model.price.input_cache_read_usd_per_token,
          inputCacheWriteUsdPerToken:
            model.price.input_cache_write_usd_per_token,
          currency: model.price.currency,
          tokenUnit: model.price.token_unit,
          requestUnit: model.price.request_unit,
          imageUnit: model.price.image_unit,
          observedAt: model.price.observed_at,
        }
      : null,
    efforts: model.efforts,
    ...(model.default_effort ? { defaultEffort: model.default_effort } : {}),
    ...(model.provider ? { provider: model.provider } : {}),
    isFree: model.is_free,
    available: model.available,
    ...(model.availability_reason
      ? { availabilityReason: model.availability_reason }
      : {}),
  };
}

type SharedModels = Record<
  string,
  readonly z.infer<typeof agentCatalogModelWireSchema>[]
>;

/** Hydrate a models_ref from the page table; a dangling ref is a server bug, not "no models". */
function catalogModelsFromWire(
  wire: z.infer<typeof agentModelCatalogWireSchema>,
  shared: SharedModels,
): readonly z.infer<typeof agentCatalogModelWireSchema>[] | undefined {
  if (wire.models && wire.models.length > 0) return wire.models;
  if (wire.models_ref) {
    const models = shared[wire.models_ref];
    if (!models) {
      throw new Error(
        `Agent roster referenced missing shared model list ${wire.models_ref}.`,
      );
    }
    return models;
  }
  return wire.models;
}

function modelCatalogFromWire(
  wire: z.infer<typeof agentModelCatalogWireSchema>,
  shared: SharedModels = {},
): AgentModelCatalog {
  const models = catalogModelsFromWire(wire, shared);
  return {
    state: wire.state,
    choices: wire.choices,
    ...(wire.freshness ? { freshness: wire.freshness } : {}),
    ...(wire.reason ? { reason: wire.reason } : {}),
    ...(models ? { models: models.map(catalogModelFromWire) } : {}),
    ...(wire.observed_at ? { observedAt: wire.observed_at } : {}),
    ...(wire.fresh_until ? { freshUntil: wire.fresh_until } : {}),
    ...(wire.stale_until ? { staleUntil: wire.stale_until } : {}),
    ...(wire.provider_total !== undefined
      ? { providerTotal: wire.provider_total }
      : {}),
    ...(wire.truncated !== undefined ? { truncated: wire.truncated } : {}),
    ...(wire.user_listed ? { userListed: true } : {}),
    ...(wire.listed_release ? { listedRelease: wire.listed_release } : {}),
  };
}

function rosterRowName(row: unknown): string | undefined {
  const name = (row as { name?: unknown } | null)?.name;
  return typeof name === "string" && name.length > 0 ? name : undefined;
}

function firstIssue(error: z.ZodError): string {
  const [issue] = error.issues;
  return issue ? `${issue.path.join(".") || "row"}: ${issue.message}` : error.message;
}

/** Every page of `GET /agents` for `query`, rows still unparsed. */
async function fetchAgentRosterRows(
  query: URLSearchParams,
  signal?: AbortSignal,
): Promise<{ rows: unknown[]; sharedModels: SharedModels }> {
  const response = await fetch(`${API_BASE_URL}/agents?limit=500&${query}`, {
    method: "GET",
    signal,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new ApiRequestError(jobErrorDetail(payload, response.status), response.status);
  const wire = agentRosterPageWireSchema.parse(payload);
  const names = new Set<string>();
  const addNames = (rows: readonly unknown[], duplicate: string) => {
    for (const row of rows) {
      const name = rosterRowName(row);
      if (name === undefined) continue;
      if (names.has(name)) throw new Error(duplicate);
      names.add(name);
    }
  };
  const invalidFirstPage = "Agent roster returned an invalid first page.";
  if (wire.offset !== 0 || wire.items.length > wire.total) throw new Error(invalidFirstPage);
  addNames(wire.items, invalidFirstPage);
  let sharedModels = wire.shared_models;
  while (wire.items.length < wire.total) {
    const offset = wire.items.length;
    const nextResponse = await fetch(
      `${API_BASE_URL}/agents?offset=${offset}&limit=${wire.limit}&${query}`,
      { method: "GET", signal },
    );
    const nextPayload: unknown = await nextResponse.json().catch(() => null);
    if (!nextResponse.ok)
      throw new ApiRequestError(jobErrorDetail(nextPayload, nextResponse.status), nextResponse.status);
    const next = agentRosterPageWireSchema.parse(nextPayload);
    if (
      next.offset !== offset ||
      next.total !== wire.total ||
      next.limit !== wire.limit ||
      next.items.length === 0 ||
      offset + next.items.length > wire.total
    ) {
      throw new Error("Agent roster changed during pagination; refresh it.");
    }
    sharedModels = { ...sharedModels, ...next.shared_models };
    addNames(next.items, "Agent roster contains duplicate names.");
    wire.items.push(...next.items);
  }
  return { rows: wire.items, sharedModels };
}

/** The picker's verdict list, no model data; a row this bundle cannot read comes back
 *  as unreadable. `pluginPicks` judges each harness as a plugin run is, not a trial. */
export async function fetchAgentVerdicts(
  signal?: AbortSignal,
  pluginPicks = false,
): Promise<AgentVerdictList> {
  const query = new URLSearchParams({ compact_models: "true", defer_models: "true" });
  if (pluginPicks) query.set("plugin_picks", "true");
  const { rows } = await fetchAgentRosterRows(query, signal);
  return agentVerdictsFromWire(rows);
}

/** Decode the same deferred roster rows from REST or the replica. */
export function agentVerdictsFromWire(rows: readonly unknown[]): AgentVerdictList {
  const verdicts: AgentVerdict[] = [];
  const unreadable: UnreadableAgent[] = [];
  rows.forEach((row, index) => {
    const parsed = agentVerdictWireSchema.safeParse(row);
    if (parsed.success) verdicts.push(agentVerdictFromWire(parsed.data));
    else {
      unreadable.push({
        name: rosterRowName(row) ?? `row ${index + 1}`,
        error: firstIssue(parsed.error),
      });
    }
  });
  return { verdicts, unreadable };
}

/** Ask the server to re-probe this viewer's stale public endpoints. */
export async function reprobeAgentEndpoints(): Promise<void> {
  const response = await fetch(`${API_BASE_URL}/agents/reprobe`, { method: "POST" });
  if (!response.ok) throw new Error(`Endpoint re-probe failed (${response.status}).`);
}

/** One picked agent's full row at `version` (default the newest release); a choice's
 *  model list is read only for the preferred credential and `credentialIds`. */
export async function fetchAgentModels(
  name: string,
  signal?: AbortSignal,
  version?: string,
  pluginPicks = false,
  credentialIds: readonly string[] = [],
): Promise<AgentRosterEntry> {
  const query = new URLSearchParams({ compact_models: "true", agent: name });
  if (version) query.set("version", version);
  if (pluginPicks) query.set("plugin_picks", "true");
  for (const id of credentialIds) query.append("credential", id);
  const { rows, sharedModels } = await fetchAgentRosterRows(query, signal);
  const [row] = rows;
  if (rows.length !== 1 || rosterRowName(row) !== name) {
    throw new Error(`Agent roster returned no row for ${name}.`);
  }
  const parsed = agentRosterWireSchema.safeParse(row);
  if (!parsed.success) {
    throw new Error(`${name}'s roster row is unreadable (${firstIssue(parsed.error)}).`);
  }
  const entry = agentRosterEntryFromWire(parsed.data, sharedModels);
  return version ? { ...entry, listedVersion: version } : entry;
}

/** A saved plugin pick's stored card: the row its GET gives, and the keys whose model lists that row holds. */
export interface StoredPickCard {
  readonly row: AgentRosterEntry;
  readonly credentialIds: readonly string[];
}

/** `name`'s stored card, or undefined when this build cannot read it, so the page sends the GET. */
export function agentPickCardFromWire(name: string, card: unknown, workflow = false): StoredPickCard | undefined {
  const payload = workflow
    ? workflowPickCardWireSchema.safeParse(card).data?.workflow
    : agentPickCardWireSchema.safeParse(card).data;
  if (!payload || payload.row.name !== name) return undefined;
  const { row, shared_models: sharedModels, credential_ids: credentialIds } = payload;
  try {
    return { row: agentRosterEntryFromWire(row, sharedModels), credentialIds };
  } catch {
    return undefined; // A model list the card names but does not hold.
  }
}

type AgentVerdictWire = z.infer<typeof agentVerdictWireSchema>;
type AgentRosterWire = z.infer<typeof agentRosterWireSchema>;

function agentCredentialOptionFromWire(
  choice: z.infer<typeof agentCredentialOptionWireSchema>,
): AgentCredentialOption {
  return {
    credentialId: choice.credential_id,
    ...(choice.provider ? { provider: choice.provider } : {}),
    kind: choice.kind,
    source: choice.source,
    label: choice.label,
    preferred: choice.preferred,
    ...(choice.default_max_concurrency
      ? { defaultMaxConcurrency: choice.default_max_concurrency }
      : {}),
  };
}

function agentVerdictFromWire(agent: AgentVerdictWire): AgentVerdict {
  return {
    ...agentVerdictFieldsFromWire(agent),
    ...(agent.credential_choices.length > 0
      ? { credentialChoices: agent.credential_choices.map(agentCredentialOptionFromWire) }
      : {}),
  };
}

/** Every verdict field but the credential choices, which each read maps its own way. */
function agentVerdictFieldsFromWire(
  agent: AgentVerdictWire,
): Omit<AgentVerdict, "credentialChoices"> {
  return {
    name: agent.name,
    state: agent.state,
    ...(agent.credential_provider ? { credentialProvider: agent.credential_provider } : {}),
    credentialKinds: agent.credential_kinds,
    ...(agent.satisfying_credential_id
      ? { satisfyingCredentialId: agent.satisfying_credential_id }
      : {}),
    ...(agent.satisfying_credential_source
      ? { satisfyingCredentialSource: agent.satisfying_credential_source }
      : {}),
    ...(agent.credential_choice_required ? { credentialChoiceRequired: true } : {}),
    ...(agent.compaction
      ? {
          compaction: true,
          compactionLeastContext: agent.compaction_least_context,
          compactionMostContext: agent.compaction_most_context,
        }
      : {}),
    ...(agent.launch_options.length > 0
      ? {
          launchOptions: agent.launch_options.map((option) => ({
            name: option.name,
            kind: option.kind,
            choices: option.choices,
            ...(option.default != null ? { default: option.default } : {}),
            source: option.source,
            ...(option.gateway_providers.length ? { gatewayProviders: option.gateway_providers } : {}),
            ...(option.catalog_field ? { catalogField: option.catalog_field } : {}),
            ...(option.required ? { required: true } : {}),
          })),
        }
      : {}),
    ...(agent.reason ? { reason: agent.reason } : {}),
    routing: {
      classification: agent.routing.classification,
      routingMechanism: agent.routing.routing_mechanism,
      acceptedProviders: agent.routing.accepted_providers,
      ...(agent.routing.model_name_separator
        ? { modelNameSeparator: agent.routing.model_name_separator }
        : {}),
      credentialChannel: agent.routing.credential_channel,
      ...(agent.routing.source_sha256 ? { sourceSha256: agent.routing.source_sha256 } : {}),
      ...(agent.routing.gateway_blocker
        ? { gatewayBlocker: agent.routing.gateway_blocker }
        : {}),
      gatewaySmokeProven: agent.routing.gateway_smoke_proven,
      ...(agent.routing.gateway_smoke_model
        ? { gatewaySmokeModel: agent.routing.gateway_smoke_model }
        : {}),
      selfHostedSmokeProven: agent.routing.self_hosted_smoke_proven,
      ...(agent.routing.self_hosted_smoke_model
        ? { selfHostedSmokeModel: agent.routing.self_hosted_smoke_model }
        : {}),
      evidenceFreshness: agent.routing.evidence_freshness,
      ...(agent.routing.evidence_error ? { evidenceError: agent.routing.evidence_error } : {}),
    },
  };
}

function agentRosterEntryFromWire(
  agent: AgentRosterWire,
  sharedModels: SharedModels,
): AgentRosterEntry {
  /** One login with the models it lists. */
  const choiceFromWire = (choice: z.infer<typeof agentCredentialChoiceWireSchema>) => ({
    ...agentCredentialOptionFromWire(choice),
    modelCatalog: modelCatalogFromWire(choice.model_catalog, sharedModels),
  });
  return {
    ...agentVerdictFieldsFromWire(agent),
    ...(agent.credential_choices.length > 0 ? { credentialChoices: agent.credential_choices.map(choiceFromWire) } : {}),
    ...(agent.named_proxies.length > 0 ? { namedProxies: agent.named_proxies.map(choiceFromWire) } : {}),
    ...(agent.harness_versions
      ? {
          harnessVersions: {
            versions: agent.harness_versions.versions,
            newestVersion: agent.harness_versions.newest_version,
            syncedAt: agent.harness_versions.synced_at,
          },
        }
      : {}),
    modelCatalog: modelCatalogFromWire(agent.model_catalog, sharedModels),
    ...(agent.gateway_models
      ? { gatewayModels: modelCatalogFromWire(agent.gateway_models, sharedModels) }
      : {}),
    ...(agent.self_hosted_models
      ? { selfHostedModels: modelCatalogFromWire(agent.self_hosted_models, sharedModels) }
      : {}),
    ...(agent.model_routes.length > 0
      ? {
          modelRoutes: agent.model_routes.map((route) => ({
            ...(route.provider ? { provider: route.provider } : {}),
            ...(route.credential_id ? { credentialId: route.credential_id } : {}),
            ...(route.credential_label ? { credentialLabel: route.credential_label } : {}),
            gateway: route.gateway,
            catalog: modelCatalogFromWire(route.catalog, sharedModels),
          })),
        }
      : {}),
  };
}

const openRouterModelSearchWireSchema = z.object({
  items: z.array(agentCatalogModelWireSchema),
  total: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
  provider_total: z.number().int().nonnegative(),
  freshness: z.enum(["fresh", "stale", "unavailable"]).nullable().optional(),
  reason: catalogReasonWireSchema.nullable().optional(),
  observed_at: z.string().datetime({ offset: true }).nullable().optional(),
  fresh_until: z.string().datetime({ offset: true }).nullable().optional(),
  stale_until: z.string().datetime({ offset: true }).nullable().optional(),
});

export interface OpenRouterModelSearchResult {
  readonly items: readonly AgentCatalogModel[];
  readonly total: number;
  readonly limit: number;
  readonly offset: number;
  readonly providerTotal: number;
  readonly freshness?: CatalogFreshness;
  readonly reason?: CatalogUnavailableReason;
  readonly observedAt?: string;
  readonly freshUntil?: string;
  readonly staleUntil?: string;
}

export interface OpenRouterModelSearchParams {
  readonly q?: string;
  readonly freeOnly?: boolean;
  readonly limit?: number;
  readonly offset?: number;
}

/** Search and page the caller's full retained OpenRouter catalog (ticket
    169) — the server-owned surface a picker searches instead of the first
    page already embedded in the roster response. */
export async function fetchOpenRouterModelSearch(
  params: OpenRouterModelSearchParams = {},
  signal?: AbortSignal,
): Promise<OpenRouterModelSearchResult> {
  const query = new URLSearchParams();
  if (params.q) query.set("q", params.q);
  if (params.freeOnly) query.set("free_only", "true");
  if (params.limit !== undefined) query.set("limit", String(params.limit));
  if (params.offset !== undefined) query.set("offset", String(params.offset));
  const suffix = query.toString();
  const response = await fetch(
    `${API_BASE_URL}/agents/openrouter/models${suffix ? `?${suffix}` : ""}`,
    { method: "GET", signal },
  );
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new Error(jobErrorDetail(payload, response.status));
  const wire = openRouterModelSearchWireSchema.parse(payload);
  return {
    items: wire.items.map(catalogModelFromWire),
    total: wire.total,
    limit: wire.limit,
    offset: wire.offset,
    providerTotal: wire.provider_total,
    ...(wire.freshness ? { freshness: wire.freshness } : {}),
    ...(wire.reason ? { reason: wire.reason } : {}),
    ...(wire.observed_at ? { observedAt: wire.observed_at } : {}),
    ...(wire.fresh_until ? { freshUntil: wire.fresh_until } : {}),
    ...(wire.stale_until ? { staleUntil: wire.stale_until } : {}),
  };
}

const credentialModelsWireSchema = z.object({
  items: z.array(agentCatalogModelWireSchema),
  total: z.number().int().nonnegative(),
  live_account_catalog: z.boolean().optional(),
  freshness: z.enum(["fresh", "stale", "unavailable"]).nullable().optional(),
  reason: catalogReasonWireSchema.nullable().optional(),
  observed_at: z.string().datetime({ offset: true }).nullable().optional(),
  fresh_until: z.string().datetime({ offset: true }).nullable().optional(),
  stale_until: z.string().datetime({ offset: true }).nullable().optional(),
});

export interface CredentialModelListing {
  readonly items: readonly AgentCatalogModel[];
  readonly total: number;
  readonly liveAccountCatalog?: boolean;
  readonly freshness?: CatalogFreshness;
  readonly reason?: CatalogUnavailableReason;
  readonly observedAt?: string;
  readonly freshUntil?: string;
  readonly staleUntil?: string;
}

/** One BYOK credential's own priced account catalog (ticket 424), fetched
 *  once per credential for any provider `HTTP_CATALOG_ADAPTERS` serves. */
export async function fetchCredentialModels(
  credentialId: string,
  signal?: AbortSignal,
  proxyHarness?: string,
): Promise<CredentialModelListing> {
  const path = `${API_BASE_URL}/settings/credentials/${credentialId}/models`;
  const url = proxyHarness ? `${path}?proxy_harness=${encodeURIComponent(proxyHarness)}` : path;
  const response = await fetch(url, { method: "GET", signal });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const retryAfter = Number(response.headers.get("Retry-After"));
    throw new ApiRequestError(
      jobErrorDetail(payload, response.status),
      response.status,
      Number.isFinite(retryAfter) && retryAfter > 0 ? retryAfter * 1000 : undefined,
    );
  }
  const wire = credentialModelsWireSchema.parse(payload);
  return {
    items: wire.items.map(catalogModelFromWire),
    total: wire.total,
    ...(wire.live_account_catalog !== undefined ? { liveAccountCatalog: wire.live_account_catalog } : {}),
    ...(wire.freshness ? { freshness: wire.freshness } : {}),
    ...(wire.reason ? { reason: wire.reason } : {}),
    ...(wire.observed_at ? { observedAt: wire.observed_at } : {}),
    ...(wire.fresh_until ? { freshUntil: wire.fresh_until } : {}),
    ...(wire.stale_until ? { staleUntil: wire.stale_until } : {}),
  };
}

/** Read one authorized trial detail, retaining fields consumed by its other panels.
 * The regrade fields come only with `gradingActions`: the API works them out from every version of the task. */
export async function fetchApiTrial(trialId: string, devUserId?: string, { gradingActions = false }: { readonly gradingActions?: boolean } = {}) {
  if (!devUserId) {
    throw new Error(
      `Trial ${trialId} is an API trial but no viewer identity is available.`,
    );
  }
  // TrialDetail requires these fields even for queued/redacted rows; retry-only fixtures
  // are not endpoint responses (PR 988 review). Keep the server contract validated.
  const { harbor_payload: payload, imported, ...detail } = trialWireSchema.passthrough().parse(await apiJson(`/trials/${trialId}${gradingActions ? "" : "?grading_actions=false"}`));
  const harbor = typeof payload === "object" && payload !== null ? payload as Record<string, unknown> : {};
  const agent = typeof harbor.agent_result === "object" && harbor.agent_result !== null
    ? harbor.agent_result as Record<string, unknown> : {};
  // Keep large embedded trajectories out of the metadata cache; playback can read them on demand.
  return {
    ...detail,
    hasEmbeddedTrajectory: Boolean(harbor.trajectory || harbor.rollout_details || agent.rollout_details),
    ending: readRunEnding(payload),
    ...(typeof harbor._ge_agent_trial_name === "string" ? { agentTrialName: harbor._ge_agent_trial_name } : {}),
    imported: importedRead(imported),
  };
}

/** The page's view of an import: the fields it renders, null when the server sent none. */
export function importedRead(wire: z.infer<typeof trialWireSchema>["imported"]) {
  return wire && {
    sourceTrialId: wire.source_trial_id,
    label: wire.label,
    earned: wire.earned,
    available: wire.available,
    revision: wire.revision,
    seats: Object.fromEntries(
      Object.entries(wire.seats).map(([seat, recorded]) => [
        seat,
        { role: recorded.role, cli: recorded.cli, model: recorded.model, effort: recorded.effort, version: recorded.version },
      ]),
    ),
  };
}

/** Load a trial transcript with its retained task identity; null while the trial is still
    queued, never for one that ended (a failure before start keeps its error status). */
export async function fetchTranscript(
  trialId: string,
  devUserId?: string,
  detail?: Awaited<ReturnType<typeof fetchApiTrial>>,
): Promise<Transcript | null> {
  if (!isApiTrialId(trialId)) return delay({ ...fixtures.transcript, trialId });
  const trial = detail ?? await fetchApiTrial(trialId, devUserId);
  /* cost_usd null is a FINISHED subscription-billed run (agy, oauth subs) --
     no metered cost exists. Requiring it here told the principal his first
     successful antigravity trial was "not available yet", forever
     (2026-08-26). Only a missing start time means not-yet. */
  const failed = Boolean(trial.exception_type) || trial.attempt_outcome === "failed";
  if (trial.started_at === null && !failed && trial.finished_at === null) return null;
  const startedAt = trial.started_at ?? trial.finished_at ?? new Date(0).toISOString();
  const started = Date.parse(startedAt);
  const finished = trial.finished_at ? Date.parse(trial.finished_at) : started;
  return {
    trialId: trial.trial_id,
    taskName: trial.task_name,
    agent: trial.agent_name,
    model: modelOrFallback(trial.agent_name, trial.model_name ?? trial.resolved_model_name, "runtime default"),
    resolvedModel: trial.resolved_model_name,
    agentVersion: trial.agent_version,
    reportedAgentVersion: trial.reported_agent_version,
    agentVersionCheck: trial.agent_version_check,
    modelProvider: trial.model_provider,
    credentialSource: trial.credential_source,
    judge: trial.judge,
    status: failed
        ? "error"
        : trial.finished_at
          ? "complete"
          : "running",
    attemptFailure: trial.attempt_failure ?? null,
    ending: trial.agent_name === TEAM_HARNESS
      ? { teamEnded: trial.ending.teamEnded, exceptionType: trial.exception_type ?? null, message: trial.ending.message }
      : null,
    canAnalyze: trial.can_analyze,
    agentPhaseFolder: trial.agent_phase_folder,
    startedAt,
    durationMs: Math.max(0, finished - started),
    retainedMetrics: trial.retained_metrics,
    costUsd: trial.cost_usd,
    costMeasurementSource: trial.cost_measurement_source,
    tokens: {
      input: trial.n_input_tokens,
      cache: trial.n_cache_tokens,
      output: trial.n_output_tokens,
      thinking: trial.n_reasoning_tokens,
    },
    // The trial API currently promotes run metadata and rewards, but not ATIF
    // transcript steps. An empty authoritative timeline is honest; replaying
    // the demo steps under this UUID would manufacture evidence.
    steps: [],
  };
}

/** Load a trial's reported grade; null when no dimension was scored (a failed or unfinished trial). */
export async function fetchGrade(
  trialId: string,
  devUserId?: string,
  detail?: Awaited<ReturnType<typeof fetchApiTrial>>,
): Promise<GradeReport | null> {
  if (!isApiTrialId(trialId)) return delay({ ...store.grade, trialId });
  const trial = detail ?? await fetchApiTrial(trialId, devUserId);
  const reportedReward =
    trial.rewards.find(
      (reward) => reward.dimension === "reward" && reward.status === "scored",
    )?.value ?? null;
  const meanScore =
    trial.rewards.find(
      (reward) =>
        reward.dimension === "mean_score" && reward.status === "scored",
    )?.value ?? null;
  if (reportedReward === null && meanScore === null) return null;
  return {
    trialId: trial.trial_id,
    aggregation: "reported",
    total: meanScore ?? reportedReward ?? 0,
    reportedReward,
    meanScore,
    entries: trial.criterion_results.map((result) => ({
      dimension: result.dimension,
      criterionId: result.criterion_id,
      ...(result.criterion_name
        ? { criterionName: result.criterion_name }
        : {}),
      score: result.score,
      weight: result.weight ?? 1,
      status: result.status,
      ...(result.description ? { description: result.description } : {}),
      ...(result.error ? { error: result.error } : {}),
      ...(result.reasoning || result.raw
        ? { note: result.reasoning ?? result.raw ?? undefined }
        : {}),
    })),
  };
}

/** The task and the run (job) a trial belongs to; a replay trial has the fixture task. */
export async function fetchTrialLinks(
  trialId: string,
  devUserId: string,
  detail?: Awaited<ReturnType<typeof fetchApiTrial>>,
): Promise<{ taskId: string | null; jobId: string | null; readableJobId: string | null }> {
  if (!isApiTrialId(trialId)) return { taskId: fixtures.TASK_ID, jobId: null, readableJobId: null };
  const trial = detail ?? await fetchApiTrial(trialId, devUserId);
  return { taskId: trial.task_id, jobId: trial.job_id, readableJobId: trial.readable_job_id ?? null };
}

/* ── mutations ────────────────────────────────────────────────────────── */

export async function setTaskInstruction(
  taskId: string,
  instruction: string,
): Promise<void> {
  void taskId;
  store.task = {
    ...store.task,
    instruction,
    updatedAt: new Date().toISOString(),
  };
  await delay(undefined);
}

export async function setTaskTitle(
  taskId: string,
  title: string,
): Promise<void> {
  void taskId;
  store.task = { ...store.task, title };
  await delay(undefined);
}

export async function setCriterionWeight(
  taskId: string,
  criterionId: string,
  weight: number,
): Promise<void> {
  void taskId;
  store.criteria = {
    ...store.criteria,
    criteria: store.criteria.criteria.map((c) =>
      c.id === criterionId ? { ...c, weight } : c,
    ),
  };
  await delay(undefined);
}

export async function setCriterionStatement(
  taskId: string,
  criterionId: string,
  statement: string,
): Promise<void> {
  void taskId;
  store.criteria = {
    ...store.criteria,
    criteria: store.criteria.criteria.map((c) =>
      c.id === criterionId ? { ...c, statement } : c,
    ),
  };
  await delay(undefined);
}

export async function removeCriterion(
  taskId: string,
  criterionId: string,
): Promise<void> {
  void taskId;
  store.criteria = {
    ...store.criteria,
    criteria: store.criteria.criteria.filter((c) => c.id !== criterionId),
  };
  await delay(undefined);
}

export async function setGroundTruth(
  trialId: string,
  criterionId: string,
  score: number,
): Promise<void> {
  void trialId;
  store.grade = {
    ...store.grade,
    entries: store.grade.entries.map((e) =>
      e.criterionId === criterionId ? { ...e, groundTruth: score } : e,
    ),
  };
  await delay(undefined);
}

/* ── credentials (SPEC §5.3c, §8.4j) ──────────────────────────────────── */

/**
 * These mirror `GET/POST/PATCH/DELETE /settings/credentials` field for field,
 * so swapping in the generated client stays a change to this file (SPEC §6.1).
 *
 * **`fetchCredentials` returns metadata and the server has nothing else to
 * return.** There is no `fetchCredentialSecret` here because there is no
 * endpoint behind one — the only path from a stored credential to plaintext is
 * the worker resolving it one step before a subprocess launch, which is not a
 * path the browser is on.
 */
export function credentialFromWire(
  wire: Omit<z.infer<typeof credentialWireSchema>, "fingerprint"> & { fingerprint?: string },
): Credential {
  return {
    id: wire.credential_id,
    provider: wire.provider,
    kind: wire.kind,
    label: wire.label,
    ...(wire.fingerprint ? { fingerprint: wire.fingerprint } : {}),
    hint: wire.hint,
    credentialSource: wire.credential_source,
    health: wire.health,
    usable: wire.usable,
    isDefault: wire.is_default,
    ...(wire.unusable_reason ? { unusableReason: wire.unusable_reason } : {}),
    ...(wire.default_max_concurrency
      ? { defaultMaxConcurrency: wire.default_max_concurrency }
      : {}),
    ...(wire.gateway_env ? { gatewayEnv: wire.gateway_env } : {}),
    ...(wire.lists_models ? { listsModels: true } : {}),
    ...(wire.tailnet_id ? { tailnetId: wire.tailnet_id } : {}),
    ...(wire.proxy_url ? { proxyUrl: wire.proxy_url } : {}),
    ...(wire.admin_credential_id
      ? { adminCredentialId: wire.admin_credential_id }
      : {}),
    ...(wire.stated_balance && wire.stated_balance_on
      ? { statedBalance: { amount: wire.stated_balance, on: wire.stated_balance_on } }
      : {}),
    createdAt: wire.created_at,
    ...(wire.last_used_at ? { lastUsedAt: wire.last_used_at } : {}),
    ...(wire.expires_at ? { expiresAt: wire.expires_at } : {}),
    ...(wire.revoked_at ? { revokedAt: wire.revoked_at } : {}),
  };
}

async function credentialResponse(response: Response): Promise<Credential> {
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiRequestError(
      requestErrorDetail(payload, response.status, "Credential"),
      response.status,
    );
  }
  return credentialFromWire(credentialWireSchema.parse(payload));
}

export async function fetchCredentials(
  signal?: AbortSignal,
  includeRevoked = false,
): Promise<readonly Credential[]> {
  const query = includeRevoked ? "?include_revoked=true" : "";
  const response = await fetch(`${API_BASE_URL}/settings/credentials${query}`, {
    method: "GET",
    cache: "no-store",
    signal,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiRequestError(
      requestErrorDetail(payload, response.status, "Credential"),
      response.status,
    );
  }
  return z.array(credentialWireSchema).parse(payload).map(credentialFromWire);
}

const credentialOptionWireSchema = z
  .object({
    provider: credentialProviderWireSchema,
    label: z.string().min(1),
    kinds: z.array(credentialKindWireSchema).min(1),
    delivery: z.string().min(1),
    task_secret_env: z.array(z.string().min(1)).default([]),
  })
  .transform(({ task_secret_env, ...option }) => ({
    ...option,
    taskSecretEnv: task_secret_env,
  }));

/** The deployment option list shared by REST and Zero. */
export const credentialOptionsWireSchema = z.array(credentialOptionWireSchema);

export async function fetchCredentialOptions(
  signal?: AbortSignal,
): Promise<readonly CredentialOption[]> {
  const response = await fetch(`${API_BASE_URL}/settings/credential-options`, {
    method: "GET",
    signal,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiRequestError(
      requestErrorDetail(payload, response.status, "Credential"),
      response.status,
    );
  }
  return credentialOptionsWireSchema.parse(payload);
}

function refuseShortSecret(secret: string): void {
  if (secret.length < MIN_CREDENTIAL_LENGTH) {
    throw new Error(
      `A credential shorter than ${MIN_CREDENTIAL_LENGTH} characters is refused: ` +
        "the artifact scrubber would replace every occurrence of it in trial " +
        "logs and verifier output, corrupting them.",
    );
  }
}

const tailnetSchema = z.object({ tailnet_id: z.string(), label: z.string(), saved_at: z.string().nullable().optional() });


/** Read names on demand. Only a write carries an auth key. */
export async function savedTailnets(
  change?: TailnetChange,
): Promise<readonly SavedTailnet[] | void> {
  const url = API_BASE_URL + "/settings/tailnets";
  if (change) {
    const result = "remove" in change
      ? await fetch(`${API_BASE_URL}/settings/tailnets/${encodeURIComponent(change.remove)}`, { method: "DELETE" })
      : await fetch(change.id ? `${API_BASE_URL}/settings/tailnets/${encodeURIComponent(change.id)}` : url, {
          method: change.id ? "PUT" : "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ label: change.label, secret: change.secret }),
        });
    if (!result.ok) {
      throw new Error(requestErrorDetail(await result.json().catch(() => null), result.status, "Credential"));
    }
    return;
  }
  const response = await fetch(url, { cache: "no-store" });
  if (!response.ok) throw new Error("Could not load Tailscale keys.");
  return z.array(tailnetSchema).parse(await response.json());
}

export async function addCredential(
  draft: CredentialDraft,
): Promise<Credential> {
  refuseShortSecret(draft.secret);
  const { adminCredentialId, statedBalance, proxyUrl, tailnetId, ...wire } = draft;
  return credentialResponse(
    await fetch(`${API_BASE_URL}/settings/credentials`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        ...wire,
        ...(proxyUrl ? { proxy_url: proxyUrl } : {}),
        ...(tailnetId ? { tailnet_id: tailnetId } : {}),
        ...(adminCredentialId ? { admin_credential_id: adminCredentialId } : {}),
        ...(statedBalance ? statedBalanceWire(statedBalance) : {}),
      }),
    }),
  );
}

export async function revokeCredential(credentialId: string): Promise<void> {
  await credentialResponse(
    await fetch(
      `${API_BASE_URL}/settings/credentials/${encodeURIComponent(credentialId)}`,
      { method: "DELETE" },
    ),
  );
}

export async function updateCredential(
  credentialId: string,
  patch: CredentialPatch,
): Promise<Credential> {
  if (patch.secret !== undefined) refuseShortSecret(patch.secret);
  const { adminCredentialId, statedBalance, proxyUrl, tailnetId, ...wire } = patch;
  return credentialResponse(
    await fetch(
      `${API_BASE_URL}/settings/credentials/${encodeURIComponent(credentialId)}`,
      {
        method: "PATCH",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          ...wire,
          ...(proxyUrl ? { proxy_url: proxyUrl } : {}),
        ...(tailnetId !== undefined ? { tailnet_id: tailnetId } : {}),
          ...(adminCredentialId === undefined
            ? {}
            : { admin_credential_id: adminCredentialId }),
          ...(statedBalance === undefined ? {} : statedBalanceWire(statedBalance)),
        }),
      },
    ),
  );
}

/** An entered balance as the API takes it; `null` sends both fields as null to clear. */
function statedBalanceWire(stated: CredentialStatedBalance | null) {
  return {
    stated_balance: stated?.amount ?? null,
    stated_balance_on: stated?.on ?? null,
  };
}

export async function setDefaultCredential(
  credentialId: string,
): Promise<Credential> {
  return credentialResponse(
    await fetch(
      `${API_BASE_URL}/settings/credentials/${encodeURIComponent(credentialId)}/default`,
      { method: "PUT" },
    ),
  );
}

const credentialUsageWireSchema = z.object({
  credential_id: z.string().uuid(),
  status: z.enum(["ok", "unavailable", "unsupported"]),
  detail: z.string(),
  windows: z.array(
    z.object({
      label: z.string().min(1),
      used_percent: z.number(),
      remaining_percent: z.number(),
      resets_at: z.string().datetime({ offset: true }).nullable(),
    }),
  ),
  balance: z
    .object({
      amount: z.string().min(1),
      currency: z.string().min(1),
      label: z.string().min(1),
    })
    .nullable(),
  spent: z
    .object({
      amount: z.string().min(1),
      currency: z.string().min(1),
      label: z.string().min(1),
    })
    .nullable(),
  checked_at: z.string().datetime({ offset: true }),
});

/** One click. The response is allowance only; the server has no secret to send. */
export async function checkCredentialUsage(): Promise<
  readonly CredentialUsage[]
> {
  return credentialUsageResponse(
    await fetch(`${API_BASE_URL}/settings/credentials/usage`, { method: "POST" }),
  );
}

/** The last click's answers, stored by the server until the next click. */
export async function fetchStoredCredentialUsage(
  signal?: AbortSignal,
): Promise<readonly CredentialUsage[]> {
  return credentialUsageResponse(
    await fetch(`${API_BASE_URL}/settings/credentials/usage`, {
      method: "GET",
      cache: "no-store",
      signal,
    }),
  );
}

/** Parses a usage answer list, shared by the Check usage POST and the stored-answer GET. */
async function credentialUsageResponse(
  response: Response,
): Promise<readonly CredentialUsage[]> {
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiRequestError(
      requestErrorDetail(payload, response.status, "Credential"),
      response.status,
    );
  }
  return credentialUsageListWireSchema.parse(payload);
}

/** Validate and map a saved usage feed once on REST and replica reads. */
export const credentialUsageListWireSchema = z.array(credentialUsageWireSchema).transform(
  /** Preserve the existing domain shape after the wire list validates. */ (rows): readonly CredentialUsage[] => rows.map(
    /** Map one saved report without retaining its wire names. */ (wire) => ({
      credentialId: wire.credential_id,
      status: wire.status,
      detail: wire.detail,
      windows: wire.windows.map(/** Keep each window's percentages and reset time. */ (window) => ({
        label: window.label,
        usedPercent: window.used_percent,
        remainingPercent: window.remaining_percent,
        ...(window.resets_at ? { resetsAt: window.resets_at } : {}),
      })),
      ...(wire.balance
        ? {
            balance: {
              amount: wire.balance.amount,
              currency: wire.balance.currency,
              label: wire.balance.label,
            },
          }
        : {}),
      ...(wire.spent
        ? {
            spent: {
              amount: wire.spent.amount,
              currency: wire.spent.currency,
              label: wire.spent.label,
            },
          }
        : {}),
      checkedAt: wire.checked_at,
    }),
  ),
);

const credentialModelsRefreshWireSchema = z.object({
  requested: z.array(z.object({ harness: z.string(), version: z.string() })),
});

/** Asks the main VM to list again each model list this sign-in belongs to, trying
 *  it first; resolves with the `harness`/`version` pairs it queued. */
export async function refreshCredentialModels(
  credentialId: string,
): Promise<readonly CliListing[]> {
  const response = await fetch(
    `${API_BASE_URL}/settings/credentials/${encodeURIComponent(credentialId)}/models/refresh`,
    { method: "POST" },
  );
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiRequestError(
      requestErrorDetail(payload, response.status, "Credential"),
      response.status,
    );
  }
  return credentialModelsRefreshWireSchema.parse(payload).requested;
}

const catalogRefreshWireSchema = z.object({
  cleared: z.array(z.string()),
});

/** Stores each public list and gateway listing now; resolves with the ids refreshed. */
export async function refreshCredentialCatalog(): Promise<readonly string[]> {
  const response = await fetch(
    `${API_BASE_URL}/settings/credentials/catalogs/refresh`,
    { method: "POST" },
  );
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiRequestError(
      requestErrorDetail(payload, response.status, "Model catalog"),
      response.status,
    );
  }
  return catalogRefreshWireSchema.parse(payload).cleared;
}

/** Refresh one harness's published CLI versions. */
export async function refreshHarnessReleases(harness: string): Promise<void> {
  const response = await fetch(`${API_BASE_URL}/agents/harness-releases/${encodeURIComponent(harness)}/refresh`, { method: "POST" });
  if (!response.ok) {
    const payload: unknown = await response.json().catch(/** Keep an unreadable error body empty. */ () => null);
    throw new ApiRequestError(requestErrorDetail(payload, response.status, "Harness releases"), response.status);
  }
}

/* ── self-hosted model servers (ticket 144, ADR-0006) ─────────────────── */

/**
 * Mirrors `/settings/endpoints` field for field. No secret is readable here:
 * the read model carries shadows (`has_upstream_key`), never material.
 */
const studioLoadRequestWireSchema = z.object({
  context_length: z.number().int().positive(),
  lanes: z.number().int().positive(),
  gguf_variant: z.string().nullable(),
  cache_type_kv: z.string().nullable(),
  speculative_type: z.string().nullable(),
  gpu_memory_mode: z.string().nullable(),
  llama_extra_args: z.array(z.string()),
});

/** Translate saved load preferences without replacing the observed server facts. */
function studioRequestFromWire(value: z.infer<typeof studioLoadRequestWireSchema>): StudioLoadRequest {
  return { contextLength: value.context_length, lanes: value.lanes,
    ggufVariant: value.gguf_variant, cacheTypeKv: value.cache_type_kv,
    speculativeType: value.speculative_type, gpuMemoryMode: value.gpu_memory_mode,
    llamaExtraArgs: value.llama_extra_args };
}

const studioLoadOptionsWireSchema = z.object({
  requested: studioLoadRequestWireSchema.nullable().default(null),
  native_context_length: z.number().int().positive().nullable(),
  context_length: z.number().int().positive().nullable(),
  parallel_slots: z.number().int().positive().nullable(),
  gguf_variant: z.string().nullable(),
  speculative_decoding: z.boolean().nullable(),
  server_build: z.string().nullable(),
  settings: z.record(z.string(), z.union([z.string(), z.array(z.string())])).default({}),
});
const endpointModelWireSchema = z.object({
  model_id: z.string().min(1),
  display_name: z.string(),
  gateway_alias: z.string().min(1),
  harbor_model_name: z.string().min(1),
  supports_tools: z.boolean().nullable(),
  supports_vision: z.boolean().nullable(),
  supports_reasoning: z.boolean().nullable(),
  reasoning_efforts: z.array(z.string()).nullable().default(null),
  default_reasoning_effort: z.string().nullable().default(null),
  context_length: z.number().int().nonnegative().nullable(),
  loaded: z.boolean().nullable(),
  model_format: z.string().nullable().default(null),
  quantization: z.string().nullable().default(null),
  declared_quantization: z.string().nullable().default(null),
  quantization_source: z.enum(["probed", "declared"]).nullable().default(null),
  quantization_unrecognized: z.boolean().default(false),
  training_context_length: z.number().int().positive().nullable().default(null),
  parameter_count: z.number().int().positive().nullable().default(null),
  size_bytes: z.number().int().positive().nullable().default(null),
  parallel_slots: z.number().int().positive().nullable().default(null),
  speculative_decoding: z.boolean().nullable().default(null),
  server_build: z.string().nullable().default(null),
  judge_certified: z.boolean(),
  judge_certified_at: z.string().nullable(),
  judge_certification_reason: z.string().nullable(),
  seen_at: z.string(),
  disappeared_at: z.string().nullable(),
  load_options: studioLoadOptionsWireSchema.nullable().default(null),
  sampling: z
    .record(z.string(), z.union([z.number(), z.string()]))
    .nullable()
    .default(null),
  sampling_fields: z
    .array(
      z.object({
        name: z.string().min(1),
        label: z.string(),
        description: z.string(),
        kind: z.enum(["float", "int", "choice"]),
        minimum: z.number(),
        maximum: z.number().nullable(),
        exclusive_minimum: z.boolean(),
        protocols: z.array(z.string()),
        choices: z.array(z.string()).default([]),
      }),
    )
    .default([]),
});
export const endpointWireSchema = z.object({
  endpoint_id: z.string().uuid(),
  label: z.string(),
  access: z.enum(["relay", "public_url"]),
  server_kind: z.string().min(1).nullable(),
  public_url: z.string().nullable(),
  relay_port: z.number().int().positive().nullable(),
  has_upstream_key: z.boolean(),
  anthropic_dialect: z.boolean(),
  // `.catch`, as with `credential.health`: a status added server-side must
  // not fail the whole list.
  status: z
    .enum(["pending", "connected", "disconnected", "revoked", "unknown"])
    .catch("unknown"),
  created_at: z.string(),
  last_seen_at: z.string().nullable(),
  last_probe_at: z.string().nullable(),
  revoked_at: z.string().nullable(),
  probe_reason: z.string().nullable().optional(),
  models: z.array(endpointModelWireSchema).default([]),
});
const connectorWireSchema = z.object({
  frpc_toml: z.string().min(1),
  // The connector verifies the relay against this CA; `frpc.toml` names the
  // file, so both travel together or the tunnel refuses to start.
  ca_pem: z.string().min(1),
  ca_file_name: z.string().min(1),
  run_commands: z.record(z.string(), z.string()),
  relay_host: z.string().min(1),
  relay_port: z.number().int().positive(),
  assigned_port: z.number().int().positive(),
  frp_version: z.string().min(1),
  downloads: z.array(
    z.object({
      platform: z.string().min(1),
      url: z.string().min(1),
      sha256: z.string().min(1),
      binary: z.string().min(1),
    }),
  ),
});
const endpointCreatedWireSchema = z.object({
  endpoint: endpointWireSchema,
  connector: connectorWireSchema.nullable(),
});

/** One endpoint read from the wire, its snake_case fields mapped to camelCase. */
export function endpointFromWire(
  wire: z.infer<typeof endpointWireSchema>,
): ModelEndpoint {
  return {
    id: wire.endpoint_id,
    label: wire.label,
    access: wire.access,
    ...(wire.server_kind ? { serverKind: wire.server_kind } : {}),
    ...(wire.public_url ? { publicUrl: wire.public_url } : {}),
    ...(wire.relay_port ? { relayPort: wire.relay_port } : {}),
    hasUpstreamKey: wire.has_upstream_key,
    anthropicDialect: wire.anthropic_dialect,
    status: wire.status,
    createdAt: wire.created_at,
    ...(wire.last_seen_at ? { lastSeenAt: wire.last_seen_at } : {}),
    ...(wire.last_probe_at ? { lastProbeAt: wire.last_probe_at } : {}),
    ...(wire.revoked_at ? { revokedAt: wire.revoked_at } : {}),
    ...(wire.probe_reason ? { probeReason: wire.probe_reason } : {}),
    models: wire.models
      .filter((model) => model.disappeared_at === null)
      .map((model) => ({
        modelId: model.model_id,
        displayName: model.display_name,
        gatewayAlias: model.gateway_alias,
        harborModelName: model.harbor_model_name,
        supportsTools: model.supports_tools,
        supportsVision: model.supports_vision,
        supportsReasoning: model.supports_reasoning,
        reasoningEfforts: model.reasoning_efforts,
        defaultReasoningEffort: model.default_reasoning_effort,
        contextLength: model.context_length,
        loaded: model.loaded,
        modelFormat: model.model_format,
        quantization: model.quantization,
        declaredQuantization: model.declared_quantization,
        quantizationSource: model.quantization_source,
        quantizationUnrecognized: model.quantization_unrecognized,
        trainingContextLength: model.training_context_length,
        parameterCount: model.parameter_count,
        sizeBytes: model.size_bytes,
        parallelSlots: model.parallel_slots,
        speculativeDecoding: model.speculative_decoding,
        serverBuild: model.server_build,
        judgeCertified: model.judge_certified,
        ...(model.judge_certified_at
          ? { judgeCertifiedAt: model.judge_certified_at }
          : {}),
        ...(model.judge_certification_reason
          ? { judgeCertificationReason: model.judge_certification_reason }
          : {}),
        seenAt: model.seen_at,
        loadOptions: model.load_options
          ? {
              requested: model.load_options.requested ? studioRequestFromWire(model.load_options.requested) : null,
              nativeContextLength: model.load_options.native_context_length,
              contextLength: model.load_options.context_length,
              parallelSlots: model.load_options.parallel_slots,
              ggufVariant: model.load_options.gguf_variant,
              speculativeDecoding: model.load_options.speculative_decoding,
              serverBuild: model.load_options.server_build,
              settings: model.load_options.settings,
            }
          : null,
        sampling: model.sampling,
        samplingFields: model.sampling_fields.map((field) => ({
          name: field.name,
          label: field.label,
          description: field.description,
          kind: field.kind,
          minimum: field.minimum,
          maximum: field.maximum,
          exclusiveMinimum: field.exclusive_minimum,
          protocols: field.protocols,
          choices: field.choices,
        })),
      })),
  };
}

async function endpointResponse(response: Response): Promise<unknown> {
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiRequestError(
      requestErrorDetail(payload, response.status, "Endpoint"),
      response.status,
    );
  }
  return payload;
}

/** Read the owner's live endpoints, with revoked history included only on explicit opt-in. */
export async function fetchEndpoints(
  signal?: AbortSignal,
  includeRevoked = false,
): Promise<readonly ModelEndpoint[]> {
  const response = await fetch(
    `${API_BASE_URL}/settings/endpoints?include_revoked=${includeRevoked}`,
    { method: "GET", signal },
  );
  return z
    .array(endpointWireSchema)
    .parse(await endpointResponse(response))
    .map(endpointFromWire);
}

/** Read one owned endpoint after a Studio action has finished. */
export async function fetchEndpoint(endpointId: string): Promise<ModelEndpoint> {
  const response = await fetch(
    `${API_BASE_URL}/settings/endpoints/${encodeURIComponent(endpointId)}`,
    { method: "GET" },
  );
  return endpointFromWire(endpointWireSchema.parse(await endpointResponse(response)));
}

export async function createEndpoint(
  draft: EndpointDraft,
): Promise<EndpointCreated> {
  const response = await fetch(`${API_BASE_URL}/settings/endpoints`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      access: draft.access,
      ...(draft.label ? { label: draft.label } : {}),
      ...(draft.localPort ? { local_port: draft.localPort } : {}),
      ...(draft.publicUrl ? { public_url: draft.publicUrl } : {}),
      ...(draft.upstreamApiKey
        ? { upstream_api_key: draft.upstreamApiKey }
        : {}),
    }),
  });
  const wire = endpointCreatedWireSchema.parse(
    await endpointResponse(response),
  );
  return {
    endpoint: endpointFromWire(wire.endpoint),
    ...(wire.connector
      ? {
          connector: {
            frpcToml: wire.connector.frpc_toml,
            caPem: wire.connector.ca_pem,
            caFileName: wire.connector.ca_file_name,
            runCommands: wire.connector.run_commands,
            relayHost: wire.connector.relay_host,
            relayPort: wire.connector.relay_port,
            assignedPort: wire.connector.assigned_port,
            frpVersion: wire.connector.frp_version,
            downloads: wire.connector.downloads,
          },
        }
      : {}),
  };
}

export async function revokeEndpoint(
  endpointId: string,
): Promise<ModelEndpoint> {
  const response = await fetch(
    `${API_BASE_URL}/settings/endpoints/${endpointId}`,
    { method: "DELETE" },
  );
  return endpointFromWire(
    endpointWireSchema.parse(await endpointResponse(response)),
  );
}

/** Edit label, public URL, and/or the server token in place. A field left
 *  out of `patch` is kept; `upstreamApiKey: null` clears the stored token. */
export async function updateEndpoint(
  endpointId: string,
  patch: EndpointPatch,
): Promise<ModelEndpoint> {
  const body: Record<string, unknown> = {};
  if ("label" in patch) body.label = patch.label;
  if ("publicUrl" in patch) body.public_url = patch.publicUrl;
  if ("upstreamApiKey" in patch) body.upstream_api_key = patch.upstreamApiKey ?? null;
  const response = await fetch(
    `${API_BASE_URL}/settings/endpoints/${endpointId}`,
    {
      method: "PATCH",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    },
  );
  return endpointFromWire(
    endpointWireSchema.parse(await endpointResponse(response)),
  );
}

/** Declare (or clear, with null) a GGUF quantization; one made after a rejected
    report is the override, and clearing it brings the mark back. */
export async function declareEndpointModelQuantization(
  endpointId: string,
  gatewayAlias: string,
  declaredQuantization: string | null,
): Promise<void> {
  const response = await fetch(
    `${API_BASE_URL}/settings/endpoints/${endpointId}/models/${encodeURIComponent(gatewayAlias)}`,
    {
      method: "PATCH",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ declared_quantization: declaredQuantization }),
    },
  );
  await endpointResponse(response);
}

/** Replace a model's sampling: a field left out or null uses the server default. */
export async function setEndpointModelSampling(
  endpointId: string,
  gatewayAlias: string,
  sampling: Readonly<Record<string, number | string | null>>,
): Promise<void> {
  const response = await fetch(
    `${API_BASE_URL}/settings/endpoints/${endpointId}/models/${encodeURIComponent(gatewayAlias)}/sampling`,
    {
      method: "PUT",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ sampling }),
    },
  );
  await endpointResponse(response);
}

/** Probe the server, refresh its model list, and register the models on the
    gateway. The response carries `probeReason` when the probe failed. */
export async function refreshEndpoint(
  endpointId: string,
): Promise<ModelEndpoint> {
  const response = await fetch(
    `${API_BASE_URL}/settings/endpoints/${endpointId}/refresh`,
    { method: "POST" },
  );
  return endpointFromWire(
    endpointWireSchema.parse(await endpointResponse(response)),
  );
}

export async function certifyEndpointJudge(
  endpointId: string,
  gatewayAlias: string,
): Promise<void> {
  const response = await fetch(
    `${API_BASE_URL}/settings/endpoints/${endpointId}/models/${encodeURIComponent(gatewayAlias)}/certify-judge`,
    { method: "POST" },
  );
  endpointModelWireSchema.parse(await endpointResponse(response));
}

const studioLoadStatusWireSchema = z.object({
  state: z.enum(["loading", "loaded", "failed", "idle"]),
  phase: z.string().nullable().optional(),
  fraction: z.number().nullable().optional(),
  bytes_loaded: z.number().int().nullable().optional(),
  bytes_total: z.number().int().nullable().optional(),
  error: z.string().nullable().optional(),
  started_at: z.string().nullable().optional(),
});

function studioLoadStatusFromWire(
  wire: z.infer<typeof studioLoadStatusWireSchema>,
): StudioLoadStatus {
  return {
    state: wire.state,
    phase: wire.phase ?? null,
    fraction: wire.fraction ?? null,
    bytesLoaded: wire.bytes_loaded ?? null,
    bytesTotal: wire.bytes_total ?? null,
    error: wire.error ?? null,
    startedAt: wire.started_at ?? null,
  };
}

/** Begin loading a model on an Unsloth Studio endpoint. 202: the job runs in
    the background and `loadProgress` reads where it stands. */
export async function loadStudioModel(
  endpointId: string,
  gatewayAlias: string,
  request: StudioLoadRequest,
): Promise<StudioLoadStatus> {
  const response = await fetch(
    `${API_BASE_URL}/settings/endpoints/${endpointId}/models/${encodeURIComponent(gatewayAlias)}/load`,
    {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        context_length: request.contextLength,
        lanes: request.lanes,
        gguf_variant: request.ggufVariant,
        cache_type_kv: request.cacheTypeKv,
        speculative_type: request.speculativeType,
        gpu_memory_mode: request.gpuMemoryMode,
        llama_extra_args: request.llamaExtraArgs,
      }),
    },
  );
  return studioLoadStatusFromWire(
    studioLoadStatusWireSchema.parse(await endpointResponse(response)),
  );
}

/** Unload the running model; returns the endpoint the way `refresh` does. */
export async function unloadStudioModel(
  endpointId: string,
  gatewayAlias: string,
): Promise<ModelEndpoint> {
  const response = await fetch(
    `${API_BASE_URL}/settings/endpoints/${endpointId}/models/${encodeURIComponent(gatewayAlias)}/unload`,
    { method: "POST" },
  );
  return endpointFromWire(
    endpointWireSchema.parse(await endpointResponse(response)),
  );
}

export async function studioLoadProgress(
  endpointId: string,
  gatewayAlias: string,
): Promise<StudioLoadStatus> {
  const response = await fetch(
    `${API_BASE_URL}/settings/endpoints/${endpointId}/models/${encodeURIComponent(gatewayAlias)}/load-progress`,
    { method: "GET" },
  );
  return studioLoadStatusFromWire(
    studioLoadStatusWireSchema.parse(await endpointResponse(response)),
  );
}

const jobLogSchema = z.object({
  phase: z.string(),
  path: z.string(),
  status: z.enum(["available", "missing", "unavailable", "too_large", "withheld", "pending"]),
  content: z.string().nullable(),
  truncated: z.boolean(),
  streaming: z.boolean().optional(),
});

export async function fetchJobLogs(jobId: string) {
  return z.array(jobLogSchema).parse(await apiJson(`/jobs/${jobId}/logs`));
}
