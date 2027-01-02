import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

import { DatasetRequestError, datasetJson, errorDetail } from "./dataset-client";
import { assertEddBoardId, eddScaffoldPreviewInputSchema } from "./edd-client";
import { workflowOutcomesSchema } from "./workflow-outcomes";

// The refinement service's records become front-end types here and nowhere else (ADR-0086).
// A field a page doesn't read is dropped, and a status it doesn't know stays as its word.
// Review note: a field is required here only where the service's record format requires it, and takes null where
// it does; version 1 has required them from the start, so a document missing one is broken and reads as unavailable.

const countSchema = z.number().int().nonnegative();
const noteSchema = z
  // `last_attempt` is the service's own field on a note (records-v1.json, STA-1934).
  .object({ summary: z.string(), code: z.string().optional(), last_attempt: z.string().nullish() })
  .nullable();
const actionInputSchema = z.object({
  name: z.unknown().optional(),
  type: z.unknown().optional(),
  choices: z.array(z.string()).nullable(),
  required: z.unknown().optional(),
  round_ids: z.unknown().optional(),
});
const actionSchema = z.object({
  id: z.string(),
  label: z.string(),
  note: noteSchema.optional(),
  enabled: z.boolean(),
  why_not: z.string().nullable(),
  input: z.array(actionInputSchema),
});
/** One lane of a group, with the round whose plan it has or waits for. */
const memberSchema = z.object({ lane: z.string(), round: z.string() });
/** The grouped lanes gathering for a workflow's next master, and how the group before ended. */
const groupSchema = z.object({
  number: z.number(),
  done: z.array(memberSchema),
  review: z.array(memberSchema),
  waiting: z.array(memberSchema),
  failed: z.array(memberSchema),
  missing: z.array(z.string()),
  asked: z.boolean(),
  waits_for_button: z.boolean(),
  picked: z.array(z.string()),
  note: noteSchema,
  last: z.object({ number: z.number(), round: z.string().nullable(), note: noteSchema }).nullable(),
});
/** One active work item on a workflow: a live round, importing run, or pending master. */
const workflowActivitySchema = z.object({ kind: z.string(), lane: z.string().nullable(), phase: z.string() });
/** One plan awaiting review on a workflow. */
const workflowReviewSchema = z.object({ kind: z.string(), lane: z.string().nullable() });
const workflowSchema = z.object({
  id: z.string(),
  status: z.string(),
  problem: noteSchema,
  lanes: countSchema.optional(),
  lanes_on: z.number(),
  runs: z.number(),
  open: countSchema.optional(),
  hide_off: z.boolean().optional(),
  // Review note: the service's record format has required these since its first version, as it has a round's
  // `kind`, `group` and `sources`. A default would pass a broken answer off as a workflow with no group.
  master_due: z.boolean(),
  active: z.array(workflowActivitySchema).optional(),
  review: z.array(workflowReviewSchema).optional(),
  group: groupSchema.nullable(),
  actions: z.array(actionSchema),
});
/** One explicit lane setting summary; typed or redacted values arrive as null. */
const laneOverrideSchema = z.object({
  name: z.string(),
  label: z.string(),
  value: z.union([z.string(), z.number().int().nonnegative()]).nullable(),
});
/** Selected ended run identity, canonical save instant and millisecond activity for a hosted lane. */
const laneOrderingSchema = z.object({
  run: z.string().nullable(),
  run_id: z.string().nullable(),
  saved_at: z.string().nullable(),
  activity_ms: z.number().int().nonnegative(),
});
const laneSchema = z.object({
  workflow: z.string(),
  name: z.string(),
  on: z.boolean(),
  grouping: z.string(),
  overrides: z.array(laneOverrideSchema).optional(),
  ordering: laneOrderingSchema.optional(),
  status: z.string(),
  runs: z.number(),
  open: z.number(),
  next_run: z.string().nullable(),
  actions: z.array(actionSchema),
});
const launchSchema = z.object({
  launch_phase: z.enum(["SCHEDULED", "RUNNING"]).optional(),
  pid: z.number().int().positive().optional(),
});

/** Current Batch launch details supplied by the service. */
export interface BatchLaunch {
  readonly launchPhase?: z.infer<typeof launchSchema>["launch_phase"];
  readonly pid?: number;
}

/** Keep the worker PID separate from the phase, which can arrive first. */
export function launchOf(row: z.infer<typeof launchSchema>): BatchLaunch {
  return { launchPhase: row.launch_phase, pid: row.pid };
}

const runSchema = z.object({
  ...launchSchema.shape,
  workflow: z.string(),
  lane: z.string(),
  name: z.string(),
  saved_at: z.string().nullable().optional(),
  importing_since: z.string().nullable(),
  waiting: noteSchema,
  round: z.string().nullable(),
  rounds: z.array(z.string()),
  finished: z.boolean(),
  trace_files: z.number(),
  refined: z.boolean(),
  actions: z.array(actionSchema),
  refined_by: z.string().nullable(),
  refined_at: z.string().nullable(),
  outcomes: workflowOutcomesSchema.nullable(),
  board: noteSchema,
});
const stageSchema = z.object({
  label: z.string(),
  status: z.string(),
  started_at: z.string().nullable(),
  ended_at: z.string().nullable(),
});
/** A round's steps; the service lists them in their own order, so their `position` is not read. */
export function stagesOf(stages: z.infer<typeof stageSchema>[]): RefinementStage[] {
  return stages.map((stage) => ({ label: stage.label, status: stage.status, startedAt: stage.started_at, endedAt: stage.ended_at }));
}
/** A round's run: its folder, which the service knows it by, and the app's own name where it has one. */
const runFields = { lane: z.string().nullable(), run: z.string().nullable(), run_name: z.string().optional() };
export const roundSchema = z.object({
  ...launchSchema.shape,
  id: z.string(),
  // "lane", "master" or "custom".
  kind: z.string(),
  ...runFields,
  group: z.number().nullable(),
  /** The rounds a master planned from; an earlier master among them has no lane. */
  sources: z.array(z.object({ ...runFields, round: z.string() })),
  workflow: z.string().nullable(),
  status: z.string(),
  created_at: z.string().nullable(),
  retry_of: z.string().nullable(),
  agent: z.object({ cli: z.string(), model: z.string(), effort: z.string() }),
  stages: z.array(stageSchema),
  failure: noteSchema,
  actions: z.array(actionSchema),
});
/** A service-selected tracker row; unknown roles and phases stay as their words. */
const trackerRowSchema = z.object({
  round: z.string(),
  role: z.string(),
  phase: z.string().nullable(),
  at: z.string().nullable(),
  queued_at: z.string().nullable(),
  pr_url: z.string().nullable(),
});
/** One document of the service. The list of workflows answers no runs, rounds or tracker. */
const documentSchema = z.object({
  workflows: z.array(workflowSchema),
  lanes: z.array(laneSchema),
  runs: z.array(runSchema).optional(),
  rounds: z.array(roundSchema).optional(),
  tracker: z.array(trackerRowSchema).optional(),
});

const settingModelSchema = z.object({
  value: z.string(),
  efforts: z.array(z.string()),
  added: z.boolean().optional(),
});
const settingSchema = z.object({
  lane: z.string().nullable(),
  name: z.string(),
  type: z.string(),
  label: z.string(),
  help: z.string(),
  placeholder: z.string().nullable().optional().default(null),
  cleared_value: countSchema.optional().catch(undefined),
  choices: z
    .array(
      z.object({
        value: z.string(),
        label: z.string(),
        // An agent's CLI lists its models; the app's API leaves them out for anyone but the owner.
        models: z.array(settingModelSchema).optional(),
      }),
    )
    .nullable(),
  value: z.unknown(),
  /** Engine replacement model when a cross-CLI model is saved; omitted otherwise. */
  instead: z.string().nullable().optional().default(null),
  set: z.boolean(),
  inherited_from: z.string(),
  withheld: noteSchema,
});
const stagedLeftSchema = z.object({
  lane: z.string(),
  name: z.string(),
  value: z.string(),
  reason: z.string().nullable(),
});
const stagedSettingSchema = z.object({
  lane: z.string(),
  name: z.string(),
  value: z.string(),
  saved_at: z.string(),
});
const stagedSettingsSchema = z.object({
  settings: z.array(stagedSettingSchema),
});
const stagedHandoffSchema = z.object({
  staged_left: z.array(stagedLeftSchema),
});
const settingsSchema = z.object({
  settings: z.array(settingSchema),
  setting_texts: z.array(z.object({ lane: z.string().nullable(), field: z.string(), value: z.string() })),
  setting_defaults: z.array(z.object({ field: z.string(), value: z.string() })).optional().default([]),
  setting_efforts: z.array(z.object({ value: z.string() })).optional(),
  staged_left: z.array(stagedLeftSchema).optional().default([]),
});

// The app's own read of a workflow's event log (ADR-0093): its rows, with what the service says came of each.
const eventsSchema = z.object({
  events: z.array(
    z.object({
      id: z.string(),
      at: z.string(),
      run: z.object({ id: z.string(), lane: z.string(), name: z.string() }),
      delivery: z.object({
        state: z.enum(["waiting", "retrying", "delivered", "refused"]),
        attempts: z.number(),
        next_attempt_at: z.string().nullable(),
        delivered_at: z.string().nullable(),
        problem: z.string().nullable(),
      }),
      result: z.object({ outcome: z.string(), summary: z.string(), round: z.string().nullable() }).nullable(),
    }),
  ),
  next: z.string().nullable(),
  results: z.enum(["ok", "unavailable"]),
});

export type WorkflowEventPage = z.infer<typeof eventsSchema>;
export type WorkflowEvent = WorkflowEventPage["events"][number];

/** What the event log is searched by; "" leaves a field out, and `from` and `to` are days such as `2026-12-20`. */
export interface EventSearch {
  readonly run: string;
  readonly outcome: string;
  readonly from: string;
  readonly to: string;
}

const detailId = z.string().regex(/^[a-z0-9][a-z0-9_.-]*$/u);
const reportIndexSchema = z.object({ entries: countSchema, items: countSchema, missing: countSchema });

// One round with its plan, its comments and their words. Older records omit both detail lists.
const roundDocumentSchema = z.object({
  details: z.array(z.object({
    round: z.string(), number: z.number().int().positive().optional(), tree: detailId.optional(),
    work_run: detailId.optional(), input_run: detailId.optional(), report_index: reportIndexSchema.optional(),
    plan_versions: z.unknown().optional(), approved: z.unknown().optional(), plan_version_summary: z.unknown().optional(),
  })).optional(),
  detail_texts: z.array(z.object({ round: z.string(), title: z.string().optional(), goal: z.string().optional() })).optional(),
  rounds: z.array(roundSchema.omit({ agent: true, retry_of: true }).extend({
    id: detailId,
    created_at: roundSchema.shape.created_at.refine(
      /** The viewer's timestamp formatter needs a valid date. */ (value) => value === null || Number.isFinite(Date.parse(value)),
    ).optional(),
    // Left out when nothing says which files of the round are kept. Review note: the record format gives
    // the service no null here or for `files`, and requires `stages`.
    kept: z.object({ branch: z.boolean(), patch: z.boolean() }).optional(),
  })),
  pull_requests: z.array(z.object({ round: z.string(), state: z.string(), url: z.string().nullable(), files: z.array(z.string()).optional() })).optional(),
  plans: z.array(
    z.object({
      round: z.string(),
      versions: z.array(z.object({ version: z.number(), source: z.string(), at: z.string().nullable(), withheld: noteSchema })),
      approved: z.number().nullable(),
      problem: noteSchema,
      actions: z.array(actionSchema),
    }),
  ),
  plan_texts: z.array(
    z.object({ round: z.string(), version: z.number(), text: z.string(), points: z.array(z.object({ item: z.string(), line: z.number() })) }),
  ),
  comments: z.array(z.object({ round: z.string(), id: z.string(), state: z.string(), withheld: noteSchema })),
  comment_texts: z.array(
    z.object({ round: z.string(), id: z.string(), item: z.string().nullable(), text: z.string(), answer: z.string().nullable() }),
  ),
});
// The app supplies the saved repository on GET. Comment replies carry the service's records.
const roundRepositorySchema = z.object({ full_name: z.string(), folder: z.string(), commit: z.string() });
const roundReadSchema = roundDocumentSchema.extend({ round_repository: roundRepositorySchema.nullish() });

/** A heading a comment can be about: its name, and the line of the text it is on, from 0. */
export interface PlanPoint {
  readonly item: string;
  readonly line: number;
}

/** One stored version of a plan; *text* is null where the service keeps it back, and *withheld* says why. */
export interface PlanVersion {
  readonly version: number;
  readonly source: string;
  readonly at: string | null;
  readonly withheld: string | null;
  readonly text: string | null;
  readonly points: readonly PlanPoint[];
}

/** One comment on a plan: a draft until it is sent, answered once the planner has replied. */
export interface PlanComment {
  readonly id: string;
  readonly state: string;
  /** The point it is about; null where the service keeps the point's name back. */
  readonly item: string | null;
  readonly text: string;
  readonly answer: string | null;
  readonly withheld: string | null;
}

/** What the page of one round shows. */
export interface RoundPlan extends BatchLaunch {
  readonly id: string;
  readonly repository: z.infer<typeof roundRepositorySchema> | undefined;
  readonly createdAt: string | null;
  readonly number: number | undefined;
  readonly tree: string | undefined;
  readonly workRun: string | undefined;
  readonly inputRun: string | undefined;
  readonly title: string | undefined;
  readonly goal: string | undefined;
  readonly reportIndex: z.infer<typeof reportIndexSchema> | undefined;
  readonly lane: string | null;
  readonly run: string | null;
  /** A master's page says its group and the rounds it planned from; an earlier master among them has no lane. */
  readonly kind: string;
  readonly group: number | null;
  readonly sources: readonly { readonly lane: string | null; readonly run: string | null; readonly round: string }[];
  readonly status: string;
  /** Why the round, or its build, failed. */
  readonly failure: Reason | null;
  /** Oldest first; empty while the round has no plan. */
  readonly versions: readonly PlanVersion[];
  readonly approved: number | null;
  readonly planVersionSummary: string | undefined;
  /** How the last revision ended, where it did not finish. */
  readonly problem: Reason | null;
  /** The plan's buttons; null to someone who may not act. */
  readonly commentAction: RefinementAction | null;
  readonly reviseAction: RefinementAction | null;
  readonly editAction: RefinementAction | null;
  readonly approveAction: RefinementAction | null;
  /** Only on a grouped lane's plan that waits for its group. */
  readonly sendAction: RefinementAction | null;
  readonly comments: readonly PlanComment[];
  readonly stages: readonly RefinementStage[];
  readonly retryBuild: RefinementAction | null;
  readonly retryPullRequest: RefinementAction | null;
  /** What became of the pull request; null before one was tried. */
  readonly pullRequest: { readonly state: string; readonly url: string | null; readonly files: readonly string[] } | null;
  readonly kept: { readonly branch: boolean; readonly patch: boolean } | null;
}

/** The document of one round as the page keeps it. */
function roundPlanOf(document: z.infer<typeof roundReadSchema>, workflowId: string, roundId: string): RoundPlan {
  const [round] = document.rounds;
  if (document.rounds.length !== 1 || round.id !== roundId || round.workflow !== workflowId) {
    throw new Error("The answer does not match the requested round.");
  }
  /** Keep each dependent record with the opened round. */
  const matches = (row: { round: string }) => row.round === roundId;
  const details = document.details?.filter(matches) ?? [];
  const [detail] = details;
  const words = document.detail_texts?.find(matches);
  const plan = document.plans.find(matches);
  const pull = document.pull_requests?.find(matches);
  const versions = plan?.versions ?? [];
  const approved = plan?.approved ?? null;
  const completePlan = plan
    ? document.plans.length === 1 && versions.length > 0
    : document.plans.length === 0 && document.plan_texts.length === 0;
  const summary = detail?.plan_version_summary;
  const planVersionSummary = detail && typeof summary === "string" && summary.trim() !== "" &&
    details.length === 1 && completePlan && detail.plan_versions === versions.length &&
    detail.approved === (approved ?? undefined) &&
    (approved === null || versions.some((version) => version.version === approved))
    ? summary
    : undefined;
  return {
    ...launchOf(round),
    id: round.id,
    repository: document.round_repository ?? undefined,
    createdAt: round.created_at ?? null,
    number: detail?.number,
    tree: detail?.tree,
    workRun: detail?.work_run,
    inputRun: detail?.input_run,
    title: words?.title,
    goal: words?.goal,
    reportIndex: detail?.report_index,
    lane: round.lane,
    run: round.run_name ?? round.run,
    kind: round.kind,
    group: round.group,
    sources: round.sources.map((source) => ({ lane: source.lane, run: source.run_name ?? source.run, round: source.round })),
    status: round.status,
    failure: reasonOf(round.failure),
    versions: versions.map((version) => {
      const stored = version.withheld ? undefined : document.plan_texts.find((each) => matches(each) && each.version === version.version);
      return {
        version: version.version,
        source: version.source,
        at: version.at,
        withheld: version.withheld?.summary ?? null,
        text: stored?.text ?? null,
        points: stored?.points ?? [],
      };
    }),
    approved,
    planVersionSummary,
    problem: reasonOf(plan?.problem ?? null),
    commentAction: plan ? actionOf(plan.actions, "comment") : null,
    reviseAction: plan ? actionOf(plan.actions, "revise") : null,
    editAction: plan ? actionOf(plan.actions, "edit") : null,
    approveAction: plan ? actionOf(plan.actions, "approve") : null,
    sendAction: actionOf(round.actions, "send_to_master"),
    stages: stagesOf(round.stages),
    retryBuild: actionOf(round.actions, "retry_build"),
    retryPullRequest: actionOf(round.actions, "retry_pull_request"),
    pullRequest: pull ? { state: pull.state, url: pull.url, files: pull.files ?? [] } : null,
    kept: round.kept ?? null,
    comments: document.comments.filter(matches).flatMap((comment) => {
      const words = document.comment_texts.find((each) => matches(each) && each.id === comment.id);
      return words
        ? [{ id: comment.id, state: comment.state, item: words.item, text: words.text, answer: words.answer, withheld: comment.withheld?.summary ?? null }]
        : [];
    }),
  };
}

