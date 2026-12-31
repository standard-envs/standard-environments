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
import { isSearchUnavailableError, type BenchmarkHit } from "@/data/search-v2-client";
import { useRankedBenchmarkSearch } from "@/data/search-v2-hooks";
import {
  buildTaskSearchHref,
  hasAdvancedSearchV2Filters,
  hasAnySearchV2Filter,
  shouldUseRankedBenchmarkSearch,
} from "@/data/search-v2-url";
import { useZeroRankedBenchmarks } from "@/data/search-v2-zero";
import { prettyBenchmarkName } from "@/lib/benchmark-name";
import { useIdentity } from "@/lib/identity";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { useZeroConnection } from "@/lib/zero-connection";
import { useZeroReadClient, useZeroReadRevokedAt } from "@/lib/zero-reads";

import { BenchmarkFilters, rankedFacetsToDatasetFacets, useBenchmarkFilters, type BenchmarkFacetOptions } from "./benchmark-filters";

import { CampaignStart, startableBenchmarks } from "./campaign-start";

/** Shared empty hit slice passed to `useZeroRankedBenchmarks` when ranked Zero display is inactive. */
const EMPTY_BENCHMARK_HITS: readonly BenchmarkHit[] = [];

/** No subscription: the address is read once, when the page opens. */
const noSubscription = () => () => undefined;

/** Whether the page was opened to start a campaign, as the Campaigns tab links it. */
const startLinked = () => new URLSearchParams(window.location.search).get("campaign") === "start";

/** Hydrate one Search v2 benchmark hit from the Zero catalog map, marking placeholders when absent. */
function hydrateBenchmarkHit(hit: BenchmarkHit, entry?: DatasetSummary): {
  readonly benchmark: DatasetSummary;
  readonly hydrated: boolean;
} {
  if (entry) return { benchmark: { ...entry, matchingTaskCount: hit.matching_task_count }, hydrated: true };
  return {
    hydrated: false,
    benchmark: {
      id: hit.dataset_id,
      org: "",
      name: hit.dataset_id,
      version: null,
      taskCount: hit.visible_member_count,
      scoredRunCount: 0,
      matchingTaskCount: hit.matching_task_count,
      licenseExpression: null,
      sourceRevision: null,
      description: null,
      sourcePublishedAt: null,
      derived: false,
    },
  };
}

/** Format the Library result count label for either browse or ranked Search v2 mode. */
function libraryCountLabel(
  legacyActive: boolean,
  filtered: boolean,
  legacyTotal: number | undefined,
  rankedTotal: number | undefined,
): string | undefined {
  if (legacyActive) {
    if (legacyTotal === undefined) return undefined;
    return `${legacyTotal} benchmarks${filtered ? " found" : ""}`;
  }
  if (rankedTotal === undefined) return undefined;
  return `${rankedTotal} benchmarks found`;
}

