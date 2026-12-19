import { useEffect, useMemo, useRef, useState } from "react";
import { type QueryKey, useMutation, useMutationState, useQuery, useQueryClient } from "@tanstack/react-query";

import { usageAttemptsArgs, usageMonthArgs } from "../../../services/zero/src/queries";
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
  fetchUsageOrganizations,
  fetchUsageUsers,
  USAGE_ATTEMPTS_PAGE_SIZE,
  type UsageAttempts,
  usageAccuracy,
  usageAttempts,
  usageFeature,
  usageMonth,
  usageMonths,
  usageOrganization,
  usageUser,
} from "./compute-usage-client";
import {
  attemptsTotal,
  currentMarkup,
  emptyUsageMonth,
  type StoredUsageMonth,
  storedAttemptsWire,
  storedFeaturesWire,
  storedMonthsWire,
  storedMonthWire,
  storedOrganizationsWire,
  storedPeople,
  storedUsersWire,
} from "./compute-usage-stored";
import { useUsageClock, type UsageClock } from "./usage-clock";

export const computeUsageKeys = {
  all: ["compute-usage"] as const,
  months: ["compute-usage", "months"] as const,
  month: (month: string) => ["compute-usage", "month", month] as const,
  /** A month's people, features and attempts, kept apart for each organization picked. */
  people: (month: string, organization: string | null) =>
    organization === null ? computeUsageKeys.month(month) : ([...computeUsageKeys.month(month), "organization", organization] as const),
};

/** Where the books come from: the owner's stored views, a wait for them, a refusal, or REST. */
type Source = "zero" | "pending" | "refused" | "rest";

/** The source of several Zero reads together: a revocation refuses, a wait waits, and REST
 *  answers only when a read cannot (Zero disabled or unavailable). */
function sourceOf(reads: readonly unknown[]): Source {
  if (reads.some(isZeroRevoked)) return "refused";
  if (reads.some((read) => read === ZERO_PENDING)) return "pending";
  // An account-wide revocation arrives as revokedAt for all five reads, and an empty index
  // reads as refused below; a single cleared subscription cannot look authorized.
  return reads.every(Array.isArray) ? "zero" : "rest";
}

/** The stored books one hook reads: the index row, the markups and, for a month, its document. */
interface StoredBooks {
  readonly source: Source;
  readonly state: ZeroComputeUsageState | undefined;
  readonly markups: readonly ZeroComputeUsageMarkup[];
  /** Whether *markups* is an answer rather than the empty placeholder for a missing read. */
  readonly markupsKnown: boolean;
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
    // The index and month views commit together; a view still syncing is pending, and a rebuild
    // sets owed, so a listed month is never briefly shown as empty.
    else if (state?.ready && !owed) document = empty;
  }
  const markupsKnown = Array.isArray(markups);
  return { source, state, markups: markupsKnown ? markups : [], markupsKnown, document };
}

