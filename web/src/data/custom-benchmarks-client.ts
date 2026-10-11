import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

import { requestErrorDetail, taskReadWireSchema } from "./client";
import { corpusTaskFromWire, type CorpusTask } from "./dataset-client";

/** Tasks per `POST /forks`; the server caps a request at 50. */
export const FORK_CHUNK_SIZE = 25;

/** A refused custom benchmark or fork request, with the server's message and HTTP status. */
export class CustomBenchmarkRequestError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "CustomBenchmarkRequestError";
  }
}

/** Fetches an API path as JSON, throwing `CustomBenchmarkRequestError` on a non-2xx. */
async function benchmarkJson(path: string, init?: RequestInit): Promise<unknown> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: "GET",
    ...init,
    headers: init?.body
      ? { "content-type": "application/json", ...init.headers }
      : init?.headers,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new CustomBenchmarkRequestError(
      requestErrorDetail(payload, response.status, "Custom benchmark"),
      response.status,
    );
  }
  return payload;
}

/* ── taxonomy registry ─────────────────────────────────────────────────── */

const taxonomyWireSchema = z.object({
  version: z.string(),
  axes: z.array(
    z.object({
      axis: z.string(),
      max_selections: z.number().int().positive(),
      requires_primary: z.boolean(),
      terms: z.array(
        z.object({ key: z.string(), label: z.string(), definition: z.string() }),
      ),
    }),
  ),
});

export interface TaxonomyAxis {
  readonly axis: string;
  readonly maxSelections: number;
  readonly requiresPrimary: boolean;
  readonly terms: readonly { readonly key: string; readonly label: string }[];
}

export interface TaxonomyRegistry {
  readonly version: string;
  readonly axes: readonly TaxonomyAxis[];
}

/** The taxonomy axes and terms a custom benchmark's keys are checked against. */
export async function fetchTaxonomyRegistry(
  signal?: AbortSignal,
): Promise<TaxonomyRegistry> {
  const wire = taxonomyWireSchema.parse(
    await benchmarkJson("/custom-benchmarks/taxonomy", { signal }),
  );
  return {
    version: wire.version,
    axes: wire.axes.map((axis) => ({
      axis: axis.axis,
      maxSelections: axis.max_selections,
      requiresPrimary: axis.requires_primary,
      terms: axis.terms.map(({ key, label }) => ({ key, label })),
    })),
  };
}

/* ── benchmarks ────────────────────────────────────────────────────────── */

const benchmarkWireSchema = z.object({
  benchmark_id: z.string().uuid(),
  owner_id: z.string(),
  name: z.string(),
  description: z.string(),
  visibility: z.enum(["private", "public"]),
  domain_keys: z.array(z.string()),
  capability_keys: z.array(z.string()),
  environment_keys: z.array(z.string()),
  taxonomy_version: z.string(),
  tags: z.array(z.string()),
  task_count: z.number().int().nonnegative(),
  archived_at: z.string().datetime({ offset: true }).nullable(),
  created_at: z.string().datetime({ offset: true }),
  updated_at: z.string().datetime({ offset: true }),
});

export interface CustomBenchmarkFields {
  readonly name: string;
  readonly description: string;
  readonly domainKeys: readonly string[];
  readonly capabilityKeys: readonly string[];
  readonly environmentKeys: readonly string[];
  readonly tags: readonly string[];
}

export interface CustomBenchmark extends CustomBenchmarkFields {
  readonly benchmarkId: string;
  readonly ownerId: string;
  readonly visibility: "private" | "public";
  readonly taxonomyVersion: string;
  readonly taskCount: number;
  readonly archivedAt: string | null;
  readonly createdAt: string;
  readonly updatedAt: string;
}

/** Maps a benchmark read to its camel-cased client shape. */
function benchmarkFromWire(wire: z.infer<typeof benchmarkWireSchema>): CustomBenchmark {
  return {
    benchmarkId: wire.benchmark_id,
    ownerId: wire.owner_id,
    name: wire.name,
    description: wire.description,
    visibility: wire.visibility,
    domainKeys: wire.domain_keys,
    capabilityKeys: wire.capability_keys,
    environmentKeys: wire.environment_keys,
    taxonomyVersion: wire.taxonomy_version,
    tags: wire.tags,
    taskCount: wire.task_count,
    archivedAt: wire.archived_at,
    createdAt: wire.created_at,
    updatedAt: wire.updated_at,
  };
}

