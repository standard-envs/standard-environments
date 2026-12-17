import { QueryClientContext } from "@tanstack/react-query";
import { createContext, useContext, useEffect, useState, useSyncExternalStore } from "react";

import { markConnected, useReportFallback, type FallbackReason } from "./page-reads";

/** Returned while a replica will answer and has not yet; a page waits instead of reading REST. */
export const ZERO_PENDING = "pending";

/** Server retention TTL after a view unmounts: 1 minute (`60` as a number is 60 ms in Zero 1.12, STA-861). */
const RETENTION_MINUTES = 1;
export const ZERO_QUERY_TTL = `${RETENTION_MINUTES}m` as const;

interface ReadHistory {
  active: Map<string, { readers: number; seen: boolean }>;
  idle: Map<string, number>;
}
const historyByClient = new WeakMap<object, ReadHistory>();

/** Share prior deliveries across readers of one key until its last listener has been gone for Zero's TTL. */
export function retainZeroHistory(zero: object, key: string) {
  let history = historyByClient.get(zero);
  if (!history) {
    history = { active: new Map(), idle: new Map() };
    historyByClient.set(zero, history);
  }
  const { active, idle } = history;
  const now = Date.now();
  // Reopening removes the idle entry, so subsequent releases append in expiry order.
  for (const [id, expires] of idle) {
    if (expires > now) break;
    idle.delete(id);
  }
  const entry = active.get(key) ?? { readers: 0, seen: idle.delete(key) };
  entry.readers++;
  active.set(key, entry);
  return {
    entry,
    /** Start the retention window when the final subscriber leaves a previously answered read. */
    release() {
      if (--entry.readers) return;
      active.delete(key);
      if (entry.seen) idle.set(key, Date.now() + RETENTION_MINUTES * 60_000);
    },
  };
}

// 2026-11-16: a connected replica held the Runs page on "loading…" for 14 s; a normal load takes about 1 s.
export const ZERO_WAIT_DEADLINE_MS = 3_000;

/** Why a read fell back to REST: its replica, connected or still starting, had delivered nothing within the deadline. */
export const ZERO_SLOW = "slow";

// Review finding (reason and waited time have no reader), shown invalid: the spec and the orchestrator's ruling have the
// fallback carry both, for the `reportFallback` call that the page-read log (PR 02) adds at this one point.
/** Why a read gave up waiting for its replica, and how long it waited. */
export type ZeroSlow = { readonly reason: typeof ZERO_SLOW; readonly waitedMs: number };

/** The fallback once a read waiting under *key* has waited the deadline; one timer, cleared when the wait ends. */
export function useZeroSlow(waiting: boolean, key: string): ZeroSlow | undefined {
  const [slow, setSlow] = useState<{ key: string; fallback: ZeroSlow }>();
  // Review findings (the cleanup's reset, a clock that ignores reconnects, no docstring on the effect, timer and cleanup callbacks), shown invalid:
  // without the reset a read that goes pending again under one key is slow at once (`zero-connection.test.tsx` fails), the spec runs the clock from
  // the first pending render, and an inline callback is an argument read in place: `useZeroConnection`'s effect has no docstring, its named `apply` has one.
  useEffect(() => {
    if (!waiting) return undefined;
    const started = Date.now();
    const timer = setTimeout(() => setSlow({ key, fallback: { reason: ZERO_SLOW, waitedMs: Date.now() - started } }), ZERO_WAIT_DEADLINE_MS);
    return () => { clearTimeout(timer); setSlow(undefined); };
  }, [waiting, key]);
  return waiting && slow?.key === key ? slow.fallback : undefined;
}

/** REST's hold on one read, in that read's own state: once REST answers under *key* because Zero has not, a later wait under that key
 *  gets `held`, REST's reason, until the read stops waiting or its key changes, so a replica that connects does not send the page back to loading. */
