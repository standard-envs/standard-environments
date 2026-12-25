/** Analyses of a round, a run group or chosen jobs: read them, and run one in the app. */
import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";
import {
  datasetJson,
  taskFileFromWire,
  taskFileWireSchema,
  type ManifestEntry,
  type TaskFile,
} from "./dataset-client";
import { sourceField, type BenchmarkSource } from "./run-groups-client";

/** What an analysis reads: a round, a run group, chosen jobs, saved reports or one event. */
export const analysisTargetKindSchema = z.enum(["round", "run_group", "jobs", "comparison", "refinement", "event"]);
export type AnalysisTargetKind = z.infer<typeof analysisTargetKindSchema>;
/** `queued` while its run goes, `ready` once the report is filed, `failed` without one,
 *  `cancelled` when its run was stopped. */
export const analysisStatusSchema = z.enum(["queued", "ready", "failed", "cancelled"]);
export type AnalysisStatus = z.infer<typeof analysisStatusSchema>;

/** Exactly one target: a completed round, a run group, or a set of jobs, which
 *  `trialIds` narrows to one model's trials of a multi-model run. */
export type AnalysisTarget =
  | { readonly kind: "round"; readonly roundId: string }
  | { readonly kind: "run_group"; readonly groupId: string }
  | { readonly kind: "jobs"; readonly jobIds: readonly string[]; readonly trialIds?: readonly string[] };

/** A plugin run's token counts, as its CLI reported them. */
export interface AnalysisTokens {
  readonly input: number;
  readonly cachedInput: number;
  readonly output: number;
}

export interface Analysis {
  readonly analysisId: string;
  readonly targetKind: AnalysisTargetKind;
  readonly roundId: string | null;
  readonly roundRevision: number | null;
  readonly currentRevision: number | null;
  /** True once the round's members changed after the revision this read. */
  readonly stale: boolean;
  readonly groupId: string | null;
  readonly sourceAnalysisIds?: readonly string[];
  readonly baselineAnalysisId?: string | null;
  readonly previousAnalysisId?: string | null;
  readonly jobIds: readonly string[];
  /** The trials a row-scoped jobs analysis read; empty when it read whole jobs. */
  readonly trialIds: readonly string[];
  readonly status: AnalysisStatus;
  readonly agent: string | null;
  readonly error: string | null;
  /** Whether the viewer may cancel this queued run: its launcher or an admin. */
  readonly canCancel: boolean;
  /** Whether the viewer may delete this finished analysis: its launcher or an admin. */
  readonly canDelete: boolean;
  /** Token counts the plugin run's CLI reported; null when it reported none. */
  readonly tokens: AnalysisTokens | null;
  readonly fileCount: number | null;
  readonly producer: string;
  readonly model: string | null;
  readonly author: string;
  readonly createdAt: string;
}

export interface AnalysisDetail extends Analysis {
  readonly datasetId: string | null;
  readonly customBenchmarkId: string | null;
  readonly configDigest: string | null;
  readonly roundNumber: number | null;
  /** Shared task id when a jobs analysis targets one task; null if mixed or deleted. */
  readonly taskId: string | null;
  /** Shared task name when a jobs analysis targets one task. */
  readonly taskName: string | null;
  /** Shared evaluated harness when a jobs analysis targets one configuration. */
  readonly targetAgent: string | null;
  /** Shared evaluated model when a jobs analysis targets one configuration. */
  readonly targetModel: string | null;
  /** The file the analysis opens on, at the root of its tree. */
  readonly entryFile: string;
  readonly files: readonly ManifestEntry[];
}

/** Why the caller may not launch the plugin: an admin switched it off, limited it to
 *  admins, or has not chosen its agent, model and credential yet. */
export type LaunchRefusal = "off" | "admins_only" | "not_set_up" | "not_picked";

/** The plugin the Analyze control runs, the targets it reads, and why the caller may
 *  not launch it, if they may not. */
