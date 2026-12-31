import Link from "next/link";

import { Chip } from "@/components/ui/chip";
import { Tile } from "@/components/ui/tile-grid";
import { cn, formatSeconds } from "@/lib/utils";

import { SearchMatchReasonBadge } from "./SearchMatchReasonBadge";
import type { TaskSearchHitView } from "./types";

/** Return empirical typical runtime first, falling back to the indexed median. */
function resolveRuntimeSeconds(hit: TaskSearchHitView): number | null {
  const empirical = hit.empirical_metrics?.typical_runtime_sec;
  if (typeof empirical === "number" && Number.isFinite(empirical) && empirical >= 0) {
    return empirical;
  }
  const median = hit.runtime?.median_seconds;
  if (typeof median === "number" && Number.isFinite(median) && median >= 0) {
    return median;
  }
  return null;
}

/** Format a normalized `[0, 1]` score as a concise percentage string. */
function formatPercent(score: number): string {
  return `${(score * 100).toFixed(1).replace(/\.0$/, "")}%`;
}

/** Build the empirical model-count and mean-score label when available. */
function empiricalSummaryText(hit: TaskSearchHitView): string | null {
  const metrics = hit.empirical_metrics;
  if (
    !metrics ||
    metrics.mean_score === null ||
    metrics.mean_score === undefined ||
    !Number.isFinite(metrics.mean_score)
  ) {
    return null;
  }
  const models = `${metrics.model_count} ${metrics.model_count === 1 ? "model" : "models"}`;
  return `${models} · ${formatPercent(metrics.mean_score)}`;
}

export interface TaskSearchResultCardProps {
  readonly hit: TaskSearchHitView;
  readonly benchmarkHref?: string;
  readonly taskHref?: string;
  readonly onSelectBenchmark?: (benchmarkId: string) => void;
  readonly className?: string;
}

/** Granular task search hit card with distinct declared and empirical difficulty badges. */
export function TaskSearchResultCard({
  hit,
  benchmarkHref,
  taskHref,
  onSelectBenchmark,
  className,
}: TaskSearchResultCardProps) {
  const heading = hit.title?.trim() || hit.name?.trim() || hit.task_id.slice(0, 8);
  const benchmarkLabel = hit.benchmark_name?.trim() || hit.benchmark_id?.trim() || null;
  const runtimeSeconds = resolveRuntimeSeconds(hit);
  const declaredDifficulty = hit.declared_difficulty?.trim() || null;
  const empiricalBand = hit.empirical_metrics?.difficulty_band?.trim() || null;
  const empiricalSummary = empiricalSummaryText(hit);
  const apps = hit.apps ?? [];
  const mcps = hit.mcps ?? [];

  return (
    <Tile className={cn("gap-2 p-3.5", className)}>
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0 flex-1 space-y-1">
          <h3 className="break-words text-[14px] font-semibold tracking-[-0.02em] text-text" title={heading}>
            {taskHref ? (
              <Link href={taskHref} prefetch={false} data-no-read-prefetch="" className="hover:text-accent">
                {heading}
              </Link>
            ) : (
              heading
            )}
          </h3>
          {benchmarkLabel ? (
            <div className="text-xs text-muted">
              {benchmarkHref ? (
                <Link href={benchmarkHref} prefetch={false} className="text-accent hover:underline">
                  {benchmarkLabel}
                </Link>
              ) : onSelectBenchmark && hit.benchmark_id ? (
                <button
                  type="button"
                  className="text-accent hover:underline"
                  onClick={() => onSelectBenchmark(hit.benchmark_id!)}
                >
                  {benchmarkLabel}
                </button>
              ) : (
                <span className="font-mono text-[11px] text-faint">{benchmarkLabel}</span>
              )}
            </div>
          ) : null}
        </div>
        <SearchMatchReasonBadge reason={hit.reason} />
      </div>

      {apps.length || mcps.length ? (
        <div className="flex flex-wrap items-center gap-1.5">
          {apps.map((app) => (
            <Chip key={`app-${app}`} tone="neutral" title={`App: ${app}`}>
              {app}
            </Chip>
          ))}
          {mcps.map((mcp) => (
            <Chip key={`mcp-${mcp}`} tone="tool" title={`Named MCP: ${mcp}`}>
              {mcp}
            </Chip>
          ))}
        </div>
      ) : null}

      {declaredDifficulty || empiricalBand || empiricalSummary || runtimeSeconds !== null ? (
        <div className="flex flex-wrap items-center gap-1.5 border-t border-border-soft pt-2 font-mono text-[11px]">
          {declaredDifficulty ? (
            <Chip tone="neutral">{`Declared: ${declaredDifficulty}`}</Chip>
          ) : null}
          {empiricalBand ? (
            <Chip tone="model">{`Empirical: ${empiricalBand}`}</Chip>
          ) : null}
          {empiricalSummary ? (
            <span className="text-muted">{empiricalSummary}</span>
          ) : null}
          {runtimeSeconds !== null ? (
            <span className="ml-auto text-faint">{`Runtime ${formatSeconds(runtimeSeconds)}`}</span>
          ) : null}
        </div>
      ) : null}
    </Tile>
  );
}
