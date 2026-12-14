"use client";

import { useEffect, useState, type FormEvent } from "react";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import {
  createStripeCheckout,
  MINIMUM_TOP_UP_USD,
  parseTopUpCents,
  redirectToCheckout,
  TOP_UP_PRESET_USD,
} from "@/data/billing-client";
import { useOrganizationBalance } from "@/data/billing-hooks";
import { formatCents } from "@/data/compute-usage-client";
import type { BillingKind } from "@/data/organizations-client";

/** Status or error feedback shown after returning from Stripe Checkout. */
export interface CheckoutNotice {
  readonly tone: "ok" | "accent" | "warn" | "err";
  readonly message: string;
}

const NOTICE_STYLE: Record<CheckoutNotice["tone"], string> = {
  ok: "border-ok bg-ok-dim text-ok",
  accent: "border-accent bg-accent-dim text-accent",
  warn: "border-warn bg-warn-dim text-warn",
  err: "border-err bg-err-dim text-err",
};

/** Present a stored billing plan key as a display label. */
function planLabel(plan: string): string {
  return plan ? `${plan[0].toUpperCase()}${plan.slice(1)}` : plan;
}

/** Owner balance summary and prepaid Stripe Checkout top-up card for one organization. */
export function BalanceCard({
  viewer,
  organizationId,
  organizationName,
  kind,
  notice,
  onClearNotice,
}: {
  viewer: string;
  organizationId: string;
  organizationName: string;
  kind: BillingKind;
  notice?: CheckoutNotice | null;
  onClearNotice?: () => void;
}) {
  const balance = useOrganizationBalance(viewer, organizationId);
  const [amountInput, setAmountInput] = useState(String(TOP_UP_PRESET_USD[0]));
  const [submitting, setSubmitting] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);

  useEffect(/** Re-enable the Checkout form if browser Back restores this page from bfcache. */ () => {
    /** Clear the submitting lock on a persisted bfcache pageshow event. */
    const onPageShow = (event: PageTransitionEvent) => {
      if (event.persisted) setSubmitting(false);
    };
    window.addEventListener("pageshow", onPageShow);
    return /** Detach the pageshow listener on unmount. */ () => window.removeEventListener("pageshow", onPageShow);
  }, []);

  /** Validate the entered whole-dollar amount and open Stripe Checkout. */
  async function handleAddCredit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const cents = parseTopUpCents(amountInput);
    if (cents === null) {
      setFormError(`Enter a whole dollar amount of at least $${MINIMUM_TOP_UP_USD}.`);
      return;
    }
    setFormError(null);
    onClearNotice?.();
    setSubmitting(true);
    try {
      const created = await createStripeCheckout(organizationId, cents);
      redirectToCheckout(created.checkoutUrl);
    } catch (error) {
      setFormError(error instanceof Error ? error.message : "Checkout could not be started.");
      setSubmitting(false);
    }
  }

  return (
    <section
      className="surface-card space-y-3 p-4"
      aria-label="Balance and add credit"
      data-docs-target="settings-charges-balance"
      tabIndex={-1}
    >
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="space-y-1">
          <div className="flex items-center gap-2">
            <h2 className="text-[14px] font-medium">Balance</h2>
            <span className="text-[12px] text-faint">{kind === "personal" ? "Personal" : organizationName}</span>
            {balance.data ? <Chip tone="accent">{planLabel(balance.data.plan)}</Chip> : null}
          </div>
          {balance.isLoading ? <p role="status" className="text-[12px] text-faint">Loading…</p> : null}
          {balance.error ? <p role="alert" className="text-[12px] text-err">{balance.error.message}</p> : null}
          {balance.data ? (
            <p className="text-2xl font-semibold tabular-nums text-cost">{formatCents(balance.data.balanceCents)}</p>
          ) : null}
        </div>

        <form onSubmit={handleAddCredit} className="flex flex-wrap items-end gap-2">
          <div className="flex items-center gap-1" role="group" aria-label="Preset amounts">
            {TOP_UP_PRESET_USD.map(/** One whole-dollar preset selector button. */ (preset) => (
              <Button
                key={preset}
                type="button"
                size="sm"
                variant={amountInput.trim() === String(preset) ? "default" : "ghost"}
                disabled={submitting}
                onClick={/** Populate the amount input with this preset value. */ () => {
                  setAmountInput(String(preset));
                  setFormError(null);
                }}
              >
                ${preset}
              </Button>
            ))}
          </div>
          <label className="grid gap-1 text-[12px]">
            <span className="text-faint">Amount (USD)</span>
            <input
              className="input w-28 tabular-nums"
              inputMode="numeric"
              value={amountInput}
              disabled={submitting}
              onChange={/** Track the owner's custom whole-dollar entry. */ (event) => {
                setAmountInput(event.target.value);
                if (formError) setFormError(null);
              }}
            />
          </label>
          <Button type="submit" size="sm" disabled={submitting}>
            {submitting ? "Opening Stripe…" : "Add credit"}
          </Button>
        </form>
      </div>

      {formError ? <p role="alert" className="text-[12px] text-err">{formError}</p> : null}
      {notice ? (
        <p
          role={notice.tone === "err" ? "alert" : "status"}
          className={`rounded-md border px-3 py-2 text-[12px] ${NOTICE_STYLE[notice.tone]}`}
        >
          {notice.message}
        </p>
      ) : null}
    </section>
  );
}
