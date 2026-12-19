import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { BillingOrganization } from "@/data/organizations-client";
import type { ChargeRun, ChargeRunRequest } from "@/data/charges-client";
import { Charges } from "./charges";

const nav = vi.hoisted(() => ({
  search: new URLSearchParams("section=charges"),
  replace: vi.fn(),
}));
vi.mock("next/navigation", () => ({
  useSearchParams: /** Provide controllable Settings query parameters. */ () => nav.search,
  usePathname: /** Return the Settings route path. */ () => "/settings",
  useRouter: /** Provide a spy for URL query cleanup. */ () => ({ replace: nav.replace }),
}));

const billing = vi.hoisted(() => ({
  balances: new Map<string, { organizationId: string; plan: string; balanceCents: number }>(),
  createStripeCheckout: vi.fn(),
  confirmStripeCheckout: vi.fn(),
  redirectToCheckout: vi.fn(),
  invalidateOrganizationBalance: vi.fn(),
}));
vi.mock("@/data/billing-client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/data/billing-client")>()),
  createStripeCheckout: billing.createStripeCheckout,
  confirmStripeCheckout: billing.confirmStripeCheckout,
  redirectToCheckout: billing.redirectToCheckout,
}));
vi.mock("@/data/billing-hooks", () => ({
  useOrganizationBalance: /** Return mocked balance state per organization id. */ (_viewer: string, organizationId?: string) => ({
    data: organizationId ? billing.balances.get(organizationId) : undefined,
    isLoading: false,
    error: null,
  }),
  invalidateOrganizationBalance: billing.invalidateOrganizationBalance,
}));

const data = vi.hoisted(() => ({ organizations: [] as BillingOrganization[], list: "loaded" as "loaded" | "pending" | "failed" }));
vi.mock("@/lib/identity", async (importOriginal) => ({ ...(await importOriginal<typeof import("@/lib/identity")>()), useIdentity: () => ({ identity: { userId: "me", email: "me@example.test" } }) }));
vi.mock("@/data/organizations-hooks", () => ({ useBillingOrganizations: () => ({ data: data.list === "pending" ? undefined : { organizations: data.organizations, invitations: [] }, error: data.list === "failed" ? new Error("organizations unavailable") : null }) }));
vi.mock("@/data/person-names-hooks", () => ({ usePersonNames: () => ({ data: new Map([["bob", { name: "Bob", role: "contributor" }]]), isSuccess: true }) }));

let queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
/** Wrap Charges in a fresh React Query provider per test. */
function renderCharges() {
  return render(<Charges />, {
    wrapper: /** Provide QueryClient context to Charges. */ ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    ),
  });
}

beforeEach(/** Reset query params, org fixtures, and billing spies before each test. */ () => {
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  nav.search = new URLSearchParams("section=charges");
  nav.replace.mockReset();
  nav.replace.mockImplementation(/** Reflect router.replace query stripping in mocked searchParams. */ (url: string) => {
    const query = url.includes("?") ? url.slice(url.indexOf("?") + 1) : "";
    nav.search = new URLSearchParams(query);
  });
  data.list = "loaded";
  billing.balances = new Map([
    ["personal", { organizationId: "personal", plan: "prepaid", balanceCents: 1250 }],
    ["org", { organizationId: "org", plan: "prepaid", balanceCents: -250 }],
  ]);
  billing.createStripeCheckout.mockReset();
  billing.confirmStripeCheckout.mockReset();
  billing.redirectToCheckout.mockReset();
  billing.invalidateOrganizationBalance.mockReset();
});

