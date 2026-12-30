import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { renderHook } from "@testing-library/react";
import { afterEach, expect, it, onTestFinished, vi } from "vitest";
import standardPage from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import type { BenchmarkLeaderboardPage } from "@/data/custom-benchmark-leaderboard";
import { GROUP_OWNERS } from "@/data/leaderboard-group-owners";
import { fetchModelGroupPage } from "@/data/leaderboard-model-groups";
import { invalidFilterText, startLeaderboardRead } from "@/data/leaderboard-filters";
import type { FacetFilters } from "./leaderboard-facets";
import { pageReadResult } from "./zero-leaderboard-page";
import { useLeaderboardStepFilters, useRememberLeaderboardSteps, useWorkflowScope } from "./workflow-scope-url";

/** Read the selected workflow scope using the same URL convention as a shared link. */
function readScope(params: Record<string, string>) {
  window.history.replaceState(null, "", `/?${new URLSearchParams(params)}`);
  return renderHook(useWorkflowScope).result.current;
}

afterEach(() => window.history.replaceState(null, "", "/"));

it.each([["\0", undefined], ["review\0draft", undefined], ["review 🏁", "review 🏁"]] as const)("sends only valid shared step text (%j)", (step, expected) => {
  expect(readScope({ step, min_score: "0.4" }).filters).toMatchObject({ step: expected, min_score: 0.4 });
});

it("rejects unpaired surrogate code units before filter text reaches a read", () => {
  expect(invalidFilterText("review\ud800")).toBe(true);
  expect(invalidFilterText("review\udfff")).toBe(true);
  expect(invalidFilterText("review 🏁")).toBe(false);
});

it("drops empty shared seat predicates while preserving valid predicates and the score bound", () => {
  const scope = readScope({ min_score: "0.4", seat_filter: JSON.stringify([{}, { role: [], labels: { ignored: [] } }, { role: ["builder"] }]) });
  expect(scope.filters?.seat_filters).toEqual([{ role: ["builder"] }]);
  expect(scope.filters?.min_score).toBe(0.4);
});

it.each([
  ["decoded bytes", JSON.stringify([{ role: ["界".repeat(1400)] }])],
  ["distinct predicates", JSON.stringify(Array.from({ length: 17 }, (_, index) => ({ role: [String(index)] })))],
  ["label lists", JSON.stringify([{ labels: Object.fromEntries(Array.from({ length: 65 }, (_, index) => [String(index), ["x"]])) }])],
  ["distinct choices", JSON.stringify([{ role: Array.from({ length: 129 }, (_, index) => String(index)) }])],
  ["text", JSON.stringify([{ role: ["invalid\0role"] }])],
])("ignores shared seat filters outside the API's %s contract", (_dimension, seat_filter) => {
  expect(readScope({ seat_filter, min_score: "0.4" }).filters).toMatchObject({ min_score: 0.4, seat_filters: undefined });
});

it.each([ ["role", "role"], ["label:rung", "label:rung"], ["score_bucket", "score_bucket"],
  ["score_band", "score_bucket"], ["label:", ""], ["unknown", ""] ])("reads the %s shared grouping as %s", (group_by, expected) => {
  expect(readScope({ group_by }).groupBy).toBe(expected);
});

/** One settled workflow summary as carried by a leaderboard page. */
function descriptor(steps: string[]) {
  return { workflows: { steps, modes: ["multi_step" as const], roles: [], label_keys: [], counts: { single: 1 } } };
}

/** Supply a TanStack page receipt with a fixed browser timestamp. */
function receipt(steps: string[], at: number) {
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity } } });
  const queryKey = ["page"];
  const withStart = startLeaderboardRead();
  client.setQueryData(queryKey, withStart(descriptor(steps)), { updatedAt: at });
  return new QueryObserver<ReturnType<typeof descriptor>>(client, { queryKey }).getCurrentResult();
}

it("marks the displayed stored descriptor but leaves REST and refused pages unmarked", () => {
  const rest = receipt(["review"], 300);
  const stored = descriptor(["verify"]);
  expect(pageReadResult(rest, stored, 0, 100)).toMatchObject({ fromZero: true, dataUpdatedAt: 100, data: stored });
  expect(pageReadResult(rest, undefined, 0, 100)).not.toHaveProperty("fromZero");
  expect(pageReadResult(rest, stored, 0, 100, true)).not.toHaveProperty("fromZero");
});

