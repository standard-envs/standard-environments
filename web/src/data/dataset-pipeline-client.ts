import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

const runStatusSchema = z.enum([
  "dispatching",
  "queued",
  "running",
  "succeeded",
  "failed",
  "cancel_requested",
  "cancelled",
]);

const runStageSchema = z.enum([
  "queued",
  "prepare",
  "convert",
  "curate",
  "classify",
  "publish",
  "verify",
  "replay",
  "cleanup",
  "complete",
]);

const definitionWireSchema = z.object({
  definition_id: z.string().uuid(),
  catalog_dataset_id: z.string().min(1),
  manifest_path: z.string().min(1),
  source_id: z.string().min(1),
  source_revision: z.string().min(1),
  family: z.string().min(1),
  readiness: z.string().min(1),
  task_count: z.number().int().nonnegative(),
  adapter_name: z.string().min(1),
  adapter_version: z.string().min(1),
  mapping_digest: z.string().min(1),
  catalog_digest: z.string().min(1),
  blocked_reasons: z.array(z.string()),
  active: z.boolean(),
  observed_at: z.string().datetime({ offset: true }),
});

const uploadProgress = z.object({
  declared: z.number().int().nonnegative(),
  confirmed: z.number().int().nonnegative(),
  pending: z.number().int().nonnegative(),
  retrying: z.number().int().nonnegative(),
  failed: z.number().int().nonnegative(),
  verified_bytes: z.number().nonnegative(),
  last_progress: z.string().nullable(),
  next_retry: z.string().nullable(),
  error_class: z.string().nullable(),
  failed_digest: z.string().nullable(),
});

const runWireSchema = z.object({
  upload_progress: uploadProgress.nullish(),
  retry_at: z.string().datetime({ offset: true }).nullish(),
  run_id: z.string().uuid(),
  definition_id: z.string().uuid(),
  workflow_id: z.string().nullable(),
  status: runStatusSchema,
  stage: runStageSchema,
  requested_by: z.string().min(1),
  force_add: z.boolean(),
  conversion_identity: z.string().min(1),
  manifest_digest: z.string().nullable(),
  publication_dataset_id: z.string().uuid().nullable(),
  task_total: z.number().int().nonnegative().nullable(),
  failure_total: z.number().int().nonnegative().nullable(),
  logical_bytes: z.number().int().nonnegative().nullable(),
  unique_bytes: z.number().int().nonnegative().nullable(),
  dedup_ratio: z.number().nonnegative().nullable(),
  walk_seconds: z.number().nonnegative().nullable(),
  upload_seconds: z.number().nonnegative().nullable(),
  replay_verified: z.boolean().nullable(),
  error_code: z.string().nullable(),
  error_detail: z.string().nullable().optional(),
  created_at: z.string().datetime({ offset: true }),
  started_at: z.string().datetime({ offset: true }).nullable(),
  finished_at: z.string().datetime({ offset: true }).nullable(),
});

const syncWireSchema = z.object({
  active: z.number().int().nonnegative(),
  blocked: z.number().int().nonnegative(),
  catalog_digest: z.string().min(1),
});

const pageWireSchema = <T extends z.ZodType>(item: T) =>
  z.object({
    items: z.array(item),
    total: z.number().int().nonnegative(),
    limit: z.number().int().positive(),
    offset: z.number().int().nonnegative(),
  });

const errorWireSchema = z.object({
  detail: z.union([
    z.string(),
    z.object({
      code: z.string(),
      reasons: z.array(z.string()).optional(),
      status: z.string().optional(),
      detail: z.string().optional(),
      run_id: z.string().uuid().nullable().optional(),
    }),
  ]),
});

export interface PipelinePageRequest {
  readonly limit: number;
  readonly offset: number;
}

export interface DatasetPipelinePage<T> extends PipelinePageRequest {
  readonly items: readonly T[];
  readonly total: number;
}

export interface DatasetPipelineDefinition {
  readonly definitionId: string;
  readonly catalogDatasetId: string;
  readonly manifestPath: string;
  readonly sourceId: string;
  readonly sourceRevision: string;
  readonly family: string;
  readonly readiness: string;
  readonly taskCount: number;
  readonly adapterName: string;
  readonly adapterVersion: string;
  readonly mappingDigest: string;
  readonly catalogDigest: string;
  readonly blockedReasons: readonly string[];
  readonly active: boolean;
  readonly observedAt: string;
}

export type DatasetPipelineRunStatus = z.infer<typeof runStatusSchema>;
export type DatasetPipelineRunStage = z.infer<typeof runStageSchema>;

export interface DatasetPipelineRun {
  readonly runId: string;
  readonly definitionId: string;
  readonly workflowId: string | null;
  readonly status: DatasetPipelineRunStatus;
  readonly stage: DatasetPipelineRunStage;
  readonly requestedBy: string;
  readonly forceAdd: boolean;
  readonly conversionIdentity: string;
  readonly manifestDigest: string | null;
  readonly publicationDatasetId: string | null;
  readonly taskTotal: number | null;
  readonly failureTotal: number | null;
  readonly logicalBytes: number | null;
  readonly uniqueBytes: number | null;
  readonly dedupRatio: number | null;
  readonly walkSeconds: number | null;
  readonly uploadSeconds: number | null;
  readonly uploadProgress?: z.infer<typeof uploadProgress> | null;
  readonly retryAt?: string | null;
  readonly replayVerified: boolean | null;
  readonly errorCode: string | null;
  readonly errorDetail: string | null;
  readonly createdAt: string;
  readonly startedAt: string | null;
  readonly finishedAt: string | null;
}

