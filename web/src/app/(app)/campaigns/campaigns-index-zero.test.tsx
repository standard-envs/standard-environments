import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as campaignsApi from "@/data/campaigns-client";
import { ZERO_PENDING } from "@/lib/zero-connection";
import type { ZeroCampaignListRow } from "@/lib/zero-reads";
import * as identityStore from "@/lib/identity-store";

import CampaignsPage from "./page";

/** The replica's campaign list this test holds. */
const replica = vi.hoisted(/** The replica's campaign list this test holds. */ () => ({ rows: undefined as ZeroCampaignListRow[] | typeof ZERO_PENDING | undefined }));

vi.mock("@/lib/zero-reads", /** Mock the list beside the real module. */ () => ({
  useZeroCampaignList: /** The keyed list this test holds. */ () => replica.rows,
  useZeroReadClient: /** A mounted replica. */ () => ({}),
  useZeroCampaignCards: /** The list does not use the REST overlay. */ () => [],
}));

/** One replica campaign row. */
function row(overrides: Partial<ZeroCampaignListRow> = {}): ZeroCampaignListRow {
  return {
    campaignId: "11111111-1111-4111-8111-111111111111", datasetId: null, customBenchmarkId: null,
    status: "filling", harness: "codex", harnessVersion: "1", provider: "openai", model: "m",
    reasoningEffort: null, taskTotal: 10, finishedCount: 0, runningCount: 0, claimedCount: 10,
    contributorCount: 1, scoreSoFar: null, publishError: null, createdAt: 100, firedAt: null,
    completedAt: null, endedAt: null, publishedAt: null, updatedAt: 100,
    dataset: null, benchmark: null, ...overrides,
  };
}

/** The page under a fresh query client. */
function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}><CampaignsPage /></QueryClientProvider>,
  );
}

/** The benchmark names a section lists, in place. */
function names(section: string) {
  return within(screen.getByRole("region", { name: section })).getAllByRole("article").map(/** One card's name. */ (card) => card.getAttribute("aria-label"));
}

beforeEach(/** Start each case with no replica answers. */ () => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  replica.rows = [];
  vi.restoreAllMocks();
});

afterEach(/** Restore real timers and globals. */ () => { vi.unstubAllGlobals(); });

it("renders the three sections from the replica in REST order without a list read", /** One keyed page replaces REST ID discovery. */ () => {
  const read = vi.spyOn(campaignsApi, "fetchCampaigns");
  replica.rows = [
    row({ campaignId: "b", createdAt: 100, dataset: { datasetId: "d1", name: "org/beta", org: "org" } }),
    row({ campaignId: "a", createdAt: 200, dataset: { datasetId: "d0", name: "org/new", org: "org" } }),
    row({ campaignId: "d", status: "open", createdAt: 150, benchmark: { benchmarkId: "b1", name: "custom/open" } }),
    row({ campaignId: "c", createdAt: 100, dataset: { datasetId: "d2", name: "org/alpha", org: "org" } }),
    row({ campaignId: "e", status: "open", createdAt: 150, benchmark: { benchmarkId: "b2", name: "custom/other" } }),
    row({ campaignId: "f", status: "complete", createdAt: 300, dataset: { datasetId: "d3", name: "org/gamma", org: "org" } }),
  ];

  mount();

  expect(names("Filling")).toEqual(["New", "Beta", "Alpha"]);
  expect(names("Running")).toEqual(["custom/open", "custom/other"]);
  expect(names("History")).toEqual(["Gamma"]);
  expect(read).not.toHaveBeenCalled();
});

it("adds a replicated campaign and moves one between sections", /** A live update adds and reorders in place. */ () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const page = /** The page under this client. */ () => <QueryClientProvider client={client}><CampaignsPage /></QueryClientProvider>;
  replica.rows = [row({ campaignId: "a", benchmark: { benchmarkId: "b1", name: "alpha" } })];
  const { rerender } = render(page());
  expect(names("Filling")).toEqual(["alpha"]);

  replica.rows = [row({ campaignId: "a", benchmark: { benchmarkId: "b1", name: "alpha" } }),
    row({ campaignId: "b", benchmark: { benchmarkId: "b2", name: "beta" } })];
  rerender(page());
  expect(names("Filling")).toEqual(["alpha", "beta"]);

  replica.rows = [row({ campaignId: "a", status: "open", benchmark: { benchmarkId: "b1", name: "alpha" } }),
    row({ campaignId: "b", benchmark: { benchmarkId: "b2", name: "beta" } })];
  rerender(page());
  expect(names("Filling")).toEqual(["beta"]);
  expect(names("Running")).toEqual(["alpha"]);
});

