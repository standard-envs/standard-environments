import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";
import { redirectOnReauthRequired } from "@/lib/reauth";
import { detailMessage } from "./request-detail";

/** Minimum Stripe Checkout top-up in whole USD, matching `amount_usd_cents >= 500`. */
export const MINIMUM_TOP_UP_USD = 5;
/** Whole-dollar preset amounts offered on Settings → Charges. */
export const TOP_UP_PRESET_USD = [25, 100, 500] as const;

const balanceWire = z.object({
  organization_id: z.string(),
  plan: z.string(),
  balance_cents: z.number().int(),
});

const checkoutCreatedWire = z.object({
  checkout_session_id: z.string(),
  checkout_url: z.string(),
});

const checkoutConfirmedWire = z.object({
  checkout_session_id: z.string(),
  status: z.enum(["open", "completed", "expired"]),
});

/** One personal or shared organization's billing plan and ledger-kept balance. */
export interface OrganizationBalance {
  readonly organizationId: string;
  readonly plan: string;
  readonly balanceCents: number;
}

/** The hosted Stripe Checkout session created for a prepaid top-up. */
export interface StripeCheckoutCreated {
  readonly checkoutSessionId: string;
  readonly checkoutUrl: string;
}

/** Settlement status reported by Stripe Checkout confirmation. */
export type StripeCheckoutStatus = z.infer<typeof checkoutConfirmedWire>["status"];

/** The local checkout state returned after checking a Stripe session. */
export interface StripeCheckoutConfirmed {
  readonly checkoutSessionId: string;
  readonly status: StripeCheckoutStatus;
}

/** A refused balance or Stripe Checkout request carrying its HTTP status. */
export class BillingRequestError extends Error {
  /** Preserve the HTTP status beside the API error detail. */
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "BillingRequestError";
  }
}

/** Parse a whole-dollar USD string of at least $5 into integer cents, or null when invalid. */
export function parseTopUpCents(raw: string): number | null {
  const trimmed = raw.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const dollars = Number(trimmed);
  const cents = dollars * 100;
  if (!Number.isSafeInteger(cents) || dollars < MINIMUM_TOP_UP_USD) return null;
  return cents;
}

/** Decode a JSON response from a billing route, throwing `BillingRequestError` on refusal. */
async function readBillingResponse(response: Response, fallback: string): Promise<unknown> {
  const payload: unknown = await response.json().catch(/** Treat non-JSON error bodies as absent. */ () => null);
  if (!response.ok) {
    redirectOnReauthRequired(response.status, payload);
    throw new BillingRequestError(detailMessage(payload) ?? `${fallback} (HTTP ${response.status})`, response.status);
  }
  return payload;
}

/** Read one personal or shared organization's plan and balance over REST. */
export async function fetchOrganizationBalance(organizationId: string, signal?: AbortSignal): Promise<OrganizationBalance> {
  const response = await fetch(`${API_BASE_URL}/organizations/${encodeURIComponent(organizationId)}/balance`, {
    method: "GET",
    signal,
  });
  const wire = balanceWire.parse(await readBillingResponse(response, "Balance read failed"));
  return {
    organizationId: wire.organization_id,
    plan: wire.plan,
    balanceCents: wire.balance_cents,
  };
}

/** Start a hosted Stripe Checkout session for *amountUsdCents* whole USD cents. */
export async function createStripeCheckout(organizationId: string, amountUsdCents: number): Promise<StripeCheckoutCreated> {
  const response = await fetch(`${API_BASE_URL}/organizations/${encodeURIComponent(organizationId)}/billing/checkout`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ amount_usd_cents: amountUsdCents }),
  });
  const wire = checkoutCreatedWire.parse(await readBillingResponse(response, "Checkout could not be started"));
  return {
    checkoutSessionId: wire.checkout_session_id,
    checkoutUrl: wire.checkout_url,
  };
}

/** Idempotently confirm a returned Stripe Checkout session for *organizationId*. */
export async function confirmStripeCheckout(organizationId: string, sessionId: string): Promise<StripeCheckoutConfirmed> {
  const response = await fetch(
    `${API_BASE_URL}/organizations/${encodeURIComponent(organizationId)}/billing/checkout/${encodeURIComponent(sessionId)}/confirm`,
    { method: "POST" },
  );
  const wire = checkoutConfirmedWire.parse(await readBillingResponse(response, "Checkout confirmation failed"));
  return {
    checkoutSessionId: wire.checkout_session_id,
    status: wire.status,
  };
}

/** Navigate the browser to the Stripe-hosted Checkout URL. */
export function redirectToCheckout(url: string): void {
  window.location.assign(url);
}
