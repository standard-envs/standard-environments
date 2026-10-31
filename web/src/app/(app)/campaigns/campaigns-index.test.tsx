import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as campaignsApi from "@/data/campaigns-client";
import type { Campaign } from "@/data/campaigns-client";
import * as identityStore from "@/lib/identity-store";
import { visibleNav } from "@/lib/nav";

import CampaignsPage from "./page";

const zero = vi.hoisted(() => ({
  client: {} as object | undefined,
  cards: undefined as unknown,
  asked: [] as unknown[],
}));
vi.mock("@/lib/zero-reads", () => ({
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

  it("lands a live and a finished campaign in their sections", async () => {
    renderPage([
      campaign(),
      campaign({ campaignId: "33333333-3333-4333-8333-333333333333", benchmark: "deep-swe", status: "complete", finishedCount: 10, runningCount: 0, claimedCount: 0, scoreSoFar: 0.75, publishedAt: 2 }),
    ]);

    const live = await screen.findByRole("region", { name: "Live" });
    const finished = screen.getByRole("region", { name: "Finished" });
    expect(within(live).getByRole("link", { name: "Apex Agents" })).toHaveAttribute("href", "/campaigns/11111111-1111-4111-8111-111111111111");
    expect(within(live).getByText("Score so far")).toBeInTheDocument();
    expect(within(live).getByRole("img", { name: "2 finished, 3 running, 1 claimed, 4 open" })).toBeInTheDocument();
    expect(within(finished).getByText("Final score")).toBeInTheDocument();
    expect(within(finished).getByText("0.75")).toBeInTheDocument();
    expect(within(finished).getByRole("link", { name: "Analyze" })).toHaveAttribute("href", "/benchmarks/22222222-2222-4222-8222-222222222222?view=analyze");
  });

  it("calls an ended campaign's score so far while its started tasks finish", async () => {
    renderPage([campaign({ status: "ended", endedAt: 2, runningCount: 1 })]);

    const finished = await screen.findByRole("region", { name: "Finished" });
    expect(within(finished).getByText("Score so far")).toBeInTheDocument();
  });

  it("gives an ended campaign no final score and no leaderboard links", async () => {
    renderPage([campaign({ status: "ended", endedAt: 2, runningCount: 0 })]);

    const finished = await screen.findByRole("region", { name: "Finished" });
    expect(within(finished).getByText("Score when ended")).toBeInTheDocument();
    expect(within(finished).queryByRole("link", { name: "Analyze" })).not.toBeInTheDocument();
  });

  it("moves a card when its replica row changes, with no second read", async () => {
    const { read, rerender } = renderPage([campaign()]);
    await screen.findByText("2 of 10");

    zero.cards = [{ ...campaign(), finishedCount: 7, status: "complete" }];
    rerender(<CampaignsPage />);

    expect(await screen.findByText("7 of 10")).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Finished" })).toBeInTheDocument();
    expect(read).toHaveBeenCalledTimes(1);
    expect(zero.asked.at(-1)).toEqual(["11111111-1111-4111-8111-111111111111"]);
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

  it("points an empty list at Start A Campaign", async () => {
    renderPage([]);

    await screen.findByText(/No campaigns yet/);
    const links = screen.getAllByRole("link", { name: "Start A Campaign" });
    expect(links).toHaveLength(2);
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
