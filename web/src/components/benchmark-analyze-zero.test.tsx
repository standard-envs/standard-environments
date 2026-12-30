import { BOARD_READ, BOARD_STATUS, FIRST, groupsResponse, LOW_ROW, mount, synced, XHIGH_ROW } from "./benchmark-analyze.test-support";
import { createHash } from "node:crypto";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, onTestFinished, vi } from "vitest";
import { emitChange, FakeSource, installFakeEventSource, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { fetchAnalyses, fetchAnalysis, fetchAnalysisFile } from "@/data/analyses-client";
import { CustomBenchmarkRequestError, fetchCustomBenchmarkJson } from "@/data/custom-benchmarks-client";
import { fetchTrialSetObservability } from "@/data/run-observability";
import { fetchAnalyzeBoard, fetchAnalyzeBoardStatus } from "@/data/analyze-board";
import { deferQaAnalyzeSelection, forgetQaAnalyzeSelection, useQaAnalyzeSelection } from "@/data/task-qa-analyze";
import { leaderboardPageKey } from "@/lib/comparison-query-keys";
import { createQueryClient } from "@/lib/query-client";
import { customBenchmarkKeys } from "@/data/custom-benchmark-keys";
import { pageSchema } from "@/data/custom-benchmark-leaderboard";
import { ViewShown } from "@/lib/page-reads";
import { useLeaderboardComparison } from "./leaderboard-group-bar";
import * as qa from "@/data/task-qa-client";
import storedBoard from "@/components/analyze-board/fixtures/stored-board.json";
import storedParts from "@/components/analyze-board/fixtures/stored-board-parts.json";
import { labelFor } from "@/components/analyze-board/board-model";
import { pageReplica, pageRow } from "@/lib/zero-leaderboard-page.test-support";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { getSnapshot, PRESETS, setIdentity } from "@/lib/identity-store";
import groupPage from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import groupsSummary from "@/data/__fixtures__/code-review-leaderboard-groups-summary.json";

/** REST reads of leaderboard pages in either grouping. */
const pageReads = () => vi.mocked(fetchCustomBenchmarkJson).mock.calls.filter(([path]) =>
  /\/leaderboard(?:\/model-groups)?\?/.test(path));

/** Keep the row metadata that a split replica publishes, without its grades. */
function splitRow(args: Parameters<typeof pageRow>[0], total = groupPage.total, calculation = 1) {
  const row = pageRow(args, {total, calculation});
  /** Replace each row's inline grades with its stored reference. */
  const stripped = <T extends {evidence: unknown[]}>(items: T[]) => items.map(({evidence, ...item}) => ({...item, evidence_count: evidence.length, evidence_part: "part"}));
  return {...row, page: {...row.page, evidence_board_id: FIRST, items: stripped(row.page.items), incomplete: stripped(row.page.incomplete)}};
}

/** Split the recorded page into versioned row references and their separately replicated attempts. */
function evidencePage(items = groupPage.items) {
  const row = pageRow({benchmarkId: FIRST, groupId: null, partitionId: null}, {items, total: items.length});
  // The same run supplies two configurations, so the first row must target its own jobs.
  const incomplete = row.page.incomplete.map(item => ({...item, evidence: item.evidence.map(trial =>
    ({...trial, group_id: row.page.items[0].evidence[0].group_id, included: false}))}));
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async path => {
    const answer = groupsResponse(path);
    return answer === groupPage ? {...groupPage, incomplete} : answer;
  });
  const parts: {boardId: string; part: string; digest: string; content: unknown[]}[] = [];
  /** Store one attempt list as a pageEvidence part. */
  function apart<T extends {configuration_id: string; evidence: unknown[]}>({evidence, ...item}: T) {
    const part = `["pageEvidence", "${row.pageId}", "${item.configuration_id}"]`;
    const digest = createHash("sha256").update(JSON.stringify(evidence)).digest("hex");
    parts.push({boardId: FIRST, part, digest, content: evidence});
    return {...item, evidence_part: part, evidence_count: evidence.length, evidence_digest: digest};
  }
  const page = {...row.page, evidence_board_id: FIRST, items: row.page.items.map(apart), incomplete: incomplete.map(apart)};
  const replica = pageReplica(() => ({...row, page}));
  synced.zero = replica;
  synced.evidence = parts.reverse();
  return {replica, page, row, parts};
}

const qaKey = `ge.task-qa-analyze:dev-contributor:${FIRST}`;
const firstSelection = { grouping: "standard", group_id: groupPage.group_id, partition_id: groupPage.partition_id,
  revision: groupPage.revision, candidate_ids: [XHIGH_ROW], analysis_ids: [],
  evidence_digest: "182068359a67060f698374bb5b32bad209d0ca593366c4e10d68b55ccd622f25" };
const previous = JSON.stringify({ ...firstSelection, candidate_ids: [LOW_ROW],
  evidence_digest: "116523664e2a67daa4b109326bd341b9cda1ca2e5be3f04fba6a46cf203bb42b" });

/** Deliver two incomplete rows while holding the catalog and named evidence separately. With no group in the link,
 *  the first row is ranked: an unranked first group waits for the catalog, which may open another (STA-1240). */
function holdIncompletePage(search = "") {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", `/?view=analyze${search}`);
  localStorage.setItem(qaKey, previous);
  const summary = Promise.withResolvers<typeof groupsSummary>();
  const evidence = Promise.withResolvers<unknown>();
  const row = pageRow({benchmarkId: FIRST, groupId: null, partitionId: null}, {items: [], total: 0});
  const ranked = !search.includes("leaderboard_group");
  /** Name where a row's grades are kept. */
  const apart = (item: typeof groupPage.items[number]) => ({...item, evidence: [...item.evidence], evidence_count: item.evidence.length,
    evidence_part: JSON.stringify(["pageEvidence", row.pageId, item.configuration_id])});
  const full = {...row.page, benchmark_id: FIRST, computed_at: new Date(row.computedAt).toISOString(), evidence_board_id: FIRST,
    scores_updating: false, scores_stale: false,
    ...(ranked ? {total: 1, items: groupPage.items.slice(0, 1).map(apart)} : {}),
    incomplete: groupPage.items.slice(ranked ? 1 : 0).map(item => ({...apart(item), rank: null, mean_score: null, completed_rounds: 0, task_count: 4,
      next_round_covered_tasks: 3, evidence: item.evidence.map(trial => ({...trial, included: false}))}))};
  /** Leave each row its grades' count and reference, as the replica does. */
  const bare = <T extends {evidence: unknown[]}>(rows: T[]) => rows.map(({evidence, ...meta}) => ({...meta, evidence_count: evidence.length}));
  const split = {...row, page: {...full, items: bare(full.items), incomplete: bare(full.incomplete)}};
  const replica = pageReplica(() => split);
  synced.zero = replica;
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => {
    const answer = groupsResponse(path);
    return answer === groupsSummary ? summary.promise : answer === groupPage ? evidence.promise : answer;
  });
  return {summary, evidence, full, replica, split};
}

it("draws Standard Metrics from incomplete split rows before summary and complete evidence", async () => {
  const {summary, evidence, full} = holdIncompletePage();
  mount("custom");
  await waitFor(() => expect(summaryReads()).toBe(1));
  expect(fetchAnalyzeBoardStatus).toHaveBeenCalledWith({kind: "custom", id: FIRST,
    groupId: full.group_id, partitionId: full.partition_id}, expect.any(AbortSignal));
  expect(await screen.findByRole("heading", {name: "Outcome and quality"})).toBeInTheDocument();
  expect(screen.getByRole("button", {name: `Remove ${labelFor(BOARD_READ.board.configurations[0])}`})).toBeInTheDocument();
  expect(screen.getByRole("button", {name: `Remove ${labelFor(BOARD_READ.board.configurations[1])}`})).toBeInTheDocument();
  expect(screen.getByRole("button", {name: "Export CSV (2)"})).toBeEnabled();
  expect(new URL(location.href).searchParams.has("compare")).toBe(false);
  expect(JSON.parse(localStorage.getItem(`${qaKey}:pending`)!).candidate_ids).toEqual([XHIGH_ROW]);
  expect(pageReads()).toHaveLength(0);
  expect(localStorage.getItem(qaKey)).toBe(previous);
  await act(async () => summary.resolve(groupsSummary));
  await waitFor(() => expect(pageReads()).toHaveLength(1));
  expect(pageReads()[0][0]).toContain(`group_id=${full.group_id}`);
  expect(localStorage.getItem(qaKey)).toBe(previous);
  await act(async () => evidence.resolve(full));
  await waitFor(() => expect(JSON.parse(localStorage.getItem(qaKey)!)).toMatchObject(firstSelection));
  expect(screen.getByRole("button", {name: "Export CSV (2)"})).toBeEnabled();
  expect(new URL(location.href).searchParams.has("compare")).toBe(false);
  expect(pageReads()).toHaveLength(1);
  expect(fetchAnalyzeBoardStatus).toHaveBeenCalledTimes(1);
  expect(fetchAnalyzeBoard).toHaveBeenCalledTimes(1);
});

it("reads cold split board status once across the first ready and again on a report change", async () => {
  installFakeEventSource();
  onTestFinished(/** Restore the browser after driving the stream. */ () => { vi.unstubAllGlobals(); });
  holdIncompletePage();
  mount("custom", createQueryClient(), undefined, true);
  const subject = `benchmark_analyses:${FIRST}`;
  await waitFor(() => expect(streamSubjects()).toEqual(expect.arrayContaining([subject, `comparison_definition:${FIRST}:dev-contributor`])));
  const beforeReady = vi.mocked(fetchAnalyzeBoardStatus).mock.calls.length;
  await act(async () => markReady());
  await screen.findByRole("region", {name: "Lineup"});
  expect([beforeReady, vi.mocked(fetchAnalyzeBoardStatus).mock.calls.length]).toEqual([0, 1]);
  expect(summaryReads()).toBe(1);
  expect(pageReads()).toHaveLength(0);
  await act(async () => emitChange([subject]));
  await waitFor(() => expect(fetchAnalyzeBoardStatus).toHaveBeenCalledTimes(2));
  expect(fetchAnalyzeBoard).toHaveBeenCalledTimes(1);
});

