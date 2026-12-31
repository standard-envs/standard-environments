import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import * as customBenchmarksHooks from "@/data/custom-benchmarks-hooks";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import * as datasetApi from "@/data/dataset-client";
import {
  BENCHMARK_TAXONOMY,
  TEST_TAXONOMY,
  WIDE_CAPABILITIES,
  customBenchmark,
} from "@/data/custom-benchmarks.test-support";
import * as identityStore from "@/lib/identity-store";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { queryErrored, queryMarkStates, type ReadMode } from "@/test/query-mark-states";

import CommunityBenchmarksPage from "./page";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock("@/app/(app)/runs/benchmark-run-launcher", () => ({
  BenchmarkRunLauncher: ({ source }: { source: { kind: string; id: string } }) => <p>launcher {source.kind}</p>,
}));

/** Renders the Community page with a fresh query client. */
function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  /** Provides this test's query client to the page under test. */
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return render(<CommunityBenchmarksPage />, { wrapper: Wrapper });
}

beforeEach(() => {
  vi.spyOn(customBenchmarksApi, "fetchTaxonomyRegistry").mockResolvedValue(TEST_TAXONOMY);
});

afterEach(() => {
  vi.restoreAllMocks();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

it("puts the benchmark count above the cards, not in the page header (STA-291)", async () => {
  vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([
    customBenchmark({ name: "RandomBench", visibility: "public", ownerName: "Dev Admin", taskCount: 254 }),
  ]);

  renderPage();

  const count = await screen.findByText("1 benchmarks");
  expect(document.querySelector(".workspace-header")).toBeNull();
  expect(screen.getByRole("heading", { level: 1, name: "Community Benchmarks" })).toHaveClass("sr-only");
  expect(count.compareDocumentPosition(screen.getByText("RandomBench")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

it("lists published benchmarks with their owner, never the caller's private ones", async () => {
  const community = vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([
    customBenchmark({ name: "RandomBench", visibility: "public", ownerName: "Dev Admin", taskCount: 254 }),
  ]);
  const mine = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks");

  renderPage();

  expect(await screen.findByText("RandomBench")).toBeInTheDocument();
  expect(screen.getByText("community")).toBeInTheDocument();
  expect(screen.getByText("by Dev Admin")).toBeInTheDocument();
  expect(screen.getByText("1 benchmarks")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Community" })).toHaveAttribute("aria-current", "page");
  expect(screen.getByRole("link", { name: "Library" })).toHaveAttribute("href", "/benchmarks");
  expect(community).toHaveBeenCalledWith({}, expect.anything());
  expect(mine).not.toHaveBeenCalled();
});

it("wraps cards as the available space changes, keeping empty columns", async () => {
  vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([
    customBenchmark({ name: "RandomBench", visibility: "public", taskCount: 254 }),
  ]);

  renderPage();

  const grid = (await screen.findByText("RandomBench")).closest("ul") as HTMLElement;
  expect(grid).toHaveClass("grid", "grid-cols-[repeat(auto-fill,minmax(min(100%,20rem),1fr))]");
});

it("shows a Multiple benchmark's card as two chips and a +N that names the rest", async () => {
  vi.spyOn(customBenchmarksApi, "fetchTaxonomyRegistry").mockResolvedValue(BENCHMARK_TAXONOMY);
  vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([
    customBenchmark({
      name: "RandomBench",
      visibility: "public",
      taskCount: 330,
      domainKeys: ["multiple"],
      capabilityKeys: WIDE_CAPABILITIES.slice(0, 5).map((term) => term.key),
    }),
  ]);

  renderPage();

  const card = within(await screen.findByRole("link", { name: /RandomBench/ }));
  expect(card.getByText("RandomBench")).toHaveAttribute("title", "RandomBench");
  expect(card.getByText("330 tasks")).toBeInTheDocument();
  expect(card.getByText("Multiple")).toBeInTheDocument();
  expect(card.getByText(WIDE_CAPABILITIES[0].label)).toBeInTheDocument();
  const hidden = WIDE_CAPABILITIES.slice(1, 5).map((term) => term.label).join(", ");
  expect(card.getByText("+4")).toHaveAttribute("title", hidden);
  expect(card.getByText("+4")).toHaveTextContent(`+4 more: ${hidden}`);
  expect(card.queryByText(WIDE_CAPABILITIES[1].label)).not.toBeInTheDocument();
});

it("lets a chip truncate its label and keeps the label whole in a title (STA-290)", async () => {
  vi.spyOn(customBenchmarksApi, "fetchTaxonomyRegistry").mockResolvedValue(BENCHMARK_TAXONOMY);
  vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([
    customBenchmark({
      name: "RandomBench",
      visibility: "public",
      domainKeys: ["multiple"],
      capabilityKeys: WIDE_CAPABILITIES.slice(0, 1).map((term) => term.key),
    }),
  ]);

  renderPage();

  const card = within(await screen.findByRole("link", { name: /RandomBench/ }));
  for (const text of ["Multiple", WIDE_CAPABILITIES[0].label]) {
    const label = card.getByText(text);
    expect(label).toHaveClass("truncate");
    expect(label.parentElement).toHaveAttribute("title", text);
    expect(label.parentElement).toHaveClass("min-w-0");
  }
});

it("keys a card's chips by axis, so one label on two axes gives React no duplicate key (STA-290)", async () => {
  const planning = { label: "Planning", definition: "A term the registry lists on two axes." };
  const data = {
    ...BENCHMARK_TAXONOMY,
    axes: BENCHMARK_TAXONOMY.axes.map((axis) => (
      axis.axis === "environment" ? axis : { ...axis, terms: [{ key: `${axis.axis}_planning`, ...planning }] }
    )),
  };
  vi.spyOn(customBenchmarksHooks, "useTaxonomyRegistry").mockReturnValue({
    data, isPending: false, isLoading: false, isError: false, error: null, status: "success",
    refetch: () => Promise.resolve({ data }),
  });
  vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([
    customBenchmark({
      name: "RandomBench",
      visibility: "public",
      domainKeys: ["domain_planning"],
      capabilityKeys: ["capability_planning"],
    }),
  ]);
  const errors = vi.spyOn(console, "error").mockImplementation(() => {});

  renderPage();

  const card = within(await screen.findByRole("link", { name: /RandomBench/ }));
  await waitFor(() => expect(card.getAllByText("Planning")).toHaveLength(2));
  expect(errors.mock.calls.flat().join(" ")).not.toMatch(/same key/);
});

it("keeps a description the card clips to two lines whole in its title", async () => {
  const long = "A broad suite of long-horizon, multi-step tasks that ask an autonomous agent to plan, call tools, read documents and produce a finished deliverable, graded against a hidden rubric.";
  vi.spyOn(customBenchmarksApi, "fetchTaxonomyRegistry").mockResolvedValue(BENCHMARK_TAXONOMY);
  vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([
    customBenchmark({ name: "RandomBench", visibility: "public", description: long }),
  ]);

  renderPage();

  expect(await screen.findByText(long)).toHaveAttribute("title", long);
});

it("narrows the list by domain and says when nothing matches", async () => {
  const community = vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([]);
  const user = userEvent.setup();

  renderPage();
  expect(await screen.findByText("No benchmarks are published yet.")).toBeInTheDocument();
  const domain = screen.getByRole("combobox", { name: "Domain" });
  await waitFor(() => expect(domain).toBeEnabled());
  await user.selectOptions(domain, "software_computing");

  await waitFor(() =>
    expect(community).toHaveBeenLastCalledWith({ domain: "software_computing" }, expect.anything()),
  );
  expect(await screen.findByText("No Community benchmarks match these filters.")).toBeInTheDocument();
  expect(screen.getByText("0 benchmarks found")).toBeInTheDocument();
});

it("asks for a shorter search instead of retrying a validation error", /** Validation needs an edit, not a retry. */ async () => {
  vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValueOnce([])
    .mockRejectedValue(new customBenchmarksApi.CustomBenchmarkRequestError("String should have at most 200 characters", 422));
  renderPage();
  await screen.findByText("No benchmarks are published yet.");
  fireEvent.change(screen.getByRole("searchbox", { name: "Search benchmarks" }), { target: { value: "a".repeat(201) } });
  expect(await screen.findByText("Shorten your search to 200 characters or fewer.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
});

it("offers Multiple in the domain filter and asks the API for it", async () => {
  vi.spyOn(customBenchmarksApi, "fetchTaxonomyRegistry").mockResolvedValue(BENCHMARK_TAXONOMY);
  const community = vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([]);
  const user = userEvent.setup();

  renderPage();
  const domain = await screen.findByRole("combobox", { name: "Domain" });
  await waitFor(() => expect(within(domain).getByRole("option", { name: "Multiple" })).toBeInTheDocument());
  await user.selectOptions(domain, "multiple");

  await waitFor(() => expect(community).toHaveBeenLastCalledWith({ domain: "multiple" }, expect.anything()));
});

it("offers no Share on a published card, whose readers are already everyone", async () => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([
    customBenchmark({ name: "RandomBench", visibility: "public", canShare: true }),
  ]);
  const user = userEvent.setup();

  renderPage();
  await user.click(await screen.findByRole("button", { name: "Actions for RandomBench" }));
  const items = screen.getAllByRole("menuitem").map((item) => item.textContent);
  expect(items).toEqual(["Delete…"]);
});

it("opens Start A Campaign on its Community side, from the page button or a card", async () => {
  vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([
    customBenchmark({ name: "RandomBench", visibility: "public", taskCount: 275, canLaunch: true }),
  ]);
  vi.spyOn(datasetApi, "fetchDatasets").mockResolvedValue({ items: [], total: 0 });
  const user = userEvent.setup();

  renderPage();
  await screen.findByText("RandomBench");
  const [pageButton, cardButton] = screen.getAllByRole("button", { name: "Start A Campaign" });
  // The card's outline holds its button, so a row of cards, with and without one, keeps even outlines.
  const outline = screen.getByRole("link", { name: /RandomBench/ }).parentElement;
  expect(outline).toHaveClass("border");
  expect(outline).toContainElement(cardButton!);
  await user.click(pageButton!);

  expect(await screen.findByRole("region", { name: "Start A Campaign" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Community" })).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByRole("combobox", { name: "Benchmark" })).toHaveValue("");
  await user.click(screen.getByRole("button", { name: "Close" }));

  await user.click(cardButton!);
  expect(await screen.findByRole("combobox", { name: "Benchmark" })).toHaveValue(customBenchmark().benchmarkId);
  expect(screen.getByText("launcher custom")).toBeInTheDocument();
});

it("offers no campaign on a card with no task to claim", async () => {
  vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([
    customBenchmark({ name: "RandomBench", visibility: "public", taskCount: 0, canLaunch: true }),
  ]);

  renderPage();
  await screen.findByText("RandomBench");

  expect(screen.getAllByRole("button", { name: "Start A Campaign" })).toHaveLength(1);
});

it("offers no campaign on a card the viewer cannot run", async () => {
  vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([
    customBenchmark({ name: "RandomBench", visibility: "public", canLaunch: false }),
  ]);

  renderPage();
  await screen.findByText("RandomBench");

  expect(screen.getAllByRole("button", { name: "Start A Campaign" })).toHaveLength(1);
});

it("sends its page_load once the list is on screen, and not before", async () => {
  vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks").mockResolvedValue([customBenchmark({ name: "RandomBench", visibility: "public" })]);
  visitFresh("/benchmarks/custom");
  renderPage();
  expect(loads()).toEqual([]);
  await screen.findByText("RandomBench");
  await waitFor(() => expect(loads()).toMatchObject([{ path: "/benchmarks/custom", view: null }]));
});

/** The Community page and its query client, ready to render; the client keeps its cache past an unmount. */
function open() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return { ui: <QueryClientProvider client={client}><CommunityBenchmarksPage /></QueryClientProvider>, client };
}

/** Answer the community read as *mode* says. */
function serveRead(mode: ReadMode) {
  const read = vi.spyOn(customBenchmarksApi, "fetchCommunityBenchmarks");
  const rows = [customBenchmark({ name: "RandomBench", visibility: "public" })];
  if (mode === "pending") read.mockReturnValue(new Promise(() => undefined));
  else if (mode === "answered") read.mockResolvedValue(rows);
  else if (mode === "failed") read.mockRejectedValue(new Error("Server error"));
  else read.mockResolvedValueOnce(rows).mockRejectedValue(new Error("Server error"));
}

const COMMUNITY_KEY = customBenchmarkKeys.community(identityStore.PRESETS.contributor.userId);

/** How each row of the shared mark table puts the community read in its state. */
const MARK_STATES = queryMarkStates({
  serve: serveRead,
  open,
  key: COMMUNITY_KEY,
  url: "/benchmarks/custom",
  loaded: () => screen.findByText("RandomBench"),
  failed: async (client) => {
    await queryErrored(COMMUNITY_KEY)(client);
    if (client.getQueryData(COMMUNITY_KEY) === undefined) await screen.findByRole("alert");
  },
});

it("has an arrangement for every community-index row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("community-index").map((row) => row.state).sort());
});

it.each(markCases("community-index"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh("/benchmarks/custom");
  await MARK_STATES[state]!();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});
