"use client";

import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { hashKey, useQuery, useQueryClient, type Query, type QueryClient, type UseQueryOptions, type UseQueryResult } from "@tanstack/react-query";
import { useIdentity } from "@/lib/identity";
import { getSnapshot } from "@/lib/identity-store";
import { BenchmarkCache, setBenchmarkCache } from "./client";
import { cacheableKey, FRESH_MS } from "./protocol";

const CacheContext = createContext<BenchmarkCache | null>(null);
type CacheStatus = "loading" | "ready" | "identity-changed";
const CacheStatusContext = createContext<CacheStatus>("ready");

/** Read the cache gate state without exposing stale identity-scoped data. */
export function useBenchmarkCacheStatus(): CacheStatus { return useContext(CacheStatusContext); }

/** The caller's own invalidation scope, as react-query understands it. */
type InvalidationScope = {
  queryKey?: readonly unknown[];
  exact?: boolean;
  predicate?: (query: Query<unknown, Error, unknown, readonly unknown[]>) => boolean;
  refetchType?: "active" | "inactive" | "all" | "none";
  type?: "all" | "active" | "inactive";
  stale?: boolean;
};

// Review findings (filters beyond the key) shown invalid: no caller passes predicate, refetchType,
// type or stale with a cacheable key, so queued and broadcast scopes carry only queryKey and exact.
/** The caller's scope when it names one cacheable query, else undefined for the whole pass. */
function keyedScope(filters?: InvalidationScope): InvalidationScope | undefined {
  const key = filters?.queryKey;
  return key !== undefined && key.length > 0 && cacheableKey(key) ? { ...filters } : undefined;
}

/** Observe invalidation requests that may target snapshots absent from the in-memory query cache. */
function observeInvalidation(client: QueryClient, invalidate: (filters?: InvalidationScope) => Promise<void>): () => void {
  const original = client.invalidateQueries;
  /** Route benchmark invalidations through persistence while retaining other query filters. */
  const observed: typeof client.invalidateQueries = (filters, options) => {
    const key = filters?.queryKey;
    // Predicate-only requests conservatively clear storage because matching snapshots may exist only in IndexedDB.
    const affectsBenchmarks = !key || key.length === 0 || cacheableKey(key) ||
      (!filters?.exact && key[0] === "custom-benchmarks" && key.length < 3);
    if (!affectsBenchmarks) return original.call(client, filters, options);
    const otherQueries = original.call(client, {
      ...filters,
      predicate: (query) => !cacheableKey(query.queryKey) && (!filters?.predicate || filters.predicate(query)),
    }, options);
    return Promise.all([invalidate(filters), otherQueries]).then(() => {});
  };
  client.invalidateQueries = observed;
  return () => { if (client.invalidateQueries === observed) client.invalidateQueries = original; };
}

/** Include nonpersistent private reads when clearing revoked or changed identities. */
function benchmarkKey(key: readonly unknown[]): boolean {
  return key[0] === "datasets" || key[0] === "custom-benchmarks";
}

/** The benchmark a 404 on this read shows missing: its own detail read, or an uncached read under it. */
function missingBenchmarkOf(key: readonly unknown[]): readonly unknown[] | undefined {
  if (key[0] !== "custom-benchmarks") return undefined;
  const detail = key.length === 3 && key[2] !== "list" && key[2] !== "shared";
  return detail || (key.length >= 4 && !cacheableKey(key)) ? key.slice(0, 3) : undefined;
}

/** Identify responses whose saved result must no longer be displayed. */
export function accessFailure(error: unknown): boolean {
  return !!error && typeof error === "object" && "status" in error && [401, 403, 404].includes(Number(error.status));
}

/** Return the paired completed snapshot hash when a dataset progress read answers Building. */
function pairedSnapshotHash(key: readonly unknown[]): string | undefined {
  if (key[0] === "datasets" && key[3] === "leaderboard" && key[4] === "progress") {
    return hashKey([...key.slice(0, 4), "snapshot"]);
  }
  return undefined;
}

