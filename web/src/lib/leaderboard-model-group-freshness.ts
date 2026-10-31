"use client";

import { useEffect, useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useZeroReadClient, zeroReadQueries } from "@/lib/zero-reads";

/** Reconcile one owner's whole model leaderboard on metadata changes, or one fallback timer without a replica. */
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
  useEffect(/** One owner-wide fallback reads all groups together while metadata is unavailable. */ () => {
    if (ready) return;
    const timer = setInterval(/** Reconcile settings and every mounted page together. */ () => void client.invalidateQueries({ queryKey: JSON.parse(key) }), 30_000);
    return /** Stop the batched fallback as soon as the view closes or metadata reconnects. */ () => clearInterval(timer);
  }, [client, key, ready]);
}
