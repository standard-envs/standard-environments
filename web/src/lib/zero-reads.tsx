"use client";

import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react";
import type { Zero } from "@rocicorp/zero";

import { schema, type Schema } from "../../../services/zero/src/schema";
import { ANALYSIS_FILE_PAGE, queries } from "../../../services/zero/src/queries";
import type { BoardPart } from "@/data/analyze-board";
import { API_BASE_URL } from "@/lib/api-base";
import { useIdentity } from "@/lib/identity";

const ZeroReadContext = createContext<Zero<Schema> | undefined>(undefined);
const ZeroReadRevocationContext = createContext<number | undefined>(undefined);
const ZeroReadInvalidationContext = createContext<(client: Zero<Schema>) => void>(() => {});

/** Mount an optional, memory-only metadata replica bound to the current verified identity. */
export function ZeroReadProvider({ children }: { children: ReactNode }) {
  const { identity } = useIdentity();
  const userId = identity.userId;
  const cacheURL = process.env.NEXT_PUBLIC_GE_ZERO_URL;
  const [connection, setConnection] = useState<{ generation: number; userId?: string; zero?: Zero<Schema>; revokedAt?: number }>({ generation: 0 });
  const generation = connection.generation;
  const revokedAt = connection.userId === userId ? connection.revokedAt : undefined;
  /** Reject only the currently mounted client, then reauthorize a newly constructed replica. */
  const invalidate = useCallback((client: Zero<Schema>) => {
    const now = Date.now();
    setConnection((current) => current.zero === client
      ? { generation: current.generation + 1, userId: current.userId, revokedAt: now } : current);
  }, []);
  useEffect(() => {
    if (!cacheURL || !userId) return;
    let active = true;
    let zero: Zero<Schema> | undefined;
    let refresh: ReturnType<typeof setTimeout> | undefined;
    // A skew bumps this, so a connect() still awaiting its token stops instead of racing the retry.
    let attempt = 0;
    const controller = new AbortController();
    /** A schema or protocol skew drops the replica for REST and retries later; it never reloads the page. */
    const skewed = (client: Zero<Schema>) => {
      if (!active || zero !== client) return;
      zero = undefined;
      attempt += 1;
      if (refresh) clearTimeout(refresh);
      // Functional, so an invalidate queued in the same batch keeps its newer revocation.
      setConnection((current) => current.zero === client ? { ...current, zero: undefined } : current);
      void client.close();
      refresh = setTimeout(() => void connect(), 30_000);
    };
    /** Refresh a dedicated sync credential through the server-owned authenticated bridge. */
    const connect = async () => {
      const mine = attempt;
      /** False once this effect ends or a skew has started a newer attempt. */
      const current = () => active && mine === attempt;
      try {
        const response = await fetch(`${API_BASE_URL}/sync/token`, { method: "POST", cache: "no-store", signal: controller.signal });
        if (!response.ok) throw new Error("Metadata sync unavailable.");
        const payload: unknown = await response.json();
        if (!payload || typeof payload !== "object" || !("token" in payload) || typeof payload.token !== "string") throw new Error("Invalid metadata sync credential.");
        if (!current()) return;
        if (zero) await zero.connection.connect({ auth: payload.token });
        else {
          const { Zero } = await import("@rocicorp/zero");
          if (!current()) return;
          const created: Zero<Schema> = new Zero({ schema, userID: userId, context: { userId }, auth: payload.token, cacheURL, kvStore: "mem", onUpdateNeeded: () => skewed(created) });
          zero = created;
          setConnection({ generation, userId, zero, revokedAt });
        }
        if (!current()) return;
        refresh = setTimeout(() => void connect(), 4 * 60_000);
      } catch {
        if (!current()) return;
        setConnection({ generation, userId, revokedAt });
        if (zero) await zero.close();
        zero = undefined;
        refresh = setTimeout(() => void connect(), 30_000);
      }
    };
    if (revokedAt !== undefined) refresh = setTimeout(() => void connect(), 30_000);
    else void connect();
    return () => {
      active = false;
      controller.abort();
      if (refresh) clearTimeout(refresh);
      if (zero) void zero.close();
    };
  }, [cacheURL, userId, generation, revokedAt]);
  return <ZeroReadInvalidationContext.Provider value={invalidate}><ZeroReadRevocationContext.Provider value={revokedAt}>
    <ZeroReadContext.Provider value={connection.userId === userId ? connection.zero : undefined}>{children}</ZeroReadContext.Provider>
  </ZeroReadRevocationContext.Provider></ZeroReadInvalidationContext.Provider>;
}

