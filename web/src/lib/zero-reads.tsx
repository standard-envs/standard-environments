"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { QueryResultType, Row, Zero } from "@rocicorp/zero";

import { schema, type Schema } from "../../../services/zero/src/schema";
import type { ZeroRunActiveArgs, ZeroRunListArgs, ZeroRunRow } from "./zero-run-types";
import { retainZeroHistory, ZERO_PENDING, ZERO_QUERY_TTL, ZeroNoClientContext, ZeroReadStartingContext, useZeroConnection, useZeroConnectionWait, useZeroNoClientReason, useZeroPendingDeadline, useZeroSlow, useZeroWait, useRestHold, watchConnection } from "./zero-connection";
import { markFirstRows, markToken, useReportFallback, type FallbackReason } from "./page-reads";
import { queries, REPO_IMPORTS_WINDOW } from "../../../services/zero/src/queries";
import { decodeSourcesView, type SourcesView } from "@/data/plugin-sources-client";
import type { BoardSource } from "@/data/analyze-board";
import { isStoredWhole, laterDigest, teamLaterDigest, type BoardPart } from "@/data/board-parts";
import type { ZeroOwnPick, ZeroPluginCard, ZeroPluginServiceCredential, ZeroRolePick, ZeroSharedPick } from "@/data/plugin-cards-zero";
import type { ZeroHarnessCatalogRow } from "@/data/agent-catalog-client";
import type { CampaignTask } from "@/data/campaigns-client";
import type { RepoSnapshot } from "@/data/repo-sources-client";
import type { DatasetPipelineDefinition, DatasetPipelineRun, DatasetPipelinePage, PipelinePageRequest } from "@/data/dataset-pipeline-client";
import type { RunReadiness } from "@/data/dataset-client";
import type { TaskFacetGroup } from "@/data/task-facets-zero";
import type { Role } from "@/contracts";
import { useIdentity } from "@/lib/identity";
import { MAX_TIMEOUT_MS } from "@/lib/timers";
import { announceAccountChange, mintedScope, renewIn, SYNC_TOKEN_PATH, takeEarlyMint, TOKEN_DEADLINE_MS, tokenSubject, viewerScope, type EarlyHandoff } from "./early-mint";
import {
  openCountedKeysetPage,
  openCustomMemberForkFacts,
  openCustomMemberList,
  openCustomMemberPage,
  pickCustomMemberForkFactRow,
  pickCustomMemberList,
  pickCustomMemberPage,
  type ZeroCustomMember,
  type ZeroCustomMemberForkFactRow,
  type ZeroCustomMemberList,
  type ZeroCustomMemberPage,
  type ZeroCustomMemberQuery,
} from "./zero-custom-members";
import {
  openDatasetFacetCountsSnapshot,
  openDatasetFacetsSnapshot,
  openDatasetSearchWords,
  pickDatasetFacetCountsSnapshot,
  pickDatasetFacetsSnapshot,
  pickDatasetPublication,
  pickSearchWordMatches,
  type ZeroBenchmarkFacetCount,
  type ZeroBenchmarkFacetPair,
  type ZeroDatasetFacetCountsSnapshot,
  type ZeroDatasetFacetsSnapshot,
  type ZeroDatasetPublication,
  type ZeroFileView as FileView,
} from "./zero-dataset-facets";

export type {
  ZeroBenchmarkFacetCount,
  ZeroBenchmarkFacetPair,
  ZeroCustomMember,
  ZeroCustomMemberForkFactRow,
  ZeroCustomMemberList,
  ZeroCustomMemberPage,
  ZeroCustomMemberQuery,
  ZeroDatasetFacetCountsSnapshot,
  ZeroDatasetFacetsSnapshot,
  ZeroDatasetPublication,
};

/** A hidden tab keeps its replica, so showing it costs nothing: as long as Zero's timer can wait. */
export const HIDDEN_TAB_DISCONNECT_MS = MAX_TIMEOUT_MS;

/** The Zero package, loaded on its own so the first creation overlaps it with the mint. */
export const zeroPackage = { load: (): Promise<typeof import("@rocicorp/zero")> => import("@rocicorp/zero") };
/** A usable mint answer: its token, when its request started, its list generation and key prefix. */
type Minted = { token: string; startedAt: number; listGeneration?: number; keyPrefix?: string };
/** An overlay read beside REST: a pending replica changes nothing REST already shows. */
const settled = <T,>(read: T | typeof ZERO_PENDING): T | undefined => (read === ZERO_PENDING ? undefined : read);
/** The reason a revoked client sends a read to REST: only a read that names a resource has one to report. */
const revokedReason = (resource: string | undefined): FallbackReason | undefined => (resource ? "revoked" : undefined);
const ZeroReadContext = createContext<Zero<Schema> | undefined>(undefined);
const ZeroReadRevocationContext = createContext<number | undefined>(undefined);
const ZeroReadInvalidationContext = createContext<(client: Zero<Schema>) => void>(() => {});
/** The deployment's API-key prefix, answerable only through the token mint the replica already made. */
const ZeroReadKeyPrefixContext = createContext<string | undefined>(undefined);
const ZeroListChangedContext = createContext<number | undefined>(undefined);

/** Mount an optional, memory-only metadata replica bound to the current verified identity. */
export function ZeroReadProvider({ children }: { children: ReactNode }) {
  const { identity, isDevelopment } = useIdentity();
  const userId = identity.userId;
  // The viewer a mint must name: the server's scope fields, compared with the verified page's.
  const scope = viewerScope(identity);
  // No query here reads it. A build whose queries sync invitations matches them by it, and they store it in lower case.
  // Review findings left as is. It cannot arrive late and restart the client: the server sends it with `userId`. Dropping the match
  // because `users.email` may differ would list other people's invitations, in a build whose queries sync them.
  const email = identity.email?.toLowerCase();
  const cacheURL = process.env.NEXT_PUBLIC_GE_ZERO_URL;
  const [connection, setConnection] = useState<{ generation: number; userId?: string; zero?: Zero<Schema>; revokedAt?: number; failed?: boolean; cause?: FallbackReason; keyPrefix?: string }>({ generation: 0 });
  const generation = connection.generation;
  const revokedAt = connection.userId === userId ? connection.revokedAt : undefined;
  // The generation this viewer's permission list last moved to past a token this tab held; a REST read that checks access asks again at each one.
  const [listChanged, setListChanged] = useState<{ userId: string; generation: number }>();
  // The list generation the last token named, kept across restarts of the effect below: a refused replica's next token can be the first to name a newer list.
  // Review finding (`undefined` is no initializer for this ref type) shown invalid: React 19's types carry the overload
  // `useRef<T>(initialValue: T | undefined): RefObject<T | undefined>`, and `tsc --noEmit` passes on this line.
  const lastMinted = useRef<{ userId: string; generation: number }>(undefined);
  /** Reject only the currently mounted client, then reauthorize a newly constructed replica. */
  const invalidate = useCallback((client: Zero<Schema>) => {
    const now = Date.now();
    setConnection((current) => current.zero === client
      ? { generation: current.generation + 1, userId: current.userId, revokedAt: now } : current);
  }, []);
  useEffect(() => {
    if (!cacheURL || !userId) return;
    let active = true;
    let zero: Zero<Schema> | undefined;
    let refresh: ReturnType<typeof setTimeout> | undefined;
    // A skew bumps this, so a connect() still awaiting its token stops instead of racing the retry.
    let attempt = 0;
    // Skews so far: each retry waits twice the last (failure-only backoff), so a tab older than the
    // server stops minting a token every 30 s, and one newer than it still connects once the server catches up.
    let skews = 0;
    // The list generation the token in use was minted under; undefined when the API named none, which starts no watch.
    let minted: number | undefined;
    let unwatch: (() => void) | undefined;
    const controller = new AbortController();
    /** A schema or protocol skew drops the replica for REST and retries later; it never reloads the page. */
    const skewed = (client: Zero<Schema>) => {
      if (!active || zero !== client) return;
      zero = undefined;
      unwatch?.();
      attempt += 1;
      if (refresh) clearTimeout(refresh);
      // Functional, so an invalidate queued in the same batch keeps its newer revocation.
      setConnection((current) => current.zero === client ? { ...current, zero: undefined, failed: true, cause: "skew" } : current);
      void client.close();
      skews += 1;
      refresh = setTimeout(() => void connect(), Math.min(30_000 * 2 ** (skews - 1), MAX_TIMEOUT_MS));
    };
    /** A mint answer this viewer may use; outside development, one naming another account blocks the page through the session. */
    const accept = (payload: unknown, startedAt: number, jsonAt?: number): Minted => {
      if (!payload || typeof payload !== "object" || !("token" in payload) || typeof payload.token !== "string") throw new Error("Invalid metadata sync credential.");
      const minted = mintedScope(payload);
      if (minted === "malformed") throw new Error("Invalid metadata sync credential.");
      // In development X-Dev-User carries only the id, so the API's fixture can differ from the page's switched role or review toggle.
      if (!isDevelopment) {
        // An API older than STA-463 names no scope fields, so its answer is held to its token's subject instead.
        const subject = minted === "legacy" ? tokenSubject(payload.token) : undefined;
        if (minted === "legacy" && subject === undefined) throw new Error("Invalid metadata sync credential.");
        if (minted === "legacy" ? subject !== userId : minted !== scope) { announceAccountChange(scope); throw new Error("Metadata sync credential names another account."); }
      }
      markToken(jsonAt);
      return { token: payload.token, startedAt, listGeneration: "permissions_generation" in payload && typeof payload.permissions_generation === "number" ? payload.permissions_generation : undefined,
        keyPrefix: "api_key_prefix" in payload && typeof payload.api_key_prefix === "string" ? payload.api_key_prefix : undefined };
    };
    /** A sync credential from the server-owned bridge, the list generation it was minted under and the deployment's key prefix; a mint still pending at the deadline fails like a refused one. */
    const mint = async (): Promise<Minted> => {
      const deadline = new AbortController();
      const abandon = () => deadline.abort();
      const timer = setTimeout(abandon, TOKEN_DEADLINE_MS);
      controller.signal.addEventListener("abort", abandon);
      const startedAt = performance.now();
      try {
        const response = await fetch(SYNC_TOKEN_PATH, { method: "POST", cache: "no-store", signal: deadline.signal });
        if (!response.ok) throw new Error("Metadata sync unavailable.");
        return accept(await response.json(), startedAt);
      } finally {
        clearTimeout(timer);
        controller.signal.removeEventListener("abort", abandon);
      }
    };
    /** The document's own mint, used when it names this viewer and is still fresh; an older API's answer or a stale one gets one ordinary mint instead. */
    const adopt = async (handoff: EarlyHandoff): Promise<Minted> => {
      const abandon = () => handoff.abort();
      // Leaving for the back/forward cache drops this attempt; a restored page starts an ordinary one.
      const hide = () => {
        attempt += 1;
        handoff.abort();
        window.addEventListener("pageshow", (event) => { if (event.persisted && active) void connect(); }, { once: true });
      };
      controller.signal.addEventListener("abort", abandon);
      window.addEventListener("pagehide", hide, { once: true });
      try {
        const answer = await handoff.settled;
        if (!answer.ok) throw new Error("Metadata sync unavailable.");
        const payload = answer.payload && typeof answer.payload === "object" ? answer.payload : undefined;
        if (payload && (mintedScope(payload) === "legacy" || renewIn(handoff.startedAt) <= 0)) return await mint();
        return accept(answer.payload, handoff.startedAt, answer.jsonAt);
      } finally {
        controller.signal.removeEventListener("abort", abandon);
        window.removeEventListener("pagehide", hide);
      }
    };
    /** Watch the viewer's own row: a list generation past the token's takes over any mint in flight with a fresh one, and the new token makes Zero re-run every query. */
    const watch = (client: Zero<Schema>) => {
      const view = client.materialize(queries.viewer.generation({}), { ttl: ZERO_QUERY_TTL });
      // Review finding (a failed mint here sends a tab whose old token is still good to REST for 30 s), shown invalid: that is the one rule for a
      // failed mint, the refresh's too, and after a list change REST is the read that checks access now; once the 5 s timers go, a kept client would hold the old answer.
      // Review finding (a mint naming a generation below the row's would mint again on every delivery), shown invalid: the mint reads the primary
      // after the replica showed the row, so it names that generation or a later one, and an id with no account row has no row to watch.
      const unsubscribe = view.addListener(/** Mint again when the row shows a list newer than the token's. */ (row) => {
        if (!active || zero !== client || minted === undefined || !row || row.permissionsGeneration <= minted) return;
        setListChanged({ userId, generation: row.permissionsGeneration });
        attempt += 1;
        if (refresh) clearTimeout(refresh);
        void connect();
      });
      /** Stop the watch and drop its view. */
      unwatch = () => { unwatch = undefined; unsubscribe(); view.destroy(); };
    };
    /** Refresh a dedicated sync credential through the server-owned authenticated bridge, the first time from the document's own mint when it has one. */
    const connect = async (early?: EarlyHandoff) => {
      const mine = attempt;
      /** False once this effect ends or a skew has started a newer attempt. */
      const current = () => active && mine === attempt;
      // The step a failure belongs to: the token mint, or every step after it (import, connect, refresh).
      let failure: FallbackReason = "mint-failed";
      // The prefix a mint answered with, kept for the failure and creation paths below.
      let keyPrefix: string | undefined;
      // The first creation loads the package while the mint is in flight; a refresh already holds its client.
      // The catch is attached where the import is created, so a rejection before the await is not unhandled.
      const loading = zero ? undefined : zeroPackage.load().then((loaded) => ({ loaded }), (error: unknown) => ({ error }));
      try {
        const answer = early ? await adopt(early) : await mint();
        const token = answer.token;
        const listGeneration = answer.listGeneration;
        keyPrefix = answer.keyPrefix;
        failure = "connect-failed";
        if (!current()) return;
        // A refresh or a restart can be the first to name a newer list; the row then arrives at the token's generation and the watch says nothing.
        // Review finding (seed this from a mount's first token, so files cached under an older list are not reused) stands: with no earlier token
        // there is nothing to compare, the cache holds a files read for 30 s as it holds the report's summary, and a seed would send the files
        // read a second time on every load whose token lands after it.
        const held = lastMinted.current?.userId === userId ? lastMinted.current.generation : undefined;
        if (held !== undefined && listGeneration !== undefined && listGeneration > held) setListChanged({ userId, generation: listGeneration });
        if (listGeneration !== undefined) lastMinted.current = { userId, generation: listGeneration };
        minted = listGeneration;
        // The prefix outlives one refresh: a connected client's next mint keeps it shown.
        if (keyPrefix !== undefined) setConnection((current) => current.userId === userId ? { ...current, keyPrefix } : current);
        if (zero) await zero.connection.connect({ auth: token });
        else {
          const loaded = await loading;
          if (loaded && "error" in loaded) throw loaded.error;
          const { Zero } = loaded!.loaded;
          if (!current()) return;
          const created: Zero<Schema> = new Zero<Schema>({ schema, userID: userId, context: { userId, email }, auth: token, cacheURL, kvStore: "mem",
            hiddenTabDisconnectDelay: HIDDEN_TAB_DISCONNECT_MS, onUpdateNeeded: () => skewed(created) });
          zero = created;
          setConnection({ generation, userId, zero, revokedAt, keyPrefix });
        }
        if (!current()) return;
        if (zero && minted !== undefined && !unwatch) watch(zero);
        // A client that ran the whole interval unskewed is healthy, so the next skew starts again at 30 s.
        refresh = setTimeout(() => { skews = 0; void connect(); }, Math.max(0, renewIn(answer.startedAt)));
      } catch {
        if (!current()) return;
        setConnection({ generation, userId, revokedAt, failed: true, cause: failure, keyPrefix });
        unwatch?.();
        if (zero) await zero.close();
        zero = undefined;
        refresh = setTimeout(() => void connect(), 30_000);
      }
    };
    /** Start one microtask later, so a Strict Mode replay retires first; a hosted viewer's first start takes the document's mint. */
    const start = () => queueMicrotask(() => {
      if (!active) return;
      const early = isDevelopment ? undefined : takeEarlyMint(scope);
      // Another account was announced before this mounted: the session blocks the page, so nothing starts.
      if (early !== "changed") void connect(early);
    });
    const prerendering = (document as Document & { prerendering?: boolean }).prerendering;
    if (revokedAt !== undefined) refresh = setTimeout(() => void connect(), 30_000);
    else if (prerendering) document.addEventListener("prerenderingchange", start, { once: true });
    else start();
    return () => {
      active = false;
      document.removeEventListener("prerenderingchange", start);
      controller.abort();
      if (refresh) clearTimeout(refresh);
      unwatch?.();
      if (zero) void zero.close();
    };
  }, [cacheURL, userId, email, generation, revokedAt, scope, isDevelopment]);
  // A failure no mounted read saw still keeps the next read on REST, as one a read saw does (STA-890).
  useEffect(() => (connection.zero ? watchConnection(connection.zero) : undefined), [connection.zero]);
  const mine = connection.userId === userId;
  const starting = !!cacheURL && !!userId && revokedAt === undefined && !(mine && (connection.zero || connection.failed));
  // Why there is no client, beside `starting`: the build has no URL, the client was revoked, or its last start or refresh failed.
  const noClient: FallbackReason | undefined = !cacheURL ? "no-url" : userId && revokedAt !== undefined ? "revoked" : mine && connection.failed ? connection.cause : undefined;
  return <ZeroReadInvalidationContext.Provider value={invalidate}><ZeroReadRevocationContext.Provider value={revokedAt}>
    <ZeroReadStartingContext.Provider value={starting}><ZeroNoClientContext.Provider value={noClient}>
      <ZeroReadKeyPrefixContext.Provider value={mine ? connection.keyPrefix : undefined}>
        <ZeroListChangedContext.Provider value={listChanged?.userId === userId ? listChanged.generation : undefined}>
          <ZeroReadContext.Provider value={mine ? connection.zero : undefined}>{children}</ZeroReadContext.Provider>
        </ZeroListChangedContext.Provider>
      </ZeroReadKeyPrefixContext.Provider>
    </ZeroNoClientContext.Provider></ZeroReadStartingContext.Provider>
  </ZeroReadRevocationContext.Provider></ZeroReadInvalidationContext.Provider>;
}