it.each([
  { rest: ["review"], zero: ["verify"], before: "review", after: undefined },
  { rest: [], zero: ["review"], before: undefined, after: "review" },
])("accepts a REST read started in the same millisecond after Zero display with stored steps $zero", ({ rest, zero, before, after }) => {
  const clock = vi.spyOn(Date, "now").mockReturnValue(400);
  onTestFinished(() => { clock.mockRestore(); });
  const requested = { step: "review", min_score: 0, max_score: 0.8, include_unscored: true, seat_filters: [{ role: ["builder"] }] };
  const first = receipt(rest, 300);
  const stale = receipt(rest, 399);
  const preDisplay = receipt(rest, 400);
  const { result, rerender } = renderHook((page: ReturnType<typeof receipt>) => {
    const [filters, remember] = useLeaderboardStepFilters(requested, "comparison");
    useRememberLeaderboardSteps(remember, page, false);
    return filters;
  }, { initialProps: first });

  expect(result.current).toEqual({ ...requested, step: before });
  rerender(pageReadResult(first, descriptor(zero), 0, 100));
  expect(result.current).toEqual({ ...requested, step: after });
  rerender(stale);
  expect(result.current?.step).toBe(after);
  rerender(preDisplay);
  expect(result.current?.step).toBe(after);
  const tiedCache = receipt(zero, 400);
  rerender(receipt(rest, 400));
  expect(result.current).toEqual({ ...requested, step: before });
  rerender(tiedCache);
  expect(result.current?.step).toBe(before);
  rerender(pageReadResult(first, descriptor(zero), 0, 100));
  expect(result.current?.step).toBe(before);
  rerender(pageReadResult(first, descriptor(zero), 0, 90));
  expect(result.current?.step).toBe(before);
  rerender(pageReadResult(first, descriptor(zero), 0, 101));
  expect(result.current?.step).toBe(after);
});

it.each([
  ["custom", "Standard"], ["dataset", "Standard"], ["custom", "Model groups"], ["dataset", "Model groups"],
] as const)("keeps the newer %s %s steps when an earlier request finishes last", { timeout: 2000 }, async (owner, view) => {
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity, retry: false } } });
  const delayed = Promise.withResolvers<Response>();
  /** Serve an empty filtered page with the observed steps from before the cut. */
  const answer = (steps: string[]) => Response.json({ ...standardPage, items: [], incomplete: [], total: 0, ...descriptor(steps) });
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(answer([])).mockReturnValueOnce(delayed.promise).mockResolvedValueOnce(answer(["review"])));
  onTestFinished(() => { vi.unstubAllGlobals(); client.clear(); });
  /** Read distinct filters through the production page reader and query cache. */
  const read = async (min_score: number) => {
    const queryKey = ["page", min_score];
    await client.fetchQuery({
      queryKey,
      queryFn: /** Use the selected owner's Standard or Model groups page. */ () => view === "Standard"
        ? GROUP_OWNERS[owner].page("board", { revision: null, offset: 0, groupId: "group", filters: { min_score } })
        : fetchModelGroupPage(owner, "board", "custom", 0, [], undefined, 50, { min_score }),
    });
    return client.getQueryData<BenchmarkLeaderboardPage>(queryKey);
  };
  const { result, rerender } = renderHook((data: Awaited<ReturnType<typeof read>>) => {
    const [filters, remember] = useLeaderboardStepFilters({ step: "review" }, "comparison");
    useRememberLeaderboardSteps(remember, { data, dataUpdatedAt: 400, isPlaceholderData: false }, false);
    return filters?.step;
  }, { initialProps: await read(0.1) });
  expect(result.current).toBeUndefined();
  const slow = read(0.2);
  const latest = await read(0.3);
  delayed.resolve(answer([]));
  const older = await slow;
  rerender(latest);
  expect(result.current).toBe("review");
  rerender(older);
  expect(result.current).toBe("review");
});

it("ignores Building, placeholder and missing descriptors and forgets a refused step list", () => {
  const requested = { step: "review" };
  const empty = receipt([], 300);
  const next = receipt(["review"], 500);
  const { result, rerender } = renderHook<FacetFilters | undefined, Parameters<typeof useRememberLeaderboardSteps>[1]>((read) => {
    const [filters, remember] = useLeaderboardStepFilters(requested, "comparison");
    useRememberLeaderboardSteps(remember, read, !read.data);
    return filters;
  }, { initialProps: empty });
  expect(result.current).toBeUndefined();
  rerender({ ...next, data: { ...next.data, building: true } });
  expect(result.current).toBeUndefined();
  rerender({ ...next, isPlaceholderData: true });
  expect(result.current).toBeUndefined();
  rerender({ ...next, data: {} });
  expect(result.current).toBeUndefined();
  rerender(pageReadResult(next, descriptor(["review"]), 0, 100, true));
  expect(result.current).toEqual(requested);
  rerender(empty);
  expect(result.current).toBeUndefined();
  rerender(next);
  expect(result.current).toEqual(requested);
});
