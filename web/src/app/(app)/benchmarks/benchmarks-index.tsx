"use client";

import Link from "next/link";
import { useMemo, useState } from "react";

import { UnavailablePanel } from "@/components/unavailable-panel";
import { Chip } from "@/components/ui/chip";
import { WorkspaceHeader } from "@/components/workspace-header";
import type { DatasetSummary } from "@/data/dataset-client";
import { useDatasets } from "@/data/hooks";
import { useIdentity } from "@/lib/identity";

/**
 * Benchmarks — the front door of the hierarchy. One card per BENCHMARK.
 *
 * This used to group by domain at the top level: every benchmark appeared
 * once per domain its tasks covered, next to a *global* domain tally
 * (`GET /tasks/facets?field=domain`) that had no idea which benchmark the row
 * was under. Pairing a global count against a per-benchmark row is how
 * "Investment Banking · 160" ended up next to a 14-task benchmark — the 160
 * belonged to whichever benchmark actually owned that domain, not the one on
 * screen. A taxonomy breakdown is a fact about one benchmark, so it now lives
 * one click away at `/benchmarks/[id]`, computed from that benchmark's own
 * tasks only.
 */
export function BenchmarksIndex() {
  const { identity } = useIdentity();
  const benchmarks = useDatasets(identity.userId);
  const derived = benchmarks.data?.some((row) => row.derived) ?? false;
  const rows = benchmarks.data;
  const [sort, setSort] = useState<"published" | "completed">("published");
  const sortedRows = useMemo(() => {
    if (!rows || sort === "published") return rows;
    return [...rows].sort((left, right) => {
      const completedOrder = right.completedRunCount - left.completedRunCount;
      if (completedOrder !== 0) return completedOrder;
      if (left.completedRunCount === 0) {
        const leftPublished = left.sourcePublishedAt
          ? Date.parse(left.sourcePublishedAt)
          : Number.NEGATIVE_INFINITY;
        const rightPublished = right.sourcePublishedAt
          ? Date.parse(right.sourcePublishedAt)
          : Number.NEGATIVE_INFINITY;
        const publishedOrder = rightPublished - leftPublished;
        if (publishedOrder !== 0) return publishedOrder;
      }
      return left.name.localeCompare(right.name);
    });
  }, [rows, sort]);

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        eyebrow="benchmark library"
        title="Choose the work that matters"
        description="Published benchmark suites, their sectors, task inventory, and live run history."
        spec="SPEC §8.4a"
        actions={
          <span className="font-mono text-[11px] text-faint">
            {rows ? `${rows.length} benchmarks` : "—"}
          </span>
        }
      />

      <div className="mx-auto max-w-5xl p-5">
        <p className="max-w-2xl text-[13px] leading-relaxed text-muted">
          Every published benchmark. Open one to see its domain and category breakdown and
          every task in it; open a task to see what it is comprised of and
          every run recorded against it.
        </p>

        {benchmarks.error ? (
          <p role="alert" className="mt-5 font-mono text-[11.5px] text-err">
            {benchmarks.error.message}
          </p>
        ) : !rows ? (
          <p className="mt-5 font-mono text-[11.5px] text-faint">loading…</p>
        ) : rows.length === 0 ? (
          <p className="mt-5 font-mono text-[11.5px] text-faint">
            No published benchmarks are visible.
          </p>
        ) : (
          <>
            <div className="mt-5 flex justify-end">
              <label className="flex items-center gap-2 font-mono text-[11px] text-faint">
                <span>sort</span>
                <select
                  aria-label="Sort benchmarks"
                  className="rounded-md border border-border bg-elev px-2 py-1 text-[11px] text-muted outline-none focus:border-accent"
                  value={sort}
                  onChange={(event) =>
                    setSort(event.target.value as "published" | "completed")
                  }
                >
                  <option value="published">Recently published</option>
                  <option value="completed">Most completed runs</option>
                </select>
              </label>
            </div>

            {/* A vertical list, not a card grid — benchmarks read as a catalog
                (principal, 2026-08-26), and one column stays scannable as the
                count grows. */}
            <div className="mt-3 flex flex-col gap-3">
              {sortedRows?.map((benchmark) => (
                <BenchmarkCard key={benchmark.id} benchmark={benchmark} />
              ))}
            </div>
          </>
        )}

        {derived ? (
          <UnavailablePanel endpoint="GET /datasets">
            The benchmark below is derived from the task index, so its name,
            version, licence, and source revision are blank. This endpoint would
            list the canonical publications themselves, provenance included.
          </UnavailablePanel>
        ) : null}
      </div>
    </div>
  );
}

