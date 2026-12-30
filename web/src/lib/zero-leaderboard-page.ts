"use client";

import { createContext, createElement, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { z } from "zod";
import { hashKey, replaceEqualDeep, useQueryClient, type QueryKey, type UseQueryResult } from "@tanstack/react-query";

import { normalizedPage, pageKey, pageSelection } from "../../../services/zero/src/queries";
import { storedPageSchema, type BenchmarkLeaderboardPage } from "@/data/custom-benchmark-leaderboard";
import { storedModelGroupPageSchema, type ModelGroupPage } from "@/data/leaderboard-model-groups";
import { hasFacetFilters, matchingIndices, replicaCompetitors, requiresWorkflowEnrichment, withLeaderboardReceipt } from "@/data/leaderboard-filters";
import type { FacetFilters } from "./leaderboard-facets";
import { isPurged } from "@/lib/benchmark-query";
import { useIdentity } from "@/lib/identity";
import { afterCurrentQueryReads, liveSubject, useLiveEvents, useLiveSubjects } from "@/lib/live-events";
import { useZeroReadClient, zeroReadQueries } from "@/lib/zero-reads";
import { markFirstRows, useReportFallback, ViewShown, type FallbackReason } from "@/lib/page-reads";
import { isQueryAccessRefused } from "@/lib/zero-revocation-gate";
import { retainZeroHistory, ZERO_QUERY_TTL, useRestHold, useZeroConnectionWait, useZeroNoClientReason, useZeroSlow } from "@/lib/zero-connection";

/** Rows a Zero page shows at once unless its read names a `limit`, as the REST route's. */
const PAGE_SIZE = 50;
const storedColumns = { pageId: z.string(), pageOrders: z.record(z.string(), z.array(z.number().int())),
  scoresUpdating: z.boolean(), scoresStale: z.boolean(), computedAt: z.number() };
const rowSchema = z.object({ benchmarkId: z.string(), groupId: z.string(), partitionId: z.string(), page: storedPageSchema, ...storedColumns });
const datasetRowSchema = z.object({ datasetId: z.string(), groupId: z.string(), partitionId: z.string(), page: storedPageSchema, ...storedColumns });
const modelRowSchema = z.object({ settingsId: z.string(), page: storedModelGroupPageSchema, ...storedColumns });
type PageRow = z.infer<typeof rowSchema> | z.infer<typeof datasetRowSchema> | z.infer<typeof modelRowSchema>;
type Cut = { filters?: FacetFilters; revision?: string | null; offset?: number; limit?: number; sort?: readonly string[] };
/** A Standard group's page; a null group or partition is the first group and its default partition. */
type StandardInput = { benchmarkId: string; groupId?: string | null; partitionId?: string | null } & Cut;
/** A dataset group's page; a dataset page always names its group, and a null partition its only one. */
type DatasetInput = { datasetId: string; groupId: string; partitionId?: string | null } & Cut;
/** A model setup's page, read from the table its owner kind stores it in. */
type ModelInput = { settingsId: string; owner: "benchmark" | "dataset" } & Cut;
/** The stored page a read names, and the viewer's revision, offset, limit and sort. */
export type ZeroPageInput = StandardInput | DatasetInput | ModelInput;
type Selection = NonNullable<ReturnType<typeof selectionOf>>;

type PageRead = ReturnType<typeof useOwnedZeroLeaderboardPage>;
const SharedPageContext = createContext<{ zero: ReturnType<typeof useZeroReadClient>; key?: string; read: PageRead; enabled: boolean } | undefined>(undefined);

/** The page a read names, ids lower-cased as the replica stores them; undefined when invalid. */
function selectionOf(input: ZeroPageInput) {
  const parsed = pageSelection.safeParse("settingsId" in input ? { settingsId: input.settingsId, owner: input.owner }
    : "datasetId" in input ? { datasetId: input.datasetId, groupId: input.groupId, partitionId: input.partitionId ?? null }
      : { benchmarkId: input.benchmarkId, groupId: input.groupId ?? null, partitionId: input.partitionId ?? null });
  return parsed.success ? normalizedPage(parsed.data) : undefined;
}

/** Identify a valid page selection per viewer, without the sort and offset that apply locally. */
function pageScope(input: ZeroPageInput, userId: string) {
  const selection = selectionOf(input);
  return selection ? JSON.stringify([userId, pageKey(selection)]) : undefined;
}

/** The named query holding this page: the name a fallback reports it by, and the call that opens it on a client. */
function pageRead(args: Selection) {
  type Client = NonNullable<ReturnType<typeof useZeroReadClient>>;
  if ("datasetId" in args) return { name: "leaderboards.datasetPage", open: (zero: Client) => zero.materialize(zeroReadQueries.leaderboards.datasetPage(args), { ttl: ZERO_QUERY_TTL }) };
  if (!("settingsId" in args)) return { name: "leaderboards.page", open: (zero: Client) => zero.materialize(zeroReadQueries.leaderboards.page(args), { ttl: ZERO_QUERY_TTL }) };
  const { settingsId } = args;
  return args.owner === "benchmark" ? { name: "leaderboards.modelPage", open: (zero: Client) => zero.materialize(zeroReadQueries.leaderboards.modelPage({ settingsId }), { ttl: ZERO_QUERY_TTL }) }
    : { name: "leaderboards.datasetModelPage", open: (zero: Client) => zero.materialize(zeroReadQueries.leaderboards.datasetModelPage({ settingsId }), { ttl: ZERO_QUERY_TTL }) };
}

/** The replicated row when it is the page this read names, else undefined. */
function rowFor(args: Selection, value: unknown): PageRow | undefined {
  if ("settingsId" in args) {
    const parsed = modelRowSchema.safeParse(value);
    return parsed.success && parsed.data.settingsId === args.settingsId ? parsed.data : undefined;
  }
  if ("datasetId" in args) {
    const parsed = datasetRowSchema.safeParse(value);
    return parsed.success && parsed.data.datasetId === args.datasetId && parsed.data.groupId === args.groupId
      && (args.partitionId === null || parsed.data.partitionId === args.partitionId) ? parsed.data : undefined;
  }
  const parsed = rowSchema.safeParse(value);
  return parsed.success && parsed.data.benchmarkId === args.benchmarkId && (args.groupId === null || parsed.data.groupId === args.groupId)
    && (args.partitionId === null || parsed.data.partitionId === args.partitionId) ? parsed.data : undefined;
}

let lastLeaderboardRevocation = 0;

/** Give each new revocation a fresh REST cache key even across remounts or same-millisecond clock ticks. */
function nextRevocationBoundary(previous: number) {
  lastLeaderboardRevocation = Math.max(Date.now(), previous + 1, lastLeaderboardRevocation + 1);
  return lastLeaderboardRevocation;
}

/** Filter the stored order before paging. Let REST handle revisions, unsupported sorts and missing facets. */
export function pageForRead<P extends { items: unknown[]; incomplete?: unknown[]; workflows?: unknown; workflow_enriched?: boolean }>(row: { page: P; pageOrders: Record<string, number[]>; scoresUpdating: boolean; scoresStale: boolean; computedAt: number },
  { revision = null, offset = 0, limit = PAGE_SIZE, sort = [], filters }: Cut): P | undefined {
  if (revision !== null || sort.length > 1) return undefined;
  const order = sort.length ? row.pageOrders[sort[0]] : undefined;
  if (sort.length && !order) return undefined;
  const page = row.page;
  if (requiresWorkflowEnrichment(filters) && page.workflow_enriched !== true) return undefined;
  let items = order ? order.map((index) => page.items[index]) : page.items;
  let filtered;
  if (hasFacetFilters(filters)) {
    if (!page.workflows || !page.incomplete) return undefined;
    const candidates = replicaCompetitors([...items, ...page.incomplete]);
    if (!candidates) return undefined;
    const matches = matchingIndices(candidates, filters);
    if (!matches) return undefined;
    const incomplete = page.incomplete.filter((_, index) => matches.has(items.length + index));
    items = items.filter((_, index) => matches.has(index));
    filtered = { total: items.length, incomplete };
  }
  // The replica publishes only the board's own row, so its page and its board share one time.
  const computed_at = new Date(row.computedAt).toISOString();
  const result = { ...page, ...filtered, items: items.slice(offset, offset + limit), limit, offset,
    scores_updating: row.scoresUpdating, scores_stale: row.scoresStale, computed_at, board_computed_at: computed_at };
  delete result.workflow_enriched;
  return result;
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
export function useZeroLeaderboardPage(input: StandardInput | DatasetInput, enabled?: boolean): ReturnType<typeof usePage> & { page: BenchmarkLeaderboardPage | undefined };
export function useZeroLeaderboardPage(input: ModelInput, enabled?: boolean): ReturnType<typeof usePage> & { page: ModelGroupPage | undefined };
export function useZeroLeaderboardPage(input: ZeroPageInput, enabled?: boolean): ReturnType<typeof usePage>;
export function useZeroLeaderboardPage(input: ZeroPageInput, enabled = true) { return usePage(input, enabled); }

/** The shared or owned read of a stored page, cut for this caller's sort, offset and limit. */
function usePage(input: ZeroPageInput, enabled: boolean) {
  const inherited = useContext(SharedPageContext);
  const zero = useZeroReadClient();
  const { identity } = useIdentity();
  const key = pageScope(input, identity.userId);
  const shared = enabled && key !== undefined && inherited?.enabled && inherited.key === key && inherited.zero === zero;
  const owned = useOwnedZeroLeaderboardPage(input, enabled && !shared);
  const read = shared ? inherited.read : owned;
  // The inherited read was cut for its owner's sort, offset and limit; cut it again for this caller's.
  const { revision, offset, limit, filters } = input;
  const sortKey = input.sort?.join(",") ?? "";
  const selection = useMemo(() => selectionOf(input), [key]); // eslint-disable-line react-hooks/exhaustive-deps
  const page = useMemo(/** Attach evidence references to this viewer's page cut. */ () => {
    if (!read.row) return undefined;
    const cut = pageForRead<BenchmarkLeaderboardPage | ModelGroupPage>(read.row, { revision, offset, limit, filters, sort: sortKey ? sortKey.split(",") : [] });
    if (!cut || !selection || !cut.evidence_board_id) return cut;
    const evidence_ref = {page: selection, pageId: read.row.pageId, boardId: cut.evidence_board_id};
    return {...cut, items: cut.items.map(/** Bind a ranked row to its page version. */ row => ({...row, evidence_ref})), incomplete: cut.incomplete.map(/** Bind an incomplete row to its page version. */ row => ({...row, evidence_ref}))};
  }, [read.row, revision, offset, limit, filters, sortKey, selection]);
  // A row Zero holds but cannot cut for this sort or revision is REST's to answer.
  const uncut = enabled && !!read.row && !page;
  useReportFallback(selection && uncut ? pageRead(selection).name : undefined, uncut ? "uncut" : undefined);
  return { ...read, page, coldNoRow: enabled && read.coldNoRow, fallbackReady: read.fallbackReady || uncut };
}

/** Render only the current viewer's stored page; a cold, revoked or unconnected replica requires fresh REST. */
function useOwnedZeroLeaderboardPage(input: ZeroPageInput, enabled: boolean) {
  const zero = useZeroReadClient();
  const { wait, hidden } = useZeroConnectionWait(zero);
  const noClient = useZeroNoClientReason();
  const { identity } = useIdentity();
  const key = pageScope(input, identity.userId) ?? "";
  const args = useMemo(() => selectionOf(input), [key]); // eslint-disable-line react-hooks/exhaustive-deps
  const [connection, setConnection] = useState<{ zero: typeof zero; connected: boolean }>();
  const connected = !!zero && (connection?.zero === zero ? connection.connected : zero.connection.state.current.name === "connected");
  const [snapshot, setSnapshot] = useState<{ key: string; zero: typeof zero; row?: PageRow; removedAt: number; withdrawnAt: number; completeNoRow?: boolean }>();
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
    // A served row stays through a reconnect (Open questions Q1, 2026-11-06); with none shown, REST may show
    // only a read made after the connection dropped.
    const unsubscribe = zero?.connection.state.subscribe((state) => {
      setConnection({ zero, connected: state.name === "connected" });
      if (state.name !== "connected" && wasConnected) setSnapshot((previous) => previous && !previous.row
        ? { ...previous, removedAt: nextRevocationBoundary(previous.removedAt) } : previous);
      wasConnected = state.name === "connected";
    });
    return () => { active = false; unsubscribe?.(); };
  }, [zero]);
  useEffect(() => {
    if (!enabled || !zero || !connected || !args) return;
    let active = true;
    const readSpec = pageRead(args);
    const view = readSpec.open(zero);
    const history = retainZeroHistory(zero, JSON.stringify(["leaderboard", readSpec.name, key]));
    const unsubscribe = (view.addListener as (listener: (value: unknown, resultType?: string) => void) => () => void)((value, resultType) => {
      if (!active) return;
      const row = rowFor(args, value);
      // First rows time the page view, not a view shown: the only views kept mounted behind `hidden` (Prompts, Task QA)
      // read no Zero, and a kept-mounted Zero reader would need the `ViewShown` check that `useMarkContent` makes.
      if (row) { history.entry.seen = true; markFirstRows(); }
      const seen = history.entry.seen;
      // Zero answered that no stored row exists: REST answers (Building or a live read), with no fixed delay.
      if (!row && resultType === "complete") setFallbackKey(key);
      setSnapshot((previous) => {
        // A partial answer while the replica re-syncs is not the row going away.
        if (previous?.key === key && !row && previous.row && resultType !== "complete") return previous;
        // A row that was shown (in this mount or earlier on this client) and is gone was revoked or deleted:
        // REST may show only a read made after this.
        const prior = previous?.key === key ? previous : undefined;
        const wasSeen = Boolean(prior?.row) || seen;
        const withdrawnAt = prior?.withdrawnAt ?? 0;
        const freshAfter = prior?.removedAt ?? 0;
        if (!row && resultType === "complete" && wasSeen) {
          const removedAt = nextRevocationBoundary(freshAfter);
          return { key, zero, row, completeNoRow: false, removedAt, withdrawnAt: withdrawnAt || removedAt };
        }
        return { key, zero, row, completeNoRow: value == null && resultType === "complete", removedAt: freshAfter, withdrawnAt: row ? 0 : withdrawnAt };
      });
    });
    return /** Release the page after detaching the listener. */ () => {
      active = false; unsubscribe(); view.destroy(); history.release();
    };
  }, [zero, connected, enabled, args, key]);
  // Review finding (PR 1260, stale access while authorization is down) stands as decided: while Zero cannot read
  // a viewer's stored keys it keeps what that viewer was already given (PR rules box, approved 2026-10-28);
  // a revocation lands when the page's key row goes, or at the first retransform that reads the list.
  const row = enabled && snapshot?.key === key && snapshot.zero === zero ? snapshot.row : undefined;
  let freshAfter = 0;
  if (snapshot?.key === key) {
    const clientReplaced = snapshot.zero !== zero;
    const disconnectedPriorRow = !connected && snapshot.row !== undefined;
    freshAfter = clientReplaced || disconnectedPriorRow ? Infinity : snapshot.removedAt;
  }
  // Zero's own answer for this key (a row, no row, or a removal) ends REST's hold (`useRestHold`, STA-313).
  const zeroAnswered = !!row || fallbackKey === key || freshAfter > 0;
  const { held, record } = useRestHold(key, enabled && wait && !zeroAnswered);
  // REST waits while a replica will answer (`useZeroConnectionWait`), up to the deadline, and answers once Zero says there is no row.
  const waiting = enabled && !!process.env.NEXT_PUBLIC_GE_ZERO_URL && wait && fallbackKey !== key && freshAfter <= 0 && !held;
  // Review finding (a replaced client's silent replica waits for ever) stands as decided: `freshAfter` above zero is a
  // revocation's owed fresh read, which the deadline never overrides, and a row already shown needs no REST.
  const slow = useZeroSlow(waiting && !row, key);
  const fallbackReady = Number.isFinite(freshAfter) && (!waiting || !!slow);
  // Why REST answers in this page's place, in the order `fallbackReady` tests them; a disabled read is REST by design.
  let reason: FallbackReason | undefined;
  if (!enabled || !args || row || !fallbackReady) reason = undefined;
  else if (!process.env.NEXT_PUBLIC_GE_ZERO_URL) reason = "no-url";
  else if (!wait) reason = hidden ? "hidden" : zero ? "not-answering" : noClient;
  else if (held) reason = held;
  else reason = freshAfter > 0 ? "withdrawn" : slow?.reason ?? "no-row";
  const [priorFallback, setPriorFallback] = useState<{ key: string; zero: typeof zero }>();
  const usedFallback = priorFallback?.key === key && priorFallback.zero === zero;
  if (reason && reason !== "no-row" && !usedFallback) setPriorFallback({ key, zero });
  // Review (pre-push: a `no-url` hold is dead state) stands as decided: a build without the URL never waits, so that hold never shows,
  // and the list and display reads hold it the same way.
  record(!wait && !zeroAnswered ? reason : undefined);
  useReportFallback(args ? pageRead(args).name : undefined, reason);
  const coldNoRow = reason === "no-row" && !usedFallback && connected && snapshot?.key === key && snapshot.zero === zero && snapshot.completeNoRow === true;
  // Workflow controls react to a confirmed withdrawal of this viewer's page.
  const withdrawnAt = enabled && snapshot?.key === key ? snapshot.withdrawnAt : 0;
  return { row, updatedAt: row?.computedAt, coldNoRow, fallbackReady, freshAfter: enabled ? freshAfter : 0, withdrawnAt };
}