it("uses replicated board parts only while the first split page is visible before the summary", async () => {
  const {replica, split} = holdIncompletePage();
  replica.publish(() => undefined);
  synced.publishBoard(BOARD_STATUS.board_id, storedParts);
  vi.mocked(fetchAnalyzeBoardStatus).mockResolvedValueOnce({...BOARD_STATUS, replicated: true} as never);
  mount("custom");
  await waitFor(() => expect(summaryReads()).toBe(1));
  expect(fetchAnalyzeBoardStatus).not.toHaveBeenCalled();
  expect(screen.queryByRole("region", {name: "Lineup"})).toBeNull();
  act(() => replica.publish(() => split));
  expect(await screen.findByRole("region", {name: "Lineup"})).toBeInTheDocument();
  expect(fetchAnalyzeBoardStatus).toHaveBeenCalledExactlyOnceWith({kind: "custom", id: FIRST,
    groupId: split.groupId, partitionId: split.partitionId}, expect.any(AbortSignal));
  act(() => replica.publish(() => undefined));
  expect(screen.queryByRole("region", {name: "Lineup"})).toBeNull();
  expect(fetchAnalyzeBoardStatus).toHaveBeenCalledTimes(1);
  expect(fetchAnalyzeBoard).not.toHaveBeenCalled();
  expect(pageReads()).toHaveLength(0);
});

it("uses the linked second group and its explicit partition while both reads are pending", async () => {
  const groupId = groupsSummary.groups[1].group_id, partitionId = "sha256:" + "a".repeat(64);
  const {replica, split, summary, evidence, full} = holdIncompletePage(`&leaderboard_group=${groupId}&leaderboard_partition=${partitionId}`);
  const selected = {group_id: groupId, partition_id: partitionId, partitions: [...full.partitions, {...full.partitions[0], partition_id: partitionId}]};
  replica.publish(() => ({...split, groupId, partitionId, page: {...split.page, ...selected}}));
  mount("custom");
  await screen.findByRole("region", {name: "Lineup"});
  expect(fetchAnalyzeBoardStatus).toHaveBeenCalledExactlyOnceWith({kind: "custom", id: FIRST, groupId, partitionId}, expect.any(AbortSignal));
  expect(screen.getByLabelText("Comparison partition")).toHaveValue(partitionId);
  expect(pageReads()).toHaveLength(1);
  await act(async () => summary.resolve(groupsSummary));
  await act(async () => evidence.resolve({...full, ...selected}));
  await waitFor(() => expect(JSON.parse(localStorage.getItem(qaKey)!)).toMatchObject({...firstSelection, group_id: groupId, partition_id: partitionId}));
  expect(fetchAnalyzeBoardStatus).toHaveBeenCalledTimes(1);
});

it("holds the previous trial set when a split page is replaced by Building", async () => {
  const {summary, evidence, full} = holdIncompletePage(`&compare=${XHIGH_ROW}`);
  mount("custom");
  await screen.findByRole("region", {name: "Lineup"});
  await act(async () => summary.resolve(groupsSummary));
  await act(async () => evidence.resolve({...full, building: true, items: [], incomplete: [], revision: ""}));
  expect(await screen.findByText(/Building this leaderboard/)).toBeInTheDocument();
  expect(localStorage.getItem(qaKey)).toBe(previous);
  expect(new URL(location.href).searchParams.getAll("compare")).toEqual([XHIGH_ROW]);
});

it("never asks for an unnamed page on Refresh during the first Standard summary", async () => {
  const {summary, full} = holdIncompletePage();
  mount("custom");
  await waitFor(() => expect(summaryReads()).toBe(1));
  fireEvent.click(screen.getByRole("button", {name: "Refresh"}));
  expect(pageReads().map(([path]) => path)).toEqual([]);
  await act(async () => summary.resolve(groupsSummary));
  await waitFor(() => expect(pageReads()).toHaveLength(1));
  expect(pageReads()[0][0]).toContain(`group_id=${full.group_id}`);
});

it.each(["empty", "populated"])("reads the Standard summary once on Refresh over a split page (%s list)", async mode => {
  const {summary, evidence, full} = holdIncompletePage();
  mount("custom");
  await waitFor(() => expect(summaryReads()).toBe(1));
  await act(async () => summary.resolve(mode === "empty" ? {...groupsSummary, groups: []} : groupsSummary));
  if (mode === "empty") {
    await screen.findByText(/No run group yet/);
    expect(pageReads()).toHaveLength(0);
  } else {
    await act(async () => evidence.resolve(full));
    await waitFor(() => expect(JSON.parse(localStorage.getItem(qaKey)!)).toMatchObject(firstSelection));
    expect(pageReads()).toHaveLength(1);
  }
  const renamed = {...groupsSummary, groups: [{...groupsSummary.groups[0], name: "Renamed group"}]};
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async path => path.endsWith("/leaderboard/groups/summary") ? renamed : full);
  fireEvent.click(screen.getByRole("button", {name: "Refresh"}));
  await screen.findByRole("option", {name: "Renamed group"});
  await waitFor(() => expect(pageReads()).toHaveLength(mode === "empty" ? 1 : 2));
  expect(pageReads().at(-1)?.[0]).toContain(`group_id=${full.group_id}`);
  expect(summaryReads()).toBe(2);
});

it("keeps a restored run URL and waits for evidence after leaving early Metrics for SE Analyze", async () => {
  const run = `${LOW_ROW}/run:${groupPage.items[1].evidence[0].group_id}`;
  const {summary, evidence, full} = holdIncompletePage(`&compare=${encodeURIComponent(run)}`);
  mount("custom");
  await screen.findByRole("button", {name: `Remove ${labelFor(BOARD_READ.board.configurations[1])}`});
  fireEvent.click(screen.getByRole("tab", {name: "SE Analyze"}));
  await act(async () => summary.resolve(groupsSummary));
  await waitFor(() => expect(pageReads()).toHaveLength(1));
  expect(screen.queryByRole("button", {name: "View analysis"})).toBeNull();
  expect(screen.queryByText(/No graded attempts/)).toBeNull();
  expect(fetchAnalyses).not.toHaveBeenCalled();
  expect(localStorage.getItem(qaKey)).toBe(previous);
  await act(async () => evidence.resolve(full));
  await screen.findAllByRole("button", {name: "View analysis"});
  await waitFor(() => expect(JSON.parse(localStorage.getItem(qaKey)!).candidate_ids).toEqual([run]));
  expect(new URL(location.href).searchParams.getAll("compare")).toEqual([run]);
});

it("hands Task QA the remaining row after removing the first default before evidence", async () => {
  const {summary, evidence, full} = holdIncompletePage();
  const view = mount("custom");
  await screen.findByRole("heading", {name: "Outcome and quality"});
  fireEvent.click(screen.getByRole("button", {name: `Remove ${labelFor(BOARD_READ.board.configurations[0])}`}));
  expect(new URL(location.href).searchParams.getAll("compare")).toEqual([LOW_ROW]);
  expect(screen.getByRole("button", {name: "Export CSV (1)"})).toBeEnabled();
  const preview = vi.spyOn(qa, "qaRequest").mockResolvedValue({task_ids: [], group_ids: [], job_ids: [], analysis_ids: [], editable_paths: []});
  view.rerender(<QaSelection />);
  await act(async () => summary.resolve(groupsSummary));
  await act(async () => evidence.resolve(full));
  await screen.findByText("Preview");
  expect(preview).toHaveBeenCalledExactlyOnceWith(`/benchmarks/${FIRST}/analyze-context`, "POST", JSON.parse(previous), expect.any(AbortSignal));
});

it("keeps lineup edits and score updates across a disconnect before the complete page", async () => {
  const {summary, evidence, full, replica, split} = holdIncompletePage(`&compare=${XHIGH_ROW}`);
  mount("custom");
  fireEvent.click(await screen.findByRole("button", {name: "+ Add run group"}));
  fireEvent.click(screen.getByRole("checkbox", {name: labelFor(BOARD_READ.board.configurations[1])}));
  expect(new URL(location.href).searchParams.getAll("compare")).toEqual([XHIGH_ROW, LOW_ROW]);
  expect(screen.getByRole("button", {name: "Export CSV (2)"})).toBeEnabled();
  act(() => replica.publish(() => ({...split, scoresUpdating: true})));
  await waitFor(() => expect(fetchAnalyzeBoardStatus).toHaveBeenCalledTimes(2));
  expect(fetchAnalyzeBoard).toHaveBeenCalledTimes(1);
  await act(async () => summary.resolve(groupsSummary));
  await waitFor(() => expect(pageReads()).toHaveLength(1));
  act(() => replica.disconnect());
  expect(screen.getByRole("button", {name: "Export CSV (2)"})).toBeEnabled();
  await act(async () => evidence.resolve({...full, scores_updating: true}));
  await waitFor(() => expect(JSON.parse(localStorage.getItem(qaKey)!).candidate_ids).toEqual([XHIGH_ROW, LOW_ROW]));
  expect(pageReads()).toHaveLength(1);
  expect(fetchAnalyzeBoardStatus).toHaveBeenCalledTimes(2);
});

it("removes early Metrics on summary denial and retries with the checked group", async () => {
  const {summary, full} = holdIncompletePage();
  mount("custom");
  await screen.findByRole("heading", {name: "Outcome and quality"});
  await act(async () => summary.reject(new CustomBenchmarkRequestError("Refused", 403)));
  const retry = await screen.findByRole("button", {name: "Retry groups"});
  expect(screen.queryByRole("heading", {name: "Outcome and quality"})).toBeNull();
  expect(pageReads()).toHaveLength(0);
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async path => path.endsWith("/leaderboard/groups/summary") ? groupsSummary : full);
  fireEvent.click(retry);
  await screen.findByRole("heading", {name: "Outcome and quality"});
  await waitFor(() => expect(JSON.parse(localStorage.getItem(qaKey)!)).toMatchObject(firstSelection));
  expect(pageReads()).toHaveLength(1);
});

/** Expose when Metrics may open a board separately from evidence availability. */
function PageAccess() {
  const group = useLeaderboardComparison({benchmarkId: FIRST, devUserId: "dev-contributor", evidence: "all"});
  return <output>{group.query.data ? "Complete" : group.metricsPage?.group_id ?? "Hidden"}</output>;
}

it("masks a split first page after a cached named refusal until checked recovery", async () => {
  const {summary, evidence, full, replica, split} = holdIncompletePage();
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
  const queryKey = leaderboardPageKey("dev-contributor", FIRST, {groupId: full.group_id, partitionId: null, offset: 50});
  const denied = new CustomBenchmarkRequestError("Refused", 403);
  await expect(client.fetchQuery({queryKey, queryFn: async () => { throw denied; }})).rejects.toBe(denied);
  render(<QueryClientProvider client={client}><PageAccess /></QueryClientProvider>);
  await waitFor(() => expect(summaryReads()).toBe(1));
  expect(screen.getByText("Hidden")).toBeInTheDocument();
  expect(pageReads()).toHaveLength(0);
  act(() => replica.publish(() => ({...split, pageId: FIRST})));
  expect(screen.getByText("Hidden")).toBeInTheDocument();
  await act(async () => summary.resolve(groupsSummary));
  await waitFor(() => expect(pageReads()).toHaveLength(1));
  expect(screen.getByText("Hidden")).toBeInTheDocument();
  await act(async () => evidence.resolve(full));
  expect(await screen.findByText("Complete")).toBeInTheDocument();
});

