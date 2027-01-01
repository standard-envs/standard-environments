import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import * as api from "@/data/dataset-client";
import * as ranked from "@/data/zero-ranked-search";
import * as identityStore from "@/lib/identity-store";

import { BenchmarksIndex } from "./benchmarks-index";

const benchmark: api.DatasetSummary = {
  id: "11111111-1111-4111-8111-111111111111", org: "tests", name: "health", version: "1", taskCount: 500,
  scoredRunCount: 2, licenseExpression: null, sourceRevision: null,
  description: "Clinical conversations", sourcePublishedAt: null, derived: false,
};

/** A completed live window with one hydrated publication. */
function rankedResponse(): ReturnType<typeof ranked.useRankedBenchmarkSearch> {
  return {
    items: [{
      benchmark: { ...benchmark, matchingTaskCount: 12 }, dataset_id: benchmark.id,
      matching_task_count: 12, visible_member_count: 500, reason: { kind: "benchmark" }, empirical_metrics: null,
    }],
    total: 1,
    facets: {
      domains: { finance_accounting: 1, health_medicine: 1 },
      capabilities: { research_information_retrieval: 1, analysis_reasoning: 1 },
    },
    scope: undefined, isPending: false, isUnavailable: false, isFetchingNextPage: false,
    hasNextPage: false, refetch: vi.fn(), fetchNextPage: vi.fn(),
  };
}

function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(<BenchmarksIndex />, {
    wrapper: /** Keep the viewer cache across deliveries. */ ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  window.history.replaceState(null, "", "/benchmarks");
  vi.spyOn(api, "fetchDatasets").mockResolvedValue({ items: [benchmark], total: 1 });
  vi.spyOn(ranked, "useRankedBenchmarkSearch").mockReturnValue(rankedResponse());
  // The index also lists the caller's private benchmarks; this caller has none.
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks").mockResolvedValue([]);
  vi.spyOn(api, "fetchDatasetFacets").mockResolvedValue({
    domains: [
      { key: "finance_accounting", label: "Finance & Accounting", value: "finance_accounting", benchmark_count: 1 },
      { key: "health_medicine", label: "Health & Medicine", value: "health_medicine", benchmark_count: 1 },
    ],
    capabilities: [
      { key: "research_information_retrieval", label: "Research & Information Retrieval", value: "research_information_retrieval", benchmark_count: 1 },
      { key: "analysis_reasoning", label: "Analysis & Reasoning", value: "analysis_reasoning", benchmark_count: 1 },
    ],
    categories: [],
  });
});
afterEach(() => vi.restoreAllMocks());

it("sends one ranked search with no task-search flag, whatever a legacy link says", async () => {
  const user = userEvent.setup();
  window.history.replaceState(null, "", "/benchmarks?q=health&search_tasks=false");
  mount();
  const input = screen.getByRole("searchbox", { name: "Search benchmarks" });
  expect(input).toHaveClass("border-field-border");
  await waitFor(() => expect(ranked.useRankedBenchmarkSearch).toHaveBeenLastCalledWith(
    identityStore.PRESETS.contributor.userId, expect.objectContaining({ q: "health", filters: expect.objectContaining({ domain: [], capability: [] }) }), true,
  ));
  expect(api.fetchDatasetFacets).not.toHaveBeenCalled();
  expect(screen.queryByText(/Search within tasks/)).not.toBeInTheDocument();

  await user.clear(input);
  await user.type(input, "biology");
  await waitFor(() => expect(ranked.useRankedBenchmarkSearch).toHaveBeenLastCalledWith(
    identityStore.PRESETS.contributor.userId, expect.objectContaining({ q: "biology", filters: expect.objectContaining({ domain: [], capability: [] }) }), true,
  ));
  expect(input).toHaveFocus();
  expect(new URLSearchParams(window.location.search).get("q")).toBe("biology");
  expect(new URLSearchParams(window.location.search).has("search_tasks")).toBe(false);
});

