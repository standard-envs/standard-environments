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
  readonly submittedAt: string;
  readonly kind: string;
  readonly status: PlatformJobStatus;
  readonly cancelRequestedAt: string | null;
  readonly estimatedUsd: number | null;
  readonly trialIds: readonly string[];
  readonly liveTrialIds: readonly string[];
  readonly lastError?: string;
}

export interface StartRunInput {
  readonly taskId: string;
  readonly agent: string;
  readonly model?: string;
  readonly credentialId?: string;
  readonly devUserId: string;
}

export class ApiRequestError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "ApiRequestError";
  }
}

const jobWireSchema = z.object({
  job_id: z.string().uuid(),
  submitted_at: z.string().datetime({ offset: true }),
  kind: z.string().min(1),
  status: z.enum(["pending", "running", "succeeded", "failed", "cancelled"]),
  cancel_requested_at: z.string().nullable().default(null),
  estimated_usd: z.number().nonnegative().nullable().default(null),
  trial_ids: z.array(z.string().uuid()).default([]),
  live_trial_ids: z.array(z.string().min(1)).default([]),
  last_error: z.string().nullable().optional(),
});

const taskIdentityWireSchema = z.object({ task_id: z.string().uuid() });

const trialWireSchema = z.object({
  trial_id: z.string().uuid(),
  task_id: z.string().uuid().nullable(),
  agent_name: z.string().min(1),
  model_name: z.string().nullable(),
  exception_type: z.string().nullable(),
  started_at: z.string().datetime({ offset: true }).nullable(),
  finished_at: z.string().datetime({ offset: true }).nullable(),
  cost_usd: z.number().nonnegative().nullable(),
  rewards: z.array(
    z.object({
      dimension: z.string().min(1),
      value: z.number().nullable(),
      status: z.enum(["scored", "errored"]),
      error: z.string().nullable(),
    }),
  ),
});

const agentRosterPageWireSchema = z.object({
  items: z.array(
    z.object({
      name: z.string().min(1),
      state: z.enum(["available", "unavailable"]),
      credential_provider: z
        .enum(["anthropic", "openai", "google"])
        .nullable(),
      credential_kinds: z.array(z.enum(["oauth_subscription", "api_key"])),
      satisfying_credential_id: z.string().uuid().nullable(),
      satisfying_credential_source: z
        .enum(["platform", "byo_oauth", "byo_api_key", "unknown"])
        .nullable(),
      reason: z.string().min(1).nullable(),
      model_catalog: z.object({
        state: z.enum(["runtime_default", "credential_derived", "unknown"]),
        choices: z.array(z.string()),
      }),
    }),
  ),
  total: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
});

const digestWireSchema = z.string().regex(/^sha256:[0-9a-f]{64}$/);

const taskReadWireSchema = z.object({
  task_id: z.string().uuid(),
  org: z.string().min(1),
  name: z.string().min(1),
  version: z.number().int().nonnegative(),
  digest: digestWireSchema,
  archive_digest: digestWireSchema.nullable(),
  state: z.enum([
    "draft",
    "validated",
    "submitted",
    "in_review",
    "changes_requested",
    "accepted",
    "rejected",
  ]),
  provenance: z.enum(["contributed", "benchmark_reference"]),
  visibility: z.enum([
    "private",
    "shared",
    "collaborative",
    "rfq_submitted",
    "benchmark",
    "listed",
  ]),
  contributor_id: z.string().min(1),
  forked_from_digest: digestWireSchema.nullable(),
  title: z.string(),
  summary: z.string().nullable(),
  domain: z.string().min(1),
  difficulty: z.string().nullable(),
  tags: z.array(z.string()),
  profile_version: z.string().nullable(),
  task_format_version: z.string().nullable(),
  has_structured_prompt: z.boolean(),
  has_golden_trajectory: z.boolean(),
  app_slugs: z.array(z.string()),
  created_at: z.string().datetime({ offset: true }),
  superseded_by_task_id: z.string().uuid().nullable(),
});

