import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import * as leaderboard from "./custom-benchmark-leaderboard";
import { deferQaAnalyzeSelection, rememberQaAnalyzeSelection, trialsForRows, useQaAnalyzeSelection } from "./task-qa-analyze";
import * as qa from "./task-qa-client";
import groupPage from "./__fixtures__/code-review-leaderboard-group-page.json";
import { GROUPING_ROWS } from "@/lib/leaderboard-grouping";
import { createQueryClient } from "@/lib/query-client";

const SELECTION = { grouping: "standard" as const, group_id: "second", partition_id: "partition", revision: "r", candidate_ids: ["row:a"], analysis_ids: [] };
const RESOLVE = "Open Analyze to resolve the selected rows for the active leaderboard group.";

/** The saved groups in order, the first with nothing ranked. */
function serve(...groups: string[]) {
  vi.spyOn(leaderboard, "fetchLeaderboardGroupsSummary").mockResolvedValue({ archived: false, groups: groups.map((group_id) => ({ group_id })) } as never);
  vi.spyOn(leaderboard, "fetchBenchmarkLeaderboard").mockResolvedValue({ partition_id: "partition" } as never);
}

/** Open Task QA's reader of the handoff Analyze saved. */
function open(client = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  return renderHook(() => useQaAnalyzeSelection("viewer", "benchmark"), {
    wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  }).result;
}

beforeEach(() => { vi.spyOn(qa, "qaRequest").mockResolvedValue({ group_ids: ["run"] } as never); });
afterEach(() => { cleanup(); vi.restoreAllMocks(); localStorage.clear(); });

it("requires every picked Standard row and includes unfinished attempts in the trial set", () => {
  const page = leaderboard.pageSchema.parse(groupPage);
  const rows = [page.items[0], page.incomplete[0]];
  const ids = rows.map(row => GROUPING_ROWS.standard.rowId(row.configuration_id));
  expect(trialsForRows([rows[0]], ids)).toBeUndefined();
  expect(trialsForRows([rows[0], {...rows[1], evidence_count: 3}], ids)).toBeUndefined();
  expect(trialsForRows(rows, ids)).toEqual([...groupPage.items[0].evidence, ...groupPage.incomplete[0].evidence].map(item => item.trial_id));
});

it("accepts the rows of a group Analyze opened itself, sending the server no browser-only field", async () => {
  serve("first", "second");
  await rememberQaAnalyzeSelection("viewer", "benchmark", { ...SELECTION, opened: true }, ["trial"], "standard");
  const handoff = open();
  await waitFor(() => expect(handoff.current.data).toBeDefined());
  expect(handoff.current.error).toBeNull();
  const [path, method, body] = vi.mocked(qa.qaRequest).mock.calls[0];
  expect([path, method]).toEqual(["/benchmarks/benchmark/analyze-context", "POST"]);
  expect(body).toEqual({ ...SELECTION, evidence_digest: expect.any(String) });
});

it.each([
  ["was chosen by the viewer, whose choice has since been cleared", false, ["first", "second"]],
  ["Analyze opened but that is no longer saved", true, ["first", "third"]],
] as const)("refuses the rows of a group that %s", async (_case, opened, groups) => {
  serve(...groups);
  await rememberQaAnalyzeSelection("viewer", "benchmark", { ...SELECTION, opened }, ["trial"], "standard");
  const handoff = open();
  await waitFor(() => expect(handoff.current.error?.message).toBe(RESOLVE));
  expect(qa.qaRequest).not.toHaveBeenCalled();
});

it("accepts the rows of a chosen group after the choice is cleared when it is the first saved one", async () => {
  serve("second", "first");
  await rememberQaAnalyzeSelection("viewer", "benchmark", SELECTION, ["trial"], "standard");
  const handoff = open();
  await waitFor(() => expect(handoff.current.data).toBeDefined());
  expect(handoff.current.error).toBeNull();
});

