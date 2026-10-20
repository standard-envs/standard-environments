import { FIRST, LOW_ROW, mount, synced, XHIGH_ROW } from "./benchmark-analyze.test-support";
import { QueryClient } from "@tanstack/react-query";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, onTestFinished, vi } from "vitest";
import { fetchAnalyses, fetchAnalysis, fetchAnalysisFile } from "@/data/analyses-client";
import { fetchCustomBenchmarkJson } from "@/data/custom-benchmarks-client";
import { fetchTrialSetObservability, ObservabilitySizeError } from "@/data/run-observability";
import { comparisonReplica, comparisonRow, COMPARISON_CANDIDATE } from "@/lib/zero-comparison.test-support";
import groupPage from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import groupsSummary from "@/data/__fixtures__/code-review-leaderboard-groups-summary.json";
import { BenchmarkAnalyze } from "./benchmark-analyze";

/** Keep cold subscription fallback pending while testing an already-ready document. */
function holdColdFallback() {
  const realSetTimeout = globalThis.setTimeout;
  const timers = vi.spyOn(globalThis, "setTimeout").mockImplementation(((handler: () => void, delay?: number, ...rest: unknown[]) => {
    if (delay === 750) return 0;
    return realSetTimeout(handler, delay, ...rest);
  }) as unknown as typeof setTimeout);
  onTestFinished(() => { timers.mockRestore(); });
}

/** A ready document may omit an oversized snapshot; REST must surface that explicit refusal. */
it.each(["default", "model row", "run"])("shows omitted on-page %s Metrics size refusals before the cold-read timeout", async (kind) => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  holdColdFallback();
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const runId = xhigh.evidence[0].group_id;
  const candidateId = kind === "run" ? `${XHIGH_ROW}/run:${runId}` : XHIGH_ROW;
  const trials = xhigh.evidence.filter((item) => kind !== "run" || item.group_id === runId).map((item) => item.trial_id).sort();
  window.history.replaceState(null, "", `/?view=analyze${kind === "default" ? "" : `&compare=${encodeURIComponent(candidateId)}`}`);
  const refusal = new ObservabilitySizeError();
  const original = vi.mocked(fetchTrialSetObservability).getMockImplementation()!;
  vi.mocked(fetchTrialSetObservability).mockRejectedValue(refusal);
  onTestFinished(() => { vi.mocked(fetchTrialSetObservability).mockImplementation(original); });
  const replica = comparisonReplica((args) => {
    const row = comparisonRow(args, 120, 81, 1, "dev-contributor");
    return { ...row, document: { ...row.document, metrics: {} } };
  });
  synced.zero = replica;
  mount("custom");
  expect((await screen.findAllByText(refusal.message)).length).toBeGreaterThan(0);
  expect(fetchTrialSetObservability).toHaveBeenCalledExactlyOnceWith(candidateId, trials, expect.any(AbortSignal));
  expect(fetchCustomBenchmarkJson).not.toHaveBeenCalled();
  expect(fetchAnalyses).not.toHaveBeenCalled();
  expect(fetchAnalysisFile).not.toHaveBeenCalled();
  expect(replica.requests.at(-1)?.candidateIds).toEqual(kind === "default" ? null : [candidateId]);
});

/** A warm replica replaces rows and indexed metrics even when every replaced GET is stalled. */
it("renders bare Analyze from a ready synced page and streams numeric updates without REST refetch", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze");
  const replica = comparisonReplica((args) => comparisonRow(args, 120, 81, 1, "dev-contributor"));
  synced.zero = replica;
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(() => new Promise(() => {}));
  vi.mocked(fetchTrialSetObservability).mockImplementation(() => new Promise(() => {}));
  mount("custom");
  expect(await screen.findByLabelText("Leaderboard group")).toHaveValue(groupsSummary.groups[0].group_id);
  expect(await screen.findByText("Input tokens (includes cache): 120 (1/1 complete)")).toBeInTheDocument();
  expect(screen.getByText("Output tokens: 0 (1/1 complete)")).toBeInTheDocument();
  expect(screen.getByText("Reported cost subtotal ($): Unknown (0/1 complete)")).toBeInTheDocument();
  expect(screen.getByText(/of 81/)).toBeInTheDocument();
  expect(fetchCustomBenchmarkJson).not.toHaveBeenCalled();
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
  expect(replica.requests).toHaveLength(1);
  expect(replica.requests[0].candidateIds).toBeNull();
  expect(new URLSearchParams(window.location.search).has("compare")).toBe(false);
  act(() => replica.publish((args) => ({ ...comparisonRow(args, 120, 81, 1, "dev-contributor"), generation: 2 })));
  expect(screen.getByText("Input tokens (includes cache): 120 (1/1 complete)")).toBeInTheDocument();
  act(() => replica.publish((args) => comparisonRow(args, 240, 82, 2, "dev-contributor")));
  expect(screen.getByText("Input tokens (includes cache): 120 (1/1 complete)")).toBeInTheDocument();
  expect(await screen.findByText("Input tokens (includes cache): 240 (1/1 complete)")).toBeInTheDocument();
  expect(screen.getByText(/of 82/)).toBeInTheDocument();
  expect(fetchCustomBenchmarkJson).not.toHaveBeenCalled();
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
  act(() => replica.publish(() => undefined));
  expect(screen.queryByText("Input tokens (includes cache): 240 (1/1 complete)")).not.toBeInTheDocument();
  expect(screen.queryByText(/of 82/)).not.toBeInTheDocument();
  await waitFor(() => expect(fetchCustomBenchmarkJson).toHaveBeenCalled());
});

