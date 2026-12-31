import { afterEach, expect, it, vi } from "vitest";
import stored from "@/components/analyze-board/fixtures/stored-board.json";
import parts from "@/components/analyze-board/fixtures/stored-board-parts.json";
import openingParts from "@/components/analyze-board/fixtures/first-view-parts.json";
import { assembleBoard, boardFromParts, BOARD_MARK, boardSchema, fetchAnalyzeBoard, fetchAnalyzeBoardStatus, fetchBoardNewTrials, isMarked } from "./analyze-board";
import { classifySeatScoreAggregate } from "./analyze-team";
import { laterDigest, teamLaterDigest, viewPartsDigest, wholePartsDigest } from "./board-parts";
import { CustomBenchmarkRequestError } from "./custom-benchmarks-client";
import { DatasetRequestError } from "./dataset-client";
import { apiUrl } from "./test-support";

afterEach(() => vi.unstubAllGlobals());

const statusSources = [
  ["custom", "custom-benchmarks", CustomBenchmarkRequestError],
  ["dataset", "datasets", DatasetRequestError],
] as const;

it.each(statusSources)("keeps the source error for a %s setup status refusal", async (kind, route, RequestError) => {
  const fetchStatus = vi.fn(async () => Response.json({ kind: "refused", detail: "Trials unavailable" }));
  vi.stubGlobal("fetch", fetchStatus);
  const { signal } = new AbortController();

  const read = fetchAnalyzeBoardStatus({ kind, id: "source", settingsId: "setup" }, signal);
  await expect(read).rejects.toBeInstanceOf(RequestError);
  await expect(read).rejects.toMatchObject({ message: "Trials unavailable", status: 404 });
  expect(fetchStatus).toHaveBeenCalledExactlyOnceWith(
    apiUrl(`/${route}/source/analyze/status?settings_id=setup&include_refusal=true&include_pending=true`),
    expect.objectContaining({ signal }),
  );
});

it.each(statusSources)("opts in only to %s setup status reads and preserves ordinary errors", async (kind, route, RequestError) => {
  const fetchStatus = vi.fn<typeof fetch>(async () => Response.json({ detail: "Trials unavailable" }, { status: 404 }));
  vi.stubGlobal("fetch", fetchStatus);
  const { signal } = new AbortController();
  const setup = { kind, id: "source", settingsId: "setup" } as const;

  const reads = [
    fetchAnalyzeBoardStatus({ kind, id: "source", groupId: "group", partitionId: null }, signal),
    fetchAnalyzeBoard(setup, signal),
    fetchBoardNewTrials(setup, signal),
  ];
  await Promise.all(reads.map(async (read) => {
    await expect(read).rejects.toBeInstanceOf(RequestError);
    await expect(read).rejects.toMatchObject({ message: "Trials unavailable", status: 404 });
  }));
  expect(fetchStatus.mock.calls.map(([input]) => input)).toEqual([
    apiUrl(`/${route}/source/analyze/status?group_id=group&include_pending=true`),
    apiUrl(`/${route}/source/analyze?settings_id=setup`),
    apiUrl(`/${route}/source/analyze/new-trials?settings_id=setup`),
  ]);
});

/** *document* with its split sections' rows in one order, to compare contents. */
const sorted = (document: Record<string, unknown>) => ({ ...document,
  cells: [...(document.cells as unknown[])].map((r) => JSON.stringify(r)).sort(),
  task_field: [...(document.task_field as unknown[])].map((r) => JSON.stringify(r)).sort() });

it("reads a board whose row has no effort label, as the API writes for a row with no level", () => {
  const [first, ...rest] = stored.configurations;
  const board = { ...stored, configurations: [{ ...first, effort: null, effort_label: null }, ...rest] };
  expect(boardSchema.safeParse(board).success).toBe(true);
});

