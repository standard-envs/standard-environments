"use client";

import { BUILDING_PAGE } from "@/data/custom-benchmark-leaderboard";
import { LeaderboardGrouping } from "@/components/leaderboard-model-groups";
import { effortLabel } from "@/lib/effort-label";

import { BenchmarkFreshness } from "@/components/benchmark-freshness";
import { accessFailure } from "@/lib/benchmark-query";

import { configurationModelLabel } from "@/lib/self-hosted";
import { leaderboardRetainedCostLabel } from "@/lib/retained-metrics";

import Link from "next/link";
import { useRef, useState, type ReactNode } from "react";

import { Button, buttonVariants } from "@/components/ui/button";
import { ColumnPicker } from "@/components/column-picker";
import { CountedLines } from "@/components/counted-lines";
import { FourRowScroll } from "@/components/four-row-scroll";
import { AnalyzeButton } from "@/components/analyze-control";
import { IncompleteRoundProgress, heldRound, progressActionKey } from "@/components/round-completion";
import { type DatasetLeaderboardProgress, type DatasetLeaderboardRow } from "@/data/dataset-client";
import { useDatasetLeaderboard } from "@/data/hooks";
import { capabilitiesFor, useIdentity } from "@/lib/identity";
import { useHiddenColumns } from "@/lib/leaderboard-columns";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { cn, formatSeconds, formatViewerDate } from "@/lib/utils";

import {
  attemptsCell,
  contributorLines,
  frozenSuffix,
  judgeLines,
  judgesText,
  optionsCell,
  optionsText,
} from "@/lib/leaderboard-format";
import { ScoresStatus } from "@/components/scores-status";

/** Let dataset setup editability govern personal settings; public edits still require an admin. */
export function BenchmarkLeaderboard({ datasetId }: { datasetId: string }) {
  const { identity } = useIdentity();
  return (
    <div className="border-t border-border-soft px-5 py-4 font-mono text-[11px]">
      <p className="mb-3 text-faint">
        Each completed round uses one score per task and ranks by its mean score.
      </p>
      <LeaderboardGrouping benchmarkId={datasetId} devUserId={identity.userId} ownerKind="dataset" isAdmin={capabilitiesFor(identity).isAdmin} standard={<CompleteSnapshotLeaderboard datasetId={datasetId} />} />
    </div>
  );
}

/** One leaderboard column: its picker id and heading, how a round fills its cell, and the cell's look. */
interface LeaderboardColumn {
  readonly id: string;
  readonly heading: string;
  readonly cell: (row: DatasetLeaderboardRow, canAnalyze: boolean) => ReactNode;
  readonly className?: string;
  readonly align?: "right";
  readonly title?: (row: DatasetLeaderboardRow) => string | undefined;
}

