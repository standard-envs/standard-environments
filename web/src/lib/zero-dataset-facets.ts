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

/** One stored Library `(domain, capability)` facet pair replicated from `benchmark_facet_pairs`. */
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

/** Atomic Zero snapshot needed to compute Library facets and single-select taxonomy counts locally. */
export type ZeroDatasetFacetsSnapshot = {
  readonly publications: readonly ZeroDatasetPublication[];
  readonly pairs: readonly ZeroBenchmarkFacetPair[];
  readonly counts: readonly ZeroBenchmarkFacetCount[];
  readonly taxonomyVersion: string | null;
  readonly countsTaxonomyVersion: string | null;
  readonly hasStaleMarks: boolean;
  readonly hasCountStaleMarks: boolean;
  readonly hasViewerOnlyStaleMarks: boolean;
  readonly viewerOnlyReady: boolean;
  readonly viewerOnlyMemberCount: number;
};

/** One publication row from `datasets.facets` carrying its dataset, stored facet pairs, counts, and stale marks atomically. */
type ZeroDatasetFacetPublication = ZeroDatasetPublication & {
  readonly facetPairs?: Iterable<ZeroBenchmarkFacetPair>;
  readonly facetCounts?: Iterable<ZeroBenchmarkFacetCount>;
  readonly staleMarks?: Iterable<{ readonly markId: number; readonly datasetId: string }>;
  readonly countStaleMarks?: Iterable<{ readonly markId: number; readonly datasetId: string }>;
  readonly viewerOnlyStaleMarks?: Iterable<{ readonly markId: number; readonly datasetId: string }>;
};

type SharedDatasetFacets = {
  refCount: number;
  destroyed: boolean;
  readonly listeners: Set<FileListener>;
  latest?: { readonly rows: readonly ZeroDatasetFacetsSnapshot[]; readonly resultType: "complete" | "unknown" };
  readonly release: () => void;
};

const sharedDatasetFacets = new WeakMap<Zero<Schema>, SharedDatasetFacets>();

/** Materialize the three Library facet views once per Zero client and fan out microtask-coalesced snapshots. */
function createSharedDatasetFacets(zero: Zero<Schema>): SharedDatasetFacets {
  const facetsView = zero.materialize(queries.datasets.facets({}), { ttl: 60 }) as ZeroFileView;
  const stateView = zero.materialize(queries.datasets.facetState({}), { ttl: 60 }) as ZeroFileView;
  const viewerOnlyView = zero.materialize(queries.datasets.viewerOnlyFacetMemberCount({}), { ttl: 60 }) as ZeroFileView;
  let publications: ZeroDatasetPublication[] | undefined;
  let pairs: ZeroBenchmarkFacetPair[] | undefined;
  let counts: ZeroBenchmarkFacetCount[] | undefined;
  let hasStaleMarks: boolean | undefined;
  let hasCountStaleMarks: boolean | undefined;
  let hasViewerOnlyStaleMarks: boolean | undefined;
  let stateReady = false;
  let taxonomyVersion: string | null = null;
  let countsTaxonomyVersion: string | null = null;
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
    /** Unsubscribe and release all three backing facet views. */
    release() {
      shared.destroyed = true;
      stopAll();
      facetsView.destroy();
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
        counts !== undefined &&
        hasStaleMarks !== undefined &&
        hasCountStaleMarks !== undefined &&
        hasViewerOnlyStaleMarks !== undefined &&
        stateReady &&
        viewerOnlyMemberCount !== undefined;
      const next: { readonly rows: readonly ZeroDatasetFacetsSnapshot[]; readonly resultType: "complete" | "unknown" } = ready
        ? {
          rows: [{
            publications: publications!,
            pairs: pairs!,
            counts: counts!,
            taxonomyVersion,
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
      shared.latest = next;
      for (const listener of [...shared.listeners]) {
        listener(next.rows, next.resultType);
      }
    });
  };
  stops.push(
    facetsView.addListener(/** Copy publications, stored facet pairs, counts, and stale marks from one atomic query. */ (value, resultType) => {
      if (resultType !== "complete" || !Array.isArray(value)) {
        publications = undefined;
        pairs = undefined;
        counts = undefined;
        hasStaleMarks = undefined;
        hasCountStaleMarks = undefined;
        hasViewerOnlyStaleMarks = undefined;
      } else {
        const rows = value as ZeroDatasetFacetPublication[];
        const nextPubs: ZeroDatasetPublication[] = [];
        const nextPairs: ZeroBenchmarkFacetPair[] = [];
        const nextCounts: ZeroBenchmarkFacetCount[] = [];
        let stale = false;
        let countStale = false;
        let viewerOnlyStale = false;
        for (const row of rows) {
          nextPubs.push(pickDatasetPublication(row));
          for (const pair of row.facetPairs ?? []) {
            nextPairs.push({
              pairId: pair.pairId,
              datasetId: pair.datasetId,
              domainKey: pair.domainKey,
              domainLabel: pair.domainLabel,
              capabilityKey: pair.capabilityKey,
              capabilityLabel: pair.capabilityLabel,
            });
          }
          for (const count of row.facetCounts ?? []) {
            nextCounts.push({
              countId: count.countId,
              datasetId: count.datasetId,
              domainKey: count.domainKey,
              capabilityKey: count.capabilityKey,
              taskCount: count.taskCount,
            });
          }
          if (!stale && row.staleMarks && !row.staleMarks[Symbol.iterator]().next().done) {
            stale = true;
          }
          if (!countStale && row.countStaleMarks && !row.countStaleMarks[Symbol.iterator]().next().done) {
            countStale = true;
          }
          if (!viewerOnlyStale && row.viewerOnlyStaleMarks && !row.viewerOnlyStaleMarks[Symbol.iterator]().next().done) {
            viewerOnlyStale = true;
          }
        }
        publications = nextPubs;
        pairs = nextPairs;
        counts = nextCounts;
        hasStaleMarks = stale;
        hasCountStaleMarks = countStale;
        hasViewerOnlyStaleMarks = viewerOnlyStale;
      }
      emit();
    }),
    stateView.addListener(/** Read the stored facet pairs, counts, and viewer-only readiness stamps. */ (value, resultType) => {
      if (resultType !== "complete") {
        stateReady = false;
        taxonomyVersion = null;
        countsTaxonomyVersion = null;
        viewerOnlyReady = false;
      } else {
        stateReady = true;
        taxonomyVersion =
          value && typeof value === "object" && "facetsTaxonomyVersion" in value && typeof value.facetsTaxonomyVersion === "string"
            ? value.facetsTaxonomyVersion
            : null;
        countsTaxonomyVersion =
          value && typeof value === "object" && "facetCountsTaxonomyVersion" in value && typeof value.facetCountsTaxonomyVersion === "string"
            ? value.facetCountsTaxonomyVersion
            : null;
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

/** Share one ref-counted Library facet snapshot subscription across concurrent consumers on the same Zero client. */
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

/** Keep the composed facet snapshot unchanged across events. */
export const pickDatasetFacetsSnapshot = (snapshot: ZeroDatasetFacetsSnapshot): ZeroDatasetFacetsSnapshot => snapshot;