it("selects multiple searchable facets by key, uses Search v2 for multi-select, and clears all filters", async () => {
  const user = userEvent.setup();
  mount();
  const domain = screen.getByRole("combobox", { name: "Domain" });
  await waitFor(() => expect(domain).toBeEnabled());
  await user.click(domain);
  await user.type(domain, "finance");
  expect(screen.queryByRole("option", { name: /Health & Medicine/ })).not.toBeInTheDocument();
  await user.keyboard("{Enter}");
  await user.clear(domain);
  await user.type(domain, "health");
  await user.keyboard("{Enter}");
  await waitFor(() => expect(ranked.useRankedBenchmarkSearch).toHaveBeenLastCalledWith(
    identityStore.PRESETS.contributor.userId, expect.objectContaining({ filters: expect.objectContaining({ domain: ["finance_accounting", "health_medicine"] }) }), true,
  ));
  expect(new URLSearchParams(window.location.search).getAll("domain")).toEqual(["finance_accounting", "health_medicine"]);
  expect(screen.getByRole("button", { name: "Remove Domain Finance & Accounting filter" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Remove Domain Health & Medicine filter" })).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Remove Domain Finance & Accounting filter" }));
  await waitFor(() => expect(new URLSearchParams(window.location.search).getAll("domain")).toEqual(["health_medicine"]));
  await waitFor(() => expect(api.fetchDatasets).toHaveBeenLastCalledWith(expect.any(AbortSignal), expect.objectContaining({
    domain: ["health_medicine"],
  })));
  await user.click(screen.getByRole("button", { name: "Clear filters" }));
  expect(window.location.search).toBe("");
});

it("labels category as Capability and emits repeated capability parameters", async () => {
  const user = userEvent.setup();
  mount();
  const capability = await screen.findByRole("combobox", { name: "Capability" });
  await user.click(capability);
  await user.type(capability, "research");
  await user.keyboard("{Enter}");
  await user.clear(capability);
  await user.type(capability, "analysis");
  await user.keyboard("{Enter}");

  expect(screen.queryByRole("combobox", { name: "Category" })).not.toBeInTheDocument();
  expect(new URLSearchParams(window.location.search).getAll("capability")).toEqual([
    "research_information_retrieval",
    "analysis_reasoning",
  ]);
});

it("merges capability and legacy category parameters without losing either selection", async () => {
  const user = userEvent.setup();
  window.history.replaceState(
    null,
    "",
    "/benchmarks?capability=analysis_reasoning&category=research_information_retrieval&category=analysis_reasoning",
  );
  mount();

  await waitFor(() => expect(ranked.useRankedBenchmarkSearch).toHaveBeenLastCalledWith(
    identityStore.PRESETS.contributor.userId, expect.objectContaining({ filters: expect.objectContaining({ capability: ["analysis_reasoning", "research_information_retrieval"] }) }), true,
  ));
  await user.type(screen.getByRole("searchbox"), "health");

  await waitFor(() => expect(ranked.useRankedBenchmarkSearch).toHaveBeenLastCalledWith(
    identityStore.PRESETS.contributor.userId, expect.objectContaining({ q: "health", filters: expect.objectContaining({ capability: ["analysis_reasoning", "research_information_retrieval"] }) }), true,
  ));
  expect(new URLSearchParams(window.location.search).getAll("capability")).toEqual([
    "analysis_reasoning",
    "research_information_retrieval",
  ]);
  expect(new URLSearchParams(window.location.search).has("category")).toBe(false);
});

it("restores URL filters and back navigation while cancelling pending keyword edits", async () => {
  window.history.replaceState(null, "", "/benchmarks?q=health&domain=Health&search_tasks=false");
  mount();
  const input = screen.getByRole("searchbox");
  expect(input).toHaveValue("health");
  expect(screen.queryByText(/Search within tasks/)).not.toBeInTheDocument();
  await waitFor(() => expect(ranked.useRankedBenchmarkSearch).toHaveBeenLastCalledWith(
    identityStore.PRESETS.contributor.userId, expect.objectContaining({ q: "health" }), true,
  ));
  fireEvent.change(input, { target: { value: "discard this" } });
  act(() => {
    window.history.replaceState(null, "", "/benchmarks?q=finance");
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
  expect(input).toHaveValue("finance");
  expect(screen.queryByText(/Search within tasks/)).not.toBeInTheDocument();
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 350)); });
  expect(window.location.search).toBe("?q=finance");
});

