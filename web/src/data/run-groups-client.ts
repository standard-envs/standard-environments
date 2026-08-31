import { z } from "zod";

import { runStatusSchema, type RunStatus } from "./runs-client";

const API_BASE_URL = (
  process.env.NEXT_PUBLIC_GE_API_URL ?? "http://localhost:8000"
).replace(/\/$/, "");

const childWireSchema = z.object({
  task_id: z.string().uuid(),
  job_id: z.string().uuid(),
  status: runStatusSchema,
});

const progressWireSchema = z.object({
  queued_count: z.number().int().nonnegative(),
  running_count: z.number().int().nonnegative(),
  terminal_count: z.number().int().nonnegative(),
  succeeded_count: z.number().int().nonnegative(),
  failed_count: z.number().int().nonnegative(),
  cancelled_count: z.number().int().nonnegative(),
});

const groupWireSchema = z.object({
  group_id: z.string().uuid(),
  dataset_id: z.string().uuid(),
  dataset_manifest_digest: z.string(),
  task_set_digest: z.string(),
  selected_task_count: z.number().int().positive(),
  target_count: z.number().int().positive(),
  n_attempts: z.number().int().positive(),
  planned_trial_count: z.number().int().positive(),
  submitted_by: z.string(),
  created_at: z.string().datetime({ offset: true }),
  environment: z.string(),
  targets: z.array(
    z.object({ harness: z.string(), model_name: z.string().nullable() }),
  ),
  children: z.array(childWireSchema),
  progress: progressWireSchema,
});

const pageWireSchema = z.object({
  items: z.array(groupWireSchema),
  total: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
});

export interface RunGroupChild {
  readonly taskId: string;
  readonly jobId: string;
  readonly status: RunStatus;
}

export interface RunGroupProgress {
  readonly queuedCount: number;
  readonly runningCount: number;
  readonly terminalCount: number;
  readonly succeededCount: number;
  readonly failedCount: number;
  readonly cancelledCount: number;
}

export interface RunGroup {
  readonly groupId: string;
  readonly datasetId: string;
  readonly datasetManifestDigest: string;
  readonly taskSetDigest: string;
  readonly selectedTaskCount: number;
  readonly targetCount: number;
  readonly nAttempts: number;
  readonly plannedTrialCount: number;
  readonly submittedBy: string;
  readonly createdAt: string;
  readonly environment: string;
  readonly targets: readonly {
    readonly harness: string;
    readonly modelName: string | null;
  }[];
  readonly children: readonly RunGroupChild[];
  readonly progress: RunGroupProgress;
}

export interface RunGroupPage {
  readonly items: readonly RunGroup[];
  readonly total: number;
  readonly limit: number;
  readonly offset: number;
}

function fromWire(wire: z.infer<typeof groupWireSchema>): RunGroup {
  return {
    groupId: wire.group_id,
    datasetId: wire.dataset_id,
    datasetManifestDigest: wire.dataset_manifest_digest,
    taskSetDigest: wire.task_set_digest,
    selectedTaskCount: wire.selected_task_count,
    targetCount: wire.target_count,
    nAttempts: wire.n_attempts,
    plannedTrialCount: wire.planned_trial_count,
    submittedBy: wire.submitted_by,
    createdAt: wire.created_at,
    environment: wire.environment,
    targets: wire.targets.map((target) => ({
      harness: target.harness,
      modelName: target.model_name,
    })),
    children: wire.children.map((child) => ({
      taskId: child.task_id,
      jobId: child.job_id,
      status: child.status,
    })),
    progress: {
      queuedCount: wire.progress.queued_count,
      runningCount: wire.progress.running_count,
      terminalCount: wire.progress.terminal_count,
      succeededCount: wire.progress.succeeded_count,
      failedCount: wire.progress.failed_count,
      cancelledCount: wire.progress.cancelled_count,
    },
  };
}

export async function fetchRunGroups(
  devUserId: string,
  datasetId: string,
  page: { readonly limit?: number; readonly offset?: number } = {},
  signal?: AbortSignal,
): Promise<RunGroupPage> {
  const params = new URLSearchParams({
    dataset_id: datasetId,
    limit: String(Math.min(page.limit ?? 50, 200)),
    offset: String(page.offset ?? 0),
  });
  const response = await fetch(`${API_BASE_URL}/run-groups?${params}`, {
    headers: { "X-Dev-User": devUserId },
    signal,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(`Run groups request failed with HTTP ${response.status}`);
  }
  const wire = pageWireSchema.parse(payload);
  return {
    items: wire.items.map(fromWire),
    total: wire.total,
    limit: wire.limit,
    offset: wire.offset,
  };
}
