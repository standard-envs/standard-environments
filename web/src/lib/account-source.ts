import { readConsent, readCookie, readSource, SOURCE_FIELDS } from "./analytics-consent";

/**
 * The header that tells the API a browser's analytics choice as its account is checked (ADR-0116): No thanks,
 * or Allow with Google's visitor ID and where the person came from. A build that signs people in sends it.
 */
export function accountSourceHeaders(cookies: string): Record<string, string> {
  const choice = readConsent(cookies);
  if (choice === "deny") return { "X-GE-Analytics": "choice=deny" };
  const source = readSource(cookies);
  // Our own agents can press Allow, but no source is ever remembered for them.
  if (choice !== "allow" || !source) return {};
  const sent = new URLSearchParams({ choice });
  const visitor = /^GA\d+\.\d+\.(\d+\.\d+)$/.exec(readCookie("_ga", cookies) ?? "")?.[1];
  if (visitor) sent.set("client_id", visitor);
  for (const name of SOURCE_FIELDS) {
    const value = source.get(name);
    if (value) sent.set(name, value);
  }
  return { "X-GE-Analytics": sent.toString() };
}
