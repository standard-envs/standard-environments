"use client";

import { createContext, createElement, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { z } from "zod";
import type { UseQueryResult } from "@tanstack/react-query";

import { comparisonArgs, comparisonRequestKey, type ComparisonArgs } from "../../../services/zero/src/comparison";
import { benchmarkFromWire, benchmarkWireSchema } from "@/data/custom-benchmarks-client";
import { groupsSchema, pageSchema } from "@/data/custom-benchmark-leaderboard";
import { API_BASE_URL } from "@/lib/api-base";
import { useIdentity } from "@/lib/identity";
import { useInvalidateZeroReadClient, useZeroReadClient, zeroReadQueries } from "@/lib/zero-reads";

const documentSchema = z.object({
  version: z.literal(1), source_version: z.number().int().nonnegative(), benchmark: benchmarkWireSchema.transform(benchmarkFromWire),
  groups: groupsSchema.pick({ archived: true, groups: true }), page: pageSchema,
  metrics: z.record(z.string(), z.unknown()),
});
const rowIdentitySchema = z.object({
  userId: z.string(), benchmarkId: z.string(), requestKey: z.string(),
  generation: z.number(), publishedGeneration: z.number(), updatedAt: z.number(),
});
const rowSchema = z.discriminatedUnion("state", [
  rowIdentitySchema.extend({ state: z.literal("ready"), document: documentSchema }),
  rowIdentitySchema.extend({ state: z.literal("unavailable"), sourceVersion: z.number().int().nonnegative(), document: z.null().optional() }),
]);
type ComparisonRow = z.infer<typeof rowSchema>;

type ComparisonRead = ReturnType<typeof useOwnedZeroComparison>;
const SharedComparisonContext = createContext<{ zero: ReturnType<typeof useZeroReadClient>; key?: string; read: ComparisonRead; enabled: boolean } | undefined>(undefined);

/** Identify a valid viewport without allowing malformed route input to reuse another read. */
function comparisonScope(input: ComparisonArgs, userId: string) {
  const parsed = comparisonArgs.safeParse(input);
  return parsed.success ? JSON.stringify([userId, comparisonRequestKey(parsed.data)]) : undefined;
}

/** Give each new revocation a fresh REST cache key even when the clock repeats or moves backward. */
function nextRevocationBoundary(previous: number) {
  return Math.max(Date.now(), previous + 1);
}

/** Share an existing read only with descendants using the same viewer, replica, and viewport. */
export function ZeroComparisonProvider({ input, value, enabled = true, children }: {
  input: ComparisonArgs; value: ComparisonRead; enabled?: boolean; children: ReactNode;
}) {
  const zero = useZeroReadClient();
  const { identity } = useIdentity();
  return createElement(SharedComparisonContext.Provider, { value: { zero, key: comparisonScope(input, identity.userId), read: value, enabled } }, children);
}

/** Reuse the page owner's read for the same key; selections and other pages keep their own subscriptions. */
export function useZeroComparison(input: ComparisonArgs, enabled = true) {
  const inherited = useContext(SharedComparisonContext);
  const zero = useZeroReadClient();
  const { identity } = useIdentity();
  const key = comparisonScope(input, identity.userId);
  const shared = enabled && key !== undefined && inherited?.enabled && inherited.key === key && inherited.zero === zero;
  const owned = useOwnedZeroComparison(input, enabled && !shared);
  return shared ? inherited.read : owned;
}

/** Render only the current viewer's live comparison; cold or revoked reads require fresh REST fallback. */
function useOwnedZeroComparison(input: ComparisonArgs, enabled: boolean) {
  const zero = useZeroReadClient();
  const invalidateZero = useInvalidateZeroReadClient();
  const { identity } = useIdentity();
  const valid = comparisonArgs.safeParse(input);
  const requestKey = valid.success ? comparisonRequestKey(valid.data) : "";
  const key = JSON.stringify([identity.userId, requestKey]);
  const args = useMemo(() => {
    if (!requestKey) return undefined;
    const parsed = comparisonArgs.parse(input);
    return { ...parsed, benchmarkId: parsed.benchmarkId.toLowerCase(), groupId: parsed.groupId?.toLowerCase() ?? null };
  }, [requestKey]); // eslint-disable-line react-hooks/exhaustive-deps
  const [connection, setConnection] = useState<{ zero: typeof zero; connected: boolean }>();
  const connected = !!zero && (connection?.zero === zero ? connection.connected : zero.connection.state.current.name === "connected");
  const [snapshot, setSnapshot] = useState<{ key: string; zero: typeof zero; row?: ComparisonRow; removedAt: number }>();
  const [denial, setDenial] = useState<{ key: string; zero: typeof zero }>();
  const denied = denial?.key === key && denial.zero === zero;
  const [fallbackKey, setFallbackKey] = useState("");
  if (!enabled && snapshot?.row) setSnapshot({ ...snapshot, row: undefined });
  if (!enabled && fallbackKey) setFallbackKey("");
  useEffect(() => {
    let active = true;
    let wasConnected = zero?.connection.state.current.name === "connected";
    // Bind provider changes after connection callbacks have flushed, including an offline replacement.
    queueMicrotask(() => {
      if (active) setSnapshot((previous) => {
        if (!previous || previous.zero === zero) return previous;
        const needsFreshBoundary = previous.row !== undefined || previous.removedAt === 0;
        const removedAt = needsFreshBoundary ? nextRevocationBoundary(previous.removedAt) : previous.removedAt;
        return { ...previous, zero, row: undefined, removedAt };
      });
    });
    const unsubscribe = zero?.connection.state.subscribe((state) => {
      setConnection({ zero, connected: state.name === "connected" });
      if (state.name !== "connected" && wasConnected) setSnapshot((previous) => previous ? { ...previous, row: undefined, removedAt: nextRevocationBoundary(previous.removedAt) } : previous);
      wasConnected = state.name === "connected";
    });
    return () => { active = false; unsubscribe?.(); };
  }, [zero]);
  useEffect(() => {
    if (!enabled || !zero || !connected || !args || denied) return;
    let active = true;
    const view = zero.materialize(zeroReadQueries.comparisons.page(args), { ttl: 60 });
    const unsubscribe = view.addListener((value) => {
      if (!active) return;
      const parsed = rowSchema.safeParse(value);
      const row = parsed.success && parsed.data.userId === identity.userId && parsed.data.benchmarkId === args.benchmarkId && parsed.data.requestKey === requestKey && (parsed.data.state === "unavailable" || (parsed.data.document.benchmark.benchmarkId === args.benchmarkId && parsed.data.document.page.offset === args.offset)) ? parsed.data : undefined;
      setSnapshot((previous) => {
        let removedAt = 0;
        if (previous?.key === key) {
          removedAt = previous.removedAt;
          if (!row && previous.row) removedAt = nextRevocationBoundary(previous.removedAt);
        }
        return { key, zero, row, removedAt };
      });
    });
    return () => { active = false; unsubscribe(); view.destroy(); };
  }, [zero, connected, enabled, args, key, requestKey, identity.userId, denied]);
  useEffect(() => {
    if (!enabled) return;
    const timer = setTimeout(() => setFallbackKey(key), 750);
    return () => clearTimeout(timer);
  }, [enabled, key]);
  useEffect(() => {
    if (!enabled || !connected || !requestKey || denied) return;
    const controller = new AbortController();
    let retry: ReturnType<typeof setTimeout> | undefined;
    let delay = 1000;
    let inFlight = false;
    /** Renew this mounted viewport without doing comparison work or gating its render. */
    const renew = () => {
      if (inFlight || controller.signal.aborted) return;
      inFlight = true;
      if (retry) { clearTimeout(retry); retry = undefined; }
      void fetch(`${API_BASE_URL}/sync/comparisons/renew`, {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ requestKeys: [requestKey] }), signal: controller.signal,
    }).then((response) => {
      if (controller.signal.aborted) return;
      if ([401, 403, 404].includes(response.status)) {
        if (zero) invalidateZero(zero);
        setDenial((previous) => previous?.key === key && previous.zero === zero ? previous : { key, zero });
        setSnapshot((previous) => previous?.key === key ? { ...previous, row: undefined, removedAt: nextRevocationBoundary(previous.removedAt) } : previous);
      } else if (!response.ok) throw new Error("Renewal unavailable");
      delay = 1000;
    }).catch(() => {
      if (controller.signal.aborted) return;
      retry = setTimeout(renew, delay); delay = Math.min(delay * 2, 30_000);
    }).finally(() => { inFlight = false; });
    };
    if (snapshot?.key === key && snapshot.removedAt > 0) renew();
    const timer = setInterval(renew, 60_000);
    return () => { clearInterval(timer); if (retry) clearTimeout(retry); controller.abort(); };
  }, [enabled, connected, requestKey, key, snapshot?.removedAt, snapshot?.key, zero, invalidateZero, denied]);
  const row = enabled && !denied && connected && snapshot?.key === key && snapshot.zero === zero ? snapshot.row : undefined;
  let freshAfter = 0;
  if (snapshot?.key === key) {
    const clientReplaced = snapshot.zero !== zero;
    const disconnectedPriorRow = !connected && snapshot.row !== undefined;
    if (clientReplaced || disconnectedPriorRow) freshAfter = Infinity;
    else freshAfter = snapshot.removedAt;
  }
  const document = row?.state === "ready" ? row.document : undefined;
  return {
    document, updatedAt: row?.updatedAt, revision: document && row ? `${row.publishedGeneration}:${row.updatedAt}` : undefined,
    sourceVersion: document?.source_version ?? (row?.state === "unavailable" ? row.sourceVersion : undefined),
    updating: !!document && !!row && row.generation > row.publishedGeneration,
    fallbackReady: Number.isFinite(freshAfter) && (!enabled || !process.env.NEXT_PUBLIC_GE_ZERO_URL || fallbackKey === key || freshAfter > 0 || row?.state === "unavailable"),
    freshAfter: enabled ? freshAfter : 0,
  };
}

/** Overlay a ready replica value without persisting it or exposing a pre-revocation REST result. */
export function comparisonReadResult<T>(query: UseQueryResult<T, Error>, data: T | undefined, freshAfter: number, updating = false, updatedAt = 0): UseQueryResult<T, Error> {
  if (data !== undefined) return { ...query, data, error: null, status: "success", isError: false, isPending: false, isSuccess: true,
    isLoading: false, isInitialLoading: false, isLoadingError: false, isRefetchError: false, isRefetching: updating,
    isFetching: updating, fetchStatus: updating ? "fetching" : "idle", isPaused: false, isPlaceholderData: false, dataUpdatedAt: updatedAt } as UseQueryResult<T, Error>;
  if (freshAfter > 0 && query.isPlaceholderData) return { ...query, data: undefined, status: "pending", isSuccess: false,
    isPending: true, isError: false, error: null, isPlaceholderData: false, isRefetchError: false, isLoadingError: false,
    isRefetching: false, isLoading: query.isFetching, isInitialLoading: query.isFetching } as UseQueryResult<T, Error>;
  return query;
}