it("keeps unknown runtime drift on the roster and on stored seat rollups", () => {
  const [first, ...rest] = stored.configurations;
  const team = {
    lineup_digest: "review-team", lineup_label: "Review team", launcher: "team", n_seats: 1,
    seats: { reviewer: { role: "Reviewer", labels: {}, cli: "codex", model: "openai/gpt-test", reasoning: null, drifted: null } },
  };
  const teamSeats = [{ config: first.key, seat_name: "reviewer", role: "Reviewer", labels: {}, drifted: null, ttft_trials: 1 }];
  const roster = boardSchema.safeParse({ ...stored, configurations: [{ ...first, team }, ...rest] });
  const seats = boardSchema.safeParse({ ...stored, team_seats: teamSeats });
  expect.soft(roster.data?.configurations[0].team?.seats.reviewer.drifted, "roster drift").toBeNull();
  expect.soft(seats.data?.team_seats?.[0].drifted, "seat rollup drift").toBeNull();
});

/** The stored board with a sector section whose one term carries *extra*, the fields the API has written on it. */
const withSectorTerm = (extra: Record<string, number>) => ({ ...stored, sectors: {
  gate: { ok: true, tasks: 30, labelled: 30, sectors: 3, min_tasks: 30, min_sectors: 3, thin: 5 },
  axes: [{ axis: "domain", primaries: true, unlabelled: 0, overall_order: [], cells: [], marks: [], ranks: [], balanced: [],
    terms: [{ key: "s1", label: "First sector", tasks: 30, thin: false, task_keys: [], ...extra }] }],
  cross: [] } });

it("reads a board stored with the unsure and also-tagged counts on its sector terms, and drops them", () => {
  const read = boardSchema.safeParse(withSectorTerm({ low_confidence: 2, also: 1 }));
  expect(read.success).toBe(true);
  expect(read.data?.sectors?.axes[0].terms[0]).not.toHaveProperty("low_confidence");
  expect(read.data?.sectors?.axes[0].terms[0]).not.toHaveProperty("also");
});

it("reads a board whose sector terms carry neither count", () => {
  expect(boardSchema.safeParse(withSectorTerm({})).success).toBe(true);
});

/** The stored board with one domain and capability pair whose one cell is *cell*. */
const withPairCell = (cell: Record<string, unknown>) => ({ ...withSectorTerm({}), sectors: { ...withSectorTerm({}).sectors,
  cross: [{ domain: "s1", capability: "s1", tasks: 6, cells: [cell] }] } });

it("keeps the count of a pair's tasks each cell averages, and reads a board stored before cells carried one", () => {
  const read = boardSchema.safeParse(withPairCell({ config: "c0", mean: 0.5, n_tasks: 4 }));
  expect(read.data?.sectors?.cross[0].cells[0].n_tasks).toBe(4);
  expect(boardSchema.safeParse(withPairCell({ config: "c0", mean: 0.5 })).success).toBe(true);
});

it("assembles the parts the API splits a board into back into that board", () => {
  // The parts fixture matches `analyze_parts.split`; STA-107 deleted the API test that pinned it.
  expect(sorted(assembleBoard(parts))).toEqual(sorted(stored));
});

it("appends keyed parts without replacing arrays of preceding entries", () => {
  const sections = new Set<string>();
  let displaced = 0;
  /** Observe only the fixture's split sections during synchronous assembly. */
  class ObservedMap extends Map<unknown, unknown> {
    /** Count earlier entries discarded when a section gets a different array. */
    override set(key: unknown, value: unknown) {
      if ((key === "cells" || key === "task_field") && Array.isArray(value)) {
        sections.add(key);
        const previous = super.get(key);
        if (Array.isArray(previous) && previous !== value) displaced += previous.length;
      }
      return super.set(key, value);
    }
  }
  let board;
  vi.stubGlobal("Map", ObservedMap);
  try {
    board = assembleBoard(parts);
  } finally {
    vi.unstubAllGlobals();
  }
  expect(sections).toEqual(new Set(["cells", "task_field"]));
  expect(sorted(board)).toEqual(sorted(stored));
  expect(displaced).toBe(0);
});