afterEach(/** Clear QueryClient after each test. */ () => {
  queryClient.clear();
});
const own = [
  { month: "2027-01", organizationId: "platform", userId: "me", feature: "harbor_run", chargeCents: 17, runs: 1, running: 1 },
  { month: "2027-01", organizationId: "org", userId: "me", feature: "harbor_run", chargeCents: 25, runs: 2, running: 0 },
  { month: "2026-12", organizationId: "org", userId: "me", feature: "future_feature", chargeCents: 900, runs: 1, running: 0 },
];
const other = { ...own[1], userId: "bob", chargeCents: 1000, runs: 1 };
const runs: ChargeRun[] = [
  { month: "2027-01", organizationId: "platform", userId: "me", feature: "harbor_run", subjectKind: "job", subjectId: "run-1", launchedAt: Date.UTC(2027, 0, 9), chargeCents: 17, state: "running" },
  { month: "2027-01", organizationId: "org", userId: "me", feature: "harbor_run", subjectKind: "job", subjectId: "run-2", launchedAt: Date.UTC(2027, 0, 8), chargeCents: 0, state: "charged" },
  { month: "2027-01", organizationId: "org", userId: "me", feature: "harbor_run", subjectKind: "job", subjectId: "run-3", launchedAt: Date.UTC(2027, 0, 7), chargeCents: 25, state: "charged" },
  { month: "2026-12", organizationId: "org", userId: "me", feature: "future_feature", subjectKind: "job", subjectId: "older-run", launchedAt: Date.UTC(2026, 11, 9), chargeCents: 900, state: "charged" },
  { month: "2027-01", organizationId: "org", userId: "bob", feature: "harbor_run", subjectKind: "job", subjectId: "bob-run", launchedAt: Date.UTC(2027, 0, 6), chargeCents: 1000, state: "charged" },
];
const inFlightMock = vi.hoisted(() => ({ refetch: vi.fn(), data: undefined as unknown }));
vi.mock("@/data/charges-hooks", () => ({
  useChargeTotals: (_viewer: string, organizationId?: string) => ({ data: organizationId ? [own[1], own[2], other] : own }),
  useChargeRuns: (_viewer: string, request: ChargeRunRequest) => {
    const matching = runs.filter((run) => run.month === request.month && (request.organizationId ? run.organizationId === request.organizationId : run.userId === "me") && (!request.userId || run.userId === request.userId) && (!request.feature || run.feature === request.feature));
    return { data: { total: matching.length, page: request.page, pageSize: 50, runs: matching } };
  },
  useInFlightCharges: (_viewer: string, _organizationId: string | undefined, _month: string, running: number) => ({
    data: running > 0 ? inFlightMock.data : undefined,
    isFetching: false,
    error: null,
    refetch: inFlightMock.refetch,
  }),
}));

it("shows the latest month's own charges across organizations with running and zero-cent rows", () => {
  data.organizations = [{ organizationId: "org", kind: "shared", role: "member", name: "Team" }];
  renderCharges();
  expect(screen.getByLabelText("Month")).toHaveValue("2027-01");
  expect(screen.getAllByText("$0.42")).toHaveLength(2); // monthly total and the single feature
  expect(screen.queryByLabelText("Scope")).toBeNull();
  expect(within(screen.getByRole("table", { name: "Kinds of work" })).getByText("Harbor run")).toBeInTheDocument();
  expect(screen.getByRole("option", { name: "Harbor run" })).toHaveValue("harbor_run");
  const runs = screen.getByRole("table", { name: "Runs" });
  expect(within(runs).getAllByText("Harbor run")).toHaveLength(3);
  expect(within(runs).getByText("Running")).toBeInTheDocument();
  expect(within(runs).getByText("$0.17")).toBeInTheDocument();
  expect(within(runs).getAllByText("$0.00")).toHaveLength(2); // running in-flight $0.00 and charged zero-cent run-2
  expect(within(runs).getAllByText("Charged")).toHaveLength(3); // header and two charged runs
  expect(screen.queryByText(/markup|cost per second/i)).toBeNull();
  fireEvent.change(screen.getByLabelText("Month"), { target: { value: "2026-12" } });
  expect(screen.getByText("older-run")).toBeInTheDocument();
  expect(within(screen.getByRole("table", { name: "Kinds of work" })).getByText("future_feature")).toBeInTheDocument();
  expect(screen.getByRole("option", { name: "future_feature" })).toHaveValue("future_feature");
  expect(within(screen.getByRole("table", { name: "Runs" })).getByText("future_feature")).toBeInTheDocument();
  expect(screen.queryByText("run-1")).toBeNull();
});