// 2026-12-13, STA-901: a second startup GET followed 13–16 s leaderboard reads.
const LEADERBOARD_READY_DEADLINE_MS = 1_000;

type FirstPageRead = { scope: string; key: string; selection: string | null; waiting: boolean };

/** Hold a cold read until its subscription settles or the opening deadline expires (ADR-0049). */
export function useLeaderboardRestEnabled({ key, subject, scope, selection = null, enabled, eligible, hasRow }: {
  key: string; subject: string | readonly string[] | null; scope: string; selection?: string | null;
  enabled: boolean; eligible: boolean; hasRow: boolean;
}): boolean {
  const client = useQueryClient();
  const live = useLiveEvents();
  const shown = useContext(ViewShown);
  const cache = client.getQueryCache();
  const query = cache.get(key);
  const cold = !query || (!query.isFetched() && query.state.data === undefined && query.state.fetchStatus === "idle" && !query.isActive());
  const canWait = enabled && eligible && subject && cold && live && !live.hasStartedRead(key) && shown
    && typeof document !== "undefined" && document.visibilityState !== "hidden";
  const [opening, setOpening] = useState<FirstPageRead>();
  const current = opening?.scope === scope ? opening : undefined;
  const waiting = !!canWait && (!current || current.waiting && current.key === key && current.selection === selection);
  if (!current && (enabled || hasRow)) setOpening({ scope, key, selection, waiting });
  else if (current?.waiting && !waiting) setOpening({ ...current, waiting: false });

  const budget = useRef<{ opening: FirstPageRead; deadline: number } | undefined>(undefined);
  useEffect(/** End the same opening wait on a stream event, another read or its one deadline. */ () => {
    if (!waiting || !current || !live || !subject) return;
    if (budget.current?.opening !== current) budget.current = { opening: current, deadline: performance.now() + LEADERBOARD_READY_DEADLINE_MS };
    /** A release from a replaced page cannot change the new opening. */
    const release = () => setOpening((value) => value === current ? { ...value, waiting: false } : value);
    const timer = setTimeout(release, Math.max(0, budget.current.deadline - performance.now()));
    const stopCache = cache.subscribe(/** A second observer can start this query while the page waits. */ (event) => {
      if (event.query.queryHash === key && event.type === "updated" && event.action.type === "fetch") release();
    });
    let active = true;
    let stopLive: (() => void) | undefined;
    queueMicrotask(/** Register after the component's ordinary live subscription effect. */ () => {
      if (!active) return;
      const latest = cache.get(key);
      if (!latest || latest.isActive() || latest.isFetched() || latest.state.data !== undefined
        || latest.state.fetchStatus !== "idle" || live.hasStartedRead(key)) release();
      else stopLive = live.whenSubjectsSettle(typeof subject === "string" ? [subject] : subject, release);
    });
    return /** Remove the one-shot deadline and listeners when the page moves on. */ () => {
      active = false;
      clearTimeout(timer);
      stopCache();
      stopLive?.();
    };
  }, [waiting, current, live, cache, key, subject]);

  return enabled && !waiting;
}

