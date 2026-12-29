/** Pure filter and grouping for leaderboard rows, the mirror of leaderboard_facets.py. */

export type Seat = {
  name: string; role?: string; labels?: Record<string, string>; cli?: string;
  model?: string; reasoning?: string; effective_reasoning?: string;
  harness_version?: string; drifted?: boolean;
};
export type CompetitorRow = {
  id: string; rank: number | null; competitor_kind: "all" | "single" | "team" | "unresolved";
  mean_score: number | null; step_scores?: Record<string, number>;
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
type Group = { key: string; rows: CompetitorRow[]; lineups: number };

/** Rank order, with an unranked row last. */
function byRank(a: CompetitorRow, b: CompetitorRow): number {
  return (a.rank ?? Infinity) - (b.rank ?? Infinity);
}

/** The step's own score when one is selected, else the row's mean. */
function scoreOf(row: CompetitorRow, step?: string): number | null {
  if (!step) return row.mean_score ?? null;
  return row.step_scores?.[step] ?? null;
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
export function filterCompetitors(rows: CompetitorRow[], filters: FacetFilters): CompetitorRow[] {
  const kind = filters.competitor_kind ?? "all";
  const bounded = filters.min_score !== undefined || filters.max_score !== undefined;
  return rows.filter((row) => {
    if (kind !== "all" && row.competitor_kind !== kind) return false;
    const present = !filters.step || filters.step in (row.step_scores ?? {});
    if (!present && (bounded || !filters.include_unscored)) return false;
    const score = present ? scoreOf(row, filters.step) : null;
    if (score == null) {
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

/** Two lineups agree when every seat agrees on name, role, model and cli. */
function same(left: Seat[], right: Seat[]): boolean {
  const keys = ["name", "role", "model", "cli"] as const;
  return left.length === right.length && left.every((seat, index) =>
    keys.every((key) => seat[key] === right[index][key]));
}

/** Model and role pairs in seat order. */
function shortLabel(seats: Seat[]): string {
  return seats.map((seat) => [text(seat.model), text(seat.role)].filter(Boolean).join(" "))
    .filter(Boolean).join(" + ");
}

/** The short label, plus the seat diff when another lineup shares it. */
export function buildTeamLabel(seats: Seat[], allLineups?: Seat[][]): string {
  const label = shortLabel(seats);
  const others = (allLineups ?? []).filter((lineup) => !same(lineup, seats) && shortLabel(lineup) === label);
  if (!others.length) return label;
  const diffs = seats.filter((seat) => !others.some((lineup) =>
    lineup.some((other) => other.name === seat.name && other.cli === seat.cli)))
    .map((seat) => [text(seat.name), text(seat.cli)].filter(Boolean).join(" "));
  return diffs.length ? `${label} [${diffs.join(", ")}]` : label;
}

/** The row's score bucket: unscored, or the score floored to one decimal. */
function scoreKey(row: CompetitorRow, step?: string): string {
  const score = scoreOf(row, step);
  return score == null ? "unscored" : bucket(score);
}

/** The score floored to one decimal, so both languages bucket .x5 the same way. */
function bucket(score: number): string {
  return (Math.floor(score * 10 + 1e-12) / 10).toFixed(1);
}

/** One bucket per distinct value, each lineup once, buckets in key order. */
export function groupCompetitors(rows: CompetitorRow[], groupBy: string, step?: string): Group[] {
  const buckets = new Map<string, CompetitorRow[]>();
  const lineups = rows.map((row) => row.team?.seats ?? []);
  for (const row of [...rows].sort(byRank)) {
    const keys = groupBy === "score_bucket" ? [scoreKey(row, step)]
      : groupBy === "lineup"
        ? [buildTeamLabel(row.team?.seats ?? [], lineups)].filter(Boolean)
        : bucketValues(row, groupBy);
    for (const key of keys) buckets.set(key, [...(buckets.get(key) ?? []), row]);
  }
  return [...buckets.keys()].sort((a, b) => (a === "unscored" ? 1 : b === "unscored" ? -1 : a < b ? -1 : 1))
    .map((key) => ({ key, rows: buckets.get(key) ?? [], lineups: buckets.get(key)?.length ?? 0 }));
}

/** The distinct bucket keys one row lands in for this grouping. */
function bucketValues(row: CompetitorRow, groupBy: string): string[] {
  const seen = new Set<string>();
  for (const seat of row.team?.seats ?? []) {
    const raw = groupBy.startsWith("label:") ? seat.labels?.[groupBy.slice(6)] : ({
      role: seat.role, model: seat.model, reasoning: seat.effective_reasoning, harness: seat.cli,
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
  const sorted = (values: Set<string>) => [...values].sort();
  return {
    roles: sorted(roles),
    labels: Object.fromEntries([...labels.keys()].sort().map((key) => [key, sorted(labels.get(key) ?? new Set())])),
    models: sorted(models), reasoning: sorted(reasoning), harnesses: sorted(harnesses),
    steps: sorted(steps),
    kinds: Object.fromEntries(Object.entries(kinds).sort()),
  };
}
