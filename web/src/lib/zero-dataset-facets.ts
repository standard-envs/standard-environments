"use client";

import type { Zero } from "@rocicorp/zero";

import { queries } from "../../../services/zero/src/queries";
import type { Schema } from "../../../services/zero/src/schema";

/** Minimal Zero materialized view interface shared by list and composed-snapshot hooks. */
export type ZeroFileView = {
  addListener(listener: (rows: unknown, resultType: string) => void): () => void;
  destroy(): void;
};

type FileListener = (rows: unknown, resultType: string) => void;

/** One replicated canonical publication row with its legacy dataset summary. */
export type ZeroDatasetPublication = {
  readonly datasetId: string;
  readonly name: string;
  readonly version: string;
  readonly sourceRevisionKind: string;
  readonly sourceRevisionValue: string;
  readonly converterName: string;
  readonly converterVersion: string;
  readonly harborVersion: string;
  readonly sourceUpstream: string;
  readonly sourceDigest: string | null | undefined;
  readonly sourcePublishedAt: number | null | undefined;
  readonly licenseExpression: string;
  readonly licenseSource: string | null | undefined;
  readonly notices: readonly string[];
  readonly createdAt: number;
  readonly signedInScoredRunCount: number;
  readonly isCurrent: boolean;
  readonly dataset?: {
    readonly datasetId: string;
    readonly name: string;
    readonly org: string;
    readonly taskCount: number;
    readonly description?: string | null;
  } | null;
};

/** Copy a publication row and its legacy dataset link while the replica view is live. */
export function pickDatasetPublication(row: ZeroDatasetPublication): ZeroDatasetPublication {
  return {
    ...row,
    notices: Array.isArray(row.notices) ? [...row.notices] : [],
    dataset: row.dataset ? { ...row.dataset } : row.dataset,
  };
}

/** One stored Library `(domain, capability)` facet pair unpacked from `benchmark_facet_summaries`. */
export type ZeroBenchmarkFacetPair = {
  readonly pairId: number;
  readonly datasetId: string;
  readonly domainKey: string | null | undefined;
  readonly domainLabel: string | null | undefined;
  readonly capabilityKey: string | null | undefined;
  readonly capabilityLabel: string | null | undefined;
};

/** One stored Library single-select distinct-member count replicated from `benchmark_facet_counts`. */
export type ZeroBenchmarkFacetCount = {
  readonly countId: number;
  readonly datasetId: string;
  readonly domainKey: string | null | undefined;
  readonly capabilityKey: string | null | undefined;
  readonly taskCount: number;
};

/** Atomic Zero snapshot needed to compute Library facet dropdowns locally from one-row summaries. */
export type ZeroDatasetFacetsSnapshot = {
  readonly publications: readonly ZeroDatasetPublication[];
  readonly pairs: readonly ZeroBenchmarkFacetPair[];
  readonly taxonomyVersion: string | null;
  readonly summariesTaxonomyVersion: string | null;
  readonly hasStaleMarks: boolean;
  readonly hasSummaryStaleMarks: boolean;
  readonly hasViewerOnlyStaleMarks: boolean;
  readonly hasMalformedSummaries: boolean;
  readonly viewerOnlyReady: boolean;
  readonly viewerOnlyMemberCount: number;
};

/** Atomic Zero snapshot needed to compute single-select taxonomy card counts locally. */
export type ZeroDatasetFacetCountsSnapshot = {
  readonly publications: readonly ZeroDatasetPublication[];
  readonly counts: readonly ZeroBenchmarkFacetCount[];
  readonly countsTaxonomyVersion: string | null;
  readonly hasStaleMarks: boolean;
  readonly hasCountStaleMarks: boolean;
  readonly hasViewerOnlyStaleMarks: boolean;
  readonly viewerOnlyReady: boolean;
  readonly viewerOnlyMemberCount: number;
};

/** One publication row from `datasets.facetSummaries` carrying its compact JSONB summary and stale marks. */
type ZeroDatasetFacetSummaryPublication = ZeroDatasetPublication & {
  readonly facetSummary?: { readonly datasetId: string; readonly pairs: unknown } | null;
  readonly staleMarks?: Iterable<{ readonly markId: number; readonly datasetId: string }>;
  readonly summaryStaleMarks?: Iterable<{ readonly markId: number; readonly datasetId: string }>;
  readonly viewerOnlyStaleMarks?: Iterable<{ readonly markId: number; readonly datasetId: string }>;
};