type DisplayView = { addListener(listener: (row: unknown) => void): () => void; destroy(): void };

/** Bind display snapshots and revocation markers to one identity, resource, and replica lifecycle. */
function useZeroDisplay(resourceKey: string | undefined, materialize: (zero: Zero<Schema>) => DisplayView, enabled: boolean) {
  const zero = useContext(ZeroReadContext);
  const providerRevokedAt = useContext(ZeroReadRevocationContext);
  const { identity } = useIdentity();
  const key = JSON.stringify([identity.userId, resourceKey]);
  const [snapshot, setSnapshot] = useState<{ zero: Zero<Schema>; key: string; row: unknown; revokedAt?: number; providerRevokedAt?: number }>();
  useEffect(() => {
    if (!zero || !enabled || !resourceKey) return;
    const view = materialize(zero);
    let active = true;
    let hadRow = false;
    let revokedAt: number | undefined;
    const unsubscribe = view.addListener((row) => {
      if (!active) return;
      if (row) { hadRow = true; revokedAt = undefined; }
      else if (hadRow && revokedAt === undefined) revokedAt = Date.now();
      setSnapshot((previous) => ({ zero, key, row, providerRevokedAt, revokedAt: row ? undefined : revokedAt ?? (previous?.key === key ? previous.revokedAt : undefined) }));
    });
    return () => { active = false; unsubscribe(); view.destroy(); };
  }, [zero, enabled, resourceKey, materialize, key, providerRevokedAt]);
  if (enabled && providerRevokedAt !== undefined && (!zero || snapshot?.zero !== zero || snapshot.key !== key || !snapshot.row || snapshot.providerRevokedAt !== providerRevokedAt)) return { zeroReadRevokedAt: providerRevokedAt };
  if (enabled && snapshot?.key === key && snapshot.revokedAt !== undefined) return { zeroReadRevokedAt: snapshot.revokedAt };
  return enabled && zero && snapshot?.zero === zero && snapshot.key === key ? snapshot.row : undefined;
}

/** Keep a narrow metadata subscription live while allowing an absent replica to use REST. */
export function useZeroTrialDisplay(trialId: string | undefined, artifactPath: string, enabled: boolean) {
  const materialize = useCallback((zero: Zero<Schema>) => zero.materialize(queries.trials.display({ trialId: trialId as string, artifactPath }), { ttl: 60 }), [trialId, artifactPath]);
  return useZeroDisplay(trialId ? JSON.stringify([trialId, artifactPath]) : undefined, materialize, enabled);
}

/** Observe immutable task revisions while fresh workspace capabilities continue to come from REST. */
export function useZeroTaskDisplay(taskId: string | undefined, enabled: boolean) {
  const materialize = useCallback((zero: Zero<Schema>) => zero.materialize(queries.tasks.display({ taskId: taskId as string }), { ttl: 60 }), [taskId]);
  return useZeroDisplay(taskId, materialize, enabled);
}

/** One replicated file row of an analysis. */
export type ZeroAnalysisFile = { path: string; digest: string; sizeBytes: number };
type FileView = { addListener(listener: (rows: unknown, resultType: string) => void): () => void; destroy(): void };

/** Every file of an analysis, walked a replica page at a time; undefined until each page is
 *  complete, and a revocation marker once rows it had are taken away, so REST answers instead. */