/** The deployment's API-key prefix, learned from the replica's own token mint; absent while no client answers. */
export function useZeroKeyPrefix(): string | undefined {
  return useContext(ZeroReadKeyPrefixContext);
}

/** Timestamp of the latest provider-level Zero read revocation for the current viewer, if any. */
export function useZeroReadRevokedAt(): number | undefined {
  return useContext(ZeroReadRevocationContext);
}

/** The generation the viewer's stored permission list last moved to while this tab was open, or undefined: a rule read over REST
 *  has no row that leaves the replica, so the read that checks access is asked again at each generation. */
export function useZeroListChange(): number | undefined {
  return useContext(ZeroListChangedContext);
}

export type DisplayView = { addListener(listener: (row: unknown, resultType?: string) => void): () => void; destroy(): void };

// Review (viewer-key follow-up), shown invalid: the key is only compared with itself, and a read with no id is disabled before it keys a snapshot,
// so neither its name nor the old `null` against `""` changes what a read does; renaming it would touch every caller for no difference.
/** The key for one read: the viewer and the read id, so a viewer switch waits afresh while a viewer's first client does not; a display read's snapshot goes by it too. */
function useDeadlineKey(id: string | undefined): string {
  return JSON.stringify([useIdentity().identity.userId, id ?? ""]);
}

// Review (pre-push: an `emptyIsPending` read keeps REST through its empty answer) stands as decided: that answer is the grant still on
// its way, and before this hold the read took REST at the deadline; its rows or a revocation marker end the hold.
/** *settled*, with REST's answer in place of a wait that `useRestHold` holds, for list and display reads. */
function useRestUntilZero<Answer>(key: string, { answer, reason }: { answer: Answer; reason?: FallbackReason }): { answer: Answer | undefined; reason?: FallbackReason } {
  const { held, record } = useRestHold(key, answer === ZERO_PENDING);
  // Review (the deadline's REST answer is not recorded here) does not hold: `useZeroSlow` keeps that answer while the read waits under its key,
  // reconnects included, and a wait ends only by an answer that records its own reason or would end the hold (deadline table row 23).
  record(answer === undefined && reason !== "no-row" ? reason : undefined);
  return held ? { answer: undefined, reason: held } : { answer, reason };
}

/** A display read that REST answers once its replica has been silent past the deadline. */
export function useZeroDisplay(resourceKey: string | undefined, materialize: (zero: Zero<Schema>) => DisplayView, enabled: boolean, read?: string, fallbackOnDisconnect = false, scopeToListener = false, seenScope?: string) {
  const key = useDeadlineKey(resourceKey);
  return useZeroPendingDeadline(useZeroDisplayAnswer(key, resourceKey, materialize, enabled, read, fallbackOnDisconnect, scopeToListener, seenScope), key, false, read);
}

/** Bind display snapshots and revocation markers to one viewer-and-resource key and replica lifecycle. */
function useZeroDisplayAnswer(key: string, resourceKey: string | undefined, materialize: (zero: Zero<Schema>) => DisplayView, enabled: boolean, read?: string, fallbackOnDisconnect = false, scopeToListener = false, seenScope?: string) {
  const zero = useContext(ZeroReadContext);
  const providerRevokedAt = useContext(ZeroReadRevocationContext);
  const { wait, connected, epoch, hidden } = useZeroConnectionWait(zero);
  const noClient = useZeroNoClientReason();
  // An event-backed fallback subscribes per connection, as a list's does, so no earlier connection's row reads as current.
  const resync = fallbackOnDisconnect ? epoch : 0;
  const open = !fallbackOnDisconnect || connected;
  const seenKey = JSON.stringify(["display", seenScope ?? read ?? "", key]);
  const [snapshot, setSnapshot] = useState<{ zero: Zero<Schema>; key: string; row: unknown; epoch: number; scopeToListener: boolean; complete?: boolean; revokedAt?: number; providerRevokedAt?: number }>();
  const current = snapshot !== undefined && snapshot.zero === zero && snapshot.key === key && snapshot.scopeToListener === scopeToListener;
  const keyChanged = snapshot !== undefined && (snapshot.key !== key || snapshot.scopeToListener !== scopeToListener);
  const retireListener = snapshot !== undefined && (scopeToListener || snapshot.scopeToListener)
    && (!enabled || !current || snapshot.providerRevokedAt !== providerRevokedAt);
  // Retire an unrevoked snapshot when its key or listener scope changes; a listener-scoped read also
  // retires on disable, client swap or provider grant change, keeping withdrawals.
  if (snapshot && snapshot.revokedAt === undefined && (keyChanged || retireListener)) setSnapshot(undefined);
  useEffect(() => {
    if (!zero || !enabled || !resourceKey || !open) return;
    const view = materialize(zero);
    let active = true;
    const history = retainZeroHistory(zero, seenKey);
    let hadRow = history.entry.seen;
    let revokedAt: number | undefined;
    const unsubscribe = view.addListener((row, resultType) => {
      if (!active) return;
      const complete = resultType === "complete";
      // Review findings (a cached row sets `hadRow`; the rule reaches reads that are not disconnect-aware), shown invalid: a cached row a complete
      // empty answer then removes masks REST, as a list's `seen` does, and on every display read only a complete row ends a withdrawal (STA-890).
      // Only a complete row ends a withdrawal: a cached one may be the row the withdrawal took away.
      if (row) {
        hadRow = true;
        if (complete) revokedAt = undefined;
        if (complete || !fallbackOnDisconnect) { history.entry.seen = true; markFirstRows(); }
      } else if (hadRow && complete && revokedAt === undefined) revokedAt = nextListenerRevocation();
      setSnapshot((previous) => {
        // A re-sync's partial answer keeps the row already shown, as list reads keep theirs.
        if (!row && !complete && previous?.zero === zero && previous.key === key && previous.row) return previous;
        // Review finding (a view made after a reconnect reports `complete` from the last session's cache), shown invalid: Zero 1.12 clears its
        // got-query trust on disconnect and restores it after the new socket's first poke (`zero.js`), so until then a new view gets `cached`.
        // An event-backed fallback takes only complete answers, so a row cached before a disconnect or by another client never shows (STA-890).
        if (!complete && fallbackOnDisconnect) return previous;
        return { zero, key, row, epoch: resync, scopeToListener, complete, providerRevokedAt, revokedAt: row && complete ? undefined : revokedAt ?? (previous?.key === key ? previous.revokedAt : undefined) };
      });
    });
    return /** Detach this display and release its share of the history. */ () => {
      active = false; unsubscribe(); view.destroy(); history.release();
    };
  }, [zero, enabled, resourceKey, materialize, key, seenKey, providerRevokedAt, open, resync, scopeToListener, fallbackOnDisconnect]);
  /** The answer, and why REST is to give it when it is. */
  const settle = (): { answer: unknown; reason?: FallbackReason } => {
    if (enabled && providerRevokedAt !== undefined && (!zero || !current || !snapshot.row || snapshot.providerRevokedAt !== providerRevokedAt)) return { answer: { zeroReadRevokedAt: providerRevokedAt }, reason: revokedReason(resourceKey) };
    if (enabled && snapshot?.key === key && snapshot.revokedAt !== undefined) return { answer: { zeroReadRevokedAt: snapshot.revokedAt }, reason: "withdrawn" };
    if (!enabled || !resourceKey) return { answer: undefined };
    if (!zero) return wait ? { answer: ZERO_PENDING } : { answer: undefined, reason: hidden ? "hidden" : noClient };
    // An event-backed fallback answers from REST, not a row it showed, while disconnected and until this client's connection answers in full.
    if (fallbackOnDisconnect && snapshot?.key === key && snapshot.row && (snapshot.zero !== zero || !connected || snapshot.epoch !== resync)) return { answer: undefined, reason: "not-answering" };
    // A row shown stays through a reconnect; with none yet, a replica that will answer is awaited.
    if (current && (snapshot.row || snapshot.complete)) return { answer: snapshot.row, reason: snapshot.row ? undefined : "no-row" };
    return wait ? { answer: ZERO_PENDING } : { answer: undefined, reason: hidden ? "hidden" : "not-answering" };
  };
  const { answer, reason } = useRestUntilZero(key, settle());
  useReportFallback(read, reason);
  return answer;
}

/** Keep a narrow metadata subscription live while allowing an absent replica to use REST. */
export function useZeroTrialDisplay(trialId: string | undefined, artifactPath: string, enabled: boolean) {
  const materialize = useCallback((zero: Zero<Schema>) => zero.materialize(queries.trials.display({ trialId: trialId as string, artifactPath }), { ttl: ZERO_QUERY_TTL }), [trialId, artifactPath]);
  return useZeroDisplay(trialId ? JSON.stringify([trialId, artifactPath]) : undefined, materialize, enabled, "trials.display");
}

/** One replicated custom benchmark header row with viewer-scoped related metadata. */
export type ZeroCustomBenchmark = {
  readonly benchmarkId: string;
  readonly ownerId: string;
  readonly name: string;
  readonly description: string;
  readonly visibility: import("../../../services/zero/src/benchmark-flags").BenchmarkVisibility;
  readonly publishedAt: number | null | undefined;
  readonly domainKeys: readonly string[];
  readonly capabilityKeys: readonly string[];
  readonly environmentKeys: readonly string[];
  readonly taxonomyVersion: string;
  readonly tags: readonly string[];
  readonly approvedTaskCount: number;
  readonly hasPrompts: boolean;
  readonly deletionStartedAt: number | null | undefined;
  readonly archivedAt: number | null | undefined;
  readonly updatedAt: number;
  readonly createdAt: number;
  readonly viewerShare: Iterable<{ readonly userId: string; readonly canEdit: boolean }>;
  /** The viewer's own organization keys that open the row. */
  readonly keys?: Iterable<{ readonly key: string }>;
  readonly unapprovedCounts?: Iterable<{ readonly key: string; readonly taskCount: number }>;
  readonly publicListing?: { readonly listedAt: number; readonly refreshedAt: number | null | undefined } | null;
  readonly behindForks?: { readonly ownerId: string; readonly hasUpdates: boolean } | null;
};

export const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Check whether a Zero display answer is a revocation marker rather than a row. */
export function isZeroRevoked(value: unknown): value is { zeroReadRevokedAt: number } {
  return typeof value === "object" && value !== null && "zeroReadRevokedAt" in value;
}

/** Open the live current canonical publication list in the replica. */
const openDatasetPublications = (zero: Zero<Schema>) =>
  zero.materialize(queries.datasets.list({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** Read current Library publications from Zero; an empty list is a completed answer. */
export function useZeroDatasets(
  enabled: boolean,
): ZeroDatasetPublication[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows<ZeroDatasetPublication>("datasets-list", openDatasetPublications, pickDatasetPublication, enabled,
    { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "datasets.list" });
}

/** Read stored Library facet summary inputs from Zero; returns `ZERO_PENDING`, snapshot, revocation, or `undefined` for REST. */
export function useZeroDatasetFacets(
  enabled: boolean,
): ZeroDatasetFacetsSnapshot | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  const result = useZeroRows<ZeroDatasetFacetsSnapshot>(
    "datasets-facets",
    openDatasetFacetsSnapshot,
    pickDatasetFacetsSnapshot,
    enabled,
    { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "datasets.facetSummaries" },
  );
  return Array.isArray(result) ? result[0] : result;
}

/** Read narrowed single-select taxonomy counts from Zero for one active `(domainKey, capabilityKey)` filter. */
export function useZeroDatasetFacetCounts(
  domainKey: string | null,
  capabilityKey: string | null,
  enabled: boolean,
): ZeroDatasetFacetCountsSnapshot | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  const hasFilter = domainKey !== null || capabilityKey !== null;
  const filterId = hasFilter ? JSON.stringify([domainKey, capabilityKey]) : undefined;
  const result = useZeroRows<ZeroDatasetFacetCountsSnapshot>(
    filterId,
    openDatasetFacetCountsSnapshot,
    pickDatasetFacetCountsSnapshot,
    enabled && hasFilter,
    { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "datasets.facetCounts" },
  );
  return Array.isArray(result) ? result[0] : result;
}

/** Most words one search asks Zero for; more read REST: 21 took 1,504 ms on Zero, 684 on REST (synthetic, 2026-12-13).
 * Raise or remove it only with a Zero route measured no slower than REST on the same searches (STA-889, 2026-12-16). */
export const ZERO_SEARCH_WORDS = 20;

/** Read, per search word, the current publications whose stored word set holds it; pending until every
 * word answers, and off (undefined) past `ZERO_SEARCH_WORDS` words so the caller reads REST. */
export function useZeroDatasetSearchWords(
  words: readonly string[],
  enabled: boolean,
): ReadonlyMap<string, ReadonlySet<string>> | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  const id = words.length > 0 && words.length <= ZERO_SEARCH_WORDS ? JSON.stringify(words) : undefined;
  const result = useZeroRows<ReadonlyMap<string, ReadonlySet<string>>>(
    id,
    openDatasetSearchWords,
    pickSearchWordMatches,
    enabled && id !== undefined,
    { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "datasets.searchWord" },
  );
  return Array.isArray(result) ? result[0] : result;
}

/** Read one canonical publication header from Zero by UUID; non-UUIDs stay on REST. */
export function useZeroDataset(
  datasetId: string | undefined,
  enabled: boolean,
): ZeroDatasetPublication | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  const valid = datasetId && UUID_PATTERN.test(datasetId) ? datasetId.toLowerCase() : undefined;
  const materialize = useCallback(
    /** Open one canonical publication header query in Zero. */
    (zero: Zero<Schema>) => zero.materialize(queries.datasets.get({ datasetId: valid as string }), { ttl: ZERO_QUERY_TTL }) as DisplayView,
    [valid],
  );
  return useZeroDisplay(valid, materialize, enabled && valid !== undefined, "datasets.get") as
    | ZeroDatasetPublication
    | { zeroReadRevokedAt: number }
    | typeof ZERO_PENDING
    | undefined;
}

/** The published header with its complete and incomplete rows in server order. */
export type ZeroDatasetRounds = NonNullable<QueryResultType<typeof queries.datasets.rounds>>;

/** Present the singleton to the complete-list reader as one header or an empty answer. */
function openDatasetRounds(zero: Zero<Schema>, datasetId: string): FileView {
  const view = zero.materialize(queries.datasets.rounds({ datasetId }), { ttl: ZERO_QUERY_TTL });
  return {
    /** A published board with zero related rows still has a header. */
    addListener: (listener) => view.addListener((row, type) => listener(row ? [row] : [], type)),
    /** Close the header and its relations together. */
    destroy: () => view.destroy(),
  };
}

