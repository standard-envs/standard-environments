"use client";

import { configurationModelLabel } from "@/lib/self-hosted";
import { effortLabel } from "@/lib/effort-label";
import { retainedCostLabel, retainedTokenLabel } from "@/lib/retained-metrics";

import { RowLink } from "@/components/ui/row-link";

import { CountedLines } from "@/components/counted-lines";
import {
  frozenSuffix,
  judgeLines,
  judgesText,
  optionsCell,
  optionsText,
} from "@/lib/leaderboard-format";
import type { CustomBenchmarkRound } from "@/data/custom-benchmark-rounds-client";
import { useCustomBenchmarkRounds } from "@/data/custom-benchmarks-hooks";
import { ScoresStatus } from "@/components/scores-status";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { cn, formatSeconds, formatViewerDate } from "@/lib/utils";

const HEADINGS = [
  "Mean score",
  "Best grade",
  "Full marks",
  "Model",
  "Harness",
  "Reasoning",
  "Judge",
  "Options",
  "Round",
  "Tasks",
  "Attempts",
  "Tokens in",
  "Cache",
  "Tokens out",
  "Cost",
  "Cost / full-marks task",
  "Reward / $",
  "Wall time",
  "Retries",
  "Timeouts",
  "Errors",
  "Run group",
] as const;

/** A share as a whole percent, e.g. 0.333 -> "33%". */
function percent(share: number): string {
  return `${Math.round(share * 100)}%`;
}

/** The cells' coverage note: how many of the round's tasks reported the value. */
function coverage(reported: number, total: number): string {
  return `${reported}/${total}`;
}

/** The complete rows holding the top score of each run group and overall; ties share the mark. */
export function bestRounds(rounds: readonly CustomBenchmarkRound[]): {
  readonly overall: ReadonlySet<CustomBenchmarkRound>;
  readonly perGroup: ReadonlySet<CustomBenchmarkRound>;
} {
  const complete = rounds.filter((round) => round.complete);
  const groupTop = new Map<string, number>();
  for (const round of complete) {
    groupTop.set(round.groupId, Math.max(groupTop.get(round.groupId) ?? -Infinity, round.score));
  }
  const top = Math.max(...complete.map((round) => round.score));
  return {
    overall: new Set(complete.filter((round) => round.score === top)),
    perGroup: new Set(complete.filter((round) => round.score === groupTop.get(round.groupId))),
  };
}

