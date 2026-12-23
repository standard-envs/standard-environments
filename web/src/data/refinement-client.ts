import { z } from "zod";

import { datasetJson } from "./dataset-client";

// The refinement service's records become front-end types here and nowhere else (ADR-0086).
// A field a page doesn't read is dropped, and a status it doesn't know stays as its word.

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
const runSchema = z.object({
  workflow: z.string(),
  lane: z.string(),
  name: z.string(),
  importing_since: z.string().nullable(),
  waiting: noteSchema,
  round: z.string().nullable(),
});
const roundSchema = z.object({ id: z.string(), workflow: z.string().nullable(), lane: z.string().nullable(), status: z.string() });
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

export interface RefinementRun {
  readonly lane: string;
  readonly name: string;
  readonly importing: boolean;
  readonly waiting: string | null;
  readonly round: string | null;
}

export interface RefinementRound {
  readonly id: string;
  readonly lane: string | null;
  readonly status: string;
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
          name: run.name,
          importing: run.importing_since !== null,
          waiting: run.waiting?.summary ?? null,
          round: run.round,
        }))
      : null,
    rounds: full
      ? documents.flatMap((each) => each.rounds ?? []).filter((round) => round.workflow === workflowId)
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
