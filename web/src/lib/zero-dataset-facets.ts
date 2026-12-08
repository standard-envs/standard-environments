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

type SharedDatasetFacets = {
  refCount: number;
  destroyed: boolean;
  readonly listeners: Set<FileListener>;
  latest?: { readonly rows: readonly ZeroDatasetFacetsSnapshot[]; readonly resultType: "complete" | "unknown" };
  readonly release: () => void;
};

const sharedDatasetFacets = new WeakMap<Zero<Schema>, SharedDatasetFacets>();

/** Materialize the three compact Library facet summary views once per Zero client and fan out coalesced snapshots. */
function createSharedDatasetFacets(zero: Zero<Schema>): SharedDatasetFacets {
  const summariesView = zero.materialize(queries.datasets.facetSummaries({}), { ttl: 60 }) as ZeroFileView;
  const stateView = zero.materialize(queries.datasets.facetState({}), { ttl: 60 }) as ZeroFileView;
  const viewerOnlyView = zero.materialize(queries.datasets.viewerOnlyFacetMemberCount({}), { ttl: 60 }) as ZeroFileView;
  let publications: ZeroDatasetPublication[] | undefined;
  let pairs: ZeroBenchmarkFacetPair[] | undefined;
  let hasStaleMarks: boolean | undefined;
  let hasSummaryStaleMarks: boolean | undefined;
  let hasViewerOnlyStaleMarks: boolean | undefined;
  let hasMalformedSummaries = false;
  let stateReady = false;
  let taxonomyVersion: string | null = null;
  let summariesTaxonomyVersion: string | null = null;
  let viewerOnlyReady = false;
  let viewerOnlyMemberCount: number | undefined;
  let scheduled = false;
  const stops: Array<() => void> = [];
  /** Unsubscribe every registered child listener once. */
  const stopAll = () => {
    while (stops.length > 0) stops.pop()?.();
  };
  const shared: SharedDatasetFacets = {
    refCount: 0,
    destroyed: false,
    listeners: new Set<FileListener>(),
    /** Unsubscribe and release all three backing facet summary views. */
    release() {
      shared.destroyed = true;
      stopAll();
      summariesView.destroy();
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
      const ready =
        publications !== undefined &&
        pairs !== undefined &&
        hasStaleMarks !== undefined &&
        hasSummaryStaleMarks !== undefined &&
        hasViewerOnlyStaleMarks !== undefined &&
        stateReady &&
        viewerOnlyMemberCount !== undefined;
      const next: { readonly rows: readonly ZeroDatasetFacetsSnapshot[]; readonly resultType: "complete" | "unknown" } = ready
        ? {
          rows: [{
            publications: publications!,
            pairs: pairs!,
            taxonomyVersion,
            summariesTaxonomyVersion,
            hasStaleMarks: hasStaleMarks!,
            hasSummaryStaleMarks: hasSummaryStaleMarks!,
            hasViewerOnlyStaleMarks: hasViewerOnlyStaleMarks!,
            hasMalformedSummaries,
            viewerOnlyReady,
            viewerOnlyMemberCount: viewerOnlyMemberCount!,
          }],
          resultType: "complete",
        }
        : { rows: [], resultType: "unknown" };
      shared.latest = next;
      for (const listener of [...shared.listeners]) {
        listener(next.rows, next.resultType);
      }
    });
  };
  stops.push(
    summariesView.addListener(/** Copy publications, unpacked summary pairs, and stale marks from one atomic query. */ (value, resultType) => {
      if (resultType !== "complete" || !Array.isArray(value)) {
        publications = undefined;
        pairs = undefined;
        hasStaleMarks = undefined;
        hasSummaryStaleMarks = undefined;
        hasViewerOnlyStaleMarks = undefined;
        hasMalformedSummaries = false;
      } else {
        const rows = value as ZeroDatasetFacetSummaryPublication[];
        const nextPubs: ZeroDatasetPublication[] = [];
        const nextPairs: ZeroBenchmarkFacetPair[] = [];
        const nextPairId = { value: 1 };
        let stale = false;
        let summaryStale = false;
        let viewerOnlyStale = false;
        let malformed = false;
        for (const row of rows) {
          nextPubs.push(pickDatasetPublication(row));
          if (!unpackSummaryPairs(row.datasetId, row.facetSummary, nextPairs, nextPairId)) {
            malformed = true;
          }
          if (!stale && hasAnyMark(row.staleMarks)) stale = true;
          if (!summaryStale && hasAnyMark(row.summaryStaleMarks)) summaryStale = true;
          if (!viewerOnlyStale && hasAnyMark(row.viewerOnlyStaleMarks)) viewerOnlyStale = true;
        }
        publications = nextPubs;
        pairs = nextPairs;
        hasStaleMarks = stale;
        hasSummaryStaleMarks = summaryStale;
        hasViewerOnlyStaleMarks = viewerOnlyStale;
        hasMalformedSummaries = malformed;
      }
      emit();
    }),
    stateView.addListener(/** Read the stored facet pair, summary, and viewer-only readiness stamps. */ (value, resultType) => {
      if (resultType !== "complete") {
        stateReady = false;
        taxonomyVersion = null;
        summariesTaxonomyVersion = null;
        viewerOnlyReady = false;
      } else {
        stateReady = true;
        taxonomyVersion = readStamp(value, "facetsTaxonomyVersion");
        summariesTaxonomyVersion = readStamp(value, "facetSummariesTaxonomyVersion");
        viewerOnlyReady =
          value && typeof value === "object" && "viewerOnlyFacetCountsReady" in value && value.viewerOnlyFacetCountsReady === true
            ? true
            : false;
      }
      emit();
    }),
    viewerOnlyView.addListener(/** Track viewer-readable non-benchmark canonical members. */ (value, resultType) => {
      viewerOnlyMemberCount = resultType === "complete" && typeof value === "number" ? value : undefined;
      emit();
    }),
  );
  return shared;
}

