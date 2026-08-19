import { z } from "zod";

const STORAGE_PREFIX = "ge.platform-run.v2.";
const scopeSchema = z.object({
  devUserId: z.string().min(1).max(256),
  taskId: z.string().min(1).max(256),
});
const valueSchema = z.object({
  version: z.literal(2),
  jobId: z.string().uuid(),
});

/** A collision-free key gives every principal/task scope an independent write. */
export function platformRunStorageKey(taskId: string, devUserId: string): string {
  const scope = scopeSchema.parse({ taskId, devUserId });
  return (
    STORAGE_PREFIX +
    `${encodeURIComponent(scope.devUserId)}:${encodeURIComponent(scope.taskId)}`
  );
}

export function readPlatformRunJobId(
  taskId: string,
  devUserId: string,
): string | undefined {
  if (typeof window === "undefined") return undefined;
  const key = platformRunStorageKey(taskId, devUserId);
  try {
    const raw = window.localStorage.getItem(key);
    if (raw === null) return undefined;
    const parsed = valueSchema.safeParse(JSON.parse(raw));
    if (parsed.success) return parsed.data.jobId;
    window.localStorage.removeItem(key);
  } catch {
    // A malformed value or unavailable browser storage is equivalent to no
    // remembered job. The authoritative GET still validates every stored id.
    try {
      window.localStorage.removeItem(key);
    } catch {
      // Storage-disabled mode is already fail-closed in memory.
    }
  }
  return undefined;
}

/** Observe other tabs, treating each event only as notice to reread current state. */
export function subscribePlatformRunJob(
  taskId: string,
  devUserId: string,
  listener: (jobId: string | undefined) => void,
): () => void {
  if (typeof window === "undefined") return () => undefined;
  const key = platformRunStorageKey(taskId, devUserId);
  const onStorage = (event: StorageEvent) => {
    if (
      (event.storageArea !== null && event.storageArea !== window.localStorage) ||
      (event.key !== null && event.key !== key)
    ) {
      return;
    }
    // Storage events are queued. Their payload can already be older than the
    // current value, so it is never data; the scoped key is the source read.
    listener(readPlatformRunJobId(taskId, devUserId));
  };
  window.addEventListener("storage", onStorage);
  try {
    // Close the read-then-subscribe race: after the listener is live, publish
    // the latest snapshot once. A write before this read is observed here; a
    // write after it is observed by `onStorage`.
    listener(readPlatformRunJobId(taskId, devUserId));
  } catch (error) {
    window.removeEventListener("storage", onStorage);
    throw error;
  }
  return () => window.removeEventListener("storage", onStorage);
}

export function rememberPlatformRunJob(
  taskId: string,
  devUserId: string,
  jobId: string,
): void {
  const key = platformRunStorageKey(taskId, devUserId);
  const value = valueSchema.parse({ version: 2, jobId });
  try {
    window.localStorage.setItem(key, JSON.stringify(value));
  } catch {
    // Private mode can disable storage; the shared query cache still preserves
    // the association for this page lifetime.
  }
}

export function forgetPlatformRunJob(
  taskId: string,
  devUserId: string,
  expectedJobId: string,
): boolean {
  if (typeof window === "undefined") return false;
  if (readPlatformRunJobId(taskId, devUserId) !== expectedJobId) return false;
  try {
    window.localStorage.removeItem(platformRunStorageKey(taskId, devUserId));
    return true;
  } catch {
    // The QueryClient is still cleared by the caller in storage-disabled mode.
    return false;
  }
}