it("keeps U+FEFF in the keyword and trims only Python's separators from the URL and history", async () => {
  window.history.replaceState(null, "", "/benchmarks?q=%EF%BB%BFdog%C2%85");
  mount();
  const input = screen.getByRole("searchbox", { name: "Search benchmarks" });
  expect(input).toHaveValue("\ufeffdog");
  await waitFor(() => expect(ranked.useRankedBenchmarkSearch).toHaveBeenLastCalledWith(
    identityStore.PRESETS.contributor.userId, expect.objectContaining({ q: "\ufeffdog", filters: expect.objectContaining({ domain: [], capability: [] }) }), true,
  ));
  act(() => {
    window.history.replaceState(null, "", "/benchmarks?q=%00%EF%BB%BFcat");
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
  expect(input).toHaveValue("\ufeffcat");
  fireEvent.change(input, { target: { value: "\ufeffBird\u001f" } });
  await waitFor(() => expect(new URLSearchParams(window.location.search).get("q")).toBe("\ufeffBird"));
});

it("labels matching tasks separately and distinguishes no matches from failures", async () => {
  window.history.replaceState(null, "", "/benchmarks?domain=Health");
  vi.mocked(api.fetchDatasets).mockResolvedValue({ items: [{ ...benchmark, matchingTaskCount: 12 }], total: 1 });
  const view = mount();
  await screen.findByText("12 matching tasks · 500 tasks total");
  view.unmount();
  vi.mocked(api.fetchDatasets).mockResolvedValue({ items: [], total: 0 });
  const empty = mount();
  await screen.findByText(/No benchmarks match these filters/);
  empty.unmount();
  vi.mocked(api.fetchDatasets).mockRejectedValue(new Error("Search unavailable"));
  mount();
  await screen.findByRole("alert");
  expect(screen.queryByText(/No benchmarks match these filters/)).not.toBeInTheDocument();
});

it.each([
  ["Domain", "health", "domain", "health_medicine"],
  ["Capability", "research", "capability", "research_information_retrieval"],
])("preserves pending keywords when %s changes immediately", async (label, value, key, expected) => {
  mount();
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Domain" })).toBeEnabled());
  const input = screen.getByRole("searchbox");
  fireEvent.change(input, { target: { value: "pending keyword" } });
  const picker = screen.getByRole("combobox", { name: label });
  fireEvent.focus(picker);
  fireEvent.change(picker, { target: { value } });
  fireEvent.keyDown(picker, { key: "Enter" });
  expect(input).toHaveValue("pending keyword");
  await waitFor(() => expect(new URLSearchParams(window.location.search).get("q")).toBe("pending keyword"));
  expect(new URLSearchParams(window.location.search).get(key)).toBe(expected);
});

it.each(["clear", "back"])("discards a pending keyword on %s even when the committed keyword is empty", async (action) => {
  window.history.replaceState(null, "", "/benchmarks?domain=Health");
  mount();
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "discard me" } });
  if (action === "clear") {
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
  } else {
    act(() => {
      window.history.replaceState(null, "", "/benchmarks?category=Research");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
  }
  expect(screen.getByRole("searchbox")).toHaveValue("");
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 350)); });
  expect(new URLSearchParams(window.location.search).has("q")).toBe(false);
});

it("keeps same-axis taxonomy options selectable for OR filtering when ranked facets narrow to the active domain", async () => {
  const user = userEvent.setup();
  window.history.replaceState(null, "", "/benchmarks?q=health&domain=finance_accounting");
  vi.mocked(ranked.useRankedBenchmarkSearch).mockReturnValue({
    ...rankedResponse(),
    facets: {
      domains: { finance_accounting: 1 },
      capabilities: { research_information_retrieval: 1 },
    },
  });
  mount();

  const domain = screen.getByRole("combobox", { name: "Domain" });
  await waitFor(() => expect(domain).toBeEnabled());
  await user.click(domain);
  await user.type(domain, "health");
  expect(screen.getByRole("option", { name: /Health & Medicine/ })).toBeInTheDocument();
  await user.keyboard("{Enter}");
  expect(new URLSearchParams(window.location.search).getAll("domain")).toEqual([
    "finance_accounting",
    "health_medicine",
  ]);
});