/** Format one benchmark card's task count label for either ranked or legacy browse rows. */
function cardTaskCountLabel(
  benchmark: DatasetSummary,
  rankedHit: BenchmarkHit | undefined,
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

/** Benchmarks Library page switching between live Zero browsing and ranked Search v2. */
export function BenchmarksIndex() {
  const { identity } = useIdentity();
  const { filters, urlState, update, updateUrlState, search } = useBenchmarkFilters();
  const rankedMode = shouldUseRankedBenchmarkSearch(urlState);
  const advancedFilters = hasAdvancedSearchV2Filters(urlState.filters);
  const hasFilter = hasAnySearchV2Filter(urlState.filters);
  const signedIn = Boolean(identity.userId);
  const zeroClient = useZeroReadClient();
  const zeroConnection = useZeroConnection(zeroClient);
  const zeroRevokedAt = useZeroReadRevokedAt();
  const zeroConnected =
    Boolean(zeroClient) &&
    (zeroConnection.connected || zeroClient?.connection.state.current.name === "connected") &&
    zeroRevokedAt === undefined;
  const ranked = useRankedBenchmarkSearch(identity.userId, urlState, rankedMode, signedIn && zeroConnected);
  const fallbackToLegacy = rankedMode && ranked.isUnavailable && !advancedFilters;
  const legacyActive = !rankedMode || fallbackToLegacy;
  const zeroRankedActive = signedIn && rankedMode && !fallbackToLegacy && ranked.items.length > 0;
  const zeroRanked = useZeroRankedBenchmarks(
    signedIn ? identity.userId : "",
    zeroRankedActive ? ranked.items : EMPTY_BENCHMARK_HITS,
  );
  const zeroRankedPending = zeroRankedActive && zeroRanked.status === "pending";
  const zeroRankedWithdrawn = zeroRankedActive && zeroRanked.status === "withdrawn";
  let displayedRankedHits: readonly BenchmarkHit[] | undefined;
  if (ranked.data && !zeroRankedPending) {
    displayedRankedHits = zeroRankedActive && (zeroRanked.status === "live" || zeroRankedWithdrawn)
      ? zeroRanked.items
      : ranked.items;
  }
  let displayedRankedTotal: number | undefined;
  if (ranked.data && !zeroRankedPending) {
    if (zeroRankedWithdrawn) {
      displayedRankedTotal = ranked.hasNextPage ? undefined : zeroRanked.items.length;
    } else {
      displayedRankedTotal = ranked.data.total;
    }
  }
  const benchmarks = useDatasets(identity.userId, filters, legacyActive);
  const facets = useDatasetFacets(identity.userId, filters, legacyActive);
  const catalogEnabled = rankedMode && !fallbackToLegacy && ranked.items.length > 0;
  const catalog = useDatasets(identity.userId, {}, catalogEnabled);
  // Review finding shown invalid (PRRT_kwDOT8sw5c7KvdQx): wait for pending catalog hydration so
  // ranked cards never flash raw dataset UUIDs before titles load (round-1 class 34, e026e9f1e);
  // signed-in viewers resolve catalog from Zero in O(1), and catalog errors show safe ID fallbacks.
  const catalogPending =
    catalogEnabled && (displayedRankedHits?.length ?? ranked.items.length) > 0 && !catalog.data && !catalog.error;
  const catalogById = useMemo(
    /** Index unfiltered catalog summaries by dataset ID for O(1) ranked hit hydration. */
    () => new Map((catalog.data?.items ?? []).map(/** Pair each dataset ID with its summary. */ (item) => [item.id, item])),
    [catalog.data?.items],
  );
  const rankedFacets = useMemo(
    /** Map Search v2 facet counts to Library combobox options. */
    () => rankedFacetsToDatasetFacets(ranked.facets, urlState.filters.domain, urlState.filters.capability),
    [ranked.facets, urlState.filters.domain, urlState.filters.capability],
  );
  const activeFacets = legacyActive ? facets.data : rankedFacets;
  const facetsAccessFailed =
    accessFailure(facets.error) ||
    accessFailure(benchmarks.error) ||
    ranked.isUnauthorized ||
    accessFailure(catalog.error);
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
  const displayedFacetsLoading = !displayedFacets && (legacyActive ? facets.isPending : ranked.isPending);
  const rankedRows = useMemo(
    /** Hydrate displayed Search v2 hits in strict server relevance order. */
    () => (displayedRankedHits
      ? displayedRankedHits.map(/** Pair each hit with its hydrated summary and status. */ (hit) => ({ hit, ...hydrateBenchmarkHit(hit, catalogById.get(hit.dataset_id)) }))
      : undefined),
    [displayedRankedHits, catalogById],
  );
  const filtered = Boolean(urlState.q || hasFilter);
  const rankedWaiting = zeroRankedPending || catalogPending;
  const visibleRankedRows = rankedWaiting
    ? undefined
    : rankedRows?.map(/** Extract hydrated summary rows. */ (entry) => entry.benchmark);
  const rows = legacyActive ? benchmarks.data?.items : visibleRankedRows;
  const count = libraryCountLabel(legacyActive, filtered, benchmarks.data?.total, displayedRankedTotal);
  // Review finding shown invalid: `page_load` times content on screen, so a failed list marks nothing, as on every page; the failure is in `api_request`'s status.
  const rankedView = rankedWaiting
    ? "loading"
    : queryView(ranked, { keepsData: (error) => !accessFailure(error) && !isSearchUnavailableError(error) });
  const view = legacyActive
    ? queryView(benchmarks, { keepsData: (error) => !accessFailure(error) })
    : rankedView;
  useMarkContent(view === "content");
  const derived = rows?.some((row) => row.derived) ?? false;
  const startableRows = useMemo(
    /** Restrict campaign targets to hydrated summaries so unhydrated placeholders are never offered. */
    () => (legacyActive ? benchmarks.data?.items : rankedRows?.filter(/** Keep hydrated summaries only. */ (entry) => entry.hydrated).map(/** Extract the summary. */ (entry) => entry.benchmark)),
    [legacyActive, benchmarks.data?.items, rankedRows],
  );
  const startable = useMemo(() => startableBenchmarks(startableRows), [startableRows]);
  const linkedStart = useSyncExternalStore(noSubscription, startLinked, () => false);
  const [startFor, setStartFor] = useState<string | null>(null);
  const [startClosed, setStartClosed] = useState(false);
  const [startLaunching, setStartLaunching] = useState(false);
  const startOpen = startFor !== null || (linkedStart && !startClosed);
  const hardUnavailable = rankedMode && ranked.isUnavailable && advancedFilters;
  const canLoadMore = !legacyActive && ranked.hasNextPage;
  const loadMoreButton = canLoadMore ? (
    <div className="mt-5 flex justify-center">
      <Button
        type="button"
        variant="default"
        disabled={ranked.isFetchingNextPage}
        onClick={() => void ranked.fetchNextPage()}
      >
        {ranked.isFetchingNextPage ? "Loading…" : "Load more benchmarks"}
      </Button>
    </div>
  ) : null;

  let libraryBody: ReactNode;
  if (hardUnavailable) {
    libraryBody = (
      <div role="alert" className="mt-5 flex flex-wrap items-center justify-between gap-2 rounded-md border border-err bg-err-dim px-3 py-2 text-xs text-err">
        <span>Ranked search is temporarily unavailable. Advanced filters require the search index.</span>
        <div className="flex flex-wrap items-center gap-3">
          <button type="button" className="font-medium text-accent underline" onClick={() => void ranked.refetch()}>Retry</button>
          <button
            type="button"
            className="font-medium text-accent underline"
            onClick={() => updateUrlState({
              filters: {
                appSlug: [],
                mcp: [],
                difficulty: [],
                empiricalDifficulty: [],
                minRuntimeSec: null,
                maxRuntimeSec: null,
              },
            })}
          >
            Clear advanced filters
          </button>
        </div>
      </div>
    );
  } else if (view === "failed") {
    libraryBody = (
      <p role="alert" className="mt-5 font-mono text-[11.5px] text-err">
        {legacyActive ? benchmarks.error?.message : ranked.error?.message}
      </p>
    );
  } else if (!rows) {
    libraryBody = <p className="mt-5 font-mono text-[11.5px] text-faint">loading…</p>;
  } else if (rows.length === 0) {
    let emptyMessage = "No published benchmarks are visible.";
    if (canLoadMore) emptyMessage = "No visible benchmarks on loaded pages. Load more to check remaining results.";
    else if (filtered) emptyMessage = "No benchmarks match these filters. Try a broader keyword or clear filters.";
    libraryBody = (
      <>
        <p className="mt-5 font-mono text-[11.5px] text-faint">{emptyMessage}</p>
        {loadMoreButton}
      </>
    );
  } else {
    libraryBody = (
      <>
        <TileGrid className="mt-5">
          {legacyActive
            ? rows.map((benchmark) => (
              <BenchmarkCard
                key={benchmark.id}
                benchmark={benchmark}
                onStartCampaign={setStartFor}
                startHeld={startLaunching}
              />
            ))
            : rankedRows!.map(({ hit, benchmark, hydrated }) => (
              <BenchmarkCard
                key={hit.dataset_id}
                benchmark={benchmark}
                rankedHit={hit}
                taskHref={hit.matching_task_count > 0 ? buildTaskSearchHref(urlState, hit.dataset_id, search) : undefined}
                hydrated={hydrated}
                hasTaskFilter={hasFilter}
                onStartCampaign={setStartFor}
                startHeld={startLaunching}
              />
            ))}
        </TileGrid>
        {loadMoreButton}
      </>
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
          rankedFacets={legacyActive || facetsAccessFailed ? undefined : ranked.facets}
          onUpdateUrlState={updateUrlState}
        />
        {legacyActive && facets.error ? <p role="alert" className="mt-3 text-xs text-err">Domain and capability options could not be loaded. <button type="button" className="underline" onClick={() => void facets.refetch()}>Retry</button></p> : null}

        {fallbackToLegacy ? (
          <div role="status" className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-md border border-warn bg-warn-dim px-3 py-2 text-xs text-warn">
            <span>Ranked search is temporarily unavailable. Showing standard catalog matching.</span>
            <button type="button" className="font-medium text-accent underline" onClick={() => void ranked.refetch()}>Retry</button>
          </div>
        ) : null}

        {!legacyActive && ranked.cursorResetNotice ? (
          <div role="status" className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-md border border-warn bg-warn-dim px-3 py-2 text-xs text-warn">
            <span>Results updated; restarted from page 1.</span>
            <button type="button" className="font-medium text-accent underline" onClick={ranked.dismissCursorResetNotice}>Dismiss</button>
          </div>
        ) : null}

        {!legacyActive && ranked.error && ranked.data && !ranked.isUnauthorized && !ranked.isUnavailable ? (
          <p role="alert" className="mt-3 text-xs text-err">
            {ranked.error.message}{" "}
            <button type="button" className="text-accent underline" onClick={() => void ranked.refetch()}>Retry</button>
          </p>
        ) : null}

        {!legacyActive && catalog.error && (displayedRankedHits?.length ?? 0) > 0 ? (
          <p role="alert" className="mt-3 text-xs text-err">
            Benchmark metadata could not be loaded.{" "}
            <button type="button" className="text-accent underline" onClick={() => void catalog.refetch()}>Retry</button>
          </p>
        ) : null}

        {/* An empty answer is still content, so a search with no match says "0 benchmarks found". */}
        {view === "content" && legacyActive ? <LibraryResultLine query={benchmarks} count={count} /> : null}
        {view === "content" && !legacyActive ? <ResultLine count={count} /> : null}
        {libraryBody}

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

/** One benchmark's card: its summary, optional ranked badges, and Start A Campaign unless derived or unhydrated. */
function BenchmarkCard({
  benchmark,
  rankedHit,
  taskHref,
  hydrated = true,
  hasTaskFilter = false,
  onStartCampaign,
  startHeld,
}: {
  benchmark: DatasetSummary;
  rankedHit?: BenchmarkHit;
  taskHref?: string;
  hydrated?: boolean;
  hasTaskFilter?: boolean;
  onStartCampaign: (datasetId: string) => void;
  startHeld: boolean;
}) {
  const license = knownLicense(benchmark.licenseExpression);
  const canStart = hydrated && benchmark.id !== DERIVED_CORPUS_ID && !benchmark.derived;
  const heading = !hydrated ? benchmark.id : prettyBenchmarkName(benchmark);
  const empiricalBand = rankedHit?.empirical_metrics?.difficulty_band;
  const taskCountLabel = cardTaskCountLabel(benchmark, rankedHit, hasTaskFilter);
  const chips = [
    ...(license ? [{ id: "license", label: license }] : []),
    ...(benchmark.derived ? [{ id: "derived", label: "derived", tone: "warn" as const }] : []),
  ];
  let descriptionNode: ReactNode = null;
  if (hydrated) {
    descriptionNode = benchmark.description ? (
      <p className="line-clamp-2 text-[12px] leading-snug text-muted" title={benchmark.description}>
        {benchmark.description}
      </p>
    ) : (
      <p className="text-[12px] italic text-faint">No description yet.</p>
    );
  }
  return (
    <Tile className="group relative overflow-hidden transition-all before:absolute before:inset-y-0 before:left-0 before:w-[3px] before:bg-gradient-to-b before:from-accent before:to-transparent hover:border-accent/55">
      {/* STA-290 (2026-12-02): compact cards, so the title, source line and description clip;
          each keeps its full text in its title. */}
      <Link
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

      {hydrated ? (
        <span className="block truncate font-mono text-[11px] text-faint" title={slugLine(benchmark)}>
          {slugLine(benchmark)}
        </span>
      ) : null}

      {rankedHit ? (
        <div className="flex flex-wrap items-center gap-1.5">
          <SearchMatchReasonBadge reason={rankedHit.reason} matchingTaskCount={rankedHit.matching_task_count} />
          {empiricalBand ? <Chip tone="model">{`Empirical: ${empiricalBand}`}</Chip> : null}
        </div>
      ) : null}

      <div className="flex flex-wrap gap-x-3 font-mono text-[11px] font-medium">
        <span className="text-muted">
          {taskCountLabel}
        </span>
        {hydrated ? (
          <span className="text-accent">
            {benchmark.scoredRunCount} scored runs
          </span>
        ) : null}
      </div>

      {hydrated && benchmark.sourcePublishedAt ? (
        <span className="font-mono text-[10.5px] text-faint">
          {publishedLine(benchmark.sourcePublishedAt)}
        </span>
      ) : null}

      {descriptionNode}
      </Link>
      {canStart || taskHref ? (
        <div className="flex flex-wrap items-center gap-2 border-t border-border-soft px-3 py-2 pl-4">
          {canStart ? (
            <Button type="button" size="sm" disabled={startHeld} onClick={() => onStartCampaign(benchmark.id)}>
              Start A Campaign
            </Button>
          ) : null}
          {taskHref && rankedHit ? (
            <Link href={taskHref} className="text-xs font-medium text-accent hover:underline">
              View {rankedHit.matching_task_count} matching {rankedHit.matching_task_count === 1 ? "task" : "tasks"}
            </Link>
          ) : null}
        </div>
      ) : null}
    </Tile>
  );
}
