"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronLeft, ChevronRight, Search } from "lucide-react";

import { Button } from "@/components/ui/button";
import { docsKeys, docsPageSummarySchema, docsRequest, fetchDocsPage, fetchDocsPages, type DocsBlock, type DocsInline, type DocsPageSummary, type DocsView } from "@/data/docs-client";
import { useDocs } from "@/lib/docs-context";
import { DOCS_TARGETS } from "@/lib/docs-targets";
import { useIdentity } from "@/lib/identity";
import { useLiveSubjects } from "@/lib/live-events";
import { DocsBlocks } from "./docs-blocks";
import { DocsDiscussion } from "./docs-discussion";
import type { DocsAnchor } from "./docs-discussions-client";
import { DocsFeedbackQueue, DocsProposalForm, DocsProposals } from "./docs-feedback";
import { z } from "zod";
import styles from "./docs-reader.module.css";

/** Fetch the complete hierarchy through bounded pages rather than truncating the tree. */
export async function fetchDocsTree(view: DocsView, signal?: AbortSignal): Promise<DocsPageSummary[]> {
  const pages: DocsPageSummary[] = [];
  let offset = 0;
  while (true) {
    const part = await fetchDocsPages(view, signal, offset);
    pages.push(...part.items);
    offset += part.items.length;
    if (offset >= part.total || !part.items.length) return pages;
  }
}

/** Read nested inline text for section names and quote offsets. */
function inlineText(content: DocsInline[]): string {
  return content.map(/** Read each inline span and its nested text. */ (item) => item.text ?? inlineText(item.content ?? [])).join("");
}

/** Flatten the block hierarchy once for section navigation. */
export function docsOutline(blocks: DocsBlock[]): DocsBlock[] {
  return blocks.flatMap(/** Include each block and its descendants. */ (block) => [block, ...docsOutline(block.children ?? [])]);
}

/** Capture only a single document block so quote offsets remain unambiguous. */
export function selectedDocsAnchor(container: HTMLElement, selection: Selection | null): DocsAnchor | undefined {
  if (!selection || selection.isCollapsed || !selection.rangeCount) return undefined;
  const range = selection.getRangeAt(0);
  const start = range.startContainer.nodeType === Node.ELEMENT_NODE ? range.startContainer as Element : range.startContainer.parentElement;
  const end = range.endContainer.nodeType === Node.ELEMENT_NODE ? range.endContainer as Element : range.endContainer.parentElement;
  const block = start?.closest<HTMLElement>("[data-doc-block-id]");
  if (!block || !container.contains(block) || end?.closest("[data-doc-block-id]") !== block) return undefined;
  const content = start?.closest<HTMLElement>("[data-doc-block-content]");
  if (!content || !content.contains(range.endContainer)) return undefined;
  const before = range.cloneRange();
  before.selectNodeContents(content);
  before.setEnd(range.startContainer, range.startOffset);
  const offset = Array.from(before.toString()).length;
  return { block_id: block.dataset.docBlockId, quote: selection.toString(), start: offset, end: offset + Array.from(selection.toString()).length };
}

/** Render hierarchical documentation links within the reader. */
function DocsTree({ pages, selected, onSelect }: { pages: DocsPageSummary[]; selected?: string; onSelect: (slug: string) => void }) {
  const ids = new Set(pages.map(/** Collect the page IDs in the tree. */ (page) => page.id));
  /** Render one subtree in stored position order. */
  function subtree(parent: string | null, ancestors: Set<string>): React.ReactNode {
    return <ul className={parent ? "ml-3 border-l border-border-soft pl-2" : "space-y-0.5"}>
      {pages.filter(/** Keep children of this parent or top-level pages. */ (page) => parent ? page.parent_id === parent : !page.parent_id || !ids.has(page.parent_id))
        .sort(/** Order sibling pages by position, then title. */ (a, b) => a.position - b.position || a.title.localeCompare(b.title)).filter(/** Exclude pages already in this path. */ (page) => !ancestors.has(page.id)).map(/** Render each page and its descendants. */ (page) => <li key={page.id}>
          <Link href={`/docs/${encodeURIComponent(page.slug)}`} aria-current={selected === page.slug ? "page" : undefined}
            className={`block break-words rounded px-2 py-1 text-[13px] hover:bg-elev ${selected === page.slug ? "bg-elev text-accent" : "text-muted"}`}
            onClick={/** Select this page without leaving the app. */ (event) => { event.preventDefault(); onSelect(page.slug); }}>{page.title}</Link>
          {pages.some(/** Detect whether this page has children. */ (item) => item.parent_id === page.id) && subtree(page.id, new Set([...ancestors, page.id]))}
        </li>)}
    </ul>;
  }
  return <nav aria-label="Documentation pages">{subtree(null, new Set())}</nav>;
}

