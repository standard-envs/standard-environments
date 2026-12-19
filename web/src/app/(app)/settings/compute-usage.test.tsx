import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { computeUsageKeys } from "@/data/compute-usage-hooks";
import { apiUrl } from "@/data/test-support";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { openWithRetainedFailure } from "@/test/retained-failure";

const url = { search: new URLSearchParams("section=compute-usage") };
const replace = vi.fn((href: string) => {
  url.search = new URLSearchParams(href.split("?")[1] ?? "");
});
vi.mock("next/navigation", () => ({
  useSearchParams: () => url.search,
  useRouter: () => ({ replace }),
  usePathname: () => "/settings",
}));

import { ComputeUsage } from "./compute-usage";

/** A minimal fetch Response carrying *payload* as JSON. */
function response(payload: unknown, status = 200): Response {
  return { ok: status >= 200 && status < 300, status, json: async () => payload } as Response;
}

const MARKUP = { markup_id: "m-1", multiplier: "2.0", effective_from: "2026-08-01" };
/** A totals row whose prices at the markup are double each number. */
const totals = (estimate: number, billed: number, allocated: number, extra = {}) => ({
  attempts: 2,
  estimate_cents: estimate,
  billed_cents: billed,
  allocated_cents: allocated,
  estimate_at_markup_cents: estimate * 2,
  billed_at_markup_cents: billed * 2,
  allocated_at_markup_cents: allocated * 2,
  running: 0,
  unpriced: 0,
  pending_export: 0,
  unmatched: 0,
  gpu_billed_cents: 0,
  gpu_allocated_cents: 0,
  ...extra,
});
const LINES = {
  month: "2026-09",
  user_micros: 1_000_000,
  platform_micros: 2_000_000,
  always_on_micros: 3_500_000,
  unattributed_micros: 400_000,
  credits_micros: -150_000,
  carried_in_micros: 0,
  carried_in_months: [],
  rounding_residual_micros: -1,
  latest_usage_date: "2026-09-30",
  always_on_by_service: { "Cloud SQL": 3_000_000, "Compute Engine": 500_000 },
};
const CLOSE = {
  invoice_month: "2026-08",
  closed_by: "dev-admin",
  closed_at: "2026-09-05T10:00:00Z",
  invoice_micros: 4_000_000,
  invoice_credits_micros: 0,
  difference_micros: 0,
  difference_credits_micros: 0,
  carried_in_micros: 0,
  carried_in_months: [],
  rounding_residual_micros: 0,
  latest_usage_date: "2026-08-31",
};
/** One month's books response, closed when *close* is given. */
const month = (name: string, close: unknown = null) => ({
  lines: { ...LINES, month: name },
  totals: totals(500, 480, 510),
  gap: { estimate_micros: 1_500_000, billed_micros: 1_300_000, allocated_micros: 1_600_000 },
  markup: MARKUP,
  close,
});
/** One usage number in its wire shape. */
const number = (cents: number | null, state = "value") => ({
  cents,
  at_markup_cents: cents === null ? null : cents * 2,
  state,
});
/** One attempt row in its wire shape, with *overrides* applied. */
const attempt = (key: string, overrides = {}) => ({
  attempt_id: key,
  attempt_key: key,
  feature: "harbor_run",
  lane: "gcpbatch",
  phase: "agent",
  machine_type: "n2-standard-4",
  source: "live",
  started_at: "2026-09-14T17:00:00Z",
  running_at: "2026-09-14T17:00:00Z",
  ended_at: "2026-09-14T17:30:00Z",
  outcome: "completed",
  reason: null,
  payer: "user",
  payer_rule_version: "2026-10-18.1",
  approximations: [],
  estimate: number(40),
  billed: number(42),
  allocated: number(45),
  parts: [],
  ...overrides,
});

/** One mocked route: its answer, which may be a promise a test holds back. */
type Route = (init?: RequestInit, path?: string) => Response | Promise<Response>;

/** Names as `/identity/names` returns them; an id missing here is no account. */
const NAMES = [
  { user_id: "user_amy", name: "Amy", role: "contributor" },
  { user_id: "user_ben", name: "Ben", role: "contributor" },
  { user_id: "dev-admin", name: "David", role: "admin" },
];