const taskPageWireSchema = z.object({
  items: z.array(taskReadWireSchema),
  total: z.number().int().nonnegative(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
});

export function isApiTrialId(value: string): boolean {
  return z.string().uuid().safeParse(value).success;
}

async function apiJson(path: string, devUserId: string): Promise<unknown> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: "GET",
    headers: { "X-Dev-User": devUserId },
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new Error(jobErrorDetail(payload, response.status));
  return payload;
}

/** Prove that a fixture-backed route names a task the launch API can read. */
export async function resolveLaunchTaskId(
  taskId: string,
  devUserId: string,
): Promise<string> {
  if (!isApiTrialId(taskId)) {
    throw new Error(
      `Task ${taskId} is preview-only and has no API task mapping; launch is unavailable.`,
    );
  }
  const wire = taskIdentityWireSchema.parse(
    await apiJson(`/tasks/${taskId}`, devUserId),
  );
  return wire.task_id;
}

async function parsedJobResponse(response: Response): Promise<PlatformJob> {
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = jobErrorDetail(payload, response.status);
    throw new ApiRequestError(detail, response.status);
  }
  const wire = jobWireSchema.parse(payload);
  return {
    id: wire.job_id,
    submittedAt: wire.submitted_at,
    kind: wire.kind,
    status: wire.status,
    cancelRequestedAt: wire.cancel_requested_at,
    estimatedUsd: wire.estimated_usd,
    trialIds: wire.trial_ids,
    liveTrialIds: wire.live_trial_ids,
    ...(wire.last_error ? { lastError: wire.last_error } : {}),
  };
}

async function jobRequest(path: string, init: RequestInit): Promise<PlatformJob> {
  return parsedJobResponse(await fetch(`${API_BASE_URL}${path}`, init));
}

function jobErrorDetail(payload: unknown, status: number): string {
  return requestErrorDetail(payload, status, "Job");
}

function requestErrorDetail(
  payload: unknown,
  status: number,
  subject: "Job" | "Task",
): string {
  if (!payload || typeof payload !== "object" || !("detail" in payload)) {
    return `${subject} request failed with HTTP ${status}`;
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
  return `${subject} request failed with HTTP ${status}`;
}

/** Launch one task/agent pair through the durable platform job seam. */
export async function startRun(input: StartRunInput): Promise<PlatformJob> {
  const taskId = await resolveLaunchTaskId(input.taskId, input.devUserId);
  return jobRequest("/jobs", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "X-Dev-User": input.devUserId,
    },
    body: JSON.stringify({
      task_id: taskId,
      agents: [input.agent],
      ...(input.model ? { models: [input.model] } : {}),
      ...(input.credentialId ? { credential_id: input.credentialId } : {}),
    }),
  });
}

/** Read durable state; TanStack Query owns how often this is called. */
export function fetchJob(jobId: string, devUserId: string): Promise<PlatformJob> {
  return jobRequest(`/jobs/${jobId}`, {
    method: "GET",
    headers: { "X-Dev-User": devUserId },
  });
}

