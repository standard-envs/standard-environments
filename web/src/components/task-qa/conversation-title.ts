/** Present retained chat titles without exposing session identifiers as names. */
export function conversationTitle(title: string): string {
  const text = title.replace(/\s+/g, " ").trim();
  return !text || text === "Task QA" ? "New conversation" : text;
}

/** Distinguish repeated names by their position among matching retained titles. */
export function conversationOptions(rows: { session_id: string; title: string }[]) {
  const totals = new Map<string, number>();
  const positions = new Map<string, number>();
  for (const row of rows) {
    const title = conversationTitle(row.title);
    totals.set(title, (totals.get(title) ?? 0) + 1);
  }
  return rows.map((row) => {
    const title = conversationTitle(row.title);
    const position = (positions.get(title) ?? 0) + 1;
    positions.set(title, position);
    return { ...row, title, label: totals.get(title)! > 1 ? `${title} · ${position}` : title };
  });
}