it("withdraws the split first page and rejects a conflicting catalog after recovery", async () => {
  const {summary, full, replica, split} = holdIncompletePage();
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
  render(<QueryClientProvider client={client}><PageAccess /></QueryClientProvider>);
  await screen.findByText(full.group_id);
  act(() => replica.publish(() => undefined));
  expect(screen.getByText("Hidden")).toBeInTheDocument();
  act(() => replica.publish(() => split));
  expect(await screen.findByText(full.group_id)).toBeInTheDocument();
  const other = groupsSummary.groups[1];
  await act(async () => summary.resolve({...groupsSummary, groups: [other]}));
  await waitFor(() => expect(pageReads()).toHaveLength(1));
  expect(pageReads()[0][0]).toContain(`group_id=${other.group_id}`);
  expect(screen.getByText("Hidden")).toBeInTheDocument();
});

/** Mount Task QA's actual handoff reader in place of Analyze under the same viewer and query client. */
function QaSelection() {
  const read = useQaAnalyzeSelection("dev-contributor", FIRST, true, false);
  return <>
    <output>{!read.selected ? "None" : read.error?.message ?? (read.isPending ? "Resolving" : "Preview")}</output>
    {read.error && <button onClick={() => void read.refetch()}>Retry</button>}
  </>;
}

it.each(["settled", "same row", "in flight", "reactivated", "denied then retried"])(
  "checks fresh grades for a new draft on the same page while Task QA stays mounted (%s)", async phase => {
    const {full, split, evidence} = holdIncompletePage(`&leaderboard_group=${groupPage.group_id}`);
    const earlier = structuredClone(full);
    earlier.incomplete[1].evidence.pop();
    earlier.incomplete[1].evidence_count = 2;
    earlier.incomplete[1].next_round_covered_tasks = 2;
    const fresh = Promise.withResolvers<unknown>();
    let reads = 0;
    vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async path => {
      if (groupsResponse(path) !== groupPage) return groupsResponse(path);
      if (++reads === 1) return evidence.promise;
      return reads === 2 ? fresh.promise : full;
    });
    const preview = vi.spyOn(qa, "qaRequest").mockResolvedValue({task_ids: [], group_ids: [], job_ids: [], analysis_ids: [], editable_paths: []});
    const client = createQueryClient();
    /** Keep the same query observer across a change in visibility. */
    const panel = (shown: boolean) => <QueryClientProvider client={client}><ViewShown.Provider value={shown}><QaSelection /></ViewShown.Provider></QueryClientProvider>;
    /** Both selections name the same replica page even though the server has another grade. */
    const reserve = (row: string) => deferQaAnalyzeSelection("dev-contributor", FIRST, {
      grouping: "standard", group_id: full.group_id, partition_id: full.partition_id, revision: full.revision,
      candidate_ids: [row], analysis_ids: [], metricsPage: split.pageId,
    }, "standard");
    reserve(phase === "same row" ? LOW_ROW : XHIGH_ROW);
    const view = render(panel(true));
    const output = screen.getByRole("status");
    expect(pageReads()).toHaveLength(1);
    const inFlight = phase === "in flight";
    if (!inFlight) {
      await act(async () => evidence.resolve(earlier));
      await screen.findByText("Preview");
      expect(pageReads()).toHaveLength(1);
      expect(preview).toHaveBeenCalledTimes(1);
      preview.mockClear();
    }
    const before = localStorage.getItem(qaKey);
    if (phase === "reactivated") view.rerender(panel(false));
    act(() => { reserve(LOW_ROW); });
    if (phase === "reactivated") {
      expect(pageReads()).toHaveLength(1);
      view.rerender(panel(true));
    }
    if (inFlight) await act(async () => evidence.resolve(earlier));
    expect(output).toHaveTextContent("Resolving");
    expect(pageReads()).toHaveLength(2);
    expect(localStorage.getItem(qaKey)).toBe(before);
    expect(preview).not.toHaveBeenCalled();
    if (phase === "denied then retried") {
      await act(async () => fresh.reject(new CustomBenchmarkRequestError("Refused", 403)));
      await screen.findByText("Refused");
      expect(localStorage.getItem(qaKey)).toBe(before);
      expect(localStorage.getItem(`${qaKey}:pending`)).toBeTruthy();
      expect(preview).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole("button", {name: "Retry"}));
    } else await act(async () => fresh.resolve(full));
    await screen.findByText("Preview");
    expect(screen.getByRole("status")).toBe(output);
    expect(pageReads()).toHaveLength(phase === "denied then retried" ? 3 : 2);
    expect(localStorage.getItem(`${qaKey}:pending`)).toBeNull();
    expect(preview).toHaveBeenCalledExactlyOnceWith(`/benchmarks/${FIRST}/analyze-context`, "POST", JSON.parse(previous), expect.any(AbortSignal));
  },
);

it("keeps a hidden Task QA panel from starting a second Standard read", async () => {
  const {summary, evidence, full} = holdIncompletePage();
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
  const preview = vi.spyOn(qa, "qaRequest").mockResolvedValue({task_ids: [], group_ids: [], job_ids: [], analysis_ids: [], editable_paths: []});
  /** Keep the QA workspace mounted while switching tabs as custom detail does. */
  const panel = (shown: boolean) => <QueryClientProvider client={client}><ViewShown.Provider value={shown}><QaSelection /></ViewShown.Provider></QueryClientProvider>;
  const view = render(panel(false));
  const {group_id, partition_id, revision, candidate_ids, analysis_ids} = firstSelection;
  act(() => { deferQaAnalyzeSelection("dev-contributor", FIRST, {grouping: "standard", group_id, partition_id, revision, candidate_ids, analysis_ids}, "standard"); });
  expect(summaryReads()).toBe(0);
  expect(pageReads()).toHaveLength(0);
  view.rerender(panel(true));
  await act(async () => summary.resolve(groupsSummary));
  await act(async () => evidence.resolve(full));
  await screen.findByText("Preview");
  expect(summaryReads()).toBe(1);
  expect(pageReads()).toHaveLength(1);
  expect(pageReads()[0][0]).toContain("offset=0");
  expect(preview).toHaveBeenCalledExactlyOnceWith(`/benchmarks/${FIRST}/analyze-context`, "POST", firstSelection, expect.any(AbortSignal));
});

it("confirms a stored Metrics draft from before page offsets on the first page", async () => {
  const {summary, evidence, full, split} = holdIncompletePage();
  const {group_id, partition_id, revision, candidate_ids, analysis_ids} = firstSelection;
  localStorage.setItem(`${qaKey}:pending`, JSON.stringify({
    grouping: "standard", group_id, partition_id, revision, candidate_ids, analysis_ids,
    preference: "standard", metricsPage: split.pageId, pending: FIRST, previous,
  }));
  const preview = vi.spyOn(qa, "qaRequest").mockResolvedValue({task_ids: [], group_ids: [], job_ids: [], analysis_ids: [], editable_paths: []});
  render(<QueryClientProvider client={createQueryClient()}><QaSelection /></QueryClientProvider>);
  await act(async () => summary.resolve(groupsSummary));
  await act(async () => evidence.resolve(full));
  await screen.findByText("Preview");
  expect(pageReads()).toHaveLength(1);
  expect(pageReads()[0][0]).toContain("offset=0");
  expect(localStorage.getItem(`${qaKey}:pending`)).toBeNull();
  expect(JSON.parse(localStorage.getItem(qaKey)!)).toMatchObject(firstSelection);
  expect(preview).toHaveBeenCalledExactlyOnceWith(`/benchmarks/${FIRST}/analyze-context`, "POST", firstSelection, expect.any(AbortSignal));
});

it.each(["resolve", "discard", "missing evidence"])("handles a reserved row in Task QA on %s", async (action) => {
  const {summary, evidence, full} = holdIncompletePage();
  const preview = vi.spyOn(qa, "qaRequest").mockResolvedValue({task_ids: [], group_ids: [], job_ids: [], analysis_ids: [], editable_paths: []});
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
  const {group_id, partition_id, revision, candidate_ids, analysis_ids} = firstSelection;
  deferQaAnalyzeSelection("dev-contributor", FIRST, {grouping: "standard", group_id, partition_id, revision, candidate_ids, analysis_ids}, "standard");
  render(<QueryClientProvider client={client}><QaSelection /></QueryClientProvider>);
  await act(async () => summary.resolve(groupsSummary));
  await waitFor(() => expect(pageReads()).toHaveLength(1));
  expect(screen.getByText("Resolving")).toBeInTheDocument();
  expect(preview).not.toHaveBeenCalled();
  if (action === "discard") act(() => forgetQaAnalyzeSelection("dev-contributor", FIRST));
  if (action === "missing evidence") full.items[0].evidence.pop();
  await act(async () => evidence.resolve(full));
  if (action === "resolve") {
    await screen.findByText("Preview");
    expect(preview).toHaveBeenCalledExactlyOnceWith(`/benchmarks/${FIRST}/analyze-context`, "POST", firstSelection, expect.any(AbortSignal));
  } else {
    await screen.findByText(action === "discard" ? "None" : /Open Analyze to resolve/);
    expect(preview).not.toHaveBeenCalled();
    expect(localStorage.getItem(qaKey)).toBe(action === "discard" ? null : previous);
  }
});

/** Leave Analyze while the first page still lacks evidence, then release both checked reads. */
async function openQaEarly(search = "", change: Record<string, unknown> = {}) {
  const {summary, evidence, full} = holdIncompletePage(search);
  const preview = vi.spyOn(qa, "qaRequest").mockResolvedValue({task_ids: [], group_ids: [], job_ids: [], analysis_ids: [], editable_paths: []});
  const view = mount("custom");
  await waitFor(() => expect(summaryReads()).toBe(1));
  view.rerender(<QaSelection />);
  expect(screen.queryByRole("region", {name: "Benchmark analysis"})).toBeNull();
  expect(preview).not.toHaveBeenCalled();
  await act(async () => summary.resolve(groupsSummary));
  await act(async () => evidence.resolve({...full, ...change}));
  return preview;
}

it("resolves the new incomplete row in Task QA after Analyze unmounts before the summary", async () => {
  const preview = await openQaEarly();
  await screen.findByText("Preview");
  expect(preview).toHaveBeenCalledExactlyOnceWith(`/benchmarks/${FIRST}/analyze-context`, "POST", firstSelection, expect.any(AbortSignal));
  expect(pageReads()).toHaveLength(1);
  expect(pageReads()[0][0]).toContain(`group_id=${groupPage.group_id}`);
});

