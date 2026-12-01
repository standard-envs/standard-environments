import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { CacheCommand, CacheReply } from "./protocol";

let commands: CacheCommand[];
let finishOpen: (() => void) | undefined;
let deferOpen = false;
let entries: Map<string, string>;
let broadcasts: unknown[];
let epoch = 3;

/** Model shared worker replies while retaining payloads across tab clients. */
class TestWorker {
  port = {
    onmessage: null as ((event: { data: CacheReply }) => void) | null,
    /** Mirror MessagePort startup. */
    start() {},
    /** Mirror MessagePort cleanup. */
    close() {},
    /** Apply worker commands and reply asynchronously. */
    postMessage: (command: CacheCommand) => {
      commands.push(command);
      /** Complete the pending worker RPC. */
      const reply = () => this.port.onmessage?.({ data: { id: command.id, value: { epoch, changed: false } } });
      if (command.operation === "open" && deferOpen) finishOpen = reply;
      else {
        if (command.operation === "logout") { entries.clear(); epoch += 1; }
        queueMicrotask(reply);
      }
    },
  };
}

beforeEach(() => {
  vi.resetModules(); commands = []; broadcasts = []; finishOpen = undefined; deferOpen = false;
  entries = new Map([["private", "Saved private scores"]]); epoch = 3;
  vi.stubGlobal("SharedWorker", TestWorker);
  vi.stubGlobal("BroadcastChannel", class {
    /** Capture the purge delivered to other tabs. */
    postMessage(message: unknown) { broadcasts.push(message); }
    /** Mirror BroadcastChannel cleanup. */
    close() {}
  });
});
afterEach(() => { vi.unstubAllGlobals(); });

it("clears persisted payloads when no provider client became active", async () => {
  const { clearBenchmarkCache } = await import("./client");
  await clearBenchmarkCache();
  expect(entries.size).toBe(0);
  expect(commands.map((command) => command.operation)).toEqual(["logout"]);
  expect(broadcasts).toContainEqual({ scope: "", identity: true, purge: true });
});

it("rejects a pending provider open and prevents its later writes after logout", async () => {
  const { BenchmarkCache, clearBenchmarkCache } = await import("./client");
  deferOpen = true;
  const cache = new BenchmarkCache("owner");
  const opening = cache.open();
  const rejected = expect(opening).rejects.toThrow("Browser cache closed");
  await clearBenchmarkCache();
  finishOpen!();
  await rejected;
  await expect(cache.put({ key: "private", value: "Late result", epoch: 3, updatedAt: Date.now() })).rejects.toThrow("Browser cache closed");
  expect(entries.size).toBe(0);
  expect(commands.map((command) => command.operation)).toEqual(["open", "logout"]);
});

it("names the asking page on a worker read", async () => {
  const { BenchmarkCache } = await import("./client");
  const cache = new BenchmarkCache("owner");
  await cache.open();
  await cache.fetch("/api/ge/datasets");
  expect(commands.at(-1)).toMatchObject({ operation: "fetch", url: `${location.origin}/api/ge/datasets`, referrer: location.href });
});

it("sends a generation-guarded delete command for a single cache key", async () => {
  const { BenchmarkCache } = await import("./client");
  const cache = new BenchmarkCache("owner");
  await cache.open();
  await cache.delete("snapshot-key");
  expect(commands.at(-1)).toMatchObject({ operation: "delete", key: "snapshot-key", epoch: 3 });
});

it("clears storage after the worker client fell back to direct network reads", async () => {
  const { BenchmarkCache, setBenchmarkCache, benchmarkFetch, clearBenchmarkCache } = await import("./client");
  const cache = new BenchmarkCache("owner");
  await cache.open(); setBenchmarkCache(cache);
  vi.spyOn(cache, "fetch").mockRejectedValue(new Error("Browser cache timed out"));
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("{}")));
  await benchmarkFetch("/api/ge/datasets");
  await clearBenchmarkCache();
  expect(entries.size).toBe(0);
  expect(commands.at(-1)?.operation).toBe("logout");
});

