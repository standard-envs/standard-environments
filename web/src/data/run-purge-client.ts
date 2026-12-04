import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";
import { redirectOnReauthRequired } from "@/lib/reauth";

import { detailMessage } from "./request-detail";

/** 455: the statuses an admin may purge; the API refuses any other. */
export const PURGEABLE_STATUSES = ["failed", "cancelled"] as const;
export type PurgeableStatus = (typeof PURGEABLE_STATUSES)[number];

const countWireSchema = z.object({
  lane: z.string(),
  status: z.string(),
  count: z.number().int().nonnegative(),
});

const previewWireSchema = z.object({
  preview_token: z.string().min(1),
  total: z.number().int().nonnegative(),
  counts: z.array(countWireSchema).default([]),
  job_ids: z.array(z.string().uuid()),
  job_ids_truncated: z.boolean(),
  local_bytes_estimate: z.number().int().nonnegative(),
  expires_at: z.string().datetime({ offset: true }),
});

const outcomeWireSchema = z.object({
  job_id: z.string().uuid(),
  lane: z.string(),
  purged: z.boolean(),
  bucket_objects_deleted: z.number().int().nonnegative(),
  local_bytes_freed: z.number().int().nonnegative(),
  failed_step: z.string().nullable(),
  reason: z.string().nullable(),
});

const purgeWireSchema = z.object({
  purge_id: z.string().uuid(),
  outcomes: z.array(outcomeWireSchema),
  bucket_objects_deleted: z.number().int().nonnegative(),
  local_bytes_freed: z.number().int().nonnegative(),
});

const errorWireSchema = z.object({
  detail: z.union([
    z.string(),
    z.object({ code: z.string(), message: z.string().optional() }),
  ]),
});

export interface RunPurgeFilter {
  readonly statuses: readonly PurgeableStatus[];
  /** Null purges every lane. */
  readonly lanes: readonly string[] | null;
  readonly olderThanDays: number;
}

export interface RunPurgeCount {
  readonly lane: string;
  readonly status: string;
  readonly count: number;
}

export interface RunPurgePreview {
  readonly previewToken: string;
  /** Every eligible run; one purge acts on `jobIds` only. */
  readonly total: number;
  readonly counts: readonly RunPurgeCount[];
  readonly jobIds: readonly string[];
  readonly truncated: boolean;
  readonly localBytesEstimate: number;
  readonly expiresAt: string;
}

export interface RunPurgeOutcome {
  readonly jobId: string;
  readonly lane: string;
  readonly purged: boolean;
  readonly failedStep: string | null;
  readonly reason: string | null;
}

export interface RunPurgeResult {
  readonly purgeId: string;
  readonly outcomes: readonly RunPurgeOutcome[];
  readonly bucketObjectsDeleted: number;
  readonly localBytesFreed: number;
}

export class RunPurgeRequestError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly code?: string,
  ) {
    super(message);
    this.name = "RunPurgeRequestError";
  }
}

/** Convert a run-purge refusal payload and HTTP status into a `RunPurgeRequestError`. */
function requestError(payload: unknown, status: number): RunPurgeRequestError {
  const parsed = errorWireSchema.safeParse(payload);
  if (!parsed.success) {
    return new RunPurgeRequestError(
      `Run purge request failed with HTTP ${status}`,
      status,
    );
  }
  // Review note: keep `detailMessage` after `errorWireSchema.safeParse` so 422
  // validation lists keep falling back to the HTTP status message (`run-purge-client.test.ts`).
  const { detail } = parsed.data;
  if (typeof detail === "string") {
    return new RunPurgeRequestError(detailMessage(payload) ?? detail, status);
  }
  return new RunPurgeRequestError(
    detailMessage(payload) ?? detail.code.replaceAll("_", " "),
    status,
    detail.code,
  );
}

/** POST a run-purge endpoint as JSON, redirecting on fresh-auth refusal or throwing. */
async function purgeJson(path: string, body: unknown): Promise<unknown> {
  const result = await fetch(`${API_BASE_URL}${path}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  const payload: unknown = await result.json().catch(() => null);
  if (!result.ok) {
    redirectOnReauthRequired(result.status, payload);
    throw requestError(payload, result.status);
  }
  return payload;
}

export async function previewRunPurge(
  filter: RunPurgeFilter,
): Promise<RunPurgePreview> {
  const wire = previewWireSchema.parse(
    await purgeJson("/admin/runs/purge/preview", {
      statuses: filter.statuses,
      older_than_days: filter.olderThanDays,
      ...(filter.lanes ? { lanes: filter.lanes } : {}),
    }),
  );
  return {
    previewToken: wire.preview_token,
    total: wire.total,
    counts: wire.counts,
    jobIds: wire.job_ids,
    truncated: wire.job_ids_truncated,
    localBytesEstimate: wire.local_bytes_estimate,
    expiresAt: wire.expires_at,
  };
}

export async function executeRunPurge(
  previewToken: string,
): Promise<RunPurgeResult> {
  const wire = purgeWireSchema.parse(
    await purgeJson("/admin/runs/purge", { preview_token: previewToken }),
  );
  return {
    purgeId: wire.purge_id,
    outcomes: wire.outcomes.map((outcome) => ({
      jobId: outcome.job_id,
      lane: outcome.lane,
      purged: outcome.purged,
      failedStep: outcome.failed_step,
      reason: outcome.reason,
    })),
    bucketObjectsDeleted: wire.bucket_objects_deleted,
    localBytesFreed: wire.local_bytes_freed,
  };
}