export interface AnalysisLaunchOptions {
  readonly plugin: string;
  readonly version: string;
  readonly targets: readonly AnalysisTargetKind[];
  readonly refusal: LaunchRefusal | null;
}

const analysisWireSchema = z.object({
  analysis_id: z.string().uuid(),
  target_kind: analysisTargetKindSchema,
  round_id: z.string().uuid().nullable().optional(),
  round_revision: z.number().int().positive().nullable().optional(),
  current_revision: z.number().int().positive().nullable().optional(),
  stale: z.boolean().optional(),
  group_id: z.string().uuid().nullable().optional(),
  source_analysis_ids: z.array(z.string().uuid()).optional(),
  baseline_analysis_id: z.string().uuid().nullable().optional(),
  previous_analysis_id: z.string().uuid().nullable().optional(),
  job_ids: z.array(z.string().uuid()).optional(),
  trial_ids: z.array(z.string().uuid()).optional(),
  status: analysisStatusSchema.optional(),
  agent: z.string().nullable().optional(),
  error: z.string().nullable().optional(),
  can_cancel: z.boolean().optional(),
  can_delete: z.boolean().optional(),
  input_tokens: z.number().int().nullable().optional(),
  cached_input_tokens: z.number().int().nullable().optional(),
  output_tokens: z.number().int().nullable().optional(),
  file_count: z.number().int().positive().nullable().optional(),
  producer: z.string().min(1),
  model: z.string().nullable(),
  author: z.string(),
  created_at: z.string().datetime({ offset: true }),
});

const analysisDetailWireSchema = analysisWireSchema.extend({
  dataset_id: z.string().uuid().nullable().optional(),
  custom_benchmark_id: z.string().uuid().nullable().optional(),
  config_digest: z.string().nullable().optional(),
  round_number: z.number().int().positive().nullable().optional(),
  task_id: z.string().uuid().nullable().optional(),
  task_name: z.string().nullable().optional(),
  target_agent: z.string().nullable().optional(),
  target_model: z.string().nullable().optional(),
  entry_file: z.string().min(1),
});

const analysisFilesPageWireSchema = z.object({
  files: z.array(z.object({ path: z.string().min(1), digest: z.string(), size_bytes: z.number().int().nonnegative() })),
  next: z.string().nullable(),
});

const launchOptionsWireSchema = z.object({
  plugin: z.string(),
  version: z.string(),
  targets: z.array(analysisTargetKindSchema),
  refusal: z.enum(["off", "admins_only", "not_set_up", "not_picked"]).nullable(),
});

/** One analysis's wire form, mapped to the client's names. */
function analysisFromWire(wire: z.infer<typeof analysisWireSchema>): Analysis {
  return {
    analysisId: wire.analysis_id,
    targetKind: wire.target_kind,
    roundId: wire.round_id ?? null,
    roundRevision: wire.round_revision ?? null,
    currentRevision: wire.current_revision ?? null,
    stale: wire.stale ?? false,
    groupId: wire.group_id ?? null,
    sourceAnalysisIds: wire.source_analysis_ids ?? [],
    baselineAnalysisId: wire.baseline_analysis_id ?? null,
    previousAnalysisId: wire.previous_analysis_id ?? null,
    jobIds: wire.job_ids ?? [],
    trialIds: wire.trial_ids ?? [],
    status: wire.status ?? "ready",
    agent: wire.agent ?? null,
    error: wire.error ?? null,
    canCancel: wire.can_cancel ?? false,
    canDelete: wire.can_delete ?? false,
    tokens:
      wire.input_tokens == null && wire.output_tokens == null
        ? null
        : {
            input: wire.input_tokens ?? 0,
            cachedInput: wire.cached_input_tokens ?? 0,
            output: wire.output_tokens ?? 0,
          },
    fileCount: wire.file_count ?? null,
    producer: wire.producer,
    model: wire.model,
    author: wire.author,
    createdAt: wire.created_at,
  };
}