it("purges IndexedDB under the storage lock when workers cannot start", async () => {
  const { clearBenchmarkCache } = await import("./client");
  vi.stubGlobal("SharedWorker", class {
    /** Simulate browser worker construction failure. */
    constructor() { throw new Error("Worker unavailable"); }
  });
  const cleared: string[] = [];
  const saved: unknown[] = [];
  const database = {
    close: vi.fn(),
    transaction: vi.fn(() => {
      const transaction = {
        oncomplete: null as (() => void) | null,
        objectStore: (name: string) => ({
          clear: () => { cleared.push(name); entries.clear(); },
          put: (value: unknown) => { saved.push(value); queueMicrotask(() => transaction.oncomplete?.()); },
          get: () => {
            const request = { result: { scope: "owner", epoch: 3 }, onsuccess: null as (() => void) | null };
            queueMicrotask(() => request.onsuccess?.());
            return request;
          },
        }),
      };
      return transaction;
    }),
  };
  vi.stubGlobal("indexedDB", { open: () => {
    const request = { result: database, onsuccess: null as (() => void) | null };
    queueMicrotask(() => request.onsuccess?.());
    return request;
  } });
  const locks = { request: vi.fn((_name: string, work: () => Promise<void>) => work()) };
  const previous = navigator.locks;
  Object.defineProperty(navigator, "locks", { configurable: true, value: locks });
  try {
    await clearBenchmarkCache();
    expect(entries.size).toBe(0);
    expect(cleared).toEqual(["entries", "meta"]);
    expect(saved).toEqual([{ key: "current", scope: "", epoch: 4 }]);
    expect(locks.request).toHaveBeenCalledWith("ge-bench:storage", expect.any(Function));
    expect(database.close).toHaveBeenCalled();
    expect(broadcasts).toContainEqual({ scope: "", identity: true, purge: true });
  } finally { Object.defineProperty(navigator, "locks", { configurable: true, value: previous }); }
});

it("rejects cleanup promptly if IndexedDB cannot start its transaction", async () => {
  const { clearBenchmarkCache } = await import("./client");
  vi.stubGlobal("SharedWorker", class {
    /** Simulate browser worker construction failure. */
    constructor() { throw new Error("Worker unavailable"); }
  });
  const error = new DOMException("Database connection closed", "InvalidStateError");
  const database = { close: vi.fn(), transaction: vi.fn(() => { throw error; }) };
  vi.stubGlobal("indexedDB", { open: () => {
    const request = { result: database, onsuccess: null as (() => void) | null };
    queueMicrotask(() => request.onsuccess?.());
    return request;
  } });
  await expect(clearBenchmarkCache()).rejects.toBe(error);
  expect(database.close).toHaveBeenCalled();
  expect(broadcasts).toContainEqual({ scope: "", identity: true, purge: true });
});

it("does not duplicate queued worker reads or disable caching after a fetch deadline", async () => {
  vi.useFakeTimers();
  try {
    const { BenchmarkCache, setBenchmarkCache, benchmarkFetch } = await import("./client");
    const cache = new BenchmarkCache("owner");
    setBenchmarkCache(cache);
    const port = (cache as unknown as { port: { postMessage: (command: CacheCommand) => void } }).port;
    vi.spyOn(port, "postMessage").mockImplementation(() => {});
    const direct = vi.fn().mockResolvedValue(new Response("duplicate"));
    vi.stubGlobal("fetch", direct);
    const request = benchmarkFetch("/api/ge/datasets/apex/leaderboard");
    const rejected = expect(request).rejects.toThrow("Benchmark request timed out");
    await vi.advanceTimersByTimeAsync(45_000);
    await rejected;
    expect(direct).not.toHaveBeenCalled();
    const coordinated = vi.spyOn(cache, "fetch").mockResolvedValue(new Response("coordinated"));
    expect(await (await benchmarkFetch("/api/ge/datasets/apex/leaderboard")).text()).toBe("coordinated");
    expect(coordinated).toHaveBeenCalledTimes(1);
    cache.close(); setBenchmarkCache(null);
  } finally { vi.useRealTimers(); }
});
