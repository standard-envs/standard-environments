/** The guide that covers API keys, and its section on calling models with one. */
export const API_KEYS_GUIDE = "settings-api-keys";
export const CALL_MODELS_BLOCK = "settings-api-keys-call-models";

/** `href` plus the query that opens a guide, and optionally one of its blocks, beside the page. */
export function guideHref(href: string, slug: string, blockId?: string): string {
  const [path, query = ""] = href.split("?");
  const params = new URLSearchParams(query);
  params.set("docs", slug);
  if (blockId) params.set("docsBlock", blockId);
  return `${path}?${params}`;
}

/** The link from the settings page at `href` to the guide's call-models section. */
export function callModelsGuideHref(href: string): string {
  return guideHref(href, API_KEYS_GUIDE, CALL_MODELS_BLOCK);
}
