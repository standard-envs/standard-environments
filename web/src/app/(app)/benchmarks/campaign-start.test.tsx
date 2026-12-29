import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as campaignsApi from "@/data/campaigns-client";
import { TEST_TAXONOMY, customBenchmark, zeroCustomBenchmark } from "@/data/custom-benchmarks.test-support";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import * as datasetApi from "@/data/dataset-client";
import type { DatasetSummary } from "@/data/dataset-client";
import * as identityStore from "@/lib/identity-store";

import { CampaignStart } from "./campaign-start";
import BenchmarksPage from "./page";
import { CREDIT_REFUSAL, expectUsageAlert } from "@/components/credit-refusal.test-support";

// A build with the Usage section, as the hosted one has.
vi.mock("@/app/(app)/settings/settings-extensions", () => ({
  EXTRA_SETTINGS_SECTIONS: [{ id: "usage", label: "Usage", audience: "all" }],
}));

const push = vi.hoisted(() => vi.fn());
const communityReplica = vi.hoisted(/** Control the Community replica answer. */ () => ({ rows: undefined as unknown }));
vi.mock("@/lib/zero-reads", /** Control Community while leaving other reads intact. */ async (original) => ({
  ...await original<typeof import("@/lib/zero-reads")>(),
  useZeroCommunityBenchmarks: /** Return the controlled answer. */ () => communityReplica.rows,
}));
const RUN = { agents: ["codex"], nAttempts: 1, sandbox: "docker" };

vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));
vi.mock("@/app/(app)/runs/benchmark-run-launcher", () => ({
  BenchmarkRunLauncher: ({ campaign, source, selectedTaskCount, totalTaskCount, onLaunchingChange }: { campaign: { action: string; notice: ReactNode; beside?: ReactNode; submit: (run: unknown, key: string) => Promise<void> }; source: { kind: string; id: string }; selectedTaskCount: number; totalTaskCount: number; onLaunchingChange: (launching: boolean) => void }) => (
    <div>
      <p>launching {selectedTaskCount} of {totalTaskCount}</p>
      <p>source {source.kind}:{source.id}</p>
      <p>{campaign.notice}</p>
      <div>
        <button
          type="button"
          onClick={() => {
            onLaunchingChange(true);
            void campaign.submit(RUN, "key").catch(() => undefined).finally(() => onLaunchingChange(false));
          }}
        >
          {campaign.action}
        </button>
        {campaign.beside}
      </div>
    </div>
  ),
}));

const APEX: DatasetSummary = {
  id: "22222222-2222-4222-8222-222222222222",
  org: "mercor",
  name: "apex-agents",
  version: "1",
  taskCount: 63,
  scoredRunCount: 4,
  licenseExpression: null,
  sourceRevision: null,
  description: null,
  sourcePublishedAt: null,
  derived: false,
};

const RANDOM = customBenchmark({
  benchmarkId: "33333333-3333-4333-8333-333333333333",
  name: "RandomBench",
  visibility: "public",
  taskCount: 275,
  canLaunch: true,
});

/** A wrapper with a fresh query client. */
function Wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

/** The form with the in-flight state its screen holds. */
function StartForm({
  initialDatasetId,
  initialSection = "library",
  benchmarks = [APEX],
}: {
  initialDatasetId: string;
  initialSection?: "library" | "community";
  benchmarks?: readonly DatasetSummary[];
}) {
  const [launching, setLaunching] = useState(false);
  return (
    <CampaignStart
      benchmarks={benchmarks}
      devUserId="dev-contributor"
      initialSection={initialSection}
      initialId={initialDatasetId}
      onClose={() => undefined}
      launching={launching}
      onLaunchingChange={setLaunching}
    />
  );
}

/** Render the form opened on Apex. */
function renderStart(initialDatasetId = APEX.id) {
  return render(<StartForm initialDatasetId={initialDatasetId} />, { wrapper: Wrapper });
}

beforeEach(/** Reset the replica, viewer and Community fallback. */ () => {
  communityReplica.rows = undefined;
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  push.mockClear();
  vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([RANDOM]);
});
afterEach(() => {
  vi.restoreAllMocks();
  window.history.replaceState(null, "", "/");
});

