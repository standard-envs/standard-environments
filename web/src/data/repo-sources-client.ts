/** Repositories connected through the platform's GitHub App, and their `se.toml`. */
import { z } from "zod";

import { ApiRequestError, requestErrorDetail } from "./client";

import { githubCallbackQuery } from "@/lib/github-callback";
import { API_BASE_URL } from "@/lib/api-base";

const repositorySchema = z.object({
  github_repo_id: z.number().int(),
  full_name: z.string(),
  default_branch: z.string(),
  private: z.boolean(),
  // Not listed by the caller's previous connect for this installation.
  added: z.boolean().default(false),
});

const installationSchema = z.object({
  installation_id: z.number().int(),
  account_login: z.string(),
  account_type: z.string(),
  repositories: z.array(repositorySchema),
});

const connectSchema = z.object({ installations: z.array(installationSchema) });

const startSchema = z.object({ authorize_url: z.string(), install_url: z.string() });

const setSchema = z.object({
  path: z.string(),
  status: z.enum(["found", "missing", "invalid"]),
  reason: z.string().nullable(),
});

const snapshotSchema = z.object({
  status: z.enum(["found", "missing", "invalid", "disconnected", "no-access"]),
  commit: z.string().nullable(),
  reason: z.string().nullable(),
  // Every eval set: each se.toml in the repository, or evals/ when it has none.
  sets: z.array(setSchema),
});

const sourceSchema = z.object({
  source_id: z.string(),
  installation_id: z.number().int(),
  github_repo_id: z.number().int(),
  full_name: z.string(),
  default_branch: z.string(),
  manifest_path: z.string(),
  created_at: z.string(),
  // The stored default-branch read; null until the first read.
  snapshot: snapshotSchema.nullable().default(null),
  // When an event marked the stored snapshot stale; null means current.
  snapshot_stale_at: z.string().nullable().default(null),
  // The benchmark each eval set keeps; a null path is a link from before eval sets.
  benchmarks: z.array(
    z.object({
      manifest_path: z.string().nullable(),
      benchmark_id: z.string(),
      current_import_id: z.string().nullable(),
    }),
  ),
});

const importTaskSchema = z.object({
  path: z.string(),
  state: z.enum(["pending", "done", "failed"]),
  task_id: z.string().nullable(),
  trusted: z.boolean(),
  reason: z.string().nullable(),
});

const importSchema = z.object({
  import_id: z.string(),
  source_id: z.string(),
  manifest_path: z.string().nullable(),
  commit_sha: z.string(),
  state: z.enum(["running", "done", "failed"]),
  reason: z.string().nullable(),
  created_at: z.string(),
  finished_at: z.string().nullable(),
  tasks: z.array(importTaskSchema),
  human_review_task_count: z.number().int().nonnegative().optional(),
});

const repoBenchmarkSchema = z.object({
  benchmark_id: z.string(),
  source_id: z.string(),
  manifest_path: z.string().nullable(),
  import_id: z.string().nullable(),
});

const manifestSchema = snapshotSchema.extend({
  full_name: z.string(),
  default_branch: z.string(),
});

const treeSchema = z.object({
  commit: z.string(),
  // GitHub cut the list short, so no path is listed.
  truncated: z.boolean(),
  paths: z.array(z.string()),
  sizes: z.record(z.string(), z.number()),
});

const evalTreeFileSchema = z.object({
  path: z.string(),
  size: z.number().int().nonnegative(),
});

const evalTreeSchema = z.object({
  source_id: z.string(),
  full_name: z.string(),
  path: z.string(),
  revision: z.string().regex(/^[0-9a-f]{40}$/),
  files: z.array(evalTreeFileSchema),
});

const evalFileSchema = z.object({
  path: z.string(),
  size: z.number().int().nonnegative(),
  binary: z.boolean(),
  truncated: z.boolean(),
  text: z.string().nullable(),
});

