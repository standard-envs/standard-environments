import { z } from "zod";

import type { BehindFork, ForkOrigin, ForkUpdatePlan, TaskState } from "@/contracts";
import { API_BASE_URL } from "@/lib/api-base";

import { forkOriginFromWire, requestErrorDetail, taskReadWireSchema } from "./client";
import { corpusTaskFromWire, type CorpusTask, type RunReadiness } from "./dataset-client";
import { normalizeTaxonomyRegistry, taxonomyWireSchema, type TaxonomyAxis, type TaxonomyRegistry } from "./taxonomy-registry";

/** Tasks per `POST /forks`; the server caps a request at 50. */
export const FORK_CHUNK_SIZE = 25;

/** A refused custom benchmark or fork request with the server's message, status and optional code. */
export class CustomBenchmarkRequestError extends Error {
  /** Keeps the API's error information alongside the display message. */
  constructor(
    message: string,
    readonly status: number,
    readonly code?: string,
  ) {
    super(message);
    this.name = "CustomBenchmarkRequestError";
  }
}

/** Fetches an API path as JSON, throwing `CustomBenchmarkRequestError` on a non-2xx. */
export async function fetchCustomBenchmarkJson(path: string, init?: RequestInit): Promise<unknown> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: "GET",
    ...init,
    headers: init?.body
      ? { "content-type": "application/json", ...init.headers }
      : init?.headers,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const code =
      payload && typeof payload === "object" && "code" in payload && typeof payload.code === "string"
        ? payload.code
        : undefined;
    throw new CustomBenchmarkRequestError(
      requestErrorDetail(payload, response.status, "Custom benchmark"),
      response.status,
      code,
    );
  }
  return payload;
}

/* ── taxonomy registry ─────────────────────────────────────────────────── */

export type { TaxonomyAxis, TaxonomyRegistry };

/** The taxonomy axes and terms a custom benchmark's keys are checked against. */
export async function fetchTaxonomyRegistry(
  signal?: AbortSignal,
): Promise<TaxonomyRegistry> {
  const wire = taxonomyWireSchema.parse(
    await fetchCustomBenchmarkJson("/custom-benchmarks/taxonomy", { signal }),
  );
  return normalizeTaxonomyRegistry(wire);
}

/* ── benchmarks ────────────────────────────────────────────────────────── */