describe("CampaignStart", () => {
  it("opens a selected replicated Community benchmark without rerendering indefinitely", /** A selection must survive the form's own state updates. */ () => {
    communityReplica.rows = [zeroCustomBenchmark({ benchmarkId: RANDOM.benchmarkId, name: RANDOM.name, visibility: "public", publishedAt: 10, approvedTaskCount: 275 })];
    const view = render(<StartForm initialSection="community" initialDatasetId={RANDOM.benchmarkId} />, { wrapper: Wrapper });
    view.rerender(<StartForm initialSection="community" initialDatasetId={RANDOM.benchmarkId} />);
    expect(screen.getByText("10 of 275 open")).toBeInTheDocument();
  });
  it("starts on the first ten tasks, as a join does, and lands on the new board", async () => {
    const launch = vi.spyOn(campaignsApi, "launchCampaignRange").mockResolvedValue({ campaignId: "c1", claimed: 63 });
    renderStart();

    expect(screen.getByText("10 of 63 open")).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: "Start campaign" }));

    await waitFor(() => expect(push).toHaveBeenCalledWith("/campaigns/c1"));
    expect(launch).toHaveBeenCalledWith({
      target: { source: { kind: "dataset", id: APEX.id } },
      fromOrdinal: 0,
      toOrdinal: 9,
      idempotencyKey: "key",
      run: RUN,
    });
  });

  it("launches only the range the starter picked", async () => {
    const launch = vi.spyOn(campaignsApi, "launchCampaignRange").mockResolvedValue({ campaignId: "c1", claimed: 10 });
    renderStart();
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: "Next 50 open" }));
    expect(screen.getByText("launching 50 of 63")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Start campaign" }));

    await waitFor(() => expect(launch).toHaveBeenCalled());
    expect(launch.mock.calls[0]?.[0]).toMatchObject({ fromOrdinal: 0, toOrdinal: 49 });
  });

  it("runs the starter's range at once when Run immediately, beside Start campaign, is pressed", /** Issue 1797: it was a checkbox far above the button. */ async () => {
    const launch = vi.spyOn(campaignsApi, "launchCampaignRange").mockResolvedValue({ campaignId: "c1", claimed: 10 });
    renderStart();
    const user = userEvent.setup();
    const runNow = screen.getByRole("button", { name: "Run immediately", pressed: false });
    expect(runNow.parentElement).toBe(screen.getByRole("button", { name: "Start campaign" }).parentElement);
    expect(screen.queryByRole("checkbox", { name: "Run immediately" })).not.toBeInTheDocument();

    await user.click(runNow);

    expect(runNow).toHaveAttribute("aria-pressed", "true");
    await user.click(screen.getByRole("button", { name: "Start campaign" }));
    await waitFor(() => expect(launch).toHaveBeenCalled());
    expect(launch.mock.calls[0]?.[0]).toMatchObject({ runImmediately: true });
  });

  it("waits for every pledge again when Run immediately is pressed a second time", /** A starter can undo an accidental press before launching. */ async () => {
    const launch = vi.spyOn(campaignsApi, "launchCampaignRange").mockResolvedValue({ campaignId: "c1", claimed: 10 });
    renderStart();
    const user = userEvent.setup();
    const runNow = screen.getByRole("button", { name: "Run immediately", pressed: false });

    await user.click(runNow);
    await user.click(runNow);

    expect(runNow).toHaveAttribute("aria-pressed", "false");
    await user.click(screen.getByRole("button", { name: "Start campaign" }));
    await waitFor(() => expect(launch).toHaveBeenCalled());
    expect(launch.mock.calls[0]?.[0]).not.toHaveProperty("runImmediately");
  });

  it("shows no notice: not what is public, keys, the judge or when tasks start", /** The owner removed every notice from the campaign forms; the guide explains instead. */ () => {
    renderStart();

    expect(screen.queryByText(/are public to|own API key or sign-in|Compute is metered|Pledged tasks wait|tasks start as soon as/)).not.toBeInTheDocument();
  });

  it("opens on the benchmark picker with no intro paragraph", /** What a campaign is lives in the Campaigns guide, not above the picker. */ () => {
    renderStart();

    expect(screen.queryByText(/A campaign splits one Library or Community benchmark/)).not.toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Benchmark" })).toBeInTheDocument();
  });

  it("lands a duplicate on the open campaign, carrying what differs", async () => {
    vi.spyOn(campaignsApi, "launchCampaignRange").mockRejectedValue(
      new campaignsApi.CampaignDuplicateError("already open", "c2", ["reasoning_effort"]),
    );
    renderStart();

    await userEvent.setup().click(screen.getByRole("button", { name: "Start campaign" }));

    await waitFor(() => expect(push).toHaveBeenCalledWith("/campaigns/c2?duplicate=reasoning_effort"));
  });

  it("links a start stopped by spent credit to the balance", async () => {
    vi.spyOn(campaignsApi, "launchCampaignRange").mockRejectedValue(
      new campaignsApi.CampaignRangeError(`500 tasks claimed, then: ${CREDIT_REFUSAL}`, "c3", 500),
    );
    renderStart();
    await userEvent.setup().click(screen.getByRole("button", { name: "Start campaign" }));
    await expectUsageAlert();
  });

  it("says how far a start got and why it stopped, and links its board", async () => {
    vi.spyOn(campaignsApi, "launchCampaignRange").mockRejectedValue(
      new campaignsApi.CampaignRangeError("500 tasks claimed, then: refused", "c3", 500),
    );
    renderStart();

    await userEvent.setup().click(screen.getByRole("button", { name: "Start campaign" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("500 tasks claimed, then: refused");
    expect(screen.getByRole("link", { name: "Open the campaign" })).toHaveAttribute("href", "/campaigns/c3");
    expect(push).not.toHaveBeenCalled();
  });

  it("keeps the picked benchmark and its launcher when a filter drops it from the list", async () => {
    const { rerender } = renderStart();
    expect(screen.getByText("launching 10 of 63")).toBeInTheDocument();

    rerender(<StartForm initialDatasetId={APEX.id} benchmarks={[]} />);

    expect(screen.getByText("launching 10 of 63")).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Benchmark" })).toHaveValue(APEX.id);
  });

  it("holds the launch when a filter drops its benchmark while it is in flight", async () => {
    vi.spyOn(campaignsApi, "launchCampaignRange").mockReturnValue(new Promise(() => undefined));
    const { rerender } = renderStart();
    await userEvent.setup().click(screen.getByRole("button", { name: "Start campaign" }));

    rerender(<StartForm initialDatasetId={APEX.id} benchmarks={[]} />);

    expect(screen.getByRole("button", { name: "Start campaign" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Close" })).toBeDisabled();
  });

  it("holds the benchmark, the range and Close while a start is in flight", async () => {
    vi.spyOn(campaignsApi, "launchCampaignRange").mockReturnValue(new Promise(() => undefined));
    renderStart();

    await userEvent.setup().click(screen.getByRole("button", { name: "Start campaign" }));

    expect(screen.getByRole("combobox", { name: "Benchmark" })).toBeDisabled();
    expect(screen.getByRole("spinbutton", { name: "To" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Close" })).toBeDisabled();
  });

  it("switches to Community benchmarks in place, clearing the pick", async () => {
    renderStart();
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: "Community" }));

    expect(screen.getByRole("button", { name: "Community" })).toHaveAttribute("aria-pressed", "true");
    const picker = screen.getByRole("combobox", { name: "Benchmark" });
    expect(picker).toHaveValue("");
    expect(await screen.findByRole("option", { name: "RandomBench · 275 tasks" })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /Apex Agents/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Start campaign" })).not.toBeInTheDocument();
  });

  it("starts a Community campaign on its custom benchmark", async () => {
    const launch = vi.spyOn(campaignsApi, "launchCampaignRange").mockResolvedValue({ campaignId: "c4", claimed: 10 });
    render(<StartForm initialDatasetId={RANDOM.benchmarkId} initialSection="community" />, { wrapper: Wrapper });
    const user = userEvent.setup();

    expect(await screen.findByText(`source custom:${RANDOM.benchmarkId}`)).toBeInTheDocument();
    expect(screen.getByText("launching 10 of 275")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Start campaign" }));

    await waitFor(() => expect(push).toHaveBeenCalledWith("/campaigns/c4"));
    expect(launch.mock.calls[0]?.[0]).toMatchObject({
      target: { source: { kind: "custom", id: RANDOM.benchmarkId } },
      fromOrdinal: 0,
      toOrdinal: 9,
    });
  });

  it("drops a Community pick that stops being launchable instead of keeping its launcher", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    render(
      <QueryClientProvider client={client}>
        <StartForm initialDatasetId={RANDOM.benchmarkId} initialSection="community" />
      </QueryClientProvider>,
    );
    expect(await screen.findByText("launching 10 of 275")).toBeInTheDocument();

    vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([]);
    await act(() => client.refetchQueries());

    await waitFor(() => expect(screen.queryByRole("button", { name: "Start campaign" })).not.toBeInTheDocument());
    expect(screen.queryByRole("option", { name: /RandomBench/ })).not.toBeInTheDocument();
  });

  it("leaves out a Community benchmark the viewer cannot run", async () => {
    vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([{ ...RANDOM, canLaunch: false }]);
    render(<StartForm initialDatasetId="" initialSection="community" />, { wrapper: Wrapper });

    expect(await screen.findByText("No Community benchmark is open for you to run yet.")).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /RandomBench/ })).not.toBeInTheDocument();
  });

  it("leaves out a Community benchmark with no task to claim", async () => {
    vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([{ ...RANDOM, taskCount: 0 }]);
    render(<StartForm initialDatasetId="" initialSection="community" />, { wrapper: Wrapper });

    expect(await screen.findByText("No Community benchmark is open for you to run yet.")).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /RandomBench/ })).not.toBeInTheDocument();
  });

  it("asks for a benchmark before offering a launch", async () => {
    renderStart("");

    expect(screen.queryByRole("button", { name: "Start campaign" })).not.toBeInTheDocument();
    await userEvent.setup().selectOptions(screen.getByRole("combobox", { name: "Benchmark" }), APEX.id);

    expect(screen.getByRole("button", { name: "Start campaign" })).toBeInTheDocument();
  });
});