/**
 * The live wire already qualifies `name` with its own org prefix — e.g.
 * `org: "gair"`, `name: "gair/agencybench"` — so the pretty name is derived
 * from the basename after the last `/`, never the whole qualified string
 * (which would title-case to something like "Gair/agencybench").
 *
 * "apex-agents/apex-agents" -> "Apex Agents". AgencyBench also keeps its
 * product spelling when an older publication identifies its edition as `lite`.
 */
function prettyBenchmarkName(benchmark: DatasetSummary): string {
  const { name } = benchmark;
  const basename = name.includes("/") ? name.slice(name.lastIndexOf("/") + 1) : name;
  if (
    benchmark.org.toLowerCase() === "gair" &&
    ["agencybench", "lite"].includes(basename.toLowerCase())
  ) {
    return "AgencyBench";
  }
  const words = basename.split(/[-_]+/).filter(Boolean);
  if (words.length === 0) return basename;
  return words.map((word) => word[0]!.toUpperCase() + word.slice(1)).join(" ");
}

/**
 * The source/name slug line. `name` is shown as-is when it is already
 * `org`-qualified (the live shape above) rather than prepending `org` a
 * second time, which would read "gair/gair/agencybench".
 */
function slugLine(benchmark: DatasetSummary): string {
  const qualified = benchmark.name.includes("/")
    ? benchmark.name
    : `${benchmark.org}/${benchmark.name}`;
  return benchmark.version ? `${qualified} · v${benchmark.version}` : qualified;
}

function publishedLine(value: string): string {
  const date = new Date(value);
  return `Published ${new Intl.DateTimeFormat("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  }).format(date)}`;
}

function BenchmarkCard({ benchmark }: { benchmark: DatasetSummary }) {
  return (
    <Link
      href={`/benchmarks/${encodeURIComponent(benchmark.id)}`}
      className="surface-card group relative flex flex-col gap-2 overflow-hidden p-5 pl-6 transition-all before:absolute before:inset-y-0 before:left-0 before:w-[3px] before:bg-gradient-to-b before:from-accent before:to-transparent hover:-translate-y-0.5 hover:border-accent/55 hover:bg-elev"
    >
      <div className="flex items-start justify-between gap-2">
        <h2 className="text-[16px] font-semibold tracking-[-0.02em] transition-colors group-hover:text-accent">
          {prettyBenchmarkName(benchmark)}
        </h2>
        {benchmark.derived ? <Chip tone="warn">derived</Chip> : null}
      </div>

      <span className="block font-mono text-[11px] text-faint">
        {slugLine(benchmark)}
      </span>

      <span className="font-mono text-[11px] font-medium text-muted">
        {benchmark.taskCount} tasks
      </span>

      <span className="font-mono text-[11px] font-medium text-accent">
        {benchmark.completedRunCount} completed runs
      </span>

      {benchmark.sourcePublishedAt ? (
        <span className="font-mono text-[10.5px] text-faint">
          {publishedLine(benchmark.sourcePublishedAt)}
        </span>
      ) : null}

      {benchmark.description ? (
        <p className="text-[12px] leading-relaxed text-muted">
          {benchmark.description}
        </p>
      ) : (
        <p className="text-[12px] italic text-faint">No description yet.</p>
      )}
    </Link>
  );
}
