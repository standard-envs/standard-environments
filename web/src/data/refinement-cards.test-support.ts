/** A workflow ID shared by the app scope and hosted card fixtures. */
export function workflowId(n: number): string {
  return `00000000-0000-0000-0000-${String(100 + n).padStart(12, "0")}`;
}

/** One hosted round record as stored in a signed document. */
function round(workflow: string, id: string, day: number, failed = false) {
  return {
    id, kind: "lane", workflow, lane: "web", run: "monday",
    created_at: `2026-12-0${day}T00:00:00+00:00`, status: failed ? "plan_failed" : "plan_ready",
    grouped: false, retry_of: null, group: null, sources: [],
    agent: { cli: "claude", model: "", effort: "", own_login: false },
    stages: [
      { label: "plan", position: 1, status: failed ? "failed" : "done", started_at: null, ended_at: null },
      { label: "build", position: 2, status: "waiting", started_at: null, ended_at: null },
      { label: "pull_request", position: 3, status: "waiting", started_at: null, ended_at: null },
    ],
    failure: null, actions: [],
  };
}

/** One card's source rows. A newer failed plan is ordered after the selected round. */
export function saved(n: number, failed = false) {
  const workflow = workflowId(n);
  const selected = round(workflow, `run-${n}-1`, n);
  const rounds = failed ? [selected, round(workflow, `run-${n}-2`, n + 2, true)] : [selected];
  const card: {
    workflow: string; work_run: string | null; tree: string; created_at: string | null;
    latest: string; rounds: string[]; form_saved_at?: string; agent_session?: { id: string; cli: string };
  } = {
    workflow, work_run: `work-${n}`, tree: `session-${n}`, created_at: selected.created_at,
    latest: selected.id, rounds: rounds.map((row) => row.id),
  };
  return {
    card,
    text: { round: selected.id, title: `Saved card ${n}`, goal: `Goal ${n}` },
    rounds,
  };
}

/** Batch envelope forwarded by GET /refinement/refinements. */
export function documentOf(...rows: ReturnType<typeof saved>[]) {
  return {
    format: 1,
    cards: rows.map((row) => row.card),
    card_texts: rows.map((row) => row.text),
    rounds: rows.flatMap((row) => row.rounds),
    refinements: [], refinement_texts: [],
  };
}
