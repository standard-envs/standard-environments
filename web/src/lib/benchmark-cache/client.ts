import { benchmarkRead, leaderboardRead, type CacheCommand, type CacheEntry, type CacheReply, type WireResponse } from "./protocol";

const clients = new Set<BenchmarkCache>();

/** RPC owner for one tab; the shared worker owns storage and global request slots. */
export class BenchmarkCache {
  private sequence = 0;
  private closed = false;
  private pending = new Map<number, { resolve: (value: unknown) => void; reject: (error: Error) => void; timer: ReturnType<typeof setTimeout> }>();
  private port: MessagePort | Worker;
  private worker: SharedWorker | Worker;
  epoch = 0;
  hits = 0;

  /** Use a shared worker when available and a lock-coordinated dedicated worker otherwise. */
  constructor(readonly scope: string) {
    if (typeof SharedWorker !== "undefined") {
      const worker = new SharedWorker(new URL("./worker.ts", import.meta.url), { type: "module", name: "ge-benchmark-cache-v1" });
      this.worker = worker; this.port = worker.port; worker.port.start();
    } else {
      this.worker = new Worker(new URL("./worker.ts", import.meta.url), { type: "module" });
      this.port = this.worker;
    }
    clients.add(this);
    this.port.onmessage = (event: MessageEvent<CacheReply>) => {
      const pending = this.pending.get(event.data.id);
      if (!pending) return;
      clearTimeout(pending.timer); this.pending.delete(event.data.id);
      if (event.data.error) pending.reject(new Error(event.data.error));
      else pending.resolve(event.data.value);
    };
  }

  /** Send a bounded RPC, falling back at the caller when browser facilities fail. */
  async call<T>(message: Omit<CacheCommand, "id" | "scope">): Promise<T> {
    if (this.closed) throw new Error("Browser cache closed");
    const id = ++this.sequence;
    return new Promise<T>((resolve, reject) => {
      const timer = setTimeout(() => { this.pending.delete(id); reject(new Error(message.operation === "fetch" ? "Benchmark request timed out" : "Browser cache timed out")); }, message.operation === "fetch" ? 45_000 : 3_000);
      this.pending.set(id, { resolve: (value) => resolve(value as T), reject, timer });
      this.port.postMessage({ ...message, id, scope: this.scope });
    });
  }

  /** Open only the current identity's cache generation. */
  async open(): Promise<boolean> {
    const state = await this.call<{ epoch: number; changed: boolean }>({ operation: "open" });
    this.epoch = state.epoch;
    return state.changed;
  }

  /** Read persisted data while preserving its original freshness timestamp. */
  async get(key: string): Promise<CacheEntry | undefined> {
    const result = await this.call<CacheEntry | undefined>({ operation: "get", key });
    if (result) this.hits += 1;
    return result;
  }

  /** Persist only responses that began in the current invalidation generation. */
  async put(entry: CacheEntry): Promise<void> {
    await this.call({ operation: "put", entry });
  }

  /** Evict one entry when its generation is still current. */
  async delete(key: string, epoch = this.epoch): Promise<void> {
    await this.call({ operation: "delete", key, epoch });
  }

  /** Invalidate storage before allowing new reads to be persisted. */
  async clear(): Promise<void> {
    this.epoch = -1;
    this.epoch = (await this.call<{ epoch: number }>({ operation: "clear" })).epoch;
  }

  /** Adopt shared invalidation, advancing local generations when persistence is unavailable. */
  async synchronize(): Promise<void> {
    this.epoch = -1;
    this.epoch = (await this.call<{ epoch: number }>({ operation: "synchronize" })).epoch;
  }

  /** Read through the worker's cross-tab request coordinator. */
  async fetch(url: string, signal?: AbortSignal | null): Promise<Response> {
    signal?.throwIfAborted();
    const request = this.call<WireResponse>({ operation: "fetch", url: new URL(url, location.origin).href, referrer: location.href });
    const wire = await abortable(request, signal);
    return new Response(wire.body, { status: wire.status, statusText: wire.statusText, headers: wire.headers });
  }

  /** Release this tab's port without terminating another tab's shared worker. */
  close(): void {
    if (this.closed) return;
    this.closed = true; this.epoch = -1; clients.delete(this);
    for (const pending of this.pending.values()) { clearTimeout(pending.timer); pending.reject(new Error("Browser cache closed")); }
    this.pending.clear();
    if ("terminate" in this.worker) this.worker.terminate();
    else this.worker.port.close();
  }
}