/** Open Run scores after subscribing to the viewer's runs and stored scores. */
export function useScoreReadEnabled(queryKey: QueryKey, viewer: string): boolean {
  const key = hashKey(queryKey);
  const subjects = useMemo(/** Run scores follow score commits even when no board is marked. */ () => {
    const runs = liveSubject.userRuns(viewer);
    return runs ? [liveSubject.scores, runs] : [liveSubject.scores];
  }, [viewer]);
  useLiveSubjects(subjects, queryKey);
  return useLeaderboardRestEnabled({
    key, scope: key, subject: subjects, enabled: true, eligible: true, hasRow: false,
  });
}

/** Re-read a REST page each time the stored row it stands in for changes: a page Zero cannot cut
 *  (two sort keys, an unstored column) follows later scores as a cut page does. */
export function useRestFollowsStoredRow(queryKey: QueryKey, live: { page?: unknown; updatedAt?: number; row?: { page?: unknown; scoresUpdating: boolean; scoresStale: boolean } }, revision: string | null = null, enabled = true): void {
  const client = useQueryClient();
  const key = hashKey(queryKey);
  // A named revision's REST page is not the stored row, which is the current revision's.
  const following = enabled && revision === null && live.page === undefined;
  const at = following ? live.updatedAt : undefined;
  const flagged = following && !!live.row && (live.row.scoresUpdating || live.row.scoresStale);
  const stale = following && !!live.row?.scoresStale;
  // A board held for a run keeps its stamp while its page takes each score, so the page itself is watched.
  const row = live.row;
  const paged = useMemo(() => following && row ? hashKey([row.page]) : undefined, [following, row]);
  // Every change counts in `asks`, never reset; `owedAsk` and `firstAsk` are the counts of this key's latest
  // change that re-reads and latest first row, and `asked` the count already asked for.
  const [seen, setSeen] = useState({ key, at, paged, flagged, stale, asks: 0, owedAsk: 0, firstAsk: 0, firstAt: 0, marked: false });
  /** The state after a change that always re-reads, when `due`. */
  const owe = (due: boolean) => due ? { asks: seen.asks + 1, owedAsk: seen.asks + 1 } : {};
  // Review (a first marked row's page change owes its own re-read) does not hold: REST's `computed_at`
  // is the stored row's own stamp, so an answer stamped later was read from a later whole build, which
  // holds every page change made under the older stamp; an equal stamp already re-reads.
  if (seen.key !== key || seen.at !== at) {
    const same = seen.key === key, arrived = same && seen.at === undefined && at !== undefined;
    setSeen({ ...seen, key, at, paged, flagged, stale, owedAsk: same ? seen.owedAsk : 0, ...owe(same && at !== undefined && !arrived),
      ...arrived ? { asks: seen.asks + 1, firstAsk: seen.asks + 1, firstAt: at, marked: flagged } : { firstAsk: 0, firstAt: 0, marked: false } });
  }
  // A pass that changed no number keeps the stamp, so its flags are what retire a page's "updating" line
  // and update its stale warning; an "updating" mark alone reads nothing.
  else if (seen.flagged !== flagged || seen.stale !== stale) setSeen({ ...seen, flagged, stale, ...owe((seen.flagged && !flagged) || seen.stale !== stale) });
  else if (seen.paged !== paged) setSeen({ ...seen, paged, ...owe(seen.paged !== undefined && paged !== undefined) });
  const asked = useRef(0);
  const { asks, owedAsk, firstAsk, firstAt, marked } = seen;
  useEffect(/** Re-read the REST page once for all the changes not yet asked for. */ () => {
    if (!enabled) return undefined;
    const owed = owedAsk > asked.current, checking = firstAsk > asked.current;
    if (!owed && !checking) return undefined;
    const queryKey = JSON.parse(key) as QueryKey;
    // A first read in flight with no data would answer an invalidation itself, though its answer may predate the change;
    // a re-read with data is cancelled and restarted. A first-row check needs the settled answer's stamp.
    /** Whether to wait for the read in flight before settling. */
    const waits = (): boolean => {
      const state = client.getQueryState(queryKey);
      return state?.fetchStatus === "fetching" && (!owed || state.data === undefined);
    };
    /** Record what is asked for, then re-read if a change is owed or the first row is newer than REST's answer; a settled
     *  read stamped after the row's current stamp came from a later build, which already holds the owed change. */
    const settle = (answered: boolean): void => {
      asked.current = asks;
      const state = client.getQueryState(queryKey);
      // Review (pass the row's marked state, so an equal stamp holds an unmarked row's change) does not hold: the flag
      // trigger (`refresh_stored_page_flags`, migration 20261102) clears scores_updating and scores_stale without moving
      // computed_at, and a held board's page is stored under its stamp (`_store_board`), so a row unmarked now may have
      // changed under one stamp, and an answer with that stamp can predate the change.
      const holds = answered && at !== undefined && computedSince(state?.data, at, true);
      if ((owed && !holds) || (checking && state?.dataUpdatedAt && !computedSince(state.data, firstAt, marked))) void client.invalidateQueries({ queryKey, exact: true });
    };
    if (!waits()) { settle(false); return undefined; }
    const stop = client.getQueryCache().subscribe(/** Settle once, when the read in flight ends. */ (event) => {
      if (event.query.queryHash !== key || waits()) return;
      // Invalidating notifies this listener again while it runs, so it stops first.
      stop();
      settle(true);
    });
    return stop;
  }, [asks, owedAsk, firstAsk, firstAt, marked, at, key, client, enabled]);
}