/** Reread a REST query at a boundary, or when its cached answer predates the latest boundary. */
function useBoundaryRefresh(queryKey: QueryKey, source: Source, clock: UsageClock, enabled: boolean): void {
  const client = useQueryClient();
  const key = JSON.stringify(queryKey);
  const boundary = useRef({ last: clock.last, crossed: clock.crossed });
  const initialFetching = useRef(false);
  const fetchStartedAt = useRef(0);
  const queued = useRef<Promise<unknown> | undefined>(undefined);
  useEffect(/** Reset the per-key in-flight facts when the query key changes. */ () => {
    const state = client.getQueryState(JSON.parse(key) as QueryKey);
    initialFetching.current = state?.fetchStatus === "fetching";
    fetchStartedAt.current = initialFetching.current ? Date.now() : 0;
  }, [client, key]);
  useEffect(/** Record when this query starts reading. */ () => {
    const parsed = JSON.parse(key) as QueryKey;
    if (client.getQueryState(parsed)?.fetchStatus === "fetching") fetchStartedAt.current = Date.now();
    const hash = client.getQueryCache().find({ queryKey: parsed, exact: true })?.queryHash;
    return client.getQueryCache().subscribe(/** Remember the latest fetch start for this query. */ (event) => {
      if (event.type === "updated" && event.action.type === "fetch" && event.query.queryHash === hash) fetchStartedAt.current = Date.now();
    });
  }, [client, key]);
  useEffect(/** Reread only when a boundary or an old in-flight answer needs it. */ () => {
    if (!enabled || source !== "rest") return;
    const parsed = JSON.parse(key) as QueryKey;
    const under = client.getQueryCache().find({ queryKey: parsed, exact: true });
    const state = under?.state;
    const cachedBefore = state?.data !== undefined && state.dataUpdatedAt > 0 && state.dataUpdatedAt <= clock.last;
    const staleTime = client.getDefaultOptions().queries?.staleTime;
    const stale = under ? under.isStaleByTime(typeof staleTime === "number" ? staleTime : staleTime === "static" ? Infinity : 0) : true;
    const pending = state?.fetchStatus === "fetching";
    const moved = boundary.current.last !== clock.last;
    const crossedNow = boundary.current.crossed !== clock.crossed;
    const startedBeforeSchedule = state?.data !== undefined && fetchStartedAt.current > 0 && fetchStartedAt.current < clock.knownAt;
    const scheduleChanged = clock.knownAt > 0 && state?.data !== undefined && (state.dataUpdatedAt <= clock.knownAt || startedBeforeSchedule);
    const pendingBefore = pending && initialFetching.current;
    if (!pending) initialFetching.current = false;
    if (!(crossedNow || scheduleChanged || (cachedBefore && (!stale || moved)) || pendingBefore || (moved && !cachedBefore && pending))) return;
    if (pendingBefore) initialFetching.current = false;
    boundary.current = { last: clock.last, crossed: clock.crossed };
    /** Reread the query after any read under way settles. */
    const again = () => client.invalidateQueries({ queryKey: parsed, exact: true });
    const inFlight = under?.state.fetchStatus === "fetching" ? under.promise : undefined;
    if (!inFlight) {
      again();
      return;
    }
    if (queued.current === inFlight) return;
    queued.current = inFlight;
    void inFlight.then(again, again).finally(/** Release the queued promise once it settles. */ () => {
      if (queued.current === inFlight) queued.current = undefined;
    });
  }, [client, clock.crossed, clock.knownAt, clock.last, enabled, key, source]);
}

/** One page read: the stored books once Zero answers (none while its view is not ready), REST
 *  only when it cannot, and neither once refused; REST's copy is dropped then, so a later fallback reads again. */
interface BooksQuery<T> {
  readonly queryKey: QueryKey;
  readonly fetch: (signal: AbortSignal) => Promise<T>;
  readonly enabled: boolean;
  readonly source: Source;
  readonly stored: T | undefined;
  readonly clock: UsageClock;
  readonly resetPrefix?: QueryKey;
  readonly refetchOnMount?: "always" | boolean;
  readonly boundaryRefresh?: boolean;
}

/** One page read through the shared clock. */
function useBooksQuery<T>({ queryKey, fetch, enabled, source, stored, clock, resetPrefix, refetchOnMount, boundaryRefresh = true }: BooksQuery<T>) {
  const answered = source === "zero";
  const fromZero = answered && stored !== undefined;
  useBoundaryRefresh(queryKey, source, clock, boundaryRefresh);
  const rest = useQuery({
    queryKey,
    queryFn: /** Read this page's REST body. */ ({ signal }) => fetch(signal),
    enabled: enabled && source === "rest",
    ...(refetchOnMount !== undefined ? { refetchOnMount } : {}),
  });
  const client = useQueryClient();
  const reset = JSON.stringify(resetPrefix ?? queryKey);
  const exact = resetPrefix === undefined;
  const refused = source === "refused";
  useEffect(() => {
    if (refused) {
      // Review finding (query.reset clears gc timer on unobserved queries) does not hold: resetQueries
      // already called query.reset() on every matched entry without rescheduling gc, and direct reset
      // avoids refetching active sibling queries whose observers have not yet disabled.
      for (const query of client.getQueryCache().findAll({ queryKey: computeUsageKeys.all })) query.reset();
    } else if (answered) void client.resetQueries({ queryKey: JSON.parse(reset) as QueryKey, exact });
  }, [client, reset, exact, answered, refused]);
  const waiting = enabled && (source === "pending" || (answered && stored === undefined));
  let data = rest.data;
  if (answered) data = stored;
  else if (refused) data = undefined;
  return { ...rest, ...zeroQueryStatus(fromZero || refused, rest, waiting), data };
}