/** The completed-rounds table, left to right; the Columns picker lists these and hides them by id. */
const LEADERBOARD_COLUMNS: readonly LeaderboardColumn[] = [
  { id: "score", heading: "Mean score", align: "right", className: "font-medium text-ok", cell: /** The mean score to three decimals. */ (row) => row.score.toFixed(3) },
  {
    id: "model",
    heading: "Model",
    cell: /** The model with its quantization and frozen values. */ (row) => (
      <>
        {configurationModelLabel(row.configuration.modelProvider, row.configuration.modelName)}
        {row.configuration.modelQuantization ? ` · ${row.configuration.modelQuantization}` : ""}
        {frozenSuffix(row.configuration)}
      </>
    ),
  },
  { id: "harness", heading: "Harness", className: "whitespace-nowrap", cell: /** The harness and its version. */ (row) => `${row.configuration.harness} ${row.configuration.harnessVersion}` },
  { id: "reasoning", heading: "Reasoning", cell: /** The effort the run ran at. */ (row) => effortLabel(row.configuration) },
  {
    id: "judge",
    heading: "Judge",
    title: /** Every judge in full, with its tasks. */ (row) => judgesText(row.configuration.judges),
    cell: /** One short line per judge. */ (row) => <CountedLines lines={judgeLines(row.configuration.judges, row.taskCount)} />,
  },
  {
    id: "options",
    heading: "Options",
    title: /** Every option in full, when any is set. */ (row) => (Object.keys(row.configuration.agentOptions).length ? optionsText(row.configuration.agentOptions) : undefined),
    cell: /** The options the Reasoning cell does not already show. */ (row) => optionsCell(row.configuration.agentOptions, row.configuration),
  },
  { id: "round", heading: "Round", className: "text-faint", title: /** Why the number can change. */ () => "Recomputed from currently eligible trials", cell: /** The round's number. */ (row) => `#${row.roundNumber}` },
  { id: "contributors", heading: "Contributors", cell: /** One line per contributor. */ (row) => <CountedLines lines={contributorLines(row.contributors, row.taskCount)} /> },
  {
    id: "attempts",
    heading: "Attempts",
    align: "right",
    className: "whitespace-nowrap",
    cell: /** The attempt count, with a hover text for attempts beyond one per task. */ (row) => {
      const attempts = attemptsCell(row.attemptCount, row.taskCount);
      return <span title={attempts.title}>{attempts.text}</span>;
    },
  },
  {
    id: "evidence",
    heading: "Evidence",
    className: "min-w-56",
    cell: /** Whether the round is attested or imported, and how many tasks are on an older version. */ (row) => (
      <>
        {row.importedTaskCount === 0 ? "attested" : `${row.importedTaskCount}/${row.taskCount} imported`}
        {row.olderVersionTaskCount > 0 ? ` · ${row.olderVersionTaskCount}/${row.taskCount} on an older task version` : ""}
      </>
    ),
  },
  {
    id: "cost",
    heading: "Cost",
    align: "right",
    className: "whitespace-nowrap",
    // Tasks that reported cost, kept beside the label: a fully recorded total carries no "· partial",
    // so this suffix (like the time column's) is the only sign some tasks reported none.
    title: /** The pricing basis, else how many tasks reported cost. */ (row) => row.retainedMetrics?.pricing_basis ?? `${row.costCoveredTasks}/${row.taskCount} tasks reported cost`,
    cell: /** The total cost with the tasks that reported one. */ (row) => <>{leaderboardRetainedCostLabel(row.costUsd, row.retainedMetrics)} · {row.costCoveredTasks}/{row.taskCount}</>,
  },
  {
    id: "runtime",
    heading: "Runtime",
    align: "right",
    className: "whitespace-nowrap",
    title: /** How many tasks reported runtime. */ (row) => `${row.runtimeCoveredTasks}/${row.taskCount} tasks reported runtime`,
    cell: /** The total runtime with the tasks that reported one. */ (row) => <>{formatSeconds(row.runtimeSeconds)} · {row.runtimeCoveredTasks}/{row.taskCount}</>,
  },
  { id: "completed", heading: "Completed", className: "whitespace-nowrap", cell: /** The completion date in the viewer's format. */ (row) => formatViewerDate(row.completedAt) },
  {
    id: "analysis",
    heading: "Analysis",
    className: "whitespace-nowrap",
    cell: /** The analysis link, and the Analyze button for a viewer who may launch one. */ (row, canAnalyze) => {
      // With no analysis yet, the cell stays empty when Analyze is offered below and shows a dash otherwise.
      const noAnalysis = canAnalyze && row.roundId ? null : "—";
      return (
        <>
          {row.latestAnalysisId ? (
            <Link className={buttonVariants({ size: "sm" })} href={`/benchmarks/analyses/${row.latestAnalysisId}`}>
              View analysis
            </Link>
          ) : noAnalysis}
          {/* Only contributors and admins may launch a round analysis. */}
          {canAnalyze && row.roundId ? <AnalyzeButton target={{ kind: "round", roundId: row.roundId }} /> : null}
        </>
      );
    },
  },
];

/** The incomplete round the leaderboard shows, at its place among the incomplete rounds. */
interface ShownRound {
  readonly progress: DatasetLeaderboardProgress;
  readonly offset: number;
  readonly total: number;
}

