import { createContext, useContext, useEffect, useState } from "react";

import { markConnected, type FallbackReason } from "./page-reads";

/** Returned while a replica will answer and has not yet; a page waits instead of reading REST. */
export const ZERO_PENDING = "pending";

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

/** Whether the replica will answer: connected, loading its store, or on a first attempt not yet failed;
 *  an offline, refused, errored or closed client will not, so REST answers instead (Zero 1.11 states). */
export function zeroWillAnswer(state: ZeroConnectionState): boolean {
  return state.name === "connected" || state.name === "initializing" || (state.name === "connecting" && state.reason === undefined);
}

/** The part of a Zero client a connection read uses. */
export type ConnectionSource = {
  readonly connection: { readonly state: { readonly current: ZeroConnectionState; subscribe(listener: (state: ZeroConnectionState) => void): () => void } };
};

/** The client's connection: whether it is connected, whether it will answer, and how many times it has connected. */
export function useZeroConnection(zero: ConnectionSource | undefined): { connected: boolean; answering: boolean; epoch: number } {
  const [seen, setSeen] = useState<{ zero: ConnectionSource; connected: boolean; answering: boolean; epoch: number }>();
  useEffect(() => {
    if (!zero) return undefined;
    /** Record a state, counting each move into "connected" as a new connection. */
    const apply = (state: ZeroConnectionState) => {
      if (state.name === "connected") markConnected();
      setSeen((previous) => {
        const same = previous?.zero === zero;
        const connected = state.name === "connected";
        const epoch = same ? previous.epoch : 0;
        return { zero, connected, answering: zeroWillAnswer(state), epoch: connected && !(same && previous.connected) ? epoch + 1 : epoch };
      });
    };
    apply(zero.connection.state.current);
    return zero.connection.state.subscribe(apply);
  }, [zero]);
  if (!zero) return { connected: false, answering: false, epoch: 0 };
  // Before the subscription lands, a client mid-start already says it will answer, so no REST read slips out.
  return seen?.zero === zero ? seen : { connected: false, answering: zeroWillAnswer(zero.connection.state.current), epoch: 0 };
}

/** The client's connection and whether a read waits for it, from one subscription: with no
 *  client a read waits while the provider starts one; with one, while it will answer. */
export function useZeroConnectionWait(zero: ConnectionSource | undefined): { connected: boolean; answering: boolean; epoch: number; wait: boolean } {
  const starting = useZeroReadStarting();
  const connection = useZeroConnection(zero);
  return { ...connection, wait: zero ? connection.answering : starting };
}

/** Whether a read waits for the replica instead of reading REST: the one rule every Zero read uses. */
export function useZeroWait(zero: ConnectionSource | undefined): boolean {
  return useZeroConnectionWait(zero).wait;
}
