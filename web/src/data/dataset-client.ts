import type { FacetFilters } from "@/lib/leaderboard-facets";
import { appendFacetFilters, competitorSchema, workflowsSchema, type Workflows } from "./leaderboard-filters";
import { humanPreferenceFromWire, type HumanPreference } from "@/lib/human-preference";
import { retainedMetricsSchema, type RetainedMetrics } from "@/lib/retained-metrics";
import { trimSearchSeparators } from "../../../services/zero/src/search-words";
/**
 * The corpus-browsing seam: datasets, their tasks, and one task's contents.
 *
 * Same conventions as `client.ts` and `authoring-client.ts` — zod at the wire,
 * snake→camel at the boundary, an `AbortSignal` on every read.
 *
 * Three of the endpoints this file names **do not exist yet** (see
 * `.superpowers/ui-survey.md` §3). They are written here against the shape the
 * design proposes so that the pages are real code rather than a mock, and so
 * that landing the routes is a server-side change only.
 *
 * The rule for a proposed endpoint, and the reason the stub stays honest: a
 * response meaning *this route does not exist* (404, 405, 501) resolves to
 * `undefined`, and the page renders an `UnavailablePanel` naming it. Every
 * other failure — 403, 500, a malformed body — throws. A permissions bug and a
 * network failure must never be disguised as a missing feature.
 */

import { z } from "zod";

import type {
  AttemptFailure,
  CredentialKind,
  CredentialProvider,
  ForkOrigin,
  Task,
  TaskProvenance,
  TaskState,
} from "@/contracts";

import {
  ApiRequestError,
  credentialKindWireSchema,
  credentialProviderWireSchema,
  credentialSourceWireSchema,
  forkOriginFromWire,
  requestErrorDetail,
  taskPageWireSchema,
  taskReadWireSchema,
  trialWireSchema,
} from "./client";
import { listTrials as listCorpusTrials } from "./real";
import { compareFacetCounts } from "./task-facets-zero";
import {
  evaluationModelConfigurationFromWire,
  evaluationConfigurationWireSchema,
  type EvaluationConfiguration,
} from "./runs-client";

import { API_BASE_URL } from "@/lib/api-base";

/**
 * The id of the row synthesised from the task index when `GET /datasets` is
 * absent. Deliberately not a UUID, so it can never collide with a real
 * publication id once the endpoint lands.
 */
export const DERIVED_CORPUS_ID = "benchmark";

/** Rows published by a canonical dataset import all carry this provenance. */
const BENCHMARK_PROVENANCE = "benchmark_reference";

const ROUTE_ABSENT = new Set([404, 405, 501]);

/** See the taxonomy-facet call site for why 422 is absent-ish there. */
const FACETS_ROUTE_ABSENT: ReadonlySet<number> = new Set([422]);

const trialPageWireSchema = z.object({
  items: z.array(trialWireSchema),
  total: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
});

export class DatasetRequestError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "DatasetRequestError";
  }
}

/** The API's own sentence for a refusal, or *fallback* where it gave none. */
export function errorDetail(
  payload: unknown,
  status: number,
  fallback = `Dataset request failed with HTTP ${status}`,
): string {
  if (payload && typeof payload === "object" && "detail" in payload) {
    const { detail } = payload;
    if (typeof detail === "string") return detail;
  }
  return fallback;
}

/** Read JSON, optionally treating a 204 as an empty answer. *method* and *body* carry a
 * read whose target is too long for a URL; a refusal is the same `DatasetRequestError`. */
export async function datasetJson(
  path: string,
  signal?: AbortSignal,
  emptyOn204 = false,
  method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE" = "GET",
  body?: object,
): Promise<unknown> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method,
    signal,
    ...(body ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {}),
  });
  if (emptyOn204 && response.status === 204) return undefined;
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new DatasetRequestError(
      errorDetail(payload, response.status),
      response.status,
    );
  }
  return payload;
}

/**
 * A read against a route that may not be deployed.
 *
 * While the route is absent, a 404 for "no such dataset" and a 404 for "no such
 * route" are the same response, and this collapses both to "unavailable". That
 * is the safe direction: it never claims a dataset is missing when what is
 * missing is the endpoint.
 */
async function proposedJson(
  path: string,
  signal?: AbortSignal,
  /**
   * Extra statuses that mean "absent" for this probe only. Never widen
   * `ROUTE_ABSENT` itself: 422 is a real validation failure on every route that
   * exists, and swallowing it globally would hide malformed requests.
   */
  alsoAbsent?: ReadonlySet<number>,
): Promise<unknown | undefined> {
  try {
    return await datasetJson(path, signal);
  } catch (error) {
    if (
      error instanceof DatasetRequestError &&
      (ROUTE_ABSENT.has(error.status) || alsoAbsent?.has(error.status))
    ) {
      return undefined;
    }
    throw error;
  }
}

/* ── datasets ─────────────────────────────────────────────────────────── */

export interface DatasetSummary {
  readonly id: string;
  readonly org: string;
  readonly name: string;
  readonly version: string | null;
  readonly taskCount: number;
  readonly scoredRunCount: number;
  readonly matchingTaskCount?: number | null;
  readonly licenseExpression: string | null;
  readonly sourceRevision: string | null;
  readonly description: string | null;
  readonly sourcePublishedAt: string | null;
  /** True when this row was synthesised from the task index, not published. */
  readonly derived: boolean;
}

export interface DatasetCollection {
  readonly items: readonly DatasetSummary[];
  readonly total: number;
}

export interface DatasetProvenance {
  readonly sourceUpstream: string;
  readonly sourceRevisionKind: string;
  readonly sourceRevisionValue: string;
  readonly sourceDigest: string | null;
  readonly converterName: string;
  readonly converterVersion: string;
  readonly harborVersion: string;
  readonly licenseExpression: string;
  readonly licenseSource: string | null;
  readonly notices: readonly string[];
  readonly createdAt: string;
}

export interface DatasetDetail extends DatasetSummary {
  readonly provenance: DatasetProvenance;
}

/** One person's share of a communal round, named by the API's `contributor_label`. */
export interface DatasetLeaderboardContributor {
  readonly name: string;
  readonly taskCount: number;
}

/** Map the public seat and step fields shared by completed rounds and progress. */
function roundFacets(row: z.infer<typeof competitorSchema>) {
  return {
    ...(row.competitor_kind && { competitorKind: row.competitor_kind }),
    ...(row.team && { team: row.team }), ...(row.step_scores && { stepScores: row.step_scores }),
  };
}

export interface DatasetLeaderboardRow extends ReturnType<typeof roundFacets> {
  readonly rank?: number;
  readonly configuration: LeaderboardConfiguration;
  readonly contributors: readonly DatasetLeaderboardContributor[];
  readonly roundNumber: number;
  readonly score: number;
  readonly completedAt: string;
  readonly taskCount: number;
  readonly retainedMetrics?: RetainedMetrics | null;
  readonly costUsd: number | null;
  readonly costCoveredTasks: number;
  readonly runtimeSeconds: number | null;
  readonly runtimeCoveredTasks: number;
  readonly attemptCount: number;
  readonly importedTaskCount: number;
  /** Tasks this round counts from a version older than the dataset's. */
  readonly olderVersionTaskCount: number;
  /** The round's stored id; null until the server's round registry records it. */
  readonly roundId: string | null;
  /** The round's newest published analysis, if it has one. */
  readonly latestAnalysisId: string | null;
}

export interface DatasetLeaderboardMissingTask {
  readonly taskId: string;
  readonly name: string;
  /** The dataset's version of the task, which a run must cover. */
  readonly taskVersion: number;
}

/** The public key a Library panel passes back when planning or converting its round. */
type DatasetRoundKey = z.infer<typeof datasetRoundKeyWireSchema>;

export interface DatasetLeaderboardProgress extends ReturnType<typeof roundFacets> {
  readonly configuration: DatasetLeaderboardProgressConfiguration;
  readonly contributors: readonly DatasetLeaderboardContributor[];
  readonly roundNumber: number;
  readonly roundKey?: DatasetRoundKey;
  readonly coveredTaskCount: number;
  /** Covered tasks counted from a version older than the dataset's. */
  readonly olderVersionTaskCount: number;
  readonly taskCount: number;
  readonly latestCompletedAt: string;
  /** Mean reward over the tasks covered so far. */
  readonly scoreSoFar?: number | null;
  readonly missingTaskTotal: number;
  readonly missingTaskLimit: number;
  readonly missingTaskOffset: number;
  readonly missingTasks: readonly DatasetLeaderboardMissingTask[];
}

/** One judge of a round and how many of its tasks it graded. */
export type RoundJudge = EvaluationConfiguration["judge"] & {
  readonly trialCount: number;
};

/** A round's model identity; its judges are listed, not part of the identity. */
export type LeaderboardConfiguration = Omit<EvaluationConfiguration, "judge"> & {
  /** Every judge that graded the round's tasks, most tasks first. */
  readonly judges: readonly RoundJudge[];
};

export interface DatasetLeaderboardProgressConfiguration
  extends Omit<LeaderboardConfiguration, "judges"> {
  /** Null when the round's trials ran on more than one route. */
  readonly credentialSource: z.infer<typeof credentialSourceWireSchema> | null;
  readonly judges: readonly (RoundJudge & {
    readonly credentialSource: z.infer<typeof credentialSourceWireSchema> | null;
    readonly credentialProvider: string | null;
  })[];
}