it("checks current attempts after early unmount even with a cached QA page for the same revision", async () => {
  const {summary, evidence, full} = holdIncompletePage();
  const client = createQueryClient();
  const old = pageSchema.parse(full);
  old.incomplete[0].evidence[0].trial_id = FIRST;
  client.setQueryData([...customBenchmarkKeys.leaderboard("dev-contributor", FIRST), full.group_id, null, null, 0], old);
  const preview = vi.spyOn(qa, "qaRequest").mockResolvedValue({task_ids: [], group_ids: [], job_ids: [], analysis_ids: [], editable_paths: []});
  const view = mount("custom", client);
  await screen.findByRole("region", {name: "Lineup"});
  view.rerender(<QaSelection />);
  await act(async () => summary.resolve(groupsSummary));
  await waitFor(() => expect(pageReads()).toHaveLength(1));
  expect(preview).not.toHaveBeenCalled();
  await act(async () => evidence.resolve(full));
  await screen.findByText("Preview");
  expect(preview).toHaveBeenCalledExactlyOnceWith(`/benchmarks/${FIRST}/analyze-context`, "POST", firstSelection, expect.any(AbortSignal));
  expect(pageReads()).toHaveLength(1);
});

it("checks the named partition after an early switch into Task QA", async () => {
  const preview = await openQaEarly(`&leaderboard_group=${groupPage.group_id}&leaderboard_partition=${groupPage.partition_id}`);
  await screen.findByText("Preview");
  expect(pageReads().at(-1)?.[0]).toContain(`partition_id=${encodeURIComponent(groupPage.partition_id)}`);
  expect(preview).toHaveBeenCalledExactlyOnceWith(`/benchmarks/${FIRST}/analyze-context`, "POST", firstSelection, expect.any(AbortSignal));
});

it("hands Task QA a restored run's whole Metrics row after early unmount", async () => {
  const run = `${XHIGH_ROW}/run:${groupPage.items[0].evidence[0].group_id}`;
  const preview = await openQaEarly(`&compare=${encodeURIComponent(run)}`);
  await screen.findByText("Preview");
  expect(preview).toHaveBeenCalledExactlyOnceWith(`/benchmarks/${FIRST}/analyze-context`, "POST", firstSelection, expect.any(AbortSignal));
  expect(new URL(location.href).searchParams.getAll("compare")).toEqual([run]);
});

it.each([
  ["a conflicting default partition", "", {partition_id: "different"}],
  ["a conflicting explicit partition", `&leaderboard_group=${groupPage.group_id}&leaderboard_partition=${groupPage.partition_id}`, {partition_id: "different"}],
  ["a different revision", "", {revision: "different"}],
] as const)("keeps Task QA unresolved after early unmount with %s", async (_label, search, change) => {
  const preview = await openQaEarly(search, change);
  await screen.findByText(/Open Analyze to resolve the selected rows/);
  expect(preview).not.toHaveBeenCalled();
  expect(localStorage.getItem(qaKey)).toBe(previous);
});

/** Publish both pages in Zero and hold the first 50 ranked rows of the checked answer. */
function holdRankedPages(search: string) {
  const {summary, evidence, full, replica} = holdIncompletePage(search);
  const items = twoPages(groupPage.items[0]);
  const row = pageRow({benchmarkId: FIRST, groupId: null, partitionId: null}, {items, total: items.length});
  const page = {...full, incomplete: [], total: items.length, limit: 50};
  // A previous version's references leave both cuts to the held REST reader, even after clearing the lineup.
  replica.publish(() => ({...row, page: {...page, items: items.map(({evidence, ...meta}) => ({...meta, evidence_count: evidence.length,
    evidence_part: JSON.stringify(["pageEvidence", FIRST, meta.configuration_id])}))}}));
  return {summary, evidence, first: {...page, items: items.slice(0, 50)}};
}

it.each(["default", "restored", "first-page pick", "wrong offset"])("checks the selected Metrics page in Task QA after Next with %s", async mode => {
  const onFirst = mode === "first-page pick";
  const {first} = holdRankedPages(mode === "default" ? "" : `&compare=${onFirst ? XHIGH_ROW : LOW_ROW}`);
  const second = {...first, offset: mode === "wrong offset" ? 0 : 50, items: twoPages(groupPage.items[0]).slice(50)};
  const held = Promise.withResolvers<unknown>();
  const preview = vi.spyOn(qa, "qaRequest").mockResolvedValue({task_ids: [], group_ids: [], job_ids: [], analysis_ids: [], editable_paths: []});
  let inQa = false;
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async path => {
    const answer = groupsResponse(path);
    if (answer !== groupPage) return answer;
    return path.includes("offset=50") ? inQa ? second : held.promise : first;
  });
  const view = mount("custom");
  const nav = await screen.findByRole("navigation", {name: "Model row pages"});
  fireEvent.click(within(nav).getByRole("button", {name: "Next"}));
  await waitFor(() => expect(pageReads()[1]?.[0]).toContain("offset=50"));
  expect(JSON.parse(localStorage.getItem(`${qaKey}:pending`)!).candidate_ids).toEqual([onFirst ? XHIGH_ROW : LOW_ROW]);
  const before = localStorage.getItem(qaKey);
  inQa = true;
  view.rerender(<QaSelection />);
  await screen.findByText(/Open Analyze to resolve|Preview/);
  expect(pageReads()).toHaveLength(3);
  expect(pageReads()[2][0]).toContain(onFirst ? "offset=0" : "offset=50");
  if (mode === "wrong offset") {
    expect(screen.getByText(/Open Analyze to resolve/)).toBeInTheDocument();
    expect(preview).not.toHaveBeenCalled();
    expect(localStorage.getItem(qaKey)).toBe(before);
  } else {
    expect(preview).toHaveBeenCalledExactlyOnceWith(`/benchmarks/${FIRST}/analyze-context`, "POST",
      onFirst ? firstSelection : JSON.parse(previous), expect.any(AbortSignal));
    expect(localStorage.getItem(`${qaKey}:pending`)).toBeNull();
  }
});

it("keeps Task QA unresolved when the last selected row is on the second page after early unmount", async () => {
  const {summary, evidence, first} = holdRankedPages(`&compare=${XHIGH_ROW}&compare=${LOW_ROW}`);
  const preview = vi.spyOn(qa, "qaRequest").mockRejectedValue(new Error("Unexpected preview"));
  const view = mount("custom");
  await screen.findByRole("button", {name: "Export CSV (2)"});
  view.rerender(<QaSelection />);
  await act(async () => summary.resolve(groupsSummary));
  await act(async () => evidence.resolve(first));
  await screen.findByText(/Open Analyze to resolve the selected rows/);
  expect(preview).not.toHaveBeenCalled();
  expect(pageReads()).toHaveLength(1);
  expect(localStorage.getItem(qaKey)).toBe(previous);
});

it.each(["opening", "replacement"])("clears the prior QA handoff on an empty split page at %s", async phase => {
  const {replica, split} = holdIncompletePage(phase === "opening" ? `&leaderboard_group=${groupPage.group_id}` : "");
  const empty = {...split, pageId: "00000000-0000-4000-8000-000000000002", partitionId: "", computedAt: 2000,
    page: {...split.page, partition_id: null, partitions: [], items: [], incomplete: []}};
  const preview = vi.spyOn(qa, "qaRequest").mockRejectedValue(new Error("Unexpected preview"));
  vi.mocked(fetchAnalyzeBoardStatus).mockReturnValue(Promise.withResolvers<never>().promise);
  if (phase === "opening") replica.publish(() => empty);
  const view = mount("custom");
  if (phase === "replacement") {
    await waitFor(() => expect(localStorage.getItem(`${qaKey}:pending`)).toBeTruthy());
    act(() => replica.publish(() => empty));
  }
  await waitFor(() => expect(fetchAnalyzeBoardStatus).toHaveBeenCalledWith(
    {kind: "custom", id: FIRST, groupId: split.groupId, partitionId: null}, expect.any(AbortSignal)));
  expect(new URL(location.href).searchParams.has("compare")).toBe(false);
  view.rerender(<QaSelection />);
  expect(screen.getByText("None")).toBeInTheDocument();
  expect(localStorage.getItem(qaKey)).toBeFalsy();
  expect(localStorage.getItem(`${qaKey}:pending`)).toBeNull();
  expect(preview).not.toHaveBeenCalled();
});

it("discards the previous handoff on an explicit clear before evidence", async () => {
  const preview = await openQaEarly("&compare=");
  await screen.findByText("None");
  expect(preview).not.toHaveBeenCalled();
  expect(localStorage.getItem(qaKey)).toBeFalsy();
});

it.each(["replace", "discard", "replace after clear"])("respects a cross-tab %s before the evidence arrives", async action => {
  const {summary, evidence, first} = holdRankedPages(action === "replace after clear" ? "&compare=" : "");
  const hash = vi.spyOn(crypto.subtle, "digest");
  mount("custom");
  await screen.findByRole("region", {name: "Lineup"});
  await act(async () => summary.resolve(groupsSummary));
  await waitFor(() => expect(pageReads()).toHaveLength(1));
  const newer = action === "discard" ? null : JSON.stringify({...JSON.parse(previous), analysis_ids: [FIRST]});
  const oldValue = localStorage.getItem(qaKey);
  localStorage.removeItem(`${qaKey}:pending`);
  if (newer) localStorage.setItem(qaKey, newer);
  else localStorage.removeItem(qaKey);
  act(() => window.dispatchEvent(new StorageEvent("storage", {key: qaKey, oldValue, newValue: newer})));
  await act(async () => evidence.resolve(first));
  await screen.findByRole("navigation", {name: "Model row pages"});
  expect(hash).not.toHaveBeenCalled();
  expect(localStorage.getItem(qaKey)).toBe(newer);
});

it("keeps a newer cross-tab handoff when an old digest finishes", async () => {
  const digest = Promise.withResolvers<ArrayBuffer>();
  const hash = vi.spyOn(crypto.subtle, "digest").mockReturnValueOnce(digest.promise);
  const {summary, evidence, full} = holdIncompletePage();
  mount("custom");
  await act(async () => summary.resolve(groupsSummary));
  await act(async () => evidence.resolve(full));
  await waitFor(() => expect(hash).toHaveBeenCalled());
  const newer = JSON.stringify({...JSON.parse(previous), analysis_ids: [FIRST]});
  localStorage.setItem(qaKey, newer);
  act(() => window.dispatchEvent(new StorageEvent("storage", {key: qaKey, oldValue: previous, newValue: newer})));
  await act(async () => digest.resolve(new ArrayBuffer(32)));
  expect(localStorage.getItem(qaKey)).toBe(newer);
});