/** An explicit supported selection is the same bounded key in the subscription and Metrics projector. */
it("projects explicitly selected synced Metrics without calling trial observability", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", `/?view=analyze&compare=${COMPARISON_CANDIDATE}`);
  const replica = comparisonReplica((args) => comparisonRow(args, 300, 81, 1, "dev-contributor"));
  synced.zero = replica;
  mount("custom");
  expect(await screen.findByText("Input tokens (includes cache): 300 (1/1 complete)")).toBeInTheDocument();
  expect(replica.requests.some((args) => JSON.stringify(args.candidateIds) === JSON.stringify([COMPARISON_CANDIDATE]))).toBe(true);
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
});

/** Choosing another row keeps its authorized page visible while only the new metrics selection warms. */
it("retains the synced page through a cold selection and replaces only selected Metrics", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze");
  const replica = comparisonReplica((args) => args.candidateIds === null ? comparisonRow(args, 120, 81, 1, "dev-contributor") : undefined);
  synced.zero = replica;
  const mounted = mount("custom");
  expect(await screen.findByText("Input tokens (includes cache): 120 (1/1 complete)")).toBeInTheDocument();
  window.history.replaceState(null, "", `/?view=analyze&compare=${LOW_ROW}`);
  mounted.rerender(<BenchmarkAnalyze source={{ kind: "custom", id: FIRST }} hasPrompts />);
  expect(screen.getByRole("table", { name: "Model rows" })).toBeInTheDocument();
  expect(screen.getByText(/of 81/)).toBeInTheDocument();
  expect(fetchCustomBenchmarkJson).not.toHaveBeenCalled();
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
  act(() => replica.publish((args) => {
    const row = comparisonRow(args, args.candidateIds === null ? 120 : 360, 81, 2, "dev-contributor");
    return args.candidateIds === null ? row : { ...row, document: { ...row.document,
      metrics: { [LOW_ROW]: row.document.metrics[COMPARISON_CANDIDATE] } } };
  }));
  expect(await screen.findByText("Input tokens (includes cache): 360 (1/1 complete)")).toBeInTheDocument();
  expect(screen.queryByText("Input tokens (includes cache): 120 (1/1 complete)")).not.toBeInTheDocument();
  expect(screen.getByRole("table", { name: "Model rows" })).toBeInTheDocument();
  expect(screen.getByText(/of 81/)).toBeInTheDocument();
  expect(fetchCustomBenchmarkJson).not.toHaveBeenCalled();
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
});

