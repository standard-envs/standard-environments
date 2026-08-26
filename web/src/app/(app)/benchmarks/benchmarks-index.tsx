"use client";

import Link from "next/link";

import { UnavailablePanel } from "@/components/unavailable-panel";
import { Chip } from "@/components/ui/chip";
import type { DatasetSummary, SectorFacet } from "@/data/dataset-client";
import { useDatasets, useSectorFacets } from "@/data/hooks";
import { useIdentity } from "@/lib/identity";

/**
 * Benchmarks by sector — the front door of the hierarchy.
 *
 * A sector is `tasks.domain`: APEX's vertical ("Investment Banking"), promoted
 * by the ingest and filterable server-side. Nothing is invented client-side;
 * this counts a column that already exists.
 *
 * One benchmark's tasks span many sectors, so a benchmark appears under every
 * sector it covers, with the count of *its* tasks there. That generalises: a
 * second benchmark joins whichever sectors its own tasks cover.
 *
 * The section shape — a bordered panel, an `bg-elev` header, a list beneath —
 * is `bench-index.tsx`'s, deliberately, because that is the surface this
 * extends.
 */
export function BenchmarksIndex() {
  const { identity } = useIdentity();
  const benchmarks = useDatasets(identity.userId);
  const sectors = useSectorFacets(identity.userId);
  const derived = benchmarks.data?.some((row) => row.derived) ?? false;
  const error = benchmarks.error ?? sectors.error;
  // Bound once so both queries narrow together; TypeScript cannot follow the
  // narrowing through two independent `.data` reads.
  const facets = sectors.data;
  const rows = benchmarks.data;

  return (
    <div className="h-full overflow-y-auto">
      <header className="sticky top-0 z-10 flex h-[37px] items-center gap-2.5 border-b border-border bg-panel px-3.5">
        <span className="section-label">benchmarks</span>
        <Chip>SPEC §8.4a</Chip>
        <div className="flex-1" />
        <span className="font-mono text-[11px] text-faint">
          {facets && rows
            ? `${facets.items.length} sectors · ${rows.length} benchmarks · ${facets.total} tasks`
            : "—"}
        </span>
      </header>

      <div className="mx-auto max-w-5xl p-4">
        <p className="max-w-2xl text-[13px] leading-relaxed text-muted">
          Every published benchmark, grouped by the sector its tasks belong to.
          Open a sector&apos;s benchmark to see all of its tasks; open a task to
          see what it is comprised of and every run recorded against it.
        </p>

        <p className="mt-2 max-w-2xl text-[12px] leading-relaxed text-faint">
          {/* The brief asks for "top or most popular". Say what the ranking is
              actually measuring rather than implying a popularity signal the
              API cannot serve yet. */}
          Ranked within each sector by task count. Run counts are not the rank
          key yet: <code>GET /trials</code> lists only the caller&apos;s own
          trials, so no viewer can count how often a benchmark has been run.
        </p>

        {error ? (
          <p role="alert" className="mt-5 font-mono text-[11.5px] text-err">
            {error.message}
          </p>
        ) : !facets || !rows ? (
          <p className="mt-5 font-mono text-[11.5px] text-faint">loading…</p>
        ) : facets.items.length === 0 ? (
          <p className="mt-5 font-mono text-[11.5px] text-faint">
            No published benchmarks are visible.
          </p>
        ) : (
          <div className="mt-5 space-y-3">
            {facets.items.map((sector) => (
              <SectorSection
                key={sector.sector}
                sector={sector}
                benchmarks={rows}
              />
            ))}
          </div>
        )}

        {facets?.truncated ? (
          <p className="mt-3 font-mono text-[11px] text-warn">
            Sector tally is partial — the corpus walk hit its page cap.
          </p>
        ) : null}

        {facets?.derived ? (
          <UnavailablePanel endpoint="GET /tasks/facets?field=domain">
            Sectors above were tallied by walking the corpus rather than served
            as facets. The values are exact — they are the same{" "}
            <code>tasks.domain</code> the filter uses — but it costs one request
            per 200 tasks.
          </UnavailablePanel>
        ) : null}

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

function SectorSection({
  sector,
  benchmarks,
}: {
  sector: SectorFacet;
  benchmarks: readonly DatasetSummary[];
}) {
  return (
    <section className="overflow-hidden rounded-[var(--radius-lg)] border border-border bg-panel">
      <header className="flex flex-wrap items-center gap-2 border-b border-border-soft bg-elev px-3 py-2">
        <h2 className="text-[12.5px] font-medium">{sector.sector}</h2>
        <div className="flex-1" />
        <span className="font-mono text-[11px] text-faint">
          {sector.taskCount} tasks
        </span>
      </header>

      <ul>
        {benchmarks.map((benchmark) => (
          <li
            key={benchmark.id}
            className="border-b border-border-soft last:border-b-0"
          >
            <Link
              href={`/benchmarks/${encodeURIComponent(benchmark.id)}?sector=${encodeURIComponent(sector.sector)}`}
              className="flex flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2.5 hover:bg-elev"
            >
              <span className="min-w-0 flex-1">
                <span className="block font-mono text-[12.5px] font-medium">
                  <span className="text-faint">{benchmark.org}/</span>
                  {benchmark.name}
                </span>
                <span className="block font-mono text-[10.5px] text-faint">
                  {benchmark.version ? `v${benchmark.version} · ` : ""}
                  {benchmark.taskCount} tasks in the benchmark
                  {benchmark.licenseExpression
                    ? ` · ${benchmark.licenseExpression}`
                    : ""}
                </span>
              </span>
              {benchmark.derived ? <Chip tone="warn">derived</Chip> : null}
              <span className="shrink-0 font-mono text-[11px] text-muted">
                {sector.taskCount} here
              </span>
            </Link>
          </li>
        ))}
      </ul>
    </section>
  );
}