/** Where the app serves one round of a workflow. */
function roundPath(workflowId: string, roundId: string): string {
  return `/refinement/workflows/${encodeURIComponent(workflowId)}/rounds/${encodeURIComponent(roundId)}`;
}

/** One round's plan and comments. */
export async function fetchRoundPlan(workflowId: string, roundId: string, signal?: AbortSignal): Promise<RoundPlan> {
  const document = roundReadSchema.parse(await datasetJson(roundPath(workflowId, roundId), signal));
  return roundPlanOf(document, workflowId, roundId);
}

/** Keep *text* as the draft comment on the point *item*; "" removes it. The answer is the round's own read. */
export async function savePlanComment(workflowId: string, roundId: string, item: string, text: string): Promise<RoundPlan> {
  // Written out, as the REST inventory reads a route's caller from the path's own text.
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/rounds/${encodeURIComponent(roundId)}/comments`;
  const document = roundDocumentSchema.parse(await datasetJson(path, undefined, false, "POST", { item, text }));
  return roundPlanOf(document, workflowId, roundId);
}

/** A plan's text as a page sends it: *version* is the one it was made from. */
export interface PlanText {
  readonly version: number;
  readonly plan: string;
}

// The four presses on a plan. Their answers are dropped: the page reads the round again after any press.
/** Send the saved comments to a planner, which revises the plan. */
export async function revisePlan(workflowId: string, roundId: string): Promise<void> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/rounds/${encodeURIComponent(roundId)}/revise`;
  await datasetJson(path, undefined, false, "POST");
}

/** Save an edited plan as its newest version. */
export async function savePlanText(workflowId: string, roundId: string, sent: PlanText): Promise<void> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/rounds/${encodeURIComponent(roundId)}/plan`;
  await datasetJson(path, undefined, false, "POST", sent);
}

/** Approve the version shown and build it, with its text where that was edited. */
export async function approvePlan(workflowId: string, roundId: string, sent: { version: number; plan?: string }): Promise<void> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/rounds/${encodeURIComponent(roundId)}/approve`;
  await datasetJson(path, undefined, false, "POST", sent);
}

/** Send a lane's plan to its group's master, with its text where that was edited. */
export async function sendPlan(workflowId: string, roundId: string, edited?: PlanText): Promise<void> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/rounds/${encodeURIComponent(roundId)}/send`;
  await datasetJson(path, undefined, false, "POST", edited ?? {});
}

export type RefinementDocument = z.infer<typeof documentSchema>;

export type SettingModel = z.infer<typeof settingModelSchema>;
export type SettingChoice = NonNullable<z.infer<typeof settingSchema>["choices"]>[number];

/** One setting of a workflow or of one of its lanes, as the service describes it. */
export interface RefinementSetting {
  readonly name: string;
  /** Decides the control; a type the page doesn't know is a plain row. */
  readonly type: string;
  readonly label: string;
  readonly help: string;
  /** Empty-box placeholder from the service, or null where none is sent. */
  readonly placeholder: string | null;
  /** The number the service would use after clearing this setting at this level. */
  readonly clearedValue?: number;
  readonly choices: readonly SettingChoice[];
  readonly value: unknown;
  /** Replacement model the engine runs in place of a cross-CLI model, or null. */
  readonly instead: string | null;
  readonly set: boolean;
  /** The nearest level that saved it: "lane", "workflow" or "default". */
  readonly inheritedFrom: string;
  /** Why a typed text is not sent, in the service's words. */
  readonly withheld: string | null;
  /** What was typed at the level that saved it, where it is sent. */
  readonly text: string | null;
  /** The engine's own default text, sent to the owner alone (such as the default brief). */
  readonly defaultText: string | null;
}

/** One setting staged before refinement is switched on. */
export type StagedSetting = z.infer<typeof stagedSettingSchema>;
/** One staged setting the refinement service has not taken yet. */
export type StagedLeft = z.infer<typeof stagedLeftSchema>;

/** A workflow's settings, and those of the lane asked for. */
export interface RefinementSettings {
  readonly workflow: readonly RefinementSetting[];
  /** Empty when no lane was asked for. */
  readonly lane: readonly RefinementSetting[];
  /** Engine-ordered efforts for the owner, or null when omitted by an older service. */
  readonly efforts?: readonly string[] | null;
  /** Staged rows the service has not taken yet, sent to the owner alone. */
  readonly stagedLeft?: readonly StagedLeft[];
}

/** One combined agent setting from *settings*, reading either legacy `agent` or separate `cli`/`model`/`effort`. */
export function agentSettingOf(settings: readonly RefinementSetting[] | undefined): RefinementSetting | undefined {
  if (!settings) return undefined;
  const legacy = settings.find((setting) => setting.name === "agent" && setting.type === "agent");
  if (legacy) return legacy;
  const cli = settings.find((setting) => setting.name === "cli");
  if (!cli) return undefined;
  const model = settings.find((setting) => setting.name === "model");
  const effort = settings.find((setting) => setting.name === "effort");
  const levels = [cli.inheritedFrom, model?.inheritedFrom ?? "default", effort?.inheritedFrom ?? "default"];
  let inheritedFrom = "default";
  if (levels.includes("lane")) inheritedFrom = "lane";
  else if (levels.includes("workflow")) inheritedFrom = "workflow";
  return {
    ...cli,
    name: "agent",
    type: "agent",
    value: {
      cli: String(cli.value ?? ""),
      model: String(model?.instead || model?.value || ""),
      effort: String(effort?.value ?? ""),
    },
    inheritedFrom,
  };
}

/** What an agent setting is saved as: the three together. */
export interface AgentPick {
  readonly cli: string;
  readonly model: string;
  readonly effort: string;
}

/** A button of a record, as the service offers it. */
export interface RefinementAction {
  readonly label: string;
  /** What it does that its label does not say; null where there is nothing to add. */
  readonly note: string | null;
  readonly enabled: boolean;
  readonly whyNot: string | null;
  readonly choices: readonly string[];
}

/** A run's Refine button, noting when the service accepts an optional one-run agent pick. */
export interface RefineAction extends RefinementAction {
  readonly acceptsAgent: boolean;
}

/** A workflow's replan action with its tracker offers, or null IDs on older responses. */
export interface ReplanAction extends RefinementAction {
  readonly roundIds: readonly string[] | null;
}

/** One active work item on a workflow: a live round, importing run, or pending master. */
export interface WorkflowActivity {
  readonly kind: string;
  readonly lane: string | null;
  readonly phase: string;
}

/** One plan awaiting review on a workflow. */
export interface WorkflowReview {
  readonly kind: string;
  readonly lane: string | null;
}

/** The page's record for one refinement workflow. */
export interface RefinementWorkflow {
  readonly status: string;
  readonly problem: string | null;
  /** Total lanes on the workflow; null when omitted by an older record. */
  readonly lanes: number | null;
  readonly lanesOn: number;
  readonly runs: number;
  /** Unrefined runs across enabled lanes; null when omitted by an older record. */
  readonly open: number | null;
  readonly hideOff: boolean;
  /** Whether every grouped lane is in and the master starts on its own. */
  readonly masterDue: boolean;
  /** Active work items in service order; null when omitted by an older record, empty when idle. */
  readonly active: readonly WorkflowActivity[] | null;
  /** Plans awaiting review in service order; null when omitted by an older record, empty when none wait. */
  readonly review: readonly WorkflowReview[] | null;
  /** Null for a workflow that never grouped a lane. */
  readonly group: RefinementGroup | null;
  /** Null to someone who may not act. */
  readonly masterNow: RefinementAction | null;
  readonly replan: ReplanAction | null;
}

export type RefinementMember = z.infer<typeof memberSchema>;

/** The group gathering for a workflow's next master. */
export interface RefinementGroup {
  readonly number: number;
  /** Lanes whose plan is in, lanes that wait for review, are still planning, or failed twice. */
  readonly done: readonly RefinementMember[];
  readonly review: readonly RefinementMember[];
  readonly waiting: readonly RefinementMember[];
  readonly failed: readonly RefinementMember[];
  readonly missing: readonly string[];
  readonly picked: readonly string[];
  /** A master is asked for; with a `note` its start has failed. */
  readonly asked: boolean;
  readonly waitsForButton: boolean;
  readonly note: string | null;
  /** How the group before this one ended; `round` is null where it had no master. */
  readonly last: { readonly number: number; readonly round: string | null; readonly note: string | null } | null;
}

/** One explicit lane setting summary from a workflow detail read, in service order. */
export type RefinementLaneOverride = Readonly<z.infer<typeof laneOverrideSchema>>;

/** Selected ended run identity, canonical save instant and millisecond activity for ordering a hosted lane. */
export interface RefinementLaneOrdering {
  readonly run: string | null;
  readonly runId: string | null;
  readonly savedAt: string | null;
  readonly activityMs: number;
}

export interface RefinementLane {
  readonly name: string;
  readonly on: boolean;
  readonly grouping: string;
  /** Safe explicit lane overrides in service order; null when omitted, empty when none to show. */
  readonly overrides: readonly RefinementLaneOverride[] | null;
  /** Selected ended run ordering metadata from workflow detail; null when omitted. */
  readonly ordering: RefinementLaneOrdering | null;
  readonly status: string;
  readonly runs: number;
  readonly open: number;
  readonly nextRun: string | null;
  /** Null where the service offers none: to someone who may not act, say. */
  readonly switchAction: RefinementAction | null;
  readonly groupAction: RefinementAction | null;
}

export type RefinementOutcomes = NonNullable<z.infer<typeof runSchema>["outcomes"]>;

/** Why something did not happen, in the service's words and its own code for it. */
export interface Reason {
  readonly summary: string;
  readonly code: string | undefined;
  /** When the attempt behind this note was refused; absent when the service sends none. */
  readonly lastAttempt?: string;
}

export interface RefinementRun extends BatchLaunch {
  readonly lane: string;
  /** The run's folder, which is what the service knows it by; the app's run has a name of its own. */
  readonly folder: string;
  /** When the service saved the run, or null on older payloads that omit it. */
  readonly savedAt: string | null;
  /** Since when its traces are being imported for a round; null otherwise. */
  readonly importingSince: string | null;
  readonly waiting: Reason | null;
  /** The newest round's id, and every round's. */
  readonly round: string | null;
  readonly rounds: readonly string[];
  readonly finished: boolean;
  readonly refined: boolean;
  /** Null where the service offers none. */
  readonly refine: RefineAction | null;
  readonly mark: RefinementAction | null;
  readonly refinedBy: string | null;
  readonly refinedAt: string | null;
  readonly traceFiles: number;
  readonly outcomes: RefinementOutcomes | null;
  /** Why the run's board could not be read. */
  readonly board: string | null;
}

export interface RefinementStage {
  readonly label: string;
  readonly status: string;
  readonly startedAt: string | null;
  readonly endedAt: string | null;
}

export interface RefinementRound extends BatchLaunch {
  readonly id: string;
  readonly kind: string;
  /** The run's folder; null on a master. */
  readonly run: string | null;
  /** The app's own name for *run*, when the workflow read found one. */
  readonly runName?: string;
  /** The number of the group a master planned. */
  readonly group: number | null;
  readonly sources: readonly {
    readonly lane: string | null;
    readonly run: string | null;
    readonly runName?: string;
    readonly round: string;
  }[];
  readonly lane: string | null;
  readonly status: string;
  readonly createdAt: string | null;
  readonly retryOf: string | null;
  readonly agent: { readonly cli: string; readonly model: string; readonly effort: string };
  readonly stages: readonly RefinementStage[];
  readonly failure: Reason | null;
  /** Starts a build that has no machine, or builds again after it failed. */
  readonly retryBuild: RefinementAction | null;
  /** Opens the pull request of a finished build again. */
  readonly retryPullRequest: RefinementAction | null;
}

/** One service-selected row in a workflow's tracker, kept in service order. */
export interface RefinementTrackerRow {
  readonly round: string;
  readonly role: string;
  readonly phase: string | null;
  readonly at: string | null;
  readonly queuedAt: string | null;
  readonly prUrl: string | null;
}

/** One tracker row joined to its round and, for a non-master round, its matching run record. */
export interface ResolvedTrackerRow {
  readonly entry: RefinementTrackerRow;
  readonly round: RefinementRound;
  readonly run: RefinementRun | null;
  readonly runSavedAt: string | null;
}

/** What the service holds of one workflow. */
export interface WorkflowRecords {
  /** Null until a run of it has ended or something was saved for it. */
  readonly workflow: RefinementWorkflow | null;
  readonly lanes: readonly RefinementLane[];
  /** Runs and rounds are null on records taken from the list, which answers neither. */
  readonly runs: readonly RefinementRun[] | null;
  readonly rounds: readonly RefinementRound[] | null;
  /** Service-selected tracker rows; null when omitted (list, unseen or older detail), empty when none selected. */
  readonly tracker: readonly RefinementTrackerRow[] | null;
}

/** *records* with nothing that starts a job; an owner may still turn off a lane that is on. */
export function withoutStarts(records: WorkflowRecords): WorkflowRecords {
  return {
    workflow: records.workflow && { ...records.workflow, masterNow: null, replan: null },
    lanes: records.lanes.map((lane) => (lane.on ? lane : { ...lane, switchAction: null })),
    runs: records.runs && records.runs.map((run) => ({ ...run, refine: null })),
    rounds: records.rounds && records.rounds.map((round) => ({ ...round, retryBuild: null, retryPullRequest: null })),
    tracker: records.tracker,
  };
}

/** Join *records*'s tracker rows to its filtered rounds by id and non-master runs by lane and folder. */
export function resolvedTrackerOf(records: WorkflowRecords): readonly ResolvedTrackerRow[] | null {
  if (records.tracker === null || records.rounds === null) return null;
  const roundById = new Map(records.rounds.map((round) => [round.id, round]));
  const runs = records.runs ?? [];
  return records.tracker.flatMap((entry) => {
    const round = roundById.get(entry.round);
    if (!round) return [];
    const run =
      round.kind !== "master" && round.lane !== null && round.run !== null
        ? (runs.find((each) => each.lane === round.lane && each.folder === round.run) ?? null)
        : null;
    return [{ entry, round, run, runSavedAt: run?.savedAt ?? null }];
  });
}

/** *plan* to read, with none of its buttons. */
export function withoutPresses(plan: RoundPlan): RoundPlan {
  return {
    ...plan,
    commentAction: null,
    reviseAction: null,
    editAction: null,
    approveAction: null,
    sendAction: null,
    retryBuild: null,
    retryPullRequest: null,
  };
}

/** Round statuses of the record format under which work is still going. */
const LIVE_ROUNDS: ReadonlySet<string> = new Set([
  "starting", "plan_queued", "planning", "build_queued", "building", "pr_opening",
]);

/** Round statuses of the record format under which nothing more happens. */
const OVER_ROUNDS: ReadonlySet<string> = new Set([
  "plan_failed", "plan_in_master", "build_failed", "pr_opened", "pr_failed", "built", "not_published",
]);

/** Whether a round is known to be over; a status added later is not. */
export function isOver(status: string): boolean {
  return OVER_ROUNDS.has(status);
}

/** Whether a round is still being worked on. */
export function isWorking(status: string): boolean {
  return LIVE_ROUNDS.has(status);
}

/** Project one decoded action record into the page's action contract. */
function toAction(found: z.infer<typeof actionSchema>): RefinementAction {
  return {
    label: found.label,
    note: found.note?.summary ?? null,
    enabled: found.enabled,
    whyNot: found.why_not,
    choices: found.input[0]?.choices ?? [],
  };
}

/** The action of *record* named *id*; every other action is left out of the page. */
function actionOf(actions: z.infer<typeof actionSchema>[], id: string): RefinementAction | null {
  const found = actions.find((action) => action.id === id);
  return found ? toAction(found) : null;
}

/** A run's Refine action, noting when the service offers an optional `agent` input. */
// Review note: STA-1692 exposes only the client contract; STA-1693 wires acceptsAgent into workflow-run-actions.tsx.
function refineActionOf(actions: z.infer<typeof actionSchema>[]): RefineAction | null {
  const found = actions.find((action) => action.id === "refine");
  if (!found) return null;
  return {
    ...toAction(found),
    acceptsAgent: found.input.some(
      (entry) => entry.name === "agent" && entry.type === "agent" && entry.required === false,
    ),
  };
}

/** Project the tracker offers from replan's named rounds input when supplied. */
function replanActionOf(actions: z.infer<typeof actionSchema>[]): ReplanAction | null {
  const found = actions.find((action) => action.id === "replan");
  if (!found) return null;
  const ids = found.input.find((entry) => entry.name === "runs" && entry.type === "rounds")?.round_ids;
  const roundIds = ids === undefined ? null : (z.array(z.string()).safeParse(ids).data ?? []);
  return { ...toAction(found), roundIds };
}

/** A note as the page keeps it. */
function reasonOf(note: z.infer<typeof noteSchema>): Reason | null {
  return note && { summary: note.summary, code: note.code, lastAttempt: note.last_attempt ?? undefined };
}

/** The group as the page keeps it. */
function groupOf(group: z.infer<typeof groupSchema> | null): RefinementGroup | null {
  if (group === null) return null;
  const { waits_for_button, note, last, ...kept } = group;
  return {
    ...kept,
    waitsForButton: waits_for_button,
    note: note?.summary ?? null,
    last: last && { number: last.number, round: last.round, note: last.note?.summary ?? null },
  };
}

/** The records of *workflowId* among *documents*, one for each owner and each 200 workflows. */
export function recordsOf(documents: readonly RefinementDocument[], workflowId: string): WorkflowRecords {
  const workflow = documents.flatMap((each) => each.workflows).find((each) => each.id === workflowId);
  const lanes = documents.flatMap((each) => each.lanes).filter((lane) => lane.workflow === workflowId);
  const full = documents.every((each) => each.runs !== undefined && each.rounds !== undefined);
  const runs = full
    ? documents.flatMap((each) => each.runs ?? []).filter((run) => run.workflow === workflowId).map((run) => ({
        ...launchOf(run),
        lane: run.lane,
        folder: run.name,
        savedAt: run.saved_at ?? null,
        importingSince: run.importing_since,
        waiting: reasonOf(run.waiting),
        round: run.round,
        rounds: run.rounds,
        finished: run.finished,
        refined: run.refined,
        refine: refineActionOf(run.actions),
        mark: actionOf(run.actions, "mark_refined"),
        refinedBy: run.refined_by,
        refinedAt: run.refined_at,
        traceFiles: run.trace_files,
        outcomes: run.outcomes,
        board: run.board?.summary ?? null,
      }))
    : null;
  const rounds = full
    ? documents.flatMap((each) => each.rounds ?? []).filter((round) => round.workflow === workflowId).map((round) => ({
        ...launchOf(round),
        id: round.id,
        kind: round.kind,
        run: round.run,
        runName: round.run_name,
        group: round.group,
        sources: round.sources.map((source) => ({
          lane: source.lane,
          run: source.run,
          runName: source.run_name,
          round: source.round,
        })),
        lane: round.lane,
        status: round.status,
        createdAt: round.created_at,
        retryOf: round.retry_of,
        agent: round.agent,
        stages: stagesOf(round.stages),
        failure: reasonOf(round.failure),
        retryBuild: actionOf(round.actions, "retry_build"),
        retryPullRequest: actionOf(round.actions, "retry_pull_request"),
      }))
    : null;
  const matching = full ? documents.filter((each) => each.workflows.some((eachWorkflow) => eachWorkflow.id === workflowId)) : [];
  const roundIds = rounds ? new Set(rounds.map((round) => round.id)) : null;
  const tracker =
    roundIds && matching.some((each) => each.tracker !== undefined)
      ? matching
          .flatMap((each) => each.tracker ?? [])
          .filter((row) => roundIds.has(row.round))
          .map((row) => ({
            round: row.round,
            role: row.role,
            phase: row.phase,
            at: row.at,
            queuedAt: row.queued_at,
            prUrl: row.pr_url,
          }))
      : null;
  return {
    workflow: workflow
      ? {
          status: workflow.status,
          problem: workflow.problem?.summary ?? null,
          lanes: workflow.lanes ?? null,
          lanesOn: workflow.lanes_on,
          runs: workflow.runs,
          open: workflow.open ?? null,
          hideOff: workflow.hide_off ?? false,
          masterDue: workflow.master_due,
          active: workflow.active ? workflow.active.map(({ kind, lane, phase }) => ({ kind, lane, phase })) : null,
          review: workflow.review ? workflow.review.map(({ kind, lane }) => ({ kind, lane })) : null,
          group: groupOf(workflow.group),
          masterNow: actionOf(workflow.actions, "master_now"),
          replan: replanActionOf(workflow.actions),
        }
      : null,
    lanes: lanes.map((lane) => ({
      name: lane.name,
      on: lane.on,
      grouping: lane.grouping,
      overrides: lane.overrides ?? null,
      ordering: lane.ordering
        ? {
            run: lane.ordering.run,
            runId: lane.ordering.run_id,
            savedAt: lane.ordering.saved_at,
            activityMs: lane.ordering.activity_ms,
          }
        : null,
      status: lane.status,
      runs: lane.runs,
      open: lane.open,
      nextRun: lane.next_run,
      switchAction: actionOf(lane.actions, "switch"),
      groupAction: actionOf(lane.actions, "group"),
    })),
    runs,
    rounds,
    tracker,
  };
}

export const refinementKeys = {
  list: (userId: string) => ["refinement-list", userId] as const,
  workflow: (userId: string, workflowId: string) => ["refinement-workflow", userId, workflowId] as const,
  /** Every level's settings of one workflow, so a save re-reads the lanes that inherit it too. */
  settings: (userId: string, workflowId: string) => ["refinement-settings", userId, workflowId] as const,
  /** Pre-activation staged settings prefix of one workflow across workflow and lane scopes. */
  stagedSettings: (userId: string, workflowId: string) => ["refinement-staged-settings", userId, workflowId] as const,
  /** Pre-activation staged settings across workflow and every lane (`?all_lanes=true`). */
  stagedSettingsAll: (userId: string, workflowId: string) =>
    ["refinement-staged-settings", userId, workflowId, "all"] as const,
  /** Pre-activation staged settings for one named lane (`?lane=`), disjoint from `stagedSettingsAll`. */
  stagedSettingsLane: (userId: string, workflowId: string, lane: string) =>
    ["refinement-staged-settings", userId, workflowId, "lane", lane] as const,
  /** Every search of one workflow's event log, so one notice re-reads whichever is shown. */
  events: (userId: string, workflowId: string) => ["refinement-events", userId, workflowId] as const,
  /** Every workflow's saved sign-ins and keys, which also say what is picked under Settings, Plugins. */
  allCredentials: (userId: string) => ["refinement-credentials", userId] as const,
  /** Every level's saved sign-ins and keys, since a lane shows the workflow's choice too. */
  credentials: (userId: string, workflowId: string) => ["refinement-credentials", userId, workflowId] as const,
  /** Every workflow's saved database connections, for Settings -> Databases. */
  databases: (userId: string) => ["refinement-databases", userId] as const,
  /** A workflow's database connections, every lane's at once. */
  database: (userId: string, workflowId: string) => ["refinement-database", userId, workflowId] as const,
  /** The caller's saved Tailscale keys, for a database reached over Tailscale. */
  tailnets: (userId: string) => ["refinement-tailnets", userId] as const,
  /** Every cached round plan and subquery of one workflow. */
  roundPrefix: (userId: string, workflowId: string) => ["refinement-round", userId, workflowId] as const,
  /** One round's plan and comments. */
  round: (userId: string, workflowId: string, roundId: string) => ["refinement-round", userId, workflowId, roundId] as const,
  /** The refinements a person asked for in one workflow, and its earlier ones under it. */
  custom: (userId: string, workflowId: string) => ["refinement-custom", userId, workflowId] as const,
  /** Every cached eval form of one workflow. */
  evalFormPrefix: (userId: string, workflowId: string) => ["refinement-eval-form", userId, workflowId] as const,
  /** What the form that starts an eval of one round shows. */
  evalForm: (userId: string, workflowId: string, roundId: string) => ["refinement-eval-form", userId, workflowId, roundId] as const,
  evals: (userId: string) => ["refinement-evals", userId] as const,
  /** The prefix shared by every Eval library list, so one live notice re-reads filtered and unfiltered lists. */
  evalLibraryAll: (userId: string) => ["refinement-eval-library", userId] as const,
  /** One filtered Eval library list; a filter change asks again from the top. */
  evalLibrary: (userId: string, filters: EvalLibraryFilters = {}) => ["refinement-eval-library", userId, filters] as const,
  /** One Eval library task detail by deterministic UUID. */
  evalLibraryTask: (userId: string, taskId: string) => ["refinement-eval-library-task", userId, taskId] as const,
  /** The prefix shared by every saved artifact list and manifest read for live notices. */
  evalArtifactsAll: (userId: string) => ["refinement-eval-artifacts", userId] as const,
  /** One filtered saved artifact list; a filter change asks again from the top. */
  evalArtifacts: (userId: string, filters: EvalArtifactFilters = {}) =>
    ["refinement-eval-artifacts", userId, "list", filters] as const,
  /** One saved artifact manifest by section and id. */
  evalArtifact: (userId: string, section: EvalArtifactSection, id: string) =>
    ["refinement-eval-artifacts", userId, "detail", section, id] as const,
  /** A revision-pinned preview stays outside the list and manifest's live refresh. */
  evalArtifactFile: (
    userId: string,
    section: EvalArtifactSection,
    id: string,
    revision: string,
    path: string | null,
  ) => ["refinement-eval-artifact-file", userId, section, id, revision, path] as const,
  eval: (userId: string, evalId: string) => ["refinement-eval", userId, evalId] as const,
  /** Nested under `eval` so eval live notices refresh the resume offer with its parent. */
  evalResumeForm: (userId: string, evalId: string) => ["refinement-eval", userId, evalId, "resume-form"] as const,
  /** What the form that builds an eval from a saved workflow map shows. */
  evalBuildForm: (userId: string, evalId: string) => ["refinement-eval", userId, evalId, "build-form"] as const,
  /** A saved file never changes, so no notice about the eval reads it again. */
  taskFile: (userId: string, evalId: string, taskId: string, path: string) =>
    ["refinement-task-file", userId, evalId, taskId, path] as const,
  /** The repository as one confirm step shows it: kept until that step closes. */
  target: (userId: string, evalId: string, taskId: string) => ["refinement-target", userId, evalId, taskId] as const,
};

/** The first and last instants the events read takes: `services/workflow_events.py` refuses a time outside UTC's dates. */
const READ_FROM = Date.parse("0001-01-01T00:00:00Z");
const READ_TO = Date.parse("9999-12-31T23:59:59.999Z");

/** When *day* starts where the reader is, or the day *later* days after it, held to what the read takes. */
function startOfDay(day: string, later = 0): string {
  const [year, month, date] = day.split("-").map(Number);
  const start = new Date(0);
  // A date box takes years past any the read or a Date holds; 10000 is already past the read's last.
  start.setFullYear(Math.min(year, 10000), month - 1, date + later);
  start.setHours(0, 0, 0, 0);
  return new Date(Math.min(Math.max(start.getTime(), READ_FROM), READ_TO)).toISOString();
}

/** A page of a workflow's events, newest first: those *search* finds that are older than the event *before*. */
export async function fetchWorkflowEvents(
  workflowId: string,
  search: EventSearch,
  before?: string,
  signal?: AbortSignal,
): Promise<WorkflowEventPage> {
  const query = new URLSearchParams();
  if (before) query.set("before", before);
  if (search.run) query.set("run", search.run);
  if (search.outcome) query.set("outcome", search.outcome);
  if (search.from) query.set("from", startOfDay(search.from));
  // The read stops before `to`, and the reader's last day counts whole.
  if (search.to) query.set("to", startOfDay(search.to, 1));
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/events`;
  const asked = query.toString();
  return eventsSchema.parse(await datasetJson(asked ? `${path}?${asked}` : path, signal));
}

