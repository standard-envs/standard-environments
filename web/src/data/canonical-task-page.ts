import { useMemo } from "react";

import { useQuery } from "@tanstack/react-query";

import { ZERO_PENDING } from "@/lib/zero-connection";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { isZeroRevoked, useZeroCanonicalMemberPage, type ZeroCanonicalForkFact, type ZeroCanonicalMember, type ZeroCanonicalViewerCount } from "@/lib/zero-reads";
import { trimSearchSeparators } from "../../../services/zero/src/search-words";

import { corpusTasksKey, useCorpusTasks } from "./corpus-task-hooks";
import { forkOriginFromWire, forkOriginWireSchema } from "./client";
import * as datasetApi from "./dataset-client";

/** One benchmark's membership/grade-count key. */
const benchmarkTaskNamesKey = (datasetId: string, devUserId: string) => ["benchmark-task-names", datasetId, devUserId] as const;

/** Map one replica member onto the corpus row the Tasks table renders. */
function canonicalTaskFromZero(row: ZeroCanonicalMember): datasetApi.CorpusTask {
  return {
    id: row.taskId, org: row.org, name: row.name, title: row.title,
    domain: row.domain ?? null, category: row.category ?? null, difficulty: row.difficulty ?? null,
    state: row.state as datasetApi.CorpusTask["state"], version: row.version, digest: row.digest,
    tags: row.tags, appSlugs: row.appSlugs, createdAt: new Date(row.createdAt).toISOString(),
    provenance: row.provenance as datasetApi.CorpusTask["provenance"],
    primaryDomainKey: row.primaryDomainKey ?? null, primaryCapabilityKey: row.primaryCapabilityKey ?? null,
    visibility: row.visibility as datasetApi.CorpusTask["visibility"],
    isFork: row.forkedFromDigest !== null && row.forkedFromDigest !== undefined, sourceBenchmark: null, forkOrigin: null,
  };
}

/** Return the sparse viewer-count entry matching *key*, if present. */
function findViewerCount(
  entries: readonly ZeroCanonicalViewerCount[] | undefined,
  key: string,
): ZeroCanonicalViewerCount | undefined {
  if (entries === undefined) return undefined;
  for (const entry of entries) {
    if (entry.key === key) return entry;
  }
  return undefined;
}

/** Resolve one viewer's ready fork fact; returns undefined when absent, unready, or malformed. */
export function resolveForkFact(
  userId: string,
  fact: ZeroCanonicalForkFact | null | undefined,
): { readonly sourceBenchmark: string | null; readonly forkOrigin: datasetApi.CorpusTask["forkOrigin"] } | undefined {
  const viewer = fact?.viewerOrigins?.find(/** Select only this account's stored origin. */ (entry) => entry.viewerId === userId);
  if (!fact?.ready || fact.sourceBenchmark === undefined || viewer?.origin === undefined) return undefined;
  let forkOrigin: datasetApi.CorpusTask["forkOrigin"] = null;
  if (viewer.origin !== null) {
    const parsed = forkOriginWireSchema.safeParse(viewer.origin);
    if (!parsed.success) return undefined;
    forkOrigin = forkOriginFromWire(parsed.data);
  }
  return { sourceBenchmark: fact.sourceBenchmark, forkOrigin };
}