/** A ready page without a retained selection's snapshot must load its exact evidence through REST. */
it.each(["model row", "run"])("loads retained off-page %s Metrics before the cold-read timeout", async (kind) => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const low = groupPage.items.find((row) => row.configuration.reasoning_effort === "low")!;
  const runId = xhigh.evidence[0].group_id;
  const candidateId = kind === "run" ? `${XHIGH_ROW}/run:${runId}` : XHIGH_ROW;
  const trials = xhigh.evidence.filter((item) => kind !== "run" || item.group_id === runId).map((item) => item.trial_id).sort();
  holdColdFallback();
  const original = vi.mocked(fetchTrialSetObservability).getMockImplementation()!;
  vi.mocked(fetchTrialSetObservability).mockImplementation(async (_id, trialIds) => ({ schema: 1, extractor_version: 1, scope: "indexed", executions: trialIds.map((trial) => ({
    execution_id: trial, trial_id: trial, task_id: FIRST, task_name: "org/task", capability: "Coding", harness: "codex", model: "gpt-6-luna", configuration: {},
    outcome: "scored", reward: 1, trace_status: "available", metrics: { input_tokens: { value: 7, source: "harbor", covered: 1, eligible: 1 } }, tools: {}, findings: {}, criteria: [],
  })) }));
  onTestFinished(() => { vi.mocked(fetchTrialSetObservability).mockImplementation(original); });
  const replica = comparisonReplica((args) => {
    const row = comparisonRow(args, 120, 51, 1, "dev-contributor");
    return { ...row, document: { ...row.document, page: { ...row.document.page, limit: 50,
      items: args.offset === 50 ? [low] : [xhigh], incomplete: [] }, metrics: {} } };
  });
  synced.zero = replica;
  const mounted = mount("custom");
  await userEvent.setup().click(within(await screen.findByRole("navigation", { name: "Model row pages" })).getByRole("button", { name: "Next" }));
  await screen.findByRole("checkbox", { name: "Select gpt-6-luna · codex@0.162.1 · low" });
  window.history.replaceState(null, "", `/?view=analyze&compare=${encodeURIComponent(candidateId)}`);
  mounted.rerender(<BenchmarkAnalyze source={{ kind: "custom", id: FIRST }} hasPrompts />);
  await waitFor(() => expect(fetchTrialSetObservability).toHaveBeenCalledWith(candidateId, trials, expect.any(AbortSignal)));
  expect(await screen.findByText(`Input tokens (includes cache): ${trials.length * 7} (${trials.length}/${trials.length} complete)`)).toBeInTheDocument();
  expect(fetchTrialSetObservability).toHaveBeenCalledTimes(1);
  expect(fetchCustomBenchmarkJson).not.toHaveBeenCalled();
  expect(replica.requests.at(-1)).toMatchObject({ offset: 50, candidateIds: [candidateId] });
});

/** A published generation invalidates visited offsets before they can feed Metrics or Task QA. */
it.each(["mounted", "first-seen"])("discards accumulated live pages when a new generation reaches a %s offset", async (transition) => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}`);
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const low = groupPage.items.find((row) => row.configuration.reasoning_effort === "low")!;
  let generation = 1;
  /** Publish the recorded rows at separate offsets, then drop the old first-page evidence. */
  const published = (args: Parameters<typeof comparisonRow>[0]) => {
    const row = comparisonRow(args, 120, 51, generation, "dev-contributor");
    return { ...row, updatedAt: generation * 1000 + (args.offset ?? 0), document: { ...row.document, page: { ...row.document.page, limit: 50,
      items: args.offset === 50 ? [low] : generation === 1 ? [xhigh] : [], incomplete: [] }, metrics: {} } };
  };
  const replica = comparisonReplica(published); synced.zero = replica;
  const user = userEvent.setup();
  mount("custom");
  if (transition === "first-seen") generation = 2;
  await user.click(within(await screen.findByRole("navigation", { name: "Model row pages" })).getByRole("button", { name: "Next" }));
  await screen.findByRole("checkbox", { name: "Select gpt-6-luna · codex@0.162.1 · low" });
  if (transition === "mounted") {
    expect(screen.queryByText("Load the remaining pages to resolve selected rows before updating the Task QA selection.")).not.toBeInTheDocument();
    act(() => { generation = 2; replica.publish(published); });
  }
  expect(await screen.findByText("Load the remaining pages to resolve selected rows before updating the Task QA selection.")).toBeInTheDocument();
  expect(new URL(window.location.href).searchParams.getAll("compare")).toContain(XHIGH_ROW);
  await user.click(within(screen.getByRole("navigation", { name: "Model row pages" })).getByRole("button", { name: "Previous" }));
  await waitFor(() => expect(new URL(window.location.href).searchParams.getAll("compare")).not.toContain(XHIGH_ROW));
});

/** Unavailable sources must invalidate visited pages before fresh REST pages resolve selections. */
it.each(["mounted", "first-seen"])("discards accumulated REST pages when a new unavailable source reaches a %s offset", async (transition) => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}`);
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const low = groupPage.items.find((row) => row.configuration.reasoning_effort === "low")!;
  const replacement = { ...low, configuration: { ...low.configuration, reasoning_effort: "max" } };
  let generation = 1;
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary
    : { ...groupPage, offset: path.includes("offset=50") ? 50 : 0, total: 51, limit: 50,
      items: path.includes("offset=50") ? [generation === 1 ? low : replacement] : generation === 1 ? [xhigh] : [], incomplete: [] });
  /** Publish an unavailable source with no prepared page or Metrics document. */
  const publication = (args: Parameters<typeof comparisonRow>[0]) => ({ ...comparisonRow(args, 120, 51, generation, "dev-contributor"), state: "unavailable", document: null, publishedGeneration: 0 });
  const replica = comparisonReplica(publication); synced.zero = replica;
  const user = userEvent.setup();
  mount("custom");
  await screen.findByRole("checkbox", { name: "Select gpt-6-luna · codex@0.162.1 · xhigh" });
  await waitFor(() => expect(fetchTrialSetObservability).toHaveBeenCalledTimes(1));
  vi.mocked(fetchTrialSetObservability).mockClear();
  if (transition === "first-seen") generation = 2;
  await user.click(within(screen.getByRole("navigation", { name: "Model row pages" })).getByRole("button", { name: "Next" }));
  if (transition === "mounted") {
    await screen.findByRole("checkbox", { name: "Select gpt-6-luna · codex@0.162.1 · low" });
    act(() => { generation = 2; replica.publish(publication); });
  }
  await screen.findByRole("checkbox", { name: "Select gpt-6-luna · codex@0.162.1 · max" });
  expect(await screen.findByText("Load the remaining pages to resolve selected rows before updating the Task QA selection.")).toBeInTheDocument();
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
  expect(new URL(window.location.href).searchParams.getAll("compare")).toContain(XHIGH_ROW);
  await user.click(within(screen.getByRole("navigation", { name: "Model row pages" })).getByRole("button", { name: "Previous" }));
  await waitFor(() => expect(new URL(window.location.href).searchParams.getAll("compare")).not.toContain(XHIGH_ROW));
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
});