// Which saved sign-in or key each agent role runs on is the app's own record, not the service's (ADR-0092).

/** The app's name for each agent CLI the service's records name. */
// The settings' records say "claude" for what the eval form's say "claude-code".
const APP_CLIS = new Map([["claude", "claude-code"], ["claude-code", "claude-code"], ["codex", "codex"], ["agy", "antigravity-cli"]]);

const credentialSchema = z.object({
  credential_id: z.string(), label: z.string(), kind: z.string(), provider: z.string().optional(),
});
const credentialsSchema = z.object({
  clis: z.array(
    z.object({
      cli: z.string(),
      credentials: z.array(credentialSchema),
      default_id: z.string().nullable(),
      default_problem: z.string().nullable(),
    }),
  ),
  choices: z.array(
    z.object({
      lane: z.string(),
      role: z.string(),
      cli: z.string(),
      credential: credentialSchema.nullable(),
      problem: z.string().nullable(),
    }),
  ),
  // Absent from an API one release older than this page.
  picks: z.array(
    z.object({
      plugin: z.string(),
      role: z.string(),
      agent: z.object({ cli: z.string(), model: z.string(), effort: z.string() }),
      credential: credentialSchema.nullable(),
      problem: z.string().nullable(),
    }),
  ).default([]),
});
const refusalSchema = z.object({ detail: z.object({ message: z.string() }) });

export type RefinementCredentials = z.infer<typeof credentialsSchema>;
export type CredentialRead = z.infer<typeof credentialSchema>;
export type CredentialChoice = RefinementCredentials["choices"][number];
export type PluginPick = RefinementCredentials["picks"][number];

/** The plugins under Settings that say who may start a refinement or an eval, and what each runs on. */
export type JobPlugin = "workflow-refinement" | "eval-creator";

/** The app's name for the CLI a record calls *name*; undefined for one the app can't name. */
export function appCli(name: string): string | undefined {
  return APP_CLIS.get(name);
}

/** What is picked under Settings, Plugins for *role* in a job for *plugin*, the nearest first. */
export function picksFor(read: RefinementCredentials | undefined, plugin: JobPlugin, role: string): PluginPick[] {
  return read?.picks.filter((pick) => pick.plugin === plugin && pick.role === role) ?? [];
}

/** Resolve a role in admission order, keeping a removed choice ahead of any fallback. */
export function roleCredential(read: RefinementCredentials | undefined, plugin: JobPlugin, role: string, cli: string, lane = "") {
  const name = appCli(cli);
  const offered = read?.clis.find((each) => each.cli === name);
  const mine = read?.choices.filter((choice) => choice.role === role && choice.cli === name) ?? [];
  const saved = mine.find((choice) => choice.lane === lane) ?? mine.find((choice) => choice.lane === "");
  const pick = picksFor(read, plugin, role).find((choice) => choice.agent.cli === name);
  const chosen = saved ?? pick;
  const active = chosen ? chosen.credential?.credential_id : offered?.default_id;
  return { offered, saved, pick, active };
}

