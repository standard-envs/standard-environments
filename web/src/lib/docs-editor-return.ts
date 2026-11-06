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
  if (!value || !value.startsWith("/") || value.startsWith("//") || /[\\\u0000-\u001f]/.test(value)) return "/docs";
  try {
    const url = new URL(value, "https://docs-return.invalid");
    return url.origin === "https://docs-return.invalid" ? `${url.pathname}${url.search}${url.hash}` : "/docs";
  } catch { return "/docs"; }
}

/** Carry a validated return destination through editor routes. */
export function docsEditorHref(path: string, returnTo: string): string {
  const safe = safeDocsEditorReturn(returnTo);
  return safe === "/docs" ? path : `${path}?${new URLSearchParams({ returnTo: safe })}`;
}
