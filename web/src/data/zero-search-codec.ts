import type { SearchFacetAxis, SearchFacetCounts, SearchFilterState } from "@/components/search/types";

import { isAlphanumeric, pinnedLower } from "../../../services/zero/src/search-words";
import type { DatasetSummary } from "./dataset-client";
import { controlledFilterKeys } from "./dataset-facets-zero";
import type { RankedUrlState } from "./search-v2-url";

/** Facet rows `zero_search_codec.py` writes; the last three have no picker. */
type StoredAxis = "app" | "mcp" | "domain" | "capability" | "difficulty" | "band" | "runtime" | "superseded" | "shared";

/** One word of one benchmark, with its packed task hits. */
export interface BenchmarkSearchWordRow {
  readonly datasetId: string;
  readonly word: string;
  readonly directScore: number;
  readonly taskCount: number;
  readonly bestScore: number;
  readonly hits: string;
}

/** One axis of one benchmark as `[value, task count, packed ordinals]`. */
export interface BenchmarkSearchFacetRow {
  readonly datasetId: string;
  readonly axis: StoredAxis;
  readonly vals: readonly (readonly [string | number, number, string])[];
}

/** A task outside every current benchmark, readable through the viewer's keys. */
export interface KeyedSearchTaskRow {
  readonly taskId: string;
  readonly digest: string;
  readonly name: string;
  readonly title: string;
  readonly searchText: string;
  readonly facets: Readonly<Partial<Record<StoredAxis, readonly (string | number)[]>>>;
}

/** Complete rows for the query's words and selected axes; global task search also needs `superseded` and `shared`. */
export interface ZeroSearchRows {
  readonly datasets: readonly DatasetSummary[];
  readonly words: readonly BenchmarkSearchWordRow[];
  readonly facets: readonly BenchmarkSearchFacetRow[];
  readonly keyed: readonly KeyedSearchTaskRow[];
}

export type ZeroTaskReason = "name" | "benchmark" | "task" | "filter";
const BENCHMARK_TIERS = ["exact", "prefix", "coverage", "direct", "filter", "member"] as const;
export type ZeroBenchmarkReason = (typeof BENCHMARK_TIERS)[number];

/** A ranked benchmark member, or a keyed task by its own ID. */
export type ZeroTaskHit = { readonly score: number; readonly reason: ZeroTaskReason } & (
  | { readonly datasetId: string; readonly ordinal: number }
  | { readonly taskId: string; readonly digest: string }
);

export interface ZeroBenchmarkHit {
  readonly datasetId: string;
  readonly matchingTaskCount: number;
  readonly visibleMemberCount: number;
  readonly reason: ZeroBenchmarkReason;
}

interface BenchmarkMatch {
  readonly dataset: DatasetSummary;
  readonly reason: ZeroBenchmarkReason;
  readonly directScore: number;
  /** Each qualifying ordinal's score. */
  readonly tasks: Map<number, number>;
}

/** Everything that qualified, before ranking, paging or counting. */
export interface ZeroSearchMatches {
  readonly surface: "benchmark" | "task";
  readonly benchmarks: readonly BenchmarkMatch[];
  readonly keyed: readonly { readonly row: KeyedSearchTaskRow; readonly score: number; readonly reason: ZeroTaskReason }[];
}

export const FILTER_AXES = [
  ["app", "appSlug", "apps"],
  ["mcp", "mcp", "mcps"],
  ["domain", "domain", "domains"],
  ["capability", "capability", "capabilities"],
  ["difficulty", "difficulty", "difficulty"],
  ["band", "empiricalDifficulty", "empirical_difficulty"],
] as const satisfies readonly (readonly [StoredAxis, keyof SearchFilterState, SearchFacetAxis])[];

/** Split text into lowercase words as Python's `tokenize_search_text` does. */
function tokenize(text: string): string[] {
  return Array.from(pinnedLower(text), /** Blank every separator. */ (char) => (isAlphanumeric(char) ? char : " "))
    .join("").split(" ").filter(Boolean);
}

/** The distinct lowercase words of *text* in first-seen order. */
export function normalizeZeroSearchWords(text: string): string[] {
  return [...new Set(tokenize(text))];
}

/** Encode ascending ordinals as base-128 gaps, each followed by its score byte if given. */
function pack(entries: readonly (readonly [number, number?])[]): string {
  let bytes = "";
  let previous = -1;
  for (const [ordinal, score] of entries) {
    let gap = ordinal - previous - 1;
    for (; gap > 127; gap >>>= 7) bytes += String.fromCharCode((gap & 127) | 128);
    bytes += String.fromCharCode(gap);
    if (score !== undefined) bytes += String.fromCharCode(score);
    previous = ordinal;
  }
  return btoa(bytes);
}