export interface DatasetLeaderboardPage {
  readonly workflows?: Workflows;
  readonly items: readonly DatasetLeaderboardRow[];
  readonly total: number;
  readonly limit: number;
  readonly offset: number;
  readonly taskCount: number;
  readonly nearestIncompleteRound: DatasetLeaderboardProgress | null;
  readonly incompleteRoundTotal: number;
  readonly incompleteRoundOffset: number;
  readonly scoresUpdating?: boolean;
  readonly scoresStale?: boolean;
  readonly building?: boolean;
}

export interface DatasetLeaderboardQuery {
  readonly filters?: FacetFilters;
  readonly section?: "all" | "completed" | "progress";
  readonly limit?: number;
  readonly offset?: number;
  readonly incompleteOffset?: number;
  readonly missingLimit?: number;
  readonly missingOffset?: number;
  /** A held round, read at its current place while it is still incomplete. */
  readonly heldRound?: DatasetRoundKey;
}

/** `UNKNOWN` is a real wire value meaning "no license was found," not a license. */
export function knownLicense(expression: string | null): string | null {
  return expression && expression !== "UNKNOWN" ? expression : null;
}

const datasetWireSchema = z.object({
  dataset_id: z.string().min(1),
  org: z.string().min(1),
  name: z.string().min(1),
  version: z.string().nullable(),
  task_count: z.number().int().nonnegative(),
  scored_run_count: z.number().int().nonnegative(),
  matching_task_count: z.number().int().nonnegative().nullable().optional(),
  license_expression: z.string().nullable(),
  source_revision_value: z.string().nullable(),
  description: z.string().nullable(),
  source_published_at: z.string().datetime({ offset: true }).nullable(),
});

const datasetPageWireSchema = z.object({
  items: z.array(datasetWireSchema),
  total: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
  order_digest: z.string().regex(/^[0-9a-f]{64}$/),
  filtering_supported: z.boolean().optional(),
});

const DATASET_PAGE_SIZE = 500;
const MAX_DATASET_PAGES = 10;
const MAX_DATASET_READ_ATTEMPTS = 3;

const datasetDetailWireSchema = datasetWireSchema.extend({
  source_upstream: z.string().min(1),
  source_revision_kind: z.string().min(1),
  source_revision_value: z.string().min(1),
  source_digest: z.string().nullable(),
  converter_name: z.string().min(1),
  converter_version: z.string().min(1),
  harbor_version: z.string().min(1),
  license_expression: z.string().min(1),
  license_source: z.string().nullable(),
  notices: z.array(z.string()),
  created_at: z.string().datetime({ offset: true }),
});

const roundJudgeWireSchema = evaluationConfigurationWireSchema.shape.judge.extend({
  trial_count: z.number().int().positive(),
});

export const leaderboardConfigurationWireSchema = evaluationConfigurationWireSchema
  .omit({ judge: true })
  .extend({ judges: z.array(roundJudgeWireSchema).min(1) });

const datasetLeaderboardProgressConfigurationWireSchema =
  leaderboardConfigurationWireSchema.extend({
    credential_source: credentialSourceWireSchema.nullable().default(null),
    judges: z.array(roundJudgeWireSchema.extend({
      credential_source: credentialSourceWireSchema.nullable().default(null),
      credential_provider: z.string().nullable().default(null),
    })).min(1),
  });

const datasetLeaderboardContributorsWireSchema = z.array(z.object({
  name: z.string().min(1),
  task_count: z.number().int().positive(),
})).default([]);

const datasetRoundKeyWireSchema = z.object({
  config_digest: z.string().min(1),
  round_pool: z.string().min(1),
  round_number: z.number().int().positive(),
});

/** One incomplete round as every leaderboard view's progress answers it. */
const datasetLeaderboardProgressWireSchema = competitorSchema.extend({
  configuration: datasetLeaderboardProgressConfigurationWireSchema,
  contributors: datasetLeaderboardContributorsWireSchema,
  round_number: z.number().int().positive(),
  round_key: datasetRoundKeyWireSchema.nullish(),
  covered_task_count: z.number().int().positive(),
  older_version_task_count: z.number().int().nonnegative().default(0),
  task_count: z.number().int().positive(),
  latest_completed_at: z.string().datetime({ offset: true }),
  score_so_far: z.number().nullable().default(null),
  missing_task_total: z.number().int().positive(),
  missing_task_limit: z.number().int().positive(),
  missing_task_offset: z.number().int().nonnegative(),
  missing_tasks: z.array(z.object({
    task_id: z.string().uuid(),
    name: z.string().min(1),
    task_version: z.number().int().positive().default(1),
  })),
});

const datasetLeaderboardWireSchema = z.object({
  workflows: workflowsSchema,
  items: z.array(competitorSchema.extend({
    rank: z.number().int().positive().optional(),
    configuration: leaderboardConfigurationWireSchema,
    contributors: datasetLeaderboardContributorsWireSchema,
    round_number: z.number().int().positive(),
    score: z.number(),
    completed_at: z.string().datetime({ offset: true }),
    task_count: z.number().int().positive(),
    retained_metrics: retainedMetricsSchema.nullable().default(null),
    cost_usd: z.number().nullable(),
    cost_covered_tasks: z.number().int().nonnegative(),
    runtime_seconds: z.number().nullable(),
    runtime_covered_tasks: z.number().int().nonnegative(),
    attempt_count: z.number().int().positive(),
    imported_task_count: z.number().int().nonnegative(),
    older_version_task_count: z.number().int().nonnegative().default(0),
    round_id: z.string().uuid().nullable().optional(),
    latest_analysis_id: z.string().uuid().nullable().optional(),
  })),
  total: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
  task_count: z.number().int().nonnegative(),
  incomplete_round_total: z.number().int().nonnegative().optional(),
  incomplete_round_offset: z.number().int().nonnegative().optional(),
  scores_updating: z.boolean().default(false),
  scores_stale: z.boolean().default(false),
  building: z.boolean().default(false),
  nearest_incomplete_round: datasetLeaderboardProgressWireSchema.nullable().optional(),
});

/** Map the wire contributor shares to the client shape, keeping the API's order. */
function contributorsFromWire(
  wire: z.infer<typeof datasetLeaderboardContributorsWireSchema>,
): DatasetLeaderboardContributor[] {
  return wire.map((share) => ({ name: share.name, taskCount: share.task_count }));
}

/** A round judge's public fields and the number of tasks it graded. */
function roundJudgeFromWire(wire: z.infer<typeof roundJudgeWireSchema>): RoundJudge {
  return {
    backend: wire.backend,
    model: wire.model,
    effort: wire.effort,
    modelQuantization: wire.model_quantization,
    trialCount: wire.trial_count,
  };
}

/** A round's model identity and its judges, from the wire. */
export function leaderboardConfigurationFromWire(
  wire: z.infer<typeof leaderboardConfigurationWireSchema>,
): LeaderboardConfiguration {
  return { ...evaluationModelConfigurationFromWire(wire), judges: wire.judges.map(roundJudgeFromWire) };
}

/** A round's progress, from the wire. */
function progressFromWire(
  wire: z.infer<typeof datasetLeaderboardProgressWireSchema>,
): DatasetLeaderboardProgress {
  return {
    ...roundFacets(wire),
    configuration: leaderboardProgressConfigurationFromWire(wire.configuration),
    contributors: contributorsFromWire(wire.contributors),
    roundNumber: wire.round_number,
    ...(wire.round_key ? { roundKey: wire.round_key } : {}),
    coveredTaskCount: wire.covered_task_count,
    olderVersionTaskCount: wire.older_version_task_count,
    taskCount: wire.task_count,
    latestCompletedAt: wire.latest_completed_at,
    scoreSoFar: wire.score_so_far,
    missingTaskTotal: wire.missing_task_total,
    missingTaskLimit: wire.missing_task_limit,
    missingTaskOffset: wire.missing_task_offset,
    missingTasks: wire.missing_tasks.map((task) => ({
      taskId: task.task_id,
      name: task.name,
      taskVersion: task.task_version,
    })),
  };
}

function leaderboardProgressConfigurationFromWire(
  wire: z.infer<typeof datasetLeaderboardProgressConfigurationWireSchema>,
): DatasetLeaderboardProgressConfiguration {
  return {
    ...leaderboardConfigurationFromWire(wire),
    credentialSource: wire.credential_source,
    judges: wire.judges.map((judge) => ({
      ...roundJudgeFromWire(judge),
      credentialSource: judge.credential_source,
      credentialProvider: judge.credential_provider,
    })),
  };
}

function datasetFromWire(wire: z.infer<typeof datasetWireSchema>): DatasetSummary {
  return {
    id: wire.dataset_id,
    org: wire.org,
    name: wire.name,
    version: wire.version,
    taskCount: wire.task_count,
    scoredRunCount: wire.scored_run_count,
    matchingTaskCount: wire.matching_task_count ?? null,
    licenseExpression: wire.license_expression,
    sourceRevision: wire.source_revision_value,
    description: wire.description,
    sourcePublishedAt: wire.source_published_at,
    derived: false,
  };
}

/**
 * Every dataset the caller may see.
 *
 * Falls back to one derived row for the benchmark corpus while `GET /datasets`
 * is absent, so the surface is real against the published corpus today and
 * needs no edit when the endpoint lands.
 */
