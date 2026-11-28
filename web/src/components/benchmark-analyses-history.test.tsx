import { FIRST, mount, openAnalyze } from "./benchmark-analyze.test-support";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { fetchBenchmarkAnalyses, type Analysis } from "@/data/analyses-client";
import { emitChange, installFakeEventSource, streamSubjects } from "@/lib/live-events.test-support";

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
  expect(within(section).getAllByText("ready")[0].className).toContain("text-ok");
  const links = within(section).getAllByRole("link", { name: "Open" });
  expect(links.map((link) => link.getAttribute("href"))).toEqual([
    `/benchmarks/analyses/${drifted}`,
    `/benchmarks/analyses/${pooled}`,
  ]);
  for (const link of links) {
    expect(link.className).toContain("border");
  }
});

it("shows an alert when initial load of benchmark analyses fails", async () => {
  vi.mocked(fetchBenchmarkAnalyses).mockRejectedValue(new Error("history unavailable"));
  mount("custom");
  await openAnalyze();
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
  await user.click(within(section).getByRole("button", { name: "Load more" }));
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
  expect(within(section).getAllByRole("link", { name: "Open" })).toHaveLength(25);

  await user.click(within(section).getByRole("button", { name: "Load more" }));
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
