"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useRef, useState } from "react";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { UNNAMED } from "@/components/person-name";
import { Button } from "@/components/ui/button";
import { docsPageSchema, fetchDocsPageById, type DocsBlock, type DocsPage, type DocsPageSummary } from "@/data/docs-client";
import { useIdentity } from "@/lib/identity";
import { DEFAULT_APP_PATH } from "@/lib/app-path";
import { DEFAULT_DOCS_RETURN, docsEditorHref } from "@/lib/docs-editor-return";
import { guideHref } from "@/lib/guide-links";
import { useLiveSubjects } from "@/lib/live-events";
import { DocsBlocks } from "./docs-blocks";
import { DocsCommentCard } from "./docs-discussion";
import { docsDiscussionMutation, fetchDocsComments, fetchDocsProposals, proposalBlocks, type DocsProposal } from "./docs-discussions-client";

const field = "mt-1 w-full rounded border border-border-soft bg-panel px-3 py-2 text-sm";

/** Suggest a section change or a new page without mutating published content. */
export function DocsProposalForm({ page, blockId }: { page?: DocsPage; blockId?: string }) {
  const [kind, setKind] = useState<DocsProposal["kind"]>(page ? "insert" : "new_page");
  const [body, setBody] = useState("");
  const [title, setTitle] = useState("");
  const [slug, setSlug] = useState("");
  const editVersion = useRef(0);
  const [submitted, setSubmitted] = useState(false);
  const [draftRevision, setDraftRevision] = useState<string>();
  const staleDraft = Boolean(page && kind !== "new_page" && draftRevision && draftRevision !== page.revision_id);
  /** Mark an edited form as an unsent draft tied to the viewed revision. */
  function markEdited() { editVersion.current += 1; setSubmitted(false); setDraftRevision(/** Preserve the original viewed revision. */ (revision) => revision ?? page?.revision_id); }
  const client = useQueryClient();
  const submit = useMutation({
    mutationFn: /** Submit the captured suggestion draft. */ (submitted: { kind: DocsProposal["kind"]; body: string; title: string; slug: string; page?: DocsPage; blockId?: string; baseRevision?: string; version: number }) => docsDiscussionMutation("/proposals", {
      kind: submitted.kind, ...(submitted.kind === "new_page" ? { title: submitted.title.trim(), slug: submitted.slug.trim(), parent_id: submitted.page?.id ?? null } : {
        page_id: submitted.page!.id, base_revision_id: submitted.baseRevision ?? submitted.page!.revision_id, target_block_id: submitted.blockId,
      }),
      blocks: proposalBlocks(submitted.body, submitted.kind === "replace" ? submitted.blockId : undefined),
    }),
    onSuccess: /** Clear only fields unchanged since submission. */ async (_, submitted) => {
      const sameTarget = page?.id === submitted.page?.id && (submitted.kind === "new_page" || (page?.revision_id === submitted.page?.revision_id && blockId === submitted.blockId));
      if (editVersion.current === submitted.version && sameTarget) { setBody(""); setTitle(""); setSlug(""); setDraftRevision(undefined); setSubmitted(true); }
      else setSubmitted(false);
      await client.invalidateQueries({ queryKey: ["docs", "proposals"] });
    },
  });
  return <details className="rounded border border-border-soft p-3">
    <summary className="cursor-pointer text-sm font-medium">Suggest a change or new page</summary>
    <form className="mt-3 space-y-3" onSubmit={/** Submit the suggestion without navigating. */ (event) => { event.preventDefault(); if (staleDraft) return; setSubmitted(false); submit.mutate({ kind, body, title, slug, page, blockId, baseRevision: draftRevision, version: editVersion.current }); }}>
      <p className="text-xs text-muted">Suggestions enter the review queue. An operator can accept them into a draft before publication.</p>
      <label className="block text-sm">Suggestion type<select className={field} value={kind} onChange={/** Choose the suggestion type. */ (event) => { markEdited(); setKind(event.target.value as DocsProposal["kind"]); }}>
        {page && <><option value="insert">Insert after selected section</option><option value="replace">Replace selected section</option></>}
        <option value="new_page">New page</option>
      </select></label>
      {kind === "new_page" && page && <p className="text-xs text-muted">The new page will be nested under {page.title}.</p>}
      {kind !== "new_page" && <p className="text-xs text-muted">{blockId ? `Selected section: ${blockId}` : "Select a document section before suggesting a change."}</p>}
      {kind === "new_page" && <>
        <label className="block text-sm">Page title<input className={field} required value={title} onChange={/** Update the title setting. */ (event) => { markEdited(); setTitle(event.target.value); }} /></label>
        <label className="block text-sm">Page slug<input className={field} required pattern="[a-z0-9]+(?:-[a-z0-9]+)*" placeholder="my-guide" value={slug} onChange={/** Update the slug setting. */ (event) => { markEdited(); setSlug(event.target.value); }} /></label>
      </>}
      <label className="block text-sm">Suggested text<textarea className={field} rows={5} required value={body} onChange={/** Update the suggested text. */ (event) => { markEdited(); setBody(event.target.value); }} /></label>
      {staleDraft && <div role="alert" className="text-sm text-warn">The guide changed since you started. Review the current section before using its revision. <Button type="button" size="sm" variant="ghost" onClick={/** Explicitly rebase the draft after review. */ () => setDraftRevision(page?.revision_id)}>Use current revision</Button></div>}
      {submit.error && <p role="alert" className="text-sm text-err">{submit.error.message}</p>}
      {submitted && <p role="status" className="text-sm text-ok">Suggestion submitted for review.</p>}
      <Button type="submit" disabled={staleDraft || submit.isPending || !body.trim() || (kind === "new_page" ? !title.trim() || !slug.trim() : !blockId)}>{submit.isPending ? "Submitting…" : "Submit suggestion"}</Button>
    </form>
  </details>;
}

