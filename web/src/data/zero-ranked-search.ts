"use client";

import { useMemo, useState } from "react";

import type { SearchFacetCounts } from "@/components/search/types";
import { useIdentity } from "@/lib/identity";
import { useZeroConnectionWait, useZeroSlow } from "@/lib/zero-connection";
import { useZeroReadClient } from "@/lib/zero-reads";
import { lowerUuid, queries } from "../../../services/zero/src/queries";
import { SEARCH_AXES } from "../../../services/zero/src/search-words";
import { datasetCollectionFromZero } from "./datasets-zero";
import { hasAnySearchV2Filter, type RankedUrlState } from "./search-v2-url";
import {
  countFacets, FILTER_AXES, matchZeroSearch, normalizeZeroSearchWords, rankBenchmarks, rankTasks,
  type ZeroSearchRows, type ZeroTaskHit,
} from "./zero-search-codec";
import { benchmarkCard, readPublications, readTasks, taskCards, taskWindow } from "./zero-search-hydration";
import { useSearchViews, type SearchRead } from "./zero-search-views";

const PAGE = 50;
type Surface = "benchmark" | "task";
type Selection = { surface: Surface; state: RankedUrlState; scopeLimit?: number };

/** A scope without search terms follows the canonical keyset, including gaps in the ordinals. */
function scopedPage(read: SearchRead, datasetId: string, limit: number, rows: ZeroSearchRows) {
  const open = read(queries.canonicalBenchmarks.taskCount({ datasetId, part: "open" }));
  const keyed = read(queries.canonicalBenchmarks.taskCount({ datasetId, part: "keyed" }));
  const hits: ZeroTaskHit[] = [];
  let after: number | undefined;
  while (hits.length < limit) {
    const page = read(queries.canonicalBenchmarks.tasks({ datasetId, limit: PAGE, ...(after === undefined ? {} : { after }) }));
    if (!page) return;
    const last = hits.length + PAGE === limit;
    for (const { ordinal } of page.slice(0, last ? PAGE + 1 : PAGE)) {
      hits.push({ datasetId, ordinal, score: 0, reason: "filter" });
    }
    if (page.length <= PAGE || last) break;
    after = page[PAGE - 1].ordinal;
  }
  if (open === undefined || keyed === undefined) return;
  const buckets = new Map(rows.facets.filter(/** One publication's stored counts. */ row => row.datasetId === datasetId)
    .map(/** Index by axis. */ row => [row.axis, row.vals]));
  const facets: SearchFacetCounts = {};
  for (const [axis, , name] of FILTER_AXES) {
    facets[name] = Object.fromEntries((buckets.get(axis) ?? []).map(/** Use the full count before paging. */ ([value, count]) => [value, count]));
  }
  return { hits, facets, total: open + keyed };
}

/** Read the full authorized input before calculating ranks or facet counts. */
function selectResults(read: SearchRead, key: string) {
  const { surface, state, scopeLimit }: Selection = JSON.parse(key);
  const { q, datasetId, filters } = state;
  const globalTasks = surface === "task" && datasetId === null;
  const axes = SEARCH_AXES.filter(/** Global task deduplication needs two additional axes. */ axis => {
    if (axis === "shared" || axis === "superseded") return globalTasks;
    return axis !== "runtime" || surface === "task" || filters.minRuntimeSec !== null || filters.maxRuntimeSec !== null;
  });
  const publications = read(queries.datasets.list({}));
  const facets = read(queries.search.facets({ axes }));
  // Review finding (sync fewer candidates) declined. ADR-0119 packs current pins separately.
  // Global word rarity includes the viewer's standalone tasks even when they lack the word.
  const keyed = globalTasks ? read(queries.search.keyedTasks({})) : [];
  const words = normalizeZeroSearchWords(q).map(/** One view per distinct normalized word. */ word => read(queries.search.word({ word })));
  if (!publications || !facets || !keyed || words.some(/** Empty arrays are answers. */ rows => !rows)) return;
  const catalog = datasetCollectionFromZero(publications);
  if (!catalog) return;
  const rows: ZeroSearchRows = { datasets: catalog.items, facets, keyed, words: words.flatMap(/** Combine answered views. */ rows => rows!) };
  const scope = catalog.items.find(/** Preserve the header even for an empty result. */ dataset => dataset.id === datasetId);
  if (surface === "task" && scopeLimit && scope) {
    const page = scopedPage(read, scope.id, scopeLimit, rows);
    return page && { surface, rows, scope, ...page };
  }
  const matches = matchZeroSearch(state, rows, surface);
  const counts = countFacets(matches, facets);
  if (surface === "task") {
    const hits = rankTasks(matches);
    return { surface, rows, scope, hits, total: hits.length, facets: counts };
  }
  const hits = rankBenchmarks(matches);
  return { surface, rows, scope, hits, total: hits.length, facets: counts };
}

/** Check the UUID format when the caller supplies a scope. */
function validScope(datasetId: string | null) {
  return datasetId === null || lowerUuid.safeParse(datasetId).success;
}

