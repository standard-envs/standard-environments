import { existsSync, readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";

import type { DocsBlock, DocsInline, DocsTableCell } from "./docs-block-types";

/** Slug of the primary setup page featured first on the public docs index. */
export const PUBLIC_SETUP_SLUG = "quickstart";

/** One opt-in entry in `services/api/src/ge_api/docs_public.json`. */
export interface PublicDocsEntry {
  slug: string;
  title: string;
  description: string;
}

/** Raw shape of a checked-in guide file under `services/api/src/ge_api/docs_seed/`. */
export interface SeedGuideRecord {
  slug: string;
  title: string;
  position: number;
  parent_slug?: string | null;
  blocks: DocsBlock[];
}

/** Publicly projected guide ready for SSR pages, sitemaps, and `llms.txt`. */
export interface PublicDocsGuide {
  slug: string;
  title: string;
  seoTitle: string;
  description: string;
  parentSlug: string | null;
  position: number;
  blocks: DocsBlock[];
}

/** Hierarchical navigation node for rendering public guide trees. */
export interface PublicDocsTreeNode {
  guide: PublicDocsGuide;
  children: PublicDocsTreeNode[];
}

/** Complete public documentation catalog derived from `docs_public.json`. */
export interface PublicDocsCatalog {
  entries: PublicDocsEntry[];
  guides: PublicDocsGuide[];
  bySlug: Map<string, PublicDocsGuide>;
  tree: PublicDocsTreeNode[];
}

/** One section heading extracted from a public guide for jump links. */
export interface PublicGuideHeading {
  id: string;
  text: string;
  level: number;
}

const AUTH_MEDIA_URL = /^(?:\/api\/ge)?\/docs\/(?:images|videos)\//;
const DOCS_LINK_PATH = /^\/docs\/([^/?#]+)(?:\/([^?#]*))?(?:[?#].*)?$/;

/** Extract plain text from inline spans for headings and summaries. */
function plainInlineText(items: DocsInline[] = []): string {
  return items.map(/** Flatten one inline span into text. */ (item) => item.text ?? plainInlineText(item.content)).join("");
}

/** Return true when a block requires signed-in documentation media routes. */
function isPrivateMediaBlock(block: DocsBlock): boolean {
  if (block.type === "video") return true;
  return block.type === "image" && typeof block.props?.url === "string" && AUTH_MEDIA_URL.test(block.props.url);
}

/** Check whether an href points to an unlisted guide or editor route under `/docs/`. */
function isUnlistedDocsHref(href: string, publicSlugs: ReadonlySet<string>): boolean {
  const match = DOCS_LINK_PATH.exec(href);
  if (!match) return false;
  if (match[2]) return true;
  try {
    return !publicSlugs.has(decodeURIComponent(match[1]!));
  } catch {
    return true;
  }
}

/** Replace links to unlisted guides with their plain inline content while keeping public links. */
function projectInline(items: DocsInline[] = [], publicSlugs: ReadonlySet<string>): DocsInline[] {
  return items.flatMap(/** Keep public links and unwrap unlisted guide links to text spans. */ (item) => {
    if (item.type === "link") {
      const inner = projectInline(item.content, publicSlugs);
      if (typeof item.href === "string" && isUnlistedDocsHref(item.href, publicSlugs)) {
        return inner.length ? inner : [{ type: "text", text: item.text ?? "" }];
      }
      return [{ ...item, content: inner }];
    }
    return item.content ? [{ ...item, content: projectInline(item.content, publicSlugs) }] : [item];
  });
}

/** Project one table cell so links inside tables follow the same public allowlist. */
function projectTableCell(cell: DocsTableCell, publicSlugs: ReadonlySet<string>): DocsTableCell {
  return Array.isArray(cell)
    ? projectInline(cell, publicSlugs)
    : { ...cell, content: projectInline(cell.content, publicSlugs) };
}

/** Project inline spans or table content for a block, or return undefined when absent. */
function projectBlockContent(
  content: DocsBlock["content"],
  publicSlugs: ReadonlySet<string>,
): DocsBlock["content"] {
  if (!content) return undefined;
  if (Array.isArray(content)) return projectInline(content, publicSlugs);
  return {
    ...content,
    rows: content.rows.map(/** Project every cell in this table row. */ (row) => ({
      cells: row.cells.map(/** Project one table cell. */ (cell) => projectTableCell(cell, publicSlugs)),
    })),
  };
}

/** Strip private media blocks and flatten links to unlisted guides into plain text. */
export function projectPublicBlocks(blocks: DocsBlock[], publicSlugs: ReadonlySet<string>): DocsBlock[] {
  const projected: DocsBlock[] = [];
  for (const block of blocks) {
    if (isPrivateMediaBlock(block)) continue;
    const content = projectBlockContent(block.content, publicSlugs);
    const children = block.children ? projectPublicBlocks(block.children, publicSlugs) : undefined;
    projected.push({ ...block, content, children });
  }
  return projected;
}

/** Extract top-level and nested heading anchors from projected guide blocks. */
export function extractGuideHeadings(blocks: DocsBlock[]): PublicGuideHeading[] {
  const headings: PublicGuideHeading[] = [];
  /** Walk blocks recursively to gather heading IDs and labels. */
  function walk(list: DocsBlock[]) {
    for (const block of list) {
      if (block.type === "heading" && Array.isArray(block.content)) {
        const text = plainInlineText(block.content).trim();
        if (text) headings.push({ id: block.id, text, level: Number(block.props?.level ?? 2) });
      }
      if (block.children?.length) walk(block.children);
    }
  }
  walk(blocks);
  return headings;
}

/** Build the ordered public guide catalog and parent-child tree from opt-in entries and seed files. */
export function buildPublicDocsCatalog(
  entries: readonly PublicDocsEntry[],
  seedGuides: ReadonlyMap<string, SeedGuideRecord>,
): PublicDocsCatalog {
  const seen = new Set<string>();
  const publicSlugs = new Set<string>();
  for (const entry of entries) {
    if (seen.has(entry.slug)) throw new Error(`Duplicate public docs slug: ${entry.slug}`);
    seen.add(entry.slug);
    publicSlugs.add(entry.slug);
  }
  const guides: PublicDocsGuide[] = [];
  const bySlug = new Map<string, PublicDocsGuide>();
  for (const entry of entries) {
    const seed = seedGuides.get(entry.slug);
    if (!seed) throw new Error(`Public docs entry references missing seed guide: ${entry.slug}`);
    const parentSlug = seed.parent_slug && publicSlugs.has(seed.parent_slug) ? seed.parent_slug : null;
    const guide: PublicDocsGuide = {
      slug: seed.slug,
      title: seed.title,
      seoTitle: entry.title,
      description: entry.description,
      parentSlug,
      position: seed.position,
      blocks: projectPublicBlocks(seed.blocks, publicSlugs),
    };
    guides.push(guide);
    bySlug.set(guide.slug, guide);
  }
  const nodes = new Map<string, PublicDocsTreeNode>(
    guides.map(/** Initialize a tree node for each public guide. */ (guide) => [guide.slug, { guide, children: [] }]),
  );
  const roots: PublicDocsTreeNode[] = [];
  for (const guide of guides) {
    const node = nodes.get(guide.slug)!;
    if (guide.parentSlug && nodes.has(guide.parentSlug)) nodes.get(guide.parentSlug)!.children.push(node);
    else roots.push(node);
  }
  /** Sort each sibling group by its checked-in guide position. */
  const sortTree = (list: PublicDocsTreeNode[]) => {
    list.sort(/** Order sibling guides by declared position. */ (a, b) => a.guide.position - b.guide.position);
    for (const node of list) sortTree(node.children);
  };
  sortTree(roots);
  return { entries: [...entries], guides, bySlug, tree: roots };
}

const PUBLIC_MANIFEST = "services/api/src/ge_api/docs_public.json";

/** Read a checked-in UTF-8 guide file from disk without triggering whole-repo file tracing. */
function readGuideFile(filePath: string): string {
  return readFileSync(/*turbopackIgnore: true*/ filePath, "utf8");
}

/** Locate `services/api/src/ge_api` from `web/`, `landing/`, repo root, or standalone runtime. */
export function resolveDocsSeedDir(customDir?: string): string {
  if (customDir) return customDir;
  const local = resolve(/*turbopackIgnore: true*/ process.cwd(), PUBLIC_MANIFEST);
  if (existsSync(/*turbopackIgnore: true*/ local)) return dirname(local);
  // Turbopack traces this file for instrumentation, which has no route to match in outputFileTracingIncludes.
  const adjacent = resolve(process.cwd(), "..", PUBLIC_MANIFEST);
  if (existsSync(adjacent)) return dirname(adjacent);
  throw new Error(`Unable to locate docs_public.json from ${process.cwd()}`);
}

let bundledEntries: PublicDocsEntry[] | null = null;
let bundledCatalog: PublicDocsCatalog | null = null;

/** Recursively freeze checked-in guide data cached for the process lifetime. */
function deepFreeze<T>(value: T): T {
  if (value && typeof value === "object") {
    if (value instanceof Map) {
      for (const item of value.values()) deepFreeze(item);
    } else if (!Object.isFrozen(value)) {
      Object.freeze(value);
      for (const child of Object.values(value as Record<string, unknown>)) deepFreeze(child);
    }
  }
  return value;
}

/** Read and validate `docs_public.json` directly from a resolved directory. */
function readPublicDocsEntries(dir: string): PublicDocsEntry[] {
  const parsed: unknown = JSON.parse(readGuideFile(resolve(dir, "docs_public.json")));
  if (!Array.isArray(parsed)) throw new Error("docs_public.json must contain a JSON array");
  return parsed.map(/** Validate one opt-in public guide entry. */ (item, index) => {
    if (!item || typeof item !== "object") throw new Error(`Invalid docs_public.json entry at index ${index}`);
    const { slug, title, description } = item as Record<string, unknown>;
    if (typeof slug !== "string" || !slug.trim() || typeof title !== "string" || !title.trim() || typeof description !== "string" || !description.trim()) {
      throw new Error(`Incomplete docs_public.json entry at index ${index}`);
    }
    return { slug, title, description };
  });
}

/** Read opted-in seed files from `dir` and build their projected catalog. */
function readPublicDocsCatalog(dir: string, entries: readonly PublicDocsEntry[]): PublicDocsCatalog {
  const allowed = new Set(entries.map(/** Extract each allowed slug. */ (entry) => entry.slug));
  const manifest: string[] = JSON.parse(readGuideFile(resolve(dir, "docs_seed.json")));
  const seedGuides = new Map<string, SeedGuideRecord>();
  for (const rel of manifest) {
    const guide = JSON.parse(readGuideFile(resolve(dir, rel))) as SeedGuideRecord;
    if (allowed.has(guide.slug)) seedGuides.set(guide.slug, guide);
  }
  return buildPublicDocsCatalog(entries, seedGuides);
}

/** Read and validate the opt-in public guide allowlist, cached once per process for bundled assets. */
export function loadPublicDocsEntries(docsDir?: string): PublicDocsEntry[] {
  if (!docsDir && process.env.NODE_ENV !== "development") {
    bundledEntries ??= deepFreeze(readPublicDocsEntries(resolveDocsSeedDir()));
    return bundledEntries;
  }
  return readPublicDocsEntries(resolveDocsSeedDir(docsDir));
}

/** Load only the seed files opted into `docs_public.json`, cached once per process for bundled assets. */
export function loadPublicDocsCatalog(docsDir?: string): PublicDocsCatalog {
  if (!docsDir && process.env.NODE_ENV !== "development") {
    if (!bundledCatalog) {
      const dir = resolveDocsSeedDir();
      const entries = loadPublicDocsEntries();
      bundledCatalog = deepFreeze(readPublicDocsCatalog(dir, entries));
    }
    return bundledCatalog;
  }
  const dir = resolveDocsSeedDir(docsDir);
  return readPublicDocsCatalog(dir, readPublicDocsEntries(dir));
}

const PUBLIC_SLUG_PATTERN = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;

/** Return whether a slug matches the lowercase hyphenated guide slug grammar. */
export function isValidPublicSlug(slug: string): boolean {
  return PUBLIC_SLUG_PATTERN.test(slug);
}

/** Return one publicly projected guide from a loaded catalog, or `null` when unlisted. */
export function lookupPublicGuide(catalog: PublicDocsCatalog, slug: string): PublicDocsGuide | null {
  if (!isValidPublicSlug(slug)) return null;
  return catalog.bySlug.get(slug) ?? null;
}

/** Return one publicly projected guide by slug, or `null` when unlisted. */
export function getPublicGuide(slug: string, docsDir?: string): PublicDocsGuide | null {
  if (!isValidPublicSlug(slug)) return null;
  return lookupPublicGuide(loadPublicDocsCatalog(docsDir), slug);
}
