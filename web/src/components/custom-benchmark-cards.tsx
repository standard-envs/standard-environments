"use client";

import Link from "next/link";

import { AnalyzeBenchmark } from "@/components/analyze-control";
import { Chip } from "@/components/ui/chip";
import type { CustomBenchmark } from "@/data/custom-benchmarks-client";
import { useTaxonomyRegistry } from "@/data/custom-benchmarks-hooks";

/** Registry labels by key, so a card shows words rather than keys. */
export function useTaxonomyLabels(): (key: string) => string {
  const registry = useTaxonomyRegistry();
  const labels = new Map(
    registry.data?.axes.flatMap((axis) => axis.terms.map((term) => [term.key, term.label])),
  );
  return (key) => labels.get(key) ?? key;
}

/** Links to the caller's custom benchmarks, each with its task count, primary taxonomy
 *  and an Analyze button for its newest finished run. */
export function CustomBenchmarkCards({
  benchmarks,
}: {
  benchmarks: readonly CustomBenchmark[];
}) {
  const label = useTaxonomyLabels();
  return (
    <ul className="grid gap-2 p-3 sm:grid-cols-2 lg:grid-cols-3">
      {benchmarks.map((benchmark) => (
        <li key={benchmark.benchmarkId} className="flex flex-col gap-1">
          <Link
            href={`/benchmarks/custom/${benchmark.benchmarkId}`}
            className="flex flex-col gap-1 rounded-xl border border-border-soft bg-panel px-3 py-2.5 transition-all hover:-translate-y-px hover:border-accent/45 hover:bg-elev"
          >
            <span className="flex items-center gap-2">
              <span className="text-[13px] font-medium">{benchmark.name}</span>
              <Chip>private</Chip>
            </span>
            <span className="font-mono text-[11px] text-muted">
              {benchmark.taskCount} {benchmark.taskCount === 1 ? "task" : "tasks"}
              {benchmark.domainKeys[0] ? ` · ${label(benchmark.domainKeys[0])}` : ""}
              {benchmark.capabilityKeys[0] ? ` · ${label(benchmark.capabilityKeys[0])}` : ""}
            </span>
            {benchmark.description ? (
              <span className="truncate text-[12px] text-muted">{benchmark.description}</span>
            ) : null}
          </Link>
          {/* Outside the link: a button may not sit inside an anchor. */}
          <AnalyzeBenchmark benchmarkId={benchmark.benchmarkId} />
        </li>
      ))}
    </ul>
  );
}
