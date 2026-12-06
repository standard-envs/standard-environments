import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

import { fetchCheckedText, fetchSchemaJson } from "./schema-request";

/** One MCP server record returned by M1's `/mcp-catalog` endpoints. */
export const mcpServerSchema = z.object({
  slug: z.string(),
  name: z.string(),
  group: z.string(),
  language: z.string(),
  transport: z.string(),
  upstream: z.string().nullable(),
  version_or_pin: z.string().nullable(),
  tool_count: z.number().int().nullable(),
  needs_credentials: z.boolean().nullable(),
  description: z.string().nullable(),
  tool_names: z.array(z.string()),
  license: z.string().nullable(),
  digest: z.string(),
  updated_at: z.string(),
});

/** Bare list envelope for `GET /mcp-catalog`. */
export const mcpServerListSchema = z.array(mcpServerSchema);

/** Source tree schema matching M1's `/{slug}/tree` (`kind: "mcp"`, `view: "original"`). */
export const mcpSourceTreeSchema = z.object({
  kind: z.literal("mcp"),
  repository: z.string(),
  revision: z.string(),
  paths: z.array(z.string()),
  sizes: z.record(z.string(), z.number().int()),
  entrypoints: z.array(z.string()),
  view: z.literal("original"),
});

export type McpServer = z.infer<typeof mcpServerSchema>;
export type McpSourceTree = z.infer<typeof mcpSourceTreeSchema>;

/** Perform a schema-validated JSON GET against an MCP catalogue endpoint. */
function mcpRequest<T>(url: string, schema: z.ZodType<T>, signal?: AbortSignal): Promise<T> {
  return fetchSchemaJson(url, schema, "MCP catalogue response was invalid. Reload and try again.", { signal });
}

/** List all real, distinct MCP servers in the catalogue. */
export function fetchMcpCatalog(signal?: AbortSignal): Promise<McpServer[]> {
  return mcpRequest(`${API_BASE_URL}/mcp-catalog`, mcpServerListSchema, signal);
}

/** Read metadata for a single MCP server by slug. */
export function fetchMcpServer(slug: string, signal?: AbortSignal): Promise<McpServer> {
  return mcpRequest(`${API_BASE_URL}/mcp-catalog/${encodeURIComponent(slug)}`, mcpServerSchema, signal);
}

/** Read the stored CAS file tree for an MCP server. */
export function fetchMcpTree(slug: string, signal?: AbortSignal): Promise<McpSourceTree> {
  return mcpRequest(`${API_BASE_URL}/mcp-catalog/${encodeURIComponent(slug)}/tree`, mcpSourceTreeSchema, signal);
}

/** Build the preview or raw download URL for one MCP source file. */
export function mcpFileUrl(slug: string, revision: string, path: string, raw = false): string {
  return `${API_BASE_URL}/mcp-catalog/${encodeURIComponent(slug)}/file?${new URLSearchParams({
    path,
    revision,
    ...(raw ? { raw: "true" } : {}),
  })}`;
}

/** Build the tarball download URL for an MCP server's stored CAS archive. */
export function mcpArchiveUrl(slug: string): string {
  return `${API_BASE_URL}/mcp-catalog/${encodeURIComponent(slug)}/archive`;
}

/** Fetch UTF-8 preview text for a file inside an MCP server archive. */
export function fetchMcpFile(slug: string, revision: string, path: string, signal?: AbortSignal): Promise<string> {
  return fetchCheckedText(mcpFileUrl(slug, revision, path, false), signal);
}
