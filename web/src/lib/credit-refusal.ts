import { SETTINGS_SECTIONS, settingsSectionHref } from "@/app/(app)/settings/settings-sections";

const PREPAID_CREDIT_EXHAUSTED = /\bno prepaid credit left\b/i;
const SETTINGS_USAGE_PHRASE = /Settings\s*(?:→|->|>)\s*Usage/g;

/** One plain or linkable slice of a refusal message line. */
export interface CreditRefusalPart {
  readonly text: string;
  readonly isUsageLink: boolean;
}

/** True when this build registers the Settings Usage section. */
export function isUsageSettingsInstalled(): boolean {
  return SETTINGS_SECTIONS.some(/** Match the hosted Usage panel id. */ (tab: { readonly id: string }) => tab.id === "usage");
}

// Review note: `#balance` is the id of the Balance card, which the build that registers Usage
// ships and scrolls to. Without that section no link is drawn, so nothing here points at it.
/** Build the Settings Usage balance href, scoping to an explicit payer org when known. */
export function creditRefusalHref(organizationId?: string | null): string {
  const org = organizationId?.trim();
  return `${settingsSectionHref("usage")}${org ? `&org=${encodeURIComponent(org)}` : ""}#balance`;
}

/** True only for prepaid credit-exhaustion refusals, excluding ceilings, prices, or credentials. */
export function isCreditRefusal(text: string): boolean {
  return PREPAID_CREDIT_EXHAUSTED.test(text);
}

/** Split one line into plain text and safe Settings → Usage link targets when credit is exhausted. */
export function splitCreditRefusalLine(line: string): readonly CreditRefusalPart[] {
  if (!isCreditRefusal(line)) return [{ text: line, isUsageLink: false }];
  const parts: CreditRefusalPart[] = [];
  let cursor = 0;
  for (const match of line.matchAll(SETTINGS_USAGE_PHRASE)) {
    const start = match.index ?? 0;
    if (start > cursor) parts.push({ text: line.slice(cursor, start), isUsageLink: false });
    parts.push({ text: match[0], isUsageLink: true });
    cursor = start + match[0].length;
  }
  if (parts.length === 0) return [{ text: line, isUsageLink: false }];
  if (cursor < line.length) parts.push({ text: line.slice(cursor), isUsageLink: false });
  return parts;
}
