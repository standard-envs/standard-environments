import { DEFAULT_APP_PATH } from "./app-path";

/** Default in-app reader destination when no explicit editor return path was supplied. */
export const DEFAULT_DOCS_RETURN = `${DEFAULT_APP_PATH}?docs=`;

/** Build a same-origin editor return destination with its selected guide. */
export function docsEditorReturn(pathname: string, search: string, hash: string, slug?: string, blockId?: string): string {
  const params = new URLSearchParams(search);
  if (slug) params.set("docs", slug);
  if (blockId) params.set("docsBlock", blockId);
  else if (hash && slug) params.set("docsBlock", "");
  else params.delete("docsBlock");
  const query = params.toString();
  return `${pathname}${query ? `?${query}` : ""}${hash}`;
}

/** Reject external or malformed return destinations. */
export function safeDocsEditorReturn(value: string | null): string {
  if (!value || !value.startsWith("/") || value.startsWith("//") || /[\\\u0000-\u001f]/.test(value)) return DEFAULT_DOCS_RETURN;
  try {
    const url = new URL(value, "https://docs-return.invalid");
    return url.origin === "https://docs-return.invalid" ? `${url.pathname}${url.search}${url.hash}` : DEFAULT_DOCS_RETURN;
  } catch { return DEFAULT_DOCS_RETURN; }
}

/** Carry a validated return destination through editor routes. */
export function docsEditorHref(path: string, returnTo: string): string {
  const safe = safeDocsEditorReturn(returnTo);
  return safe === DEFAULT_DOCS_RETURN ? path : `${path}?${new URLSearchParams({ returnTo: safe })}`;
}
