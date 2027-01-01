import {
  EMPTY_SEARCH_FILTER_STATE,
  type SearchFacetLabels,
  type SearchFilterState,
} from "@/components/search/types";
import { BENCHMARK_TASK_SEARCH_PATH } from "@/lib/benchmark-views";

import { trimSearchSeparators } from "./dataset-facets-zero";
import { BUNDLED_TAXONOMY_REGISTRY } from "./taxonomy-registry";
import { normalizeZeroSearchWords } from "./zero-search-codec";

/** Shared URL state for Benchmark and Task Search v2 pages. */
export interface RankedUrlState {
  readonly q: string;
  readonly filters: SearchFilterState;
  readonly datasetId: string | null;
}

/** Partial patch applied to the current ranked search URL state. */
export interface RankedUrlPatch {
  readonly q?: string;
  readonly filters?: Partial<SearchFilterState>;
  readonly datasetId?: string | null;
}

const MANAGED_PARAMS = [
  "q",
  "app_slug",
  "mcp",
  "domain",
  "capability",
  "category",
  "difficulty",
  "empirical_difficulty",
  "min_runtime_sec",
  "max_runtime_sec",
  "dataset_id",
  "search_tasks",
] as const;

const DIFFICULTY_LABELS: Readonly<Record<string, string>> = {
  easy: "Easy",
  medium: "Medium",
  hard: "Hard",
};

/** Trim, drop blanks, and deduplicate values while keeping first-seen order. */
function uniqueValues(values: readonly string[] | undefined): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of values ?? []) {
    const trimmed = raw.trim();
    if (!trimmed || seen.has(trimmed)) continue;
    seen.add(trimmed);
    out.push(trimmed);
  }
  return out;
}

/** Parse one non-negative finite runtime bound from a query string or number. */
function parseRuntimeBound(raw: string | number | null | undefined): number | null {
  if (raw === null || raw === undefined) return null;
  if (typeof raw === "number") return Number.isFinite(raw) && raw >= 0 ? raw : null;
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const parsed = Number(trimmed);
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : null;
}

/** Drop inverted runtime bounds where the minimum exceeds the maximum. */
function normalizeBounds(
  minRaw: string | number | null | undefined,
  maxRaw: string | number | null | undefined,
): { readonly minRuntimeSec: number | null; readonly maxRuntimeSec: number | null } {
  const minRuntimeSec = parseRuntimeBound(minRaw);
  const maxRuntimeSec = parseRuntimeBound(maxRaw);
  if (minRuntimeSec !== null && maxRuntimeSec !== null && minRuntimeSec > maxRuntimeSec) {
    return { minRuntimeSec: null, maxRuntimeSec: null };
  }
  return { minRuntimeSec, maxRuntimeSec };
}

/** Parse Search v2 query parameters into normalized URL state. */
export function parseSearchV2Url(params: URLSearchParams): RankedUrlState {
  const bounds = normalizeBounds(params.get("min_runtime_sec"), params.get("max_runtime_sec"));
  const datasetId = params.get("dataset_id")?.trim() || null;
  return {
    q: trimSearchSeparators(params.get("q") ?? ""),
    datasetId,
    filters: {
      appSlug: uniqueValues(params.getAll("app_slug")),
      mcp: uniqueValues(params.getAll("mcp")),
      domain: uniqueValues(params.getAll("domain")),
      capability: uniqueValues([...params.getAll("capability"), ...params.getAll("category")]),
      difficulty: uniqueValues(params.getAll("difficulty")),
      empiricalDifficulty: uniqueValues(params.getAll("empirical_difficulty")),
      ...bounds,
    },
  };
}

