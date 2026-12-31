import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as datasets from "@/data/dataset-client";
import * as api from "@/data/search-v2-client";
import * as replica from "@/data/search-v2-zero";
import { PRESETS, setIdentity } from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";

import TaskSearchPage from "./page";

const datasetId = "11111111-1111-4111-8111-111111111111";
const hit: api.TaskHit = {
  task_id: "22222222-2222-4222-8222-222222222222", digest: "sha256:a", score: 4,
  reason: { kind: "task", fields: ["keywords"] }, title: "Send mail", name: "send-mail",
  benchmark_id: datasetId, benchmark_name: "lab/messages", declared_difficulty: "easy",
  apps: ["mail"], mcps: ["inbox"], empirical_metrics: null, runtime: { runs: 3, median_seconds: 12 },
};
const page: api.RankedPage<api.TaskHit> = {
  items: [hit], total: 1, facets: { apps: { mail: 1 }, mcps: { inbox: 1 } }, next_cursor: null,
  revision: { binding: { manifest_digest: "sha256:rev", content_generation: 1, access_generation: 2 }, rebuild_reason: null },
};

/** Open the route with a fresh viewer cache and its event stream. */
function mount(query = "?q=mail") {
  history.replaceState(null, "", "/benchmarks/tasks" + query);
  return render(<TaskSearchPage />, { wrapper: liveWrapper().Wrapper });
}

