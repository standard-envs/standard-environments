import { benchmarkRead, leaderboardRead, type CacheCommand, type CacheEntry, type CacheReply, type WireResponse } from "./protocol";

import { eviction, type CacheMeta as Meta } from "./eviction";
type State = { scope: string; epoch: number };
const memory = new Map<string, CacheEntry>();
let state: State = { scope: "", epoch: 0 };
let database: Promise<IDBDatabase | null> | undefined;

/** Open the expendable cache without requiring persistent-storage permission. */
function db(): Promise<IDBDatabase | null> {
  return database ??= new Promise((resolve) => {
    try {
      const request = indexedDB.open("ge-benchmark-cache-v1", 1);
      request.onupgradeneeded = () => {
        for (const name of ["entries", "meta", "state"]) request.result.createObjectStore(name, { keyPath: "key" });
      };
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => resolve(null);
      request.onblocked = () => resolve(null);
    } catch { resolve(null); }
  });
}

/** Finish a transaction before acknowledging a cache mutation. */
function committed(transaction: IDBTransaction): Promise<void> {
  return new Promise((resolve, reject) => {
    transaction.oncomplete = () => resolve();
    transaction.onerror = transaction.onabort = () => reject(transaction.error);
  });
}

/** Read one record without scanning stored response payloads. */
function record<T>(database: IDBDatabase, store: string, key: string): Promise<T | undefined> {
  return new Promise((resolve, reject) => {
    const request = database.transaction(store).objectStore(store).get(key);
    request.onsuccess = () => resolve(request.result as T | undefined);
    request.onerror = () => reject(request.error);
  });
}

/** Coordinate the shared worker and dedicated-worker fallback across tabs. */
async function locked<T>(name: string, work: () => Promise<T>): Promise<T> {
  return navigator.locks ? navigator.locks.request(`ge-bench:${name}`, work) : work();
}

/** Read the current identity and invalidation generation. */
async function current(database: IDBDatabase | null): Promise<State> {
  return database ? (await record<State>(database, "state", "current")) ?? state : state;
}

/** Classify storage faults for network fallback without masking identity or generation checks. */
async function storageRead<T>(work: () => Promise<T>): Promise<T> {
  try { return await work(); }
  catch {
    console.warn("Benchmark cache storage read failed.");
    throw new Error("Browser cache unavailable");
  }
}

/** Discard every cached benchmark result on identity changes or invalidation. */
async function clear(database: IDBDatabase | null, scope: string): Promise<State> {
  const previous = await current(database);
  state = { scope, epoch: previous.epoch + 1 };
  memory.clear();
  if (database) {
    const tx = database.transaction(["entries", "meta", "state"], "readwrite");
    tx.objectStore("entries").clear(); tx.objectStore("meta").clear();
    tx.objectStore("state").put({ key: "current", ...state });
    await committed(tx);
  }
  return state;
}

/** Read a cached value only in the active identity and generation. */
async function read(key: string, scope: string): Promise<CacheEntry | undefined> {
  const database = await db();
  const active = await current(database);
  if (active.scope !== scope) return undefined;
  const entry = database ? await record<CacheEntry>(database, "entries", key) : memory.get(key);
  if (entry?.epoch !== active.epoch) return undefined;
  if (database && entry) {
    const meta = await record<Meta>(database, "meta", key);
    if (meta) {
      const tx = database.transaction("meta", "readwrite");
      tx.objectStore("meta").put({ ...meta, accessed: Date.now() });
      await committed(tx);
    }
  }
  return entry;
}

/** Store within the quota, evicting least recently used entries before writing. */
async function put(entry: CacheEntry, scope: string): Promise<void> {
  const database = await db();
  const active = await current(database);
  if (active.scope !== scope || active.epoch !== entry.epoch) return;
  const bytes = new TextEncoder().encode(JSON.stringify(entry)).byteLength;
  if (!database) {
    if (bytes <= 2_000_000) {
      if (memory.size >= 16) memory.delete(memory.keys().next().value!);
      memory.set(entry.key, entry);
    }
    return;
  }
  const metadata = await new Promise<Meta[]>((resolve, reject) => {
    const request = database.transaction("meta").objectStore("meta").getAll();
    request.onsuccess = () => resolve(request.result as Meta[]);
    request.onerror = () => reject(request.error);
  });
  const estimate = await navigator.storage?.estimate().catch(() => undefined);
  const victims = eviction(metadata, entry.key, bytes, estimate);
  if (!victims) return;
  const tx = database.transaction(["entries", "meta"], "readwrite");
  for (const key of victims) {
    tx.objectStore("entries").delete(key); tx.objectStore("meta").delete(key);
  }
  tx.objectStore("entries").put(entry);
  tx.objectStore("meta").put({ key: entry.key, bytes, accessed: Date.now() });
  try { await committed(tx); } catch { console.warn("Benchmark cache transaction failed."); }
}

