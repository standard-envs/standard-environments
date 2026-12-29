import { byCodePoint } from "../lib/by-code-point";

/** One stored part of a board, as Zero replicates `analyze_board_parts`. */
export type BoardPart = { part: string; digest: string; content: unknown };
/** The part every built board has, holding all its document but the sections stored apart (`analyze_parts.BOARD_PART`). */
export const BOARD_PART = '["board"]';
/** Whether a built board's parts say nothing of a first view, so the page needs every part of it, cells included. */
export const isStoredWhole = (parts: readonly BoardPart[]): boolean =>
  parts.some((p) => p.part === BOARD_PART && !(p.content as { first_view?: unknown } | null)?.first_view);

/** The sections `first_view.later` is a digest of (`analyze_parts.VALUES_NAME` and `LATER`). */
const LATER = ["task_values", "task_field", "tool_names"];
/** The sections stored independently under `first_view.team_later`. */
const TEAM_LATER = ["team_seats", "team_roles", "team_seat_tasks", "workflow_steps"];
/** The parts a modern first-view board opens from (`analyze_parts.VIEW_PARTS`). */
const VIEW_PARTS = new Set([BOARD_PART, '["tasks"]']);
/** Whether *part* is a document part, excluding marks, values and page evidence. */
const isDocPart = (part: string) => part !== '["stale"]' && !part.startsWith('["task_values"') && !part.startsWith('["pageEvidence"');
/** The parts of *parts* that digest covers; a section stored one day arrives with them and is not this page's to read. */
export const laterParts = (parts: readonly BoardPart[]) => parts.filter(({ part }) => LATER.includes((JSON.parse(part) as string[])[0]));
/** The stored actor sections of a first-view delivery. */
export const teamLaterParts = (parts: readonly BoardPart[]) => parts.filter(({ part }) => TEAM_LATER.includes((JSON.parse(part) as string[])[0]));
/** *text* as Python's `json.dumps` writes it: every character outside space to `~` escaped. */
const pythonJson = (text: string) => JSON.stringify(text).replace(/[\u007f-\uffff]/g, (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`);
/** Sorted `(scopedPart, digest)` pairs matching `analyze_parts.format_parts_digest`. */
function scopedEntries(board: readonly Pick<BoardPart, "part" | "digest">[], judge: readonly Pick<BoardPart, "part" | "digest">[] | null, viewOnly: boolean): [string, string][] {
  const kept: [string, string][] = [];
  for (const { part, digest } of board) if (viewOnly ? VIEW_PARTS.has(part) : isDocPart(part)) kept.push([`b:${part}`, digest]);
  for (const { part, digest } of judge ?? []) if (isDocPart(part)) kept.push([`j:${part}`, digest]);
  return kept.sort(([a], [b]) => byCodePoint(a, b));
}
/** Round constants of SHA-256 (FIPS 180-4 §4.2.2). */
const SHA256_K = [
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];
/** Synchronous SHA-256 hex digest of UTF-8 *text* (FIPS 180-4), matching Python's `hashlib.sha256`. */
function sha256Hex(text: string): string {
  const bytes = new TextEncoder().encode(text), bitLen = bytes.length * 8;
  const padded = new Uint8Array(((bytes.length + 9 + 63) >> 6) << 6);
  padded.set(bytes);
  padded[bytes.length] = 0x80;
  const view = new DataView(padded.buffer);
  view.setUint32(padded.length - 8, Math.floor(bitLen / 0x100000000), false);
  view.setUint32(padded.length - 4, bitLen >>> 0, false);
  const h = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];
  const w = new Uint32Array(64);
  const rotr = (x: number, n: number) => (x >>> n) | (x << (32 - n));
  for (let off = 0; off < padded.length; off += 64) {
    for (let i = 0; i < 16; i += 1) w[i] = view.getUint32(off + i * 4, false);
    for (let i = 16; i < 64; i += 1) {
      const s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >>> 3);
      const s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >>> 10);
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
    }
    let [a, b, c, d, e, f, g, hh] = h;
    for (let i = 0; i < 64; i += 1) {
      const t1 = (hh + (rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)) + ((e & f) ^ (~e & g)) + SHA256_K[i] + w[i]) >>> 0;
      const t2 = ((rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) >>> 0;
      hh = g; g = f; f = e; e = (d + t1) >>> 0; d = c; c = b; b = a; a = (t1 + t2) >>> 0;
    }
    h[0] = (h[0] + a) >>> 0; h[1] = (h[1] + b) >>> 0; h[2] = (h[2] + c) >>> 0; h[3] = (h[3] + d) >>> 0;
    h[4] = (h[4] + e) >>> 0; h[5] = (h[5] + f) >>> 0; h[6] = (h[6] + g) >>> 0; h[7] = (h[7] + hh) >>> 0;
  }
  return h.map((v) => v.toString(16).padStart(8, "0")).join("");
}
/** Synchronous `v1:` digest of a first-view board's delivered parts (`analyze_parts.format_parts_digest`). */
export function viewPartsDigest(board: readonly BoardPart[], judge: readonly BoardPart[] | null): string | undefined {
  if (!board.some((p) => p.part === BOARD_PART) || isStoredWhole(board)) return undefined;
  return `v1:${scopedEntries(board, judge, true).map(([k, d]) => `${k}=${d}`).join("|")}`;
}
/** Synchronous `w1:` SHA-256 digest of a legacy whole board's delivered parts (`analyze_parts.format_parts_digest`). */
export function wholePartsDigest(board: readonly Pick<BoardPart, "part" | "digest">[], judge: readonly Pick<BoardPart, "part" | "digest">[] | null): string | undefined {
  if (!board.some((p) => p.part === BOARD_PART)) return undefined;
  const body = scopedEntries(board, judge, false).map(([k, v]) => `${pythonJson(k)}:${pythonJson(v)}`).join(",");
  return `w1:${sha256Hex(`{${body}}`)}`;
}
/** Hash the sorted map of part names to digests as the API's `split` writes it. */
async function digestParts(parts: BoardPart[]): Promise<string> {
  const named = parts.sort((a, b) => byCodePoint(a.part, b.part)).map(({ part, digest }) => `${pythonJson(part)}:${pythonJson(digest)}`);
  const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(`{${named.join(",")}}`));
  return [...new Uint8Array(hash)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

/** The digest over the ordinary deferred parts, as stored in `first_view.later`. */
export const laterDigest = (parts: readonly BoardPart[]): Promise<string> => digestParts(laterParts(parts));

/** The independent digest over the deferred team and step parts. */
export const teamLaterDigest = (parts: readonly BoardPart[]): Promise<string> => digestParts(teamLaterParts(parts));
