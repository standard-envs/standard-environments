import { BOARD_READ, BOARD_STATUS, FIRST, groupsResponse, LOW_ROW, mount, synced, XHIGH_ROW } from "./benchmark-analyze.test-support";
import { QueryClient } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { fetchAnalyses, fetchAnalysis, fetchAnalysisFile } from "@/data/analyses-client";
import { fetchCustomBenchmarkJson } from "@/data/custom-benchmarks-client";
import { fetchTrialSetObservability } from "@/data/run-observability";
import { fetchAnalyzeBoard, fetchAnalyzeBoardStatus } from "@/data/analyze-board";
import storedBoard from "@/components/analyze-board/fixtures/stored-board.json";
import storedParts from "@/components/analyze-board/fixtures/stored-board-parts.json";
import { labelFor } from "@/components/analyze-board/board-model";
import { pageReplica, pageRow } from "@/lib/zero-leaderboard-page.test-support";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { getSnapshot, PRESETS, setIdentity } from "@/lib/identity-store";
import groupPage from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import groupsSummary from "@/data/__fixtures__/code-review-leaderboard-groups-summary.json";

/** Whether a leaderboard page, not the groups summary or the opening-view answer, was read over REST. */
const pageReads = () => vi.mocked(fetchCustomBenchmarkJson).mock.calls.filter(([path]) => !String(path).endsWith("/leaderboard/groups/summary") && !String(path).endsWith("/leaderboard/model-groups/default"));

/** Keep the row metadata that a split replica publishes, without its grades. */
function splitRow(args: Parameters<typeof pageRow>[0], total = groupPage.total, calculation = 1) {
  const row = pageRow(args, {total, calculation});
  /** Replace each row's inline grades with its stored reference. */
  const stripped = <T extends {evidence: unknown[]}>(items: T[]) => items.map(({evidence, ...item}) => ({...item, evidence_count: evidence.length, evidence_part: "part"}));
  return {...row, page: {...row.page, evidence_board_id: FIRST, items: stripped(row.page.items), incomplete: stripped(row.page.incomplete)}};
}

it("reads complete evidence for Analyze when its synced page has split parts", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => {
    const answer = groupsResponse(path);
    return answer === groupPage ? {...groupPage, total: 3} : answer;
  });
  synced.zero = pageReplica((args) => splitRow(args, 3));
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", {name: "SE Analyze"}));
  await waitFor(() => expect(pageReads()).toHaveLength(1));
  await user.click((await screen.findAllByRole("button", {name: "View analysis"}))[0]);
  expect(await screen.findByRole("heading", {name: "gpt-6-luna · codex@0.162.1 · xhigh"})).toBeInTheDocument();
  const target = JSON.parse(screen.getAllByText("Analyze control")[0].getAttribute("data-target")!);
  const evidence = groupPage.items[0].evidence;
  expect(target).toEqual({kind: "jobs", jobIds: [...new Set(evidence.map(item => item.job_id))],
    trialIds: [...new Set(evidence.map(item => item.trial_id))].sort()});
});

it("keeps the already-started complete page when Zero disconnects before its answer", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  let finish: (page: typeof groupPage) => void = () => undefined;
  const pending = new Promise<typeof groupPage>(resolve => {finish = resolve;});
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => {
    const answer = groupsResponse(path);
    return answer === groupPage ? pending : answer;
  });
  const replica = pageReplica(splitRow);
  synced.zero = replica;
  mount("custom");
  await waitFor(() => expect(pageReads()).toHaveLength(1));
  act(() => replica.disconnect());
  await act(async () => {finish(groupPage); await pending;});
  await userEvent.setup().click(await screen.findByRole("tab", {name: "SE Analyze"}));
  expect(await screen.findAllByRole("button", {name: "View analysis"})).not.toHaveLength(0);
  expect(pageReads()).toHaveLength(1);
});

