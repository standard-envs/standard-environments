"use client";

import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react";
import type { Zero } from "@rocicorp/zero";

import { schema, type Schema } from "../../../services/zero/src/schema";
import { ANALYSIS_FILE_PAGE, queries } from "../../../services/zero/src/queries";
import type { BoardPart } from "@/data/analyze-board";
import type { CampaignTask } from "@/data/campaigns-client";
import { API_BASE_URL } from "@/lib/api-base";
import { useIdentity } from "@/lib/identity";

/** How long a hidden tab keeps its replica (Zero's default is 5 min): after it the tab stops paying the
 *  permission re-check, and showing it again costs one handshake. */
export const HIDDEN_TAB_DISCONNECT_MS = 30_000;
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
          const created: Zero<Schema> = new Zero({ schema, userID: userId, context: { userId }, auth: payload.token, cacheURL, kvStore: "mem",
            hiddenTabDisconnectDelay: HIDDEN_TAB_DISCONNECT_MS, onUpdateNeeded: () => skewed(created) });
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

/** Whether the replica is connected, and how many times it has connected, so a read from an earlier
 *  connection is never shown as live; an absent client is never connected. */
function useZeroConnection(zero: Zero<Schema> | undefined): { connected: boolean; epoch: number } {
  const [seen, setSeen] = useState<{ zero: Zero<Schema>; connected: boolean; epoch: number }>();
  useEffect(() => {
    if (!zero) return undefined;
    /** Record a state, counting each move into "connected" as a new connection. */
    const apply = (name: string) => setSeen((previous) => {
      const same = previous?.zero === zero;
      const connected = name === "connected";
      const epoch = same ? previous.epoch : 0;
      return { zero, connected, epoch: connected && !(same && previous.connected) ? epoch + 1 : epoch };
    });
    apply(zero.connection.state.current.name);
    return zero.connection.state.subscribe((state) => apply(state.name));
  }, [zero]);
  return zero && seen?.zero === zero ? seen : { connected: false, epoch: 0 };
}

/** Whether the shared replica is connected now; a list read while it is not answers from REST. */
export function useZeroConnected(): boolean {
  return useZeroConnection(useContext(ZeroReadContext)).connected;
}

/** A replica view's rows, undefined until rows arrive on a connected replica (a cold first "complete" can be
 *  empty before the grant replicates) and while it is disconnected, so REST answers; then a revocation marker
 *  once a complete read has none. `open` and `pick` must be stable. */
function useZeroRows<Row>(id: string | undefined, open: (zero: Zero<Schema>, id: string) => FileView, pick: (row: Row) => Row, enabled: boolean): Row[] | { zeroReadRevokedAt: number } | undefined {
  const zero = useContext(ZeroReadContext);
  const providerRevokedAt = useContext(ZeroReadRevocationContext);
  const { connected, epoch } = useZeroConnection(zero);
  const [read, setRead] = useState<{ zero: Zero<Schema>; id: string; epoch: number; rows?: Row[]; revokedAt?: number }>();
  useEffect(() => {
    if (!zero || !enabled || !id || !connected) return;
    let active = true;
    let seen = false;
    const view = open(zero, id);
    view.addListener((rows, resultType) => {
      if (!active) return;
      const picked = [...(rows as Iterable<Row>)].map(pick);
      if (picked.length) seen = true;
      if (seen && !picked.length && resultType === "complete") setRead({ zero, id, epoch, revokedAt: Date.now() });
      else setRead({ zero, id, epoch, rows: resultType === "complete" && picked.length ? picked : undefined });
    });
    return () => { active = false; view.destroy(); };
  }, [zero, enabled, id, open, pick, connected, epoch]);
  if (!enabled || !id) return undefined;
  if (providerRevokedAt !== undefined && (!zero || read?.zero !== zero || !read.rows)) return { zeroReadRevokedAt: providerRevokedAt };
  if (!zero || !connected || read?.zero !== zero || read.id !== id || read.epoch !== epoch) return undefined;
  return read.revokedAt !== undefined ? { zeroReadRevokedAt: read.revokedAt } : read.rows;
}

/** The replica view of one stored board's parts. */
const openBoardParts = (zero: Zero<Schema>, boardId: string) => zero.materialize(queries.analyzeBoards.parts({ boardId }), { ttl: 60 }) as FileView;
/** A board part's own fields, off the live row. */
const pickBoardPart = ({ part, digest, content }: BoardPart): BoardPart => ({ part, digest, content });

/** One stored Analyze board's parts through the replica. */
export function useZeroBoardParts(boardId: string | undefined, enabled: boolean): BoardPart[] | { zeroReadRevokedAt: number } | undefined {
  return useZeroRows(boardId, openBoardParts, pickBoardPart, enabled);
}

/** One replicated campaign row: the board's header and counts. */
export type ZeroCampaign = { campaignId: string; datasetId: string | null; customBenchmarkId: string | null; status: string; harness: string; harnessVersion: string; provider: string; model: string; reasoningEffort: string | null; taskTotal: number; finishedCount: number; runningCount: number; claimedCount: number; contributorCount: number; scoreSoFar: number | null; publishError: string | null; createdAt: number; firedAt: number | null; completedAt: number | null; endedAt: number | null; publishedAt: number | null; updatedAt: number };
/** One replicated tile of a campaign's board. */
export type ZeroCampaignTask = CampaignTask;