/** Whether a REST page was computed no earlier than the stored row Zero shows (both server stamps); a marked
 *  row (a held board's, for its whole run) changes its page under one stamp, so only a later stamp proves it. */
function computedSince(page: unknown, rowComputedAt: number, marked: boolean): boolean {
  const at = Date.parse((page as { computed_at?: string | null } | undefined)?.computed_at ?? "");
  return Number.isFinite(at) && (marked ? at > rowComputedAt : at >= rowComputedAt);
}

/** The change signal of a group read: the Zero row's update time when a row is shown, else when REST last answered. */
export function groupChangedAt(zeroUpdatedAt: number | undefined, restUpdatedAt: number): number {
  return zeroUpdatedAt ?? restUpdatedAt;
}

/** Read the exact comparison metadata keys after a completed page changes; a string signal also names its group. */
export function useRefreshComparisonMetadata(changedAt: number | string, summaryKey: QueryKey, settingsKey?: QueryKey): void {
  const client = useQueryClient();
  const keys = JSON.stringify([summaryKey, settingsKey]);
  useEffect(/** Refresh only while this effect still owns the displayed scope. */ () => {
    if (!changedAt) return;
    const [summary, settings] = JSON.parse(keys) as [QueryKey, QueryKey | null];
    let active = true;
    const summaryFilter = { queryKey: summary, exact: true };
    const summaryQuery = client.getQueryCache().find(summaryFilter);
    if (summaryQuery && !summaryQuery.isActive()) {
      // Review finding (restore the later cached summary) shown invalid: a browser receipt time
      // cannot prove metadata is current. Mark just this summary stale for one read on enable.
      summaryQuery.invalidate();
    // `useReadRefusedAgain` reads a refused summary again, once.
    } else if (!isQueryAccessRefused(summaryQuery)) {
      const activeSummary = { ...summaryFilter, type: "active" } as const;
      void afterCurrentQueryReads(client, activeSummary, /** Update the active summary without invalidating the browser cache. */ async () => {
        if (active) await client.refetchQueries(activeSummary, { cancelRefetch: false });
      });
    }
    if (settings) {
      const settingsFilter = { queryKey: settings, exact: true };
      void afterCurrentQueryReads(client, settingsFilter, /** Refetch an open editor and mark closed choices stale. */ async () => {
        if (active) await client.invalidateQueries(settingsFilter, { cancelRefetch: false });
      });
    }
    return /** Leave later page events or scopes responsible for their reads. */ () => { active = false; };
  }, [changedAt, client, keys]);
}

