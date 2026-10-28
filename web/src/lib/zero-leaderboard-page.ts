"use client";

import { createContext, createElement, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { z } from "zod";
import type { UseQueryResult } from "@tanstack/react-query";

import { leaderboardPageArgs, normalizedPage, pageKey } from "../../../services/zero/src/queries";
import { pageSchema, type BenchmarkLeaderboardPage } from "@/data/custom-benchmark-leaderboard";
import { useIdentity } from "@/lib/identity";
import { useZeroReadClient, zeroReadQueries } from "@/lib/zero-reads";

/** Rows a Zero page shows at once, as the REST route's `limit`. */
const PAGE_SIZE = 50;
const rowSchema = z.object({
  benchmarkId: z.string(), groupId: z.string(), partitionId: z.string(), pageId: z.string(),
  page: pageSchema, pageOrders: z.record(z.string(), z.array(z.number().int())),
  scoresUpdating: z.boolean(), scoresStale: z.boolean(), computedAt: z.number(),
});
type PageRow = z.infer<typeof rowSchema>;
/** The stored page a read names; a null group or partition is the first group and its default partition. */
export type ZeroPageInput = {
  benchmarkId: string; groupId?: string | null; partitionId?: string | null;
  revision?: string | null; offset?: number; sort?: readonly string[];
};

type PageRead = ReturnType<typeof useOwnedZeroLeaderboardPage>;
const SharedPageContext = createContext<{ zero: ReturnType<typeof useZeroReadClient>; key?: string; read: PageRead; enabled: boolean } | undefined>(undefined);

/** Identify a valid page selection per viewer, without the sort and offset that apply locally. */
function pageScope(input: ZeroPageInput, userId: string) {
  const parsed = leaderboardPageArgs.safeParse({ benchmarkId: input.benchmarkId, groupId: input.groupId ?? null, partitionId: input.partitionId ?? null });
  return parsed.success ? JSON.stringify([userId, pageKey(parsed.data)]) : undefined;
}

/** Give each new revocation a fresh REST cache key even when the clock repeats or moves backward. */
function nextRevocationBoundary(previous: number) {
  return Math.max(Date.now(), previous + 1);
}

/** The stored page cut for one read: the viewer's single-column order and offset applied to the stored rows;
 *  undefined when only REST can answer (a named revision, two or more sort keys, a column with no stored order). */
export function pageForRead(row: PageRow, { revision = null, offset = 0, sort = [] }: Pick<ZeroPageInput, "revision" | "offset" | "sort">): BenchmarkLeaderboardPage | undefined {
  if (revision !== null || sort.length > 1) return undefined;
  const order = sort.length ? row.pageOrders[sort[0]] : undefined;
  if (sort.length && !order) return undefined;
  const items = order ? order.map((index) => row.page.items[index]) : row.page.items;
  return { ...row.page, items: items.slice(offset, offset + PAGE_SIZE), limit: PAGE_SIZE, offset,
    scores_updating: row.scoresUpdating, scores_stale: row.scoresStale, computed_at: new Date(row.computedAt).toISOString() };
}

/** Share an existing read only with descendants using the same viewer, replica and stored page. */
export function ZeroLeaderboardPageProvider({ input, value, enabled = true, children }: {
  input: ZeroPageInput; value: PageRead; enabled?: boolean; children: ReactNode;
}) {
  const zero = useZeroReadClient();
  const { identity } = useIdentity();
  return createElement(SharedPageContext.Provider, { value: { zero, key: pageScope(input, identity.userId), read: value, enabled } }, children);
}

/** Reuse the page owner's subscription for the same stored page; a sort or offset never opens another. */
export function useZeroLeaderboardPage(input: ZeroPageInput, enabled = true) {
  const inherited = useContext(SharedPageContext);
  const zero = useZeroReadClient();
  const { identity } = useIdentity();
  const key = pageScope(input, identity.userId);
  const shared = enabled && key !== undefined && inherited?.enabled && inherited.key === key && inherited.zero === zero;
  const owned = useOwnedZeroLeaderboardPage(input, enabled && !shared);
  const read = shared ? inherited.read : owned;
  // The inherited read was cut for its owner's sort and offset; cut it again for this caller's.
  const { revision, offset } = input;
  const sortKey = input.sort?.join(",") ?? "";
  const page = useMemo(() => read.row ? pageForRead(read.row, { revision, offset, sort: sortKey ? sortKey.split(",") : [] }) : undefined, [read.row, revision, offset, sortKey]);
  return { ...read, page, fallbackReady: read.fallbackReady || (enabled && !!read.row && !page) };
}

/** Render only the current viewer's stored page; a cold, revoked or unconnected replica requires fresh REST. */
function useOwnedZeroLeaderboardPage(input: ZeroPageInput, enabled: boolean) {
  const zero = useZeroReadClient();
  const { identity } = useIdentity();
  const valid = leaderboardPageArgs.safeParse({ benchmarkId: input.benchmarkId, groupId: input.groupId ?? null, partitionId: input.partitionId ?? null });
  const key = pageScope(input, identity.userId) ?? "";
  const args = useMemo(() => valid.success ? normalizedPage(valid.data) : undefined, [key]); // eslint-disable-line react-hooks/exhaustive-deps
  const [connection, setConnection] = useState<{ zero: typeof zero; connected: boolean }>();
  const connected = !!zero && (connection?.zero === zero ? connection.connected : zero.connection.state.current.name === "connected");
  const [snapshot, setSnapshot] = useState<{ key: string; zero: typeof zero; row?: PageRow; removedAt: number }>();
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
        return { ...previous, zero, row: undefined, removedAt: needsFreshBoundary ? nextRevocationBoundary(previous.removedAt) : previous.removedAt };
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
    if (!enabled || !zero || !connected || !args) return;
    let active = true;
    const view = zero.materialize(zeroReadQueries.leaderboards.page(args), { ttl: 60 });
    const unsubscribe = view.addListener((value) => {
      if (!active) return;
      const parsed = rowSchema.safeParse(value);
      const row = parsed.success && parsed.data.benchmarkId === args.benchmarkId && (args.groupId === null || parsed.data.groupId === args.groupId)
        && (args.partitionId === null || parsed.data.partitionId === args.partitionId) ? parsed.data : undefined;
      setSnapshot((previous) => {
        let removedAt = 0;
        if (previous?.key === key) {
          removedAt = previous.removedAt;
          // A row that was shown and is gone (revoked, or its coverage changed): REST may show only a read made after this.
          if (!row && previous.row) removedAt = nextRevocationBoundary(previous.removedAt);
        }
        return { key, zero, row, removedAt };
      });
    });
    return () => { active = false; unsubscribe(); view.destroy(); };
  }, [zero, connected, enabled, args, key]);
  useEffect(() => {
    if (!enabled) return;
    const timer = setTimeout(() => setFallbackKey(key), 750);
    return () => clearTimeout(timer);
  }, [enabled, key]);
  // Review finding (PR 1260, stale access while /sync/authorize is down) stands as decided: during an
  // endpoint outage Zero keeps what each viewer was already allowed (PR rules box, approved 2026-10-28);
  // a revocation lands at the first retransform the endpoint answers.
  const row = enabled && connected && snapshot?.key === key && snapshot.zero === zero ? snapshot.row : undefined;
  let freshAfter = 0;
  if (snapshot?.key === key) {
    const clientReplaced = snapshot.zero !== zero;
    const disconnectedPriorRow = !connected && snapshot.row !== undefined;
    freshAfter = clientReplaced || disconnectedPriorRow ? Infinity : snapshot.removedAt;
  }
  return {
    row, updatedAt: row?.computedAt,
    fallbackReady: Number.isFinite(freshAfter) && (!enabled || !process.env.NEXT_PUBLIC_GE_ZERO_URL || fallbackKey === key || freshAfter > 0),
    freshAfter: enabled ? freshAfter : 0,
  };
}