/** Apply a patch to Search v2 query parameters while preserving unrelated params. */
export function writeSearchV2Url(url: URL, patch: RankedUrlPatch, clear = false): URL {
  const next = new URL(url.href);
  const base = clear
    ? { q: "", filters: EMPTY_SEARCH_FILTER_STATE, datasetId: null }
    : parseSearchV2Url(next.searchParams);
  for (const key of MANAGED_PARAMS) next.searchParams.delete(key);

  const q = trimSearchSeparators(patch.q !== undefined ? patch.q : base.q);
  const mergedFilters = { ...base.filters, ...patch.filters };
  const bounds = normalizeBounds(mergedFilters.minRuntimeSec, mergedFilters.maxRuntimeSec);
  const datasetId = patch.datasetId !== undefined ? (patch.datasetId?.trim() || null) : base.datasetId;

  if (q) next.searchParams.set("q", q);
  const axes = [
    ["app_slug", uniqueValues(mergedFilters.appSlug)],
    ["mcp", uniqueValues(mergedFilters.mcp)],
    ["domain", uniqueValues(mergedFilters.domain)],
    ["capability", uniqueValues(mergedFilters.capability)],
    ["difficulty", uniqueValues(mergedFilters.difficulty)],
    ["empirical_difficulty", uniqueValues(mergedFilters.empiricalDifficulty)],
  ] as const;
  for (const [key, values] of axes) {
    for (const value of values) next.searchParams.append(key, value);
  }
  if (bounds.minRuntimeSec !== null) next.searchParams.set("min_runtime_sec", String(bounds.minRuntimeSec));
  if (bounds.maxRuntimeSec !== null) next.searchParams.set("max_runtime_sec", String(bounds.maxRuntimeSec));
  if (datasetId) next.searchParams.set("dataset_id", datasetId);
  return next;
}

/** True when any Search v2-only axis (App, Named MCP, difficulty, or runtime) is active. */
export function hasAdvancedSearchV2Filters(filters: SearchFilterState): boolean {
  return (
    filters.appSlug.length > 0 ||
    filters.mcp.length > 0 ||
    filters.difficulty.length > 0 ||
    filters.empiricalDifficulty.length > 0 ||
    filters.minRuntimeSec !== null ||
    filters.maxRuntimeSec !== null
  );
}

/** True when any taxonomy or advanced Search v2 filter is active. */
export function hasAnySearchV2Filter(filters: SearchFilterState): boolean {
  return (
    filters.domain.length > 0 ||
    filters.capability.length > 0 ||
    hasAdvancedSearchV2Filters(filters)
  );
}

/** Select ranked Zero reads for keywords, advanced filters or multi-select taxonomy. */
export function shouldUseRankedBenchmarkSearch(state: RankedUrlState): boolean {
  if (normalizeZeroSearchWords(state.q).length > 0) return true;
  if (hasAdvancedSearchV2Filters(state.filters)) return true;
  return state.filters.domain.length > 1 || state.filters.capability.length > 1;
}

/** Build a key-to-label map for one axis of the bundled taxonomy registry. */
function axisLabels(axis: "domain" | "capability"): Readonly<Record<string, string>> {
  const entry = BUNDLED_TAXONOMY_REGISTRY.axes.find(
    /** Match the requested taxonomy axis. */ (item) => item.axis === axis,
  );
  return Object.fromEntries((entry?.terms ?? []).map(/** Map term key to label. */ (term) => [term.key, term.label]));
}

const CACHED_FACET_LABELS: SearchFacetLabels = {
  domains: axisLabels("domain"),
  capabilities: axisLabels("capability"),
  difficulty: DIFFICULTY_LABELS,
  empirical_difficulty: DIFFICULTY_LABELS,
};

/** Build shared taxonomy and difficulty display labels for Search v2 facet pickers. */
export function taxonomyFacetLabels(): SearchFacetLabels {
  return CACHED_FACET_LABELS;
}

/** Offer known values before the first ranked response, without inventing counts. */
export const SEARCH_FACET_SEEDS = Object.fromEntries(
  Object.entries(taxonomyFacetLabels()).map(/** Use the registry keys for each labeled axis. */ ([axis, labels]) => [axis, Object.keys(labels)]),
);

/** Carry the current filters and unrelated workspace parameters into a task drill-down. */
export function buildTaskSearchHref(state: RankedUrlState, datasetId?: string, search = ""): string {
  const base = new URL(BENCHMARK_TASK_SEARCH_PATH, "http://localhost");
  base.search = search;
  const url = writeSearchV2Url(base, { ...state, datasetId: datasetId ?? null });
  return url.pathname + url.search;
}
