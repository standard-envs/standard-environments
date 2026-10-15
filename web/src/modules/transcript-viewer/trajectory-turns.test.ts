import { describe, expect, it } from "vitest";

import type { TranscriptStep } from "@/contracts";

import { groupRows, outlineTrajectory, segmentTimeline } from "./trajectory-turns";

/**
 * Grouping is tested as a function rather than through the renderer, which is
 * the point of extracting it: the shapes below (multi-turn, single-turn, a run
 * ending on a tool, raw output in sequence, and a truncated tail) are the ones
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

describe("groupRows", () => {
  it("groups a long run of raw chunks in linear time (Codex, PR 420 r6)", () => {
    const n = 50_000;
    const rows = Array.from({ length: n }, (_, i) =>
      step({ id: `o${i}`, kind: "output", detail: `chunk ${i}` }),
    );
    const started = performance.now();

    const groups = groupRows(rows);

    expect(performance.now() - started).toBeLessThan(1500); // quadratic copying took seconds
    expect(groups).toHaveLength(1);
    expect(groups[0]?.kind === "output" ? groups[0].steps.length : 0).toBe(n);
  });
});

describe("outlineTrajectory", () => {
  it("opens a turn at each non-agent step and keeps its rows inside it", () => {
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
    expect(outline.turns[0]?.rows.map((s) => s.id)).toEqual(["3", "4"]);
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

  it("never folds consecutive tool calls together: each is its own row", () => {
    const outline = outlineTrajectory([
      step({ id: "1", kind: "tool", name: "bash" }),
      step({ id: "2", kind: "tool", name: "bash" }),
      step({ id: "3", kind: "tool", name: "read" }),
      step({ id: "4", kind: "think", detail: "so far so good" }),
      step({ id: "5", kind: "tool", name: "write" }),
    ]);

    const turn = outline.turns[0];
    expect(turn?.rows.map((r) => r.id)).toEqual(["1", "2", "3", "4", "5"]);
    expect(turn?.toolCalls).toBe(4);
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
    expect(outline.turns[0]?.rows.map((r) => r.kind)).toEqual(["think", "tool"]);
  });

  it("keeps raw-floor output in sequence with everything else", () => {
    const outline = outlineTrajectory([
      step({ id: "1", kind: "output", detail: "chunk one\n" }),
      step({ id: "2", kind: "output", detail: "chunk two\n" }),
    ]);

    expect(outline.turns).toHaveLength(1);
    expect(outline.turns[0]?.rows.map((s) => s.detail)).toEqual([
      "chunk one\n",
      "chunk two\n",
    ]);
    expect(outline.multiTurn).toBe(false);
  });

  it("keeps the truncated-tail notice as a turn after the raw tail", () => {
    const outline = outlineTrajectory([
      step({ id: "tail", kind: "output", detail: "…tail bytes" }),
      step({ id: "notice:truncated", kind: "setup", name: "Trajectory truncated" }),
    ]);

    expect(outline.turns).toHaveLength(2);
    expect(outline.turns[1]?.prelude[0]?.name).toBe("Trajectory truncated");
  });

  it("returns nothing for an empty timeline", () => {
    expect(outlineTrajectory([])).toEqual({ turns: [], multiTurn: false });
  });
});

describe("segmentTimeline", () => {
  /** Every row id a segmentation shows, in order, preludes included. */
  const shown = (segments: ReturnType<typeof segmentTimeline>) =>
    segments.flatMap((segment) =>
      segment.parts.flatMap((part) => [
        ...part.prelude.map((s) => s.id),
        ...part.groups.flatMap((g) => (g.kind === "output" ? g.steps.map((s) => s.id) : [g.step.id])),
      ]),
    );

  it("splits a long turn into continued parts and keeps every row in order", () => {
    const steps = [
      step({ id: "u", kind: "setup" }),
      ...Array.from({ length: 9 }, (_, i) => step({ id: `t${i}`, kind: "tool" })),
    ];
    const segments = segmentTimeline(outlineTrajectory(steps).turns, 4);
    expect(shown(segments)).toEqual(steps.map((s) => s.id));
    expect(segments.map((s) => s.rowCount)).toEqual([4, 4, 2]);
    expect(segments.map((s) => s.parts.map((p) => p.continued))).toEqual([[false], [true], [true]]);
    expect(segments[0]!.parts[0]!.prelude.map((s) => s.id)).toEqual(["u"]);
    expect(segments[1]!.parts[0]!.prelude).toEqual([]);
  });

  it("splits a long raw-output run across segments by its steps", () => {
    const steps = Array.from({ length: 10 }, (_, i) => step({ id: `o${i}`, kind: "output", detail: `line ${i}\n` }));
    const segments = segmentTimeline(outlineTrajectory(steps).turns, 4);
    expect(shown(segments)).toEqual(steps.map((s) => s.id));
    expect(segments.map((s) => s.rowCount)).toEqual([4, 4, 2]);
    expect(segments.every((s) => s.parts.every((p) => p.groups.every((g) => g.kind === "output")))).toBe(true);
  });

  it("splits a raw-output run only after a chunk that ends its line", () => {
    const steps = Array.from({ length: 10 }, (_, i) =>
      step({ id: `o${i}`, kind: "output", detail: i === 5 ? "end of line\n" : "mid-wo" }),
    );
    const segments = segmentTimeline(outlineTrajectory(steps).turns, 4);
    expect(shown(segments)).toEqual(steps.map((s) => s.id));
    const slices = segments.flatMap((s) => s.parts.flatMap((p) => p.groups));
    expect(slices.map((g) => (g.kind === "output" ? g.steps.length : 0))).toEqual([6, 4]);
    expect(slices.map((g) => g.kind === "output" && [g.joinedBefore, g.joinedAfter])).toEqual([
      [false, true],
      [true, false],
    ]);
  });

  it("still splits a run that never ends a line, a budget past where it would", () => {
    const steps = Array.from({ length: 1_000 }, (_, i) => step({ id: `o${i}`, kind: "output", detail: "#" }));
    const segments = segmentTimeline(outlineTrajectory(steps).turns, 4);
    expect(shown(segments)).toEqual(steps.map((s) => s.id));
    expect(Math.max(...segments.map((s) => s.rowCount))).toBeLessThanOrEqual(8);
  });

  it("sizes an output segment's placeholder by its lines, not its chunks", () => {
    const steps = Array.from({ length: 1_000 }, (_, i) =>
      step({ id: `o${i}`, kind: "output", detail: i % 100 === 99 ? "x\n" : "x" }),
    );
    const segments = segmentTimeline(outlineTrajectory(steps).turns, 200);
    // Two 100-character lines per segment, each wrapping to two at the 74ch column.
    expect(segments.map((s) => s.lineCount)).toEqual([4, 4, 4, 4, 4]);
  });

  it("falls back to the last line end before the budget when none follows it", () => {
    const steps = Array.from({ length: 20 }, (_, i) =>
      step({ id: `o${i}`, kind: "output", detail: i === 2 ? "end\n" : "mid" }),
    );
    const segments = segmentTimeline(outlineTrajectory(steps).turns, 4);
    expect(shown(segments)).toEqual(steps.map((s) => s.id));
    const slices = segments.flatMap((s) => s.parts.flatMap((p) => p.groups));
    expect(slices[0]!.kind === "output" && slices[0]!.steps.length).toBe(3);
  });

  it("sizes setup rows by their detail line and context toggle", () => {
    const setups = Array.from({ length: 10 }, (_, i) =>
      step({ id: `s${i}`, kind: "setup", name: "environment ready", detail: "apps/erpnext:14.2", payload: "{}" }),
    );
    const [segment] = segmentTimeline(outlineTrajectory(setups).turns, 200);
    expect(segment!.lineCount).toBe(30);
  });

  it("sizes rows opened by expandPayloads by the boxes they show", () => {
    const tool = step({ id: "t", kind: "tool", name: "read", detail: "/a", input: "{}", result: "x\n".repeat(100) });
    const turns = outlineTrajectory([tool]).turns;
    expect(segmentTimeline(turns, 200)[0]!.lineCount).toBe(1);
    // Header, a one-line input box, the result label and its 15-row box.
    expect(segmentTimeline(turns, 200, true)[0]!.lineCount).toBe(18);
  });

  it("sizes raw output by its wrapped lines, not only its newlines", () => {
    const minified = "x".repeat(74 * 1_000);
    const [segment] = segmentTimeline(
      outlineTrajectory([
        step({ id: "a", kind: "output", detail: minified }),
        step({ id: "b", kind: "output", detail: "short\n" }),
      ]).turns,
      200,
    );
    expect(segment!.lineCount).toBeGreaterThanOrEqual(1_000);
  });

  it("sizes long prose by the scrolling box it renders in", () => {
    const long = "word ".repeat(40_000) + "\n".repeat(5_000);
    const [segment] = segmentTimeline(
      outlineTrajectory([step({ id: "a", kind: "think", detail: long })]).turns,
      200,
    );
    expect(segment!.lineCount).toBeLessThan(30);
  });

  it("sizes a message row's placeholder by the prose it shows", () => {
    const prose = Array.from({ length: 10 }, (_, i) => `paragraph ${i}`).join("\n\n");
    const steps = [
      step({ id: "a", kind: "think", detail: prose }),
      step({ id: "t", kind: "tool", detail: prose }),
    ];
    const [segment] = segmentTimeline(outlineTrajectory(steps).turns, 200);
    // The message shows its 19 lines under a header; the tool row stays one line.
    expect(segment!.lineCount).toBeGreaterThanOrEqual(1 + 19 + 1);
    expect(segment!.lineCount).toBeLessThan(40);
  });

  it("counts every newline inside an output chunk for its placeholder", () => {
    const steps = [
      step({ id: "o0", kind: "output", detail: "a\nb\nc\n" }),
      step({ id: "o1", kind: "output", detail: "d\ne" }),
    ];
    const [segment] = segmentTimeline(outlineTrajectory(steps).turns, 200);
    expect(segment!.lineCount).toBe(5);
  });

  it("splits a long setup prelude across segments too", () => {
    const steps = [
      ...Array.from({ length: 10 }, (_, i) => step({ id: `u${i}`, kind: "setup" })),
      step({ id: "t", kind: "tool" }),
    ];
    const segments = segmentTimeline(outlineTrajectory(steps).turns, 4);
    expect(shown(segments)).toEqual(steps.map((s) => s.id));
    expect(segments.map((s) => s.rowCount)).toEqual([4, 4, 3]);
  });

  it("packs whole small turns into one segment", () => {
    const steps = ["a", "b", "c"].flatMap((name) => [
      step({ id: `${name}-u`, kind: "setup" }),
      step({ id: `${name}-t`, kind: "tool" }),
    ]);
    const segments = segmentTimeline(outlineTrajectory(steps).turns, 4);
    expect(shown(segments)).toEqual(steps.map((s) => s.id));
    expect(segments.map((s) => s.parts.length)).toEqual([2, 1]);
    expect(segments.flatMap((s) => s.parts.map((p) => p.continued))).toEqual([false, false, false]);
  });
});