/** What the owner chose for a workflow, and for *lane* when one is named, and what there is to choose from. */
export async function fetchRefinementCredentials(workflowId: string, lane?: string, signal?: AbortSignal): Promise<RefinementCredentials> {
  const query = lane ? `?lane=${encodeURIComponent(lane)}` : "";
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/credentials${query}`;
  return credentialsSchema.parse(await datasetJson(path, signal));
}

/** Save what one role runs on for a CLI, with an empty lane for the workflow; a null credential clears it. */
export async function saveRefinementCredential(
  workflowId: string,
  role: string,
  choice: { lane: string; cli: string; credential_id: string | null },
): Promise<void> {
  const response = await fetch(
    `${API_BASE_URL}/refinement/workflows/${encodeURIComponent(workflowId)}/credentials/${role}`,
    { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(choice) },
  );
  if (response.ok) return;
  // This route's refusal is an object whose sentence says why, which `datasetJson` would drop.
  const refusal = refusalSchema.safeParse(await response.json().catch(() => null));
  throw new DatasetRequestError(
    refusal.success ? refusal.data.detail.message : `Request failed with HTTP ${response.status}`,
    response.status,
  );
}

const databaseSchema = z.object({
  lane: z.string(),
  host: z.string(),
  port: z.number(),
  database: z.string(),
  login: z.string(),
  tailnet_id: z.string().nullable(),
  ca_certificate: z.string().nullable(),
});
const ownedDatabaseSchema = databaseSchema.extend({
  workflow_id: z.string(),
  workflow_name: z.string(),
  tailnet_label: z.string().nullable(),
  saved_at: z.string(),
});
const databasesSchema = z.object({ is_set: z.boolean(), connections: z.array(databaseSchema).nullable() });
/** A refused save: the app's own sentence, or the list the route's checks answer with. */
const databaseRefusalSchema = z.object({ detail: z.union([z.string(), z.array(z.object({ msg: z.string() }))]) });

export type SavedDatabase = z.infer<typeof databaseSchema>;
export type OwnedDatabase = z.infer<typeof ownedDatabaseSchema>;
export type DatabaseCopy = { source_workflow_id: string; source_lane: string; source_saved_at: string };
export type DatabaseWrite = Omit<SavedDatabase, "lane"> & { password: string };

/** All team database connections saved across workflows the caller owns, without passwords. */
export async function fetchOwnedWorkflowDatabases(signal?: AbortSignal): Promise<OwnedDatabase[]> {
  return z.array(ownedDatabaseSchema).parse(await datasetJson("/refinement/databases", signal));
}

/** The team database of a workflow and its lanes; anyone but its owner learns only whether there is one. */
export async function fetchWorkflowDatabases(workflowId: string, signal?: AbortSignal): Promise<z.infer<typeof databasesSchema>> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/database`;
  return databasesSchema.parse(await datasetJson(path, signal));
}

/** Keep gateway failures separate from the app's login and validation refusals. */
async function databaseSaveFailure(response: Response): Promise<string> {
  const { status } = response;
  if (status === 502 || status === 503 || status === 504) {
    return "The site didn't answer or is temporarily unavailable. Check Settings → Databases before trying again.";
  }
  if (status === 401) return "Sign in again to save the database.";
  if (status === 403) return "You don't have permission to save this database.";
  if (status === 404) return "The workflow or saved database was not found.";
  const fallback = `Could not save the database (HTTP ${status}).`;
  if (status !== 409 && status !== 422) return fallback;
  const refusal = databaseRefusalSchema.safeParse(await response.json().catch(() => null));
  if (!refusal.success) return fallback;
  const { detail } = refusal.data;
  if (status === 409) {
    return detail === "This lane is being deleted. Try again once cleanup finishes." ||
      detail === "The saved database changed. Choose it again." ||
      detail === "The destination changed. Check Settings → Databases before copying again." ? detail : fallback;
  }
  const message = typeof detail === "string" ? detail : detail.map((each) => each.msg.replace(/^Value error, /, "")).join(" ");
  return message.trim() && !/[<>]/.test(message) ? message : fallback;
}

/** Save a manual connection or copy a selection intact. Both verify the login first. */
export async function saveWorkflowDatabase(workflowId: string, connection: DatabaseWrite | DatabaseCopy, lane: string): Promise<void> {
  const query = lane ? `?lane=${encodeURIComponent(lane)}` : "";
  const url = `${API_BASE_URL}/refinement/workflows/${encodeURIComponent(workflowId)}/database${query}`;
  const body = JSON.stringify(connection);
  let response: Response;
  try {
    response = await fetch(url, {
      method: "source_workflow_id" in connection ? "POST" : "PUT",
      headers: { "Content-Type": "application/json" },
      body,
    });
  } catch {
    throw new DatasetRequestError("We couldn't reach the site. Check Settings → Databases before trying again.", 0);
  }
  if (!response.ok) throw new DatasetRequestError(await databaseSaveFailure(response), response.status);
}

/** Forget the connection of the workflow, or of *lane*, which then uses the workflow's. */
export async function removeWorkflowDatabase(workflowId: string, lane: string): Promise<void> {
  const query = lane ? `?lane=${encodeURIComponent(lane)}` : "";
  await datasetJson(`/refinement/workflows/${encodeURIComponent(workflowId)}/database${query}`, undefined, true, "DELETE");
}

/** Parse one settings document from the service, including *lane* when asked. */
export function parseRefinementSettings(payload: unknown, lane?: string): RefinementSettings {
  const document = settingsSchema.parse(payload);
  /** The settings of one level: the lane named, or the workflow for null. */
  const level = (name: string | null): RefinementSetting[] =>
    document.settings
      .filter((setting) => setting.lane === name)
      .map((setting) => ({
        name: setting.name,
        type: setting.type,
        label: setting.label,
        help: setting.help,
        placeholder: setting.placeholder ?? null,
        clearedValue: setting.type === "number" ? setting.cleared_value : undefined,
        choices: setting.choices ?? [],
        value: setting.value,
        instead: setting.instead ?? null,
        set: setting.set,
        inheritedFrom: setting.inherited_from,
        withheld: setting.withheld?.summary ?? null,
        text: document.setting_texts.find((text) => text.lane === name && text.field === setting.name)?.value ?? null,
        defaultText: document.setting_defaults.find((item) => item.field === setting.name)?.value ?? null,
      }));
  return {
    workflow: level(null),
    lane: lane ? level(lane) : [],
    efforts: document.setting_efforts ? document.setting_efforts.map((item) => item.value) : null,
    stagedLeft: document.staged_left,
  };
}

const STAGED_TYPED: ReadonlySet<string> = new Set(["long_text", "text", "folders"]);

/** Apply one staged string value onto a default setting record at *level*. */
function applyStagedValue(
  setting: RefinementSetting,
  rawValue: string,
  level: "workflow" | "lane",
  clearedValue?: number,
): RefinementSetting {
  if (STAGED_TYPED.has(setting.type)) {
    return { ...setting, text: rawValue, set: true, inheritedFrom: level };
  }
  if (setting.type === "number") {
    const parsed = Number(rawValue);
    const value = rawValue.trim() !== "" && Number.isSafeInteger(parsed) ? parsed : rawValue;
    return {
      ...setting,
      value,
      set: true,
      inheritedFrom: level,
      clearedValue: clearedValue ?? setting.clearedValue,
    };
  }
  return { ...setting, value: rawValue, set: true, inheritedFrom: level };
}

/** Overlay owner-staged settings (lane over workflow over defaults) onto *defaults*. */
export function overlayStagedSettings(
  defaults: RefinementSettings,
  staged: readonly StagedSetting[],
  lane?: string,
): RefinementSettings {
  const byKey = new Map<string, StagedSetting>();
  for (const row of staged) byKey.set(`${row.lane}\0${row.name}`, row);
  const workflow = defaults.workflow.map((setting) => {
    const wfRow = byKey.get(`\0${setting.name}`);
    return wfRow ? applyStagedValue(setting, wfRow.value, "workflow") : setting;
  });
  const laneRows = lane === undefined
    ? []
    : defaults.lane.map((setting) => {
      const wfRow = byKey.get(`\0${setting.name}`);
      const laneRow = byKey.get(`${lane}\0${setting.name}`);
      let wfCleared: number | undefined;
      if (wfRow && setting.type === "number") {
        const parsed = Number(wfRow.value);
        if (wfRow.value.trim() !== "" && Number.isSafeInteger(parsed)) wfCleared = parsed;
      }
      if (laneRow) return applyStagedValue(setting, laneRow.value, "lane", wfCleared);
      if (wfRow) return applyStagedValue(setting, wfRow.value, "workflow", wfCleared);
      return setting;
    });
  return { workflow, lane: laneRows, efforts: defaults.efforts, stagedLeft: [] };
}

/** The settings of *workflowId*, and those of *lane* when one is asked for. */
export async function fetchRefinementSettings(workflowId: string, lane?: string, signal?: AbortSignal): Promise<RefinementSettings> {
  const query = lane ? `?lane=${encodeURIComponent(lane)}` : "";
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/settings${query}`;
  return parseRefinementSettings(await datasetJson(path, signal), lane);
}

/** Read owner-staged Loop settings for *workflowId*, optionally scoped to *lane* or all lanes. */
export async function fetchStagedSettings(
  workflowId: string,
  options?: { readonly lane?: string; readonly allLanes?: boolean; readonly signal?: AbortSignal },
): Promise<StagedSetting[]> {
  let query = "";
  if (options?.allLanes) query = "?all_lanes=true";
  else if (options?.lane) query = `?lane=${encodeURIComponent(options.lane)}`;
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/staged-settings${query}`;
  return stagedSettingsSchema.parse(await datasetJson(path, options?.signal)).settings;
}

/** Stage or clear one Loop setting for *workflowId*, omitting *lane* at workflow scope. */
export async function saveStagedSetting(
  workflowId: string,
  name: string,
  value: string | null,
  lane?: string,
): Promise<StagedSetting[]> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/staged-settings/${encodeURIComponent(name)}`;
  const body = lane ? { value, lane } : { value };
  return stagedSettingsSchema.parse(await datasetJson(path, undefined, false, "PUT", body)).settings;
}

/** Hand over staged Loop settings for *workflowId* to the refinement service once connected. */
export async function handoffStagedSettings(workflowId: string): Promise<StagedLeft[]> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/staged-settings/handoff`;
  return stagedHandoffSchema.parse(await datasetJson(path, undefined, false, "POST")).staged_left;
}

/** Body accepted by `POST /refinement/workflows/{workflow_id}/models`. */
export interface RefinementModelChange {
  readonly cli: string;
  readonly model: string;
  readonly efforts?: readonly string[];
  readonly remove?: boolean;
}

/** Add a custom model to a CLI's list, or remove one added earlier; returns workflow settings only. */
export async function saveRefinementModel(
  workflowId: string,
  body: RefinementModelChange,
): Promise<RefinementSettings> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/models`;
  return parseRefinementSettings(await datasetJson(path, undefined, false, "POST", body));
}

/** The service's records of every workflow the caller can read, without runs or rounds. */
export async function fetchRefinementList(signal?: AbortSignal): Promise<RefinementDocument[]> {
  return z.array(documentSchema).parse(await datasetJson("/refinement/workflows", signal));
}

/** One workflow's records, with its runs and rounds. */
export async function fetchWorkflowRefinement(workflowId: string, signal?: AbortSignal): Promise<RefinementDocument> {
  return documentSchema.parse(await datasetJson(`/refinement/workflows/${encodeURIComponent(workflowId)}`, signal));
}

/** Turn a lane on or off. The answer is the workflow as its own read gives it. */
export async function switchLane(workflowId: string, lane: string, on: boolean): Promise<RefinementDocument> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/switch`;
  return documentSchema.parse(await datasetJson(path, undefined, false, "POST", { lane, on }));
}

/** Save one setting, of the workflow or of *lane*; "" clears it. The answer lists settings, so the caller reads again. */
export async function saveRefinementSetting(workflowId: string, name: string, value: string | AgentPick, lane?: string): Promise<void> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/settings/${encodeURIComponent(name)}`;
  await datasetJson(path, undefined, false, "POST", lane === undefined ? { value } : { value, lane });
}

/** A run as a button names it: the lane and folder the service knows it by. */
export interface PressedRun {
  readonly lane: string;
  readonly run: string;
}

// Review note: these three paths sit where each is used once, as for every call in this file.
/** Start a round from a run; *seen* is the newest round the page shows for it, with optional *agent*. */
export async function refineRun(
  workflowId: string,
  run: PressedRun,
  seen: string | null,
  agent?: AgentPick | null,
): Promise<void> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/refine`;
  const body = agent === undefined || agent === null
    ? { lane: run.lane, run: run.run, seen }
    : { lane: run.lane, run: run.run, seen, agent: { cli: agent.cli, model: agent.model, effort: agent.effort } };
  // What the press changed is read afterwards, so its answer is not kept; the same for the two below.
  await datasetJson(path, undefined, false, "POST", body);
}

/** Take a run out of line, or put it back. */
export async function markRun(workflowId: string, run: PressedRun, refined: boolean): Promise<void> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/mark`;
  await datasetJson(path, undefined, false, "POST", { ...run, refined });
}

/** Plan the master from what is in the group now; *n* is the group number the page shows. */
export async function planMaster(workflowId: string, n: number): Promise<void> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/master`;
  await datasetJson(path, undefined, false, "POST", { n });
}

/** Plan a master again from the ticked *rounds*; *n* as above. */
export async function replanMaster(workflowId: string, n: number, rounds: readonly string[]): Promise<void> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/replan`;
  await datasetJson(path, undefined, false, "POST", { n, rounds });
}

/** Start a round's approved build again, or for the first time. */
export async function retryBuild(workflowId: string, roundId: string): Promise<void> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/rounds/${encodeURIComponent(roundId)}/build/retry`;
  await datasetJson(path, undefined, false, "POST");
}

// What a person asked for in the app, what they typed, and the round each one got.
// The service sends all that is not optional here, null where there is none.
const customDocumentSchema = z.object({
  refinements: z.array(
    z.object({
      ...launchSchema.shape,
      id: z.string(),
      lane: z.string(),
      run: z.string(),
      run_name: z.string().optional(),
      requested_at: z.string(),
      status: z.string(),
      waiting: noteSchema,
      round: z.string().nullable(),
      actions: z.array(actionSchema),
    }),
  ),
  refinement_texts: z.array(z.object({ id: z.string(), goal: z.string(), wrong: z.string(), notes: z.string() })),
  rounds: z.array(roundSchema.pick({ id: true, status: true, launch_phase: true, pid: true })),
  pull_requests: z.array(z.object({ round: z.string(), url: z.string().nullable() })),
  earlier: z.number(),
});

/** What starts a refinement: a run as the service knows it, and the typed texts. */
export interface CustomRefinementRequest extends PressedRun {
  /** One for each time the form is opened; the service takes the same one once. */
  readonly id: string;
  readonly goal: string;
  readonly wrong: string;
  readonly notes: string;
}

/** A refinement a person asked for. `run` is the run's folder, `runName` what the app calls it. */
export interface CustomRefinement extends CustomRefinementRequest, BatchLaunch {
  readonly runName: string;
  readonly requestedAt: string;
  /** "not_started", "starting" or "started"; once started the round's status says the rest. */
  readonly status: string;
  readonly waiting: Reason | null;
  readonly round: string | null;
  readonly roundStatus: string | null;
  /** Null where the service offers none. */
  readonly tryAgain: RefinementAction | null;
  readonly pullRequest: string | null;
}

/** The refinements of one read, newest first, and how many older ones it left out. */
export interface CustomRefinements {
  readonly rows: readonly CustomRefinement[];
  readonly earlier: number;
}

/** Those going, waiting or newest; or with *before*, the next page of the older ones. */
export async function fetchCustomRefinements(workflowId: string, before?: string, signal?: AbortSignal): Promise<CustomRefinements> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/refinements`;
  const asked = before ? `${path}?before=${encodeURIComponent(before)}` : path;
  const document = customDocumentSchema.parse(await datasetJson(asked, signal));
  return {
    earlier: document.earlier,
    rows: document.refinements.map((row) => {
      const typed = document.refinement_texts.find((each) => each.id === row.id);
      const round = document.rounds.find((each) => each.id === row.round);
      return {
        ...launchOf(round ?? row),
        id: row.id,
        lane: row.lane,
        run: row.run,
        runName: row.run_name ?? row.run,
        goal: typed?.goal ?? "",
        wrong: typed?.wrong ?? "",
        notes: typed?.notes ?? "",
        requestedAt: row.requested_at,
        status: row.status,
        waiting: reasonOf(row.waiting),
        round: row.round,
        roundStatus: round?.status ?? null,
        tryAgain: actionOf(row.actions, "try_again"),
        pullRequest: document.pull_requests.find((each) => each.round === row.round)?.url ?? null,
      };
    }),
  };
}

/** Start a refinement, or ask again for one with the same `id`. */
export async function startCustomRefinement(workflowId: string, { id, lane, run, goal, wrong, notes }: CustomRefinementRequest): Promise<void> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/refinements`;
  await datasetJson(path, undefined, false, "POST", { id, lane, run, goal, wrong, notes });
}