/** Resolve the server-owned active job pointer for exactly one user/task scope. */
export async function fetchActiveJob(
  taskId: string,
  devUserId: string,
  signal?: AbortSignal,
): Promise<PlatformJob | null> {
  const response = await fetch(
    `${API_BASE_URL}/jobs/active?task_id=${encodeURIComponent(taskId)}`,
    {
      method: "GET",
      headers: { "X-Dev-User": devUserId },
      signal,
    },
  );
  if (response.status === 404) return null;
  return parsedJobResponse(response);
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

export async function fetchTaskList(
  devUserId: string,
  offset = 0,
  limit = 50,
  signal?: AbortSignal,
): Promise<Page<TaskSummary>> {
  const response = await fetch(
    `${API_BASE_URL}/tasks?offset=${encodeURIComponent(offset)}&limit=${encodeURIComponent(limit)}`,
    {
      method: "GET",
      headers: { "X-Dev-User": devUserId },
      signal,
    },
  );
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(requestErrorDetail(payload, response.status, "Task"));
  }
  const wire = taskPageWireSchema.parse(payload);
  if (wire.offset !== offset || wire.limit !== limit) {
    throw new Error("Task page does not match the requested window");
  }
  return {
    ...wire,
    items: wire.items.map((task) => ({
      id: task.task_id,
      org: task.org,
      name: task.name,
      title: task.title,
      domain: task.domain,
      state: task.state,
      version: String(task.version),
      updatedAt: task.created_at,
      criteriaCount: null,
      lastScore: null,
    })),
  };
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

export async function fetchAgentRoster(
  devUserId: string,
  signal?: AbortSignal,
): Promise<Page<AgentRosterEntry>> {
  const response = await fetch(`${API_BASE_URL}/agents`, {
    method: "GET",
    headers: { "X-Dev-User": devUserId },
    signal,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new Error(jobErrorDetail(payload, response.status));
  const wire = agentRosterPageWireSchema.parse(payload);
  return {
    ...wire,
    items: wire.items.map((agent) => ({
      name: agent.name,
      state: agent.state,
      ...(agent.credential_provider
        ? { credentialProvider: agent.credential_provider }
        : {}),
      credentialKinds: agent.credential_kinds,
      ...(agent.satisfying_credential_id
        ? { satisfyingCredentialId: agent.satisfying_credential_id }
        : {}),
      ...(agent.satisfying_credential_source
        ? { satisfyingCredentialSource: agent.satisfying_credential_source }
        : {}),
      ...(agent.reason ? { reason: agent.reason } : {}),
      modelCatalog: {
        state: agent.model_catalog.state,
        choices: agent.model_catalog.choices,
      },
    })),
  };
}

async function fetchApiTrial(trialId: string, devUserId?: string) {
  if (!devUserId) {
    throw new Error(`Trial ${trialId} is an API trial but no viewer identity is available.`);
  }
  return trialWireSchema.parse(await apiJson(`/trials/${trialId}`, devUserId));
}

export async function fetchTranscript(
  trialId: string,
  devUserId?: string,
): Promise<Transcript> {
  if (!isApiTrialId(trialId)) return delay({ ...fixtures.transcript, trialId });
  const trial = await fetchApiTrial(trialId, devUserId);
  if (trial.started_at === null || trial.cost_usd === null) {
    throw new Error(`Authoritative trial ${trialId} is not available yet.`);
  }
  const started = Date.parse(trial.started_at);
  const finished = trial.finished_at ? Date.parse(trial.finished_at) : started;
  return {
    trialId: trial.trial_id,
    agent: trial.agent_name,
    model: trial.model_name ?? "runtime default",
    status: trial.exception_type
      ? "error"
      : trial.finished_at
        ? "complete"
        : "running",
    startedAt: trial.started_at,
    durationMs: Math.max(0, finished - started),
    costUsd: trial.cost_usd,
    // The trial API currently promotes run metadata and rewards, but not ATIF
    // transcript steps. An empty authoritative timeline is honest; replaying
    // the demo steps under this UUID would manufacture evidence.
    steps: [],
  };
}

export async function fetchGrade(
  trialId: string,
  devUserId?: string,
): Promise<GradeReport> {
  if (!isApiTrialId(trialId)) return delay({ ...store.grade, trialId });
  const trial = await fetchApiTrial(trialId, devUserId);
  const aggregate = trial.rewards.find(
    (reward) => reward.dimension === "reward" && reward.status === "scored",
  );
  if (aggregate?.value === null || aggregate?.value === undefined) {
    throw new Error(`Authoritative grade for trial ${trialId} is not available yet.`);
  }
  return {
    trialId: trial.trial_id,
    aggregation: "reported",
    total: aggregate.value,
    // Reward dimensions are not criterion ids. The API explicitly documents
    // per-criterion detail as a separate reward-details artifact, so mapping
    // dimensions into criterion rows would manufacture a join that does not
    // exist. Show the authoritative aggregate and keep detail empty.
    entries: [],
  };
}

/** Preserve the authoritative trial-to-task association for navigation. */
export async function fetchTrialTaskId(
  trialId: string,
  devUserId: string,
): Promise<string | null> {
  if (!isApiTrialId(trialId)) return fixtures.TASK_ID;
  return (await fetchApiTrial(trialId, devUserId)).task_id;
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
