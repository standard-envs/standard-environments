"use client";

import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { hashKey, useQueryClient, type Query, type QueryClient } from "@tanstack/react-query";
import { useIdentity } from "@/lib/identity";
import { getSnapshot } from "@/lib/identity-store";
import { adoptEarlyMintChannel, BENCHMARK_CHANNEL, cancelEarlyMint, earlyMintChanged, onAccountChange, viewerScope } from "@/lib/early-mint";
import { accessFailure, isPurged } from "@/lib/benchmark-query";
import { observeQueryCacheRefusals } from "@/lib/zero-revocation-gate";

const SessionStatus = createContext<"ready" | "identity-changed">("ready");

/** The retired store is deleted once per page load, even when the identity boundary remounts. */
let legacyStoreDeleted = false;

/** Read whether another tab changed the signed-in account. */
export function useBenchmarkSessionStatus() { return useContext(SessionStatus); }

/** Benchmark queries may contain private results even when they were not persisted. */
function benchmarkQuery(query: Query) {
  return (
    query.queryKey[0] === "datasets" ||
    query.queryKey[0] === "custom-benchmarks" ||
    query.queryKey[0] === "search-v2"
  );
}

/** The benchmark reads formerly shared across tabs, excluding comparison settings. */
function sharedBenchmarkKey(key: readonly unknown[]) {
  if (key.includes("model-groups")) return false;
  if (key[0] === "datasets" || key[0] === "search-v2") return true;
  if (key[0] !== "custom-benchmarks") return false;
  return key[2] === "list" || key.length === 3 || (key[3] === "leaderboard" && !key.includes("groups") && !key.includes("settings"));
}

/** Apply the shared-read test to a query-cache entry. */
function sharedBenchmarkQuery(query: Query) { return sharedBenchmarkKey(query.queryKey); }

/** The private benchmark a missing detail, member or comparison-group read belongs to. */
function missingBenchmark(key: readonly unknown[]): readonly unknown[] | undefined {
  if (key[0] !== "custom-benchmarks") return undefined;
  const detail = key.length === 3 && key[2] !== "list" && key[2] !== "shared";
  const onlyThisRead = key[3] === "leaderboard" && !key.includes("groups") && !key.includes("groups-summary") && !key.includes("model-groups") && !key.includes("settings");
  return detail || (key.length >= 4 && !onlyThisRead) ? key.slice(0, 3) : undefined;
}

/** Cancel and remove benchmark results for the current account. */
function clearQueries(client: QueryClient) {
  void client.cancelQueries({ predicate: benchmarkQuery });
  client.removeQueries({ predicate: benchmarkQuery });
}

/** Forward benchmark invalidations to other tabs without forwarding them back. */
function observeInvalidations(client: QueryClient, scope: string, channel?: BroadcastChannel) {
  const original = client.invalidateQueries;
  const observed: typeof client.invalidateQueries = (filters, options) => {
    const key = filters?.queryKey;
    const keyed = key && sharedBenchmarkKey(key) ? { queryKey: key, exact: filters?.exact } : undefined;
    const affects = !key || key.length === 0 || !!keyed || (!filters?.exact && key[0] === "custom-benchmarks" && key.length < 3);
    if (!affects) return original.call(client, filters, options);
    channel?.postMessage({ scope, key: keyed?.queryKey, exact: keyed?.exact });
    return client.cancelQueries({ ...filters, predicate: (query) => benchmarkQuery(query) && (!filters?.predicate || filters.predicate(query)) })
      .then(() => original.call(client, filters, { ...options, cancelRefetch: options?.cancelRefetch ?? false }));
  };
  client.invalidateQueries = observed;
  return {
    original,
    /** Restore the previous handler when the identity boundary closes. */
    stop: () => { if (client.invalidateQueries === observed) client.invalidateQueries = original; },
  };
}

/** Discard benchmark results and tell other tabs before signing out. */
export function clearBenchmarkSession(client: QueryClient) {
  cancelEarlyMint();
  clearQueries(client);
  if (typeof BroadcastChannel === "undefined") return;
  try {
    const channel = new BroadcastChannel(BENCHMARK_CHANNEL);
    try { channel.postMessage({ scope: "", identity: true, purge: true }); }
    finally { channel.close(); }
  } catch { console.warn("Could not announce benchmark sign-out to other tabs."); }
}

