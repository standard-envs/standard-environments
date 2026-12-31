"use client";

import { hashKey, useInfiniteQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import type { SearchFacetCounts } from "@/components/search/types";
import { accessFailure } from "@/lib/benchmark-query";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";

import {
  isSearchUnavailableError,
  isStaleSearchCursorError,
  RankedSearchError,
  searchBenchmarks,
  searchTasks,
  type BenchmarkHit,
  type RankedPage,
  type RankedSearchOptions,
  type RankedSearchQuery,
  type RankedTaskSearchQuery,
  type SearchV2RequestRevision,
  type TaskHit,
} from "./search-v2-client";
import type { RankedUrlState } from "./search-v2-url";

/** Default page size requested from `/search/benchmarks` and `/search/tasks`. */
export const SEARCH_V2_PAGE_LIMIT = 50;

/** Flattened ranked search hook state shared by Benchmark and Task Search pages. */
export interface RankedSearchHookResult<Hit> {
  readonly data: {
    readonly pages: readonly RankedPage<Hit>[];
    readonly items: readonly Hit[];
    readonly total: number;
    readonly facets: SearchFacetCounts;
    readonly revision: SearchV2RequestRevision;
  } | undefined;
  readonly items: readonly Hit[];
  readonly total: number;
  readonly facets: SearchFacetCounts | undefined;
  readonly revision: SearchV2RequestRevision | undefined;
  readonly error: Error | null;
  readonly isPending: boolean;
  readonly isFetching: boolean;
  readonly isFetchingNextPage: boolean;
  readonly hasNextPage: boolean;
  readonly isUnavailable: boolean;
  readonly isUnauthorized: boolean;
  readonly cursorResetNotice: boolean;
  readonly dismissCursorResetNotice: () => void;
  readonly fetchNextPage: () => Promise<unknown>;
  readonly refetch: () => Promise<unknown>;
}

/** Serialize the revision binding so independent staleness across revisions can rearm recovery. */
function bindingSignature(revision: SearchV2RequestRevision | undefined): string | null {
  if (!revision) return null;
  const { manifest_digest, content_generation, access_generation } = revision.binding;
  return `${manifest_digest}:${content_generation}:${access_generation}`;
}

/** Whether a search error requires discarding accumulated cursors and restarting page 1. */
function isCursorResetError(error: unknown): boolean {
  return (
    isStaleSearchCursorError(error) ||
    (error instanceof RankedSearchError && error.status === 400 && error.code === "invalid_cursor")
  );
}

/** Map shared URL state into the request query object accepted by `search-v2-client`. */
function toSearchQuery(state: RankedUrlState): RankedTaskSearchQuery {
  return {
    q: state.q || undefined,
    appSlug: state.filters.appSlug,
    mcp: state.filters.mcp,
    domain: state.filters.domain,
    capability: state.filters.capability,
    difficulty: state.filters.difficulty,
    empiricalDifficulty: state.filters.empiricalDifficulty,
    minRuntimeSec: state.filters.minRuntimeSec,
    maxRuntimeSec: state.filters.maxRuntimeSec,
    limit: SEARCH_V2_PAGE_LIMIT,
    datasetId: state.datasetId,
  };
}

/** Build the stable TanStack Query key for one ranked search query. */
export function searchV2QueryKey(
  surface: "benchmarks" | "tasks",
  devUserId: string,
  state: RankedUrlState,
) {
  return ["search-v2", surface, devUserId, state.datasetId ?? "", state.q, state.filters] as const;
}

/** O(1) cursor-recovery state scoped strictly to the currently active query key. */
interface ActiveCursorRecovery {
  keyHash: string;
  latestBinding: string | null;
  blockedBinding: string | null;
}

/** Shared infinite-query engine for Benchmark and Task Search v2 with SSE invalidation. */
function useRankedSearchPages<Hit>(
  surface: "benchmarks" | "tasks",
  devUserId: string,
  state: RankedUrlState,
  enabled: boolean,
  omitDisplayMetrics: boolean,
  fetcher: (query: RankedTaskSearchQuery, options: RankedSearchOptions) => Promise<RankedPage<Hit>>,
): RankedSearchHookResult<Hit> {
  const client = useQueryClient();
  const queryKey = useMemo(
    /** Keep one stable query key identity for this surface, viewer, and filter state. */
    () => searchV2QueryKey(surface, devUserId, state),
    [surface, devUserId, state],
  );
  const keyHash = hashKey(queryKey);
  const requestQuery = useMemo(/** Build client request params from URL state. */ () => toSearchQuery(state), [state]);
  const recoveryRef = useRef<ActiveCursorRecovery>({ keyHash, latestBinding: null, blockedBinding: null });
  const omittedKeyRef = useRef<string | null>(null);
  const refetchedOmittedRef = useRef<string | null>(null);
  const mountedRef = useRef(true);
  const [previousKeyHash, setPreviousKeyHash] = useState(keyHash);
  const [resetNoticeKey, setResetNoticeKey] = useState<string | null>(null);
  const [unavailableKeyHash, setUnavailableKeyHash] = useState<string | null>(null);
  if (previousKeyHash !== keyHash) {
    setPreviousKeyHash(keyHash);
    setResetNoticeKey(null);
    setUnavailableKeyHash(null);
  }

  useEffect(/** Track mounted lifetime so async cursor resets never update an unmounted hook. */ () => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  useEffect(/** Reset O(1) cursor-recovery and omitted-metrics state whenever the active query key changes. */ () => {
    recoveryRef.current = { keyHash, latestBinding: null, blockedBinding: null };
    omittedKeyRef.current = null;
    refetchedOmittedRef.current = null;
  }, [keyHash]);

  useLiveSubjects([enabled && liveSubject.searchV2], queryKey);

  const query = useInfiniteQuery({
    queryKey,
    initialPageParam: null as string | null,
    queryFn: /** Fetch one ranked page, tagging whether display metrics were omitted and updating active cursor recovery. */ async ({
      pageParam,
      signal,
    }) => {
      try {
        if (omitDisplayMetrics && recoveryRef.current.keyHash === keyHash) omittedKeyRef.current = keyHash;
        const page = await fetcher({ ...requestQuery, cursor: pageParam }, { signal });
        const recovery = recoveryRef.current;
        if (recovery.keyHash === keyHash) {
          if (!omitDisplayMetrics) omittedKeyRef.current = null;
          const sig = bindingSignature(page.revision);
          if (sig) recovery.latestBinding = sig;
          if (pageParam !== null || (recovery.blockedBinding !== null && sig !== null && recovery.blockedBinding !== sig)) {
            recovery.blockedBinding = null;
          }
        }
        return { ...page, omittedDisplayMetrics: omitDisplayMetrics };
      } catch (error) {
        const recovery = recoveryRef.current;
        if (
          recovery.keyHash === keyHash &&
          pageParam !== null &&
          isCursorResetError(error) &&
          recovery.blockedBinding === null
        ) {
          recovery.blockedBinding = recovery.latestBinding ?? "";
          queueMicrotask(/** Reset accumulated pages to page 1 after the rejected fetch settles. */ () => {
            if (recoveryRef.current.keyHash !== keyHash) return;
            if (mountedRef.current) setResetNoticeKey(keyHash);
            void client.resetQueries({ queryKey, exact: true });
          });
        }
        throw error;
      }
    },
    getNextPageParam: /** Advance paging while the server supplies an opaque continuation cursor. */ (lastPage) =>
      lastPage.next_cursor ?? undefined,
    enabled,
    // A refresh replaces the withdrawal boundary even when its first page is byte-for-byte identical.
    structuralSharing: false,
    retry: false,
    refetchOnWindowFocus: true,
  });

  const dismissCursorResetNotice = useCallback(/** Dismiss the page-1 cursor recovery status notice. */ () => {
    setResetNoticeKey(null);
  }, []);

  const rawFetchNextPage = query.fetchNextPage;
  const rawRefetch = query.refetch;
  const hasOmittedPage = Boolean(
    query.data?.pages.some(/** Detect any cached page fetched without display metrics. */ (page) => page.omittedDisplayMetrics),
  );
  const cachedOmittedToken = hasOmittedPage ? `${keyHash}:${query.dataUpdatedAt}` : null;
  useEffect(/** Refetch full metrics in place when Zero is unavailable and any cached or in-flight page omitted them. */ () => {
    if (!enabled || omitDisplayMetrics) return;
    if (omittedKeyRef.current === keyHash) {
      omittedKeyRef.current = null;
      if (cachedOmittedToken) refetchedOmittedRef.current = cachedOmittedToken;
      void rawRefetch();
      return;
    }
    if (cachedOmittedToken && !query.isFetching && !query.error && refetchedOmittedRef.current !== cachedOmittedToken) {
      refetchedOmittedRef.current = cachedOmittedToken;
      void rawRefetch();
    }
  }, [enabled, keyHash, omitDisplayMetrics, cachedOmittedToken, query.isFetching, query.error, rawRefetch]);
  const fetchNextPage = useCallback(/** Clear any prior recovery notice before loading the next page. */ () => {
    setResetNoticeKey((current) => (current === keyHash ? null : current));
    return rawFetchNextPage();
  }, [keyHash, rawFetchNextPage]);

  const refetch = useCallback(/** Clear any prior recovery notice before manually refetching. */ () => {
    setResetNoticeKey((current) => (current === keyHash ? null : current));
    return rawRefetch();
  }, [keyHash, rawRefetch]);

  const isUnauthorized = accessFailure(query.error);
  const rawUnavailable = isSearchUnavailableError(query.error);
  if (!enabled && unavailableKeyHash !== null) {
    setUnavailableKeyHash(null);
  } else if (enabled && rawUnavailable && query.data === undefined && unavailableKeyHash !== keyHash) {
    setUnavailableKeyHash(keyHash);
  } else if (
    unavailableKeyHash === keyHash &&
    (query.data !== undefined || (query.error !== null && !rawUnavailable))
  ) {
    setUnavailableKeyHash(null);
  }
  const retainedUnavailable =
    enabled && unavailableKeyHash === keyHash && query.isFetching && query.data === undefined && query.error === null;
  const isUnavailable = rawUnavailable || retainedUnavailable;
  const data = useMemo(
    /** Flatten loaded pages in server relevance order and clear retained hits on access failures. */
    () => {
      const pages = query.data?.pages;
      if (isUnauthorized || !pages || pages.length === 0) return undefined;
      const latest = pages[pages.length - 1]!;
      return {
        pages,
        items: pages.flatMap(/** Flatten items in server relevance order. */ (page) => page.items),
        total: latest.total,
        facets: latest.facets as SearchFacetCounts,
        revision: latest.revision,
      };
    },
    [isUnauthorized, query.data],
  );

  return {
    data,
    items: data?.items ?? [],
    total: data?.total ?? 0,
    facets: data?.facets,
    revision: data?.revision,
    error: query.error,
    isPending: query.isPending,
    isFetching: query.isFetching,
    isFetchingNextPage: query.isFetchingNextPage,
    hasNextPage: !isUnauthorized && query.hasNextPage,
    isUnavailable,
    isUnauthorized,
    cursorResetNotice: resetNoticeKey === keyHash,
    dismissCursorResetNotice,
    fetchNextPage,
    refetch,
  };
}

/** Query ranked Library benchmarks from `GET /search/benchmarks` with cursor paging and SSE wakes. */
export function useRankedBenchmarkSearch(
  devUserId: string,
  state: RankedUrlState,
  enabled = true,
  omitDisplayMetrics = false,
): RankedSearchHookResult<BenchmarkHit> {
  const omit = Boolean(devUserId) && omitDisplayMetrics;
  return useRankedSearchPages(
    "benchmarks",
    devUserId,
    state,
    enabled,
    omit,
    /** Forward ranked query fields to `searchBenchmarks`. */
    (query: RankedSearchQuery, options) => searchBenchmarks(omit ? { ...query, omitDisplayMetrics: true } : query, options),
  );
}

/** Query ranked evaluation tasks from `GET /search/tasks` with optional `datasetId` scope. */
export function useRankedTaskSearch(
  devUserId: string,
  state: RankedUrlState,
  enabled = true,
): RankedSearchHookResult<TaskHit> {
  return useRankedSearchPages("tasks", devUserId, state, enabled, false, searchTasks);
}