export function useZeroAnalysisFiles(analysisId: string | undefined, enabled: boolean): ZeroAnalysisFile[] | { zeroReadRevokedAt: number } | undefined {
  const zero = useContext(ZeroReadContext);
  const providerRevokedAt = useContext(ZeroReadRevocationContext);
  const [walk, setWalk] = useState<{ zero: Zero<Schema>; analysisId: string; files?: ZeroAnalysisFile[]; revokedAt?: number }>();
  useEffect(() => {
    if (!zero || !enabled || !analysisId) return;
    let active = true;
    let seen = false;
    const views: FileView[] = [];
    const cursors: (string | undefined)[] = [];
    const pages: { rows: ZeroAnalysisFile[]; complete: boolean }[] = [];
    /** Watch the page after *after*; a full page opens the one after it. */
    const open = (after?: string) => {
      const index = views.length;
      const view = zero.materialize(queries.analyses.files({ analysisId, ...(after === undefined ? {} : { after }) }), { ttl: 60 }) as FileView;
      views.push(view);
      cursors.push(after);
      view.addListener((rows, resultType) => {
        if (!active || views[index] !== view) return;
        const files = [...(rows as Iterable<ZeroAnalysisFile>)].map(({ path, digest, sizeBytes }) => ({ path, digest, sizeBytes }));
        pages[index] = { rows: files, complete: resultType === "complete" };
        if (pages[index].complete) {
          // A changed page moves the cursor its successors were opened from: reopen them from it.
          const next = files.length === ANALYSIS_FILE_PAGE ? files[files.length - 1].path : undefined;
          if (views.length > index + 1 && cursors[index + 1] !== next) {
            for (const stale of views.splice(index + 1)) stale.destroy();
            cursors.splice(index + 1);
            pages.splice(index + 1);
          }
          if (next !== undefined && views.length === index + 1) open(next);
        }
        const done = pages.length === views.length && pages.every((page) => page?.complete) && pages[pages.length - 1].rows.length < ANALYSIS_FILE_PAGE;
        const all = pages.flatMap((page) => page?.rows ?? []);
        if (all.length) seen = true;
        if (seen && done && !all.length) setWalk({ zero, analysisId, revokedAt: Date.now() });
        else setWalk({ zero, analysisId, files: done ? all : undefined });
      });
    };
    open();
    return () => { active = false; for (const view of views) view.destroy(); };
  }, [zero, enabled, analysisId]);
  if (!enabled) return undefined;
  // Review (#1141), shown invalid: the provider sets revokedAt only while dropping the
  // rejected client (invalidate, failed refresh), so `!zero` answers with the marker, and
  // a completed walk under a set revokedAt comes from the reauthorized client.
  if (providerRevokedAt !== undefined && (!zero || walk?.zero !== zero || !walk.files)) return { zeroReadRevokedAt: providerRevokedAt };
  if (!zero || walk?.zero !== zero || walk.analysisId !== analysisId) return undefined;
  return walk.revokedAt !== undefined ? { zeroReadRevokedAt: walk.revokedAt } : walk.files;
}

/** Every part of one stored Analyze board through the replica: undefined until they arrive, and a
 *  revocation marker once parts it had are taken away. A first "complete" with no rows only means the
 *  grant has not replicated yet (measured on a cold start), so it stays undefined. */
export function useZeroBoardParts(boardId: string | undefined, enabled: boolean): BoardPart[] | { zeroReadRevokedAt: number } | undefined {
  const zero = useContext(ZeroReadContext);
  const providerRevokedAt = useContext(ZeroReadRevocationContext);
  const [read, setRead] = useState<{ zero: Zero<Schema>; boardId: string; parts?: BoardPart[]; revokedAt?: number }>();
  useEffect(() => {
    if (!zero || !enabled || !boardId) return;
    let active = true;
    let seen = false;
    const view = zero.materialize(queries.analyzeBoards.parts({ boardId }), { ttl: 60 }) as FileView;
    view.addListener((rows, resultType) => {
      if (!active) return;
      const parts = [...(rows as Iterable<BoardPart>)].map(({ part, digest, content }) => ({ part, digest, content }));
      if (parts.length) seen = true;
      if (seen && !parts.length) setRead({ zero, boardId, revokedAt: Date.now() });
      else setRead({ zero, boardId, parts: resultType === "complete" && parts.length ? parts : undefined });
    });
    return () => { active = false; view.destroy(); };
  }, [zero, enabled, boardId]);
  if (!enabled || !boardId) return undefined;
  if (providerRevokedAt !== undefined && (!zero || read?.zero !== zero || !read.parts)) return { zeroReadRevokedAt: providerRevokedAt };
  if (!zero || read?.zero !== zero || read.boardId !== boardId) return undefined;
  return read.revokedAt !== undefined ? { zeroReadRevokedAt: read.revokedAt } : read.parts;
}

/** Remove a freshly rejected client from every display lane before attempting new credentials. */
export function useInvalidateZeroReadClient() {
  return useContext(ZeroReadInvalidationContext);
}

/** Share named replica queries with the route's intent prefetch. */
export function useZeroReadClient() {
  return useContext(ZeroReadContext);
}

export { queries as zeroReadQueries };