describe("the Benchmarks screen", () => {
  beforeEach(() => {
    vi.spyOn(datasetApi, "fetchDatasetFacets").mockResolvedValue({ domains: [], capabilities: [], categories: [] } as never);
    vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks").mockResolvedValue([]);
    vi.spyOn(customBenchmarksApi, "fetchTaxonomyRegistry").mockResolvedValue(TEST_TAXONOMY);
    vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue({ items: [APEX], total: 1 });
  });

  it("opens the form from its button", async () => {
    render(<BenchmarksPage />, { wrapper: Wrapper });
    await screen.findByText("apex-agents", { exact: false });

    await userEvent.setup().click(screen.getAllByRole("button", { name: "Start A Campaign" })[0]!);

    expect(await screen.findByRole("region", { name: "Start A Campaign" })).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Benchmark" })).toHaveValue("");
  });

  it("prefills the benchmark from its card", async () => {
    render(<BenchmarksPage />, { wrapper: Wrapper });
    await screen.findByText("apex-agents", { exact: false });

    await userEvent.setup().click(screen.getAllByRole("button", { name: "Start A Campaign" })[1]!);

    expect(await screen.findByRole("combobox", { name: "Benchmark" })).toHaveValue(APEX.id);
  });

  it("holds every card's start while a start is in flight, so the form cannot remount", async () => {
    vi.spyOn(campaignsApi, "launchCampaignRange").mockReturnValue(new Promise(() => undefined));
    render(<BenchmarksPage />, { wrapper: Wrapper });
    await screen.findByText("apex-agents", { exact: false });
    const user = userEvent.setup();

    await user.click(screen.getAllByRole("button", { name: "Start A Campaign" })[1]!);
    await user.click(await screen.findByRole("button", { name: "Start campaign" }));

    expect(screen.getByRole("button", { name: "Start A Campaign" })).toBeDisabled();
  });

  it("opens straight on the form from the Campaigns tab's link", async () => {
    window.history.replaceState(null, "", "/benchmarks?campaign=start");

    render(<BenchmarksPage />, { wrapper: Wrapper });

    expect(await screen.findByRole("region", { name: "Start A Campaign" })).toBeInTheDocument();
  });
});