/** Read published guides with direct section links. */
export function DocsReader({ slug }: { slug?: string; compact?: boolean }) {
  const docs = useDocs();
  const pathname = usePathname();
  const { identity, capabilities } = useIdentity();
  const [query, setQuery] = useState("");
  const [search, setSearch] = useState("");
  const [feedback, setFeedback] = useState(false);
  const [discussionPage, setDiscussionPage] = useState<string>();
  const [anchorSelection, setAnchorSelection] = useState<{ slug: string; revisionId?: string; anchor: DocsAnchor }>();
  const [searchError, setSearchError] = useState(false);
  const [navigationCollapsed, setNavigationCollapsed] = useState(/** Restore the saved documentation navigation preference. */ () => { try { return localStorage.getItem("ge.docs.navigationCollapsed") === "true"; } catch { return false; } });
  const article = useRef<HTMLDivElement>(null);
  const pendingTarget = useRef<{ key: string; source: string; arrived: boolean } | undefined>(undefined);
  const treeKey = [...docsKeys.pages(), identity.userId];
  const tree = useQuery({ queryKey: treeKey, queryFn: /** Read the documentation page hierarchy. */ ({ signal }) => fetchDocsTree("published", signal) });
  useLiveSubjects(["docs"], treeKey);
  const selectedSlug = slug ?? (tree.data ? tree.data.find(/** Find the selected guide by slug. */ (item) => item.slug === docs.slug)?.slug ?? tree.data[0]?.slug : undefined);
  const pageKey = [...docsKeys.page(selectedSlug ?? ""), identity.userId];
  const page = useQuery({ queryKey: pageKey, queryFn: /** Read the selected documentation page. */ ({ signal }) => fetchDocsPage(selectedSlug!, "published", signal), enabled: Boolean(selectedSlug) });
  const anchor = anchorSelection && anchorSelection.slug === selectedSlug && (!anchorSelection.revisionId || anchorSelection.revisionId === page.data?.revision_id) ? anchorSelection.anchor : undefined;
  useLiveSubjects(["docs"], pageKey);
  const draftKey = [...docsKeys.pages("draft"), identity.userId];
  const drafts = useQuery({ queryKey: draftKey, queryFn: /** Read the documentation page hierarchy. */ ({ signal }) => fetchDocsTree("draft", signal), enabled: capabilities.isAdmin && feedback });
  useLiveSubjects([capabilities.isAdmin && feedback && "docs_drafts"], draftKey);
  const searchKey = ["docs", "search", search, identity.userId];
  const results = useQuery({
    queryKey: searchKey, enabled: Boolean(search),
    queryFn: /** Read matching documentation search results. */ async ({ signal }) => z.object({ items: z.array(docsPageSummarySchema.extend({ excerpt: z.string() })), total: z.number() }).parse(await docsRequest(`/search?q=${encodeURIComponent(search)}&limit=100`, { signal })),
  });
  useLiveSubjects([Boolean(search) && "docs"], searchKey);
  /** Capture keyboard or pointer highlights and clear invalid cross-block selections. */
  const captureSelection = useCallback(/** Read a selection that touches this article. */ () => {
    const selection = window.getSelection();
    if (!article.current || !page.data || !selection || selection.isCollapsed || !selection.rangeCount) return;
    const range = selection.getRangeAt(0);
    if (!article.current.contains(range.startContainer) && !article.current.contains(range.endContainer)) return;
    const selected = selectedDocsAnchor(article.current, selection);
    setAnchorSelection(selected ? { slug: page.data.slug, revisionId: page.data.revision_id, anchor: selected } : undefined);
  }, [page.data]);
  useEffect(/** Observe caret-browsing selections even when focus is outside the article. */ () => {
    document.addEventListener("selectionchange", captureSelection);
    return /** Remove the selection listener. */ () => document.removeEventListener("selectionchange", captureSelection);
  }, [captureSelection]);

  /** Navigate within the reader while preserving the app beneath it. */
  function select(nextSlug: string, blockId?: string) {
    pendingTarget.current = undefined;
    setFeedback(false);
    setAnchorSelection(blockId ? { slug: nextSlug, anchor: { block_id: blockId } } : undefined);
    docs.select(nextSlug, blockId);
    if (docs.follow) {
      const selectedPage = tree.data?.find(/** Find the selected guide by slug. */ (item) => item.slug === nextSlug) ?? (page.data?.slug === nextSlug ? page.data : undefined);
      const bindings = selectedPage?.targets.filter(/** Keep bindings for registered app targets. */ (binding) => DOCS_TARGETS.some(/** Check whether this target is registered. */ (target) => target.key === binding.key)) ?? [];
      const target = blockId ? bindings.find(/** Find the target bound to the selected section. */ (binding) => binding.block_id === blockId) : bindings[0];
      if (target) docs.showInApp(target.key);
    }
  }
  /** Resolve a followed control after published bindings load. */
  useEffect(/** Follow the latest app target after bindings load. */ () => {
    /** Select the guide bound to the most recently followed control. */
    function resolveTarget() {
      const pending = pendingTarget.current;
      const binding = pending && DOCS_TARGETS.find(/** Find the registered documentation target. */ (target) => target.key === pending.key);
      if (pending && binding) {
        const inDestination = pathname === binding.href || pathname.startsWith(`${binding.href}/`);
        if (!inDestination && (pending.arrived || pathname !== pending.source)) pendingTarget.current = undefined;
        else if (inDestination) pending.arrived = true;
      }
      const key = pendingTarget.current?.key ?? docs.contextTarget;
      if (!key) return;
      const targetPage = tree.data?.find(/** Find the page bound to the app target. */ (item) => item.targets.some(/** Check whether this target is registered. */ (target) => target.key === key));
      const target = targetPage?.targets.find(/** Find this page’s binding for the target. */ (item) => item.key === key);
      if (!targetPage || !target) return;
      pendingTarget.current = undefined;
      docs.select(targetPage.slug, target.block_id ?? undefined, "replace");
    }
    const listener = /** Record the newly followed documentation target. */ (event: Event) => { pendingTarget.current = { key: (event as CustomEvent<string>).detail, source: window.location.pathname, arrived: false }; resolveTarget(); };
    resolveTarget(); window.addEventListener("ge:docs-target", listener);
    return /** Remove the registered event listener. */ () => window.removeEventListener("ge:docs-target", listener);
  }, [docs, pathname, tree.data]);
  /** Scroll only the documentation passage, leaving the app pane in place. */
  useEffect(/** Scroll the selected documentation passage into view. */ () => {
    const id = docs.slug === selectedSlug ? docs.blockId : undefined;
    if (id) Array.from(article.current?.querySelectorAll<HTMLElement>("[data-doc-block-id]") ?? []).find(/** Find the selected block by its stable ID. */ (node) => node.dataset.docBlockId === id)?.scrollIntoView({ block: "start", behavior: "smooth" });
  }, [docs.blockId, docs.slug, page.data, selectedSlug]);
  const headings = docsOutline(page.data?.blocks ?? []).filter(/** Keep headings for the page outline. */ (block) => block.type === "heading");
  return <div className={styles.reader}><div className={styles.layout} data-collapsed={navigationCollapsed}>
    <aside className={styles.sidebar} data-collapsed={navigationCollapsed}>
      <button type="button" className={`${styles.collapseButton} rounded p-1.5 hover:bg-elev`} aria-label={navigationCollapsed ? "Expand guide navigation" : "Collapse guide navigation"} title={navigationCollapsed ? "Expand guide navigation" : "Collapse guide navigation"} aria-expanded={!navigationCollapsed} aria-controls="docs-guide-navigation" onClick={/** Toggle and remember the navigation state. */ () => { const next = !navigationCollapsed; setNavigationCollapsed(next); try { localStorage.setItem("ge.docs.navigationCollapsed", String(next)); } catch { /* Navigation still works without storage. */ } }}>
        {navigationCollapsed ? <ChevronRight aria-hidden="true" size={16} /> : <ChevronLeft aria-hidden="true" size={16} />}
      </button>
      <div id="docs-guide-navigation" className={styles.sidebarContent} hidden={navigationCollapsed}>
      <form className="flex items-center gap-2 rounded-lg border border-border-soft bg-panel px-2.5 py-1.5 focus-within:ring-1 focus-within:ring-accent" role="search" onSubmit={/** Validate and submit the search query. */ (event) => { event.preventDefault(); const value = query.trim(); const length = Array.from(value).length; if (length < 2 || length > 200) { setSearch(""); setSearchError(true); } else { setSearchError(false); setSearch(value); } }}>
        <Search aria-hidden="true" size={15} className="shrink-0 text-muted" />
        <input aria-label="Search documentation" className="min-w-0 flex-1 bg-transparent text-sm outline-none" placeholder="Search documentation…" value={query} onChange={/** Update the query and clear stale search errors. */ (event) => { setQuery(event.target.value); setSearchError(false); if (!event.target.value) setSearch(""); }} />
        <button type="submit" aria-label="Search" className="rounded px-1 text-xs text-muted hover:text-accent">↵</button>
      </form>
      {searchError && <p role="alert" className="text-xs text-err">Enter 2 to 200 characters to search.</p>}
      {search ? <div className="space-y-2" aria-label="Documentation search results">
        {results.isPending && <p className="text-xs text-muted">Searching…</p>}
        {results.error && <p role="alert" className="text-xs text-err">{results.error.message}</p>}
        {results.data?.items.map(/** Render a search result. */ (item) => <button key={item.id} className="block w-full rounded p-2 text-left text-sm hover:bg-elev" onClick={/** Select this documentation passage. */ () => select(item.slug)}><span className="text-accent">{item.title}</span>{" "}<span className="mt-1 block text-xs text-muted">{item.excerpt}</span></button>)}
        {results.data?.total === 0 && <p className="text-xs text-muted">No matching documentation.</p>}
        {results.data && results.data.total > results.data.items.length && <p className="text-xs text-muted">Showing the first {results.data.items.length} matches. Refine your search.</p>}
        <Button size="sm" variant="ghost" onClick={/** Clear the query and search results. */ () => { setSearch(""); setQuery(""); }}>Clear search</Button>
      </div> : <div className={styles.navigation}>
        <div className={styles.tree}>
        {tree.isPending && <p className="text-sm text-muted">Loading guides…</p>}
        {tree.error && <p role="alert" className="text-sm text-err">{tree.error.message}</p>}
        {tree.data && <DocsTree pages={tree.data} selected={selectedSlug} onSelect={select} />}
        {headings.length > 0 && !feedback && <nav aria-label="On this page" className="mt-4 border-t border-border-soft pt-3"><h3 className="mb-2 px-2 text-xs font-medium text-muted">On this page</h3>{headings.map(/** Link each heading in the page outline. */ (block) => <a key={block.id} className="block rounded px-2 py-1.5 text-xs text-muted hover:bg-elev hover:text-accent" href={`?docs=${encodeURIComponent(page.data!.slug)}&docsBlock=${encodeURIComponent(block.id)}`} onClick={/** Select this guide without leaving the app. */ (event) => { event.preventDefault(); select(page.data!.slug, block.id); }}>{Array.isArray(block.content) ? inlineText(block.content) : "Section"}</a>)}</nav>}
        <div className="mt-4 space-y-2 border-t border-border-soft pt-3"><button type="button" className="block px-2 text-xs text-muted hover:text-accent" onClick={/** Toggle the feedback queue. */ () => setFeedback(!feedback)}>{feedback ? "Back to guide" : capabilities.isAdmin ? "Feedback queue" : "All suggestions"}</button>
        {capabilities.isAdmin && <Link className="block px-2 text-xs text-muted hover:text-accent" href="/docs/new/edit">Create page</Link>}</div>
        </div>
      </div>}
      </div>
    </aside>
    <section aria-label="Documentation content" className={styles.content}><div className="mx-auto max-w-[72ch] space-y-5">
      {feedback ? capabilities.isAdmin ? drafts.isPending ? <p className="text-sm text-muted">Loading drafts…</p> : drafts.error ? <p role="alert" className="text-err">{drafts.error.message}</p> : <DocsFeedbackQueue pages={drafts.data ?? []} publishedPages={tree.data} /> : <><DocsProposals pages={tree.data} /><DocsProposalForm /></> : <>
        {page.isPending && selectedSlug && <p className="text-sm text-muted">Loading guide…</p>}
        {page.error && <p role="alert" className="text-sm text-err">{page.error.message}</p>}
        {!selectedSlug && !tree.isPending && <p className="text-sm text-muted">No documentation has been published yet.</p>}
        {page.data && <div key={page.data.id} className="space-y-4">
          <header className="space-y-2"><h1 className="break-words text-2xl font-semibold leading-tight tracking-tight">{page.data.title}</h1><div className="flex flex-wrap items-center gap-4 text-xs text-muted"><p>Updated {new Date(page.data.updated_at).toLocaleDateString()}</p>
            {capabilities.isAdmin && <Link className="hover:text-accent" href={`/docs/${encodeURIComponent(page.data.id)}/edit`}>Edit draft</Link>}
          </div></header>
          <div ref={article} onMouseUp={captureSelection} onKeyUp={captureSelection}>
            <DocsBlocks blocks={page.data.blocks} selectedBlockId={anchor?.block_id} onBlockClick={/** Select this block and open its discussion. */ (blockId) => { setAnchorSelection({ slug: page.data!.slug, revisionId: page.data!.revision_id, anchor: { block_id: blockId } }); setDiscussionPage(page.data!.id); }} />
          </div>
          {page.data.targets.length > 0 && <div className="flex flex-wrap gap-2">{page.data.targets.map(/** Offer a button to reveal this app target. */ (target) => {
            const registered = DOCS_TARGETS.find(/** Find the registered documentation target. */ (item) => item.key === target.key);
            return registered && <Button key={target.key} size="sm" variant="ghost" onClick={/** Reveal this documentation target in the app. */ () => docs.showInApp(target.key)}>Show {registered.label} in app</Button>;
          })}</div>}
          {anchor?.block_id && <div className="flex flex-wrap items-center gap-2 text-xs text-muted"><span>{anchor.quote ? "Highlighted text selected" : "Section selected"}</span><Button size="sm" variant="ghost" onClick={/** Clear the selected passage. */ () => setAnchorSelection(undefined)}>Clear selection</Button></div>}
          <DocsDiscussion key={`discussion-${page.data.id}`} page={page.data} anchor={anchor} open={discussionPage === page.data.id} onOpenChange={/** Open or close this page’s discussion. */ (open) => setDiscussionPage(open ? page.data!.id : undefined)} onLocate={/** Select this documentation passage. */ (blockId) => select(page.data!.slug, blockId)}>
            <DocsProposalForm key={`proposal-${page.data.id}`} page={page.data} blockId={anchor?.block_id} /><DocsProposals key={`suggestions-${page.data.id}`} page={page.data} visible={discussionPage === page.data.id} />
          </DocsDiscussion>
        </div>}
      </>}
    </div></section>
  </div></div>;
}