it("offers only shared organizations the account owns and withdraws their charges after demotion", () => {
  data.organizations = [{ organizationId: "org", kind: "shared", role: "owner", name: "Team" }, { organizationId: "other", kind: "shared", role: "member", name: "Other" }, { organizationId: "personal", kind: "personal", role: "owner", name: "Personal" }];
  const { rerender } = renderCharges();
  const scope = screen.getByLabelText("Scope");
  expect(within(scope).getAllByRole("option").map((option) => option.textContent)).toEqual(["My charges", "Team"]);
  fireEvent.change(scope, { target: { value: "org" } });
  expect(screen.getByRole("table", { name: "People" })).toHaveTextContent("Bob");
  expect(screen.getAllByText("$10.00").length).toBeGreaterThan(0);
  fireEvent.change(screen.getByLabelText("Person"), { target: { value: "bob" } });
  expect(screen.getByText("bob-run")).toBeInTheDocument();
  expect(screen.queryByText("run-2")).toBeNull();
  data.organizations = [{ ...data.organizations[0], role: "member" }];
  rerender(<Charges />);
  expect(screen.queryByText("$10.00")).toBeNull();
  expect(screen.queryByRole("table", { name: "People" })).toBeNull();
});

it("keeps the chosen organization while the organizations read is pending or failed, and restores it when the read returns", () => {
  data.organizations = [{ organizationId: "org", kind: "shared", role: "owner", name: "Team" }];
  const { rerender } = renderCharges();
  fireEvent.change(screen.getByLabelText("Scope"), { target: { value: "org" } });
  for (const list of ["pending", "failed"] as const) {
    data.list = list;
    rerender(<Charges />);
    expect(screen.queryByRole("table", { name: "People" })).toBeNull();
    data.list = "loaded";
    rerender(<Charges />);
    expect(screen.getByLabelText("Scope")).toHaveValue("org");
    expect(screen.getByRole("table", { name: "People" })).toBeInTheDocument();
  }
});

