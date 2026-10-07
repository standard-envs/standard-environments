import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";
import { requestErrorDetail } from "./client";

const sourceSchema = z.object({
  source_id: z.string(),
  source_kind: z.enum(["github", "upload", "skillhub"]),
  source_url: z.string().nullable(),
  source_revision: z.string().nullable(),
  skill_path: z.string(),
  name: z.string(),
  description: z.string(),
  license: z.string(),
  manifest_digest: z.string(),
  bundle_digest: z.string(),
  file_count: z.number(),
  size_bytes: z.number(),
});
const candidateSchema = z.object({
  variant: z.number(),
  task_name: z.string(),
  status: z.enum(["retained", "skipped", "failed", "infra_failed"]),
  reason: z.string().nullish(),
  reason_code: z.string().nullish(),
  task_id: z.string().nullish(),
  task_digest: z.string().nullish(),
});
const projectSchema = z.object({
  repository_url: z.string(),
  commit: z.string(),
  comparison_commit: z.string().nullable(),
});
const optionsSchema = z.object({
  model: z.string(),
  reasoning_effort: z.string(),
  max_tasks_per_skill: z.number().nullable(),
  project: projectSchema.nullish(),
  assignment: z.string().nullish(),
});
const generationSchema = z.object({
  generation_id: z.string(),
  job_id: z.string(),
  status: z.string(),
  stage: z.string().nullable(),
  source: sourceSchema,
  options: optionsSchema,
  candidates: z.array(candidateSchema),
  created_at: z.string(),
  updated_at: z.string(),
  error: z.string().nullable(),
});
const generationPageSchema = z.object({
  items: z.array(generationSchema),
  total: z.number(),
  limit: z.number(),
  offset: z.number(),
});
const hubPageSchema = z.object({
  items: z.array(
    z.object({
      path: z.string(),
      name: z.string(),
      description: z.string(),
      license: z.string(),
      source_url: z.string().nullable(),
      source_revision: z.string(),
    }),
  ),
  total: z.number(),
});
export type SkillSource = z.infer<typeof sourceSchema>;
export type SkillGeneration = z.infer<typeof generationSchema>;
export type SkillGenerationPage = z.infer<typeof generationPageSchema>;
export type SkillCandidate = z.infer<typeof candidateSchema>;
export type SkillHubPage = z.infer<typeof hubPageSchema>;
export interface GenerationSubmission {
  source_id: string;
  credential_id: string;
  model: string;
  reasoning_effort: string;
  max_tasks_per_skill: number | null;
  idempotency_key: string;
  project?: z.infer<typeof projectSchema> | null;
  assignment?: string | null;
}

/** A refused response can be retried with changed inputs; ambiguous failures retain the request key. */
export class Skill2EnvRequestError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "Skill2EnvRequestError";
  }
}

/** Reads private metadata without caching and preserves the server's rejection message. */
async function skillJson(path: string, init?: RequestInit): Promise<unknown> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    cache: "no-store",
    ...init,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok)
    throw new Skill2EnvRequestError(
      requestErrorDetail(payload, response.status, "Skill2Env"),
      response.status,
    );
  return payload;
}