/** One publication row from `datasets.facetCounts` carrying narrowed task counts and stale marks. */
type ZeroDatasetFacetCountPublication = ZeroDatasetPublication & {
  readonly facetCounts?: Iterable<ZeroBenchmarkFacetCount>;
  readonly staleMarks?: Iterable<{ readonly markId: number; readonly datasetId: string }>;
  readonly countStaleMarks?: Iterable<{ readonly markId: number; readonly datasetId: string }>;
  readonly viewerOnlyStaleMarks?: Iterable<{ readonly markId: number; readonly datasetId: string }>;
};

/** Replicated `site_counts` freshness stamps shared by summary and single-select count snapshots. */
type FacetStateStamps = {
  readonly taxonomyVersion: string | null;
  readonly countsTaxonomyVersion: string | null;
  readonly summariesTaxonomyVersion: string | null;
  readonly viewerOnlyReady: boolean;
};

/** Parsed payload extracted from the primary publication view of a three-view facet snapshot. */
type SummaryMainState = {
  readonly publications: ZeroDatasetPublication[];
  readonly pairs: ZeroBenchmarkFacetPair[];
  readonly hasStaleMarks: boolean;
  readonly hasSummaryStaleMarks: boolean;
  readonly hasViewerOnlyStaleMarks: boolean;
  readonly hasMalformedSummaries: boolean;
};

/** Parsed payload extracted from the narrowed `datasets.facetCounts` view. */
type CountMainState = {
  readonly publications: ZeroDatasetPublication[];
  readonly counts: ZeroBenchmarkFacetCount[];
  readonly hasStaleMarks: boolean;
  readonly hasCountStaleMarks: boolean;
  readonly hasViewerOnlyStaleMarks: boolean;
};

/** True when *value* is a string or null, matching one element of a summary pair tuple. */
const isOptionalString = (value: unknown): value is string | null =>
  value === null || typeof value === "string";

/** True when an optional mark iterable holds at least one stale mark. */
const hasAnyMark = (marks: Iterable<{ readonly markId: number; readonly datasetId: string }> | undefined): boolean =>
  Boolean(marks && !marks[Symbol.iterator]().next().done);

/** Unpack one publication's summary JSONB pairs into `ZeroBenchmarkFacetPair` entries, or false if malformed. */
function unpackSummaryPairs(
  datasetId: string,
  summary: { readonly datasetId: string; readonly pairs: unknown } | null | undefined,
  target: ZeroBenchmarkFacetPair[],
  nextPairId: { value: number },
): boolean {
  if (summary === null || summary === undefined) return true;
  if (!Array.isArray(summary.pairs)) return false;
  for (const tuple of summary.pairs) {
    if (
      !Array.isArray(tuple) ||
      tuple.length !== 4 ||
      !isOptionalString(tuple[0]) ||
      !isOptionalString(tuple[1]) ||
      !isOptionalString(tuple[2]) ||
      !isOptionalString(tuple[3])
    ) {
      return false;
    }
    target.push({
      pairId: nextPairId.value++,
      datasetId,
      domainKey: tuple[0],
      domainLabel: tuple[1],
      capabilityKey: tuple[2],
      capabilityLabel: tuple[3],
    });
  }
  return true;
}

/** Read one string property off a replicated `site_counts` row, or null when absent. */
function readStamp(value: unknown, field: string): string | null {
  if (!value || typeof value !== "object" || !(field in value)) return null;
  const candidate = (value as Record<string, unknown>)[field];
  return typeof candidate === "string" ? candidate : null;
}

/** Parse a complete `datasets.facetSummaries` emission into publications, pairs, and stale flags. */
function parseSummaryMain(rows: ZeroDatasetFacetSummaryPublication[]): SummaryMainState {
  const publications: ZeroDatasetPublication[] = [];
  const pairs: ZeroBenchmarkFacetPair[] = [];
  const nextPairId = { value: 1 };
  let hasStaleMarks = false;
  let hasSummaryStaleMarks = false;
  let hasViewerOnlyStaleMarks = false;
  let hasMalformedSummaries = false;
  for (const row of rows) {
    publications.push(pickDatasetPublication(row));
    if (!unpackSummaryPairs(row.datasetId, row.facetSummary, pairs, nextPairId)) {
      hasMalformedSummaries = true;
    }
    if (!hasStaleMarks && hasAnyMark(row.staleMarks)) hasStaleMarks = true;
    if (!hasSummaryStaleMarks && hasAnyMark(row.summaryStaleMarks)) hasSummaryStaleMarks = true;
    if (!hasViewerOnlyStaleMarks && hasAnyMark(row.viewerOnlyStaleMarks)) hasViewerOnlyStaleMarks = true;
  }
  return { publications, pairs, hasStaleMarks, hasSummaryStaleMarks, hasViewerOnlyStaleMarks, hasMalformedSummaries };
}

