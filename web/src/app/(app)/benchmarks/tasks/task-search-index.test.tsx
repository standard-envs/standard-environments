import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as datasets from "@/data/dataset-client";
import type { TaskSearchHitView } from "@/components/search/types";
import * as ranked from "@/data/zero-ranked-search";
import { PRESETS, setIdentity } from "@/lib/identity-store";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

import TaskSearchPage from "./page";

const datasetId = "11111111-1111-4111-8111-111111111111";
const hit: TaskSearchHitView = {
  task_id: "22222222-2222-4222-8222-222222222222", digest: "sha256:" + "a".repeat(64), score: 4,
  reason: { kind: "name" }, title: "Send mail", name: "send-mail",
  benchmark_id: datasetId, benchmark_name: "lab/messages", declared_difficulty: "easy",
  apps: ["mail"], mcps: ["inbox"], empirical_metrics: null, runtime: { median_seconds: 12 },
};
const page: ReturnType<typeof ranked.useRankedTaskSearch> = {
  items: [hit], total: 1, facets: { apps: { mail: 1 }, mcps: { inbox: 1 } }, scope: undefined,
  isPending: false, isUnavailable: false, hasNextPage: false, isFetchingNextPage: false,
  fetchNextPage: vi.fn(), refetch: vi.fn(),
};

/** Open the route with a fresh viewer cache and its event stream. */
function mount(query = "?q=mail") {
  history.replaceState(null, "", "/benchmarks/tasks" + query);
  return render(<TaskSearchPage />, { wrapper: liveWrapper().Wrapper });
}

beforeEach(/** Start signed in with one hydrated hit. */ () => {
  installFakeEventSource();
  setIdentity(PRESETS.contributor);
  vi.spyOn(ranked, "useRankedTaskSearch").mockReturnValue(page);
  vi.spyOn(datasets, "fetchDataset");
});

