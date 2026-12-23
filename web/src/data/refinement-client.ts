import { z } from "zod";

import { datasetJson } from "./dataset-client";

// The refinement service's records become front-end types here and nowhere else (ADR-0086).
// A field a page doesn't read is dropped, and a status it doesn't know stays as its word.
// Review note: a field is required here only where the service's record format requires it, and takes null where
// it does; version 1 has required them from the start, so a document missing one is broken and reads as unavailable.

const noteSchema = z.object({ summary: z.string() }).nullable();
const actionSchema = z.object({
  id: z.string(),
  enabled: z.boolean(),
  why_not: z.string().nullable(),
  input: z.array(z.object({ choices: z.array(z.string()).nullable() })),
});
const workflowSchema = z.object({
  id: z.string(),
  status: z.string(),
  problem: noteSchema,
  lanes_on: z.number(),
  runs: z.number(),
  hide_off: z.boolean().optional(),
});
const laneSchema = z.object({
  workflow: z.string(),
  name: z.string(),
  on: z.boolean(),
  grouping: z.string(),
  status: z.string(),
  runs: z.number(),
  open: z.number(),
  next_run: z.string().nullable(),
  actions: z.array(actionSchema),
});
/** How many of each graded event a run or a seat of its team has. */
const tallySchema = z.object({
  outcome: z.number(),
  round: z.number(),
  finding: z.number(),
  reopen: z.number(),
  regression: z.number(),
  mistake: z.number(),
  wrong: z.number(),
});
const seatSchema = tallySchema.extend({ seat: z.string(), models: z.array(z.string()), pr_rounds: z.number() });
const runSchema = z.object({
  workflow: z.string(),
  lane: z.string(),
  name: z.string(),
  importing_since: z.string().nullable(),
  waiting: noteSchema,
  round: z.string().nullable(),
  rounds: z.array(z.string()),
  finished: z.boolean(),
  trace_files: z.number(),
  refined_by: z.string().nullable(),
  refined_at: z.string().nullable(),
  outcomes: z.object({ counts: tallySchema, seats: z.array(seatSchema) }).nullable(),
  board: noteSchema,
});
const stageSchema = z.object({
  label: z.string(),
  status: z.string(),
  started_at: z.string().nullable(),
  ended_at: z.string().nullable(),
});
const roundSchema = z.object({
  id: z.string(),
  workflow: z.string().nullable(),
  lane: z.string().nullable(),
  status: z.string(),
  created_at: z.string().nullable(),
  retry_of: z.string().nullable(),
  agent: z.object({ cli: z.string(), model: z.string(), effort: z.string() }),
  stages: z.array(stageSchema),
  failure: noteSchema,
});
/** One document of the service. The list of workflows answers no runs and no rounds. */
const documentSchema = z.object({
  workflows: z.array(workflowSchema),
  lanes: z.array(laneSchema),
  runs: z.array(runSchema).optional(),
  rounds: z.array(roundSchema).optional(),
});

export type RefinementDocument = z.infer<typeof documentSchema>;

/** A button of a record, as the service offers it. */
export interface RefinementAction {
  readonly enabled: boolean;
  readonly whyNot: string | null;
  readonly choices: readonly string[];
}

export interface RefinementWorkflow {
  readonly status: string;
  readonly problem: string | null;
  readonly lanesOn: number;
  readonly runs: number;
  readonly hideOff: boolean;
}

export interface RefinementLane {
  readonly name: string;
  readonly on: boolean;
  readonly grouping: string;
  readonly status: string;
  readonly runs: number;
  readonly open: number;
  readonly nextRun: string | null;
  /** Null where the service offers none: to someone who may not act, say. */
  readonly switchAction: RefinementAction | null;
  readonly groupAction: RefinementAction | null;
}

export type RefinementOutcomes = NonNullable<z.infer<typeof runSchema>["outcomes"]>;

