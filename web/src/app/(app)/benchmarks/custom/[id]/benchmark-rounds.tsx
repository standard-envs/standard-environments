"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  fetchBenchmarkRounds,
  type BenchmarkRound,
  type RoundColumn,
  type RoundJudge,
} from "@/data/custom-benchmarks-client";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import { rerunRunGroup } from "@/data/run-groups-client";
import { formatRelative } from "@/lib/utils";

/** A column's heading: harness, model and effort, the parts of its config that vary. */
function columnLabel(column: RoundColumn): string {
  return [column.harness, column.modelName, column.reasoningEffort].filter(Boolean).join(" · ");
}

/** A judge as one line; the judge is shown with each round, never part of its key. */
function judgeLabel(judge: RoundJudge | null): string {
  if (!judge) return "task default";
  return [judge.backend, judge.model, judge.effort].filter(Boolean).join(" · ");
}

/** A score to two places, or a dash when nothing scored. */
function score(value: number | null | undefined): string {
  return value === null || value === undefined ? "—" : value.toFixed(2);
}

/** A signed change from the compared round, or nothing when either side is missing. */
function Delta({ now, then }: { now: number | null | undefined; then: number | null | undefined }) {
  if (now === null || now === undefined || then === null || then === undefined) return null;
  const change = now - then;
  if (Math.abs(change) < 0.005) return <span className="ml-1 text-faint">±0</span>;
  return (
    <span className={change > 0 ? "ml-1 text-ok" : "ml-1 text-err"}>
      {change > 0 ? "+" : "−"}
      {Math.abs(change).toFixed(2)}
    </span>
  );
}

/** A custom benchmark's rounds: one column per target config, one row per task, the
 * best marked, and the same configs lined up against an earlier round. */
export function BenchmarkRounds({
  benchmarkId,
  devUserId,
}: {
  benchmarkId: string;
  devUserId: string;
}) {
  const queryClient = useQueryClient();
  const queryKey = [...customBenchmarkKeys.detail(devUserId, benchmarkId), "rounds"];
  const rounds = useQuery({
    queryKey,
    queryFn: ({ signal }) => fetchBenchmarkRounds(benchmarkId, signal),
  });
  const [picked, setPicked] = useState<string>();
  const [against, setAgainst] = useState<string>();
  const rerunKey = useRef<string | undefined>(undefined);
  const rerun = useMutation({
    mutationFn: (groupId: string) =>
      rerunRunGroup(groupId, (rerunKey.current ??= `rerun:${groupId}:${crypto.randomUUID()}`)),
    onSuccess: async () => {
      rerunKey.current = undefined;
      await Promise.all([
        queryClient.invalidateQueries({ queryKey }),
        queryClient.invalidateQueries({ queryKey: ["run-groups", devUserId] }),
      ]);
    },
  });

  if (rounds.isPending) return <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>;
  if (rounds.error)
    return (
      <p role="alert" className="p-4 font-mono text-[11.5px] text-err">
        Could not load the rounds: {rounds.error.message}{" "}
        <button type="button" className="underline" onClick={() => void rounds.refetch()}>
          Retry
        </button>
      </p>
    );
  const all = rounds.data;
  if (all.length === 0)
    return (
      <p className="p-4 font-mono text-[11.5px] text-faint">
        No runs over this benchmark yet. Select tasks and configure a run to start one.
      </p>
    );
  const current = all.find((round) => round.groupId === picked) ?? all[0]!;
  const index = all.indexOf(current);
  // The round before this one, unless the reader picked another or none.
  const compared =
    against === "none"
      ? undefined
      : (all.find((round) => round.groupId === against) ?? all[index + 1]);
  const judges = [...new Set(current.columns.map((column) => judgeLabel(column.judge)))];
  const best = current.columns.filter((column) => column.best);

  return (
    <section aria-label="Rounds" className="grid gap-3 p-4">
      <div className="flex flex-wrap items-center gap-3 font-mono text-[11.5px]">
        <label className="flex items-center gap-1.5">
          <span className="section-label">round</span>
          <select
            aria-label="Round"
            className="input"
            value={current.groupId}
            onChange={(event) => setPicked(event.target.value)}
          >
            {all.map((round, at) => (
              <option key={round.groupId} value={round.groupId}>
                {roundName(round, all.length - at)}
              </option>
            ))}
          </select>
        </label>
        <label className="flex items-center gap-1.5">
          <span className="section-label">compare with</span>
          <select
            aria-label="Compare with"
            className="input"
            value={compared?.groupId ?? "none"}
            onChange={(event) => setAgainst(event.target.value)}
          >
            <option value="none">nothing</option>
            {all
              .filter((round) => round.groupId !== current.groupId)
              .map((round) => (
                <option key={round.groupId} value={round.groupId}>
                  {roundName(round, all.length - all.indexOf(round))}
                </option>
              ))}
          </select>
        </label>
        <span className="text-muted">judged by {judges.join("; ") || "—"}</span>
        <Button
          size="sm"
          disabled={rerun.isPending}
          onClick={() => rerun.mutate(current.groupId)}
          title="Runs this round's launch again, every target, on each task's current version."
        >
          {rerun.isPending ? "Starting…" : "Run again"}
        </Button>
        {rerun.error ? (
          <span role="alert" className="text-err">
            {rerun.error.message}
          </span>
        ) : rerun.isSuccess ? (
          <span role="status" className="text-ok">
            Started a new round; it shows here as its trials score.
          </span>
        ) : null}
      </div>
      {best.length > 0 ? (
        <p className="font-mono text-[12px]">
          <span className="section-label">best overall</span>{" "}
          {best.map((column) => `${columnLabel(column)} (${score(column.meanReward)})`).join(", ")}
        </p>
      ) : null}
      <RoundTable round={current} compared={compared} />
    </section>
  );
}