afterEach(/** Release the transport and clock between viewers. */ () => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("opens without a catalog scan and searches by app alone", /** Check navigation, guide focus and cold pickers. */ () => {
  mount("?q=%20&docs=benchmarks&docsBlock=benchmarks-task-search&campaign=start");
  expect(screen.queryByText("Enter a keyword or choose a filter to search tasks.")).toBeVisible();
  expect(screen.getByRole("link", { name: "Tasks" })).toHaveAttribute("aria-current", "page");
  expect(screen.getByRole("heading", { name: "Task Search" }).closest("[data-docs-target=benchmarks-tasks]")).toHaveAttribute("tabindex", "-1");
  expect(screen.getAllByRole("combobox")).toHaveLength(6);
  fireEvent.focus(screen.getByLabelText("Domain"));
  expect(screen.getByRole("option", { name: "Finance & Accounting" })).toBeVisible();
  expect(ranked.useRankedTaskSearch).toHaveBeenLastCalledWith(PRESETS.contributor.userId, expect.anything(), false);
  expect(datasets.fetchDataset).not.toHaveBeenCalled();
  const app = screen.getByLabelText("App");
  fireEvent.change(app, { target: { value: "mail" } });
  fireEvent.keyDown(app, { key: "Enter" });
  expect(ranked.useRankedTaskSearch).toHaveBeenLastCalledWith(PRESETS.contributor.userId,
    expect.objectContaining({ filters: expect.objectContaining({ appSlug: ["mail"] }), datasetId: null }), true);
  expect(location.search).toBe("?docs=benchmarks&docsBlock=benchmarks-task-search&campaign=start&app_slug=mail");
});

it.each([
  ["...", "中文"],
  ["___", "٣"],
  ["\ufeff", "\ufeffmail"],
] as const)("keeps a wordless query %j in the URL without searching", /** Wait for a Unicode letter or number. */ (empty, keyword) => {
  const query = "?q=" + encodeURIComponent(empty);
  mount(query);
  expect(location.search).toBe(query);
  expect(screen.getByRole("searchbox", { name: "Search tasks" })).toHaveValue(empty);
  expect(ranked.useRankedTaskSearch).toHaveBeenLastCalledWith(PRESETS.contributor.userId, expect.anything(), false);
  act(/** Navigate to a searchable keyword. */ () => {
    history.replaceState(null, "", "/benchmarks/tasks?q=" + encodeURIComponent(keyword));
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
  expect(ranked.useRankedTaskSearch).toHaveBeenLastCalledWith(PRESETS.contributor.userId, expect.objectContaining({ q: keyword }), true);
});

it("cancels an uncommitted keyword on Back", /** Keep the traversed URL even after debounce fires. */ () => {
  vi.useFakeTimers();
  mount("");
  const box = screen.queryByRole("searchbox", { name: "Search tasks" });
  expect(box).toBeVisible();
  fireEvent.change(box!, { target: { value: "old" } });
  act(/** Traverse before committing the draft. */ () => {
    history.replaceState(null, "", "/benchmarks/tasks?q=mail");
    window.dispatchEvent(new PopStateEvent("popstate"));
    vi.advanceTimersByTime(300);
  });
  expect(box).toHaveValue("mail");
  expect(location.search).toBe("?q=mail");
});

it("uses the ranked scope without fetching a separate header and returns to idle", /** Scope alone lists pins. */ () => {
  vi.mocked(ranked.useRankedTaskSearch).mockReturnValue({ ...page, scope: {
    id: datasetId, name: "lab/messages", org: "lab", version: "1", taskCount: 1, scoredRunCount: 0,
    licenseExpression: null, sourceRevision: null, description: null, sourcePublishedAt: null, derived: false,
  } });
  mount("?dataset_id=" + datasetId);
  expect(ranked.useRankedTaskSearch).toHaveBeenLastCalledWith(PRESETS.contributor.userId,
    expect.objectContaining({ datasetId, q: "" }), true);
  expect(screen.getByText("Benchmark: Messages")).toBeVisible();
  expect(datasets.fetchDataset).not.toHaveBeenCalled();
  expect(screen.getByRole("link", { name: "lab/messages" })).toHaveAttribute("href", "/benchmarks/" + datasetId);
  fireEvent.click(screen.getByRole("button", { name: "Search all benchmarks" }));
  expect(location.search).toBe("");
  expect(screen.queryByRole("article")).toBeNull();
  expect(ranked.useRankedTaskSearch).toHaveBeenLastCalledWith(PRESETS.contributor.userId, expect.anything(), false);
});

it("scopes the current global keyword by the matching publication", /** Switch from global to scoped by card. */ () => {
  mount();
  expect(screen.getByRole("link", { name: "Send mail" })).toHaveAttribute("href", "/tasks/" + hit.task_id);
  fireEvent.click(screen.getByRole("button", { name: "lab/messages" }));
  expect(location.search).toBe("?q=mail&dataset_id=" + datasetId);
  expect(ranked.useRankedTaskSearch).toHaveBeenLastCalledWith(PRESETS.contributor.userId,
    expect.objectContaining({ datasetId, q: "mail" }), true);
});

it("waits for Zero then shows live badges and measured runtime", /** Prevent a flash of stale fields. */ () => {
  const search = vi.mocked(ranked.useRankedTaskSearch).mockReturnValue({ ...page, isPending: true, items: [], total: undefined });
  const view = mount("?app_slug=mail&mcp=inbox&difficulty=easy&empirical_difficulty=hard&min_runtime_sec=10&max_runtime_sec=15");
  expect(search).toHaveBeenLastCalledWith(PRESETS.contributor.userId, expect.objectContaining({ filters: expect.objectContaining({
    appSlug: ["mail"], mcp: ["inbox"], difficulty: ["easy"], empiricalDifficulty: ["hard"], minRuntimeSec: 10, maxRuntimeSec: 15,
  }) }), true);
  expect(screen.queryByRole("article")).toBeNull();
  search.mockReturnValue({ ...page, items: [{
    ...hit, title: "Live title", mcps: ["live-inbox"], empirical_metrics: {
      source: "internal_ge", model_count: 2, mean_score: 0.25, difficulty_band: "hard", typical_runtime_sec: 15,
    },
  }] });
  view.rerender(<TaskSearchPage />);
  expect(screen.getByRole("link", { name: "Live title" })).toBeVisible();
  expect(screen.getByTitle("App: mail")).toBeVisible();
  expect(screen.getByTitle("Named MCP: live-inbox")).toBeVisible();
  expect(screen.getByText("Declared: easy")).toBeVisible();
  expect(screen.getByText("Empirical: hard")).toBeVisible();
  expect(screen.getByText("2 models · 25%")).toBeVisible();
  expect(screen.getByText(/Runtime 15/)).toBeVisible();
});

it("keeps focus and paging after withdrawal until the last window answers", /** A pending expansion cannot advance twice. */ () => {
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(1250);
  const withdrawn = { ...page, items: [], total: undefined, hasNextPage: true, fetchNextPage: vi.fn() };
  const search = vi.mocked(ranked.useRankedTaskSearch).mockReturnValue(withdrawn);
  const view = mount();
  const more = screen.getByRole("button", { name: "Load more tasks" });
  expect(screen.queryByRole("article")).toBeNull();
  expect(screen.queryByText(/tasks? found/)).toBeNull();
  more.focus();
  fireEvent.click(more);
  search.mockReturnValue({ ...withdrawn, isFetchingNextPage: true });
  view.rerender(<TaskSearchPage />);
  expect(more).toHaveFocus();
  expect(more).toHaveAttribute("aria-disabled", "true");
  expect(more).toHaveTextContent("Loading…");
  expect(screen.getByText(/No visible tasks/).closest("[aria-busy=true]")).toHaveStyle({ minHeight: "1250px" });
  fireEvent.click(more);
  expect(withdrawn.fetchNextPage).toHaveBeenCalledOnce();
  search.mockReturnValue({ ...withdrawn, items: [hit], isUnavailable: true });
  view.rerender(<TaskSearchPage />);
  expect(screen.getByRole("link", { name: "Send mail" })).toBeVisible();
  expect(more).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(withdrawn.refetch).toHaveBeenCalledOnce();
  search.mockReturnValue(page);
  view.rerender(<TaskSearchPage />);
  expect(screen.getByText("Send mail")).toBeVisible();
  expect(screen.getByText("1 task found")).toBeVisible();
  expect(more).not.toBeInTheDocument();
});
