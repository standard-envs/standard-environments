import { fireEvent, render, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { BillingOrganization } from "@/data/organizations-client";
import type { ChargeRun, ChargeRunRequest } from "@/data/charges-client";
import { Charges } from "./charges";

const data = vi.hoisted(() => ({ organizations: [] as BillingOrganization[], list: "loaded" as "loaded" | "pending" | "failed" }));
vi.mock("@/lib/identity", async (importOriginal) => ({ ...(await importOriginal<typeof import("@/lib/identity")>()), useIdentity: () => ({ identity: { userId: "me", email: "me@example.test" } }) }));
vi.mock("@/data/organizations-hooks", () => ({ useBillingOrganizations: () => ({ data: data.list === "pending" ? undefined : { organizations: data.organizations, invitations: [] }, error: data.list === "failed" ? new Error("organizations unavailable") : null }) }));
vi.mock("@/data/person-names-hooks", () => ({ usePersonNames: () => ({ data: new Map([["bob", { name: "Bob", role: "contributor" }]]), isSuccess: true }) }));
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
  render(<Charges />);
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
  const { rerender } = render(<Charges />);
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
  const { rerender } = render(<Charges />);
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
  render(<Charges />);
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
    render(<Charges />);
    expect(screen.queryByText("$0.88")).not.toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Monthly total" })).getByText("$0.00")).toBeInTheDocument();
    expect(within(screen.getByRole("table", { name: "Kinds of work" })).getByText("$0.00")).toBeInTheDocument();
  } finally {
    delete (own[0] as { inFlightCents?: number }).inFlightCents;
    delete runs[0].inFlightCents;
    inFlightMock.data = undefined;
  }
});