/** A private benchmark's rounds: one row per run group, target configuration and attempt. */
export function CustomBenchmarkRounds({
  benchmarkId,
  devUserId,
}: {
  readonly benchmarkId: string;
  readonly devUserId: string;
}) {
  const rounds = useCustomBenchmarkRounds(devUserId, benchmarkId);
  useMarkContent(queryView(rounds) === "content");
  if (rounds.isPending) {
    return <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>;
  }
  if (rounds.error) {
    return (
      <p role="alert" className="p-4 font-mono text-[11.5px] text-err">
        {rounds.error.message}
      </p>
    );
  }
  const page = rounds.data;
  const failures = [...page.unattributedFailures].map(([groupId, failed]) => (
    <p key={groupId} className="mb-2 text-warn">
      {failed} failed trial{failed === 1 ? "" : "s"} in run group {groupId.slice(0, 8)}{" "}
      never resolved a configuration, so no row below counts them.
    </p>
  ));
  const status = <ScoresStatus updating={page.scoresUpdating} stale={page.scoresStale} />;
  if (page.items.length === 0) {
    return (
      <div className="p-4 font-mono text-[11.5px]">
        {status}
        {failures}
        <p className="text-faint">
          No scored runs yet. Launch this benchmark from the Tasks tab to compare targets here.
        </p>
      </div>
    );
  }
  const best = bestRounds(page.items);
  return (
    <section aria-label="Run scores" className="p-4 font-mono text-[11px]">
      <p className="mb-3 text-faint">
        One row per run group, target configuration and attempt. Full marks counts solved
        tasks: reward 1.0, or the dataset&apos;s own pass measure; a dash means no trial
        reported the value. Judge cost is not included in cost.
      </p>
      {status}
      {failures}
      <div className="overflow-x-auto">
        <table aria-label="Run scores" className="w-full text-left">
          <thead className="text-faint">
            <tr>
              {HEADINGS.map((heading) => (
                <th key={heading} className="px-2 py-1 font-normal">
                  {heading}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {page.items.map((round) => (
              <RoundRow
                key={`${round.groupId}-${round.configuration.digest}-${round.roundNumber}`}
                benchmarkId={benchmarkId}
                round={round}
                groupBest={best.perGroup.has(round)}
                overallBest={best.overall.has(round)}
              />
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

/** One round's row: its harness, model, score and when it ran. */
function RoundRow({
  benchmarkId,
  round,
  groupBest,
  overallBest,
}: {
  readonly benchmarkId: string;
  readonly round: CustomBenchmarkRound;
  readonly groupBest: boolean;
  readonly overallBest: boolean;
}) {
  const { configuration } = round;
  const tasks = coverage(round.coveredTasks, round.taskCount);
  // Tasks that reported cost, kept beside the label: a fully recorded total carries no "· partial",
  // so this suffix (like the time column's) is the only sign some tasks reported none.
  const costCoverage = coverage(round.costCoveredTasks, round.coveredTasks);
  const completeTokens = round.tokenCoveredTasks === round.coveredTasks;
  return (
    <tr
      className={cn("border-t border-border-soft", !round.complete && "opacity-70")}
      title={configuration.digest}
    >
      <td className="px-2 py-2 text-ok">
        {round.score.toFixed(3)}
        {overallBest ? " ★ best" : groupBest ? " ★" : ""}
      </td>
      <td className="px-2 py-2">{round.bestGrade.toFixed(3)}</td>
      <td className="px-2 py-2" title="Solved tasks: reward 1.0, or the dataset's pass measure">
        {round.fullMarksTasks}/{round.coveredTasks}
      </td>
      <td className="px-2 py-2">
        {configurationModelLabel(configuration.modelProvider, configuration.modelName)}
        {configuration.modelQuantization ? ` · ${configuration.modelQuantization}` : ""}
        {frozenSuffix(configuration)}
      </td>
      <td className="px-2 py-2">
        {configuration.harness} {configuration.harnessVersion}
      </td>
      <td className="px-2 py-2">{effortLabel(configuration)}</td>
      <td className="px-2 py-2" title={judgesText(configuration.judges)}>
        <CountedLines lines={judgeLines(configuration.judges, round.coveredTasks)} />
      </td>
      <td className="px-2 py-2" title={Object.keys(configuration.agentOptions).length ? optionsText(configuration.agentOptions) : undefined}>
        {optionsCell(configuration.agentOptions, configuration.reasoningEffort)}
      </td>
      <td className="px-2 py-2">#{round.roundNumber}</td>
      <td className="px-2 py-2" title={round.complete ? "Complete" : "In progress"}>
        {round.complete ? tasks : `${tasks} · in progress`}
      </td>
      <td className="px-2 py-2">{round.attemptCount}</td>
      <td className="px-2 py-2" title={`${coverage(round.tokenCoveredTasks, round.coveredTasks)} tasks reported tokens; includes cache`}>
        {retainedTokenLabel(completeTokens ? round.inputTokens : null, round.retainedMetrics, "prompt")}
      </td>
      <td className="px-2 py-2">
        {round.cacheRatio === null ? "—" : percent(round.cacheRatio)}
      </td>
      <td className="px-2 py-2">{retainedTokenLabel(completeTokens ? round.outputTokens : null, round.retainedMetrics, "completion")}</td>
      <td className="px-2 py-2" title={round.retainedMetrics?.pricing_basis ?? `${costCoverage} tasks reported cost`}>
        {retainedCostLabel(round.costUsd, round.retainedMetrics, "—")} · {costCoverage}
      </td>
      <td className="px-2 py-2">
        {round.costPerFullMarksTask === null ? "—" : `$${round.costPerFullMarksTask.toFixed(2)}`}
      </td>
      <td className="px-2 py-2">
        {round.rewardPerDollar === null ? "—" : round.rewardPerDollar.toFixed(2)}
      </td>
      <td className="px-2 py-2" title={`${coverage(round.runtimeCoveredTasks, round.coveredTasks)} tasks reported runtime`}>
        {formatSeconds(round.runtimeSeconds)}
      </td>
      <td className="px-2 py-2">{percent(round.retryRate)}</td>
      <td className="px-2 py-2">{percent(round.timeoutRate)}</td>
      <td className="px-2 py-2" title={`${round.errorTrials} failed trials`}>
        {percent(round.errorRate)}
      </td>
      <td className="whitespace-nowrap px-2 py-2">
        <RowLink
          className="text-accent underline-offset-2 hover:underline"
          href={`/benchmarks/custom/${benchmarkId}?view=runs&group=${round.groupId}`}
        >
          {formatViewerDate(round.groupSubmittedAt)}
        </RowLink>
      </td>
    </tr>
  );
}
