import type { DocsBlock, DocsDraft, DocsPage, DocsPageSummary } from "@/data/docs-client";

/** Extract the fields an operator may change without exposing revision metadata. */
export function docsDraft(page: DocsPage): DocsDraft {
  return { slug: page.slug, title: page.title, parent_id: page.parent_id, position: page.position, blocks: page.blocks, targets: page.targets, source_refs: page.source_refs };
}

/** Flatten a document for section pickers while retaining persisted block IDs. */
export function docsSections(blocks: DocsBlock[]): { id: string; label: string }[] {
  return blocks.flatMap(/** Collect this heading and headings nested below it. */ (block) => [
    ...(block.type === "heading" ? [{ id: block.id, label: Array.isArray(block.content) ? block.content.map(/** Read each inline span and its nested text. */ (item) => item.text ?? item.content?.map(/** Read each nested text span. */ (part) => part.text ?? "").join("") ?? "").join("") || "Untitled section" : "Untitled section" }] : []),
    ...docsSections(block.children ?? []),
  ]);
}

/** Prune only bindings whose anchor was deleted from the visual document. */
export function docsLiveTargets(draft: DocsDraft): DocsDraft["targets"] {
  const ids = new Set<string>();
  /** Collect nested block IDs so section bindings survive rearranging a page. */
  function collect(blocks: DocsBlock[]) { for (const block of blocks) { ids.add(block.id); collect(block.children ?? []); } }
  collect(draft.blocks);
  return draft.targets.filter(/** Keep page-level and existing-block bindings. */ (target) => target.block_id === null || ids.has(target.block_id));
}

/** Exclude descendants from the parent picker to prevent page-tree cycles. */
export function docsParentChoices(pages: DocsPageSummary[], pageId: string): DocsPageSummary[] {
  const excluded = new Set([pageId]);
  let changed = true;
  while (changed) {
    changed = false;
    for (const page of pages) if (page.parent_id && excluded.has(page.parent_id) && !excluded.has(page.id)) { excluded.add(page.id); changed = true; }
  }
  return pages.filter(/** Exclude the page and its descendants. */ (page) => !excluded.has(page.id));
}