it("reads the complete page once if Analyze opens while its retained replica is disconnected", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  let finish: (summary: typeof groupsSummary) => void = () => undefined;
  const pending = new Promise<typeof groupsSummary>(resolve => {finish = resolve;});
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) =>
    path.endsWith("/leaderboard/groups/summary") ? pending : groupsResponse(path));
  const replica = pageReplica(splitRow);
  synced.zero = replica;
  mount("custom");
  await waitFor(() => expect(replica.requests.length).toBeGreaterThan(0));
  expect(pageReads()).toHaveLength(0);
  act(() => replica.disconnect());
  await act(async () => {finish(groupsSummary); await pending;});
  await userEvent.setup().click(await screen.findByRole("tab", {name: "SE Analyze"}));
  expect(await screen.findAllByRole("button", {name: "View analysis"})).not.toHaveLength(0);
  expect(pageReads()).toHaveLength(1);
});

it("does not retry a failed offline Analyze read on invalidation", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  let finish: (summary: typeof groupsSummary) => void = () => undefined;
  const pending = new Promise<typeof groupsSummary>(resolve => {finish = resolve;});
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => {
    if (path.endsWith("/leaderboard/groups/summary")) return pending;
    const answer = groupsResponse(path);
    if (answer === groupPage) throw new Error("offline read failed");
    return answer;
  });
  const client = new QueryClient({defaultOptions: {queries: {retry: 1}}});
  const replica = pageReplica(splitRow); synced.zero = replica;
  mount("custom", client);
  await waitFor(() => expect(replica.requests.length).toBeGreaterThan(0));
  act(() => replica.disconnect());
  await act(async () => {finish(groupsSummary); await pending;});
  await waitFor(() => expect(client.getQueryCache().getAll().some(query => query.state.status === "error")).toBe(true));
  expect(pageReads()).toHaveLength(1);
  await act(async () => {await client.invalidateQueries();});
  expect(pageReads()).toHaveLength(1);
});

it("discards a pending complete page when Zero moves to a new page version", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  let finish: (page: typeof groupPage) => void = () => undefined;
  const pending = new Promise<typeof groupPage>(resolve => {finish = resolve;});
  const job = "00000000-0000-4000-8000-000000000099";
  const changed = {...groupPage, total: 3, items: groupPage.items.map((row, index) => index ? row :
    {...row, evidence: row.evidence.map(item => ({...item, job_id: job}))})};
  let reads = 0;
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => {
    const answer = groupsResponse(path);
    if (answer !== groupPage) return answer;
    reads += 1;
    return reads === 1 ? pending : changed;
  });
  const replica = pageReplica(args => splitRow(args, 3)); synced.zero = replica;
  mount("custom");
  await waitFor(() => expect(reads).toBe(1));
  act(() => replica.publish(args => splitRow(args, 3, 2)));
  await waitFor(() => expect(reads).toBeGreaterThanOrEqual(2));
  await userEvent.setup().click(await screen.findByRole("tab", {name: "SE Analyze"}));
  await waitFor(() => expect(screen.getAllByText("Analyze control")[0]).toHaveAttribute("data-target", expect.stringContaining(job)));
  await act(async () => {finish(groupPage); await pending;});
  expect(screen.getAllByText("Analyze control")[0]).toHaveAttribute("data-target", expect.stringContaining(job));
});

it("does not show a pending complete page after the viewer changes", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const original = getSnapshot();
  let finish: (page: typeof groupPage) => void = () => undefined;
  const first = new Promise<typeof groupPage>(resolve => {finish = resolve;});
  const never = new Promise<typeof groupPage>(() => undefined);
  let reads = 0;
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => {
    const answer = groupsResponse(path);
    if (answer !== groupPage) return answer;
    reads += 1;
    return reads === 1 ? first : never;
  });
  const replica = pageReplica(splitRow); synced.zero = replica;
  try {
    act(() => setIdentity(PRESETS.contributor));
    mount("custom");
    await waitFor(() => expect(reads).toBe(1));
    act(() => {replica.disconnect(); setIdentity(PRESETS.admin);});
    await act(async () => {finish(groupPage); await first;});
    expect(screen.queryByText("Analyze control")).toBeNull();
  } finally {
    act(() => setIdentity(original));
  }
});

