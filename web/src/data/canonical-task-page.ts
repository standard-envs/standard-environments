import { useMemo } from "react";

import { useQuery } from "@tanstack/react-query";

import { ZERO_PENDING } from "@/lib/zero-connection";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { isZeroRevoked, useZeroCanonicalMemberPage, type ZeroCanonicalMember, type ZeroCanonicalViewerCount } from "@/lib/zero-reads";
import { useZeroRevocationGate, useZeroRevocationReset } from "@/lib/zero-revocation-gate";

import { corpusTasksKey, useCorpusTasks } from "./corpus-task-hooks";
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

/** Whether every page task has a fact; an absent fact map is not a complete answer. */
export function factsCompleteFor(
  ids: readonly string[],
  facts: ReadonlyMap<string, datasetApi.BenchmarkTaskCount> | undefined,
): boolean {
  return facts !== undefined && ids.every((id) => facts.has(id));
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

/** Resolve stored counts and readiness from Zero rows when present and non-fork, preferring `user:<id>` over `audience:evidence` over `signed_in`. */
export function zeroPageFacts(
  userId: string,
  rows: readonly ZeroCanonicalMember[],
): ReadonlyMap<string, datasetApi.BenchmarkTaskCount> | undefined {
  const viewerKey = `user:${userId}`;
  const out = new Map<string, datasetApi.BenchmarkTaskCount>();
  for (const row of rows) {
    if (
      typeof row.signedInRunCount !== "number"
      || typeof row.signedInGradedTrialCount !== "number"
      || row.runReadiness === undefined
      || row.runReadiness === null
      || (row.forkedFromDigest !== undefined && row.forkedFromDigest !== null)
    ) {
      return undefined;
    }
    const override =
      findViewerCount(row.viewerCounts, viewerKey)
      ?? findViewerCount(row.viewerCounts, "audience:evidence");
    out.set(row.taskId, {
      taskId: row.taskId,
      runCount: override?.runCount ?? row.signedInRunCount,
      gradedTrialCount: override?.gradedTrialCount ?? row.signedInGradedTrialCount,
      runReadiness: row.runReadiness,
      sourceBenchmark: null,
      forkOrigin: null,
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
  const search = query.q?.trim();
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
  const zeroIds = useMemo(() => zeroPage?.items.map((row) => row.taskId) ?? [], [zeroPage]);
  const needPageCounts = enabled && zeroPage !== undefined && zeroPage.items.length > 0 && storedFacts === undefined;
  const pageFacts = useBenchmarkTaskPageCounts(devUserId, query.datasetId ?? "", zeroIds, needPageCounts, live);
  const derived = query.datasetId === undefined;
  const resolvedZeroFacts = storedFacts ?? pageFacts.data;
  const factsComplete = factsCompleteFor(zeroPage?.items.map((row) => row.taskId) ?? [], resolvedZeroFacts);
  const countsFailed = storedFacts === undefined && (pageFacts.isError || (zeroPage !== undefined && pageFacts.data !== undefined && !factsComplete));
  const restEnabled = enabled && (zero === undefined || revoked || countsFailed);
  const restQueryKey = corpusTasksKey(devUserId, query);
  const revocationResetting = useZeroRevocationReset(restQueryKey, revokedAt);
  const rest = useCorpusTasks(
    devUserId,
    query,
    restEnabled && !revocationResetting,
    revokedAt !== undefined ? 0 : undefined,
  );
  const revocationGate = useZeroRevocationGate({
    queryKey: restQueryKey,
    revokedAt,
    resetting: revocationResetting,
    enabled: restEnabled,
    rest,
  });
  const visibleRestData = revocationGate.maskCachedData ? undefined : rest.data;
  const restIds = useMemo(
    /** Collect task ids only from authorized REST rows, never pre-revocation cache. */
    () => visibleRestData?.items.map(/** Select task id. */ (task) => task.id) ?? [],
    [visibleRestData],
  );
  const restPageFacts = useBenchmarkTaskPageCounts(devUserId, query.datasetId ?? "", restIds,
    enabled && !derived && zeroPage === undefined && visibleRestData !== undefined, live);
  const restFactsComplete = factsCompleteFor(
    visibleRestData?.items.map(/** Select task id. */ (task) => task.id) ?? [],
    restPageFacts.data,
  );
  const restCountsFailed = restPageFacts.isError
    || (visibleRestData !== undefined && restPageFacts.data !== undefined && !restFactsComplete);
  const legacy = useBenchmarkTaskNames(query.datasetId ?? datasetApi.DERIVED_CORPUS_ID, devUserId,
    enabled && (derived ? visibleRestData !== undefined
      : (zeroPage === undefined && visibleRestData !== undefined && restCountsFailed)
        || (zeroPage !== undefined && countsFailed)), { live });
  const emptyZeroData = useMemo(() => zeroPage === undefined || zeroPage.items.length !== 0 ? undefined : {
    items: [] as datasetApi.CorpusTask[], total: zeroPage.total, limit: query.limit ?? 50,
    offset: query.offset ?? 0,
  }, [zeroPage, query.limit, query.offset]);
  const zeroData = useMemo(
    /** Merge replica rows with resolved counts and readiness for the active page. */
    () => {
      if (zeroPage === undefined || resolvedZeroFacts === undefined) return undefined;
      const items: datasetApi.CorpusTask[] = [];
      for (const row of zeroPage.items) {
        const task = canonicalTaskFromZero(row);
        const fact = resolvedZeroFacts.get(task.id);
        items.push(
          fact
            ? {
                ...task,
                ...(fact.runReadiness !== undefined ? { runReadiness: fact.runReadiness } : {}),
                ...(fact.sourceBenchmark ? { sourceBenchmark: fact.sourceBenchmark } : {}),
                ...(fact.forkOrigin ? { forkOrigin: fact.forkOrigin } : {}),
              }
            : task,
        );
      }
      return { items, total: zeroPage.total, limit: query.limit ?? 50, offset: query.offset ?? 0 };
    },
    [zeroPage, resolvedZeroFacts, query.limit, query.offset],
  );
  const legacyFacts = useMemo(() => {
    if (legacy.data === undefined || visibleRestData === undefined) return undefined;
    return new Map(visibleRestData.items.flatMap((task) => {
      const graded = legacy.data?.gradedTrialCounts?.get(datasetApi.qualifiedTaskName(task));
      return graded === undefined ? [] : [[task.id, {
        taskId: task.id, runCount: legacy.data?.runCounts.get(datasetApi.qualifiedTaskName(task)) ?? 0,
        gradedTrialCount: graded, runReadiness: task.runReadiness,
        sourceBenchmark: task.sourceBenchmark ?? null, forkOrigin: task.forkOrigin ?? null,
      }] as const];
    }));
  }, [legacy.data, visibleRestData]);
  const restFacts = restCountsFailed ? legacyFacts : restPageFacts.data ?? legacyFacts;
  let restError = rest.error;
  if (derived || restCountsFailed) restError = legacy.error ?? rest.error;
  if (emptyZeroData !== undefined) {
    return {
      data: emptyZeroData, error: null, isPending: false, isPlaceholderData: false,
      source: "zero" as const, next: null, facts: EMPTY_PAGE_FACTS, truncated: false,
    };
  }
  if (zeroPage !== undefined && resolvedZeroFacts !== undefined && factsComplete) {
    return {
      data: zeroData, error: null, isPending: false, isPlaceholderData: false,
      source: "zero" as const, next: zeroPage.next, facts: resolvedZeroFacts, truncated: false,
    };
  }
  if (zeroPage !== undefined && countsFailed) {
    return {
      data: visibleRestData, error: legacy.error ?? rest.error, isPending: rest.isPending,
      isPlaceholderData: rest.isPlaceholderData, source: "rest" as const, next: undefined,
      facts: visibleRestData === undefined ? undefined : restPageFacts.data ?? legacyFacts,
      truncated: visibleRestData === undefined ? false : legacy.data?.truncated ?? false,
    };
  }
  if (revocationGate.awaitingFreshRest) {
    return {
      data: undefined, error: null, isPending: true, isPlaceholderData: false,
      source: "rest" as const, next: undefined, facts: undefined, truncated: false,
    };
  }
  if (zero === ZERO_PENDING || (zeroPage !== undefined && resolvedZeroFacts === undefined)) {
    return { data: undefined, error: null, isPending: true, isPlaceholderData: false, source: undefined, next: null, facts: undefined, truncated: false };
  }
  if (revocationGate.maskCachedData) {
    return {
      ...rest, data: undefined, error: restError, source: "rest" as const, next: undefined,
      facts: undefined, truncated: false,
    };
  }
  return {
    ...rest, error: restError, source: "rest" as const, next: undefined, facts: restFacts,
    truncated: legacy.data?.truncated ?? false,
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


/** Keep one page's fact map unchanged for an unchanged response. */
const pageCountFacts = (rows: readonly datasetApi.BenchmarkTaskCount[]) => new Map(rows.map((row) => [row.taskId, row] as const));

/** An empty page has no per-task facts. */
const EMPTY_PAGE_FACTS: ReadonlyMap<string, datasetApi.BenchmarkTaskCount> = new Map();

/** One page's per-task counts and readiness facts; one batched REST read, never one per task. */
export function useBenchmarkTaskPageCounts(
  devUserId: string,
  datasetId: string,
  taskIds: readonly string[],
  enabled: boolean,
  live = false,
) {
  const ids = useMemo(() => [...taskIds].sort(), [taskIds]);
  const keyIds = ids.join(",");
  const queryKey = useMemo(() => ["benchmark-task-counts", devUserId, datasetId, keyIds] as const, [devUserId, datasetId, keyIds]);
  useLiveSubjects([enabled && live && liveSubject.userRuns(devUserId)], queryKey);
  return useQuery({
    queryKey,
    queryFn: ({ signal }) => datasetApi.fetchBenchmarkTaskCounts(datasetId, ids, signal),
    select: pageCountFacts,
    enabled: enabled && ids.length > 0,
    retry: false,
    staleTime: 30_000,
  });
}

