/** Pure filter and grouping for leaderboard rows, the mirror of leaderboard_facets.py. */

import { byCodePoint } from "./by-code-point.ts";

export type Seat = {
  name: string; role?: string; labels?: Record<string, string>; cli?: string;
  model?: string; reasoning?: string; effective_reasoning?: string;
  harness_version?: string; drifted?: boolean;
};
export type CompetitorRow = {
  id: string; rank: number | null; competitor_kind: "all" | "single" | "team" | "unresolved";
  mean_score?: number | null; score?: number | null; score_so_far?: number | null;
  step_scores?: Record<string, number | null>;
  team?: { label?: string; launcher?: string; seats: Seat[] };
};
export type SeatPredicate = {
  seat?: string[]; role?: string[]; model?: string[]; reasoning?: string[];
  harness?: string[]; labels?: Record<string, string[]>;
};
export type FacetFilters = {
  seat_filters?: SeatPredicate[]; competitor_kind?: CompetitorRow["competitor_kind"];
  step?: string; min_score?: number; max_score?: number; include_unscored?: boolean;
};
type Group<T> = { key: string; rows: T[]; lineups: number };

export const LEADERBOARD_GROUP_FIELDS = [["lineup", "Lineup"], ["role", "Role"], ["seat", "Seat"], ["model", "Model"],
  ["reasoning", "Reasoning"], ["harness", "Harness"], ["score_bucket", "Score band"]] as const;

/** Rank order, with an unranked row last. */
function byRank(a: CompetitorRow, b: CompetitorRow): number {
  return (a.rank ?? Infinity) - (b.rank ?? Infinity);
}

/** Use the selected step score, otherwise the mean, round score or score so far. */
function scoreOf(row: CompetitorRow, step?: string): number | null {
  if (!step) return row.mean_score ?? row.score ?? row.score_so_far ?? null;
  const scores = row.step_scores;
  return scores && Object.hasOwn(scores, step) ? scores[step] ?? null : null;
}

/** Every field of one predicate holds for this one seat; a field's list is OR. */
function matches(seat: Seat, predicate: SeatPredicate): boolean {
  const value: Record<string, string | undefined> = {
    seat: seat.name, role: seat.role, model: seat.model,
    reasoning: seat.effective_reasoning, harness: seat.cli,
  };
  for (const field of ["seat", "role", "model", "reasoning", "harness"] as const) {
    const allowed = predicate[field];
    const held = value[field];
    if (allowed?.length && (held === undefined || !allowed.includes(held))) return false;
  }
  return Object.entries(predicate.labels ?? {}).every(([key, values]) => {
    const held = seat.labels?.[key];
    return !values.length || (held !== undefined && values.includes(held));
  });
}

/** Every predicate matches some seat; a seat may satisfy more than one. */
function predicatesHold(seats: Seat[], predicates: SeatPredicate[]): boolean {
  return predicates.every((predicate) => seats.some((seat) => matches(seat, predicate)));
}

/** Rows matching every facet, in their original rank order. */
export function filterCompetitors<T extends CompetitorRow>(rows: T[], filters: FacetFilters): T[] {
  const kind = filters.competitor_kind ?? "all";
  const bounded = filters.min_score !== undefined || filters.max_score !== undefined;
  return rows.filter((row) => {
    if (kind !== "all" && row.competitor_kind !== kind) return false;
    const score = scoreOf(row, filters.step);
    if (score === null) {
      if (bounded && !filters.include_unscored) return false;
    } else if ((filters.min_score !== undefined && score < filters.min_score)
      || (filters.max_score !== undefined && score > filters.max_score)) return false;
    const predicates = filters.seat_filters ?? [];
    return !predicates.length || predicatesHold(row.team?.seats ?? [], predicates);
  }).sort(byRank);
}

/** A non-empty string, or none: both languages drop blanks and other types. */
function text(value: unknown): string | undefined {
  return typeof value === "string" && value ? value : undefined;
}