it("does not show a pending complete page after the comparison changes", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  let finish: (page: typeof groupPage) => void = () => undefined;
  const first = new Promise<typeof groupPage>(resolve => {finish = resolve;});
  const never = new Promise<typeof groupPage>(() => undefined);
  let reads = 0;
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => {
    const answer = groupsResponse(path);
    if (answer !== groupPage) return answer;
    reads += 1;
    return reads === 1 ? first : never;
  });
  const replica = pageReplica(splitRow); synced.zero = replica;
  mount("custom");
  await waitFor(() => expect(reads).toBe(1));
  act(() => replica.disconnect());
  fireEvent.change(await screen.findByLabelText("Leaderboard group"), {target: {value: groupsSummary.groups[1].group_id}});
  await act(async () => {finish(groupPage); await first;});
  expect(screen.queryByText("Analyze control")).toBeNull();
});

it("follows Zero again after an offline Analyze read reconnects", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  let finish: (summary: typeof groupsSummary) => void = () => undefined;
  const pending = new Promise<typeof groupsSummary>(resolve => {finish = resolve;});
  let page = {...groupPage, total: 3};
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => {
    if (path.endsWith("/leaderboard/groups/summary")) return pending;
    const answer = groupsResponse(path);
    return answer === groupPage ? page : answer;
  });
  const replica = pageReplica(args => splitRow(args, 3)); synced.zero = replica;
  mount("custom");
  await waitFor(() => expect(replica.requests.length).toBeGreaterThan(0));
  act(() => replica.disconnect());
  await act(async () => {finish(groupsSummary); await pending;});
  await userEvent.setup().click(await screen.findByRole("tab", {name: "SE Analyze"}));
  await screen.findAllByText("Analyze control");
  expect(pageReads()).toHaveLength(1);
  const job = "00000000-0000-4000-8000-000000000099";
  page = {...page, items: page.items.map((row, index) => index ? row :
    {...row, evidence: row.evidence.map(item => ({...item, job_id: job}))})};
  act(() => {replica.reconnect(); replica.publish(args => splitRow(args, 3, 2));});
  await waitFor(() => expect(screen.getAllByText("Analyze control")[0]).toHaveAttribute("data-target", expect.stringContaining(job)));
});

/** A warm replica draws the page and its stored board; only a new calculation re-reads the board. */
it("renders bare Analyze from a ready synced page and re-reads the stored board only when the calculation changes", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze");
  const replica = pageReplica((args) => pageRow(args, { total: 81 }));
  synced.zero = replica;
  mount("custom");
  expect(await screen.findByLabelText("Leaderboard group")).toHaveValue(groupsSummary.groups[0].group_id);
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeInTheDocument();
  expect(screen.getByText(/of 81/)).toBeInTheDocument();
  expect(fetchAnalyzeBoard).toHaveBeenCalledExactlyOnceWith({ kind: "custom", id: FIRST, groupId: groupsSummary.groups[0].group_id, partitionId: groupPage.partition_id }, expect.any(AbortSignal));
  expect(pageReads()).toHaveLength(0);
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
  act(() => replica.publish((args) => pageRow(args, { total: 81, scoresUpdating: true })));
  expect(fetchAnalyzeBoard).toHaveBeenCalledTimes(1);
  act(() => replica.publish((args) => pageRow(args, { total: 82, calculation: 2 })));
  expect(await screen.findByText(/of 82/)).toBeInTheDocument();
  await waitFor(() => expect(fetchAnalyzeBoard).toHaveBeenCalledTimes(2));
  expect(pageReads()).toHaveLength(0);
});

