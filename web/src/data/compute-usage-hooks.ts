import { useEffect, useMemo, useRef, useState } from "react";
import { keepPreviousData, type QueryKey, useMutation, useMutationState, useQuery, useQueryClient } from "@tanstack/react-query";

import { usageMonthArgs } from "../../../services/zero/src/queries";
import { MAX_TIMEOUT_MS } from "@/lib/timers";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { zeroQueryStatus } from "@/lib/zero-query";
import {
  isZeroRevoked,
  useZeroComputeUsageIndex,
  useZeroComputeUsageMarkups,
  useZeroComputeUsageMonth,
  useZeroComputeUsagePendingMonths,
  useZeroComputeUsagePendingViews,
  type ZeroComputeUsageMarkup,
  type ZeroComputeUsageState,
} from "@/lib/zero-reads";

import {
  type AttemptSort,
  closeUsageMonth,
  cloudRunDay,
  fetchCloudRunDays,
  fetchUsageAccuracy,
  fetchUsageAttempts,
  fetchUsageFeatures,
  fetchUsageMonth,
  fetchUsageMonths,
  fetchUsageUsers,
  usageAccuracy,
  usageMonth,
  usageMonths,
  usageUser,
} from "./compute-usage-client";
import {
  currentMarkup,
  emptyUsageMonth,
  nextUsageBoundary,
  type StoredMarkup,
  type StoredUsageMonth,
  storedMonthsWire,
  storedMonthWire,
  storedUsersWire,
} from "./compute-usage-stored";

export const computeUsageKeys = {
  all: ["compute-usage"] as const,
  months: ["compute-usage", "months"] as const,
  month: (month: string) => ["compute-usage", "month", month] as const,
};

/** Where the books come from: the owner's stored views, a wait for them, a refusal, or REST. */
type Source = "zero" | "pending" | "refused" | "rest";

/** The source of several Zero reads together: a revocation refuses, a wait waits, and REST
 *  answers only when a read cannot (Zero disabled or unavailable). */
function sourceOf(reads: readonly unknown[]): Source {
  if (reads.some(isZeroRevoked)) return "refused";
  if (reads.some((read) => read === ZERO_PENDING)) return "pending";
  return reads.every(Array.isArray) ? "zero" : "rest";
}

/** The stored books one hook reads: the index row, the markups and, for a month, its document. */
interface StoredBooks {
  readonly source: Source;
  readonly state: ZeroComputeUsageState | undefined;
  readonly markups: readonly ZeroComputeUsageMarkup[];
  /** Undefined while the month has no stored view and its first one is still owed. */
  readonly document: StoredUsageMonth | undefined;
}

// Review finding (each month hook opens the same five Zero reads) is not changed: each hook opens
// its own reads like every `useZero*` reader here, no cost has been measured, and Evidence rule 4
// asks for a measured baseline before a performance change.
/** The owner's stored books for *month* (the index alone when null). A stored month stays
 *  shown while its rebuild waits; one with no view yet waits unless nothing is owed for it. */
function useStoredBooks(month: string | null): StoredBooks {
  const index = useZeroComputeUsageIndex(true);
  const markups = useZeroComputeUsageMarkups(true);
  // A month the Zero query would refuse reads REST, which answers it with its error line.
  const asked = month !== null && usageMonthArgs.safeParse({ month }).success;
  const view = useZeroComputeUsageMonth(month, asked);
  const linesOwed = useZeroComputeUsagePendingMonths(month, asked);
  const viewOwed = useZeroComputeUsagePendingViews(month, asked);
  // One empty document per month, so a re-render does not read as a rebuilt month.
  const empty = useMemo(() => (month === null ? undefined : emptyUsageMonth(month)), [month]);
  const reads = month === null ? [index, markups] : [index, markups, view, linesOwed, viewOwed];
  let source = sourceOf(reads);
  const state = Array.isArray(index) ? index[0] : undefined;
  // Every owner has the index row, so an empty answer is the refusal a non-owner gets.
  if (source === "zero" && state === undefined) source = "refused";
  const owed = [linesOwed, viewOwed].some((read) => !Array.isArray(read) || read.length > 0);
  let document: StoredUsageMonth | undefined;
  if (source === "zero" && month !== null && Array.isArray(view)) {
    if (view.length > 0) document = view[0].document;
    else if (state?.ready && !owed) document = empty;
  }
  return { source, state, markups: Array.isArray(markups) ? markups : [], document };
}