/** Stub fetch with *routes* keyed by method and path; names come from NAMES. */
function serve(routes: Record<string, Route>) {
  const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
    if (input.startsWith(apiUrl("/identity/names"))) return response(NAMES);
    const path = input.slice(apiUrl("/admin/compute-usage").length);
    const key = `${init?.method ?? "GET"} ${path}`;
    const route = routes[key] ?? routes[key.split("?")[0]];
    if (!route) throw new Error(`unexpected ${key}`);
    return route(init, path);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

/** The routes every test starts from, with *overrides* replacing any of them. */
const base = (overrides: Record<string, Route> = {}): Record<string, Route> => ({
  "GET /months": () =>
    response({
      months: [
        { month: "2026-09", closed: false, ended: true, latest_usage_date: "2026-09-30" },
        { month: "2026-08", closed: true, ended: true, latest_usage_date: "2026-08-31" },
      ],
      markup: MARKUP,
    }),
  "GET /months/2026-09": () => response(month("2026-09")),
  "GET /months/2026-08": () => response(month("2026-08", CLOSE)),
  "GET /months/2026-09/users": () =>
    response([
      { ...totals(400, 380, 410, { unpriced: 1 }), user_id: "user_amy" },
      { ...totals(100, 100, 100), user_id: "user_ben" },
    ]),
  "GET /months/2026-08/users": () => response([]),
  "GET /months/2026-09/organizations": () => response([]),
  "GET /months/2026-08/organizations": () => response([]),
  "GET /months/2026-09/accuracy": () =>
    response([
      { lane: "cloudrun", billed_per_run: false, billed_attempts: 0, estimate_for_billed_cents: 0, billed_cents: 0, allocated_attempts: 3, estimate_for_allocated_cents: 9, allocated_cents: 11 },
      { lane: "gcpbatch", billed_per_run: true, billed_attempts: 2, estimate_for_billed_cents: 40, billed_cents: 42, allocated_attempts: 2, estimate_for_allocated_cents: 40, allocated_cents: 45 },
    ]),
  "GET /months/2026-08/accuracy": () => response([]),
  "GET /months/2026-09/cloud-run-days": () =>
    response([
      { day: "2026-09-14", pool_micros: 50_000, executions: 2, unpriced: 1, estimate_cents: 3 },
      { day: "2026-09-15", pool_micros: 90_000, executions: 0, unpriced: 0, estimate_cents: 0 },
    ]),
  "GET /months/2026-08/cloud-run-days": () => response([]),
  ...overrides,
});

/** The page under a fresh query client, ready to render. */
function open() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return { ui: <QueryClientProvider client={client}><ComputeUsage /></QueryClientProvider>, client };
}

/** Render the page under a fresh query client. */
function mount() {
  return render(open().ui);
}

beforeEach(() => {
  url.search = new URLSearchParams("section=compute-usage");
  replace.mockClear();
});
afterEach(() => vi.unstubAllGlobals());