export interface DatasetFilters {
  readonly q?: string;
  readonly domain?: string | readonly string[];
  readonly capability?: string | readonly string[];
  /** Deprecated compatibility input for APIs that still expose category. */
  readonly category?: string;
  readonly searchTasks?: boolean;
}

function appendFilterValues(params: URLSearchParams, key: string, value?: string | readonly string[]) {
  const values = typeof value === "string" ? [value] : value ?? [];
  for (const item of values) if (item) params.append(key, item);
}

export function datasetFilterParams(filters: DatasetFilters): URLSearchParams {
  const params = new URLSearchParams();
  const q = trimSearchSeparators(filters.q ?? "");
  if (q) params.set("q", q);
  appendFilterValues(params, "domain", filters.domain);
  appendFilterValues(params, "capability", filters.capability);
  if (filters.category) params.set("category", filters.category);
  if (filters.searchTasks) params.set("search_tasks", "true");
  return params;
}

const datasetFacetSchema = z.object({
  key: z.string().min(1).optional(),
  label: z.string().min(1).optional(),
  value: z.string().min(1).optional(),
  benchmark_count: z.number().int().nonnegative(),
}).refine((item) => item.key || item.label || item.value, "Facet requires a key, label, or value")
  .transform((item) => {
    const key = item.key ?? item.value ?? item.label!;
    const label = item.label ?? item.value ?? item.key!;
    return { key, label, value: item.value ?? key, benchmark_count: item.benchmark_count };
  });

const datasetFacetsSchema = z.object({
  domains: z.array(datasetFacetSchema),
  capabilities: z.array(datasetFacetSchema).optional(),
  categories: z.array(datasetFacetSchema).optional(),
}).transform((facets) => {
  const capabilities = facets.capabilities ?? facets.categories ?? [];
  return {
    domains: facets.domains,
    capabilities,
    categories: facets.categories ?? capabilities,
  };
});
export type DatasetFacets = z.infer<typeof datasetFacetsSchema>;

export async function fetchDatasetFacets(
  filters: DatasetFilters = {}, signal?: AbortSignal,
): Promise<DatasetFacets> {
  return datasetFacetsSchema.parse(await datasetJson(
    `/datasets/facets?${datasetFilterParams(filters)}`, signal,
  ));
}

export async function fetchDatasets(
  signal?: AbortSignal,
  filters: DatasetFilters = {},
): Promise<DatasetCollection> {
  for (let attempt = 0; attempt < MAX_DATASET_READ_ATTEMPTS; attempt += 1) {
    const payload = await proposedJson(
      `/datasets?limit=${DATASET_PAGE_SIZE}&offset=0${filterSuffix(filters)}`,
      signal,
    );
    if (payload === undefined) {
      if (attempt === 0) break;
      throw new DatasetRequestError(
        "Dataset route disappeared during a coherent read",
        502,
      );
    }
    try {
      return await collectDatasetPages(payload, signal, filters);
    } catch (error) {
      if (!(error instanceof DatasetOrderChanged)) throw error;
      if (attempt === MAX_DATASET_READ_ATTEMPTS - 1) {
        throw new DatasetRequestError(
          `Dataset library kept changing during the read: ${error.expectedDigest} -> ${error.actualDigest}`,
          502,
        );
      }
    }
  }

  if (datasetFilterParams(filters).toString()) {
    throw new DatasetRequestError("Benchmark filtering is unavailable on this server", 503);
  }
  const corpus = await fetchCorpusTaskPage({ limit: 1 }, signal);
  if (corpus.total === 0) return { items: [], total: 0 };
  return {
    items: [
      {
        id: DERIVED_CORPUS_ID,
        org: corpus.items[0]?.org ?? "—",
        name: "benchmark corpus",
        version: null,
        taskCount: corpus.total,
        scoredRunCount: 0,
        licenseExpression: null,
        sourceRevision: null,
        description: null,
        sourcePublishedAt: null,
        derived: true,
      },
    ],
    total: 1,
  };
}

class DatasetOrderChanged extends Error {
  constructor(
    readonly expectedDigest: string,
    readonly actualDigest: string,
  ) {
    super(`Dataset order changed: ${expectedDigest} -> ${actualDigest}`);
    this.name = "DatasetOrderChanged";
  }
}

function filterSuffix(filters: DatasetFilters): string {
  const query = datasetFilterParams(filters).toString();
  return query ? `&${query}` : "";
}

async function collectDatasetPages(
  payload: unknown,
  signal?: AbortSignal,
  filters: DatasetFilters = {},
): Promise<DatasetCollection> {
  const first = parseDatasetPage(payload, filters);
  if (
    first.offset !== 0 ||
    first.limit > DATASET_PAGE_SIZE ||
    first.items.length > first.limit
  ) {
    throw new DatasetRequestError(
      "Dataset page does not match the requested window",
      502,
    );
  }
  const items = first.items.map(datasetFromWire);
  if (items.length > first.total) {
    throw new DatasetRequestError("Dataset pagination exceeded its total", 502);
  }
  const seen = new Set(items.map((item) => item.id));
  let pages = 1;
  while (items.length < first.total) {
    if (pages >= MAX_DATASET_PAGES) {
      throw new DatasetRequestError(
        "Dataset pagination exceeded its page cap",
        502,
      );
    }
    const offset = items.length;
    const next = parseDatasetPage(
      await datasetJson(
        `/datasets?limit=${first.limit}&offset=${offset}${filterSuffix(filters)}`,
        signal,
      ),
      filters,
    );
    pages += 1;
    if (next.order_digest !== first.order_digest) {
      throw new DatasetOrderChanged(first.order_digest, next.order_digest);
    }
    if (
      next.total !== first.total ||
      next.limit !== first.limit ||
      next.offset !== offset ||
      next.items.length === 0 ||
      next.items.length > next.limit
    ) {
      throw new DatasetRequestError(
        "Dataset pagination changed during the read",
        502,
      );
    }
    for (const wire of next.items) {
      const item = datasetFromWire(wire);
      if (seen.has(item.id)) {
        throw new DatasetRequestError(
          "Dataset pagination returned a duplicate",
          502,
        );
      }
      seen.add(item.id);
      items.push(item);
    }
    if (items.length > first.total) {
      throw new DatasetRequestError("Dataset pagination exceeded its total", 502);
    }
  }
  return { items, total: first.total };
}

function parseDatasetPage(payload: unknown, filters: DatasetFilters) {
  const page = datasetPageWireSchema.parse(payload);
  if (datasetFilterParams(filters).toString() && page.filtering_supported !== true) {
    throw new DatasetRequestError("Benchmark filtering is unavailable on this server", 503);
  }
  return page;
}

/** One publication's provenance, or `undefined` while the route is absent. */
export async function fetchDataset(
  datasetId: string,
  signal?: AbortSignal,
): Promise<DatasetDetail | undefined> {
  if (datasetId === DERIVED_CORPUS_ID) return undefined;
  const payload = await proposedJson(
    `/datasets/${encodeURIComponent(datasetId)}`,
    signal,
  );
  if (payload === undefined) return undefined;
  const wire = datasetDetailWireSchema.parse(payload);
  return {
    ...datasetFromWire(wire),
    provenance: {
      sourceUpstream: wire.source_upstream,
      sourceRevisionKind: wire.source_revision_kind,
      sourceRevisionValue: wire.source_revision_value,
      sourceDigest: wire.source_digest,
      converterName: wire.converter_name,
      converterVersion: wire.converter_version,
      harborVersion: wire.harbor_version,
      licenseExpression: wire.license_expression,
      licenseSource: wire.license_source,
      notices: wire.notices,
      createdAt: wire.created_at,
    },
  };
}

/** Read a paginated completed/progress section; absent routes return undefined. */
export async function fetchDatasetLeaderboard(
  datasetId: string,
  signal?: AbortSignal,
  query: DatasetLeaderboardQuery = {},
): Promise<DatasetLeaderboardPage | undefined> {
  if (datasetId === DERIVED_CORPUS_ID) return undefined;
  const params = new URLSearchParams({
    limit: String(query.limit ?? 20),
    offset: String(query.offset ?? 0),
    incomplete_offset: String(query.incompleteOffset ?? 0),
    missing_limit: String(query.missingLimit ?? 20),
    missing_offset: String(query.missingOffset ?? 0),
  });
  appendFacetFilters(params, query.filters);
  if (query.section) params.set("section", query.section);
  if (query.heldRound) {
    params.set("config_digest", query.heldRound.config_digest);
    params.set("round_pool", query.heldRound.round_pool);
    params.set("round_number", String(query.heldRound.round_number));
  }
  return readDatasetLeaderboard(`/datasets/${encodeURIComponent(datasetId)}/leaderboard?${params}`, signal);
}

/** Parse either leaderboard endpoint through the same wire contract. */
async function readDatasetLeaderboard(path: string, signal?: AbortSignal): Promise<DatasetLeaderboardPage | undefined> {
  const payload = await proposedJson(path, signal);
  if (payload === undefined) return undefined;
  return datasetLeaderboardFromWire(payload);
}