/** Reset the window on a committed selection change and bind every read to this connection. */
function useRankedInput(viewer: string, state: RankedUrlState, surface: Surface, enabled: boolean) {
  const { identity } = useIdentity();
  const zero = useZeroReadClient();
  const { connected, epoch, wait } = useZeroConnectionWait(zero);
  const terms = normalizeZeroSearchWords(state.q).length > 0 || hasAnySearchV2Filter(state.filters);
  const datasetId = surface === "task" ? state.datasetId?.toLowerCase() ?? null : null;
  const active = enabled && (terms || datasetId !== null);
  const valid = !!viewer && viewer === identity.userId && validScope(datasetId);
  const [attempt, retry] = useState(0);
  const selection = JSON.stringify({ surface, state: { ...state, datasetId } });
  const key = JSON.stringify([viewer, selection, active]);
  const initial = { key, requested: PAGE, settled: 0 };
  const [window, setWindow] = useState(initial);
  const { requested, settled } = window.key === key ? window : initial;
  if (window.key !== key) setWindow(initial);
  const fallback = settled > 0 && settled < requested ? settled : undefined;
  const client = active && valid && connected ? zero : undefined;
  const connection = useMemo(/** Bind views to this viewer and connection. */ () =>
    client && { zero: client, epoch, viewer },
  [client, epoch, viewer]);
  /** A scope without terms loads one more canonical member page on expansion. */
  const scoped = (scopeLimit: number) => JSON.stringify({ surface, state: { ...state, datasetId }, scopeLimit });
  const input = useSearchViews(connection, terms ? selection : scoped(requested), selectResults,
    attempt, !terms && fallback ? scoped(fallback) : undefined);
  return {
    connection, requested, settled, fallback, attempt, waitKey: JSON.stringify([key, attempt]), active, input,
    unavailable: active && (!valid || !wait || input.failed),
    refetch: /** Reopen unanswered views. */ () => retry(value => value + 1),
    settle: /** Both the selection and its cards have answered. */ () => setWindow({ key, requested, settled: requested }),
    fetchNextPage: /** Ignore repeated requests until both views settle, even after the deadline. */ () => {
      if (requested !== settled) return;
      setWindow(current => current.key === key && current.requested === requested
        ? { key, requested: settled + PAGE, settled } : current);
    },
  };
}

/** Show the last settled window during either the ordinal read or the card read. */
function visibleLimit(input: ReturnType<typeof useRankedInput>, display: { expanding?: boolean }) {
  return input.input.expanding || display.expanding ? input.settled : input.requested;
}

/** When cards are missing, keep paging available and defer the total until the last page. */
function usePage<Card>(
  input: ReturnType<typeof useRankedInput>, display: { failed: boolean; expanding?: boolean }, cards: Card[] | undefined,
) {
  const { active, waitKey, refetch, fetchNextPage } = input;
  const data = input.input.data;
  const limit = visibleLimit(input, display);
  const answered = cards && limit === input.requested && !display.failed && !input.input.failed;
  if (answered && input.settled !== limit) input.settle();
  const waiting = active && !display.failed && !input.unavailable && !answered;
  const slow = useZeroSlow(waiting, waitKey);
  const hasNextPage = !!data && data.hits.length > limit;
  let total = cards && data?.total;
  if (data && cards && cards.length < Math.min(data.hits.length, limit)) {
    total = hasNextPage ? undefined : cards.length;
  }
  return {
    items: cards ?? [], total,
    facets: display.failed ? undefined : data?.facets, scope: data?.scope, hasNextPage,
    isPending: waiting && !slow && !cards, isFetchingNextPage: waiting && !slow && !!input.fallback,
    isUnavailable: input.unavailable || display.failed || !!slow, refetch, fetchNextPage,
  };
}

/** Rank Library publications locally and hydrate only the expanded window and one lookahead. */
export function useRankedBenchmarkSearch(viewer: string, state: RankedUrlState, enabled = true) {
  const input = useRankedInput(viewer, state, "benchmark", enabled);
  const data = input.input.data;
  const hits = data?.surface === "benchmark" ? data.hits : undefined;
  /** Include the first publication beyond the visible window. */
  const key = (limit: number) => hits && JSON.stringify([...new Set(hits.slice(0, limit + 1)
    .map(/** Canonical publication ID. */ hit => hit.datasetId))].sort());
  const display = useSearchViews(input.connection, key(input.requested), readPublications,
    input.attempt, input.fallback ? key(input.fallback) : undefined);
  const datasets = new Map(data?.rows.datasets.map(/** Current catalog entries. */ row => [row.id, row]));
  const items = display.data && hits?.slice(0, visibleLimit(input, display)).flatMap(/** Skip a missing summary until it returns. */ hit => {
    const card = benchmarkCard(hit, datasets.get(hit.datasetId)!, display.data?.get(hit.datasetId));
    return card ? [card] : [];
  });
  return usePage(input, display, items);
}

/** Search global or scoped tasks, restoring score order after the two card reads. */
export function useRankedTaskSearch(viewer: string, state: RankedUrlState, enabled = true) {
  const input = useRankedInput(viewer, state, "task", enabled);
  const data = input.input.data;
  /** Include the first task beyond the visible window. */
  const key = (limit: number) => data?.surface === "task" ? taskWindow(data.hits.slice(0, limit + 1)) : undefined;
  const display = useSearchViews(input.connection, key(input.requested), readTasks,
    input.attempt, input.fallback ? key(input.fallback) : undefined);
  const limit = visibleLimit(input, display);
  const items = useMemo(/** Decode timing evidence once for the visible cards. */ () =>
    display.data && data?.surface === "task" ? taskCards(data.hits.slice(0, limit), display.data, data.rows, state.q) : undefined,
  [data, display.data, limit, state.q]);
  return usePage(input, display, items);
}
