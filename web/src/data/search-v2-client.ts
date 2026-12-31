import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

import { detailMessage } from "./request-detail";

/** The open live invalidation subject for ranked search. */
export const SEARCH_V2_LIVE_SUBJECT = "search_v2";

/** Filters shared by Benchmark and Task Search. */
export interface RankedSearchQuery {
  q?: string;
  appSlug?: readonly string[];
  mcp?: readonly string[];
  domain?: readonly string[];
  capability?: readonly string[];
  difficulty?: readonly string[];
  empiricalDifficulty?: readonly string[];
  minRuntimeSec?: number | null;
  maxRuntimeSec?: number | null;
  limit?: number;
  cursor?: string | null;
}

/** Signed-in benchmark callers can hydrate display metrics through Zero. */
export interface RankedBenchmarkSearchQuery extends RankedSearchQuery {
  omitDisplayMetrics?: boolean;
}

/** Task Search can be limited to a benchmark's pinned versions. */
export interface RankedTaskSearchQuery extends RankedSearchQuery {
  datasetId?: string | null;
}

/** Cancellation for a single ranked search request. */
export interface RankedSearchOptions {
  signal?: AbortSignal;
}

const matchReasonSchema = z.object({
  kind: z.enum(["exact", "prefix", "coverage", "direct", "member", "task", "filter"]),
  fields: z.array(z.string()).optional(),
});

const runTimesSchema = z.object({
  runs: z.number().int().optional(),
  median_seconds: z.number().nullish(),
  p90_seconds: z.number().nullish(),
  lineage: z.string().nullish(),
  timing: z.string().nullish(),
});

const bindingSchema = z.object({
  manifest_digest: z.string(),
  content_generation: z.number().int(),
  access_generation: z.number().int(),
});

const revisionSchema = z.object({
  binding: bindingSchema,
  rebuild_reason: z.enum([
    "schema_version_changed",
    "normalizer_version_changed",
    "taxonomy_version_changed",
    "content_generation_advanced",
  ]).nullable(),
});

const empiricalMetricsSchema = z.object({
  source: z.enum(["internal_ge", "public_leaderboard", "blended"]),
  model_count: z.number().int(),
  strongest_score: z.number().nullish(),
  weakest_score: z.number().nullish(),
  mean_score: z.number().nullish(),
  difficulty_band: z.string().nullish(),
  typical_runtime_sec: z.number().nullish(),
});

const benchmarkHitSchema = z.object({
  dataset_id: z.guid(),
  matching_task_count: z.number().int(),
  visible_member_count: z.number().int(),
  reason: matchReasonSchema,
  empirical_metrics: empiricalMetricsSchema.extend({
    scored_task_count: z.number().int().optional(),
    total_task_count: z.number().int().optional(),
  }).nullish(),
});

const taskHitSchema = z.object({
  task_id: z.guid(),
  digest: z.string(),
  score: z.number(),
  reason: matchReasonSchema,
  runtime: runTimesSchema.nullable(),
  empirical_metrics: empiricalMetricsSchema.nullish(),
  name: z.string().optional(),
  title: z.string().nullish(),
  apps: z.array(z.string()).optional(),
  mcps: z.array(z.string()).optional(),
  declared_difficulty: z.string().nullish(),
  benchmark_id: z.guid().nullish(),
  benchmark_name: z.string().nullish(),
});

/** Share the ranked page envelope across both hit types. */
function rankedPageSchema<Hit>(hit: z.ZodType<Hit>) {
  return z.object({
    items: z.array(hit),
    total: z.number().int(),
    facets: z.record(z.string(), z.record(z.string(), z.number().int())),
    revision: revisionSchema,
    next_cursor: z.string().nullable(),
  });
}

const benchmarkPageSchema = rankedPageSchema(benchmarkHitSchema);
const taskPageSchema = rankedPageSchema(taskHitSchema);

export type MatchReason = z.infer<typeof matchReasonSchema>;
export type RunTimes = z.infer<typeof runTimesSchema>;
export type SearchV2Binding = z.infer<typeof bindingSchema>;
export type SearchV2RequestRevision = z.infer<typeof revisionSchema>;
export type BenchmarkHit = z.infer<typeof benchmarkHitSchema>;
export type TaskHit = z.infer<typeof taskHitSchema>;
export type RankedPage<Hit> = z.infer<ReturnType<typeof rankedPageSchema<Hit>>>;