/** Parse a leaderboard wire page for both REST and replicated rows. */
export function datasetLeaderboardFromWire(payload: unknown): DatasetLeaderboardPage {
  const page = datasetLeaderboardWireSchema.parse(payload);
  return {
    workflows: page.workflows,
    total: page.total,
    limit: page.limit,
    offset: page.offset,
    taskCount: page.task_count,
    incompleteRoundTotal:
      page.incomplete_round_total ?? (page.nearest_incomplete_round ? 1 : 0),
    incompleteRoundOffset: page.incomplete_round_offset ?? 0,
    scoresUpdating: page.scores_updating,
    scoresStale: page.scores_stale,
    building: page.building,
    nearestIncompleteRound: page.nearest_incomplete_round
      ? progressFromWire(page.nearest_incomplete_round)
      : null,
    items: page.items.map((row) => ({
      ...roundFacets(row), rank: row.rank,
      configuration: leaderboardConfigurationFromWire(row.configuration),
      contributors: contributorsFromWire(row.contributors),
      roundNumber: row.round_number,
      score: row.score,
      completedAt: row.completed_at,
      taskCount: row.task_count,
      retainedMetrics: row.retained_metrics,
      costUsd: row.cost_usd,
      costCoveredTasks: row.cost_covered_tasks,
      runtimeSeconds: row.runtime_seconds,
      runtimeCoveredTasks: row.runtime_covered_tasks,
      attemptCount: row.attempt_count,
      importedTaskCount: row.imported_task_count,
      olderVersionTaskCount: row.older_version_task_count,
      roundId: row.round_id ?? null,
      latestAnalysisId: row.latest_analysis_id ?? null,
    })),
  };
}

/** One of the caller's credentials a round completion's agent may run on. */
export interface RoundAgentCredential {
  readonly id: string;
  readonly label: string;
  readonly provider: CredentialProvider;
  readonly kind: CredentialKind;
}

/** What completing one incomplete round launches, built by the server from a run
 * that produced the round, or why it cannot be matched exactly. */
export type RoundCompletion =
  | {
      readonly kind: "ready";
      readonly missingTaskCount: number;
      /** `POST /run-groups` bodies, posted unchanged so the launch stays exact. */
      readonly requests: readonly Record<string, unknown>[];
      /** Missing tasks whose agent finished: regrade these trials instead. */
      readonly regrades: readonly RoundRegrade[];
      /** CLI versions that fill the round, newest first, and the one planned. */
      readonly harnessVersions?: readonly string[];
      readonly harnessVersion?: string | null;
      /** A live campaign holding some of the missing tasks, which these requests skip. */
      readonly campaignId?: string;
      /** The planned configuration and missing tasks, when the server sent them. */
      readonly configuration?: DatasetLeaderboardProgressConfiguration;
      readonly missingTasks?: readonly DatasetLeaderboardMissingTask[];
      /** The caller's credentials the agent may run on; the requests name the picked one. */
      readonly agentCredentials?: readonly RoundAgentCredential[];
    }
  | {
      readonly kind: "refused";
      readonly reason: string;
      readonly judgeReplaceable: boolean;
      /** The live campaign that already holds the round's remaining tasks. */
      readonly campaignId?: string;
    };

/** A missing task whose agent finished in the round's configuration. */
export interface RoundRegrade {
  readonly taskId: string;
  readonly trialId: string;
}

/** A judge chosen to finish a round: its reviewed selectors and credential. */
export interface CompletionJudge {
  readonly env: Readonly<Record<string, string>>;
  readonly credentialId: string | null;
}

/** Which incomplete round a completion fills: the public panel's position, a private
 *  Standard row's next round, or a model group's next round. */
export type RoundTarget =
  | {
      readonly kind: "dataset";
      readonly datasetId: string;
      readonly configDigest: string;
      readonly incompleteOffset: number;
      readonly roundKey?: DatasetRoundKey;
    }
  | {
      readonly kind: "standard";
      readonly benchmarkId: string;
      readonly configurationId: string;
      readonly roundNumber: number;
      readonly groupId: string | null;
      readonly partitionId: string | null;
    }
  | {
      readonly kind: "modelGroup";
      readonly ownerKind: "dataset" | "custom";
      readonly ownerId: string;
      readonly audience: "custom" | "public";
      readonly modelGroupId: string;
      readonly roundNumber: number;
    };

/** The target's route under `leaf` (`completion` or `round-gap`) and its round identity. */
function roundRoute(target: RoundTarget, leaf: "completion" | "round-gap"): { path: string; params: URLSearchParams } {
  if (target.kind === "dataset") {
    const params = new URLSearchParams({ config_digest: target.configDigest, incomplete_offset: String(target.incompleteOffset) });
    if (target.roundKey) {
      params.set("round_pool", target.roundKey.round_pool);
      params.set("round_number", String(target.roundKey.round_number));
    }
    return { path: `/datasets/${encodeURIComponent(target.datasetId)}/leaderboard/${leaf}`, params };
  }
  if (target.kind === "standard") {
    const params = new URLSearchParams({ configuration_id: target.configurationId, round_number: String(target.roundNumber) });
    if (target.groupId) params.set("group_id", target.groupId);
    if (target.partitionId) params.set("partition_id", target.partitionId);
    return { path: `/custom-benchmarks/${encodeURIComponent(target.benchmarkId)}/leaderboard/${leaf}`, params };
  }
  const params = new URLSearchParams({ model_group_id: target.modelGroupId, round_number: String(target.roundNumber) });
  if (target.ownerKind === "dataset") params.set("kind", target.audience);
  const owner = target.ownerKind === "dataset" ? "datasets" : "custom-benchmarks";
  return { path: `/${owner}/${encodeURIComponent(target.ownerId)}/leaderboard/model-groups/${leaf}`, params };
}

const roundCompletionWireSchema = z.object({
  progress: z.object({
    missing_task_total: z.number().int().positive(),
    configuration: datasetLeaderboardProgressConfigurationWireSchema.optional(),
    missing_tasks: datasetLeaderboardProgressWireSchema.shape.missing_tasks.optional(),
  }),
  requests: z.array(z.record(z.string(), z.unknown())),
  regrades: z
    .array(z.object({ task_id: z.string().uuid(), trial_id: z.string().uuid() }))
    .default([]),
  harness_versions: z.array(z.string()).default([]),
  harness_version: z.string().nullable().default(null),
  campaign_id: z.string().uuid().nullable().default(null),
  agent_credentials: z
    .array(
      z.object({
        credential_id: z.string().uuid(),
        label: z.string(),
        provider: credentialProviderWireSchema,
        kind: credentialKindWireSchema,
      }),
    )
    .default([]),
});

const roundCompletionRefusalWireSchema = z.object({
  kind: z.literal("refused"),
  detail: z.union([
    z.string(),
    z.object({ reason: z.string(), judge_replaceable: z.boolean().optional(), campaign_id: z.string().optional() }),
  ]),
});

/** Turn a mapped refusal detail into the panel's existing state. */
function completionRefusal(detail: unknown, payload: unknown): Extract<RoundCompletion, { kind: "refused" }> {
  if (detail && typeof detail === "object" && "reason" in detail && typeof detail.reason === "string") {
    return {
      kind: "refused",
      reason: detail.reason,
      judgeReplaceable: "judge_replaceable" in detail && detail.judge_replaceable === true,
      ...("campaign_id" in detail && typeof detail.campaign_id === "string"
        ? { campaignId: detail.campaign_id }
        : {}),
    };
  }
  return { kind: "refused", reason: requestErrorDetail(payload, 409, "Run group"), judgeReplaceable: false };
}

/** The work that completes `target`'s round, under `judge`, `harnessVersion` and
 *  `agentCredentialId` when chosen, else the round's own. */
export async function fetchRoundCompletion(
  target: RoundTarget,
  judge: CompletionJudge | null = null,
  harnessVersion: string | null = null,
  agentCredentialId: string | null = null,
): Promise<RoundCompletion> {
  const { path, params } = roundRoute(target, "completion");
  if (judge) {
    for (const [name, value] of Object.entries(judge.env)) {
      params.append("judge", `${name}=${value}`);
    }
    if (judge.credentialId) params.set("judge_credential_id", judge.credentialId);
  }
  if (harnessVersion) params.set("harness_version", harnessVersion);
  if (agentCredentialId) params.set("agent_credential_id", agentCredentialId);
  params.set("include_refusal", "true");
  const response = await fetch(`${API_BASE_URL}${path}?${params}`, { method: "GET" });
  const payload: unknown = await response.json().catch(() => null);
  if (response.status === 409) {
    const detail = (payload as { detail?: unknown } | null)?.detail;
    return completionRefusal(detail, payload);
  }
  if (!response.ok) {
    throw new ApiRequestError(
      requestErrorDetail(payload, response.status, "Run group"),
      response.status,
    );
  }
  if (payload && typeof payload === "object" && "kind" in payload && payload.kind === "refused") {
    const refusal = roundCompletionRefusalWireSchema.parse(payload);
    return completionRefusal(refusal.detail, refusal);
  }
  const wire = roundCompletionWireSchema.parse(payload);
  return {
    kind: "ready",
    missingTaskCount: wire.progress.missing_task_total,
    requests: wire.requests,
    regrades: wire.regrades.map((item) => ({
      taskId: item.task_id,
      trialId: item.trial_id,
    })),
    harnessVersions: wire.harness_versions,
    harnessVersion: wire.harness_version,
    ...(wire.agent_credentials.length
      ? {
          agentCredentials: wire.agent_credentials.map((choice) => ({
            id: choice.credential_id,
            label: choice.label,
            provider: choice.provider,
            kind: choice.kind,
          })),
        }
      : {}),
    ...(wire.campaign_id ? { campaignId: wire.campaign_id } : {}),
    ...(wire.progress.configuration
      ? { configuration: leaderboardProgressConfigurationFromWire(wire.progress.configuration) }
      : {}),
    ...(wire.progress.missing_tasks
      ? {
          missingTasks: wire.progress.missing_tasks.map((task) => ({
            taskId: task.task_id,
            name: task.name,
            taskVersion: task.task_version,
          })),
        }
      : {}),
  };
}

