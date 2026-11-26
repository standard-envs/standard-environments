/** An API refusal's own text: its `detail` string, structured message, or validation messages,
 *  joined; a leaf module so `client.ts` and `runs-client.ts` share it without a cycle. */
export function detailMessage(payload: unknown): string | undefined {
  if (!payload || typeof payload !== "object" || !("detail" in payload)) return undefined;
  const { detail } = payload;
  if (typeof detail === "string") return detail;
  if (detail && typeof detail === "object" && "message" in detail &&
      typeof detail.message === "string") return detail.message;
  if (!Array.isArray(detail)) return undefined;
  const messages = detail.flatMap(/** Keep a validation entry's message when it has one. */ (entry) => {
    if (!entry || typeof entry !== "object" || !("msg" in entry)) return [];
    return typeof entry.msg === "string" ? [entry.msg] : [];
  });
  return messages.length > 0 ? messages.join("; ") : undefined;
}