const evalStageSchema = z.object({
  code: z.string(),
  state: z.string(),
  task: z.string().nullable(),
  round: z.number().nullable(),
  of: z.number().nullable(),
});
// Review finding shown invalid: the service's record format requires every field required here,
// and its list holds this same record. Only stages and cancel_requested_at may be absent.
const evalSchema = z.object({
  id: z.string(),
  status: z.string(),
  map_only: z.boolean(),
  type: z.string().nullable(),
  label: z.string(),
  builder: z.object({ cli: z.string().optional(), model: z.string(), effort: z.string() }),
  created_at: z.string().nullable(),
  cancel_requested_at: z.string().nullable().optional(),
  stages: z.array(evalStageSchema).optional(),
  round: z.string().nullable().optional(),
  // Review note: records-v1 omits variation_of on parentless evals. Library tasks use a nullable field.
  variation_of: z.string().optional(),
  retry_of: z.string().nullable(),
  from_map: z.string().nullable(),
  failure: noteSchema,
  attempts: z.array(z.object({ task: z.string().nullable(), status: z.string(), reason: noteSchema })),
  actions: z.array(actionSchema),
});
const decisionSchema = z.object({
  action: z.string(),
  state: z.string(),
  error: noteSchema,
  pull_request: z.string().nullable(),
  repository: z.string().nullable(),
  branch: z.string().nullable(),
  // Each push of the task, oldest first. Review note: required, as the service's record schema has it on every decision.
  shared: z.array(z.object({ pull_request: z.string().nullable() })),
}).nullable();
const evalTaskSchema = z.object({
  id: z.string(),
  name: z.string(),
  previous: z.string().nullable().optional(),
  status: z.string(),
  reason: noteSchema,
  setup: z.object({ missing: z.number() }).nullable(),
  // Review note: not optional. The service's record schema requires both on every task.
  decision: decisionSchema,
  actions: z.array(actionSchema),
});
const scoreSchema = z.object({ dimension: z.string(), value: z.number() });
const trialSchema = z.object({
  agent: z.string(),
  status: z.string(),
  scores: z.array(scoreSchema),
  steps: z.array(z.array(scoreSchema)).optional(),
  /** An exit is a number, "not_started", or null for an agent still running at the end. */
  seats: z.array(z.object({
    seat: z.string(),
    cli: z.string().optional(),
    model: z.string().optional(),
    exit: z.union([z.number(), z.string()]).nullable(),
    trajectory: z.boolean(),
  })),
  model: z.string().nullable().optional(),
  seconds: z.number().nullable(),
  cost: z.number().nullable(),
  criteria: z.array(z.object({
    dimension: z.string(),
    name: z.string(),
    value: z.number().nullable(),
    weight: z.number().nullable(),
  })).optional(),
});
const reviewSchema = z.array(z.object({ id: z.string(), outcome: z.string().nullable() }));
const gateSchema = z.object({
  task: z.string().nullable(),
  task_id: z.string().nullable(),
  number: z.number().nullable(),
  status: z.string(),
  reason: noteSchema,
  // Review note: required, not defaulted. The record format has had these since it first had gates, and
  // the service builds each gate record from its rows on every read, so none lacks them.
  trials: z.array(trialSchema),
  checks: z.object({
    lint: z.object({ status: z.string(), count: z.number(), rules: z.array(z.string()) }),
    check: reviewSchema,
    analyze: reviewSchema,
    report: z.array(z.object({ check: z.string(), result: z.string() })),
  }),
  advisories: z.array(z.object({ summary: z.string() })),
  refinement: z.object({ mapped: z.number(), partial: z.number(), excluded: z.number(), invalid: z.number() }).nullable(),
});
const oneEvalSchema = z.object({
  evals: z.array(evalSchema).length(1),
  tasks: z.array(evalTaskSchema),
  gates: z.array(gateSchema),
});
const evalsSchema = z.object({ evals: z.array(evalSchema), next: z.string().nullable() });

/** A step of an eval; `task`, `round` and `of`, the rounds allowed, are set where the step has them. */
export type EvalStage = z.infer<typeof evalStageSchema>;

/** An eval as its pages keep it. */
export interface RefinementEval {
  readonly id: string;
  readonly status: string;
  readonly mapOnly: boolean;
  readonly type: string | null;
  readonly label: string;
  readonly builderCli: string | null;
  readonly model: string;
  readonly effort: string;
  readonly createdAt: string | null;
  readonly cancelAsked: boolean;
  readonly stages: readonly EvalStage[];
  readonly round: string | null;
  readonly variationOf: string | null;
  readonly retryOf: string | null;
  readonly fromMap: string | null;
  readonly failure: string | null;
  /** The tasks tried and not kept. */
  readonly attempts: readonly { readonly task: string | null; readonly status: string; readonly reason: string | null }[];
  /** Cancel, where the record offers it. */
  readonly cancel: RefinementAction | null;
}

/** What the owner can decide on a task. */
export const DECISIONS = ["accept", "take", "drop", "setup"] as const;
export type DecisionAction = (typeof DECISIONS)[number];

/** What was decided on a task, and how far that got. */
export type EvalDecision = NonNullable<z.infer<typeof decisionSchema>>;

/** A task of an eval, or a draft stopped for setup. */
export interface EvalTask {
  readonly id: string;
  readonly name: string;
  readonly previous: string | null;
  readonly status: string;
  readonly reason: string | null;
  /** How many things a draft's setup lacks. */
  readonly missing: number | null;
  readonly decision: EvalDecision | null;
  /** The decisions the record offers, each as its button. */
  readonly buttons: readonly (RefinementAction & { readonly id: DecisionAction })[];
}

/** A trial of a gate round: a control's or the team's. One that never ran has no record. */
export type RoundTrial = z.infer<typeof trialSchema>;

/** What a gate round's own checks came to. */
export type RoundChecks = z.infer<typeof gateSchema>["checks"];

/** One gate round of a task. */
export interface EvalRound {
  readonly task: string | null;
  readonly taskId: string | null;
  readonly number: number | null;
  readonly status: string;
  readonly reason: string | null;
  /** The fixed code of `reason`. */
  readonly code: string | null;
  readonly trials: readonly RoundTrial[];
  readonly checks: RoundChecks;
  /** What the gate noted to look at. */
  readonly notes: readonly string[];
  /** How the task covers the approved refinement points, where the round saved that. */
  readonly coverage: z.infer<typeof gateSchema>["refinement"];
}

/** One eval with its tasks and gate rounds. */
export interface EvalDetail {
  readonly eval: RefinementEval;
  readonly tasks: readonly EvalTask[];
  readonly rounds: readonly EvalRound[];
}

/** An eval's record as the pages keep it. */
function evalOf(record: z.infer<typeof evalSchema>): RefinementEval {
  return {
    id: record.id,
    status: record.status,
    mapOnly: record.map_only,
    type: record.type,
    label: record.label,
    builderCli: record.builder.cli || null,
    model: record.builder.model,
    effort: record.builder.effort,
    createdAt: record.created_at,
    cancelAsked: Boolean(record.cancel_requested_at),
    stages: record.stages ?? [],
    round: record.round || null,
    variationOf: record.variation_of ?? null,
    retryOf: record.retry_of,
    fromMap: record.from_map,
    failure: record.failure?.summary ?? null,
    // The record holds every try with how it ended, the kept ones too; this is the ones not kept.
    attempts: record.attempts.filter((each) => each.status !== "retained")
      .map((each) => ({ task: each.task, status: each.status, reason: each.reason?.summary ?? null })),
    cancel: actionOf(record.actions, "cancel"),
  };
}

/** One task record as its pages keep it. */
function taskOf(task: z.infer<typeof evalTaskSchema>): EvalTask {
  return {
    id: task.id,
    name: task.name,
    previous: task.previous || null,
    status: task.status,
    reason: task.reason?.summary ?? null,
    missing: task.setup?.missing ?? null,
    decision: task.decision,
    buttons: DECISIONS.flatMap((id) => {
      const action = actionOf(task.actions, id);
      return action && (id !== "setup" || task.status === "setup_draft") ? [{ ...action, id }] : [];
    }),
  };
}

/** One gate record as its pages keep it. */
function roundOf(gate: z.infer<typeof gateSchema>): EvalRound {
  return {
    task: gate.task,
    taskId: gate.task_id,
    number: gate.number,
    status: gate.status,
    reason: gate.reason?.summary ?? null,
    code: gate.reason?.code ?? null,
    trials: gate.trials,
    checks: gate.checks,
    notes: gate.advisories.map((each) => each.summary),
    coverage: gate.refinement,
  };
}

/** One eval's document as its page keeps it. */
function evalDetailOf(payload: unknown): EvalDetail {
  const document = oneEvalSchema.parse(payload);
  return {
    eval: evalOf(document.evals[0]),
    tasks: document.tasks.map(taskOf),
    rounds: document.gates.map(roundOf),
  };
}

/** A page of the caller's evals, newest first; `next` asks for the older ones. */
export interface EvalPage {
  readonly evals: readonly RefinementEval[];
  readonly next: string | null;
}

/** A page of the caller's evals: those made before the eval *before*. */
export async function fetchEvals(before?: string, signal?: AbortSignal): Promise<EvalPage> {
  const path = "/refinement/evals";
  const asked = before ? `${path}?before=${encodeURIComponent(before)}` : path;
  const document = evalsSchema.parse(await datasetJson(asked, signal));
  return { evals: document.evals.map(evalOf), next: document.next };
}

/** One of the caller's evals with its tasks and gate rounds. */
export async function fetchEval(evalId: string, signal?: AbortSignal): Promise<EvalDetail> {
  const path = `/refinement/evals/${encodeURIComponent(evalId)}`;
  return evalDetailOf(await datasetJson(path, signal));
}

const libraryProjectMetaSchema = z.object({
  key: z.string(),
  label: z.string(),
  repository: z.string().nullable(),
  workflow: z.string().nullable(),
  workflow_name: z.string().nullable(),
  lane: z.string().nullable(),
  skill: z.string().nullable(),
  folder: z.string().nullable(),
});
const libraryPublicationSchema = z.object({
  repository: z.string().nullable(),
  repository_id: z.number().int().positive().nullable(),
  branch: z.string().nullable(),
  commit: z.string().nullable(),
  path: z.string().nullable(),
  pull_request: z.string().nullable(),
  action: z.string().nullable(),
  at: z.string().nullable(),
  unconfirmed: z.boolean(),
});
const libraryFileAvailabilitySchema = z.object({
  status: z.string(),
  count: countSchema,
  binary_count: countSchema,
  truncated_count: countSchema,
  archive: z.string(),
});
const libraryTaskSchema = z.object({
  id: z.string(),
  eval: z.string(),
  name: z.string(),
  org: z.string().nullable(),
  type: z.string().nullable(),
  status: z.string(),
  reason: noteSchema,
  setup: z.object({ missing: countSchema, next: countSchema }).nullable(),
  created_at: z.string().nullable(),
  updated_at: z.string().nullable(),
  project: libraryProjectMetaSchema,
  round: z.string().nullable(),
  refinements: z.array(z.string()),
  retry_of: z.string().nullable(),
  from_map: z.string().nullable(),
  previous: z.string().nullable(),
  variation_of: z.string().nullable(),
  has_map: z.boolean(),
  map_eval: z.string().nullable(),
  published: z.boolean(),
  publications: z.array(libraryPublicationSchema),
  files: libraryFileAvailabilitySchema,
});
const libraryProjectSchema = z.object({
  key: z.string(),
  label: z.string(),
  repository: z.string().nullable(),
  workflow: z.string().nullable(),
  workflow_name: z.string().nullable(),
  task_count: countSchema,
  latest_at: z.string().nullable(),
});
const libraryFileSchema = z.object({
  path: z.string(),
  size: countSchema,
  binary: z.boolean(),
  truncated: z.boolean(),
  withheld: z.boolean().optional(),
});
const evalLibrarySchema = z.object({
  format: z.literal(1),
  library_tasks: z.array(libraryTaskSchema),
  library_projects: z.array(libraryProjectSchema),
  total: countSchema,
  next: z.string().nullable(),
});
const evalLibraryTaskSchema = z.object({
  format: z.literal(1),
  library_tasks: z.array(libraryTaskSchema).length(1),
  evals: z.array(evalSchema).length(1),
  tasks: z.array(evalTaskSchema),
  gates: z.array(gateSchema),
  library_files: z.array(libraryFileSchema),
});

/** A task's project and workflow grouping metadata, never a local checkout path. */
export interface EvalLibraryProjectMeta {
  readonly key: string;
  readonly label: string;
  readonly repository: string | null;
  readonly workflow: string | null;
  readonly workflowName: string | null;
  readonly lane: string | null;
  readonly skill: string | null;
  readonly folder: string | null;
}

/** One deduplicated publication receipt of a library task. */
export interface EvalLibraryPublication {
  readonly repository: string | null;
  readonly repositoryId: number | null;
  readonly branch: string | null;
  readonly commit: string | null;
  readonly path: string | null;
  readonly pullRequest: string | null;
  readonly action: string | null;
  readonly at: string | null;
  readonly unconfirmed: boolean;
}

/** Explicit saved-files and publication-archive availability of a library task. */
export interface EvalLibraryFileAvailability {
  readonly status: string;
  readonly count: number;
  readonly binaryCount: number;
  readonly truncatedCount: number;
  readonly archive: string;
}

/** One owner-scoped task in the Eval library. */
export interface EvalLibraryTask {
  readonly id: string;
  readonly evalId: string;
  readonly name: string;
  readonly org: string | null;
  readonly type: string | null;
  readonly status: string;
  readonly reason: Reason | null;
  readonly setup: { readonly missing: number; readonly next: number } | null;
  readonly createdAt: string | null;
  readonly updatedAt: string | null;
  readonly project: EvalLibraryProjectMeta;
  readonly round: string | null;
  readonly refinements: readonly string[];
  readonly retryOf: string | null;
  readonly fromMap: string | null;
  readonly previous: string | null;
  readonly variationOf: string | null;
  readonly hasMap: boolean;
  readonly mapEval: string | null;
  readonly published: boolean;
  readonly publications: readonly EvalLibraryPublication[];
  readonly files: EvalLibraryFileAvailability;
}

/** One collapsed project summary over the matching library tasks. */
export interface EvalLibraryProject {
  readonly key: string;
  readonly label: string;
  readonly repository: string | null;
  readonly workflow: string | null;
  readonly workflowName: string | null;
  readonly taskCount: number;
  readonly latestAt: string | null;
}

/** One sanitized file entry of a library task detail response. */
export interface EvalLibraryFile {
  readonly path: string;
  readonly size: number;
  readonly binary: boolean;
  readonly truncated: boolean;
  readonly withheld?: boolean;
}

/** One page of the caller's Eval library, newest first. */
export interface EvalLibraryPage {
  readonly tasks: readonly EvalLibraryTask[];
  readonly projects: readonly EvalLibraryProject[];
  readonly total: number;
  readonly next: string | null;
}

/** Optional filters of the Eval library list. */
export interface EvalLibraryFilters {
  readonly q?: string;
  readonly project?: string;
  readonly workflow?: string;
  readonly status?: "gated" | "held" | "not_gated" | "no_gate" | "setup_draft";
  readonly published?: "published" | "with_pr" | "unpublished";
  readonly files?: "available" | "still_running" | "files_lost";
  readonly limit?: number;
}

/** One library task with its eval, task, gate rounds and sanitized files. */
export interface EvalLibraryTaskDetail {
  readonly task: EvalLibraryTask;
  readonly eval: RefinementEval;
  readonly tasks: readonly EvalTask[];
  readonly rounds: readonly EvalRound[];
  readonly files: readonly EvalLibraryFile[];
}

/** Project one project meta record as the pages keep it. */
function projectMetaOf(project: z.infer<typeof libraryProjectMetaSchema>): EvalLibraryProjectMeta {
  return {
    key: project.key,
    label: project.label,
    repository: project.repository,
    workflow: project.workflow,
    workflowName: project.workflow_name,
    lane: project.lane,
    skill: project.skill,
    folder: project.folder,
  };
}

/** Project one publication receipt as the pages keep it. */
function publicationOf(pub: z.infer<typeof libraryPublicationSchema>): EvalLibraryPublication {
  return {
    repository: pub.repository,
    repositoryId: pub.repository_id,
    branch: pub.branch,
    commit: pub.commit,
    path: pub.path,
    pullRequest: pub.pull_request,
    action: pub.action,
    at: pub.at,
    unconfirmed: pub.unconfirmed,
  };
}

/** Project one library task record as the pages keep it. */
function libraryTaskOf(task: z.infer<typeof libraryTaskSchema>): EvalLibraryTask {
  return {
    id: task.id,
    evalId: task.eval,
    name: task.name,
    org: task.org,
    type: task.type,
    status: task.status,
    reason: reasonOf(task.reason),
    setup: task.setup ? { missing: task.setup.missing, next: task.setup.next } : null,
    createdAt: task.created_at,
    updatedAt: task.updated_at,
    project: projectMetaOf(task.project),
    round: task.round,
    refinements: task.refinements,
    retryOf: task.retry_of,
    fromMap: task.from_map,
    previous: task.previous,
    variationOf: task.variation_of,
    hasMap: task.has_map,
    mapEval: task.map_eval,
    published: task.published,
    publications: task.publications.map(publicationOf),
    files: {
      status: task.files.status,
      count: task.files.count,
      binaryCount: task.files.binary_count,
      truncatedCount: task.files.truncated_count,
      archive: task.files.archive,
    },
  };
}