export type GithubRepository = z.infer<typeof repositorySchema>;
export type GithubInstallation = z.infer<typeof installationSchema>;
export type GithubConnection = z.infer<typeof connectSchema>;
export type GithubStart = z.infer<typeof startSchema>;
export type RepoSource = z.infer<typeof sourceSchema>;
export type RepoSnapshot = z.infer<typeof snapshotSchema>;
export type RepoManifestStatus = z.infer<typeof manifestSchema>;
export type RepoImport = z.infer<typeof importSchema>;
export type RepoBenchmark = z.infer<typeof repoBenchmarkSchema>;
export type RepoTree = z.infer<typeof treeSchema>;
export type RepoSet = z.infer<typeof setSchema>;
export type RepoSetBenchmark = RepoSource["benchmarks"][number];
export type CommittedEvalTree = z.infer<typeof evalTreeSchema>;
export type CommittedEvalFile = z.infer<typeof evalFileSchema>;

/** Publication target identifying one committed eval folder (`evals/<name>`) in a connected repo. */
export type CommittedEvalTarget =
  | { readonly path: string; readonly repositoryId: number; readonly repository: null }
  | { readonly path: string; readonly repositoryId: null; readonly repository: string };

/** Retry committed-eval reads once only on transient 5xx/408/429 or network errors. */
export function shouldRetryCommittedEval(count: number, error: Error): boolean {
  if (count >= 1 || error instanceof z.ZodError) return false;
  if (error instanceof ApiRequestError) {
    return error.status >= 500 || error.status === 408 || error.status === 429;
  }
  return true;
}

/** Query keys for owner-scoped committed eval reads under `/repo-sources/eval-tree`. */
export const repoSourcesKeys = {
  /** Committed eval file list at the default branch's newest commit. */
  evalTree: (userId: string, target: CommittedEvalTarget) =>
    ["repo-sources", userId, "eval-tree", target.path, target.repositoryId, target.repository] as const,
  /** Prefix matching every cached committed-eval file read for *userId* and *target*. */
  evalFiles: (userId: string, target: CommittedEvalTarget) =>
    ["repo-sources", userId, "eval-file", target.path, target.repositoryId, target.repository] as const,
  /** One committed eval file pinned to *revision*. */
  evalFile: (userId: string, target: CommittedEvalTarget, revision: string, file: string) =>
    ["repo-sources", userId, "eval-file", target.path, target.repositoryId, target.repository, revision, file] as const,
};

/** Encode publication target and optional revision/file params for committed-eval reads. */
function committedEvalQuery(
  target: CommittedEvalTarget,
  extra?: { readonly revision?: string; readonly file?: string },
): string {
  const params = new URLSearchParams({ path: target.path });
  if (target.repositoryId !== null) params.set("repository_id", String(target.repositoryId));
  else params.set("repository", target.repository);
  if (extra?.revision !== undefined) params.set("revision", extra.revision);
  if (extra?.file !== undefined) params.set("file", extra.file);
  return params.toString();
}

/** One call to the API's repo-source routes, parsed by *schema*. */
async function call<T>(path: string, schema: z.ZodType<T>, init?: RequestInit): Promise<T> {
  return schema.parse(await send(path, init));
}

/** One call to the API's repo-source routes; its JSON body, or null on 204. */
async function send(path: string, init?: RequestInit): Promise<unknown> {
  const response = await fetch(`${API_BASE_URL}/repo-sources${path}`, init);
  const payload: unknown =
    response.status === 204 ? null : await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiRequestError(
      requestErrorDetail(payload, response.status, "Repository"),
      response.status,
    );
  }
  return payload;
}

/** GitHub's sign-in and the App's install page; their `state` lets only this user
 *  finish the round trip. */
export function githubStart(): Promise<GithubStart> {
  return call(`/github/start?${githubCallbackQuery()}`, startSchema);
}