type SeatTuple = [string, string, string, string, string, string];

/** Compare planned display fields independently of punctuation in their values. */
function seatTuple(seat: Seat): SeatTuple {
  return [text(seat.name) ?? "", text(seat.cli) ?? "", text(seat.model) ?? "",
    text(seat.role) ?? "", text(seat.reasoning) ?? "", text(seat.harness_version) ?? ""];
}

/** Identify an unlabeled lineup by its launcher and configured seats, regardless of seat order. */
export function rosterIdentity(team: NonNullable<CompetitorRow["team"]>): string {
  const seats = team.seats.map((seat) => JSON.stringify(seatTuple(seat))).sort(byCodePoint);
  return JSON.stringify([text(team.launcher) ?? "", seats]);
}

/** Join the model and role for the compact label. */
function pair(seat: SeatTuple): string {
  return seat.slice(2, 4).filter(Boolean).join("/");
}

/** Describe a changed seat with its runtime when its name and CLI are known. */
function seatDiff(seat: SeatTuple): string {
  const [name, cli, model, role, effort, version] = seat;
  if (!name || !cli) return "";
  const detail = model.includes("/") || role.includes("/") ? `model=${model} role=${role}` : pair(seat);
  return [name, cli, detail, effort, version].filter(Boolean).join(" ");
}

/** Append in input order without copying earlier entries. */
function append<T>(groups: Map<string, T[]>, key: string, value: T) {
  const group = groups.get(key);
  if (group) group.push(value);
  else groups.set(key, [value]);
}

/** Index short labels, then compare each roster to the shortest in its group. */
function lineupLabels(teams: CompetitorRow["team"][]): string[] {
  const byShort = new Map<string, number[]>();
  const rosters = teams.map((team, index) => {
    const seats = (team?.seats ?? []).map(seatTuple);
    if (seats.length) {
      const short = seats.map(pair).filter(Boolean).join(" + ") || seats.map(([name, cli]) => name || cli).join(" + ");
      append(byShort, short, index);
    }
    return { launcher: text(team?.launcher) ?? "", seats };
  });
  const labels: string[] = Array(teams.length).fill("");
  const byLabel = new Map<string, number[]>();
  for (const [short, indices] of byShort) {
    const first = indices.reduce((a, b) => rosters[a].seats.length <= rosters[b].seats.length ? a : b);
    const reference = rosters[first];
    const showLauncher = indices.some((i) => rosters[i].launcher !== reference.launcher);
    const varying = new Set<number>();
    for (const i of indices) {
      rosters[i].seats.forEach((seat, j) => {
        const other = reference.seats[j];
        if (!other || seat.some((value, k) => value !== other[k])) varying.add(j);
      });
    }
    for (const i of indices) {
      const { launcher, seats } = rosters[i];
      const diffs = showLauncher && launcher ? [launcher] : [];
      seats.forEach((seat, j) => {
        const diff = varying.has(j) && seatDiff(seat);
        if (diff) diffs.push(diff);
      });
      const label = diffs.length ? `${short} [${diffs.join(", ")}]` : short;
      labels[i] = label;
      append(byLabel, label, i);
    }
  }

  // A literal label can match another roster's generated suffix.
  for (const [label, indices] of byLabel) {
    if (indices.length < 2) continue;
    const ties = new Map<string, number[]>();
    for (const i of indices) {
      const { launcher, seats } = rosters[i];
      append(ties, JSON.stringify([launcher, seats]), i);
    }
    if (ties.size > 1) {
      let number = 0;
      for (const key of [...ties.keys()].sort(byCodePoint)) {
        number++;
        while (byLabel.has(`${label} #${number}`)) number++;
        for (const i of ties.get(key)!) labels[i] = `${label} #${number}`;
      }
    }
  }
  return labels;
}