it("keeps row order and duplicates within tied part names without carrying parts across calls", () => {
  const first = Object.freeze({ ...stored.cells[0], config: "c0", task: "org/a" });
  const second = Object.freeze({ ...first, key: "cache_hit_rate" });
  const tied = Object.freeze({ ...first, key: "reward" });
  const last = Object.freeze({ ...first, task: "org/z" });
  const field = Object.freeze({ ...stored.task_field[0], task: "org/a" });
  const input = Object.freeze([
    { part: '["cells", "c0", "org/z"]', content: Object.freeze([last]) },
    { part: '["task_field", "org/a"]', content: Object.freeze([field]) },
    { part: '["cells", "c0", "org/a"]', content: Object.freeze([first, second, first]) },
    { part: '["cells", "c0", "org/a"]', content: Object.freeze([tied]) },
  ]);
  const board = assembleBoard(input);
  expect(board).toEqual({ cells: [first, second, first, tied, last], task_field: [field] });
  expect((board.cells as unknown[])[3]).toBe(tied);
  expect(assembleBoard([input[0]])).toEqual({ cells: [last] });
});

// Review finding (docstring on this callback) does not hold: none of the web tests' 5,625
// `it` callbacks carries one, and the title states what it checks (Code rule 1).
// Review finding (use the legacy `{tasks, r}` stats object) does not hold: no build writes one
// since #3058, the migration deletes the rest before the release deploys this code, and Zero keeps
// no browser copy (`kvStore: "mem"`); the test fails if the `stats` skip returns (2026-12-01).
it("reads a stats part as it reads any other keyed section, now the migration has deleted the old ones", () => {
  const rows = [{ task: "t1", r: 1 }];
  for (const section of ["cells", "stats"]) {
    expect(assembleBoard([{ part: JSON.stringify([section, "k"]), content: rows }])).toEqual({ [section]: rows });
  }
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

it("reads a named judge board with no parts, or only its mark, as no board yet", () => {
  const status = { board_id: "b", judge_board_id: "j", computed_at: "", scores_updating: false, scores_stale: false, regrades: { regraded: 0, graded: 0 }, replicated: true, building: false };
  const board = [{ part: '["board"]', digest: "1", content: { cells: [] } }];
  expect(boardFromParts(status as never, board as never, [])).toBeUndefined();
  expect(boardFromParts(status as never, board as never, [{ part: BOARD_MARK, digest: "2", content: { why: "data" } }])).toBeUndefined();
});

it("reads the same document, with the first-view figures beside it, and leaves out a values part no digest has vouched for", () => {
  const status = { board_id: "b", judge_board_id: null, computed_at: "", scores_updating: false, scores_stale: false, regrades: { regraded: 0, graded: 0 }, replicated: true, building: false };
  const newer = [
    ...parts.map((p) => (p.part === '["board"]' ? { ...p, content: { ...p.content, first_view: { cell_range: { reward: { n: 1, low: 0, high: 1 } }, frontier_tasks: {}, task_values: { c0: "d" }, later: "d" } } } : p)),
    { part: '["task_values", "c0"]', digest: "d", content: { tasks: ["a/t1"], mean: { reward: [0.5] }, n: { reward: [1] } } },
  ];
  const read = boardFromParts(status as never, parts as never, null);
  expect(read?.board.cells.length).toBeGreaterThan(0);
  const { first_view, ...board } = boardFromParts(status as never, newer as never, null)!.board;
  expect(first_view?.later).toBe("d");
  expect(board).toEqual(read!.board);
});

it("puts the viewer's invented-claim counts from the status into the replicated board's stats", () => {
  const claims = { configs: [{ config: "c0", invented: 1, assessed: 4, unknown: 2, rate: 0.25 }], total: { invented: 1, assessed: 4, unknown: 2, rate: 0.25 } };
  const status = { board_id: "b", judge_board_id: null, computed_at: "", scores_updating: false, scores_stale: false, regrades: { regraded: 0, graded: 0 }, replicated: true, building: false, invented_claims: claims };
  expect(boardFromParts(status as never, parts as never, null)?.board.stats.invented_claims).toEqual(claims);
});

it("draws no parts while the status says the board is building: they may be another partition's", () => {
  const status = { board_id: "b", judge_board_id: null, computed_at: "", scores_updating: true, scores_stale: false, regrades: { regraded: 0, graded: 0 }, replicated: true, building: true };
  expect(boardFromParts(status as never, [{ part: '["board"]', digest: "1", content: { cells: [] } }], null)).toBeUndefined();
});

it("computes synchronous v1 digests for first-view boards and w1 hashes for legacy whole boards", async () => {
  const firstView = openingParts.filter(({ part }) => ['["board"]', '["tasks"]'].includes(part));
  const judge = [{ part: '["board"]', digest: "j1", content: { pairs: [] } }];
  const v1 = viewPartsDigest(firstView, judge);
  expect(v1).toMatch(/^v1:b:\["board"\]=.+\|b:\["tasks"\]=.+\|j:\["board"\]=j1$/);
  // Stale marks do not move the digest, while any changed board or judge digest does.
  expect(viewPartsDigest([...firstView, { part: BOARD_MARK, digest: "m1", content: { why: "dirty" } }], judge)).toBe(v1);
  expect(viewPartsDigest(firstView.map((p) => (p.part === '["board"]' ? { ...p, digest: "moved" } : p)), judge)).not.toBe(v1);
  expect(viewPartsDigest(firstView, [{ part: '["board"]', digest: "j2", content: { pairs: [] } }])).not.toBe(v1);
  // Whole boards without `first_view` return undefined from `viewPartsDigest` and hash all document parts synchronously in `wholePartsDigest`.
  expect(viewPartsDigest(parts, null)).toBeUndefined();
  const w1 = wholePartsDigest(parts, judge);
  expect(w1).toMatch(/^w1:[0-9a-f]{64}$/);
  // Verify synchronous SHA-256 matches Web Crypto SHA-256 on the exact canonical map.
  const canonical = `{${[...parts.map((p) => [`b:${p.part}`, p.digest]), ['j:["board"]', "j1"]].sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)).map(([k, v]) => `${JSON.stringify(k)}:${JSON.stringify(v)}`).join(",")}}`;
  const webHash = [...new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(canonical)))].map((b) => b.toString(16).padStart(2, "0")).join("");
  expect(w1).toBe(`w1:${webHash}`);
  expect(wholePartsDigest([...parts, { part: BOARD_MARK, digest: "m2" }], judge)).toBe(w1);
  const cellAt = parts.findIndex(({ part }) => part.startsWith('["cells"'));
  expect(cellAt).toBeGreaterThanOrEqual(0);
  const movedCell = parts.map((p, i) => (i === cellAt ? { ...p, digest: "changed-cell" } : p));
  expect(wholePartsDigest(movedCell, judge), "CHANGED_CELL").not.toBe(w1);
  const fieldAt = parts.findIndex(({ part }) => part.startsWith('["task_field"'));
  expect(fieldAt).toBeGreaterThanOrEqual(0);
  const movedField = parts.map((p, i) => (i === fieldAt ? { ...p, digest: "changed-field" } : p));
  expect(wholePartsDigest(movedField, judge), "CHANGED_TASK_FIELD").not.toBe(w1);
  expect(wholePartsDigest([...parts, { part: '["tool_names","c0"]', digest: "t1" }], judge), "CHANGED_TOOL_NAMES").not.toBe(w1);
});