export const benchmarkWireSchema = z.object({
  benchmark_id: z.string().uuid(),
  owner_id: z.string(),
  owner_name: z.string().nullable().optional(),
  can_edit: z.boolean().optional(),
  can_share: z.boolean().optional(),
  can_launch: z.boolean().optional(),
  can_publish: z.boolean().optional(),
  locked: z.boolean().optional(),
  published_at: z.string().datetime({ offset: true }).nullable().optional(),
  listed_at: z.string().datetime({ offset: true }).nullable().optional(),
  listing_refreshed_at: z.string().datetime({ offset: true }).nullable().optional(),
  has_prompts: z.boolean().optional(),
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
  /** The owner's display name, shown on Community cards. */
  readonly ownerName?: string | null;
  readonly canEdit?: boolean;
  readonly canShare?: boolean;
  /** Edit access, or a published benchmark any signed-in account may run. */
  readonly canLaunch?: boolean;
  /** An admin, who may publish or unpublish it. */
  readonly canPublish?: boolean;
  /** Published, and the caller is not an admin, so its fields and members cannot change. */
  readonly locked?: boolean;
  /** When an admin published it to Community; null while private. */
  readonly publishedAt?: string | null;
  /** When an admin listed it on the public site; shown to admins only. */
  readonly listedAt?: string | null;
  /** When its public documents last refreshed; null until the first pass. */
  readonly listingRefreshedAt?: string | null;
  /** A repository keeps this benchmark and the caller may open its Prompts. */
  readonly hasPrompts?: boolean;
  readonly visibility: "private" | "public";
  readonly taxonomyVersion: string;
  readonly taskCount: number;
  readonly archivedAt: string | null;
  readonly createdAt: string;
  readonly updatedAt: string;
}

/** Maps a benchmark read to its camel-cased client shape. */
export function benchmarkFromWire(wire: z.infer<typeof benchmarkWireSchema>): CustomBenchmark {
  return {
    benchmarkId: wire.benchmark_id,
    ownerId: wire.owner_id,
    ownerName: wire.owner_name,
    canEdit: wire.can_edit,
    canShare: wire.can_share,
    canLaunch: wire.can_launch,
    canPublish: wire.can_publish,
    locked: wire.locked,
    publishedAt: wire.published_at,
    listedAt: wire.listed_at,
    listingRefreshedAt: wire.listing_refreshed_at,
    hasPrompts: wire.has_prompts,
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

/** Every benchmark the list query selects, read 200 at a time. */
async function fetchBenchmarkPages(
  query: Readonly<Record<string, string>>,
  signal?: AbortSignal,
): Promise<readonly CustomBenchmark[]> {
  const benchmarks: CustomBenchmark[] = [];
  for (;;) {
    const params = new URLSearchParams({ ...query, limit: "200", offset: String(benchmarks.length) });
    const page = benchmarkPageWireSchema.parse(
      await fetchCustomBenchmarkJson(`/custom-benchmarks?${params}`, { signal }),
    );
    benchmarks.push(...page.items.map(benchmarkFromWire));
    if (page.items.length === 0 || benchmarks.length >= page.total) return benchmarks;
  }
}

/** Read every live owned benchmark, or shared benchmark when shared is true, page by page. */
export async function fetchCustomBenchmarks(
  signal?: AbortSignal,
  shared = false,
): Promise<readonly CustomBenchmark[]> {
  return fetchBenchmarkPages(shared ? { shared: "true" } : {}, signal);
}

/** One of the caller's custom benchmarks; another owner's id reads as 404. */
export async function fetchCustomBenchmark(
  benchmarkId: string,
  signal?: AbortSignal,
): Promise<CustomBenchmark> {
  return benchmarkFromWire(
    benchmarkWireSchema.parse(
      await fetchCustomBenchmarkJson(`/custom-benchmarks/${benchmarkId}`, { signal }),
    ),
  );
}

/** One exact owned task version, as a benchmark holds it. */
export interface TaskVersionRef {
  readonly taskId: string;
  readonly digest: string;
}

/** The wire form of exact versions, in order. */
function versionsBody(tasks: readonly TaskVersionRef[]) {
  return tasks.map((task) => ({ task_id: task.taskId, digest: task.digest }));
}

/** Creates a private benchmark, empty or holding the caller's own *tasks* in order; the
 * server does both in one transaction, so a refused task leaves no empty benchmark. */
export async function createCustomBenchmark(
  fields: CustomBenchmarkFields,
  signal?: AbortSignal,
  tasks: readonly TaskVersionRef[] = [],
): Promise<CustomBenchmark> {
  const members = tasks.length > 0 ? { tasks: versionsBody(tasks) } : {};
  return benchmarkFromWire(
    benchmarkWireSchema.parse(
      await fetchCustomBenchmarkJson("/custom-benchmarks", {
        method: "POST",
        signal,
        body: JSON.stringify({ ...fieldsBody(fields), ...members }),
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
      await fetchCustomBenchmarkJson(`/custom-benchmarks/${benchmarkId}`, {
        method: "PATCH",
        body: JSON.stringify(fieldsBody(fields)),
      }),
    ),
  );
}

/** Publishes the benchmark to Community, or makes it private again; admins only. */
export async function setBenchmarkPublished(
  benchmarkId: string,
  published: boolean,
): Promise<CustomBenchmark> {
  return benchmarkFromWire(
    benchmarkWireSchema.parse(
      await fetchCustomBenchmarkJson(
        `/custom-benchmarks/${benchmarkId}/${published ? "publish" : "unpublish"}`,
        { method: "POST" },
      ),
    ),
  );
}

/** Lists a published benchmark on the public site, or takes it off; admins only. */
export async function setBenchmarkListed(
  benchmarkId: string,
  listed: boolean,
): Promise<CustomBenchmark> {
  return benchmarkFromWire(
    benchmarkWireSchema.parse(
      await fetchCustomBenchmarkJson(
        `/custom-benchmarks/${benchmarkId}/${listed ? "list" : "unlist"}`,
        { method: "POST" },
      ),
    ),
  );
}

/** Archives the benchmark and returns it as the server now reads it. */
export async function archiveCustomBenchmark(
  benchmarkId: string,
): Promise<CustomBenchmark> {
  return benchmarkFromWire(
    benchmarkWireSchema.parse(
      await fetchCustomBenchmarkJson(`/custom-benchmarks/${benchmarkId}/archive`, {
        method: "POST",
      }),
    ),
  );
}

const deletionPreviewSchema = z.object({
  preview_token: z.string(),
  expires_at: z.string().datetime({ offset: true }),
  deletable: z.number().int(),
  later: z.number().int(),
  still_running: z.number().int(),
  held_back: z.number().int(),
  last_activity_at: z.string().datetime({ offset: true }),
});

/** What one delete confirmation removes, and what waits for a later round. */
export type BenchmarkDeletionPreview = z.infer<typeof deletionPreviewSchema>;

/** Previews deleting a benchmark with its runs; nothing changes until confirmed. */
export async function previewBenchmarkDeletion(
  benchmarkId: string,
): Promise<BenchmarkDeletionPreview> {
  return deletionPreviewSchema.parse(
    await fetchCustomBenchmarkJson(`/custom-benchmarks/${benchmarkId}/delete/preview`, {
      method: "POST",
    }),
  );
}

const deletionResultSchema = z.object({
  deleted_job_ids: z.array(z.string()),
  failed_job_ids: z.array(z.string()),
  remaining: z.number().int(),
  outcome: z.enum(["deleted", "archived", "kept"]),
});

/** Deletes the previewed runs; the benchmark goes once none of its runs is left,
    is archived while some remain, or is kept if it stopped being deletable. */
export async function deleteCustomBenchmark(
  benchmarkId: string,
  previewToken: string,
): Promise<z.infer<typeof deletionResultSchema>> {
  return deletionResultSchema.parse(
    await fetchCustomBenchmarkJson(`/custom-benchmarks/${benchmarkId}/delete`, {
      method: "POST",
      body: JSON.stringify({ preview_token: previewToken }),
    }),
  );
}

/* ── members ───────────────────────────────────────────────────────────── */

const memberPageWireSchema = z.object({
  items: z.array(
    z.object({
      ordinal: z.number().int().nonnegative(),
      run_count: z.number().int().nonnegative(),
      graded_trial_count: z.number().int().nonnegative().optional(),
      can_run: z.boolean().optional(),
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
  readonly gradedTrialCount?: number;
  /** Whether the caller may run this member (`runnable_to`); Fork also needs write access. */
  readonly canRun?: boolean;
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
    await fetchCustomBenchmarkJson(`/custom-benchmarks/${benchmarkId}/tasks?${params}`, {
      signal,
    }),
  );
  return {
    items: wire.items.map((item) => ({
      ordinal: item.ordinal,
      runCount: item.run_count,
      gradedTrialCount: item.graded_trial_count,
      canRun: item.can_run,
      task: corpusTaskFromWire(item.task),
    })),
    total: wire.total,
    limit: wire.limit,
    offset: wire.offset,
  };
}

/** One visible custom member's viewer-scoped counts, runnable grant, and page facts. */
export interface CustomBenchmarkTaskCount {
  readonly taskId: string;
  readonly runCount: number;
  readonly gradedTrialCount: number;
  readonly canRun: boolean;
  readonly runReadiness?: RunReadiness;
  readonly sourceBenchmark?: string | null;
  readonly forkOrigin?: ForkOrigin | null;
}

/** Visible-page viewer facts plus optional benchmark-wide unrunnable member ids. */
export interface CustomBenchmarkTaskCounts {
  readonly items: ReadonlyMap<string, CustomBenchmarkTaskCount>;
  readonly unrunnableTaskIds: readonly string[] | null;
}

const memberCountsWireSchema = z.object({
  items: z.array(
    z.object({
      task_id: z.string().uuid(),
      run_count: z.number().int().nonnegative(),
      graded_trial_count: z.number().int().nonnegative(),
      can_run: z.boolean(),
      run_readiness: z
        .object({
          runnable: z.boolean(),
          admission: z.string(),
          reason: z.string().nullable(),
        })
        .nullable()
        .optional(),
      source_benchmark: z.string().nullable().optional(),
      fork_origin: taskReadWireSchema.shape.fork_origin.optional(),
    }),
  ),
  unrunnable_task_ids: z.array(z.string().uuid()).nullable().optional().default(null),
});

/** Fetch batched viewer facts for one visible custom member page and optional unrunnable ids. */
export async function fetchCustomBenchmarkTaskCounts(
  benchmarkId: string,
  taskIds: readonly string[],
  signal?: AbortSignal,
  includeUnrunnable = true,
): Promise<CustomBenchmarkTaskCounts> {
  const wire = memberCountsWireSchema.parse(
    await fetchCustomBenchmarkJson(`/custom-benchmarks/${benchmarkId}/tasks/counts`, {
      method: "POST",
      body: JSON.stringify({ task_ids: [...taskIds], include_unrunnable: includeUnrunnable }),
      signal,
    }),
  );
  return {
    items: new Map(
      wire.items.map((row) => [
        row.task_id,
        {
          taskId: row.task_id,
          runCount: row.run_count,
          gradedTrialCount: row.graded_trial_count,
          canRun: row.can_run,
          runReadiness: row.run_readiness ?? undefined,
          sourceBenchmark: row.source_benchmark ?? null,
          forkOrigin: row.fork_origin
            ? forkOriginFromWire(row.fork_origin as Parameters<typeof forkOriginFromWire>[0])
            : null,
        },
      ]),
    ),
    unrunnableTaskIds: wire.unrunnable_task_ids,
  };
}

/** What deleting one task version removes; the token binds its runs to the delete. */
export interface TaskDeletionPreview {
  readonly name: string;
  readonly version: number;
  readonly runCount: number;
  readonly trialCount: number;
  readonly benchmarkCount: number;
  readonly runGroupCount: number;
  readonly previewToken: string | null;
}

const taskDeletionPreviewWireSchema = z.object({
  name: z.string(),
  version: z.number().int(),
  run_count: z.number().int().nonnegative(),
  trial_count: z.number().int().nonnegative(),
  benchmark_count: z.number().int().nonnegative(),
  run_group_count: z.number().int().nonnegative(),
  preview_token: z.string().nullable(),
});

/** Counts what deleting the version removes, changing nothing; refusals throw. */
export async function previewTaskDeletion(taskId: string): Promise<TaskDeletionPreview> {
  const wire = taskDeletionPreviewWireSchema.parse(
    await fetchCustomBenchmarkJson(`/tasks/${taskId}/delete/preview`, { method: "POST" }),
  );
  return {
    name: wire.name,
    version: wire.version,
    runCount: wire.run_count,
    trialCount: wire.trial_count,
    benchmarkCount: wire.benchmark_count,
    runGroupCount: wire.run_group_count,
    previewToken: wire.preview_token,
  };
}

/** Deletes the previewed runs, then the version itself. */
export async function deleteTask(taskId: string, previewToken: string | null): Promise<void> {
  await fetchCustomBenchmarkJson(`/tasks/${taskId}/delete`, {
    method: "POST",
    body: JSON.stringify({ preview_token: previewToken }),
  });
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
  await fetchCustomBenchmarkJson(`/custom-benchmarks/${benchmarkId}/tasks`, {
    method: "PUT",
    body: JSON.stringify({ task_ids: taskIds, expected_task_ids: expectedTaskIds }),
  });
}

/** The caller's live benchmark holding exactly *selection*, in any order, or null; the
 * server matches the whole member set in one query. */
export async function findExactBenchmark(
  selection: readonly TaskVersionRef[],
  signal?: AbortSignal,
): Promise<CustomBenchmark | null> {
  const { benchmark } = z.object({ benchmark: benchmarkWireSchema.nullable() }).parse(
    await fetchCustomBenchmarkJson("/custom-benchmarks/match", {
      method: "POST",
      signal,
      body: JSON.stringify({ tasks: versionsBody(selection) }),
    }),
  );
  return benchmark === null ? null : benchmarkFromWire(benchmark);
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
    await fetchCustomBenchmarkJson("/forks", {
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

const forkUpdatePlanWireSchema = z.object({
  from_version: z.number().int().positive(),
  to_version: z.number().int().positive(),
  files: z.array(
    z.object({ path: z.string(), source: z.enum(["origin", "fork", "conflict"]) }),
  ),
});

/** What updating the fork to its origin's newer accepted version would change. */
export async function fetchForkUpdatePlan(
  forkTaskId: string,
  signal?: AbortSignal,
): Promise<ForkUpdatePlan> {
  const wire = forkUpdatePlanWireSchema.parse(
    await fetchCustomBenchmarkJson(`/forks/${encodeURIComponent(forkTaskId)}/update`, {
      signal,
    }),
  );
  return { fromVersion: wire.from_version, toVersion: wire.to_version, files: wire.files };
}

/** Saves the fork's next version from origin `toVersion`, keeping the named conflicts'
 *  fork copies; returns the new version's id, number and review state. */
export async function updateFork(
  forkTaskId: string,
  toVersion: number,
  keepFork: readonly string[],
): Promise<{ readonly id: string; readonly version: number; readonly state: TaskState }> {
  const wire = z
    .object({ task_id: z.string(), version: z.number().int(), state: taskReadWireSchema.shape.state })
    .parse(
      await fetchCustomBenchmarkJson(`/forks/${encodeURIComponent(forkTaskId)}/update`, {
        method: "POST",
        body: JSON.stringify({ to_version: toVersion, keep_fork: keepFork }),
      }),
    );
  return { id: wire.task_id, version: wire.version, state: wire.state };
}

const behindForkWireSchema = z.object({
  task_id: z.string(),
  org: z.string(),
  name: z.string(),
  from_version: z.number().int().positive(),
  to_version: z.number().int().positive(),
});

const behindForkPageWireSchema = z.object({
  revision: z.iso.datetime({ offset: true }),
  items: z.array(behindForkWireSchema),
  next_cursor: z.number().int().nonnegative().max(2 ** 31 - 1).nullable(),
});

/** Whether the caller has any benchmark member eligible for an origin update. */
export async function fetchBehindForksSummary(benchmarkId: string, signal?: AbortSignal): Promise<boolean> {
  const result = z.object({ has_updates: z.boolean() }).parse(
    await fetchCustomBenchmarkJson(`/custom-benchmarks/${encodeURIComponent(benchmarkId)}/behind-forks/summary`, { signal }),
  );
  return result.has_updates;
}

/** The caller's members an update would bring to their origin's newest accepted version. */
export async function fetchBehindForks(
  benchmarkId: string,
  signal?: AbortSignal,
): Promise<readonly BehindFork[]> {
  const members: BehindFork[] = [];
  const seen = new Set<string>();
  let revision: string | undefined;
  let cursor: number | undefined;
  for (;;) {
    signal?.throwIfAborted();
    const params = new URLSearchParams({ limit: "500" });
    if (cursor !== undefined) params.set("cursor", String(cursor));
    const page = behindForkPageWireSchema.parse(
      await fetchCustomBenchmarkJson(
        `/custom-benchmarks/${encodeURIComponent(benchmarkId)}/behind-forks?${params}`,
        { signal },
      ),
    );
    signal?.throwIfAborted();
    if (revision !== undefined && revision !== page.revision) {
      members.length = 0;
      seen.clear();
      revision = undefined;
      cursor = undefined;
      continue;
    }
    revision = page.revision;
    for (const row of page.items) {
      if (seen.has(row.task_id)) throw new Error("Duplicate behind-fork task id");
      seen.add(row.task_id);
      members.push({
        taskId: row.task_id,
        org: row.org,
        name: row.name,
        fromVersion: row.from_version,
        toVersion: row.to_version,
      });
    }
    if (page.next_cursor === null) return members;
    if (cursor !== undefined && page.next_cursor <= cursor) {
      throw new Error("Behind-forks cursor did not advance");
    }
    cursor = page.next_cursor;
  }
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


const benchmarkShareSchema = z.object({
  user_id: z.string(), email: z.string().nullable(), display_name: z.string().nullable(), can_edit: z.boolean(),
});
export type BenchmarkShare = z.infer<typeof benchmarkShareSchema>;

/** Read the accounts this benchmark is shared with. */
export async function fetchBenchmarkShares(id: string, signal?: AbortSignal): Promise<BenchmarkShare[]> {
  return z.array(benchmarkShareSchema).parse(await fetchCustomBenchmarkJson(`/custom-benchmarks/${id}/shares`, { signal }));
}

const shareCandidateSchema = z.object({
  user_id: z.string(), email: z.string(), display_name: z.string().nullable(),
});
export type ShareCandidate = z.infer<typeof shareCandidateSchema>;

/** Active accounts a share would accept: unique email, not the owner, not yet a recipient. */
export async function fetchShareCandidates(id: string, signal?: AbortSignal): Promise<ShareCandidate[]> {
  return z.array(shareCandidateSchema).parse(await fetchCustomBenchmarkJson(`/custom-benchmarks/${id}/share-candidates`, { signal }));
}

/** Grant or change one recipient's access by their exact sign-in email. */
export async function putBenchmarkShare(id: string, email: string, canEdit: boolean) {
  await fetchCustomBenchmarkJson(`/custom-benchmarks/${id}/shares`, { method: "PUT", body: JSON.stringify({ email, can_edit: canEdit }) });
}

/** Revoke a benchmark grant without removing separately shared tasks. */
export async function removeBenchmarkShare(id: string, userId: string) {
  await fetchCustomBenchmarkJson(`/custom-benchmarks/${id}/shares/${encodeURIComponent(userId)}`, { method: "DELETE" });
}


/** What the Community list narrows to: name or description text and one key per axis. */
export interface CommunityFilters {
  readonly q?: string;
  readonly domain?: string;
  readonly capability?: string;
}

/** Published live benchmarks, newest published first, read page by page. */
export async function fetchCommunityBenchmarks(
  filters: CommunityFilters = {},
  signal?: AbortSignal,
): Promise<readonly CustomBenchmark[]> {
  const query: Record<string, string> = { public: "true" };
  if (filters.q?.trim()) query.q = filters.q.trim();
  if (filters.domain) query.domain = filters.domain;
  if (filters.capability) query.capability = filters.capability;
  return fetchBenchmarkPages(query, signal);
}

/** Every live benchmark explicitly shared with the current account. */
export async function fetchSharedCustomBenchmarks(signal?: AbortSignal) {
  return fetchCustomBenchmarks(signal, true);
}