/** Project one collapsed project summary as the pages keep it. */
function projectSummaryOf(project: z.infer<typeof libraryProjectSchema>): EvalLibraryProject {
  return {
    key: project.key,
    label: project.label,
    repository: project.repository,
    workflow: project.workflow,
    workflowName: project.workflow_name,
    taskCount: project.task_count,
    latestAt: project.latest_at,
  };
}

/** Map one Eval library detail document as the pages keep it. */
function evalLibraryTaskDetailOf(payload: unknown): EvalLibraryTaskDetail {
  const document = evalLibraryTaskSchema.parse(payload);
  return {
    task: libraryTaskOf(document.library_tasks[0]),
    eval: evalOf(document.evals[0]),
    tasks: document.tasks.map(taskOf),
    rounds: document.gates.map(roundOf),
    files: document.library_files,
  };
}

/** A page of the caller's Eval library, newest first; `next` asks for older tasks. */
export async function fetchEvalLibrary(
  filters: EvalLibraryFilters = {},
  before?: string,
  signal?: AbortSignal,
): Promise<EvalLibraryPage> {
  const query = new URLSearchParams();
  if (before) query.set("before", before);
  if (filters.q !== undefined && filters.q !== "") query.set("q", filters.q);
  if (filters.project !== undefined && filters.project !== "") query.set("project", filters.project);
  if (filters.workflow !== undefined && filters.workflow !== "") query.set("workflow", filters.workflow);
  if (filters.status !== undefined) query.set("status", filters.status);
  if (filters.published !== undefined) query.set("published", filters.published);
  if (filters.files !== undefined) query.set("files", filters.files);
  if (filters.limit !== undefined) query.set("limit", String(filters.limit));
  const asked = query.toString();
  const document = evalLibrarySchema.parse(
    await datasetJson(asked ? `/refinement/eval-library?${asked}` : "/refinement/eval-library", signal),
  );
  return {
    tasks: document.library_tasks.map(libraryTaskOf),
    projects: document.library_projects.map(projectSummaryOf),
    total: document.total,
    next: document.next,
  };
}

/** One task of the caller's Eval library by deterministic UUID. */
export async function fetchEvalLibraryTask(taskId: string, signal?: AbortSignal): Promise<EvalLibraryTaskDetail> {
  const path = `/refinement/eval-library/${encodeURIComponent(taskId)}`;
  return evalLibraryTaskDetailOf(await datasetJson(path, signal));
}

/** The five hosted saved artifact sections, in display order. */
export const ARTIFACT_SECTIONS = ["eval-plans", "edd", "state-packs", "eval-builds", "state-items"] as const;
export type EvalArtifactSection = (typeof ARTIFACT_SECTIONS)[number];

/** URL-safe artifact ID grammar used by the API proxy. */
export const ARTIFACT_ID_PATTERN = /^[a-z0-9][a-z0-9._-]*$/;

const artifactSectionSchema = z.enum(ARTIFACT_SECTIONS);
const artifactRevisionPattern = /^[0-9a-f]{64}$/;
const artifactFileEntrySchema = z.object({
  bytes: countSchema,
  sha256: z.string(),
  executable: z.boolean().optional(),
});
const artifactSummarySchema = z.object({
  section: artifactSectionSchema,
  id: z.string(),
  name: z.string(),
  description: z.string(),
  source: z.record(z.string(), z.unknown()).default({}),
  updated_at: z.string(),
  revision: z.string(),
  file_count: countSchema,
  total_bytes: countSchema,
  availability: z.string(),
  actions: z.array(z.string()),
});
const artifactCountsSchema = z.object({
  "eval-plans": countSchema,
  edd: countSchema,
  "state-packs": countSchema,
  "eval-builds": countSchema,
  "state-items": countSchema.optional(),
  total: countSchema,
});
const artifactListSchema = z.object({
  format: z.literal(1),
  items: z.array(artifactSummarySchema),
  counts: artifactCountsSchema,
  next: z.string().nullable(),
});
const artifactManifestSchema = z.object({
  schema_version: z.number(),
  section: artifactSectionSchema,
  id: z.string().regex(ARTIFACT_ID_PATTERN),
  name: z.string(),
  description: z.string(),
  source: z.record(z.string(), z.unknown()).default({}),
  privacy: z.record(z.string(), z.unknown()).default({}),
  revision: z.string().regex(artifactRevisionPattern),
  file_count: countSchema,
  total_bytes: countSchema,
  created_at: z.string(),
  saved_at: z.string(),
  updated_at: z.string(),
  files: z.record(z.string(), artifactFileEntrySchema),
  scenario_files: z.record(z.string(), artifactFileEntrySchema).optional(),
  gym: z.string().nullable().optional(),
  project: z.string().nullable().optional(),
  save_id: z.string().nullable().optional(),
  captured_at: z.string().nullable().optional(),
  repo: z.record(z.string(), z.unknown()).optional(),
  // Not in the hosted projection today; kept when a later service adds it.
  prod_ready: z.record(z.string(), z.unknown()).optional(),
});
const artifactFilePreviewSchema = z.object({
  section: artifactSectionSchema,
  id: z.string(),
  revision: z.string(),
  path: z.string(),
  size: countSchema,
  binary: z.boolean(),
  truncated: z.boolean(),
  withheld: z.boolean(),
  text: z.string().nullable(),
});

/** One saved artifact row in the Eval library list. */
export interface EvalArtifactSummary {
  readonly section: EvalArtifactSection;
  readonly id: string;
  readonly name: string;
  readonly description: string;
  readonly source: Readonly<Record<string, unknown>>;
  readonly updatedAt: string;
  readonly revision: string;
  readonly fileCount: number;
  readonly totalBytes: number;
  readonly availability: string;
  readonly actions: readonly string[];
}

/** Per-section and total counts returned by the artifact list endpoint. */
export interface EvalArtifactCounts {
  readonly "eval-plans": number;
  readonly edd: number;
  readonly "state-packs": number;
  readonly "eval-builds": number;
  readonly "state-items"?: number;
  readonly total: number;
}

/** One page of the caller's saved Eval library artifacts. */
export interface EvalArtifactListPage {
  readonly items: readonly EvalArtifactSummary[];
  readonly counts: EvalArtifactCounts;
  readonly next: string | null;
}

/** Optional filters of the saved artifact list. */
export interface EvalArtifactFilters {
  readonly section?: EvalArtifactSection;
  readonly includeSections?: readonly EvalArtifactSection[];
  readonly q?: string;
  readonly limit?: number;
}

/** One declared file inside a saved artifact manifest. */
export interface EvalArtifactFileEntry {
  readonly path: string;
  readonly bytes: number;
  readonly sha256: string;
  readonly executable: boolean;
}

/** One owner-scoped saved artifact manifest with separate pack scenario files. */
export interface EvalArtifactManifest {
  readonly schemaVersion: number;
  readonly section: EvalArtifactSection;
  readonly id: string;
  readonly name: string;
  readonly description: string;
  readonly source: Readonly<Record<string, unknown>>;
  readonly privacy: Readonly<Record<string, unknown>>;
  readonly revision: string;
  readonly fileCount: number;
  readonly totalBytes: number;
  readonly createdAt: string;
  readonly savedAt: string;
  readonly updatedAt: string;
  readonly files: readonly EvalArtifactFileEntry[];
  readonly scenarioFiles: readonly EvalArtifactFileEntry[];
  readonly gym?: string | null;
  readonly project?: string | null;
  readonly saveId?: string | null;
  readonly capturedAt?: string | null;
  readonly repo?: Readonly<Record<string, unknown>>;
  /** Present only when the service sends it; the hosted projection omits it today. */
  readonly prodReady?: StatePackReadiness;
}

/** Privacy fields the hosted state-pack projection is allowed to emit. */
export interface StatePackPrivacy {
  readonly tier?: string;
  readonly sanitized?: boolean;
  readonly redacted?: boolean;
  readonly containsDbDump?: boolean;
  readonly excludedCount?: number;
  /** Absent from the hosted projection; shown only when a manifest carries it. */
  readonly sanitizedBy?: string;
}

/** Readiness the local inspector computes; the hosted read does not send it. */
export interface StatePackReadiness {
  readonly ready: boolean;
  readonly reasons: readonly string[];
}

/** Counts derived from the hosted state-pack manifest, not a second request. */
export interface StatePackContent {
  readonly initialStateFiles: number;
  readonly scenarioFiles: number;
  readonly executableScenarios: number;
  readonly hasDump: boolean;
  readonly hasPriorJob: boolean;
  readonly attachmentCount: number;
  readonly issueCount?: number;
}

/** Structured read of one state-pack manifest for the inspection overview. */
export interface StatePackOverview {
  readonly privacy: StatePackPrivacy;
  readonly readiness?: StatePackReadiness;
  readonly gym?: string;
  readonly project?: string;
  readonly repository?: string;
  readonly baseRef?: string;
  readonly baseSha?: string;
  readonly createdAt?: string;
  readonly capturedAt?: string;
  readonly sourceKind?: string;
  readonly sourceId?: string;
  readonly content: StatePackContent;
}

/** One pinned file preview response from a saved artifact revision. */
export interface EvalArtifactFilePreview {
  readonly section: EvalArtifactSection;
  readonly id: string;
  readonly revision: string;
  readonly path: string;
  readonly size: number;
  readonly binary: boolean;
  readonly truncated: boolean;
  readonly withheld: boolean;
  readonly text: string | null;
}

/** Check whether a value is one of the five hosted artifact sections. */
export function isArtifactSection(value: string | null | undefined): value is EvalArtifactSection {
  return value !== null && value !== undefined && (ARTIFACT_SECTIONS as readonly string[]).includes(value);
}

/** Build the revision-pinned CLI pull command for a saved artifact. */
export function evalArtifactPullCommand(section: EvalArtifactSection, id: string, revision: string): string {
  /** Render a POSIX shell argument as a single word. */
  const word = (text: string) => `'${text.replaceAll("'", "'\\''")}'`;
  return `se eval pull ${word(section)} ${word(id)} --revision ${word(revision)}`;
}

/** Convert a manifest file map into sorted entries preserving executable flags. */
function artifactFileEntriesOf(
  entries: Record<string, z.infer<typeof artifactFileEntrySchema>> | undefined,
): EvalArtifactFileEntry[] {
  if (!entries) return [];
  return Object.entries(entries)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([path, entry]) => ({
      path,
      bytes: entry.bytes,
      sha256: entry.sha256,
      executable: entry.executable === true,
    }));
}

/** Project one artifact summary record from wire JSON. */
function artifactSummaryOf(item: z.infer<typeof artifactSummarySchema>): EvalArtifactSummary {
  return {
    section: item.section,
    id: item.id,
    name: item.name,
    description: item.description,
    source: item.source,
    updatedAt: item.updated_at,
    revision: item.revision,
    fileCount: item.file_count,
    totalBytes: item.total_bytes,
    availability: item.availability,
    actions: item.actions,
  };
}

/** A page of the caller's saved artifacts, newest first; `next` asks for older items. */
export async function fetchEvalArtifacts(
  filters: EvalArtifactFilters = {},
  before?: string,
  signal?: AbortSignal,
): Promise<EvalArtifactListPage> {
  const query = new URLSearchParams();
  if (filters.section !== undefined) query.set("section", filters.section);
  if (filters.includeSections !== undefined) {
    for (const included of filters.includeSections) {
      query.append("include_sections", included);
    }
  }
  if (filters.q !== undefined && filters.q !== "") query.set("q", filters.q);
  if (before) query.set("before", before);
  if (filters.limit !== undefined) query.set("limit", String(filters.limit));
  const asked = query.toString();
  const document = artifactListSchema.parse(
    await datasetJson(asked ? `/refinement/eval-artifacts?${asked}` : "/refinement/eval-artifacts", signal),
  );
  return {
    items: document.items.map(artifactSummaryOf),
    counts: document.counts,
    next: document.next,
  };
}

/** Read the current manifest for one saved artifact. */
export async function fetchEvalArtifact(
  section: EvalArtifactSection,
  id: string,
  signal?: AbortSignal,
): Promise<EvalArtifactManifest> {
  const path = `/refinement/eval-artifacts/${encodeURIComponent(section)}/${encodeURIComponent(id)}`;
  const document = artifactManifestSchema.parse(await datasetJson(path, signal));
  if (document.section !== section || document.id !== id) {
    throw new Error("The artifact manifest does not match the requested artifact.");
  }
  return {
    schemaVersion: document.schema_version,
    section: document.section,
    id: document.id,
    name: document.name,
    description: document.description,
    source: document.source,
    privacy: document.privacy,
    revision: document.revision,
    fileCount: document.file_count,
    totalBytes: document.total_bytes,
    createdAt: document.created_at,
    savedAt: document.saved_at,
    updatedAt: document.updated_at,
    files: artifactFileEntriesOf(document.files),
    scenarioFiles: artifactFileEntriesOf(document.scenario_files),
    gym: document.gym,
    project: document.project,
    saveId: document.save_id,
    capturedAt: document.captured_at,
    repo: document.repo,
    prodReady: readinessOf(document.prod_ready),
  };
}

/** Read one optional string, dropping empty and non-string values. */
function packText(value: unknown): string | undefined {
  return typeof value === "string" && value !== "" ? value : undefined;
}

/** Read one optional boolean only when the wire value is a real boolean. */
function packFlag(value: unknown): boolean | undefined {
  return typeof value === "boolean" ? value : undefined;
}

/** Read one optional non-negative count, dropping anything else. */
function packCount(value: unknown): number | undefined {
  return typeof value === "number" && Number.isInteger(value) && value >= 0 ? value : undefined;
}

/** Project readiness only when `ready` is a boolean; reasons stay strings. */
function readinessOf(value: Readonly<Record<string, unknown>> | undefined): StatePackReadiness | undefined {
  if (!value || typeof value.ready !== "boolean") return undefined;
  const reasons = Array.isArray(value.reasons)
    ? value.reasons.filter((reason): reason is string => typeof reason === "string" && reason !== "")
    : [];
  return { ready: value.ready, reasons };
}

/**
 * Project the state-pack inspection fields from one manifest.
 * Missing and mistyped keys are omitted so a partial document still renders.
 */
export function statePackOverviewOf(manifest: EvalArtifactManifest): StatePackOverview {
  const privacy = manifest.privacy;
  const repo = manifest.repo ?? {};
  const source = manifest.source;
  const files = manifest.files.map((entry) => entry.path);
  return {
    privacy: {
      tier: packText(privacy.tier),
      sanitized: packFlag(privacy.sanitized),
      redacted: packFlag(privacy.redacted),
      containsDbDump: packFlag(privacy.contains_db_dump),
      excludedCount: packCount(privacy.excluded_count),
      sanitizedBy: packText(privacy.sanitized_by),
    },
    readiness: manifest.prodReady,
    gym: packText(manifest.gym),
    project: packText(manifest.project),
    repository: packText(repo.work_repo),
    baseRef: packText(repo.base_ref),
    baseSha: packText(repo.base_sha),
    createdAt: packText(manifest.createdAt),
    capturedAt: packText(manifest.capturedAt),
    sourceKind: packText(source.kind),
    sourceId: packText(source.id),
    content: {
      initialStateFiles: files.filter((path) => path.startsWith("initial_state/")).length,
      scenarioFiles: manifest.scenarioFiles.length,
      executableScenarios: manifest.scenarioFiles.filter((entry) => entry.executable).length,
      hasDump: files.includes("initial_state/application.dump"),
      hasPriorJob: files.includes("initial_state/prior-job.json"),
      attachmentCount: files.filter((path) => path.endsWith(".bundle")).length,
      issueCount: packCount(repo.issue_count),
    },
  };
}

/** Preview one file from a specific saved artifact revision. */
export async function fetchEvalArtifactFile(
  section: EvalArtifactSection,
  id: string,
  revision: string,
  filePath: string,
  signal?: AbortSignal,
): Promise<EvalArtifactFilePreview> {
  const query = new URLSearchParams({ revision, path: filePath });
  const path = `/refinement/eval-artifacts/${encodeURIComponent(section)}/${encodeURIComponent(id)}/file?${query.toString()}`;
  return artifactFilePreviewSchema.parse(await datasetJson(path, signal));
}

/** Ask an eval to stop. The page reads it again however this is answered, so the answer is not kept. */
export async function cancelEval(evalId: string): Promise<void> {
  const path = `/refinement/evals/${encodeURIComponent(evalId)}/cancel`;
  await datasetJson(path, undefined, false, "POST");
}

/** A text of the eval's owner; the service withholds one that still names a home folder. */
const privateText = z
  .union([z.string(), z.object({ withheld: z.literal(true) })])
  .transform((value) => (typeof value === "string" ? value : "Withheld"));
