import { formatUsd } from "@/lib/utils";

/** Why a typed spend limit cannot be sent, or null; blank is allowed and means "none stated". */
export function spendLimitRefusal(typed: string): string | null {
  if (typed.trim() === "") return null;
  const amount = Number(typed);
  return Number.isFinite(amount) && amount > 0
    ? null
    : "Enter a dollar amount above zero for the spend limit.";
}

/** What a blank spend box falls back to; `undefined` is a Settings number not read yet. */
export function spendLimitPlaceholder(settingsLimit: number | null | undefined): string {
  if (settingsLimit === undefined) return "Settings limit";
  return settingsLimit === null ? "No limit" : `${formatUsd(settingsLimit)} from Settings`;
}

/** The sentence telling the user what leaving the spend box blank does. */
export function spendLimitBlankHelp(settingsLimit: number | null | undefined): string {
  if (settingsLimit === undefined) return "Leave blank to use your Settings limit.";
  return settingsLimit === null
    ? "Leave blank for no limit."
    : `Leave blank to use your Settings limit of ${formatUsd(settingsLimit)}.`;
}
