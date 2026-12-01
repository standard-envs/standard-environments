import { useEffect, useSyncExternalStore } from "react";

/** One write whose answer stays shown until the replica reflects it. */
export type PendingWrite<T> = {
  /** The answer applied to the rows currently shown. */
  readonly apply: (base: T) => T;
  /** Whether a replica answer already contains this write's commit. */
  readonly matches: (replica: unknown) => boolean;
  /** The row this write names; a later write for it replaces this one. */
  readonly subject?: string;
  /** What the write did, so a remove knows whether a connect preceded it. */
  readonly kind?: string;
  /** The order the caller started the request in, so a late answer cannot win. */
  readonly sequence?: number;
  /** Whether a replica answer different from the first one seen has moved past this write. */
  readonly supersedes?: (previous: unknown, replica: unknown) => boolean;
};

/** Why the override has to end (2026-12-01, STA-145): a write this replica never receives
 * would pin its answer. One shot per write, started at the answer and never re-armed. */
export const PENDING_WRITE_MS = 10_000;

const pending = new Map<string, PendingWrite<unknown>[]>();
const timers = new Map<PendingWrite<unknown>, ReturnType<typeof setTimeout>>();
const expired = new Map<string, PendingWrite<unknown>[]>();
const watermarks = new Map<string, Map<string, number>>();
const kinds = new Map<string, Map<string, string>>();
const expiryBaseline = new WeakMap<object, unknown>();
const confirmed = new Map<string, Map<string, boolean>>();
const listeners = new Set<() => void>();
const EMPTY: readonly PendingWrite<never>[] = [];
let nextSequence = 0;

/** The next request-start order for a write whose answer may race another. */
export function nextWriteSequence(): number {
  nextSequence += 1;
  return nextSequence;
}

/** Remember that the replica showed this add's subject, so a later remove can trust its absence. */
function confirmWrite(key: string, write: PendingWrite<unknown>): void {
  if (write.kind !== "add" || !write.subject) return;
  const held = confirmed.get(key) ?? new Map<string, boolean>();
  held.set(write.subject, true);
  confirmed.set(key, held);
}

/** Tell every hook that a pending or expired set changed. */
function emit(): void {
  for (const listener of listeners) listener();
}

/** Subscribe a hook to store changes; the returned function unsubscribes it. */
function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return /** Stop listening. */ () => { listeners.delete(listener); };
}

/** Keep one key's unmatched-expiry list, dropping the entry when it empties. */
function setExpired(key: string, list: PendingWrite<unknown>[]): void {
  if (list.length) expired.set(key, list); else expired.delete(key);
}

/** Drop a write and its one-shot timer; an expiry keeps it until the replica matches. */
function forget(key: string, write: PendingWrite<unknown>, expiredWrite = false): void {
  const list = pending.get(key);
  if (!list?.includes(write)) return;
  const left = list.filter(/** The writes other than this one. */ (each) => each !== write);
  if (left.length) pending.set(key, left); else pending.delete(key);
  const timer = timers.get(write);
  if (timer) clearTimeout(timer);
  timers.delete(write);
  if (expiredWrite) setExpired(key, [...(expired.get(key) ?? []), write]);
  emit();
}

/** Keep a write's answer until the replica matches it or its one shot ends; false when a
 * later-started request owns the subject. Starts at the answer; never re-armed. */
export function addPendingWrite<T>(key: string, write: PendingWrite<T>): boolean {
  const stored = write as PendingWrite<unknown>;
  const subject = stored.subject;
  const watermark = subject === undefined ? undefined : watermarks.get(key)?.get(subject);
  // A response that lost the race with a later-started write must not resurrect it, even
  // after the later write has matched or expired and left the pending list.
  if (watermark !== undefined && stored.sequence !== undefined && stored.sequence < watermark) return false;
  if (subject !== undefined && stored.sequence !== undefined) {
    const held = watermarks.get(key) ?? new Map<string, number>();
    held.set(subject, Math.max(watermark ?? 0, stored.sequence));
    watermarks.set(key, held);
  }
  if (subject !== undefined && stored.kind !== undefined) {
    const held = kinds.get(key) ?? new Map<string, string>();
    held.set(subject, stored.kind);
    kinds.set(key, held);
    if (stored.kind === "add") confirmed.get(key)?.delete(subject);
  }
  const kept = (pending.get(key) ?? []).filter(/** Drop the write this subject replaces. */ (old) => {
    if (!subject || old.subject !== subject) return true;
    const timer = timers.get(old);
    if (timer) clearTimeout(timer);
    timers.delete(old);
    return false;
  });
  // A newer write for the subject supersedes its own expired fallback; other subjects keep theirs.
  setExpired(key, (expired.get(key) ?? []).filter(/** An expired write for another subject. */ (old) => !subject || old.subject !== subject));
  pending.set(key, [...kept, stored]);
  timers.set(stored, setTimeout(/** End the write's one shot. */ () => forget(key, stored, true), PENDING_WRITE_MS));
  emit();
  return true;
}

