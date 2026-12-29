/** An API refusal's text: `detail` string, `{ detail: { message } }`, or joined
 *  validation messages; a leaf module shared across clients without a cycle. */
export function detailMessage(payload: unknown): string | undefined {
  if (!payload || typeof payload !== "object" || !("detail" in payload)) return undefined;
  const { detail } = payload;
  if (typeof detail === "string") return detail;
  if (detail && typeof detail === "object" && !Array.isArray(detail)) {
    const message = (detail as { message?: unknown }).message;
    return typeof message === "string" ? message : undefined;
  }
  if (!Array.isArray(detail)) return undefined;
  const messages = detail.flatMap(/** Keep a validation entry's message when it has one. */ (entry) => {
    if (!entry || typeof entry !== "object" || !("msg" in entry)) return [];
    return typeof entry.msg === "string" ? [entry.msg] : [];
  });
  return messages.length > 0 ? messages.join("; ") : undefined;
}

/** An API error response's detail message, or *fallback* when the body has none. */
export async function responseErrorDetail(
  response: Response,
  fallback: string,
): Promise<string> {
  const payload: unknown = await response.json().catch(() => null);
  return detailMessage(payload) ?? fallback;
}