/** A replicated board draws without a REST board read, and a part the server rewrites redraws it. */
it("draws the stored board from its replicated parts and redraws it when a part changes, reading no board over REST", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze");
  synced.zero = pageReplica((args) => pageRow(args, { total: 81 }));
  synced.publishBoard(BOARD_STATUS.board_id, storedParts);
  vi.mocked(fetchAnalyzeBoardStatus).mockResolvedValueOnce({ ...BOARD_STATUS, replicated: true } as never);
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("button", { name: "+ Add run group" }));
  const [first] = storedBoard.configurations;
  expect(screen.getByRole("checkbox", { name: labelFor(first) })).toBeInTheDocument();
  expect(fetchAnalyzeBoardStatus).toHaveBeenCalledTimes(1);
  expect(fetchAnalyzeBoard).not.toHaveBeenCalled();
  // A refresh rewrites the board-wide part; zero-cache sends it and the open page redraws.
  const renamed = { ...first, model: "gpt-replica" };
  act(() => synced.publishBoard(BOARD_STATUS.board_id, storedParts.map((p) => (p.part === '["board"]'
    ? { ...p, digest: "rewritten", content: { ...(p.content as object), configurations: [renamed, ...storedBoard.configurations.slice(1)] } } : p))));
  expect(await screen.findByRole("checkbox", { name: labelFor(renamed) })).toBeInTheDocument();
  // The rewrite means a refresh ran: the status is read again for its time, flags and regrades.
  await waitFor(() => expect(fetchAnalyzeBoardStatus).toHaveBeenCalledTimes(2));
  expect(fetchAnalyzeBoard).not.toHaveBeenCalled();
  expect(pageReads()).toHaveLength(0);
});

/** A replicated board whose parts are still coming waits for them with no fixed delay, however large. */
it("waits for a replicated board's parts past any delay and draws them, reading no board over REST", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
    window.history.replaceState(null, "", "/?view=analyze");
    synced.zero = pageReplica((args) => pageRow(args, { total: 81 }));
    synced.publishBoard(BOARD_STATUS.board_id, ZERO_PENDING);
    vi.mocked(fetchAnalyzeBoardStatus).mockResolvedValueOnce({ ...BOARD_STATUS, replicated: true } as never);
    mount("custom");
    await waitFor(() => expect(fetchAnalyzeBoardStatus).toHaveBeenCalledTimes(1));
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(fetchAnalyzeBoard).not.toHaveBeenCalled();
    act(() => synced.publishBoard(BOARD_STATUS.board_id, storedParts));
    fireEvent.click(await screen.findByRole("button", { name: "+ Add run group" }));
    expect(screen.getByRole("checkbox", { name: labelFor(storedBoard.configurations[0]) })).toBeInTheDocument();
    expect(fetchAnalyzeBoard).not.toHaveBeenCalled();
  } finally {
    vi.useRealTimers();
  }
});

/** A refresh may rewrite only the task list (a case key filled in), leaving the board-wide part as it was. */
it("reads the status again when a refresh rewrites any part, not only the board-wide one", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze");
  synced.zero = pageReplica((args) => pageRow(args, { total: 81 }));
  synced.publishBoard(BOARD_STATUS.board_id, storedParts);
  vi.mocked(fetchAnalyzeBoardStatus).mockResolvedValueOnce({ ...BOARD_STATUS, replicated: true } as never);
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("button", { name: "+ Add run group" }));
  expect(fetchAnalyzeBoardStatus).toHaveBeenCalledTimes(1);
  act(() => synced.publishBoard(BOARD_STATUS.board_id, storedParts.map((p) => (p.part === '["tasks"]' ? { ...p, digest: "rewritten" } : p))));
  await waitFor(() => expect(fetchAnalyzeBoardStatus).toHaveBeenCalledTimes(2));
  expect(fetchAnalyzeBoard).not.toHaveBeenCalled();
  expect(pageReads()).toHaveLength(0);
});

/** A regrade recalculates the board, so the next export reads the trials again. */
it("exports a run group's trials afresh after a regrade recalculates the board", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&baseline=${XHIGH_ROW}`);
  const replica = pageReplica((args) => pageRow(args, { total: 81 }));
  synced.zero = replica;
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("button", { name: "Export CSV (1)" }));
  await waitFor(() => expect(fetchTrialSetObservability).toHaveBeenCalledTimes(1));
  vi.mocked(fetchAnalyzeBoard).mockResolvedValue({ ...BOARD_READ, computed_at: "2026-10-23T15:00:00+00:00" } as never);
  vi.mocked(fetchAnalyzeBoardStatus).mockResolvedValueOnce({ ...BOARD_STATUS, computed_at: "2026-10-23T15:00:00+00:00" } as never);
  act(() => replica.publish((args) => pageRow(args, { total: 82, calculation: 2 })));
  expect(await screen.findByText(/of 82/)).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Export CSV (1)" }));
  await waitFor(() => expect(fetchTrialSetObservability).toHaveBeenCalledTimes(2));
});

/** The lineup is the page's selection, picked from the stored board without another read. */
it("adds a configuration from the stored board to the selection without reading anything again", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}`);
  const replica = pageReplica((args) => pageRow(args, { total: groupPage.total }));
  synced.zero = replica;
  const user = userEvent.setup();
  mount("custom");
  const low = groupPage.items.find((row) => row.configuration.reasoning_effort === "low")!;
  await user.click(await screen.findByRole("button", { name: "+ Add run group" }));
  await user.click(screen.getByRole("checkbox", { name: labelFor({ model: low.configuration.model_name, effort: low.configuration.reasoning_effort }) }));
  await waitFor(() => expect(new URL(window.location.href).searchParams.getAll("compare")).toEqual([XHIGH_ROW, LOW_ROW]));
  expect(fetchAnalyzeBoard).toHaveBeenCalledTimes(1);
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
});

