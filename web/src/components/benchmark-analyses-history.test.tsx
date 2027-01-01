import { expectColumnHeaders, FIRST, mount, openAnalyze } from "./benchmark-analyze.test-support";
import { QueryClient } from "@tanstack/react-query";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { benchmarkAnalysesKey, deleteAnalysis, fetchBenchmarkAnalyses, previewAnalysisDeletion, type Analysis } from "@/data/analyses-client";
import { PRESETS, setIdentity } from "@/lib/identity-store";
import { emitChange, installFakeEventSource, markReady, streamSubjects } from "@/lib/live-events.test-support";

/** One saved analysis entry as `GET /analyses?custom_benchmark_id=` returns it. */
function saved(overrides: Partial<Analysis> & { analysisId: string }): Analysis {
  return {
    targetKind: "jobs",
    roundId: null,
    roundRevision: null,
    currentRevision: null,
    stale: false,
    groupId: null,
    jobIds: ["job-1"],
    trialIds: ["trial-1"],
    status: "ready",
    agent: "codex",
    error: null,
    canCancel: false,
    canDelete: true,
    tokens: null,
    fileCount: 5,
    producer: "run-analysis@0.19.0",
    model: "openai/gpt-6",
    author: "Dev Admin",
    createdAt: "2026-11-17T20:08:03Z",
    ...overrides,
  };
}

it("lists drifted jobs and pooled run-group analyses on a custom benchmark with button-styled links and no count", async () => {
  const drifted = "32551298-a9fa-4b2c-9caa-84689608d40a";
  const pooled = "363c76d5-7700-4a84-b94b-161d387ec141";
  vi.mocked(fetchBenchmarkAnalyses).mockResolvedValue([
    saved({ analysisId: drifted, targetKind: "jobs", createdAt: "2026-10-19T17:14:41Z" }),
    saved({ analysisId: pooled, targetKind: "run_group", groupId: "6596d796-0000-4000-8000-000000000000", jobIds: [], trialIds: [], createdAt: "2026-10-15T12:00:00Z" }),
  ]);

  const user = userEvent.setup();
  mount("custom");
  await openAnalyze();

  const summary = await screen.findByText("All analyses of this benchmark");
  expect(summary.textContent).toBe("All analyses of this benchmark");
  expect(summary.className).toContain("border");
  await user.click(summary);
  const section = summary.closest("details")!;
  expect((await within(section).findAllByText("ready"))[0].className).toContain("text-ok");
  const links = within(section).getAllByRole("link", { name: "Open" });
  expectColumnHeaders(links[0], ["Started", "Target", "Plugin", "Model", "Status", "Actions"]);
  expect(links.map((link) => link.getAttribute("href"))).toEqual([
    `/benchmarks/analyses/${drifted}`,
    `/benchmarks/analyses/${pooled}`,
  ]);
  for (const link of links) {
    expect(link).toHaveClass("h-6", "rounded-full", "bg-default", "text-text");
    expect(link).not.toHaveClass("border");
  }
});

it("shows an alert when initial load of benchmark analyses fails", async () => {
  vi.mocked(fetchBenchmarkAnalyses).mockRejectedValue(new Error("history unavailable"));
  mount("custom");
  await openAnalyze();
  await userEvent.setup().click(screen.getByText("All analyses of this benchmark"));
  const initialAlert = await screen.findByRole("alert");
  expect(initialAlert.textContent).toContain("history unavailable");
});

it("shows an alert when Load more fails for benchmark analyses", async () => {
  const page1 = Array.from({ length: 26 }, (_, index) =>
    saved({
      analysisId: `11111111-1111-4111-8111-${String(index + 1).padStart(12, "0")}`,
      createdAt: `2026-11-${String(28 - Math.floor(index / 2)).padStart(2, "0")}T${String(23 - (index % 2)).padStart(2, "0")}:00:00Z`,
    }),
  );
  vi.mocked(fetchBenchmarkAnalyses)
    .mockResolvedValueOnce(page1)
    .mockRejectedValueOnce(new Error("page two failed"));

  const user = userEvent.setup();
  mount("dataset");
  await openAnalyze();
  const summary = await screen.findByText("All analyses of this benchmark");
  await user.click(summary);
  const section = summary.closest("details")!;
  await user.click(await within(section).findByRole("button", { name: "Load more" }));
  await waitFor(() =>
    expect(within(section).getByRole("alert").textContent).toContain("page two failed"),
  );
});

