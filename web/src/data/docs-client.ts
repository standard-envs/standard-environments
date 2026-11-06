import { z } from "zod";

import { ApiRequestError } from "./client";
import { API_BASE_URL } from "@/lib/api-base";

export interface DocsInline {
  type: string;
  text?: string;
  href?: string;
  styles?: Record<string, string | boolean>;
  content?: DocsInline[];
}

/** The inline or structured cell stored in a documentation table. */
export type DocsTableCell = DocsInline[] | { type?: string; content: DocsInline[]; props?: Record<string, unknown> };

/** Table geometry and cells returned by the documentation API. */
export interface DocsTableContent {
  type: string;
  columnWidths?: (number | null)[];
  headerRows?: number;
  headerCols?: number;
  rows: { cells: DocsTableCell[] }[];
}

export interface DocsBlock {
  id: string;
  type: string;
  props?: Record<string, unknown>;
  content?: DocsInline[] | DocsTableContent;
  children?: DocsBlock[];
}

const inlineSchema: z.ZodType<DocsInline> = z.lazy(/** Resolve recursive inline children. */ () => z.object({
  type: z.string(), text: z.string().optional(), href: z.string().optional(),
  styles: z.record(z.string(), z.union([z.string(), z.boolean()])).optional(),
  content: z.array(inlineSchema).optional(),
}));
const tableCellSchema: z.ZodType<DocsTableCell> = z.union([
  z.array(inlineSchema),
  z.object({ type: z.string().optional(), content: z.array(inlineSchema).default([]), props: z.record(z.string(), z.unknown()).optional() }),
]);
const tableContentSchema: z.ZodType<DocsTableContent> = z.object({
  type: z.string(), columnWidths: z.array(z.number().nullable()).optional(),
  headerRows: z.number().optional(), headerCols: z.number().optional(),
  rows: z.array(z.object({ cells: z.array(tableCellSchema) })),
});
export const docsBlockSchema: z.ZodType<DocsBlock> = z.lazy(/** Resolve recursive child blocks. */ () => z.object({
  id: z.string().min(1), type: z.string().min(1), props: z.record(z.string(), z.unknown()).optional(),
  content: z.union([z.array(inlineSchema), tableContentSchema]).optional(),
  children: z.array(docsBlockSchema).optional(),
}));
const targetSchema = z.object({ key: z.string(), block_id: z.string().nullable() });
export const docsPageSchema = z.object({
  id: z.string(), slug: z.string(), title: z.string(), parent_id: z.string().nullable(),
  position: z.number(), revision_id: z.string(), published_revision_id: z.string().nullable(),
  blocks: z.array(docsBlockSchema), targets: z.array(targetSchema), updated_at: z.string(),
  source_refs: z.array(z.string()).optional(),
});
export type DocsPage = z.infer<typeof docsPageSchema>;
export const docsPageSummarySchema = docsPageSchema.omit({ blocks: true, source_refs: true });
export type DocsPageSummary = z.infer<typeof docsPageSummarySchema>;
export type DocsView = "published" | "draft";
/** Send one authenticated documentation request through the existing API bridge. */
export async function docsRequest(path: string, init?: RequestInit): Promise<unknown> {
  const response = await fetch(`${API_BASE_URL}/docs${path}`, init);
  const payload: unknown = await response.json().catch(/** Ignore invalid JSON while preserving interrupted body reads. */ (error: unknown) => {
    if (error instanceof SyntaxError) return null;
    throw error;
  });
  if (!response.ok) {
    const detail = payload && typeof payload === "object" && "detail" in payload ? payload.detail : null;
    throw new ApiRequestError(typeof detail === "string" ? detail : `Documentation request failed (${response.status}).`, response.status);
  }
  return payload;
}

/** List one page of documentation in its published or private draft view. */
export async function fetchDocsPages(view: DocsView = "published", signal?: AbortSignal, offset = 0) {
  return z.object({ items: z.array(docsPageSummarySchema), total: z.number(), limit: z.number(), offset: z.number() }).parse(await docsRequest(`/pages?view=${view}&limit=100&offset=${offset}`, { signal }));
}

/** Read a document by its stable route slug. */
export async function fetchDocsPage(slug: string, view: DocsView = "published", signal?: AbortSignal): Promise<DocsPage> {
  return docsPageSchema.parse(await docsRequest(`/pages/${encodeURIComponent(slug)}?view=${view}`, { signal }));
}

/** Search published guide metadata and excerpts. */
export async function searchDocs(query: string, signal?: AbortSignal) {
  return z.object({ items: z.array(docsPageSummarySchema.extend({ excerpt: z.string() })), total: z.number() }).parse(await docsRequest(`/search?q=${encodeURIComponent(query)}&limit=100`, { signal }));
}

/** Produce stable query keys shared by documentation readers and editors. */
export const docsKeys = {
  all: ["docs"] as const,
  /** Key a single guide by slug and audience. */
  page: (slug: string, view: DocsView = "published") => ["docs", "page", slug, view] as const,
  /** Key the hierarchy by audience. */
  pages: (view: DocsView = "published") => ["docs", "pages", view] as const,
};
