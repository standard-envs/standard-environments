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

/* ── ATIF v2.0 wire types (the `atif` 2.0.0 SDK's `v2/models.py`) ──────── */

/** A vocabulary the SDK leaves open: known values complete, and later ones still read. */
type Open<Known extends string> = Known | (string & {});
type JsonObject = Readonly<Record<string, unknown>>;
/** A v2 entity: any field may be absent or null, and each namespace in `extensions` is its producer's own. */
type Wire<Fields> = { readonly [Key in keyof Fields]?: Fields[Key] | null } & {
  readonly extensions?: Readonly<Record<string, JsonObject>> | null;
};

export type AtifV2Blob = Wire<{ digest: string; uri: string; media_type: string; size_bytes: number; filename: string }>;

/** How one field was cut short or redacted. */
export type AtifV2FieldModification = Wire<{
  truncation: Wire<{ original_bytes: number; strategy: Open<"head" | "tail" | "head_tail">; blob: AtifV2Blob }>;
  redactions: readonly Wire<{
    strategy: Open<"omitted" | "masked" | "hashed">;
    reason: Open<"pii" | "secret" | "policy" | "other">;
    code: string;
    count: number;
  }>[];
}>;
/** Field name to what was done to it. */
export type AtifV2ModifiedFields = Readonly<Record<string, AtifV2FieldModification>>;

export type AtifV2Error = Wire<{ code: string; message: string }>;

/** One block of a step's content or an action's output; an `action` block points at an action. */
export type AtifV2ContentPart = Wire<{
  type: Open<"text" | "reasoning" | "data" | "image" | "audio" | "video" | "document" | "action">;
  text: string;
  reasoning: Wire<{ text: string; summarized: boolean; signature: string }>;
  data: JsonObject;
  source: AtifV2Blob & { readonly duration_sec?: number | null };
  action_id: string;
  modified_fields: AtifV2ModifiedFields;
}>;

interface AtifV2Tokens {
  input_tokens: number; output_tokens: number; cache_read_tokens: number; cache_write_tokens: number;
  reasoning_tokens: number; cost_usd: number;
}
/** One model's or modality's share of a usage record. */
export type AtifV2GranularUsage = Wire<AtifV2Tokens & { model_name: string; modality: string }>;
export type AtifV2CostSource = Open<"reported" | "estimated">;

export type AtifV2StepMetrics = Wire<AtifV2Tokens & {
  cost_source: AtifV2CostSource;
  retry_count: number; time_to_first_token_ms: number; duration_ms: number; response_id: string;
  prompt_token_ids: readonly number[]; completion_token_ids: readonly number[]; logprobs: readonly number[];
  granular: readonly AtifV2GranularUsage[];
}>;

export type AtifV2FinalMetrics = Wire<{
  total_input_tokens: number; total_output_tokens: number; total_cache_read_tokens: number;
  total_cache_write_tokens: number; total_reasoning_tokens: number; total_cost_usd: number;
  cost_source: AtifV2CostSource;
  total_steps: number; total_llm_calls: number; total_duration_ms: number;
  granular: readonly AtifV2GranularUsage[];
}>;

export type AtifV2Model = Wire<{
  name: string; provider: string; version: string; identifier: string;
  reasoning_effort: string; reasoning_budget: number; context_window_tokens: number;
  supported_modalities: readonly string[]; parameters: JsonObject;
}>;

/** A skill, MCP server, subagent or tool the agent was given. */
type AtifV2Definition<Fields> = Wire<Fields & {
  description: string; version: string; uri: string; identifier: string;
}> & { readonly name: string };

export type AtifV2Agent = Wire<{
  name: string; version: string; role: string; identifier: string;
  model: AtifV2Model;
  system_instructions: string;
  skills: readonly AtifV2Definition<{ type: string; source: AtifV2Blob }>[];
  mcp_servers: readonly AtifV2Definition<{
    transport: Open<"stdio" | "sse" | "streamable_http" | "in_process">;
    command: string; args: readonly string[]; tools: readonly string[];
  }>[];
  subagents: readonly AtifV2Definition<{
    model_name: string; system_instructions: string; allowed_tools: readonly string[];
    modified_fields: AtifV2ModifiedFields;
  }>[];
  tools: readonly AtifV2Definition<{
    title: string; input_schema: JsonObject; output_schema: JsonObject; annotations: JsonObject;
    executor: string; mcp_server: string;
  }>[];
  modified_fields: AtifV2ModifiedFields;
}>;