/** The months with recorded compute. */
export function useUsageMonths() {
  const books = useStoredBooks(null);
  const clock = useUsageClock(books.markupsKnown ? books.markups : undefined);
  const { state, markups } = books;
  const stored = useMemo(
    () => (state?.ready ? usageMonths(storedMonthsWire(state.monthIndex, markups, clock.now)) : undefined),
    [state, markups, clock.now],
  );
  return useBooksQuery({ queryKey: computeUsageKeys.months, fetch: fetchUsageMonths, enabled: true, source: books.source, stored, clock });
}

/** One month's books. */
export function useUsageMonth(month: string | null) {
  const books = useStoredBooks(month);
  const clock = useUsageClock(books.markupsKnown ? books.markups : undefined);
  const markup = currentMarkup(books.markups, clock.now);
  const { document } = books;
  const stored = useMemo(() => document && usageMonth(storedMonthWire(document, markup)), [document, markup]);
  return useBooksQuery({ queryKey: computeUsageKeys.month(month ?? ""), fetch: /** Read one month's books. */ (signal) => fetchUsageMonth(month!, signal), enabled: month !== null, source: books.source, stored, clock });
}

/** The organizations for a month. */
export function useUsageOrganizations(month: string) {
  const books = useStoredBooks(month);
  const clock = useUsageClock(books.markupsKnown ? books.markups : undefined);
  const markup = currentMarkup(books.markups, clock.now);
  const { document } = books;
  const stored = useMemo(() => document && storedOrganizationsWire(document, markup)?.map(usageOrganization), [document, markup]);
  return useBooksQuery({ queryKey: [...computeUsageKeys.month(month), "organizations"], fetch: /** Read one month's organizations. */ (signal) => fetchUsageOrganizations(month, signal), enabled: true, source: books.source, stored, clock });
}

/** The people for a month, under one organization when picked. */
export function useUsageUsers(month: string | null, organization: string | null = null) {
  const books = useStoredBooks(month);
  const clock = useUsageClock(books.markupsKnown ? books.markups : undefined);
  const markup = currentMarkup(books.markups, clock.now);
  const { document } = books;
  const stored = useMemo(() => {
    const people = document && storedPeople(document, organization);
    return people && storedUsersWire(people, markup).map(usageUser);
  }, [document, organization, markup]);
  return useBooksQuery({ queryKey: [...computeUsageKeys.people(month ?? "", organization), "users"], fetch: /** Read one month's people. */ (signal) => fetchUsageUsers(month!, organization, signal), enabled: month !== null, source: books.source, stored, clock });
}

/** Per-lane accuracy for a month. */
export function useUsageAccuracy(month: string | null) {
  const books = useStoredBooks(month);
  const clock = useUsageClock(books.markupsKnown ? books.markups : undefined);
  const { document } = books;
  const stored = useMemo(() => document?.accuracy.map(usageAccuracy), [document]);
  return useBooksQuery({ queryKey: [...computeUsageKeys.month(month ?? ""), "accuracy"], fetch: /** Read one month's accuracy. */ (signal) => fetchUsageAccuracy(month!, signal), enabled: month !== null, source: books.source, stored, clock });
}

/** Cloud Run by day for a month. */
export function useCloudRunDays(month: string | null) {
  const books = useStoredBooks(month);
  const clock = useUsageClock(books.markupsKnown ? books.markups : undefined);
  const { document } = books;
  const stored = useMemo(() => document?.days.map(cloudRunDay), [document]);
  return useBooksQuery({ queryKey: [...computeUsageKeys.month(month ?? ""), "cloud-run-days"], fetch: /** Read one month's Cloud Run days. */ (signal) => fetchCloudRunDays(month!, signal), enabled: month !== null, source: books.source, stored, clock });
}

