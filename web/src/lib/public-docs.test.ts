// @vitest-environment node
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it, vi } from "vitest";

import {
  buildPublicDocsCatalog,
  getPublicGuide,
  loadPublicDocsCatalog,
  loadPublicDocsEntries,
  projectPublicBlocks,
  resolveDocsSeedDir,
} from "./public-docs";
import type { DocsBlock, DocsInline } from "./docs-block-types";

/** Collect every link href rendered anywhere in a block tree, including table cells. */
function collectHrefs(blocks: DocsBlock[]): string[] {
  const hrefs: string[] = [];
  /** Walk inline items recursively to record link hrefs. */
  function walkInline(items: DocsInline[] = []) {
    for (const item of items) {
      if (item.type === "link" && item.href) hrefs.push(item.href);
      if (item.content) walkInline(item.content);
    }
  }
  /** Walk blocks and nested children. */
  function walkBlocks(list: DocsBlock[]) {
    for (const block of list) {
      if (Array.isArray(block.content)) walkInline(block.content);
      else if (block.content?.rows) {
        for (const row of block.content.rows) {
          for (const cell of row.cells) walkInline(Array.isArray(cell) ? cell : cell.content);
        }
      }
      if (block.children?.length) walkBlocks(block.children);
    }
  }
  walkBlocks(blocks);
  return hrefs;
}

/** Collect every block type present anywhere in a block tree. */
function collectTypes(blocks: DocsBlock[]): string[] {
  const types: string[] = [];
  /** Walk blocks recursively to record block types. */
  function walk(list: DocsBlock[]) {
    for (const block of list) {
      types.push(block.type);
      if (block.children?.length) walk(block.children);
    }
  }
  walk(blocks);
  return types;
}

it("locates guide files from both projects and the repository root", /** Exercise bundled, explicit and absent locations. */ () => {
  const root = resolve(process.cwd(), "..");
  const expected = resolve(root, "services/api/src/ge_api");
  const cwd = vi.spyOn(process, "cwd");
  for (const project of ["web", "landing", "."]) {
    cwd.mockReturnValue(resolve(root, project));
    expect(resolveDocsSeedDir()).toBe(expected);
  }
  cwd.mockReturnValue(resolve(root, "web/src"));
  expect(resolveDocsSeedDir("custom")).toBe("custom");
  expect(() => resolveDocsSeedDir()).toThrow("Unable to locate docs_public.json");
});

