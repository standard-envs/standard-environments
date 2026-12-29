"use client";

import { useCallback, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { z } from "zod";
import { appendFacetFilters, fitsSeatFilterBytes, hasFacetFilters, invalidFilterText, normalizeSeatPredicates, type Workflows } from "@/data/leaderboard-filters";
import { LEADERBOARD_GROUP_FIELDS, type FacetFilters } from "@/lib/leaderboard-facets";
import { replaceUrl } from "@/lib/url-view";

const EVENT = "ge-leaderboard-workflow";
const PARAMS = ["kind", "step", "group_by", "seat_filter", "min_score", "max_score", "include_unscored"];
const BENCHMARK_DETAIL = /^\/benchmarks\/(?:custom\/[^/]+|(?!(?:custom|analyses)\/?$)[^/]+)\/?$/;
const values = z.array(z.string()).optional();
const predicates = z.array(z.strictObject({ seat: values, role: values, model: values, reasoning: values,
  harness: values, labels: z.record(z.string(), z.array(z.string())).optional() }));
const competitorKind = z.enum(["single", "team", "unresolved"]);

/** Observe history traversal and changes from another Leaderboard tab. */
function subscribe(listener: () => void) {
  window.addEventListener(EVENT, listener);
  window.addEventListener("popstate", listener);
  return () => {
    window.removeEventListener(EVENT, listener);
    window.removeEventListener("popstate", listener);
  };
}

/** Read the current browser query. */
function read() { return window.location.search; }

/** Render with the default workflow scope until hydration. */
function serverSnapshot() { return ""; }

/** Read valid shared predicates and omit entries that specify no matches. */
function seatPredicates(raw: string | null) {
  if (!raw || !fitsSeatFilterBytes(raw)) return undefined;
  try {
    const parsed = predicates.safeParse(JSON.parse(raw)).data;
    const normalized = parsed && normalizeSeatPredicates(parsed, { dropEmpty: true });
    return normalized?.length ? normalized : undefined;
  } catch { return undefined; }
}

/** Read a finite numeric bound, including zero. */
function bound(raw: string | null) {
  return raw?.trim() && Number.isFinite(Number(raw)) ? Number(raw) : undefined;
}

/** Use supported group names, retaining the saved Score band key. */
function groupField(raw: string | null) {
  const field = raw === "score_band" ? "score_bucket" : raw;
  if (field && (LEADERBOARD_GROUP_FIELDS.some(([name]) => name === field)
    || (field.startsWith("label:") && field.slice("label:".length).trim()))) return field;
  return "";
}

/** Decode the workflow part of a benchmark's address. */
function parseScope(search: string) {
  const query = new URLSearchParams(search);
  const low = bound(query.get("min_score")), high = bound(query.get("max_score"));
  const validRange = low === undefined || high === undefined || low <= high;
  const step = query.get("step");
  const filters = {
    competitor_kind: competitorKind.safeParse(query.get("kind")).data,
    step: step && !invalidFilterText(step) ? step : undefined,
    seat_filters: seatPredicates(query.get("seat_filter")),
    min_score: validRange ? low : undefined,
    max_score: validRange ? high : undefined,
    include_unscored: query.get("include_unscored") === "true" || undefined,
  };
  return { filters: hasFacetFilters(filters) ? filters as FacetFilters : undefined, groupBy: groupField(query.get("group_by")) };
}

/** Update just the workflow parameters, preserving the selected tab and comparison. */
function writeScope(filters?: FacetFilters, groupBy = "", replace = false) {
  const url = new URL(window.location.href);
  const previous = url.href;
  if (!filters && !groupBy && !PARAMS.some((name) => url.searchParams.has(name))) return;
  const query = new URLSearchParams();
  appendFacetFilters(query, filters);
  for (const name of PARAMS) url.searchParams.delete(name);
  for (const [name, value] of query) {
    let parameter = name;
    if (name === "seat_filters") parameter = "seat_filter";
    else if (name === "competitor_kind") parameter = "kind";
    url.searchParams.set(parameter, value);
  }
  if (groupBy) url.searchParams.set("group_by", groupBy);
  if (url.href === previous) return;
  if (replace) replaceUrl(url.href);
  else window.history.pushState(window.history.state, "", url);
  window.dispatchEvent(new Event(EVENT));
}

/** The filters and grouping shared by the benchmark's Leaderboard views. */
export function useWorkflowScope() {
  const url = useSyncExternalStore(subscribe, read, serverSnapshot);
  const scope = useMemo(() => parseScope(url), [url]);
  return { ...scope, setScope: writeScope };
}

/** Keep a shared step until the results identify the available steps. */
export function useLeaderboardStepFilters(requested: FacetFilters | undefined, scope: string) {
  const [seen, setSeen] = useState<{ scope: string; steps: readonly string[]; restAt: number; zeroAt: number }>();
  const known = seen?.scope === scope ? seen : undefined;
  const filters = useMemo(() => {
    if (!requested?.step || !known?.steps || known.steps.includes(requested.step)) return requested;
    const overall = { ...requested, step: undefined };
    return hasFacetFilters(overall) ? overall : undefined;
  }, [requested, known?.steps]);

  const remember = useCallback(/** Accept a settled descriptor for this comparison. */ (answer?: {
    steps: readonly string[]; updatedAt: number; fromZero?: boolean;
  }) => {
    const receivedAt = Date.now();
    setSeen(/** Keep the server and browser watermarks in their own clock domains. */ (previous) => {
      const current = previous?.scope === scope ? previous : undefined;
      if (!answer) return current ? undefined : previous;
      const { steps, updatedAt, fromZero } = answer;
      const { restAt = 0, zeroAt = 0 } = current ?? {};
      if (current && updatedAt <= (fromZero ? zeroAt : restAt)) return previous;
      // A REST entry cached before the replica was displayed cannot replace its descriptor.
      if (fromZero) return { scope, steps, zeroAt: updatedAt, restAt: Math.max(receivedAt, restAt) };
      return { scope, steps, zeroAt, restAt: updatedAt };
    });
  }, [scope]);

  return [filters, remember] as const;
}

/** Observe only committed, authorized results after their read settles. */
export function useRememberLeaderboardSteps(
  remember: ReturnType<typeof useLeaderboardStepFilters>[1],
  read: { data?: { building?: boolean; workflows?: Workflows } | null; isPlaceholderData: boolean; dataUpdatedAt: number; fromZero?: boolean },
  refused: boolean,
) {
  const settled = !!read.data && !read.data.building && !read.isPlaceholderData;
  const steps = read.data?.workflows?.steps;
  const { dataUpdatedAt: updatedAt, fromZero } = read;
  useLayoutEffect(/** Apply the descriptor before another user action starts a read. */ () => {
    if (refused) remember();
    else if (settled && steps) remember({ steps, updatedAt, fromZero });
  }, [refused, remember, settled, steps, updatedAt, fromZero]);
}

/** Clear a previous viewer's filters, a refused scope or a newly withdrawn page without a replacement. */
export function useClearWorkflowScope(viewerId: string, { refused = false, removedAt = 0, hasReplacement = false }: {
  refused?: boolean; removedAt?: number; hasReplacement?: boolean;
} = {}) {
  const previous = useRef({ viewerId, removedAt: 0 });
  useLayoutEffect(() => {
    const changedViewer = previous.current.viewerId !== viewerId;
    const last = changedViewer ? 0 : previous.current.removedAt;
    const removed = Number.isFinite(removedAt) && removedAt > last;
    if (refused || (removed && !hasReplacement) || (changedViewer && BENCHMARK_DETAIL.test(window.location.pathname))) {
      writeScope(undefined, "", true);
    }
    previous.current = { viewerId, removedAt: removed ? removedAt : last };
  }, [viewerId, refused, removedAt, hasReplacement]);
}
