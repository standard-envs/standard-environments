import { describe, expect, it } from "vitest";

import type { TranscriptStep } from "@/contracts";

import { outlineTrajectory } from "./trajectory-turns";

/**
 * Grouping is tested as a function rather than through the renderer, which is
 * the point of extracting it: the five shapes below (multi-turn, single-turn,
 * a run ending on a tool, the raw floor, and a truncated tail) are the ones
 * the trial page actually receives, and none of them needs a DOM to pin.
 */

const step = (
  over: Partial<TranscriptStep> & Pick<TranscriptStep, "id" | "kind">,
): TranscriptStep => ({
  name: `${over.kind} step`,
  detail: "detail",
  durationMs: 0,
  ...over,
});

describe("outlineTrajectory", () => {
  it("opens a turn at each non-agent step and keeps its beats inside it", () => {
    const outline = outlineTrajectory([
      step({ id: "1", kind: "setup", name: "System context" }),
      step({ id: "2", kind: "setup", name: "User request" }),
      step({ id: "3", kind: "think", detail: "planning" }),
      step({ id: "4", kind: "tool", name: "bash" }),
      step({ id: "5", kind: "setup", name: "User request" }),
      step({ id: "6", kind: "final", detail: "done" }),
    ]);

    expect(outline.multiTurn).toBe(true);
    expect(outline.turns).toHaveLength(2);
    // Two setup steps with no agent work between them are one prelude, not
    // two turns: the system prompt and the request open the same turn.
    expect(outline.turns[0]?.prelude.map((s) => s.id)).toEqual(["1", "2"]);
    expect(outline.turns[0]?.blocks.map((b) => b.kind)).toEqual(["prose", "tools"]);
    expect(outline.turns[1]?.prelude.map((s) => s.id)).toEqual(["5"]);
    expect(outline.turns[1]?.index).toBe(2);
  });

  it("collapses a single-turn trajectory into one group with no chrome", () => {
    const outline = outlineTrajectory([
      step({ id: "1", kind: "setup" }),
      step({ id: "2", kind: "tool", name: "bash" }),
      step({ id: "3", kind: "final" }),
    ]);

    expect(outline.turns).toHaveLength(1);
    expect(outline.multiTurn).toBe(false);
  });

  it("merges a run of consecutive tool beats into one block", () => {
    const outline = outlineTrajectory([
      step({ id: "1", kind: "tool", name: "bash" }),
      step({ id: "2", kind: "tool", name: "bash" }),
      step({ id: "3", kind: "tool", name: "read" }),
      step({ id: "4", kind: "think", detail: "so far so good" }),
      step({ id: "5", kind: "tool", name: "write" }),
    ]);

    const blocks = outline.turns[0]?.blocks ?? [];
    expect(blocks.map((b) => b.kind)).toEqual(["tools", "prose", "tools"]);
    expect(blocks[0]?.kind === "tools" && blocks[0].steps).toHaveLength(3);
    expect(blocks[2]?.kind === "tools" && blocks[2].steps).toHaveLength(1);
  });

  it("groups agent work that precedes any setup step into an implicit turn", () => {
    const outline = outlineTrajectory([
      step({ id: "1", kind: "think" }),
      step({ id: "2", kind: "tool", name: "bash" }),
    ]);

    expect(outline.turns).toHaveLength(1);
    expect(outline.turns[0]?.prelude).toEqual([]);
    expect(outline.turns[0]?.id).toBe("turn:1");
  });

  it("keeps a run that ends on a tool call inside its turn", () => {
    const outline = outlineTrajectory([
      step({ id: "1", kind: "setup" }),
      step({ id: "2", kind: "think", detail: "the answer is 42" }),
      step({ id: "3", kind: "tool", name: "write_file" }),
    ]);

    expect(outline.turns).toHaveLength(1);
    expect(outline.turns[0]?.blocks.map((b) => b.kind)).toEqual(["prose", "tools"]);
  });

  it("passes raw-floor output through and produces no turns for it", () => {
    const outline = outlineTrajectory([
      step({ id: "1", kind: "output", detail: "chunk one\n" }),
      step({ id: "2", kind: "output", detail: "chunk two\n" }),
    ]);

    expect(outline.turns).toEqual([]);
    expect(outline.output.map((s) => s.detail)).toEqual(["chunk one\n", "chunk two\n"]);
    expect(outline.multiTurn).toBe(false);
  });

  it("keeps the truncated-tail notice as a turn beside the raw pane", () => {
    const outline = outlineTrajectory([
      step({ id: "tail", kind: "output", detail: "…tail bytes" }),
      step({ id: "notice:truncated", kind: "setup", name: "Trajectory truncated" }),
    ]);

    expect(outline.output).toHaveLength(1);
    expect(outline.turns).toHaveLength(1);
    expect(outline.turns[0]?.prelude[0]?.name).toBe("Trajectory truncated");
  });

  it("returns nothing for an empty timeline", () => {
    expect(outlineTrajectory([])).toEqual({
      turns: [],
      output: [],
      multiTurn: false,
    });
  });
});