describe("ComputeUsage", () => {
  it("lists each user with three numbers beside their price at the markup", async () => {
    serve(base());
    mount();

    const amy = (await screen.findByRole("button", { name: /^Amy/ })).closest("tr")!;
    expect(within(amy).getByText("$4.00")).toBeInTheDocument();
    expect(within(amy).getByText(/\$8\.00/)).toBeInTheDocument();
    expect(within(amy).getByText("1 unpriced")).toBeInTheDocument();
    expect(screen.getByText("Markup 2.0× (from 2026-08-01)")).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "2026-09 · Open" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "2026-08 · Closed" })).toBeInTheDocument();
  });

  it("times the page when the selected month's books arrive, not when the month list does", async () => {
    visitFresh("/settings?section=compute-usage");
    let finish!: () => void;
    serve({ ...base(), "GET /months/2026-09": () => new Promise<Response>((resolve) => { finish = () => resolve(response(month("2026-09"))); }) });
    mount();
    await screen.findByRole("option", { name: "2026-09 · Open" });
    expect(loads()).toEqual([]);
    await act(async () => { finish(); });
    await waitFor(() => expect(loads()).toHaveLength(1));
  });

  /** A ?month= the list does not hold shows the first listed month's books, and the picker matches them. */
  it("shows the first listed month when the URL month is not listed", async () => {
    const query = "section=compute-usage&month=2025-12";
    visitFresh(`/settings?${query}`);
    url.search = new URLSearchParams(query);
    serve(base());
    mount();

    expect(await screen.findByText("Lines for 2026-09")).toBeInTheDocument();
    expect(screen.getByLabelText("Month")).toHaveValue("2026-09");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(url.search.get("month")).toBe("2025-12");
  });

  /** The URL month stays selected while the month list is still loading, then falls back once it arrives unlisted. */
  it("keeps the URL month while the month list loads, then falls back when it is unlisted", async () => {
    const query = "section=compute-usage&month=2025-12";
    visitFresh(`/settings?${query}`);
    url.search = new URLSearchParams(query);
    let finish!: () => void;
    const fetchMock = serve({
      ...base(),
      "GET /months": () => new Promise<Response>((resolve) => { finish = () => resolve(response({ months: [{ month: "2026-09", closed: false, ended: true, latest_usage_date: "2026-09-30" }], markup: MARKUP })); }),
    });
    mount();

    await waitFor(() => expect(fetchMock.mock.calls.map((call) => String(call[0]))).toEqual(
      expect.arrayContaining([expect.stringContaining("/months/2025-12")]),
    ));
    expect(screen.queryByText("Lines for 2026-09")).toBeNull();
    await act(async () => { finish(); });
    expect(await screen.findByText("Lines for 2026-09")).toBeInTheDocument();
    expect(screen.getByLabelText("Month")).toHaveValue("2026-09");
  });

  it("times an empty month list at once", async () => {
    visitFresh("/settings?section=compute-usage");
    serve({ ...base(), "GET /months": () => response({ months: [], markup: MARKUP }) });
    mount();
    expect(await screen.findByText("No compute is recorded yet.")).toBeInTheDocument();
    await waitFor(() => expect(loads()).toHaveLength(1));
  });

  /** Empty ?month= and ?feature= query parameters read as absent, showing the first month's books and marking page_load. */
  it("treats an empty ?month= in the URL as absent, showing the first month's books and logging page_load", async () => {
    const query = "section=compute-usage&month=&user=user_amy&feature=";
    visitFresh(`/settings?${query}`);
    url.search = new URLSearchParams(query);
    serve(
      base({
        "GET /months/2026-09/users/user_amy/features": () => response([]),
        "GET /months/2026-09/users/user_amy/attempts": () =>
          response({ attempts: [attempt("ge-a-agent")], page: 1, page_size: 50, total: 1, sort: "started" }),
      }),
    );
    const { ui, client } = open();
    render(ui);

    expect(await screen.findByText("Lines for 2026-09")).toBeInTheDocument();
    expect(screen.getByLabelText("Month")).toHaveValue("2026-09");
    expect(await screen.findByText("ge-a-agent")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "All features" })).toBeNull();
    expect(
      client.getQueryData([
        ...computeUsageKeys.month("2026-09"),
        "user",
        "user_amy",
        "attempts",
        { month: "2026-09", userId: "user_amy", feature: null, sort: "started", page: 1 },
      ]),
    ).toBeDefined();
    await waitFor(() => expect(loads()).toHaveLength(1));
  });

  it("counts a person's unmatched bills beside the sum, so a $0.00 is never read as known", async () => {
    serve({
      ...base(),
      "GET /months/2026-09/users": () =>
        response([{ ...totals(400, 0, 410, { unmatched: 2 }), user_id: "user_amy" }]),
    });
    mount();

    const amy = (await screen.findByRole("button", { name: /^Amy/ })).closest("tr")!;
    expect(within(amy).getByText("2 unmatched")).toBeInTheDocument();
  });

  it("names the admin as a person with their role, and platform jobs as the platform", async () => {
    serve(
      base({
        "GET /months/2026-09/users": () =>
          response([
            { ...totals(900, 880, 910), user_id: "dev-admin" },
            { ...totals(50, 50, 50), user_id: "platform" },
          ]),
      }),
    );
    mount();

    const admin = (await screen.findByRole("button", { name: /^David/ })).closest("tr")!;
    expect(within(admin).getByText("admin")).toBeInTheDocument();
    expect(screen.queryByText("dev-admin")).toBeNull();
    const platform = screen.getByRole("button", { name: /^Platform/ }).closest("tr")!;
    expect(within(platform).getByText("no person")).toBeInTheDocument();
  });

  it("shows a dash, never Unnamed, for a person when the names lookup fails", async () => {
    const fetchMock = serve(base());
    vi.stubGlobal("fetch", vi.fn(async (input: string, init?: RequestInit) =>
      input.startsWith(apiUrl("/identity/names")) ? new Response(null, { status: 500 }) : fetchMock(input, init)));
    mount();
    expect(await screen.findAllByRole("button", { name: /^—/ })).toHaveLength(2);

    await expect(screen.findAllByText("Unnamed", {}, { timeout: 300 })).rejects.toThrow();
  });

  it("shows platform, always-on by service, unattributed and the gap", async () => {
    serve(base());
    mount();

    const lines = await screen.findByRole("region", { name: "Lines" });
    expect(within(lines).getByText("$2.00")).toBeInTheDocument();
    const services = within(lines).getByRole("list", { name: "Always-on by service" });
    expect(within(services).getByText("Cloud SQL")).toBeInTheDocument();
    expect(within(lines).getByText("$0.40")).toBeInTheDocument();
    expect(within(lines).getByText("-$0.000001")).toBeInTheDocument();
    expect(within(lines).getByText("$1.50")).toBeInTheDocument();
  });

  it("sets estimate against billed and allocated per lane, Cloud Run never billed per run", async () => {
    serve(base());
    mount();

    const accuracy = await screen.findByRole("table", { name: "Accuracy" });
    const cloudRun = (await within(accuracy).findByText("cloudrun")).closest("tr")!;
    expect(within(cloudRun).getByText("not billed per run")).toBeInTheDocument();
    expect(within(cloudRun).getByText("$0.09 vs $0.11 (3)")).toBeInTheDocument();
    const batch = within(accuracy).getByText("gcpbatch").closest("tr")!;
    expect(within(batch).getByText("$0.40 vs $0.42 (2)")).toBeInTheDocument();
  });

  it("shows a Batch lane still waiting on its bill as pending, never as not billed per run", async () => {
    serve({
      ...base(),
      "GET /months/2026-09/accuracy": () =>
        response([
          { lane: "gcpbatch", billed_per_run: true, billed_attempts: 0, estimate_for_billed_cents: 0, billed_cents: 0, allocated_attempts: 0, estimate_for_allocated_cents: 0, allocated_cents: 0 },
        ]),
    });
    mount();

    const accuracy = await screen.findByRole("table", { name: "Accuracy" });
    const batch = (await within(accuracy).findByText("gcpbatch")).closest("tr")!;
    expect(within(batch).queryByText("not billed per run")).toBeNull();
    expect(within(batch).getAllByText("pending export")).toHaveLength(2);
  });

  it("sets each day's Cloud Run jobs pool beside its metered estimates", async () => {
    serve(base());
    mount();

    const days = await screen.findByRole("table", { name: "Cloud Run by day" });
    const metered = (await within(days).findByText("2026-09-14")).closest("tr")!;
    expect(within(metered).getByText("$0.05")).toBeInTheDocument();
    expect(within(metered).getByText("$0.03 (2, 1 unpriced)")).toBeInTheDocument();
    const unmetered = within(days).getByText("2026-09-15").closest("tr")!;
    expect(within(unmetered).getByText("$0.09")).toBeInTheDocument();
    expect(within(unmetered).getByText("no metered execution")).toBeInTheDocument();
  });

  it("shows an attempt's GPU dollars as GPU, and a person's GPU share", async () => {
    url.search = new URLSearchParams("section=compute-usage&month=2026-09&user=user_amy");
    serve(
      base({
        "GET /months/2026-09/users": () =>
          response([{ ...totals(400, 90, 80, { gpu_billed_cents: 60, gpu_allocated_cents: 55 }), user_id: "user_amy" }]),
        "GET /months/2026-09/users/user_amy/features": () =>
          response([{ ...totals(400, 90, 80), feature: "harbor_run" }]),
        "GET /months/2026-09/users/user_amy/attempts": () =>
          response({
            attempts: [
              attempt("ge-g-agent", {
                billed: number(90),
                allocated: number(80),
                parts: [
                  { part: "cpu", billed_cents: 30, allocated_cents: 25 },
                  { part: "gpu:Nvidia L4 GPU", billed_cents: 60, allocated_cents: 55 },
                ],
              }),
            ],
            page: 1,
            page_size: 50,
            total: 1,
            sort: "started",
          }),
      }),
    );
    mount();

    const attempts = await screen.findByRole("table", { name: "Attempts" });
    const row = (await within(attempts).findByText("ge-g-agent")).closest("tr")!;
    expect(within(row).getByText("GPU · Nvidia L4 $0.60 · CPU $0.30")).toBeInTheDocument();
    expect(within(row).getByText("GPU · Nvidia L4 $0.55 · CPU $0.25")).toBeInTheDocument();
    const people = await screen.findByRole("table", { name: "Users" });
    const amy = (await within(people).findByRole("button", { name: /^Amy/ })).closest("tr")!;
    expect(within(amy).getByText("GPU $0.60")).toBeInTheDocument();
    expect(within(amy).getByText("GPU $0.55")).toBeInTheDocument();
  });

  it("drills from a user to features to attempts, keeping the month and user in the URL", async () => {
    serve(
      base({
        "GET /months/2026-09/users/user_amy/features": () =>
          response([{ ...totals(400, 380, 410), feature: "harbor_run" }]),
        "GET /months/2026-09/users/user_amy/attempts": () =>
          response({ attempts: [attempt("ge-a-agent")], page: 1, page_size: 50, total: 1, sort: "started" }),
      }),
    );
    const view = mount();

    await userEvent.click(await screen.findByRole("button", { name: /^Amy/ }));
    expect(url.search.get("user")).toBe("user_amy");
    view.rerender(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <ComputeUsage />
      </QueryClientProvider>,
    );

    const features = await screen.findByRole("table", { name: "Features" });
    expect(await within(features).findByRole("button", { name: "Harbor run" })).toBeInTheDocument();
    const attempts = await screen.findByRole("table", { name: "Attempts" });
    const row = (await within(attempts).findByText("ge-a-agent")).closest("tr")!;
    expect(within(row).getByText(/completed · user pays/)).toBeInTheDocument();
    expect(within(row).getByText("rule 2026-10-18.1")).toBeInTheDocument();
  });

  const ORGANIZATIONS: Record<string, Route> = {
    "GET /months/2026-09/organizations": () =>
      response([
        { ...totals(300, 280, 310), organization_id: "org-lab", name: "Lab", kind: "shared", created_by: "dev-admin" },
        { ...totals(150, 150, 150), organization_id: "org-ben", name: "Personal", kind: "personal", created_by: "user_ben" },
        { ...totals(50, 50, 50), organization_id: "platform", name: null, kind: null, created_by: null },
      ]),
    "GET /months/2026-09/users?organization_id=org-lab": () => response([{ ...totals(300, 280, 310), user_id: "user_amy" }]),
  };

  it("lists each organization, a personal one by its person and attempts with none as Platform", async () => {
    serve(base(ORGANIZATIONS));
    mount();

    const table = await screen.findByRole("table", { name: "Organizations" });
    const lab = (await within(table).findByRole("button", { name: /^Lab/ })).closest("tr")!;
    expect(within(lab).getByText("$3.00")).toBeInTheDocument();
    expect(within(lab).getByText("shared")).toBeInTheDocument();
    expect(await within(table).findByRole("button", { name: /^Ben/ })).toBeInTheDocument();
    expect(within(table).getByRole("button", { name: /^Platform/ })).toBeInTheDocument();
    expect(within(table).queryByText("Personal")).toBeNull();
    const people = screen.getByRole("table", { name: "Users" });
    expect(await within(people).findByRole("button", { name: /^Ben/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "All organizations" })).toBeNull();
  });

  it("picks an organization in the URL, dropping the person picked under another", async () => {
    url.search = new URLSearchParams("section=compute-usage&month=2026-09&user=user_ben&feature=harbor_run&page=2");
    serve(
      base({
        ...ORGANIZATIONS,
        "GET /months/2026-09/users/user_ben/features": () => response([]),
        "GET /months/2026-09/users/user_ben/attempts": () => response({ attempts: [], page: 2, page_size: 50, total: 0, sort: "started" }),
      }),
    );
    mount();
    expect(await screen.findByText("Harbor run")).toBeInTheDocument();

    await userEvent.click(await screen.findByRole("button", { name: /^Lab/ }));
    expect(url.search.toString()).toBe("section=compute-usage&month=2026-09&organization=org-lab");
  });

  it("narrows people, features and attempts to the picked organization, until it is cleared", async () => {
    url.search = new URLSearchParams("section=compute-usage&month=2026-09&organization=org-lab&user=user_amy");
    const asked: (string | undefined)[] = [];
    serve(
      base({
        ...ORGANIZATIONS,
        "GET /months/2026-09/users/user_amy/features": (_init, path) => {
          asked.push(path);
          return response([{ ...totals(300, 280, 310), feature: "harbor_run" }]);
        },
        "GET /months/2026-09/users/user_amy/attempts": (_init, path) => {
          asked.push(path);
          return response({ attempts: [attempt("ge-lab-agent")], page: 1, page_size: 50, total: 1, sort: "started" });
        },
      }),
    );
    mount();

    expect(await screen.findByText("ge-lab-agent")).toBeInTheDocument();
    const people = screen.getByRole("table", { name: "Users" });
    const amy = (await within(people).findByRole("button", { name: /^Amy/ })).closest("tr")!;
    expect(within(amy).getByText("$3.00")).toBeInTheDocument();
    expect(within(people).queryByRole("button", { name: /^Ben/ })).toBeNull();
    expect(asked.map((path) => new URLSearchParams(path?.split("?")[1]).get("organization_id"))).toEqual(["org-lab", "org-lab"]);

    await userEvent.click(screen.getByRole("button", { name: "All organizations" }));
    expect(url.search.toString()).toBe("section=compute-usage&month=2026-09");
  });

  it("colors each name that narrows the page as an action", async () => {
    url.search = new URLSearchParams("section=compute-usage&month=2026-09&organization=org-lab&user=user_amy");
    serve(
      base({
        ...ORGANIZATIONS,
        "GET /months/2026-09/users/user_amy/features": () => response([{ ...totals(300, 280, 310), feature: "harbor_run" }]),
        "GET /months/2026-09/users/user_amy/attempts": () => response({ attempts: [], page: 1, page_size: 50, total: 0, sort: "started" }),
      }),
    );
    mount();

    for (const name of [/^Lab/, /^Amy/, "Harbor run"]) {
      expect(await screen.findByRole("button", { name })).toHaveClass("text-accent");
    }
  });

  it("pages a long user-month newest first", async () => {
    url.search = new URLSearchParams("section=compute-usage&month=2026-09&user=user_amy");
    const pages: string[] = [];
    serve(
      base({
        "GET /months/2026-09/users/user_amy/features": () => response([]),
        "GET /months/2026-09/users/user_amy/attempts": (_init, path) => {
          pages.push(new URLSearchParams(path?.split("?")[1]).get("page") ?? "");
          return response({ attempts: [], page: 1, page_size: 50, total: 51, sort: "started" });
        },
      }),
    );
    mount();

    await screen.findByText("51 attempts · page 1 of 2");
    await userEvent.click(screen.getByRole("button", { name: "Older" }));
    expect(url.search.get("page")).toBe("2");
    expect(pages[0]).toBe("1");
  });

  it("names every number with no value; none reads as $0.00", async () => {
    url.search = new URLSearchParams("section=compute-usage&month=2026-09&user=user_amy");
    serve(
      base({
        "GET /months/2026-09/users/user_amy/features": () => response([]),
        "GET /months/2026-09/users/user_amy/attempts": () =>
          response({
            attempts: [
              attempt("ge-u-agent", { estimate: number(null, "unpriced") }),
              attempt("ge-c-agent", { lane: "cloudrun", billed: number(null, "not_billed_per_run") }),
              attempt("ge-l-agent", { billed: number(null, "pending_export"), allocated: number(null, "pending_export") }),
              attempt("ge-o-agent", { outcome: "running", estimate: number(null, "running"), billed: number(null, "running"), allocated: number(null, "running") }),
            ],
            page: 1,
            page_size: 50,
            total: 4,
            sort: "started",
          }),
      }),
    );
    mount();

    const attempts = await screen.findByRole("table", { name: "Attempts" });
    const state = (key: string, label: string) =>
      within((within(attempts).getByText(key)).closest("tr")!).getAllByText(label);
    await within(attempts).findByText("ge-u-agent");
    expect(state("ge-u-agent", "unpriced")).toHaveLength(1);
    expect(state("ge-c-agent", "not billed per run")).toHaveLength(1);
    expect(state("ge-l-agent", "pending export")).toHaveLength(2);
    expect(state("ge-o-agent", "running")).toHaveLength(3);
    expect(within(attempts).queryByText("$0.00")).toBeNull();
  });

  it("asks before closing an open month and shows a closed one's differences read-only", async () => {
    const fetchMock = serve(
      base({ "POST /months/2026-09/close": () => response({ ...CLOSE, invoice_month: "2026-09" }, 201) }),
    );
    mount();

    await userEvent.click(await screen.findByRole("button", { name: "Close month" }));
    const confirm = screen.getByRole("group", { name: "Confirm close" });
    expect(within(confirm).getByText(/locks 2026-09 for good/)).toBeInTheDocument();
    expect(within(confirm).getByText(/newest usage day billed so far is 2026-09-30/)).toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
    await userEvent.click(within(confirm).getByRole("button", { name: "Close 2026-09 permanently" }));
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(true);
  });

  it("keeps Cancel off while a close is in flight, since the server may still close", async () => {
    serve(base({ "POST /months/2026-09/close": () => new Promise<Response>(() => {}) }));
    mount();

    await userEvent.click(await screen.findByRole("button", { name: "Close month" }));
    const confirm = screen.getByRole("group", { name: "Confirm close" });
    await userEvent.click(within(confirm).getByRole("button", { name: "Close 2026-09 permanently" }));
    expect(within(confirm).getByRole("button", { name: "Cancel" })).toBeDisabled();
  });

  // Review finding (#3311, test callbacks need docstrings) does not hold: a test's name describes its case, as in most of the repo's tests.
  it("shows a failed close and lets the admin retry or cancel", async () => {
    /** Whether the next close POST fails. */
    let fails = true;
    const fetchMock = serve(
      base({
        "POST /months/2026-09/close": () =>
          fails ? response({ detail: "Server error" }, 500) : response({ ...CLOSE, invoice_month: "2026-09" }, 201),
      }),
    );
    mount();

    await userEvent.click(await screen.findByRole("button", { name: "Close month" }));
    const confirm = screen.getByRole("group", { name: "Confirm close" });
    await userEvent.click(within(confirm).getByRole("button", { name: "Close 2026-09 permanently" }));
    expect(await within(confirm).findByRole("alert")).toHaveTextContent("Server error");
    expect(within(confirm).getByRole("button", { name: "Cancel" })).toBeEnabled();
    fails = false;
    await userEvent.click(within(confirm).getByRole("button", { name: "Close 2026-09 permanently" }));
    await waitFor(() => expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(2));
  });

  it("keeps a succeeded close done after the page is left for longer than idle work is cached", async () => {
    const fetchMock = serve(
      base({ "POST /months/2026-09/close": () => response({ ...CLOSE, invoice_month: "2026-09" }, 201) }),
    );
    const { ui } = open();
    const view = render(ui);
    await userEvent.click(await screen.findByRole("button", { name: "Close month" }));
    await userEvent.click(
      within(screen.getByRole("group", { name: "Confirm close" })).getByRole("button", { name: "Close 2026-09 permanently" }),
    );
    await waitFor(() => expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1));

    // TanStack Query drops idle work after 5 minutes by default; the stored month may take longer.
    vi.useFakeTimers();
    view.unmount();
    vi.advanceTimersByTime(5 * 60 * 1000 + 1);
    vi.useRealTimers();
    render(ui);
    expect(await screen.findByRole("button", { name: "Close month" })).toBeDisabled();
  });

  it("keeps a succeeded close done while the books still read the month open, so it is not sent twice", async () => {
    const fetchMock = serve(
      base({ "POST /months/2026-09/close": () => response({ ...CLOSE, invoice_month: "2026-09" }, 201) }),
    );
    mount();

    await userEvent.click(await screen.findByRole("button", { name: "Close month" }));
    const confirm = screen.getByRole("group", { name: "Confirm close" });
    await userEvent.click(within(confirm).getByRole("button", { name: "Close 2026-09 permanently" }));
    await waitFor(() => expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1));
    // The refetched books still read 2026-09 open, as a stored month does until its rebuild lands.
    await waitFor(() => expect(within(confirm).getByRole("button", { name: "Close 2026-09 permanently" })).toBeDisabled());
    expect(within(confirm).getByRole("button", { name: "Cancel" })).toBeDisabled();
  });

  it("offers another month's Close afresh after a close succeeded, even when its books are already loaded", async () => {
    const fetchMock = serve(
      base({
        "GET /months": () =>
          response({
            months: [
              { month: "2026-10", closed: false, ended: true, latest_usage_date: "2026-10-31" },
              { month: "2026-09", closed: false, ended: true, latest_usage_date: "2026-09-30" },
            ],
            markup: MARKUP,
          }),
        "GET /months/2026-10": () => response(month("2026-10")),
        "GET /months/2026-10/users": () => response([]),
        "GET /months/2026-10/accuracy": () => response([]),
        "GET /months/2026-10/cloud-run-days": () => response([]),
        "POST /months/2026-09/close": () => response({ ...CLOSE, invoice_month: "2026-09" }, 201),
      }),
    );
    const { ui, client } = open();
    const view = render(ui);
    /** The page again under the same client, after the URL moved to another month. */
    const reopen = () => view.rerender(<QueryClientProvider client={client}><ComputeUsage /></QueryClientProvider>);
    await screen.findByRole("button", { name: "Close month" });

    url.search = new URLSearchParams("section=compute-usage&month=2026-09");
    reopen();
    await screen.findByRole("button", { name: /^Amy/ });
    await userEvent.click(screen.getByRole("button", { name: "Close month" }));
    await userEvent.click(
      within(screen.getByRole("group", { name: "Confirm close" })).getByRole("button", { name: "Close 2026-09 permanently" }),
    );
    await waitFor(() => expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1));

    // 2026-10's books are cached, so they show at once rather than after a load.
    url.search = new URLSearchParams("section=compute-usage&month=2026-10");
    reopen();
    await userEvent.click(await screen.findByRole("button", { name: "Close month" }));
    const group = within(screen.getByRole("group", { name: "Confirm close" }));
    expect(group.getByRole("button", { name: "Close 2026-10 permanently" })).toBeEnabled();
    expect(group.getByRole("button", { name: "Cancel" })).toBeEnabled();
  });

  it("keeps a month's Close month button off when you leave and come back, while its close is in flight and after it succeeds", async () => {
    /** Answers the close POST when the test says so. */
    let answer: (value: Response) => void = () => undefined;
    const posted = new Promise<Response>((resolve) => { answer = resolve; });
    const fetchMock = serve(
      base({
        "GET /months": () =>
          response({
            months: [
              { month: "2026-10", closed: false, ended: true, latest_usage_date: "2026-10-31" },
              { month: "2026-09", closed: false, ended: true, latest_usage_date: "2026-09-30" },
            ],
            markup: MARKUP,
          }),
        "GET /months/2026-10": () => response(month("2026-10")),
        "GET /months/2026-10/users": () => response([]),
        "GET /months/2026-10/accuracy": () => response([]),
        "GET /months/2026-10/cloud-run-days": () => response([]),
        "POST /months/2026-09/close": () => posted,
      }),
    );
    const { ui, client } = open();
    const view = render(ui);
    /** The page again under the same client, after the URL moved to *target*. */
    const visit = async (target: string) => {
      url.search = new URLSearchParams(`section=compute-usage&month=${target}`);
      view.rerender(<QueryClientProvider client={client}><ComputeUsage /></QueryClientProvider>);
      await screen.findByRole("button", { name: "Close month" });
    };
    /** 2026-09's confirm button, after opening its Close again. */
    const confirm = async () => {
      await userEvent.click(screen.getByRole("button", { name: "Close month" }));
      return within(screen.getByRole("group", { name: "Confirm close" })).getByRole("button", { name: "Close 2026-09 permanently" });
    };
    await screen.findByRole("button", { name: "Close month" });
    await visit("2026-09");
    await screen.findByRole("button", { name: /^Amy/ });
    await userEvent.click(await confirm());
    await waitFor(() => expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1));

    await visit("2026-10");
    await visit("2026-09");
    expect(screen.getByRole("button", { name: "Close month" })).toBeDisabled();

    answer(response({ ...CLOSE, invoice_month: "2026-09" }, 201));
    await visit("2026-10");
    await visit("2026-09");
    expect(screen.getByRole("button", { name: "Close month" })).toBeDisabled();
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
  });

  it("offers no Close control for a month that has not ended", async () => {
    serve({
      ...base(),
      "GET /months": () =>
        response({
          months: [{ month: "2026-09", closed: false, ended: false, latest_usage_date: "2026-09-18" }],
          markup: MARKUP,
        }),
    });
    mount();

    expect(await screen.findByText("Closes once the month has ended")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Close month" })).toBeNull();
  });

  it("shows a closed month's differences and no Close control", async () => {
    url.search = new URLSearchParams("section=compute-usage&month=2026-08");
    serve(base());
    mount();

    const close = await screen.findByLabelText("Month close");
    expect(within(close).getByText("Closed 2026-09-05 by")).toBeInTheDocument();
    expect(within(close).getByText(/through usage day/)).toBeInTheDocument();
    expect(await within(close).findByText("David")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Close month" })).toBeNull();
  });

  it("shows the Cloud Run error when an empty day list is cached and a refresh fails", async () => {
    const daysKey = [...computeUsageKeys.month("2026-09"), "cloud-run-days"];
    serve(failAfterFirst("GET /months/2026-09/cloud-run-days", () => response([])));
    const { ui, client } = open();
    render(ui);
    await screen.findByText("Lines for 2026-09");
    await waitFor(() => expect(client.getQueryState(daysKey)?.status).toBe("success"));

    await act(async () => {
      await client.refetchQueries({ queryKey: daysKey });
    });

    expect(await screen.findByRole("alert")).toHaveTextContent("Server error");
  });
});