// Review finding (a row already there at mount asks nothing) shown invalid: the read was refused while
// Zero held that row, so asking again repeats it. A row that leaves and returns counts as delivered.
/** Read a hidden scope again when Zero's row appears or changes version. A query the server did not refuse
 *  itself (it had answered, or a purge cleared it) is also read once when its scope hides. */
export function useReadRefusedAgain(refused: boolean, query: UseQueryResult<unknown, Error>, row: { pageId: string } | undefined): void {
  const { refetch, fetchStatus, isSuccess, error } = query;
  const version = row?.pageId;
  const seen = useRef(version);
  useEffect(/** Ask once for each hide and each delivered row. */ () => {
    const delivered = version !== undefined && version !== seen.current;
    seen.current = version;
    const unasked = fetchStatus === "idle" && (isSuccess || isPurged(error));
    if (refused && (unasked || delivered)) void refetch({ cancelRefetch: false });
  }, [refused, version, fetchStatus, isSuccess, error, refetch]);
}

/** A read with nothing to show: its error, else pending until REST answers it. */
export function hiddenResult<T>(query: UseQueryResult<unknown, Error>): UseQueryResult<T, Error> {
  const hidden = { ...query, data: undefined, isSuccess: false, isPlaceholderData: false, isRefetchError: false };
  return (query.isError ? { ...hidden, isLoadingError: true } : { ...hidden, status: "pending", isPending: true, isError: false, error: null,
    isLoadingError: false, isRefetching: false, isLoading: query.isFetching, isInitialLoading: query.isFetching }) as unknown as UseQueryResult<T, Error>;
}