/** Keep the published rows in the order Zero supplies. */
const pickDatasetRounds = (header: ZeroDatasetRounds) => header;

/** Read the published Standard board for this viewer and dataset. */
export function useZeroDatasetRounds(datasetId: string | undefined, enabled: boolean) {
  const valid = datasetId && UUID_PATTERN.test(datasetId) ? datasetId.toLowerCase() : undefined;
  const rows = useZeroRows(valid, openDatasetRounds, pickDatasetRounds, enabled, {
    scopeToListener: true, fallbackOnDisconnect: true, read: "datasets.rounds",
  });
  return Array.isArray(rows) ? rows[0] : rows;
}

/** Request only the selected ordinals. The round id distinguishes local windows of the same tasks. */
function openDatasetRoundMembers(zero: Zero<Schema>, key: string): FileView {
  const { datasetId, ordinals } = JSON.parse(key) as { datasetId: string; ordinals: number[] };
  return zero.materialize(queries.canonicalBenchmarks.membersByOrdinals({ datasetId, ordinals }), { ttl: ZERO_QUERY_TTL }) as FileView;
}

/** Copy the fields the missing-task page displays. */
const pickRoundMember = ({ ordinal, taskId, org, name, version }: Pick<ZeroCanonicalMember, "ordinal" | "taskId" | "org" | "name" | "version">) =>
  ({ ordinal, taskId, org, name, version });

/** Resolve the selected incomplete round's visible gap without retaining the previous window. */
export function useZeroDatasetRoundMembers(datasetId: string | undefined, rowId: string | undefined, ordinals: readonly number[], enabled: boolean) {
  const valid = datasetId && UUID_PATTERN.test(datasetId) ? datasetId.toLowerCase() : undefined;
  const key = valid && rowId && ordinals.length ? JSON.stringify({ datasetId: valid, rowId, ordinals }) : undefined;
  const rows = useZeroRows(key, openDatasetRoundMembers, pickRoundMember, enabled, {
    scopeToListener: true, fallbackOnDisconnect: true, read: "canonicalBenchmarks.membersByOrdinals",
  });
  return enabled && valid && rowId && !ordinals.length ? [] : rows;
}

/** Subscribe to one of the viewer's Run scores grants, whole. */
function useZeroRunScores(name: "rounds" | "authorizedRounds", benchmarkId: string) {
  const valid = UUID_PATTERN.test(benchmarkId) ? benchmarkId.toLowerCase() : "";
  const materialize = useCallback(
    /** Keep the singleton for a quick return to the tab. */
    (zero: Zero<Schema>): DisplayView => zero.materialize(queries.customBenchmarks[name]({ benchmarkId: valid }), { ttl: ZERO_QUERY_TTL }),
    [name, valid],
  );
  return useZeroDisplay(valid, materialize, !!valid, `customBenchmarks.${name}`, true, true);
}

/** The signed-in Run scores answer of a published benchmark. */
export function useZeroCustomBenchmarkRounds(benchmarkId: string) {
  return useZeroRunScores("rounds", benchmarkId) as ZeroPublicAnswer<NonNullable<QueryResultType<typeof queries.customBenchmarks.rounds>>>;
}

/** The viewer's highest audience answer, which a benchmark has only without a signed-in one (ADR-0126). */
export function useZeroAuthorizedBenchmarkRounds(benchmarkId: string) {
  return useZeroRunScores("authorizedRounds", benchmarkId) as ZeroPublicAnswer<NonNullable<QueryResultType<typeof queries.customBenchmarks.authorizedRounds>>>;
}

/** Read a custom benchmark header from the Zero replica; returns `ZERO_PENDING`, row, revocation, or `undefined` for REST. */
export function useZeroCustomBenchmark(
  benchmarkId: string | undefined,
  enabled: boolean,
  consumer: "header" | "behind-forks" = "header",
): ZeroCustomBenchmark | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  const valid = benchmarkId && UUID_PATTERN.test(benchmarkId) ? benchmarkId.toLowerCase() : undefined;
  const materialize = useCallback(
    /** Open the keyed custom benchmark header query in Zero. */
    (zero: Zero<Schema>): DisplayView => {
      const view = zero.materialize(queries.customBenchmarks.get({ benchmarkId: valid as string }), { ttl: ZERO_QUERY_TTL });
      if (consumer === "header") return view;
      return {
        /** Community can supply the parent before the owner's relation arrives. Wait for this view's first complete answer. */
        addListener(listener) {
          let completed = false;
          return view.addListener((row, resultType) => {
            if (resultType === "complete") completed = true;
            listener(completed || resultType === "error" ? row : undefined, resultType);
          });
        },
        /** Release the owner's header view. */
        destroy: () => view.destroy(),
      };
    },
    [valid, consumer],
  );
  return useZeroDisplay(valid, materialize, enabled && valid !== undefined, "customBenchmarks.get", false, consumer === "behind-forks") as
    | ZeroCustomBenchmark
    | { zeroReadRevokedAt: number }
    | typeof ZERO_PENDING
    | undefined;
}

/** Observe immutable task revisions while fresh workspace capabilities continue to come from REST. */
export function useZeroTaskDisplay(taskId: string | undefined, enabled: boolean) {
  const materialize = useCallback((zero: Zero<Schema>) => zero.materialize(queries.tasks.display({ taskId: taskId as string }), { ttl: ZERO_QUERY_TTL }), [taskId]);
  return settled(useZeroDisplay(taskId, materialize, enabled, undefined, false, false, "tasks.display"));
}

/** One account's own profile row and call-record switch, as the replica holds it. */
export type ZeroViewerProfile = { userId: string; firstName: string | null; lastName: string | null;
  githubUsername: string | null; linkedinUrl: string | null; websiteUrl: string | null;
  onboardingPending: boolean | null; building: string | null; heardAbout: string | null;
  profileComplete: boolean; recordGatewayCalls: boolean };
/** The viewer's own profile row; nothing names another account, so the read takes no id. */
export function useZeroViewerProfile(enabled: boolean, read?: string): ZeroViewerProfile | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  const materialize = useCallback(/** The viewer's own profile view. */ (zero: Zero<Schema>) => zero.materialize(queries.viewer.profile({}), { ttl: ZERO_QUERY_TTL }), []);
  return useZeroDisplay("viewer-profile", materialize, enabled, read, false, false, "viewer.profile") as ZeroViewerProfile | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined;
}

/** One of the viewer's own API keys: the public half, its name and dates, never its salt or hash. */
export type ZeroApiKey = { prefix: string; userId: string; label: string | null; workflowId: string | null;
  createdAt: number; lastUsedAt: number | null; expiresAt: number | null; revokedAt: number | null };