const reasonOfTask = { task: z.string().nullable(), task_id: z.string().nullable() };
const evalReasonsSchema = z.object({
  drafts: z.array(z.object({ ...reasonOfTask, missing: z.array(privateText), next: z.array(privateText) })),
  rounds: z.array(
    z.object({
      ...reasonOfTask,
      number: z.number().nullable(),
      problems: z.array(privateText),
      criteria: z.array(z.object({ id: z.string(), explanation: privateText })),
    }),
  ),
});

/** Why an eval's rounds ended as they did, and what each draft lacks. */
export type EvalReasons = z.infer<typeof evalReasonsSchema>;

/** The owner's read of why the rounds ended as they did. */
export async function fetchEvalReasons(evalId: string, signal?: AbortSignal): Promise<EvalReasons> {
  const path = `/refinement/evals/${encodeURIComponent(evalId)}/reasons`;
  return evalReasonsSchema.parse(await datasetJson(path, signal));
}

// The agent's words and file names in a map are plain strings: the service has already
// cut the home folders it can recognize. A section, basis or support may be one a page doesn't know.

// Review finding shown invalid: `cli`, `model`, `why`, `detail` and `reason` are not nullable, as
// the record format requires each as a string; the service sends an empty or stand-in one.
const evalMapSchema = z.object({
  map: z
    .object({
      events: z.number(),
      files: z.object({
        total: z.number(),
        cited: z.number(),
        left_out: z.array(z.object({ path: z.string(), reason: z.string() })),
        uncovered: z.array(z.string()),
      }),
      members: z.array(z.object({ name: z.string(), cli: z.string(), model: z.string() })),
      start: z.object({
        repository: z.string().nullable(),
        start_commit: z.string().nullable(),
        final_commit: z.string().nullable(),
        compared_commit: z.string().nullable(),
        opening: z.object({ members: z.array(z.string()), message: z.string(), source: z.string().nullable() }).nullable(),
      }),
      gym: z
        .object({
          id: z.string().nullable(),
          why: z.string(),
          runner_up: z.string().nullable(),
          borrow: z.array(z.string()),
          answers: z.array(z.object({ name: z.string(), answer: z.string() })),
        })
        .nullable(),
      facts: z.array(
        z.object({
          section: z.string(),
          subject: z.string(),
          detail: z.string(),
          basis: z.string(),
          support: z.string(),
          found_in: z.array(z.string()),
        }),
      ),
      open_questions: z.array(z.string()),
      needs_git_history: z.boolean(),
      // Review note: the service normalizes stored outlooks; older responses can omit this field.
      outlook: z.object({
        mapped: z.boolean(),
        needs: z.array(z.object({ name: z.string(), support: z.string() })),
        trial: z.object({ runs: z.boolean(), minutes: countSchema, why_not: z.string().nullable() }),
      }).optional(),
    })
    .nullable(),
});

/** What an eval's saved map found of how the team's workflow runs. */
export type EvalMap = NonNullable<z.infer<typeof evalMapSchema>["map"]>;

/** The owner's read of an eval's map, or null when it saved none. */
export async function fetchEvalMap(evalId: string, signal?: AbortSignal): Promise<EvalMap | null> {
  const path = `/refinement/evals/${encodeURIComponent(evalId)}/map`;
  return evalMapSchema.parse(await datasetJson(path, signal)).map;
}

const taskFilesSchema = z.object({
  files: z.array(z.object({ path: z.string(), size: z.number() })),
  /** Why there is none: "still_running" or "files_lost". */
  missing: z.string().nullable(),
});
const taskFileSchema = z.object({
  binary: z.boolean(),
  truncated: z.boolean(),
  text: z.string().nullable(),
  withheld: z.boolean().optional(),
});

/** The names and sizes of a task's files. */
export type TaskFileList = z.infer<typeof taskFilesSchema>;
/** One file of a task: its text, cut where `truncated`, and none for a binary one. */
export type TaskFile = z.infer<typeof taskFileSchema>;

/** The task's file list, or why it has none. */
export async function fetchTaskFiles(evalId: string, taskId: string, signal?: AbortSignal): Promise<TaskFileList> {
  const path = `/refinement/evals/${encodeURIComponent(evalId)}/tasks/${encodeURIComponent(taskId)}/files`;
  return taskFilesSchema.parse(await datasetJson(path, signal));
}

/** The one file listed under *file*. */
export async function fetchTaskFile(evalId: string, taskId: string, file: string, signal?: AbortSignal): Promise<TaskFile> {
  const path = `/refinement/evals/${encodeURIComponent(evalId)}/tasks/${encodeURIComponent(taskId)}/files`;
  const query = new URLSearchParams({ path: file });
  return taskFileSchema.parse(await datasetJson(`${path}?${query}`, signal));
}

const evalTargetSchema = z.object({
  repository: z.string().min(1), repository_id: z.number().int().positive(), visibility: z.string(),
});

/** The repository an eval's task would go to now, and whether it is public. */
export type EvalTarget = z.infer<typeof evalTargetSchema>;

/** Read where a task of this eval would be published. */
export async function fetchEvalTarget(evalId: string, signal?: AbortSignal): Promise<EvalTarget> {
  const path = `/refinement/evals/${encodeURIComponent(evalId)}/target`;
  return evalTargetSchema.parse(await datasetJson(path, signal));
}

/** A publication needs the target shown at confirmation. Drop has no destination. */
export type EvalChoice = { action: "drop" } | { action: Exclude<DecisionAction, "drop">; target: EvalTarget };

/** Send the decision with the confirmed name and ID for Accept, Take and Setup. */
export async function decideEvalTask(evalId: string, taskId: string, choice: EvalChoice): Promise<void> {
  const path = `/refinement/evals/${encodeURIComponent(evalId)}/tasks/${encodeURIComponent(taskId)}/decision`;
  const { action } = choice;
  const body = action === "drop" ? { action } : {
    action, repository: choice.target.repository, repository_id: choice.target.repository_id,
  };
  await datasetJson(path, undefined, false, "POST", body);
}

const evalIdSchema = z.string().regex(/^eval-[0-9a-f]{16}$/);
const taskIdSchema = z.string().regex(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);
const variationSource = z.union([evalIdSchema, taskIdSchema]);
const positiveMinutes = z.number().int().positive();
const variationSchema = z.object({
  format: z.literal(1),
  seed: z.object({
    variation_of: variationSource,
    eval: evalIdSchema,
    workflow: detailId.nullable(),
    round: detailId.nullable(),
    commit: detailId.nullable(),
    folder: z.string().nullable(),
    use_refinement_rubric: z.boolean(),
    must_do: z.string().optional(),
    scenarios: z.string().optional(),
    success_criteria: z.string().optional(),
    author: z.string().optional(),
    mcps: z.array(z.string().regex(/^[A-Za-z0-9][A-Za-z0-9_-]*$/)).optional(),
    type: z.enum(["single", "multi-step", "mac"]).optional(),
    network: z.enum(["open", "allowlist"]).optional(),
    reward_strategy: z.enum(["mean", "final"]).optional(),
    lint: z.boolean().optional(),
    check: z.boolean().optional(),
    analyze: z.boolean().optional(),
    repair_rounds: countSchema.optional(),
    max_tasks: z.number().int().positive().optional(),
    builder_timeout_minutes: positiveMinutes.optional(),
    map_timeout_minutes: countSchema.optional(),
    plan_timeout_minutes: countSchema.optional(),
    create_timeout_minutes: countSchema.optional(),
    repair_timeout_minutes: countSchema.optional(),
    review_timeout_minutes: countSchema.optional(),
    image_timeout_minutes: positiveMinutes.optional(),
    solver_timeout_minutes: positiveMinutes.optional(),
    verifier_timeout_minutes: positiveMinutes.optional(),
    // Review note: trace-to-skill docs/service-claim.md:230 and records-v1.json:1559 set the one-day team limit.
    team_timeout_minutes: positiveMinutes.max(1440).optional(),
  }),
});

export type EvalVariation = z.infer<typeof variationSchema>["seed"];

/** The source can be an eval ID or the UUID of a library task. */
export function isVariationSource(source: string): boolean {
  return variationSource.safeParse(source).success;
}

/** Load the owner's saved settings and check that the answer names the requested source. */
export async function fetchEvalVariation(source: string, signal?: AbortSignal): Promise<EvalVariation> {
  const path = `/refinement/eval-library/${encodeURIComponent(source)}/variation`;
  const { seed } = variationSchema.parse(await datasetJson(path, signal));
  if (seed.variation_of !== source || (evalIdSchema.safeParse(source).success && seed.eval !== source)) {
    throw new Error("This variation is unavailable.");
  }
  return seed;
}

const formNoteSchema = z.object({ summary: z.string() }).nullable();
const evalFieldSchema = z.object({
  name: z.string(),
  type: z.string(),
  label: z.string(),
  help: z.string(),
  placeholder: z.string().optional(),
  choices: z.array(z.object({ value: z.string(), label: z.string() })).nullable(),
  default: z.union([z.string(), z.number(), z.boolean(), z.null()]),
  minimum: z.number().optional(),
  maximum: z.number().optional(),
  only_with: z.object({ field: z.string(), value: z.string() }).optional(),
});
const evalFormRoleSchema = z.object({
  role: z.string(),
  label: z.string(),
  default: z.string().nullable(),
  clis: z.array(
    z.object({
      value: z.string(),
      label: z.string(),
      efforts: z.array(z.string()),
      model: z.string().nullable(),
      effort: z.string().nullable(),
    }),
  ),
});
// Version 1's record `form`. `team` is for a team's eval, and a service from before teams sends none.
const evalFormSchema = z.object({
  form: z.object({
    source: z.object({ repository: z.string().nullable(), commit: z.string().nullable() }),
    folders: z.array(z.string()),
    cut: z.boolean(),
    rubric: z.object({
      available: z.boolean(),
      default: z.boolean(),
      // A service from before the approved plan was counted sends none.
      sections: z.array(z.object({ heading: z.string(), count: countSchema })).optional(),
    }),
    counts: z.object({ findings: z.number(), causes: z.number(), worked: z.number(), sessions: z.number() }).optional(),
    fields: z.array(evalFieldSchema),
    time_limits_help: z.string().optional(),
    roles: z.array(evalFormRoleSchema),
    team: z
      .object({
        folder: z.string().nullable(),
        members: z.array(z.object({ name: z.string(), cli: z.string(), model: z.string(), effort: z.string(), role: z.string(), start: z.string() })),
        map_only: z.boolean(),
        reason: formNoteSchema,
        // Why the team's runs can't be mapped as they stand; an older service sends none.
        run_issue: z.object({ code: z.string(), summary: z.string() }).nullable().optional(),
      })
      .optional(),
    state_packs: z.array(z.object({
      id: z.string(),
      name: z.string(),
      base: z.string(),
      work_repo: z.string(),
      initial_checkout: z.string(),
      captured_at: z.string(),
      lane: z.string(),
      run: z.string(),
    })).optional(),
    eval_plans: z.array(z.object({
      id: z.string(),
      name: z.string(),
      revision: z.string(),
      base_gym: z.string().nullable(),
      state_pack_id: z.string().nullable(),
      in_scope_count: countSchema,
      gap_count: countSchema,
      updated_at: z.string(),
    })).optional(),
    /** The runs the round learned from; one that took over a day needs a team time limit. */
    runs: z.array(z.object({ needs_time_limit: z.boolean() })),
    running: z.array(z.string()),
    newer_round: z.string().nullable(),
    refused: formNoteSchema,
    // Review note: an action is sent only when the form may be started with it, never as a disabled one.
    // `input` is the roles it takes; null `choices` are the CLIs under `roles`.
    actions: z.array(
      z.object({
        id: z.string(),
        input: z.array(z.object({ name: z.string(), choices: z.array(z.string()).nullable() })),
      }),
    ),
  }),
});

const evalBuildMappedSchema = z.object({
  repository: z.string(),
  folder: z.string(),
  commit: z.string(),
  must_do: z.string(),
  scenarios: z.string(),
  success_criteria: z.string(),
  network: z.enum(["open", "allowlist"]).nullable(),
  mcps: z.array(z.string()),
  use_refinement_rubric: z.boolean(),
  members: z.array(z.string()),
  runs: z.array(z.string()),
  team_timeout_seconds: countSchema,
});

const evalBuildFormSchema = z.object({
  format: z.literal(1),
  workflow: z.string().optional(),
  build_form: z.object({
    parent: z.string(),
    round: z.string(),
    mapped: evalBuildMappedSchema.nullable(),
    fields: z.array(evalFieldSchema),
    roles: z.array(evalFormRoleSchema),
    time_limits_help: z.string(),
    actions: z.array(z.object({ id: z.string(), label: z.string().optional() })),
    refused: noteSchema,
  }),
});

export type EvalForm = z.infer<typeof evalFormSchema>["form"];
export type EvalField = EvalForm["fields"][number];
export type EvalFormRole = EvalForm["roles"][number];
export type EvalTeam = NonNullable<EvalForm["team"]>;
export type EvalBuildMapped = z.infer<typeof evalBuildMappedSchema>;
export type EvalBuildForm = z.infer<typeof evalBuildFormSchema>["build_form"] & {
  readonly workflow: string | null;
};

/** What the form that starts an eval of one round shows. */
export async function fetchEvalForm(workflowId: string, roundId: string, signal?: AbortSignal): Promise<EvalForm> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/rounds/${encodeURIComponent(roundId)}/eval-form`;
  return evalFormSchema.parse(await datasetJson(path, signal)).form;
}

const evalTeamPluginSchema = z.object({ name: z.string(), source: z.string() });
const evalTeamMemberSchema = z.object({
  name: z.string(),
  cli: z.string(),
  seat: z.string(),
  model: z.string(),
  reasoning: z.string(),
  plugins: z.string(),
  start: z.string(),
  may_message: z.string(),
  role: z.string(),
  command: z.string(),
  ends_run: z.boolean(),
});
const evalTeamDraftSchema = z.object({
  plugins: z.array(evalTeamPluginSchema),
  members: z.array(evalTeamMemberSchema),
  timeout_sec: z.number().int().nullable(),
  setup_timeout_sec: z.number().int().nullable(),
});
const evalTeamProblemSchema = z.object({
  field: z.string(),
  row: countSchema.nullable(),
  code: z.string(),
  summary: z.string(),
});
const evalTeamCheckSchema = z.object({
  team_check: z.object({
    linked_plugins: z.array(evalTeamPluginSchema),
    draft: evalTeamDraftSchema.nullable(),
    problems: z.array(evalTeamProblemSchema),
    commands: z.array(z.object({
      row: countSchema,
      kind: z.enum(["harness", "generic", "script"]),
      command: z.string().nullable(),
    })),
  }),
});

export type EvalTeamMember = z.infer<typeof evalTeamMemberSchema>;
export type EvalTeamOverrides = Partial<z.infer<typeof evalTeamDraftSchema>>;
export type EvalTeamProblem = z.infer<typeof evalTeamProblemSchema>;
export type EvalTeamCheck = z.infer<typeof evalTeamCheckSchema>["team_check"];

/** Validate a team's draft and read the effective commands without starting an eval. */
export async function checkEvalTeam(
  workflowId: string,
  roundId: string,
  commit: string,
  overrides?: EvalTeamOverrides,
  signal?: AbortSignal,
): Promise<EvalTeamCheck> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/rounds/${encodeURIComponent(roundId)}/team-check`;
  const body = { commit, ...(overrides ? { team_overrides: overrides } : {}) };
  return evalTeamCheckSchema.parse(await datasetJson(path, signal, false, "POST", body)).team_check;
}

/** What the form that builds an eval from a saved workflow map shows. */
export async function fetchEvalBuildForm(evalId: string, signal?: AbortSignal): Promise<EvalBuildForm> {
  const path = `/refinement/evals/${encodeURIComponent(evalId)}/build-form`;
  const document = evalBuildFormSchema.parse(await datasetJson(path, signal));
  return { ...document.build_form, workflow: document.workflow ?? null };
}

/** An eval as its form asks for it. `id` is the page's own, so the same form sent twice starts one eval. */
export interface EvalStartRequest {
  readonly id: string;
  readonly commit: string;
  readonly folder: string;
  /** A role's `credential_id` is the sign-in or key picked for this eval alone. */
  readonly roles: Readonly<Record<string, { cli: string; model: string; effort: string; credential_id?: string }>>;
  readonly use_refinement_rubric: boolean;
  readonly variation_of?: string;
  /** Sent for every team's eval: true only maps its workflow, false builds it as well. */
  readonly map_only?: boolean;
  readonly state_pack?: string;
  readonly base?: string;
  readonly eval_plan_id?: string;
  readonly eval_plan_revision?: string;
  readonly team_overrides?: EvalTeamOverrides;
  /** Visible variation settings and edits, keyed by field name. */
  readonly values: Readonly<Record<string, string | number | boolean>>;
}

