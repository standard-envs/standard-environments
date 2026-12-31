"use client";

import { BenchmarkFreshness } from "@/components/benchmark-freshness";
import { SearchMatchReasonBadge } from "@/components/search";
import { Chip } from "@/components/ui/chip";
import { Tile, TileGrid } from "@/components/ui/tile-grid";
import { ResultLine } from "@/components/result-line";
import { accessFailure } from "@/lib/benchmark-query";

import Link from "next/link";
import { useMemo, useState, useSyncExternalStore, type ReactNode } from "react";

import { BenchmarkSections } from "@/components/benchmark-sections";
import { UnavailablePanel } from "@/components/unavailable-panel";
import { Button } from "@/components/ui/button";
import { CappedChips } from "@/components/benchmark-card-parts";
import {
  DERIVED_CORPUS_ID,
  knownLicense,
  type DatasetSummary,
} from "@/data/dataset-client";
import {
  useDatasetFacets,
  useDatasets,
} from "@/data/hooks";
import { useRankedBenchmarkSearch } from "@/data/zero-ranked-search";
import type { RankedBenchmarkCard } from "@/data/zero-search-hydration";
import {
  buildTaskSearchHref,
  hasAnySearchV2Filter,
  shouldUseRankedBenchmarkSearch,
} from "@/data/search-v2-url";
import { prettyBenchmarkName } from "@/lib/benchmark-name";
import { useIdentity } from "@/lib/identity";
import { queryView, useMarkContent } from "@/lib/page-reads";

import { BenchmarkFilters, rankedFacetsToDatasetFacets, useBenchmarkFilters, type BenchmarkFacetOptions } from "./benchmark-filters";

import { CampaignStart, startableBenchmarks } from "./campaign-start";
import { RankedResults } from "./ranked-results";

/** No subscription: the address is read once, when the page opens. */
const noSubscription = () => () => undefined;

/** Whether the page was opened to start a campaign, as the Campaigns tab links it. */
const startLinked = () => new URLSearchParams(window.location.search).get("campaign") === "start";

/** Format one benchmark card's task count label for either ranked or legacy browse rows. */
function cardTaskCountLabel(
  benchmark: DatasetSummary,
  rankedHit: RankedBenchmarkCard | undefined,
  hasTaskFilter: boolean,
): string {
  if (rankedHit) {
    if (rankedHit.matching_task_count > 0 || hasTaskFilter) {
      return `${rankedHit.matching_task_count} matching of ${rankedHit.visible_member_count} tasks`;
    }
    return `${rankedHit.visible_member_count} tasks`;
  }
  const hasMatchingCount = benchmark.matchingTaskCount !== null && benchmark.matchingTaskCount !== undefined;
  if (hasMatchingCount) {
    return `${benchmark.matchingTaskCount} matching tasks · ${benchmark.taskCount} tasks total`;
  }
  return `${benchmark.taskCount} tasks`;
}

