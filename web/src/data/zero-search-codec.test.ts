import { describe, expect, it } from "vitest";

import { EMPTY_SEARCH_FILTER_STATE } from "@/components/search/types";

import golden from "./__fixtures__/zero-search-golden.json";
import type { DatasetSummary } from "./dataset-client";
import {
  countFacets,
  loadedTaskReason,
  matchZeroSearch,
  normalizeZeroSearchWords,
  packHits,
  packOrdinals,
  rankBenchmarks,
  rankTasks,
  unpackHits,
  unpackOrdinals,
  type BenchmarkSearchFacetRow,
  type ZeroSearchRows,
} from "./zero-search-codec";

type Tuple = [string, number, number, number, string];

const ROWS: ZeroSearchRows = {
  datasets: golden.benchmarks.map(/** The page's own benchmark list. */ (row) => ({
    id: row.dataset_id, org: row.organization, name: row.name, taskCount: row.tasks.length,
  }) as DatasetSummary),
  words: golden.rows.benchmarks.flatMap(/** Name the stored columns as the Zero schema will. */ (row) =>
    (row.words as Tuple[]).map(([word, directScore, taskCount, bestScore, hits]) =>
      ({ datasetId: row.dataset_id, word, directScore, taskCount, bestScore, hits }))),
  facets: golden.rows.benchmarks.flatMap(/** Name the stored columns as the Zero schema will. */ (row) =>
    row.facets.map(([axis, vals]) => ({ datasetId: row.dataset_id, axis, vals }) as unknown as BenchmarkSearchFacetRow)),
  keyed: golden.rows.keyed.map(/** Name the stored columns as the Zero schema will. */ (row) => ({
    taskId: row.task_id, digest: row.digest, name: row.name, title: row.title, searchText: row.search_text, facets: row.facets,
  })),
};

interface Case {
  readonly name: string;
  readonly surface: string;
  readonly q?: string;
  readonly datasetId?: string;
  readonly filters?: object;
  readonly hits: readonly { readonly id: string; readonly reason: string; readonly ordinal?: number | null; readonly matching?: number; readonly visible?: number }[];
  readonly facets?: object;
}

/** Run one golden search, or a changed copy of it, over the golden rows. */
function search(value: Pick<Case, "surface" | "q" | "datasetId" | "filters">, rows = ROWS) {
  return matchZeroSearch({
    q: value.q ?? "", datasetId: value.datasetId ?? null, filters: { ...EMPTY_SEARCH_FILTER_STATE, ...value.filters },
  }, rows, value.surface === "task" ? "task" : "benchmark");
}

describe("zero search codec", /** Read the bytes Python wrote. */ () => {
  it.each(golden.words)("splits words: $name", /** Match the Python word rule. */ ({ input, words }) => {
    expect(normalizeZeroSearchWords(input)).toEqual(words);
  });

  it("splits on a lone surrogate", /** JSON files cannot carry one, but pasted text can. */ () => {
    expect(normalizeZeroSearchWords("a\ud800b")).toEqual(["a", "b"]);
  });

  it("packs and unpacks the golden bytes", /** Hold both directions to the shared strings. */ () => {
    for (const { values, packed } of golden.hits) {
      expect(packHits(values as [number, number][])).toBe(packed);
      expect(unpackHits(packed)).toEqual(values);
    }
    for (const { values, packed } of golden.ordinals) {
      expect(packOrdinals(values)).toBe(packed);
      expect(unpackOrdinals(packed)).toEqual(values);
    }
  });

  it("round-trips 50,000 hits", /** Cover lists past any argument or stack limit. */ () => {
    const hits = Array.from({ length: 50_000 }, /** Dense ordinals with every score. */ (_, i): [number, number] => [i, i % 255 + 1]);
    const packed = packHits(hits);
    expect(packed).toHaveLength(133_336);
    expect(unpackHits(packed)).toEqual(hits);
  });
});

