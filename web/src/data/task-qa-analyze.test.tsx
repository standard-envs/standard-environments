import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import * as leaderboard from "./custom-benchmark-leaderboard";
import { deferQaAnalyzeSelection, rememberQaAnalyzeSelection, useQaAnalyzeSelection } from "./task-qa-analyze";
import * as qa from "./task-qa-client";
import { GROUPING_ROWS } from "@/lib/leaderboard-grouping";

const SELECTION = { grouping: "standard" as const, group_id: "second", partition_id: "partition", revision: "r", candidate_ids: ["row:a"], analysis_ids: [] };
const RESOLVE = "Open Analyze to resolve the selected rows for the active leaderboard group.";

/** The saved groups in order, the first with nothing ranked. */
function serve(...groups: string[]) {
  vi.spyOn(leaderboard, "fetchLeaderboardGroupsSummary").mockResolvedValue({ archived: false, groups: groups.map((group_id) => ({ group_id })) } as never);
  vi.spyOn(leaderboard, "fetchBenchmarkLeaderboard").mockResolvedValue({ partition_id: "partition" } as never);
}

/** Open Task QA's reader of the handoff Analyze saved. */
function open() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return renderHook(() => useQaAnalyzeSelection("viewer", "benchmark"), {
    wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  }).result;
}

beforeEach(() => { vi.spyOn(qa, "qaRequest").mockResolvedValue({ group_ids: ["run"] } as never); });
afterEach(() => { cleanup(); vi.restoreAllMocks(); localStorage.clear(); });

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
