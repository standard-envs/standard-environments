import { useEffect, useMemo, useRef, useState } from "react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";

import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { MAX_TIMEOUT_MS } from "@/lib/timers";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { zeroQueryStatus } from "@/lib/zero-query";
import {
  useZeroActivityInFlight,
  useZeroActivityInFlightDeltas,
  useZeroActivityLaunches,
  type ZeroActivityInFlightCount,
  type ZeroActivityInFlightDelta,
  type ZeroActivityLaunchBucket,
} from "@/lib/zero-reads";

import {
  fetchActivity,
  type Activity,
  type InFlight,
  type PluginUse,
  type PluginUserUse,
} from "./activity-client";

const DAY_MS = 24 * 60 * 60 * 1000;

/** Unicode code-point string comparator matching Python `str` ordering. */
function byCodePoint(left: string, right: string): number {
  if (left === right) return 0;
  const leftIter = left[Symbol.iterator]();
  const rightIter = right[Symbol.iterator]();
  for (;;) {
    const a = leftIter.next();
    const b = rightIter.next();
    if (a.done || b.done) return a.done ? -1 : 1;
    if (a.value !== b.value) return (a.value.codePointAt(0) ?? 0) - (b.value.codePointAt(0) ?? 0);
  }
}

export const activityKeys = {
  all: ["activity"] as const,
  /** The key of one window's read, `days` long. */
  window: (days: number) => ["activity", days] as const,
};

/** The start of a window `days` long that ends at `asOfMs`, as the API reads `since`. */
function sinceDaysAgo(days: number, asOfMs = Date.now()): string {
  return new Date(asOfMs - days * DAY_MS).toISOString();
}

/** Inputs needed to fold Zero Activity projections into the REST `Activity` shape. */
export type ZeroActivityInput = {
  readonly inFlight: readonly ZeroActivityInFlightCount[];
  readonly inFlightDeltas: readonly ZeroActivityInFlightDelta[];
  readonly launches: readonly ZeroActivityLaunchBucket[];
  readonly days: number;
  readonly now: number;
};

/** Aggregate replicated base counts, unfolded deltas, and 1ms launch buckets into `Activity`. */
export function activityFromZero({ inFlight, inFlightDeltas, launches, days, now }: ZeroActivityInput): Activity {
  const cutoff = now - days * DAY_MS;
  const activeCounts = new Map<string, InFlight>();
  /** Accumulate an in-flight delta or folded count by `(source, name, status)`. */
  const addInFlight = (source: string, name: string, status: string, delta: number) => {
    if ((source !== "jobs" && source !== "plugins") || delta === 0) return;
    const key = JSON.stringify([source, name, status]);
    const existing = activeCounts.get(key);
    if (existing) activeCounts.set(key, { ...existing, count: existing.count + delta });
    else activeCounts.set(key, { source, name, status, count: delta });
  };
  for (const row of inFlight) addInFlight(row.source, row.name, row.status, row.count);
  for (const row of inFlightDeltas) addInFlight(row.source, row.name, row.status, row.delta);

  const sortedInFlight = [...activeCounts.values()]
    .filter(/** Drop groups whose deltas cancelled their folded count. */ (row) => row.count > 0)
    .sort(/** Match `read_activity`: source asc, count desc, name asc, status asc. */ (left, right) =>
      byCodePoint(left.source, right.source)
      || right.count - left.count
      || byCodePoint(left.name, right.name)
      || byCodePoint(left.status, right.status));

  const byUser = new Map<string, { plugin: string; userId: string | null; launches: number }>();
  for (const bucket of launches) {
    if (bucket.bucketAt < cutoff || bucket.launches <= 0) continue;
    const userId = bucket.userId ?? null;
    const key = JSON.stringify([bucket.plugin, userId]);
    const existing = byUser.get(key);
    if (existing) existing.launches += bucket.launches;
    else byUser.set(key, { plugin: bucket.plugin, userId, launches: bucket.launches });
  }

  const pluginTotals = new Map<string, { launches: number; users: number }>();
  for (const entry of byUser.values()) {
    const totals = pluginTotals.get(entry.plugin) ?? { launches: 0, users: 0 };
    totals.launches += entry.launches;
    if (entry.userId !== null) totals.users += 1;
    pluginTotals.set(entry.plugin, totals);
  }

  const pluginUse: PluginUse[] = [...pluginTotals.entries()]
    .map(/** Shape per-plugin rollup matching `PluginUse`. */ ([plugin, stats]) => ({ plugin, launches: stats.launches, users: stats.users }))
    .sort(/** Match `read_activity`: launches desc, plugin asc. */ (left, right) =>
      right.launches - left.launches || byCodePoint(left.plugin, right.plugin));

  const pluginUseByUser: PluginUserUse[] = [...byUser.values()]
    .map(/** Shape per-person launch count matching `PluginUserUse`. */ (entry) => ({ plugin: entry.plugin, userId: entry.userId, launches: entry.launches }))
    .sort(/** Match `read_activity`: plugin asc, launches desc, userId asc. */ (left, right) =>
      byCodePoint(left.plugin, right.plugin)
      || right.launches - left.launches
      || byCodePoint(left.userId ?? "", right.userId ?? ""));

  return { since: new Date(cutoff).toISOString(), inFlight: sortedInFlight, pluginUse, pluginUseByUser };
}