/** Parse a complete `datasets.facetCounts` emission into publications, counts, and stale flags. */
function parseCountMain(rows: ZeroDatasetFacetCountPublication[]): CountMainState {
  const publications: ZeroDatasetPublication[] = [];
  const counts: ZeroBenchmarkFacetCount[] = [];
  let hasStaleMarks = false;
  let hasCountStaleMarks = false;
  let hasViewerOnlyStaleMarks = false;
  for (const row of rows) {
    publications.push(pickDatasetPublication(row));
    for (const count of row.facetCounts ?? []) {
      counts.push({
        countId: count.countId,
        datasetId: count.datasetId,
        domainKey: count.domainKey,
        capabilityKey: count.capabilityKey,
        taskCount: count.taskCount,
      });
    }
    if (!hasStaleMarks && hasAnyMark(row.staleMarks)) hasStaleMarks = true;
    if (!hasCountStaleMarks && hasAnyMark(row.countStaleMarks)) hasCountStaleMarks = true;
    if (!hasViewerOnlyStaleMarks && hasAnyMark(row.viewerOnlyStaleMarks)) hasViewerOnlyStaleMarks = true;
  }
  return { publications, counts, hasStaleMarks, hasCountStaleMarks, hasViewerOnlyStaleMarks };
}

type SharedFacetSnapshot<Snapshot> = {
  refCount: number;
  destroyed: boolean;
  readonly listeners: Set<FileListener>;
  latest?: { readonly rows: readonly Snapshot[]; readonly resultType: "complete" | "unknown" };
  readonly release: () => void;
};

/** Compose *mainView*, `datasets.facetState`, and `datasets.viewerOnlyFacetMemberCount` into one microtask-coalesced snapshot. */
function createComposedFacetSnapshot<MainRow, MainState, Snapshot>(
  zero: Zero<Schema>,
  mainView: ZeroFileView,
  parseMain: (rows: MainRow[]) => MainState,
  buildSnapshot: (main: MainState, stamps: FacetStateStamps, viewerOnlyMemberCount: number) => Snapshot,
): SharedFacetSnapshot<Snapshot> {
  const stateView = zero.materialize(queries.datasets.facetState({}), { ttl: 60 }) as ZeroFileView;
  const viewerOnlyView = zero.materialize(queries.datasets.viewerOnlyFacetMemberCount({}), { ttl: 60 }) as ZeroFileView;
  let mainState: MainState | undefined;
  let stamps: FacetStateStamps | undefined;
  let viewerOnlyMemberCount: number | undefined;
  let scheduled = false;
  const stops: Array<() => void> = [];
  const shared: SharedFacetSnapshot<Snapshot> = {
    refCount: 0,
    destroyed: false,
    listeners: new Set<FileListener>(),
    /** Unsubscribe and release all three backing facet views. */
    release() {
      shared.destroyed = true;
      while (stops.length > 0) stops.pop()?.();
      mainView.destroy();
      stateView.destroy();
      viewerOnlyView.destroy();
    },
  };
  /** Coalesce synchronous sibling notifications from one Zero poke into one emission. */
  const emit = () => {
    if (scheduled || shared.destroyed) return;
    scheduled = true;
    queueMicrotask(/** Deliver the latest composed snapshot once the current poke turn finishes. */ () => {
      scheduled = false;
      if (shared.destroyed) return;
      const next: { readonly rows: readonly Snapshot[]; readonly resultType: "complete" | "unknown" } =
        mainState !== undefined && stamps !== undefined && viewerOnlyMemberCount !== undefined
          ? { rows: [buildSnapshot(mainState, stamps, viewerOnlyMemberCount)], resultType: "complete" }
          : { rows: [], resultType: "unknown" };
      shared.latest = next;
      for (const listener of [...shared.listeners]) {
        listener(next.rows, next.resultType);
      }
    });
  };
  stops.push(
    mainView.addListener(/** Parse the primary publication rows when complete, or clear on unknown transitions. */ (value, resultType) => {
      mainState = resultType === "complete" && Array.isArray(value) ? parseMain(value as MainRow[]) : undefined;
      emit();
    }),
    stateView.addListener(/** Read stored facet taxonomy and viewer-only readiness stamps from `site_counts`. */ (value, resultType) => {
      stamps = resultType === "complete"
        ? {
          taxonomyVersion: readStamp(value, "facetsTaxonomyVersion"),
          countsTaxonomyVersion: readStamp(value, "facetCountsTaxonomyVersion"),
          summariesTaxonomyVersion: readStamp(value, "facetSummariesTaxonomyVersion"),
          viewerOnlyReady: Boolean(value && typeof value === "object" && "viewerOnlyFacetCountsReady" in value && value.viewerOnlyFacetCountsReady === true),
        }
        : undefined;
      emit();
    }),
    viewerOnlyView.addListener(/** Track viewer-readable non-benchmark canonical members. */ (value, resultType) => {
      viewerOnlyMemberCount = resultType === "complete" && typeof value === "number" ? value : undefined;
      emit();
    }),
  );
  return shared;
}

