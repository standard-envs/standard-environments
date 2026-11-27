import { readdirSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import type { DocsInline } from "@/data/docs-client";
import { docsInlineText } from "./docs-blocks";
import { docsCopyText } from "./docs-code";

type SeedBlock = { id: string; type: string; props?: { language?: unknown }; content?: unknown; children?: SeedBlock[] };
type Paste = { where: string; source: string; pasted: string[] };

/** Every checked-in guide's code blocks, each with the lines its Copy button pastes. */
function seededPastes(): Paste[] {
  // Naming the folder as `docs_seed/` lets the pre-push hook select this test for a guide edit.
  const seedDir = resolve(process.cwd(), "../services/api/src/ge_api/docs_seed/");
  const pastes: Paste[] = [];
  /** Collect one block's paste, then its nested blocks'. */
  const walk = (slug: string, block: SeedBlock): void => {
    if (block.type === "codeBlock" && Array.isArray(block.content)) {
      const source = docsInlineText(block.content as DocsInline[]);
      pastes.push({ where: `${slug}:${block.id}`, source, pasted: docsCopyText(source, block.props?.language).split("\n").filter(Boolean) });
    }
    (block.children ?? []).forEach(/** Walk one nested block. */ (child) => walk(slug, child));
  };
  for (const entry of readdirSync(seedDir).filter(/** Keep guide files. */ (name) => name.endsWith(".json")).sort()) {
    const guide = JSON.parse(readFileSync(resolve(seedDir, entry), "utf8")) as { slug: string; blocks: SeedBlock[] };
    guide.blocks.forEach(/** Walk one top-level block. */ (block) => walk(guide.slug, block));
  }
  return pastes;
}

/** Tell whether a pasted command reaches another machine. */
const crossMachine = (line: string): boolean => /^(scp|rsync|sftp|ssh)\b/.test(line);

describe("guide code a reader copies", /** Hold every seeded guide's code blocks to what Copy actually pastes. */ () => {
  const pastes = seededPastes();

  it("pastes every CODEX_HOME command a block shows, after a mkdir of that home", /** Codex exits when a set CODEX_HOME is missing, and Copy drops comment and output lines. */ () => {
    const uses = pastes.flatMap(/** List each home a shown line sets, with where Copy pastes that line. */ ({ where, source, pasted }) => source.split("\n").flatMap(/** Read the homes one shown line sets. */ (shown) => [...shown.matchAll(/CODEX_HOME="([^"]+)"/g)].map(/** Find the line in the paste and its mkdir above it. */ ([, home]) => {
      const at = pasted.indexOf(shown.replace(/^\$ /, ""));
      return { where, home, pasted: at >= 0, made: pasted.slice(0, Math.max(at, 0)).some(/** Match a mkdir of this home. */ (earlier) => /^mkdir -p\b/.test(earlier) && earlier.includes(`"${home}"`)) };
    })));
    expect(uses.length).toBeGreaterThan(0);
    expect(uses.filter(/** Keep uses Copy drops or pastes before their mkdir. */ (use) => !use.pasted || !use.made)).toEqual([]);
  });

  it("keeps each paste on one machine", /** Copy joins a block's commands into one paste, so a cross-machine copy or a second machine label gets a block of its own. */ () => {
    expect(pastes.some(/** Find a cross-machine copy, so the check below sees one. */ ({ pasted }) => pasted.some(crossMachine))).toBe(true);
    const mixed = pastes.filter(/** Keep blocks that mix two machines. */ ({ source, pasted }) => (source.match(/^#\s*on\b/gm) ?? []).length > 1 || (pasted.length > 1 && pasted.some(crossMachine)));
    expect(mixed.map(/** Name the block. */ ({ where }) => where)).toEqual([]);
  });
});