/** The time stored books are read at, moved on by one one-shot timer at each boundary
 *  (a month ending, a markup starting); none runs while REST answers. */
function useUsageClock(markups: readonly StoredMarkup[] | undefined): number {
  const [now, setNow] = useState(Date.now);
  const next = markups === undefined ? undefined : nextUsageBoundary(markups, now);
  useEffect(() => {
    if (next === undefined) return;
    const timer = setTimeout(() => setNow(Date.now()), Math.min(Math.max(0, next - Date.now()), MAX_TIMEOUT_MS));
    return () => clearTimeout(timer);
  }, [next, now]);
  return now;
}

/** One page read: the stored books once Zero answers (none while its view is not ready), REST
 *  only when it cannot, and neither once refused; REST's copy is dropped then, so a later fallback reads again. */
function useBooksQuery<T>(queryKey: QueryKey, fetch: (signal: AbortSignal) => Promise<T>, enabled: boolean, source: Source, stored: T | undefined) {
  const answered = source === "zero";
  const fromZero = answered && stored !== undefined;
  const rest = useQuery({ queryKey, queryFn: ({ signal }) => fetch(signal), enabled: enabled && source === "rest" });
  const client = useQueryClient();
  const key = JSON.stringify(queryKey);
  useEffect(() => {
    if (answered) void client.resetQueries({ queryKey: JSON.parse(key) as QueryKey, exact: true });
  }, [client, key, answered]);
  const refused = source === "refused";
  const waiting = enabled && (source === "pending" || (answered && stored === undefined));
  let data = rest.data;
  if (answered) data = stored;
  else if (refused) data = undefined;
  return { ...rest, ...zeroQueryStatus(fromZero || refused, rest, waiting), data };
}

/** The months with recorded compute. */
export function useUsageMonths() {
  const books = useStoredBooks(null);
  const now = useUsageClock(books.source === "zero" ? books.markups : undefined);
  const { state, markups } = books;
  const stored = useMemo(
    () => (state?.ready ? usageMonths(storedMonthsWire(state.monthIndex, markups, now)) : undefined),
    [state, markups, now],
  );
  return useBooksQuery(computeUsageKeys.months, fetchUsageMonths, true, books.source, stored);
}

/** One month's books. */
export function useUsageMonth(month: string | null) {
  const books = useStoredBooks(month);
  const now = useUsageClock(books.source === "zero" ? books.markups : undefined);
  const markup = currentMarkup(books.markups, now);
  const { document } = books;
  const stored = useMemo(() => document && usageMonth(storedMonthWire(document, markup)), [document, markup]);
  return useBooksQuery(computeUsageKeys.month(month ?? ""), (signal) => fetchUsageMonth(month!, signal), month !== null, books.source, stored);
}

/** The people for a month. */
export function useUsageUsers(month: string | null) {
  const books = useStoredBooks(month);
  const now = useUsageClock(books.source === "zero" ? books.markups : undefined);
  const markup = currentMarkup(books.markups, now);
  const { document } = books;
  const stored = useMemo(() => document && storedUsersWire(document, markup).map(usageUser), [document, markup]);
  return useBooksQuery([...computeUsageKeys.month(month ?? ""), "users"], (signal) => fetchUsageUsers(month!, signal), month !== null, books.source, stored);
}

/** Per-lane accuracy for a month. */
export function useUsageAccuracy(month: string | null) {
  const books = useStoredBooks(month);
  const { document } = books;
  const stored = useMemo(() => document?.accuracy.map(usageAccuracy), [document]);
  return useBooksQuery([...computeUsageKeys.month(month ?? ""), "accuracy"], (signal) => fetchUsageAccuracy(month!, signal), month !== null, books.source, stored);
}

/** Cloud Run by day for a month. */
export function useCloudRunDays(month: string | null) {
  const books = useStoredBooks(month);
  const { document } = books;
  const stored = useMemo(() => document?.days.map(cloudRunDay), [document]);
  return useBooksQuery([...computeUsageKeys.month(month ?? ""), "cloud-run-days"], (signal) => fetchCloudRunDays(month!, signal), month !== null, books.source, stored);
}