/** Stamp pages on cache insertion. A promise wrapper delays refusals past sibling cancellations. */
export function shareLeaderboardPage(previous: unknown, incoming: unknown) {
  // TanStack also passes placeholders here. A cached page keeps its original receipt.
  const page = incoming && typeof incoming === "object" && "workflows" in incoming && !("restReceipt" in incoming)
    ? withLeaderboardReceipt(incoming) : incoming;
  return replaceEqualDeep(previous, page);
}

/** Overlay a ready stored page without persisting it or exposing a pre-revocation or refused REST result. */
export function pageReadResult<T>(query: UseQueryResult<T, Error>, data: T | undefined, freshAfter: number, updatedAt = 0, refused = false): UseQueryResult<T, Error> & { fromZero?: true } {
  if (refused) return hiddenResult<T>(query);
  if (data !== undefined) return { ...query, data, fromZero: true, error: null, status: "success", isError: false, isPending: false, isSuccess: true,
    isLoading: false, isInitialLoading: false, isLoadingError: false, isRefetchError: false, isRefetching: false,
    isFetching: false, fetchStatus: "idle", isPaused: false, isPlaceholderData: false, dataUpdatedAt: updatedAt } as UseQueryResult<T, Error> & { fromZero: true };
  if (freshAfter > 0 && query.isPlaceholderData) return hiddenResult<T>(query);
  return query;
}