it("opens the same SE Analyze report from authorized evidence parts without a page GET", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  evidencePage();
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", {name: "SE Analyze"}));
  await user.click((await screen.findAllByRole("button", {name: "View analysis"}))[0]);
  expect(await screen.findByRole("heading", {name: "gpt-6-luna · codex@0.162.1 · xhigh"})).toBeInTheDocument();
  const target = JSON.parse(screen.getAllByText("Analyze control")[0].getAttribute("data-target")!);
  const evidence = groupPage.items[0].evidence;
  expect(target).toEqual({kind: "jobs", jobIds: [...new Set(evidence.map(item => item.job_id))],
    trialIds: [...new Set(evidence.map(item => item.trial_id))].sort()});
  expect(pageReads()).toHaveLength(0);
});

it("hands off just the restored Metrics row and refreshes flags without a page GET", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  const run = `${XHIGH_ROW}/run:${groupPage.items[0].evidence[0].group_id}`;
  window.history.replaceState(null, "", `/?view=analyze&compare=${encodeURIComponent(run)}`);
  const {parts, replica, page, row} = evidencePage();
  synced.evidence = parts.slice(-1);
  mount("custom");
  await waitFor(() => expect(JSON.parse(localStorage.getItem(qaKey)!)).toMatchObject({...firstSelection, urlRows: [run]}));
  await screen.findByRole("region", {name: "Lineup"});
  const before = vi.mocked(fetchAnalyzeBoardStatus).mock.calls.length;
  act(() => replica.publish(() => ({...row, page, scoresStale: true})));
  await waitFor(() => expect(vi.mocked(fetchAnalyzeBoardStatus).mock.calls.length).toBeGreaterThan(before));
  const summaries = summaryReads();
  fireEvent.click(screen.getByRole("button", {name: "Refresh"}));
  await waitFor(() => expect(summaryReads()).toBe(summaries + 1));
  expect(pageReads()).toHaveLength(0);
});

it("waits for both selected offsets and hands off their exact attempts together", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", `/?view=analyze&compare=${XHIGH_ROW}&compare=${LOW_ROW}`);
  const {parts} = evidencePage(twoPages(groupPage.items[0]));
  synced.evidence = parts.filter(part => groupPage.items.some(item => part.part.includes(item.configuration_id)));
  mount("custom");
  const nav = await screen.findByRole("navigation", {name: "Model row pages"});
  expect(localStorage.getItem(qaKey)).toBeNull();
  expect(JSON.parse(localStorage.getItem(`${qaKey}:pending`)!).candidate_ids).toEqual([XHIGH_ROW, LOW_ROW]);
  fireEvent.click(within(nav).getByRole("button", {name: "Next"}));
  const trials = groupPage.items.flatMap(row => row.evidence.map(trial => trial.trial_id)).sort();
  const digest = createHash("sha256").update(JSON.stringify(trials)).digest("hex");
  await waitFor(() => expect(JSON.parse(localStorage.getItem(qaKey)!)).toMatchObject({candidate_ids: [XHIGH_ROW, LOW_ROW], evidence_digest: digest}));
  expect(pageReads()).toHaveLength(0);
});

it("keeps a valid off-page pick and drops a missing pick after checking the whole group", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", `/?view=analyze&compare=row:removed&compare=${LOW_ROW}`);
  evidencePage(twoPages(groupPage.items[0]));
  mount("custom");
  const nav = await screen.findByRole("navigation", {name: "Model row pages"});
  expect(new URL(location.href).searchParams.getAll("compare")).toEqual(["row:removed", LOW_ROW]);
  expect(localStorage.getItem(qaKey)).toBeNull();
  fireEvent.click(within(nav).getByRole("button", {name: "Next"}));
  await screen.findByText(/51–51 of 51/);
  expect(new URL(location.href).searchParams.getAll("compare")).toEqual([LOW_ROW]);
  await waitFor(() => expect(JSON.parse(localStorage.getItem(qaKey)!)).toMatchObject(JSON.parse(previous)));
  expect(pageReads()).toHaveLength(0);
});

it("retires an open report on partial evidence loss until a fresh named page answers", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  const {parts} = evidencePage();
  const held = Promise.withResolvers<unknown>();
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async path => groupsResponse(path) === groupPage ? held.promise : groupsResponse(path));
  mount("custom");
  fireEvent.click(await screen.findByRole("tab", {name: "SE Analyze"}));
  fireEvent.click((await screen.findAllByRole("button", {name: "View analysis"}))[0]);
  const heading = await screen.findByRole("heading", {name: XHIGH});
  expect(pageReads()).toHaveLength(0);
  act(() => synced.publishEvidence(parts.slice(1)));
  expect(heading).not.toBeInTheDocument();
  expect(screen.queryByText("Analyze control")).toBeNull();
  await waitFor(() => expect(pageReads()).toHaveLength(1));
  expect(pageReads()[0][0]).toContain(`group_id=${groupPage.group_id}`);
  await act(async () => held.resolve(groupPage));
  expect(await screen.findAllByRole("button", {name: "View analysis"})).toHaveLength(3);
});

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

/** The mock returns ZERO_PENDING directly, bypassing the shared parts reader's deadline. */
it("waits while the mock reports pending parts, then draws them without fetching the board document over REST", async () => {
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

/** Run one delivery and the query notifications it schedules. */
async function deliver(answer?: () => void) {
  await act(async () => { answer?.(); });
  await act(async () => { await vi.advanceTimersByTimeAsync(5); });
}

/** Hold the opening choice and first populated page independently of stream readiness. */
function standardVisit(link: string | null, zero = true) {
  vi.useFakeTimers();
  installFakeEventSource();
  onTestFinished(/** Restore the browser clock and stream. */ () => { vi.useRealTimers(); vi.unstubAllGlobals(); });
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", zero ? "https://sync.test" : "");
  if (zero) synced.zero = pageReplica(() => undefined);
  window.history.replaceState(null, "", `/?view=analyze${link ? `&leaderboard_group=${link}` : ""}`);
  const [empty, second] = groupsSummary.groups;
  const opening = Promise.withResolvers<unknown>();
  const page = Promise.withResolvers<unknown>();
  const repeat = Promise.withResolvers<unknown>();
  const populated = {...groupPage, benchmark_id: FIRST, group_id: second.group_id};
  let asked = false;
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => {
    if (path.endsWith("/model-groups/default")) return opening.promise;
    const response = groupsResponse(path);
    if (response === groupsSummary) return {...groupsSummary, opens_group_id: second.group_id};
    if (response !== groupPage) return response;
    if (path.includes(`group_id=${empty.group_id}`)) return {...groupPage, benchmark_id: FIRST, group_id: empty.group_id,
      partition_id: "", partitions: [], items: [], incomplete: [], total: 0};
    if (asked) return repeat.promise;
    asked = true;
    return page.promise;
  });
  mount("custom", createQueryClient(), undefined, true);
  return {
    /** Let the saved setup choose Standard. */
    open: () => deliver(() => opening.resolve({audience: null, settings_ids: {}})),
    /** Resolve the first page before status and body. */
    answer: () => deliver(() => page.resolve(populated)),
    /** Resolve a catch-up after the first board has drawn. */
    finish: () => deliver(() => repeat.resolve(populated)),
  };
}

it.each(["switch", "automatic opening", "linked reload"] as const)("keeps Standard coverage through %s without repeating the populated group's reads", async mode => {
  const switching = mode === "switch", linked = mode === "linked reload";
  const [empty, second] = groupsSummary.groups;
  if (linked) localStorage.setItem(`ge.leaderboard-group:${getSnapshot().userId}:${FIRST}`, JSON.stringify([empty.group_id, null]));
  if (switching) vi.mocked(fetchAnalyzeBoard).mockResolvedValueOnce({...BOARD_READ, board: {...BOARD_READ.board, configurations: []}} as never);
  const visit = standardVisit(switching ? empty.group_id : linked ? second.group_id : null, !linked);
  if (linked) {
    await deliver();
    await deliver(markReady);
    expect([pageReads().length, summaryReads()]).toEqual([0, 0]);
    expect(vi.mocked(fetchCustomBenchmarkJson).mock.calls.some(([path]) => path.includes("/model-groups/summary"))).toBe(false);
    expect(fetchAnalyzeBoardStatus).not.toHaveBeenCalled();
    expect(fetchAnalyzeBoard).not.toHaveBeenCalled();
  }
  await visit.open();
  await deliver(markReady);
  if (switching) {
    await deliver();
    const selector = screen.getByLabelText("Leaderboard group");
    expect(selector).toHaveValue(empty.group_id);
    expect(fetchAnalyzeBoard).toHaveBeenCalledTimes(1);
    vi.clearAllMocks();
    await deliver(() => { fireEvent.change(selector, {target: {value: second.group_id}}); });
  }
  await deliver(markReady);
  const status = Promise.withResolvers<typeof BOARD_STATUS>();
  const body = Promise.withResolvers<typeof BOARD_READ>();
  vi.mocked(fetchAnalyzeBoardStatus).mockImplementationOnce(async () => await status.promise as never);
  vi.mocked(fetchAnalyzeBoard).mockImplementationOnce(async () => await body.promise as never);
  await visit.answer();
  await deliver(() => status.resolve(BOARD_STATUS));
  await deliver(() => body.resolve(BOARD_READ));
  expect(screen.getByLabelText("Leaderboard group")).toHaveValue(second.group_id);
  expect(screen.getByRole("heading", {name: "Outcome and quality"})).toBeInTheDocument();
  expect(screen.getByRole("button", {name: "Export CSV (2)"})).toBeEnabled();
  await visit.finish();
  await deliver();
  expect(pageReads()[0][0]).toContain(`group_id=${second.group_id}`);
  expect([pageReads().length, summaryReads(), vi.mocked(fetchAnalyzeBoardStatus).mock.calls.length,
    vi.mocked(fetchAnalyzeBoard).mock.calls.length]).toEqual([1, 1, 1, 1]);
});

it.each(["change", "late ready"])("keeps Standard coverage for a %s during the first populated page", async event => {
  const visit = standardVisit(groupsSummary.groups[1].group_id, event === "change");
  await visit.open();
  if (event === "change") await deliver(markReady);
  expect(pageReads()).toHaveLength(1);
  await deliver(event === "change" ? () => emitChange([`leaderboard:${FIRST}`]) : markReady);
  expect(pageReads()).toHaveLength(1);
  await visit.answer();
  expect(pageReads()).toHaveLength(2);
  await visit.finish();
});

it("keeps Standard coverage on a warm Zero page without repeating the board or list", async () => {
  installFakeEventSource();
  onTestFinished(/** Restore the browser stream. */ () => { vi.unstubAllGlobals(); });
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  synced.zero = pageReplica();
  mount("custom", createQueryClient(), undefined, true);
  await waitFor(() => expect(streamSubjects()).toEqual(expect.arrayContaining([
    `benchmark_analyses:${FIRST}`, `comparison_definition:${FIRST}:dev-contributor`,
  ])));
  await act(async () => markReady());
  await screen.findByRole("region", {name: "Lineup"});
  await screen.findByLabelText("Leaderboard group");
  expect(streamSubjects()).toContain(`leaderboard:${FIRST}`);
  expect(FakeSource.instances).toHaveLength(2);
  await act(async () => emitChange([`leaderboard:${FIRST}`]));
  expect(pageReads()).toHaveLength(0);
  expect(summaryReads()).toBe(1);
  expect(fetchAnalyzeBoardStatus).toHaveBeenCalledTimes(1);
  expect(fetchAnalyzeBoard).toHaveBeenCalledTimes(1);
});

it("keeps split evidence on Zero's updates and reads a manual fallback once without refreshing the list", async () => {
  vi.useFakeTimers();
  installFakeEventSource();
  onTestFinished(/** Restore the clock and stream. */ () => { vi.useRealTimers(); vi.unstubAllGlobals(); });
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  const [first, second] = groupsSummary.groups;
  window.history.replaceState(null, "", `/?view=analyze&leaderboard_group=${first.group_id}`);
  synced.zero = pageReplica(/** The linked group alone has a stored page. */ args => args.groupId === first.group_id ? splitRow(args) : undefined);
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(/** Return the named group's complete page. */ async path =>
    path.includes(`group_id=${second.group_id}`) ? {...groupPage, group_id: second.group_id} : groupsResponse(path));
  mount("custom", createQueryClient(), undefined, true);
  await deliver();
  await deliver(markReady);
  await deliver();
  expect(pageReads()).toHaveLength(1);
  expect(pageReads()[0][0]).toContain(`group_id=${first.group_id}`);
  await deliver(() => emitChange([`leaderboard:${FIRST}`]));
  expect([pageReads().length, summaryReads()]).toEqual([1, 1]);
  const selector = screen.getByLabelText("Leaderboard group");
  await deliver(() => fireEvent.change(selector, {target: {value: second.group_id}}));
  await deliver();
  expect(selector).toHaveValue(second.group_id);
  expect(pageReads()[1][0]).toContain(`group_id=${second.group_id}`);
  expect([pageReads().length, summaryReads()]).toEqual([2, 1]);
  expect(streamSubjects()).toContain(`leaderboard:${FIRST}`);
});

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

/** The stored row of a benchmark's first group. One never saved is the default: its page names no group, as the server writes it, so only the row does. */
function firstRow(args: Parameters<typeof pageRow>[0], calculation = 1, rows = groupPage.items.length, group_id: string | null = null) {
  const row = splitRow(args, rows, calculation);
  return {...row, page: {...row.page, group_id, items: row.page.items.slice(0, rows), incomplete: []}};
}

/** Open Analyze on a benchmark's first group, saved or the default, each complete page held until the test answers it. */
function openFirstGroup(saved = false, others: typeof groupsSummary.groups = []) {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze");
  const group_id = saved ? groupPage.group_id : null;
  const summary = {...groupsSummary, groups: [{...groupsSummary.groups[0], name: "Group 1", legacy: !saved}, ...others]};
  const reads: PromiseWithResolvers<unknown>[] = [];
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => {
    const answer = groupsResponse(path);
    if (answer === groupsSummary) return summary;
    if (answer !== groupPage) return answer;
    reads.push(Promise.withResolvers());
    return reads.at(-1)!.promise;
  });
  const replica = pageReplica(args => firstRow(args, 1, 2, group_id));
  synced.zero = replica;
  const view = mount("custom", createQueryClient());
  /** Answer the newest held page as the server does for this group. */
  const answer = (change: Record<string, unknown> = {}) => act(async () => reads.at(-1)!.resolve({...groupPage, benchmark_id: FIRST, group_id, incomplete: [], ...change}));
  return {replica, reads, view, answer};
}