/** Block old-account content and clear in-flight and cached benchmark reads. */
export function BenchmarkSession({ children }: { children: ReactNode }) {
  const { identity, isDevelopment } = useIdentity();
  const scope = viewerScope(identity);
  const client = useQueryClient();
  const previous = useRef(scope);
  const [blocked, setBlocked] = useState(false);
  const [readyScope, setReadyScope] = useState(scope);

  useEffect(() => {
    if (legacyStoreDeleted || typeof indexedDB === "undefined") return;
    legacyStoreDeleted = true;
    try {
      const request = indexedDB.deleteDatabase("ge-benchmark-cache-v1");
      request.onerror = () => { legacyStoreDeleted = false; console.warn("Could not remove retired benchmark storage."); };
      request.onblocked = () => { legacyStoreDeleted = false; console.warn("A tab holds the retired benchmark storage open."); };
    }
    catch { console.warn("Could not remove retired benchmark storage."); }
  }, []);

  useEffect(() => {
    const local = getSnapshot();
    if (isDevelopment && (local.userId !== identity.userId || local.role !== identity.role || local.canReview !== identity.canReview)) return;
    // The document's early mint hands over its open channel, so no announcement falls between two channels.
    let channel: BroadcastChannel | undefined = adoptEarlyMintChannel();
    try { if (!channel && typeof BroadcastChannel !== "undefined") channel = new BroadcastChannel(BENCHMARK_CHANNEL); }
    catch { console.warn("Benchmark cross-tab messaging is unavailable."); }
    const invalidations = observeInvalidations(client, scope, channel);
    observeQueryCacheRefusals(client);
    /** Drop affected results, retaining a refusal marker for their existing readers. */
    const purge = async (missingQuery?: string, missingPrefix?: readonly unknown[]) => {
      const affected = (query: Query) => benchmarkQuery(query) && (missingPrefix
        ? hashKey(query.queryKey.slice(0, missingPrefix.length)) === hashKey(missingPrefix)
        : missingQuery === undefined || query.queryHash === missingQuery);
      /** Drop the affected rows now, then again after cancellation reverts its snapshot. */
      const clear = () => {
        for (const query of client.getQueryCache().findAll({ predicate: affected })) {
          // A server's own error stays; a stand-in is replaced, so its reader sees this purge after an earlier one.
          const answered = isPurged(query.state.error) ? null : query.state.error;
          query.setState({ data: undefined, dataUpdatedAt: 0, status: "error", error: answered ?? Object.assign(new Error(missingQuery ? "Benchmark result no longer exists. Refresh to check availability." : "Benchmark access changed. Refresh to check access."), { status: missingQuery ? 404 : 401, purged: true }) });
        }
      };
      clear();
      await client.cancelQueries({ predicate: affected });
      clear();
    };
    const unsubscribe = client.getQueryCache().subscribe((event) => {
      if (event.type !== "updated" || event.action.type !== "error" || !benchmarkQuery(event.query) || !accessFailure(event.action.error)) return;
      const missing = Number((event.action.error as { status: unknown }).status) === 404;
      const missingQuery = missing ? event.query.queryHash : undefined;
      const missingPrefix = missing ? missingBenchmark(event.query.queryKey) : undefined;
      void purge(missingQuery, missingPrefix);
      channel?.postMessage({ scope, purge: true, missingQuery, missingBenchmark: missingPrefix });
    });
    if (previous.current !== scope) { clearQueries(client); previous.current = scope; setBlocked(false); setReadyScope(scope); }
    /** Another account was announced before this mounted, or a mint named one: block as a message would. */
    const accountChanged = () => { clearQueries(client); setBlocked(true); };
    if (earlyMintChanged(scope)) accountChanged();
    const stopAccountChange = onAccountChange(accountChanged);
    if (channel) {
      channel.onmessage = (event) => {
        if (event.data?.identity && event.data.scope !== scope) { clearQueries(client); setBlocked(true); }
        else if (event.data?.scope === scope && event.data.purge) void purge(event.data.missingQuery, event.data.missingBenchmark);
        else if (event.data?.scope === scope && !event.data.identity) {
          const filters = { ...(event.data.key ? { queryKey: event.data.key, exact: event.data.exact } : {}), predicate: sharedBenchmarkQuery };
          void client.cancelQueries(filters).then(() => invalidations.original.call(client, filters, { cancelRefetch: false }));
        }
      };
      channel.postMessage({ scope, identity: true });
    }
    return () => { unsubscribe(); stopAccountChange(); invalidations.stop(); channel?.close(); };
  }, [client, scope, isDevelopment, identity.userId, identity.role, identity.canReview]);

  return <SessionStatus.Provider value={blocked || readyScope !== scope ? "identity-changed" : "ready"}>{children}</SessionStatus.Provider>;
}