/** The key a target's analyses are cached under, shared by every view of it. */
export function analysesKey(userId: string | undefined, target: AnalysisTarget) {
  return ["analyses", userId, "target", target] as const;
}

/** Cache key for one benchmark's full analysis history, sharing the `analyses` prefix for invalidation. */
export function benchmarkAnalysesKey(userId: string | undefined, source: BenchmarkSource) {
  return ["analyses", userId, "benchmark", source.kind, source.id] as const;
}

// Review (Gitar, PR 2954), shown invalid: FastAPI/Pydantic serializes `created_at` at full
// microsecond precision (e.g. `2026-10-19T17:14:52.318661Z`), so no precision is truncated.
/** Keyset cursor from the last item of a previous benchmark analyses page. */
export function analysisCursor(entry: Pick<Analysis, "createdAt" | "analysisId">): string {
  return `${entry.createdAt}|${entry.analysisId}`;
}

/** Whether *entry* analyzed *target* itself: a jobs list also holds analyses of larger
 *  job sets, and of other trial sets within these jobs. */
export function analyzedTarget(entry: Analysis, target: AnalysisTarget): boolean {
  return target.kind !== "jobs" || (readsSameJobs(entry, target.jobIds) && sameIds(entry.trialIds, target.trialIds ?? []));
}

/** Whether two id lists name the same set. */
function sameIds(a: readonly string[], b: readonly string[]): boolean {
  return a.length === b.length && b.every((id) => a.includes(id));
}

/** Whether *entry* read exactly *jobIds*, not just one of them. */
export function readsSameJobs(entry: Analysis, jobIds: readonly string[]): boolean {
  return entry.jobIds.length === jobIds.length && jobIds.every((jobId) => entry.jobIds.includes(jobId));
}

/** The query naming *target* on the `/analyses` routes. */
export function targetQuery(target: AnalysisTarget): URLSearchParams {
  const query = new URLSearchParams();
  if (target.kind === "round") query.set("round_id", target.roundId);
  else if (target.kind === "run_group") query.set("group_id", target.groupId);
  else for (const jobId of target.jobIds) query.append("job_id", jobId);
  return query;
}

/** Every file of an analysis the caller may read, walked a page at a time. */
export async function fetchAnalysisFiles(analysisId: string, signal?: AbortSignal): Promise<ManifestEntry[]> {
  const files: ManifestEntry[] = [];
  let after: string | null = null;
  do {
    const query = new URLSearchParams(after === null ? {} : { after });
    const page = analysisFilesPageWireSchema.parse(
      await datasetJson(`/analyses/${encodeURIComponent(analysisId)}/files?${query}`, signal),
    );
    for (const file of page.files) {
      files.push({ path: file.path, directory: false, sizeBytes: file.size_bytes, digest: file.digest, mode: null });
    }
    after = page.next;
  } while (after !== null);
  return files;
}

/** One analysis with every file it holds (none when *withFiles* is false, for a caller that
 *  reads them itself); a queued or failed one has none. */
export async function fetchAnalysis(
  analysisId: string,
  signal?: AbortSignal,
  { withFiles = true }: { withFiles?: boolean } = {},
): Promise<AnalysisDetail> {
  // Files are read after the detail, and only for a ready one: read alongside it, a report
  // filed between the two requests came back ready with no files (review, #1141).
  const wire = analysisDetailWireSchema.parse(await datasetJson(`/analyses/${encodeURIComponent(analysisId)}`, signal));
  const files = withFiles && wire.status === "ready" ? await fetchAnalysisFiles(analysisId, signal) : [];
  return {
    ...analysisFromWire(wire),
    datasetId: wire.dataset_id ?? null,
    customBenchmarkId: wire.custom_benchmark_id ?? null,
    configDigest: wire.config_digest ?? null,
    roundNumber: wire.round_number ?? null,
    taskId: wire.task_id ?? null,
    taskName: wire.task_name ?? null,
    targetAgent: wire.target_agent ?? null,
    targetModel: wire.target_model ?? null,
    entryFile: wire.entry_file,
    files,
  };
}