it("keeps the default group's board on screen while a regrade's new page loads", async () => {
  const {replica, reads, answer} = openFirstGroup();
  await waitFor(() => expect(reads).toHaveLength(1));
  await answer();
  const lineup = await screen.findByRole("region", {name: "Lineup"});
  const [first] = BOARD_READ.board.configurations;
  const regraded = {...first, model: "gpt-regraded"};
  vi.mocked(fetchAnalyzeBoardStatus).mockResolvedValue({...BOARD_STATUS, computed_at: "2026-10-23T15:00:00+00:00"} as never);
  vi.mocked(fetchAnalyzeBoard).mockResolvedValue({...BOARD_READ, computed_at: "2026-10-23T15:00:00+00:00",
    board: {...BOARD_READ.board, configurations: [regraded, ...BOARD_READ.board.configurations.slice(1)]}} as never);
  act(() => replica.publish(args => firstRow(args, 2)));
  expect(lineup).toBeInTheDocument();
  await waitFor(() => expect(reads).toHaveLength(2));
  // The new figures land in the same board while its complete page is still held.
  expect(await within(lineup).findByRole("button", {name: `Remove ${labelFor(regraded)}`})).toBeInTheDocument();
  expect(screen.queryByText("Loading model rows…")).toBeNull();
  await answer();
  expect(lineup).toBeInTheDocument();
});

it("hides the default group's board at once when Zero withdraws its page, and keeps it hidden when REST refuses", async () => {
  const {replica, reads, answer} = openFirstGroup();
  await waitFor(() => expect(reads).toHaveLength(1));
  await answer();
  await screen.findByRole("region", {name: "Lineup"});
  act(() => replica.publish(() => undefined));
  expect(screen.queryByRole("region", {name: "Lineup"})).toBeNull();
  await waitFor(() => expect(reads).toHaveLength(2));
  await act(async () => reads[1].reject(new CustomBenchmarkRequestError("Forbidden", 403)));
  expect(await screen.findByText("Forbidden")).toBeInTheDocument();
  expect(screen.queryByRole("region", {name: "Lineup"})).toBeNull();
});

it.each([["default", "replicated"], ["default", "over REST"], ["saved", "replicated"], ["saved", "over REST"]])(
"drops a run group the reader lost when its withdrawal arrives with the rebuild, on a %s group with the board %s", async (group, served) => {
  const [kept, lost] = storedBoard.configurations;
  const viaZero = served === "replicated";
  const document = viaZero ? storedBoard : BOARD_READ.board;
  const label = labelFor((viaZero ? lost : BOARD_READ.board.configurations[1]) as never);
  if (viaZero) {
    synced.publishBoard(BOARD_STATUS.board_id, storedParts);
    vi.mocked(fetchAnalyzeBoardStatus).mockResolvedValue({...BOARD_STATUS, replicated: true} as never);
  }
  const {replica, reads, answer} = openFirstGroup(group === "saved");
  await waitFor(() => expect(reads).toHaveLength(1));
  await answer();
  await screen.findByRole("region", {name: "Lineup"});
  await userEvent.setup().click(await screen.findByRole("button", {name: "+ Add run group"}));
  expect(document.configurations.length).toBeGreaterThan(1);
  expect(screen.getByRole("checkbox", {name: label})).toBeInTheDocument();
  vi.mocked(fetchAnalyzeBoardStatus).mockReturnValue(new Promise(() => undefined));
  act(() => {
    if (viaZero) synced.publishBoard(BOARD_STATUS.board_id, storedParts.map((p) => p.part === '["board"]'
      ? {...p, digest: "without", content: {...(p.content as object), configurations: [kept]}} : p));
    replica.publish(args => firstRow(args, 2, 1, group === "saved" ? groupPage.group_id : null));
  });
  // The menu closes when the board starts over, so the board itself must be gone too.
  expect(screen.queryByRole("region", {name: "Lineup"})).toBeNull();
  expect(window.document.body.textContent).not.toContain(label);
  expect(screen.queryByRole("checkbox", {name: label})).toBeNull();
});

it.each(["default", "saved"])("starts a %s group's board over when the rebuild took one of its attempts from the reader", async (group) => {
  const group_id = group === "saved" ? groupPage.group_id : null;
  const {replica, reads, answer} = openFirstGroup(group === "saved");
  await waitFor(() => expect(reads).toHaveLength(1));
  await answer();
  await screen.findByRole("region", {name: "Lineup"});
  vi.mocked(fetchAnalyzeBoardStatus).mockReturnValue(new Promise(() => undefined));
  act(() => replica.publish(args => {
    const row = firstRow(args, 2, 2, group_id);
    const [first, ...others] = row.page.items;
    return {...row, page: {...row.page, items: [{...first, evidence_count: first.evidence_count - 1}, ...others]}};
  }));
  expect(screen.queryByRole("region", {name: "Lineup"})).toBeNull();
  expect(screen.getByText("Loading stored statistics…")).toBeInTheDocument();
});

it("keeps the board on screen when a regrade only moves a run group to another page of the list", async () => {
  const {replica, reads, answer} = openFirstGroup();
  /** The stored page of 51 run groups, one more than a page shows. */
  const longRow = (args: Parameters<typeof pageRow>[0], calculation: number) => {
    const row = firstRow(args, calculation);
    return {...row, page: {...row.page, total: 51, items: Array.from({length: 51}, (_, i) => ({...row.page.items[0], configuration_id: `run-group-${i}`}))}};
  };
  act(() => replica.publish(args => longRow(args, 1)));
  await waitFor(() => expect(reads.length).toBeGreaterThan(0));
  await answer();
  const lineup = await screen.findByRole("region", {name: "Lineup"});
  act(() => replica.publish(args => {
    const row = longRow(args, 2);
    return {...row, page: {...row.page, items: row.page.items.toReversed()}};
  }));
  expect(lineup).toBeInTheDocument();
});

it("keeps the board through a REST page that is still building, then starts over when the finished page lost a run group", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze");
  synced.zero = pageReplica(() => undefined);
  let page: Record<string, unknown> = {...groupPage, incomplete: []};
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => groupsResponse(path) === groupPage ? page : groupsResponse(path));
  const client = createQueryClient();
  mount("custom", client);
  const lineup = await screen.findByRole("region", {name: "Lineup"});
  /** Read every page again, as a live event does. */
  const readAgain = async (next: Record<string, unknown>) => { page = next; await act(async () => client.invalidateQueries({predicate: ({queryKey}) => !queryKey.includes("status")})); };
  await readAgain({...groupPage, building: true, total: 0, items: [], incomplete: []});
  expect(lineup).toBeInTheDocument();
  vi.mocked(fetchAnalyzeBoardStatus).mockReturnValue(new Promise(() => undefined));
  await readAgain({...groupPage, total: 1, items: groupPage.items.slice(0, 1), incomplete: []});
  expect(screen.queryByRole("region", {name: "Lineup"})).toBeNull();
});

