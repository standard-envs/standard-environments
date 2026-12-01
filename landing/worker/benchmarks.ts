// The public /benchmarks/ catalog: read from the KV key the API writes after each listing change, and
// written into the built page, which ships an empty <main> for the live client to adopt.

// Review finding shown invalid: no in-app guide applies, because docs_seed covers the signed-in app's Benchmarks
// page (its Library and Community tabs) and this anonymous catalog is described in landing/README.md.

export interface BenchmarksEnv {
  ASSETS: { fetch(request: Request): Promise<Response> };
  /** The `ge-landing-counts` KV namespace; the API rewrites `site-benchmarks` when a listing's card changes. */
  COUNTS?: { get(key: string, type: "json"): Promise<unknown> };
}

/** One listed benchmark as the API's `site-benchmarks` value names it: the card an anonymous visitor may see. */
export interface Card {
  listing_id: string;
  name: string;
  owner: string | null;
  task_count: number;
}

/** The built page's empty catalog, as benchmarks/index.astro renders it. */
const EMPTY_MAIN = /(<main\b[^>]*\bdata-public-benchmark\b[^>]*>)(<\/main>)/;
const ESCAPES: Record<string, string> = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };

/** Whether a stored value is a whole card: names are text, the owner text or null, the count a whole number. */
function isCard(value: unknown): value is Card {
  const card = value as Record<string, unknown> | null;
  return typeof card === "object" && card !== null && typeof card.listing_id === "string" && card.listing_id !== ""
    && typeof card.name === "string" && (card.owner === null || typeof card.owner === "string")
    && Number.isInteger(card.task_count) && (card.task_count as number) >= 0;
}

/** The last cards the API stored, or null before its first push, when the value is malformed or when none is listed. */
export async function readCards(env: BenchmarksEnv): Promise<Card[] | null> {
  // Review finding shown invalid: one malformed card serves the page as built, because a list
  // missing cards would pass for the whole catalog; the API writes only whole PublicCards,
  // so a bad card means the two sides disagree, and Zero then fills in the true list.
  if (!env.COUNTS) return null;
  try {
    const body = (await env.COUNTS.get("site-benchmarks", "json")) as { cards?: unknown } | null;
    return Array.isArray(body?.cards) && body.cards.length > 0 && body.cards.every(isCard) ? body.cards : null;
  } catch {
    return null;
  }
}

/** Escapes *text* for an element or a double-quoted attribute. */
function escape(text: string): string {
  return text.replace(/[&<>"']/g, /** The entity for one character. */ (char) => ESCAPES[char]);
}

/** One card's link, with the tags, classes and attributes render.ts's `benchmarkCard` draws. */
function cardHtml(card: Card): string {
  const id = escape(card.listing_id);
  const owner = card.owner ? `<span class="cardOwner">by ${escape(card.owner)}</span>` : "";
  return `<a class="benchmarkCard" href="/benchmarks/?listing=${id}" data-focus="card:${id}">`
    + `<span class="cardTitle"><span class="cardName">${escape(card.name)}</span><span class="cardChip">community</span></span>`
    + `${owner}<span class="cardCount">${card.task_count} ${card.task_count === 1 ? "task" : "tasks"}</span></a>`;
}

/** The empty page with the heading, the status line and one link per card, in the order the live client draws them. */
export function fillBenchmarks(html: string, cards: Card[]): string {
  const sorted = [...cards].sort(/** Orders cards by name in English, then listing id, as the live client does. */
    (a, b) => a.name.localeCompare(b.name, "en") || a.listing_id.localeCompare(b.listing_id, "en"));
  const inner = '<h1>Benchmarks</h1><p class="benchmarkName">Some examples from the lab</p>'
    + `<p class="benchmarkStatus" role="status" hidden></p><div class="benchmarkCards">${sorted.map(cardHtml).join("")}</div>`;
  return html.replace(EMPTY_MAIN, /** Writes the catalog between the main element's tags. */ (_, open: string, close: string) => open + inner + close);
}

/** The catalog page with the stored cards, or as built (empty) before any are stored or for one benchmark's results. */
export async function benchmarksPage(request: Request, env: BenchmarksEnv): Promise<Response> {
  // No conditional headers: a 304 would let the browser keep yesterday's list.
  const asset = await env.ASSETS.fetch(new Request(request.url, { method: request.method }));
  if (!asset.ok || !(asset.headers.get("content-type") ?? "").startsWith("text/html")) return asset;
  // The page's script draws the catalog only when `listing` is absent; any other value is one benchmark's results.
  if (new URL(request.url).searchParams.get("listing") !== null) return asset;
  const cards = await readCards(env);
  if (!cards) return asset;
  const headers = new Headers(asset.headers);
  for (const name of ["content-length", "etag", "last-modified"]) headers.delete(name);
  headers.set("cache-control", "no-store");
  const body = request.method === "HEAD" ? null : fillBenchmarks(await asset.text(), cards);
  return new Response(body, { status: asset.status, headers });
}