/** A Library benchmark's completed rounds and its incomplete-round card, which keeps a held round wherever a re-read puts it. */
function CompleteSnapshotLeaderboard({ datasetId }: { datasetId: string }) {
  const { identity } = useIdentity();
  const canAnalyze = capabilitiesFor(identity).canWrite;
  const { hidden, toggle: toggleColumn } = useHiddenColumns(identity.userId);
  // Review finding (unticking every column leaves a blank table) shown invalid: the Columns button stays above it
  // reading "Columns (N hidden)" with every box re-tickable, and refusing the last tick or captioning the blank
  // table would add a refusal (Code rule 14) and a note about the page (UI rule 3).
  const columns = LEADERBOARD_COLUMNS.filter(/** Keep a column its viewer has not hidden. */ (column) => !hidden.includes(column.id));
  const [incompleteOffset, setIncompleteOffset] = useState(0);
  const [missingOffset, setMissingOffset] = useState(0);
  const [incompleteRoundKey, setIncompleteRoundKey] = useState<string | null>(null);
  // The round a Complete-round action holds; reads send its key, so a reorder still finds it.
  const [heldCopy, hold] = useState<ShownRound | null>(null);
  const pagedWhileHeld = useRef(false);
  const missingPageSize = 20;
  const leaderboard = useDatasetLeaderboard(datasetId, identity.userId, true, {
    limit: 500,
    offset: 0,
    incompleteOffset,
    missingLimit: missingPageSize,
    missingOffset,
    ...(heldCopy?.progress.roundKey ? { heldRound: heldCopy.progress.roundKey } : {}),
  }, true);
  const page = leaderboard.data;
  // The board is on screen once its read answered, not while it loads, builds or shows an access failure.
  useMarkContent(queryView(leaderboard, { keepsData: (error) => !accessFailure(error) }) === "content" && !!page && !page.building);
  const live: ShownRound[] = page?.nearestIncompleteRound
    ? [{ progress: page.nearestIncompleteRound, offset: page.incompleteRoundOffset, total: page.incompleteRoundTotal }]
    : [];
  const held = heldRound(live, heldCopy, (entry) => progressActionKey(entry.progress, entry.offset));
  const heldGone = held !== null && held.index < 0;
  const shownRound = held?.round ?? live[0];
  // Review finding (keyless round) shown invalid: this round comes from `progress_read`, which always sets
  // `round_key` (test_stored_dataset_leaderboard_read.py); only the group plan's progress is keyless.
  const returnedRoundKey = page?.nearestIncompleteRound
    ? progressActionKey(page.nearestIncompleteRound, page.incompleteRoundOffset)
    : null;
  // A wake that moves the held round updates heldCopy's offset, so Next and Cancel land where it was;
  // done while rendering, not in an effect, so it commits once and never paints a stale offset.
  if (
    page
    && held
    && !heldGone
    && heldCopy
    && shownRound
    && !leaderboard.progressPending
    && !leaderboard.progressPlaceholder
    && !leaderboard.progressError
    && shownRound.offset !== heldCopy.offset
  ) {
    hold(shownRound);
  }
  // Skipped while a round is held, and after release until the unheld page's own read answers,
  // since the held page in its place carries the held round's offset.
  if (page && !held && !leaderboard.progressPending && !leaderboard.progressPlaceholder && !leaderboard.progressError) {
    const offsetChanged = page.incompleteRoundOffset !== incompleteOffset;
    const roundChanged = incompleteRoundKey !== null && returnedRoundKey !== incompleteRoundKey;
    const progress = page.nearestIncompleteRound;
    const maxMissingOffset = progress && progress.missingTaskTotal > 0
      ? Math.floor((progress.missingTaskTotal - 1) / progress.missingTaskLimit)
        * progress.missingTaskLimit
      : 0;
    if (offsetChanged) setIncompleteOffset(page.incompleteRoundOffset);
    if (offsetChanged || roundChanged) setMissingOffset(0);
    else if (missingOffset > maxMissingOffset) setMissingOffset(maxMissingOffset);
    if (returnedRoundKey !== incompleteRoundKey) setIncompleteRoundKey(returnedRoundKey);
  }
  if (leaderboard.isPending) {
    return <p className="mb-4 py-3 text-faint">Loading leaderboard…</p>;
  }
  if (leaderboard.error && (!page || accessFailure(leaderboard.error))) {
    return (
      <div className="mb-4 py-3">
        <p role="alert" className="text-err">{leaderboard.error.message}</p>
        <Button type="button" size="sm" className="mt-2" onClick={() => void leaderboard.refetch()}>Try again</Button>
      </div>
    );
  }
  if (!page) {
    return <p className="mb-4 py-3 text-faint">Leaderboard unavailable.</p>;
  }
  if (page.building) {
    return <p role="status" className="mb-4 py-3 text-faint">{BUILDING_PAGE}</p>;
  }
  const shown = page.items.length;
  return (
    <>
      <section aria-label="Completed benchmark rounds" className="mb-6">
      <h3 className="mb-2 text-faint">Completed benchmark rounds</h3>
      <BenchmarkFreshness query={leaderboard} />
      <ScoresStatus updating={page.scoresUpdating ?? false} stale={page.scoresStale ?? false} />
      {shown > 0 ? (
        <div>
          {/* Review finding (no paging past the bound) shown invalid: the snapshot endpoint bounds this list at
              1,000 rounds, and paging past it needs its own read path. */}
          {shown < page.total ? (
            <p className="mb-2 text-faint">
              Showing the top {shown.toLocaleString()} of {page.total.toLocaleString()} completed rounds inline.
            </p>
          ) : null}
          <div className="mb-2 flex justify-end">
            <ColumnPicker columns={LEADERBOARD_COLUMNS} hidden={hidden} onToggle={toggleColumn} />
          </div>
          <div className="table-neutral overflow-hidden rounded-lg border border-border bg-panel">
          <FourRowScroll label="Benchmark leaderboard rounds">
          <table aria-label="Benchmark leaderboard" className="w-full text-left">
            <thead className="sticky top-0 z-10 bg-elev text-faint">
              <tr>
                {columns.map(/** One header cell per shown column. */ ({ id, heading, align }) => (
                  <th key={id} className={cn("whitespace-nowrap px-3 py-2 font-normal", align === "right" && "text-right")}>{heading}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {page.items.map((row, index) => (
                <tr key={row.roundId ?? `${row.configuration.digest}-${row.roundNumber}-${index}`} className="border-t border-border-soft hover:bg-elev" title={row.configuration.digest}>
                  {columns.map(/** One cell per shown column. */ ({ id, cell, className, align, title }) => (
                    <td key={id} title={title?.(row)} className={cn("px-3 py-2 align-top", align === "right" && "text-right tabular-nums", className)}>
                      {cell(row, canAnalyze)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
          </FourRowScroll>
          </div>
        </div>
      ) : (
        <p className="py-2 text-faint">No completed benchmark rounds yet.</p>
      )}
      </section>
      {leaderboard.progressPending && <p role="status">Loading round progress…</p>}
      {leaderboard.progressError && <p role="status">Could not refresh round progress. <Button type="button" size="sm" onClick={() => void leaderboard.refreshProgress()}>Retry progress</Button></p>}
      {shownRound ? (
        <IncompleteRoundProgress
          datasetId={datasetId}
          progress={shownRound.progress}
          incompleteRoundTotal={heldGone ? page.incompleteRoundTotal : shownRound.total}
          incompleteRoundOffset={heldGone && heldCopy ? heldCopy.offset : shownRound.offset}
          heldGone={heldGone}
          onIncompleteOffsetChange={(nextOffset) => {
            pagedWhileHeld.current = true;
            hold(null);
            setIncompleteOffset(nextOffset);
            setMissingOffset(0);
          }}
          onMissingOffsetChange={setMissingOffset}
          onBusyChange={(busy) => {
            if (busy) {
              pagedWhileHeld.current = false;
              hold(shownRound);
              return;
            }
            const paged = pagedWhileHeld.current;
            pagedWhileHeld.current = false;
            if (!paged && heldGone && heldCopy) {
              const targetOffset = Math.min(heldCopy.offset, Math.max(0, page.incompleteRoundTotal - 1));
              if (targetOffset !== incompleteOffset) {
                setIncompleteOffset(targetOffset);
                setMissingOffset(0);
              }
            }
            hold(null);
          }}
        />
      ) : null}
    </>
  );
}