/** A private or model-group round's progress with one page of its missing tasks,
 *  read when the panel's list opens; a round no longer offered answers its reason. */
export async function fetchRoundGap(
  target: Exclude<RoundTarget, { kind: "dataset" }>,
  missingOffset: number,
  missingLimit = 20,
): Promise<DatasetLeaderboardProgress | { readonly refused: string }> {
  const { path, params } = roundRoute(target, "round-gap");
  params.set("missing_limit", String(missingLimit));
  params.set("missing_offset", String(missingOffset));
  const response = await fetch(`${API_BASE_URL}${path}?${params}`, { method: "GET" });
  const payload: unknown = await response.json().catch(() => null);
  if (response.status === 409) return { refused: requestErrorDetail(payload, 409, "Run group") };
  if (!response.ok) {
    throw new ApiRequestError(requestErrorDetail(payload, response.status, "Run group"), response.status);
  }
  return progressFromWire(datasetLeaderboardProgressWireSchema.parse(payload));
}

export const MAX_INLINE_COMPLETED_ROUNDS = 1_000;

/** Read completed rounds once from a bounded database snapshot. */
export async function fetchAllDatasetLeaderboard(
  datasetId: string,
  signal?: AbortSignal,
  filters?: FacetFilters,
): Promise<DatasetLeaderboardPage | undefined> {
  if (datasetId === DERIVED_CORPUS_ID) return undefined;
  const params = new URLSearchParams();
  appendFacetFilters(params, filters);
  const suffix = params.toString() ? `?${params}` : "";
  return readDatasetLeaderboard(`/datasets/${encodeURIComponent(datasetId)}/leaderboard/snapshot${suffix}`, signal);
}

/* ── the corpus task list ─────────────────────────────────────────────── */

export interface CorpusTask {
  readonly id: string;
  readonly org: string;
  /** Account that created this version; absent on locally synthesized rows. */
  readonly contributorId?: string;
  readonly name: string;
  readonly title: string;
  readonly domain: string | null;
  readonly category: string | null;
  readonly difficulty: string | null;
  readonly state: TaskState;
  readonly version: number;
  readonly digest: string;
  readonly tags: readonly string[];
  readonly appSlugs: readonly string[];
  readonly createdAt: string;
  readonly provenance: TaskProvenance;
  /** Registry keys of the primary domain and capability, when classified. */
  readonly primaryDomainKey?: string | null;
  readonly primaryCapabilityKey?: string | null;
  /** The API's pre-run check; absent when it does not report one. */
  readonly runReadiness?: RunReadiness;
  /** Who may read this version; absent where a caller's rows do not carry it. */
  readonly visibility?: z.infer<typeof taskReadWireSchema>["visibility"];
  /** The published benchmark a fork's lineage leads to; absent on anything else. */
  readonly sourceBenchmark?: string | null;
  /** A lineage digest marks a fork even when its origin is private to someone else. */
  readonly isFork?: boolean;
  /** A fork's origin versions; null on a non-fork or an origin the reader cannot open. */
  readonly forkOrigin?: ForkOrigin | null;
  /** Viewer counts returned only by an explicitly counted canonical page. */
  readonly memberCounts?: { readonly runCount: number; readonly gradedTrialCount: number };
}

/** Whether a task version may run, and why not when it may not. */
export interface RunReadiness {
  readonly runnable: boolean;
  readonly admission: string;
  readonly reason: string | null;
}

export interface CorpusTaskPage {
  readonly items: readonly CorpusTask[];
  readonly total: number;
  readonly limit: number;
  readonly offset: number;
}

export interface CorpusQuery {
  readonly q?: string;
  readonly domain?: string;
  readonly category?: string;
  /** Scope to one canonical publication's own membership (`?dataset_id=`). */
  readonly datasetId?: string;
  /** Include viewer member counts in this dataset-scoped page response. */
  readonly includeMemberCounts?: boolean;
  readonly limit?: number;
  readonly offset?: number;
}

/** Maps a task read to a corpus row, including its primary domain and capability keys. */
export function corpusTaskFromWire(
  wire: z.infer<typeof taskReadWireSchema>,
): CorpusTask {
  return {
    id: wire.task_id,
    org: wire.org,
    contributorId: wire.contributor_id,
    name: wire.name,
    title: wire.title,
    domain: wire.domain,
    category: wire.category,
    difficulty: wire.difficulty,
    state: wire.state,
    version: wire.version,
    digest: wire.digest,
    tags: wire.tags,
    appSlugs: wire.app_slugs,
    createdAt: wire.created_at,
    provenance: wire.provenance,
    primaryDomainKey: wire.domains.find((term) => term.primary)?.key ?? null,
    primaryCapabilityKey:
      wire.capabilities.find((term) => term.primary)?.key ?? null,
    visibility: wire.visibility,
    sourceBenchmark: wire.source_benchmark ?? null,
    isFork: wire.forked_from_digest !== null,
    forkOrigin: forkOriginFromWire(wire.fork_origin),
    ...(wire.member_counts ? { memberCounts: {
      runCount: wire.member_counts.run_count, gradedTrialCount: wire.member_counts.graded_trial_count,
    } } : {}),
    ...(wire.run_readiness
      ? {
          runReadiness: {
            runnable: wire.run_readiness.runnable,
            admission: wire.run_readiness.admission,
            reason: wire.run_readiness.reason ?? null,
          },
        }
      : {}),
  };
}

/**
 * One page of the canonical corpus.
 *
 * `provenance=benchmark_reference` is the filter that names it: every task a
 * canonical dataset import publishes carries that provenance, and those rows
 * are visible to every principal. Search and domain are the server's own
 * filters, so the `total` beside them stays truthful — a client-side filter
 * that disagreed with the count would be worse than no filter.
 */
export async function fetchCorpusTaskPage(
  query: CorpusQuery = {},
  signal?: AbortSignal,
): Promise<CorpusTaskPage> {
  const limit = query.limit ?? 50;
  const offset = query.offset ?? 0;
  // TODO(PR 80): add `visibility=benchmark` here alongside the provenance
  // filter, and to the served-facets query, so chip
  // counts and list counts stay equal.
  const params = new URLSearchParams({
    provenance: BENCHMARK_PROVENANCE,
    limit: String(limit),
    offset: String(offset),
  });
  if (query.q) params.set("q", query.q);
  if (query.domain) params.set("domain", query.domain);
  if (query.category) params.set("category", query.category);
  if (query.datasetId) params.set("dataset_id", query.datasetId);
  if (query.datasetId && query.includeMemberCounts) params.set("include_member_counts", "true");

  const wire = taskPageWireSchema.parse(
    await datasetJson(`/tasks?${params.toString()}`, signal),
  );
  if (wire.offset !== offset || wire.limit !== limit) {
    throw new Error("Corpus page does not match the requested window");
  }
  return {
    items: wire.items.map(corpusTaskFromWire),
    total: wire.total,
    limit: wire.limit,
    offset: wire.offset,
  };
}

/** One page of the caller's own task versions, filtered as `GET /tasks` filters them,
 * as corpus rows so they carry each version's digest and run readiness. */
export async function fetchOwnTaskPage(
  query: {
    readonly contributorId: string;
    readonly provenance: TaskProvenance;
    readonly forked?: boolean;
    readonly limit: number;
    readonly offset: number;
  },
  signal?: AbortSignal,
): Promise<CorpusTaskPage> {
  const params = new URLSearchParams({
    contributor_id: query.contributorId,
    provenance: query.provenance,
    limit: String(query.limit),
    offset: String(query.offset),
  });
  if (query.forked !== undefined) params.set("forked", String(query.forked));
  return taskRows(params, query, signal);
}

/** One page of the private tasks other members made in the caller's shared organization. */
export async function fetchOrganizationTaskPage(
  window: { readonly limit: number; readonly offset: number },
  signal?: AbortSignal,
): Promise<CorpusTaskPage> {
  const params = new URLSearchParams({ organization: "true", limit: String(window.limit), offset: String(window.offset) });
  return taskRows(params, window, signal);
}

/** The page of corpus rows `GET /tasks` answers *params* with, checked against the *window* asked for. */
async function taskRows(
  params: URLSearchParams,
  window: { readonly limit: number; readonly offset: number },
  signal?: AbortSignal,
): Promise<CorpusTaskPage> {
  const wire = taskPageWireSchema.parse(
    await datasetJson(`/tasks?${params.toString()}`, signal),
  );
  if (wire.offset !== window.offset || wire.limit !== window.limit) {
    throw new Error("Task page does not match the requested window");
  }
  return {
    items: wire.items.map(corpusTaskFromWire),
    total: wire.total,
    limit: wire.limit,
    offset: wire.offset,
  };
}

const publicationTaskPageWireSchema = z.object({
  items: z.array(z.object({ ordinal: z.number().int(), task: taskReadWireSchema })),
  total: z.number().int(),
  limit: z.number().int(),
  offset: z.number().int(),
});

