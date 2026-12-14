import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { ZERO_PENDING } from "@/lib/zero-connection";
import {
  BillingRequestError,
  confirmStripeCheckout,
  createStripeCheckout,
  parseTopUpCents,
} from "./billing-client";
import { invalidateOrganizationBalance, useOrganizationBalance } from "./billing-hooks";

const replica = vi.hoisted(() => ({ balance: undefined as unknown, args: undefined as unknown }));
vi.mock("@/lib/zero-reads", () => ({
  useZeroOrganizationBalance: /** Stand in for the live Zero organization balance hook. */ (organizationId: unknown) => {
    replica.args = organizationId;
    return replica.balance;
  },
  isZeroRevoked: /** Detect a Zero revocation marker. */ (value: unknown) =>
    !!value && typeof value === "object" && "zeroReadRevokedAt" in value,
}));

const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });

/** Supply a real React Query cache while mocking only network and Zero reads. */
function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

const balance = { organizationId: "00000000-0000-4000-8000-0000000000a1", plan: "prepaid", balanceCents: 2500 };

afterEach(/** Reset query cache and globals between billing hook tests. */ () => {
  client.clear();
  vi.unstubAllGlobals();
  replica.balance = undefined;
  replica.args = undefined;
});

it("parses only whole USD amounts of at least $5 into integer cents", /** Validate preset and custom whole-dollar rules. */ () => {
  expect(parseTopUpCents("5")).toBe(500);
  expect(parseTopUpCents("25")).toBe(2500);
  expect(parseTopUpCents(" 500 ")).toBe(50000);
  for (const invalid of ["", "   ", "0", "4", "-25", "12.50", "$25", "abc"]) {
    expect(parseTopUpCents(invalid), invalid).toBeNull();
  }
});

it("waits for Zero while pending and renders the replicated balance without calling REST", /** Verify Zero-first live balance reading. */ () => {
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  replica.balance = ZERO_PENDING;
  const hook = renderHook(/** Subscribe to one organization balance. */ () => useOrganizationBalance("ann", balance.organizationId), { wrapper });
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.isLoading).toBe(true);

  replica.balance = balance;
  hook.rerender();
  expect(hook.result.current.data).toEqual(balance);
  expect(hook.result.current.isLoading).toBe(false);
  expect(fetchMock).not.toHaveBeenCalled();
});

it("falls back to REST when Zero is absent, switches to Zero when live, and clears on revocation", /** Verify fallback, handoff, and revocation clearing. */ async () => {
  const fetchMock = vi.fn(
    /** Return one REST organization balance response. */ async () =>
      new Response(JSON.stringify({ organization_id: balance.organizationId, plan: "prepaid", balance_cents: -250 })),
  );
  vi.stubGlobal("fetch", fetchMock);

  const hook = renderHook(/** Subscribe with Zero absent so REST answers. */ () => useOrganizationBalance("ann", balance.organizationId), { wrapper });
  await waitFor(/** Wait for the REST balance to settle. */ () => expect(hook.result.current.data).toEqual({ ...balance, balanceCents: -250 }));
  expect(fetchMock).toHaveBeenCalledWith(expect.stringContaining(`/organizations/${balance.organizationId}/balance`), expect.objectContaining({ method: "GET" }));

  replica.balance = balance;
  hook.rerender();
  expect(hook.result.current.data).toEqual(balance);

  replica.balance = { zeroReadRevokedAt: 1 };
  hook.rerender();
  expect(hook.result.current.data).toBeUndefined();
  expect(hook.result.current.error?.message).toBe("Balance is no longer available to this account.");
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("discards a prior REST balance on reconnect refusal and refreshes once on explicit invalidation", /** Verify 403 refusal handling and one-shot post-confirm invalidation. */ async () => {
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(new Response(JSON.stringify({ organization_id: balance.organizationId, plan: "prepaid", balance_cents: 1000 })))
    .mockResolvedValueOnce(new Response(JSON.stringify({ organization_id: balance.organizationId, plan: "prepaid", balance_cents: 3500 })))
    .mockResolvedValueOnce(new Response(JSON.stringify({ detail: "only an owner of the organization can do that" }), { status: 403 }));
  vi.stubGlobal("fetch", fetchMock);

  const hook = renderHook(/** Subscribe with REST fallback active. */ () => useOrganizationBalance("ann", balance.organizationId), { wrapper });
  await waitFor(/** Wait for initial REST balance. */ () => expect(hook.result.current.data?.balanceCents).toBe(1000));

  await invalidateOrganizationBalance(client, "ann", balance.organizationId);
  await waitFor(/** Wait for post-confirm invalidated balance. */ () => expect(hook.result.current.data?.balanceCents).toBe(3500));

  replica.balance = balance;
  hook.rerender();
  replica.balance = undefined;
  hook.rerender();
  await waitFor(/** Wait for 403 refusal to clear data and show detail. */ () => expect(hook.result.current.error?.message).toBe("only an owner of the organization can do that"));
  expect(hook.result.current.data).toBeUndefined();
  expect(fetchMock).toHaveBeenCalledTimes(3);
});

it("creates and confirms Stripe Checkout sessions and surfaces HTTP 503 cleanly", /** Verify Stripe Checkout POST contracts and 503 error detail. */ async () => {
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(new Response(JSON.stringify({ checkout_session_id: "cs_1", checkout_url: "https://checkout.stripe.test/cs_1" }), { status: 201 }))
    .mockResolvedValueOnce(new Response(JSON.stringify({ detail: "Stripe billing is not configured on this deployment" }), { status: 503 }))
    .mockResolvedValueOnce(new Response(JSON.stringify({ checkout_session_id: "cs_1", status: "completed" }), { status: 200 }));
  vi.stubGlobal("fetch", fetchMock);

  const created = await createStripeCheckout(balance.organizationId, 2500);
  expect(created).toEqual({ checkoutSessionId: "cs_1", checkoutUrl: "https://checkout.stripe.test/cs_1" });
  expect(fetchMock).toHaveBeenNthCalledWith(
    1,
    expect.stringContaining(`/organizations/${balance.organizationId}/billing/checkout`),
    expect.objectContaining({ method: "POST", body: JSON.stringify({ amount_usd_cents: 2500 }) }),
  );

  await expect(createStripeCheckout(balance.organizationId, 2500)).rejects.toMatchObject({
    name: "BillingRequestError",
    status: 503,
    message: "Stripe billing is not configured on this deployment",
  } satisfies Partial<BillingRequestError>);

  const confirmed = await confirmStripeCheckout(balance.organizationId, "cs_1");
  expect(confirmed).toEqual({ checkoutSessionId: "cs_1", status: "completed" });
  expect(fetchMock).toHaveBeenNthCalledWith(
    3,
    expect.stringContaining(`/organizations/${balance.organizationId}/billing/checkout/cs_1/confirm`),
    expect.objectContaining({ method: "POST" }),
  );
});