export type AtifV2Environment = Wire<{
  name: string; os: string; os_version: string; arch: string; cwd: string; shell: string; identifier: string;
  sandbox: Wire<{
    type: string; image: string; network_restricted: boolean; filesystem_restricted: boolean;
    writable_roots: readonly string[]; approval_mode: string;
  }>;
  vcs: Wire<{
    system: Open<"git" | "jj" | "hg" | "perforce" | "other">;
    repo_uri: string; root_dir: string; branch: string; commit: string; dirty: boolean; diff: AtifV2Blob;
  }>;
}>;

/** Who allowed or refused an action; separate from whether the action then failed. */
export type AtifV2Approval = Wire<{
  decision: Open<"approved" | "rejected" | "timeout">;
  authority: Open<"user" | "agent" | "policy">;
  reason: string; reviewer: string; decision_time: string;
}>;

export type AtifV2Compaction = Wire<{
  trigger: Open<"limit" | "manual" | "agent" | "subagent_handoff" | "pruning" | "injection">;
  boundary: Open<"replace" | "truncate" | "append">;
  event_id_start: string; event_id_end: string; step_id_start: number; step_id_end: number;
  summary: string; tokens_before: number; tokens_after: number; compaction_trajectory_id: string;
}>;

type AtifV2Participant = Wire<{ name: string; trajectory_id: string; identifier: string }>;
/** The canonical actions nothing here opens yet, kept as their own JSON. */
type AtifV2OtherAction =
  | "multi" | "elicitation" | "timer" | "synthetic_context" | "task_status" | "task_list" | "task_stop"
  | "shell_send_input" | "script_exec" | "file_read" | "file_search" | "file_list" | "file_move"
  | "file_delete" | "generate_media" | "mcp_tool" | "extension" | "resource_discovery";

/** What an action did in terms every harness shares: one variant is set, named by `type`. */
export type AtifV2CanonicalAction = Wire<Record<AtifV2OtherAction, JsonObject> & {
  type: string;
  reason: string;
  /** The MCP server behind the action, whichever variant is set. */
  mcp: Wire<{ server_name: string; server_identifier: string; tool_name: string }>;
  shell_command: Wire<{ task_id: string; cwd: string; command: string; exit_code: number; timeout_sec: number }>;
  file_write: Wire<{
    scope: string; path: string; operation: Open<"create" | "edit" | "append">; diff: string;
    lines_added: number; lines_deleted: number; before_digest: string; after_digest: string;
  }>;
  search: Wire<{ query: string; source: string }>;
  web_fetch: Wire<{ method: string; url: string; headers: JsonObject; request_body: string; response_status: number }>;
  skill_activate: Wire<{ skill_name: string; skill_identifier: string; prompt: string }>;
  skill_reference: Wire<{ skill_name: string; skill_identifier: string; path: string }>;
  skill_script: Wire<{
    skill_name: string; skill_identifier: string; script_name: string; arguments: readonly string[]; cwd: string;
  }>;
  subagent: Wire<{
    trajectory_id: string; uri: string; agent_name: string; agent_identifier: string; prompt: string;
    usage: AtifV2FinalMetrics;
  }>;
  message_send: Wire<{
    sender: AtifV2Participant; recipients: readonly AtifV2Participant[]; broadcast: boolean;
    task_id: string; channel_id: string; thread_id: string; message_id: string; message: string;
  }>;
  message_read: Wire<{
    channel_id: string; thread_id: string; message_ids: readonly string[];
    senders: readonly AtifV2Participant[]; wait: boolean;
  }>;
}>;

