import { useEffect, useRef, useSyncExternalStore } from "react";

/** One write whose answer stays shown until the replica reflects it. */
export type PendingWrite<T> = {
  /** The answer applied to the rows currently shown. */
  readonly apply: (base: T) => T;
  /** Whether a replica answer already contains this write's commit. */
  readonly matches: (replica: unknown) => boolean;
  /** The row this write names; a later write for it replaces this one. */
  readonly subject?: string;
  /** The order the caller started the request in, so a late answer cannot win. */
  readonly sequence?: number;
};

/** Why the override has to end: a write this replica never receives would pin its answer
 * forever. One shot per write, started at the answer and never re-armed. */
export const PENDING_WRITE_MS = 10_000;

const pending = new Map<string, PendingWrite<unknown>[]>();
const timers = new Map<PendingWrite<unknown>, ReturnType<typeof setTimeout>>();
const expired = new Set<string>();
const watermarks = new Map<string, Map<string, number>>();
const listeners = new Set<() => void>();
const EMPTY: readonly PendingWrite<never>[] = [];
let nextSequence = 0;

/** The next request-start order for a write whose answer may race another. */
export function nextWriteSequence(): number {
  nextSequence += 1;
  return nextSequence;
}

/** Tell every hook that the pending set changed. */
function emit(): void {
  for (const listener of listeners) listener();
}

/** Subscribe a hook to pending changes. */
function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

/** Drop a write and its one-shot timer; an expiry also asks the hooks for REST. */
function forget(key: string, write: PendingWrite<unknown>, expiredWrite = false): void {
  const list = pending.get(key);
  if (!list?.includes(write)) return;
  const left = list.filter((each) => each !== write);
  if (left.length) pending.set(key, left); else pending.delete(key);
  const timer = timers.get(write);
  if (timer) clearTimeout(timer);
  timers.delete(write);
  if (expiredWrite) expired.add(key);
  emit();
}

/** Keep a write's answer shown until the replica matches it or its one shot ends; the one
 * shot starts here, at the write's answer, and is never re-armed. */
export function addPendingWrite<T>(key: string, write: PendingWrite<T>): void {
  const stored = write as PendingWrite<unknown>;
  const subject = stored.subject;
  const watermark = subject === undefined ? undefined : watermarks.get(key)?.get(subject);
  // A response that lost the race with a later-started write must not resurrect it, even
  // after the later write has matched or expired and left the pending list.
  if (watermark !== undefined && stored.sequence !== undefined && stored.sequence < watermark) return;
  if (subject !== undefined && stored.sequence !== undefined) {
    const held = watermarks.get(key) ?? new Map<string, number>();
    held.set(subject, Math.max(watermark ?? 0, stored.sequence));
    watermarks.set(key, held);
  }
  const kept = (pending.get(key) ?? []).filter((old) => {
    if (!subject || old.subject !== subject) return true;
    const timer = timers.get(old);
    if (timer) clearTimeout(timer);
    timers.delete(old);
    return false;
  });
  pending.set(key, [...kept, stored]);
  timers.set(stored, setTimeout(/** End the write's one shot. */ () => forget(key, stored, true), PENDING_WRITE_MS));
  emit();
}

/** The writes a hook should apply, in write order; a matched write leaves at the next render. */
export function usePendingWrites<T>(key: string, replica: unknown): readonly PendingWrite<T>[] {
  const list = useSyncExternalStore(
    subscribe,
    () => (pending.get(key) ?? EMPTY) as readonly PendingWrite<T>[],
    () => EMPTY as unknown as readonly PendingWrite<T>[],
  );
  useEffect(/** Drop a write once the replica shows its commit. */ () => {
    for (const write of list) if (write.matches(replica)) forget(key, write as PendingWrite<unknown>);
  }, [key, replica, list]);
  return list;
}

/** The pending writes for a key, without a React subscription, for tests and debugging. */
export function pendingWrites<T>(key: string): readonly PendingWrite<T>[] {
  return (pending.get(key) ?? []) as PendingWrite<T>[];
}

/** Drop pending writes, all of them or one key's, with their timers; tests use this between cases. */
export function clearPendingWrites(key?: string): void {
  const targets = key === undefined ? new Set([...pending.keys(), ...expired]) : new Set([key]);
  for (const target of targets) {
    for (const write of pending.get(target) ?? []) {
      const timer = timers.get(write);
      if (timer) clearTimeout(timer);
      timers.delete(write);
    }
    pending.delete(target);
    expired.delete(target);
    watermarks.delete(target);
  }
  emit();
}

/** Whether a write expired before the replica showed it, so the read should ask REST. */
export function useWriteExpired(key: string, replica: unknown): boolean {
  useSyncExternalStore(subscribe, () => expired.has(key), () => false);
  const atExpiry = useRef<unknown>(undefined);
  const seen = useRef(false);
  const isExpired = expired.has(key);
  useEffect(/** Clear the fallback once the replica changes after the expiry. */ () => {
    if (!isExpired) { atExpiry.current = undefined; seen.current = false; return; }
    if (!seen.current) { atExpiry.current = replica; seen.current = true; return; }
    if (replica !== atExpiry.current) { expired.delete(key); emit(); }
  }, [isExpired, replica, key]);
  return isExpired;
}

/** Apply every live write to the rows currently shown. */
export function applyPending<T>(base: T, writes: readonly PendingWrite<T>[]): T {
  return writes.reduce((rows, write) => write.apply(rows), base);
}