describe("public docs opt-in manifest and projection", /** Verify opt-in allowlist and projection invariants. */ () => {
  it("lists the exact 30 public core guides plus billing and excludes settings-admin", /** Check manifest membership and metadata quality. */ () => {
    const entries = loadPublicDocsEntries();
    const slugs = entries.map(/** Extract each entry slug. */ (entry) => entry.slug);
    expect(entries).toHaveLength(30);
    expect(new Set(slugs).size).toBe(30);
    expect(slugs).toContain("quickstart");
    expect(slugs).toContain("billing");
    expect(slugs).not.toContain("settings-admin");
    expect(slugs).not.toContain("settings-billing-organizations");
    expect(slugs).not.toContain("settings-people-usage");
    for (const entry of entries) {
      expect(entry.title.trim().length).toBeGreaterThan(3);
      expect(entry.description.trim().length).toBeGreaterThan(20);
    }

    const seedManifest: string[] = JSON.parse(readFileSync(resolve(process.cwd(), "../services/api/src/ge_api/docs_seed.json"), "utf8"));
    const seedSlugs = new Set(seedManifest.map(/** Load each seed slug. */ (rel) => JSON.parse(readFileSync(resolve(process.cwd(), "../services/api/src/ge_api", rel), "utf8")).slug as string));
    expect(seedSlugs.has("settings-admin")).toBe(true);
    for (const slug of slugs) expect(seedSlugs.has(slug)).toBe(true);
  });

  it("never returns settings-admin or unlisted slugs from getPublicGuide", /** Verify unlisted guides return null. */ () => {
    expect(getPublicGuide("settings-admin")).toBeNull();
    expect(getPublicGuide("settings-people-usage")).toBeNull();
    expect(getPublicGuide("settings-billing-organizations")).toBeNull();
    expect(getPublicGuide("nonexistent-guide")).toBeNull();
    expect(getPublicGuide("../settings-admin")).toBeNull();
  });

  it("flattens links to unlisted guides such as /docs/settings-admin into plain text across all guides", /** Verify unlisted guide links become plain text. */ () => {
    const catalog = loadPublicDocsCatalog();
    expect(catalog.guides).toHaveLength(30);
    for (const guide of catalog.guides) {
      const hrefs = collectHrefs(guide.blocks);
      for (const href of hrefs) {
        expect(href).not.toMatch(/^\/docs\/settings-admin(?:[/?#]|$)/);
      }
    }
    const credentials = getPublicGuide("credentials");
    expect(credentials).not.toBeNull();
    expect(JSON.stringify(credentials!.blocks)).toContain("Admin sections");
    expect(collectHrefs(credentials!.blocks)).not.toContain("/docs/settings-admin");
  });

  it("omits signed-in video and authenticated image blocks from public guides", /** Verify benchmarks video and authenticated media are omitted. */ () => {
    const benchmarks = getPublicGuide("benchmarks");
    expect(benchmarks).not.toBeNull();
    expect(collectTypes(benchmarks!.blocks)).not.toContain("video");
    expect(JSON.stringify(benchmarks!.blocks)).not.toContain("benchmarks-start-a-campaign-video");

    const catalog = loadPublicDocsCatalog();
    for (const guide of catalog.guides) {
      expect(collectTypes(guide.blocks)).not.toContain("video");
      expect(JSON.stringify(guide.blocks)).not.toContain("/api/ge/docs/videos/");
      expect(JSON.stringify(guide.blocks)).not.toContain("/api/ge/docs/images/");
    }
  });

  it("projects unlisted links in paragraphs, nested children, and tables while preserving public and app links", /** Exercise pure projection on synthetic blocks. */ () => {
    const projected = projectPublicBlocks(
      [
        {
          id: "p1",
          type: "paragraph",
          content: [
            { type: "link", href: "/docs/settings-admin#imports", content: [{ type: "text", text: "Admin", styles: { bold: true } }] },
            { type: "text", text: " · " },
            { type: "link", href: "/docs/quickstart#step-1", content: [{ type: "text", text: "Quickstart" }] },
            { type: "text", text: " · " },
            { type: "link", href: "/settings?section=api-keys", content: [{ type: "text", text: "API keys" }] },
          ],
          children: [
            { id: "vid", type: "video", props: { url: "/api/ge/docs/videos/abc" }, content: [] },
            { id: "img", type: "image", props: { url: "/docs/images/def" }, content: [] },
          ],
        },
        {
          id: "t1",
          type: "table",
          content: {
            type: "tableContent",
            rows: [
              {
                cells: [
                  [{ type: "link", href: "/docs/private-guide", content: [{ type: "text", text: "Private" }] }],
                  { content: [{ type: "link", href: "/docs/billing", content: [{ type: "text", text: "Billing" }] }] },
                ],
              },
            ],
          },
        },
      ],
      new Set(["quickstart", "billing"]),
    );

    expect(collectHrefs(projected)).toEqual(["/docs/quickstart#step-1", "/settings?section=api-keys", "/docs/billing"]);
    expect(collectTypes(projected)).toEqual(["paragraph", "table"]);
    const firstContent = projected[0]!.content as DocsInline[];
    expect(firstContent[0]).toEqual({ type: "text", text: "Admin", styles: { bold: true } });
    expect(projected[0]!.children).toEqual([]);
  });

  it("rejects duplicate or missing slugs when building a catalog", /** Ensure invalid opt-in entries fail loudly. */ () => {
    const seed = new Map([["a", { slug: "a", title: "A", position: 0, parent_slug: null, blocks: [] }]]);
    expect(() => buildPublicDocsCatalog([{ slug: "missing", title: "Missing", description: "Desc" }], seed)).toThrow(/missing/);
    expect(() => buildPublicDocsCatalog([
      { slug: "a", title: "A", description: "Desc" },
      { slug: "a", title: "A2", description: "Desc 2" },
    ], seed)).toThrow(/duplicate/i);
  });

  it("caches bundled default loads as frozen snapshots while keeping explicit docsDir loads fresh and handling empty block content", /** Verify bundled caching, uncached custom dir reads, and undefined block content projection. */ () => {
    const bundledCatalog = loadPublicDocsCatalog();
    expect(loadPublicDocsCatalog()).toBe(bundledCatalog);
    expect(Object.isFrozen(bundledCatalog)).toBe(true);

    const bundledEntries = loadPublicDocsEntries();
    expect(loadPublicDocsEntries()).toBe(bundledEntries);
    expect(Object.isFrozen(bundledEntries)).toBe(true);

    const explicitDir = resolveDocsSeedDir();
    expect(loadPublicDocsCatalog(explicitDir)).not.toBe(bundledCatalog);
    expect(loadPublicDocsCatalog(explicitDir)).not.toBe(loadPublicDocsCatalog(explicitDir));
    expect(loadPublicDocsEntries(explicitDir)).not.toBe(bundledEntries);

    const projected = projectPublicBlocks([{ id: "empty", type: "divider" }], new Set());
    expect(projected).toEqual([{ id: "empty", type: "divider", content: undefined, children: undefined }]);
  });
});