/** The viewer's own key rows, live. */
const openApiKeys = (zero: Zero<Schema>) => zero.materialize(queries.apiKeys.own({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** A key row unchanged; the page decides at each date which rows stay listed. */
const pickApiKey = (row: ZeroApiKey): ZeroApiKey => row;
/** The viewer's own API keys, newest first; an empty list is an answer, not a withdrawal. */
export function useZeroApiKeys(enabled: boolean): ZeroApiKey[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows<ZeroApiKey>("apiKeys", openApiKeys, pickApiKey, enabled, { emptyIsAnswer: true, read: "apiKeys.own" });
}

/** The token owner's durable call-record deletion status. */
export type ZeroGatewayCallDeletion = { userId: string; pending: boolean; generation: number };
/** Open only the token owner's request. */
const openGatewayCallDeletion = (zero: Zero<Schema>) => zero.materialize(queries.gatewayCallDeletions.own({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** The status row as published. */
const pickGatewayCallDeletion = (row: ZeroGatewayCallDeletion): ZeroGatewayCallDeletion => row;
/** Read the caller's request, including a complete empty answer, with REST fallback on disconnect. */
export function useZeroGatewayCallDeletion(userId: string): ZeroGatewayCallDeletion[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows(userId, openGatewayCallDeletion, pickGatewayCallDeletion, !!userId, { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "gatewayCallDeletions.own" });
}

/** A stored gateway run's usage totals and the number of calls measured for each total. */
export type ZeroApiKeyRun = Row<typeof schema.tables.gatewayKeyRuns>;
/** An owned active key anchors its run list, including an empty list. */
export type ZeroApiKeyRuns = ZeroApiKey & { readonly runs: readonly ZeroApiKeyRun[] };
/** Read an expanded key's stored run summaries from its live replica only. */
export function useZeroApiKeyRuns(prefix: string, enabled: boolean): ZeroApiKeyRuns | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  const connected = useZeroConnected();
  const materialize = useCallback((zero: Zero<Schema>) => zero.materialize(queries.apiKeys.runs({ prefix }), { ttl: ZERO_QUERY_TTL }), [prefix]);
  const answer = useZeroDisplay(prefix ? JSON.stringify(["api-key-runs", prefix]) : undefined, materialize, enabled && !!prefix, undefined, false, false, "apiKeys.runs");
  return (answer === ZERO_PENDING || connected ? answer : undefined) as ZeroApiKeyRuns | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined;
}

/** One named member of an org, with the published account name and role the page shows. */
export type ZeroOrgMember = { org: string; userId: string; role: string; user?: { displayName?: string | null } | null };
/** One fresh GitHub App grant on an installation: a GitHub-only member, or a login the viewer may link. */
export type ZeroGithubGrant = { userId: string; installationId: number; accountLogin: string; accountType: string; verifiedAt: number;
  user?: { displayName?: string | null } | null };
/** One org as the replica lists it for a viewer, with its named members and fresh GitHub grants. */
export type ZeroOrg = { name: string; displayName?: string | null; githubLogin?: string | null; githubInstallationId?: number | null;
  members?: ZeroOrgMember[]; githubGrants?: ZeroGithubGrant[] };

/** The orgs the viewer belongs to by a named row, live. */
const openNamedOrgs = (zero: Zero<Schema>) => zero.materialize(queries.organizations.named({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** An org row unchanged; the page decides which members are fresh. */
const pickOrg = (row: ZeroOrg) => row;
/** The viewer's named-member orgs; an empty list is an answer. */
export function useZeroNamedOrgs(enabled: boolean): ZeroOrg[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows<ZeroOrg>("organizations-named", openNamedOrgs, pickOrg, enabled, { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "organizations.named" });
}

/** The orgs the viewer reaches through a fresh GitHub grant, live. */
const openGithubOrgs = (zero: Zero<Schema>) => zero.materialize(queries.organizations.github({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** The viewer's GitHub-only orgs; an empty list is an answer. */
export function useZeroGithubOrgs(enabled: boolean): ZeroOrg[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows<ZeroOrg>("organizations-github", openGithubOrgs, pickOrg, enabled, { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "organizations.github" });
}

/** The viewer's fresh Organization grants, the logins an org may link. */
const openGithubOrganizations = (zero: Zero<Schema>) => zero.materialize(queries.githubOrganizations.own({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** A grant row unchanged; the hook drops the ones past their 30-day freshness. */
const pickGithubGrant = (row: ZeroGithubGrant) => row;
/** The viewer's own fresh Organization grants; an empty list is an answer. */
export function useZeroGithubOrganizations(enabled: boolean): ZeroGithubGrant[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows<ZeroGithubGrant>("github-organizations", openGithubOrganizations, pickGithubGrant, enabled, { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "githubOrganizations.own" });
}

/** One account's role in a billing organization, with the published name; no email is replicated. */
export type ZeroBillingMember = { organizationId: string; userId: string; role: string; createdAt: number; user?: { displayName?: string | null } | null };
/** One billing organization as the replica lists it, with the viewer's own member row, which an admin or dev without one in `internal` lacks. */
export type ZeroBillingOrganization = { organizationId: string; name: string; kind: string; createdAt: number; members?: ZeroBillingMember[] };

/** The billing organizations the viewer may use, live. */
const openUsableOrganizations = (zero: Zero<Schema>) => zero.materialize(queries.billingOrganizations.usable({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** A billing organization row unchanged; the page maps it to its shape. */
const pickBillingOrganization = (row: ZeroBillingOrganization) => row;
/** The viewer's usable billing organizations; an empty list is an answer. */
export function useZeroUsableOrganizations(enabled: boolean): ZeroBillingOrganization[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows<ZeroBillingOrganization>("billing-organizations-usable", openUsableOrganizations, pickBillingOrganization, enabled, { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "billingOrganizations.usable" });
}

/** One folded in-flight Activity work count (`jobs` or `plugins`). */
export type ZeroActivityInFlightCount = {
  sourceTable: string;
  source: string;
  name: string;
  status: string;
  count: number;
  ownerKey: string;
};
/** One unfolded Activity in-flight delta emitted on write before reconcile folds it. */
export type ZeroActivityInFlightDelta = {
  deltaId: number;
  sourceTable: string;
  source: string;
  name: string;
  status: string;
  delta: number;
  ownerKey: string;
};
/** One 1ms plugin-launch bucket for owner-only rolling counts (`<= 30` days). */
export type ZeroActivityLaunchBucket = {
  sourceTable: string;
  plugin: string;
  userKey: string;
  bucketAt: number;
  userId?: string | null;
  launches: number;
  ownerKey: string;
};

/** Open the owner's folded Activity in-flight counts view. */
const openActivityInFlight = (zero: Zero<Schema>) => zero.materialize(queries.activity.inFlight({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** Open the owner's unfolded Activity in-flight deltas view. */
const openActivityInFlightDeltas = (zero: Zero<Schema>) => zero.materialize(queries.activity.inFlightDeltas({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** Open the owner's 30-day plugin-launch bucket view. */
const openActivityLaunches = (zero: Zero<Schema>) => zero.materialize(queries.activity.launches({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** Activity in-flight count row unchanged. */
const pickActivityInFlight = (row: ZeroActivityInFlightCount): ZeroActivityInFlightCount => row;
/** Activity in-flight delta row unchanged. */
const pickActivityInFlightDelta = (row: ZeroActivityInFlightDelta): ZeroActivityInFlightDelta => row;
/** Activity launch bucket row unchanged. */
const pickActivityLaunch = (row: ZeroActivityLaunchBucket): ZeroActivityLaunchBucket => row;

/** Owner-only folded in-flight counts; empty list is a valid answer. */
export function useZeroActivityInFlight(enabled: boolean): ZeroActivityInFlightCount[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows("activity.inFlight", openActivityInFlight, pickActivityInFlight, enabled, { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "activity.inFlight" });
}
/** Owner-only unfolded in-flight deltas; empty list is a valid answer. */
export function useZeroActivityInFlightDeltas(enabled: boolean): ZeroActivityInFlightDelta[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows("activity.inFlightDeltas", openActivityInFlightDeltas, pickActivityInFlightDelta, enabled, { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "activity.inFlightDeltas" });
}
/** Owner-only 1ms plugin-launch buckets over the 30-day window; empty list is a valid answer. */
export function useZeroActivityLaunches(enabled: boolean): ZeroActivityLaunchBucket[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows("activity.launches", openActivityLaunches, pickActivityLaunch, enabled, { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "activity.launches" });
}

/** One eval set a connected repository keeps as a benchmark. */
export type ZeroRepoBenchmark = { benchmarkId: string; sourceId: string; manifestPath: string | null; importId: string | null };
/** One repository the viewer connected, with its eval-set links. */
export type ZeroRepoSource = { sourceId: string; ownerId: string; installationId: number; githubRepoId: number;
  fullName: string; defaultBranch: string; manifestPath: string; createdAt: number; benchmarks?: ZeroRepoBenchmark[];
  snapshot?: RepoSnapshot | null; snapshotStaleAt?: number | null };
/** The viewer's connected repositories with their links, live. */
const openRepoSources = (zero: Zero<Schema>) => zero.materialize(queries.repoSources.own({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** A repository row with its links unchanged; the page lists both. */
const pickRepoSource = (row: ZeroRepoSource): ZeroRepoSource => row;
/** The viewer's connected repositories, newest first with no cap; an empty list is an answer. */
export function useZeroRepoSources(enabled: boolean): ZeroRepoSource[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows<ZeroRepoSource>("repoSources", openRepoSources, pickRepoSource, enabled, { emptyIsAnswer: true, read: "repoSources.own" });
}
/** One task folder of a repository import in the replica. */
export type ZeroRepoImportTask = {
  importId: string; path: string; state: string; taskId?: string | null;
  trusted: boolean; reason?: string | null; hasReviewSnapshot: boolean;
};
/** One repository import in the replica, with its ordered task folders. */
export type ZeroRepoImport = {
  importId: string; sourceId: string; manifestPath?: string | null; commitSha: string;
  state: string; reason?: string | null; createdAt: number; finishedAt?: number | null;
  tasks: ZeroRepoImportTask[];
};
export { REPO_IMPORTS_WINDOW };
/** Open one repository's newest imports with their folders, live. */
const openRepoImports = (zero: Zero<Schema>, key: string): FileView => {
  const [sourceId, manifestPath] = JSON.parse(key) as [string, string | null];
  return zero.materialize(queries.repoSources.imports({ sourceId, manifestPath, limit: REPO_IMPORTS_WINDOW }), { ttl: ZERO_QUERY_TTL }) as FileView;
};
/** Copy each import's related task folders while the replica view is live. */
const pickRepoImport = (row: ZeroRepoImport): ZeroRepoImport => ({ ...row, tasks: [...(row.tasks ?? [])] });
/** One repository eval set's newest 20 imports from Zero; an empty list is an answer. */
export function useZeroRepoImports(
  sourceId: string,
  manifestPath: string | null,
  enabled: boolean,
): ZeroRepoImport[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  const validSource = UUID_PATTERN.test(sourceId) ? sourceId.toLowerCase() : undefined;
  const validPath = manifestPath === null || (manifestPath.length >= 1 && manifestPath.length <= 255);
  const key = validSource && validPath ? JSON.stringify([validSource, manifestPath]) : undefined;
  return useZeroRows<ZeroRepoImport>(key, openRepoImports, pickRepoImport, enabled && key !== undefined, {
    emptyIsAnswer: true, fallbackOnDisconnect: true, read: "repoSources.imports",
  });
}

export type ZeroVaultCredential = Row<typeof schema.tables.userCredentials>;
export type ZeroVaultEndpoint = Row<typeof schema.tables.vaultEndpoints>;
export type ZeroVaultOptions = Row<typeof schema.tables.credentialVaultOptions>;

export type ZeroAgentVerdict = Row<typeof schema.tables.agentVerdicts>;
export type ZeroAgentVerdictViewer = Row<typeof schema.tables.agentVerdictViewers> & { readonly verdicts: readonly ZeroAgentVerdict[] };

/** Open a marker with its trial verdicts as one replica view. */
const openTrialVerdicts = (zero: Zero<Schema>) =>
  zero.materialize(queries.agentVerdicts.list({ plugin: false }), { ttl: ZERO_QUERY_TTL }) as FileView;
/** Open a marker with its plugin verdicts as one replica view. */
const openPluginVerdicts = (zero: Zero<Schema>) =>
  zero.materialize(queries.agentVerdicts.list({ plugin: true }), { ttl: ZERO_QUERY_TTL }) as FileView;
/** Copy the related rows while the view is live. */
const pickAgentVerdictViewer = (row: ZeroAgentVerdictViewer): ZeroAgentVerdictViewer => ({ ...row, verdicts: [...(row.verdicts ?? [])] });
/** Wait for the first committed build, even if its roster is empty. */
export function useZeroAgentVerdicts(userId: string, plugin: boolean, enabled = true) {
  const rows = useZeroRows(userId, plugin ? openPluginVerdicts : openTrialVerdicts, pickAgentVerdictViewer, !!userId && enabled,
    { emptyIsPending: true, fallbackOnDisconnect: true, read: "agentVerdicts.list", seenScope: plugin ? "agentVerdicts.list:plugin" : "agentVerdicts.list:trial" });
  const waiting = Array.isArray(rows) && rows.some(/** A dirty marker is still awaiting its first build. */ (row) => row.dirtyVersion !== null);
  const pending = useZeroPendingDeadline(waiting ? ZERO_PENDING : undefined,
    `agent-verdict-build:${userId}:${plugin}`, false, "agentVerdicts.list");
  return waiting ? pending : rows;
}

/** An account's clean marker with its plugin-pick cards; `arrivedAt` is when this tab received them. */
export type ZeroAgentPickCards = Row<typeof schema.tables.agentVerdictViewers> & {
  readonly cards: readonly Row<typeof schema.tables.agentPickCards>[]; readonly arrivedAt: number };

/** Open the account's clean marker with its plugin-pick cards as one replica view, dating the cards as they land.
 *  A `cards_version` mark re-sends the row with the same `cards` array, so old cards keep their date. */
const openPickCards = (zero: Zero<Schema>): FileView => {
  const view = zero.materialize(queries.agentPickCards.own({}), { ttl: ZERO_QUERY_TTL }) as FileView;
  let landed: { cards: unknown; at: number } | undefined;
  return {
    /** Pass each answer on with the date its cards landed. */
    addListener: (listener) => view.addListener((rows, resultType) => {
      listener([...(rows as Iterable<ZeroAgentPickCards>)].map((row) => {
        if (!landed || landed.cards !== row.cards) landed = { cards: row.cards, at: Date.now() };
        return { ...row, arrivedAt: landed.at };
      }), resultType);
      if ([...(rows as Iterable<unknown>)].length === 0) landed = undefined;
    }),
    /** Release the underlying materialized query. */
    destroy: () => view.destroy(),
  };
};
/** Copy the cards while the view is live. */
const pickPickCards = (row: ZeroAgentPickCards): ZeroAgentPickCards => ({ ...row, cards: [...(row.cards ?? [])] });
/** Wait for a clean card marker. An empty workflow result also withdraws the previous row. */
export function useZeroAgentPickCards(userId: string, enabled: boolean, workflow = false) {
  return useZeroCleanMarker(userId, openPickCards, pickPickCards, enabled, workflow, "agentPickCards.own");
}

/** Rows read through the account's clean marker; a marked one waits for its rebuild up to the deadline.
 *  With *withdraws*, an empty answer also withdraws the rows shown and any earlier REST answer. */
function useZeroCleanMarker<Row>(userId: string, open: (zero: Zero<Schema>) => FileView, pick: (row: Row) => Row, enabled: boolean, withdraws: boolean, read: string) {
  const providerRevokedAt = useZeroReadRevokedAt();
  const rows = useZeroRows(userId, open, pick, !!userId && enabled,
    { emptyIsAnswer: true, fallbackOnDisconnect: true, scopeToListener: withdraws, read });
  const marked = Array.isArray(rows) && rows.length === 0;
  const rebuilding = withdraws && isZeroRevoked(rows) && providerRevokedAt === undefined;
  const pending = useZeroPendingDeadline(marked || rebuilding ? ZERO_PENDING : undefined,
    `${read}:${withdraws}:${userId}`, false, read);
  if (rebuilding) return { ...rows, rebuilding: pending === ZERO_PENDING };
  return marked ? pending : rows;
}

/** An account's marker, clear of both marks, with its judge sources and the trial verdicts asking for a re-probe. */
export type ZeroJudgeSources = ZeroAgentVerdictViewer & {
  readonly judgeSources: readonly (Row<typeof schema.tables.judgeSources> & { readonly sharedModels?: Row<typeof schema.tables.judgeSharedModels> })[] };
/** Open the account's clear marker with its judge sources as one replica view. */
const openJudgeSources = (zero: Zero<Schema>) => zero.materialize(queries.judgeSources.own({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** Copy the related rows while the view is live. */
const pickJudgeSources = (row: ZeroJudgeSources): ZeroJudgeSources =>
  ({ ...row, judgeSources: [...(row.judgeSources ?? [])], verdicts: [...(row.verdicts ?? [])] });
/** The viewer's stored judge sources; either mark withdraws them until the rebuild lands. */
export function useZeroJudgeSources(userId: string) {
  return useZeroCleanMarker(userId, openJudgeSources, pickJudgeSources, true, true, "judgeSources.own");
}

/** Open the signed-in account's live credential rows. */
const openVaultCredentials = (zero: Zero<Schema>) =>
  zero.materialize(queries.vault.credentials({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** The credential row already holds the fields the vault reads. */
const pickVaultCredential = (row: ZeroVaultCredential): ZeroVaultCredential => row;

/** A legacy writer can leave health pending until its committed wake is handled. */
export function useZeroVaultCredentials(userId: string) {
  const rows = useZeroRows(userId, openVaultCredentials, pickVaultCredential, !!userId,
    { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "vault.credentials" });
  const repairing = Array.isArray(rows) && rows.some(/** Wait for any credential whose committed display repair is pending. */ (row) => row.displayHealth === null);
  const health = useZeroPendingDeadline(repairing ? ZERO_PENDING : undefined,
    `vault-health:${userId}`, false, "vault.credentials");
  return repairing ? health : rows;
}

/** Open the token owner's live endpoint display rows. */
const openVaultEndpoints = (zero: Zero<Schema>) =>
  zero.materialize(queries.vault.endpoints({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** The authoritative columns and display payload are decoded together by the Vault. */
const pickVaultEndpoint = (row: ZeroVaultEndpoint): ZeroVaultEndpoint => row;

/** Initial display builds wait under the bounded deadline; later stubs leave the ready page mounted. */
export function useZeroVaultEndpoints(userId: string) {
  const zero = useContext(ZeroReadContext);
  const rows = useZeroRows(userId, openVaultEndpoints, pickVaultEndpoint, !!userId,
    { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "vault.endpoints" });
  const repairing = Array.isArray(rows) && rows.some(/** A live owner row can need its initial display build. */
    (row) => row.userId === userId && row.revokedAt === null && row.display === null);
  const [answered, setAnswered] = useState<{ zero: Zero<Schema> | undefined; userId: string }>();
  const sameOwner = answered?.zero === zero && answered?.userId === userId;
  // Review, shown invalid: this flag records a prior complete answer. React applies
  // the guarded adjustment before rendering children after an authority or owner change.
  if (answered && (!sameOwner || (rows && typeof rows === "object" && "zeroReadRevokedAt" in rows))) setAnswered(undefined);
  else if (Array.isArray(rows) && !repairing && !sameOwner) setAnswered({ zero, userId });
  const initial = repairing && !sameOwner;
  const display = useZeroPendingDeadline(initial ? ZERO_PENDING : undefined,
    `vault-endpoints:${userId}`, false, "vault.endpoints");
  const builtRows = useMemo(/** Keep the authoritative array stable while a new row builds. */ () =>
    Array.isArray(rows) && repairing
      ? rows.filter(/** Omit only unbuilt stubs until their display arrives. */ (row) => row.display !== null)
      : rows, [rows, repairing]);
  return initial ? display : builtRows;
}

/** Read the deployment's credential options and display facts through Zero; disconnects fall back to REST. */
export function useZeroVaultOptions(enabled: boolean) {
  const materialize = useCallback(/** There is one option set per deployment. */ (zero: Zero<Schema>) =>
    zero.materialize(queries.vault.options({}), { ttl: ZERO_QUERY_TTL }), []);
  return useZeroDisplay("vault-options", materialize, enabled, "vault.options", true) as
    ZeroVaultOptions | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined;
}

/** The stored plugin cards the viewer is listed, live. */
const openPluginCards = (zero: Zero<Schema>) => zero.materialize(queries.plugins.cards({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** The viewer's own plugin picks, live. */
const openPluginPicks = (zero: Zero<Schema>) => zero.materialize(queries.plugins.picks({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** The viewer's own service choices, live. */
const openPluginServiceCredentials = (zero: Zero<Schema>) => zero.materialize(queries.plugins.serviceCredentials({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** The shared plugin picks an admin reads, live. */
const openPluginSettings = (zero: Zero<Schema>) => zero.materialize(queries.plugins.settings({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** The shared role picks an admin reads, live. */
const openPluginRoleSettings = (zero: Zero<Schema>) => zero.materialize(queries.plugins.roleSettings({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** A plugin row unchanged; `plugin-cards-zero` joins them. Shown rows stay through a disconnect, which would else drop an open form. */
const pickPluginRow = <Stored,>(row: Stored): Stored => row;

/** The stored cards; none means the API has not written them, so REST answers. */
export function useZeroPluginCards(enabled: boolean) {
  return useZeroRows<ZeroPluginCard>("plugin-cards", openPluginCards, pickPluginRow, enabled, { read: "plugins.cards" });
}

/** The viewer's own picks; an empty list is an answer. */
export function useZeroPluginPicks(enabled: boolean) {
  return useZeroRows<ZeroOwnPick>("plugin-picks", openPluginPicks, pickPluginRow, enabled, { emptyIsAnswer: true, read: "plugins.picks" });
}

/** The viewer's service choices; an empty list is an answer. */
export function useZeroPluginServiceCredentials(userId: string, enabled: boolean) {
  return useZeroRows<ZeroPluginServiceCredential>(userId, openPluginServiceCredentials, pickPluginRow, !!userId && enabled, {
    emptyIsAnswer: true, read: "plugins.serviceCredentials",
  });
}

/** The shared picks; an empty list is an answer. */
export function useZeroPluginSettings(enabled: boolean) {
  return useZeroRows<ZeroSharedPick>("plugin-settings", openPluginSettings, pickPluginRow, enabled, { emptyIsAnswer: true, read: "plugins.settings" });
}

/** The shared role picks; an empty list is an answer. */
export function useZeroPluginRoleSettings(enabled: boolean) {
  return useZeroRows<ZeroRolePick>("plugin-role-settings", openPluginRoleSettings, pickPluginRow, enabled, { emptyIsAnswer: true, read: "plugins.roleSettings" });
}

/** The stored harness catalog in REST order. */
const openHarnessCatalog = (zero: Zero<Schema>) => zero.materialize(queries.harnesses.catalog({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** A catalog row unchanged; `agent-catalog-client` decodes its entry. */
const pickHarnessCatalogRow = (row: ZeroHarnessCatalogRow) => row;

/** The stored harness catalog; none means the API has not written it, so REST answers. */
export function useZeroHarnessCatalog(enabled: boolean) {
  return useZeroRows<ZeroHarnessCatalogRow>("harness-catalog", openHarnessCatalog, pickHarnessCatalogRow, enabled, { read: "harnesses.catalog" });
}

/** One admin-authorized plugin source display. A null view could not be decoded. */
export type ZeroPluginSources = { plugin: string; revision: number; view: SourcesView | null };

/** Read stored provider checks with the shared pending and unavailable states. */
export function useZeroPluginSources(plugin: string, enabled: boolean) {
  const materialize = useCallback(/** Subscribe to this plugin's published source display. */ (zero: Zero<Schema>): DisplayView => {
    const view = zero.materialize(queries.plugins.sources({ plugin }), { ttl: ZERO_QUERY_TTL });
    return {
      /** Decode published JSON and leave empty results to the shared reader. */
      addListener(listener) {
        return view.addListener((row, resultType) => {
          listener(row ? { plugin: row.plugin, revision: row.revision, view: decodeSourcesView(row.view) } : row, resultType);
        });
      },
      /** Release the underlying materialized query. */
      destroy: () => view.destroy(),
    };
  }, [plugin]);
  return useZeroDisplay(plugin, materialize, enabled, undefined, false, false, "plugins.sources") as
    ZeroPluginSources | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined;
}

/** The exact timestamp and id before a plugin history page. */
export interface PluginHistoryAfter { readonly createdAt: string; readonly id: string }

/** Safe plugin run summary; files and reports are read separately through authorized REST routes. */
export interface ZeroPluginRun {
  readonly analysisId: string;
  readonly plugin: string;
  readonly createdAt: string;
  readonly targetKind: string;
  readonly status: string;
  readonly producer: string;
  readonly model: string | null;
  readonly ownerId: string | null;
}

/** Materialize one exclusive keyset page of plugin runs without reducing its timestamp precision. */
const openPluginRuns = (zero: Zero<Schema>, id: string) => {
  const [plugin, after] = JSON.parse(id) as [string, PluginHistoryAfter | undefined];
  return zero.materialize(queries.plugins.runs({ plugin, ...(after ? { after } : {}) }), { ttl: ZERO_QUERY_TTL }) as FileView;
};

/** An admin's live plugin run index; a complete empty page is an answer. */
export function useZeroPluginRuns(plugin: string, after: PluginHistoryAfter | undefined, enabled: boolean) {
  return useZeroRows<ZeroPluginRun>(JSON.stringify([plugin, after]), openPluginRuns, pickPluginRow, enabled,
    { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "plugins.runs" });
}

/** Safe conversation metadata; the trace index contains paths and sizes, never file bytes. */
export interface ZeroPluginConversation {
  readonly sessionId: string;
  readonly plugin: string;
  readonly createdAt: string;
  readonly ownerId: string;
  readonly status: string;
  readonly agent: string;
  readonly model: string;
  readonly files: unknown;
}

/** Materialize one exclusive keyset page without reducing its timestamp precision. */
const openPluginConversations = (zero: Zero<Schema>, id: string) => {
  const [plugin, after] = JSON.parse(id) as [string, PluginHistoryAfter | undefined];
  return zero.materialize(queries.plugins.conversations({ plugin, ...(after ? { after } : {}) }), { ttl: ZERO_QUERY_TTL }) as FileView;
};

/** An admin's live conversation index; a complete empty page is an answer. */
export function useZeroPluginConversations(plugin: string, after: PluginHistoryAfter | undefined, enabled: boolean) {
  return useZeroRows<ZeroPluginConversation>(JSON.stringify([plugin, after]), openPluginConversations, pickPluginRow, enabled,
    { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "plugins.conversations" });
}

/** Whether the shared replica is connected now; a list read while it is not answers from REST. */
export function useZeroConnected(): boolean {
  return useZeroConnection(useContext(ZeroReadContext)).connected;
}

/** Whether a replica will answer, so REST is not the only reader; false with no sync URL, a failed start, a revoked client, one offline
 *  or unable to connect, or a hidden tab's client not yet connected. */
export function useZeroReplica(): boolean {
  // Review finding, shown invalid: returning false in a hidden tab only lets REST answer the runs list; runs-table's first-page
  // reset needs a REST page start, which only paging makes, and a hidden tab cannot be paged.
  return useZeroWait(useContext(ZeroReadContext));
}

/** How a list read takes an empty or changing answer; each is off unless a list names it, and an empty answer is pending or an answer, never both.
 *  `read` names a read whose REST fallback is reported; an overlay that REST always answers beside leaves it out.
 *  Review finding shown invalid: names are free strings declared beside their query (ticket 02), so a lane adding a read edits no shared list. */
export type ZeroRowsOptions = { readonly keepWhilePending?: boolean | ((fromId: string, toId: string) => boolean); readonly read?: string;
  /** Stable per-query scope for client-level seen tracking when `read` is absent or shared across variants. */ readonly seenScope?: string;
  /** A list with an event-backed fallback must re-read after its replica disconnects. */ readonly fallbackOnDisconnect?: boolean;
  /** Accept only the current listener's rows and mark even a first complete absence for a fresh REST read. */ readonly scopeToListener?: boolean;
  /** Held rows run the deadline too, for a read whose caller cannot show them as the asked id's answer. */ readonly heldExpires?: boolean } & (
  | { readonly emptyIsPending?: boolean; readonly emptyIsAnswer?: false }
  /** `true` always accepts `[]`; `"initial"` accepts `[]` only before rows are shown, then treats empty as revoked. */
  | { readonly emptyIsPending?: false; readonly emptyIsAnswer: true | "initial" }
);

/** The replica's rows once complete, kept through a reconnect; undefined when REST answers.
 *  With `emptyIsAnswer` `true`, `[]` is an answer; with `"initial"`, only before rows are shown; otherwise empty after rows is revoked. */
export function useZeroRows<Row>(id: string | undefined, open: (zero: Zero<Schema>, id: string) => FileView, pick: (row: Row) => Row, enabled: boolean, options: ZeroRowsOptions = {}): Row[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRowsHeld(id, open, pick, enabled, options).rows;
}

/** Definition timestamps arrive from Zero as epoch milliseconds. */
type PipelineDefinitionRow = Omit<DatasetPipelineDefinition, "observedAt"> & { observedAt: number };
/** Run timestamps arrive from Zero as epoch milliseconds. */
type PipelineRunRow = Omit<DatasetPipelineRun, "createdAt" | "startedAt" | "finishedAt" | "retryAt"> & { retryAt?: number | null; createdAt: number; startedAt: number | null; finishedAt: number | null };
/** Copy the definition's REST-visible fields and timestamp. */
const pipelineDefinition = (row: PipelineDefinitionRow): DatasetPipelineDefinition => ({ ...row, blockedReasons: [...row.blockedReasons], observedAt: new Date(row.observedAt).toISOString() });
// Review (nullable run fields arrive as undefined) does not hold: Zero's optional schema columns return SQL NULL as null
// (`dataset-pipelines.test.ts` runs the real Zero query delegate with null metrics).
/** Copy the run's REST-visible fields and timestamps. */
const pipelineRun = (row: PipelineRunRow): DatasetPipelineRun => ({ ...row,
  retryAt: row.retryAt == null ? row.retryAt : new Date(row.retryAt).toISOString(),
  createdAt: new Date(row.createdAt).toISOString(),
  startedAt: row.startedAt === null || row.startedAt === undefined ? null : new Date(row.startedAt).toISOString(),
  finishedAt: row.finishedAt === null || row.finishedAt === undefined ? null : new Date(row.finishedAt).toISOString() });
// Review (a second listener overwrites the first) does not hold: this private view is opened by `useZeroRowsAnswer`,
// which attaches one listener and destroys that view on cleanup; each hook instance opens a separate view.
/** Keep the prefix boundary live because Zero has no offset operator. */
function openPipelinePage<Row, Item, Cursor>(page: PipelinePageRequest, countView: FileView,
  window: (limit: number, start?: Cursor) => FileView, cursor: (row: Row) => Cursor, pick: (row: Row) => Item): FileView {
  type Held = { view: FileView; stop?: () => void; complete: boolean };
  let prefix: Held | undefined;
  let currentPage: Held | undefined;
  let destroyed = false;
  let stopCount: (() => void) | undefined;
  /** Release a view and its listener. */
  const release = (held?: Held) => { held?.stop?.(); held?.view.destroy(); };
  /** Discard the page before releasing it so late events cannot publish. */
  const closePage = () => { const previous = currentPage; currentPage = undefined; release(previous); };
  /** Release both windows and the scalar count listener. */
  const close = () => { stopCount?.(); stopCount = undefined; closePage(); const previous = prefix; prefix = undefined; release(previous); };
  return {
    /** Publish only once both the exact count and requested window are server-complete. */
    addListener(listener) {
      let total: number | undefined;
      let items: Item[] | undefined;
      let boundary: string | undefined;
      /** Share the page after every count or row event. */
      const emit = () => {
        if (destroyed) return;
        const ready = total !== undefined && items !== undefined && (!prefix || prefix.complete) && (!currentPage || currentPage.complete);
        listener(ready ? [{ ...page, total, items }] : [], ready ? "complete" : "unknown");
      };
      /** Open the requested page after the live prefix's last sort key. */
      const openPage = (start?: Cursor) => {
        const held: Held = { view: window(page.limit, start), complete: false };
        currentPage = held;
        held.stop = held.view.addListener(/** Publish the current page once it is complete. */ (value, resultType) => {
          if (destroyed || currentPage !== held) return;
          held.complete = resultType === "complete";
          if (held.complete) items = [...(value as Iterable<Row>)].map(pick);
          emit();
        });
      };
      stopCount = countView.addListener(/** Apply the scalar count event. */ (value, resultType) => { total = resultType === "complete" && typeof value === "number" ? value : undefined; emit(); });
      if (page.offset === 0) openPage();
      else {
        // Splitting into bounded windows keeps the same live prefix, and the prefix grows with the offset;
        // a different paging design is tracked in STA-299.
        const held: Held = { view: window(page.offset), complete: false };
        prefix = held;
        held.stop = held.view.addListener(/** Replace the page when its preceding boundary changes. */ (value, resultType) => {
          if (destroyed || prefix !== held) return;
          held.complete = resultType === "complete";
          if (!held.complete) { emit(); return; }
          const rows = [...(value as Iterable<Row>)];
          const last = rows.at(-1);
          const next = last === undefined || rows.length < page.offset ? undefined : cursor(last);
          const nextBoundary = JSON.stringify(next) ?? "end";
          if (boundary === nextBoundary) { emit(); return; }
          boundary = nextBoundary;
          items = next === undefined ? [] : undefined;
          closePage();
          emit();
          if (next !== undefined) openPage(next);
        });
      }
      return /** Unsubscribe the composed page. */ () => close();
    },
    /** Release both windows and the scalar count. */
    destroy() { destroyed = true; close(); countView.destroy(); },
  };
}
/** Open the active catalog's bounded live page chain and exact count. */
const openPipelineDefinitions = (zero: Zero<Schema>, key: string): FileView => openPipelinePage<PipelineDefinitionRow, DatasetPipelineDefinition, { catalogDatasetId: string; manifestPath: string; definitionId: string }>(JSON.parse(key),
  zero.materialize(queries.datasetPipelines.definitionCount({}), { ttl: 0 }) as FileView,
  /** Open one bounded catalog window. */ (limit, start) => zero.materialize(queries.datasetPipelines.definitions({ limit, start }), { ttl: 0 }) as FileView,
  /** Retain only definition ordering keys. */ ({ catalogDatasetId, manifestPath, definitionId }) => ({ catalogDatasetId, manifestPath, definitionId }), pipelineDefinition);
/** Open publication runs' bounded live page chain and exact count. */
const openPipelineRuns = (zero: Zero<Schema>, key: string): FileView => openPipelinePage<PipelineRunRow, DatasetPipelineRun, { createdAt: number; runId: string }>(JSON.parse(key),
  zero.materialize(queries.datasetPipelines.runCount({}), { ttl: 0 }) as FileView,
  /** Open one bounded runs window. */ (limit, start) => zero.materialize(queries.datasetPipelines.runs({ limit, start }), { ttl: 0 }) as FileView,
  /** Retain only run ordering keys. */ ({ createdAt, runId }) => ({ createdAt, runId }), pipelineRun);
// Review (inline the identity mapper) does not hold: a new callback on each render reopens the view and keeps it pending.
/** Keep a composed page unchanged; stable identity keeps the live subscription open across renders. */
const pickPipelinePage = <Item,>(page: DatasetPipelinePage<Item>): DatasetPipelinePage<Item> => page;
/** Wait for both replica answers, including an empty page; disconnected clients leave REST to answer. */
function useZeroPipelinePage<Item>(page: PipelinePageRequest, enabled: boolean, open: (zero: Zero<Schema>, key: string) => FileView, read: string): DatasetPipelinePage<Item> | typeof ZERO_PENDING | undefined {
  const key = JSON.stringify(page);
  const deadlineKey = useDeadlineKey(key);
  const { answer } = useZeroRowsAnswer(key, deadlineKey, open, pickPipelinePage<Item>, enabled,
    { emptyIsAnswer: true, fallbackOnDisconnect: true, read });
  let result: DatasetPipelinePage<Item> | typeof ZERO_PENDING | undefined;
  if (Array.isArray(answer)) result = answer[0] ?? ZERO_PENDING;
  else if (answer === ZERO_PENDING) result = answer;
  return useZeroPendingDeadline(result, deadlineKey, false, read);
}
/** One complete live catalog page, with an exact active-definition total. */
export function useZeroDatasetPipelineDefinitions(page: PipelinePageRequest, enabled: boolean) {
  return useZeroPipelinePage<DatasetPipelineDefinition>(page, enabled, openPipelineDefinitions, "datasetPipelines.definitions");
}
/** One complete live publication-runs page, with an exact total. */
export function useZeroDatasetPipelineRuns(page: PipelinePageRequest, enabled: boolean) {
  return useZeroPipelinePage<DatasetPipelineRun>(page, enabled, openPipelineRuns, "datasetPipelines.runs");
}

/** One viewer-specific or operator-specific canonical task count override row. */
export type ZeroCanonicalViewerCount = {
  readonly key: string;
  readonly runCount: number;
  readonly gradedTrialCount: number;
};
/** A ready shared fork fact with the exact viewer-specific stored origin payload. */
export type ZeroCanonicalForkFact = {
  readonly ready: boolean;
  readonly sourceBenchmark?: string | null;
  readonly viewerOrigins?: readonly { readonly viewerId: string; readonly origin?: {
    readonly version: number; readonly latest_version: number | null; readonly can_update: boolean;
  } | null }[];
};
/** One canonical benchmark member, as the replica's public projection carries it. */
export type ZeroCanonicalMember = {
  datasetId: string; ordinal: number; taskId: string; taskDigest: string; org: string; name: string; title: string;
  domain?: string | null; category?: string | null; difficulty?: string | null; tags: string[]; appSlugs: string[];
  primaryDomainKey?: string | null; primaryCapabilityKey?: string | null; visibility: string; provenance: string;
  state: string; version: number; digest: string; forkedFromDigest?: string | null; createdAt: number; searchText: string;
  signedInRunCount?: number; signedInGradedTrialCount?: number;
  runReadiness?: RunReadiness | null;
  viewerCounts?: readonly ZeroCanonicalViewerCount[];
  forkFacts?: ZeroCanonicalForkFact | null;
};
/** One complete filtered member page, with its exact count and next ordinal cursor. */
export type ZeroCanonicalMemberPage = { items: ZeroCanonicalMember[]; total: number; next: number | null };
/** A page request for one canonical benchmark's members. */
export type ZeroCanonicalMemberQuery = { datasetId: string; after?: number; limit: number; q?: string; domain?: string; category?: string };
// Review finding (a task moving between the parts flashes a total one off) does not hold: Zero applies a transaction to every view in one
// synchronous batch (`processChanges`), and React renders once after it. A render probe showed only the final total (2026-12-29).
/** Sum count views into one, unknown until every count is complete. */
function openSummedCount(views: readonly FileView[]): FileView {
  const counts: (number | undefined)[] = views.map(() => undefined);
  return {
    /** Report the sum whenever a count changes. */
    addListener(listener) {
      const stops = views.map((view, index) => view.addListener(/** Take one count. */ (value, resultType) => {
        counts[index] = resultType === "complete" && typeof value === "number" ? value : undefined;
        const known = counts.filter((count) => count !== undefined);
        if (known.length < counts.length) listener(undefined, "unknown");
        else listener(known.reduce((sum, count) => sum + count, 0), "complete");
      }));
      return /** Unsubscribe every count. */ () => stops.forEach((stop) => stop());
    },
    /** Release every count. */
    destroy() { views.forEach((view) => view.destroy()); },
  };
}
/** Open the member count, in the two parts Zero counts apart, and one keyset window as one composed replica answer. */
function openCanonicalMemberPage(zero: Zero<Schema>, key: string): FileView {
  const query = JSON.parse(key) as ZeroCanonicalMemberQuery;
  const countView = openSummedCount((["open", "keyed"] as const).map(/** Open one part's count. */ (part) =>
    zero.materialize(queries.canonicalBenchmarks.taskCount({ ...query, part }), { ttl: ZERO_QUERY_TTL }) as FileView));
  const rowsView = zero.materialize(queries.canonicalBenchmarks.tasks(query), { ttl: ZERO_QUERY_TTL }) as FileView;
  return openCountedKeysetPage<ZeroCanonicalMember>(countView, rowsView, query.limit);
}
/** Copy related viewer counts and nested fork facts into plain objects before the composed replica page is torn down. */
const pickCanonicalMemberPage = (page: ZeroCanonicalMemberPage): ZeroCanonicalMemberPage => {
  const items: ZeroCanonicalMember[] = [];
  for (const row of page.items) {
    items.push({
      ...row,
      tags: [...(row.tags ?? [])], appSlugs: [...(row.appSlugs ?? [])],
      ...(row.runReadiness ? { runReadiness: { ...row.runReadiness } } : {}),
      ...(row.viewerCounts ? { viewerCounts: Array.from(row.viewerCounts,
        /** Detach each viewer count from the replica. */ (count) => ({ ...count })) } : {}),
      ...(row.forkFacts ? { forkFacts: {
        ...row.forkFacts,
        ...(row.forkFacts.viewerOrigins ? { viewerOrigins: Array.from(row.forkFacts.viewerOrigins,
          /** Detach the viewer row and its nested snake-case JSON payload. */ (viewer) => ({
            ...viewer, ...(viewer.origin ? { origin: { ...viewer.origin } } : {}),
          })) } : {}),
      } } : {}),
    });
  }
  return { ...page, items };
};
/** One canonical benchmark member page from the replica, with REST left to answer when it cannot. */
export function useZeroCanonicalMemberPage(query: ZeroCanonicalMemberQuery | undefined, enabled: boolean): ZeroCanonicalMemberPage | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  const key = query === undefined ? undefined : JSON.stringify(query);
  const deadlineKey = useDeadlineKey(key);
  const { answer } = useZeroRowsAnswer(key, deadlineKey, openCanonicalMemberPage, pickCanonicalMemberPage, enabled, {
    emptyIsAnswer: true, fallbackOnDisconnect: true, read: "canonicalBenchmarks.tasks",
  });
  const result = Array.isArray(answer) ? answer[0] ?? ZERO_PENDING : answer;
  return useZeroPendingDeadline(result, deadlineKey, false, "canonicalBenchmarks.tasks");
}
/** Open the grouped domain or category counts for one benchmark. */
const openTaskFacets = (zero: Zero<Schema>, key: string): FileView => {
  const query = JSON.parse(key) as { datasetId: string; field: "domain" | "category"; domain?: string; category?: string };
  return zero.materialize(queries.canonicalBenchmarks.taskFacets(query), { ttl: ZERO_QUERY_TTL }) as FileView;
};
/** Copy one group so the next replica event cannot change a count already shown. */
const pickTaskFacetGroup = (row: TaskFacetGroup): TaskFacetGroup => ({
  count: row.count, domain: row.domain ?? null, category: row.category ?? null,
});
/** Whether two serialized task facet queries read the same benchmark and axis. */
const sameTaskFacetScope = (from: string, to: string): boolean => {
  const previous = JSON.parse(from) as { datasetId: string; field: string };
  const next = JSON.parse(to) as { datasetId: string; field: string };
  return previous.datasetId === next.datasetId && previous.field === next.field;
};
/** Domain or category counts for one benchmark from the replica (`held` while waiting after a filter change), else undefined for REST. */
export function useZeroTaskFacets(
  query: { datasetId: string; field: "domain" | "category"; domain?: string; category?: string } | undefined,
  enabled: boolean,
): { rows: TaskFacetGroup[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined; held: boolean } {
  const key = query === undefined ? undefined : JSON.stringify(query);
  // Review finding (pass fallbackOnDisconnect, as the member page does) stands invalid:
  // Stop 2 dropped it, and the open Tasks tab kept both counts with no facet GET after
  // Zero stopped. The last complete groups stay shown; REST answers only when Zero has
  // not (refused, unknown past the deadline, no client, or revoked).
  return useZeroRowsHeld(key, openTaskFacets, pickTaskFacetGroup, enabled, {
    emptyIsAnswer: true, keepWhilePending: sameTaskFacetScope, heldExpires: true, read: "canonicalBenchmarks.taskFacets",
  });
}
/** One keyset custom benchmark member page from Zero, falling back to REST when absent. */
export function useZeroCustomMemberPage(
  query: ZeroCustomMemberQuery | undefined,
  enabled: boolean,
): ZeroCustomMemberPage | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  const key = query === undefined ? undefined : JSON.stringify(query);
  const deadlineKey = useDeadlineKey(key);
  const { answer } = useZeroRowsAnswer(key, deadlineKey, openCustomMemberPage, pickCustomMemberPage, enabled, {
    emptyIsAnswer: true, fallbackOnDisconnect: true, read: "customBenchmarks.members",
  });
  const result = Array.isArray(answer) ? answer[0] ?? ZERO_PENDING : answer;
  return useZeroPendingDeadline(result, deadlineKey, false, "customBenchmarks.members");
}
/** Every visible member of one custom benchmark in ordinal order from Zero. */
export function useZeroCustomMemberList(
  benchmarkId: string | undefined,
  enabled: boolean,
): ZeroCustomMemberList | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  const deadlineKey = useDeadlineKey(benchmarkId);
  const { answer } = useZeroRowsAnswer(benchmarkId, deadlineKey, openCustomMemberList, pickCustomMemberList, enabled, {
    emptyIsAnswer: true, fallbackOnDisconnect: true, read: "customBenchmarks.members",
  });
  const result = Array.isArray(answer) ? answer[0] ?? ZERO_PENDING : answer;
  // A first page still waits for the rest; the first wait under a key restarts its deadline once at that page,
  // unless the deadline fired first or the wait ended without a page. Later pages and same-key waits keep the running deadline.
  const partial = typeof result === "object" && "partial" in result && result.partial;
  const [first, setFirst] = useState<{ key: string; restarted: boolean }>();
  const decided = first?.key === deadlineKey ? first : undefined;
  const clockKey = decided?.restarted ? JSON.stringify([deadlineKey, "first page"]) : deadlineKey;
  const shown = useZeroPendingDeadline(result, clockKey, partial, "customBenchmarks.members");
  const firstWaitEnded = result !== undefined && (shown === undefined || result !== ZERO_PENDING); // Zero answered or the deadline fired
  const pageInTime = partial && shown !== undefined;
  // Review finding (a same-key disable and enable keeps the decision) stands as the contract: only the first wait under a viewer and
  // benchmark restarts, so Tasks reopened after that wait timed out keeps the enable's clock and a page 2 s in goes to REST 1 s later (T15).
  // Review finding (other deadline reads lack the restart) stands invalid: no other read sends a partial window.
  if (!decided && firstWaitEnded) setFirst({ key: deadlineKey, restarted: pageInTime });
  else if (first && !decided) setFirst(undefined); // a switch to another key discards the last key's decision
  return shown;
}
/** Ready viewer-scoped fork facts for the shown fork task ids of one custom benchmark. */
export function useZeroCustomMemberForkFacts(
  benchmarkId: string | undefined,
  taskIds: readonly string[],
  enabled: boolean,
): ZeroCustomMemberForkFactRow[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  const ids = [...new Set(taskIds)].sort();
  const key = benchmarkId !== undefined && ids.length > 0 ? JSON.stringify({ benchmarkId, taskIds: ids }) : undefined;
  return useZeroRows(key, openCustomMemberForkFacts, pickCustomMemberForkFactRow, enabled && key !== undefined, {
    emptyIsAnswer: true, fallbackOnDisconnect: true, read: "customBenchmarks.memberForkFacts",
  });
}
type CustomBenchmarkList = "own" | "shared" | "community";

/** Open one benchmark list in the replica. */
const openBenchmarkList = (zero: Zero<Schema>, list: string) =>
  zero.materialize(queries.customBenchmarks[list as CustomBenchmarkList]({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** Copy the related viewer rows while the replica view is live. */
const pickBenchmarkListRow = (row: ZeroCustomBenchmark): ZeroCustomBenchmark => ({
  ...row, viewerShare: [...(row.viewerShare ?? [])], keys: [...(row.keys ?? [])], unapprovedCounts: [...(row.unapprovedCounts ?? [])],
});
/** Read one benchmark list, including a complete empty answer. */
export function useZeroBenchmarkList(list: CustomBenchmarkList, enabled: boolean) {
  return useZeroRows(list, openBenchmarkList, pickBenchmarkListRow, enabled,
    { emptyIsAnswer: true, fallbackOnDisconnect: true, read: `customBenchmarks.${list}` });
}

/** Read all published benchmarks once, with a complete empty list as an answer. */
export function useZeroCommunityBenchmarks(enabled: boolean) {
  return useZeroBenchmarkList("community", enabled);
}

/** `useZeroRows`' answer, and whether its rows are held by `keepWhilePending` while this id waits rather than this id's complete answer. */
function useZeroRowsHeld<Row>(id: string | undefined, open: (zero: Zero<Schema>, id: string) => FileView, pick: (row: Row) => Row, enabled: boolean, options: ZeroRowsOptions): { rows: Row[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined; held: boolean } {
  // Review finding (`keepWhilePending` holds a silent replica's old window) stands for held rows: they are rows shown, which the spec
  // keeps through a silent replica. A held empty window shows nothing, so `KEPT_EMPTY` still runs the deadline, as `heldExpires` does.
  const deadlineKey = useDeadlineKey(id);
  const { answer, held } = useZeroRowsAnswer(id, deadlineKey, open, pick, enabled, options);
  return { rows: useZeroPendingDeadline(answer, deadlineKey, answer === KEPT_EMPTY || (held && options.heldExpires), options.read), held };
}

/** The empty window `keepWhilePending` holds for an id still waiting; the one array the deadline takes for no rows shown. */
const KEPT_EMPTY: never[] = [];

/** Whether the rows read for id `from` stay shown while id `to` waits: `true` always holds them, a function decides. */
function holds(keep: ZeroRowsOptions["keepWhilePending"], from: string, to: string): boolean {
  return typeof keep === "function" ? keep(from, to) : Boolean(keep);
}

/** The rows `read` leaves shown while `id` waits: its own held rows, or the last id's rows when `keep` holds them for `id`. */
function heldRowsFor<Row>(read: { zero: Zero<Schema>; id: string; rows?: Row[]; held?: Row[] } | undefined, zero: Zero<Schema>, id: string, keep: ZeroRowsOptions["keepWhilePending"]): Row[] | undefined {
  if (!keep || read?.zero !== zero) return undefined;
  if (read.id === id) return read.held;
  return holds(keep, read.id, id) ? read.rows ?? read.held : undefined;
}

// The REST cache outlives a listener. Keep its clock across remounts without storing any rows or viewer ids.
let lastListenerRevocation = 0;
/** Give separate losses in one millisecond distinct boundaries for the REST reset. */
function nextListenerRevocation() {
  lastListenerRevocation = Math.max(Date.now(), lastListenerRevocation + 1);
  return lastListenerRevocation;
}

/** The rows' answer before the deadline ends a pending one (rows, a revocation marker, pending or undefined), and whether its rows are held; *deadlineKey* (viewer and id) keys REST's hold. */
function useZeroRowsAnswer<Row>(id: string | undefined, deadlineKey: string, open: (zero: Zero<Schema>, id: string) => FileView, pick: (row: Row) => Row, enabled: boolean, { emptyIsPending = false, keepWhilePending = false, emptyIsAnswer = false, fallbackOnDisconnect = false, scopeToListener = false, read: readName, seenScope }: ZeroRowsOptions): { answer: Row[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined; held: boolean } {
  const zero = useContext(ZeroReadContext);
  const providerRevokedAt = useContext(ZeroReadRevocationContext);
  const { wait, connected, epoch, hidden } = useZeroConnectionWait(zero);
  const noClient = useZeroNoClientReason();
  const seenKey = JSON.stringify(["rows", seenScope ?? readName ?? "", deadlineKey]);
  const [read, setRead] = useState<{ zero: Zero<Schema>; id: string; epoch: number; rows?: Row[]; held?: Row[]; complete?: boolean; revokedAt?: number; seenNonEmpty?: boolean }>();
  // Retire a prior listener's answer when its id changes or disappears unless withdrawn or held across pending ids;
  // a listener-scoped read also retires on disable, client swap or any id change.
  const retiringUnheld = !scopeToListener && read !== undefined && read.zero === zero && read.revokedAt === undefined
    && ((id === undefined && !keepWhilePending) || (id !== undefined && read.id !== id && !holds(keepWhilePending, read.id, id)));
  const retiringListener = scopeToListener && read !== undefined && (!enabled || read.zero !== zero || read.id !== id);
  if (retiringUnheld || retiringListener) setRead(undefined);
  useEffect(() => {
    if (!zero || !enabled || !id || !connected) return;
    let active = true;
    const view = open(zero, id);
    const history = emptyIsAnswer === true ? undefined : retainZeroHistory(zero, seenKey);
    let seen = history?.entry.seen ?? false;
    view.addListener((rows, resultType) => {
      if (!active) return;
      const picked = [...(rows as Iterable<Row>)].map(pick);
      if (picked.length) seen = true;
      if (scopeToListener && resultType !== "complete") return;
      if (picked.length) markFirstRows();
      const incomplete = resultType === "incomplete";
      const complete = resultType === "complete" || incomplete;
      if (history && resultType === "complete" && picked.length) history.entry.seen = true;
      const revokedAt = scopeToListener && !picked.length ? nextListenerRevocation() : undefined;
      const hadRows = seen;
      setRead((previous) => {
        const sameRead = previous?.zero === zero && previous.id === id;
        const shown = sameRead && !!previous.rows;
        const priorNonEmpty = sameRead && (Boolean(previous.seenNonEmpty) || (previous.rows?.length ?? 0) > 0);
        const seenNonEmpty = priorNonEmpty || picked.length > 0;
        if (revokedAt !== undefined) {
          if (sameRead && previous.revokedAt !== undefined && previous.epoch === epoch) return previous;
          return { zero, id, epoch, complete, seenNonEmpty: hadRows || priorNonEmpty, revokedAt };
        }
        // A re-sync's partial answer keeps the rows already shown (Open questions Q1, 2026-11-06).
        if (!complete && shown) return previous;
        // With `keepWhilePending`, the id before's rows are kept until this id's first complete answer.
        // Review finding (#1932), shown invalid: holding follows the last id read, so a quick second Only mine change can show loading
        // where the first would hold; each path shows only the new submitter's rows or loading, never the other setting's.
        const held = heldRowsFor(previous, zero, id, keepWhilePending);
        // An incomplete combined view has listed ids without rows; drop to REST immediately without flagging revoked.
        if (incomplete) return { zero, id, epoch, complete, held, seenNonEmpty: priorNonEmpty, rows: undefined };
        if (emptyIsAnswer !== true && (seen || priorNonEmpty) && !picked.length && complete) {
          return { zero, id, epoch, complete, held, seenNonEmpty: true, revokedAt: nextListenerRevocation() };
        }
        return { zero, id, epoch, complete, held, seenNonEmpty, rows: complete && (Boolean(emptyIsAnswer) || picked.length) ? picked : undefined };
      });
    });
    return /** Release the list after its view stops delivering. */ () => {
      active = false; view.destroy(); history?.release();
    };
  }, [zero, enabled, id, open, pick, connected, epoch, keepWhilePending, emptyIsAnswer, scopeToListener, seenKey]);
  /** The answer, and why REST is to give it when it is. */
  const settle = (): { answer: Row[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined; reason?: FallbackReason; held?: boolean } => {
    if (!enabled || !id) return { answer: undefined };
    if (scopeToListener && read?.zero === zero && read?.id === id && read.revokedAt !== undefined) {
      return { answer: { zeroReadRevokedAt: read.revokedAt }, reason: read.seenNonEmpty ? "withdrawn" : "no-row" };
    }
    if (providerRevokedAt !== undefined && (!zero || read?.zero !== zero || !read.rows)) return { answer: { zeroReadRevokedAt: providerRevokedAt }, reason: "revoked" };
    if (!zero) return wait ? { answer: ZERO_PENDING } : { answer: undefined, reason: hidden ? "hidden" : noClient };
    const mine = read?.zero === zero && read.id === id;
    // An event-backed fallback remains current while disconnected and through the new epoch's partial re-sync.
    if (fallbackOnDisconnect && mine && read.rows && (!connected || read.epoch !== epoch)) return { answer: undefined, reason: "not-answering" };
    // Rows shown stay through a disconnect and the reconnect's re-sync, until a complete answer replaces them.
    if (mine && read.rows) return { answer: read.rows };
    const heldRows = heldRowsFor(read, zero, id, keepWhilePending);
    const kept = heldRows && !heldRows.length ? KEPT_EMPTY : heldRows;
    // Review finding, shown invalid: `kept` is the id before's rows (this read's own rows return above), so in a hidden tab whose client
    // has not connected this id gets REST's answer, which `useRestHold` keeps on screen until Zero answers it once the tab is shown.
    if (!connected) return wait ? { answer: kept ?? ZERO_PENDING, held: !!kept } : { answer: undefined, reason: hidden ? "hidden" : "not-answering" };
    if (!mine || read.epoch !== epoch || !read.complete) return { answer: kept ?? ZERO_PENDING, held: !!kept };
    if (read.revokedAt !== undefined) return { answer: { zeroReadRevokedAt: read.revokedAt }, reason: "withdrawn" };
    // A read that always has rows once replicated takes an empty first answer as the grant still on its way.
    return emptyIsPending ? { answer: ZERO_PENDING } : { answer: undefined, reason: "no-row" };
  };
  const { held = false, ...settled } = settle();
  const { answer, reason } = useRestUntilZero(deadlineKey, settled);
  useReportFallback(readName, reason);
  return { answer, held };
}

/** Open one of a stored board's reads on the replica, whose parts arrive under one of the board's key rows. */
const openBoardParts = (name: "parts" | "view" | "values") => (zero: Zero<Schema>, boardId: string): FileView => {
  const view = zero.materialize(queries.analyzeBoards[name]({ boardId }), { ttl: ZERO_QUERY_TTL });
  return {
    /** Hand the shared reader the key row's parts; no key row is no parts. */
    // Review finding, shown invalid: a missing key row and one whose parts are unsynced both give [], as a withheld board
    // and an unsynced one did before; the resultType passed on still tells a partial answer from a complete one.
    addListener: (listener) => view.addListener((held, resultType) => listener(held?.parts ?? [], resultType)),
    /** Release the underlying materialized query. */
    destroy: () => view.destroy(),
  };
};
const openWholeBoard = openBoardParts("parts"), openBoardView = openBoardParts("view"), openBoardValues = openBoardParts("values");
/** A board part's own fields, off the live row. */
const pickBoardPart = ({ part, digest, content }: BoardPart): BoardPart => ({ part, digest, content });

/** One stored Analyze board's parts through the replica; a replicated board always has parts, so an empty
 *  first answer (measured on cold starts) waits for the grant, up to the deadline, rather than reading REST. */
export function useZeroBoardParts(boardId: string | undefined, enabled: boolean): ZeroBoardParts {
  return useZeroRows(boardId, openWholeBoard, pickBoardPart, enabled, { emptyIsPending: true, read: "analyzeBoards.parts" });
}

/** The parts a page opens one stored board from (ADR-0089), or every part of a board stored before it had a first view. */
export function useZeroBoardView(boardId: string | undefined, enabled: boolean): ZeroBoardParts {
  const view = useZeroRows(boardId, openBoardView, pickBoardPart, enabled, { emptyIsPending: true, read: "analyzeBoards.view" });
  const whole = Array.isArray(view) && isStoredWhole(view);
  const parts = useZeroBoardParts(boardId, enabled && whole);
  return whole ? parts : view;
}

/** *answer*'s parts once their digest is *later*, the one the drawn first view names, so a page never draws two builds together;
 *  until then a wait, which past the deadline is REST's turn, reported as a mismatch of *read*. */
function useMatchedParts(answer: ZeroBoardParts, later: string | undefined, read: string, teamLater?: string): ZeroBoardParts {
  const checkTeam = teamLater !== undefined;
  const parts = Array.isArray(answer) ? answer : undefined;
  const [taken, setTaken] = useState<{ parts: BoardPart[]; digest?: string; teamDigest?: string }>();
  useEffect(() => {
    if (!parts) return;
    let current = true;
    /** Keep a digest only while the parts it was taken of are still the answer. */
    const take = (digest?: string, teamDigest?: string) => { if (current) setTaken({ parts, digest, teamDigest }); };
    if (checkTeam) void Promise.all([laterDigest(parts), teamLaterDigest(parts)])
      .then(([digest, teamDigest]) => take(digest, teamDigest), () => take());
    else void laterDigest(parts).then((digest) => take(digest), () => take());
    return () => { current = false; };
  }, [parts, checkTeam]);
  const matched = !!parts && taken?.parts === parts && taken.digest === later && (!checkTeam || taken.teamDigest === teamLater);
  const slow = useZeroSlow(!!parts && !matched, checkTeam ? `${read}:${later}:${teamLater}` : `${read}:${later}`);
  useReportFallback(read, slow ? "mismatch" : undefined);
  if (!parts || matched) return answer;
  return slow ? undefined : ZERO_PENDING;
}

/** The parts of a board loaded after its first view, once *later* vouches for them: own keys, public grant, or authorized grant. */
export function useZeroLaterParts(source: BoardSource, boardId: string | undefined, granted: boolean | "public" | "authorized", later: string | undefined, enabled: boolean, teamLater?: string): ZeroBoardParts {
  // An empty first answer goes to the digest check, which passes it only for a board with nothing to load later.
  const channel = granted === "authorized" ? "authorized" : granted ? "public" : false;
  const own = useZeroRows(boardId, openBoardValues, pickBoardPart, enabled && !channel, { emptyIsAnswer: "initial", read: "analyzeBoards.values" });
  const shared = useZeroGrant("publicValues", source, enabled && channel === "public");
  const authorized = useZeroAuthorizedGrant("grantValues", source, enabled && channel === "authorized");
  const picked = channel === "authorized" ? authorized : shared;
  const grantedParts = picked && typeof picked === "object" && "parts" in picked ? picked.parts : picked;
  const readName = channel === "authorized" ? "analyzeBoards.grantValues" : channel === "public" ? "analyzeBoards.publicValues" : "analyzeBoards.values";
  return useMatchedParts(channel ? grantedParts : own, later, readName, teamLater);
}

/** One read of a board's parts: the parts, a withdrawal, still pending, or undefined for REST. */
export type ZeroBoardParts = BoardPart[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined;
/** A public or authorized selection's stored answer on the replica: status and both boards' parts. */
export type ZeroPublicBoard = { status: unknown; parts: BoardPart[]; judgeParts: BoardPart[]; channel?: "public" | "authorized" };
/** A public or authorized selection's stored outcome while it has no grant: whether its answer is still owed. */
export type ZeroPublicState = { waiting: boolean };
/** One shared or authorized read's answer: its row, a withdrawal, still pending, or undefined for REST. */
export type ZeroPublicAnswer<Row> = Row | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined;

/** The selection a public read names, as the REST read names it, ids lower-cased as stored; none when an id is no UUID. */
export function publicSelection(source: BoardSource): { benchmarkId: string; settingsId: string } | { benchmarkId: string; groupId: string; partitionId: string | null } | undefined {
  /** *value* lower-cased when it is a UUID. */
  const id = (value: string) => (UUID_PATTERN.test(value) ? value.toLowerCase() : undefined);
  const benchmarkId = id(source.id);
  const named = "settingsId" in source ? id(source.settingsId) : id(source.groupId);
  if (!benchmarkId || !named) return undefined;
  return "settingsId" in source ? { benchmarkId, settingsId: named } : { benchmarkId, groupId: named, partitionId: source.partitionId || null };
}

/** The selection an authorized grant read names, ids lower-cased as stored; none when an id is no UUID. */
export function grantSelection(source: BoardSource): { ownerKind: "benchmark" | "dataset"; ownerId: string; settingsId: string } | { ownerKind: "benchmark" | "dataset"; ownerId: string; groupId: string; partitionId: string | null } | undefined {
  /** *value* lower-cased when it is a UUID. */
  const id = (value: string) => (UUID_PATTERN.test(value) ? value.toLowerCase() : undefined);
  const ownerKind = source.kind === "custom" ? "benchmark" : "dataset";
  const ownerId = id(source.id);
  const named = "settingsId" in source ? id(source.settingsId) : id(source.groupId);
  if (!ownerId || !named) return undefined;
  return "settingsId" in source ? { ownerKind, ownerId, settingsId: named } : { ownerKind, ownerId, groupId: named, partitionId: source.partitionId || null };
}

/** One of a public selection's grant reads: the stored status with the parts that read carries. */
function useZeroGrant(name: "publicSelection" | "publicView" | "publicValues", source: BoardSource, enabled: boolean): ZeroPublicAnswer<ZeroPublicBoard> {
  const args = publicSelection(source);
  const named = args && JSON.stringify(args);
  const open = useCallback(/** Materialize the selection's shared answer with the parts *name* carries. */ (zero: Zero<Schema>): DisplayView => {
    const view = zero.materialize(queries.analyzeBoards[name](JSON.parse(named!)), { ttl: ZERO_QUERY_TTL });
    return {
      /** Hand on the stored status and the parts, as the board's own parts read picks them. */
      addListener: (listener) => view.addListener((held, resultType) => {
        const row = held as { status: unknown; parts: BoardPart[]; judgeParts?: BoardPart[] } | undefined;
        listener(row ? { status: row.status, parts: row.parts.map(pickBoardPart), judgeParts: (row.judgeParts ?? []).map(pickBoardPart), channel: "public" } : row, resultType);
      }),
      /** Release the grant's materialized query. */
      destroy: () => view.destroy(),
    };
  }, [name, named]);
  return useZeroDisplay(named && `grant:${named}`, open, enabled && !!named, `analyzeBoards.${name}`, true, true) as ZeroPublicAnswer<ZeroPublicBoard>;
}

/** One of an authorized selection's grant reads: the stored status with the parts that read carries (ADR-0125). */
function useZeroAuthorizedGrant(name: "grantSelection" | "grantView" | "grantValues", source: BoardSource, enabled: boolean): ZeroPublicAnswer<ZeroPublicBoard> {
  const args = grantSelection(source);
  const named = args && JSON.stringify(args);
  const open = useCallback(/** Materialize the selection's authorized grant with the parts *name* carries. */ (zero: Zero<Schema>): DisplayView => {
    const view = zero.materialize(queries.analyzeBoards[name](JSON.parse(named!)), { ttl: ZERO_QUERY_TTL });
    return {
      /** Hand on the stored status and parts for the highest-priority authorized grant. */
      addListener: (listener) => view.addListener((held, resultType) => {
        const row = held as { status: unknown; parts: BoardPart[]; judgeParts?: BoardPart[] } | undefined;
        listener(row ? { status: row.status, parts: row.parts.map(pickBoardPart), judgeParts: (row.judgeParts ?? []).map(pickBoardPart), channel: "authorized" } : row, resultType);
      }),
      /** Release the authorized grant's materialized query. */
      destroy: () => view.destroy(),
    };
  }, [name, named]);
  return useZeroDisplay(named && `auth-grant:${named}`, open, enabled && !!named, `analyzeBoards.${name}`, true, true) as ZeroPublicAnswer<ZeroPublicBoard>;
}

/** A published custom benchmark selection's shared answer and outcome through the replica, each under its own deadline. */
export function useZeroPublicAnalyze(source: BoardSource, enabled: boolean): { grant: ZeroPublicAnswer<ZeroPublicBoard>; state: ZeroPublicAnswer<ZeroPublicState> } {
  const args = publicSelection(source);
  const named = args && JSON.stringify(args);
  const view = useZeroGrant("publicView", source, enabled);
  // A board stored before it had a first view is read whole.
  const whole = !!view && typeof view === "object" && "parts" in view && isStoredWhole(view.parts);
  const selection = useZeroGrant("publicSelection", source, enabled && whole);
  const openState = useCallback(/** Materialize the selection's stored outcome while it has no grant. */ (zero: Zero<Schema>): DisplayView => {
    const view = zero.materialize(queries.analyzeBoards.publicState(JSON.parse(named!)), { ttl: ZERO_QUERY_TTL });
    return {
      /** Hand on whether the owed answer is still being prepared. */
      addListener: (listener) => view.addListener((row, resultType) => listener(row ? { waiting: row.waiting } : row, resultType)),
      /** Release the outcome's materialized query. */
      destroy: () => view.destroy(),
    };
  }, [named]);
  const state = useZeroDisplay(named && `state:${named}`, openState, enabled && !!named, "analyzeBoards.publicState", true, true);
  return { grant: whole ? selection : view, state: state as ZeroPublicAnswer<ZeroPublicState> };
}

/** A non-public or proof-failed custom selection's authorized grant and outcome through Zero (ADR-0125). */
function useZeroAuthorizedAnalyze(source: BoardSource, enabled: boolean): { grant: ZeroPublicAnswer<ZeroPublicBoard>; state: ZeroPublicAnswer<ZeroPublicState> } {
  const args = grantSelection(source);
  const named = args && JSON.stringify(args);
  const view = useZeroAuthorizedGrant("grantView", source, enabled);
  // A board stored before it had a first view is read whole.
  const whole = !!view && typeof view === "object" && "parts" in view && isStoredWhole(view.parts);
  const selection = useZeroAuthorizedGrant("grantSelection", source, enabled && whole);
  const openState = useCallback(/** Materialize the selection's authorized non-grant outcome. */ (zero: Zero<Schema>): DisplayView => {
    const view = zero.materialize(queries.analyzeBoards.grantState(JSON.parse(named!)), { ttl: ZERO_QUERY_TTL });
    return {
      /** Hand on whether the authorized answer is still being prepared. */
      addListener: (listener) => view.addListener((row, resultType) => listener(row ? { waiting: row.waiting } : row, resultType)),
      /** Release the outcome's materialized query. */
      destroy: () => view.destroy(),
    };
  }, [named]);
  const state = useZeroDisplay(named && `auth-state:${named}`, openState, enabled && !!named, "analyzeBoards.grantState", true, true);
  return { grant: whole ? selection : view, state: state as ZeroPublicAnswer<ZeroPublicState> };
}

/** Whether a grant or state answer holds a replicated row. */
const isGrantRow = <Row extends object,>(answer: ZeroPublicAnswer<Row>): answer is Row =>
  typeof answer === "object" && !("zeroReadRevokedAt" in answer);
/** Whether a grant or state answer is a withdrawal marker. */
const isGrantWithdrawal = (answer: ZeroPublicAnswer<object>): answer is { zeroReadRevokedAt: number } =>
  typeof answer === "object" && "zeroReadRevokedAt" in answer;

/** A benchmark or dataset selection's public or authorized Analyze grant and state over Zero (ADR-0061, ADR-0125). */
export function useZeroAnalyzeGrant(source: BoardSource, enabled: boolean): {
  grant: ZeroPublicAnswer<ZeroPublicBoard>;
  state: ZeroPublicAnswer<ZeroPublicState>;
  withdrawn?: boolean;
} {
  const custom = enabled && source.kind === "custom";
  const pub = useZeroPublicAnalyze(source, custom && !!source.shared);
  const pubHasGrant = isGrantRow(pub.grant);
  const pubWaiting = isGrantRow(pub.state) && pub.state.waiting;
  const pubPending = pub.grant === ZERO_PENDING || pub.state === ZERO_PENDING;
  // Healthy live public custom boards stay on `public_*` alone; non-public custom, proof-failed custom, and dataset boards read `grant*`.
  const authEnabled = enabled && (!custom || !source.shared || (!pubPending && !pubHasGrant && !pubWaiting));
  const auth = useZeroAuthorizedAnalyze(source, authEnabled);
  if (!authEnabled) return { grant: pub.grant, state: pub.state, withdrawn: isGrantWithdrawal(pub.grant) };
  const grant = isGrantRow(auth.grant) || auth.grant === ZERO_PENDING || isGrantWithdrawal(auth.grant) ? auth.grant : pub.grant;
  const state = isGrantRow(auth.state) || auth.state === ZERO_PENDING || isGrantWithdrawal(auth.state) ? auth.state : pub.state;
  // A live replacement grant supersedes an obsolete public-channel withdrawal; keep withdrawn while pending or unreplaced.
  const withdrawn = !isGrantRow(grant) && (isGrantWithdrawal(pub.grant) || isGrantWithdrawal(auth.grant));
  return { grant, state, withdrawn };
}

/** One replicated campaign row: the board's header and counts. */
export type ZeroCampaign = { campaignId: string; datasetId: string | null; customBenchmarkId: string | null; status: string; harness: string; harnessVersion: string; provider: string; model: string; reasoningEffort: string | null; taskTotal: number; finishedCount: number; runningCount: number; claimedCount: number; contributorCount: number; scoreSoFar: number | null; publishError: string | null; createdAt: number; firedAt: number | null; completedAt: number | null; endedAt: number | null; publishedAt: number | null; updatedAt: number };
/** One viewer's board facts on a campaign; the board takes only the token's row. */
export type ZeroCampaignViewer = { campaignId: string; userId: string; contributorRef: string; groupIds: string[]; isStarter: boolean };
/** One campaign and this viewer's board facts, as `campaigns.get` returns them. */
export type ZeroCampaignDetail = ZeroCampaign & {
  setup?: Record<string, unknown> | null; configDigest?: string | null; starterMayEnd?: boolean;
  dataset?: { datasetId: string; name: string; org: string } | null;
  benchmark?: { benchmarkId: string; name: string } | null;
  viewers?: ZeroCampaignViewer[];
};
/** One campaign as the list query returns it, with the benchmark its card names. */
export type ZeroCampaignListRow = ZeroCampaign & {
  dataset?: { datasetId: string; name: string; org: string } | null;
  benchmark?: { benchmarkId: string; name: string } | null;
};
/** One replicated tile of a campaign's board. */
export type ZeroCampaignTask = CampaignTask;

/** A campaign's live row; waits for its first complete replica answer before leaving pending, and a missing or revoked replica leaves REST to answer. */
export function useZeroCampaign(campaignId: string | undefined, enabled: boolean): ZeroCampaignDetail | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  const materialize = useCallback(/** Suppress pre-complete cache emissions until this detail view delivers its first complete answer. */ (zero: Zero<Schema>): DisplayView => {
    const view = zero.materialize(queries.campaigns.get({ campaignId: campaignId as string }), { ttl: ZERO_QUERY_TTL });
    return {
      /** Pass rows through once the view has answered complete; before then, treat partial cache rows as pending. */
      addListener(listener) {
        let completed = false;
        return view.addListener((row, resultType) => {
          if (resultType === "complete") completed = true;
          listener(completed ? row : undefined, resultType);
        });
      },
      /** Release the underlying materialized query. */
      destroy: () => view.destroy(),
    };
  }, [campaignId]);
  return useZeroDisplay(campaignId, materialize, enabled, undefined, false, false, "campaigns.get") as ZeroCampaignDetail | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined;
}

/** Every campaign the viewer's keys open, with the benchmark its card names; an empty list is an answer. */
const openCampaignList = (zero: Zero<Schema>) => zero.materialize(queries.campaigns.list({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** A list row unchanged; the page maps it to its `Campaign` shape. */
const pickCampaignList = (row: ZeroCampaignListRow) => row;
/** Every readable campaign, newest first; an empty list is an answer. */
export function useZeroCampaignList(enabled: boolean): ZeroCampaignListRow[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows<ZeroCampaignListRow>("campaigns-list", openCampaignList, pickCampaignList, enabled, { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "campaigns.list" });
}

/** The replica view of the cards on screen, keyed by their joined ids. */
const openCampaignCards = (zero: Zero<Schema>, ids: string) => zero.materialize(queries.campaigns.viewport({ campaignIds: ids.split(",") }), { ttl: ZERO_QUERY_TTL }) as FileView;
/** A campaign copied off the live row. */
const pickCampaign = (row: ZeroCampaign): ZeroCampaign => ({ ...row });

/** The live rows of the cards on screen, one page at most. */
export function useZeroCampaignCards(campaignIds: readonly string[], enabled: boolean): ZeroCampaign[] | { zeroReadRevokedAt: number } | undefined {
  return settled(useZeroRows(campaignIds.join(",") || undefined, openCampaignCards, pickCampaign, enabled, { seenScope: "campaigns.viewport" }));
}

/** The shared standings snapshot, whose payload is null until it is built. */
type ZeroCampaignComparison = { payload: unknown };
/** Open the live view of a campaign's stored comparison. */
const openCampaignComparison = (zero: Zero<Schema>, campaignId: string) =>
  zero.materialize(queries.campaigns.comparison({ campaignId }), { ttl: ZERO_QUERY_TTL }) as FileView;
/** Pick only what the standings use. */
const pickCampaignComparison = ({ payload }: ZeroCampaignComparison): ZeroCampaignComparison => ({ payload });

/** Follow the shared comparison with the campaign's stored visibility key. */
export function useZeroCampaignComparison(campaignId: string, enabled: boolean) {
  return useZeroRows(campaignId, openCampaignComparison, pickCampaignComparison, enabled, {
    emptyIsAnswer: true, read: "campaigns.comparison",
  });
}

/** The replica view of every tile of one campaign. */
const openCampaignTasks = (zero: Zero<Schema>, campaignId: string) => zero.materialize(queries.campaigns.tasks({ campaignId }), { ttl: ZERO_QUERY_TTL }) as FileView;
/** A tile copied off the live row. */
const pickCampaignTask = (row: ZeroCampaignTask): ZeroCampaignTask => ({ ...row });

/** Every tile of a campaign in benchmark order; a campaign always holds one once it starts. */
export function useZeroCampaignTasks(campaignId: string | undefined, enabled: boolean): ZeroCampaignTask[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows(campaignId, openCampaignTasks, pickCampaignTask, enabled, { read: "campaigns.tasks" });
}

/** One replicated run's status, the field a run list shows that moves most. */
export type ZeroJob = { jobId: string; status: string; startedAt?: number | null };
/** The replica view of the runs on screen, keyed by their joined ids. */
const openJobs = (zero: Zero<Schema>, ids: string) => zero.materialize(queries.jobs.viewport({ jobIds: ids.split(",") }), { ttl: ZERO_QUERY_TTL }) as FileView;
/** A run's status and start time (epoch ms) copied off the live row. */
const pickJob = ({ jobId, status, startedAt }: ZeroJob): ZeroJob => ({ jobId, status, startedAt: startedAt ?? null });

/** The live status of the runs on screen, up to the query's 100; REST answers while the replica has none. */
export function useZeroJobs(jobIds: readonly string[], enabled: boolean): ZeroJob[] | { zeroReadRevokedAt: number } | undefined {
  return settled(useZeroRows(jobIds.slice(0, 100).join(",") || undefined, openJobs, pickJob, enabled, { seenScope: "jobs.viewport" }));
}

/** One source's stored run group row: its id and the summary REST rebuilds a group from. */
export type ZeroRunGroupRow = { groupId: string; summary: unknown };
/** One listed run group id of a source, used to verify the summary list is complete. */
type ZeroRunGroupIdRow = { groupId: string };
/** The replica view of one source's stored group rows, complete only when both `forSource`
 *  and `idsForSource` are server-complete and every listed group id has a summary row. */
const openRunGroupList = (zero: Zero<Schema>, key: string): FileView => {
  const [kind, id] = JSON.parse(key) as [string, string];
  const args = kind === "dataset" ? { datasetId: id } : { customBenchmarkId: id };
  const rowsView = zero.materialize(queries.runGroups.forSource(args), { ttl: ZERO_QUERY_TTL }) as FileView;
  const idsView = zero.materialize(queries.runGroups.idsForSource(args), { ttl: ZERO_QUERY_TTL }) as FileView;
  let destroyed = false;
  return {
    /** Reconcile both views so rows synced by another query never satisfy completeness. */
    addListener(listener) {
      let rowsSnap: { rows: ZeroRunGroupRow[]; complete: boolean } | undefined;
      let idsSnap: { ids: string[]; complete: boolean } | undefined;
      /** Emit filtered rows when complete, `[]` when both empty, or `"incomplete"` when the views disagree. */
      const emit = () => {
        if (destroyed) return;
        if (!rowsSnap?.complete || !idsSnap?.complete) {
          listener([], "unknown");
          return;
        }
        if (idsSnap.ids.length === 0 && rowsSnap.rows.length > 0) {
          listener([], "incomplete");
          return;
        }
        if (idsSnap.ids.length === 0) {
          listener([], "complete");
          return;
        }
        const idSet = new Set(idsSnap.ids);
        const byId = new Set(rowsSnap.rows.map((row) => row.groupId));
        const allPresent = idsSnap.ids.every((groupId) => byId.has(groupId));
        // Reviewed 2026-11-28 (PR 2934): asymmetric updates between the two views fail safe:
        // a new id without a row or a dropped row emits "incomplete" -> REST; a dropped id is filtered out
        // by `idSet`; a new row before its id keeps the prior complete list until `idsView` fires
        // in the same synchronous `applyDiffs` poke (or next poke), never exposing unlisted rows.
        listener(allPresent ? rowsSnap.rows.filter((row) => idSet.has(row.groupId)) : [], allPresent ? "complete" : "incomplete");
      };
      const stopRows = rowsView.addListener(/** Track `forSource` summary rows and readiness. */ (rows, resultType) => {
        rowsSnap = { rows: [...(rows as Iterable<ZeroRunGroupRow>)].map(pickRunGroupRow), complete: resultType === "complete" };
        emit();
      });
      const stopIds = idsView.addListener(/** Track `idsForSource` listed group ids and readiness. */ (rows, resultType) => {
        idsSnap = { ids: [...(rows as Iterable<ZeroRunGroupIdRow>)].map(({ groupId }) => groupId), complete: resultType === "complete" };
        emit();
      });
      return /** Stop both view listeners. */ () => { stopRows?.(); stopIds?.(); };
    },
    /** Tear down both underlying replica views. */
    destroy() {
      destroyed = true;
      rowsView.destroy();
      idsView.destroy();
    },
  };
};
/** A stored group row copied off the live row. */
const pickRunGroupRow = ({ groupId, summary }: ZeroRunGroupRow): ZeroRunGroupRow => ({ groupId, summary });

/** Every stored group row of a source once both `forSource` and `idsForSource` are server-complete
 *  and every listed group id has a summary row; an initial empty list is `[]`, and an incomplete one falls back to REST. */
export function useZeroRunGroupList(source: { readonly kind: "dataset" | "custom"; readonly id: string }, enabled: boolean): ZeroRunGroupRow[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  // Review note (STA-1022): `run_group_keys` are written in the launch commit, so an initial complete
  // empty `idsForSource` with empty `forSource` means 0 groups with 0 REST; an empty `idsForSource` with
  // nonempty `forSource` or `ids.length > 0 && !allPresent` falls back via `"incomplete"`, and an empty list after rows were shown triggers `withdrawn`.
  return useZeroRows(JSON.stringify([source.kind, source.id]), openRunGroupList, pickRunGroupRow, enabled, { emptyIsAnswer: "initial", read: "runGroups.forSource" });
}

/** A listed group's submitter and whether it has work queued or running, each null when unknown. */
export type ZeroRunGroupActivity = { groupId: string; submittedBy: string | null; active: boolean | null };
/** A listed group as the replica holds it; its activity row is absent until stored. */
type ZeroListedActivity = { groupId: string; activity?: { submittedBy?: string | null; active?: boolean | null } };
/** The replica view of a custom benchmark's listed groups, incomplete while one has no stored activity row. */
const openRunGroupActivity = (zero: Zero<Schema>, customBenchmarkId: string): FileView => {
  const view = zero.materialize(queries.runGroups.activityForSource({ customBenchmarkId }), { ttl: ZERO_QUERY_TTL }) as FileView;
  return {
    /** Pass the groups on, or `"incomplete"` once the server has answered without a group's row. */
    addListener: (listener) => view.addListener(/** Check every listed group for its row. */ (rows, resultType) => {
      const groups = [...(rows as Iterable<ZeroListedActivity>)];
      const missing = resultType === "complete" && groups.some(({ activity }) => !activity);
      listener(missing ? [] : groups, missing ? "incomplete" : resultType);
    }),
    /** Close the replica view. */
    destroy: () => view.destroy(),
  };
};
/** A group's activity copied off the live row. */
const pickRunGroupActivity = ({ groupId, activity }: ZeroListedActivity) => ({ groupId, submittedBy: activity?.submittedBy ?? null, active: activity?.active ?? null });

/** The activity of every group of a custom benchmark the viewer may list, without the groups' summaries;
 *  empty, incomplete and withdrawn lists answer as `useZeroRunGroupList`'s do. */
export function useZeroRunGroupActivity(customBenchmarkId: string, enabled: boolean): ZeroRunGroupActivity[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows<ZeroRunGroupActivity>(customBenchmarkId, openRunGroupActivity, pickRunGroupActivity, enabled, { emptyIsAnswer: "initial", read: "runGroups.activityForSource" });
}

/** The replica view of the viewer's own group rows of one source, keyed by the source's kind and id. */
const openOwnRunGroupList = (zero: Zero<Schema>, key: string) => {
  const [kind, id] = JSON.parse(key) as [string, string];
  return zero.materialize(queries.runGroups.ownForSource(kind === "dataset" ? { datasetId: id } : { customBenchmarkId: id }), { ttl: ZERO_QUERY_TTL }) as FileView;
};

/** The viewer's own stored group rows of a source; the server syncs no other person's group. */
export function useZeroOwnRunGroupList(source: { readonly kind: "dataset" | "custom"; readonly id: string }, enabled: boolean): ZeroRunGroupRow[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows(JSON.stringify([source.kind, source.id]), openOwnRunGroupList, pickRunGroupRow, enabled, { seenScope: "runGroups.ownForSource" });
}

/** The replica view of one runs list window, keyed by its serialised args. */
const openRunList = (zero: Zero<Schema>, key: string) => zero.materialize(queries.runs.list(JSON.parse(key) as ZeroRunListArgs), { ttl: ZERO_QUERY_TTL }) as FileView;
/** The replica view of the runs in flight, keyed by their serialised args. */
const openRunActive = (zero: Zero<Schema>, key: string) => zero.materialize(queries.runs.active(JSON.parse(key) as ZeroRunActiveArgs), { ttl: ZERO_QUERY_TTL }) as FileView;
/** The replica view of the runs a search named, keyed by their joined ids. */
const openRunsByIds = (zero: Zero<Schema>, key: string) => zero.materialize(queries.runs.byIds({ jobIds: key.split(",") }), { ttl: ZERO_QUERY_TTL }) as FileView;
/** The replica view of one task family's runs, keyed by its `org/name`. */
const openRunsByFamily = (zero: Zero<Schema>, family: string) => zero.materialize(queries.runs.byFamily({ family }), { ttl: ZERO_QUERY_TTL }) as FileView;
/** A stored run row copied off the live row, with the parts whose key this reader holds. */
const pickRunRow = ({ jobId, row, submittedAt, statusRank, hasReward, bestReward, graded, preferenceParts, outcomeParts }: ZeroRunRow): ZeroRunRow => ({ jobId, row, submittedAt, statusRank, hasReward, bestReward: bestReward ?? null, graded, preferenceParts: preferenceParts?.map(({ preference }) => ({ preference })), outcomeParts: outcomeParts?.map(({ outcomes }) => ({ outcomes })) });

/** Whether two serialised run-read args name the same submitter; Only mine switches between the viewer's runs and everyone's. */
const sameSubmitter = (from: string, to: string) => (JSON.parse(from) as { submittedBy?: string }).submittedBy === (JSON.parse(to) as { submittedBy?: string }).submittedBy;

/** One window of the runs list in REST's order, the last window held until the next answers unless the submitter changes; undefined (REST answers) when given no args. */
export function useZeroRunList(args: ZeroRunListArgs | undefined, enabled: boolean): ZeroRunRow[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows(args && JSON.stringify(args), openRunList, pickRunRow, enabled, { emptyIsAnswer: true, keepWhilePending: sameSubmitter, read: "runs.list" });
}

/** Every run in flight within a scope, newest first, the last answer held while the next is on its way unless the submitter changes; undefined (REST answers) when given no args. */
export function useZeroActiveRuns(args: ZeroRunActiveArgs | undefined, enabled: boolean): ZeroRunRow[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows(args && JSON.stringify(args), openRunActive, pickRunRow, enabled, { emptyIsAnswer: true, keepWhilePending: sameSubmitter, read: "runs.active" });
}

/** One task family's unpurged runs, newest first, with the outcomes its totals fold; undefined (REST answers) when no replica will. */
export function useZeroRunsByFamily(family: string | undefined, enabled: boolean): ZeroRunRow[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRowsHeld(family, openRunsByFamily, pickRunRow, enabled, { emptyIsAnswer: true, keepWhilePending: true, read: "runs.byFamily" }).rows;
}

/** The listed runs a search named, so their rows stay live, and whether they are the ids before's, held while these wait; undefined (REST answers) when it named none. */
export function useZeroRunsByIds(jobIds: readonly string[], enabled: boolean): { rows: ZeroRunRow[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined; held: boolean } {
  return useZeroRowsHeld(jobIds.join(",") || undefined, openRunsByIds, pickRunRow, enabled, { emptyIsAnswer: true, keepWhilePending: true });
}

/** The columns of a replicated account row a page names a person by; `role` is the stored role. */
export type ZeroPersonRow = { userId: string; displayName?: string | null; role: Role };
// Review finding (send these ids in chunks), shown invalid: zero-cache transforms every new query in one request, so chunks
// share its 256 KiB body, which only about 7,000 ids fill; REST answers past that, and no incident calls for more (Code rule 12).
/** The replica view of the accounts a page names, keyed by their serialised ids. */
const openPersonNames = (zero: Zero<Schema>, key: string) => zero.materialize(queries.people.names({ userIds: JSON.parse(key) as string[] }), { ttl: ZERO_QUERY_TTL }) as FileView;
/** A named account's three columns copied off the live row. */
const pickPersonRow = ({ userId, displayName, role }: ZeroPersonRow): ZeroPersonRow => ({ userId, displayName, role });

/** The account rows for the ids a page shows, `held` while they are still the previous set's; undefined (REST answers) when it shows none. */
export function useZeroPersonNames(userIds: readonly string[]): { rows: ZeroPersonRow[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined; held: boolean } {
  return useZeroRowsHeld(userIds.length ? JSON.stringify(userIds) : undefined, openPersonNames, pickPersonRow, true, { emptyIsAnswer: true, keepWhilePending: true, heldExpires: true, read: "people.names" });
}

/** Remove a freshly rejected client from every display lane before attempting new credentials. */
export function useInvalidateZeroReadClient() {
  return useContext(ZeroReadInvalidationContext);
}

/** Share named replica queries with the route's intent prefetch. */
export function useZeroReadClient() {
  return useContext(ZeroReadContext);
}

export { queries as zeroReadQueries };