/** Every analysis of *target* the caller may read, newest first. A jobs target
 * goes in the body: a row names more jobs than a URL can carry. */
export async function fetchAnalyses(
  target: AnalysisTarget,
  signal?: AbortSignal,
  comparisons = false,
): Promise<Analysis[]> {
  const query = targetQuery(target);
  if (comparisons) query.set("comparisons", "true");
  const payload = target.kind === "jobs"
    ? await datasetJson("/analyses/by-jobs", signal, false, "POST", {
        job_ids: target.jobIds,
        ...(comparisons ? { comparisons: true } : {}),
      })
    : await datasetJson(`/analyses?${query}`, signal);
  return z.array(analysisWireSchema).parse(payload).map(analysisFromWire);
}

/** One page of round, run-group and jobs analyses belonging to *source*, newest first. */
export async function fetchBenchmarkAnalyses(
  source: BenchmarkSource,
  options: { readonly limit?: number; readonly cursor?: string } = {},
  signal?: AbortSignal,
): Promise<Analysis[]> {
  const query = new URLSearchParams(sourceField(source));
  if (options.limit !== undefined) query.set("limit", String(options.limit));
  if (options.cursor) query.set("cursor", options.cursor);
  const wire = z.array(analysisWireSchema).parse(
    await datasetJson(`/analyses?${query}`, signal),
  );
  return wire.map(analysisFromWire);
}

/** One bounded UTF-8 file of a stored analysis. */
export async function fetchAnalysisFile(
  analysisId: string,
  path: string,
  signal?: AbortSignal,
): Promise<TaskFile> {
  const query = new URLSearchParams({ path });
  return taskFileFromWire(taskFileWireSchema.parse(
    await datasetJson(`/analyses/${encodeURIComponent(analysisId)}/files/content?${query}`, signal),
  ));
}

/** The launch options' cache key, shared by every Analyze control of one caller; it
 *  names the caller because the answer differs by role. */
export function launchOptionsKey(userId: string | undefined, role: string) {
  return ["analyses", "launch-options", userId, role] as const;
}

/** One named plugin's launch options, under the caller's key so a saved pick refreshes it. */
export function pluginLaunchOptionsKey(userId: string | undefined, role: string, plugin: string) {
  return [...launchOptionsKey(userId, role), plugin] as const;
}

/** Whether the caller may run the analysis plugin, and on which targets. */
export function fetchAnalysisLaunchOptions(signal?: AbortSignal, plugin?: string): Promise<AnalysisLaunchOptions>;
/** Chat callers may opt in to a null answer for a missing plugin. */
export function fetchAnalysisLaunchOptions(signal: AbortSignal | undefined, plugin: string, emptyIfAbsent: true): Promise<AnalysisLaunchOptions | null>;
export async function fetchAnalysisLaunchOptions(
  signal?: AbortSignal,
  plugin?: string,
  emptyIfAbsent = false,
): Promise<AnalysisLaunchOptions | null> {
  const params = new URLSearchParams();
  if (plugin) params.set("plugin", plugin);
  if (emptyIfAbsent) params.set("empty_if_absent", "true");
  const query = params.toString() ? `?${params}` : "";
  const payload = await datasetJson(`/analyses/launch-options${query}`, signal, emptyIfAbsent);
  if (emptyIfAbsent && payload === undefined) return null;
  const wire = launchOptionsWireSchema.parse(payload);
  return { plugin: wire.plugin, version: wire.version, targets: wire.targets, refusal: wire.refusal };
}

/** A refused analysis action, retaining the API message, code and HTTP status. */
export class AnalysisActionError extends Error {
  /** A refusal saying *message*, with the *code* a control maps to a repair. */
  constructor(message: string, readonly code: string | null, readonly status?: number) {
    super(message);
    this.name = "AnalysisLaunchError";
  }
}

