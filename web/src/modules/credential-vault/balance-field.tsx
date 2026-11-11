/**
 * An admin key's entered-balance fields: no key can read the provider's balance, so the
 * owner copies it from the billing page and Check usage estimates what is left. */
import type { CredentialStatedBalance } from "@/contracts";

/** Today in the viewer's calendar, as the date input and the API take it. Review: the
 *  server counts spend in OpenAI's UTC days from the next day, an approved estimate that
 *  can count an evening's hours twice or miss a morning's; the row names the window. */
export function today(): string {
  const now = new Date();
  const month = String(now.getMonth() + 1).padStart(2, "0");
  const day = String(now.getDate()).padStart(2, "0");
  return `${now.getFullYear()}-${month}-${day}`;
}

/** A day as the row prints it, e.g. "Nov 11"; parsed as a calendar day, not UTC midnight. */
export function shortDay(on: string): string {
  return new Date(`${on}T00:00:00`).toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
  });
}

/** A plain non-negative amount such as 50 or 12.34; anything else is refused here. */
const BALANCE_PATTERN = /^\d+(\.\d+)?$/;

/** Why the form's balance cannot be sent, or null; the API refuses the same two. */
export function balanceError(amount: string, on: string): string | null {
  const trimmed = amount.trim();
  if (!trimmed) return null;
  if (!BALANCE_PATTERN.test(trimmed)) {
    return "Enter the balance as a number, like 50 or 12.34.";
  }
  return on ? null : "Enter the day you read the balance.";
}

/** The amount and its day as the form holds them; a blank amount means none. */
export function statedFrom(amount: string, on: string): CredentialStatedBalance | null {
  const trimmed = amount.trim();
  return trimmed ? { amount: trimmed, on } : null;
}

/** The balance field pair for an admin key's Add and Edit forms. */
export function BalanceField({
  provider,
  amount,
  on,
  fieldClass,
  onChange,
}: {
  provider: string;
  amount: string;
  on: string;
  fieldClass: string;
  onChange: (amount: string, on: string) => void;
}) {
  return (
    <div className="grid gap-1">
      <div className="grid gap-2.5 sm:grid-cols-2">
        <label className="grid gap-1">
          <span className="font-mono text-[10.5px] text-faint">
            balance on {provider}&apos;s billing page (USD, optional)
          </span>
          <input
            aria-label="entered balance"
            inputMode="decimal"
            className={fieldClass}
            placeholder="50.00"
            value={amount}
            onChange={(e) => onChange(e.target.value, on)}
          />
        </label>
        <label className="grid gap-1">
          <span className="font-mono text-[10.5px] text-faint">read on</span>
          <input
            aria-label="balance read on"
            type="date"
            className={fieldClass}
            value={on}
            onChange={(e) => onChange(amount, e.target.value)}
          />
        </label>
      </div>
      <span className="font-mono text-[10.5px] text-faint">
        Check usage estimates what is left: this amount less the spend from the next day on.
      </span>
    </div>
  );
}