/** One page of a publication's tasks in its corpus order (membership ordinal). */
export async function fetchPublicationTaskPage(
  datasetId: string,
  window: { readonly limit: number; readonly offset: number },
  signal?: AbortSignal,
): Promise<CorpusTaskPage> {
  const params = new URLSearchParams({
    limit: String(window.limit),
    offset: String(window.offset),
  });
  const wire = publicationTaskPageWireSchema.parse(
    await datasetJson(
      `/datasets/${encodeURIComponent(datasetId)}/tasks?${params.toString()}`,
      signal,
    ),
  );
  return {
    items: wire.items.map((item) => corpusTaskFromWire(item.task)),
    total: wire.total,
    limit: wire.limit,
    offset: wire.offset,
  };
}

/* ── taxonomy facets ──────────────────────────────────────────────────── */

export type TaxonomyField = "domain" | "category";

export interface TaxonomyFacet {
  readonly value: string;
  readonly taskCount: number;
}

export interface TaxonomyFacets {
  readonly items: readonly TaxonomyFacet[];
  readonly total: number;
  /** True when the tally was derived client-side rather than served. */
  readonly derived: boolean;
  /** True when the derived walk hit its page cap and the tally is partial. */
  readonly truncated: boolean;
}

const facetWireSchema = z.object({
  // The server's field is `values` ({field, values, total}); the first draft
  // guessed `items` and the live page threw a ZodError while every mocked test
  // stayed green -- which is why this schema is now exercised by a live probe
  // fixture matching the real payload.
  values: z.array(
    z.object({
      value: z.string().min(1),
      count: z.number().int().nonnegative(),
    }),
  ),
  total: z.number().int().nonnegative(),
});

/** The server's own ceiling (`settings.max_page_size`); asking for more is refused. */
const MAX_PAGE = 200;
/** 480 tasks is three pages. The cap bounds a corpus that outgrows the walk. */
const MAX_DERIVED_PAGES = 10;

/**
 * Tally `domain` by paging through `scope` at the server's own page ceiling.
 *
 * Shared by the global derived fallback and the per-benchmark tally below —
 * same walk, different `scope`. Bounded by `MAX_DERIVED_PAGES` either way.
 */
async function deriveTaxonomyFacetsByWalking(
  scope: CorpusQuery,
  field: TaxonomyField,
  signal?: AbortSignal,
): Promise<TaxonomyFacets> {
  const counts = new Map<string, number>();
  let offset = 0;
  let total = 0;
  let truncated = false;
  for (let page = 0; page < MAX_DERIVED_PAGES; page += 1) {
    const result = await fetchCorpusTaskPage(
      { ...scope, limit: MAX_PAGE, offset },
      signal,
    );
    total = result.total;
    for (const task of result.items) {
      const value = task[field];
      if (value) counts.set(value, (counts.get(value) ?? 0) + 1);
    }
    offset += result.items.length;
    if (result.items.length === 0 || offset >= result.total) break;
    // The cap is reached only if the loop is about to run past it.
    truncated = page === MAX_DERIVED_PAGES - 1;
  }

  return {
    items: [...counts.entries()]
      .map(([value, taskCount]) => ({ value, taskCount }))
      // Task count descending is the ranking basis the index states on screen:
      // most-run would need trial visibility to widen past own-trials-only.
      .sort((a, b) => b.taskCount - a.taskCount || a.value.localeCompare(b.value)),
    total,
    derived: true,
    truncated,
  };
}

/**
 * One benchmark's taxonomy values, with a task count each.
 *
 * `GET /tasks/facets` (see `routers/tasks.py::list_task_facets`) accepts the
 * canonical dataset id, so the server tallies only that publication's own
 * membership. This prevents the old crossed-count bug where a global value
 * count appeared beside whichever benchmark card happened to be on screen.
 * The derived corpus row has no canonical dataset id; its "one benchmark"
 * already is the whole walked corpus, so it is tallied client-side.
 */
export async function fetchBenchmarkTaxonomyFacets(
  datasetId: string,
  field: TaxonomyField,
  signal?: AbortSignal,
  filters?: { readonly domain?: string; readonly category?: string },
): Promise<TaxonomyFacets> {
  const domain = field === "category" ? filters?.domain?.trim() || undefined : undefined;
  const category = field === "domain" ? filters?.category?.trim() || undefined : undefined;
  if (datasetId === DERIVED_CORPUS_ID) {
    return deriveTaxonomyFacetsByWalking(
      { ...(domain ? { domain } : {}), ...(category ? { category } : {}) },
      field,
      signal,
    );
  }
  const params = new URLSearchParams({ field, dataset_id: datasetId });
  if (domain) params.set("domain", domain);
  if (category) params.set("category", category);
  const wire = facetWireSchema.parse(
    await datasetJson(
      `/tasks/facets?${params.toString()}`,
      signal,
    ),
  );
  return {
    items: wire.values.map((item) => ({
      value: item.value,
      taskCount: item.count,
    })).sort(compareFacetCounts),
    total: wire.total,
    derived: false,
    truncated: false,
  };
}

/**
 * The qualified name of one corpus task — the `org-tag/name` string a trial
 * records as its `taskName`.
 *
 * `name` is used as-is when it already carries a `/`, matching how
 * `qualifiedSlug` treats a dataset, rather than prepending `org` a second
 * time.
 */
export function qualifiedTaskName(task: CorpusTask): string {
  return task.name.includes("/") ? task.name : `${task.org}/${task.name}`;
}

export interface BenchmarkTaskNames {
  readonly ids: ReadonlySet<string>;
  readonly names: ReadonlySet<string>;
  /** Caller-visible completed-grade run count, keyed by qualified task name. */
  readonly runCounts: ReadonlyMap<string, number>;
  readonly gradedTrialCounts?: ReadonlyMap<string, number>;
  /** The walk hit `MAX_DERIVED_PAGES`, so membership may be incomplete. */
  readonly truncated: boolean;
}

const datasetMembershipPageWireSchema = z.object({
  items: z.array(
    z.object({
      run_count: z.number().int().nonnegative(),
      graded_trial_count: z.number().int().nonnegative().optional(),
      task: taskReadWireSchema,
    }),
  ),
  total: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
});

/** One page's viewer-scoped run and graded-trial counts, batched by task id. */
export interface BenchmarkTaskCount {
  readonly taskId: string;
  readonly runCount: number;
  readonly gradedTrialCount: number;
  readonly runReadiness?: RunReadiness;
  readonly sourceBenchmark?: string | null;
  readonly forkOrigin?: ForkOrigin | null;
}

/**
 * Every task name in one benchmark, for deciding which trials belong to it.
 *
 * This exists because a benchmark's *publication org* and its *tasks' org tag
 * are different strings: `GET /datasets` serves gair's publication as
 * `org: "gair"` while its tasks are tagged `agencybench`. An earlier version
 * of this scoped trials by the publication org and would have shown gair an
 * empty Results tab over real runs. Membership is a fact the task list
 * already states, so it is read from there rather than guessed from a prefix.
 *
 * Deliberately its own walk rather than a read of the detail page's task
 * table: that table is paged at 50 and carries the user's search and taxonomy
 * filters, so its rows are a *view* of membership, never membership itself.
 *
 * Bounded by the same cap as the taxonomy tally, and says so when it hits it —
 * a silently short walk would drop trials from the tab with no tell.
 */
export async function fetchBenchmarkTaskNames(
  datasetId: string,
  signal?: AbortSignal,
): Promise<BenchmarkTaskNames> {
  const ids = new Set<string>();
  const names = new Set<string>();
  const runCounts = new Map<string, number>();
  const gradedTrialCounts = new Map<string, number>();
  let offset = 0;
  let truncated = false;
  for (let page = 0; page < MAX_DERIVED_PAGES; page += 1) {
    if (datasetId === DERIVED_CORPUS_ID) {
      const result = await fetchCorpusTaskPage(
        { limit: MAX_PAGE, offset },
        signal,
      );
      for (const task of result.items) {
        ids.add(task.id);
        names.add(qualifiedTaskName(task));
      }
      offset += result.items.length;
      if (result.items.length === 0 || offset >= result.total) break;
    } else {
      const result = datasetMembershipPageWireSchema.parse(
        await datasetJson(
          `/datasets/${encodeURIComponent(datasetId)}/tasks?limit=${MAX_PAGE}&offset=${offset}`,
          signal,
        ),
      );
      for (const item of result.items) {
        const task = corpusTaskFromWire(item.task);
        const name = qualifiedTaskName(task);
        ids.add(task.id);
        names.add(name);
        runCounts.set(name, item.run_count);
        if (item.graded_trial_count !== undefined) gradedTrialCounts.set(name, item.graded_trial_count);
      }
      offset += result.items.length;
      if (result.items.length === 0 || offset >= result.total) break;
    }
    truncated = page === MAX_DERIVED_PAGES - 1;
  }
  return { ids, names, runCounts, gradedTrialCounts, truncated };
}

/**
 * The taxonomy values the corpus covers, with a task count each.
 *
 * A domain is `tasks.domain` — APEX's vertical ("Investment Banking"), promoted
 * by `services/bundles.py:312` and filterable as `?domain=`. Nothing is
 * invented here: this counts a column the ingest already fills.
 *
 * While `GET /tasks/facets` is absent the tally is derived by walking the
 * corpus at the server's own page ceiling. Bounded, labelled on screen, and it
 * disappears the moment the endpoint exists.
 */