describe("zero search ranking", /** Rank the rows Python built. */ () => {
  it.each(golden.searches as Case[])("$surface: $name", /** Match the hand-derived order, counts and reasons. */ (value) => {
    const matches = search(value);
    if (value.surface === "task") {
      const hits = rankTasks(matches).map(/** Keep identity and reason. */ (hit) => "taskId" in hit
        ? { id: hit.taskId, ordinal: null, reason: hit.reason }
        : { id: hit.datasetId, ordinal: hit.ordinal, reason: hit.reason });
      expect(hits).toEqual(value.hits);
    } else {
      const hits = rankBenchmarks(matches).map(/** Rename to the golden keys. */ (hit) => ({
        id: hit.datasetId, matching: hit.matchingTaskCount, visible: hit.visibleMemberCount, reason: hit.reason,
      }));
      expect(hits).toEqual(value.hits);
    }
    if (value.facets) expect(countFacets(matches, ROWS.facets)).toEqual(value.facets);
  });

  it("weights a rare word above a common one", /** One full match on each word, so only rarity differs. */ () => {
    const rows = { ...ROWS, words: ROWS.words.map(/** Give both tasks both words at swapped scores. */ (row) => {
      if (row.datasetId !== golden.benchmarks[0].dataset_id) return row;
      if (row.word === "python") return { ...row, hits: packHits([[0, 200], [1, 10]]) };
      if (row.word === "slack") return { ...row, hits: packHits([[0, 10], [1, 200]]) };
      return row;
    }) };
    const hits = rankTasks(search({ surface: "task", q: "python slack", datasetId: golden.benchmarks[0].dataset_id }, rows));
    // `slack` has 2 tasks here and `python` 3, so the task strong on `slack` leads.
    expect(hits.map(/** Keep the position. */ (hit) => "ordinal" in hit && hit.ordinal)).toEqual([1, 0]);
  });

  it("breaks a tie by share, best task, then ID", /** Member matches alone, listed out of order. */ () => {
    /** One benchmark of *taskCount* tasks whose first one scores *score*. */
    const one = (id: string, taskCount: number, score: number) => ({
      dataset: { id, org: "o", name: `o/${id}`, taskCount } as DatasetSummary,
      word: { datasetId: id, word: "solver", directScore: 0, taskCount: 1, bestScore: score, hits: packHits([[0, score]]) },
    });
    const made = [one("d", 2, 9), one("c", 2, 9), one("x", 2, 40), one("a", 4, 99), one("e", 1, 1)];
    const rows = { datasets: made.map(/** The page's list. */ (row) => row.dataset), words: made.map(/** The word's rows. */ (row) => row.word), facets: [], keyed: [] };
    expect(rankBenchmarks(search({ surface: "benchmark", q: "solver" }, rows)).map(/** Keep the order. */ (hit) => hit.datasetId)).toEqual(["e", "x", "c", "d", "a"]);
  });

  it("ignores rows of a benchmark the page no longer lists", /** A withdrawn publication leaves with the list. */ () => {
    const rows = { ...ROWS, datasets: ROWS.datasets.slice(1), keyed: [] };
    expect(rankTasks(search({ surface: "task", q: "python" }, rows))).toHaveLength(1);
  });

  it("lists the best copy of a shared task the viewer can read", /** Copies differ while one benchmark's rows are older. */ () => {
    const [, , , first, second] = golden.benchmarks.map(/** Two hold the same two tasks. */ (row) => row.dataset_id);
    /** Global `idle` hits as `[benchmark, ordinal]`. */
    const idle = (rows: ZeroSearchRows) => rankTasks(search({ surface: "task", q: "idle" }, rows))
      .map(/** Keep the position. */ (hit) => "ordinal" in hit && [hit.datasetId, hit.ordinal]);
    /** Listed in reverse, with these `idle` hits in the first benchmark. */
    const stale = (hits: [number, number][]) => ({ ...ROWS, datasets: [...ROWS.datasets].reverse(), words: ROWS.words.map(/** Change two rows. */ (row) => {
      if (row.word !== "idle") return row;
      return { ...row, hits: packHits(row.datasetId === first ? hits : [[0, 20], [1, 48]]) };
    }) });
    expect(idle(stale([[0, 10], [1, 24]]))).toEqual([[second, 1], [first, 1]]);
    expect(idle(stale([[0, 10]]))).toEqual([[second, 1], [second, 0]]);
    expect(idle({ ...ROWS, datasets: ROWS.datasets.filter(/** Hide the first. */ ({ id }) => id !== first) })).toEqual([[second, 1], [second, 0]]);
  });

  it("names a task match once its card loads", /** Only the card knows the task's name. */ () => {
    expect(loadedTaskReason("task", "repl python", { name: "python-repl", title: null })).toBe("name");
    expect(loadedTaskReason("benchmark", "python agents", { name: "python-repl", title: "REPL" })).toBe("benchmark");
    expect(loadedTaskReason("filter", "", { name: "python-repl", title: null })).toBe("filter");
  });
});
