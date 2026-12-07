import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

import { fetchCheckedText, fetchSchemaJson } from "./schema-request";

export const HARNESS_VIEWS = ["original", "adapter"] as const;
export type HarnessView = (typeof HARNESS_VIEWS)[number];

export const harnessTreeSchema = z.object({
  kind: z.enum(["github", "harbor", "ge", "private"]),
  repository: z.string(),
  revision: z.string(),
  paths: z.array(z.string()),
  sizes: z.record(z.string(), z.number().int()),
  entrypoints: z.array(z.string()),
  view: z.enum([...HARNESS_VIEWS, "private"]),
});
export const harnessVersionSchema = z.object({
  version_id: z.uuid(),
  name: z.string(),
  digest: z.string(),
  parent: z.string().nullable(),
  entrypoint: z.string().nullable(),
  upstream_url: z.string().nullable(),
  upstream_revision: z.string().nullable(),
  created_at: z.iso.datetime({ offset: true }),
});
export const harnessVersionsSchema = z.array(harnessVersionSchema);
export type HarnessTree = z.infer<typeof harnessTreeSchema>;
export type HarnessVersion = z.infer<typeof harnessVersionSchema>;

/** Read a harness endpoint and retain the server's actionable refusal. */
export async function harnessRequest<T>(
  path: string,
  schema: z.ZodType<T>,
  init?: RequestInit,
): Promise<T> {
  return fetchSchemaJson(
    `${API_BASE_URL}/harnesses${path}`,
    schema,
    "Harness response was invalid. Reload and try again.",
    init,
  );
}

/** One encoded file URL is shared by preview and raw downloads. */
export function harnessFileUrl(
  name: string,
  view: HarnessView,
  revision: string,
  path: string,
  raw = false,
) {
  return `${API_BASE_URL}/harnesses/${encodeURIComponent(name)}/file?${new URLSearchParams({ view, revision, path, raw: String(raw) })}`;
}

/** Download the displayed upstream commit or the installed source archive. */
export function harnessArchiveUrl(
  name: string,
  view: HarnessView,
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
  return fetchCheckedText(url, signal);
}

/** Build owner-scoped version routes in one place. */
export function privateHarnessUrl(version: string, action: "file" | "archive", path?: string): string {
  return `${API_BASE_URL}/harnesses/versions/${encodeURIComponent(version)}/${action}${path ? `?${new URLSearchParams({ path })}` : ""}`;
}
