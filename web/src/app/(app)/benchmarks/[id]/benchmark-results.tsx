"use client";

/**
 * One benchmark's recorded runs (SPEC §8.4a/§8.4d).
 *
 * Grouped by task rather than listed flat, because the unit that teaches
 * anything is a task with several agents against it: one row per task shows
 * the cross-model spread that §8.4d turns into an attribution, and a flat
 * list of trials hides exactly that.
 *
 * This was `/bench`, a top-level page beside `/benchmarks`. It is the same
 * view, moved: "the bench should be nested inside the benchmark — every
 * benchmark should have that, you can run with whatever model you want,
 * that's the point of the benchmark" (principal ruling, 2026-08-26). A
 * cross-model spread is a fact about one benchmark's tasks, so it renders
 * under the benchmark that owns them and nowhere else.
 */

import Link from "next/link";

import { Chip } from "@/components/ui/chip";
import type { RealTrialIndexEntry } from "@/contracts";
import { GATE_CORPUS, listTaskGroups } from "@/data/real";
import { cn, formatDuration, formatUsd } from "@/lib/utils";

/**
 * `taskNames` is the benchmark's own membership — the qualified task names
 * its task list serves. `null` means the whole corpus, which is what the
 * derived corpus row already is. A benchmark that owns no trials — including
 * the empty set the detail page passes while membership is still loading —
 * renders the empty state rather than another benchmark's runs.
 */
export function BenchmarkResults({
  taskNames,
}: {
  taskNames: ReadonlySet<string> | null;
}) {
  const groups = listTaskGroups(taskNames);
  const trials = groups.flatMap((g) => g.trials);

  if (groups.length === 0) {
    return (
      <p className="p-4 font-mono text-[11.5px] text-faint">
        No runs recorded yet.
      </p>
    );
  }

  return (
    <div>
      <div className="mx-auto max-w-5xl p-4">
        <div className="flex items-center gap-2.5">
          <span className="section-label">runs</span>
          <Chip>SPEC §8.4d</Chip>
          <div className="flex-1" />
          <span className="font-mono text-[11px] text-faint">
            {groups.length} tasks · {trials.length} trials
          </span>
        </div>

        <p className="mt-3 max-w-2xl text-[13px] leading-relaxed text-muted">
          Real trials run through Harbor 0.21.0. Every task below was attempted by two agents,
          which is the minimum that lets a failure be attributed to the task rather than to the
          model. Open one to read the trajectory and the diagnostics beside it.
        </p>

        <p className="mt-2 max-w-2xl text-[12px] leading-relaxed text-faint">
          Gate coverage is thin and the page says so: {GATE_CORPUS.gateRowsNotRun} of{" "}
          {GATE_CORPUS.gateRowsTotal} validity-gate rows have never been checked, so most tasks
          show a ladder that has not run rather than one that failed.
        </p>

        <div className="mt-5 space-y-3">
          {groups.map((group) => (
            <section
              key={group.key}
              className="overflow-hidden rounded-[var(--radius-lg)] border border-border bg-panel"
            >
              <header className="flex flex-wrap items-center gap-2 border-b border-border-soft bg-elev px-3 py-2">
                <h2 className="font-mono text-[12.5px] font-medium">{group.taskName}</h2>
                <div className="flex-1" />
                {group.validityGate ? (
                  <Chip tone={group.validityGate.passed ? "ok" : "warn"}>
                    {group.validityGate.outcome.replace(/_/g, " ")}
                  </Chip>
                ) : (
                  <Chip>gate row unavailable</Chip>
                )}
                <Spread trials={group.trials} />
              </header>

              <ul>
                {group.trials.map((trial) => (
                  <TrialRow key={trial.id} trial={trial} />
                ))}
              </ul>
            </section>
          ))}
        </div>
      </div>
    </div>
  );
}

/**
 * The one-glance reason this task is worth opening.
 *
 * "Both agents failed" and "the agents split" are completely different
 * findings, and naming them here means the reader arrives at the diagnostics
 * page already asking the right question.
 */
function Spread({ trials }: { trials: readonly RealTrialIndexEntry[] }) {
  const scored = trials.filter((t) => t.reward !== null);
  if (scored.length < 2) return null;

  const passed = scored.filter((t) => (t.reward as number) >= 1).length;

  if (passed === 0) return <Chip tone="err">all agents failed</Chip>;
  if (passed === scored.length) return <Chip tone="ok">all agents passed</Chip>;
  return <Chip tone="accent">agents split</Chip>;
}

function TrialRow({ trial }: { trial: RealTrialIndexEntry }) {
  const wall =
    trial.startedAt && trial.finishedAt
      ? Date.parse(trial.finishedAt) - Date.parse(trial.startedAt)
      : null;

  return (
    <li className="border-b border-border-soft last:border-b-0">
      <Link
        href={`/bench/${trial.id}`}
        className="flex flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2.5 hover:bg-elev"
      >
        <span
          className={cn(
            "w-[42px] shrink-0 font-mono text-[13px] font-semibold",
            trial.reward === null ? "text-faint" : trial.reward >= 1 ? "text-ok" : "text-err",
          )}
        >
          {/* A void trial gets a dash, never a zero. */}
          {trial.reward === null ? "—" : trial.reward.toFixed(2)}
        </span>

        <span className="min-w-0 flex-1">
          <span className="block text-[12.5px]">{trial.agent}</span>
          <span className="block font-mono text-[10.5px] text-faint">
            {trial.model ?? "no model"} · {trial.stepCount} steps · {trial.toolCallCount} tool
            calls
            {wall !== null ? ` · ${formatDuration(wall)}` : ""}
          </span>
        </span>

        {trial.exceptionType ? <Chip tone="warn">{trial.exceptionType}</Chip> : null}

        <span className="shrink-0 font-mono text-[11px] text-muted">
          {trial.costUsd === null ? "—" : formatUsd(trial.costUsd)}
        </span>
      </Link>
    </li>
  );
}
