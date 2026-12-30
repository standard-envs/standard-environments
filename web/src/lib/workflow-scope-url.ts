"use client";

import { useCallback, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { z } from "zod";
import { appendFacetFilters, fitsSeatFilterBytes, hasFacetFilters, invalidFilterText, leaderboardReceipt, normalizeSeatPredicates, type Workflows } from "@/data/leaderboard-filters";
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
  return { ...scope, requestedStep: scope.filters?.step, setScope: writeScope };
}

type ZeroVersion = { comparison?: string; updatedAt: number; steps: readonly string[] };
type StepDescriptor = { steps: readonly string[]; zero?: ZeroVersion; restReceipt?: number };
type KnownSteps = StepDescriptor & { scope: string; restFence?: number };

/** Apply the URL step wherever the current comparison still offers it. */
export function useLeaderboardStepFilters(requested: FacetFilters | undefined, scope: string) {
  const [known, setKnown] = useState<KnownSteps>();
  const steps = known?.scope === scope ? known.steps : undefined;
  const filters = useMemo(/** Keep other predicates and leave the shared link intact. */ () => {
    if (!requested?.step || !steps || steps.includes(requested.step)) return requested;
    const overall = { ...requested, step: undefined };
    return hasFacetFilters(overall) ? overall : undefined;
  }, [requested, steps]);

  const remember = useCallback(/** Keep Zero versions separate from the order of REST answers. */ (answer?: StepDescriptor) => {
    const restFence = leaderboardReceipt();
    setKnown((previous) => {
      if (!answer) return undefined;
      const current = previous?.scope === scope ? previous : undefined;
      const { steps, zero, restReceipt = 0 } = answer;
      if (zero) {
        const prior = current?.zero;
        if (prior && prior.comparison === zero.comparison) {
          if (zero.updatedAt < prior.updatedAt) return previous;
          if (zero.updatedAt === prior.updatedAt && steps.length === prior.steps.length && steps.every((step, i) => step === prior.steps[i])) return previous;
        }
        return { ...current, scope, steps, zero, restFence };
      }
      if (current?.restFence !== undefined && restReceipt <= current.restFence) return previous;
      if (current?.restReceipt !== undefined && restReceipt <= current.restReceipt) return previous;
      return { ...current, scope, steps, restReceipt };
    });
  }, [scope]);

  return [filters, remember] as const;
}

/** Learn from the committed page, including an empty step list, and forget revoked results. */
export function useRememberLeaderboardSteps(
  remember: (answer?: StepDescriptor) => void,
  read: { data?: { building?: boolean; workflows?: Workflows; restReceipt?: number } | null; isPlaceholderData: boolean; dataUpdatedAt: number; fromZero?: boolean },
  refused: boolean,
  zeroComparison?: string,
) {
  const { data, isPlaceholderData, dataUpdatedAt, fromZero } = read;
  const restReceipt = data?.restReceipt;
  // Group and model summaries declare modes from task flags. Their empty steps cannot
  // retire a verifier step when the result page has no descriptor.
  const steps = !isPlaceholderData && !data?.building ? data?.workflows?.steps : undefined;
  useLayoutEffect(() => {
    if (refused) remember();
    else if (steps) remember({ steps, restReceipt, zero: fromZero ? { comparison: zeroComparison, updatedAt: dataUpdatedAt, steps } : undefined });
  }, [remember, refused, steps, dataUpdatedAt, fromZero, zeroComparison, restReceipt]);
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