/** Visit each packed ordinal, with its score byte or zero, without building a list. */
function visit(packed: string, scored: boolean, each: (ordinal: number, score: number) => void): void {
  const bytes = atob(packed);
  let ordinal = -1;
  for (let at = 0; at < bytes.length;) {
    let byte = bytes.charCodeAt(at++);
    let gap = byte & 127;
    for (let shift = 7; byte > 127; shift += 7) {
      byte = bytes.charCodeAt(at++);
      gap |= (byte & 127) << shift;
    }
    ordinal += gap + 1;
    each(ordinal, scored ? bytes.charCodeAt(at++) : 0);
  }
}

/** Pack ascending `(ordinal, score)` pairs as Python's `pack_hits` does. */
export function packHits(hits: readonly (readonly [number, number])[]): string {
  return pack(hits);
}

/** Read back the pairs `packHits` stored. */
export function unpackHits(packed: string): [number, number][] {
  const hits: [number, number][] = [];
  visit(packed, true, /** Collect one pair. */ (ordinal, score) => hits.push([ordinal, score]));
  return hits;
}

/** Pack ascending ordinals as Python's `pack_ordinals` does. */
export function packOrdinals(ordinals: readonly number[]): string {
  return pack(ordinals.map(/** Leave the score out. */ (ordinal) => [ordinal]));
}

/** Read back the ordinals `packOrdinals` stored. */
export function unpackOrdinals(packed: string): number[] {
  const ordinals: number[] = [];
  visit(packed, false, /** Collect one ordinal. */ (ordinal) => ordinals.push(ordinal));
  return ordinals;
}

/** Each filtered axis with its test; an unmeasured runtime has no value to pass. */
function activeFilters(filters: SearchFilterState): [StoredAxis, (value: string | number) => boolean][] {
  const active: [StoredAxis, (value: string | number) => boolean][] = [];
  for (const [axis, key] of FILTER_AXES) {
    const chosen = new Set<string | number>(
      axis === "domain" || axis === "capability" ? controlledFilterKeys(axis, filters[key]) : filters[key],
    );
    if (chosen.size) active.push([axis, /** Any selected value passes. */ (value) => chosen.has(value)]);
  }
  const { minRuntimeSec: low, maxRuntimeSec: high } = filters;
  if (low !== null || high !== null) {
    active.push(["runtime", /** Both bounds are inclusive. */ (value) =>
      (low === null || Number(value) >= low) && (high === null || Number(value) <= high)]);
  }
  return active;
}

/** BM25's inverse document frequency for *found* of *total* records. */
function rarity(total: number, found: number): number {
  return Math.log1p((total - found + 0.5) / (found + 0.5));
}

/** A keyed task's stored `word:score`, or undefined when it lacks the word. */
function keyedScore(row: KeyedSearchTaskRow, word: string): number | undefined {
  const at = row.searchText.indexOf(` ${word}:`);
  return at < 0 ? undefined : Number.parseInt(row.searchText.slice(at + word.length + 2), 10);
}

/** ADR-0119's name tier for a benchmark, as `_title_tier` ranks its basename. */
function nameTier(dataset: DatasetSummary, tokens: readonly string[]): "exact" | "prefix" | "coverage" | null {
  // A publication stores no title, so its projected title is this basename.
  // Publishing sets `org` to the ASCII text before the name's first slash.
  const name = dataset.name.trim();
  const owned = pinnedLower(name).startsWith(`${pinnedLower(dataset.org.trim())}/`);
  const basename = name.slice((owned ? name.indexOf("/") : name.lastIndexOf("/")) + 1);
  const words = tokenize(basename.trim() || name);
  const title = words.join(" ");
  const query = tokens.join(" ");
  if (title === query) return "exact";
  if (title.startsWith(query)) return "prefix";
  return tokens.every(/** Order does not matter here. */ (word) => words.includes(word)) ? "coverage" : null;
}

/** Group one benchmark's rows under a second key. */
function byDataset<Row extends { readonly datasetId: string }>(rows: readonly Row[], key: (row: Row) => string): Map<string, Map<string, Row>> {
  const grouped = new Map<string, Map<string, Row>>();
  for (const row of rows) {
    let own = grouped.get(row.datasetId);
    if (!own) grouped.set(row.datasetId, own = new Map());
    own.set(key(row), row);
  }
  return grouped;
}

