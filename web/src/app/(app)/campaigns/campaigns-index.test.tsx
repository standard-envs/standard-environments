import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ZERO_PENDING } from "@/lib/zero-connection";

import * as campaignsApi from "@/data/campaigns-client";
import { campaignKeys } from "@/data/campaigns-hooks";
import type { Campaign } from "@/data/campaigns-client";
import * as identityStore from "@/lib/identity-store";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { openWithRetainedFailure } from "@/test/retained-failure";
import { visibleNav } from "@/lib/nav";
import { formatViewerTimestamp } from "@/lib/utils";

import CampaignsPage from "./page";

const zero = vi.hoisted(() => ({
  client: {} as object | undefined,
  cards: undefined as unknown,
  list: undefined as unknown,
  asked: [] as unknown[],
}));
vi.mock("@/lib/zero-reads", () => ({
  useZeroCampaignList: /** The list this case holds, undefined for the REST path. */ () => zero.list,
  useZeroReadClient: () => zero.client,
  useZeroCampaignCards: (ids: readonly string[]) => {
    zero.asked.push(ids);
    return zero.cards;
  },
}));

/** A campaign as a list read returns it. */
function campaign(overrides: Partial<Campaign> = {}): Campaign {
  return {
    campaignId: "11111111-1111-4111-8111-111111111111",
    datasetId: "22222222-2222-4222-8222-222222222222",
    customBenchmarkId: null,
    benchmark: "apex-agents/apex-agents",
    benchmarkOrg: "mercor",
    status: "open",
    harness: "codex",
    harnessVersion: "0.156.1",
    provider: "openai",
    model: "gpt-6-luna",
    reasoningEffort: "high",
    taskTotal: 10,
    finishedCount: 2,
    runningCount: 3,
    claimedCount: 1,
    contributorCount: 2,
    scoreSoFar: 0.5,
    publishError: null,
    createdAt: 1,
    updatedAt: 1,
    firedAt: 1,
    completedAt: null,
    endedAt: null,
    publishedAt: null,
    setup: null,
    viewerRef: null,
    viewerGroupIds: [],
    viewerCanEnd: false,
    ...overrides,
  };
}

/** Render the page against one list read. */
function renderPage(items: readonly Campaign[]) {
  const read = vi.spyOn(campaignsApi, "fetchCampaigns").mockResolvedValue({ items, total: items.length });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  /** Gives the page this render's fresh query client. */
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { ...render(<CampaignsPage />, { wrapper: Wrapper }), read };
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  zero.client = {};
  zero.cards = undefined;
  zero.list = undefined;
  zero.asked.length = 0;
});
afterEach(() => vi.restoreAllMocks());

