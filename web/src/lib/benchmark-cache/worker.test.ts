import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { CacheCommand, CacheReply, CacheEntry, WireResponse } from "./protocol";

/** Model browser lock ownership and queuing independently of the worker scheduler. */
class Locks {
  private tails = new Map<string, Promise<unknown>>();
  /** Queue exclusive holders and return null for an unavailable nonblocking lock. */
  request(name: string, options: unknown, callback?: (lock: object | null) => unknown): Promise<unknown> {
    const fn = typeof options === "function" ? options as (lock: object | null) => unknown : callback!;
    const tail = this.tails.get(name);
    if (tail && typeof options === "object" && options && "ifAvailable" in options) return Promise.resolve(fn(null));
    const next = (tail ?? Promise.resolve()).then(() => fn({ name }));
    this.tails.set(name, next);
    void next.finally(() => { if (this.tails.get(name) === next) this.tails.delete(name); }).catch(() => {});
    return next;
  }
}
let send: <T>(operation: CacheCommand["operation"], extra?: Partial<CacheCommand>) => Promise<T>;

/** Start a fresh worker against the selected browser storage implementation. */
async function startWorker(storage?: unknown, shared = false) {
  vi.resetModules();
  vi.stubGlobal("indexedDB", storage);
  vi.stubGlobal("onconnect", null);
  if (!shared) Reflect.deleteProperty(globalThis, "onconnect");
  vi.stubGlobal("onmessage", null);
  Object.defineProperty(navigator, "locks", { configurable: true, value: new Locks() });
  let sequence = 0;
  const pending = new Map<number, { resolve: (value: unknown) => void; reject: (error: Error) => void }>();
  const port = {
    onmessage: null as ((event: { data: CacheCommand }) => void) | null,
    /** The simulated port is connected immediately. */
    start() {},
    /** Complete the matching RPC with the worker's reply. */
    postMessage(reply: CacheReply) {
      const entry = pending.get(reply.id)!;
      if (reply.error) entry.reject(new Error(reply.error)); else entry.resolve(reply.value);
      pending.delete(reply.id);
    },
  };
  vi.stubGlobal("postMessage", port.postMessage);
  await import("./worker");
  if (shared) (globalThis as unknown as { onconnect: (event: { ports: typeof port[] }) => void }).onconnect({ ports: [port] });
  else port.onmessage = (globalThis as unknown as { onmessage: typeof port.onmessage }).onmessage;
  send = <T,>(operation: CacheCommand["operation"], extra: Partial<CacheCommand> = {}) => new Promise<T>((resolve, reject) => {
    const id = ++sequence;
    pending.set(id, { resolve: (value) => resolve(value as T), reject });
    port.onmessage!({ data: { id, scope: "owner", operation, ...extra } });
  });
  await send("open");
}
beforeEach(() => startWorker());
afterEach(() => { vi.unstubAllGlobals(); Object.defineProperty(navigator, "locks", { configurable: true, value: undefined }); });

it("rejects writes from before invalidation and isolates identities", async () => {
  const { epoch } = await send<{ epoch: number }>("open");
  const entry: CacheEntry = { key: "scores", epoch, updatedAt: Date.now(), value: "private" };
  await send("put", { entry });
  expect(await send("get", { key: "scores" })).toEqual(entry);
  await send("clear");
  await send("put", { entry });
  expect(await send("get", { key: "scores" })).toBeUndefined();
  await send("open", { scope: "stranger" });
  expect(await send("get", { key: "scores" })).toBeUndefined();
});

it("deduplicates simultaneous requests while allowing an explicit later refresh", async () => {
  let finish!: () => void;
  const fetch = vi.fn(() => new Promise<Response>((resolve) => { finish = () => resolve(new Response('{"score":0.5}')); }));
  vi.stubGlobal("fetch", fetch);
  const url = `${location.origin}/api/ge/datasets/apex/leaderboard/snapshot`;
  const first = send<WireResponse>("fetch", { url });
  const second = send<WireResponse>("fetch", { url });
  await vi.waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
  finish();
  expect((await first).body).toBe('{"score":0.5}');
  expect((await second).body).toBe('{"score":0.5}');
  expect(fetch).toHaveBeenCalledTimes(1);
  vi.spyOn(Date, "now").mockReturnValue(Date.now() + 100);
  fetch.mockResolvedValue(new Response('{"score":0.8}'));
  expect((await send<WireResponse>("fetch", { url })).body).toBe('{"score":0.8}');
  expect(fetch).toHaveBeenCalledTimes(2);
});