/** Show untrusted suggestion diagrams as source without starting Mermaid rendering. */
function suggestionSource(blocks: DocsBlock[]): DocsBlock[] {
  return blocks.map(/** Keep nested content while showing diagram source as code. */ (block) => ({ ...block,
    props: block.type === "codeBlock" && block.props?.language === "mermaid" ? { ...block.props, language: "text" } : block.props,
    children: block.children ? suggestionSource(block.children) : undefined,
  }));
}

/** Compare a proposal with its current draft before applying a guarded acceptance. */
function ProposalCard({ proposal, page, pages, expanded, onToggle, returnTo }: { proposal: DocsProposal; page?: DocsPageSummary; pages?: DocsPageSummary[]; expanded: boolean; onToggle: () => void; returnTo: string }) {
  const { capabilities } = useIdentity();
  const router = useRouter();
  const client = useQueryClient();
  const [reviewing, setReviewing] = useState(false);
  const [reason, setReason] = useState("");
  const draftKey = ["docs", "proposal-draft", proposal.id];
  const draft = useQuery({
    queryKey: draftKey,
    queryFn: /** Read the selected documentation page. */ () => fetchDocsPageById(proposal.page_id!, "draft"),
    enabled: reviewing && capabilities.isAdmin && proposal.kind !== "new_page" && Boolean(proposal.page_id),
  });
  useLiveSubjects([capabilities.isAdmin && "docs_drafts"], draftKey);
  const decision = useMutation({
    mutationFn: /** Submit the feedback mutation. */ async (accept: boolean) => {
      const response = await docsDiscussionMutation(`/proposals/${proposal.id}/${accept ? "accept" : "reject"}`, accept ? proposal.kind !== "new_page" ? { expected_revision_id: draft.data!.revision_id } : {} : { reason: reason.trim() });
      return accept ? docsPageSchema.parse(response) : undefined;
    },
    onSuccess: /** Update feedback after the request succeeds. */ async (acceptedDraft) => {
      await client.invalidateQueries({ queryKey: ["docs"] });
      if (acceptedDraft) router.push(docsEditorHref(`/docs/${encodeURIComponent(acceptedDraft.id)}/edit`, returnTo));
    },
  });
  const stale = Boolean(draft.data && draft.data.revision_id !== proposal.base_revision_id);
  return <article className="space-y-3 rounded border border-border-soft p-3 text-sm">
    <div className="flex flex-wrap items-center gap-2 text-xs text-muted"><span className="font-medium text-text">{proposal.author_name || UNNAMED}</span>
      <span>{proposal.kind === "new_page" ? `New page: ${proposal.title}` : proposal.kind === "replace" ? "Replace section" : "Insert section"}</span><span>{proposal.status}</span>
    </div>
    {proposal.kind === "new_page" && <div className="text-xs text-muted">
      <p>Slug: {proposal.slug}</p>
      <p>Parent: {proposal.parent_id ? (page?.id === proposal.parent_id ? page.title : pages?.find(/** Find the proposed parent guide. */ (item) => item.id === proposal.parent_id)?.title ?? proposal.parent_id) : "Top level"}</p>
      <p>Position: {proposal.position}</p>
    </div>}
    {proposal.target_block_id && <p className="text-xs text-muted">Section: {proposal.target_block_id}</p>}
    <Button size="sm" variant="ghost" aria-expanded={expanded} onClick={onToggle}>{expanded ? "Hide suggested content" : "Show suggested content"}</Button>
    {expanded && <><p className="text-xs text-muted">Diagrams are shown as source in suggestions.</p><DocsBlocks blocks={suggestionSource(proposal.blocks)} idPrefix={`proposal-${proposal.id}-`} /></>}
    {proposal.decided_by && <p className="text-xs text-muted">Decided by {proposal.decided_by_name || UNNAMED}{proposal.decided_at && ` · ${new Date(proposal.decided_at).toLocaleString()}`}</p>}
    {proposal.decision_note && <p className="whitespace-pre-wrap border-l-2 border-border pl-3 text-sm text-muted">Review decision: {proposal.decision_note}</p>}
    {capabilities.isAdmin && proposal.status === "pending" && <>
      {!reviewing && <Button size="sm" onClick={/** Open the suggestion review controls. */ () => setReviewing(true)}>Review suggestion</Button>}
      {reviewing && <div className="space-y-2">
        {draft.isPending && proposal.kind !== "new_page" && proposal.page_id && <p>Loading current draft…</p>}
        {draft.error && <p role="alert" className="text-err">{draft.error.message}</p>}
        {draft.data && <details><summary className="cursor-pointer">Compare current draft</summary><DocsBlocks blocks={draft.data.blocks} idPrefix={`compare-${proposal.id}-`} /></details>}
        {stale && <p role="alert" className="text-warn">The draft has changed since this suggestion. Review it in the editor before applying an updated suggestion.</p>}
        <label className="block text-sm">Reason for rejecting<textarea className={field} rows={2} maxLength={2000} value={reason} onChange={/** Update the rejection reason. */ (event) => setReason(event.target.value)} /></label>
        {decision.error && <p role="alert" className="text-err">{decision.error.message}</p>}
        <div className="flex flex-wrap gap-2">
          <Button disabled={decision.isPending || (proposal.kind !== "new_page" && (!draft.data || stale))} onClick={/** Accept the suggestion into a draft. */ () => decision.mutate(true)}>Accept into draft</Button>
          <Button variant="ghost" disabled={decision.isPending || !reason.trim()} onClick={/** Reject the suggestion with the entered reason. */ () => decision.mutate(false)}>Reject</Button>
          {(draft.data || page) && <Link className="self-center text-accent" href={docsEditorHref(`/docs/${encodeURIComponent(draft.data?.id ?? page!.id)}/edit`, returnTo)}>Open editor</Link>}
        </div>
      </div>}
    </>}
  </article>;
}

