/** Present retained chat titles without exposing session identifiers as names. */
export function conversationTitle(title: string): string {
  const text = title.replace(/\s+/g, " ").trim();
  return !text || text === "Task QA" ? "New conversation" : text;
}
