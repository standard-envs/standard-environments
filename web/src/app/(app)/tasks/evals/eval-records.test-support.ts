/** Made-up eval records in the refinement service's record format, for the eval pages' tests. */
export const AT = "2026-12-23T10:00:00Z";
export const EVAL = "eval-made-up-1";
export const TASK = "close_duplicates";

const CODES = ["evidence", "map", "plan", "create", "gates", "repair", "result"];

/** Why something stands where it does, or nothing. */
export function note(summary: string | null) {
  return summary === null ? null : { code: "made_up", summary };
}

/** One stage of an eval. */
export function stage(code: string, state = "pending", over: Record<string, unknown> = {}) {
  return { code, state, task: null, round: null, of: null, started_at: null, ended_at: null, ...over };
}

/** Every stage an eval will have: those of *states* as given, the rest waiting. */
export function stages(states: Record<string, string> = {}) {
  return CODES.map((code) => stage(code, states[code]));
}

/** The Cancel button's record. */
export function cancelAction(over: Record<string, unknown> = {}) {
  return { id: "cancel", label: "Cancel", enabled: true, why_not: null, input: [], ...over };
}

/** One eval, a team's that is running unless said otherwise. */
export function evalRecord(over: Record<string, unknown> = {}) {
  return {
    id: EVAL, status: "running", map_only: false, type: "mac", label: "Ticket triage",
    builder: { cli: "claude", model: "model-a", effort: "high" },
    created_at: AT, ended_at: null, cancel_requested_at: null,
    stages: stages({ evidence: "done", map: "done", plan: "done", create: "running" }),
    round: null, retry_of: null, from_map: null, failure: null, attempts: [], actions: [cancelAction()],
    ...over,
  };
}

/** One task of the eval. */
export function taskRecord(over: Record<string, unknown> = {}) {
  return {
    id: "3f1c2a9e-0000-5000-8000-000000000001", eval: EVAL, name: TASK, org: null, previous: null,
    push_blocked: null, status: "no_gate", reason: null, setup: null, decision: null, actions: [],
    ...over,
  };
}

/** One gate round of that task. */
export function gateRecord(number: number, status: string, summary: string | null = null, over: Record<string, unknown> = {}) {
  return {
    eval: EVAL, task: TASK, task_id: taskRecord().id, number, status, reason: note(summary), trials: [],
    checks: { lint: { status: "not_run", count: 0, rules: [] }, check: [], analyze: [], report: [] },
    advisories: [], refinement: null,
    ...over,
  };
}

/** One trial of a round: a control's or the team's, with its score in each dimension. */
export function trialRecord(agent: string, scores: Record<string, number> = {}, over: Record<string, unknown> = {}) {
  return {
    agent, status: "scored", steps: [], seats: [], model: null, seconds: null, cost: null, criteria: [],
    scores: Object.entries(scores).map(([dimension, value]) => ({ dimension, value })),
    ...over,
  };
}

/** One agent of a team's trial: its exit and whether it saved its run. */
export function seatRecord(seat: string, exit: number | string | null, trajectory = true) {
  return { seat, cli: "claude", model: "model-a", exit, trajectory };
}

/** One eval's document: the record, its tasks and their gate rounds. */
export function evalDocument(over: Record<string, unknown> = {}, tasks: unknown[] = [], gates: unknown[] = []) {
  return { format: 1, evals: [evalRecord(over)], tasks, gates };
}

/** The owner's read of a map-only eval's map, with these facts. */
export function mapDocument(facts: Record<string, unknown>[]) {
  return {
    format: 1,
    map: {
      eval: EVAL, events: 240, needs_git_history: false, open_questions: ["No evidence for hooks"], facts,
      files: { total: 22, cited: 18, uncovered: ["source/0/hooks/late.sh"], left_out: [{ path: "source/0/old.py", reason: "No member runs it." }] },
      members: [{ name: "lead", cli: "claude", model: "model-a" }],
      start: {
        repository: "example-org/notes", start_commit: "a1b2c3d", final_commit: null, compared_commit: "9f8e7d6",
        opening: { members: ["lead"], message: "Add the export button.", source: null },
      },
      gym: null,
    },
  };
}