it("refuses an opened group's rows once the viewer chose another group", async () => {
  serve("first", "second");
  await rememberQaAnalyzeSelection("viewer", "benchmark", { ...SELECTION, opened: true }, ["trial"], "standard");
  localStorage.setItem("ge.leaderboard-group:viewer:benchmark", JSON.stringify(["first", "partition"]));
  const handoff = open();
  await waitFor(() => expect(handoff.current.error?.message).toBe(RESOLVE));
  expect(qa.qaRequest).not.toHaveBeenCalled();
});

it("keeps the mark of an opened group when it confirms rows Metrics left pending", async () => {
  serve("first", "second");
  const evidence = [{ trial_id: "trial" }];
  vi.mocked(leaderboard.fetchBenchmarkLeaderboard).mockResolvedValue({ group_id: "second", partition_id: "partition", revision: "r", offset: 0,
    items: [{ configuration_id: "a", evidence, evidence_count: 1 }], incomplete: [] } as never);
  deferQaAnalyzeSelection("viewer", "benchmark", { ...SELECTION, candidate_ids: [GROUPING_ROWS.standard.rowId("a")], opened: true }, "standard");
  const handoff = open();
  await waitFor(() => expect(handoff.current.data).toBeDefined());
  expect(handoff.current.error).toBeNull();
  expect(vi.mocked(qa.qaRequest).mock.calls[0][2]).not.toHaveProperty("opened");
});

/** The app's own client and retry rule, without the pause before a retry. */
function appClient() {
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retryDelay: 0 } });
  return client;
}

const GROUP_IDS = ["aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"];

/** Leave both saved model groups pending and serve them one to a page; *stamp* dates each read's calculation. */
function deferModelGroups(stamp: (read: number) => string) {
  const offsets: number[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (url) => {
    const offset = Number(new URL(String(url), "http://localhost").searchParams.get("offset"));
    offsets.push(offset);
    const rows = groupPage.items.map((row, i) => ({ ...row, model_group_id: GROUP_IDS[i], model_group_name: `Group ${i}` }));
    return Response.json({ ...groupPage, group_id: null, partition_id: null, partitions: [], incomplete: [], limit: 1, offset, computed_at: stamp(offsets.length), items: rows.slice(offset, offset + 1) });
  });
  deferQaAnalyzeSelection("viewer", "benchmark", { grouping: "models", group_id: null, partition_id: null, revision: groupPage.revision,
    candidate_ids: GROUP_IDS.map(GROUPING_ROWS.models.rowId), analysis_ids: [] }, "models");
  return offsets;
}

it("takes every model group on the one retry when a rebuild replaces the page between two reads", async () => {
  const offsets = deferModelGroups((read) => read === 1 ? "2026-12-23T18:00:00Z" : "2026-12-23T18:05:00Z");
  const handoff = open(appClient());
  await waitFor(() => expect(handoff.current.data).toBeDefined());
  expect(handoff.current.error).toBeNull();
  expect(offsets).toEqual([0, 1, 0, 1]);
});

it("says the model groups changed, and stops reading, when rebuilds keep replacing the page", async () => {
  const offsets = deferModelGroups((read) => new Date(Date.UTC(2026, 11, 23, 18, read)).toISOString());
  const handoff = open(appClient());
  await waitFor(() => expect(handoff.current.error?.message).toBe("The model groups changed while they were loading. Try again."));
  expect(offsets).toEqual([0, 1, 0, 1]);
  expect(qa.qaRequest).not.toHaveBeenCalled();
});

it("shows a failed Standard read at once, without a retry", async () => {
  serve("first", "second");
  vi.mocked(leaderboard.fetchBenchmarkLeaderboard).mockRejectedValue(new Error("Statistics unavailable"));
  deferQaAnalyzeSelection("viewer", "benchmark", { ...SELECTION, opened: true }, "standard");
  const handoff = open(appClient());
  await waitFor(() => expect(handoff.current.error?.message).toBe("Statistics unavailable"));
  expect(leaderboard.fetchBenchmarkLeaderboard).toHaveBeenCalledTimes(1);
});
