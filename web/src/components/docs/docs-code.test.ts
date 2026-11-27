import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import type { DocsBlock } from "@/data/docs-client";
import { docsInlineText } from "./docs-blocks";
import { docsCopyText } from "./docs-code";

type Paste = { where: string; source: string; pasted: string[] };

/** Every guide the seed manifest lists, as its code blocks, each with the lines its Copy button pastes. */
function seededPastes(): Paste[] {
  // Naming the manifest and the folder `docs_seed/` by path lets the pre-push hook select this test for an edit to either.
  const manifest = resolve(process.cwd(), "../services/api/src/ge_api/docs_seed.json");
  const seedDir = resolve(process.cwd(), "../services/api/src/ge_api/docs_seed/");
  const paths = JSON.parse(readFileSync(manifest, "utf8")) as string[];
  const pastes: Paste[] = [];
  /** Collect one block's paste, then its nested blocks'. */
  const walk = (slug: string, block: DocsBlock): void => {
    if (block.type === "codeBlock" && Array.isArray(block.content)) {
      const source = docsInlineText(block.content);
      pastes.push({ where: `${slug}:${block.id}`, source, pasted: docsCopyText(source, block.props?.language).split("\n").filter(Boolean) });
    }
    (block.children ?? []).forEach(/** Walk one nested block. */ (child) => walk(slug, child));
  };
  for (const entry of paths) {
    const guide = JSON.parse(readFileSync(resolve(seedDir, "..", entry), "utf8")) as { slug: string; blocks: DocsBlock[] };
    guide.blocks.forEach(/** Walk one top-level block. */ (block) => walk(guide.slug, block));
  }
  return pastes;
}

/** Tell whether a pasted command reaches another machine. */
// Review finding shown invalid: two local copies stay in separate blocks, because the
// check below gives every cross-machine copy a block of its own, as the guides state.
const crossMachine = (line: string): boolean => /^(scp|rsync|sftp|ssh)(?=[\s|&;()<>]|$)/.test(line);

describe("guide code a reader copies", /** Hold every seeded guide's code blocks to what Copy actually pastes. */ () => {
  const pastes = seededPastes();

  it("pastes every CODEX_HOME command a block shows, with codex on its line, after a mkdir of that home", /** Codex exits when a set CODEX_HOME is missing, a bare assignment never reaches the next line's codex, and Copy drops comment and output lines. */ () => {
    const uses = pastes.flatMap(/** List each home a shown line sets, with where Copy pastes that line. */ ({ where, source, pasted }) => {
      let next = 0;
      return source.split("\n").flatMap(/** Match one shown line to its own pasted line, after the last match, so a dropped repeat fails. */ (shown) => {
        const homes = [...shown.matchAll(/CODEX_HOME=(?:"([^"]+)")?([ \t]+codex(?=[\s|&;()<>]|$))?/g)].map(/** Take the home, whether it is quoted, and whether codex runs with it. */ ([, home, runs]) => ({ home, quoted: home !== undefined, runs: Boolean(runs) }));
        if (!homes.length) return [];
        const at = pasted.indexOf(shown.replace(/^\$ /, ""), next);
        if (at >= 0) next = at + 1;
        return homes.map(/** Find the line's mkdir above it. */ ({ home, quoted, runs }) => ({ where, home, quoted, pasted: at >= 0, runs, made: quoted && pasted.slice(0, Math.max(at, 0)).some(/** Match a mkdir of this home. */ (earlier) => /^mkdir -p\b/.test(earlier) && earlier.includes(`"${home}"`)) }));
      });
    });
    expect(uses.length).toBeGreaterThan(0);
    expect(uses.filter(/** Keep unquoted homes, uses Copy drops, that run no codex, or that come before their mkdir. */ (use) => !use.quoted || !use.pasted || !use.runs || !use.made)).toEqual([]);
  });

  it("keeps each paste on one machine", /** Copy joins a block's commands into one paste, so a cross-machine copy or a second machine label gets a block of its own. */ () => {
    expect(pastes.some(/** Find a cross-machine copy, so the check below sees one. */ ({ pasted }) => pasted.some(crossMachine))).toBe(true);
    const mixed = pastes.filter(/** Keep blocks that mix two machines. */ ({ source, pasted }) => (source.match(/^#\s*on\b/gm) ?? []).length > 1 || (pasted.length > 1 && pasted.some(crossMachine)));
    expect(mixed.map(/** Name the block. */ ({ where }) => where)).toEqual([]);
  });
});