export async function fetchTaxonomyFacets(
  field: TaxonomyField,
  signal?: AbortSignal,
): Promise<TaxonomyFacets> {
  const payload = await proposedJson(
    // TODO(PR 80): once the visibility lane lands, send `visibility=benchmark`
    // here AND in `fetchCorpusTaskPage` below. The chip counts come from this
    // tally and the list counts from that query, so a filter added to one and
    // not the other makes "Investment Banking · 37" disagree with the 37 rows
    // the page then shows.
    `/tasks/facets?field=${field}&provenance=${BENCHMARK_PROVENANCE}`,
    signal,
    // UUID route swallow: while `/tasks/facets` does not exist, FastAPI matches
    // the request against `GET /tasks/{task_id}` (`routers/tasks.py:167`),
    // "facets" fails UUID validation, and the response is 422 rather than 404.
    // Scoped to this probe: a 422 anywhere else is a real validation error.
    FACETS_ROUTE_ABSENT,
  );
  if (payload !== undefined) {
    const wire = facetWireSchema.parse(payload);
    return {
      items: wire.values.map((item) => ({
        value: item.value,
        taskCount: item.count,
      })),
      total: wire.total,
      derived: false,
      truncated: false,
    };
  }

  return deriveTaxonomyFacetsByWalking({}, field, signal);
}

/* ── one task's contents ──────────────────────────────────────────────── */

export interface ManifestEntry {
  readonly path: string;
  readonly directory: boolean;
  readonly sizeBytes: number | null;
  readonly digest: string | null;
  /** `0644` or `0755`; null when the server does not promote it. */
  readonly mode: string | null;
}

export const manifestEntryWireSchema = z.object({
  path: z.string().min(1),
  directory: z.boolean(),
  size_bytes: z.number().int().nonnegative().nullable(),
  digest: z.string().nullable(),
  mode: z.string().nullable().default(null),
});

const manifestWireSchema = z.object({
  entries: z.array(manifestEntryWireSchema),
  total: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
});

const TASK_MANIFEST_PAGE_SIZE = 500;

export function manifestEntryFromWire(entry: z.infer<typeof manifestEntryWireSchema>): ManifestEntry {
  return {
    path: entry.path,
    directory: entry.directory,
    sizeBytes: entry.size_bytes,
    digest: entry.digest,
    mode: entry.mode,
  };
}

function manifestEntriesFromWire(page: z.infer<typeof manifestWireSchema>): ManifestEntry[] {
  return page.entries.map(manifestEntryFromWire);
}

/**
 * The task's layer manifest — paths, sizes, modes, digests.
 *
 * Nothing is downloaded to render it: a task's contents are fully described by
 * the manifest, which is the whole reason browsing 480 tasks is cheap.
 *
 * `undefined` while `GET /tasks/{id}/tree` is absent. The draft analogue
 * (`GET /authoring/drafts/{id}/tree`) is exactly this shape minus `mode`.
 */
export async function fetchTaskManifest(
  taskId: string,
  signal?: AbortSignal,
): Promise<readonly ManifestEntry[] | undefined> {
  const path = `/tasks/${encodeURIComponent(taskId)}/tree`;
  const payload = await proposedJson(
    `${path}?limit=${TASK_MANIFEST_PAGE_SIZE}&offset=0`,
    signal,
  );
  if (payload === undefined) return undefined;
  const first = manifestWireSchema.parse(payload);
  if (first.offset !== 0 || first.limit !== TASK_MANIFEST_PAGE_SIZE) {
    throw new DatasetRequestError("Task manifest page does not match the requested window", 502);
  }
  const entries = manifestEntriesFromWire(first);
  while (entries.length < first.total) {
    const nextOffset = entries.length;
    const next = manifestWireSchema.parse(await datasetJson(
      `${path}?limit=${TASK_MANIFEST_PAGE_SIZE}&offset=${nextOffset}`,
      signal,
    ));
    if (
      next.offset !== nextOffset ||
      next.limit !== TASK_MANIFEST_PAGE_SIZE ||
      next.total !== first.total ||
      next.entries.length === 0
    ) {
      throw new DatasetRequestError("Task manifest changed during pagination", 502);
    }
    entries.push(...manifestEntriesFromWire(next));
  }
  if (entries.length !== first.total) {
    throw new DatasetRequestError("Task manifest pagination exceeded its total", 502);
  }
  return entries;
}

export interface TaskFile {
  readonly path: string;
  readonly content: string;
  readonly digest: string;
  readonly sizeBytes: number;
  readonly mode: string;
}

export const taskFileWireSchema = z.object({
  path: z.string().min(1),
  content: z.string(),
  digest: z.string(),
  size_bytes: z.number().int().nonnegative(),
  mode: z.string(),
});

/** One bounded UTF-8 file, authorized through its published task manifest. */
export async function fetchTaskFile(
  taskId: string,
  path: string,
  signal?: AbortSignal,
): Promise<TaskFile> {
  const query = new URLSearchParams({ path });
  const payload = await datasetJson(
    `/tasks/${encodeURIComponent(taskId)}/file?${query}`,
    signal,
  );
  return taskFileFromWire(taskFileWireSchema.parse(payload));
}

/** One bounded file's wire form, mapped to the client's names. */
export function taskFileFromWire(file: z.infer<typeof taskFileWireSchema>): TaskFile {
  return {
    path: file.path,
    content: file.content,
    digest: file.digest,
    sizeBytes: file.size_bytes,
    mode: file.mode,
  };
}

/** Build the authenticated download URL for a task version's archive. */
export function taskArchiveUrl(taskId: string): string {
  return `${API_BASE_URL}/tasks/${encodeURIComponent(taskId)}/archive`;
}

/* ── a task's runs ────────────────────────────────────────────────────── */

/** Where a run came from, and therefore which trace surface reads it. */
export type RunSource = "corpus" | "api";

export interface TaskRun {
  readonly trialId: string;
  readonly agent: string;
  readonly model: string | null;
  /** The task version it ran on; null when no API row names a corpus run's task (TrialRead.task_version). */
  readonly taskVersion: number | null;
  /** Null is a void trial. It is drawn as a dash, never as a failing 0.00. */
  readonly reward: number | null;
  /** The dimension `reward` was read from; not `reward` when the verifier wrote none (TrialRead.reward_dimension). */
  readonly rewardDimension?: string | null;
  /** Whether the task's pass measure marks the trial solved; null when unknown (TrialRead.solved). */
  readonly solved?: boolean | null;
  /** The launch's declared result role and saved preference counts; null when no run group launched it. */
  readonly humanPreference?: HumanPreference | null;
  readonly stepCount: number | null;
  readonly toolCallCount: number | null;
  readonly durationMs: number | null;
  readonly retainedMetrics?: RetainedMetrics | null;
  readonly costUsd: number | null;
  readonly exceptionType: string | null;
  /** 166: `failed` when the platform classified the attempt as failed
      before scoring; `reward` is then never a score. */
  readonly attemptOutcome?: "failed" | null;
  readonly attemptFailure?: AttemptFailure | null;
  /** Null while the trial has not started (queued). */
  readonly startedAt: string | null;
  /** Null while the trial is still running. */
  readonly finishedAt: string | null;
  readonly source: RunSource;
  readonly canAnalyze: boolean;
  /** The run (job) the trial belongs to, which GE analyze reads; null for a corpus trial. */
  readonly jobId?: string | null;
  /** Who launched the run; GE analyze launches only for them or an admin. */
  readonly submittedBy?: string | null;
  /** The run's job status, for a viewer who may read the job; null where the list does not say. */
  readonly jobStatus?: string | null;
  /** Whether a Harbor analysis of the trial is pending or running; null where the list does not say. */
  readonly analysisRunning?: boolean | null;
  /** False where the list says the job's analysis history would be refused. */
  readonly analysisHistoryReadable?: boolean | null;
  /** The route that reads this run's trajectory. */
  readonly href: string;
}

/** One merged default listing of visible task runs. */
export interface TaskRuns {
  readonly items: readonly TaskRun[];
}

/** One bounded API page; cursor metadata remains independent of eligible rows. */
export interface TaskRunsPage extends TaskRuns {
  readonly total: number;
  readonly limit: number;
  readonly offset: number;
}

function millisBetween(startedAt: string | null, finishedAt: string | null) {
  if (!startedAt || !finishedAt) return null;
  return Date.parse(finishedAt) - Date.parse(startedAt);
}

/** Orders runs newest start first, a run that has not started last; ties keep their read order. */
function newestFirst(a: TaskRun, b: TaskRun) {
  if (a.startedAt === b.startedAt) return 0;
  if (a.startedAt === null) return 1;
  if (b.startedAt === null) return -1;
  return Date.parse(b.startedAt) - Date.parse(a.startedAt);
}

/** Orders a sharing page by agent name, as that read always did. */
function byAgent(a: TaskRun, b: TaskRun) {
  return a.agent.localeCompare(b.agent);
}

const TASK_RUN_PAGE_SIZE = 50;

interface TaskRunReadPage<Item> {
  readonly items: readonly Item[];
  readonly total: number;
  readonly limit: number;
  readonly offset: number;
}

/** The API's overlapping page boundary moved while reading the history. */
export class TaskRunBoundaryError extends Error {
  /** Give the Runs error view consistent copy when the reader can try again. */
  constructor() {
    super("Task run history changed while loading");
  }
}

