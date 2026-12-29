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

const byRank = (a: CompetitorRow, b: CompetitorRow) => (a.rank ?? Infinity) - (b.rank ?? Infinity);

/** The step's own score when one is selected, else the row's mean. */
function scoreOf(row: CompetitorRow, step?: string): number | null {
  if (!step) return row.mean_score;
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
    if (allowed?.length && !allowed.includes(value[field] ?? "")) return false;
  }
  return Object.entries(predicate.labels ?? {}).every(([key, values]) =>
    !values.length || values.includes(seat.labels?.[key] ?? ""));
}

/** Each predicate takes a different seat; predicates are AND across seats. */
function assignable(seats: Seat[], predicates: SeatPredicate[]): boolean {
  const used = new Set<number>();
  const search = (index: number): boolean => {
    if (index === predicates.length) return true;
    return seats.some((seat, number) => {
      if (used.has(number) || !matches(seat, predicates[index])) return false;
      used.add(number);
      if (search(index + 1)) return true;
      used.delete(number);
      return false;
    });
  };
  return search(0);
}

/** Rows matching every facet, in their original rank order. */
export function filterCompetitors(rows: CompetitorRow[], filters: FacetFilters): CompetitorRow[] {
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
    return !predicates.length || assignable(row.team?.seats ?? [], predicates);
  }).sort(byRank);
}

/** Role and model pairs in seat order, the lineup's short name. */
export function buildTeamLabel(seats: Seat[]): string {
  return seats.map((seat) => [seat.model, seat.role].filter(Boolean).join(" ")).filter(Boolean).join(" + ");
}

/** One bucket per distinct value, each lineup once, buckets in key order. */
export function groupCompetitors(rows: CompetitorRow[], groupBy: string, step?: string): Group[] {
  const buckets = new Map<string, CompetitorRow[]>();
  for (const row of [...rows].sort(byRank)) {
    const keys = groupBy === "score_bucket"
      ? [(() => { const score = scoreOf(row, step); return score === null ? "unscored" : score.toFixed(1); })()]
      : bucketValues(row, groupBy);
    for (const key of keys) buckets.set(key, [...(buckets.get(key) ?? []), row]);
  }
  return [...buckets.keys()].sort((a, b) => (a === "unscored" ? 1 : b === "unscored" ? -1 : a < b ? -1 : 1))
    .map((key) => ({ key, rows: buckets.get(key) ?? [], lineups: buckets.get(key)?.length ?? 0 }));
}

/** The distinct bucket keys one row lands in for this grouping. */
function bucketValues(row: CompetitorRow, groupBy: string): string[] {
  if (groupBy === "lineup") {
    const label = buildTeamLabel(row.team?.seats ?? []);
    return label ? [label] : [];
  }
  const seen = new Set<string>();
  for (const seat of row.team?.seats ?? []) {
    const value = groupBy.startsWith("label:") ? seat.labels?.[groupBy.slice(6)] : ({
      role: seat.role, model: seat.model, reasoning: seat.effective_reasoning, harness: seat.cli,
    } as Record<string, string | undefined>)[groupBy];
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
    kinds[row.competitor_kind] = (kinds[row.competitor_kind] ?? 0) + 1;
    Object.keys(row.step_scores ?? {}).forEach((step) => steps.add(step));
    for (const seat of row.team?.seats ?? []) {
      if (seat.role) roles.add(seat.role);
      if (seat.model) models.add(seat.model);
      if (seat.effective_reasoning) reasoning.add(seat.effective_reasoning);
      if (seat.cli) harnesses.add(seat.cli);
      for (const [key, value] of Object.entries(seat.labels ?? {})) {
        labels.set(key, (labels.get(key) ?? new Set()).add(value));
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
