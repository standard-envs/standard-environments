"use client";

import Link from "next/link";
import { useTaxonomyLabels } from "@/components/custom-benchmark-cards";
import type { QaBenchmarkList } from "@/data/task-qa-client";

/** Words for a list's life; the agent asks for the go in the chat, not on the card. */
const STATUS: Record<string, string> = {
  proposed: "Waiting for your go",
  building: "Building",
  built: "Built",
  replaced: "Replaced by a later list",
};

/** The taxonomy fields a build writes, in the card's words; tags show as stored. */
const FIELDS = [
  ["Domains", "domain_keys"],
  ["Capabilities", "capability_keys"],
  ["Environments", "environment_keys"],
] as const;

/** The list a builder chat showed, with how far its build got. */
export function BenchmarkPicksCard({ list, builtBenchmarkId }: {
  list: QaBenchmarkList;
  /** The session's live benchmark; another id or none means this list's was deleted. */
  builtBenchmarkId?: string | null;
}) {
  const deleted = Boolean(list.build.benchmark_id) && list.build.benchmark_id !== builtBenchmarkId;
  const label = useTaxonomyLabels();
  return (
    <section aria-label={`Benchmark list: ${list.benchmark.name}`} className="space-y-3 rounded border border-border-soft p-3 text-sm">
      <header className="space-y-1">
        <h3 className="font-semibold">{list.benchmark.name} · {deleted ? "Benchmark deleted" : STATUS[list.status] ?? list.status}</h3>
        <p className="text-muted">{list.benchmark.description}</p>
        {FIELDS.map(([name, field]) => (list.benchmark[field].length ? (
          <p key={field} className="text-muted">{name}: {list.benchmark[field].map(label).join(", ")}</p>
        ) : null))}
        {list.benchmark.tags.length ? <p className="text-muted">Tags: {list.benchmark.tags.join(", ")}</p> : null}
      </header>
      <ol className="space-y-2">
        {list.picks.map((pick) => {
          const state = list.build.picks?.[pick.task_id];
          const progress = state?.status ?? (list.status === "building" ? "queued" : null);
          return (
            <li key={pick.task_id}>
              <span className="font-medium">{pick.name}</span>
              <span className="text-muted"> · {pick.benchmark}{progress ? ` · ${progress}` : ""}</span>
              <p>{pick.reason}</p>
              {pick.required_keys.length ? <p className="text-muted">Needs {pick.required_keys.join(", ")}</p> : null}
              {state?.detail ? <p className="text-muted">{state.detail}</p> : null}
              {state?.successor ? <p className="text-muted">Replaced by {state.successor}</p> : null}
            </li>
          );
        })}
      </ol>
      {list.keep.length ? (
        <div>
          <p className="font-medium">Stays in the benchmark</p>
          <ul>{list.keep.map((item) => <li key={item.task_id}>{item.name}</li>)}</ul>
        </div>
      ) : null}
      {list.status === "built" && !deleted && list.build.benchmark_id ? (
        <Link className="text-accent underline underline-offset-2" href={`/benchmarks/custom/${list.build.benchmark_id}`}>
          Open benchmark
        </Link>
      ) : null}
    </section>
  );
}
