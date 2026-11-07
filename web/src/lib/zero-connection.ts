import { createContext, useContext } from "react";

/** Returned while a replica will answer and has not yet; a page waits instead of reading REST. */
export const ZERO_PENDING = "pending";

// True while a replica for this viewer is on its way (token fetch, first connect); `ZeroReadProvider` sets it.
export const ZeroReadStartingContext = createContext(false);

/** Whether a replica for this viewer is on its way, so a page waits for it instead of reading REST. */
export function useZeroReadStarting(): boolean {
  return useContext(ZeroReadStartingContext);
}

/** A replica connection state as Zero publishes it; `reason` is set once a connect attempt has failed. */
export type ZeroConnectionState = { readonly name: string; readonly reason?: unknown };

/** Whether the replica will answer: connected, loading its store, or on a first attempt not yet failed;
 *  an offline, refused, errored or closed client will not, so REST answers instead (Zero 1.11 states). */
export function zeroWillAnswer(state: ZeroConnectionState): boolean {
  return state.name === "connected" || state.name === "initializing" || (state.name === "connecting" && state.reason === undefined);
}