/** Browse the Library or rank its publications with Zero. */
export function BenchmarksIndex() {
  const { identity } = useIdentity();
  const { filters, urlState, update, updateUrlState, search } = useBenchmarkFilters();
  const rankedMode = shouldUseRankedBenchmarkSearch(urlState);
  const hasFilter = hasAnySearchV2Filter(urlState.filters);
  const ranked = useRankedBenchmarkSearch(identity.userId, urlState, rankedMode);
  const browse = useMemo(() => ({ ...filters, q: "" }), [filters]);
  const benchmarks = useDatasets(identity.userId, browse, !rankedMode);
  const facets = useDatasetFacets(identity.userId, browse, !rankedMode);
  const rankedFacets = useMemo(
    /** Map ranked facet counts to Library combobox options. */
    () => rankedFacetsToDatasetFacets(ranked.facets, urlState.filters.domain, urlState.filters.capability),
    [ranked.facets, urlState.filters.domain, urlState.filters.capability],
  );
  const activeFacets = rankedMode ? rankedFacets : facets.data;
  const facetsAccessFailed = rankedMode ? ranked.isUnavailable : accessFailure(facets.error) || accessFailure(benchmarks.error);
  const [retainedFacets, setRetainedFacets] = useState<{
    readonly userId: string;
    readonly facets: BenchmarkFacetOptions | undefined;
  }>({ userId: identity.userId, facets: undefined });
  if (
    retainedFacets.userId !== identity.userId ||
    (facetsAccessFailed && retainedFacets.facets !== undefined)
  ) {
    setRetainedFacets({ userId: identity.userId, facets: undefined });
  } else if (!facetsAccessFailed && activeFacets && retainedFacets.facets !== activeFacets) {
    setRetainedFacets({ userId: identity.userId, facets: activeFacets });
  }
  const displayedFacets = facetsAccessFailed
    ? undefined
    : (activeFacets ?? (retainedFacets.userId === identity.userId ? retainedFacets.facets : undefined));
  const displayedFacetsLoading = !displayedFacets && (rankedMode ? ranked.isPending : facets.isPending);
  const filtered = rankedMode || hasFilter;
  const rows = rankedMode ? ranked.items.map(/** Use the same summaries for campaigns and cards. */ hit => hit.benchmark) : benchmarks.data?.items;
  const total = rankedMode ? ranked.total : benchmarks.data?.total;
  const count = total === undefined ? undefined : `${total} benchmarks${filtered ? " found" : ""}`;
  const view = queryView(benchmarks, { keepsData: (error) => !accessFailure(error) });
  useMarkContent(rankedMode ? !ranked.isPending && !ranked.isUnavailable : view === "content");
  const derived = rows?.some((row) => row.derived) ?? false;
  const startable = startableBenchmarks(rows);
  const linkedStart = useSyncExternalStore(noSubscription, startLinked, () => false);
  const [startFor, setStartFor] = useState<string | null>(null);
  const [startClosed, setStartClosed] = useState(false);
  const [startLaunching, setStartLaunching] = useState(false);
  const startOpen = startFor !== null || (linkedStart && !startClosed);
  const canLoadMore = rankedMode && ranked.hasNextPage;

  let libraryBody: ReactNode;
  if (!rankedMode && view === "failed") {
    libraryBody = (
      <p role="alert" className="mt-5 font-mono text-[11.5px] text-err">
        {benchmarks.error?.message}
      </p>
    );
  } else if (!rows) {
    libraryBody = <p className="mt-5 font-mono text-[11.5px] text-faint">loading…</p>;
  } else if (rows.length === 0) {
    let emptyMessage = "No published benchmarks are visible.";
    if (canLoadMore) emptyMessage = "No visible benchmarks on loaded pages. Load more to check remaining results.";
    else if (filtered) emptyMessage = "No benchmarks match these filters. Try a broader keyword or clear filters.";
    libraryBody = <p className="mt-5 font-mono text-[11.5px] text-faint">{emptyMessage}</p>;
  } else {
    libraryBody = (
      <TileGrid className="mt-5">
        {rows.map(/** The hook returns each summary with its corresponding ranked evidence. */ (benchmark, index) => {
          const hit = rankedMode ? ranked.items[index] : undefined;
          return (
            <BenchmarkCard
              key={benchmark.id}
              benchmark={benchmark}
              rankedHit={hit}
              taskHref={hit?.matching_task_count ? buildTaskSearchHref(urlState, benchmark.id, search) : undefined}
              hasTaskFilter={hasFilter}
              onStartCampaign={setStartFor}
              startHeld={startLaunching}
            />
          );
        })}
      </TileGrid>
    );
  }

  return (
    <div className="h-full overflow-y-auto">
      <h1 className="sr-only">Benchmark Library</h1>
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
          <div className="flex flex-wrap items-center gap-3">
            <Button type="button" variant="primary" onClick={() => setStartFor("")}>Start A Campaign</Button>
            <BenchmarkSections current="library" search={search} />
          </div>
        )}

        <BenchmarkFilters
          filters={filters}
          update={update}
          facets={displayedFacets}
          facetsLoading={displayedFacetsLoading}
          advancedFilters={urlState.filters}
          rankedFacets={!rankedMode || facetsAccessFailed ? undefined : ranked.facets}
          onUpdateUrlState={updateUrlState}
        />
        {!rankedMode && facets.error ? <p role="alert" className="mt-3 text-xs text-err">Domain and capability options could not be loaded. <button type="button" className="underline" onClick={() => void facets.refetch()}>Retry</button></p> : null}

        {!rankedMode && view === "content" ? <LibraryResultLine query={benchmarks} count={count} /> : null}
        {rankedMode ? (
          <RankedResults ranked={ranked} label="Load more benchmarks">
            {count ? <ResultLine count={count} /> : null}
            {libraryBody}
          </RankedResults>
        ) : libraryBody}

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