it("exposes removable chips and Clear filters for active advanced URL filters on ranked searches", async () => {
  const user = userEvent.setup();
  window.history.replaceState(
    null,
    "",
    "/benchmarks?app_slug=slack&mcp=github&difficulty=easy&empirical_difficulty=hard&min_runtime_sec=10&max_runtime_sec=60",
  );
  mount();

  expect(await screen.findByRole("button", { name: "Remove App slack filter" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Remove Named MCP github filter" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Remove Declared difficulty Easy filter" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Remove Empirical difficulty Hard filter" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Remove Runtime filter" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Clear filters" })).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Remove App slack filter" }));
  expect(new URLSearchParams(window.location.search).has("app_slug")).toBe(false);
  expect(new URLSearchParams(window.location.search).get("mcp")).toBe("github");

  await user.click(screen.getByRole("button", { name: "Remove Runtime filter" }));
  expect(new URLSearchParams(window.location.search).has("min_runtime_sec")).toBe(false);
  expect(new URLSearchParams(window.location.search).has("max_runtime_sec")).toBe(false);

  await user.click(screen.getByRole("button", { name: "Clear filters" }));
  expect(window.location.search).toBe("");
});

it("keeps facet pickers enabled and active chip labels human-readable while a ranked query loads", async () => {
  const user = userEvent.setup();
  const pending = { ...rankedResponse(), items: [], facets: undefined, total: undefined, isPending: true };
  const answer = rankedResponse();
  vi.mocked(ranked.useRankedBenchmarkSearch).mockImplementation(/** Hold the multi-select window. */ (_, __, active) =>
    active ? pending : answer);
  const view = mount();

  const domain = screen.getByRole("combobox", { name: "Domain" });
  await waitFor(() => expect(domain).toBeEnabled());
  await user.click(domain);
  await user.type(domain, "finance");
  await user.keyboard("{Enter}");
  await user.clear(domain);
  await user.type(domain, "health");
  await user.keyboard("{Enter}");

  expect(screen.getByText("Loading results…")).toBeInTheDocument();
  expect(domain).toBeEnabled();
  expect(screen.getByRole("button", { name: "Remove Domain Finance & Accounting filter" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Remove Domain Health & Medicine filter" })).toBeInTheDocument();

  vi.mocked(ranked.useRankedBenchmarkSearch).mockReturnValue(answer);
  view.rerender(<BenchmarksIndex />);
  await waitFor(() => expect(screen.getByRole("heading", { name: "Health" })).toBeInTheDocument());
});

it("opens More filters without duplicating taxonomy, chips or clearing controls", /** Exercise the cold and ranked Library states. */ async () => {
  const response = rankedResponse();
  response.facets!.apps = { slack: 1 };
  vi.mocked(ranked.useRankedBenchmarkSearch).mockReturnValue(response);
  mount();
  expect(screen.queryByRole("link", { name: "Tasks" })).toHaveAttribute("href", "/benchmarks/tasks");
  const toggle = screen.queryByRole("button", { name: "More filters" });
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  fireEvent.click(toggle!);
  expect(screen.getAllByLabelText("Domain")).toHaveLength(1);
  const app = screen.getByLabelText("App");
  fireEvent.change(app, { target: { value: "slack" } });
  fireEvent.keyDown(app, { key: "Enter" });
  expect(new URLSearchParams(location.search).get("app_slug")).toBe("slack");
  expect(await screen.findByRole("option", { name: "slack (1)" })).toBeVisible();
  expect(screen.getAllByRole("button", { name: "Remove App slack filter" })).toHaveLength(1);
  expect(screen.getAllByRole("button", { name: "Clear filters" })).toHaveLength(1);
  fireEvent.click(toggle!);
  expect(screen.queryByLabelText("App")).toBeNull();
  expect(screen.getByRole("button", { name: "Remove App slack filter" })).toBeVisible();
});

it("carries every filter to scoped task search outside the benchmark link", /** Check repeated keys and scope alongside the campaign action. */ async () => {
  const query = "q=mail&app_slug=slack&app_slug=gmail&mcp=inbox&domain=finance_accounting&capability=tool_api_use"
    + "&difficulty=medium&empirical_difficulty=hard&min_runtime_sec=0&max_runtime_sec=45";
  window.history.replaceState(null, "", "/benchmarks?" + query);
  mount();
  await screen.findByRole("article");
  expect(screen.queryByRole("button", { name: "More filters" })).toHaveAttribute("aria-expanded", "true");
  const link = screen.getByRole("link", { name: "View 12 matching tasks" });
  expect(link.parentElement?.closest("a")).toBeNull();
  expect(link).toHaveAttribute("href", "/benchmarks/tasks?" + query + "&dataset_id=" + benchmark.id);
});