/** Fail *path*'s read the second time it is asked and answer it as *answer* the first. */
function failAfterFirst(path: string, answer: () => Response): Record<string, Route> {
  let answered = false;
  return {
    ...base(),
    [path]: () => {
      if (answered) return response({ detail: "Server error" }, 500);
      answered = true;
      return answer();
    },
  };
}

/** How each row of the shared mark table puts the months list and the selected month's books in their states. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "months pending": async () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(() => undefined)));
    mount();
  },
  "months read failed": async () => {
    serve({ ...base(), "GET /months": () => response({ detail: "Server error" }, 500) });
    mount();
    await screen.findByRole("alert");
  },
  "no months recorded": async () => {
    serve({ ...base(), "GET /months": () => response({ months: [], markup: MARKUP }) });
    mount();
    await screen.findByText("No compute is recorded yet.");
  },
  "no months cached with a retained failure": async () => {
    serve(failAfterFirst("GET /months", () => response({ months: [], markup: MARKUP })));
    const { ui, client } = open();
    await openWithRetainedFailure({
      ui,
      client,
      key: computeUsageKeys.months,
      url: "/settings?section=compute-usage",
      loaded: () => screen.findByText("No compute is recorded yet."),
      failed: () => screen.findByRole("alert"),
    });
  },
  "months read, books pending": async () => {
    serve({ ...base(), "GET /months/2026-09": () => new Promise<Response>(() => undefined) });
    mount();
    await screen.findByRole("option", { name: "2026-09 · Open" });
  },
  "months read, books failed": async () => {
    serve({ ...base(), "GET /months/2026-09": () => response({ detail: "Server error" }, 500) });
    mount();
    await screen.findByRole("alert");
  },
  "months and books read": async () => {
    serve(base());
    mount();
    await screen.findByRole("button", { name: /^Amy/ });
  },
  "books cached with a retained failure": async () => {
    serve(failAfterFirst("GET /months/2026-09", () => response(month("2026-09"))));
    const { ui, client } = open();
    await openWithRetainedFailure({
      ui,
      client,
      key: computeUsageKeys.month("2026-09"),
      url: "/settings?section=compute-usage",
      loaded: () => screen.findByText("Lines for 2026-09"),
      failed: () => screen.findByRole("alert"),
    });
  },
};

it("has an arrangement for every settings-compute-usage row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("settings-compute-usage").map((row) => row.state).sort());
});

it.each(markCases("settings-compute-usage"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh("/settings?section=compute-usage");
  await MARK_STATES[state]!();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});

it("shows actual charges separately from costs at markup, including unknown older attempts", async () => {
  url.search = new URLSearchParams("section=compute-usage&user=user_amy");
  serve(base({
    "GET /months/2026-09/users": () => response([
      { ...totals(400, 380, 410, { charged_cents: 573 }), user_id: "user_amy" },
      { ...totals(100, 100, 100), user_id: "user_ben" },
    ]),
    "GET /months/2026-09/users/user_amy/features": () => response([]),
    "GET /months/2026-09/users/user_amy/attempts": () => response({ attempts: [attempt("charged-attempt", { charge_cents: 0 }), attempt("legacy-attempt")], page: 1, page_size: 50, total: 2, sort: "started" }),
  }));
  mount();
  const amy = (await screen.findByRole("button", { name: /^Amy/ })).closest("tr")!;
  expect(within(amy).getByText("$5.73")).toBeInTheDocument();
  expect(within(amy).getByText("$8.00", { exact: false })).toBeInTheDocument();
  const charged = (await screen.findByText("charged-attempt")).closest("tr")!;
  const legacy = (await screen.findByText("legacy-attempt")).closest("tr")!;
  expect(charged.lastElementChild).toHaveTextContent("$0.00");
  expect(legacy.lastElementChild).toHaveTextContent("—");
});