it("shows no default rows once the checked list names another first group", async () => {
  const {replica, reads} = openFirstGroup();
  const other = groupsSummary.groups[1];
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => {
    const answer = groupsResponse(path);
    if (answer === groupsSummary) return {...groupsSummary, groups: [other]};
    return answer === groupPage ? new Promise(() => undefined) : answer;
  });
  await waitFor(() => expect(pageReads().at(-1)?.[0]).toContain(`group_id=${other.group_id}`));
  expect(replica.requests.length).toBeGreaterThan(0);
  expect(reads).toHaveLength(0);
  expect(screen.queryByRole("region", {name: "Lineup"})).toBeNull();
});

it("refuses a stored page that names another group than its row", async () => {
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
  const {summary, split, replica} = holdIncompletePage();
  render(<QueryClientProvider client={client}><PageAccess /></QueryClientProvider>);
  await act(async () => summary.resolve(groupsSummary));
  await waitFor(() => expect(pageReads()).toHaveLength(1));
  act(() => replica.publish(() => ({...split, pageId: FIRST, page: {...split.page, group_id: groupsSummary.groups[1].group_id}})));
  expect(screen.getByText("Hidden")).toBeInTheDocument();
});

it("finishes a default-group selection in Task QA that was made before the page read answered", async () => {
  const preview = vi.spyOn(qa, "qaRequest").mockResolvedValue({task_ids: [], group_ids: [], job_ids: [], analysis_ids: [], editable_paths: []});
  const {reads, view, answer} = openFirstGroup();
  await screen.findByRole("region", {name: "Lineup"});
  await waitFor(() => expect(reads).toHaveLength(1));
  view.rerender(<QaSelection />);
  await answer();
  await screen.findByText("Preview");
  expect(preview).toHaveBeenCalledExactlyOnceWith(`/benchmarks/${FIRST}/analyze-context`, "POST",
    expect.objectContaining({group_id: groupPage.group_id, candidate_ids: [XHIGH_ROW]}), expect.any(AbortSignal));
});

it("drops a run group the reader lost from a dataset group's board when its withdrawal arrives with the rebuild", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  // A dataset reads its stored page only for a group the link names.
  window.history.replaceState(null, "", `/?view=analyze&leaderboard_group=${groupPage.group_id}`);
  const replica = pageReplica(args => ({...pageRow(args), datasetId: FIRST}));
  synced.zero = replica;
  const label = labelFor(BOARD_READ.board.configurations[1] as never);
  mount("dataset", createQueryClient());
  await screen.findByRole("region", {name: "Lineup"});
  await userEvent.setup().click(await screen.findByRole("button", {name: "+ Add run group"}));
  expect(screen.getByRole("checkbox", {name: label})).toBeInTheDocument();
  vi.mocked(fetchAnalyzeBoardStatus).mockReturnValue(new Promise(() => undefined));
  const page = {...groupPage, total: 1, items: groupPage.items.slice(0, 1), incomplete: []};
  act(() => replica.publish(args => ({...pageRow(args, {total: 1, items: page.items, calculation: 2}), datasetId: FIRST, page})));
  expect(screen.queryByRole("region", {name: "Lineup"})).toBeNull();
  expect(document.body.textContent).not.toContain(label);
});

it.each([["default", "Zero"], ["default", "REST"], ["saved", "Zero"], ["saved", "REST"]])(
"starts a %s group's board over once when Zero withdraws its page and %s sends it back without one run group", async (group, sender) => {
  const {replica, reads, answer} = openFirstGroup(group === "saved");
  await waitFor(() => expect(reads).toHaveLength(1));
  await answer();
  await screen.findByRole("region", {name: "Lineup"});
  // A board that starts over while it loads never reaches its lineup, so its loading line counts too.
  const shown: string[] = [];
  /** Note each board put on the page, loading or drawn. */
  const note = (changes: MutationRecord[]) => {
    for (const node of changes.flatMap(({addedNodes}) => [...addedNodes])) {
      if (node.textContent === "Loading stored statistics…") shown.push("loading");
      else if (node instanceof Element && (node.matches("[aria-label=Lineup]") || node.querySelector("[aria-label=Lineup]"))) shown.push("drawn");
    }
  };
  const watcher = new MutationObserver(note);
  watcher.observe(document.body, {childList: true, subtree: true});
  onTestFinished(/** Stop watching. */ () => watcher.disconnect());
  act(() => replica.publish(() => undefined));
  expect(screen.queryByRole("region", {name: "Lineup"})).toBeNull();
  await waitFor(() => expect(reads).toHaveLength(2));
  if (sender === "REST") await answer({total: 1, items: groupPage.items.slice(0, 1)});
  act(() => replica.publish(args => firstRow(args, 2, 1, group === "saved" ? groupPage.group_id : null)));
  if (sender === "Zero") await answer({total: 1, items: groupPage.items.slice(0, 1)});
  await screen.findByRole("region", {name: "Lineup"});
  await act(async () => undefined);
  expect(shown).toEqual(["loading", "drawn"]);
});

it.each(["default", "saved"])("drops a %s group's board drawn while a withdrawn page was building, once the finished page lost a run group", async (group) => {
  const {replica, reads, answer} = openFirstGroup(group === "saved");
  await waitFor(() => expect(reads).toHaveLength(1));
  await answer();
  await screen.findByRole("region", {name: "Lineup"});
  act(() => replica.publish(() => undefined));
  await waitFor(() => expect(reads).toHaveLength(2));
  await answer({building: true, total: 0, items: []});
  await screen.findByRole("region", {name: "Lineup"});
  holdBoardReads();
  act(() => replica.publish(args => firstRow(args, 2, 1, group === "saved" ? groupPage.group_id : null)));
  expect(screen.queryByRole("region", {name: "Lineup"})).toBeNull();
});

/** Hold every later status and board read, so a board that shows was drawn from an earlier answer. */
function holdBoardReads() {
  vi.mocked(fetchAnalyzeBoardStatus).mockReturnValue(new Promise(() => undefined));
  vi.mocked(fetchAnalyzeBoard).mockReturnValue(new Promise(() => undefined));
}

it.each(["default", "saved"])("draws no earlier board when a lost attempt sends a %s group back to REST, where it opened", async (group) => {
  const {replica, reads, answer} = openFirstGroup(group === "saved");
  act(() => replica.publish(() => undefined));
  await waitFor(() => expect(reads).toHaveLength(1));
  await answer();
  await screen.findByRole("region", {name: "Lineup"});
  act(() => replica.publish(args => firstRow(args, 1, 2, group === "saved" ? groupPage.group_id : null)));
  await waitFor(() => expect(reads).toHaveLength(2));
  await answer();
  holdBoardReads();
  act(() => replica.publish(() => undefined));
  await waitFor(() => expect(reads).toHaveLength(3));
  const [first, ...others] = groupPage.items;
  await answer({items: [{...first, evidence: first.evidence.slice(1)}, ...others]});
  expect(await screen.findByText("Loading stored statistics…")).toBeInTheDocument();
  expect(screen.queryByRole("region", {name: "Lineup"})).toBeNull();
});

it.each(["default", "saved"])("draws no earlier board when a %s group's list lost an attempt under the same stamp", async (group) => {
  const {replica, reads, answer} = openFirstGroup(group === "saved");
  await waitFor(() => expect(reads).toHaveLength(1));
  await answer();
  await screen.findByRole("region", {name: "Lineup"});
  holdBoardReads();
  act(() => replica.publish(args => {
    const row = firstRow(args, 1, 2, group === "saved" ? groupPage.group_id : null);
    const [first, ...others] = row.page.items;
    return {...row, page: {...row.page, items: [{...first, evidence_count: first.evidence_count - 1}, ...others]}};
  }));
  expect(screen.queryByRole("region", {name: "Lineup"})).toBeNull();
  expect(screen.getByText("Loading stored statistics…")).toBeInTheDocument();
});

it.each(["custom", "dataset"] as const)("draws no board from before a lost run group when a %s benchmark's Analyze opens again", async (kind) => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", `/?view=analyze&leaderboard_group=${groupPage.group_id}`);
  const replica = pageReplica(args => ({...pageRow(args), datasetId: FIRST}));
  synced.zero = replica;
  const client = createQueryClient();
  const view = mount(kind, client);
  await screen.findByRole("region", {name: "Lineup"});
  holdBoardReads();
  const page = {...groupPage, total: 1, items: groupPage.items.slice(0, 1), incomplete: []};
  // The same stamp on a custom benchmark, so its reads differ from the earlier ones by the loss alone.
  act(() => replica.publish(args => ({...pageRow(args, {total: 1, items: page.items}), datasetId: FIRST, page})));
  view.unmount();
  mount(kind, client);
  await screen.findByLabelText("Leaderboard group");
  expect(screen.queryByRole("region", {name: "Lineup"})).toBeNull();
  expect(screen.getByText("Loading stored statistics…")).toBeInTheDocument();
});

it("draws no board from before a withdrawal when a dataset's Analyze is left and opened before the new list answers", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", `/?view=analyze&leaderboard_group=${groupPage.group_id}`);
  const client = createQueryClient();
  // A first visit over REST leaves its answers in the cache, under the keys the last visit reads again.
  synced.zero = pageReplica(() => undefined);
  const cold = mount("dataset", client);
  await screen.findByRole("region", {name: "Lineup"});
  cold.unmount();
  const replica = pageReplica(args => ({...pageRow(args), datasetId: FIRST}));
  synced.zero = replica;
  const view = mount("dataset", client);
  await screen.findByRole("region", {name: "Lineup"});
  holdBoardReads();
  const asked = vi.mocked(fetchAnalyzeBoardStatus).mock.calls.length;
  act(() => replica.publish(() => undefined));
  view.unmount();
  mount("dataset", client);
  // A board drawn from an earlier answer asks nothing.
  await waitFor(() => expect(vi.mocked(fetchAnalyzeBoardStatus).mock.calls.length).toBeGreaterThan(asked));
  expect(screen.queryByRole("region", {name: "Lineup"})).toBeNull();
  expect(screen.getByText("Loading stored statistics…")).toBeInTheDocument();
});

type Row = typeof groupPage.items[number];
/** Each row with the digest of its own evidence, which the server gives stored and REST rows alike. */
const digested = (rows: Row[]) => rows.map(row => ({...row, evidence_digest: createHash("sha256").update(JSON.stringify(row.evidence)).digest("hex")}));
/** The first row after a regrade scored one of its attempts again. */
const regradedRows = () => [{...groupPage.items[0], evidence: groupPage.items[0].evidence.map((item, i) => i ? item : {...item, score: 0.25})}, groupPage.items[1]];
const [XHIGH, LOW] = ["xhigh", "low"].map(effort => `gpt-6-luna · codex@0.162.1 · ${effort}`);

