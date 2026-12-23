/** One stored part of a board, as Zero replicates `analyze_board_parts`. */
export type BoardPart = { part: string; digest: string; content: unknown };
/** The part every built board has, holding all its document but the sections stored apart (`analyze_parts.BOARD_PART`). */
export const BOARD_PART = '["board"]';
/** Whether a built board's parts say nothing of a first view, so the page needs every part of it, cells included. */
export const isStoredWhole = (parts: readonly BoardPart[]): boolean =>
  parts.some((p) => p.part === BOARD_PART && !(p.content as { first_view?: unknown } | null)?.first_view);

/** The sections `first_view.later` is a digest of (`analyze_parts.VALUES_NAME` and `LATER`). */
const LATER = ["task_values", "task_field", "tool_names"];
/** The parts of *parts* that digest covers; a section stored one day arrives with them and is not this page's to read. */
export const laterParts = (parts: readonly BoardPart[]) => parts.filter(({ part }) => LATER.includes((JSON.parse(part) as string[])[0]));
/** *text* as Python's `json.dumps` writes it: every character outside space to `~` escaped. */
const pythonJson = (text: string) => JSON.stringify(text).replace(/[\u007f-\uffff]/g, (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`);
/** Order two names by code point, as Python sorts them; JavaScript's own order puts an emoji before U+E000 to U+FFFF. */
function byCodePoint(a: string, b: string): number {
  const x = [...a], y = [...b], at = x.findIndex((c, i) => c !== y[i]);
  return at < 0 ? x.length - y.length : x[at].codePointAt(0)! - (y[at]?.codePointAt(0) ?? -1);
}
/** The digest of the parts loaded after a first view, as the API's `split` takes it for `first_view.later`. */
export async function laterDigest(parts: readonly BoardPart[]): Promise<string> {
  const named = laterParts(parts).sort((a, b) => byCodePoint(a.part, b.part)).map(({ part, digest }) => `${pythonJson(part)}:${pythonJson(digest)}`);
  const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(`{${named.join(",")}}`));
  return [...new Uint8Array(hash)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}
