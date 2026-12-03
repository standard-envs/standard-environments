import { useEffect, useMemo, useRef, useState } from "react";
import { type QueryKey, useMutation, useMutationState, useQuery, useQueryClient } from "@tanstack/react-query";

import { usageAttemptsArgs, usageMonthArgs } from "../../../services/zero/src/queries";
import { MAX_TIMEOUT_MS } from "@/lib/timers";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { zeroQueryStatus } from "@/lib/zero-query";
import {
  isZeroRevoked,
  useZeroComputeUsageAttempts,
  useZeroComputeUsageIndex,
  useZeroComputeUsageMarkups,
  useZeroComputeUsageMonth,
  useZeroComputeUsagePendingMonths,
  useZeroComputeUsagePendingViews,
  type ZeroComputeUsageAttemptsArgs,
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
  USAGE_ATTEMPTS_PAGE_SIZE,
  type UsageAttempts,
  usageAccuracy,
  usageAttempts,
  usageFeature,
  usageMonth,
  usageMonths,
  usageUser,
} from "./compute-usage-client";
import {
  attemptsTotal,
  currentMarkup,
  emptyUsageMonth,
  nextUsageBoundary,
  type StoredMarkup,
  type StoredUsageMonth,
  storedAttemptsWire,
  storedFeaturesWire,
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
function useBooksQuery<T>(
  queryKey: QueryKey,
  fetch: (signal: AbortSignal) => Promise<T>,
  enabled: boolean,
  source: Source,
  stored: T | undefined,
  resetPrefix?: QueryKey,
  refetchOnMount?: "always" | boolean,
) {
  const answered = source === "zero";
  const fromZero = answered && stored !== undefined;
  const rest = useQuery({
    queryKey,
    queryFn: ({ signal }) => fetch(signal),
    enabled: enabled && source === "rest",
    ...(refetchOnMount !== undefined ? { refetchOnMount } : {}),
  });
  const client = useQueryClient();
  const reset = JSON.stringify(resetPrefix ?? queryKey);
  const exact = resetPrefix === undefined;
  useEffect(() => {
    if (answered) void client.resetQueries({ queryKey: JSON.parse(reset) as QueryKey, exact });
  }, [client, reset, exact, answered]);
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

/** Resolve the combined source for a person's attempts read across month books and attempt rows. */
function attemptsSource(booksSource: Source, validArgs: boolean, needAttempts: boolean, attemptRows: unknown): Source {
  if (booksSource === "refused") return "refused";
  if (!validArgs) return "rest";
  if (booksSource !== "zero") return booksSource;
  if (!needAttempts) return "zero";
  return sourceOf([attemptRows]);
}

/** One person's features for a month. */
export function useUsageFeatures(month: string, userId: string) {
  const books = useStoredBooks(month);
  let source: Source = books.source;
  if (source !== "refused" && userId.length === 0) source = "rest";
  const now = useUsageClock(source === "zero" ? books.markups : undefined);
  const markup = currentMarkup(books.markups, now);
  const { document } = books;
  const stored = useMemo(
    () => (document?.user_features !== undefined ? storedFeaturesWire(document, userId, markup).map(usageFeature) : undefined),
    [document, userId, markup],
  );
  return useBooksQuery(
    [...computeUsageKeys.month(month), "user", userId, "features"],
    (signal) => fetchUsageFeatures(month, userId, signal),
    true,
    source,
    stored,
  );
}

/** Refresh an out-of-step REST attempts fallback whenever the live month view or active markup moves. */
function useRefreshAttemptsOnLiveBooks(
  active: boolean,
  document: StoredUsageMonth | undefined,
  markupId: string | null,
  resetPrefix: QueryKey,
  queryKey: QueryKey,
) {
  const client = useQueryClient();
  const seen = useRef({ active, document, markupId });
  useEffect(() => {
    const before = seen.current;
    if (!active) {
      if (before.active) seen.current = { active: false, document: before.document, markupId: before.markupId };
      return;
    }
    const moved = document !== before.document || markupId !== before.markupId;
    const activatedWithCache = !before.active && client.getQueryData(queryKey) !== undefined;
    if (document !== undefined && (moved || activatedWithCache)) {
      void client.invalidateQueries({ queryKey: resetPrefix, refetchType: "none" });
      /** Refetch the active attempts page after any in-flight read settles. */
      const again = () => client.refetchQueries({ queryKey, exact: true });
      const under = client.getQueryCache().find({ queryKey, exact: true });
      void (under?.state.fetchStatus === "fetching" && under.promise ? under.promise.then(again, again) : again());
    }
    seen.current = { active: true, document, markupId };
  }, [active, client, document, markupId, resetPrefix, queryKey]);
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
  const books = useStoredBooks(month);
  const validPage = Number.isInteger(page) && page >= 1;
  const probe = feature !== null ? { month, userId, feature, sort, limit: 1 } : { month, userId, sort, limit: 1 };
  const validArgs = validPage && usageAttemptsArgs.safeParse(probe).success;
  const v2Document = books.source === "zero" && books.document?.user_features !== undefined ? books.document : undefined;
  const total = v2Document ? attemptsTotal(v2Document, userId, feature) : undefined;
  const first = (page - 1) * USAGE_ATTEMPTS_PAGE_SIZE;
  const needAttempts = validArgs && total !== undefined && first < total;
  // Review finding (#3389, bound page range / offset window) does not hold: Zero ZQL has no OFFSET
  // for numeric `?page=N` links, `first >= total` skips out-of-range pages, and Code rule 12 forbids
  // caps without a measured incident.
  const limit = needAttempts ? Math.min(page * USAGE_ATTEMPTS_PAGE_SIZE, total) : 1;
  const attemptArgs = useMemo<ZeroComputeUsageAttemptsArgs | undefined>(
    () => {
      if (!needAttempts) return undefined;
      return feature !== null ? { month, userId, feature, sort, limit } : { month, userId, sort, limit };
    },
    [needAttempts, month, userId, feature, sort, limit],
  );
  const attemptRows = useZeroComputeUsageAttempts(attemptArgs, needAttempts);
  const source = attemptsSource(books.source, validArgs, needAttempts, attemptRows);
  const now = useUsageClock(books.source === "zero" ? books.markups : undefined);
  const markup = currentMarkup(books.markups, now);
  const stored = useMemo(() => {
    if (source !== "zero" || total === undefined) return undefined;
    if (!needAttempts) {
      return usageAttempts(storedAttemptsWire([], { page, pageSize: USAGE_ATTEMPTS_PAGE_SIZE, total, sort }, markup));
    }
    if (!Array.isArray(attemptRows)) return undefined;
    const slice = attemptRows.slice(first, first + USAGE_ATTEMPTS_PAGE_SIZE);
    return usageAttempts(storedAttemptsWire(slice, { page, pageSize: USAGE_ATTEMPTS_PAGE_SIZE, total, sort }, markup));
  }, [source, total, needAttempts, attemptRows, first, page, sort, markup]);
  const queryKey = useMemo(
    () => [...computeUsageKeys.month(month), "user", userId, "attempts", { month, userId, feature, sort, page }],
    [month, userId, feature, sort, page],
  );
  const resetPrefix = useMemo(() => [...computeUsageKeys.month(month), "user", userId, "attempts"], [month, userId]);
  useRefreshAttemptsOnLiveBooks(
    source === "rest" && books.source === "zero",
    books.document,
    markup?.markupId ?? null,
    resetPrefix,
    queryKey,
  );
  const read = useBooksQuery(queryKey, (signal) => fetchUsageAttempts(query, signal), true, source, stored, resetPrefix, "always");
  const scope = JSON.stringify([month, userId, feature]);
  // Primitive stamp avoids re-render loops when a caller/mock returns a fresh array reference.
  const stamp = read.data === undefined
    ? undefined
    : JSON.stringify([scope, source, page, sort, read.data.total, read.dataUpdatedAt, read.data.attempts]);
  const [held, setHeld] = useState<{ stamp: string; scope: string; source: "zero" | "rest"; data: UsageAttempts }>();
  if (source === "refused" && held !== undefined) setHeld(undefined);
  else if ((source === "zero" || source === "rest") && read.data !== undefined && stamp !== undefined && held?.stamp !== stamp) {
    setHeld({ stamp, scope, source, data: read.data });
  }
  const keepHeld = read.data === undefined
    && held?.scope === scope
    && ((source === "pending" && held.source === "zero") || (source === "rest" && held.source === "rest" && read.isFetching));
  return keepHeld ? { ...read, data: held.data, isLoading: false, isPending: false } : read;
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
