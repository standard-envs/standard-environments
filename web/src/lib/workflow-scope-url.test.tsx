import { renderHook } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { invalidFilterText } from "@/data/leaderboard-filters";
import { useWorkflowScope } from "./workflow-scope-url";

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