/** The owner's activity over the last `days`, reading Zero first and falling back to REST
 *  only when Zero cannot answer; arms one one-shot expiry at the nearest window boundary. */
export function useActivity(days: number) {
  const inFlight = useZeroActivityInFlight(true);
  const inFlightDeltas = useZeroActivityInFlightDeltas(true);
  const launches = useZeroActivityLaunches(true);
  const fromZero = Array.isArray(inFlight) && Array.isArray(inFlightDeltas) && Array.isArray(launches);
  const zeroPending = [inFlight, inFlightDeltas, launches].some(/** Check whether any Activity replica view is pending. */ (rows) => rows === ZERO_PENDING);
  const fallback = !fromZero && !zeroPending;

  const [{ now, tick }, setClock] = useState(/** Initialize rolling window clock and re-arm tick at mount. */ () => ({ now: Date.now(), tick: 0 }));
  const boundaryFloorRef = useRef(0);
  const errorsAtLastSuccessRef = useRef(new Map<number, number>());
  const refetchedExpiredLaunchRef = useRef(new Map<number, string>());

  useLiveSubjects([fallback && liveSubject.activity], activityKeys.all);
  const rest = useQuery({
    queryKey: activityKeys.window(days),
    queryFn: /** Fetch REST fallback snapshot from at least the latest crossed boundary. */ ({ signal }) =>
      fetchActivity(sinceDaysAgo(days, Math.max(Date.now(), boundaryFloorRef.current)), signal),
    enabled: fallback,
    staleTime: 0,
    placeholderData: keepPreviousData,
  });

  const windowMs = days * DAY_MS;
  const restOldestMs = fallback && !rest.isPlaceholderData && rest.data?.oldestLaunchAt
    ? Date.parse(rest.data.oldestLaunchAt)
    : Number.NaN;
  const nextExpiry = useMemo(/** Earliest future instant when a launch leaves the active Zero or fallback window. */ () => {
    if (fromZero && Array.isArray(launches)) {
      let earliest: number | undefined;
      for (const row of launches) {
        if (row.launches <= 0) continue;
        const expiry = row.bucketAt + windowMs + 1;
        if (expiry > now && (earliest === undefined || expiry < earliest)) earliest = expiry;
      }
      return earliest;
    }
    if (Number.isFinite(restOldestMs)) {
      const expiry = restOldestMs + windowMs + 1;
      return expiry > now ? expiry : undefined;
    }
    return undefined;
  }, [fromZero, launches, restOldestMs, windowMs, now]);

  const {
    refetch: refetchRest,
    data: restData,
    isFetching: restIsFetching,
    isPlaceholderData: restIsPlaceholderData,
    isError: restIsError,
    errorUpdateCount,
    dataUpdatedAt,
  } = rest;
  const restOldestIso = restData?.oldestLaunchAt ?? null;

  // One-shot expiry timer: re-arms only when a clamped MAX_TIMEOUT_MS step, early clock jump, or new bucket remains.
  useEffect(/** Arm one one-shot boundary timer to advance the clock or refetch idle REST fallback. */ () => {
    if (nextExpiry === undefined) return;
    const delay = Math.max(0, nextExpiry - Date.now());
    if (delay === 0 && restIsFetching) return;
    const timer = setTimeout(/** Advance clock past boundary, refetching REST only once wall clock reaches `nextExpiry`. */ () => {
      const firedAt = Date.now();
      setClock(/** Advance clock timestamp and increment re-arm tick. */ (prev) => ({ now: firedAt, tick: prev.tick + 1 }));
      if (firedAt >= nextExpiry) {
        boundaryFloorRef.current = Math.max(boundaryFloorRef.current, firedAt);
        if (fallback && restOldestIso) refetchedExpiredLaunchRef.current.set(days, restOldestIso);
        if (fallback) void refetchRest();
      }
    }, Math.min(delay, MAX_TIMEOUT_MS));
    return /** Cancel pending boundary timeout cleanly. */ () => clearTimeout(timer);
  }, [nextExpiry, now, tick, fallback, days, restOldestIso, refetchRest, restIsFetching]);

  // Late or reused expired snapshot: if a healthy REST snapshot arrives already past `now`, replace it once.
  useEffect(/** Refetch once when a healthy REST fallback snapshot arrives already past `now`. */ () => {
    if (!fallback || restIsError || restIsFetching || restIsPlaceholderData || !restOldestIso) return;
    if (!Number.isFinite(restOldestMs) || restOldestMs + windowMs + 1 > now) return;
    if (refetchedExpiredLaunchRef.current.get(days) === restOldestIso) return;
    refetchedExpiredLaunchRef.current.set(days, restOldestIso);
    boundaryFloorRef.current = Math.max(boundaryFloorRef.current, now, restOldestMs + windowMs + 1);
    void refetchRest();
  }, [fallback, restIsError, restIsFetching, restIsPlaceholderData, restOldestIso, restOldestMs, windowMs, now, days, refetchRest]);

  // Reset consecutive-error baseline per window on every successful read so recovered outages start backoff at 30s.
  useEffect(/** Snapshot cumulative error count per window whenever a REST read completes without error. */ () => {
    if (dataUpdatedAt > 0 && !restIsError) {
      errorsAtLastSuccessRef.current.set(days, errorUpdateCount);
    }
  }, [days, dataUpdatedAt, restIsError, errorUpdateCount]);

  // Failure-only backoff: recover when a crossed-boundary fallback refetch fails with retained stale launches.
  useEffect(/** Retry a failed post-boundary REST fallback read with failure-only exponential backoff. */ () => {
    if (!fallback || !restIsError || restIsFetching || restIsPlaceholderData) return;
    if (!Number.isFinite(restOldestMs) || restOldestMs + windowMs + 1 > now) return;
    const consecutive = Math.max(1, errorUpdateCount - (errorsAtLastSuccessRef.current.get(days) ?? 0));
    const backoffMs = Math.min(30_000 * 2 ** (consecutive - 1), MAX_TIMEOUT_MS);
    const timer = setTimeout(/** Retry failed boundary refetch after backoff wait. */ () => {
      void refetchRest();
    }, backoffMs);
    return /** Cancel pending failure-recovery timer cleanly. */ () => clearTimeout(timer);
  }, [fallback, restIsError, restIsFetching, restIsPlaceholderData, restOldestMs, windowMs, now, days, errorUpdateCount, refetchRest]);

  const replicaData = useMemo(/** Derive `Activity` snapshot cleanly from Zero slices. */ () => (fromZero ? activityFromZero({ inFlight, inFlightDeltas, launches, days, now }) : undefined), [fromZero, inFlight, inFlightDeltas, launches, days, now]);
  const data = replicaData ?? rest.data;
  const status = zeroQueryStatus(fromZero, rest, zeroPending);
  return { ...rest, ...status, isPlaceholderData: fromZero ? false : rest.isPlaceholderData, data };
}
