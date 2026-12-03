"use client";

import { BenchmarkFreshness } from "@/components/benchmark-freshness";
import { ResultLine } from "@/components/result-line";
import { accessFailure } from "@/lib/benchmark-cache/provider";

import Link from "next/link";
import { useMemo, useState, useSyncExternalStore } from "react";

import { BenchmarkSections } from "@/components/benchmark-sections";
import { UnavailablePanel } from "@/components/unavailable-panel";
import { Button } from "@/components/ui/button";
import { BENCHMARK_CARD_GRID, CappedChips } from "@/components/benchmark-card-parts";
import { WorkspaceHeader } from "@/components/workspace-header";
import {
  DERIVED_CORPUS_ID,
  knownLicense,
  type DatasetSummary,
} from "@/data/dataset-client";
import {
  useDatasetFacets,
  useDatasets,
} from "@/data/hooks";
import { prettyBenchmarkName } from "@/lib/benchmark-name";
import { useIdentity } from "@/lib/identity";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { cn } from "@/lib/utils";

import { BenchmarkFilters, useBenchmarkFilters } from "./benchmark-filters";

import { CampaignStart, startableBenchmarks } from "./campaign-start";

/** No subscription: the address is read once, when the page opens. */
const noSubscription = () => () => undefined;

/** Whether the page was opened to start a campaign, as the Campaigns tab links it. */
const startLinked = () => new URLSearchParams(window.location.search).get("campaign") === "start";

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
  const count = benchmarks.data ? `${benchmarks.data.total} benchmarks${filtered ? " found" : ""}` : undefined;
  // Review finding shown invalid: `page_load` times content on screen, so a failed list marks nothing, as on every page; the failure is in `api_request`'s status.
  const view = queryView(benchmarks, { keepsData: (error) => !accessFailure(error) });
  useMarkContent(view === "content");
  const derived = rows?.some((row) => row.derived) ?? false;
  const startable = useMemo(() => startableBenchmarks(rows), [rows]);
  const linkedStart = useSyncExternalStore(noSubscription, startLinked, () => false);
  const [startFor, setStartFor] = useState<string | null>(null);
  const [startClosed, setStartClosed] = useState(false);
  const [startLaunching, setStartLaunching] = useState(false);
  const startOpen = startFor !== null || (linkedStart && !startClosed);

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        title="Benchmark Library"
        description="Published benchmark suites, their sectors, task inventory, and live run history."
      />

      <div className="mx-auto max-w-5xl p-5">
        {startOpen ? (
          <CampaignStart
            key={startFor}
            benchmarks={startable}
            devUserId={identity.userId}
            initialSection="library"
            initialId={startFor ?? ""}
            launching={startLaunching}
            onLaunchingChange={setStartLaunching}
            onClose={() => {
              setStartFor(null);
              setStartClosed(true);
            }}
          />
        ) : (
          <div className="mt-3 flex flex-wrap items-center gap-3">
            <Button type="button" variant="primary" onClick={() => setStartFor("")}>Start A Campaign</Button>
            <BenchmarkSections current="library" />
          </div>
        )}

        <BenchmarkFilters filters={filters} update={update} facets={facets.data} facetsLoading={facets.isPending} />
        {facets.error ? <p role="alert" className="mt-3 text-xs text-err">Domain and capability options could not be loaded. <button type="button" className="underline" onClick={() => void facets.refetch()}>Retry</button></p> : null}

        {/* An empty answer is still content, so a search with no match says "0 benchmarks found". */}
        {view === "content" ? <LibraryResultLine query={benchmarks} count={count} /> : null}
        {view === "failed" ? (
          <p role="alert" className="mt-5 font-mono text-[11.5px] text-err">
            {benchmarks.error?.message}
          </p>
        ) : !rows ? (
          <p className="mt-5 font-mono text-[11.5px] text-faint">loading…</p>
        ) : rows.length === 0 ? (
          <p className="mt-5 font-mono text-[11.5px] text-faint">
            {filtered ? "No benchmarks match these filters. Try a broader keyword or clear filters." : "No published benchmarks are visible."}
          </p>
        ) : (
          <div className={cn(BENCHMARK_CARD_GRID, "mt-5")}>
            {rows.map((benchmark) => (
              <BenchmarkCard
                key={benchmark.id}
                benchmark={benchmark}
                onStartCampaign={setStartFor}
                startHeld={startLaunching}
              />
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

/** The Library's result line: the count alone on a live Zero read, with the update time and Refresh now on an API read. */
function LibraryResultLine({ query, count }: { query: ReturnType<typeof useDatasets>; count?: string }) {
  return query.fromZero ? <ResultLine count={count} /> : <BenchmarkFreshness query={query} count={count} />;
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

/** `Published Jun 18, 2026`, on the viewer's own calendar day; `timeZone` is for tests. */
export function publishedLine(value: string, timeZone?: string): string {
  const date = new Date(value);
  return `Published ${new Intl.DateTimeFormat("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone,
  }).format(date)}`;
}

/** One benchmark's card: its summary and Start A Campaign unless it is derived; a benchmark with a leaderboard shows it as a tab on its page. */
function BenchmarkCard({
  benchmark,
  onStartCampaign,
  startHeld,
}: {
  benchmark: DatasetSummary;
  onStartCampaign: (datasetId: string) => void;
  startHeld: boolean;
}) {
  const license = knownLicense(benchmark.licenseExpression);
  const hasMatchingCount = benchmark.matchingTaskCount !== null && benchmark.matchingTaskCount !== undefined;
  const chips = [
    ...(license ? [{ id: "license", label: license }] : []),
    ...(benchmark.derived ? [{ id: "derived", label: "derived", tone: "warn" as const }] : []),
  ];
  return (
    <article className="surface-card group relative flex flex-col overflow-hidden transition-all before:absolute before:inset-y-0 before:left-0 before:w-[3px] before:bg-gradient-to-b before:from-accent before:to-transparent hover:border-accent/55">
      {/* STA-290 (2026-12-02): compact cards three across, so the title, source line and description clip;
          each keeps its full text in its title. */}
      <Link
        href={`/benchmarks/${encodeURIComponent(benchmark.id)}`}
        className="flex flex-1 flex-col gap-1 p-3 pl-4 hover:bg-elev"
      >
      <div className="flex items-start justify-between gap-2">
        <h2 className="line-clamp-2 min-w-0 flex-1 break-words text-[14px] font-semibold tracking-[-0.02em] transition-colors group-hover:text-accent" title={prettyBenchmarkName(benchmark)}>
          {prettyBenchmarkName(benchmark)}
        </h2>
        {/* 2026-12-02 (STA-290): a 122-character license left the name 0px wide, so the chips take at most half the row. */}
        <div className="flex min-w-0 max-w-1/2 items-center gap-1.5">
          <CappedChips chips={chips} />
        </div>
      </div>

      <span className="block truncate font-mono text-[11px] text-faint" title={slugLine(benchmark)}>
        {slugLine(benchmark)}
      </span>

      <div className="flex flex-wrap gap-x-3 font-mono text-[11px] font-medium">
        <span className="text-muted">
          {hasMatchingCount ? `${benchmark.matchingTaskCount} matching tasks · ` : ""}{benchmark.taskCount} tasks{hasMatchingCount ? " total" : ""}
        </span>
        <span className="text-accent">
          {benchmark.scoredRunCount} scored runs
        </span>
      </div>

      {benchmark.sourcePublishedAt ? (
        <span className="font-mono text-[10.5px] text-faint">
          {publishedLine(benchmark.sourcePublishedAt)}
        </span>
      ) : null}

      {benchmark.description ? (
        <p className="line-clamp-2 text-[12px] leading-snug text-muted" title={benchmark.description}>
          {benchmark.description}
        </p>
      ) : (
        <p className="text-[12px] italic text-faint">No description yet.</p>
      )}
      </Link>
      {benchmark.id !== DERIVED_CORPUS_ID && !benchmark.derived ? (
        <div className="flex flex-wrap gap-2 border-t border-border-soft px-3 py-2 pl-4">
          <Button type="button" size="sm" disabled={startHeld} onClick={() => onStartCampaign(benchmark.id)}>
            Start A Campaign
          </Button>
        </div>
      ) : null}
    </article>
  );
}
