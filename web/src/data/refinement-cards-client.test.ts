import { afterEach, expect, it, vi } from "vitest";

import { fetchRefinementCards } from "./refinement-cards-client";
import { documentOf, saved, workflowId } from "./refinement-cards.test-support";

/** Give the real client the app's JSON envelope. */
function answer(...documents: unknown[]) {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json(documents)));
  return fetchRefinementCards();
}

afterEach(() => vi.unstubAllGlobals());

it("keeps text and statuses local to separate documents with overlapping round IDs", async () => {
  const first = documentOf(saved(1));
  const second = documentOf(saved(1, true));
  second.cards[0] = { ...second.cards[0], workflow: workflowId(2), latest: "run-1-2" };
  second.rounds = second.rounds.map((round) => ({ ...round, workflow: workflowId(2) }));
  second.card_texts = [{ round: "run-1-2", title: "Second owner", goal: "Second goal" }];

  const result = await answer(first, second);

  expect(result.map((card) => [card.workflowId, card.title, card.goal, card.selected.id, card.selected.status])).toEqual([
    [workflowId(1), "Saved card 1", "Goal 1", "run-1-1", "plan_ready"],
    [workflowId(2), "Second owner", "Second goal", "run-1-2", "plan_failed"],
  ]);
  expect(result[1].rounds.map((round) => round.id)).toEqual(["run-1-1", "run-1-2"]);
});

it("keeps wire ties stable and treats tree-only cards as distinct entries", async () => {
  const left = documentOf(saved(3), saved(1));
  const right = documentOf(saved(4), saved(2));
  right.cards[1] = {
    ...right.cards[1], workflow: left.cards[0].workflow, tree: "work-3",
    work_run: null, created_at: left.cards[0].created_at,
  };
  right.rounds[1].workflow = left.cards[0].workflow;
  left.cards[1] = { ...left.cards[1], created_at: null };
  right.card_texts = [right.card_texts[0]];

  const result = await answer(left, right);

  expect(result.map((card) => card.selected.id)).toEqual(["run-4-1", "run-3-1", "run-2-1", "run-1-1"]);
  expect(result[1].workRun).toBe(result[2].tree);
  expect(result[2]).toMatchObject({ workRun: null, title: undefined, goal: undefined });
});

it("matches the service's wire ordering across offsets and sub-millisecond times", async () => {
  const batch = documentOf(saved(1), saved(2), saved(3), saved(4));
  batch.cards[0].created_at = "2026-12-04T11:00:00.000001+00:00";
  batch.cards[1].created_at = "2026-12-04T11:00:00.000002+00:00";
  batch.cards[2].created_at = null;
  batch.cards[3].created_at = "2026-12-04T12:00:00.000001+02:00";
  const result = await answer(batch);
  expect(result.map((card) => card.workRun)).toEqual(["work-4", "work-2", "work-1", "work-3"]);
});

const wrongWorkflow = documentOf(saved(1));
wrongWorkflow.rounds[0].workflow = workflowId(2);
const invalidAddress = documentOf(saved(1));
invalidAddress.rounds[0].id = "../other";
invalidAddress.cards[0].latest = "../other";
invalidAddress.cards[0].rounds = ["../other"];

it.each([
  ["another workflow's round", wrongWorkflow],
  ["an invalid selected plan", invalidAddress],
  ["a missing selected plan", { ...documentOf(saved(1)), cards: [{ ...saved(1).card, latest: "other" }] }],
  ["two text rows for one round", { ...documentOf(saved(1)), card_texts: [saved(1).text, saved(1).text] }],
  ["a malformed document", { ...documentOf(saved(1)), cards: null }],
])("rejects the entire read for %s", async (_case, malformed) => {
  await expect(answer(documentOf(saved(2)), malformed)).rejects.toThrow();
});