it("lists dataset jobs and older round analyses and loads more via cursor without a count", async () => {
  const page1 = Array.from({ length: 26 }, (_, index) =>
    saved({
      analysisId: `00000000-0000-4000-8000-${String(index + 1).padStart(12, "0")}`,
      targetKind: index === 0 ? "jobs" : "round",
      createdAt: `2026-11-${String(28 - Math.floor(index / 2)).padStart(2, "0")}T${String(23 - (index % 2)).padStart(2, "0")}:00:00Z`,
    }),
  );
  const older = saved({
    analysisId: "99999999-9999-4999-8999-999999999999",
    targetKind: "round",
    createdAt: "2026-10-01T00:00:00Z",
  });
  vi.mocked(fetchBenchmarkAnalyses)
    .mockResolvedValueOnce(page1)
    .mockResolvedValueOnce([older]);

  const user = userEvent.setup();
  mount("dataset");
  await openAnalyze();

  const summary = await screen.findByText("All analyses of this benchmark");
  await user.click(summary);
  const section = summary.closest("details")!;
  expect(await within(section).findAllByRole("link", { name: "Open" })).toHaveLength(25);
  const viewport = within(section).getByRole("table").closest<HTMLElement>(".overflow-auto");
  expect(viewport).toHaveAccessibleName("Benchmark analyses");
  expect(viewport).toHaveAttribute("tabindex", "0");

  await user.click(await within(section).findByRole("button", { name: "Load more" }));
  await waitFor(() =>
    expect(within(section).getAllByRole("link", { name: "Open" })).toHaveLength(26),
  );
  expect(fetchBenchmarkAnalyses).toHaveBeenNthCalledWith(
    2,
    { kind: "dataset", id: FIRST },
    { limit: 26, cursor: `${page1[24].createdAt}|${page1[24].analysisId}` },
    expect.anything(),
  );
  expect(within(section).queryByRole("button", { name: "Load more" })).toBeNull();
  expect(within(viewport!).getAllByRole("link", { name: "Open" })).toHaveLength(26);
});

it("updates the benchmark analysis list via live subjects without a timer", async () => {
  installFakeEventSource();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    const queuedId = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
    vi.mocked(fetchBenchmarkAnalyses).mockResolvedValue([
      saved({ analysisId: queuedId, status: "queued" }),
    ]);

    mount("custom", undefined, undefined, true);
    await openAnalyze();
    const summary = await screen.findByText("All analyses of this benchmark");
    await userEvent.setup({ advanceTimers: vi.advanceTimersByTime }).click(summary);
    await act(async () => { markReady(); });
    await within(summary.closest("details")!).findByText("queued");
    const readsBefore = vi.mocked(fetchBenchmarkAnalyses).mock.calls.length;

    await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
    expect(fetchBenchmarkAnalyses).toHaveBeenCalledTimes(readsBefore);

    const subjects = streamSubjects();
    expect(subjects).toContain(`analysis:${queuedId}`);
    expect(subjects).toContain("user:dev-contributor");
    expect(subjects).toContain(`benchmark_analyses:${FIRST}`);

    vi.mocked(fetchBenchmarkAnalyses).mockResolvedValue([
      saved({ analysisId: queuedId, status: "ready" }),
    ]);
    await act(async () => { emitChange([`analysis:${queuedId}`]); });
    await waitFor(() => expect(fetchBenchmarkAnalyses).toHaveBeenCalledTimes(readsBefore + 1));

    const otherAuthorReport = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
    vi.mocked(fetchBenchmarkAnalyses).mockResolvedValue([
      saved({ analysisId: otherAuthorReport, author: "Another User", status: "ready" }),
      saved({ analysisId: queuedId, status: "ready" }),
    ]);
    await act(async () => { emitChange([`benchmark_analyses:${FIRST}`]); });
    await waitFor(() => expect(fetchBenchmarkAnalyses).toHaveBeenCalledTimes(readsBefore + 2));

    vi.mocked(fetchBenchmarkAnalyses).mockResolvedValue([
      saved({ analysisId: queuedId, status: "ready" }),
    ]);
    await act(async () => { emitChange([`benchmark_analyses:${FIRST}`]); });
    await waitFor(() => expect(fetchBenchmarkAnalyses).toHaveBeenCalledTimes(readsBefore + 3));
  } finally {
    vi.useRealTimers();
  }
});