/** Sends one structured mutation without tying durable generation to a page lifetime. */
function post(path: string, body: unknown) {
  return skillJson(path, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
}

/** Deployment availability remains separate from an empty portfolio or catalog. */
export async function fetchSkill2EnvConfig(signal?: AbortSignal) {
  return z
    .object({
      enabled: z.boolean(),
      reasoning_efforts: z.array(z.string()),
      default_model: z.string(),
      default_effort: z.string(),
      max_upload_bytes: z.number().int().positive(),
    })
    .parse(await skillJson("/skill2env/config", { signal }));
}

/** Searches refreshed GitHub SkillHub metadata without downloading skill contents. */
export async function fetchSkillHub(
  q: string,
  offset = 0,
  signal?: AbortSignal,
): Promise<SkillHubPage> {
  const query = new URLSearchParams({ q, offset: String(offset), limit: "20" });
  return hubPageSchema.parse(
    await skillJson(`/skill2env/skillhub?${query}`, { signal }),
  );
}

/** Resolves a source to immutable single-skill previews before generation. */
export async function previewSkillSource(
  input:
    | { kind: "github" | "skillhub"; value: string }
    | { kind: "upload"; file: File },
): Promise<SkillSource[]> {
  const payload =
    input.kind === "upload"
      ? await skillJson("/skill2env/sources/upload", {
          method: "POST",
          headers: { "content-type": "application/zip" },
          body: input.file,
        })
      : await post(
          `/skill2env/sources/${input.kind}`,
          input.kind === "github"
            ? { url: input.value }
            : { path: input.value },
        );
  return z.object({ items: z.array(sourceSchema) }).parse(payload).items;
}

/** Reads one owner-scoped history page without discarding its pagination metadata. */
export async function fetchSkillGenerations(
  offset = 0,
  signal?: AbortSignal,
): Promise<SkillGenerationPage> {
  return generationPageSchema.parse(
    await skillJson(`/skill2env/generations?offset=${offset}&limit=50`, { signal }),
  );
}

/** Reads one owned generation so exact-version validation can report durable progress. */
export async function fetchSkillGeneration(
  id: string,
  signal?: AbortSignal,
): Promise<SkillGeneration> {
  return generationSchema.parse(
    await skillJson(`/skill2env/generations/${encodeURIComponent(id)}`, { signal }),
  );
}

/** Submits the same immutable request key on retries after an uncertain response. */
export async function generateSkill(
  input: GenerationSubmission,
): Promise<SkillGeneration> {
  return generationSchema.parse(await post("/skill2env/generations", input));
}

/** Cancellation is an explicit owner action, never an unmount side effect. */
export async function cancelSkillGeneration(id: string): Promise<void> {
  await post(`/skill2env/generations/${encodeURIComponent(id)}/cancel`, {});
}

/** Adds a validated exact version without replacing the benchmark's existing order. */
export async function appendGeneratedTask(
  benchmarkId: string,
  candidate: Pick<SkillCandidate, "task_id" | "task_digest">,
): Promise<void> {
  await post(
    `/custom-benchmarks/${encodeURIComponent(benchmarkId)}/tasks/append`,
    { tasks: [{ task_id: candidate.task_id, digest: candidate.task_digest }] },
  );
}

const sharingRequestSchema = z.object({
  request_id: z.string(),
  task_id: z.string(),
  digest: z.string(),
  status: z.string(),
  selected_trial_ids: z.array(z.string()),
});
export type SkillSharingRequest = z.infer<typeof sharingRequestSchema>;

/** Reads durable owner review requests for this exact task version. */
export async function fetchSkillSharingRequests(
  taskId: string,
  signal?: AbortSignal,
): Promise<SkillSharingRequest[]> {
  return z
    .object({ items: z.array(sharingRequestSchema) })
    .parse(
      await skillJson(
        `/skill2env/tasks/${encodeURIComponent(taskId)}/sharing-requests`,
        { signal },
      ),
    ).items;
}

/** Requests review of this exact version; historical trials stay private by default. */
export async function requestSkillSharing(
  taskId: string,
  selectedTrialIds: string[],
): Promise<SkillSharingRequest> {
  return sharingRequestSchema.parse(
    await post(
      `/skill2env/tasks/${encodeURIComponent(taskId)}/sharing-requests`,
      { selected_trial_ids: selectedTrialIds },
    ),
  );
}

/** Withdraws this owner's pending request without exposing historical trials. */
export async function withdrawSkillSharing(requestId: string): Promise<void> {
  await post(
    `/skill2env/sharing-requests/${encodeURIComponent(requestId)}/withdraw`,
    {},
  );
}

const historySchema = z.object({
  versions: z.array(
    z.object({
      task_id: z.string(),
      digest: z.string(),
      version: z.number().int(),
      current: z.boolean(),
    }),
  ),
  runs: z.array(
    z.object({
      job_id: z.string(),
      task_id: z.string(),
      status: z.string(),
      earlier_task_version: z.boolean(),
      created_at: z.string(),
    }),
  ),
});
export type SkillTaskHistory = z.infer<typeof historySchema>;

/** Reads retained version history; ordinary private tasks have no Skill2Env origin. */
export async function fetchSkillTaskHistory(
  taskId: string,
  signal?: AbortSignal,
): Promise<SkillTaskHistory | null> {
  try {
    return historySchema.parse(
      await skillJson(
        `/skill2env/tasks/${encodeURIComponent(taskId)}/history`,
        { signal },
      ),
    );
  } catch (error) {
    if (error instanceof Skill2EnvRequestError && error.status === 404)
      return null;
    throw error;
  }
}

/** Queues credential-free validation for the exact edited task version. */
export async function revalidateSkillTask(
  taskId: string,
): Promise<SkillGeneration> {
  return generationSchema.parse(
    await post(`/skill2env/tasks/${encodeURIComponent(taskId)}/revalidate`, {}),
  );
}

/** Previews only the selected terminal jobs and binds the server's guarded deletion token. */
export async function previewOwnerRunDeletion(jobIds: string[]) {
  return z
    .object({
      preview_token: z.string(),
      job_ids: z.array(z.string()),
      expires_at: z.string(),
    })
    .parse(await post("/runs/delete/preview", { job_ids: jobIds }));
}

/** Deletes only the previewed owner jobs; failed outcomes remain visible for retry. */
export async function deleteOwnerRuns(previewToken: string) {
  return z
    .object({
      purge_id: z.string(),
      deleted_job_ids: z.array(z.string()),
      failed_job_ids: z.array(z.string()),
    })
    .parse(await post("/runs/delete", { preview_token: previewToken }));
}