/** Persist approved read models and broadcast invalidation after the verified identity is available. */
export function BenchmarkCacheProvider({ children, shell = false }: { children: ReactNode; shell?: boolean }) {
  const { identity, isDevelopment } = useIdentity();
  const client = useQueryClient();
  const scope = JSON.stringify([identity.userId, identity.role, identity.canReview]);
  const [identityChanged, setIdentityChanged] = useState(false);
  const [ready, setReady] = useState<{ scope: string; cache: BenchmarkCache | null }>();
  useEffect(() => {
    let alive = true;
    let identityBlocked = false;
    let cache: BenchmarkCache | null = null;
    let unsubscribe = () => {};
    let restoreInvalidation = () => {};
    let channel: BroadcastChannel | undefined;
    let invalidating = false;
    /** A pass that arrived mid-pass: the whole request, and each named scope with its own
     *  direction, so a remote one is never replayed as a local rebroadcast. */
    let pendingInvalidation: { whole: { local: boolean } | null; scopes: { scope: InvalidationScope; local: boolean }[] } | null = null;
    const generations = new Map<string, number>();
    /** Disable a failed persistence client while leaving authenticated in-memory queries usable. */
    const disableCache = () => {
      if (!alive || identityBlocked) return;
      console.warn("Benchmark browser cache unavailable; using memory cache.");
      cache?.close(); cache = null; setBenchmarkCache(null);
      if (alive && !identityBlocked) setReady({ scope, cache: null });
    };
    /** Fail closed as soon as another tab reports a different account. */
    const blockIdentity = () => {
      if (!alive || identityBlocked) return;
      identityBlocked = true;
      setBenchmarkCache(null);
      void client.cancelQueries({ predicate: /** Stop private benchmark reads. */ (query) => benchmarkKey(query.queryKey) });
      client.removeQueries({ predicate: /** Remove private benchmark results. */ (query) => benchmarkKey(query.queryKey) });
      cache?.close(); cache = null;
      setIdentityChanged(true);
    };
    /** Open verified identity storage and connect query and cross-tab events. */
    const setup = async () => {
      const local = getSnapshot();
      if (isDevelopment && (local.userId !== identity.userId || local.role !== identity.role || local.canReview !== identity.canReview)) return;
      channel = typeof BroadcastChannel !== "undefined" ? new BroadcastChannel("ge-benchmark-cache-v1") : undefined;
      if (channel) channel.onmessage = /** Block old-account content even while cache opening is pending. */ (event) => {
        if (event.data.identity && event.data.scope !== scope) blockIdentity();
      };
      let changed = false;
      if (typeof Worker !== "undefined" && navigator.locks) {
        try {
          cache = new BenchmarkCache(scope);
          changed = await cache.open();
        } catch { disableCache(); }
      }
      if (!alive || identityBlocked) { cache?.close(); return; }
      setIdentityChanged(false);
      setBenchmarkCache(cache);
      const originalInvalidate = client.invalidateQueries;
      /** Refresh stored and active benchmark results, announcing a local pass unless suppressed. */
      const invalidate = async (remote: boolean, filters?: InvalidationScope, announce = !remote) => {
        if (!alive || identityBlocked) return;
        const keyed = keyedScope(filters);
        if (invalidating) {
          const held = pendingInvalidation ?? { whole: null, scopes: [] };
          if (keyed === undefined) {
            // One whole pass covers every scope; a local request still has to broadcast.
            pendingInvalidation = { whole: { local: !remote || (held.whole?.local ?? false) }, scopes: held.scopes };
            return;
          }
          // Omitted `exact` and `exact: false` are the same prefix match, so they coalesce.
          // Review finding (exact and prefix scopes both replay) shown invalid: the one cacheable
          // exact caller's key is never invalidated as a prefix, and a shorter custom-benchmarks
          // prefix queues a whole pass, which replays no scope.
          const same = (other: InvalidationScope) => JSON.stringify({ ...other, exact: other.exact === true }) ===
            JSON.stringify({ ...keyed, exact: keyed.exact === true });
          const at = held.scopes.findIndex((entry) => same(entry.scope));
          pendingInvalidation = {
            whole: held.whole,
            scopes: at < 0
              ? [...held.scopes, { scope: keyed, local: !remote }]
              : held.scopes.map((entry, index) => (index === at ? { ...entry, local: entry.local || !remote } : entry)),
          };
          return;
        }
        invalidating = true;
        try {
          try { if (cache) { if (remote) await cache.synchronize(); else await cache.clear(); } }
          catch { disableCache(); }
          if (!alive || identityBlocked) return;
          // A local pass broadcasts even when this tab holds no matching read: another tab may.
          if (announce) channel?.postMessage({ scope, key: keyed?.queryKey, exact: keyed?.exact });
          if (keyed) {
            // Only the cacheable reads under the scope: the wrapper already routed the
            // non-cacheable ones, and a private read is not refetched by a live event.
            const scoped = {
              ...keyed,
              predicate: (query: Query<unknown, Error, unknown, readonly unknown[]>) =>
                cacheableKey(query.queryKey) && (!keyed.predicate || keyed.predicate(query)),
            };
            await client.cancelQueries(scoped);
            await originalInvalidate.call(client, scoped);
          } else {
            await client.cancelQueries({ predicate: (query) => cacheableKey(query.queryKey) });
            await originalInvalidate.call(client, { predicate: (query) => cacheableKey(query.queryKey) });
          }
        } finally {
          invalidating = false;
        }
        // Review finding (thrown refetch drops the queue) shown invalid: cancelQueries and
        // invalidateQueries without throwOnError swallow refetch errors, so nothing here rejects.
        const queued = pendingInvalidation;
        pendingInvalidation = null;
        if (!queued) return;
        // Review finding (object key parts compared by identity) shown invalid: only the dataset
        // leaderboard read queues a key with an object part, no queued key extends it, and every
        // broader key above it holds only strings.
        /** True when a narrower entry's reads are already inside a broader queued scope. */
        const covers = (broad: typeof queued.scopes[number], narrow: typeof queued.scopes[number]) =>
          broad !== narrow && broad.scope.exact !== true && narrow.scope.queryKey !== undefined &&
          broad.scope.queryKey !== undefined &&
          broad.scope.queryKey.length < narrow.scope.queryKey.length &&
          broad.scope.queryKey.every((part, index) => narrow.scope.queryKey![index] === part);
        // A queued whole pass already refetches every cacheable read, so replaying a scope it
        // covers would refetch that read twice.
        if (queued.whole) {
          const remote = !queued.whole.local;
          const locals = remote ? queued.scopes.filter((entry) => entry.local) : [];
          // A remote pass adopted the generation the other tab advanced before this tab's write, so
          // with a local key queued it clears instead, and its own re-reads persist in the newer one.
          const adopting = remote && locals.length === 0;
          await invalidate(adopting, undefined, !remote);
          if (!alive || identityBlocked) return;
          // Review finding (a peer read in flight is rejected) shown invalid as a defect: a clear is
          // required after this write, and it runs first so the pass's re-reads persist in the new one.
          // A remote pass announced nothing, so the local keys still have to reach the other tabs.
          for (const entry of locals) {
            if (!locals.some((other) => covers(other, entry)))
              channel?.postMessage({ scope, key: entry.scope.queryKey, exact: entry.scope.exact });
          }
          return;
        }
        for (const entry of queued.scopes) {
          // Only a local scope may absorb a local entry; a remote entry never needs a broadcast,
          // so a local key saved from a remote pass costs one refetch in this tab and none elsewhere.
          const absorbed = queued.scopes.some((other) =>
            covers(other, entry) && (other.local || !entry.local));
          if (!absorbed) await invalidate(!entry.local, entry.scope);
        }
      };
      /** Purge a missing result or benchmark, or all displayed results when authorization fails. */
      const purge = async (remote: boolean, missingQuery?: string, missingBenchmark?: readonly unknown[]) => {
        if (!alive || identityBlocked) return;
        try { if (cache) { if (remote) await cache.synchronize(); else await cache.clear(); } }
        catch { disableCache(); }
        if (!alive || identityBlocked) return;
        if (!remote) channel?.postMessage({ scope, purge: true, missingQuery, missingBenchmark });
        /** Keep comparison metadata and unrelated results visible after a resource-specific 404. */
        const affected = (query: { queryHash: string; queryKey: readonly unknown[] }) =>
          benchmarkKey(query.queryKey) && (missingBenchmark ? hashKey(query.queryKey.slice(0, missingBenchmark.length)) === hashKey(missingBenchmark)
            : missingQuery === undefined || query.queryHash === missingQuery);
        await client.cancelQueries({ predicate: affected });
        for (const query of client.getQueryCache().findAll({ predicate: affected })) {
          query.setState({ data: undefined, dataUpdatedAt: 0, status: "error",
            error: query.state.error ?? Object.assign(new Error(missingQuery ? "Benchmark result no longer exists. Refresh to check availability." : "Benchmark access changed. Refresh to check access."), { status: missingQuery ? 404 : 401, purged: true }) });
        }
      };
      if (channel) channel.onmessage = (event) => {
        if (event.data.identity) {
          if (event.data.scope !== scope) {
            blockIdentity();
          }
          return;
        }
        if (event.data.scope === scope) void (event.data.purge ? purge(true, event.data.missingQuery, event.data.missingBenchmark) : invalidate(true, event.data.key ? { queryKey: event.data.key, exact: event.data.exact } : undefined));
      };
      if (changed) channel?.postMessage({ scope, identity: true });
      restoreInvalidation = observeInvalidation(client, (filters) => invalidate(false, filters));
      unsubscribe = client.getQueryCache().subscribe((event) => {
        if (!alive || identityBlocked || event.type !== "updated") return;
        const { query, action } = event;
        if (action.type === "error" && accessFailure(action.error) && benchmarkKey(query.queryKey)) {
          query.setState({ data: undefined, dataUpdatedAt: 0 });
          const missing = Number((action.error as { status: unknown }).status) === 404;
          const missingBenchmark = missing ? missingBenchmarkOf(query.queryKey) : undefined;
          void purge(false, missing ? query.queryHash : undefined, missingBenchmark);
        }
        if (!cacheableKey(query.queryKey)) return;
        if (action.type === "fetch" && cache) generations.set(query.queryHash, cache.epoch);
        const building = typeof query.state.data === "object" && query.state.data !== null && "building" in query.state.data && (query.state.data as { building?: unknown }).building === true;
        if (action.type === "success" && cache && !action.manual && generations.get(query.queryHash) === cache.epoch) {
          if (building) {
            const targets = [query.queryHash];
            const paired = pairedSnapshotHash(query.queryKey);
            if (paired && paired !== query.queryHash) targets.push(paired);
            // Review finding (failed delete survives reload) shown invalid: calling `disableCache`
            // matches `invalidate`/`purge` (`provider.tsx:156,222`); IndexedDB is the only store, so
            // no second persistence layer exists when an IndexedDB write aborts, and `clear()` is avoided.
            for (const target of targets) {
              void cache.delete(target, cache.epoch).catch(disableCache);
            }
          } else {
            void cache.put({ key: query.queryHash, value: query.state.data, updatedAt: query.state.dataUpdatedAt, epoch: cache.epoch }).catch(() => { console.warn("Benchmark browser cache write failed."); });
          }
        }
      });
      setReady({ scope, cache });
    };
    void setup();
    return () => {
      alive = false; unsubscribe(); restoreInvalidation(); channel?.close(); setBenchmarkCache(null); cache?.close();
      client.removeQueries({ predicate: (query) => benchmarkKey(query.queryKey) });
    };
  }, [scope, client, isDevelopment, identity.userId, identity.role, identity.canReview]);
  if (!shell && identityChanged) return <div className="p-4"><p>Your account changed in another tab.</p><button type="button" onClick={() => window.location.reload()}>Reload</button></div>;
  if (!shell && ready?.scope !== scope) return <p className="p-4 text-muted">Loading benchmarks…</p>;
  const status: CacheStatus = identityChanged ? "identity-changed" : ready?.scope === scope ? "ready" : "loading";
  return <CacheStatusContext.Provider value={status}><CacheContext.Provider value={status === "ready" ? ready!.cache : null}>{children}</CacheContext.Provider></CacheStatusContext.Provider>;
}