/** Resolve the combined source for a person's attempts read across month books and attempt rows. */
function attemptsSource(booksSource: Source, validArgs: boolean, needAttempts: boolean, attemptRows: unknown): Source {
  if (booksSource === "refused") return "refused";
  if (!validArgs) return "rest";
  if (booksSource !== "zero") return booksSource;
  if (!needAttempts) return "zero";
  return sourceOf([attemptRows]);
}

/** One person's features for a month, under one organization when picked. */
export function useUsageFeatures(month: string, userId: string, organization: string | null = null) {
  const books = useStoredBooks(month);
  let source: Source = books.source;
  if (source !== "refused" && userId.length === 0) source = "rest";
  const clock = useUsageClock(books.markupsKnown ? books.markups : undefined);
  const markup = currentMarkup(books.markups, clock.now);
  const { document } = books;
  const stored = useMemo(() => {
    const people = document && storedPeople(document, organization);
    return people?.user_features !== undefined ? storedFeaturesWire(people, userId, markup).map(usageFeature) : undefined;
  }, [document, userId, organization, markup]);
  return useBooksQuery({ queryKey: [...computeUsageKeys.people(month, organization), "user", userId, "features"], fetch: /** Read one person's features. */ (signal) => fetchUsageFeatures(month, userId, organization, signal), enabled: true, source, stored, clock });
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

/** One page of a person's attempts, under one organization when picked. */
export function useUsageAttempts(query: {
  month: string;
  userId: string;
  organization?: string | null;
  feature: string | null;
  sort: AttemptSort;
  page: number;
}) {
  const { month, userId, organization = null, feature, sort, page } = query;
  const books = useStoredBooks(month);
  const validPage = Number.isInteger(page) && page >= 1;
  const narrowed = useMemo(
    () => ({ month, userId, ...(organization !== null && { organizationId: organization }), ...(feature !== null && { feature }), sort }),
    [month, userId, organization, feature, sort],
  );
  const validArgs = validPage && usageAttemptsArgs.safeParse({ ...narrowed, limit: 1 }).success;
  const people = books.source === "zero" && books.document ? storedPeople(books.document, organization) : undefined;
  const total = people?.user_features !== undefined ? attemptsTotal(people, userId, feature) : undefined;
  const first = (page - 1) * USAGE_ATTEMPTS_PAGE_SIZE;
  const needAttempts = validArgs && total !== undefined && first < total;
  // Review finding (#3389, bound page range / offset window) does not hold: Zero ZQL has no OFFSET
  // for numeric `?page=N` links, `first >= total` skips out-of-range pages, and Code rule 12 forbids
  // caps without a measured incident.
  const limit = needAttempts ? Math.min(page * USAGE_ATTEMPTS_PAGE_SIZE, total) : 1;
  const attemptArgs = useMemo<ZeroComputeUsageAttemptsArgs | undefined>(
    () => (needAttempts ? { ...narrowed, limit } : undefined),
    [needAttempts, narrowed, limit],
  );
  const attemptRows = useZeroComputeUsageAttempts(attemptArgs, needAttempts);
  const source = attemptsSource(books.source, validArgs, needAttempts, attemptRows);
  const clock = useUsageClock(books.markupsKnown ? books.markups : undefined);
  const markup = currentMarkup(books.markups, clock.now);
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
    () => [...computeUsageKeys.people(month, organization), "user", userId, "attempts", { month, userId, feature, sort, page }],
    [month, userId, organization, feature, sort, page],
  );
  const resetPrefix = useMemo(() => [...computeUsageKeys.people(month, organization), "user", userId, "attempts"], [month, userId, organization]);
  useRefreshAttemptsOnLiveBooks(
    source === "rest" && books.source === "zero",
    books.document,
    markup?.markupId ?? null,
    resetPrefix,
    queryKey,
  );
  const read = useBooksQuery({ queryKey, fetch: /** Read one page of attempts. */ (signal) => fetchUsageAttempts(query, signal), enabled: true, source, stored, clock, resetPrefix, refetchOnMount: "always", boundaryRefresh: !(source === "rest" && books.source === "zero") });
  const scope = JSON.stringify([month, userId, organization, feature]);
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