/** The snake-cased create or update body for the benchmark's fields. */
function fieldsBody(fields: CustomBenchmarkFields) {
  return {
    name: fields.name,
    description: fields.description,
    domain_keys: fields.domainKeys,
    capability_keys: fields.capabilityKeys,
    environment_keys: fields.environmentKeys,
    tags: fields.tags,
  };
}

const benchmarkPageWireSchema = z.object({
  items: z.array(benchmarkWireSchema),
  total: z.number().int().nonnegative(),
});

/** Every one of the caller's live benchmarks, read page by page; nobody else's ever appear. */
export async function fetchCustomBenchmarks(
  signal?: AbortSignal,
): Promise<readonly CustomBenchmark[]> {
  const benchmarks: CustomBenchmark[] = [];
  for (;;) {
    const params = new URLSearchParams({ limit: "200", offset: String(benchmarks.length) });
    const page = benchmarkPageWireSchema.parse(
      await benchmarkJson(`/custom-benchmarks?${params}`, { signal }),
    );
    benchmarks.push(...page.items.map(benchmarkFromWire));
    if (page.items.length === 0 || benchmarks.length >= page.total) return benchmarks;
  }
}

/** One of the caller's custom benchmarks; another owner's id reads as 404. */
export async function fetchCustomBenchmark(
  benchmarkId: string,
  signal?: AbortSignal,
): Promise<CustomBenchmark> {
  return benchmarkFromWire(
    benchmarkWireSchema.parse(
      await benchmarkJson(`/custom-benchmarks/${benchmarkId}`, { signal }),
    ),
  );
}

/** Creates an empty private benchmark; tasks join it only by being forked into it. */
export async function createCustomBenchmark(
  fields: CustomBenchmarkFields,
  signal?: AbortSignal,
): Promise<CustomBenchmark> {
  return benchmarkFromWire(
    benchmarkWireSchema.parse(
      await benchmarkJson("/custom-benchmarks", {
        method: "POST",
        signal,
        body: JSON.stringify(fieldsBody(fields)),
      }),
    ),
  );
}

/** Replaces the benchmark's name, description, taxonomy keys and tags. */
export async function updateCustomBenchmark(
  benchmarkId: string,
  fields: CustomBenchmarkFields,
): Promise<CustomBenchmark> {
  return benchmarkFromWire(
    benchmarkWireSchema.parse(
      await benchmarkJson(`/custom-benchmarks/${benchmarkId}`, {
        method: "PATCH",
        body: JSON.stringify(fieldsBody(fields)),
      }),
    ),
  );
}

/** Archives the benchmark and returns it as the server now reads it. */
export async function archiveCustomBenchmark(
  benchmarkId: string,
): Promise<CustomBenchmark> {
  return benchmarkFromWire(
    benchmarkWireSchema.parse(
      await benchmarkJson(`/custom-benchmarks/${benchmarkId}/archive`, {
        method: "POST",
      }),
    ),
  );
}

/* ── members ───────────────────────────────────────────────────────────── */

const memberPageWireSchema = z.object({
  items: z.array(
    z.object({
      ordinal: z.number().int().nonnegative(),
      run_count: z.number().int().nonnegative(),
      task: taskReadWireSchema,
    }),
  ),
  total: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
});

export interface CustomBenchmarkMember {
  readonly ordinal: number;
  readonly runCount: number;
  readonly task: CorpusTask;
}

export interface CustomBenchmarkMemberPage {
  readonly items: readonly CustomBenchmarkMember[];
  readonly total: number;
  readonly limit: number;
  readonly offset: number;
}

/** One page of the benchmark's members in saved order, each with its graded run count. */
export async function fetchCustomBenchmarkMembers(
  benchmarkId: string,
  page: { readonly limit?: number; readonly offset?: number } = {},
  signal?: AbortSignal,
): Promise<CustomBenchmarkMemberPage> {
  const params = new URLSearchParams({
    limit: String(page.limit ?? 500),
    offset: String(page.offset ?? 0),
  });
  const wire = memberPageWireSchema.parse(
    await benchmarkJson(`/custom-benchmarks/${benchmarkId}/tasks?${params}`, {
      signal,
    }),
  );
  return {
    items: wire.items.map((item) => ({
      ordinal: item.ordinal,
      runCount: item.run_count,
      task: corpusTaskFromWire(item.task),
    })),
    total: wire.total,
    limit: wire.limit,
    offset: wire.offset,
  };
}

/**
 * Posts the whole list in its new order; a member left out is removed. The
 * server refuses (409) when its members are no longer `expectedTaskIds`.
 */
