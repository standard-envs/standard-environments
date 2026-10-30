import { expect, it } from "vitest";
import type { QaProposal, QaTurn } from "@/data/task-qa-client";
import { timeline } from "./timeline";

/** A saved turn as `GET /sessions/{id}` returns it, with its server timestamp. */
function turn(id: string, created_at?: string): QaTurn {
  return { turn_id: id, message: id, answer: "", status: "completed", context_revision: 1,
    usage: {}, evidence: [], feedback: null, ...(created_at ? { created_at } : {}) };
}

/** A legacy prompt proposal tied to the turn that prepared it. */
function proposal(id: string, turn_id: string | null): QaProposal {
  return { proposal_id: id, turn_id, rationale: "", status: "proposed", changes: [], result: {} };
}

/** Item labels in render order. */
function order(items: ReturnType<typeof timeline>) {
  return items.map((item) => item.kind === "turn" ? item.turn.turn_id : item.kind === "revision" ? `rev:${item.id}` : `prop:${item.proposal.proposal_id}`);
}

const turns = [turn("t1", "2026-10-30T14:00:00.123456Z"), turn("t2", "2026-10-30T14:05:00Z")];

it("places each revision after the last turn saved at or before it, oldest first", () => {
  expect(order(timeline(turns, [
    { refinement_id: "late", created_at: "2026-10-30T14:06:00+00:00" },
    { refinement_id: "between", created_at: "2026-10-30T14:02:00+00:00" },
  ], []))).toEqual(["t1", "rev:between", "t2", "rev:late"]);
});

it("puts a revision prepared before any turn at the top", () => {
  expect(order(timeline(turns, [{ refinement_id: "first", created_at: "2026-10-30T13:00:00+00:00" }], [])))
    .toEqual(["rev:first", "t1", "t2"]);
});

it("treats a revision without a timestamp as the newest item", () => {
  expect(order(timeline(turns, [{ refinement_id: "fresh" }], []))).toEqual(["t1", "t2", "rev:fresh"]);
});

it("never orders a revision after a turn that is still being sent", () => {
  expect(order(timeline([...turns, turn("sending")], [{ refinement_id: "saved", created_at: "2026-10-30T14:06:00+00:00" }], [])))
    .toEqual(["t1", "t2", "rev:saved", "sending"]);
});

it("shows prompt proposals under their turn, and unanchored ones last", () => {
  expect(order(timeline(turns, [], [proposal("p1", "t1"), proposal("orphan", null)])))
    .toEqual(["t1", "prop:p1", "t2", "prop:orphan"]);
});