/** Keep the original constructor export for existing callers. */
export { AnalysisActionError as AnalysisLaunchError };

/** Run the analysis plugin in the app on *target*, on the agent, model and credential an
 *  admin chose; the analysis comes back queued. */
export async function launchAnalysis(target: AnalysisTarget, previousAnalysisId?: string): Promise<Analysis> {
  return analysisAction("/analyses/launch", {
    ...(previousAnalysisId ? { previous_analysis_id: previousAnalysisId } : {}),
    ...(target.kind === "round" ? { round_id: target.roundId } : {}),
    ...(target.kind === "run_group" ? { group_id: target.groupId } : {}),
    ...(target.kind === "jobs" ? { job_ids: target.jobIds, ...(target.trialIds?.length ? { trial_ids: target.trialIds } : {}) } : {}),
  });
}

/** Stop the run writing *analysisId*; the analysis is filed as cancelled once it ends. */
export async function cancelAnalysis(analysisId: string): Promise<Analysis> {
  return analysisAction(`/analyses/${encodeURIComponent(analysisId)}/cancel`);
}

/** What deleting one analysis removes: it, the comparisons built on it, and how many
    follow-ups keep their report but lose the link to it. */
export interface AnalysisDeletionPreview {
  readonly analysisIds: readonly string[];
  readonly previewToken: string;
  readonly comparisons: number;
  readonly clearedFollowups: number;
}

const deletionPreviewSchema = z.object({
  analysis_ids: z.array(z.string().uuid()),
  preview_token: z.string(),
  comparisons: z.number().int().nonnegative(),
  cleared_followups: z.number().int().nonnegative(),
});

/** Ask what deleting *analysisId* removes; refused for a queued one or another's. */
export async function previewAnalysisDeletion(analysisId: string): Promise<AnalysisDeletionPreview> {
  const wire = deletionPreviewSchema.parse(await analysisPost(`/analyses/${encodeURIComponent(analysisId)}/delete/preview`));
  return { analysisIds: wire.analysis_ids, previewToken: wire.preview_token, comparisons: wire.comparisons, clearedFollowups: wire.cleared_followups };
}

/** Delete the previewed analysis and its comparisons; refused once that set has changed. */
export async function deleteAnalysis(analysisId: string, previewToken: string): Promise<readonly string[]> {
  const payload = await analysisPost(`/analyses/${encodeURIComponent(analysisId)}/delete`, { preview_token: previewToken });
  return z.object({ deleted_analysis_ids: z.array(z.string().uuid()) }).parse(payload).deleted_analysis_ids;
}

/** POST one analysis action, refused as an `AnalysisActionError` with the API's code. */
async function analysisAction(path: string, body?: object): Promise<Analysis> {
  return analysisFromWire(analysisWireSchema.parse(await analysisPost(path, body)));
}

/** POST an analysis action, retaining the API message, code and status in
 * AnalysisActionError; the launch export and error.name remain compatible. */
async function analysisPost(path: string, body?: object): Promise<unknown> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    ...(body ? { body: JSON.stringify(body) } : {}),
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = (payload as { detail?: unknown } | null)?.detail;
    const message =
      typeof detail === "string"
        ? detail
        : typeof (detail as { message?: unknown } | undefined)?.message === "string"
          ? (detail as { message: string }).message
          : `Analysis request failed (${response.status}).`;
    const code = typeof (detail as { code?: unknown } | undefined)?.code === "string"
      ? (detail as { code: string }).code
      : null;
    throw new AnalysisActionError(message, code, response.status);
  }
  return payload;
}

/** Queue a persisted synthesis of selected source reports; the worker waits for queued sources. */
export async function launchComparison(analysisIds: readonly string[], baselineAnalysisId: string): Promise<Analysis> {
  return analysisAction("/analyses/launch", { analysis_ids: analysisIds, baseline_analysis_id: baselineAnalysisId });
}
