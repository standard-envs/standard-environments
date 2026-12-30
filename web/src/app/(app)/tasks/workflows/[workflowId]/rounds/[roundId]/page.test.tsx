import { expect, it, vi } from "vitest";

import { evalFormHref, workflowRoundHref } from "../../../workflow-addresses";
import PlanPage from "./page";

vi.mock("./plan-page", () => ({ PlanPageView: () => null }));

const WF = "f0000000-0000-4000-8000-000000000001";
const ROUND = "shop-web-1";

it.each([
  [{ from: "refinements" }, true],
  [{}, false],
  [{ from: "other" }, false],
  [{ from: "Refinements" }, false],
  [{ from: "refinements " }, false],
  [{ from: "https://evil.example" }, false],
  [{ from: ["refinements", "other"] }, false],
  [{ from: ["refinements"] }, false],
])("maps searchParams=%j to fromRefinements=%s", async (search, expected) => {
  const page = await PlanPage({
    params: Promise.resolve({ workflowId: WF, roundId: ROUND }),
    searchParams: Promise.resolve(search),
  });
  expect(page.props).toMatchObject({ workflowId: WF, roundId: ROUND, fromRefinements: expected });
});

it("adds the fixed source marker only when requested and keeps evalFormHref plain", () => {
  expect(workflowRoundHref(WF, ROUND)).toBe(`/tasks/workflows/${WF}/rounds/${ROUND}`);
  expect(workflowRoundHref(WF, ROUND, "refinements")).toBe(`/tasks/workflows/${WF}/rounds/${ROUND}?from=refinements`);
  expect(workflowRoundHref(WF, ROUND, "https://evil.example" as never)).toBe(`/tasks/workflows/${WF}/rounds/${ROUND}`);
  expect(evalFormHref(WF, ROUND)).toBe(`/tasks/workflows/${WF}/rounds/${ROUND}/eval`);
  expect(evalFormHref(WF, ROUND, "eval-map-1")).toBe(`/tasks/workflows/${WF}/rounds/${ROUND}/eval?map=eval-map-1`);
});