// Review finding (these mounted-page tests are too slow for Tests rule 9) shown invalid: each took under
// 0.25 s on 2026-12-23, and what they check is which rows and reports the page draws, not the hook's return.
/** Open *view*'s report in SE Analyze once the first complete page answered; `rebuild` then publishes a page of *rows* and holds its complete read. */
async function openReport(view: string, saved = false, computed_at: string | null = "2026-10-23T14:00:00+00:00", first: Record<string, unknown> = {}) {
  const opened = openFirstGroup(saved, groupsSummary.groups.slice(1));
  const {replica, reads} = opened;
  /** Answer the newest held page, with the calculation time a stored page has and one scored live lacks. */
  const answer = (change: Record<string, unknown>) => opened.answer({computed_at, ...change});
  await waitFor(() => expect(reads).toHaveLength(1));
  await answer({items: digested(groupPage.items), ...first});
  const user = userEvent.setup();
  await user.click(await screen.findByRole("tab", {name: "SE Analyze"}));
  await waitFor(() => expect(screen.getAllByRole("button", {name: "View analysis"})).toHaveLength(2));
  await user.click(screen.getAllByRole("button", {name: "View analysis"})[view === XHIGH ? 0 : 1]);
  const heading = await screen.findByRole("heading", {name: view});
  // With more rows than a page holds, a row names its jobs, for which the mocked history files no report.
  if (!first.total) await screen.findByRole("button", {name: "Use recommendations"});
  /** Publish the rebuilt page as Zero does: each row's count and digest, and none of its trials. */
  const rebuild = async (rows: Row[], calculation = 2, total = rows.length) => {
    act(() => replica.publish(args => {
      const row = firstRow(args, calculation, 2, saved ? groupPage.group_id : null);
      return {...row, page: {...row.page, total, items: digested(rows).map(({evidence, ...item}) => ({...item, evidence_count: evidence.length, evidence_part: "part"}))}};
    }));
    await waitFor(() => expect(reads).toHaveLength(calculation));
  };
  return {...opened, answer, heading, rebuild, user};
}
/** The rows SE Analyze lists. */
const modelRows = () => within(screen.getByRole("table", {name: "Model rows"})).getAllByRole("row").slice(1);

it.each([["default", false], ["saved", true]])("keeps SE Analyze's rows and its open report on screen while a regrade's new page loads, on a %s group", async (_name, saved) => {
  const {heading, rebuild, answer} = await openReport(LOW, saved);
  const launch = within(modelRows()[1]).getByText("Analyze control").getAttribute("data-target");
  await rebuild(regradedRows());
  expect(modelRows()).toHaveLength(2);
  expect(heading).toBeInTheDocument();
  expect(screen.getByRole("button", {name: "Use recommendations"})).toBeInTheDocument();
  expect(within(modelRows()[1]).getByText("Analyze control")).toHaveAttribute("data-target", launch);
  // The regraded row's trials are not here yet, so it offers nothing to open or launch.
  expect(within(modelRows()[0]).getByText("3 graded attempts · 10/10 tasks")).toBeInTheDocument();
  expect(within(modelRows()[0]).getByText("Loading…")).toBeInTheDocument();
  expect(within(modelRows()[0]).queryByText("Analyze control")).toBeNull();
  expect(screen.queryByText("Loading model rows…")).toBeNull();
  await answer({items: digested(regradedRows())});
  await waitFor(() => expect(screen.getAllByText("Analyze control")).toHaveLength(2));
  expect(heading).toBeInTheDocument();
});

it.each([["stored", undefined], ["scored live", null]])("takes a run group the reader lost off SE Analyze when its withdrawal arrives with the rebuild, after a page %s", async (_name, computed_at) => {
  const {heading, rebuild} = await openReport(LOW, false, computed_at);
  await rebuild(groupPage.items.slice(0, 1));
  expect(heading).not.toBeInTheDocument();
  expect(modelRows()).toHaveLength(1);
  expect(within(modelRows()[0]).getByText("xhigh")).toBeInTheDocument();
});

it("names an unchanged row's jobs, not its whole run, once the rebuilt group no longer fits on one page", async () => {
  const {rebuild} = await openReport(LOW);
  const target = () => JSON.parse(within(modelRows()[1]).getByText("Analyze control").getAttribute("data-target")!);
  expect(target().kind).toBe("run_group");
  await rebuild(regradedRows(), 2, 51);
  expect(target()).toEqual({kind: "jobs", jobIds: [...new Set(groupPage.items[1].evidence.map(item => item.job_id))], trialIds: groupPage.items[1].evidence.map(item => item.trial_id).sort()});
});

it("keeps naming an unchanged row's own jobs while a row of the same run is regraded", async () => {
  // One launch of two models: its run holds both rows, so neither is the whole run.
  const run = groupPage.items[1].evidence[0].group_id;
  /** *rows* as attempts of that one run. */
  const shared = (rows: Row[]) => rows.map(row => ({...row, evidence: row.evidence.map(item => ({...item, group_id: run}))}));
  const {rebuild} = await openReport(LOW, false, undefined, {total: 2, items: digested(shared(groupPage.items))});
  const target = () => JSON.parse(within(modelRows()[1]).getByText("Analyze control").getAttribute("data-target")!);
  const before = target();
  expect(before.kind).toBe("jobs");
  await rebuild(shared(regradedRows()));
  expect(within(modelRows()[0]).getByText("Loading…")).toBeInTheDocument();
  expect(target()).toEqual(before);
});

it("keeps naming a row's own jobs while a group that shrinks from 51 rows to 50 loads", async () => {
  // The first read listed two of 51 rows, so no row could claim a whole run; the 48 others may share this one's.
  const {rebuild} = await openReport(LOW, false, undefined, {total: 51});
  const target = () => JSON.parse(within(modelRows()[1]).getByText("Analyze control").getAttribute("data-target")!);
  const before = target();
  expect(before.kind).toBe("jobs");
  await rebuild([...groupPage.items, ...Array.from({length: 48}, (_, i) => ({...groupPage.items[0], configuration_id: `next-page-${i}`}))]);
  expect(modelRows()).toHaveLength(50);
  expect(target()).toEqual(before);
});

it("keeps the first page's report open while the next page of a group scored live loads", async () => {
  const {heading, reads, user} = await openReport(LOW, false, null, {total: 51});
  await user.click(screen.getByRole("button", {name: "Next"}));
  await waitFor(() => expect(reads).toHaveLength(2));
  expect(pageReads().at(-1)?.[0]).toContain("offset=50");
  expect(heading).toBeInTheDocument();
});

it("closes the report of a row that lost an attempt, and offers no launch on it until the full page answers", async () => {
  const {rebuild, answer} = await openReport(XHIGH);
  const [first, second] = groupPage.items;
  const rows = [{...first, evidence: first.evidence.slice(1)}, second];
  await rebuild(rows);
  expect(screen.queryByRole("button", {name: "Use recommendations"})).toBeNull();
  expect(screen.queryByText(/No completed SE Analyze report yet/)).toBeNull();
  expect(within(modelRows()[0]).getByText("2 graded attempts · 10/10 tasks")).toBeInTheDocument();
  expect(within(modelRows()[0]).queryByText("Analyze control")).toBeNull();
  await answer({items: digested(rows)});
  expect(await screen.findByRole("button", {name: "Use recommendations"})).toBeInTheDocument();
});

it("clears SE Analyze at once when Zero withdraws its page, and keeps it clear when REST refuses", async () => {
  const {heading, replica, reads} = await openReport(LOW);
  act(() => replica.publish(() => undefined));
  expect(heading).not.toBeInTheDocument();
  expect(modelRows()).toHaveLength(0);
  await waitFor(() => expect(reads).toHaveLength(2));
  await act(async () => reads[1].reject(new CustomBenchmarkRequestError("Forbidden", 403)));
  expect(await screen.findByText("Forbidden")).toBeInTheDocument();
  expect(modelRows()).toHaveLength(0);
});

it.each([["fails", 500], ["is refused", 403]])("shows the error, and never the earlier rows again, when the rebuilt page's read %s", async (_name, status) => {
  const {heading, rebuild, reads} = await openReport(LOW);
  await rebuild(regradedRows());
  await act(async () => reads[1].reject(new CustomBenchmarkRequestError("No page", status)));
  expect(await screen.findByText("No page")).toBeInTheDocument();
  expect(heading).not.toBeInTheDocument();
  expect(modelRows()).toHaveLength(0);
  await rebuild(regradedRows(), 3);
  expect(modelRows()).toHaveLength(0);
});

it("closes an unchanged row's report that was unshared or deleted, before the rebuilt page answers", async () => {
  const {heading, rebuild} = await openReport(LOW);
  vi.mocked(fetchAnalyses).mockResolvedValue([]);
  onTestFinished(() => { vi.mocked(fetchAnalyses).mockImplementation(async (target) => [{analysisId: "groupId" in target ? target.groupId : undefined, status: "ready", agent: "codex", producer: "run-analysis@0.4.0", createdAt: "2026-10-12T12:00:00Z"}] as never); });
  await rebuild(regradedRows());
  await waitFor(() => expect(screen.queryByRole("button", {name: "Use recommendations"})).toBeNull());
  expect(heading).toBeInTheDocument();
});

it.each(["group", "account", "page"])("keeps none of the earlier rows in SE Analyze after a change of %s", async (change) => {
  const {heading, replica, reads, user} = await openReport(LOW, false, undefined, change === "page" ? {total: 51} : {});
  if (change === "group") await user.selectOptions(screen.getByLabelText("Leaderboard group"), groupsSummary.groups[1].group_id);
  else if (change === "account") {
    const viewer = getSnapshot();
    onTestFinished(() => setIdentity(viewer));
    act(() => setIdentity({...viewer, userId: "dev-other"}));
  } else {
    act(() => replica.publish(args => { const row = firstRow(args); return {...row, page: {...row.page, total: 51, items: Array.from({length: 51}, (_, i) => ({...row.page.items[0], configuration_id: `run-group-${i}`}))}}; }));
    await user.click(screen.getByRole("button", {name: "Next"}));
  }
  await waitFor(() => expect(reads.length).toBeGreaterThan(1));
  if (change === "page") await waitFor(() => expect(pageReads().at(-1)?.[0]).toContain("offset=50"));
  expect(heading).not.toBeInTheDocument();
  expect(modelRows()).toHaveLength(0);
  expect(screen.getByText("Loading model rows…")).toBeInTheDocument();
});