/** Show proposals with explicit status filtering and bounded pagination. */
export function DocsProposals({ page, pages, visible = true, returnTo = DEFAULT_DOCS_RETURN }: { page?: DocsPageSummary; pages?: DocsPageSummary[]; visible?: boolean; returnTo?: string }) {
  const [status, setStatus] = useState("pending");
  const [expandedProposal, setExpandedProposal] = useState<string>();
  const { identity, capabilities } = useIdentity();
  const queryKey = ["docs", "proposals", identity.userId, capabilities.isAdmin ? "operator" : "reader", page?.id ?? "all", status];
  const proposals = useInfiniteQuery({
    queryKey, initialPageParam: 0, enabled: visible,
    queryFn: /** Read one page of suggestions. */ ({ pageParam, signal }) => fetchDocsProposals(page?.id, status, pageParam, signal),
    getNextPageParam: /** Return the next page offset when more results exist. */ (last) => last.offset + last.items.length < last.total ? last.offset + last.items.length : undefined,
  });
  useLiveSubjects([visible && "docs", visible && capabilities.isAdmin && "docs_drafts"], queryKey);
  if (!visible) return null;
  return <section className="space-y-3" aria-label="Documentation suggestions">
    <div className="flex flex-wrap items-center justify-between gap-2"><h3 className="font-semibold">Suggestions</h3>
      <label className="text-xs">Status <select className="rounded border border-field-border bg-panel p-1" value={status} onChange={/** Filter suggestions by decision status. */ (event) => setStatus(event.target.value)}><option value="pending">Pending</option><option value="accepted">Accepted</option><option value="rejected">Rejected</option></select></label>
    </div>
    {proposals.isPending && <p className="text-sm text-muted">Loading suggestions…</p>}
    {proposals.error && <p role="alert" className="text-sm text-err">{proposals.error.message}</p>}
    {proposals.data?.pages.flatMap(/** Flatten the loaded result pages. */ (part) => part.items).map(/** Show one suggestion for review. */ (proposal) => <ProposalCard key={proposal.id} proposal={proposal} pages={pages} returnTo={returnTo} expanded={expandedProposal === proposal.id} onToggle={/** Show at most one suggestion at a time. */ () => setExpandedProposal(expandedProposal === proposal.id ? undefined : proposal.id)} page={page ?? pages?.find(/** Find the page associated with this suggestion. */ (item) => item.id === proposal.page_id)} />)}
    {proposals.data?.pages[0].total === 0 && <p className="text-sm text-muted">No {status} suggestions.</p>}
    {proposals.hasNextPage && <Button disabled={proposals.isFetchingNextPage} onClick={/** Load more suggestions. */ () => proposals.fetchNextPage()}>Load more suggestions</Button>}
  </section>;
}