/** Build-only settings and roles for starting a child eval from a completed workflow map. */
export interface EvalBuildRequest {
  readonly id: string;
  readonly roles: Readonly<Record<string, { cli: string; model: string; effort: string; credential_id?: string }>>;
  readonly builder_timeout_minutes?: number;
  readonly plan_timeout_minutes?: number;
  readonly create_timeout_minutes?: number;
  readonly repair_timeout_minutes?: number;
  readonly review_timeout_minutes?: number;
  readonly image_timeout_minutes?: number;
  readonly verifier_timeout_minutes?: number;
  readonly max_tasks?: number;
  readonly repair_rounds?: number;
  readonly lint?: boolean;
  readonly check?: boolean;
  readonly analyze?: boolean;
}

const startedSchema = z.object({ evals: z.array(z.object({ id: z.string() })).min(1) });
const teamRefusalSchema = z.object({
  detail: z.object({ summary: z.string(), problems: z.array(evalTeamProblemSchema) }),
});

/** A team draft refused at Start, with problems for the submitted rows. */
export class EvalTeamStartError extends DatasetRequestError {
  /** Use the same status and message shape as other Start refusals. */
  constructor(summary: string, readonly problems: EvalTeamProblem[]) {
    super(summary, 422);
  }
}

/** Start the eval of a round, and give its id. */
export async function startEval(workflowId: string, roundId: string, form: EvalStartRequest): Promise<string> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/rounds/${encodeURIComponent(roundId)}/evals`;
  if (!form.team_overrides) {
    return startedSchema.parse(await datasetJson(path, undefined, false, "POST", form)).evals[0].id;
  }
  // Team refusals need the indexed detail that datasetJson reduces to a sentence.
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(form),
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const refused = teamRefusalSchema.safeParse(payload);
    if (response.status === 422 && refused.success) {
      throw new EvalTeamStartError(refused.data.detail.summary, refused.data.detail.problems);
    }
    throw new DatasetRequestError(errorDetail(payload, response.status), response.status);
  }
  return startedSchema.parse(payload).evals[0].id;
}

/** Start a child eval from a completed workflow map, and give its id. */
export async function buildEvalFromMap(evalId: string, form: EvalBuildRequest): Promise<string> {
  const path = `/refinement/evals/${encodeURIComponent(evalId)}/build`;
  return startedSchema.parse(await datasetJson(path, undefined, false, "POST", form)).evals[0].id;
}

const fixedEvalRoleSchema = z.object({
  cli: z.string(),
  model: z.string(),
  effort: z.string(),
});
const evalResumeFormSchema = z.object({
  resume_form: z.object({
    parent: z.string(),
    round: z.string(),
    map_only: z.boolean().nullable(),
    warning: z.string().nullable(),
    roles: z.record(z.string(), fixedEvalRoleSchema).nullable(),
    fields: z.array(evalFieldSchema),
    time_limits_help: z.string(),
    actions: z.array(z.object({ id: z.string(), label: z.string() })),
    refused: formNoteSchema,
  }),
  /** The round's own workflow and lane; none when a refused form's round can't be read. */
  workflow_id: z.string().nullish(),
  workflow_name: z.string().nullish(),
  lane: z.string().nullish(),
});

export type EvalResumeForm = z.infer<typeof evalResumeFormSchema>;

/** What resuming a failed or cancelled team eval sends; unset limits stay saved, null clears. */
export const evalResumeRequestSchema = z.object({
  id: z.uuid(),
  /** The sign-in or key picked for a role, for the resumed eval alone. */
  roles: z.record(z.string(), z.uuid()).optional(),
  builder_timeout_minutes: z.number().int().nullable().optional(),
  map_timeout_minutes: z.number().int().nullable().optional(),
});
export type EvalResumeRequest = Readonly<z.infer<typeof evalResumeRequestSchema>>;

/** Read whether *evalId* can resume from its saved discovery draft. */
export async function fetchEvalResumeForm(evalId: string, signal?: AbortSignal): Promise<EvalResumeForm> {
  const path = `/refinement/evals/${encodeURIComponent(evalId)}/resume-form`;
  return evalResumeFormSchema.parse(await datasetJson(path, signal));
}

/** Resume *evalId* under an idempotent request UUID and return the started child eval id. */
export async function resumeEval(evalId: string, body: EvalResumeRequest): Promise<string> {
  const path = `/refinement/evals/${encodeURIComponent(evalId)}/resume`;
  return startedSchema.parse(await datasetJson(path, undefined, false, "POST", body)).evals[0].id;
}

export const retryLimit = z.enum([
  "builder_timeout_minutes", "plan_timeout_minutes", "create_timeout_minutes", "repair_timeout_minutes",
  "review_timeout_minutes", "image_timeout_minutes", "verifier_timeout_minutes", "max_tasks", "repair_rounds",
]);
const retryFormSchema = z.object({
  workflow_id: z.uuid(),
  workflow_name: z.string(),
  lane: z.string().nullable(),
  retry_form: z.object({
    parent: z.string(),
    round: z.string(),
    mapped: z.object({
      repository: z.string(), folder: z.string(), commit: z.string(), must_do: z.string(), scenarios: z.string(),
      success_criteria: z.string(), network: z.enum(["open", "allowlist"]).nullable(), mcps: z.array(z.string()),
      use_refinement_rubric: z.boolean(), members: z.array(z.string()), runs: z.array(z.string()), team_timeout_seconds: countSchema,
    }).nullable(),
    roles: z.object({
      builder: fixedEvalRoleSchema, solver: fixedEvalRoleSchema, judge: fixedEvalRoleSchema, review: fixedEvalRoleSchema.optional(),
    }).nullable(),
    gates: z.object({ lint: z.boolean(), check: z.boolean(), analyze: z.boolean() }).nullable(),
    fields: z.array(evalFieldSchema.extend({
      name: retryLimit, type: z.literal("number"), default: z.number().nullable(),
    })),
    time_limits_help: z.string(),
    actions: z.array(actionSchema),
    refused: noteSchema,
  }),
});

export type EvalRetryForm = z.infer<typeof retryFormSchema>;
export type EvalRetryRequest = {
  readonly id: string;
  readonly roles?: Readonly<Record<string, string | null>>;
} & Partial<Record<z.infer<typeof retryLimit>, number | null>>;

/** Read the saved build settings and editable limits or the reason retry is unavailable. */
export async function fetchEvalRetryForm(evalId: string, signal?: AbortSignal): Promise<EvalRetryForm> {
  const path = `/refinement/evals/${encodeURIComponent(evalId)}/retry-form`;
  return retryFormSchema.parse(await datasetJson(path, signal));
}

/** Start a child or recover the child of a previous submission with the same UUID. */
export async function retryEval(evalId: string, body: EvalRetryRequest): Promise<string> {
  const path = `/refinement/evals/${encodeURIComponent(evalId)}/retry`;
  return startedSchema.parse(await datasetJson(path, undefined, false, "POST", body)).evals[0].id;
}

/** Open the pull request of a finished build again. */
export async function retryPullRequest(workflowId: string, roundId: string): Promise<void> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/rounds/${encodeURIComponent(roundId)}/pull-request/retry`;
  await datasetJson(path, undefined, false, "POST");
}

/** How GitHub says the round's pull request stands now: open, merged, closed or unknown. */
export async function fetchPullRequestState(workflowId: string, roundId: string, signal?: AbortSignal): Promise<string> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/rounds/${encodeURIComponent(roundId)}/pull-request`;
  return z.object({ state: z.string() }).parse(await datasetJson(path, signal)).state;
}

const logTime = z.string();
const logLine = z.object({ phase: z.enum(["plan", "build"]), text: z.string() });
const logDocument = z.object({
  format: z.literal(1),
  refinement_logs: z.object({
    progress: z.array(logLine.extend({ at: logTime })),
    activity: z.array(logLine),
    batch: z.object({
      state: z.string(),
      timestamps: z.record(z.string(), logTime),
      created_at: logTime.optional(),
    }).optional(),
  }),
});

export type RefinementLogSelector = { round_id: string } | { request_id: string } | { lane: string; run: string };
export type RefinementLogSnapshot = z.infer<typeof logDocument>["refinement_logs"];

/** Read the owner's snapshot for one round, custom request or lane run. */
export async function readRefinementLogs(
  workflowId: string,
  selector: RefinementLogSelector,
  signal?: AbortSignal,
): Promise<RefinementLogSnapshot> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/refinement-logs`;
  const response = await fetch(`${API_BASE_URL}${path}?${new URLSearchParams(selector)}`, {
    method: "GET", cache: "no-store", signal,
  });
  if (!response.ok) throw new DatasetRequestError("Could not load refinement logs.", response.status);
  return logDocument.parse(await response.json()).refinement_logs;
}

// Review finding shown invalid: the API's sentence is not read here. A round's patch is kept as long
// as the round, so a failed download is one to try again, which is what the page says.
/** What the round's build changed, as a patch for `git apply`. Fetched, not linked, as `lib/download.ts` says why. */
export async function fetchRoundPatch(workflowId: string, roundId: string): Promise<Blob> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/rounds/${encodeURIComponent(roundId)}/patch`;
  const response = await fetch(`${API_BASE_URL}${path}`, { cache: "no-store" });
  if (!response.ok) throw new Error(`Download failed (${response.status}).`);
  return response.blob();
}

const evalArtifactWorldSchema = z.enum(["captured", "invented"]);
const evalArtifactPlanIdSchema = z.string().regex(/^[a-z0-9][a-z0-9_-]*$/);
const evalArtifactIdSchema = z.string().regex(ARTIFACT_ID_PATTERN);
const evalArtifactUuidSchema = z.guid();

const saveEvalPlanArtifactRequestSchema = z.strictObject({
  request_id: evalArtifactUuidSchema,
  expected_version: countSchema,
  // SaveEvalPlan declares the optional artifact, gym, and pack selectors as nullable strings.
  artifact_id: z.string().nullable().optional(),
  include_scaffold: z.boolean().optional(),
  gym_id: z.string().nullable().optional(),
  world: evalArtifactWorldSchema.nullable().optional(),
  state_pack_id: z.string().nullable().optional(),
});
const saveEddArtifactRequestSchema = z.strictObject({
  request_id: evalArtifactUuidSchema,
  artifact_id: z.string().nullable().optional(),
  include_scaffold: z.boolean().optional(),
  port_base: eddScaffoldPreviewInputSchema.shape.port_base,
});
const saveEvalBuildArtifactRequestSchema = z.strictObject({
  request_id: evalArtifactUuidSchema,
});
const deleteEvalArtifactRequestSchema = z.strictObject({
  request_id: evalArtifactUuidSchema,
  confirm: z.literal(true),
  expected_version: z.string().regex(artifactRevisionPattern),
});

const evalPlanSaveReceiptSchema = z.looseObject({
  section: z.literal("eval-plans"),
  id: z.string(),
  revision: z.string(),
});
const eddSaveReceiptSchema = z.looseObject({
  section: z.literal("edd"),
  id: z.string(),
  revision: z.string(),
});
const evalBuildSaveReceiptSchema = z.looseObject({
  section: z.literal("eval-builds"),
  id: z.string(),
  revision: z.string(),
});
const evalArtifactDeleteReceiptSchema = z.looseObject({
  section: artifactSectionSchema,
  id: z.string(),
  revision: z.string(),
  blobs_removed: countSchema.optional(),
  freed_bytes: countSchema.optional(),
});
const evalArtifactConflictSchema = z.object({
  detail: z.object({
    error: z.literal("newer_version"),
    summary: z.string(),
    version: countSchema,
  }),
});
const evalArtifactConflictSummarySchema = z.object({
  detail: evalArtifactConflictSchema.shape.detail.pick({ summary: true }),
});

export type EvalArtifactWorld = z.infer<typeof evalArtifactWorldSchema>;
export type SaveEvalPlanArtifactRequest = z.infer<typeof saveEvalPlanArtifactRequestSchema>;
export type SaveEddArtifactRequest = z.infer<typeof saveEddArtifactRequestSchema>;
export type SaveEvalBuildArtifactRequest = z.infer<typeof saveEvalBuildArtifactRequestSchema>;
export type DeleteEvalArtifactRequest = z.infer<typeof deleteEvalArtifactRequestSchema>;
export type EvalPlanSaveReceipt = z.infer<typeof evalPlanSaveReceiptSchema>;
export type EddSaveReceipt = z.infer<typeof eddSaveReceiptSchema>;
export type EvalBuildSaveReceipt = z.infer<typeof evalBuildSaveReceiptSchema>;
export type EvalArtifactDeleteReceipt = z.infer<typeof evalArtifactDeleteReceiptSchema>;
export type EvalArtifactConflict = z.infer<typeof evalArtifactConflictSchema>["detail"];

/** A stale-draft conflict (HTTP 409) exposing the newer draft version and summary. */
export class EvalArtifactConflictError extends DatasetRequestError {
  /** Keep generic DatasetRequestError status and message alongside the structured conflict. */
  constructor(readonly conflict: EvalArtifactConflict) {
    super(conflict.summary, 409);
    this.name = "EvalArtifactConflictError";
  }
}

const UNREADABLE_ARTIFACT_RECEIPT =
  "Could not read the saved receipt. Check the library and retry with the same request_id if needed.";

/** POST an artifact write, preserving cancellation and validating the receipt against its schema. */
async function postEvalArtifact<T>(
  path: string,
  body: object,
  receiptSchema: z.ZodType<T>,
  signal?: AbortSignal,
): Promise<T> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  const payload: unknown = await response.json().catch((error: unknown) => {
    if (error && typeof error === "object" && "name" in error && error.name === "AbortError") throw error;
    return null;
  });
  if (!response.ok) {
    if (response.status === 409) {
      const conflict = evalArtifactConflictSchema.safeParse(payload);
      if (conflict.success) throw new EvalArtifactConflictError(conflict.data.detail);
      const summary = evalArtifactConflictSummarySchema.safeParse(payload);
      if (summary.success) throw new DatasetRequestError(summary.data.detail.summary, response.status);
    }
    throw new DatasetRequestError(errorDetail(payload, response.status), response.status);
  }
  const receipt = receiptSchema.safeParse(payload);
  if (receipt.success) return receipt.data;
  throw new DatasetRequestError(UNREADABLE_ARTIFACT_RECEIPT, response.status);
}

/** Save a copy of the owner's selected eval plan draft version, preserving omitted vs null state_pack_id. */
export async function saveEvalPlanArtifact(
  planId: string,
  body: SaveEvalPlanArtifactRequest,
  signal?: AbortSignal,
): Promise<EvalPlanSaveReceipt> {
  const checkedPlanId = evalArtifactPlanIdSchema.parse(planId);
  const checkedBody = saveEvalPlanArtifactRequestSchema.parse(body);
  const path = `/refinement/eval-artifacts/eval-plans/${encodeURIComponent(checkedPlanId)}/save`;
  return postEvalArtifact(path, checkedBody, evalPlanSaveReceiptSchema, signal);
}

/** Save an EDD board and its optional scaffold to the owner's Eval library. */
export async function saveEddArtifact(
  boardId: string,
  body: SaveEddArtifactRequest,
  signal?: AbortSignal,
): Promise<EddSaveReceipt> {
  const checkedBoardId = assertEddBoardId(z.string().parse(boardId));
  const checkedBody = saveEddArtifactRequestSchema.parse(body);
  const path = `/refinement/eval-artifacts/edd/${encodeURIComponent(checkedBoardId)}/save`;
  return postEvalArtifact(path, checkedBody, eddSaveReceiptSchema, signal);
}

/** Save a copy of the owner's selected Eval library task by UUID. */
export async function saveEvalBuildArtifact(
  taskId: string,
  body: SaveEvalBuildArtifactRequest,
  signal?: AbortSignal,
): Promise<EvalBuildSaveReceipt> {
  const checkedTaskId = evalArtifactUuidSchema.parse(taskId);
  const checkedBody = saveEvalBuildArtifactRequestSchema.parse(body);
  const path = `/refinement/eval-artifacts/eval-builds/${encodeURIComponent(checkedTaskId)}/save`;
  return postEvalArtifact(path, checkedBody, evalBuildSaveReceiptSchema, signal);
}

/** Delete a saved eval artifact at the confirmed 64-hex revision. */
export async function deleteEvalArtifact(
  section: EvalArtifactSection,
  artifactId: string,
  body: DeleteEvalArtifactRequest,
  signal?: AbortSignal,
): Promise<EvalArtifactDeleteReceipt> {
  const checkedSection = artifactSectionSchema.parse(section);
  const checkedId = evalArtifactIdSchema.parse(artifactId);
  const checkedBody = deleteEvalArtifactRequestSchema.parse(body);
  // Encode both path parameters at the URL boundary. The inventory expands literal action
  // names, while section here is a parameter of one OpenAPI route.
  const path = `/refinement/eval-artifacts/${encodeURIComponent(checkedSection)}/${encodeURIComponent(checkedId)}/delete`;
  return postEvalArtifact(path, checkedBody, evalArtifactDeleteReceiptSchema, signal);
}