it("displays live in-flight cents and manual refresh when runs are active and hides them on idle months", () => {
  data.organizations = [{ organizationId: "org", kind: "shared", role: "member", name: "Team" }];
  inFlightMock.refetch.mockClear();
  inFlightMock.data = {
    asOf: "2027-01-09T00:05:00Z",
    totalInFlightCents: 35,
    byFeatureCents: { harbor_run: 35 },
    byPersonCents: {},
    byRun: [{ month: "2027-01", organizationId: "platform", userId: "me", feature: "harbor_run", subjectKind: "job", subjectId: "run-1", inFlightCents: 35 }],
  };
  renderCharges();
  expect(within(screen.getByRole("region", { name: "Monthly total" })).getByText("$0.35")).toBeInTheDocument();
  expect(within(screen.getByRole("table", { name: "Kinds of work" })).getByText("$0.35")).toBeInTheDocument();
  expect(within(screen.getByRole("table", { name: "Runs" })).getByText("$0.35")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  expect(inFlightMock.refetch).toHaveBeenCalledTimes(1);
  fireEvent.change(screen.getByLabelText("Month"), { target: { value: "2026-12" } });
  expect(screen.queryByRole("button", { name: "Refresh" })).toBeNull();
  expect(screen.queryByText("$0.35")).toBeNull();
  inFlightMock.data = undefined;
});

it("treats keys absent from a loaded in-flight snapshot as $0.00 instead of falling back to stale row inFlightCents", () => {
  data.organizations = [{ organizationId: "org", kind: "shared", role: "member", name: "Team" }];
  own[0] = { ...own[0], inFlightCents: 88 } as typeof own[0];
  runs[0] = { ...runs[0], inFlightCents: 88 };
  inFlightMock.data = {
    asOf: "2027-01-09T00:06:00Z",
    totalInFlightCents: 0,
    byFeatureCents: {},
    byPersonCents: {},
    byRun: [],
  };
  try {
    renderCharges();
    expect(screen.queryByText("$0.88")).not.toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Monthly total" })).getByText("$0.00")).toBeInTheDocument();
    expect(within(screen.getByRole("table", { name: "Kinds of work" })).getByText("$0.00")).toBeInTheDocument();
  } finally {
    delete (own[0] as { inFlightCents?: number }).inFlightCents;
    delete runs[0].inFlightCents;
    inFlightMock.data = undefined;
  }
});

it("shows personal balance under My charges, switches to shared balance, validates custom USD, and redirects to Checkout", /** Verify BalanceCard targeting, presets, validation, and Checkout redirect. */ async () => {
  data.organizations = [
    { organizationId: "personal", kind: "personal", role: "owner", name: "Personal" },
    { organizationId: "org", kind: "shared", role: "owner", name: "Team" },
  ];
  billing.createStripeCheckout.mockResolvedValueOnce({ checkoutSessionId: "cs_1", checkoutUrl: "https://checkout.stripe.test/cs_1" });
  renderCharges();

  const card = screen.getByRole("region", { name: "Balance and add credit" });
  expect(card).toHaveAttribute("data-docs-target", "settings-charges-balance");
  expect(card).toHaveAttribute("tabindex", "-1");
  expect(within(card).getByText("$12.50")).toBeInTheDocument();
  expect(within(card).getByText("Prepaid")).toBeInTheDocument();
  expect(within(card).getByText("Personal")).toBeInTheDocument();

  fireEvent.change(screen.getByLabelText("Scope"), { target: { value: "org" } });
  const sharedCard = screen.getByRole("region", { name: "Balance and add credit" });
  expect(within(sharedCard).getByText("-$2.50")).toBeInTheDocument();
  expect(within(sharedCard).getByText("Team")).toBeInTheDocument();

  const amount = within(sharedCard).getByLabelText("Amount (USD)");
  fireEvent.change(amount, { target: { value: "4" } });
  fireEvent.click(within(sharedCard).getByRole("button", { name: "Add credit" }));
  expect(within(sharedCard).getByRole("alert")).toHaveTextContent("Enter a whole dollar amount of at least $5.");
  expect(billing.createStripeCheckout).not.toHaveBeenCalled();

  fireEvent.click(within(sharedCard).getByRole("button", { name: "$100" }));
  expect(amount).toHaveValue("100");
  fireEvent.click(within(sharedCard).getByRole("button", { name: "Add credit" }));
  await waitFor(/** Wait for Checkout creation and redirect. */ () => {
    expect(billing.createStripeCheckout).toHaveBeenCalledWith("org", 10000);
    expect(billing.redirectToCheckout).toHaveBeenCalledWith("https://checkout.stripe.test/cs_1");
  });
  expect(within(sharedCard).getByRole("button", { name: "Opening Stripe…" })).toBeDisabled();
  fireEvent(window, Object.assign(new Event("pageshow"), { persisted: true }));
  expect(within(sharedCard).getByRole("button", { name: "Add credit" })).toBeEnabled();
});

it("shows the HTTP 503 error cleanly when Stripe Checkout is unconfigured", /** Verify 503 error presentation and form recovery. */ async () => {
  data.organizations = [{ organizationId: "personal", kind: "personal", role: "owner", name: "Personal" }];
  billing.createStripeCheckout.mockRejectedValueOnce(new Error("Stripe billing is not configured on this deployment"));
  renderCharges();

  const card = screen.getByRole("region", { name: "Balance and add credit" });
  fireEvent.change(within(card).getByLabelText("Amount (USD)"), { target: { value: "50" } });
  fireEvent.click(within(card).getByRole("button", { name: "Add credit" }));

  await waitFor(/** Wait for the 503 alert to render. */ () => {
    expect(within(card).getByRole("alert")).toHaveTextContent("Stripe billing is not configured on this deployment");
  });
  expect(within(card).getByLabelText("Amount (USD)")).toHaveValue("50");
  expect(within(card).getByRole("button", { name: "Add credit" })).toBeEnabled();
});

it("selects an owned shared org on Checkout success return, confirms strictly once, and strips query params", /** Verify return-URL ownership check, one-shot confirm, invalidation, and URL cleanup. */ async () => {
  data.organizations = [
    { organizationId: "personal", kind: "personal", role: "owner", name: "Personal" },
    { organizationId: "org", kind: "shared", role: "owner", name: "Team" },
  ];
  nav.search = new URLSearchParams("section=charges&org=org&checkout=success&session_id=cs_live_1");
  billing.confirmStripeCheckout.mockResolvedValueOnce({ checkoutSessionId: "cs_live_1", status: "completed" });

  const { rerender } = renderCharges();
  await waitFor(/** Wait for confirmation to complete and notice to show. */ () => {
    expect(screen.getByRole("status")).toHaveTextContent("Credit added.");
  });
  expect(screen.getByLabelText("Scope")).toHaveValue("org");
  expect(billing.confirmStripeCheckout).toHaveBeenCalledTimes(1);
  expect(billing.confirmStripeCheckout).toHaveBeenCalledWith("org", "cs_live_1");
  expect(billing.invalidateOrganizationBalance).toHaveBeenCalledWith(queryClient, "me", "org");
  expect(nav.replace).toHaveBeenCalledWith("/settings?section=charges", { scroll: false });

  nav.search = new URLSearchParams("section=charges&org=org&checkout=success&session_id=cs_live_1");
  rerender(<Charges />);
  expect(billing.confirmStripeCheckout).toHaveBeenCalledTimes(1);
});

it("refreshes the balance when a completed confirmation lands after Charges unmounted", /** A remounted card must not keep the pre-credit REST balance. */ async () => {
  data.organizations = [
    { organizationId: "personal", kind: "personal", role: "owner", name: "Personal" },
    { organizationId: "org", kind: "shared", role: "owner", name: "Team" },
  ];
  nav.search = new URLSearchParams("section=charges&org=org&checkout=success&session_id=cs_late");
  let finish: (result: { checkoutSessionId: string; status: string }) => void = /** Placeholder until the promise below hands over its resolver. */ () => {};
  billing.confirmStripeCheckout.mockReturnValueOnce(new Promise(/** Keep the resolver so the test settles the confirmation after unmount. */ (resolve) => { finish = resolve; }));

  const { unmount } = renderCharges();
  await waitFor(/** Wait for the one-shot confirmation to start. */ () => {
    expect(billing.confirmStripeCheckout).toHaveBeenCalledWith("org", "cs_late");
  });
  unmount();
  finish({ checkoutSessionId: "cs_late", status: "completed" });
  await waitFor(/** Wait for the late result to refresh the balance. */ () => {
    expect(billing.invalidateOrganizationBalance).toHaveBeenCalledWith(queryClient, "me", "org");
  });
});

it("refuses to confirm a Checkout return for an unowned organization and still strips query params", /** Enforce return-URL org ownership validation before confirm. */ async () => {
  data.organizations = [
    { organizationId: "personal", kind: "personal", role: "owner", name: "Personal" },
    { organizationId: "other", kind: "shared", role: "member", name: "Other" },
  ];
  nav.search = new URLSearchParams("section=charges&org=other&checkout=success&session_id=cs_unowned");
  renderCharges();

  await waitFor(/** Wait for query parameters to be cleaned up. */ () => {
    expect(nav.replace).toHaveBeenCalledWith("/settings?section=charges", { scroll: false });
  });
  expect(billing.confirmStripeCheckout).not.toHaveBeenCalled();
});

it("shows a cancelled notice and strips query params when Checkout returns cancelled", /** Verify cancelled return-URL handling without calling confirm. */ async () => {
  data.organizations = [{ organizationId: "personal", kind: "personal", role: "owner", name: "Personal" }];
  nav.search = new URLSearchParams("section=charges&org=personal&checkout=cancelled");
  renderCharges();

  await waitFor(/** Wait for cancelled notice and query cleanup. */ () => {
    expect(screen.getByRole("status")).toHaveTextContent("Checkout cancelled.");
    expect(nav.replace).toHaveBeenCalledWith("/settings?section=charges", { scroll: false });
  });
  expect(billing.confirmStripeCheckout).not.toHaveBeenCalled();
});

it("shows distinct notices for open, expired, and failed Checkout confirmations", /** Verify non-completed return confirmation outcomes without polling. */ async () => {
  data.organizations = [{ organizationId: "personal", kind: "personal", role: "owner", name: "Personal" }];

  nav.search = new URLSearchParams("section=charges&org=personal&checkout=success&session_id=cs_open");
  billing.confirmStripeCheckout.mockResolvedValueOnce({ checkoutSessionId: "cs_open", status: "open" });
  const openView = renderCharges();
  await waitFor(/** Wait for processing status notice. */ () => {
    expect(screen.getByRole("status")).toHaveTextContent("Payment is still processing.");
  });
  openView.unmount();

  nav.search = new URLSearchParams("section=charges&org=personal&checkout=success&session_id=cs_expired");
  billing.confirmStripeCheckout.mockResolvedValueOnce({ checkoutSessionId: "cs_expired", status: "expired" });
  const expiredView = renderCharges();
  await waitFor(/** Wait for expired status notice. */ () => {
    expect(screen.getByRole("status")).toHaveTextContent("Checkout session expired.");
  });
  expiredView.unmount();

  nav.search = new URLSearchParams("section=charges&org=personal&checkout=success&session_id=cs_err");
  billing.confirmStripeCheckout.mockRejectedValueOnce(new Error("Stripe Checkout is unavailable"));
  renderCharges();
  await waitFor(/** Wait for error alert notice. */ () => {
    expect(screen.getByRole("alert")).toHaveTextContent("Stripe Checkout is unavailable");
  });
});
