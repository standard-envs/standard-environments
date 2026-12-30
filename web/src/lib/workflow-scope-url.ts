"use client";

import { useLayoutEffect, useMemo, useRef, useSyncExternalStore } from "react";
import { z } from "zod";
import { appendFacetFilters, fitsSeatFilterBytes, hasFacetFilters, invalidFilterText, normalizeSeatPredicates } from "@/data/leaderboard-filters";
import { LEADERBOARD_GROUP_FIELDS, type FacetFilters } from "@/lib/leaderboard-facets";
import { benchmarkDetailKind } from "@/lib/benchmark-views";
import { replaceUrl } from "@/lib/url-view";
import { pushLeaderboardView } from "./leaderboard-group-selection";

const EVENT = "ge-leaderboard-workflow";
const PARAMS = ["kind", "step", "group_by", "seat_filter", "min_score", "max_score", "include_unscored"];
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
  else pushLeaderboardView(url);
  window.dispatchEvent(new Event(EVENT));
}

/** The filters and grouping shared by the benchmark's Leaderboard views. */
export function useWorkflowScope() {
  const url = useSyncExternalStore(subscribe, read, serverSnapshot);
  const scope = useMemo(() => parseScope(url), [url]);
  return { ...scope, setScope: writeScope };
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
    if (refused || (removed && !hasReplacement) || (changedViewer && benchmarkDetailKind(window.location.pathname))) {
      writeScope(undefined, "", true);
    }
    previous.current = { viewerId, removedAt: removed ? removedAt : last };
  }, [viewerId, refused, removedAt, hasReplacement]);
}
