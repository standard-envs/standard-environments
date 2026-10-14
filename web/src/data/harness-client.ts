import { API_BASE_URL } from "@/lib/api-base";

export interface HarnessTree {
  kind: "github" | "harbor" | "ge" | "private";
  repository: string;
  revision: string;
  paths: string[];
  sizes: Record<string, number>;
  entrypoints: string[];
  view: string;
}
export interface HarnessVersion {
  version_id: string;
  name: string;
  digest: string;
  parent: string | null;
  entrypoint: string | null;
  created_at: string;
}

/** Read a harness endpoint and retain the server's actionable refusal. */
export async function harnessRequest<T>(
  path: string,
  init?: RequestInit,
): Promise<T> {
  const response = await fetch(`${API_BASE_URL}/harnesses${path}`, init);
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(
      typeof body?.detail === "string"
        ? body.detail
        : `Request failed (${response.status})`,
    );
  }
  return response.json() as Promise<T>;
}

/** One encoded file URL is shared by preview and raw downloads. */
export function harnessFileUrl(
  name: string,
  view: string,
  revision: string,
  path: string,
  raw = false,
) {
  return `${API_BASE_URL}/harnesses/${encodeURIComponent(name)}/file?${new URLSearchParams({ view, revision, path, raw: String(raw) })}`;
}

/** Download the displayed upstream commit or the installed source archive. */
export function harnessArchiveUrl(
  name: string,
  view: string,
  tree: HarnessTree,
): string {
  if (
    tree.kind === "github" &&
    /^https:\/\/github\.com\/[\w.-]+\/[\w.-]+$/.test(tree.repository) &&
    /^[a-f0-9]{40}$/.test(tree.revision)
  ) {
    return `${tree.repository.replace(/\.git$/, "")}/archive/${tree.revision}.tar.gz`;
  }
  return `${API_BASE_URL}/harnesses/${encodeURIComponent(name)}/archive?${new URLSearchParams({ view, revision: tree.revision })}`;
}


/** Read source text with the same error handling for public and private files. */
export async function harnessText(url: string, signal?: AbortSignal): Promise<string> {
  const response = await fetch(url, { signal });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(typeof body?.detail === "string" ? body.detail : `Request failed (${response.status})`);
  }
  return response.text();
}

/** Build owner-scoped version routes in one place. */
export function privateHarnessUrl(version: string, action: "file" | "archive", path?: string): string {
  return `${API_BASE_URL}/harnesses/versions/${encodeURIComponent(version)}/${action}${path ? `?${new URLSearchParams({ path })}` : ""}`;
}
