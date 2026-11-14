"use client";

import { useRef, useState } from "react";
import { useInfiniteQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { ChevronDown, MessageSquare } from "lucide-react";

import { UNNAMED } from "@/components/person-name";
import { Button } from "@/components/ui/button";
import type { DocsPage } from "@/data/docs-client";
import { useIdentity } from "@/lib/identity";
import { useLiveSubjects } from "@/lib/live-events";
import { docsDiscussionMutation, fetchDocsComments, type DocsAnchor, type DocsComment } from "./docs-discussions-client";

const field = "w-full rounded border border-border-soft bg-panel px-3 py-2 text-sm";

/** Compare passage fields without depending on object identity. */
function sameAnchor(left?: DocsAnchor, right?: DocsAnchor): boolean {
  return left?.block_id === right?.block_id && left?.quote === right?.quote && left?.start === right?.start && left?.end === right?.end;
}

/** Preserve the selected revision and range when starting a comment or reply. */
function CommentForm({ page, anchor, anchorStale = false, parentId, revisionId, onDone }: {
  page: DocsPage; anchor?: DocsAnchor; anchorStale?: boolean; parentId?: string; revisionId?: string; onDone?: () => void;
}) {
  const [body, setBody] = useState("");
  const editVersion = useRef(0);
  const client = useQueryClient();
  const submit = useMutation({
    mutationFn: /** Submit the captured discussion draft. */ (submitted: { body: string; anchor?: DocsAnchor; revision: string; version: number }) => docsDiscussionMutation(`/pages/${page.id}/comments`, {
      revision_id: submitted.revision, ...submitted.anchor, body: submitted.body.trim(), ...(parentId ? { parent_id: parentId } : {}),
    }),
    onSuccess: /** Clear only the text actually submitted, retaining newer edits. */ async (_, submitted) => {
      if (editVersion.current === submitted.version && !anchorStale && (revisionId ?? page.revision_id) === submitted.revision && sameAnchor(anchor, submitted.anchor)) { setBody(""); onDone?.(); }
      await client.invalidateQueries({ queryKey: ["docs", "comments"] });
    },
  });
  return <form className="space-y-2" onSubmit={/** Submit the comment without navigating. */ (event) => { event.preventDefault(); if (anchorStale) return; submit.mutate({ body, anchor, revision: revisionId ?? page.revision_id, version: editVersion.current }); }}>
    {anchor?.quote && <blockquote className="border-l-2 border-accent pl-3 text-xs text-muted">{anchor.quote}</blockquote>}
    <label className="block text-sm">{parentId ? "Reply" : anchor?.block_id || anchorStale ? "Comment on selected section" : "Comment on this page"}
      <textarea className={`${field} mt-1`} value={body} rows={3} onChange={/** Update the comment text. */ (event) => { editVersion.current += 1; setBody(event.target.value); }} required />
    </label>
    {anchorStale && <p role="alert" className="text-warn">This guide changed. Please select the section again or clear the selection before posting.</p>}
    {submit.error && <p role="alert" className="text-sm text-err">{submit.error.message}</p>}
    <Button type="submit" disabled={anchorStale || !body.trim() || submit.isPending}>{submit.isPending ? "Posting…" : parentId ? "Post reply" : "Post comment"}</Button>
    {parentId && <Button type="button" variant="ghost" onClick={onDone}>Cancel</Button>}
  </form>;
}

/** Render an anchored comment with its retained text and moderation state. */
export function DocsCommentCard({ comment, page, onLocate, children }: {
  comment: DocsComment; page?: DocsPage; onLocate?: (blockId: string) => void; children?: React.ReactNode;
}) {
  const [replying, setReplying] = useState(false);
  const { capabilities } = useIdentity();
  const client = useQueryClient();
  const resolve = useMutation({
    mutationFn: /** Submit the discussion mutation. */ () => docsDiscussionMutation(`/comments/${comment.id}/resolve`, { resolved: !comment.resolved }),
    onSuccess: /** Update discussion after the request succeeds. */ () => client.invalidateQueries({ queryKey: ["docs", "comments"] }),
  });
  return <article className="space-y-2 rounded border border-border-soft p-3 text-sm">
    <div className="flex flex-wrap items-center gap-2 text-xs text-muted">
      <span className="font-medium text-text">{comment.author_name || UNNAMED}</span>
      <time dateTime={comment.created_at}>{new Date(comment.created_at).toLocaleString()}</time>
      {comment.resolved && <span>Resolved</span>}
      {comment.parent_id && !page && <span>Reply</span>}
    </div>
    {comment.anchor_status === "earlier" && <details className="text-xs text-muted" open>
      <summary>Earlier text — this section changed or was removed</summary>
      <blockquote className="mt-1 whitespace-pre-wrap border-l-2 border-border pl-3">{comment.quote || comment.original_text || "Text retained in the referenced revision."}</blockquote>
    </details>}
    {comment.anchor_status === "current" && comment.quote && <blockquote className="border-l-2 border-border pl-3 text-xs text-muted">{comment.quote}</blockquote>}
    <p className="whitespace-pre-wrap break-words">{comment.body}</p>
    <div className="flex flex-wrap gap-1">
      {comment.block_id && comment.anchor_status === "current" && onLocate && <Button size="sm" variant="ghost" onClick={/** Navigate to the comment’s anchored section. */ () => onLocate(comment.block_id!)}>Go to section</Button>}
      {page && !comment.parent_id && !comment.resolved && <Button size="sm" variant="ghost" onClick={/** Toggle the reply form. */ () => setReplying(!replying)}>Reply</Button>}
      {capabilities.isAdmin && !comment.parent_id && <Button size="sm" variant="ghost" disabled={resolve.isPending} onClick={/** Resolve or reopen this comment thread. */ () => resolve.mutate()}>{comment.resolved ? "Reopen" : "Resolve"}</Button>}
    </div>
    {resolve.error && <p role="alert" className="text-err">{resolve.error.message}</p>}
    {replying && page && !comment.resolved && <CommentForm page={page} parentId={comment.id} revisionId={comment.revision_id} onDone={/** Close the reply form after posting. */ () => setReplying(false)} />}
    {children}
  </article>;
}

/** Load comments in bounded pages and keep discussion current through events. */
export function DocsDiscussion({ page, anchor, anchorStale, onLocate, open, onOpenChange, children }: {
  page: DocsPage; anchor?: DocsAnchor; anchorStale?: boolean; onLocate: (blockId: string) => void; open?: boolean;
  onOpenChange?: (open: boolean) => void; children?: React.ReactNode;
}) {
  const [localOpen, setLocalOpen] = useState(false);
  const expanded = open ?? localOpen;
  const queryKey = ["docs", "comments", page.id];
  const comments = useInfiniteQuery({
    queryKey, initialPageParam: 0,
    queryFn: /** Read comments for the published page. */ ({ pageParam, signal }) => fetchDocsComments(page.id, pageParam, signal),
    getNextPageParam: /** Return the next page offset when more results exist. */ (last) => last.offset + last.items.length < last.total ? last.offset + last.items.length : undefined,
  });
  useLiveSubjects(["docs"], queryKey);
  const rows = comments.data?.pages.flatMap(/** Flatten the loaded comment pages. */ (part) => part.items) ?? [];
  const ids = new Set(rows.map(/** Collect the loaded comment IDs. */ (row) => row.id));
  /** Attach loaded replies to their parent, leaving partial-page replies visible. */
  function thread(comment: DocsComment): React.ReactNode {
    return <DocsCommentCard key={comment.id} comment={comment} page={page} onLocate={onLocate}>
      {rows.filter(/** Keep children of the selected parent. */ (row) => row.parent_id === comment.id).map(thread)}
    </DocsCommentCard>;
  }
  return <section aria-label="Documentation discussion" className="border-t border-border-soft pt-4">
    <button type="button" aria-expanded={expanded} aria-controls={`docs-discussion-${page.id}`} className="flex w-full items-center gap-2 rounded py-2 text-sm font-medium text-muted hover:text-text" onClick={/** Toggle the discussion panel. */ () => (onOpenChange ?? setLocalOpen)(!expanded)}>
      <MessageSquare aria-hidden="true" size={16} /><span>Discussion ({comments.data?.pages[0]?.total ?? 0})</span><ChevronDown aria-hidden="true" size={15} className={`ml-auto transition-transform ${expanded ? "rotate-180" : ""}`} />
    </button>
    <div id={`docs-discussion-${page.id}`} hidden={!expanded} className="mt-4 space-y-4">
    <p className="text-xs text-muted">Select a section or highlight text to anchor your comment. For content that cannot be highlighted, use its Discuss button. Contributions are visible to verified users.</p>
    <CommentForm page={page} anchor={anchor} anchorStale={anchorStale} />
    {comments.isPending && <p className="text-sm text-muted">Loading discussion…</p>}
    {comments.error && <p role="alert" className="text-sm text-err">{comments.error.message}</p>}
    {rows.filter(/** Keep roots and replies whose parent is not loaded. */ (row) => !row.parent_id || !ids.has(row.parent_id)).map(thread)}
    {comments.hasNextPage && <Button disabled={comments.isFetchingNextPage} onClick={/** Load more discussion comments. */ () => comments.fetchNextPage()}>Load more comments</Button>}
    {children}
    </div>
  </section>;
}
