/** Repositories connected through the platform's GitHub App, and their `ge.toml`. */
import { z } from "zod";

import { ApiRequestError, requestErrorDetail } from "./client";

import { API_BASE_URL } from "@/lib/api-base";

const repositorySchema = z.object({
  github_repo_id: z.number().int(),
  full_name: z.string(),
  default_branch: z.string(),
  private: z.boolean(),
});

const installationSchema = z.object({
  installation_id: z.number().int(),
  account_login: z.string(),
  account_type: z.string(),
  repositories: z.array(repositorySchema),
});

const connectSchema = z.object({ installations: z.array(installationSchema) });

const startSchema = z.object({ authorize_url: z.string(), install_url: z.string() });

const sourceSchema = z.object({
  source_id: z.string(),
  installation_id: z.number().int(),
  github_repo_id: z.number().int(),
  full_name: z.string(),
  default_branch: z.string(),
  manifest_path: z.string(),
  created_at: z.string(),
});

const manifestSchema = z.object({
  status: z.enum(["found", "missing", "invalid", "disconnected", "no-access"]),
  commit: z.string().nullable(),
  reason: z.string().nullable(),
  full_name: z.string(),
  default_branch: z.string(),
});

export type GithubRepository = z.infer<typeof repositorySchema>;
export type GithubInstallation = z.infer<typeof installationSchema>;
export type GithubConnection = z.infer<typeof connectSchema>;
export type GithubStart = z.infer<typeof startSchema>;
export type RepoSource = z.infer<typeof sourceSchema>;
export type RepoManifestStatus = z.infer<typeof manifestSchema>;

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
  return call("/github/start", startSchema);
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

/** The caller's connected repositories, newest first. */
/** The most sources one list request returns (the API's `limit` cap). */
export const MAX_REPO_SOURCES = 200;

/** The caller's newest sources, as many as the API allows in one page. */
export function fetchRepoSources(signal?: AbortSignal): Promise<RepoSource[]> {
  return call(`?limit=${MAX_REPO_SOURCES}`, z.array(sourceSchema), { signal });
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
