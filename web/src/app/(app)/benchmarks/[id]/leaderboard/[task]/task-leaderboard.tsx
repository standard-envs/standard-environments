"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";

import { listTaskGroups } from "@/data/real";

/**
 * The rolling leaderboard for one task (principal, 2026-08-26): every model
 * that has run it, ranked. "Rolling" because rank is recomputed from the
 * full trial record on every render — a new run reorders it immediately.
 *
 * Ranked by best reward, ties broken by most recent run, from the same
 * trial snapshot the Results view reads. When trials carry a dataset id on
 * the wire this swaps to a live query without changing shape.
 */
export function TaskLeaderboard({
  datasetId,
  taskName,
}: {
  datasetId: string;
  taskName: string;
}) {
  const router = useRouter();
  const group = listTaskGroups(null).find(
    (candidate) => candidate.taskName === taskName,
  );
  const byModel = new Map<
    string,
    {
      best: number;
      bestTrialId: string | null;
      runs: number;
      last: string;
      agents: Set<string>;
    }
  >();
  for (const trial of group?.trials ?? []) {
    /* A trial can predate model attribution; it still ranks, just labelled. */
    const model = trial.model ?? "(unattributed)";
    const entry = byModel.get(model) ?? {
      best: -Infinity,
      bestTrialId: null,
      runs: 0,
      last: "",
      agents: new Set<string>(),
    };
    if ((trial.reward ?? 0) >= entry.best || entry.bestTrialId === null) {
      entry.bestTrialId = trial.id;
    }
    entry.best = Math.max(entry.best, trial.reward ?? 0);
    entry.runs += 1;
    entry.agents.add(trial.agent);
    if ((trial.startedAt ?? "") > entry.last) entry.last = trial.startedAt ?? "";
    byModel.set(model, entry);
  }
  const ranked = [...byModel.entries()].sort(
    (a, b) => b[1].best - a[1].best || b[1].last.localeCompare(a[1].last),
  );

  return (
    <div className="h-full overflow-y-auto">
      <header className="flex h-[37px] items-center gap-2.5 border-b border-border bg-panel px-3.5">
        <Link
          href={`/benchmarks/${datasetId}`}
          className="section-label hover:text-muted"
        >
          Benchmark
        </Link>
        <span className="text-faint">/</span>
        <b className="font-mono text-[12.5px] font-medium">{taskName}</b>
        <span className="section-label">leaderboard</span>
      </header>

      {ranked.length === 0 ? (
        <p className="p-4 font-mono text-[11.5px] text-faint">
          No runs recorded for this task yet.
        </p>
      ) : (
        <table className="w-full border-collapse text-[12.5px]">
          <thead>
            <tr className="border-b border-border-soft text-left">
              {["#", "Model", "Best", "Runs", "Agents", "Last run"].map(
                (heading) => (
                  <th
                    key={heading}
                    className="section-label px-3.5 py-2 font-semibold"
                  >
                    {heading}
                  </th>
                ),
              )}
            </tr>
          </thead>
          <tbody>
            {ranked.map(([model, entry], index) => (
              <tr
                key={model}
                className="cursor-pointer border-b border-border-soft hover:bg-elev"
                title="Open this model's best run"
                onClick={() => {
                  if (entry.bestTrialId) {
                    router.push(`/bench/${entry.bestTrialId}`);
                  }
                }}
              >
                <td className="px-3.5 py-2 font-mono text-[11.5px] text-faint">
                  {index + 1}
                </td>
                <td className="px-3.5 py-2 font-mono text-[12.5px] font-medium">
                  {entry.bestTrialId ? (
                    <Link
                      href={`/bench/${entry.bestTrialId}`}
                      className="hover:underline"
                      onClick={(event) => event.stopPropagation()}
                    >
                      {model}
                    </Link>
                  ) : (
                    model
                  )}
                </td>
                <td
                  className={`px-3.5 py-2 font-mono text-[12px] ${
                    entry.best >= 0.8 ? "text-ok" : "text-warn"
                  }`}
                >
                  {entry.best.toFixed(2)}
                </td>
                <td className="px-3.5 py-2 font-mono text-[11.5px] text-muted">
                  {entry.runs}
                </td>
                <td className="px-3.5 py-2 font-mono text-[11.5px] text-muted">
                  {[...entry.agents].sort().join(", ")}
                </td>
                <td className="px-3.5 py-2 font-mono text-[11px] text-faint">
                  {entry.last.slice(0, 10)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}