/** A tool call and its outcome. `name` is absent on an event that only updates an earlier action. */
export type AtifV2Action = Wire<{
  event_ids: readonly string[];
  type: Open<"tool" | "system" | "user_interaction" | "policy" | "internal">;
  parent_action_id: string;
  executor: Open<"client" | "environment" | "provider" | "external">;
  environment_name: string; task_id: string; task_detached: boolean;
  errored: boolean; error: AtifV2Error;
  name: string; uri: string; arguments: JsonObject;
  approval: AtifV2Approval;
  output: readonly AtifV2ContentPart[];
  canonical: AtifV2CanonicalAction;
  model: AtifV2Model; metrics: AtifV2StepMetrics;
  start_time: string; end_time: string;
  modified_fields: AtifV2ModifiedFields;
}> & { readonly action_id: string };

export type AtifV2Citation = Wire<{ uri: string; title: string; cited_text: string }>;
/** Why a trajectory, or a step copied into one, descends from another. */
export type AtifV2LineageReason =
  Open<"subagent" | "fork" | "rewind" | "retry" | "candidate" | "compaction" | "continuation" | "other">;

/** One turn. `step_id` is always set in a `trajectories` document and may be absent in an event. */
export type AtifV2Step = Wire<{
  step_id: number; event_ids: readonly string[];
  original_trajectory_id: string; original_trajectory_reason: AtifV2LineageReason;
  agent_name: string; start_time: string; end_time: string;
  model: AtifV2Model;
  compaction: AtifV2Compaction;
  content: readonly AtifV2ContentPart[];
  actions: readonly AtifV2Action[];
  citations: readonly AtifV2Citation[];
  error: AtifV2Error; stop_reason: string; metrics: AtifV2StepMetrics;
  modified_fields: AtifV2ModifiedFields;
}> & { readonly source: Open<AtifSource> };

interface AtifV2Shared {
  title: string; principal: Wire<{ identifier: string }>; start_time: string; end_time: string;
  final_metrics: AtifV2FinalMetrics; tags: readonly string[];
}
export type AtifV2Session = Wire<AtifV2Shared>;

/** A run's metadata: whole in a `trajectory` record, partial in an event's patch. */
export type AtifV2Trajectory = Wire<AtifV2Shared & {
  parent_trajectory_id: string; parent_reason: AtifV2LineageReason; parent_event_id: string;
  parent_action_id: string; parent_step_id: number; parent_steps_excluded: boolean;
  ancestor_trajectory_ids: readonly string[]; child_trajectory_ids: readonly string[]; trajectory_depth: number;
  version: string; notes: string;
  status: Open<"running" | "completed" | "failed" | "cancelled" | "max_steps" | "context_limit">;
  error: AtifV2Error;
  agent: AtifV2Agent;
  environments: readonly AtifV2Environment[];
  step_count: number; first_step_id: number;
  modified_fields: AtifV2ModifiedFields;
}>;

/** One line of a live stream: a session, trajectory, step or action slice, or a rewind alone. */
export type AtifV2Event = Wire<{
  branch: { readonly after_event_id?: string | null; readonly reason?: Open<"rewind" | "retry"> | null };
  seq: number; response_id: string;
  session: AtifV2Session; trajectory: AtifV2Trajectory; step: AtifV2Step; action: AtifV2Action;
}> & { readonly event_id: string; readonly timestamp: string };

/** One line of a v2 document. Line 1 is `meta`, which says which kind of document follows. */
export type AtifV2Record = { readonly session_id?: string | null; readonly trajectory_id?: string | null } & (
  | { readonly type: "meta"; readonly meta: AtifV2Meta }
  | { readonly type: "event"; readonly event: AtifV2Event }
  | { readonly type: "session"; readonly session: AtifV2Session }
  | { readonly type: "trajectory"; readonly trajectory: AtifV2Trajectory }
  | { readonly type: "step"; readonly step: AtifV2Step }
  | { readonly type: "extension"; readonly extension: AtifV2Extension }
);
/** `manifest` previews the sessions and trajectories whose own records follow. */
export type AtifV2Meta = Wire<{ create_time: string; manifest: JsonObject }> & {
  readonly schema_version: string;
  readonly document_type: Open<"events" | "trajectories">;
};
export interface AtifV2Extension { readonly namespace: string; readonly data: JsonObject }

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
