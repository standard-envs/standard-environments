"use client";

import { type QueryClient, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import type { AgentRosterEntry, AgentVerdict, UnreadableAgent } from "@/contracts";
import {
  type CardPick,
  cardRowKey,
  LISTING_DEADLINE_MS,
  rowCredentials,
  stalledIfOverdue,
  withListingWait,
} from "@/lib/harness-versions";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { useZeroAgentVerdicts } from "@/lib/zero-reads";

import * as api from "./client";
// Review finding shown invalid: the cycle stays, as the STA-487 plan ruled. hooks.ts imports this
// module back for useVault and useVersionFallbackRows, and each side reads the other's exports only
// in function bodies. A load-time read fails tests in either module: roster-first test files catch
// one in hooks.ts, and hooks-first ones such as datasets-zero.test.tsx catch one here.
import { queryKeys } from "./hooks";

/** The one roster query both the picker and the vault read: verdicts only,
 *  since model lists load per agent once it is picked. */
function agentRosterQuery(devUserId: string, pluginPicks = false) {
  return {
    queryKey: queryKeys.agents(devUserId, pluginPicks),
    queryFn: /** Read the viewer's verdicts over REST. */ ({ signal }: { signal: AbortSignal }) =>
      api.fetchAgentVerdicts(signal, pluginPicks),
  };
}

// Review finding (PR #3475): the 2026-12-04 principal ruling requires a bounded failure-only retry sequence.
const REPROBE_ATTEMPTS = 3;

// Review finding (PR #3475): this hook owns the re-probe lifecycle so a viewer or authorization change
// resets the request and its event queue with the roster that observed it.
/** The viewer's verdicts from Zero, or the event-backed REST read when Zero cannot answer. */
export function useAgentRoster(devUserId: string, pluginPicks = false, enabled = true) {
  const rows = useZeroAgentVerdicts(devUserId, pluginPicks, enabled);
  // Review finding (PR #3475), shown equivalent: dropping the userId test changes no reachable answer. ZeroReadProvider serves
  // only the current identity's client, whose agentVerdicts.list reads that viewer's own marker, and useZeroRows keys rows by
  // client and id without keepWhilePending, so after a viewer switch this hook sees pending, never the last viewer's marker;
  // every caller's devUserId is identity.userId.
  const fromZero = Array.isArray(rows) && rows.length === 1 && rows[0]?.userId === devUserId;
  const pending = rows === ZERO_PENDING;
  const rest = enabled && !fromZero && !pending;
  // Events keep a cached fallback current while Zero waits, without starting a GET.
  const fallbackEvents = enabled && !fromZero;
  const revokedAt = rows && typeof rows === "object" && "zeroReadRevokedAt" in rows ? rows.zeroReadRevokedAt : undefined;
  const scope = `${devUserId}:${pluginPicks}`;
  const [authority, setAuthority] = useState<{ scope: string; wasZero: boolean; revokedAt?: number; generation?: string }>({ scope, wasZero: false });
  const currentAuthority = authority.scope === scope ? authority : { scope, wasZero: false };
  const boundary = (revokedAt !== undefined && revokedAt !== currentAuthority.revokedAt) || (rest && currentAuthority.wasZero);
  const nextAuthority = boundary
    ? { scope, wasZero: false, revokedAt, generation: crypto.randomUUID() }
    : fromZero && !currentAuthority.wasZero ? { ...currentAuthority, wasZero: true } : currentAuthority;
  if (nextAuthority !== authority) setAuthority(nextAuthority);
  useLiveSubjects([fallbackEvents && liveSubject.credentials(devUserId), fallbackEvents && liveSubject.endpoints(devUserId),
    fallbackEvents && liveSubject.platformModels], queryKeys.agents(devUserId));
  const rosterQuery = agentRosterQuery(devUserId, pluginPicks);
  const queryKey = nextAuthority.generation ? [...rosterQuery.queryKey, "authority", nextAuthority.generation] : rosterQuery.queryKey;
  const query = useQuery({ ...rosterQuery, queryKey, enabled: rest, staleTime: 60_000 });
  const marker = fromZero ? rows[0] : undefined;
  const data = useMemo(/** Decode the current stored verdicts once per marker. */ () => marker
    ? api.agentVerdictsFromWire(marker.verdicts.map(/** Extract the REST-shaped verdict. */ (row) => row.verdict)) : undefined, [marker]);
  const reprobe = useRef<{ scope: string; enabled: boolean; revokedAt?: number; active: boolean;
    status: "idle" | "pending" | "done" | "exhausted"; latest: string; exhaustedAt: string; attempts: number;
    stale: Set<string>; queued: Set<string>;
    timer?: ReturnType<typeof setTimeout> }>(null);
  useEffect(/** Bind the reprobe lifecycle to the viewer and authorization epoch. */ () => {
    const previous = reprobe.current;
    const state = previous && previous.scope === scope && previous.enabled === enabled && previous.revokedAt === revokedAt
      ? previous : { scope, enabled, revokedAt, active: true, status: "idle" as const,
      latest: "", exhaustedAt: "", attempts: 0, stale: new Set<string>(), queued: new Set<string>(),
      timer: undefined as ReturnType<typeof setTimeout> | undefined };
    state.active = true;
    reprobe.current = state;
    return /** End this epoch; a retry still pending is cancelled and marked exhausted. */ () => {
      state.active = false;
      if (state.timer !== undefined) {
        clearTimeout(state.timer);
        state.timer = undefined;
        state.status = "exhausted";
        state.exhaustedAt = state.latest;
      }
    };
  }, [scope, enabled, revokedAt]);
  useEffect(/** Reprobe newly stale trial rows without polling unchanged state. */ () => {
    const state = reprobe.current;
    // Review finding (PR #3475): the publisher writes reprobe_due only for trial rows;
    // test_only_self_hosted_trial_rows_ask_for_a_reprobe covers both contexts.
    if (!marker || pluginPicks || !enabled || !state || state.scope !== scope || state.revokedAt !== revokedAt) return;
    const signature = JSON.stringify(marker.verdicts);
    state.latest = signature;
    const stale = new Set(marker.verdicts.filter(/** Keep rows asking for a probe. */ (row) => row.reprobeDue)
      .map(/** Identify each stale harness. */ (row) => row.harness));
    const newlyStale = [...stale].filter(/** Keep new stale episodes. */ (harness) => !state.stale.has(harness));
    state.stale = stale;
    for (const harness of state.queued) if (!stale.has(harness)) state.queued.delete(harness);
    if (state.status === "pending") { for (const harness of newlyStale) state.queued.add(harness); return; }
    if (stale.size === 0 || (state.status === "done" && newlyStale.length === 0)
      || (state.status === "exhausted" && state.exhaustedAt === signature && newlyStale.length === 0)) return;
    // polling-allowed: retry useAgentRoster.attempt 2026-12-04 ruling permits failure-only backoff.
    /** Retry only a failed request, leaving no timer after success or exhaustion. */
    const attempt = () => {
      state.attempts += 1;
      void api.reprobeAgentEndpoints().then(/** Dispatch any new stale event observed during the request. */ () => {
        if (!state.active) return;
        state.status = "done";
        if (state.queued.size > 0) start();
      }).catch(/** Back off only after failure, then leave the request exhausted. */ () => {
        if (!state.active) return;
        if (state.attempts >= REPROBE_ATTEMPTS) {
          state.status = "exhausted";
          state.exhaustedAt = state.latest;
          if (state.queued.size > 0) start();
          return;
        }
        state.timer = setTimeout(/** Clear the fired timer before retrying. */ () => { state.timer = undefined; attempt(); }, 1000 * 2 ** (state.attempts - 1));
      });
    };
    /** Start one request sequence for a newly observed stale event. */
    const start = () => { state.status = "pending"; state.attempts = 0; state.queued.clear(); attempt(); };
    start();
  }, [marker, pluginPicks, enabled, scope, revokedAt]);
  if (fromZero) return { ...query, data, error: null, status: "success" as const, isSuccess: true,
    isError: false, isPending: false, isLoading: false, isFetching: false, isFetched: true, fallbackEvents };
  if (pending) return { ...query, data: undefined, error: null, status: "pending" as const, isSuccess: false,
    isError: false, isPending: true, isLoading: true, fallbackEvents };
  return { ...query, fallbackEvents };
}

export const NO_VERDICTS: readonly AgentVerdict[] = [];
const NO_UNREADABLE: readonly UnreadableAgent[] = [];

/** The picked cards' full rows and read errors, keyed by `cardRowKey`. */
export interface PickedAgentRows {
  /** Full rows of picked cards by `cardRowKey`; a row keeps its last data across
   *  a failed refetch. */
  readonly rows: ReadonlyMap<string, AgentRosterEntry>;
  /** Picked cards whose full read failed with no row to fall back on. */
  readonly rowErrors: ReadonlyMap<string, Error>;
}

/** One card's full row at its release, stamped with its wait on the main VM; a read
 *  that fails past the deadline still marks that wait stalled, then rethrows. */
export async function readCardRow(
  queryClient: QueryClient,
  devUserId: string,
  pick: CardPick,
  credentials: string,
  signal: AbortSignal,
  pluginPicks = false,
): Promise<AgentRosterEntry> {
  const queryKey = queryKeys.agentModels(
    devUserId, pick.harness, pick.harnessVersion, pluginPicks, credentials);
  const startedAt = Date.now();
  const clientReadSequence = api.nextPickerReadSequence();
  try {
    const row = await api.fetchAgentModels(
      pick.harness,
      signal,
      pick.harnessVersion,
      pluginPicks,
      credentials ? credentials.split(",") : [],
    );
    const stamped = { ...withListingWait(row, queryClient.getQueryData(queryKey), Date.now()), clientReadSequence };
    // A read naming no sign-in also fills the preferred sign-in's key, unless a row landed there
    // during this read, so a card taking that sign-in reads nothing again (#1784).
    const preferred = credentials ? undefined : stamped.satisfyingCredentialId;
    const preferredKey = preferred && queryKeys.agentModels(
      devUserId, pick.harness, pick.harnessVersion, pluginPicks, preferred);
    // Review finding shown invalid: a row written in the millisecond this read began is as recent
    // as the read's start, so keeping it shows a current list; the preferred key comes from this
    // response, so its state cannot be captured before the await.
    if (
      preferredKey &&
      (queryClient.getQueryState(preferredKey)?.dataUpdatedAt ?? 0) < startedAt
    ) {
      queryClient.setQueryData(preferredKey, stamped);
    }
    return stamped;
  } catch (error) {
    const stalled = stalledIfOverdue(queryClient.getQueryData(queryKey), Date.now());
    if (stalled) queryClient.setQueryData(queryKey, stalled);
    throw error;
  }
}

/** The picker's roster: verdicts for options and each picked card's full row at its release,
 *  re-read as listings land; `pluginPicks` reads the roster a plugin's pick is judged by. */
export function usePickerRoster(devUserId: string, picks: readonly CardPick[], pluginPicks = false) {
  const list = useAgentRoster(devUserId, pluginPicks);
  const queryClient = useQueryClient();
  // The REST roster subscription already invalidates model rows under the same prefix.
  useLiveSubjects([!list.fallbackEvents && liveSubject.credentials(devUserId), !list.fallbackEvents && liveSubject.endpoints(devUserId),
    !list.fallbackEvents && liveSubject.platformModels],
    ["agents", devUserId, "models"]);
  // Only picked cards stay observed, so a roster invalidation never re-reads
  // an agent that was loaded and then dropped (CodeRabbit, PR 554).
  const keys = useMemo(/** List the picked cards' distinct row keys, sorted. */ () =>
    Array.from(new Set(picks.map(cardRowKey))).sort(), [picks]);
  // A stable `combine` keeps these maps' identity until a picked row changes.
  const combine = useCallback(
    /** Split the card queries' results into rows and errors by row key. */
    (results: readonly { data?: AgentRosterEntry; error: Error | null }[]): PickedAgentRows => {
      const rows = new Map<string, AgentRosterEntry>();
      const rowErrors = new Map<string, Error>();
      results.forEach(/** File one query's row, or its error, under its key. */ (result, index) => {
        const key = keys[index];
        if (key === undefined) return;
        if (result.data) rows.set(key, result.data);
        else if (result.error) rowErrors.set(key, result.error);
      });
      return { rows, rowErrors };
    },
    [keys],
  );
  const picked = useQueries({
    queries: keys.map(/** Build the full-row query for one picked card. */ (key) => {
      const pick = picks.find(/** Match the card with this row key. */ (candidate) =>
        cardRowKey(candidate) === key) ?? {
        harness: key,
      };
      const credentials = rowCredentials(picks, key);
      const queryKey = queryKeys.agentModels(
        devUserId, pick.harness, pick.harnessVersion, pluginPicks, credentials);
      return {
        queryKey,
        queryFn: /** Read this card's row at its release. */ ({ signal }: { signal: AbortSignal }) =>
          readCardRow(queryClient, devUserId, pick, credentials, signal, pluginPicks),
        staleTime: 0,
        // A row the pick has just read stays cached on mount; an invalidated
        // row refetches once so returning after refresh never stays stalled.
        refetchOnMount: /** Refetch on mount only after an invalidation. */ (query: { state: { isInvalidated: boolean } }) =>
          query.state.isInvalidated,
      };
    }),
    combine,
  });
  const waits = [...picked.rows.values()].flatMap(/** Keep the start time of each wait not yet stalled. */ (row) =>
    row.listingWait && !row.listingWait.stalled ? [row.listingWait.since] : []);
  // A card waiting on a listing re-reads when the sign-in's listing is stored.
  useLiveSubjects([waits.length > 0 && liveSubject.listings(devUserId)], ["agents", devUserId, "models"]);
  const firstDeadline = waits.length > 0 ? Math.min(...waits) + LISTING_DEADLINE_MS : null;
  useEffect(/** Arm a one-shot timer for the first listing deadline. */ () => {
    if (firstDeadline === null) return;
    // The deadline is the browser's own clock: it marks waits stalled, reading nothing.
    const timer = setTimeout(/** Mark each picked row whose wait is overdue as stalled. */ () => {
      for (const key of keys) {
        const pick = picks.find(/** Match the card with this row key. */ (candidate) =>
          cardRowKey(candidate) === key) ?? { harness: key };
        const rowKey = queryKeys.agentModels(
          devUserId, pick.harness, pick.harnessVersion, pluginPicks, rowCredentials(picks, key));
        const stalled = stalledIfOverdue(queryClient.getQueryData(rowKey), Date.now());
        if (stalled) queryClient.setQueryData(rowKey, stalled);
      }
    }, Math.max(0, firstDeadline - Date.now()));
    return /** Cancel the pending deadline. */ () => clearTimeout(timer);
  }, [firstDeadline, keys, picks, devUserId, queryClient, pluginPicks]);
  const loadAgentModels = useCallback(
    // Always a fresh read (staleTime 0); an in-flight one is shared. The selector adds
    // or moves a target from the row this resolves with, read naming its sign-in.
    /** Fetch one harness's row for the selector, naming its sign-in. */
    (name: string, credentialId = "", version?: string) => {
      return queryClient.fetchQuery({
        queryKey: queryKeys.agentModels(devUserId, name, version, pluginPicks, credentialId),
        queryFn: /** Read the named harness's row at that version. */ ({ signal }) =>
          readCardRow(
            queryClient, devUserId, { harness: name, harnessVersion: version }, credentialId,
            signal, pluginPicks),
        staleTime: 0,
      });
    },
    [devUserId, queryClient, pluginPicks],
  );
  return {
    verdicts: list.data?.verdicts ?? NO_VERDICTS,
    unreadable: list.data?.unreadable ?? NO_UNREADABLE,
    rows: picked.rows,
    rowErrors: picked.rowErrors,
    error: list.error,
    isError: list.isError,
    isFetching: list.isFetching,
    isPending: list.isPending,
    refetch: list.refetch,
    loadAgentModels,
  };
}