it("bounds all benchmark network reads to two and leaderboard reads to one", async () => {
  let active = 0, maximum = 0, boards = 0, maximumBoards = 0;
  const finish: (() => void)[] = [];
  vi.stubGlobal("fetch", vi.fn((url: URL) => new Promise<Response>((resolve) => {
    active += 1; maximum = Math.max(maximum, active);
    const board = url.pathname.includes("leaderboard");
    if (board) { boards += 1; maximumBoards = Math.max(maximumBoards, boards); }
    finish.push(() => { active -= 1; if (board) boards -= 1; resolve(new Response("{}")); });
  })));
  const requests = ["datasets/a/leaderboard/snapshot", "datasets/b/leaderboard/snapshot", "datasets", "datasets/facets"].map((path) => send("fetch", { url: `${location.origin}/api/ge/${path}` }));
  for (let completed = 0; completed < 4; completed += 1) {
    await vi.waitFor(() => expect(finish.length).toBeGreaterThan(0));
    finish.shift()!();
  }
  await Promise.all(requests);
  expect(maximum).toBe(2);
  expect(maximumBoards).toBe(1);
});

it("sends the asking page as the fetch referrer, so the API log names the page and not the worker", async () => {
  const fetch = vi.fn().mockResolvedValue(new Response("{}"));
  vi.stubGlobal("fetch", fetch);
  const referrer = `${location.origin}/benchmarks?view=leaderboard`;
  await send("fetch", { url: `${location.origin}/api/ge/datasets`, referrer });
  expect(fetch).toHaveBeenCalledWith(expect.any(URL), expect.objectContaining({ referrer }));
});

it("does not cache rejected reads or accept arbitrary worker fetch URLs", async () => {
  const fetch = vi.fn().mockResolvedValue(new Response("Forbidden", { status: 403 }));
  vi.stubGlobal("fetch", fetch);
  const url = `${location.origin}/api/ge/datasets/apex`;
  expect((await send<WireResponse>("fetch", { url })).status).toBe(403);
  expect(await send("get", { key: `network:${url}` })).toBeUndefined();
  await expect(send("fetch", { url: "https://example.com/api/ge/datasets" })).rejects.toThrow("Unsupported");
  await expect(send("fetch", { url: `${location.origin}/api/ge/credentials` })).rejects.toThrow("Unsupported");
  expect(fetch).toHaveBeenCalledTimes(1);
});


it("reports identity changes only when opening a different cache scope", async () => {
  expect(await send("open")).toMatchObject({ scope: "owner", changed: false });
  expect(await send("open", { scope: "another account" })).toMatchObject({ scope: "another account", changed: true });
  expect(await send("open", { scope: "another account" })).toMatchObject({ changed: false });
});

it.each(["clear", "synchronize", "identity"])("rejects responses spanning a %s change", async (change) => {
  let finish!: () => void;
  const fetch = vi.fn(() => new Promise<Response>((resolve) => { finish = () => resolve(new Response('old scores')); }));
  vi.stubGlobal("fetch", fetch);
  const url = `${location.origin}/api/ge/datasets/apex/leaderboard/snapshot`;
  const request = send<WireResponse>("fetch", { url });
  const rejected = expect(request).rejects.toThrow("Benchmark cache changed");
  await vi.waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
  if (change === "clear" || change === "synchronize") await send(change);
  else await send("open", { scope: "another account" });
  finish();
  await rejected;
  expect(await send("get", { key: `network:${url}` })).toBeUndefined();
});

it("returns a successful response when persisting its cache entry fails", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response('fresh scores')));
  vi.stubGlobal("TextEncoder", class {
    /** Fail persistence before the cache transaction can commit. */
    encode() { throw new DOMException("Cache storage unavailable", "InvalidStateError"); }
  });
  const response = await send<WireResponse>("fetch", { url: `${location.origin}/api/ge/datasets/apex/leaderboard/snapshot` });
  expect(response.body).toBe("fresh scores");
  expect(response.status).toBe(200);
});

it("clears the active identity on logout even before the caller has opened it", async () => {
  const { epoch } = await send<{ epoch: number }>("open");
  await send("put", { entry: { key: "private", epoch, value: "scores", updatedAt: Date.now() } });
  await send("logout", { scope: "" });
  expect(await send("get", { key: "private" })).toBeUndefined();
  await expect(send("fetch", { url: `${location.origin}/api/ge/datasets/apex` })).rejects.toThrow("identity changed");
  await send("open");
  expect(await send("get", { key: "private" })).toBeUndefined();
});

