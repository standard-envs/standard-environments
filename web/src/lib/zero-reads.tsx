"use client";

import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import type { Zero } from "@rocicorp/zero";

import { schema, type Schema } from "../../../services/zero/src/schema";
import { queries } from "../../../services/zero/src/queries";
import { API_BASE_URL } from "@/lib/api-base";
import { useIdentity } from "@/lib/identity";

const ZeroReadContext = createContext<Zero<Schema> | undefined>(undefined);

/** Mount an optional, memory-only metadata replica bound to the current verified identity. */
export function ZeroReadProvider({ children }: { children: ReactNode }) {
  const { identity } = useIdentity();
  const userId = identity.userId;
  const cacheURL = process.env.NEXT_PUBLIC_GE_ZERO_URL;
  const [connection, setConnection] = useState<{ userId: string; zero: Zero<Schema> }>();
  useEffect(() => {
    if (!cacheURL || !userId) return;
    let active = true;
    let zero: Zero<Schema> | undefined;
    let refresh: ReturnType<typeof setTimeout> | undefined;
    const controller = new AbortController();
    /** Refresh a dedicated sync credential through the server-owned authenticated bridge. */
    const connect = async () => {
      try {
        const response = await fetch(`${API_BASE_URL}/sync/token`, { method: "POST", cache: "no-store", signal: controller.signal });
        if (!response.ok) throw new Error("Metadata sync unavailable.");
        const payload: unknown = await response.json();
        if (!payload || typeof payload !== "object" || !("token" in payload) || typeof payload.token !== "string") throw new Error("Invalid metadata sync credential.");
        if (!active) return;
        if (zero) await zero.connection.connect({ auth: payload.token });
        else {
          const { Zero } = await import("@rocicorp/zero");
          if (!active) return;
          zero = new Zero({ schema, userID: userId, context: { userId }, auth: payload.token, cacheURL, kvStore: "mem" });
          setConnection({ userId, zero });
        }
        refresh = setTimeout(() => void connect(), 4 * 60_000);
      } catch {
        if (!active) return;
        setConnection(undefined);
        if (zero) await zero.close();
        zero = undefined;
        refresh = setTimeout(() => void connect(), 30_000);
      }
    };
    void connect();
    return () => {
      active = false;
      controller.abort();
      if (refresh) clearTimeout(refresh);
      if (zero) void zero.close();
    };
  }, [cacheURL, userId]);
  return <ZeroReadContext.Provider value={connection?.userId === userId ? connection.zero : undefined}>{children}</ZeroReadContext.Provider>;
}

/** Keep a narrow metadata subscription live while allowing an absent replica to use REST. */
export function useZeroTrialDisplay(trialId: string | undefined, artifactPath: string, enabled: boolean) {
  const zero = useContext(ZeroReadContext);
  const { identity } = useIdentity();
  const key = `${identity.userId}:${trialId ?? ""}:${artifactPath}`;
  const [snapshot, setSnapshot] = useState<{ zero: Zero<Schema>; key: string; row: unknown; revokedAt?: number }>();
  useEffect(() => {
    if (!zero || !enabled || !trialId) return;
    const view = zero.materialize(queries.trials.display({ trialId, artifactPath }), { ttl: 60 });
    let hadRow = false;
    let revokedAt: number | undefined;
    const unsubscribe = view.addListener((row) => {
      if (row) { hadRow = true; revokedAt = undefined; }
      else if (hadRow && revokedAt === undefined) revokedAt = Date.now();
      setSnapshot((previous) => ({ zero, key, row, revokedAt: row ? undefined : revokedAt ?? (previous?.key === key ? previous.revokedAt : undefined) }));
    });
    return () => { unsubscribe(); view.destroy(); };
  }, [zero, enabled, trialId, artifactPath, key]);
  if (enabled && snapshot?.key === key && snapshot.revokedAt !== undefined) return { zeroReadRevokedAt: snapshot.revokedAt };
  return enabled && zero && snapshot?.zero === zero && snapshot.key === key ? snapshot.row : undefined;
}

/** Observe immutable task revisions while fresh workspace capabilities continue to come from REST. */
export function useZeroTaskDisplay(taskId: string | undefined, enabled: boolean) {
  const zero = useContext(ZeroReadContext);
  const { identity } = useIdentity();
  const key = `${identity.userId}:${taskId ?? ""}`;
  const [snapshot, setSnapshot] = useState<{ zero: Zero<Schema>; key: string; row: unknown; revokedAt?: number }>();
  useEffect(() => {
    if (!zero || !enabled || !taskId) return;
    const view = zero.materialize(queries.tasks.display({ taskId }), { ttl: 60 });
    let hadRow = false;
    let revokedAt: number | undefined;
    const unsubscribe = view.addListener((row) => {
      if (row) { hadRow = true; revokedAt = undefined; }
      else if (hadRow && revokedAt === undefined) revokedAt = Date.now();
      setSnapshot((previous) => ({ zero, key, row, revokedAt: row ? undefined : revokedAt ?? (previous?.key === key ? previous.revokedAt : undefined) }));
    });
    return () => { unsubscribe(); view.destroy(); };
  }, [zero, enabled, taskId, key]);
  if (enabled && snapshot?.key === key && snapshot.revokedAt !== undefined) return { zeroReadRevokedAt: snapshot.revokedAt };
  return enabled && zero && snapshot?.zero === zero && snapshot.key === key ? snapshot.row : undefined;
}

/** Share named replica queries with the route's intent prefetch. */
export function useZeroReadClient() {
  return useContext(ZeroReadContext);
}

export { queries as zeroReadQueries };
