import { useEffect, useSyncExternalStore } from "react";

/** One write whose answer stays shown until the replica reflects it. */
export type PendingWrite<T> = {
  /** The answer applied to the rows currently shown. */
  readonly apply: (base: T) => T;
  /** Whether a replica answer already contains this write's commit. */
  readonly matches: (replica: unknown) => boolean;
  /** The row this write names; a later write for it replaces this one. */
  readonly subject?: string;
};

/** Why the override has to end: a write this replica never receives (another deployment, a
 * lost commit, a long disconnect) would otherwise pin its answer forever. One shot per write,
 * started at the write's answer and never re-armed. */
export const PENDING_WRITE_MS = 10_000;

const pending = new Map<string, PendingWrite<unknown>[]>();
const timers = new Map<PendingWrite<unknown>, ReturnType<typeof setTimeout>>();
const listeners = new Set<() => void>();
const EMPTY: readonly PendingWrite<never>[] = [];

/** Tell every hook that the pending set changed. */
function emit(): void {
  for (const listener of listeners) listener();
}

/** Subscribe a hook to pending changes. */
function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

/** Drop a write and its one-shot timer. */
function forget(key: string, write: PendingWrite<unknown>): void {
  const list = pending.get(key);
  if (!list?.includes(write)) return;
  const left = list.filter((each) => each !== write);
  if (left.length) pending.set(key, left); else pending.delete(key);
  const timer = timers.get(write);
  if (timer) clearTimeout(timer);
  timers.delete(write);
  emit();
}

/** Keep a write's answer shown until the replica matches it or its one shot ends; the one
 * shot starts here, at the write's answer, and is never re-armed. */
export function addPendingWrite<T>(key: string, write: PendingWrite<T>): void {
  const stored = write as PendingWrite<unknown>;
  const kept = (pending.get(key) ?? []).filter((old) => {
    if (!write.subject || old.subject !== write.subject) return true;
    const timer = timers.get(old);
    if (timer) clearTimeout(timer);
    timers.delete(old);
    return false;
  });
  pending.set(key, [...kept, stored]);
  timers.set(stored, setTimeout(/** End the write's one shot. */ () => forget(key, stored), PENDING_WRITE_MS));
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
  for (const target of key === undefined ? [...pending.keys()] : [key]) {
    for (const write of pending.get(target) ?? []) {
      const timer = timers.get(write);
      if (timer) clearTimeout(timer);
      timers.delete(write);
    }
    pending.delete(target);
  }
  emit();
}

/** Apply every live write to the rows currently shown. */
export function applyPending<T>(base: T, writes: readonly PendingWrite<T>[]): T {
  return writes.reduce((rows, write) => write.apply(rows), base);
}