beforeEach(/** Start with a signed-in account and the HTTP display fallback. */ () => {
  installFakeEventSource();
  setIdentity(PRESETS.contributor);
  vi.spyOn(api, "searchTasks").mockResolvedValue(page);
  vi.spyOn(replica, "useZeroRankedTasks").mockReturnValue({ status: "unavailable", items: [] });
  vi.spyOn(datasets, "fetchDataset").mockResolvedValue({
    id: datasetId, name: "lab/messages", org: "lab", version: "1", taskCount: 1, scoredRunCount: 0,
    licenseExpression: null, sourceRevision: null, description: null, sourcePublishedAt: null, derived: false,
    provenance: {
      sourceUpstream: "lab/messages", sourceRevisionKind: "tag", sourceRevisionValue: "v1", sourceDigest: null,
      converterName: "converter", converterVersion: "1", harborVersion: "1", licenseExpression: "MIT",
      licenseSource: null, notices: [], createdAt: "2026-01-01T00:00:00Z",
    },
  });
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
  expect(api.searchTasks).not.toHaveBeenCalled();
  expect(datasets.fetchDataset).not.toHaveBeenCalled();
  const app = screen.getByLabelText("App");
  fireEvent.change(app, { target: { value: "mail" } });
  fireEvent.keyDown(app, { key: "Enter" });
  expect(api.searchTasks).toHaveBeenCalledWith(expect.objectContaining({ appSlug: ["mail"], datasetId: null }), expect.anything());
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
  expect(api.searchTasks).not.toHaveBeenCalled();
  act(/** Navigate to a searchable keyword. */ () => {
    history.replaceState(null, "", "/benchmarks/tasks?q=" + encodeURIComponent(keyword));
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
  expect(api.searchTasks).toHaveBeenCalledWith(expect.objectContaining({ q: keyword }), expect.anything());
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

it("opens a scoped search without keywords and returns to the idle global page", /** Scope alone should fetch. */ async () => {
  mount("?dataset_id=" + datasetId);
  expect(api.searchTasks).toHaveBeenCalledWith(expect.objectContaining({ datasetId, q: undefined }), expect.anything());
  expect(await screen.findByText("Benchmark: Messages")).toBeVisible();
  expect(await screen.findByRole("link", { name: "lab/messages" })).toHaveAttribute("href", "/benchmarks/" + datasetId);
  fireEvent.click(screen.getByRole("button", { name: "Search all benchmarks" }));
  expect(location.search).toBe("");
  expect(screen.queryByRole("article")).toBeNull();
  expect(api.searchTasks).toHaveBeenCalledTimes(1);
});

it("shows public HTTP hits and scopes a visitor's keyword without opening a ranked Zero view", /** Switch from global to scoped by card. */ async () => {
  setIdentity({ ...PRESETS.contributor, userId: "" });
  mount();
  expect(api.searchTasks).toHaveBeenCalledWith(expect.objectContaining({ q: "mail", datasetId: null }), expect.anything());
  expect(await screen.findByRole("link", { name: "Send mail" })).toHaveAttribute("href", "/tasks/" + hit.task_id);
  fireEvent.click(screen.getByRole("button", { name: "lab/messages" }));
  expect(location.search).toBe("?q=mail&dataset_id=" + datasetId);
  expect(replica.useZeroRankedTasks).not.toHaveBeenCalled();
});

it("waits for Zero then shows live badges and measured runtime", /** Prevent a flash of stale HTTP fields. */ async () => {
  const display = vi.mocked(replica.useZeroRankedTasks).mockReturnValue({ status: "pending", items: [] });
  const view = mount("?app_slug=mail&mcp=inbox&difficulty=easy&empirical_difficulty=hard&min_runtime_sec=10");
  expect(api.searchTasks).toHaveBeenCalledWith(expect.objectContaining({
    appSlug: ["mail"], mcp: ["inbox"], difficulty: ["easy"], empiricalDifficulty: ["hard"], minRuntimeSec: 10,
  }), expect.anything());
  await waitFor(/** Wait for the ranked version to reach the display reader. */ () =>
    expect(display).toHaveBeenCalledWith(PRESETS.contributor.userId, [hit]));
  expect(screen.queryByRole("article")).toBeNull();
  display.mockReturnValue({ status: "live", items: [{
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

const survivor = { ...hit, task_id: "33333333-3333-4333-8333-333333333333", title: "Survivor", digest: "sha256:b" };

it("keeps paging after complete withdrawal and counts only survivors at the end", /** Never recover a withdrawn row from HTTP. */ async () => {
  vi.mocked(api.searchTasks).mockResolvedValueOnce({ ...page, total: 2, next_cursor: "more" })
    .mockResolvedValueOnce({ ...page, items: [survivor], total: 2 });
  vi.mocked(replica.useZeroRankedTasks).mockImplementation(/** Withdraw the first page. */ (_, hits) => ({
    status: "withdrawn", items: hits.slice(1),
  }));
  mount();
  expect(api.searchTasks).toHaveBeenCalled();
  const more = await screen.findByRole("button", { name: "Load more tasks" });
  expect(screen.queryByRole("article")).toBeNull();
  expect(screen.queryByText(/tasks? found/)).toBeNull();
  fireEvent.click(more);
  expect(await screen.findByText("Survivor")).toBeVisible();
  expect(screen.getByText("1 task found")).toBeVisible();
  expect(screen.queryByText("Send mail")).toBeNull();
});

it("keeps the task pager focused and reserves the loaded height while Zero checks the final page", /** Hide both HTTP hits. */ async () => {
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockReturnValue(1250);
  vi.mocked(api.searchTasks).mockResolvedValueOnce({ ...page, total: 2, next_cursor: "more" })
    .mockResolvedValueOnce({ ...page, total: 2, items: [survivor] });
  const display = vi.mocked(replica.useZeroRankedTasks).mockImplementation(/** Hold the expanded listener. */ (_, hits) =>
    hits.length === 1 ? { status: "live", items: [{ ...hit, title: "Live mail" }] } : { status: "pending", items: [] });
  const view = mount();
  const more = await screen.findByRole("button", { name: "Load more tasks" });
  expect(screen.getByText("Live mail")).toBeVisible();
  more.focus();
  fireEvent.click(more);
  await waitFor(/** Wait for the second HTTP page. */ () => expect(display).toHaveBeenCalledWith(PRESETS.contributor.userId, [hit, survivor]));
  expect(more).toHaveFocus();
  expect(more).toHaveAttribute("aria-disabled", "true");
  expect(more).toHaveTextContent("Loading…");
  expect(screen.getByText("Loading tasks…").closest("[aria-busy=true]")).toHaveStyle({ minHeight: "1250px" });
  expect(screen.queryByRole("article")).toBeNull();
  fireEvent.click(more);
  expect(api.searchTasks).toHaveBeenCalledTimes(2);
  display.mockReturnValue({ status: "withdrawn", items: [survivor] });
  view.rerender(<TaskSearchPage />);
  expect(screen.getByText("Survivor")).toBeVisible();
  expect(more).not.toBeInTheDocument();
});

it("keeps withdrawals across disconnect, append and remount until an identical HTTP refresh", /** Preserve the cached viewer's exclusion. */ async () => {
  const first = { ...page, total: 3, items: [hit, survivor], next_cursor: "more" };
  const last = { ...page, total: 3, items: [{ ...hit, task_id: "44444444-4444-4444-8444-444444444444", title: "Later" }] };
  vi.mocked(api.searchTasks).mockImplementation(/** Repeat the same two pages on refresh. */ async ({ cursor }) => cursor ? last : first);
  const display = vi.mocked(replica.useZeroRankedTasks).mockReturnValue({ status: "withdrawn", items: [survivor] });
  const { Wrapper, client } = liveWrapper();
  client.setDefaultOptions({ queries: { staleTime: Infinity, retry: false } });
  history.replaceState(null, "", "/benchmarks/tasks?q=mail");
  const view = render(<TaskSearchPage />, { wrapper: Wrapper });
  expect(await screen.findByText("Survivor")).toBeVisible();
  display.mockReturnValue({ status: "unavailable", items: [] });
  view.rerender(<TaskSearchPage />);
  expect(screen.queryByText("Send mail")).toBeNull();
  expect(screen.queryByText("3 tasks found")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Load more tasks" }));
  expect(await screen.findByText("Later")).toBeVisible();
  expect(screen.getByText("2 tasks found")).toBeVisible();
  view.unmount();
  render(<TaskSearchPage />, { wrapper: Wrapper });
  expect(screen.getByText("Survivor")).toBeVisible();
  expect(screen.queryByText("Send mail")).toBeNull();
  act(/** Switch to a separate viewer's search. */ () => setIdentity(PRESETS.lab));
  expect(await screen.findByText("Send mail")).toBeVisible();
  act(/** Return to the original cached pages. */ () => setIdentity(PRESETS.contributor));
  expect(screen.getByText("Later")).toBeVisible();
  expect(screen.queryByText("Send mail")).toBeNull();
  await act(/** Revalidate the cached search. */ async () => { await client.refetchQueries({ queryKey: ["search-v2"] }); });
  expect(await screen.findByText("Send mail")).toBeVisible();
  expect(screen.getByText("3 tasks found")).toBeVisible();
});

it("keeps restored task versions visible offline until Zero withdraws them again", /** Follow one cached page across replica changes. */ async () => {
  const items = [hit, survivor];
  vi.mocked(api.searchTasks).mockResolvedValue({ ...page, items, total: 2 });
  const display = vi.mocked(replica.useZeroRankedTasks).mockReturnValue({ status: "withdrawn", items: [] });
  const view = mount();
  /** Deliver the next replica answer without refreshing HTTP. */
  function update(status: replica.RankedDisplay<api.TaskHit>["status"], visible: api.TaskHit[] = []) {
    display.mockReturnValue({ status, items: visible });
    view.rerender(<TaskSearchPage />);
  }
  expect(await screen.findByText("0 tasks found")).toBeVisible();
  update("withdrawn", [survivor]);
  expect(screen.getByText("Survivor")).toBeVisible();
  update("unavailable");
  expect(screen.getByText("Survivor")).toBeVisible();
  expect(screen.queryByText("Send mail")).toBeNull();
  expect(screen.getByText("1 task found")).toBeVisible();
  update("live", items);
  update("unavailable");
  expect(screen.getByText("Send mail")).toBeVisible();
  expect(screen.getByText("2 tasks found")).toBeVisible();
  update("withdrawn", [hit]);
  update("pending");
  expect(screen.queryByRole("article")).toBeNull();
  update("unavailable");
  expect(screen.getByText("Send mail")).toBeVisible();
  expect(screen.queryByText("Survivor")).toBeNull();
  expect(screen.getByText("1 task found")).toBeVisible();
});

it("clears cached cards on access failure", /** Reject the continuation after showing page one. */ async () => {
  vi.mocked(api.searchTasks).mockResolvedValueOnce({ ...page, total: 2, next_cursor: "more" })
    .mockRejectedValue(new api.RankedSearchError("Access denied", 401, "unauthorized"));
  mount();
  expect(api.searchTasks).toHaveBeenCalled();
  expect(await screen.findByText("Send mail")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Load more tasks" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Access denied");
  expect(screen.queryByRole("article")).toBeNull();
  expect(screen.queryByText("Load more tasks")).toBeNull();
});

it.each([[400, "invalid_cursor"], [409, "stale_cursor"]] as const)("restarts paging on %i", /** Exercise the recovery notice and replacement page. */ async (status, code) => {
  vi.mocked(api.searchTasks).mockResolvedValueOnce({ ...page, total: 2, next_cursor: "bad" })
    .mockRejectedValueOnce(new api.RankedSearchError("Restart", status, code))
    .mockResolvedValue({ ...page, items: [], total: 0, facets: {} });
  mount();
  expect(api.searchTasks).toHaveBeenCalled();
  fireEvent.click(await screen.findByRole("button", { name: "Load more tasks" }));
  expect(await screen.findByRole("status")).toHaveTextContent("restarted from page 1");
  expect(await screen.findByText("0 tasks found")).toBeVisible();
  expect(vi.mocked(api.searchTasks).mock.calls.map(/** Read each requested page. */ ([query]) => query.cursor)).toEqual([null, "bad", null]);
});

it("offers retry on a missing index and recovers on an SSE wake", /** Refresh the same selection when a pair loads. */ async () => {
  const unavailable = new api.RankedSearchError("No index", 503, "search_unavailable");
  vi.mocked(api.searchTasks).mockRejectedValue(unavailable);
  mount();
  expect(api.searchTasks).toHaveBeenCalled();
  expect(await screen.findByRole("alert")).toHaveTextContent("temporarily unavailable");
  expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
  await waitFor(/** Observe the subscription. */ () => expect(streamSubjects()).toContain("search_v2"));
  act(/** Establish live delivery. */ () => markReady());
  vi.mocked(api.searchTasks).mockResolvedValue(page);
  act(/** Publish a new search revision. */ () => emitChange(["search_v2"]));
  expect(await screen.findByText("Send mail")).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
});
