import { z } from "zod";

const API_BASE_URL = (
  process.env.NEXT_PUBLIC_GE_API_URL ?? "http://localhost:8000"
).replace(/\/$/, "");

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
  catalog_commit: z.string().min(1),
  catalog_digest: z.string().min(1),
  plugin_commit: z.string().min(1),
  blocked_reasons: z.array(z.string()),
  active: z.boolean(),
  observed_at: z.string().datetime({ offset: true }),
});

const runWireSchema = z.object({
  run_id: z.string().uuid(),
  definition_id: z.string().uuid(),
  workflow_id: z.string().nullable(),
  status: runStatusSchema,
  stage: runStageSchema,
  requested_by: z.string().min(1),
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
  created_at: z.string().datetime({ offset: true }),
  started_at: z.string().datetime({ offset: true }).nullable(),
  finished_at: z.string().datetime({ offset: true }).nullable(),
});

const syncWireSchema = z.object({
  active: z.number().int().nonnegative(),
  blocked: z.number().int().nonnegative(),
  catalog_commit: z.string().min(1),
  catalog_digest: z.string().min(1),
  plugin_commit: z.string().min(1),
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
  readonly catalogCommit: string;
  readonly catalogDigest: string;
  readonly pluginCommit: string;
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
  readonly replayVerified: boolean | null;
  readonly errorCode: string | null;
  readonly createdAt: string;
  readonly startedAt: string | null;
  readonly finishedAt: string | null;
}

export interface DatasetCatalogSync {
  readonly active: number;
  readonly blocked: number;
  readonly catalogCommit: string;
  readonly catalogDigest: string;
  readonly pluginCommit: string;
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
  const message =
    reasons.length > 0 ? reasons.join("; ") : detail.code.replaceAll("_", " ");
  return new DatasetPipelineRequestError(message, status, detail.code, reasons);
}

async function pipelineJson(
  path: string,
  devUserId: string,
  method: "GET" | "POST",
  signal?: AbortSignal,
): Promise<unknown> {
  const result = await fetch(`${API_BASE_URL}${path}`, {
    method,
    headers: { "X-Dev-User": devUserId },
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
    catalogCommit: wire.catalog_commit,
    catalogDigest: wire.catalog_digest,
    pluginCommit: wire.plugin_commit,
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
    replayVerified: wire.replay_verified,
    errorCode: wire.error_code,
    createdAt: wire.created_at,
    startedAt: wire.started_at,
    finishedAt: wire.finished_at,
  };
}

export async function fetchDatasetPipelineDefinitions(
  devUserId: string,
  page: PipelinePageRequest,
  signal?: AbortSignal,
): Promise<DatasetPipelinePage<DatasetPipelineDefinition>> {
  const query = new URLSearchParams({
    limit: String(page.limit),
    offset: String(page.offset),
  });
  const wire = pageWireSchema(definitionWireSchema).parse(
    await pipelineJson(`/dataset-pipelines?${query}`, devUserId, "GET", signal),
  );
  return { ...wire, items: wire.items.map(definitionFromWire) };
}

export async function fetchDatasetPipelineRuns(
  devUserId: string,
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
      devUserId,
      "GET",
      signal,
    ),
  );
  return { ...wire, items: wire.items.map(runFromWire) };
}

export async function syncDatasetPipelineCatalog(
  devUserId: string,
): Promise<DatasetCatalogSync> {
  const wire = syncWireSchema.parse(
    await pipelineJson("/dataset-pipelines/sync", devUserId, "POST"),
  );
  return {
    active: wire.active,
    blocked: wire.blocked,
    catalogCommit: wire.catalog_commit,
    catalogDigest: wire.catalog_digest,
    pluginCommit: wire.plugin_commit,
  };
}

export async function startDatasetPipelineRun(
  definitionId: string,
  devUserId: string,
): Promise<DatasetPipelineRun> {
  const wire = runWireSchema.parse(
    await pipelineJson(
      `/dataset-pipelines/${encodeURIComponent(definitionId)}/runs`,
      devUserId,
      "POST",
    ),
  );
  return runFromWire(wire);
}

export async function cancelDatasetPipelineRun(
  runId: string,
  devUserId: string,
): Promise<DatasetPipelineRun> {
  const wire = runWireSchema.parse(
    await pipelineJson(
      `/dataset-pipelines/runs/${encodeURIComponent(runId)}/cancel`,
      devUserId,
      "POST",
    ),
  );
  return runFromWire(wire);
}
