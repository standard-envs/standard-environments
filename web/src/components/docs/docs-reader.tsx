"use client";

import Link from "next/link";
import { usePathname, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronDown, ChevronLeft, ChevronRight, CornerDownLeft, Search } from "lucide-react";

import { Button } from "@/components/ui/button";
import { ApiRequestError } from "@/data/client";
import { docsKeys, fetchDocsPage, fetchDocsPages, searchDocs, type DocsBlock, type DocsPageSummary, type DocsView } from "@/data/docs-client";
import { useDocs } from "@/lib/docs-context";
import { docsEditorHref, docsEditorReturn } from "@/lib/docs-editor-return";
import { DOCS_TARGETS, RETIRED_DOCS_LINKS, docsAppRoute, docsTargetAccessible, docsTargetHostsPath } from "@/lib/docs-targets";
import { useIdentity } from "@/lib/identity";
import { useLiveSubjects } from "@/lib/live-events";
import { DocsBlocks, docsInlineText } from "./docs-blocks";
import { DocsDiscussion } from "./docs-discussion";
import type { DocsAnchor } from "./docs-discussions-client";
import { DocsFeedbackQueue, DocsProposalForm, DocsProposals } from "./docs-feedback";
import { DocsRepoUpdate } from "./docs-repo-update";
import { DocsTableExtension } from "./docs-table-extension";
import styles from "./docs-reader.module.css";

/** Observe app fragment changes so shared section links stay current. */
function subscribeHash(changed: () => void) {
  window.addEventListener("hashchange", changed);
  return /** Remove the fragment listener. */ () => window.removeEventListener("hashchange", changed);
}
/** Read the current app fragment. */
function currentHash() { return window.location.hash; }
/** Supply a deterministic server fragment. */
function serverHash() { return ""; }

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

/** Flatten the block hierarchy once for section navigation. */
function docsOutline(blocks: DocsBlock[]): DocsBlock[] {
  return blocks.flatMap(/** Include each block and its descendants. */ (block) => [block, ...docsOutline(block.children ?? [])]);
}

