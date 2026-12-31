"use client";

import type { QueryResultType, Zero } from "@rocicorp/zero";

import { useIdentity } from "@/lib/identity";
import { ZERO_QUERY_TTL } from "@/lib/zero-connection";
import type { ZeroFileView } from "@/lib/zero-dataset-facets";
import { isZeroRevoked, useZeroRows } from "@/lib/zero-reads";
import { queries } from "../../../services/zero/src/queries";
import type { Schema } from "../../../services/zero/src/schema";
import { trimSearchSeparators } from "../../../services/zero/src/search-words";
import type { BenchmarkHit, TaskHit } from "./search-v2-client";

type Publication = QueryResultType<typeof queries.search.benchmarks>[number];
type Task = QueryResultType<typeof queries.search.tasks>[number];
type WaitingStatus = "pending" | "unavailable" | "withdrawn";
export type RankedDisplay<Hit> = { status: WaitingStatus | "live"; items: Hit[] };

/** Open the current publications named by one ranked page. */
function openBenchmarks(zero: Zero<Schema>, ids: string): ZeroFileView {
  return zero.materialize(queries.search.benchmarks({ ids: ids.split(",") }), { ttl: ZERO_QUERY_TTL });
}

/** Open the visible tasks named by one ranked page. */
function openTasks(zero: Zero<Schema>, ids: string): ZeroFileView {
  return zero.materialize(queries.search.tasks({ ids: ids.split(",") }), { ttl: ZERO_QUERY_TTL });
}

/** Copy related rows and server names before the live view changes. */
function snapshot<Row extends Task | Publication>(row: Row): Row {
  const copy = { ...row, metrics: row.metrics && { ...row.metrics } };
  if ("mcps" in row && row.mcps) {
    return { ...copy, mcps: { ...row.mcps, names: [...row.mcps.names] } };
  }
  return copy;
}

/** Use only complete answers from the ranked viewer's current listener. */
function useRankedRows<Row extends Task | Publication>(
  viewer: string, ids: string[], open: typeof openTasks,
): Row[] | WaitingStatus {
  const { identity } = useIdentity();
  const mine = !!viewer && viewer === identity.userId;
  const rows = useZeroRows<Row>(ids.join(",") || undefined, open, snapshot, mine && ids.length > 0, {
    scopeToListener: true, fallbackOnDisconnect: true,
  });
  if (!mine || isZeroRevoked(rows)) return "withdrawn";
  if (!ids.length) return [];
  return rows ?? "unavailable";
}

/** Match the ranked projection's stripped optional text. */
function optionalText(value: string | null | undefined) {
  return (value && trimSearchSeparators(value)) || null;
}

/** Preserve null observations and zero scores in the HTTP hit shape. */
function empirical(row: NonNullable<Task["metrics"] | Publication["metrics"]>) {
  return {
    source: row.source, model_count: row.modelCount, strongest_score: row.strongestScore,
    weakest_score: row.weakestScore, mean_score: row.meanScore, difficulty_band: optionalText(row.difficultyBand),
    typical_runtime_sec: row.typicalRuntimeSec,
  };
}

/** Retain ranked counts and ordering while replacing the current publication's metrics. */
export function useZeroRankedBenchmarks(viewer: string, hits: readonly BenchmarkHit[]): RankedDisplay<BenchmarkHit> {
  const rows = useRankedRows<Publication>(viewer, hits.map(/** Requested publications. */ hit => hit.dataset_id), openBenchmarks);
  if (!Array.isArray(rows)) return { status: rows, items: [] };
  const byId = new Map(rows.map(/** Index by canonical ID. */ row => [row.datasetId, row]));
  const items: BenchmarkHit[] = [];
  for (const hit of hits) {
    const row = byId.get(hit.dataset_id.toLowerCase());
    if (!row?.isCurrent) continue;
    const metric = row.metrics;
    const summary = metric?.audience === "signed_in" && metric.datasetId === row.datasetId
      ? { ...empirical(metric), scored_task_count: metric.scoredTaskCount, total_task_count: metric.totalTaskCount }
      : null;
    items.push({ ...hit, empirical_metrics: summary });
  }
  return { status: items.length === hits.length ? "live" : "withdrawn", items };
}

/** Preserve server rank and timing while hydrating the exact visible task versions. */
export function useZeroRankedTasks(viewer: string, hits: readonly TaskHit[]): RankedDisplay<TaskHit> {
  const rows = useRankedRows<Task>(viewer, hits.map(/** Requested versions. */ hit => hit.task_id), openTasks);
  if (!Array.isArray(rows)) return { status: rows, items: [] };
  const byId = new Map(rows.map(/** Index by task ID. */ row => [row.taskId, row]));
  const items: TaskHit[] = [];
  for (const hit of hits) {
    const row = byId.get(hit.task_id.toLowerCase());
    if (!row || row.digest !== hit.digest) continue;
    const metric = row.metrics;
    const summary = metric?.audience === "signed_in" && metric.taskId === row.taskId && metric.digest === row.digest
      ? empirical(metric) : null;
    items.push({
      ...hit, name: row.name, title: row.title, declared_difficulty: optionalText(row.difficulty),
      mcps: row.mcps?.taskId === row.taskId && row.mcps.digest === row.digest ? [...row.mcps.names] : [],
      apps: [...new Set(row.appSlugs.map(trimSearchSeparators).filter(Boolean))], empirical_metrics: summary,
    });
  }
  return { status: items.length === hits.length ? "live" : "withdrawn", items };
}
