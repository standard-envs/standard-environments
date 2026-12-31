/** Match evidence from the ranked API or the Zero reader. */
export type SearchMatchReasonKind =
  | "name"
  | "benchmark"
  | "exact"
  | "prefix"
  | "coverage"
  | "direct"
  | "member"
  | "task"
  | "filter";

/** Strongest match evidence and contributing Search v2 field names. */
export interface SearchMatchReason {
  readonly kind: SearchMatchReasonKind;
  readonly fields?: readonly string[];
}

/** Observed run duration spread returned by Search v2 (`RunTimes`). */
export interface SearchRunTimes {
  readonly runs?: number;
  readonly median_seconds?: number | null;
  readonly p90_seconds?: number | null;
  readonly timing?: string | null;
  readonly lineage?: string | null;
}

/** Allowed provenance labels for persisted empirical search metrics. */
export type EmpiricalMetricSource =
  | "internal_ge"
  | "public_leaderboard"
  | "blended";

/** Audience-scoped empirical scores and runtime for a task or benchmark hit. */
export interface EmpiricalMetricSummary {
  readonly source: EmpiricalMetricSource;
  readonly model_count: number;
  readonly strongest_score?: number | null;
  readonly weakest_score?: number | null;
  readonly mean_score?: number | null;
  readonly difficulty_band?: string | null;
  readonly typical_runtime_sec?: number | null;
  readonly scored_task_count?: number;
  readonly total_task_count?: number;
}

/** Selectable facet axis keys matching `SearchV2Page.facets`. */
export type SearchFacetAxis =
  | "apps"
  | "mcps"
  | "domains"
  | "capabilities"
  | "difficulty"
  | "empirical_difficulty";

/** Controlled filter state matching `RankedSearchQuery` plus empirical difficulty. */
export interface SearchFilterState {
  readonly appSlug: readonly string[];
  readonly mcp: readonly string[];
  readonly domain: readonly string[];
  readonly capability: readonly string[];
  readonly difficulty: readonly string[];
  readonly empiricalDifficulty: readonly string[];
  readonly minRuntimeSec: number | null;
  readonly maxRuntimeSec: number | null;
}

/** Default empty Search v2 filter state. */
export const EMPTY_SEARCH_FILTER_STATE: SearchFilterState = {
  appSlug: [],
  mcp: [],
  domain: [],
  capability: [],
  difficulty: [],
  empiricalDifficulty: [],
  minRuntimeSec: null,
  maxRuntimeSec: null,
};

/** Pre-pagination facet counts returned directly in `SearchV2Page.facets`. */
export type SearchFacetCounts = Partial<
  Record<SearchFacetAxis, Readonly<Record<string, number>>>
> & {
  readonly runtime?: Readonly<Record<string, number>>;
};

/** Optional display label overrides keyed by facet axis and raw option value. */
export type SearchFacetLabels = Partial<
  Record<SearchFacetAxis, Readonly<Record<string, string>>>
>;

/** Granular task hit shape accepting `TaskHit` directly plus optional display fields. */
export interface TaskSearchHitView {
  readonly task_id: string;
  readonly digest: string;
  readonly score: number;
  readonly reason: SearchMatchReason;
  readonly runtime: SearchRunTimes | null;
  readonly empirical_metrics?: EmpiricalMetricSummary | null;
  readonly title?: string | null;
  readonly name?: string;
  readonly benchmark_id?: string | null;
  readonly benchmark_name?: string | null;
  readonly apps?: readonly string[];
  readonly mcps?: readonly string[];
  readonly declared_difficulty?: string | null;
}