it.each(["custom", "dataset"] as const)("reads %s benchmark history only while expanded", async kind => {
  installFakeEventSource();
  vi.mocked(fetchBenchmarkAnalyses).mockResolvedValue([]);
  mount(kind, undefined, undefined, true);
  await openAnalyze();
  await act(async () => { markReady(); });
  expect(fetchBenchmarkAnalyses).not.toHaveBeenCalled();

  const user = userEvent.setup();
  const summary = screen.getByText("All analyses of this benchmark");
  expect(summary.closest("details")!.open).toBe(false);
  await user.click(summary);
  await act(async () => { markReady(); });
  expect(await screen.findByText("No analyses yet.")).toHaveClass("text-warn");
  expect(screen.getByText("No analyses yet.")).toBeVisible();
  expect(fetchBenchmarkAnalyses).toHaveBeenCalledTimes(1);

  await user.click(summary);
  await act(async () => { emitChange([`benchmark_analyses:${FIRST}`]); });
  expect(fetchBenchmarkAnalyses).toHaveBeenCalledTimes(1);
  vi.mocked(fetchBenchmarkAnalyses).mockResolvedValue([saved({ analysisId: FIRST })]);
  await user.click(summary);
  expect(await within(summary.closest("details")!).findByRole("link", { name: "Open" })).toHaveAttribute("href", `/benchmarks/analyses/${FIRST}`);
  expect(fetchBenchmarkAnalyses).toHaveBeenCalledTimes(2);
});

it("hides cached history on refusal and recovers on Refresh", async () => {
  const entry = saved({ analysisId: FIRST });
  vi.mocked(fetchBenchmarkAnalyses).mockResolvedValue([entry]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  mount("custom", client, PRESETS.contributor);
  await openAnalyze();
  const user = userEvent.setup();
  const summary = screen.getByText("All analyses of this benchmark");
  await user.click(summary);
  const history = within(summary.closest("details")!);
  expect(await history.findByRole("link", { name: "Open" })).toBeVisible();
  const refresh = screen.getByRole("button", { name: "Refresh" });
  vi.mocked(fetchBenchmarkAnalyses).mockRejectedValueOnce(Object.assign(new Error("Access denied"), { status: 403 }));
  await user.click(refresh);
  expect(await history.findByRole("alert")).toHaveTextContent("Access denied");
  expect(history.queryByRole("link")).toBeNull();
  const key = benchmarkAnalysesKey(PRESETS.contributor.userId, { kind: "custom", id: FIRST });
  act(() => { client.setQueryData(key, { pages: [[entry]], pageParams: [undefined] }); });
  await waitFor(() => expect(history.queryByRole("alert")).toBeNull());
  expect(history.queryByRole("link")).toBeNull();
  expect(history.queryByText("No analyses yet.")).toBeNull();
  await user.click(refresh);
  expect(await history.findByRole("link", { name: "Open" })).toHaveAttribute("href", `/benchmarks/analyses/${FIRST}`);
});

it("closes history when the viewer changes and reads the new viewer's reports on opening", async () => {
  vi.mocked(fetchBenchmarkAnalyses).mockResolvedValueOnce([saved({ analysisId: FIRST })]).mockResolvedValue([]);
  mount("dataset");
  await openAnalyze();
  const user = userEvent.setup();
  const label = "All analyses of this benchmark";
  await user.click(screen.getByText(label));
  expect(await within(screen.getByText(label).closest("details")!).findByRole("link", { name: "Open" })).toBeVisible();
  act(() => setIdentity(PRESETS.admin));
  const summary = screen.getByText(label);
  expect(summary.closest("details")!.open).toBe(false);
  expect(fetchBenchmarkAnalyses).toHaveBeenCalledTimes(1);
  await user.click(summary);
  expect(await screen.findByText("No analyses yet.")).toBeVisible();
  expect(fetchBenchmarkAnalyses).toHaveBeenCalledTimes(2);
});

it("updates an open list after deleting the last saved analysis", async () => {
  vi.mocked(fetchBenchmarkAnalyses).mockResolvedValueOnce([saved({ analysisId: FIRST })]).mockResolvedValue([]);
  vi.mocked(previewAnalysisDeletion).mockResolvedValue({ analysisIds: [FIRST], previewToken: "token", comparisons: 0, clearedFollowups: 0 });
  vi.mocked(deleteAnalysis).mockResolvedValue([FIRST]);
  mount("custom");
  await openAnalyze();
  const user = userEvent.setup();
  const summary = screen.getByText("All analyses of this benchmark");
  await user.click(summary);
  const history = within(summary.closest("details")!);
  await user.click(await history.findByRole("button", { name: /Actions for analysis/ }));
  await user.click(screen.getByRole("menuitem", { name: "Delete analysis…" }));
  await user.click(await history.findByRole("button", { name: "Delete analysis" }));
  expect(deleteAnalysis).toHaveBeenCalledWith(FIRST, "token");
  expect(await history.findByText("No analyses yet.")).toBeVisible();
  expect(history.queryByRole("link")).toBeNull();
});