/** The writes a hook should apply, in write order; a matched write leaves at the next render. */
export function usePendingWrites<T>(key: string, replica: unknown): readonly PendingWrite<T>[] {
  const list = useSyncExternalStore(
    subscribe,
    /** The current pending list for this key. */ () => (pending.get(key) ?? EMPTY) as readonly PendingWrite<T>[],
    /** No pending writes on the server. */ () => EMPTY as unknown as readonly PendingWrite<T>[],
  );
  useEffect(/** Drop a write once the replica shows its commit. */ () => {
    for (const write of list) {
      if (!write.matches(replica)) continue;
      confirmWrite(key, write as PendingWrite<unknown>);
      forget(key, write as PendingWrite<unknown>);
    }
  }, [key, replica, list]);
  return list;
}

/** The pending writes for a key, without a React subscription, for tests and debugging. */
export function pendingWrites<T>(key: string): readonly PendingWrite<T>[] {
  return (pending.get(key) ?? []) as PendingWrite<T>[];
}

/** The kind of the latest write for a subject, so a remove can tell whether a connect preceded it. */
export function lastWriteKind(key: string, subject: string): string | undefined {
  return kinds.get(key)?.get(subject);
}

/** Whether the replica already showed this subject's latest connect, so its absence is evidence. */
export function writeConfirmed(key: string, subject: string): boolean {
  return confirmed.get(key)?.get(subject) === true;
}

/** The expired writes for a key, without a React subscription, for tests and debugging. */
export function expiredWrites<T>(key: string): readonly PendingWrite<T>[] {
  return (expired.get(key) ?? []) as PendingWrite<T>[];
}

/** Drop pending and expired writes, all of them or one key's, with their timers and marks. */
export function clearPendingWrites(key?: string): void {
  const targets = key === undefined ? new Set([...pending.keys(), ...expired.keys()]) : new Set([key]);
  for (const target of targets) {
    for (const write of [...(pending.get(target) ?? []), ...(expired.get(target) ?? [])]) {
      const timer = timers.get(write);
      if (timer) clearTimeout(timer);
      timers.delete(write);
    }
    pending.delete(target);
    expired.delete(target);
    watermarks.delete(target);
    kinds.delete(target);
    confirmed.delete(target);
  }
  emit();
}

/** Whether an unmatched expired write still needs REST, until the replica shows its commit. */
export function useWriteExpired(key: string, replica: unknown): boolean {
  const list = useSyncExternalStore(
    subscribe,
    /** The expired writes for this key. */ () => (expired.get(key) ?? EMPTY) as readonly PendingWrite<unknown>[],
    /** No expired writes on the server. */ () => EMPTY as unknown as readonly PendingWrite<unknown>[],
  );
  useEffect(/** Drop each expired write the replica now confirms or a later replica answer supersedes. */ () => {
    const left = list.filter(/** An expired write still waiting for its commit. */ (write) => {
      if (write.matches(replica)) { confirmWrite(key, write); return false; }
      if (!expiryBaseline.has(write)) {
        if (replica === undefined) return true;
        expiryBaseline.set(write, replica);
        return !write.supersedes?.(undefined, replica);
      }
      return !write.supersedes?.(expiryBaseline.get(write), replica);
    });
    if (left.length !== list.length) { setExpired(key, left); emit(); }
  }, [key, list, replica]);
  return list.length > 0;
}

/** Apply every live write to the rows currently shown. */
export function applyPending<T>(base: T, writes: readonly PendingWrite<T>[]): T {
  return writes.reduce(/** Lay one write over the rows shown. */ (rows, write) => write.apply(rows), base);
}