/** Wrap a ref-counted `SharedFacetSnapshot` into a `ZeroFileView` handle with replay and last-consumer cleanup. */
function attachSharedHandle<Snapshot>(
  shared: SharedFacetSnapshot<Snapshot>,
  onEmpty: () => void,
): ZeroFileView {
  shared.refCount += 1;
  let handleDestroyed = false;
  let registered: FileListener | undefined;
  return {
    /** Attach one consumer listener and replay the latest composed snapshot when already hydrated. */
    addListener(listener) {
      if (handleDestroyed || shared.destroyed) return /** Ignore listeners on a closed handle. */ () => {};
      if (registered) shared.listeners.delete(registered);
      registered = listener;
      shared.listeners.add(listener);
      if (shared.latest) {
        const { rows, resultType } = shared.latest;
        listener(rows, resultType);
      }
      return /** Detach this consumer listener from the shared snapshot. */ () => {
        if (registered === listener) {
          shared.listeners.delete(listener);
          registered = undefined;
        }
      };
    },
    /** Detach this consumer and release the three backing views once the last consumer closes. */
    destroy() {
      if (handleDestroyed) return;
      handleDestroyed = true;
      if (registered) {
        shared.listeners.delete(registered);
        registered = undefined;
      }
      shared.refCount -= 1;
      if (shared.refCount <= 0) {
        onEmpty();
        shared.release();
      }
    },
  };
}

const sharedDatasetFacets = new WeakMap<Zero<Schema>, SharedFacetSnapshot<ZeroDatasetFacetsSnapshot>>();
const sharedDatasetFacetCounts = new WeakMap<Zero<Schema>, Map<string, SharedFacetSnapshot<ZeroDatasetFacetCountsSnapshot>>>();

/** Share one ref-counted Library facet summary subscription across concurrent consumers on the same Zero client. */
export function openDatasetFacetsSnapshot(zero: Zero<Schema>): ZeroFileView {
  let shared = sharedDatasetFacets.get(zero);
  if (!shared || shared.destroyed) {
    const mainView = zero.materialize(queries.datasets.facetSummaries({}), { ttl: 60 }) as ZeroFileView;
    shared = createComposedFacetSnapshot(
      zero,
      mainView,
      parseSummaryMain,
      /** Assemble the Library facet summary snapshot from its three backing views. */
      (main, stamps, viewerOnlyMemberCount): ZeroDatasetFacetsSnapshot => ({
        ...main,
        taxonomyVersion: stamps.taxonomyVersion,
        summariesTaxonomyVersion: stamps.summariesTaxonomyVersion,
        viewerOnlyReady: stamps.viewerOnlyReady,
        viewerOnlyMemberCount,
      }),
    );
    sharedDatasetFacets.set(zero, shared);
  }
  const current = shared;
  return attachSharedHandle(current, /** Evict the shared summary entry once its last consumer closes. */ () => {
    if (sharedDatasetFacets.get(zero) === current) sharedDatasetFacets.delete(zero);
  });
}

/** Share one ref-counted narrowed single-select taxonomy counts subscription per Zero client and filter key. */
export function openDatasetFacetCountsSnapshot(zero: Zero<Schema>, filterKey: string): ZeroFileView {
  let byKey = sharedDatasetFacetCounts.get(zero);
  if (!byKey) {
    byKey = new Map();
    sharedDatasetFacetCounts.set(zero, byKey);
  }
  let shared = byKey.get(filterKey);
  if (!shared || shared.destroyed) {
    const [domainKey, capabilityKey] = JSON.parse(filterKey) as [string | null, string | null];
    const mainView = zero.materialize(queries.datasets.facetCounts({ domainKey, capabilityKey }), { ttl: 60 }) as ZeroFileView;
    shared = createComposedFacetSnapshot(
      zero,
      mainView,
      parseCountMain,
      /** Assemble the narrowed single-select counts snapshot from its three backing views. */
      (main, stamps, viewerOnlyMemberCount): ZeroDatasetFacetCountsSnapshot => ({
        ...main,
        countsTaxonomyVersion: stamps.countsTaxonomyVersion,
        viewerOnlyReady: stamps.viewerOnlyReady,
        viewerOnlyMemberCount,
      }),
    );
    byKey.set(filterKey, shared);
  }
  const current = shared;
  const map = byKey;
  return attachSharedHandle(current, /** Evict the shared counts entry for *filterKey* once its last consumer closes. */ () => {
    if (map.get(filterKey) === current) map.delete(filterKey);
    if (map.size === 0 && sharedDatasetFacetCounts.get(zero) === map) sharedDatasetFacetCounts.delete(zero);
  });
}