export async function setCustomBenchmarkOrder(
  benchmarkId: string,
  taskIds: readonly string[],
  expectedTaskIds: readonly string[],
): Promise<void> {
  await benchmarkJson(`/custom-benchmarks/${benchmarkId}/tasks`, {
    method: "PUT",
    body: JSON.stringify({ task_ids: taskIds, expected_task_ids: expectedTaskIds }),
  });
}

/* ── rounds ────────────────────────────────────────────────────────────── */

const judgeWireSchema = z.object({
  backend: z.string(),
  model: z.string().nullish(),
  effort: z.string().nullish(),
});

const roundsWireSchema = z.object({
  benchmark_id: z.string(),
  rounds: z.array(
    z.object({
      group_id: z.string(),
      created_at: z.string(),
      running: z.boolean(),
      task_count: z.number().int(),
      tasks: z.array(
        z.object({
          key: z.string(),
          task_id: z.string(),
          version: z.number().int(),
          digest: z.string(),
        }),
      ),
      columns: z.array(
        z.object({
          config_digest: z.string(),
          harness: z.string(),
          harness_version: z.string().nullish(),
          model_name: z.string().nullish(),
          reasoning_effort: z.string().nullish(),
          judges: z.array(judgeWireSchema),
          task_default_judge: z.boolean(),
          mean_reward: z.number().nullish(),
          scored_task_count: z.number().int(),
          best: z.boolean(),
        }),
      ),
      cells: z.array(
        z.object({
          task_id: z.string(),
          config_digest: z.string(),
          mean_reward: z.number().nullable(),
          trial_count: z.number().int(),
          error_count: z.number().int(),
          best: z.boolean(),
        }),
      ),
    }),
  ),
});

export interface RoundJudge {
  readonly backend: string;
  readonly model: string | null;
  readonly effort: string | null;
}

/** One evaluation config a round ran under, with its mean over the tasks it scored. */
export interface RoundColumn {
  readonly configDigest: string;
  readonly harness: string;
  readonly harnessVersion: string | null;
  readonly modelName: string | null;
  readonly reasoningEffort: string | null;
  /** Every judge its tasks ran under; null stands for a task's own default judge. */
  readonly judges: readonly (RoundJudge | null)[];
  readonly meanReward: number | null;
  readonly scoredTaskCount: number;
  readonly best: boolean;
}

/** One task version's mean under one config; null when its trials scored nothing. */
export interface RoundCell {
  readonly taskId: string;
  readonly configDigest: string;
  readonly meanReward: number | null;
  readonly trialCount: number;
  readonly errorCount: number;
  readonly best: boolean;
}

/** One run group over the benchmark: the versions it ran and each config's scores;
 * `tasks` holds the first rows of `taskCount`, and column means cover every task. */
export interface BenchmarkRound {
  readonly groupId: string;
  readonly createdAt: string;
  /** True while a task is still going or may yet be retried: its scores can change. */
  readonly running: boolean;
  readonly taskCount: number;
  readonly tasks: readonly { key: string; taskId: string; version: number; digest: string }[];
  readonly columns: readonly RoundColumn[];
  readonly cells: readonly RoundCell[];
}

/** The benchmark's newest rounds, newest first. */
export async function fetchBenchmarkRounds(
  benchmarkId: string,
  signal?: AbortSignal,
): Promise<readonly BenchmarkRound[]> {
  const wire = roundsWireSchema.parse(
    await benchmarkJson(`/custom-benchmarks/${encodeURIComponent(benchmarkId)}/rounds`, {
      signal,
    }),
  );
  return wire.rounds.map((round) => ({
    groupId: round.group_id,
    createdAt: round.created_at,
    running: round.running,
    taskCount: round.task_count,
    tasks: round.tasks.map((task) => ({
      key: task.key,
      taskId: task.task_id,
      version: task.version,
      digest: task.digest,
    })),
    columns: round.columns.map((column) => ({
      configDigest: column.config_digest,
      harness: column.harness,
      harnessVersion: column.harness_version ?? null,
      modelName: column.model_name ?? null,
      reasoningEffort: column.reasoning_effort ?? null,
      judges: [
        ...column.judges.map((judge) => ({
          backend: judge.backend,
          model: judge.model ?? null,
          effort: judge.effort ?? null,
        })),
        ...(column.task_default_judge ? [null] : []),
      ],
      meanReward: column.mean_reward ?? null,
      scoredTaskCount: column.scored_task_count,
      best: column.best,
    })),
    cells: round.cells.map((cell) => ({
      taskId: cell.task_id,
      configDigest: cell.config_digest,
      meanReward: cell.mean_reward,
      trialCount: cell.trial_count,
      errorCount: cell.error_count,
      best: cell.best,
    })),
  }));
}