export function useRestHold(key: string, waiting: boolean): { held?: FallbackReason; record: (rest: FallbackReason | undefined) => void } {
  const [hold, setHold] = useState<{ key: string; reason: FallbackReason }>();
  const held = waiting && hold?.key === key ? hold.reason : undefined;
  const client = useContext(QueryClientContext);
  const holding = held !== undefined;
  // Review findings (refetch only the read's own query; refetch fresh answers too), shown invalid: `type: "active", stale: true` is the set
  // TanStack's own refetchOnReconnect re-reads at each browser reconnect, and the hold cannot see a consumer's REST key; an answer under the
  // app's 30 s staleTime is not re-read, as before the hold, when re-enabling the query at the reconnect re-read it only if stale.
  // Once per reconnect, as the hold takes over, REST re-reads its stale active queries, so a grant withdrawn meanwhile is checked again;
  // one event, not a timer (Code rule 10), and `cancelRefetch: false` merges every read's call into one fetch per query.
  useEffect(() => { if (holding) void client?.refetchQueries({ type: "active", stale: true }, { cancelRefetch: false }); }, [holding, client]);
  return {
    held,
    /** Start the hold with the reason REST answers for Zero, or end it once the read stops waiting or its key changes. */
    record: (rest) => {
      if (rest !== undefined) { if (hold?.key !== key) setHold({ key, reason: rest }); }
      else if (hold && (!waiting || hold.key !== key)) setHold(undefined);
    },
  };
}

/** *answer*, or undefined (REST answers) once a read pending under *key*, or one shown *alsoWaiting* for it, has waited past the deadline;
 *  a named *read* reports that fallback as slow. */
export function useZeroPendingDeadline<Answer>(answer: Answer, key: string, alsoWaiting = false, read?: string): Answer | undefined {
  const slow = useZeroSlow(answer === ZERO_PENDING || alsoWaiting, key);
  useReportFallback(read, slow?.reason);
  return slow ? undefined : answer;
}

// True while a replica for this viewer is on its way (token fetch, first connect); `ZeroReadProvider` sets it.
export const ZeroReadStartingContext = createContext(false);

/** Whether a replica for this viewer is on its way, so a page waits for it instead of reading REST. */
export function useZeroReadStarting(): boolean {
  return useContext(ZeroReadStartingContext);
}

// Why the provider has no client once none is coming (a registry reason); undefined while one starts or is mounted.
export const ZeroNoClientContext = createContext<FallbackReason | undefined>(undefined);

/** Why no replica is mounted for this viewer, read beside `useZeroWait`; undefined while one is on its way. */
export function useZeroNoClientReason(): FallbackReason | undefined {
  return useContext(ZeroNoClientContext);
}

/** A replica connection state as Zero publishes it; `reason` is set once a connect attempt has failed. */
export type ZeroConnectionState = { readonly name: string; readonly reason?: unknown };

/** Whether the replica will answer in this state alone: connected, loading its store, or connecting with no failure.
 *  Zero 1.12 clears `reason` on each 5 s retry, so `useZeroConnection` keeps a failed client's reads on REST until it connects (STA-313). */
export function zeroWillAnswer(state: ZeroConnectionState): boolean {
  return state.name === "connected" || state.name === "initializing" || (state.name === "connecting" && state.reason === undefined);
}

// Review finding (a module-level set read in render), shown invalid: the render read is the pre-subscription fallback, which reads
// the client's own mutable state the same way, and the mount effect recomputes both.
// The clients whose connect attempt failed and that have not connected since, recorded by the provider (`watchConnection`) and each mounted read;
// an entry is dropped when its client is garbage-collected.
const failedClients = new WeakSet<ConnectionSource>();

/** The part of a Zero client a connection read uses. */
export type ConnectionSource = {
  readonly connection: { readonly state: { readonly current: ZeroConnectionState; subscribe(listener: (state: ZeroConnectionState) => void): () => void } };
};

/** Mark *zero* failed once a state says it will not answer, until it next connects. */
function recordConnectionState(zero: ConnectionSource, state: ZeroConnectionState): void {
  if (state.name === "connected") failedClients.delete(zero);
  else if (!zeroWillAnswer(state)) failedClients.add(zero);
}