/** A round's name in the picker: its number, oldest first, and when it ran. */
function roundName(round: BenchmarkRound, number: number): string {
  return `Round ${number} · ${formatRelative(round.createdAt)}`;
}

/** One round's grid, each cell beside the compared round's same config and task. */
function RoundTable({ round, compared }: { round: BenchmarkRound; compared?: BenchmarkRound }) {
  const cell = (source: BenchmarkRound | undefined, key: string, digest: string) =>
    source?.cells.find((entry) => entry.taskKey === key && entry.configDigest === digest);
  const earlierColumn = (digest: string) =>
    compared?.columns.find((column) => column.configDigest === digest);
  return (
    <div className="surface-card overflow-x-auto">
      <table aria-label="Round scores" className="w-full border-collapse text-[12.5px]">
        <thead>
          <tr className="border-b border-border-soft text-left">
            <th className="section-label px-3.5 py-2 font-semibold">Task</th>
            {round.columns.map((column) => (
              <th
                key={column.configDigest}
                className="section-label px-3.5 py-2 font-semibold"
                title={`${column.configDigest}\njudge: ${judgeLabel(column.judge)}`}
              >
                {columnLabel(column)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {round.tasks.map((task) => {
            const earlier = compared?.tasks.find((entry) => entry.key === task.key);
            const changed = earlier !== undefined && earlier.digest !== task.digest;
            return (
              <tr key={task.key} className="border-b border-border-soft">
                <td className="px-3.5 py-2.5 font-mono text-[12px]">
                  {task.key}
                  <span className="ml-2 text-[10.5px] text-faint">v{task.version}</span>
                  {changed ? (
                    <span className="ml-1 text-[10.5px] text-warn">changed from v{earlier.version}</span>
                  ) : null}
                </td>
                {round.columns.map((column) => {
                  const now = cell(round, task.key, column.configDigest);
                  const then = cell(compared, task.key, column.configDigest);
                  return (
                    <td
                      key={column.configDigest}
                      className={
                        now?.best
                          ? "bg-accent-dim px-3.5 py-2.5 font-mono font-semibold text-accent"
                          : "px-3.5 py-2.5 font-mono text-muted"
                      }
                      aria-label={now?.best ? "best for this task" : undefined}
                      title={now ? `${now.trialCount} scored trial${now.trialCount === 1 ? "" : "s"}` : undefined}
                    >
                      {score(now?.meanReward)}
                      <Delta now={now?.meanReward} then={then?.meanReward} />
                    </td>
                  );
                })}
              </tr>
            );
          })}
          <tr className="bg-elev/60">
            <td className="section-label px-3.5 py-2.5">Mean reward</td>
            {round.columns.map((column) => (
              <td
                key={column.configDigest}
                className={
                  column.best
                    ? "bg-accent-dim px-3.5 py-2.5 font-mono font-semibold text-accent"
                    : "px-3.5 py-2.5 font-mono"
                }
                aria-label={column.best ? "best overall" : undefined}
              >
                {score(column.meanReward)}
                <Delta now={column.meanReward} then={earlierColumn(column.configDigest)?.meanReward} />
              </td>
            ))}
          </tr>
        </tbody>
      </table>
    </div>
  );
}