/** Find every benchmark and task with all the words and filters; neither means no search. */
export function matchZeroSearch(state: RankedUrlState, rows: ZeroSearchRows, surface: "benchmark" | "task"): ZeroSearchMatches {
  const tokens = tokenize(state.q);
  const words = [...new Set(tokens)];
  const filters = activeFilters(state.filters);
  if (!words.length && !filters.length) return { surface, benchmarks: [], keyed: [] };

  const scope = state.datasetId?.toLowerCase() ?? null;
  const everywhere = surface === "task" && scope === null;
  const datasets = rows.datasets.filter(/** Keep the scoped benchmark, or all. */ ({ id }) => scope === null || id === scope)
    .sort(/** Both rankings keep this order on a tie. */ (a, b) => compare(a.id, b.id));
  const keyed = everywhere ? rows.keyed.filter(/** Keep current versions. */ ({ facets }) => !facets.superseded) : [];
  const wordRows = byDataset(rows.words, /** One row per word. */ (row) => row.word);
  const facetRows = byDataset(rows.facets, /** One row per axis. */ (row) => row.axis);
  const taskTotal = datasets.reduce(/** Count every member. */ (sum, { taskCount }) => sum + taskCount, keyed.length);
  const weights = words.map(/** Rarity over the rows in scope. */ (word) => {
    let found = keyed.filter(/** Tasks with the word. */ (row) => keyedScore(row, word) !== undefined).length;
    let direct = 0;
    for (const { id } of datasets) {
      const row = wordRows.get(id)?.get(word);
      found += row?.taskCount ?? 0;
      if (row?.directScore) direct += 1;
    }
    return { task: rarity(taskTotal, found), direct: rarity(datasets.length, direct) };
  });

  const benchmarks: BenchmarkMatch[] = [];
  const listed = new Map<string | number, { readonly tasks: Map<number, number>; readonly ordinal: number; readonly score: number }>();
  for (const dataset of datasets) {
    const own = words.map(/** This benchmark's row for each word. */ (word) => wordRows.get(dataset.id)?.get(word));
    const facets = facetRows.get(dataset.id);
    let tasks: Map<number, number> | null = null;
    /** Keep the ordinals *fill* visits that every earlier word and filter kept. */
    const intersect = (fill: (each: (ordinal: number, score: number) => void) => void) => {
      const before = tasks;
      const kept = new Map<number, number>();
      fill(/** Add this score to the running total. */ (ordinal, score) => {
        const sum = before ? before.get(ordinal) : 0;
        if (sum !== undefined) kept.set(ordinal, sum + score);
      });
      tasks = kept;
    };
    own.forEach(/** Require each word. */ (row, index) => intersect(/** Weigh its hits. */ (each) =>
      visit(row?.hits ?? "", true, /** Weigh one hit. */ (ordinal, score) => each(ordinal, score * weights[index].task))));
    for (const [axis, passes] of filters) {
      intersect(/** Union the passing values. */ (each) => {
        for (const [value, , packed] of facets?.get(axis)?.vals ?? []) if (passes(value)) visit(packed, false, each);
      });
    }
    const matched: Map<number, number> = tasks ?? new Map();
    if (everywhere) {
      for (const [, , packed] of facets?.get("superseded")?.vals ?? []) visit(packed, false, /** Global search lists current versions. */ (ordinal) => matched.delete(ordinal));
      for (const [version, , packed] of facets?.get("shared")?.vals ?? []) visit(packed, false, /** Keep the best copy of a task in several benchmarks. */ (ordinal) => {
        const score = matched.get(ordinal);
        if (score === undefined) return;
        const held = listed.get(version);
        if (held && held.score >= score) return void matched.delete(ordinal);
        held?.tasks.delete(held.ordinal);
        listed.set(version, { tasks: matched, ordinal, score });
      });
    }
    if (filters.length && !matched.size) continue;

    const direct = words.length > 0 && own.every(/** The benchmark's own text has the word. */ (row) => row?.directScore);
    let tier: ZeroBenchmarkReason = "filter";
    if (words.length) tier = nameTier(dataset, tokens) ?? (direct ? "direct" : "member");
    if (tier === "member" && !matched.size) continue;
    const directScore = tier === "member" ? 0
      : own.reduce(/** Sum the benchmark's own word scores. */ (sum, row, index) => sum + (row?.directScore ?? 0) * weights[index].direct, 0);
    benchmarks.push({ dataset, reason: tier, directScore, tasks: matched });
  }

  const keyedMatches: { row: KeyedSearchTaskRow; score: number; reason: ZeroTaskReason }[] = [];
  for (const row of keyed) {
    const scores = words.map(/** This task's score for each word. */ (word) => keyedScore(row, word));
    if (scores.includes(undefined)) continue;
    if (!filters.every(/** One value per axis passes. */ ([axis, passes]) => row.facets[axis]?.some(passes))) continue;
    const score = scores.reduce<number>(/** Weigh as a member's. */ (sum, value, index) => sum + (value ?? 0) * weights[index].task, 0);
    keyedMatches.push({ row, score, reason: loadedTaskReason(words.length ? "task" : "filter", state.q, row) });
  }
  return { surface, benchmarks, keyed: keyedMatches };
}