// Review finding (a state that is no failure marks the client failed), shown invalid: Zero 1.12's start states answer (`zeroWillAnswer`), its
// hidden-tab disconnect waits `HIDDEN_TAB_DISCONNECT_MS`, and a mounted read marked these same states before this watch.
/** Record each state of *zero* for its whole life, so a read that mounts after a failure no mounted read saw still answers from REST; returns the unsubscribe. */
export function watchConnection(zero: ConnectionSource): () => void {
  recordConnectionState(zero, zero.connection.state.current);
  return zero.connection.state.subscribe((state) => recordConnectionState(zero, state));
}

/** The client's connection: whether it is connected, whether it will answer, and how many times it has connected. */
export function useZeroConnection(zero: ConnectionSource | undefined): { connected: boolean; answering: boolean; epoch: number } {
  const [seen, setSeen] = useState<{ zero: ConnectionSource; connected: boolean; answering: boolean; epoch: number }>();
  useEffect(() => {
    if (!zero) return undefined;
    /** Record a state, counting each move into "connected" as a new connection and marking a failed client until it next connects. */
    const apply = (state: ZeroConnectionState) => {
      if (state.name === "connected") markConnected();
      recordConnectionState(zero, state);
      const answering = zeroWillAnswer(state) && !failedClients.has(zero);
      setSeen((previous) => {
        const same = previous?.zero === zero;
        const connected = state.name === "connected";
        const epoch = same ? previous.epoch : 0;
        return { zero, connected, answering, epoch: connected && !(same && previous.connected) ? epoch + 1 : epoch };
      });
    };
    apply(zero.connection.state.current);
    return zero.connection.state.subscribe(apply);
  }, [zero]);
  if (!zero) return { connected: false, answering: false, epoch: 0 };
  // Before the subscription lands, a client mid-start already says it will answer, so no REST read slips out.
  return seen?.zero === zero ? seen : { connected: false, answering: zeroWillAnswer(zero.connection.state.current) && !failedClients.has(zero), epoch: 0 };
}

// Review finding, shown invalid: each mounted read adds one `visibilitychange` listener here, as `useZeroConnection`
// already adds one connection-state subscription per read; the event fires only when the tab is shown or hidden, and
// no measured cost asks for one shared listener.
/** Call *onChange* at each `visibilitychange`, the event Zero waits on before it connects; returns the function that removes the listener. */
function subscribeVisibility(onChange: () => void): () => void {
  document.addEventListener("visibilitychange", onChange);
  return () => document.removeEventListener("visibilitychange", onChange);
}

/** Whether this document is hidden now; a server render has no tab, so there it is false. */
function useDocumentHidden(): boolean {
  return useSyncExternalStore(subscribeVisibility, () => document.visibilityState === "hidden", () => false);
}

/** The client's connection and whether a read waits for it, from one subscription: with no client a read waits while the provider
 *  starts one; with one, while it will answer. `hidden` says a read would wait but its tab is hidden, so REST answers until it is shown. */
export function useZeroConnectionWait(zero: ConnectionSource | undefined): { connected: boolean; answering: boolean; epoch: number; wait: boolean; hidden: boolean } {
  const starting = useZeroReadStarting();
  const connection = useZeroConnection(zero);
  const documentHidden = useDocumentHidden();
  const would = zero ? connection.answering : starting;
  // Zero 1.12 starts no connection while the document is hidden; a client already connected keeps its replica while hidden (`HIDDEN_TAB_DISCONNECT_MS`).
  // Review finding, shown invalid: `connection.connected` is false until a new mount's subscription lands, so reading it here
  // would send a connected hidden tab's new read to REST; reading the client's state keeps it on Zero, which the first-render test checks.
  const hidden = would && documentHidden && zero?.connection.state.current.name !== "connected";
  return { ...connection, hidden, wait: would && !hidden };
}

/** Whether a read waits for the replica instead of reading REST: the one rule every Zero read uses. */
export function useZeroWait(zero: ConnectionSource | undefined): boolean {
  return useZeroConnectionWait(zero).wait;
}