it("matches the separate Python digests across every deferred team section", async () => {
  const teamParts = [
    { part: '["team_roles"]', digest: "role", content: {} },
    { part: '["team_seats"]', digest: "seat", content: [] },
    { part: '["team_seat_tasks"]', digest: "task", content: [] },
  ];
  const withTeam = [...teamParts, ...openingParts];
  const withSteps = [{ part: '["workflow_steps"]', digest: "step", content: [] }, ...withTeam];
  expect(await laterDigest(withSteps)).toBe("52a4bf75adf610e84aea7b3b4c3e004dc360f2e32f9a94cf58970564cfbb994c");
  expect(await teamLaterDigest(withTeam)).toBe("319a5b26528db236936657a12022d68d26f0908f71bb04d993552e7dc86ec23e");
  expect(await teamLaterDigest(withSteps)).toBe("d4512313e4b179f58ddfea0fa94e58f7e897bf45a5b65896c971219542d04f85");
});

const seatScoreDisplayCases = [
  [{ seat_score_mean: null, seat_scored_count: 0, seat_used_ungraded_count: 0, seat_not_used_count: 2, seat_unknown_count: 0, seat_conflict_count: 0 }, "not_used", null],
  [{ seat_score_mean: null, seat_scored_count: 0, seat_used_ungraded_count: 0, seat_not_used_count: 2, seat_unknown_count: 1, seat_conflict_count: 0 }, "ungraded", null],
  [{ seat_score_mean: null, seat_scored_count: 0, seat_used_ungraded_count: 1, seat_not_used_count: 2, seat_unknown_count: 0, seat_conflict_count: 0 }, "ungraded", null],
  [{ seat_score_mean: null, seat_scored_count: 0, seat_used_ungraded_count: 0, seat_not_used_count: 1, seat_unknown_count: 0, seat_conflict_count: 1 }, "ungraded", null],
  [{ seat_score_mean: null, seat_scored_count: 0, seat_used_ungraded_count: 0, seat_not_used_count: 0, seat_unknown_count: 0, seat_conflict_count: 0 }, "ungraded", null],
  [{ seat_score_mean: 0, seat_scored_count: 1, seat_used_ungraded_count: 0, seat_not_used_count: 2, seat_unknown_count: 0, seat_conflict_count: 0 }, "scored", 0],
  [{ seat_score_mean: 0.75, seat_scored_count: 2, seat_used_ungraded_count: 1, seat_not_used_count: 1, seat_unknown_count: 1, seat_conflict_count: 1 }, "scored", 0.75],
  [{}, "ungraded", null],
] as const;