/** Share one ref-counted Library facet summary subscription across concurrent consumers on the same Zero client. */
export function openDatasetFacetsSnapshot(zero: Zero<Schema>): ZeroFileView {
  let shared = sharedDatasetFacets.get(zero);
  if (!shared || shared.destroyed) {
    shared = createSharedDatasetFacets(zero);
    sharedDatasetFacets.set(zero, shared);
  }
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
        if (sharedDatasetFacets.get(zero) === shared) sharedDatasetFacets.delete(zero);
        shared.release();
      }
    },
  };
}

/** Compose one narrowed single-select taxonomy counts snapshot for *filterKey* (`JSON.stringify([domainKey, capabilityKey])`). */
export function openDatasetFacetCountsSnapshot(zero: Zero<Schema>, filterKey: string): ZeroFileView {
  const [domainKey, capabilityKey] = JSON.parse(filterKey) as [string | null, string | null];
  const countsView = zero.materialize(queries.datasets.facetCounts({ domainKey, capabilityKey }), { ttl: 60 }) as ZeroFileView;
  const stateView = zero.materialize(queries.datasets.facetState({}), { ttl: 60 }) as ZeroFileView;
  const viewerOnlyView = zero.materialize(queries.datasets.viewerOnlyFacetMemberCount({}), { ttl: 60 }) as ZeroFileView;
  let publications: ZeroDatasetPublication[] | undefined;
  let counts: ZeroBenchmarkFacetCount[] | undefined;
  let hasStaleMarks: boolean | undefined;
  let hasCountStaleMarks: boolean | undefined;
  let hasViewerOnlyStaleMarks: boolean | undefined;
  let stateReady = false;
  let countsTaxonomyVersion: string | null = null;
  let viewerOnlyReady = false;
  let viewerOnlyMemberCount: number | undefined;
  let scheduled = false;
  let destroyed = false;
  const listeners = new Set<FileListener>();
  let latest: { readonly rows: readonly ZeroDatasetFacetCountsSnapshot[]; readonly resultType: "complete" | "unknown" } | undefined;
  const stops: Array<() => void> = [];
  /** Coalesce synchronous sibling notifications from one Zero poke into one emission. */
  const emit = () => {
    if (scheduled || destroyed) return;
    scheduled = true;
    queueMicrotask(/** Deliver the latest composed counts snapshot once the current poke turn finishes. */ () => {
      scheduled = false;
      if (destroyed) return;
      const ready =
        publications !== undefined &&
        counts !== undefined &&
        hasStaleMarks !== undefined &&
        hasCountStaleMarks !== undefined &&
        hasViewerOnlyStaleMarks !== undefined &&
        stateReady &&
        viewerOnlyMemberCount !== undefined;
      const next: { readonly rows: readonly ZeroDatasetFacetCountsSnapshot[]; readonly resultType: "complete" | "unknown" } = ready
        ? {
          rows: [{
            publications: publications!,
            counts: counts!,
            countsTaxonomyVersion,
            hasStaleMarks: hasStaleMarks!,
            hasCountStaleMarks: hasCountStaleMarks!,
            hasViewerOnlyStaleMarks: hasViewerOnlyStaleMarks!,
            viewerOnlyReady,
            viewerOnlyMemberCount: viewerOnlyMemberCount!,
          }],
          resultType: "complete",
        }
        : { rows: [], resultType: "unknown" };
      latest = next;
      for (const listener of [...listeners]) {
        listener(next.rows, next.resultType);
      }
    });
  };
  stops.push(
    countsView.addListener(/** Copy publications, narrowed counts, and stale marks from one atomic query. */ (value, resultType) => {
      if (resultType !== "complete" || !Array.isArray(value)) {
        publications = undefined;
        counts = undefined;
        hasStaleMarks = undefined;
        hasCountStaleMarks = undefined;
        hasViewerOnlyStaleMarks = undefined;
      } else {
        const rows = value as ZeroDatasetFacetCountPublication[];
        const nextPubs: ZeroDatasetPublication[] = [];
        const nextCounts: ZeroBenchmarkFacetCount[] = [];
        let stale = false;
        let countStale = false;
        let viewerOnlyStale = false;
        for (const row of rows) {
          nextPubs.push(pickDatasetPublication(row));
          for (const count of row.facetCounts ?? []) {
            nextCounts.push({
              countId: count.countId,
              datasetId: count.datasetId,
              domainKey: count.domainKey,
              capabilityKey: count.capabilityKey,
              taskCount: count.taskCount,
            });
          }
          if (!stale && hasAnyMark(row.staleMarks)) stale = true;
          if (!countStale && hasAnyMark(row.countStaleMarks)) countStale = true;
          if (!viewerOnlyStale && hasAnyMark(row.viewerOnlyStaleMarks)) viewerOnlyStale = true;
        }
        publications = nextPubs;
        counts = nextCounts;
        hasStaleMarks = stale;
        hasCountStaleMarks = countStale;
        hasViewerOnlyStaleMarks = viewerOnlyStale;
      }
      emit();
    }),
    stateView.addListener(/** Read the stored facet counts and viewer-only readiness stamps. */ (value, resultType) => {
      if (resultType !== "complete") {
        stateReady = false;
        countsTaxonomyVersion = null;
        viewerOnlyReady = false;
      } else {
        stateReady = true;
        countsTaxonomyVersion = readStamp(value, "facetCountsTaxonomyVersion");
        viewerOnlyReady =
          value && typeof value === "object" && "viewerOnlyFacetCountsReady" in value && value.viewerOnlyFacetCountsReady === true
            ? true
            : false;
      }
      emit();
    }),
    viewerOnlyView.addListener(/** Track viewer-readable non-benchmark canonical members. */ (value, resultType) => {
      viewerOnlyMemberCount = resultType === "complete" && typeof value === "number" ? value : undefined;
      emit();
    }),
  );
  return {
    /** Attach one listener and replay the latest counts snapshot when already hydrated. */
    addListener(listener) {
      if (destroyed) return /** Ignore listeners on a closed handle. */ () => {};
      listeners.add(listener);
      if (latest) listener(latest.rows, latest.resultType);
      return /** Detach this listener from the counts snapshot. */ () => {
        listeners.delete(listener);
      };
    },
    /** Unsubscribe and release all three backing facet count views. */
    destroy() {
      if (destroyed) return;
      destroyed = true;
      listeners.clear();
      while (stops.length > 0) stops.pop()?.();
      countsView.destroy();
      stateView.destroy();
      viewerOnlyView.destroy();
    },
  };
}

/** Keep the composed facet snapshot unchanged across events. */
export const pickDatasetFacetsSnapshot = (snapshot: ZeroDatasetFacetsSnapshot): ZeroDatasetFacetsSnapshot => snapshot;

/** Keep the composed single-select counts snapshot unchanged across events. */
export const pickDatasetFacetCountsSnapshot = (
  snapshot: ZeroDatasetFacetCountsSnapshot,
): ZeroDatasetFacetCountsSnapshot => snapshot;
