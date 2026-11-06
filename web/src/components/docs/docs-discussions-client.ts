import { z } from "zod";

import { docsBlockSchema, docsRequest, type DocsBlock } from "@/data/docs-client";

const commentSchema = z.object({
  id: z.string(), page_id: z.string(), revision_id: z.string(), block_id: z.string().nullable(),
  quote: z.string().nullable(), start: z.number().nullable(), end: z.number().nullable(),
  body: z.string(), parent_id: z.string().nullable(), resolved: z.boolean(), created_at: z.string(),
  author_id: z.string(), author_name: z.string().nullable(), anchor_status: z.enum(["current", "earlier"]),
  original_text: z.string().nullable(),
});
const proposalSchema = z.object({
  id: z.string(), page_id: z.string().nullable(), base_revision_id: z.string().nullable(),
  kind: z.enum(["replace", "insert", "new_page"]), target_block_id: z.string().nullable(),
  blocks: z.array(docsBlockSchema), title: z.string().nullable(), slug: z.string().nullable(),
  parent_id: z.string().nullable(), position: z.number(), status: z.enum(["pending", "accepted", "rejected"]),
  created_at: z.string(), author_id: z.string(), author_name: z.string().nullable(),
  accepted_revision_id: z.string().nullable(),
  decision_note: z.string().nullable(),
  decided_by: z.string().nullable(), decided_by_name: z.string().nullable(), decided_at: z.string().nullable(),
});
export type DocsComment = z.infer<typeof commentSchema>;
export type DocsProposal = z.infer<typeof proposalSchema>;
export type DocsAnchor = { block_id?: string; quote?: string; start?: number; end?: number };

/** Read one bounded discussion page, preserving server pagination. */
export async function fetchDocsComments(pageId: string | undefined, offset: number, signal?: AbortSignal) {
  const path = pageId ? `/pages/${encodeURIComponent(pageId)}/comments?view=published&` : "/comments?resolved=false&";
  return z.object({ items: z.array(commentSchema), total: z.number(), offset: z.number(), limit: z.number() })
    .parse(await docsRequest(`${path}limit=30&offset=${offset}`, { signal }));
}

/** Read proposed changes for a page or the shared contribution queue. */
export async function fetchDocsProposals(pageId: string | undefined, status: string, offset: number, signal?: AbortSignal) {
  const query = new URLSearchParams({ status, limit: "30", offset: String(offset) });
  if (pageId) query.set("page_id", pageId);
  return z.object({ items: z.array(proposalSchema), total: z.number(), offset: z.number(), limit: z.number() })
    .parse(await docsRequest(`/proposals?${query}`, { signal }));
}

/** Submit a discussion mutation through the authenticated bridge. */
export function docsDiscussionMutation(path: string, body: unknown): Promise<unknown> {
  return docsRequest(path, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
}

/** Convert suggested prose into portable editor blocks. */
export function proposalBlocks(text: string, replacementId?: string): DocsBlock[] {
  return text.trim().split(/\n\s*\n/).map(/** Convert each paragraph into an editor block. */ (paragraph, index) => ({
    id: index === 0 && replacementId ? replacementId : crypto.randomUUID(), type: "paragraph",
    content: [{ type: "text", text: paragraph, styles: {} }],
  }));
}