/* ── forks ─────────────────────────────────────────────────────────────── */

const forkResultWireSchema = z.object({
  forks: z.array(taskReadWireSchema),
  benchmark: benchmarkWireSchema.nullable(),
});

export type ForkTarget =
  | { readonly kind: "none" }
  | { readonly kind: "existing"; readonly benchmarkId: string }
  | { readonly kind: "new"; readonly fields: CustomBenchmarkFields };

export interface ForkResult {
  readonly forks: readonly CorpusTask[];
  readonly benchmark: CustomBenchmark | null;
}

/** Forks up to one request's worth of tasks, optionally into an existing or new benchmark. */
export async function forkTasks(
  taskIds: readonly string[],
  target: ForkTarget,
  signal?: AbortSignal,
): Promise<ForkResult> {
  const wire = forkResultWireSchema.parse(
    await benchmarkJson("/forks", {
      method: "POST",
      signal,
      body: JSON.stringify({
        task_ids: taskIds,
        ...(target.kind === "existing" ? { benchmark_id: target.benchmarkId } : {}),
        ...(target.kind === "new" ? { new_benchmark: fieldsBody(target.fields) } : {}),
      }),
    }),
  );
  return {
    forks: wire.forks.map(corpusTaskFromWire),
    benchmark: wire.benchmark ? benchmarkFromWire(wire.benchmark) : null,
  };
}

export interface ForkProgress {
  readonly forks: readonly CorpusTask[];
  readonly benchmark: CustomBenchmark | null;
}

/**
 * A chunk failed; `progress` holds what earlier chunks committed, `remaining` starts at it.
 * `refused` is true only for a 4xx; with no answer or a 5xx the chunk may have committed.
 */
export class ForkChunkError extends Error {
  readonly refused: boolean;

  constructor(
    readonly cause: Error,
    readonly progress: ForkProgress,
    readonly remaining: readonly string[],
    readonly failedChunk: readonly string[],
  ) {
    super(cause.message);
    this.name = "ForkChunkError";
    this.refused =
      cause instanceof CustomBenchmarkRequestError && cause.status >= 400 && cause.status < 500;
  }
}

/**
 * Forks in sequential chunks. Only the first chunk may create a benchmark;
 * every later chunk targets the id it returned, so a retry never makes two.
 */
export async function forkInChunks(
  taskIds: readonly string[],
  target: ForkTarget,
  onProgress: (progress: ForkProgress) => void = () => undefined,
  prior: ForkProgress = { forks: [], benchmark: null },
  signal?: AbortSignal,
): Promise<ForkProgress> {
  let progress = prior;
  for (let start = 0; start < taskIds.length; start += FORK_CHUNK_SIZE) {
    const chunk = taskIds.slice(start, start + FORK_CHUNK_SIZE);
    const chunkTarget: ForkTarget = progress.benchmark
      ? { kind: "existing", benchmarkId: progress.benchmark.benchmarkId }
      : target;
    try {
      const result = await forkTasks(chunk, chunkTarget, signal);
      progress = {
        forks: [...progress.forks, ...result.forks],
        benchmark: result.benchmark ?? progress.benchmark,
      };
    } catch (error) {
      throw new ForkChunkError(
        error instanceof Error ? error : new Error(String(error)),
        progress,
        taskIds.slice(start),
        chunk,
      );
    }
    onProgress(progress);
  }
  return progress;
}

/* ── prefill ───────────────────────────────────────────────────────────── */

/** The most common key, ties going to the first seen; null when none is set. */
function mostFrequent(keys: readonly (string | null | undefined)[]): string | null {
  const counts = new Map<string, number>();
  for (const key of keys) if (key) counts.set(key, (counts.get(key) ?? 0) + 1);
  let best: string | null = null;
  // Map keeps first-seen order, so a strict `>` breaks ties by table order.
  for (const [key, count] of counts) {
    if (best === null || count > (counts.get(best) ?? 0)) best = key;
  }
  return best;
}

/** The most frequent primary domain and capability, ties to the earliest row. */
export function prefillTaxonomy(
  tasks: readonly Pick<CorpusTask, "primaryDomainKey" | "primaryCapabilityKey">[],
): { readonly domainKeys: string[]; readonly capabilityKeys: string[] } {
  const domain = mostFrequent(tasks.map((task) => task.primaryDomainKey));
  const capability = mostFrequent(tasks.map((task) => task.primaryCapabilityKey));
  return {
    domainKeys: domain ? [domain] : [],
    capabilityKeys: capability ? [capability] : [],
  };
}