it("shows a campaign leaving when its key is removed, with no request", /** The keyed list updates in place. */ () => {
  const read = vi.spyOn(campaignsApi, "fetchCampaigns");
  replica.rows = [row({ campaignId: "a", benchmark: { benchmarkId: "b1", name: "alpha" } })];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const page = /** The page under this client. */ () => <QueryClientProvider client={client}><CampaignsPage /></QueryClientProvider>;
  const { rerender } = render(page());
  expect(screen.getByRole("article", { name: "alpha" })).toBeInTheDocument();

  replica.rows = [];
  rerender(page());

  expect(screen.queryByRole("article", { name: "alpha" })).not.toBeInTheDocument();
  expect(read).not.toHaveBeenCalled();
});

it("pages the replica list locally with its own total", /** Local pagination at today's campaign count. */ async () => {
  vi.spyOn(campaignsApi, "fetchCampaigns");
  replica.rows = Array.from({ length: 101 }, /** One campaign per index. */ (_unused, index) => row({
    campaignId: `campaign-${String(index).padStart(3, "0")}`, createdAt: 1_000 - index,
    benchmark: { benchmarkId: `b-${index}`, name: `campaign-${String(index).padStart(3, "0")}` },
  }));
  const user = userEvent.setup();
  mount();

  expect(screen.getByText("1–100 of 101")).toBeInTheDocument();
  expect(screen.getByRole("article", { name: "campaign-000" })).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Next" }));
  expect(screen.getByText("101–101 of 101")).toBeInTheDocument();
  expect(screen.getByRole("article", { name: "campaign-100" })).toBeInTheDocument();
});

it("still reads REST when the replica has no list", /** The logged fallback remains. */ () => {
  const read = vi.spyOn(campaignsApi, "fetchCampaigns").mockResolvedValue({ items: [], total: 0 });
  replica.rows = undefined;
  mount();
  expect(read).toHaveBeenCalledTimes(1);
});

it("shows the replica list over a REST error left from the fallback", /** A disabled REST query's old error cannot mask an answer. */ async () => {
  const read = vi.spyOn(campaignsApi, "fetchCampaigns").mockRejectedValue(new Error("list failed"));
  replica.rows = undefined;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const page = /** The page under this client. */ () => <QueryClientProvider client={client}><CampaignsPage /></QueryClientProvider>;
  const { rerender } = render(page());
  expect(await screen.findByRole("alert")).toHaveTextContent("list failed");

  replica.rows = [row({ campaignId: "a", benchmark: { benchmarkId: "b1", name: "alpha" } })];
  rerender(page());

  expect(screen.getByRole("article", { name: "alpha" })).toBeInTheDocument();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(read).toHaveBeenCalledTimes(1);
});

it("returns to the last full page when the keyed list shrinks under the cursor", /** A shrink never renders an empty page with a range. */ async () => {
  const read = vi.spyOn(campaignsApi, "fetchCampaigns").mockResolvedValue({ items: [], total: 0 });
  replica.rows = Array.from({ length: 101 }, /** One campaign per index. */ (_unused, index) => row({
    campaignId: `campaign-${String(index).padStart(3, "0")}`, createdAt: 1_000 - index,
    benchmark: { benchmarkId: `b-${index}`, name: `campaign-${String(index).padStart(3, "0")}` },
  }));
  const user = userEvent.setup();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const page = /** The page under this client. */ () => <QueryClientProvider client={client}><CampaignsPage /></QueryClientProvider>;
  const { rerender } = render(page());
  await user.click(screen.getByRole("button", { name: "Next" }));
  expect(screen.getByText("101–101 of 101")).toBeInTheDocument();

  replica.rows = replica.rows.slice(0, 41);
  rerender(page());

  // The list is one page again, so no range is shown and the first page is back.
  expect(screen.getByRole("article", { name: "campaign-000" })).toBeInTheDocument();
  expect(screen.queryByText(/of 41/)).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Next" })).not.toBeInTheDocument();

  replica.rows = undefined;
  rerender(page());
  await waitFor(/** The fallback reads the clamped page, not the stale cursor. */ () => expect(read).toHaveBeenCalledWith(0, expect.anything()));
});

it("waits for a starting replica before reading REST", /** The pending gate prevents a cold-load discovery read. */ async () => {
  const read = vi.spyOn(campaignsApi, "fetchCampaigns").mockResolvedValue({ items: [], total: 0 });
  replica.rows = ZERO_PENDING;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const page = /** The page under this client. */ () => <QueryClientProvider client={client}><CampaignsPage /></QueryClientProvider>;
  const { rerender } = render(page());
  expect(read).not.toHaveBeenCalled();

  replica.rows = undefined;
  rerender(page());
  await waitFor(/** The REST fallback after the pending deadline. */ () => expect(read).toHaveBeenCalledTimes(1));
});