/** A campaign's live row; a missing or revoked replica leaves REST to answer. */
export function useZeroCampaign(campaignId: string | undefined, enabled: boolean): ZeroCampaign | { zeroReadRevokedAt: number } | undefined {
  const materialize = useCallback((zero: Zero<Schema>) => zero.materialize(queries.campaigns.get({ campaignId: campaignId as string }), { ttl: 60 }), [campaignId]);
  return useZeroDisplay(campaignId, materialize, enabled) as ZeroCampaign | { zeroReadRevokedAt: number } | undefined;
}

/** The replica view of the cards on screen, keyed by their joined ids. */
const openCampaignCards = (zero: Zero<Schema>, ids: string) => zero.materialize(queries.campaigns.viewport({ campaignIds: ids.split(",") }), { ttl: 60 }) as FileView;
/** A campaign copied off the live row. */
const pickCampaign = (row: ZeroCampaign): ZeroCampaign => ({ ...row });

/** The live rows of the cards on screen, one page at most. */
export function useZeroCampaignCards(campaignIds: readonly string[], enabled: boolean): ZeroCampaign[] | { zeroReadRevokedAt: number } | undefined {
  return useZeroRows(campaignIds.join(",") || undefined, openCampaignCards, pickCampaign, enabled);
}

/** One replicated issue row: what changes after the REST list was read. */
export type ZeroImprovementIssue = { issueId: string; state: string; lastSeenAt: number; dismissedReason: string | null; dismissedAt: number | null };
/** The replica view of the issues on screen, keyed by their joined ids. */
const openImprovementIssues = (zero: Zero<Schema>, ids: string) => zero.materialize(queries.improvementIssues.viewport({ issueIds: ids.split(",") }), { ttl: 60 }) as FileView;
/** An issue copied off the live row. */
const pickImprovementIssue = (row: ZeroImprovementIssue): ZeroImprovementIssue => ({ ...row });

/** The live rows of the issues on screen; REST answers while the replica has none. */
export function useZeroImprovementIssues(issueIds: readonly string[], enabled: boolean): ZeroImprovementIssue[] | { zeroReadRevokedAt: number } | undefined {
  return useZeroRows(issueIds.join(",") || undefined, openImprovementIssues, pickImprovementIssue, enabled);
}

/** The replica view of every tile of one campaign. */
const openCampaignTasks = (zero: Zero<Schema>, campaignId: string) => zero.materialize(queries.campaigns.tasks({ campaignId }), { ttl: 60 }) as FileView;
/** A tile copied off the live row. */
const pickCampaignTask = (row: ZeroCampaignTask): ZeroCampaignTask => ({ ...row });

/** Every tile of a campaign in benchmark order; a campaign always holds one once it starts. */
export function useZeroCampaignTasks(campaignId: string | undefined, enabled: boolean): ZeroCampaignTask[] | { zeroReadRevokedAt: number } | undefined {
  return useZeroRows(campaignId, openCampaignTasks, pickCampaignTask, enabled);
}

/** One replicated run's status, the field a run list shows that moves most. */
export type ZeroJob = { jobId: string; status: string; startedAt?: number | null };
/** The replica view of the runs on screen, keyed by their joined ids. */
const openJobs = (zero: Zero<Schema>, ids: string) => zero.materialize(queries.jobs.viewport({ jobIds: ids.split(",") }), { ttl: 60 }) as FileView;
/** A run's status and start time (epoch ms) copied off the live row. */
const pickJob = ({ jobId, status, startedAt }: ZeroJob): ZeroJob => ({ jobId, status, startedAt: startedAt ?? null });

/** The live status of the runs on screen, up to the query's 100; REST answers while the replica has none. */
export function useZeroJobs(jobIds: readonly string[], enabled: boolean): ZeroJob[] | { zeroReadRevokedAt: number } | undefined {
  return useZeroRows(jobIds.slice(0, 100).join(",") || undefined, openJobs, pickJob, enabled);
}

/** One source's stored run group row: its id and the summary REST rebuilds a group from. */
export type ZeroRunGroupRow = { groupId: string; summary: unknown };
/** The replica view of one source's stored group rows, keyed by the source's kind and id. */
const openRunGroupList = (zero: Zero<Schema>, key: string) => {
  const [kind, id] = JSON.parse(key) as [string, string];
  return zero.materialize(queries.runGroups.forSource(kind === "dataset" ? { datasetId: id } : { customBenchmarkId: id }), { ttl: 60 }) as FileView;
};
/** A stored group row copied off the live row. */
const pickRunGroupRow = ({ groupId, summary }: ZeroRunGroupRow): ZeroRunGroupRow => ({ groupId, summary });

/** Every stored group row of a source in the REST list's order; REST answers while the replica has none. */
export function useZeroRunGroupList(source: { readonly kind: "dataset" | "custom"; readonly id: string }, enabled: boolean): ZeroRunGroupRow[] | { zeroReadRevokedAt: number } | undefined {
  return useZeroRows(JSON.stringify([source.kind, source.id]), openRunGroupList, pickRunGroupRow, enabled);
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