/** A document behind the newest unavailable source cannot become retained page evidence. */
it("does not accumulate an older ready document under a newer unavailable source", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}`);
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const low = groupPage.items.find((row) => row.configuration.reasoning_effort === "low")!;
  let unavailable = false;
  /** Keep the page subscription behind the selected read's unavailable source version. */
  const publication = (args: Parameters<typeof comparisonRow>[0]) => {
    const row = comparisonRow(args, 120, 51, 1, "dev-contributor");
    return unavailable && args.candidateIds !== null ? { ...row, sourceVersion: 2, state: "unavailable", document: null, publishedGeneration: 0 }
      : { ...row, document: { ...row.document, page: { ...row.document.page, limit: 50, items: args.offset === 50 ? [low] : [xhigh], incomplete: [] }, metrics: {} } };
  };
  const replica = comparisonReplica(publication); synced.zero = replica;
  const user = userEvent.setup();
  mount("custom");
  await user.click(within(await screen.findByRole("navigation", { name: "Model row pages" })).getByRole("button", { name: "Next" }));
  await screen.findByRole("checkbox", { name: "Select gpt-6-luna · codex@0.162.1 · low" });
  act(() => { unavailable = true; replica.publish(publication); });
  await screen.findByText("Load the remaining pages to resolve selected rows before updating the Task QA selection.");
  expect(screen.getByRole("checkbox", { name: "Select gpt-6-luna · codex@0.162.1 · low" })).toBeInTheDocument();
  await user.click(within(screen.getByRole("navigation", { name: "Model row pages" })).getByRole("button", { name: "Previous" }));
  await screen.findByRole("checkbox", { name: "Select gpt-6-luna · codex@0.162.1 · xhigh" });
  await user.click(within(screen.getByRole("navigation", { name: "Model row pages" })).getByRole("button", { name: "Next" }));
  await screen.findByRole("checkbox", { name: "Select gpt-6-luna · codex@0.162.1 · low" });
  expect(await screen.findByText("Load the remaining pages to resolve selected rows before updating the Task QA selection.")).toBeInTheDocument();
  expect(new URL(window.location.href).searchParams.getAll("compare")).toContain(XHIGH_ROW);
  expect(fetchCustomBenchmarkJson).not.toHaveBeenCalled();
});

/** Source publications keep an unchanged viewed report and its existing authorized query state. */
it("keeps an open GE Analyze report through an unchanged-evidence live publication without extra REST", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const replica = comparisonReplica((args) => comparisonRow(args, 120, groupPage.total, 1, "dev-contributor"));
  synced.zero = replica;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const user = userEvent.setup();
  mount("custom", client);
  await user.click(await screen.findByRole("tab", { name: "GE Analyze" }));
  await user.click((await screen.findAllByRole("button", { name: "View analysis" }))[0]);
  const heading = await screen.findByRole("heading", { name: "gpt-6-luna · codex@0.162.1 · xhigh" });
  await screen.findByRole("button", { name: "Use recommendations" });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  const reads = [vi.mocked(fetchAnalyses).mock.calls.length, vi.mocked(fetchAnalysis).mock.calls.length, vi.mocked(fetchAnalysisFile).mock.calls.length];
  const reportKeys = client.getQueriesData({ queryKey: ["analyze-metrics"] }).map(([key]) => key);
  await act(async () => replica.publish((args) => comparisonRow(args, 240, groupPage.total, 2, "dev-contributor")));
  expect(heading).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Use recommendations" })).toBeInTheDocument();
  expect(client.getQueriesData({ queryKey: ["analyze-metrics"] }).map(([key]) => key)).toEqual(reportKeys);
  expect([vi.mocked(fetchAnalyses).mock.calls.length, vi.mocked(fetchAnalysis).mock.calls.length, vi.mocked(fetchAnalysisFile).mock.calls.length]).toEqual(reads);
  expect(fetchCustomBenchmarkJson).not.toHaveBeenCalled();
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
});

/** A changed trial set cannot retain the previous row's Metrics while its replacement projects. */
it("hides old synced Metrics when a source publication changes the row trial evidence", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze");
  const replica = comparisonReplica((args) => comparisonRow(args, 120, 81, 1, "dev-contributor"));
  synced.zero = replica;
  mount("custom");
  await screen.findByText("Input tokens (includes cache): 120 (1/1 complete)");
  act(() => replica.publish((args) => {
    const row = comparisonRow(args, 240, 81, 2, "dev-contributor");
    return { ...row, document: { ...row.document, page: { ...row.document.page, items: row.document.page.items.map((item, index) => index === 0
      ? { ...item, evidence: item.evidence.map((evidence, offset) => offset === 0 ? { ...evidence, trial_id: "66666666-6666-4666-8666-666666666666" } : evidence) } : item) } } };
  }));
  expect(screen.queryByText("Input tokens (includes cache): 120 (1/1 complete)")).not.toBeInTheDocument();
  expect(await screen.findByText("Input tokens (includes cache): 240 (1/1 complete)")).toBeInTheDocument();
  expect(fetchCustomBenchmarkJson).not.toHaveBeenCalled();
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
});

/** Source changes refresh REST Metrics even when a comparison cannot publish the same trial IDs. */
it.each(["unavailable", "omitted"])("refreshes unchanged-trial REST Metrics after a %s comparison source changes", async (state) => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}`);
  const original = vi.mocked(fetchTrialSetObservability).getMockImplementation()!;
  let tokens = 7;
  vi.mocked(fetchTrialSetObservability).mockImplementation(async (_id, trials) => ({ schema: 1, extractor_version: 1, scope: "indexed",
    executions: trials.map((trial) => ({ execution_id: trial, trial_id: trial, task_id: FIRST, task_name: "org/task", capability: "Coding",
      harness: "codex", model: "gpt-6-luna", configuration: {}, outcome: "scored", reward: 1, trace_status: "available",
      metrics: { input_tokens: { value: tokens, source: "harbor", covered: 1, eligible: 1 } }, tools: {}, findings: {}, criteria: [] })) }));
  onTestFinished(() => { vi.mocked(fetchTrialSetObservability).mockImplementation(original); });
  /** Match ready omitted snapshots and unavailable rows which carry no document. */
  const publication = (generation: number) => (args: Parameters<typeof comparisonRow>[0]) => {
    const row = comparisonRow(args, 120, groupPage.total, generation, "dev-contributor");
    return state === "unavailable" ? { ...row, sourceVersion: generation, state, document: null, publishedGeneration: 0 }
      : { ...row, document: { ...row.document, metrics: {} } };
  };
  const replica = comparisonReplica(publication(1)); synced.zero = replica;
  mount("custom");
  await waitFor(() => expect(fetchTrialSetObservability).toHaveBeenCalledTimes(1));
  const initialPageReads = vi.mocked(fetchCustomBenchmarkJson).mock.calls.length;
  const trials = vi.mocked(fetchTrialSetObservability).mock.calls[0][1];
  await screen.findByText(`Input tokens (includes cache): ${trials.length * 7} (${trials.length}/${trials.length} complete)`);
  tokens = 19;
  act(() => replica.publish(publication(2)));
  await waitFor(() => expect(fetchTrialSetObservability).toHaveBeenCalledTimes(2));
  if (state === "unavailable") await waitFor(() => expect(vi.mocked(fetchCustomBenchmarkJson).mock.calls.length).toBeGreaterThan(initialPageReads));
  expect(vi.mocked(fetchTrialSetObservability).mock.calls[1][1]).toEqual(trials);
  await screen.findByText(`Input tokens (includes cache): ${trials.length * 19} (${trials.length}/${trials.length} complete)`);
  act(() => replica.publish(publication(2)));
  expect(fetchTrialSetObservability).toHaveBeenCalledTimes(2);
});
