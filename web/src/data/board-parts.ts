/** One stored part of a board, as Zero replicates `analyze_board_parts`. */
export type BoardPart = { part: string; digest: string; content: unknown };
/** The part every built board has, holding all its document but the sections stored apart (`analyze_parts.BOARD_PART`). */
export const BOARD_PART = '["board"]';
/** Whether a built board's parts say nothing of a first view, so the page needs every part of it, cells included. */
export const isStoredWhole = (parts: readonly BoardPart[]): boolean =>
  parts.some((p) => p.part === BOARD_PART && !(p.content as { first_view?: unknown } | null)?.first_view);

/** The sections `first_view.later` is a digest of (`analyze_parts.VALUES_NAME` and `LATER`). */
const LATER = ["task_values", "task_field", "tool_names"];
/** The parts a modern first-view board opens from (`analyze_parts.VIEW_PARTS`). */
const VIEW_PARTS = new Set([BOARD_PART, '["tasks"]']);
/** Whether *part* is a document part, excluding marks, values and page evidence. */
const isDocPart = (part: string) => part !== '["stale"]' && !part.startsWith('["task_values"') && !part.startsWith('["pageEvidence"');
/** The parts of *parts* that digest covers; a section stored one day arrives with them and is not this page's to read. */
export const laterParts = (parts: readonly BoardPart[]) => parts.filter(({ part }) => LATER.includes((JSON.parse(part) as string[])[0]));
/** *text* as Python's `json.dumps` writes it: every character outside space to `~` escaped. */
const pythonJson = (text: string) => JSON.stringify(text).replace(/[\u007f-\uffff]/g, (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`);
/** Order two names by code point, as Python sorts them; JavaScript's own order puts an emoji before U+E000 to U+FFFF. */
function byCodePoint(a: string, b: string): number {
  const x = [...a], y = [...b], at = x.findIndex((c, i) => c !== y[i]);
  return at < 0 ? x.length - y.length : x[at].codePointAt(0)! - (y[at]?.codePointAt(0) ?? -1);
}
/** Sorted `(scopedPart, digest)` pairs matching `analyze_parts.format_parts_digest`. */
function scopedEntries(board: readonly Pick<BoardPart, "part" | "digest">[], judge: readonly Pick<BoardPart, "part" | "digest">[] | null, viewOnly: boolean): [string, string][] {
  const kept: [string, string][] = [];
  for (const { part, digest } of board) if (viewOnly ? VIEW_PARTS.has(part) : isDocPart(part)) kept.push([`b:${part}`, digest]);
  for (const { part, digest } of judge ?? []) if (isDocPart(part)) kept.push([`j:${part}`, digest]);
  return kept.sort(([a], [b]) => byCodePoint(a, b));
}
/** SHA-256 hex digest of a Python-sorted JSON map of *entries*. */
async function digestMap(entries: readonly [string, string][]): Promise<string> {
  const body = entries.map(([k, v]) => `${pythonJson(k)}:${pythonJson(v)}`).join(",");
  const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(`{${body}}`));
  return [...new Uint8Array(hash)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}
/** Synchronous `v1:` digest of a first-view board's delivered parts (`analyze_parts.format_parts_digest`). */
export function viewPartsDigest(board: readonly BoardPart[], judge: readonly BoardPart[] | null): string | undefined {
  if (!board.some((p) => p.part === BOARD_PART) || isStoredWhole(board)) return undefined;
  return `v1:${scopedEntries(board, judge, true).map(([k, d]) => `${k}=${d}`).join("|")}`;
}
/** `w1:` SHA-256 digest of a legacy whole board's delivered parts (`analyze_parts.format_parts_digest`). */
export async function wholePartsDigest(board: readonly Pick<BoardPart, "part" | "digest">[], judge: readonly Pick<BoardPart, "part" | "digest">[] | null): Promise<string | undefined> {
  if (!board.some((p) => p.part === BOARD_PART)) return undefined;
  return `w1:${await digestMap(scopedEntries(board, judge, false))}`;
}
/** The digest of the parts loaded after a first view, as the API's `split` takes it for `first_view.later`. */
export async function laterDigest(parts: readonly BoardPart[]): Promise<string> {
  return digestMap(laterParts(parts).map(({ part, digest }): [string, string] => [part, digest]).sort(([a], [b]) => byCodePoint(a, b)));
}
