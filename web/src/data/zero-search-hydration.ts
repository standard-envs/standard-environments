import type { QueryResultType } from "@rocicorp/zero";

import type { EmpiricalMetricSummary, TaskSearchHitView } from "@/components/search/types";
import { queries } from "../../../services/zero/src/queries";
import { trimSearchSeparators } from "../../../services/zero/src/search-words";
import type { DatasetSummary } from "./dataset-client";
import {
  loadedTaskReason, unpackOrdinals, type ZeroBenchmarkHit, type ZeroSearchRows, type ZeroTaskHit,
} from "./zero-search-codec";
import type { SearchRead } from "./zero-search-views";

type Task = QueryResultType<typeof queries.search.tasks>[number];
type Publication = QueryResultType<typeof queries.search.benchmarks>[number];
type Pin = { datasetId: string; ordinal: number };

export type RankedBenchmarkCard = {
  dataset_id: string;
  benchmark: DatasetSummary;
  matching_task_count: number;
  visible_member_count: number;
  reason: { kind: "name" | "benchmark" | "task" | "filter" };
  empirical_metrics: EmpiricalMetricSummary | null;
};

/** Trim separators and omit empty labels. */
function label(value?: string | null) {
  return (value && trimSearchSeparators(value)) || null;
}

/** Map the matching signed-in summary into the card fields. */
function metrics(row: NonNullable<Task["metrics"] | Publication["metrics"]>): EmpiricalMetricSummary {
  return {
    source: row.source, model_count: row.modelCount, strongest_score: row.strongestScore,
    weakest_score: row.weakestScore, mean_score: row.meanScore, difficulty_band: label(row.difficultyBand),
    typical_runtime_sec: row.typicalRuntimeSec,
  };
}

/** Keep publication identity separate from relevance order. */
export function readPublications(read: SearchRead, key: string) {
  const ids: string[] = JSON.parse(key);
  const rows = ids.length ? read(queries.search.benchmarks({ ids })) : [];
  return rows && new Map(rows.map(/** Look up the current summary. */ row => [row.datasetId, row]));
}

const BENCHMARK_REASONS = {
  exact: "name", prefix: "name", coverage: "name", direct: "benchmark", member: "task", filter: "filter",
} as const satisfies Record<ZeroBenchmarkHit["reason"], RankedBenchmarkCard["reason"]["kind"]>;

/** Preserve match counts and full-publication measurements as separate figures. */
export function benchmarkCard(hit: ZeroBenchmarkHit, benchmark: DatasetSummary, row?: Publication): RankedBenchmarkCard | undefined {
  if (!row?.isCurrent) return;
  const metric = row.metrics;
  const kind = BENCHMARK_REASONS[hit.reason];
  return {
    dataset_id: hit.datasetId, benchmark: { ...benchmark, matchingTaskCount: hit.matchingTaskCount },
    matching_task_count: hit.matchingTaskCount, visible_member_count: hit.visibleMemberCount, reason: { kind },
    empirical_metrics: metric?.audience === "signed_in" && metric.datasetId === row.datasetId
      ? { ...metrics(metric), scored_task_count: metric.scoredTaskCount, total_task_count: metric.totalTaskCount } : null,
  };
}

/** Ordinals identify a version within one publication. */
function pinKey({ datasetId, ordinal }: Pin) {
  return datasetId + ":" + ordinal;
}

/** Canonicalize page membership before Zero computes the wire query hash. */
export function taskWindow(hits: readonly ZeroTaskHit[]) {
  const pins = new Map<string, Pin>();
  const ids = new Set<string>();
  for (const hit of hits) {
    if ("taskId" in hit) ids.add(hit.taskId);
    else pins.set(pinKey(hit), { datasetId: hit.datasetId, ordinal: hit.ordinal });
  }
  const members = [...pins.values()].sort(/** Sort numeric ordinals within each lowercase GUID. */ (a, b) => {
    if (a.datasetId === b.datasetId) return a.ordinal - b.ordinal;
    return a.datasetId < b.datasetId ? -1 : 1;
  });
  return JSON.stringify({ members, ids: [...ids].sort() });
}

/** Index keyed tasks by ID and pins by publication and ordinal after checking the pinned version. */
export function readTasks(read: SearchRead, key: string) {
  const { members, ids }: { members: Pin[]; ids: string[] } = JSON.parse(key);
  const pins = members.length ? read(queries.search.members({ members })) : [];
  const tasks = ids.length ? read(queries.search.tasks({ ids })) : [];
  if (!pins || !tasks) return;
  const cards = new Map<string, Task>();
  for (const row of pins) {
    if (row.task?.taskId === row.taskId && row.task.digest === row.taskDigest) cards.set(pinKey(row), row.task);
  }
  for (const row of tasks) cards.set(row.taskId, row);
  return cards;
}

/** Collect measured runtime for the loaded pins and keyed tasks, including those without metrics. */
function windowRuntimes(hits: readonly ZeroTaskHit[], rows: ZeroSearchRows) {
  const pins = new Set<string>();
  const publications = new Set<string>();
  const ids = new Set<string>();
  for (const hit of hits) {
    if ("taskId" in hit) ids.add(hit.taskId);
    else {
      pins.add(pinKey(hit));
      publications.add(hit.datasetId);
    }
  }
  const times = new Map<string, number>();
  for (const { datasetId, axis, vals } of rows.facets) {
    if (axis !== "runtime" || !publications.has(datasetId)) continue;
    for (const [value, , packed] of vals) {
      for (const ordinal of unpackOrdinals(packed)) {
        const key = pinKey({ datasetId, ordinal });
        if (pins.has(key)) times.set(key, Number(value));
      }
    }
  }
  for (const row of rows.keyed) {
    const seconds = row.facets.runtime?.[0];
    if (ids.has(row.taskId) && seconds !== undefined) times.set(row.taskId, Number(seconds));
  }
  return times;
}

/** Restore the ranked order and distinguish missing cards from a pending window. */
export function taskCards(hits: readonly ZeroTaskHit[], cards: Map<string, Task>, rows: ZeroSearchRows, q: string) {
  const datasets = new Map(rows.datasets.map(/** Preserve the pin's actual parent. */ row => [row.id, row.name]));
  const times = windowRuntimes(hits, rows);
  const items: TaskSearchHitView[] = [];
  for (const hit of hits) {
    const key = "taskId" in hit ? hit.taskId : pinKey(hit);
    const row = cards.get(key);
    if (!row || ("taskId" in hit && row.digest !== hit.digest)) continue;
    const { taskId, digest, name, title, difficulty, mcps, appSlugs, metrics: metric } = row;
    const parent = "datasetId" in hit ? hit.datasetId : null;
    items.push({
      task_id: taskId, digest, name, title, score: hit.score, reason: { kind: loadedTaskReason(hit.reason, q, row) },
      benchmark_id: parent, benchmark_name: parent ? datasets.get(parent) : null, declared_difficulty: label(difficulty),
      apps: [...new Set(appSlugs.map(trimSearchSeparators).filter(Boolean))],
      mcps: mcps?.taskId === taskId && mcps.digest === digest ? [...mcps.names] : [],
      empirical_metrics: metric?.audience === "signed_in" && metric.taskId === taskId && metric.digest === digest ? metrics(metric) : null,
      runtime: times.has(key) ? { median_seconds: times.get(key) } : null,
    });
  }
  return items;
}