/** The short label, plus the seat diff when another lineup shares it. */
export function buildTeamLabel(seats: Seat[], allLineups: Seat[][] = []): string {
  return lineupLabels([seats, ...allLineups].map((seats) => ({ seats })))[0];
}

/** The row's score bucket: unscored, or the score floored to one decimal. */
function scoreKey(row: CompetitorRow, step?: string): string {
  const score = scoreOf(row, step);
  return score === null ? "unscored" : bucket(score);
}

/** Floor to a tenth even if multiplication rounded up to the next integer. */
function bucket(score: number): string {
  let tenths = Math.floor(score * 10);
  if (tenths / 10 > score) tenths--;
  return (tenths / 10).toFixed(1);
}

/** One bucket per distinct value, using stored lineup labels when requested. */
export function groupCompetitors<T extends CompetitorRow>(rows: T[], groupBy: string, step?: string, useStoredLabels = false): Group<T>[] {
  const buckets = new Map<string, T[]>();
  const ranked = [...rows].sort(byRank);
  const labels = groupBy === "lineup" ? lineupLabels(ranked.map((row) => row.team)) : [];
  for (const [index, row] of ranked.entries()) {
    const keys = groupBy === "score_bucket" ? [scoreKey(row, step)]
      : groupBy === "lineup"
        ? [(useStoredLabels && row.team?.label) || labels[index]].filter(Boolean)
        : bucketValues(row, groupBy);
    for (const key of keys) append(buckets, key, row);
  }
  return [...buckets.keys()].sort((a, b) => (a === "unscored" ? 1 : b === "unscored" ? -1 : byCodePoint(a, b)))
    .map((key) => ({ key, rows: buckets.get(key) ?? [], lineups: buckets.get(key)?.length ?? 0 }));
}

/** The distinct bucket keys one row lands in for this grouping. */
function bucketValues(row: CompetitorRow, groupBy: string): string[] {
  const seen = new Set<string>();
  for (const seat of row.team?.seats ?? []) {
    const raw = groupBy.startsWith("label:") ? seat.labels?.[groupBy.slice(6)] : ({
      seat: seat.name, role: seat.role, model: seat.model, reasoning: seat.effective_reasoning, harness: seat.cli,
    } as Record<string, string | undefined>)[groupBy];
    const value = text(raw);
    if (value) seen.add(value);
  }
  return [...seen];
}

/** Every role, label, model, reasoning, harness and step the rows carry. */
export function extractWorkflowFacets(rows: CompetitorRow[]) {
  const roles = new Set<string>(), models = new Set<string>(), reasoning = new Set<string>();
  const harnesses = new Set<string>(), steps = new Set<string>();
  const labels = new Map<string, Set<string>>();
  const kinds: Record<string, number> = {};
  for (const row of rows) {
    const kind = row.competitor_kind || "unresolved";
    kinds[kind] = (kinds[kind] ?? 0) + 1;
    Object.keys(row.step_scores ?? {}).forEach((step) => steps.add(step));
    for (const seat of row.team?.seats ?? []) {
      const role = text(seat.role), model = text(seat.model);
      const level = text(seat.effective_reasoning), cli = text(seat.cli);
      if (role) roles.add(role);
      if (model) models.add(model);
      if (level) reasoning.add(level);
      if (cli) harnesses.add(cli);
      for (const [key, value] of Object.entries(seat.labels ?? {})) {
        const held = text(value);
        if (held) labels.set(key, (labels.get(key) ?? new Set()).add(held));
      }
    }
  }
  const sorted = (values: Set<string>) => [...values].sort(byCodePoint);
  return {
    roles: sorted(roles),
    labels: Object.fromEntries([...labels.keys()].sort(byCodePoint).map((key) => [key, sorted(labels.get(key) ?? new Set())])),
    models: sorted(models), reasoning: sorted(reasoning), harnesses: sorted(harnesses),
    steps: sorted(steps),
    kinds: Object.fromEntries(Object.entries(kinds).sort(([a], [b]) => byCodePoint(a, b))),
  };
}
