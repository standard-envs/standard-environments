// The landing page's catalog counts: read from the KV key the API writes after each catalog change, and
// written into the built page, which ships them hidden and empty until a first value is stored.

export interface CountsEnv {
  ASSETS: { fetch(request: Request): Promise<Response> };
  /** The `ge-landing-counts` KV namespace; the API rewrites `site-counts` when a count moves. */
  COUNTS?: { get(key: string, type: "json"): Promise<unknown> };
}

/** The counts the page has slots for, as the API's `site-counts` value names them. */
const KEYS = ["benchmarks", "tasks", "harnesses"] as const;
type Counts = Record<(typeof KEYS)[number], number>;
/** The counts plus `asOf`, the label for the day they last moved, or null when the stored date is unusable. */
type StoredCounts = Counts & { asOf?: string | null };
/** One empty slot, as index.astro renders it: `<strong data-count="tasks"></strong>`. */
const SLOT = new RegExp(`(<(\\w+)\\b[^>]*\\bdata-count="(${KEYS.join("|")})"[^>]*>)(<\\/\\2>)`, "g");
/** The empty as-of slot, as index.astro renders it: `<p data-as-of></p>`. */
const AS_OF_SLOT = /(<(\w+)\b[^>]*\bdata-as-of\b[^>]*>)(<\/\2>)/;
/** The strip's `hidden`, removed once every slot has a number. */
const HIDDEN_STRIP = /(<[^>]*\bdata-counts\b[^>]*?)\s+hidden(?=[\s>])/;

/** "As of Nov 28, 2026" for the stored UTC timestamp, or null when it is not an ISO timestamp for a real day. */
function asOfLabel(updatedAt: unknown): string | null {
  const written = typeof updatedAt === "string" ? /^(\d{4})-(\d{2})-(\d{2})T/.exec(updatedAt) : null;
  if (!written) return null;
  // Date rolls a day the month lacks (Feb 31) into the next month, so the written day must exist.
  const [year, month, day] = written.slice(1).map(Number);
  if (new Date(Date.UTC(year, month - 1, day)).getUTCDate() !== day) return null;
  const moved = new Date(updatedAt as string);
  if (Number.isNaN(moved.getTime())) return null;
  return `As of ${moved.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" })}`;
}

/** The last counts the API stored, or null before its first push or when a count is missing. */
export async function readCounts(env: CountsEnv): Promise<StoredCounts | null> {
  if (!env.COUNTS) return null;
  try {
    const body = (await env.COUNTS.get("site-counts", "json")) as Record<string, unknown> | null;
    if (!body) return null;
    const counts = Object.fromEntries(KEYS.map(/** Pairs a key with its value from the body. */ (key) => [key, body[key]]));
    return KEYS.every(/** A count is a whole number of things. */ (key) => Number.isInteger(counts[key]) && (counts[key] as number) >= 0)
      ? { ...(counts as Counts), asOf: asOfLabel(body.updated_at) } : null;
  } catch {
    return null;
  }
}

/** The page with each count slot filled, the as-of slot filled when there is a date, and the strip shown. */
export function fillCounts(html: string, counts: StoredCounts): string {
  return html
    .replace(SLOT, /** Writes the count, grouped by thousands, into one slot. */
      (_, open: string, _tag: string, key: keyof Counts, close: string) => `${open}${counts[key].toLocaleString("en-US")}${close}`)
    .replace(AS_OF_SLOT, /** Writes the as-of label into its slot, or leaves the slot empty. */
      (slot, open: string, _tag: string, close: string) => (counts.asOf ? `${open}${counts.asOf}${close}` : slot))
    .replace(HIDDEN_STRIP, "$1");
}

/** The landing page with the stored counts, or as built (strip hidden) before any are stored. */
export async function landingPage(request: Request, env: CountsEnv): Promise<Response> {
  // No conditional headers: a 304 would let the browser keep yesterday's numbers.
  const asset = await env.ASSETS.fetch(new Request(request.url, { method: request.method }));
  if (!asset.ok || !(asset.headers.get("content-type") ?? "").startsWith("text/html")) return asset;
  const counts = await readCounts(env);
  if (!counts) return asset;
  const headers = new Headers(asset.headers);
  for (const name of ["content-length", "etag", "last-modified"]) headers.delete(name);
  headers.set("cache-control", "no-store");
  const body = request.method === "HEAD" ? null : fillCounts(await asset.text(), counts);
  return new Response(body, { status: asset.status, headers });
}