it.each(seatScoreDisplayCases)("classifies seat score aggregate parity case %#", (input, expectedKind, expectedScore) => {
  const result = classifySeatScoreAggregate(input);
  expect(result.kind).toBe(expectedKind);
  expect(result.score).toBe(expectedScore);
});

it("parses seat score fields across team_seats, team_roles, and team_seat_tasks while keeping pre-S4 parts valid", () => {
  const parsed = boardSchema.safeParse({
    ...stored,
    team_seats: [
      { config: "c1", seat_name: "legacy", drifted: false },
      {
        config: "c1", seat_name: "dev", drifted: false,
        seat_score_mean: 0, seat_scored_count: 1, seat_used_ungraded_count: 0,
        seat_not_used_count: 1, seat_unknown_count: 0, seat_conflict_count: 0,
      },
    ],
    team_roles: {
      appearances: [
        { role: "worker", cli: "codex", model: "m", reasoning: "high", lineups: 1, seat_instances: 1 },
        {
          role: "idle", cli: "codex", model: "m", reasoning: "high", lineups: 1, seat_instances: 1,
          seat_scored_count: 0, seat_used_ungraded_count: 0, seat_not_used_count: 2,
          seat_unknown_count: 0, seat_conflict_count: 0,
        },
      ],
    },
    team_seat_tasks: [
      {
        config: "c1",
        tasks: ["acme/t1", "acme/t2"],
        seats: {
          dev: {
            task_indices: [0, 1],
            mean: { seat_score: [0, null] },
            n: [1, 1],
            seat_score: { scored: [1, 0], used_ungraded: [0, 0], not_used: [0, 1], unknown: [0, 0], conflict: [0, 0] },
          },
        },
      },
    ],
  });
  expect(parsed.success).toBe(true);
  expect(parsed.data?.team_seats?.[1].seat_score_mean).toBe(0);
  expect(parsed.data?.team_roles?.appearances[1].seat_not_used_count).toBe(2);
  expect(parsed.data?.team_seat_tasks?.[0].seats.dev.seat_score?.not_used).toEqual([0, 1]);
});