export interface RefinementRun {
  readonly lane: string;
  /** The run's folder, which is what the service knows it by; the app's run has a name of its own. */
  readonly folder: string;
  /** Since when its traces are being imported for a round; null otherwise. */
  readonly importingSince: string | null;
  readonly waiting: string | null;
  /** The newest round's id, and every round's. */
  readonly round: string | null;
  readonly rounds: readonly string[];
  readonly finished: boolean;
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

export interface RefinementRound {
  readonly id: string;
  readonly lane: string | null;
  readonly status: string;
  readonly createdAt: string | null;
  readonly retryOf: string | null;
  readonly agent: { readonly cli: string; readonly model: string; readonly effort: string };
  readonly stages: readonly RefinementStage[];
  readonly failure: string | null;
}

/** What the service holds of one workflow. */
export interface WorkflowRecords {
  /** Null until a run of it has ended or something was saved for it. */
  readonly workflow: RefinementWorkflow | null;
  readonly lanes: readonly RefinementLane[];
  /** Runs and rounds are null on records taken from the list, which answers neither. */
  readonly runs: readonly RefinementRun[] | null;
  readonly rounds: readonly RefinementRound[] | null;
}

/** Round statuses of the record format under which work is still going. */
const LIVE_ROUNDS: ReadonlySet<string> = new Set([
  "starting", "plan_queued", "planning", "build_queued", "building", "pr_opening",
]);

/** Round statuses of the record format under which nothing more happens. */
const OVER_ROUNDS: ReadonlySet<string> = new Set([
  "plan_failed", "plan_in_master", "build_failed", "pr_opened", "pr_failed", "built",
]);

/** Whether a round is known to be over; a status added later is not. */
export function isOver(status: string): boolean {
  return OVER_ROUNDS.has(status);
}

/** Whether a round is still being worked on. */
export function isWorking(status: string): boolean {
  return LIVE_ROUNDS.has(status);
}

/** The action of *record* named *id*; every other action is left out of the page. */
function actionOf(actions: z.infer<typeof actionSchema>[], id: string): RefinementAction | null {
  const found = actions.find((action) => action.id === id);
  if (!found) return null;
  return { enabled: found.enabled, whyNot: found.why_not, choices: found.input[0]?.choices ?? [] };
}

/** The records of *workflowId* among *documents*, one for each owner and each 200 workflows. */
export function recordsOf(documents: readonly RefinementDocument[], workflowId: string): WorkflowRecords {
  const workflow = documents.flatMap((each) => each.workflows).find((each) => each.id === workflowId);
  const lanes = documents.flatMap((each) => each.lanes).filter((lane) => lane.workflow === workflowId);
  const full = documents.every((each) => each.runs !== undefined && each.rounds !== undefined);
  return {
    workflow: workflow
      ? {
          status: workflow.status,
          problem: workflow.problem?.summary ?? null,
          lanesOn: workflow.lanes_on,
          runs: workflow.runs,
          hideOff: workflow.hide_off ?? false,
        }
      : null,
    lanes: lanes.map((lane) => ({
      name: lane.name,
      on: lane.on,
      grouping: lane.grouping,
      status: lane.status,
      runs: lane.runs,
      open: lane.open,
      nextRun: lane.next_run,
      switchAction: actionOf(lane.actions, "switch"),
      groupAction: actionOf(lane.actions, "group"),
    })),
    runs: full
      ? documents.flatMap((each) => each.runs ?? []).filter((run) => run.workflow === workflowId).map((run) => ({
          lane: run.lane,
          folder: run.name,
          importingSince: run.importing_since,
          waiting: run.waiting?.summary ?? null,
          round: run.round,
          rounds: run.rounds,
          finished: run.finished,
          refinedBy: run.refined_by,
          refinedAt: run.refined_at,
          traceFiles: run.trace_files,
          outcomes: run.outcomes,
          board: run.board?.summary ?? null,
        }))
      : null,
    rounds: full
      ? documents.flatMap((each) => each.rounds ?? []).filter((round) => round.workflow === workflowId).map((round) => ({
          id: round.id,
          lane: round.lane,
          status: round.status,
          createdAt: round.created_at,
          retryOf: round.retry_of,
          agent: round.agent,
          // The service lists a round's steps in their own order, so their `position` is not read.
          stages: round.stages.map((stage) => ({
            label: stage.label,
            status: stage.status,
            startedAt: stage.started_at,
            endedAt: stage.ended_at,
          })),
          failure: round.failure?.summary ?? null,
        }))
      : null,
  };
}

export const refinementKeys = {
  list: (userId: string) => ["refinement-list", userId] as const,
  workflow: (userId: string, workflowId: string) => ["refinement-workflow", userId, workflowId] as const,
};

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

/** Save one setting, of the workflow or of *lane*. The answer lists settings, so the caller reads the workflow again. */
export async function saveRefinementSetting(workflowId: string, name: string, value: string, lane?: string): Promise<void> {
  const path = `/refinement/workflows/${encodeURIComponent(workflowId)}/settings/${encodeURIComponent(name)}`;
  await datasetJson(path, undefined, false, "POST", lane === undefined ? { value } : { value, lane });
}