/** Fifty-one rows: the recorded xhigh row first and the recorded low row on the second page. */
function twoPages(first: typeof groupPage.items[number]) {
  const low = groupPage.items.find((row) => row.configuration.reasoning_effort === "low")!;
  return [first, ...Array.from({ length: 49 }, (_, i) => ({ ...low, rank: i + 2, configuration_id: `sha256:${String(i).padStart(64, "0")}` })), low];
}

/** A new calculation invalidates visited offsets before they can feed Export or Task QA. */
it("discards accumulated live pages when a new calculation reaches a mounted offset", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}`);
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const replica = pageReplica((args) => pageRow(args, { total: 51, items: twoPages(xhigh) }));
  synced.zero = replica;
  const user = userEvent.setup();
  mount("custom");
  await user.click(within(await screen.findByRole("navigation", { name: "Model row pages" })).getByRole("button", { name: "Next" }));
  await screen.findByText(/51–51 of 51/);
  expect(screen.queryByText("Load the remaining pages to resolve selected rows before updating the Task QA selection.")).not.toBeInTheDocument();
  act(() => replica.publish((args) => pageRow(args, { total: 51, calculation: 2, items: twoPages({ ...xhigh, configuration_id: "sha256:" + "f".repeat(64) }) })));
  expect(await screen.findByText("Load the remaining pages to resolve selected rows before updating the Task QA selection.")).toBeInTheDocument();
  expect(new URL(window.location.href).searchParams.getAll("compare")).toContain(XHIGH_ROW);
  await user.click(within(screen.getByRole("navigation", { name: "Model row pages" })).getByRole("button", { name: "Previous" }));
  await waitFor(() => expect(new URL(window.location.href).searchParams.getAll("compare")).not.toContain(XHIGH_ROW));
});

/** A page read over REST after a new calculation never joins pages of the old one. */
it("discards accumulated REST pages when a new calculation reaches a later offset", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}`);
  const xhigh = groupPage.items.find((row) => row.configuration.reasoning_effort === "xhigh")!;
  const low = groupPage.items.find((row) => row.configuration.reasoning_effort === "low")!;
  let calculation = "2026-10-23T14:00:00Z";
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => path.endsWith("/leaderboard/groups/summary") ? groupsSummary
    : { ...groupPage, offset: path.includes("offset=50") ? 50 : 0, total: 51, limit: 50, computed_at: calculation,
      items: path.includes("offset=50") ? [low] : [xhigh], incomplete: [] });
  const replica = pageReplica(() => undefined); synced.zero = replica;
  const user = userEvent.setup();
  mount("custom");
  await screen.findByText(/1–50 of 51/);
  calculation = "2026-10-23T15:00:00Z";
  await user.click(within(screen.getByRole("navigation", { name: "Model row pages" })).getByRole("button", { name: "Next" }));
  expect(await screen.findByText("Load the remaining pages to resolve selected rows before updating the Task QA selection.")).toBeInTheDocument();
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
  expect(new URL(window.location.href).searchParams.getAll("compare")).toContain(XHIGH_ROW);
});