/** Cancel one subscriber without canceling another tab's shared network read. */
async function abortable<T>(request: Promise<T>, signal?: AbortSignal | null): Promise<T> {
  if (!signal) return request;
  signal.throwIfAborted();
  return new Promise<T>((resolve, reject) => {
    const abort = () => reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
    signal.addEventListener("abort", abort, { once: true });
    void request.then(resolve, reject).finally(() => signal.removeEventListener("abort", abort));
  });
}

let active: BenchmarkCache | null = null;
let fallbackLeaderboard: Promise<unknown> = Promise.resolve();
let fallbackRunning = 0;
const fallbackQueue: (() => void)[] = [];

/** Bound requests in browsers without cross-tab locks. */
async function fallbackSlot(read: () => Promise<Response>): Promise<Response> {
  if (fallbackRunning >= 2) await new Promise<void>((resolve) => fallbackQueue.push(resolve));
  else fallbackRunning += 1;
  try { return await read(); }
  finally {
    const next = fallbackQueue.shift();
    if (next) next(); else fallbackRunning -= 1;
  }
}

/** Install the authenticated layout's coordinator without persisting any credentials. */
export function setBenchmarkCache(cache: BenchmarkCache | null): void { active = cache; }

/** Schedule benchmark reads while preserving existing Response/error parsing. */
export async function benchmarkFetch(url: string, init?: RequestInit): Promise<Response> {
  const path = url.startsWith("/api/ge") ? url.slice(7) : "";
  if (active && (init?.method ?? "GET") === "GET" && benchmarkRead(path)) {
    const cache = active;
    try { return await cache.fetch(url, init?.signal); }
    catch (error) {
      init?.signal?.throwIfAborted();
      if (!(error instanceof Error) || !error.message.startsWith("Browser cache")) throw error;
      cache.close(); if (active === cache) active = null;
    }
  }
  if ((init?.method ?? "GET") !== "GET" || !benchmarkRead(path)) return fetch(url, init);
  const read = () => { init?.signal?.throwIfAborted(); return abortable(fetch(url, init), init?.signal); };
  if (typeof navigator !== "undefined" && navigator.locks) {
    const slots = () => navigator.locks.request("ge-bench:network:0", { ifAvailable: true }, (lock) =>
      lock ? read() : navigator.locks.request("ge-bench:network:1", read));
    return leaderboardRead(path) ? navigator.locks.request("ge-bench:leaderboard", slots) : slots();
  }
  if (!leaderboardRead(path)) return fallbackSlot(read);
  const request = fallbackLeaderboard.then(() => fallbackSlot(read));
  fallbackLeaderboard = request.catch(() => {});
  return request;
}

/** Purge persisted results even when a browser cannot start the cache worker. */
async function clearStoredBenchmarks(): Promise<void> {
  if (typeof indexedDB === "undefined") return;
  /** Clear payloads and advance their generation in one transaction. */
  const purge = () => new Promise<void>((resolve, reject) => {
    const request = indexedDB.open("ge-benchmark-cache-v1", 1);
    request.onupgradeneeded = () => {
      for (const name of ["entries", "meta", "state"]) request.result.createObjectStore(name, { keyPath: "key" });
    };
    request.onerror = () => reject(request.error);
    request.onblocked = () => reject(new Error("Browser cache cleanup blocked"));
    request.onsuccess = () => {
      const database = request.result;
      try {
        const transaction = database.transaction(["entries", "meta", "state"], "readwrite");
        transaction.oncomplete = () => { database.close(); resolve(); };
        transaction.onerror = transaction.onabort = () => { database.close(); reject(transaction.error); };
        const state = transaction.objectStore("state");
        const current = state.get("current");
        current.onsuccess = () => {
          transaction.objectStore("entries").clear(); transaction.objectStore("meta").clear();
          state.put({ key: "current", scope: "", epoch: Number(current.result?.epoch ?? 0) + 1 });
        };
      } catch (error) { database.close(); reject(error); }
    };
  });
  if (typeof navigator !== "undefined" && navigator.locks) await navigator.locks.request("ge-bench:storage", purge);
  else await purge();
}

/** Erase stored benchmark data independently of provider startup or network fallback. */
export async function clearBenchmarkCache(): Promise<void> {
  active = null;
  for (const cache of clients) cache.close();
  let cleanup: BenchmarkCache | undefined;
  try {
    cleanup = new BenchmarkCache("");
    await cleanup.call({ operation: "logout" });
  } catch {
    await clearStoredBenchmarks();
  } finally {
    cleanup?.close();
    if (typeof BroadcastChannel !== "undefined") {
      const channel = new BroadcastChannel("ge-benchmark-cache-v1");
      channel.postMessage({ scope: "", identity: true, purge: true }); channel.close();
    }
  }
}