/** Collect unresolved discussions and suggestions for documentation operators. */
export function DocsFeedbackQueue({ pages, publishedPages = [], returnTo = DEFAULT_DOCS_RETURN }: { pages: DocsPageSummary[]; publishedPages?: DocsPageSummary[]; returnTo?: string }) {
  const { identity, capabilities } = useIdentity();
  const queryKey = ["docs", "comments", "queue", identity.userId, capabilities.isAdmin ? "operator" : "reader"];
  const comments = useInfiniteQuery({
    queryKey, initialPageParam: 0,
    queryFn: /** Read one page of unresolved comments. */ ({ pageParam, signal }) => fetchDocsComments(undefined, pageParam, signal),
    getNextPageParam: /** Return the next page offset when more results exist. */ (last) => last.offset + last.items.length < last.total ? last.offset + last.items.length : undefined,
  });
  useLiveSubjects(["docs", "docs_drafts"], queryKey);
  return <section className="space-y-5" aria-label="Documentation feedback queue">
    <h2 className="text-xl font-semibold">Feedback queue</h2>
    <nav aria-label="Documentation drafts" className="space-y-2 rounded border border-border-soft p-3">
      <h3 className="font-semibold">Drafts</h3>
      {pages.length === 0 && <p className="text-sm text-muted">No draft pages yet.</p>}
      {pages.map(/** Show an editable draft in the queue. */ (page) => <div key={page.id} className="flex flex-wrap items-baseline justify-between gap-2 text-sm">
        <Link className="text-accent" href={docsEditorHref(`/docs/${encodeURIComponent(page.id)}/edit`, returnTo)}>Edit {page.title}</Link>
        <span className="text-xs text-muted">{page.published_revision_id === null ? "Never published" : page.revision_id === page.published_revision_id ? "Published" : "Unpublished changes"}</span>
      </div>)}
    </nav>
    <DocsProposals pages={pages} returnTo={returnTo} />
    <h3 className="font-semibold">Unresolved comments</h3>
    {comments.error && <p role="alert" className="text-err">{comments.error.message}</p>}
    {comments.isPending && <p className="text-sm text-muted">Loading comments…</p>}
    {comments.data?.pages.flatMap(/** Flatten the loaded result pages. */ (part) => part.items).map(/** Show one unresolved comment and its page links. */ (comment) => {
      const page = pages.find(/** Find the page associated with this comment. */ (item) => item.id === comment.page_id);
      const published = publishedPages.find(/** Find the page associated with this comment. */ (item) => item.id === comment.page_id);
      return <div key={comment.id} className="space-y-1">
        {page && <div className="flex flex-wrap gap-3 text-sm"><span>{page.title}</span>{published && <Link className="text-accent" href={guideHref(DEFAULT_APP_PATH, published.slug, comment.block_id ?? undefined)}>Read published</Link>}<Link className="text-accent" href={docsEditorHref(`/docs/${encodeURIComponent(page.id)}/edit`, returnTo)}>Edit draft</Link></div>}
        <DocsCommentCard comment={comment} />
      </div>;
    })}
    {comments.data?.pages[0].total === 0 && <p className="text-sm text-muted">No unresolved comments.</p>}
    {comments.hasNextPage && <Button disabled={comments.isFetchingNextPage} onClick={/** Load more unresolved comments. */ () => comments.fetchNextPage()}>Load more comments</Button>}
  </section>;
}
