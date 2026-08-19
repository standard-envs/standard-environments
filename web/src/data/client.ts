/**
 * The API seam.
 *
 * Every function here is the shape of an eventual `openapi-fetch` call
 * against the FastAPI server (SPEC §6.1, §7). Task authoring reads still
 * resolve fixtures behind a small delay; job launch/status are the first real
 * HTTP slice. Swapping the remaining fixtures stays a change to this file only
 * because the hooks, host, and modules do not know where data comes from.
 *
 * Mutations mutate the in-memory store so optimistic paths and invalidation
 * behave like the real thing.
 */

import type {
  AgentRosterEntry,
  Credential,
  CredentialDraft,
  CriteriaSet,
  GradeReport,
  Page,
  Task,
  TaskSummary,
  Transcript,
  TrialSummary,
} from "@/contracts";

import { MIN_CREDENTIAL_LENGTH } from "@/contracts";
import { z } from "zod";

import * as fixtures from "./fixtures";

const LATENCY_MS = 120;
const API_BASE_URL = (
  process.env.NEXT_PUBLIC_GE_API_URL ?? "http://localhost:8000"
).replace(/\/$/, "");

export type PlatformJobStatus =
  | "pending"
  | "running"
  | "succeeded"
  | "failed"
  | "cancelled";

export interface PlatformJob {
  readonly id: string;
  readonly kind: string;
  readonly status: PlatformJobStatus;
  readonly cancelRequestedAt: string | null;
  readonly estimatedUsd: number | null;
  readonly trialIds: readonly string[];
  readonly lastError?: string;
}

export interface StartRunInput {
  readonly taskId: string;
  readonly agent: string;
  readonly devUserId: string;
}

const jobWireSchema = z.object({
  job_id: z.string().uuid(),
  kind: z.string().min(1),
  status: z.enum(["pending", "running", "succeeded", "failed", "cancelled"]),
  cancel_requested_at: z.string().nullable().default(null),
  estimated_usd: z.number().nonnegative().nullable().default(null),
  trial_ids: z.array(z.string().uuid()).default([]),
  last_error: z.string().nullable().optional(),
});

async function jobRequest(path: string, init: RequestInit): Promise<PlatformJob> {
  const response = await fetch(`${API_BASE_URL}${path}`, init);
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = jobErrorDetail(payload, response.status);
    throw new Error(detail);
  }
  const wire = jobWireSchema.parse(payload);
  return {
    id: wire.job_id,
    kind: wire.kind,
    status: wire.status,
    cancelRequestedAt: wire.cancel_requested_at,
    estimatedUsd: wire.estimated_usd,
    trialIds: wire.trial_ids,
    ...(wire.last_error ? { lastError: wire.last_error } : {}),
  };
}

function jobErrorDetail(payload: unknown, status: number): string {
  if (!payload || typeof payload !== "object" || !("detail" in payload)) {
    return `Job request failed with HTTP ${status}`;
  }
  const { detail } = payload;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const messages = detail.flatMap((entry) => {
      if (!entry || typeof entry !== "object" || !("msg" in entry)) return [];
      return typeof entry.msg === "string" ? [entry.msg] : [];
    });
    if (messages.length > 0) return messages.join("; ");
  }
  return `Job request failed with HTTP ${status}`;
}

/** Launch one task/agent pair through the durable platform job seam. */
export function startRun(input: StartRunInput): Promise<PlatformJob> {
  return jobRequest("/jobs", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "X-Dev-User": input.devUserId,
    },
    body: JSON.stringify({ task_id: input.taskId, agents: [input.agent] }),
  });
}

/** Read durable state; TanStack Query owns how often this is called. */
export function fetchJob(jobId: string, devUserId: string): Promise<PlatformJob> {
  return jobRequest(`/jobs/${jobId}`, {
    method: "GET",
    headers: { "X-Dev-User": devUserId },
  });
}

export function cancelRun(jobId: string, devUserId: string): Promise<PlatformJob> {
  return jobRequest(`/jobs/${jobId}/cancel`, {
    method: "POST",
    headers: { "X-Dev-User": devUserId },
  });
}

function delay<T>(value: T): Promise<T> {
  return new Promise((resolve) => setTimeout(() => resolve(value), LATENCY_MS));
}

/** Mutable dev store. Replaced wholesale by the server. */
const store = {
  task: { ...fixtures.task } as Task,
  criteria: {
    ...fixtures.criteria,
    criteria: [...fixtures.criteria.criteria],
  } as CriteriaSet,
  grade: { ...fixtures.grade, entries: [...fixtures.grade.entries] } as GradeReport,
  credentials: [...fixtures.credentials] as Credential[],
};

export async function fetchTaskList(): Promise<readonly TaskSummary[]> {
  return delay(fixtures.taskList);
}

export async function fetchTask(taskId: string): Promise<Task> {
  if (taskId !== store.task.id) {
    const summary = fixtures.taskList.find((t) => t.id === taskId);
    if (!summary) throw new Error(`Task ${taskId} not found`);
    // Other rows in the list are index-only in the fixtures; render the one
    // fully-authored task's shape with the summary's identity.
    return delay({
      ...store.task,
      id: summary.id,
      org: summary.org,
      name: summary.name,
      title: summary.title,
      state: summary.state,
      version: summary.version,
    });
  }
  return delay(store.task);
}

export async function fetchCriteria(_taskId: string): Promise<CriteriaSet> {
  void _taskId;
  return delay(store.criteria);
}