/** Evict one persisted entry and its metadata only in the active identity and generation. */
async function remove(key: string, scope: string, epoch?: number): Promise<void> {
  const database = await db();
  const active = await current(database);
  if (active.scope !== scope || (epoch !== undefined && active.epoch !== epoch)) return;
  if (!database) {
    memory.delete(key);
    return;
  }
  const tx = database.transaction(["entries", "meta"], "readwrite");
  tx.objectStore("entries").delete(key);
  tx.objectStore("meta").delete(key);
  try { await committed(tx); } catch { console.warn("Benchmark cache transaction failed."); }
}

/** Hold at most two API slots across tabs, with one expensive leaderboard at a time. */
async function networkSlot<T>(url: string, work: () => Promise<T>): Promise<T> {
  const slots = async () => {
    if (!navigator.locks) return work();
    return navigator.locks.request("ge-bench:network:0", { ifAvailable: true }, (lock) =>
      lock ? work() : locked("network:1", work));
  };
  return leaderboardRead(url) ? locked("leaderboard", slots) : slots();
}

/** Share simultaneous network reads without reusing stale responses on manual refresh. */
async function fetchRead(command: CacheCommand): Promise<WireResponse> {
  const url = new URL(command.url!, location.origin);
  if (url.origin !== location.origin || !url.pathname.startsWith("/api/ge/") || !benchmarkRead(url.pathname.slice(7))) throw new Error("Unsupported cache request");
  const started = Date.now();
  return locked(`read:${command.scope}:${url.href}`, async () => {
    const key = `network:${url.href}`;
    const cached = await storageRead(() => locked("storage", () => read(key, command.scope)));
    if (cached && cached.updatedAt >= started) return cached.value as WireResponse;
    return networkSlot(url.href, async () => {
      const before = await storageRead(async () => current(await db()));
      if (before.scope !== command.scope) throw new Error("Benchmark identity changed");
      const response = await fetch(url, { credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(20_000), referrer: command.referrer });
      const value: WireResponse = { body: await response.text(), status: response.status, statusText: response.statusText, headers: [...response.headers.entries()] };
      return locked("storage", async () => {
        const active = await storageRead(async () => current(await db()));
        if (active.scope !== before.scope || active.epoch !== before.epoch) throw new Error("Benchmark cache changed during request");
        if (response.ok) {
          try { await put({ key, value, updatedAt: Date.now(), epoch: before.epoch }, command.scope); }
          catch { console.warn("Benchmark cache response persistence failed."); }
        }
        return value;
      });
    });
  });
}

/** Execute cache operations serially; network requests use their own bounded queue. */
async function dispatch(command: CacheCommand): Promise<unknown> {
  if (command.operation === "fetch") return fetchRead(command);
  return locked("storage", async () => {
    const database = await db();
    const active = await current(database);
    switch (command.operation) {
      case "open": return active.scope === command.scope ? { ...active, changed: false }
        : { ...await clear(database, command.scope), changed: true };
      case "clear": return active.scope === command.scope ? clear(database, command.scope) : active;
      case "synchronize": return !database && !("onconnect" in globalThis) && active.scope === command.scope ? clear(null, command.scope) : active;
      case "logout": return clear(database, "");
      case "get": return read(command.key!, command.scope);
      case "put": return put(command.entry!, command.scope);
      case "delete": return remove(command.key!, command.scope, command.epoch);
    }
  });
}

/** Attach one RPC port without retaining tab state in stored records. */
function attach(port: Pick<MessagePort, "postMessage" | "onmessage">): void {
  port.onmessage = (event: MessageEvent<CacheCommand>) => {
    const { id } = event.data;
    void dispatch(event.data).then(
      (value) => port.postMessage({ id, value } satisfies CacheReply),
      (error: unknown) => port.postMessage({ id, error: error instanceof Error ? error.message : "Browser cache unavailable" } satisfies CacheReply),
    );
  };
}

const worker = globalThis as unknown as { onconnect?: (event: MessageEvent) => void; onmessage: MessagePort["onmessage"]; postMessage: MessagePort["postMessage"] };
if ("onconnect" in globalThis) worker.onconnect = (event) => { const port = event.ports[0]; attach(port); port.start(); };
else attach(worker);