/** Resolve stored counts, readiness and optional viewer fork facts from Zero rows, preferring `user:<id>` over `audience:evidence` over `signed_in`. */
export function zeroPageFacts(
  userId: string,
  rows: readonly Pick<ZeroCanonicalMember, "taskId" | "signedInRunCount" | "signedInGradedTrialCount" | "runReadiness" | "forkedFromDigest" | "forkFacts" | "viewerCounts">[],
  options: { readonly requireForkFacts?: boolean } = {},
): ReadonlyMap<string, datasetApi.BenchmarkTaskCount> | undefined {
  const requireForkFacts = options.requireForkFacts ?? true;
  const viewerKey = `user:${userId}`;
  const out = new Map<string, datasetApi.BenchmarkTaskCount>();
  for (const row of rows) {
    if (
      typeof row.signedInRunCount !== "number"
      || typeof row.signedInGradedTrialCount !== "number"
      || row.runReadiness === undefined
      || row.runReadiness === null
    ) {
      return undefined;
    }
    let sourceBenchmark: string | null | undefined = null;
    let forkOrigin: datasetApi.CorpusTask["forkOrigin"] | undefined = null;
    if (row.forkedFromDigest !== undefined && row.forkedFromDigest !== null) {
      if (requireForkFacts) {
        const resolved = resolveForkFact(userId, row.forkFacts);
        if (resolved === undefined) return undefined;
        sourceBenchmark = resolved.sourceBenchmark;
        forkOrigin = resolved.forkOrigin;
      } else {
        sourceBenchmark = undefined;
        forkOrigin = undefined;
      }
    }
    const override =
      findViewerCount(row.viewerCounts, viewerKey)
      ?? findViewerCount(row.viewerCounts, "audience:evidence");
    out.set(row.taskId, {
      taskId: row.taskId,
      runCount: override?.runCount ?? row.signedInRunCount,
      gradedTrialCount: override?.gradedTrialCount ?? row.signedInGradedTrialCount,
      runReadiness: row.runReadiness,
      sourceBenchmark,
      forkOrigin,
    });
  }
  return out;
}