export interface DatasetCatalogSync {
  readonly active: number;
  readonly blocked: number;
  readonly catalogDigest: string;
}

export class DatasetPipelineRequestError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly code?: string,
    readonly reasons: readonly string[] = [],
  ) {
    super(message);
    this.name = "DatasetPipelineRequestError";
  }
}

/** The error a failed request raises: the API's detail, its reasons or code, and the run
 * it names when it names one; a body that is not the error shape reports the status. */
function requestError(payload: unknown, status: number): DatasetPipelineRequestError {
  const parsed = errorWireSchema.safeParse(payload);
  if (!parsed.success) {
    return new DatasetPipelineRequestError(
      `Dataset pipeline request failed with HTTP ${status}`,
      status,
    );
  }
  const { detail } = parsed.data;
  if (typeof detail === "string") {
    return new DatasetPipelineRequestError(detail, status);
  }
  const reasons = detail.reasons ?? [];
  const summary =
    reasons.length > 0 ? reasons.join("; ") : detail.code.replaceAll("_", " ");
  // A refused or failed start names the run it concerns, so the page can point at it.
  const message = detail.run_id ? `${summary}: run ${detail.run_id}` : summary;
  return new DatasetPipelineRequestError(message, status, detail.code, reasons);
}

async function pipelineJson(
  path: string,
  method: "GET" | "POST",
  signal?: AbortSignal,
): Promise<unknown> {
  const result = await fetch(`${API_BASE_URL}${path}`, {
    method,
    signal,
  });
  const payload: unknown = await result.json().catch(() => null);
  if (!result.ok) throw requestError(payload, result.status);
  return payload;
}

function definitionFromWire(
  wire: z.infer<typeof definitionWireSchema>,
): DatasetPipelineDefinition {
  return {
    definitionId: wire.definition_id,
    catalogDatasetId: wire.catalog_dataset_id,
    manifestPath: wire.manifest_path,
    sourceId: wire.source_id,
    sourceRevision: wire.source_revision,
    family: wire.family,
    readiness: wire.readiness,
    taskCount: wire.task_count,
    adapterName: wire.adapter_name,
    adapterVersion: wire.adapter_version,
    mappingDigest: wire.mapping_digest,
    catalogDigest: wire.catalog_digest,
    blockedReasons: wire.blocked_reasons,
    active: wire.active,
    observedAt: wire.observed_at,
  };
}

function runFromWire(wire: z.infer<typeof runWireSchema>): DatasetPipelineRun {
  return {
    runId: wire.run_id,
    definitionId: wire.definition_id,
    workflowId: wire.workflow_id,
    status: wire.status,
    stage: wire.stage,
    requestedBy: wire.requested_by,
    forceAdd: wire.force_add,
    conversionIdentity: wire.conversion_identity,
    manifestDigest: wire.manifest_digest,
    publicationDatasetId: wire.publication_dataset_id,
    taskTotal: wire.task_total,
    failureTotal: wire.failure_total,
    logicalBytes: wire.logical_bytes,
    uniqueBytes: wire.unique_bytes,
    dedupRatio: wire.dedup_ratio,
    walkSeconds: wire.walk_seconds,
    uploadSeconds: wire.upload_seconds,
    uploadProgress: wire.upload_progress,
    retryAt: wire.retry_at,
    replayVerified: wire.replay_verified,
    errorCode: wire.error_code,
    errorDetail: wire.error_detail ?? null,
    createdAt: wire.created_at,
    startedAt: wire.started_at,
    finishedAt: wire.finished_at,
  };
}

export async function fetchDatasetPipelineDefinitions(
  page: PipelinePageRequest,
  signal?: AbortSignal,
): Promise<DatasetPipelinePage<DatasetPipelineDefinition>> {
  const query = new URLSearchParams({
    limit: String(page.limit),
    offset: String(page.offset),
  });
  const wire = pageWireSchema(definitionWireSchema).parse(
    await pipelineJson(`/dataset-pipelines?${query}`, "GET", signal),
  );
  return { ...wire, items: wire.items.map(definitionFromWire) };
}

export async function fetchDatasetPipelineRuns(
  page: PipelinePageRequest,
  signal?: AbortSignal,
): Promise<DatasetPipelinePage<DatasetPipelineRun>> {
  const query = new URLSearchParams({
    limit: String(page.limit),
    offset: String(page.offset),
  });
  const wire = pageWireSchema(runWireSchema).parse(
    await pipelineJson(
      `/dataset-pipelines/runs?${query}`,
      "GET",
      signal,
    ),
  );
  return { ...wire, items: wire.items.map(runFromWire) };
}

export async function syncDatasetPipelineCatalog(
): Promise<DatasetCatalogSync> {
  const wire = syncWireSchema.parse(
    await pipelineJson("/dataset-pipelines/sync", "POST"),
  );
  return {
    active: wire.active,
    blocked: wire.blocked,
    catalogDigest: wire.catalog_digest,
  };
}

export async function startDatasetPipelineRun(
  definitionId: string,
): Promise<DatasetPipelineRun> {
  const wire = runWireSchema.parse(
    await pipelineJson(
      `/dataset-pipelines/${encodeURIComponent(definitionId)}/runs`,
      "POST",
    ),
  );
  return runFromWire(wire);
}

export async function cancelDatasetPipelineRun(
  runId: string,
): Promise<DatasetPipelineRun> {
  const wire = runWireSchema.parse(
    await pipelineJson(
      `/dataset-pipelines/runs/${encodeURIComponent(runId)}/cancel`,
      "POST",
    ),
  );
  return runFromWire(wire);
}