/** Format `org/name · vVersion` without doubling an already-qualified name or blank org. */
function slugLine(benchmark: DatasetSummary): string {
  const qualified = benchmark.name.includes("/") || !benchmark.org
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

/** One benchmark's card: its summary, optional ranked badges, and Start A Campaign unless derived. */
function BenchmarkCard({
  benchmark,
  rankedHit,
  taskHref,
  hasTaskFilter = false,
  onStartCampaign,
  startHeld,
}: {
  benchmark: DatasetSummary;
  rankedHit?: RankedBenchmarkCard;
  taskHref?: string;
  hasTaskFilter?: boolean;
  onStartCampaign: (datasetId: string) => void;
  startHeld: boolean;
}) {
  const license = knownLicense(benchmark.licenseExpression);
  const canStart = benchmark.id !== DERIVED_CORPUS_ID && !benchmark.derived;
  const heading = prettyBenchmarkName(benchmark);
  const empiricalBand = rankedHit?.empirical_metrics?.difficulty_band;
  const taskCountLabel = cardTaskCountLabel(benchmark, rankedHit, hasTaskFilter);
  const chips = [
    ...(license ? [{ id: "license", label: license }] : []),
    ...(benchmark.derived ? [{ id: "derived", label: "derived", tone: "warn" as const }] : []),
  ];
  return (
    <Tile className="group relative overflow-hidden transition-all before:absolute before:inset-y-0 before:left-0 before:w-[3px] before:bg-gradient-to-b before:from-accent before:to-transparent hover:border-accent/55">
      {/* STA-290 (2026-12-02): compact cards, so the title, source line and description clip;
          each keeps its full text in its title. */}
      <Link
        prefetch={rankedHit ? false : undefined}
        href={`/benchmarks/${encodeURIComponent(benchmark.id)}`}
        className="flex flex-1 flex-col gap-1 p-3 pl-4 hover:bg-elev"
      >
      <div className="flex items-start justify-between gap-2">
        <h2 className="line-clamp-2 min-w-0 flex-1 break-words text-[14px] font-semibold tracking-[-0.02em] transition-colors group-hover:text-accent" title={heading}>
          {heading}
        </h2>
        {/* 2026-12-02 (STA-290): a 122-character license left the name 0px wide, so the chips take at most half the row. */}
        <div className="flex min-w-0 max-w-1/2 items-center gap-1.5">
          <CappedChips chips={chips} />
        </div>
      </div>

      <span className="block truncate font-mono text-[11px] text-faint" title={slugLine(benchmark)}>{slugLine(benchmark)}</span>

      {rankedHit ? (
        <div className="flex flex-wrap items-center gap-1.5">
          <SearchMatchReasonBadge reason={rankedHit.reason} />
          {empiricalBand ? <Chip tone="model">{`Empirical: ${empiricalBand}`}</Chip> : null}
        </div>
      ) : null}

      <div className="flex flex-wrap gap-x-3 font-mono text-[11px] font-medium">
        <span className="text-muted">
          {taskCountLabel}
        </span>
        <span className="text-accent">{benchmark.scoredRunCount} scored runs</span>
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
      {canStart || taskHref ? (
        <div className="flex flex-wrap items-center gap-2 border-t border-border-soft px-3 py-2 pl-4">
          {canStart ? (
            <Button type="button" size="sm" disabled={startHeld} onClick={() => onStartCampaign(benchmark.id)}>
              Start A Campaign
            </Button>
          ) : null}
          {taskHref && rankedHit ? (
            <Link prefetch={false} href={taskHref} className="text-xs font-medium text-accent hover:underline">
              View {rankedHit.matching_task_count} matching {rankedHit.matching_task_count === 1 ? "task" : "tasks"}
            </Link>
          ) : null}
        </div>
      ) : null}
    </Tile>
  );
}
