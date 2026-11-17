import registry from "./page-reads.json";

const PAGE_SHAPE = new RegExp(registry.page);
const VIEW_SHAPE = new RegExp(registry.view);

/** The pathname of a page URL and its `view` or `section` when the registry's shapes hold; no other part of the URL survives. */
export function pageLabel(url: string | null | undefined): { page: string; view: string | null } | null {
  if (!url) return null;
  let parsed: URL;
  try { parsed = new URL(url); } catch { return null; } // A label is telemetry: a URL that does not parse has none.
  if (!PAGE_SHAPE.test(parsed.pathname)) return null;
  const view = parsed.searchParams.get("view") ?? parsed.searchParams.get("section");
  // Review finding shown invalid: a trailing newline (`?view=runs%0A`) fails the shape, since a JavaScript `$` without
  // the `m` flag matches only at the end of the input; `/^[a-z0-9-]+$/.test("runs\n")` is false, so no header carries it.
  return { page: parsed.pathname, view: view !== null && VIEW_SHAPE.test(view) ? view : null };
}
