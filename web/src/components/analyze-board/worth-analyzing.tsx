"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";

import { AnalyzeButton } from "@/components/analyze-control";
import { analyzeBoardKey, boardSourceKey, fetchBoardNewTrials, type BoardSource } from "@/data/analyze-board";
import { issuesQuery, type ImprovementIssue } from "@/data/improvement-issues";
import type { BenchmarkSource } from "@/data/run-groups-client";
import { maskRefusedQueryResult, useObserveQueryRefusals } from "@/lib/zero-revocation-gate";

import { LaterLine } from "./later-values";
import { failedBy, fmt, say, type Model } from "./board-model";

/** How many tasks each run group's line names; the board's task charts hold the rest. */
const SHOWN_TASKS = 3;

/** One run group holding new trials: what the reader looks at first. */
export interface WorthRow {
  id: string;
  fresh: number;
  /** The tasks furthest under the field median, worst first: their score, the median and their open issues. */
  tasks: { task: string; mean: number; median: number; issues: number }[];
  agent: number;
  grader: number;
  system: number;
}

/** What each run group with a trial in *fresh* shows, the most new first, from the stored
 *  board's cells, field medians and outcomes and the reader's own open issues. */
export function worthRows(m: Model, fresh: ReadonlySet<string>, issues: readonly ImprovementIssue[]): WorthRow[] {
  const open = issues.filter((issue) => issue.state === "open");
  return m.order.flatMap((id) => {
    const held = (m.cfg[id].trial_ids ?? []).filter((trial) => fresh.has(trial)).length;
    if (!held) return [];
    const under = m.cells("reward", id).flatMap((cell) => {
      const median = m.taskField("reward", cell.task)?.median;
      return median != null && cell.mean < median
        ? [{ task: cell.task, mean: cell.mean, median, issues: open.filter((issue) => issue.tasks.includes(cell.task)).length }]
        : [];
    });
    /** How many of this run group's trials failed by *who*. */
    const count = (who: "agent" | "grader" | "system") => m.d.outcomes
      .filter((row) => row.config === id && failedBy(row) === who)
      .reduce((sum, row) => sum + row.trials, 0);
    return [{
      id, fresh: held,
      tasks: under.sort((a, b) => a.mean - a.median - (b.mean - b.median)).slice(0, SHOWN_TASKS),
      agent: count("agent"),
      grader: count("grader"),
      system: count("system"),
    }];
  }).sort((a, b) => b.fresh - a.fresh);
}

/** A score and its field median as printed, a decimal longer while they read alike (0.51 against 0.5125). */
function apart(mean: number, median: number): [string, string] {
  let [a, b] = [fmt("fraction", mean), fmt("fraction", median)];
  for (let d = 3; a === b && d <= 6; d++) [a, b] = [mean.toFixed(d), median.toFixed(d)];
  return [a, b];
}

/** One run group's line: its new trials, its worst tasks and its failures. */
function WorthLine({ m, row }: { m: Model; row: WorthRow }) {
  const failures = [row.agent ? `${row.agent} agent` : "", row.grader ? `${row.grader} grading` : "", row.system ? `${row.system} system` : ""].filter(Boolean).join(", ");
  return <li>
    <span className="font-medium">{m.label[row.id]}</span>
    <span className="text-muted"> · {row.fresh} new{failures ? ` · failed: ${failures}` : ""}</span>
    {row.tasks.length ? <ul className="ml-4 text-muted">{row.tasks.map((found) => { const [score, median] = apart(found.mean, found.median); return <li key={found.task}>
      {m.taskName(found.task)} scored <span className="font-mono">{score}</span>, field median <span className="font-mono">{median}</span>
      {found.issues ? ` · ${found.issues} open issue${found.issues === 1 ? "" : "s"}` : ""}
    </li>; })}</ul> : null}
  </li>;
}

/** The launch, then a link to what it started, because the server's repeat guard ends
 *  when the report files; each new read remounts this, so a failed run can be retried. */
// Review (PR 1373), kept: a remount shows its cached read until the refetch lands, so a click in
// those milliseconds after a report filed launches again. A read inside the 30-second stale window
// cannot hide a filing (71 filed analyses, the shortest 194 seconds), and the click asks for it.
function LaunchNew({ jobIds, trialIds }: { jobIds: readonly string[]; trialIds: readonly string[] }) {
  const [launched, setLaunched] = useState<string | null>(null);
  if (launched) return <Link href={`/benchmarks/analyses/${launched}`} className="font-mono text-[11px] text-accent underline">Launched analysis</Link>;
  return <AnalyzeButton
    target={{ kind: "jobs", jobIds: [...jobIds], trialIds: [...trialIds] }}
    onLaunched={(analysis) => setLaunched(analysis.analysisId)}
    label={`Analyze what is new (${trialIds.length} trial${trialIds.length === 1 ? "" : "s"})`} />;
}

/** The card saying what no report has read yet, where to look first, and a launch of the
 *  trials this reader may send; it shows nothing once everything has been analyzed. */
export function WorthAnalyzing({ model, board, source, computedAt, userId }: {
  model: Model; board: BoardSource; source: BenchmarkSource; computedAt: string; userId: string;
}) {
  const queryClient = useQueryClient();
  useObserveQueryRefusals();
  const read = useQuery({
    queryKey: [...analyzeBoardKey(userId, board.id), ...boardSourceKey(board), "new-trials", computedAt],
    queryFn: ({ signal }) => fetchBoardNewTrials(board, signal),
    // A filed report marks no board, so a reader who comes back reads the count again.
    refetchOnWindowFocus: true,
  });
  const trials = read.data?.trial_ids ?? [];
  // A stored board reaches people a private report does not, so issues come from the reader's own read.
  const issuesOptions = issuesQuery(userId, source, "", queryClient);
  const issues = maskRefusedQueryResult(queryClient, issuesOptions.queryKey, useQuery({ ...issuesOptions, enabled: trials.length > 0 }));
  if (read.isError) return <p className="text-sm text-muted">Could not read what is new.</p>;
  if (!read.data || !trials.length) return null;
  // An attempt a retry replaced is never offered here, so the total leaves it out too.
  // Review (#4328): a board stored before `replaced` never held those attempts in `trial_ids`,
  // so its total is right as well.
  const replaced = new Set(model.ids.flatMap((id) => model.cfg[id].replaced ?? []));
  const covered = new Set(model.ids.flatMap((id) => model.cfg[id].trial_ids ?? []).filter((id) => !replaced.has(id)));
  const rows = worthRows(model, new Set(trials), issues.data ?? []);
  return <section aria-label="Worth analyzing" className="space-y-2 rounded border border-border-soft bg-panel p-3">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <p className="text-sm"><span className="font-medium">Worth analyzing</span>
        <span className="text-muted"> · {trials.length} of the {covered.size} trials this board counts have no analysis yet</span></p>
      {read.data.launch_trial_ids.length
        ? <LaunchNew key={read.dataUpdatedAt} jobIds={read.data.launch_job_ids} trialIds={read.data.launch_trial_ids} />
        : null}
    </div>
    {rows.length ? <details className="text-sm">
      <summary>{say(model, `Where to look (${rows.length} run group${rows.length === 1 ? "" : "s"})`)}</summary>
      <ul className="mt-1 space-y-1">{rows.map((row) => <WorthLine key={row.id} m={model} row={row} />)}</ul>
      {model.hasValues ? null : <LaterLine name="task values" />}
    </details> : null}
  </section>;
}