/** A new calculation keeps an unchanged viewed report and its existing authorized query state. */
it("keeps an open SE Analyze report through an unchanged-evidence live publication without extra REST", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const replica = pageReplica((args) => pageRow(args, { total: groupPage.total }));
  synced.zero = replica;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const user = userEvent.setup();
  mount("custom", client);
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  await user.click((await screen.findAllByRole("button", { name: "View analysis" }))[0]);
  const heading = await screen.findByRole("heading", { name: "gpt-6-luna · codex@0.162.1 · xhigh" });
  await screen.findByRole("button", { name: "Use recommendations" });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  const reads = [vi.mocked(fetchAnalyses).mock.calls.length, vi.mocked(fetchAnalysis).mock.calls.length, vi.mocked(fetchAnalysisFile).mock.calls.length];
  const reportKeys = client.getQueriesData({ queryKey: ["analyze-metrics"] }).map(([key]) => key);
  const pagesBefore = pageReads().length;
  await act(async () => replica.publish((args) => pageRow(args, { total: groupPage.total, calculation: 2 })));
  expect(heading).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Use recommendations" })).toBeInTheDocument();
  expect(client.getQueriesData({ queryKey: ["analyze-metrics"] }).map(([key]) => key)).toEqual(reportKeys);
  expect([vi.mocked(fetchAnalyses).mock.calls.length, vi.mocked(fetchAnalysis).mock.calls.length, vi.mocked(fetchAnalysisFile).mock.calls.length]).toEqual(reads);
  expect(pageReads()).toHaveLength(pagesBefore);
  expect(fetchTrialSetObservability).not.toHaveBeenCalled();
});

/** How many times the groups summary was read over REST. */
const summaryReads = () => vi.mocked(fetchCustomBenchmarkJson).mock.calls.filter(([path]) => String(path).endsWith("/leaderboard/groups/summary")).length;

/** A viewer who never gets the stored page learns of a refresh only from the REST page answering again. */
it("reloads the board and the groups summary when a new REST page arrives for a viewer with no stored page", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  synced.zero = pageReplica(() => undefined);
  mount("custom", client);
  await screen.findByLabelText("Leaderboard group");
  await waitFor(() => expect(fetchAnalyzeBoard).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(pageReads()).toHaveLength(1));
  const summaries = summaryReads();
  await new Promise((resolve) => setTimeout(resolve, 5));
  await act(async () => { await client.invalidateQueries({ predicate: ({ queryKey: k }) => k[2] === FIRST && k[3] === "leaderboard" && !k.includes("groups-summary") }); });
  await waitFor(() => expect(pageReads()).toHaveLength(2));
  await waitFor(() => expect(fetchAnalyzeBoard).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(summaryReads()).toBeGreaterThan(summaries));
});

/** A stored-row update also carries a group rename or addition by another editor into the selector. */
/** A queued or failed refresh flips only the stored row's flags; the board's status is read again for them. */
it("reads the board status again when only the stored row's score flags change", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze");
  const replica = pageReplica((args) => pageRow(args, { total: 81 }));
  synced.zero = replica;
  mount("custom");
  await screen.findByText(/of 81/);
  await waitFor(() => expect(fetchAnalyzeBoardStatus).toHaveBeenCalled());
  const statuses = vi.mocked(fetchAnalyzeBoardStatus).mock.calls.length;
  const boards = vi.mocked(fetchAnalyzeBoard).mock.calls.length;
  act(() => replica.publish((args) => pageRow(args, { total: 81, scoresStale: true })));
  await waitFor(() => expect(vi.mocked(fetchAnalyzeBoardStatus).mock.calls.length).toBeGreaterThan(statuses));
  expect(fetchAnalyzeBoard).toHaveBeenCalledTimes(boards);
});

it("reloads the groups summary when the stored row of the shown group updates", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze");
  const replica = pageReplica((args) => pageRow(args, { total: 81 }));
  synced.zero = replica;
  mount("custom");
  expect(await screen.findByLabelText("Leaderboard group")).toBeInTheDocument();
  await screen.findByText(/of 81/);
  const summaries = summaryReads();
  act(() => replica.publish((args) => pageRow(args, { total: 82, calculation: 2 })));
  await screen.findByText(/of 82/);
  await waitFor(() => expect(summaryReads()).toBeGreaterThan(summaries));
});
