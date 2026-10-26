// Block ids for draft review: one id per commentable block, from its kind and its text alone,
// so a comment stays on its block while that text is unchanged, wherever the block moves.

/** The tags inside `.prose` that take comments; see `commentable` for the exclusions. */
export const BLOCK_SELECTOR = "p, li, h2, h3, blockquote, figcaption, table, pre";

export interface Block {
  kind: string;
  text: string;
}

/** Whitespace collapsed and trimmed, so reflowed markup keeps its id. */
export function normalize(text: string): string {
  return text.replace(/\s+/g, " ").trim();
}

/** The text a block is pinned and quoted with: a code block keeps its lines and indentation, others are normalized. */
export function pinnedText(kind: string, text: string): string {
  return kind === "pre" ? text.replace(/^\n+/, "").replace(/\s+$/, "") : normalize(text);
}

/** `<kind>-<first 10 hex of SHA-256 of its pinnedText>`, with `-2`, `-3`… for repeats, in page order. */
export async function blockIds(blocks: Block[]): Promise<string[]> {
  const seen = new Map<string, number>();
  const ids: string[] = [];
  for (const block of blocks) {
    const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(pinnedText(block.kind, block.text))));
    const base = `${block.kind}-${[...digest.slice(0, 5)].map((b) => b.toString(16).padStart(2, "0")).join("")}`;
    const count = (seen.get(base) ?? 0) + 1;
    seen.set(base, count);
    ids.push(count === 1 ? base : `${base}-${count}`);
  }
  return ids;
}