export async function fetchTrials(_taskId: string): Promise<readonly TrialSummary[]> {
  void _taskId;
  return delay(fixtures.trials);
}

export async function fetchAgentRoster(): Promise<Page<AgentRosterEntry>> {
  return delay({
    items: fixtures.agentRoster,
    total: fixtures.agentRoster.length,
    limit: 50,
    offset: 0,
  });
}

export async function fetchTranscript(trialId: string): Promise<Transcript> {
  return delay({ ...fixtures.transcript, trialId });
}

export async function fetchGrade(trialId: string): Promise<GradeReport> {
  return delay({ ...store.grade, trialId });
}

/* ── mutations ────────────────────────────────────────────────────────── */

export async function setTaskInstruction(
  taskId: string,
  instruction: string,
): Promise<void> {
  void taskId;
  store.task = { ...store.task, instruction, updatedAt: new Date().toISOString() };
  await delay(undefined);
}

export async function setTaskTitle(taskId: string, title: string): Promise<void> {
  void taskId;
  store.task = { ...store.task, title };
  await delay(undefined);
}

export async function setCriterionWeight(
  taskId: string,
  criterionId: string,
  weight: number,
): Promise<void> {
  void taskId;
  store.criteria = {
    ...store.criteria,
    criteria: store.criteria.criteria.map((c) =>
      c.id === criterionId ? { ...c, weight } : c,
    ),
  };
  await delay(undefined);
}

export async function setCriterionStatement(
  taskId: string,
  criterionId: string,
  statement: string,
): Promise<void> {
  void taskId;
  store.criteria = {
    ...store.criteria,
    criteria: store.criteria.criteria.map((c) =>
      c.id === criterionId ? { ...c, statement } : c,
    ),
  };
  await delay(undefined);
}

export async function removeCriterion(
  taskId: string,
  criterionId: string,
): Promise<void> {
  void taskId;
  store.criteria = {
    ...store.criteria,
    criteria: store.criteria.criteria.filter((c) => c.id !== criterionId),
  };
  await delay(undefined);
}

export async function setGroundTruth(
  trialId: string,
  criterionId: string,
  score: number,
): Promise<void> {
  void trialId;
  store.grade = {
    ...store.grade,
    entries: store.grade.entries.map((e) =>
      e.criterionId === criterionId ? { ...e, groundTruth: score } : e,
    ),
  };
  await delay(undefined);
}


/* ── credentials (SPEC §5.3c, §8.4j) ──────────────────────────────────── */

/**
 * These three mirror `GET/POST/DELETE /settings/credentials` field for field,
 * so swapping in the generated client stays a change to this file (SPEC §6.1).
 *
 * **`fetchCredentials` returns metadata and the server has nothing else to
 * return.** There is no `fetchCredentialSecret` here because there is no
 * endpoint behind one — the only path from a stored credential to plaintext is
 * the worker resolving it one step before a subprocess launch, which is not a
 * path the browser is on.
 */
export async function fetchCredentials(): Promise<readonly Credential[]> {
  return delay(store.credentials);
}

export async function addCredential(draft: CredentialDraft): Promise<Credential> {
  if (draft.secret.length < MIN_CREDENTIAL_LENGTH) {
    // The server refuses this independently and is the authority; refusing
    // here too keeps a value that will be rejected from travelling at all.
    throw new Error(
      `A credential shorter than ${MIN_CREDENTIAL_LENGTH} characters is refused: ` +
        "the artifact scrubber would replace every occurrence of it in trial " +
        "logs and verifier output, corrupting them.",
    );
  }
  if (
    store.credentials.some(
      (c) => c.provider === draft.provider && c.label === draft.label,
    )
  ) {
    throw new Error(
      `A ${draft.provider} credential named "${draft.label}" already exists; ` +
        "revoke it first to replace it.",
    );
  }
  const created: Credential = {
    id: `cred_${Math.random().toString(36).slice(2, 10)}`,
    provider: draft.provider,
    kind: draft.kind,
    label: draft.label,
    // The server computes both from the secret and returns only these. The
    // stand-in derives them from length and tail so the shape is right; the
    // value is meaningless either way, which is what makes it safe to fake.
    fingerprint: `${draft.secret.length}`.padStart(32, "0"),
    hint: draft.secret.trimStart().startsWith("{")
      ? "auth.json"
      : `${draft.secret.slice(0, 7)}…${draft.secret.slice(-4)}`,
    credentialSource: draft.kind === "oauth_subscription" ? "byo_oauth" : "byo_api_key",
    usable: !(draft.provider === "google" && draft.kind === "oauth_subscription"),
    unusableReason:
      draft.provider === "google" && draft.kind === "oauth_subscription"
        ? "google oauth_subscription has no verified credential mapping — its subscription terms are unresearched"
        : undefined,
    createdAt: new Date().toISOString(),
  };
  // The draft's `secret` is dropped here and never enters the store. That is
  // the same shape as the server, where the plaintext goes to a `SecretStore`
  // and only a reference reaches the row.
  store.credentials = [created, ...store.credentials];
  return delay(created);
}

export async function revokeCredential(credentialId: string): Promise<void> {
  // Revocation is a timestamp, not a delete (D14): a past trial's provenance
  // has to survive its credential. The list endpoint filters revoked rows out
  // by default, which is why this reads as a removal from the UI's side.
  store.credentials = store.credentials.filter((c) => c.id !== credentialId);
  await delay(undefined);
}