/** Serialize the API's repeated filters in request order. */
export function buildRankedSearchParams(query: RankedSearchQuery, datasetId?: string | null): URLSearchParams {
  const params = new URLSearchParams();
  if (query.q?.trim()) params.set("q", query.q);

  const axes = [
    ["app_slug", query.appSlug],
    ["mcp", query.mcp],
    ["domain", query.domain],
    ["capability", query.capability],
    ["difficulty", query.difficulty],
    ["empirical_difficulty", query.empiricalDifficulty],
  ] as const;
  for (const [key, values] of axes) {
    for (const value of values ?? []) {
      if (value.trim()) params.append(key, value);
    }
  }

  const bounds = [
    ["min_runtime_sec", query.minRuntimeSec],
    ["max_runtime_sec", query.maxRuntimeSec],
  ] as const;
  for (const [key, value] of bounds) {
    if (value != null && Number.isFinite(value) && value >= 0) params.set(key, String(value));
  }

  if (query.limit !== undefined) params.set("limit", String(query.limit));
  if (query.cursor?.trim()) params.set("cursor", query.cursor);
  if (datasetId?.trim()) params.set("dataset_id", datasetId);
  return params;
}

const errorCodesByStatus = {
  400: "invalid_cursor",
  409: "stale_cursor",
  503: "search_unavailable",
} as const;

const searchErrorSchema = z.object({
  detail: z.object({ code: z.enum(errorCodesByStatus) }),
});

export type RankedSearchErrorCode =
  | (typeof errorCodesByStatus)[keyof typeof errorCodesByStatus]
  | "unauthorized"
  | "validation_error"
  | "unknown";

/** An HTTP refusal from the search route or API bridge. */
export class RankedSearchError extends Error {
  /** Keep the HTTP status and its client-facing classification. */
  constructor(
    message: string,
    readonly status: number,
    readonly code: RankedSearchErrorCode,
  ) {
    super(message);
    this.name = "RankedSearchError";
  }
}

/** Whether the API requires a new first page. */
export function isStaleSearchCursorError(error: unknown): error is RankedSearchError & { readonly code: "stale_cursor" } {
  return error instanceof RankedSearchError && error.status === 409 && error.code === errorCodesByStatus[409];
}

/** Whether the ranked route reported that search is unavailable. */
export function isSearchUnavailableError(error: unknown): error is RankedSearchError & { readonly code: "search_unavailable" } {
  return error instanceof RankedSearchError && error.status === 503 && error.code === errorCodesByStatus[503];
}

/** Classify search errors using the status and the structured API detail. */
function searchErrorCode(status: number, payload: unknown): RankedSearchErrorCode {
  if (status === 401) return "unauthorized";
  if (status === 422) return "validation_error";
  if (status === 400 || status === 409 || status === 503) {
    const detail = searchErrorSchema.safeParse(payload).data?.detail;
    if (detail?.code === errorCodesByStatus[status]) return detail.code;
  }
  return "unknown";
}

/** Parse one ranked response and preserve cancellation during body reads. */
async function requestPage<Page>(
  path: string,
  params: URLSearchParams,
  schema: z.ZodType<Page>,
  signal?: AbortSignal,
): Promise<Page> {
  const query = params.toString();
  const response = await fetch(`${API_BASE_URL}${path}${query ? `?${query}` : ""}`, {
    method: "GET",
    signal,
  });
  if (response.ok) return schema.parse(await response.json());

  const payload: unknown = await response.json().catch(
    /** Allow a non-JSON refusal while preserving transport errors. */
    (error: unknown) => {
      if (error instanceof SyntaxError) return null;
      throw error;
    },
  );
  throw new RankedSearchError(
    detailMessage(payload) ?? `Ranked search request failed with HTTP ${response.status}`,
    response.status,
    searchErrorCode(response.status, payload),
  );
}

/** Fetch a ranked page of current benchmark publications. */
export function searchBenchmarks(query: RankedBenchmarkSearchQuery, options: RankedSearchOptions = {}): Promise<RankedPage<BenchmarkHit>> {
  const params = buildRankedSearchParams(query);
  if (query.omitDisplayMetrics) params.set("omit_display_metrics", "true");
  return requestPage("/search/benchmarks", params, benchmarkPageSchema, options.signal);
}

/** Fetch a ranked page of task versions, optionally scoped to one publication. */
export function searchTasks(query: RankedTaskSearchQuery, options: RankedSearchOptions = {}): Promise<RankedPage<TaskHit>> {
  return requestPage("/search/tasks", buildRankedSearchParams(query, query.datasetId), taskPageSchema, options.signal);
}
