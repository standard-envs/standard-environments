import { z } from "zod";
import { filterCompetitors, type CompetitorRow, type FacetFilters, type SeatPredicate } from "@/lib/leaderboard-facets";

const seat = z.object({
  name: z.string(), role: z.string().optional(), labels: z.record(z.string(), z.string()).optional(),
  cli: z.string().optional(), model: z.string().optional(), reasoning: z.string().optional(),
  effective_reasoning: z.string().optional(), harness_version: z.string().optional(), drifted: z.boolean().optional(),
});

export const competitorSchema = z.object({
  competitor_kind: z.enum(["single", "team", "unresolved"]).optional(),
  team: z.object({ label: z.string(), launcher: z.enum(["team", "package"]).optional(), seats: z.array(seat) }).optional(),
  step_scores: z.record(z.string(), z.number().nullable()).optional(),
});
export const workflowsSchema = z.object({
  modes: z.array(z.enum(["single", "team", "multi_step", "mixed"])), roles: z.array(z.string()),
  label_keys: z.array(z.string()), steps: z.array(z.string()), counts: z.record(z.string(), z.number()),
}).optional();

export type Workflows = z.infer<typeof workflowsSchema>;

let lastStart = 0;

/** Number a REST page request before awaiting it so a slow answer keeps its original order. */
export function startLeaderboardRead() {
  const restStart = ++lastStart;
  /** Carry this request's position with its cached workflow descriptor. */
  return function withStart<T extends { workflows?: Workflows }>(page: T) {
    return page.workflows ? { ...page, restStart } : page;
  };
}

/** Return the latest REST request number, including reads still in flight when Zero displays. */
export function latestLeaderboardStart() { return lastStart; }

/** Encode a predicate list as one JSON argument, preserving zero score bounds. */
export function appendFacetFilters(params: URLSearchParams, filters?: FacetFilters) {
  if (!filters) return;
  const { seat_filters, competitor_kind, step, min_score, max_score, include_unscored } = filters;
  if (seat_filters?.length) params.set("seat_filters", JSON.stringify(seat_filters));
  if (competitor_kind && competitor_kind !== "all") params.set("competitor_kind", competitor_kind);
  if (step) params.set("step", step);
  if (min_score !== undefined) params.set("min_score", String(min_score));
  if (max_score !== undefined) params.set("max_score", String(max_score));
  if (include_unscored) params.set("include_unscored", "true");
}

/** A replica without metadata can still serve an unfiltered request. */
export function hasFacetFilters(filters?: FacetFilters): filters is FacetFilters {
  return !!filters && !!(filters.seat_filters?.length || (filters.competitor_kind && filters.competitor_kind !== "all")
    || filters.step || filters.min_score !== undefined || filters.max_score !== undefined || filters.include_unscored);
}

/** Keep workflow filters pending until Zero replaces each older page or public round. */
export function workflowPending(documents: unknown[], filters?: FacetFilters): boolean {
  const needed = filters && ((filters.competitor_kind && filters.competitor_kind !== "all") || filters.seat_filters?.length
    || (filters.step && (filters.min_score !== undefined || filters.max_score !== undefined)));
  return !!needed && documents.some(value => !value || typeof value !== "object"
    || !("workflow_enriched" in value) || value.workflow_enriched !== true);
}

/** Require metadata for every candidate, including rows outside the requested slice. */
export function replicaCompetitors(values: unknown[]): CompetitorRow[] | undefined {
  const rows: CompetitorRow[] = [];
  for (const [index, value] of values.entries()) {
    const result = replicaSchema.safeParse(value);
    if (!result.success) return undefined;
    const { competitor_kind, team } = result.data;
    if (!competitor_kind || (competitor_kind === "team" && !team?.seats.length)) return undefined;
    rows.push({ ...result.data, competitor_kind, id: String(index), rank: result.data.rank ?? null });
  }
  return rows;
}

// Match the REST limit. On 2026-12-29 about 9 KB of filters produced 1,000 EXISTS clauses.
export const MAX_SEAT_FILTERS = 16;
// Match the REST limits. On 2026-12-29 one predicate could still carry unlimited label lists and choices.
const MAX_SEAT_FILTERS_BYTES = 4096;
const MAX_SEAT_LABEL_KEYS = 64;
const MAX_SEAT_CHOICES = 128;

/** Ignore empty lists and compare OR choices independently of their order. */
function choices(fields: Record<string, string[] | undefined>) {
  return Object.keys(fields).sort().flatMap((key) => {
    const values = fields[key];
    return values?.length ? [[key, [...new Set(values)].sort()] as const] : [];
  });
}

/** Match the text PostgreSQL accepts in arrays, label objects and step names. */
export function invalidFilterText(value: string) {
  return value.includes("\0") || /[\uD800-\uDFFF]/u.test(value);
}

/** Validate text and count distinct predicates, label lists and choices as REST does. */
export function normalizeSeatPredicates(predicates: SeatPredicate[], { dropEmpty = false } = {}) {
  const distinct = new Map<string, SeatPredicate>();
  let labelCount = 0, choiceCount = 0;
  for (const predicate of predicates) {
    const { labels, ...fields } = predicate;
    const values = choices(fields), keys = choices(labels ?? {});
    if (Object.keys(labels ?? {}).some(invalidFilterText) || [...values, ...keys].some(([, options]) => options.some(invalidFilterText))) return undefined;
    if (!values.length && !keys.length) {
      if (dropEmpty) continue;
      return undefined;
    }
    const identity = JSON.stringify([values, keys]);
    if (distinct.has(identity)) continue;
    distinct.set(identity, predicate);
    labelCount += keys.length;
    for (const [, options] of [...values, ...keys]) choiceCount += options.length;
    if (distinct.size > MAX_SEAT_FILTERS || labelCount > MAX_SEAT_LABEL_KEYS || choiceCount > MAX_SEAT_CHOICES) return undefined;
  }
  return [...distinct.values()];
}

/** Check the decoded JSON length against the seat-filter wire limit. */
export function fitsSeatFilterBytes(json: string) {
  return new TextEncoder().encode(json).length <= MAX_SEAT_FILTERS_BYTES;
}

/** Keep the stored sort and tie order. Defer invalid filters to REST. */
export function matchingIndices(rows: CompetitorRow[], filters: FacetFilters) {
  const { min_score: low, max_score: high, step, seat_filters = [] } = filters;
  if ((low !== undefined && !Number.isFinite(low)) || (high !== undefined && !Number.isFinite(high))
    || (low !== undefined && high !== undefined && low > high) || (step && invalidFilterText(step))) return undefined;
  if (seat_filters.length && !fitsSeatFilterBytes(JSON.stringify(seat_filters))) return undefined;
  const predicates = normalizeSeatPredicates(seat_filters);
  if (!predicates) return undefined;
  const normalized = { ...filters, seat_filters: predicates };
  return new Set(filterCompetitors(rows, normalized).map((row) => Number(row.id)));
}

const replicaSchema = competitorSchema.extend({
  rank: z.number().nullish(), mean_score: z.number().nullish(), score: z.number().nullish(), score_so_far: z.number().nullish(),
});