/** Keep the composed facet snapshot unchanged across events. */
export const pickDatasetFacetsSnapshot = (snapshot: ZeroDatasetFacetsSnapshot): ZeroDatasetFacetsSnapshot => snapshot;

/** Keep the composed single-select counts snapshot unchanged across events. */
export const pickDatasetFacetCountsSnapshot = (
  snapshot: ZeroDatasetFacetCountsSnapshot,
): ZeroDatasetFacetCountsSnapshot => snapshot;

/** Open one `datasets.searchWord` view per word of *id* (a JSON word list); one `{word → dataset ids}` row once all are complete. */
export function openDatasetSearchWords(zero: Zero<Schema>, id: string): ZeroFileView {
  const words = JSON.parse(id) as string[];
  // Review finding (no limit on the words sent to Zero) does not hold: a word limit is a cap, which Code rule 12 admits
  // only with a measured, dated incident, and none is recorded; REST takes the same words with no limit either. useDatasets and
  // useDatasetFacets opening one word share one query and subscription: Zero's QueryManager refcounts it by ID (`++entry.count`).
  // Review finding (share a scan across words): a combined view needed matching chunk text to attribute words in Zero.
  // On 2026-12-11, its three-term zqlite result was 6.51 MB of JSON and the per-word publication views totaled 29.9 KB.
  const views = words.map(/** One stored word-set read per word. */ (word) =>
    zero.materialize(queries.datasets.searchWord({ word }), { ttl: 60 }) as ZeroFileView);
  const found = new Map<string, ReadonlySet<string> | undefined>(words.map(/** Unanswered until its view completes. */ (word) => [word, undefined]));
  const stops: Array<() => void> = [];
  let destroyed = false;
  let scheduled = false;
  return {
    /** Publish the composed matches after one Zero poke, or nothing while any word is unanswered. */
    addListener(listener) {
      /** Coalesce sibling notifications from one poke into one emission. */
      const emit = () => {
        if (scheduled || destroyed) return;
        scheduled = true;
        queueMicrotask(/** Deliver the latest composed answer. */ () => {
          scheduled = false;
          if (destroyed) return;
          const complete = [...found.values()].every(/** Every word answered. */ (ids) => ids !== undefined);
          listener(complete ? [new Map(found) as ReadonlyMap<string, ReadonlySet<string>>] : [], complete ? "complete" : "unknown");
        });
      };
      words.forEach(/** Track one word's matched publications. */ (word, index) => {
        stops.push(views[index].addListener(/** Keep the ids of a complete answer, forget them otherwise. */ (rows, resultType) => {
          // Review finding (a non-array iterable stays unanswered) does not hold: Zero's ArrayView hands a plural query's
          // listener its plain array (`zql/src/ivm/array-view.js`), as the main view's `Array.isArray` check above assumes too.
          // Review finding (an empty answer before the first build is final) does not hold: a task's text is found after the
          // next catalog-index build, the rule `catalog-search-index.md` states for users, and REST reads the same chunks.
          found.set(word, resultType === "complete" && Array.isArray(rows)
            ? new Set((rows as Array<{ readonly datasetId: string }>).map(/** The publication id. */ (row) => row.datasetId))
            : undefined);
          emit();
        }));
      });
      return /** Detach every word listener. */ () => { while (stops.length > 0) stops.pop()?.(); };
    },
    /** Release every word view. */
    destroy() {
      destroyed = true;
      while (stops.length > 0) stops.pop()?.();
      for (const view of views) view.destroy();
    },
  };
}

/** Keep the composed word matches unchanged across events. */
export const pickSearchWordMatches = (matches: ReadonlyMap<string, ReadonlySet<string>>): ReadonlyMap<string, ReadonlySet<string>> => matches;