/** Reads and validates one window of trials or task versions. */
async function readTaskRunPage<Item>(
  path: string,
  schema: z.ZodType<TaskRunReadPage<Item>>,
  offset: number,
  signal?: AbortSignal,
): Promise<TaskRunReadPage<Item>> {
  const separator = path.includes("?") ? "&" : "?";
  const page = schema.parse(await datasetJson(
    `${path}${separator}limit=${TASK_RUN_PAGE_SIZE}&offset=${offset}`,
    signal,
  ));
  if (page.offset !== offset || page.limit > TASK_RUN_PAGE_SIZE || page.items.length > page.limit) {
    throw new Error("Invalid task runs page");
  }
  return page;
}

/** Walks successive visible pages and fails the load when their windows disagree. */
async function readAllTaskRunPages<Item>(
  path: string,
  schema: z.ZodType<TaskRunReadPage<Item>>,
  rowId: (item: Item) => string,
  signal: AbortSignal,
): Promise<Item[]> {
  const items: Item[] = [];
  const seen = new Set<string>();
  let total: number | undefined;
  let boundary: string | undefined;
  for (;;) {
    signal.throwIfAborted();
    const overlap = boundary === undefined ? 0 : 1;
    const page = await readTaskRunPage(path, schema, items.length - overlap, signal);
    const first = page.items[0];
    const newItems = page.items.slice(overlap);
    total ??= page.total;
    const nextOffset = items.length + newItems.length;
    for (const item of newItems) seen.add(rowId(item));
    if (boundary !== undefined && (first === undefined || rowId(first) !== boundary)) {
      throw new TaskRunBoundaryError();
    }
    if (
      page.total !== total || seen.size !== nextOffset || nextOffset > total ||
      (newItems.length === 0 && nextOffset < total)
    ) {
      throw new Error("Task run history changed while loading");
    }
    items.push(...newItems);
    if (nextOffset === total) return items;
    // Overlap one row to detect a moved boundary even when the total is unchanged.
    boundary = page.limit > 1 ? rowId(items[items.length - 1]) : undefined;
  }
}

/** Maps one API trial to the rows shared by the task page and sharing picker. */
function taskRunFromTrial(trial: z.infer<typeof trialWireSchema>): TaskRun {
  return {
    trialId: trial.trial_id,
    agent: trial.agent_name,
    model: trial.model_name,
    taskVersion: trial.task_version,
    reward: trial.reward,
    rewardDimension: trial.reward_dimension,
    solved: trial.solved,
    humanPreference: humanPreferenceFromWire(trial.human_preference),
    jobId: trial.job_id,
    submittedBy: trial.submitted_by,
    jobStatus: trial.job_status,
    analysisRunning: trial.analysis_running,
    analysisHistoryReadable: trial.analysis_history_readable,
    stepCount: null,
    toolCallCount: null,
    durationMs: millisBetween(trial.started_at, trial.finished_at),
    retainedMetrics: trial.retained_metrics,
    costUsd: trial.cost_usd,
    exceptionType: trial.exception_type,
    attemptOutcome: trial.attempt_outcome ?? null,
    attemptFailure: trial.attempt_failure ?? null,
    startedAt: trial.started_at,
    finishedAt: trial.finished_at,
    source: "api",
    canAnalyze: trial.can_analyze,
    href: `/trials/${trial.trial_id}`,
  };
}

/** Joins bundled runs only to versions the task API confirmed this viewer may read. */
async function taskCorpusRuns(
  versions: readonly z.infer<typeof taskReadWireSchema>[],
  trials: readonly z.infer<typeof trialWireSchema>[],
  signal?: AbortSignal,
): Promise<TaskRun[]> {
  const entries = listCorpusTrials();
  const bundledIds = new Set(entries.map((entry) => entry.taskId));
  const bundledDigests = new Set(entries.map((entry) => entry.taskDigest));
  const readable = new Map<string, Pick<CorpusTask, "digest" | "version">>(
    versions.map((version) => [version.task_id, version]),
  );
  const projected = new Map<string, number>();
  const unconfirmed = new Set<string>();
  // The trial list projects returned forks onto their parent family's version.
  for (const { task_id: id, task_digest: digest, task_version: version } of trials) {
    if (id === null) continue;
    if (version !== null && !projected.has(id)) projected.set(id, version);
    if (!readable.has(id) && (bundledIds.has(id) || (digest !== null && bundledDigests.has(digest)))) {
      unconfirmed.add(id);
    }
  }
  // A viewer can own a trial for an unreadable task version.
  // Imported aliases can share a digest while requiring separate ID checks.
  const attempt = new AbortController();
  const readSignal = signal ? AbortSignal.any([signal, attempt.signal]) : attempt.signal;
  // Review finding declined (PR #3283): candidate IDs come from visible trials.
  // Each ID gets one confirmation, and a rejection cancels pending sibling reads.
  // Code rule 12 requires a dated incident before adding a cap.
  const confirmed = await Promise.all([...unconfirmed].map((id) => readCorpusRunVersion(id, readSignal)))
    .catch((error: unknown) => {
      attempt.abort();
      throw error;
    });
  for (const version of confirmed) {
    if (version) readable.set(version.id, version);
  }
  const labels = new Map<string, number>();
  for (const [id, version] of readable) {
    const label = projected.get(id) ?? version.version;
    labels.set(id, label);
    labels.set(version.digest, label);
  }
  return entries.flatMap((entry): TaskRun[] => {
    const taskVersion = labels.get(entry.taskId ?? entry.taskDigest ?? "");
    if (taskVersion === undefined) return [];
    return [{
      trialId: entry.id,
      agent: entry.agent,
      model: entry.model,
      taskVersion,
      reward: entry.reward,
      stepCount: entry.stepCount,
      toolCallCount: entry.toolCallCount,
      durationMs: millisBetween(entry.startedAt, entry.finishedAt),
      costUsd: entry.costUsd,
      exceptionType: entry.exceptionType,
      attemptOutcome: null,
      attemptFailure: null,
      startedAt: entry.startedAt,
      finishedAt: entry.finishedAt,
      source: "corpus",
      canAnalyze: false,
      href: `/bench/${entry.id}`,
    }];
  });
}

/** Confirm an out-of-list task version before using it to select bundled runs. */
async function readCorpusRunVersion(taskId: string, signal?: AbortSignal): Promise<CorpusTask | null> {
  try {
    const version = await fetchCorpusTask(taskId, signal);
    if (version.id !== taskId) throw new Error("Invalid task version read");
    return version;
  } catch (error) {
    if (error instanceof DatasetRequestError && (error.status === 403 || error.status === 404)) return null;
    throw error;
  }
}

type TaskRunFamily = Pick<Task, "id" | "org" | "name">;
type SharingTaskRunArgs = [
  taskId: string,
  taskDigest: string | null,
  signal: AbortSignal | undefined,
  page: { offset: number },
];

/** Reads one exact-version API page for manual sharing selection. */
export function fetchTaskRuns(...args: SharingTaskRunArgs): Promise<TaskRunsPage>;
/** Reads the visible history of every version for the task page. */
export function fetchTaskRuns(task: TaskRunFamily, signal?: AbortSignal): Promise<TaskRuns>;
/** Reads either the complete family history or one exact-version sharing page. */
export async function fetchTaskRuns(
  ...args: SharingTaskRunArgs | [task: TaskRunFamily, signal?: AbortSignal]
): Promise<TaskRuns | TaskRunsPage> {
  if (args.length === 4) {
    const [taskId, , signal, { offset }] = args;
    const wire = await readTaskRunPage(
      `/trials?task_id=${encodeURIComponent(taskId)}`,
      trialPageWireSchema,
      z.number().int().nonnegative().parse(offset),
      signal,
    );
    if (wire.items.some((trial) => trial.task_id !== taskId)) throw new Error("Invalid task trial page");
    return { ...wire, items: wire.items.map(taskRunFromTrial).sort(byAgent) };
  }

  const [task, signal] = args;
  const [trials, versions] = await readTaskRunFamilyPages(task, signal).catch((error: unknown) => {
    if (!(error instanceof TaskRunBoundaryError)) throw error;
    return readTaskRunFamilyPages(task, signal);
  });
  const corpus = await taskCorpusRuns(versions, trials, signal);
  const corpusIds = new Set(corpus.map((run) => run.trialId));
  const api = trials.filter((trial) => !corpusIds.has(trial.trial_id)).map(taskRunFromTrial);
  return { items: [...corpus, ...api].sort(newestFirst) };
}

/** Walk the current trial and version windows together, cancelling both on an error. */
function readTaskRunFamilyPages(task: TaskRunFamily, signal?: AbortSignal) {
  const attempt = new AbortController();
  const readSignal = signal ? AbortSignal.any([signal, attempt.signal]) : attempt.signal;
  return Promise.all([
    readAllTaskRunPages(
      `/trials?task_id=${encodeURIComponent(task.id)}&all_versions=true`,
      trialPageWireSchema,
      (trial) => trial.trial_id,
      readSignal,
    ),
    readAllTaskRunPages(
      `/tasks/${encodeURIComponent(task.org)}/${encodeURIComponent(task.name)}/versions`,
      taskPageWireSchema,
      (version) => version.task_id,
      readSignal,
    ),
  ]).catch((error: unknown) => {
    attempt.abort();
    throw error;
  });
}

/** Read one immutable task using the same corpus projection as task selection. */
export async function fetchCorpusTask(
  taskId: string,
  signal?: AbortSignal,
): Promise<CorpusTask> {
  return corpusTaskFromWire(
    taskReadWireSchema.parse(
      await datasetJson(`/tasks/${encodeURIComponent(taskId)}`, signal),
    ),
  );
}
