import { expect, it } from "vitest";
import stored from "@/components/analyze-board/fixtures/stored-board.json";
import parts from "@/components/analyze-board/fixtures/stored-board-parts.json";
import { assembleBoard, boardFromParts, BOARD_MARK, boardSchema, isMarked } from "./analyze-board";

/** *document* with its split sections' rows in one order, to compare contents. */
const sorted = (document: Record<string, unknown>) => ({ ...document,
  cells: [...(document.cells as unknown[])].map((r) => JSON.stringify(r)).sort(),
  task_field: [...(document.task_field as unknown[])].map((r) => JSON.stringify(r)).sort() });

it("reads a board whose row has no effort label, as the API writes for a row with no level", () => {
  const [first, ...rest] = stored.configurations;
  const board = { ...stored, configurations: [{ ...first, effort: null, effort_label: null }, ...rest] };
  expect(boardSchema.safeParse(board).success).toBe(true);
});

it("assembles the parts the API splits a board into back into that board", () => {
  // The parts fixture is pinned to `analyze_parts.split` by test_analyze_board.
  expect(sorted(assembleBoard(parts))).toEqual(sorted(stored));
});

it("expands a stored task correlation matrix into its pair rows in row-major order", () => {
  const board = assembleBoard([
    { part: '["board"]', content: { stats: { tiers: {} } } },
    { part: '["stats", "task_corr"]', content: { tasks: ["t1", "t2"], r: [1, 0.5, 0.5, null] } },
  ]);
  expect(board.stats).toEqual({ tiers: {}, task_corr: [
    { a: "t1", b: "t1", r: 1 }, { a: "t1", b: "t2", r: 0.5 }, { a: "t2", b: "t1", r: 0.5 }, { a: "t2", b: "t2", r: null }] });
});

it("keeps a split section with no rows as an empty list", () => {
  expect(assembleBoard([{ part: '["board"]', content: { cells: [], task_field: [] } }])).toEqual({ cells: [], task_field: [] });
});

it("leaves the stale mark out of the document", () => {
  const board = assembleBoard([{ part: '["board"]', content: { cells: [] } }, { part: BOARD_MARK, content: { why: "data" } }]);
  expect(board).toEqual({ cells: [] });
  expect(isMarked([{ part: BOARD_MARK }])).toBe(true);
});

it("reads a parts list holding only a mark as no board", () => {
  const status = { board_id: "b", judge_board_id: null, computed_at: "", scores_updating: false, scores_stale: false, regrades: { regraded: 0, graded: 0 }, replicated: true };
  expect(boardFromParts(status as never, [{ part: BOARD_MARK, digest: "1", content: { why: "data" } }], null)).toBeUndefined();
});

it("draws no parts while the status says the board is building: they may be another partition's", () => {
  const status = { board_id: "b", judge_board_id: null, computed_at: "", scores_updating: true, scores_stale: false, regrades: { regraded: 0, graded: 0 }, replicated: true, building: true };
  expect(boardFromParts(status as never, [{ part: '["board"]', digest: "1", content: { cells: [] } }], null)).toBeUndefined();
});