describe("Campaigns tab", () => {
  it("replaces Catalog for a lab user and a regular user alike", () => {
    const capabilities = { isAdmin: false, canReview: false } as Parameters<typeof visibleNav>[1];
    for (const identity of [identityStore.PRESETS.contributor, { ...identityStore.PRESETS.contributor, role: "lab" as const }]) {
      const labels = visibleNav(identity, capabilities).map((item) => item.label);
      expect(labels).toContain("Campaigns");
      expect(labels).not.toContain("Catalog");
    }
  });

  it("links a published Community campaign to its custom benchmark, under its own name", async () => {
    const id = "55555555-5555-4555-8555-555555555555";
    renderPage([
      campaign({ datasetId: null, customBenchmarkId: id, benchmark: "random-bench v2", benchmarkOrg: null, status: "complete", publishedAt: 2 }),
    ]);

    const history = await screen.findByRole("region", { name: "History" });
    expect(within(history).getByRole("link", { name: "random-bench v2" })).toBeInTheDocument();
    expect(within(history).getByRole("link", { name: "Leaderboard" })).toHaveAttribute("href", `/benchmarks/custom/${id}?view=leaderboard`);
    expect(within(history).getByRole("link", { name: "Analyze" })).toHaveAttribute("href", `/benchmarks/custom/${id}?view=analyze`);
  });

  it("lands a filling, a running and a finished campaign in their tile sections", async () => {
    renderPage([
      campaign({ campaignId: "44444444-4444-4444-8444-444444444444", benchmark: "swe-lite", status: "filling", firedAt: null, finishedCount: 0, runningCount: 0, claimedCount: 6, scoreSoFar: null }),
      campaign(),
      campaign({ campaignId: "33333333-3333-4333-8333-333333333333", benchmark: "deep-swe", status: "complete", finishedCount: 10, runningCount: 0, claimedCount: 0, scoreSoFar: 0.75, publishedAt: 2 }),
    ]);

    const filling = await screen.findByRole("region", { name: "Filling" });
    const start = screen.getByRole("link", { name: "Start A Campaign" });
    expect(start).toHaveAttribute("href", "/benchmarks?campaign=start");
    expect(filling.parentElement).toContainElement(start);
    expect(start.compareDocumentPosition(filling) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(document.querySelector(".workspace-header")).toBeNull();
    expect(screen.getByRole("heading", { level: 1, name: "Campaigns" })).toHaveClass("sr-only");
    const running = screen.getByRole("region", { name: "Running" });
    const history = screen.getByRole("region", { name: "History" });
    expect(within(filling).getByRole("img", { name: "6 of 10 pledged" })).toBeInTheDocument();
    expect(within(filling).getByText("6 of 10")).toBeInTheDocument();
    expect(within(filling).getByText("Fires when every task is pledged.")).toBeInTheDocument();
    expect(within(within(filling).getByRole("article")).getByText("Filling")).toBeInTheDocument();
    expect(within(running).getByRole("link", { name: "Apex Agents" })).toHaveAttribute("href", "/campaigns/11111111-1111-4111-8111-111111111111");
    expect(within(running).getByText("Benchmark score so far")).toBeInTheDocument();
    expect(within(running).getByRole("img", { name: "2 finished, 3 running, 1 waiting, 4 open" })).toBeInTheDocument();
    expect(within(history).getByText("Benchmark score")).toBeInTheDocument();
    expect(within(history).getByText("0.75")).toBeInTheDocument();
    expect(within(history).getByRole("link", { name: "Analyze" })).toHaveAttribute("href", "/benchmarks/22222222-2222-4222-8222-222222222222?view=analyze");
    expect(screen.queryByText(/team/i)).not.toBeInTheDocument();
  });

  it("names the model, harness and reasoning on every tile, default when none is locked", async () => {
    renderPage([campaign({ reasoningEffort: null })]);

    const fields = await screen.findByLabelText("What this campaign tests");
    expect(within(fields).getByText("openai/gpt-6-luna")).toBeInTheDocument();
    expect(within(fields).getByText("codex 0.156.1")).toBeInTheDocument();
    expect(within(fields).getByText("default effort")).toBeInTheDocument();
  });

  it("calls an ended campaign's score so far while its started tasks finish", async () => {
    renderPage([campaign({ status: "ended", endedAt: 2, runningCount: 1 })]);

    const history = await screen.findByRole("region", { name: "History" });
    expect(within(history).getByText("Benchmark score so far")).toBeInTheDocument();
  });

  it("gives an ended campaign no final score and no leaderboard links", async () => {
    renderPage([campaign({ status: "ended", endedAt: 2, runningCount: 0 })]);

    const history = await screen.findByRole("region", { name: "History" });
    expect(within(history).getByText("Benchmark score when ended")).toBeInTheDocument();
    expect(within(history).queryByRole("link", { name: "Analyze" })).not.toBeInTheDocument();
  });

  it("says a campaign cancelled while it filled ran nothing", async () => {
    renderPage([campaign({ status: "ended", endedAt: 2, firedAt: null, finishedCount: 0, runningCount: 0, claimedCount: 0 })]);

    const history = await screen.findByRole("region", { name: "History" });
    expect(within(history).getByText("Cancelled before it filled; nothing ran.")).toBeInTheDocument();
    expect(within(history).queryByText(/Benchmark score/)).not.toBeInTheDocument();
  });

  it("moves a card when its replica row changes, with no second read", async () => {
    const { read, rerender } = renderPage([campaign()]);
    await screen.findByText("2 of 10");

    zero.cards = [{ ...campaign(), finishedCount: 7, status: "complete" }];
    rerender(<CampaignsPage />);

    expect(await screen.findByText("7 of 10")).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "History" })).toBeInTheDocument();
    expect(read).toHaveBeenCalledTimes(1);
    expect(zero.asked.at(-1)).toEqual(["11111111-1111-4111-8111-111111111111"]);
  });

  it("keeps Running newest first when an older filling campaign fires", async () => {
    const older = campaign({ campaignId: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", status: "filling", firedAt: null, createdAt: 1 });
    const newer = campaign({ campaignId: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", createdAt: 2 });
    const { rerender } = renderPage([older, newer]);
    await screen.findByRole("region", { name: "Filling" });

    zero.cards = [{ ...older, status: "open", firedAt: 3 }, newer];
    rerender(<CampaignsPage />);

    await waitFor(() => expect(screen.queryByRole("region", { name: "Filling" })).not.toBeInTheDocument());
    const running = within(screen.getByRole("region", { name: "Running" }));
    expect(running.getAllByRole("link").map((link) => link.getAttribute("href"))).toEqual([
      `/campaigns/${newer.campaignId}`,
      `/campaigns/${older.campaignId}`,
    ]);
  });

  it("lists History newest added first, whatever finished last", async () => {
    const older = campaign({ campaignId: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", status: "complete", createdAt: 1, completedAt: 10, publishedAt: 10 });
    const newer = campaign({ campaignId: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", status: "ended", createdAt: 2, endedAt: 5 });
    renderPage([older, newer]);

    const history = within(await screen.findByRole("region", { name: "History" }));
    expect(history.getAllByRole("article").map((tile) => within(tile).getAllByRole("link")[0].getAttribute("href"))).toEqual([
      `/campaigns/${newer.campaignId}`,
      `/campaigns/${older.campaignId}`,
    ]);
  });

  it("dates every tile by when the campaign was added", async () => {
    const added = Date.parse("2026-10-28T12:00:00Z");
    renderPage([campaign({ createdAt: added }), campaign({ campaignId: "44444444-4444-4444-8444-444444444444", status: "filling", firedAt: null, createdAt: added })]);

    const stamps = await screen.findAllByText(formatViewerTimestamp("2026-10-28T12:00:00.000Z"));
    expect(stamps).toHaveLength(2);
    for (const stamp of stamps) {
      expect(stamp.closest("time")).toHaveAttribute("dateTime", "2026-10-28T12:00:00.000Z");
      expect(within(stamp.closest("article") as HTMLElement).getByText("Added")).toBeInTheDocument();
    }
  });

  it("keeps Previous after a later page fails, so the reader can go back", async () => {
    const items = Array.from({ length: campaignsApi.CAMPAIGN_PAGE_SIZE + 1 }, (_unused, index) =>
      campaign({ campaignId: `campaign-${index}` }),
    );
    const { read } = renderPage(items);
    const next = await screen.findByRole("button", { name: "Next" });
    read.mockRejectedValue(new Error("refused"));

    await userEvent.setup().click(next);

    await screen.findByRole("alert");
    expect(screen.getByRole("button", { name: "Previous" })).toBeEnabled();
  });

  it("clamps a REST page that shrank under the cursor", /** A later REST page cannot strand the reader past the total. */ async () => {
    const first = Array.from({ length: 101 }, /** One campaign for the first page. */ (_unused, index) => campaign({
      campaignId: `11111111-1111-4111-8111-${String(index).padStart(12, "0")}`,
      benchmark: `org/campaign-${index}`, benchmarkOrg: "org", status: "open", createdAt: 1_000 - index,
    }));
    const read = vi.spyOn(campaignsApi, "fetchCampaigns")
      .mockResolvedValueOnce({ items: first, total: 201 })
      .mockImplementation(/** The page at the requested cursor. */ async (offset: number) => (offset === 0 ? { items: first.slice(0, 100), total: 100 } : { items: [], total: 100 }));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    const Wrapper = /** The test's query provider. */ ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const user = userEvent.setup();
    render(<CampaignsPage />, { wrapper: Wrapper });

    expect(await screen.findByText("1–100 of 201")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Next" }));

    await waitFor(/** The clamped page is read, not the empty cursor. */ () => expect(read).toHaveBeenCalledWith(0, expect.anything()));
    expect(await screen.findByRole("link", { name: "Campaign 0" })).toBeInTheDocument();
    expect(screen.queryByText("101–100 of 100")).not.toBeInTheDocument();
  });

  it("keeps cached REST rows while the replica is still starting", /** Pending Zero starts no new discovery read. */ async () => {
    zero.list = ZERO_PENDING;
    const cached = campaign({ benchmark: "org/cached", benchmarkOrg: "org" });
    const read = vi.spyOn(campaignsApi, "fetchCampaigns");
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    client.setQueryData(campaignKeys.list(identityStore.PRESETS.contributor.userId, 0), { items: [cached], total: 1 });
    const Wrapper = /** The test's query provider. */ ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    render(<CampaignsPage />, { wrapper: Wrapper });

    expect(await screen.findByRole("link", { name: "Cached" })).toBeInTheDocument();
    expect(read).not.toHaveBeenCalled();
  });

  it("keeps REST's sub-millisecond order for equal wire times", /** The server's order wins when the client times tie. */ async () => {
    const rows = [
      campaign({ campaignId: "zzzzzzzz-zzzz-4zzz-8zzz-zzzzzzzzzzzz", benchmark: "org/zed", benchmarkOrg: "org", status: "open", createdAt: 100 }),
      campaign({ campaignId: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", benchmark: "org/alpha", benchmarkOrg: "org", status: "open", createdAt: 100 }),
    ];
    vi.spyOn(campaignsApi, "fetchCampaigns").mockResolvedValue({ items: rows, total: rows.length });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    const Wrapper = /** The test's query provider. */ ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    render(<CampaignsPage />, { wrapper: Wrapper });

    const running = await screen.findByRole("region", { name: "Running" });
    expect(within(running).getAllByRole("link").map(/** Each card's name. */ (link) => link.textContent)).toEqual(["Zed", "Alpha"]);
  });

  it("points an empty list at Start A Campaign", async () => {
    renderPage([]);

    await screen.findByText(/No campaigns yet/);
    const links = screen.getAllByRole("link", { name: "Start A Campaign" });
    expect(links).toHaveLength(2);
    expect(links[0]).toHaveAttribute("href", "/benchmarks?campaign=start");
    expect(links[1]).toHaveAttribute("href", "/benchmarks?campaign=start");
    expect(screen.queryByText(/Live updates are paused/)).not.toBeInTheDocument();
  });

  it("shows the stored cards and the paused notice with no replica", async () => {
    zero.client = undefined;
    renderPage([campaign()]);

    expect(await screen.findByText("2 of 10")).toBeInTheDocument();
    expect(screen.getByText(/Live updates are paused/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeInTheDocument();
  });
});

it("sends its page_load once the campaigns are on screen, and not before", async () => {
  visitFresh("/campaigns");
  renderPage([campaign()]);
  expect(loads()).toEqual([]);
  await screen.findByRole("region", { name: "Running" });
  await waitFor(() => expect(loads()).toMatchObject([{ path: "/campaigns", view: null }]));
});

/** The Campaigns tab in a fresh query client, as each mark row opens it. */
function tabPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const ui = (
    <QueryClientProvider client={client}>
      <CampaignsPage />
    </QueryClientProvider>
  );
  return { client, ui };
}

/** How each row of the mark table is arranged: the list read answers as the row names. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "campaigns pending": async () => {
    vi.spyOn(campaignsApi, "fetchCampaigns").mockReturnValue(new Promise(() => undefined));
    render(tabPage().ui);
    await screen.findByText("loading…");
  },
  "campaigns read failed": async () => {
    vi.spyOn(campaignsApi, "fetchCampaigns").mockRejectedValue(new Error("campaigns unavailable"));
    render(tabPage().ui);
    await screen.findByRole("alert");
  },
  "campaigns cached with a retained failure": async () => {
    vi.spyOn(campaignsApi, "fetchCampaigns")
      .mockResolvedValueOnce({ items: [campaign()], total: 1 })
      .mockRejectedValue(new Error("campaigns unavailable"));
    const { client, ui } = tabPage();
    await openWithRetainedFailure({
      ui,
      client,
      key: ["campaigns"],
      url: "/campaigns",
      loaded: () => screen.findByRole("region", { name: "Running" }),
      failed: () => screen.findByRole("alert"),
    });
  },
  "no campaigns": async () => {
    vi.spyOn(campaignsApi, "fetchCampaigns").mockResolvedValue({ items: [], total: 0 });
    render(tabPage().ui);
    await screen.findByText(/No campaigns yet/);
  },
  "campaigns read": async () => {
    vi.spyOn(campaignsApi, "fetchCampaigns").mockResolvedValue({ items: [campaign()], total: 1 });
    render(tabPage().ui);
    await screen.findByRole("region", { name: "Running" });
  },
};

it("has an arrangement for every campaigns-index row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("campaigns-index").map((row) => row.state).sort());
});

it.each(markCases("campaigns-index"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh("/campaigns");
  await MARK_STATES[state]();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});
