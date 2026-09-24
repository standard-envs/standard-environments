"use client";

import Link from "next/link";
import { useState } from "react";

import { UnavailablePanel } from "@/components/unavailable-panel";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { WorkspaceHeader } from "@/components/workspace-header";
import { knownLicense, type DatasetSummary } from "@/data/dataset-client";
import { useDatasetFacets, useDatasets } from "@/data/hooks";
import { useRuns } from "@/data/runs-hooks";
import { useIdentity } from "@/lib/identity";

import { BenchmarkFilters, useBenchmarkFilters } from "./benchmark-filters";
import { CompletedRunsTable } from "./completed-runs-table";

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
  const { filters, update } = useBenchmarkFilters();
  const benchmarks = useDatasets(identity.userId, filters);
  const facets = useDatasetFacets(identity.userId, filters);
  const filtered = Boolean(filters.q || filters.domain?.length || filters.capability?.length || filters.category);
  const rows = benchmarks.data?.items;
  const derived = rows?.some((row) => row.derived) ?? false;

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        eyebrow="benchmark library"
        title="Choose the work that matters"
        description="Published benchmark suites, their sectors, task inventory, and live run history."
        spec="SPEC §8.4a"
        actions={
          <span className="font-mono text-[11px] text-faint">
            {benchmarks.data ? `${benchmarks.data.total} benchmarks${filtered ? " found" : ""}` : "—"}
          </span>
        }
      />

      <div className="mx-auto max-w-5xl p-5">
        <p className="max-w-2xl text-[13px] leading-relaxed text-muted">
          Every published benchmark. Open one to see its domain and capability breakdown and
          every task in it; open a task to see what it is comprised of and
          every run recorded against it.
        </p>

        <BenchmarkFilters filters={filters} update={update} facets={facets.data} facetsLoading={facets.isPending} />
        {facets.error ? <p role="alert" className="mt-3 text-xs text-err">Domain and capability options could not be loaded. <button type="button" className="underline" onClick={() => void facets.refetch()}>Retry</button></p> : null}

        {benchmarks.error ? (
          <p role="alert" className="mt-5 font-mono text-[11.5px] text-err">
            {benchmarks.error.message}
          </p>
        ) : !rows ? (
          <p className="mt-5 font-mono text-[11.5px] text-faint">loading…</p>
        ) : rows.length === 0 ? (
          <p className="mt-5 font-mono text-[11.5px] text-faint">
            {filtered ? "No benchmarks match these filters. Try a broader keyword or clear filters." : "No published benchmarks are visible."}
          </p>
        ) : (
          <div className="mt-5 flex flex-col gap-3">
            {rows.map((benchmark) => (
              <BenchmarkCard key={benchmark.id} benchmark={benchmark} />
            ))}
          </div>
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
  const displaySlug =
    basename.toLowerCase() === "lite" && name.includes("/")
      ? `${benchmark.org}-${basename}`
      : basename;
  const words = displaySlug.split(/[-_]+/).filter(Boolean);
  if (words.length === 0) return basename;
  return words
    .map((word) =>
      word.toLowerCase() === "aa"
        ? "AA"
        : word[0]!.toUpperCase() + word.slice(1),
    )
    .join(" ");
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
  const license = knownLicense(benchmark.licenseExpression);
  const [showLeaderboard, setShowLeaderboard] = useState(false);
  return (
    <article className="surface-card group relative overflow-hidden transition-all before:absolute before:inset-y-0 before:left-0 before:w-[3px] before:bg-gradient-to-b before:from-accent before:to-transparent hover:border-accent/55">
      <Link
        href={`/benchmarks/${encodeURIComponent(benchmark.id)}`}
        className="flex flex-col gap-2 p-5 pl-6 hover:bg-elev"
      >
      <div className="flex items-start justify-between gap-2">
        <h2 className="text-[16px] font-semibold tracking-[-0.02em] transition-colors group-hover:text-accent">
          {prettyBenchmarkName(benchmark)}
        </h2>
        <div className="flex items-center gap-1.5">
          {license ? <Chip tone="neutral">{license}</Chip> : null}
          {benchmark.derived ? <Chip tone="warn">derived</Chip> : null}
        </div>
      </div>

      <span className="block font-mono text-[11px] text-faint">
        {slugLine(benchmark)}
      </span>

      <span className="font-mono text-[11px] font-medium text-muted">
        {benchmark.matchingTaskCount != null ? `${benchmark.matchingTaskCount} matching tasks · ` : ""}{benchmark.taskCount} tasks{benchmark.matchingTaskCount != null ? " total" : ""}
      </span>

      <span className="font-mono text-[11px] font-medium text-accent">
        {benchmark.scoredRunCount} scored runs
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
      <button
        type="button"
        className="w-full border-t border-border-soft px-6 py-2 text-left font-mono text-[11px] font-medium text-accent hover:bg-elev"
        aria-expanded={showLeaderboard}
        onClick={() => setShowLeaderboard((shown) => !shown)}
      >
        {showLeaderboard ? "Hide leaderboard" : "Show leaderboard"}
      </button>
      {showLeaderboard ? (
        <BenchmarkLeaderboard datasetId={benchmark.id} />
      ) : null}
    </article>
  );
}

function BenchmarkLeaderboard({ datasetId }: { datasetId: string }) {
  const { identity } = useIdentity();
  const [offset, setOffset] = useState(0);
  const pageSize = 20;
  const runs = useRuns(identity.userId, {
    dataset: datasetId,
    gradedOnly: true,
    sort: "reward",
    order: "desc",
    limit: pageSize,
    offset,
  });
  if (runs.isPending) {
    return <p className="border-t border-border-soft px-6 py-4 font-mono text-[11px] text-faint">loading leaderboard…</p>;
  }
  if (runs.error) {
    return <p role="alert" className="border-t border-border-soft px-6 py-4 text-xs text-err">{runs.error.message}</p>;
  }
  if (!runs.data) {
    return <p className="border-t border-border-soft px-6 py-4 text-xs text-faint">Leaderboard unavailable.</p>;
  }
  const page = runs.data;
  if (page.total === 0) {
    return <p className="border-t border-border-soft px-6 py-4 text-xs text-faint">No completed graded runs yet.</p>;
  }
  const shown = page.items.length;
  const first = shown === 0 ? 0 : page.offset + 1;
  const last = page.offset + shown;
  const pageSummary = shown === 0
    ? `0 of ${page.total} completed graded runs`
    : `${first}–${last} of ${page.total} completed graded runs`;
  const unresolvedRuns = page.items.filter(
    (run) => (run.evaluationConfigurationUnresolvedCount ?? 0) > 0,
  );
  const otherRuns = page.items.filter(
    (run) => (run.evaluationConfigurationUnresolvedCount ?? 0) === 0,
  );
  return (
    <div className="border-t border-border-soft px-5 py-4 font-mono text-[11px]">
      <p className="mb-3 text-faint">
        Runs are ordered by best grade within each configuration status. Runs with unresolved configuration are shown separately and marked “Not comparable”.
      </p>
      {otherRuns.length > 0 ? (
        <section aria-label="Other completed graded runs" className="mb-4">
          <h3 className="mb-2 text-faint">Other completed graded runs</h3>
          <CompletedRunsTable
            runs={otherRuns}
            ariaLabel="Other completed graded runs"
            showTask
          />
        </section>
      ) : null}
      {unresolvedRuns.length > 0 ? (
        <section aria-label="Runs with unresolved configuration" className="mb-4">
          <h3 className="mb-2 text-faint">Runs with unresolved configuration — not comparable</h3>
          <CompletedRunsTable
            runs={unresolvedRuns}
            ariaLabel="Runs with unresolved configuration"
            showTask
          />
        </section>
      ) : null}
      <nav
        aria-label="Leaderboard pages"
        className="flex items-center justify-end gap-2 px-2 pt-3 font-mono text-[11px] text-faint"
      >
        <span>{pageSummary}</span>
        <Button
          size="sm"
          disabled={page.offset === 0}
          onClick={() => setOffset(Math.max(0, page.offset - page.limit))}
        >
          Previous
        </Button>
        <Button
          size="sm"
          disabled={shown === 0 || last >= page.total}
          onClick={() => setOffset(page.offset + page.limit)}
        >
          Next
        </Button>
      </nav>
    </div>
  );
}