/** Emulate asynchronous object-store requests and transaction completion for the worker contract. */
class TestDatabase {
  stores = new Map<string, Map<string, unknown>>();
  failReads = false;
  failDeleteTx = false;
  /** Create the stores requested by the version upgrade. */
  createObjectStore(name: string) { this.stores.set(name, new Map()); }
  /** Schedule requests before completing each transaction. */
  transaction() {
    let deleted = false;
    const tx = {
      oncomplete: null as (() => void) | null,
      onerror: null as (() => void) | null,
      onabort: null as (() => void) | null,
      error: null as Error | null,
      /** Resolve a named store and expose the IDB operations used by the worker. */
      objectStore: (name: string) => {
        const store = this.stores.get(name);
        if (!store) throw new Error(`Missing store ${name}`);
        /** Deliver the request result after handlers have been installed. */
        const request = (value: unknown) => {
          if (this.failReads) throw new Error("Database unavailable");
          const result = { result: structuredClone(value), onsuccess: null as (() => void) | null };
          queueMicrotask(() => result.onsuccess?.());
          return result;
        };
        return {
          get: (key: string) => request(store.get(key)),
          getAll: () => request([...store.values()]),
          put: (value: { key: string }) => store.set(value.key, structuredClone(value)),
          /** Track deletes and leave the store unchanged when simulating an aborted transaction. */
          delete: (key: string) => {
            deleted = true;
            if (!this.failDeleteTx) store.delete(key);
          },
          clear: () => store.clear(),
        };
      },
    };
    setTimeout(() => {
      if (deleted && this.failDeleteTx) {
        tx.error = new Error("Delete transaction aborted");
        tx.onabort?.();
        return;
      }
      tx.oncomplete?.();
    }, 0);
    return tx;
  }
  /** Deliver the upgrade before opening the same persistent database. */
  open() {
    const request = { result: this, onupgradeneeded: null as (() => void) | null, onsuccess: null as (() => void) | null };
    queueMicrotask(() => { if (this.stores.size === 0) request.onupgradeneeded?.(); request.onsuccess?.(); });
    return request;
  }
}

it("persists entries and generation changes across worker restarts", async () => {
  const database = new TestDatabase();
  await startWorker(database);
  expect([...database.stores.keys()]).toEqual(["entries", "meta", "state"]);
  const { epoch } = await send<{ epoch: number }>("open");
  const entry = { key: "saved", epoch, updatedAt: Date.now(), value: { score: 0.75 } };
  await send("put", { entry });
  await startWorker(database);
  expect(await send("get", { key: "saved" })).toEqual(entry);
  expect(await send("synchronize")).toMatchObject({ epoch });
  expect(await send("get", { key: "saved" })).toEqual(entry);
  const cleared = await send<{ epoch: number }>("clear");
  expect(cleared.epoch).toBe(epoch + 1);
  await startWorker(database);
  expect(await send("open")).toMatchObject({ epoch: cleared.epoch });
  expect(await send("get", { key: "saved" })).toBeUndefined();
});

it("classifies a failed persistent lookup for direct network fallback", async () => {
  const database = new TestDatabase();
  await startWorker(database);
  database.failReads = true;
  await expect(send("fetch", { url: `${location.origin}/api/ge/datasets/apex` })).rejects.toThrow("Browser cache unavailable");
});

it("adopts shared-worker invalidation without clearing another tab's fresh memory entry", async () => {
  await startWorker(undefined, true);
  const { epoch } = await send<{ epoch: number }>("clear");
  const entry = { key: "fresh", epoch, updatedAt: Date.now(), value: "After invalidation" };
  await send("put", { entry });
  expect(await send("synchronize")).toMatchObject({ epoch });
  expect(await send("get", { key: "fresh" })).toEqual(entry);
});

it("deletes one entry and its metadata in IndexedDB and memory while ignoring stale epochs", async () => {
  const database = new TestDatabase();
  await startWorker(database);
  const { epoch } = await send<{ epoch: number }>("open");
  const target = { key: "target", epoch, updatedAt: Date.now(), value: { score: 0.5 } };
  const keep = { key: "keep", epoch, updatedAt: Date.now(), value: { score: 0.9 } };
  await send("put", { entry: target });
  await send("put", { entry: keep });

  await send("delete", { key: "target", epoch: epoch - 1 });
  expect(await send("get", { key: "target" })).toEqual(target);

  await send("delete", { key: "target" });
  expect(await send("get", { key: "target" })).toEqual(target);

  await send("delete", { key: "target", epoch });
  expect(await send("get", { key: "target" })).toBeUndefined();
  expect(database.stores.get("entries")?.has("target")).toBe(false);
  expect(database.stores.get("meta")?.has("target")).toBe(false);
  expect(await send("get", { key: "keep" })).toEqual(keep);

  // Memory fallback behaves the same when IndexedDB is unavailable.
  await startWorker(undefined);
  const memoryState = await send<{ epoch: number }>("open");
  const memTarget = { key: "target", epoch: memoryState.epoch, updatedAt: Date.now(), value: "old" };
  const memKeep = { key: "keep", epoch: memoryState.epoch, updatedAt: Date.now(), value: "keep" };
  await send("put", { entry: memTarget });
  await send("put", { entry: memKeep });
  await send("delete", { key: "target", epoch: memoryState.epoch });
  expect(await send("get", { key: "target" })).toBeUndefined();
  expect(await send("get", { key: "keep" })).toEqual(memKeep);
});

it("rejects delete when the IndexedDB transaction aborts so callers do not trust an unevicted store", async () => {
  const database = new TestDatabase();
  await startWorker(database);
  const { epoch } = await send<{ epoch: number }>("open");
  const target = { key: "target", epoch, updatedAt: Date.now(), value: { score: 0.5 } };
  await send("put", { entry: target });
  database.failDeleteTx = true;
  await expect(send("delete", { key: "target", epoch })).rejects.toThrow("Delete transaction aborted");
});