/** One canonical benchmark page: replica members, viewer facts and REST fallback. */
export function useCanonicalTaskPage(
  devUserId: string,
  query: datasetApi.CorpusQuery & { readonly after?: number },
  enabled = true,
  live = false,
) {
  const hasCursor = query.offset === undefined || query.offset === 0 || query.after !== undefined;
  const search = trimSearchSeparators(query.q ?? "");
  const zeroQuery = query.datasetId === undefined || !hasCursor ? undefined : {
    datasetId: query.datasetId, after: query.after, limit: query.limit ?? 50,
    ...(search ? { q: search } : {}), ...(query.domain ? { domain: query.domain } : {}),
    ...(query.category ? { category: query.category } : {}),
  };
  const zero = useZeroCanonicalMemberPage(zeroQuery, enabled && zeroQuery !== undefined);
  const revoked = isZeroRevoked(zero);
  const revokedAt = revoked ? zero.zeroReadRevokedAt : undefined;
  const zeroPage = zero !== undefined && zero !== ZERO_PENDING && !revoked ? zero : undefined;
  const storedFacts = useMemo(
    /** Recompute per-task stored facts only when the active viewer or replica page changes. */
    () => (zeroPage === undefined ? undefined : zeroPageFacts(devUserId, zeroPage.items)),
    [devUserId, zeroPage],
  );
  const derived = query.datasetId === undefined;
  const restQuery = useMemo(
    /** Count only this canonical Tasks page, preserving the authorized filters and window. */
    () => derived ? query : { ...query, includeMemberCounts: true },
    [derived, query],
  );
  const restEnabled = enabled && (zero === undefined || revoked || (zeroPage !== undefined && storedFacts === undefined));
  const restKey = corpusTasksKey(devUserId, restQuery);
  useLiveSubjects([restEnabled && !derived && live && liveSubject.userRuns(devUserId)], restKey);
  const rest = useCorpusTasks(devUserId, restQuery, restEnabled, revokedAt !== undefined ? 0 : undefined, revokedAt);
  const { revocationGate } = rest;
  const visibleRestData = revocationGate.maskCachedData ? undefined : rest.data;
  const legacy = useBenchmarkTaskNames(query.datasetId ?? datasetApi.DERIVED_CORPUS_ID, devUserId,
    enabled && derived && visibleRestData !== undefined, { live });
  const zeroData = useMemo(
    /** Join only facts from the same complete replica page. */
    () => zeroPage === undefined || storedFacts === undefined ? undefined : {
      items: zeroPage.items.map(/** Attach this member's complete stored facts. */ (row) => {
        const fact = storedFacts.get(row.taskId)!;
        return { ...canonicalTaskFromZero(row), runReadiness: fact.runReadiness,
          sourceBenchmark: fact.sourceBenchmark, forkOrigin: fact.forkOrigin };
      }),
      total: zeroPage.total, limit: query.limit ?? 50, offset: query.offset ?? 0,
    },
    [zeroPage, storedFacts, query.limit, query.offset],
  );
  const restFacts = useMemo(/** Read viewer facts only from this authorized GET response. */ () => {
    if (visibleRestData === undefined) return undefined;
    if (derived) {
      if (legacy.data === undefined) return undefined;
      return new Map(visibleRestData.items.flatMap(/** Keep known derived facts when its names walk is truncated. */ (task) => {
        const name = datasetApi.qualifiedTaskName(task);
        const graded = legacy.data?.gradedTrialCounts?.get(name);
        return graded === undefined ? [] : [[task.id, {
          taskId: task.id, runCount: legacy.data?.runCounts.get(name) ?? 0,
          gradedTrialCount: graded, runReadiness: task.runReadiness,
          sourceBenchmark: task.sourceBenchmark ?? null, forkOrigin: task.forkOrigin ?? null,
        }] as const];
      }));
    }
    const out = new Map<string, datasetApi.BenchmarkTaskCount>();
    for (const task of visibleRestData.items) {
      const counts = task.memberCounts;
      if (counts === undefined || task.runReadiness === undefined) return undefined;
      out.set(task.id, {
        taskId: task.id, runCount: counts.runCount, gradedTrialCount: counts.gradedTrialCount,
        runReadiness: task.runReadiness, sourceBenchmark: task.sourceBenchmark ?? null,
        forkOrigin: task.forkOrigin ?? null,
      });
    }
    return out;
  }, [derived, visibleRestData, legacy.data]);
  if (zeroData !== undefined) {
    return {
      data: zeroData, error: null, isPending: false, isPlaceholderData: false,
      source: "zero" as const, next: zeroPage?.next ?? null, facts: storedFacts, truncated: false,
    };
  }
  if (revocationGate.awaitingFreshRest) {
    return {
      data: undefined, error: null, isPending: true, isPlaceholderData: false,
      source: "rest" as const, next: undefined, facts: undefined, truncated: false,
    };
  }
  if (zero === ZERO_PENDING) {
    return { data: undefined, error: null, isPending: true, isPlaceholderData: false, source: undefined,
      next: null, facts: undefined, truncated: false };
  }
  const incomplete = !derived && visibleRestData !== undefined && restFacts === undefined;
  let pageError = rest.error;
  if (incomplete) {
    pageError = new Error("Canonical task page facts are unavailable");
  } else if (derived) {
    pageError = legacy.error ?? rest.error;
  }
  return {
    ...rest, data: incomplete ? undefined : visibleRestData,
    error: pageError,
    source: "rest" as const, next: undefined, facts: incomplete ? undefined : restFacts,
    truncated: derived ? legacy.data?.truncated ?? false : false,
  };
}


/** One benchmark's membership and grade counts; `live` re-reads them after the viewer's runs finish. */
function useBenchmarkTaskNames(
  datasetId: string,
  devUserId: string,
  enabled: boolean,
  options: { live?: boolean } = {},
) {
  const queryKey = benchmarkTaskNamesKey(datasetId, devUserId);
  useLiveSubjects([enabled && options.live && liveSubject.userRuns(devUserId)], queryKey);
  return useQuery({
    queryKey,
    queryFn: ({ signal }) =>
      datasetApi.fetchBenchmarkTaskNames(datasetId, signal),
    enabled,
    staleTime: 5 * 60_000,
  });
}

