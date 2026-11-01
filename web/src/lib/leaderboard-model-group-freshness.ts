"use client";

import { useEffect, useMemo, useState } from "react";
import { type QueryClient, useQueryClient } from "@tanstack/react-query";
import { useZeroReadClient, zeroReadQueries } from "@/lib/zero-reads";

const waitingOwners = new Map<QueryClient, Map<string, number>>();
let fallbackTimer: ReturnType<typeof setInterval> | undefined;

/** Share one fallback interval across waiting model owners and query caches. */
function subscribeFallback(client: QueryClient, key: string) {
  let owners = waitingOwners.get(client);
  if (!owners) {
    owners = new Map();
    waitingOwners.set(client, owners);
  }
  owners.set(key, (owners.get(key) ?? 0) + 1);
  fallbackTimer ??= setInterval(/** Reconcile each waiting owner once per query cache. */ () => {
    for (const [ownerClient, ownerKeys] of waitingOwners) {
      for (const ownerKey of ownerKeys.keys()) void ownerClient.invalidateQueries({ queryKey: JSON.parse(ownerKey) });
    }
  }, 30_000);
  return /** Remove this subscription and stop the interval after the final waiter leaves. */ () => {
    const remaining = owners.get(key)! - 1;
    if (remaining) owners.set(key, remaining);
    else owners.delete(key);
    if (!owners.size) waitingOwners.delete(client);
    if (!waitingOwners.size) {
      clearInterval(fallbackTimer);
      fallbackTimer = undefined;
    }
  };
}

/** Reconcile one owner's model leaderboard on metadata changes, with a shared fallback while metadata is unavailable. */
export function useModelGroupFreshness(settingsId: string | null | undefined, ownerKey: readonly unknown[]) {
  const client = useQueryClient();
  const zero = useZeroReadClient();
  const key = JSON.stringify(ownerKey);
  const [connection, setConnection] = useState<{ zero: typeof zero; connected: boolean }>();
  const connected = !!zero && (connection?.zero === zero ? connection.connected : zero.connection.state.current.name === "connected");
  const subscription = useMemo(/** Require a fresh row after reconnecting or changing owner. */ () => ({ zero, connected, settingsId, key }), [zero, connected, settingsId, key]);
  const [metadata, setMetadata] = useState<{ subscription: object; ready: boolean }>();
  const ready = connected && metadata?.subscription === subscription && metadata.ready;
  useEffect(/** Observe replica connection changes without adding another timer. */ () => {
    const unsubscribe = zero?.connection.state.subscribe(/** Restore the batched fallback when the replica disconnects. */ (state) => setConnection({ zero, connected: state.name === "connected" }));
    return /** Remove the replica connection observer. */ () => unsubscribe?.();
  }, [zero]);
  useEffect(/** Invalidate all model pages and settings after one narrow owner metadata signal changes. */ () => {
    if (!zero || !connected || !settingsId) return;
    let active = true;
    let previous: string | undefined;
    const view = zero.materialize(zeroReadQueries.modelGroupSettings.get({ settingsId }), { ttl: 60 });
    const unsubscribe = view.addListener(/** Include dirty transitions and revocation alongside completed score updates. */ (row) => {
      if (!active) return;
      setMetadata({ subscription, ready: !!row && row.id === settingsId });
      const signature = JSON.stringify(row);
      if (previous !== signature) void client.invalidateQueries({ queryKey: JSON.parse(key) });
      previous = signature;
    });
    return /** Release the owner subscription when changing mode, audience or benchmark. */ () => { active = false; unsubscribe(); view.destroy(); };
  }, [client, connected, key, settingsId, subscription, zero]);
  useEffect(/** Add this owner to the shared fallback while metadata is unavailable. */ () => {
    if (ready) return;
    return subscribeFallback(client, key);
  }, [client, key, ready]);
}
