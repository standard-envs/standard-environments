// The landing page's catalog counts: read from the app's ledger row on every page request and written
// into the built page, which ships them hidden and empty so a failed read shows no number at all.

export interface CountsEnv {
  APP_ORIGIN?: string;
  ASSETS: { fetch(request: Request): Promise<Response> };
}

/** The counts the page has slots for, as `GET /blog/site-counts` names them. */
const KEYS = ["benchmarks", "tasks", "harnesses"] as const;
type Counts = Record<(typeof KEYS)[number], number>;
/** One empty slot, as index.astro renders it: `<strong data-count="tasks"></strong>`. */
const SLOT = new RegExp(`(<(\\w+)\\b[^>]*\\bdata-count="(${KEYS.join("|")})"[^>]*>)(<\\/\\2>)`, "g");
/** The strip's `hidden`, removed once every slot has a number. */
const HIDDEN_STRIP = /(<[^>]*\bdata-counts\b[^>]*?)\s+hidden(?=[\s>])/;

/** The app's counts, or null when the read fails or a count is missing (an API start not done yet). */
export async function readCounts(env: CountsEnv, api: typeof fetch): Promise<Counts | null> {
  if (!env.APP_ORIGIN) return null;
  try {
    const response = await api(new URL("/api/blog/site-counts", env.APP_ORIGIN), { redirect: "manual" });
    if (!response.ok) {
      await response.body?.cancel();
      return null;
    }
    const body = (await response.json()) as Record<string, unknown>;
    const counts = Object.fromEntries(KEYS.map(/** Pairs a key with its value from the body. */ (key) => [key, body[key]]));
    return KEYS.every(/** A count is a whole number of things. */ (key) => Number.isInteger(counts[key]) && (counts[key] as number) >= 0)
      ? (counts as Counts) : null;
  } catch {
    return null;
  }
}

/** The page with each slot holding its count and the strip shown. */
export function fillCounts(html: string, counts: Counts): string {
  return html
    .replace(SLOT, /** Writes the count, grouped by thousands, into one slot. */
      (_, open: string, _tag: string, key: keyof Counts, close: string) => `${open}${counts[key].toLocaleString("en-US")}${close}`)
    .replace(HIDDEN_STRIP, "$1");
}

/** The landing page with live counts, or as built (strip hidden) when the app cannot answer. */
export async function landingPage(request: Request, env: CountsEnv, api: typeof fetch): Promise<Response> {
  // No conditional headers: a 304 would let the browser keep yesterday's numbers.
  const asset = await env.ASSETS.fetch(new Request(request.url, { method: request.method }));
  if (!asset.ok || !(asset.headers.get("content-type") ?? "").startsWith("text/html")) return asset;
  const counts = await readCounts(env, api);
  if (!counts) return asset;
  const headers = new Headers(asset.headers);
  for (const name of ["content-length", "etag", "last-modified"]) headers.delete(name);
  headers.set("cache-control", "no-store");
  const body = request.method === "HEAD" ? null : fillCounts(await asset.text(), counts);
  return new Response(body, { status: asset.status, headers });
}