/** Order two strings by code unit, as stored IDs sort. */
function compare(left: string, right: string): number {
  return left < right ? -1 : Number(left > right);
}

/** Every matching task, best first; its length is the exact total. */
export function rankTasks({ benchmarks, keyed }: ZeroSearchMatches): ZeroTaskHit[] {
  const members: { datasetId: string; ordinal: number; score: number; reason: ZeroTaskReason }[] = [];
  for (const { dataset, reason, tasks } of benchmarks) {
    let own: ZeroTaskReason = "benchmark";
    if (reason === "filter") own = "filter";
    else if (reason === "member") own = "task";
    for (const ordinal of [...tasks.keys()].sort(/** Corpus order. */ (a, b) => a - b)) {
      members.push({ datasetId: dataset.id, ordinal, score: tasks.get(ordinal)!, reason: own });
    }
  }
  const others = [...keyed].sort(/** Stable ID order. */ (a, b) => compare(a.row.taskId, b.row.taskId))
    .map(/** Drop the stored text. */ ({ row, score, reason }) => ({ taskId: row.taskId, digest: row.digest, score, reason }));
  // `sort` is stable, so equal scores keep benchmark, ordinal, then keyed order.
  return [...members, ...others].sort(/** Best first. */ (a, b) => b.score - a.score);
}

/** Every matching benchmark in ADR-0119's order; its length is the exact total. */
export function rankBenchmarks({ benchmarks }: ZeroSearchMatches): ZeroBenchmarkHit[] {
  return benchmarks
    .map(/** Compute each sort key once. */ (match) => {
      const { dataset, tasks } = match;
      let best = 0;
      for (const score of tasks.values()) best = Math.max(best, score);
      return { ...match, best, tier: BENCHMARK_TIERS.indexOf(match.reason), share: dataset.taskCount ? tasks.size / dataset.taskCount : 0 };
    })
    .sort(/** Tier, own text, share of tasks, best task. */ (a, b) =>
      a.tier - b.tier || b.directScore - a.directScore || b.share - a.share || b.best - a.best)
    .map(/** Keep what a card shows. */ ({ dataset, tasks, reason }) => ({
      datasetId: dataset.id, matchingTaskCount: tasks.size, visibleMemberCount: dataset.taskCount, reason,
    }));
}

/** Count matching tasks, or benchmarks with one, per value over the whole result. */
export function countFacets({ surface, benchmarks, keyed }: ZeroSearchMatches, facets: readonly BenchmarkSearchFacetRow[]): SearchFacetCounts {
  const rows = byDataset(facets, /** One row per axis. */ (row) => row.axis);
  return Object.fromEntries(FILTER_AXES.map(/** Count one picker. */ ([axis, , name]) => {
    const counts = new Map<string, number>();
    /** Add matches to one value. */
    const add = (value: string | number, found: number) => {
      if (found) counts.set(String(value), (counts.get(String(value)) ?? 0) + found);
    };
    for (const { dataset, tasks } of benchmarks) {
      for (const [value, , packed] of rows.get(dataset.id)?.get(axis)?.vals ?? []) {
        let found = 0;
        visit(packed, false, /** Count qualifying members. */ (ordinal) => { if (tasks.has(ordinal)) found += 1; });
        add(value, surface === "task" ? found : Math.min(found, 1));
      }
    }
    for (const { row } of keyed) for (const value of row.facets[axis] ?? []) add(value, 1);
    return [name, Object.fromEntries(counts)];
  }));
}

/** Say `name` once a loaded card shows every word in the task's name or title. */
export function loadedTaskReason(reason: ZeroTaskReason, q: string, card: { readonly name: string; readonly title: string | null }): ZeroTaskReason {
  const words = normalizeZeroSearchWords(q);
  const named = new Set(tokenize(`${card.name} ${card.title ?? ""}`));
  return words.length && words.every(/** Every word is in the name. */ (word) => named.has(word)) ? "name" : reason;
}
