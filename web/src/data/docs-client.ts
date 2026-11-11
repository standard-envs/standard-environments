import { z } from "zod";

import { ApiRequestError, requestErrorDetail } from "./client";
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
export type DocsDraft = Pick<DocsPage, "slug" | "title" | "parent_id" | "position" | "blocks" | "targets" | "source_refs">;
const revisionSchema = docsPageSchema.omit({ revision_id: true, published_revision_id: true, updated_at: true }).extend({ page_id: z.string(), created_by: z.string(), created_at: z.string() });
export type DocsRevision = z.infer<typeof revisionSchema>;
/** Send one authenticated documentation request through the existing API bridge. */
export async function docsRequest(path: string, init?: RequestInit): Promise<unknown> {
  const response = await fetch(`${API_BASE_URL}/docs${path}`, init);
  const payload: unknown = await response.json().catch(/** Ignore invalid JSON while preserving interrupted body reads. */ (error: unknown) => {
    if (error instanceof SyntaxError) return null;
    throw error;
  });
  if (!response.ok) {
    throw new ApiRequestError(requestErrorDetail(payload, response.status, "Documentation"), response.status);
  }
  return payload;
}

/** Encode a JSON mutation without changing the API bridge's authentication. */
function json(method: string, body: unknown): RequestInit {
  return { method, headers: { "content-type": "application/json" }, body: JSON.stringify(body) };
}

/** List one page of documentation in its published or private draft view. */
export async function fetchDocsPages(view: DocsView = "published", signal?: AbortSignal, offset = 0) {
  return z.object({ items: z.array(docsPageSummarySchema), total: z.number(), limit: z.number(), offset: z.number() }).parse(await docsRequest(`/pages?view=${view}&limit=100&offset=${offset}`, { signal }));
}

/** Read a document by its stable route slug. */
export async function fetchDocsPage(slug: string, view: DocsView = "published", signal?: AbortSignal): Promise<DocsPage> {
  return docsPageSchema.parse(await docsRequest(`/pages/${encodeURIComponent(slug)}?view=${view}`, { signal }));
}

/** Recover a draft by stable ID even when another operator changed its slug. */
export async function fetchDocsPageById(id: string, view: DocsView = "draft", signal?: AbortSignal): Promise<DocsPage> {
  return docsPageSchema.parse(await docsRequest(`/pages/by-id/${encodeURIComponent(id)}?view=${view}`, { signal }));
}

/** Create a new private draft page. */
export async function createDocsPage(input: Pick<DocsDraft, "slug" | "title"> & Partial<DocsDraft>): Promise<DocsPage> {
  return docsPageSchema.parse(await docsRequest("/pages", json("POST", input)));
}

/** Save only when the draft revision still matches the editor's version. */
export async function saveDocsPage(id: string, expectedRevisionId: string, draft: DocsDraft): Promise<DocsPage> {
  return docsPageSchema.parse(await docsRequest(`/pages/${id}`, json("PUT", { ...draft, expected_revision_id: expectedRevisionId })));
}

/** Explicitly publish the saved revision selected by the editor. */
export async function publishDocsPage(id: string, expectedRevisionId: string): Promise<DocsPage> {
  return docsPageSchema.parse(await docsRequest(`/pages/${id}/publish`, json("POST", { expected_revision_id: expectedRevisionId })));
}

/** Load retained revisions for a page without polling. */
export async function fetchDocsHistory(id: string, offset = 0) {
  return z.object({ items: z.array(revisionSchema), total: z.number(), limit: z.number(), offset: z.number() }).parse(await docsRequest(`/pages/${id}/history?limit=100&offset=${offset}`));
}

/** Restore a previous revision as a new private draft. */
export async function restoreDocsRevision(id: string, expectedRevisionId: string, revisionId: string): Promise<DocsPage> {
  return docsPageSchema.parse(await docsRequest(`/pages/${id}/restore`, json("POST", { expected_revision_id: expectedRevisionId, revision_id: revisionId })));
}

/** What the API answers for a stored image or video. */
const uploadedMediaSchema = z.object({ sha256: z.string(), url: z.string(), content_type: z.string(), size_bytes: z.number() });

/** Store an image and return its authenticated, same-origin bridge URL. */
export async function uploadDocsImage(file: File): Promise<string> {
  const body = new FormData();
  body.append("file", file);
  const image = uploadedMediaSchema.parse(await docsRequest("/images", { method: "POST", body }));
  return `${API_BASE_URL}/docs/images/${image.sha256}`;
}

/** Stream a video's bytes as the request body, its size in the query (the bridge forwards
 *  no Content-Length), and return its same-origin bridge URL. */
export async function uploadDocsVideo(file: File): Promise<string> {
  const video = uploadedMediaSchema.parse(await docsRequest(`/videos?size=${file.size}`, { method: "POST", body: file, headers: { "Content-Type": file.type || "video/mp4" } }));
  return `${API_BASE_URL}/docs/videos/${video.sha256}`;
}

/** Send a video to the video route and any other file to the image route; a file the
 *  browser could not type goes by its `.mp4` or `.webm` extension. */
export function uploadDocsMedia(file: File): Promise<string> {
  const video = file.type.startsWith("video/") || (!file.type && /\.(?:mp4|webm)$/i.test(file.name));
  return video ? uploadDocsVideo(file) : uploadDocsImage(file);
}

/** Import missing guides and return stable IDs for already existing guides. */
export async function seedDocsPages() {
  return z.object({ created: z.array(docsPageSchema), skipped: z.number(), existing: z.array(z.string()) }).parse(await docsRequest("/seed", { method: "POST" }));
}

/** Bring every checked-in guide's draft to its file, publishing them on request. */
export async function updateDocsFromRepo(publish: boolean) {
  const slugs = z.array(z.string());
  return z.object({ created: slugs, updated: slugs, unchanged: slugs, published: slugs }).parse(await docsRequest("/seed/update", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ publish }) }));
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