/** Prove which App installations the user may use, listing their repositories. */
export function connectGithub(input: {
  readonly code: string;
  readonly state: string;
}): Promise<GithubConnection> {
  return call("/github/connect", connectSchema, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ code: input.code, state: input.state }),
  });
}

/** A connection the callback popup posted, or null for anything else. */
export function parseGithubConnection(value: unknown): GithubConnection | null {
  const parsed = connectSchema.safeParse(value);
  return parsed.success ? parsed.data : null;
}

/** The caller's connected repositories, newest first; no limit, since the 200 had no incident. */
export function fetchRepoSources(signal?: AbortSignal): Promise<RepoSource[]> {
  return call("", z.array(sourceSchema), { signal });
}

/** Connect one repository from a connection's list. */
export function addRepoSource(
  installationId: number,
  repository: GithubRepository,
): Promise<RepoSource> {
  return call("", sourceSchema, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      installation_id: installationId,
      github_repo_id: repository.github_repo_id,
    }),
  });
}

/** Forget a connected repository. */
export async function removeRepoSource(sourceId: string): Promise<void> {
  await send(`/${sourceId}`, { method: "DELETE" });
}

/** Whether the repository's manifest is found, missing, invalid, or the App was removed. */
export function fetchRepoManifest(
  sourceId: string,
  signal?: AbortSignal,
): Promise<RepoManifestStatus> {
  return call(`/${sourceId}/manifest`, manifestSchema, { signal });
}

/** The files of the caller's repository at its default branch's newest commit. */
export function fetchRepoTree(sourceId: string, signal?: AbortSignal): Promise<RepoTree> {
  return call(`/${sourceId}/tree`, treeSchema, { signal });
}

/** Import one eval set's committed tasks at the default branch's newest commit; a null
 *  set (a link from before eval sets) imports the repository's only one. */
export function startRepoImport(
  sourceId: string,
  manifestPath: string | null,
): Promise<RepoImport> {
  return call(`/${sourceId}/imports`, importSchema, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ manifest_path: manifestPath }),
  });
}

/** The repository's newest imports of one eval set (every set's for a null one, a link
 *  from before eval sets), each with its task folders. */
export function fetchRepoImports(
  sourceId: string,
  manifestPath: string | null,
  signal?: AbortSignal,
): Promise<RepoImport[]> {
  const query = manifestPath ? `?${new URLSearchParams({ manifest_path: manifestPath })}` : "";
  return call(`/${sourceId}/imports${query}`, z.array(importSchema), { signal });
}

/** Move the repository's benchmark to a finished import, to back out to it. */
export function makeImportCurrent(
  sourceId: string,
  importId: string,
): Promise<RepoBenchmark> {
  return call(`/${sourceId}/imports/${importId}/current`, repoBenchmarkSchema, {
    method: "POST",
  });
}

/** Keep a custom benchmark on one eval set's imports. */
export function linkRepoBenchmark(
  sourceId: string,
  benchmarkId: string,
  manifestPath: string,
): Promise<RepoBenchmark> {
  return call(`/${sourceId}/benchmark`, repoBenchmarkSchema, {
    method: "PUT",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ benchmark_id: benchmarkId, manifest_path: manifestPath }),
  });
}

/** Read one committed eval's file list at the default branch's newest commit. */
export function fetchCommittedEvalTree(
  target: CommittedEvalTarget,
  revision?: string,
  signal?: AbortSignal,
): Promise<CommittedEvalTree> {
  return call(`/eval-tree?${committedEvalQuery(target, { revision })}`, evalTreeSchema, { signal });
}

/** Read one committed eval file at the exact *revision* returned by `fetchCommittedEvalTree`. */
export function fetchCommittedEvalFile(
  target: CommittedEvalTarget,
  revision: string,
  file: string,
  signal?: AbortSignal,
): Promise<CommittedEvalFile> {
  return call(`/eval-tree/file?${committedEvalQuery(target, { revision, file })}`, evalFileSchema, { signal });
}
