/** What a run page reads from a team run's records. */

/** The harness whose run is a team: no one model ran it, and each seat keeps its own steps. */
export const TEAM_HARNESS = "team-harness";

/** The tag of a version with no team whose own start.sh starts its agent. */
const PACKAGE_TAG = "start-sh";

/** Whether a version's own start.sh may be what launches it, so its setup has to be read. */
export function mayRunStartSh(tags?: readonly string[] | null) {
  return Boolean(tags?.includes(TEAM_HARNESS) || tags?.includes(PACKAGE_TAG));
}

/** A launcher can store seats under another name, and a regrade can keep the harness without seats. */
export function isTeamRun(agent?: string, trial?: { agent_name: string; team_members: readonly unknown[] }) {
  return agent === TEAM_HARNESS || trial?.agent_name === TEAM_HARNESS || Boolean(trial?.team_members.length);
}

/** A run's model as printed: *model*, else *fallback*, else nothing for a team. */
export function modelOrFallback(agent: string | null | undefined, model: string | null | undefined, fallback: string): string | null {
  return model ?? (agent === TEAM_HARNESS ? null : fallback);
}

/** A stored transcript of one of a team's agents, of the whole trial or of one of its steps (`is_seat_trace`). */
const SEAT_TRACE = /^(?:steps\/([^/]+)\/)?agent\/([^/]+)\/trajectory\.json$/;

/** The agent whose transcript a trial's trace *name* is, and its step in a trial with steps; else null. */
export function seatOfTrace(name: string): { readonly step: string; readonly seat: string } | null {
  const [, step = "", seat] = SEAT_TRACE.exec(name) ?? [];
  return seat === undefined ? null : { step, seat };
}

/** A team's transcripts among a trial's *rows*, step by step: names with no number at the end, as a lead's, come first. */
export function seatTraces<Row extends { readonly name: string }>(rows: readonly Row[]) {
  /** Text order in which agent2 comes before agent10. */
  const order = (a: string, b: string) => a.localeCompare(b, "en", { numeric: true });
  /** 1 for a name with a number at the end, else 0. */
  const numbered = (seat: string) => Number(/\d$/.test(seat));
  return rows.flatMap((row) => {
    const of = seatOfTrace(row.name);
    return of ? [{ row, ...of, label: of.step ? `${of.step} · ${of.seat}` : of.seat }] : [];
  }).sort((a, b) => order(a.step, b.step) || numbered(a.seat) - numbered(b.seat) || order(a.seat, b.seat));
}

/** How a team run ended, as its result payload records it. */
export interface RunEnding {
  /** How the team's run ended, as the harness recorded it. */
  readonly teamEnded: string | null;
  /** The recorded exception's message. */
  readonly message: string | null;
  /** Each failed seat's recorded error. */
  readonly seatErrors: Readonly<Record<string, string>>;
}

/** *value* as an object, else an empty one. */
function asRecord(value: unknown): Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

/** *value* as text that says something, else null. */
function asText(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value : null;
}

/** Read the owner-only result payload: the trial's own record, then each step's in order. */
export function readRunEnding(payload: unknown): RunEnding {
  const steps = asRecord(payload).step_results;
  let teamEnded: string | null = null;
  let message: string | null = null;
  const errors = new Map<string, Set<string>>();
  for (const record of [payload, ...(Array.isArray(steps) ? steps : [])]) {
    const team = asRecord(asRecord(asRecord(asRecord(record).agent_result).metadata).team);
    teamEnded = asText(team.ended) ?? teamEnded;
    message ??= asText(asRecord(asRecord(record).exception_info).exception_message);
    for (const [seat, kept] of Object.entries(asRecord(team.seats))) {
      const error = asText(asRecord(kept).error);
      if (error) errors.set(seat, (errors.get(seat) ?? new Set()).add(error));
    }
  }
  const seatErrors = Object.fromEntries([...errors].map(([seat, found]) => [seat, [...found].join(", ")]));
  return { teamEnded, message, seatErrors };
}