/** Hold a drill-down read until the month's stored document arrives (and always once refused), then
 *  read it again when a document arrives or the markup in effect changes, so it agrees with People. */
function useFollowsStoredMonth(month: string, queryKey: QueryKey): { ready: boolean; hidden: boolean } {
  const client = useQueryClient();
  const drills = useMemo(() => [...computeUsageKeys.month(month), "user"], [month]);
  const books = useStoredBooks(month);
  const now = useUsageClock(books.source === "zero" ? books.markups : undefined);
  const markupId = currentMarkup(books.markups, now)?.markupId ?? null;
  const { document } = books;
  const seen = useRef({ document, markupId });
  useEffect(() => {
    const before = seen.current;
    const moved = document !== before.document || markupId !== before.markupId;
    if (document !== undefined && moved) {
      // Every person's cached drill-down of the month goes stale; each hook reads its own shown one again,
      // after a read under way, which may predate the view, as live events do (a disabled read waits for its enable).
      void client.invalidateQueries({ queryKey: drills, refetchType: "none" });
      const again = () => client.refetchQueries({ queryKey, exact: true });
      const under = client.getQueryCache().find({ queryKey, exact: true });
      void (under?.state.fetchStatus === "fetching" && under.promise ? under.promise.then(again, again) : again());
    }
    seen.current = { document, markupId };
  }, [client, document, markupId, drills, queryKey]);
  // Hidden whenever the books are: once refused, or while Zero has answered with no stored view yet.
  const hidden = books.source === "refused" || (books.source === "zero" && document === undefined);
  return { ready: !hidden && books.source !== "pending", hidden };
}

/** One person's features for a month. */
export function useUsageFeatures(month: string, userId: string) {
  const queryKey = useMemo(() => [...computeUsageKeys.month(month), "user", userId, "features"], [month, userId]);
  const { ready, hidden } = useFollowsStoredMonth(month, queryKey);
  const read = useQuery({
    queryKey,
    queryFn: ({ signal }) => fetchUsageFeatures(month, userId, signal),
    enabled: ready,
    // `seen` starts at the stored month a mount finds, so a cached read from an earlier one refetches.
    refetchOnMount: "always",
  });
  // What was read before hides whenever the month's books do (`hidden`).
  return { ...read, data: hidden ? undefined : read.data };
}

/** One page of a person's attempts. */
export function useUsageAttempts(query: {
  month: string;
  userId: string;
  feature: string | null;
  sort: AttemptSort;
  page: number;
}) {
  const { month, userId, feature, sort, page } = query;
  const queryKey = useMemo(
    () => [...computeUsageKeys.month(month), "user", userId, "attempts", { month, userId, feature, sort, page }],
    [month, userId, feature, sort, page],
  );
  const { ready, hidden } = useFollowsStoredMonth(month, queryKey);
  const read = useQuery({
    queryKey,
    queryFn: ({ signal }) => fetchUsageAttempts(query, signal),
    enabled: ready,
    refetchOnMount: "always",
    placeholderData: keepPreviousData,
  });
  return { ...read, data: hidden ? undefined : read.data };
}

/** The mutation key every month's close shares, so its state outlives the page's parts. */
const CLOSE_KEY = [...computeUsageKeys.all, "close"] as const;

/** Close a month, then refetch every compute usage query. */
export function useCloseUsageMonth() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: CLOSE_KEY,
    // Kept for the page's life, since the stored month may carry the close after the 5-minute default.
    gcTime: Infinity,
    mutationFn: (month: string) => closeUsageMonth(month),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: computeUsageKeys.all }),
  });
}

// Review finding (#3311, a collected close is offered again) does not hold: `useCloseUsageMonth`
// keeps its mutation with `gcTime: Infinity`, so a sent close outlives every unmount.
/** Whether a close of *month* is on its way or has succeeded, read from the mutation cache
 *  so leaving the month and coming back does not offer it again. */
export function useMonthCloseSent(month: string): boolean {
  const sent = useMutationState({
    filters: {
      mutationKey: CLOSE_KEY,
      predicate: ({ state }) => state.variables === month && (state.status === "pending" || state.status === "success"),
    },
  });
  return sent.length > 0;
}