/** Restore only the requested result, keeping the persistent cache out of main-thread memory. */
export function useBenchmarkQuery<T>(options: UseQueryOptions<T, Error, T, readonly unknown[]>): UseQueryResult<T, Error> {
  const cache = useContext(CacheContext);
  const client = useQueryClient();
  const key = hashKey(options.queryKey);
  const [restored, setRestored] = useState<string>();
  const identity = `${cache?.scope ?? "memory"}:${key}`;
  const eligible = cache !== null && cacheableKey(options.queryKey);
  useEffect(() => {
    if (!eligible || !cache) return;
    let alive = true;
    const generation = cache.epoch;
    const started = performance.now();
    void cache.get(key).then((entry) => {
      const current = client.getQueryState(options.queryKey);
      if (alive && entry && entry.epoch === generation && cache.epoch === generation && !current?.isInvalidated && (!current?.dataUpdatedAt || current.dataUpdatedAt < entry.updatedAt)) {
        client.setQueryData(options.queryKey, entry.value, { updatedAt: entry.updatedAt });
        requestAnimationFrame(() => {
          performance.clearMeasures("benchmark-cache-restore");
          performance.measure("benchmark-cache-restore", { start: started, end: performance.now() });
        });
      }
    }).catch(() => { console.warn("Benchmark browser cache restore failed."); }).finally(() => { if (alive) setRestored(identity); });
    return () => { alive = false; };
    // The stable query hash represents all query-key values.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cache, client, eligible, identity, key]);
  return useQuery({ ...(cache ? { staleTime: FRESH_MS, refetchOnWindowFocus: true } : {}), ...options,
    enabled: eligible && restored !== identity ? false : options.enabled });
}