/** The change signal of a group read: the Zero row's update time when a row is shown, else when REST last answered. */
export function groupChangedAt(zeroUpdatedAt: number | undefined, restUpdatedAt: number): number {
  return zeroUpdatedAt ?? restUpdatedAt;
}

/** Overlay a ready stored page without persisting it or exposing a pre-revocation REST result. */
export function pageReadResult<T>(query: UseQueryResult<T, Error>, data: T | undefined, freshAfter: number, updatedAt = 0): UseQueryResult<T, Error> {
  if (data !== undefined) return { ...query, data, error: null, status: "success", isError: false, isPending: false, isSuccess: true,
    isLoading: false, isInitialLoading: false, isLoadingError: false, isRefetchError: false, isRefetching: false,
    isFetching: false, fetchStatus: "idle", isPaused: false, isPlaceholderData: false, dataUpdatedAt: updatedAt } as UseQueryResult<T, Error>;
  if (freshAfter > 0 && query.isPlaceholderData) return { ...query, data: undefined, status: "pending", isSuccess: false,
    isPending: true, isError: false, error: null, isPlaceholderData: false, isRefetchError: false, isLoadingError: false,
    isRefetching: false, isLoading: query.isFetching, isInitialLoading: query.isFetching } as UseQueryResult<T, Error>;
  return query;
}