/** Preserve browser behavior for modified or non-primary link clicks. */
function ordinaryClick(event: React.MouseEvent<HTMLAnchorElement>): boolean {
  return !event.defaultPrevented && event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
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

type OutlineNode = { block: DocsBlock; children: OutlineNode[] };

/** Group flat page headings into a hierarchical outline tree by heading level. */
function groupHeadings(headings: DocsBlock[]): OutlineNode[] {
  const roots: OutlineNode[] = [];
  const stack: { level: number; node: OutlineNode }[] = [];
  for (const block of headings) {
    const level = Number(block.props?.level ?? 2);
    const node: OutlineNode = { block, children: [] };
    while (stack.length > 0 && stack[stack.length - 1]!.level >= level) stack.pop();
    if (stack.length > 0) stack[stack.length - 1]!.node.children.push(node);
    else roots.push(node);
    stack.push({ level, node });
  }
  return roots;
}

/** Return enclosing heading IDs from nearest parent to outermost section. */
function ancestorHeadingIds(blocks: DocsBlock[], blockId: string): string[] {
  const index = blocks.findIndex(/** Locate the selected block in document order. */ (block) => block.id === blockId);
  if (index <= 0) return [];
  const ancestors: string[] = [];
  let currentLevel = blocks[index]!.type === "heading" ? Number(blocks[index]!.props?.level ?? 2) : Infinity;
  for (let i = index - 1; i >= 0; i--) {
    if (blocks[i]!.type !== "heading") continue;
    const level = Number(blocks[i]!.props?.level ?? 2);
    if (level < currentLevel) {
      ancestors.push(blocks[i]!.id);
      currentLevel = level;
    }
  }
  return ancestors;
}

/** Format a heading block's text for the sidebar outline. */
function headingLabel(block: DocsBlock): string {
  return Array.isArray(block.content) ? docsInlineText(block.content).trim() || "Section" : "Section";
}

/** Render the collapsible section outline for the active guide. */
function DocsOutline({ pageSlug, activeBlockId, blocks, sectionHref, onSelect }: { pageSlug: string; activeBlockId?: string; blocks: DocsBlock[]; sectionHref: (pageSlug: string, blockId: string) => string; onSelect: (slug: string, blockId?: string) => void }) {
  const [collapsed, setCollapsed] = useState<Set<string>>(/** Start with nested section groups expanded. */ () => new Set());
  const [lastSelectionKey, setLastSelectionKey] = useState("");
  const headings = blocks.filter(/** Keep headings for the page outline. */ (block) => block.type === "heading");
  const outlineGroups = groupHeadings(headings);
  const selectionKey = `${pageSlug}:${activeBlockId ?? ""}:${headings.length}`;
  if (selectionKey !== lastSelectionKey) {
    setLastSelectionKey(selectionKey);
    const expandIds = activeBlockId ? [activeBlockId, ...ancestorHeadingIds(blocks, activeBlockId)] : [];
    if (expandIds.some(/** Check whether any active section ancestor is collapsed. */ (id) => collapsed.has(id))) {
      setCollapsed(/** Expand section ancestors along the active selection path. */ (current) => { const next = new Set(current); expandIds.forEach(/** Remove each active section ancestor from the collapsed set. */ (id) => next.delete(id)); return next; });
    }
  }
  /** Toggle whether a section's nested subsections are shown. */
  function toggle(id: string) {
    setCollapsed(/** Flip the collapsed state for this section. */ (current) => { const next = new Set(current); if (next.has(id)) next.delete(id); else next.add(id); return next; });
  }
  /** Render nested section outline items for the selected guide. */
  function renderNodes(nodes: OutlineNode[], depth = 0): React.ReactNode {
    return <ul className={depth > 0 ? "ml-3 border-l border-border-soft pl-2 space-y-0.5" : "space-y-0.5"}>
      {nodes.map(/** Render each section and its nested subsections. */ ({ block, children }) => {
        const secOpen = !collapsed.has(block.id);
        const label = headingLabel(block);
        return <li key={block.id}>
          <div className="flex items-center gap-0.5">
            <a className={`min-w-0 flex-1 block rounded px-2 py-1 ${depth > 0 ? "text-[11.5px]" : "text-xs"} hover:bg-elev hover:text-accent ${activeBlockId === block.id ? "bg-elev text-accent font-medium" : "text-muted"}`} href={sectionHref(pageSlug, block.id)} onClick={/** Select this section without leaving the app. */ (event) => { if (ordinaryClick(event)) { event.preventDefault(); if (children.length > 0 && !secOpen) toggle(block.id); onSelect(pageSlug, block.id); } }}>{label}</a>
            {children.length > 0 && <button type="button" aria-expanded={secOpen} aria-label={`${secOpen ? "Collapse" : "Expand"} ${label}`} className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded text-muted hover:bg-elev hover:text-accent" onClick={/** Toggle this section's nested subsections. */ () => toggle(block.id)}>{secOpen ? <ChevronDown aria-hidden="true" size={12} /> : <ChevronRight aria-hidden="true" size={12} />}</button>}
          </div>
          {children.length > 0 && secOpen && renderNodes(children, depth + 1)}
        </li>;
      })}
    </ul>;
  }
  return <nav aria-label="On this page" className="ml-3 mt-0.5 border-l border-border-soft pl-2">{renderNodes(outlineGroups)}</nav>;
}

/** Render hierarchical documentation links within the reader. */
function DocsTree({ pages, selected, activeBlockId, blocks, sectionHref, onSelect }: { pages: DocsPageSummary[]; selected?: string; activeBlockId?: string; blocks: DocsBlock[]; sectionHref: (pageSlug: string, blockId: string) => string; onSelect: (slug: string, blockId?: string) => void }) {
  const [collapsed, setCollapsed] = useState<Set<string>>(/** Start with nested guide groups expanded. */ () => new Set());
  const [lastSelectionKey, setLastSelectionKey] = useState("");
  const ids = new Set(pages.map(/** Collect the page IDs in the tree. */ (page) => page.id));
  const hasOutlineHeadings = blocks.some(/** Check whether the active guide has headings. */ (block) => block.type === "heading");
  const selectionKey = `${selected ?? ""}:${activeBlockId ?? ""}:${pages.length}`;
  if (selectionKey !== lastSelectionKey) {
    setLastSelectionKey(selectionKey);
    const expandIds: string[] = []; const seen = new Set<string>();
    for (let current = pages.find(/** Find the selected page in the tree. */ (page) => page.slug === selected); current && !seen.has(current.id); current = pages.find(/** Walk to the parent page. */ (page) => page.id === current?.parent_id)) { seen.add(current.id); expandIds.push(current.id); }
    if (expandIds.some(/** Check whether any ancestor page is collapsed. */ (id) => collapsed.has(id))) {
      setCollapsed(/** Expand ancestor pages along the active selection path. */ (current) => { const next = new Set(current); expandIds.forEach(/** Remove each active ancestor from the collapsed set. */ (id) => next.delete(id)); return next; });
    }
  }
  /** Toggle whether a parent guide's nested children are shown. */
  function toggle(id: string) { setCollapsed(/** Flip the collapsed state for this parent page. */ (current) => { const next = new Set(current); if (next.has(id)) next.delete(id); else next.add(id); return next; }); }
  /** Render one subtree in stored position order. */
  function subtree(parent: string | null, ancestors: Set<string>): React.ReactNode {
    return <ul className={parent ? "ml-3 border-l border-border-soft pl-2" : "space-y-0.5"}>
      {pages.filter(/** Keep children of this parent or top-level pages. */ (page) => parent ? page.parent_id === parent : !page.parent_id || !ids.has(page.parent_id))
        .sort(/** Order sibling pages by position, then title. */ (a, b) => a.position - b.position || a.title.localeCompare(b.title)).filter(/** Exclude pages already in this path. */ (page) => !ancestors.has(page.id)).map(/** Render each page and its descendants. */ (page) => {
          const isSelected = selected === page.slug;
          const hasChildPages = pages.some(/** Detect whether this page has children. */ (item) => item.parent_id === page.id && !ancestors.has(item.id));
          const hasOutline = isSelected && hasOutlineHeadings;
          const hasChildren = hasChildPages || hasOutline; const isOpen = !collapsed.has(page.id);
          return <li key={page.id}>
            <div className="flex items-center gap-0.5">
              <Link href={`/docs/${encodeURIComponent(page.slug)}`} aria-current={isSelected ? "page" : undefined} className={`min-w-0 flex-1 block break-words rounded px-2 py-1 text-[13px] hover:bg-elev ${isSelected ? "bg-elev text-accent" : "text-muted"}`} onClick={/** Select a page without navigating away from the app. */ (event) => { if (ordinaryClick(event)) { event.preventDefault(); if (hasChildren && !isOpen) toggle(page.id); onSelect(page.slug); } }}>{page.title}</Link>
              {hasChildren && <button type="button" aria-expanded={isOpen} aria-label={`${isOpen ? "Collapse" : "Expand"} ${page.title}`} className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded text-muted hover:bg-elev hover:text-accent" onClick={/** Toggle this parent page's nested subpages. */ () => toggle(page.id)}>{isOpen ? <ChevronDown aria-hidden="true" size={14} /> : <ChevronRight aria-hidden="true" size={14} />}</button>}
            </div>
            {hasOutline && isOpen && <DocsOutline pageSlug={page.slug} activeBlockId={activeBlockId} blocks={blocks} sectionHref={sectionHref} onSelect={onSelect} />}
            {hasChildPages && isOpen && subtree(page.id, new Set([...ancestors, page.id]))}
          </li>;
        })}
    </ul>;
  }
  return <nav aria-label="Documentation pages">{subtree(null, new Set())}</nav>;
}

/** Read published guides with direct section links. */
export function DocsReader({ slug }: { slug?: string }) {
  const docs = useDocs();
  const pathname = usePathname();
  const appSearch = useSearchParams();
  const appHash = useSyncExternalStore(subscribeHash, currentHash, serverHash);
  const { identity, capabilities } = useIdentity();
  const isAdmin = capabilities?.isAdmin === true;
  const isOwner = capabilities?.isOwner === true;
  const canWrite = capabilities?.canWrite !== false;
  const [query, setQuery] = useState("");
  const [search, setSearch] = useState("");
  const [feedback, setFeedback] = useState(false);
  const [discussionPage, setDiscussionPage] = useState<string>();
  const [anchorSelection, setAnchorSelection] = useState<{ slug: string; revisionId?: string; anchor: DocsAnchor }>();
  // Review finding (invalid): clearing only select()-origin anchors would leave a
  // quote/block-click anchor shadowing docs.blockId when Follow moves to another section.
  const [seenDocsSelection, setSeenDocsSelection] = useState({ slug: docs.selectedSlug, blockId: docs.blockId });
  if (seenDocsSelection.slug !== docs.selectedSlug || seenDocsSelection.blockId !== docs.blockId) {
    setSeenDocsSelection({ slug: docs.selectedSlug, blockId: docs.blockId });
    if (anchorSelection && (anchorSelection.slug !== docs.selectedSlug || anchorSelection.anchor.block_id !== docs.blockId)) {
      setAnchorSelection(undefined);
    }
  }
  const [searchError, setSearchError] = useState(false);
  const [showDrafts, setShowDrafts] = useState(false);
  const [navigationCollapsed, setNavigationCollapsed] = useState(/** Restore the saved documentation navigation preference. */ () => { try { return localStorage.getItem("ge.docs.navigationCollapsed") === "true"; } catch { return false; } });
  const article = useRef<HTMLDivElement>(null);
  const pendingReveal = useRef<{ slug: string; blockId?: string; armed?: boolean } | undefined>(undefined);
  const scrolledSlug = useRef<string | undefined>(undefined);
  const treeKey = [...docsKeys.pages(), identity.userId];
  const tree = useQuery({ queryKey: treeKey, queryFn: /** Read the documentation page hierarchy. */ ({ signal }) => fetchDocsTree("published", signal) });
  const [knownTree, setKnownTree] = useState<DocsPageSummary[] | undefined>();
  const [defaultSlug, setDefaultSlug] = useState<string | undefined>();
  if (tree.data && tree.data !== knownTree) {
    setKnownTree(tree.data);
    if (!tree.data.some(/** Keep the previously inferred guide if it still exists. */ (item) => item.slug === defaultSlug)) setDefaultSlug(tree.data[0]?.slug);
  }
  useLiveSubjects(["docs"], treeKey);
  const draftKey = [...docsKeys.pages("draft"), identity.userId];
  const drafts = useQuery({ queryKey: draftKey, queryFn: /** Read private draft pages on demand. */ ({ signal }) => fetchDocsTree("draft", signal), enabled: capabilities.isAdmin && (showDrafts || feedback) });
  useLiveSubjects([capabilities.isAdmin && (showDrafts || feedback) && "docs_drafts"], draftKey);
  const selectedSlug = slug ?? (tree.data ? tree.data.find(/** Find the guide already selected in the dock. */ (item) => item.slug === docs.slug)?.slug ?? tree.data.find(/** Preserve the inferred guide across hierarchy refreshes. */ (item) => item.slug === defaultSlug)?.slug ?? tree.data[0]?.slug : undefined);
  const editorReturn = docsEditorReturn(pathname, appSearch.toString(), appHash, selectedSlug, docs.blockId);
  const pageKey = [...docsKeys.page(selectedSlug ?? ""), identity.userId];
  const page = useQuery({ queryKey: pageKey, queryFn: /** Read the selected documentation page. */ ({ signal }) => fetchDocsPage(selectedSlug!, "published", signal), enabled: Boolean(selectedSlug) });
  useLiveSubjects(["docs"], pageKey);
  const pageData = page.error instanceof ApiRequestError && [401, 403, 404].includes(page.error.status) ? undefined : page.data;
  const retiredLink = RETIRED_DOCS_LINKS.find(/** Match the retired page route and required query values. */ (link) => link.pathname === pathname && Object.entries(link.search).every(/** Require each retired query value. */ ([name, value]) => appSearch.getAll(name).join() === value));
  const replacementTarget = retiredLink ? DOCS_TARGETS.find(/** Match the registered replacement target. */ (target) => target.key === retiredLink.replacement.targetKey) : undefined;
  const replacementBinding = retiredLink ? tree.data?.find(/** Find the published guide holding the replacement passage. */ (page) => page.slug === retiredLink.replacement.slug)?.targets.find(/** Require the published replacement passage binding. */ (target) => target.key === retiredLink.replacement.targetKey && target.block_id === retiredLink.replacement.blockId) : undefined;
  const replacementAccessible = replacementTarget ? docsTargetAccessible(replacementTarget.key, { isAdmin, isOwner, canWrite }) : false;
  const appRoute = docsAppRoute(pathname, appSearch);
  const lastAppRoute = useRef<string | undefined>(undefined);
  const retiredTransition = useRef<{ link: (typeof RETIRED_DOCS_LINKS)[number]; replace: boolean } | undefined>(undefined);
  const selectDocsPassage = docs.select;
  useEffect(/** Replace a retired link once on each arrival, preserving explicit selections on the same app route. */ () => {
    const initial = lastAppRoute.current === undefined;
    const arrived = !initial && lastAppRoute.current !== appRoute;
    lastAppRoute.current = appRoute;
    if (!retiredLink) { retiredTransition.current = undefined; return; }
    if (!retiredTransition.current || retiredTransition.current.link !== retiredLink || arrived) {
      retiredTransition.current = { link: retiredLink, replace: initial || arrived };
    }
    const transition = retiredTransition.current;
    if (!transition.replace || !replacementAccessible || !replacementBinding) return;
    transition.replace = false;
    selectDocsPassage(retiredLink.replacement.slug, retiredLink.replacement.blockId, "replace");
  }, [appRoute, retiredLink, replacementAccessible, replacementBinding, selectDocsPassage]);
  if (pageData && anchorSelection && !anchorSelection.revisionId && (anchorSelection.slug === selectedSlug || anchorSelection.slug === pageData.slug)) {
    setAnchorSelection(docsOutline(pageData.blocks).some(/** Confirm the linked block exists in this revision. */ (block) => block.id === anchorSelection.anchor.block_id) ? { ...anchorSelection, revisionId: pageData.revision_id } : undefined);
  }
  const anchorStale = Boolean(anchorSelection && (anchorSelection.slug === selectedSlug || anchorSelection.slug === pageData?.slug) && anchorSelection.revisionId && anchorSelection.revisionId !== pageData?.revision_id);
  const anchor = anchorSelection && (anchorSelection.slug === selectedSlug || anchorSelection.slug === pageData?.slug) && anchorSelection.revisionId && anchorSelection.revisionId === pageData?.revision_id ? anchorSelection.anchor : undefined;
  const searchKey = ["docs", "search", search, identity.userId];
  const results = useQuery({
    queryKey: searchKey, enabled: Boolean(search),
    queryFn: /** Read matching documentation search results. */ async ({ signal }) => searchDocs(search, signal),
  });
  useLiveSubjects([Boolean(search) && "docs"], searchKey);
  /** Capture keyboard or pointer highlights and clear invalid cross-block selections. */
  const captureSelection = useCallback(/** Read a selection that touches this article. */ () => {
    const selection = window.getSelection();
    if (!article.current || !pageData || !selection || selection.isCollapsed || !selection.rangeCount) return;
    const range = selection.getRangeAt(0);
    if (!article.current.contains(range.startContainer) && !article.current.contains(range.endContainer)) return;
    const selected = selectedDocsAnchor(article.current, selection);
    setAnchorSelection(selected ? { slug: pageData.slug, revisionId: pageData.revision_id, anchor: selected } : undefined);
  }, [pageData]);
  useEffect(/** Observe caret-browsing selections even when focus is outside the article. */ () => {
    document.addEventListener("selectionchange", captureSelection);
    return /** Remove the selection listener. */ () => document.removeEventListener("selectionchange", captureSelection);
  }, [captureSelection]);

  const showInApp = docs.showInApp;
  const revealPageTarget = useCallback(/** Reveal an accessible app target bound to this page or passage. */ (selectedPage: DocsPageSummary, blockId?: string) => {
    const bindings = selectedPage.targets.filter(/** Keep registered targets available to this reader. */ (binding) => docsTargetAccessible(binding.key, { isAdmin, isOwner, canWrite }));
    const chain = blockId ? [blockId, ...(pageData?.slug === selectedPage.slug ? ancestorHeadingIds(docsOutline(pageData.blocks), blockId) : [])] : [];
    let candidates = blockId ? [] as typeof bindings : bindings;
    for (const id of chain) {
      const matching = bindings.filter(/** Keep targets bound to this heading level. */ (binding) => binding.block_id === id);
      if (matching.length > 0) { candidates = matching; break; }
    }
    if (blockId && candidates.length === 0 && pageData?.slug === selectedPage.slug) candidates = bindings.filter(/** Fall back to a page-level binding when no ancestor heading is bound. */ (binding) => !binding.block_id);
    const target = candidates.find(/** Prefer a binding whose target is currently mounted. */ (binding) => Boolean(document.querySelector(`[data-docs-target="${binding.key}"]`))) ?? candidates[0];
    const registered = DOCS_TARGETS.find(/** Resolve the binding to a registered target. */ (item) => item.key === target?.key);
    if (registered) showInApp(registered.key);
  }, [showInApp, isAdmin, isOwner, canWrite, pageData]);
  /** Navigate within the reader while preserving the app beneath it. */
  function select(nextSlug: string, blockId?: string) {
    setFeedback(false);
    const currentPage = pageData && (nextSlug === selectedSlug || nextSlug === pageData.slug) ? pageData : undefined;
    const exists = !currentPage || docsOutline(currentPage.blocks).some(/** Check that a selected passage exists. */ (block) => block.id === blockId);
    setAnchorSelection(blockId && exists ? { slug: nextSlug, revisionId: currentPage?.revision_id, anchor: { block_id: blockId } } : undefined);
    pendingReveal.current = undefined;
    if (blockId && (nextSlug === selectedSlug || nextSlug === pageData?.slug)) scrollToBlock(blockId);
    docs.select(nextSlug, blockId);
    const selectedPage = (pageData?.slug === nextSlug ? pageData : undefined) ?? tree.data?.find(/** Find the selected guide by slug. */ (item) => item.slug === nextSlug);
    const accessible = selectedPage?.targets.filter(/** Keep targets accessible to this reader. */ (binding) => docsTargetAccessible(binding.key, { isAdmin, isOwner, canWrite }));
    const needsPageBlocks = Boolean(blockId && selectedPage && pageData?.slug !== selectedPage.slug && !accessible?.some(/** Check whether the summary already binds this block. */ (binding) => binding.block_id === blockId));
    if (selectedPage && !needsPageBlocks) revealPageTarget(selectedPage, blockId);
    else pendingReveal.current = { slug: nextSlug, blockId, armed: selectedSlug === nextSlug };
  }
  useEffect(/** Cancel deferred reveals when browser history changes the selection. */ () => {
    /** Clear any deferred reveal on browser history navigation. */
    function clearPending() { pendingReveal.current = undefined; }
    window.addEventListener("popstate", clearPending);
    return /** Remove the history listener. */ () => window.removeEventListener("popstate", clearPending);
  }, []);
  useEffect(/** Reveal a renamed or deferred guide target once its page has resolved. */ () => {
    const pending = pendingReveal.current;
    if (!pending) return;
    if (page.error || (pending.armed && selectedSlug !== pending.slug)) { pendingReveal.current = undefined; return; }
    if (selectedSlug === pending.slug) pending.armed = true;
    if (selectedSlug === pending.slug && pageData) { pendingReveal.current = undefined; revealPageTarget(pageData, pending.blockId); }
  }, [page.error, pageData, revealPageTarget, selectedSlug]);
  /** Resolve followed and opening contexts only from published bindings. */
  useEffect(/** Follow the latest app target after bindings load. */ () => {
    const pending = docs.followedTarget;
    if (pending && !docsTargetHostsPath(pending.key, pathname) && (pending.arrived || pathname !== pending.source)) return;
    const key = pending?.key ?? docs.contextTarget;
    if (!key || !tree.data) return;
    const targetPage = tree.data.find(/** Find the page bound to the app target. */ (item) => item.targets.some(/** Check whether this target is registered. */ (target) => target.key === key));
    const target = targetPage?.targets.find(/** Find this page's binding for the target. */ (item) => item.key === key);
    const targetBlockId = target?.block_id ?? undefined;
    if (pending) {
      docs.clearFollowedTarget();
      if (targetPage && target) docs.select(targetPage.slug, targetBlockId, "replace");
      return;
    }
    if (!targetPage || !target || (docs.selectedSlug === targetPage.slug && docs.blockId === targetBlockId)) return;
    docs.select(targetPage.slug, targetBlockId, "replace", "automatic");
  }, [docs, pathname, tree.data]);
  /** Reveal a passage in the documentation pane. */
  function scrollToBlock(id: string) {
    const target = Array.from(article.current?.querySelectorAll<HTMLElement>("[data-doc-block-id]") ?? []).find(/** Find the selected block by its stable ID. */ (node) => node.dataset.docBlockId === id);
    for (let parent = target?.parentElement; parent && parent !== article.current; parent = parent.parentElement) {
      if (parent instanceof HTMLDetailsElement) parent.open = true;
    }
    target?.scrollIntoView({ block: "start" });
  }
  /** Handle ordinary links to published guides without remounting the workspace. */
  function followArticleLink(event: React.MouseEvent<HTMLDivElement>) {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const anchor = event.target instanceof Element ? event.target.closest<HTMLAnchorElement>("a[href]") : null;
    if (!anchor) {
      const heading = event.target instanceof Element && !event.target.closest("button, summary") ? event.target.closest("h2, h3, h4") : null;
      const blockId = heading?.closest<HTMLElement>("[data-doc-block-id]")?.dataset.docBlockId;
      if (blockId && pageData && (!window.getSelection() || window.getSelection()?.isCollapsed)) select(pageData.slug, blockId);
      return;
    }
    if (!article.current?.contains(anchor) || anchor.hasAttribute("download") || (anchor.target && anchor.target !== "_self")) return;
    const url = new URL(anchor.href, window.location.href);
    if (anchor.getAttribute("href")?.startsWith("#") && url.hash && pageData) {
      try { const blockId = decodeURIComponent(url.hash.slice(1)); event.preventDefault(); select(pageData.slug, blockId); } catch { /* Leave malformed fragments to the browser. */ }
      return;
    }
    const match = url.pathname.match(/^\/docs\/([a-z0-9]+(?:-[a-z0-9]+)*)\/?$/);
    if (url.origin !== window.location.origin || !match) return;
    let blockId = url.searchParams.get("docsBlock") || undefined;
    try { if (url.hash) blockId = decodeURIComponent(url.hash.slice(1)); } catch { return; }
    event.preventDefault();
    select(match[1]!, blockId);
  }
  useEffect(/** Reveal the selected passage or reset a newly selected guide. */ () => {
    if (!pageData) return;
    const id = docs.slug === selectedSlug ? docs.blockId : undefined;
    if (id) scrollToBlock(id);
    else if (scrolledSlug.current !== selectedSlug) {
      const container = article.current?.closest<HTMLElement>("[data-docs-scroll]");
      if (container) container.scrollTop = 0;
    }
    scrolledSlug.current = selectedSlug;
  }, [docs.blockId, docs.slug, pageData, selectedSlug]);
  /** Preserve the current app view in a shareable section link. */
  function sectionHref(pageSlug: string, blockId: string) {
    const params = new URLSearchParams(appSearch.toString());
    params.set("docs", pageSlug); params.set("docsBlock", blockId);
    const hash = !appSearch.has("docs") || appSearch.has("docsBlock") ? appHash : "";
    return `?${params}${hash}`;
  }
  const outlineBlocks = docsOutline(pageData?.blocks ?? []);
  return <div className={styles.reader}><div className={styles.layout} data-collapsed={navigationCollapsed}>
    <aside className={styles.sidebar} data-collapsed={navigationCollapsed}>
      <button type="button" className={`${styles.collapseButton} rounded p-1.5 hover:bg-elev`} aria-label={navigationCollapsed ? "Expand guide navigation" : "Collapse guide navigation"} title={navigationCollapsed ? "Expand guide navigation" : "Collapse guide navigation"} aria-expanded={!navigationCollapsed} aria-controls="docs-guide-navigation" onClick={/** Toggle and remember the navigation state. */ () => { const next = !navigationCollapsed; setNavigationCollapsed(next); try { localStorage.setItem("ge.docs.navigationCollapsed", String(next)); } catch { /* Navigation still works without storage. */ } }}>
        {navigationCollapsed ? <ChevronRight aria-hidden="true" size={16} /> : <ChevronLeft aria-hidden="true" size={16} />}
      </button>
      <div id="docs-guide-navigation" className={styles.sidebarContent} hidden={navigationCollapsed}>
      <form className="flex items-center gap-2 rounded-lg border border-field-border bg-panel px-2.5 py-1.5 focus-within:ring-1 focus-within:ring-accent" role="search" onSubmit={/** Validate and submit the search query. */ (event) => { event.preventDefault(); const value = query.trim(); const length = Array.from(value).length; if (length < 2 || length > 200) { setSearch(""); setSearchError(true); } else { setSearchError(false); setSearch(value); } }}>
        <Search aria-hidden="true" size={15} className="shrink-0 text-muted" />
        <input aria-label="Search documentation" className="min-w-0 flex-1 bg-transparent text-sm outline-none" placeholder="Search…" value={query} onChange={/** Update the query and clear stale search errors. */ (event) => { setQuery(event.target.value); setSearchError(false); if (!event.target.value) setSearch(""); }} />
        <button type="submit" aria-label="Search" className="rounded p-0.5 text-muted hover:text-accent"><CornerDownLeft aria-hidden="true" size={13} /></button>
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
        {tree.data && <DocsTree pages={tree.data} selected={pageData?.slug ?? selectedSlug} activeBlockId={anchor?.block_id ?? docs.blockId} blocks={!feedback ? outlineBlocks : []} sectionHref={sectionHref} onSelect={select} />}
        <button type="button" className="mt-4 block px-2 text-xs text-muted hover:text-accent" onClick={/** Toggle the feedback queue. */ () => setFeedback(!feedback)}>{feedback ? "Back to guide" : capabilities.isAdmin ? "Feedback queue" : "All suggestions"}</button>
        {capabilities.isAdmin && <div className="mt-4 border-t border-border-soft px-2 pt-3 text-xs">
          <Link className="block text-muted hover:text-accent" href={docsEditorHref("/docs/new/edit", editorReturn)}>Create page</Link>
          <button type="button" aria-expanded={showDrafts} className="mt-3 text-muted hover:text-accent" onClick={/** Toggle the private draft list. */ () => setShowDrafts(!showDrafts)}>Drafts</button>
          {showDrafts && <div className="mt-2 space-y-2">
            {drafts.isPending && <p>Loading drafts…</p>}
            {drafts.error && <p role="alert" className="text-err">{drafts.error.message}</p>}
            {drafts.data?.length === 0 && <p>No drafts yet.</p>}
            {drafts.data?.map(/** Link each private page by its stable ID. */ (draft) => <Link key={draft.id} className="block break-words text-accent" href={docsEditorHref(`/docs/${encodeURIComponent(draft.id)}/edit`, editorReturn)}>{draft.title}</Link>)}
          </div>}
          <DocsRepoUpdate />
        </div>}
        </div>
      </div>}
      </div>
    </aside>
    <section aria-label="Documentation content" className={styles.content}><div className="mx-auto max-w-[72ch] space-y-5">
      {feedback ? capabilities.isAdmin ? drafts.isPending ? <p className="text-sm text-muted">Loading drafts…</p> : drafts.error ? <p role="alert" className="text-err">{drafts.error.message}</p> : <DocsFeedbackQueue pages={drafts.data ?? []} publishedPages={tree.data} returnTo={editorReturn} /> : <><DocsProposals pages={tree.data} returnTo={editorReturn} /><DocsProposalForm /></> : <>
        {page.isPending && selectedSlug && <p className="text-sm text-muted">Loading guide…</p>}
        {page.error && <p role="alert" className="text-sm text-err">{page.error.message}</p>}
        {!selectedSlug && tree.isSuccess && <p className="text-sm text-muted">No documentation has been published yet.</p>}
        {pageData && <div key={pageData.id} className="space-y-4">
          <header className="space-y-2"><h1 className={styles.title}>{pageData.title}</h1><div className="flex flex-wrap items-center gap-4 text-xs text-muted"><p>Updated {new Date(pageData.updated_at).toLocaleDateString()}</p>
            {capabilities.isAdmin && <Link className="hover:text-accent" href={docsEditorHref(`/docs/${encodeURIComponent(pageData.id)}/edit`, editorReturn)}>Edit draft</Link>}
          </div></header>
          <div ref={article} onClick={followArticleLink} onMouseUp={captureSelection} onKeyUp={captureSelection}>
            <DocsBlocks blocks={pageData.blocks} selectedBlockId={anchor?.block_id} revealBlockId={docs.slug === selectedSlug ? docs.blockId : undefined} renderAfterTable={/** Render optional extensions beneath top-level guide tables. */ (blockId) => <DocsTableExtension slug={pageData.slug} blockId={blockId} />} onBlockClick={/** Select this block and open its discussion. */ (blockId) => { setAnchorSelection({ slug: pageData!.slug, revisionId: pageData!.revision_id, anchor: { block_id: blockId } }); setDiscussionPage(pageData!.id); }} />
          </div>
          {(anchor?.block_id || anchorStale) && <div className="flex flex-wrap items-center gap-2 text-xs text-muted"><span>{anchorStale ? "Previous section selection needs updating" : anchor?.quote ? "Highlighted text selected" : "Section selected"}</span><Button size="sm" variant="ghost" onClick={/** Clear the selected passage. */ () => setAnchorSelection(undefined)}>Clear selection</Button></div>}
          <DocsDiscussion key={`discussion-${pageData.id}`} page={pageData} anchor={anchor} anchorStale={anchorStale} open={discussionPage === pageData.id} onOpenChange={/** Open or close this page’s discussion. */ (open) => setDiscussionPage(open ? pageData!.id : undefined)} onLocate={/** Select this documentation passage. */ (blockId) => select(pageData!.slug, blockId)}>
            <DocsProposalForm key={`proposal-${pageData.id}`} page={pageData} blockId={anchor?.block_id} /><DocsProposals key={`suggestions-${pageData.id}`} page={pageData} visible={discussionPage === pageData.id} returnTo={editorReturn} />
          </DocsDiscussion>
        </div>}
      </>}
    </div></section>
  </div></div>;
}
