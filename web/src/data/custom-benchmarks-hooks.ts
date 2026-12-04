import type { Role } from "@/contracts";
import { accessFailure, useBenchmarkQuery } from "@/lib/benchmark-query";
import { type QueryClient, type QueryFilters, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { benchmarkFlags, isAdminRole } from "../../../services/zero/src/benchmark-flags";
import { useIdentity } from "@/lib/identity";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { ZERO_PENDING } from "@/lib/zero-connection";
import {
  isZeroRevoked,
  useZeroCommunityBenchmarks,
  useZeroCustomBenchmark,
  useZeroCustomMemberList,
  type ZeroCustomBenchmark,
  type ZeroCustomMember,
} from "@/lib/zero-reads";

import { behindForksKeys, useBehindForksSummary } from "./behind-forks-hooks";
import { communitySearchTooLongError, normalizeCommunitySearch } from "./community-search";
import {
  fetchCommunityBenchmarks,
  fetchCustomBenchmark,
  fetchCustomBenchmarkMembers,
  fetchCustomBenchmarkTaskCounts,
  fetchCustomBenchmarks,
  fetchSharedCustomBenchmarks,
  type CommunityFilters,
  type CustomBenchmark,
  type CustomBenchmarkMember,
  type CustomBenchmarkTaskCounts,
} from "./custom-benchmarks-client";
import { fetchCustomBenchmarkRounds } from "./custom-benchmark-rounds-client";
import { usePersonNames } from "./person-names-hooks";
import { fetchRunGroup, type BenchmarkSource } from "./run-groups-client";
import { groupActive, useRunGroups } from "./run-groups-hooks";
import { BUNDLED_TAXONOMY_REGISTRY } from "./taxonomy-registry";

export const customBenchmarkKeys = {
  all: (devUserId: string) => ["custom-benchmarks", devUserId] as const,
  shared: (userId: string) => ["custom-benchmarks", userId, "shared"] as const,
  community: (userId: string, filters: CommunityFilters = {}) =>
    ["custom-benchmarks", userId, "community", filters.q ?? "", filters.domain ?? "", filters.capability ?? ""] as const,
  list: (devUserId: string) => ["custom-benchmarks", devUserId, "list"] as const,
  detail: (devUserId: string, benchmarkId: string) => ["custom-benchmarks", devUserId, benchmarkId] as const,
  members: (devUserId: string, benchmarkId: string) =>
    ["custom-benchmarks", devUserId, benchmarkId, "members"] as const,
  memberCounts: (devUserId: string, benchmarkId: string) =>
    ["custom-benchmarks", devUserId, benchmarkId, "member-counts"] as const,
  memberUnrunnable: (devUserId: string, benchmarkId: string, membershipKey = "") =>
    ["custom-benchmarks", devUserId, benchmarkId, "member-counts", "unrunnable", membershipKey] as const,
  memberCountsForPage: (
    devUserId: string,
    benchmarkId: string,
    taskIds: readonly string[],
    membershipKey = "",
  ) => ["custom-benchmarks", devUserId, benchmarkId, "member-counts", membershipKey, ...taskIds] as const,
  behindForks: behindForksKeys.list,
  behindForksSummary: behindForksKeys.summary,
  rounds: (devUserId: string, benchmarkId: string) =>
    ["custom-benchmarks", devUserId, benchmarkId, "rounds"] as const,
  leaderboard: (devUserId: string, benchmarkId: string) =>
    ["custom-benchmarks", devUserId, benchmarkId, "leaderboard"] as const,
};

/** Return the bundled taxonomy registry shipped with the app without a REST request. */
export function useTaxonomyRegistry() {
  return {
    data: BUNDLED_TAXONOMY_REGISTRY,
    isPending: false,
    isLoading: false,
    isError: false,
    error: null as Error | null,
    status: "success" as const,
    refetch: /** No-op refetch for callers expecting a query result shape. */ () =>
      Promise.resolve({ data: BUNDLED_TAXONOMY_REGISTRY }),
  };
}

/** Map a replicated custom benchmark row into `CustomBenchmark` using viewer flags and name cache. */
function customBenchmarkFromZero(
  row: ZeroCustomBenchmark,
  viewerUserId: string,
  viewerRole: Role,
  ownerName: string | null,
): CustomBenchmark {
  const shares = [...(row.viewerShare ?? [])];
  const shareCanEdit = shares.some(
    /** Match the viewer's own edit grant row. */
    (share) => share.userId === viewerUserId && share.canEdit,
  );
  const flags = benchmarkFlags({
    ownerId: row.ownerId,
    visibility: row.visibility,
    archivedAt: row.archivedAt,
    deletionStartedAt: row.deletionStartedAt,
    viewerUserId,
    viewerRole,
    shareCanEdit,
  });
  const unapprovedCounts = [...(row.unapprovedCounts ?? [])];
  const isAdmin = isAdminRole(viewerRole);
  const extraTaskCount = isAdmin
    ? (
      unapprovedCounts.find(
        /** Prefer the operator-wide unapproved count when present. */
        (entry) => entry.key === "audience:evidence",
      )?.taskCount
      ?? unapprovedCounts.reduce(
        /** Sum viewer-keyed unapproved counts when no operator row is present. */
        (sum, entry) => sum + entry.taskCount,
        0,
      )
    )
    : unapprovedCounts.reduce(
      /** Sum disjoint non-operator unapproved count keys for this viewer. */
      (sum, entry) => sum + entry.taskCount,
      0,
    );
  return {
    benchmarkId: row.benchmarkId,
    ownerId: row.ownerId,
    ownerName,
    canEdit: flags.canEdit,
    canShare: flags.canShare,
    canLaunch: flags.canLaunch,
    canPublish: flags.canPublish,
    locked: flags.locked,
    publishedAt: row.publishedAt !== null && row.publishedAt !== undefined ? new Date(row.publishedAt).toISOString() : null,
    listedAt:
      row.publicListing?.listedAt !== null && row.publicListing?.listedAt !== undefined
        ? new Date(row.publicListing.listedAt).toISOString()
        : null,
    listingRefreshedAt:
      row.publicListing?.refreshedAt !== null && row.publicListing?.refreshedAt !== undefined
        ? new Date(row.publicListing.refreshedAt).toISOString()
        : null,
    hasPrompts: row.hasPrompts,
    name: row.name,
    description: row.description,
    visibility: row.visibility,
    domainKeys: [...row.domainKeys],
    capabilityKeys: [...row.capabilityKeys],
    environmentKeys: [...row.environmentKeys],
    taxonomyVersion: row.taxonomyVersion,
    tags: [...row.tags],
    taskCount: row.approvedTaskCount + extraTaskCount,
    archivedAt: row.archivedAt !== null && row.archivedAt !== undefined ? new Date(row.archivedAt).toISOString() : null,
    createdAt: new Date(row.createdAt).toISOString(),
    updatedAt: new Date(row.updatedAt).toISOString(),
  };
}

/** The caller's custom Benchmarks, keyed by user so a sign-in switch refetches. */
export function useCustomBenchmarks(devUserId: string, enabled = true) {
  return useBenchmarkQuery({
    queryKey: customBenchmarkKeys.list(devUserId),
    queryFn: ({ signal }) => fetchCustomBenchmarks(signal),
    enabled,
  });
}

/** Derive a comparable key for Zero access-grant and lifecycle fields only. */
function zeroBenchmarkAccessKey(
  row: ZeroCustomBenchmark | undefined,
  viewerUserId: string,
  viewerRole: string,
): string {
  if (!row) return "";
  const shareKey = [...(row.viewerShare ?? [])]
    .filter(/** Keep only the active viewer's share grants. */ (share) => share.userId === viewerUserId)
    .map(/** Serialize userId and edit capability. */ (share) => `${share.userId}:${String(share.canEdit)}`)
    .sort()
    .join(",");
  return [
    row.benchmarkId,
    row.ownerId,
    row.visibility,
    row.archivedAt ?? "",
    row.deletionStartedAt ?? "",
    viewerRole,
    shareKey,
  ].join("|");
}

/** Derive a comparable snapshot key for replicated header, permission, and viewer role state. */
function zeroBenchmarkSnapshotKey(
  row: ZeroCustomBenchmark | undefined,
  taskCount: number | undefined,
  viewerUserId: string,
  viewerRole: string,
): string {
  if (!row) return "";
  return [
    zeroBenchmarkAccessKey(row, viewerUserId, viewerRole),
    row.updatedAt,
    row.name,
    row.description,
    row.publishedAt ?? "",
    taskCount ?? "",
    String(row.hasPrompts),
    row.publicListing?.listedAt ?? "",
    row.publicListing?.refreshedAt ?? "",
  ].join("|");
}

let nextFallbackOrder = 0;

interface BenchmarkRestFallbackInput {
  readonly devUserId: string;
  readonly benchmarkId: string;
  readonly readEpoch: number;
  readonly revokedAt: number;
  readonly zeroActive: boolean;
  readonly zeroPending: boolean;
  readonly zeroDataPresent: boolean;
  readonly accessKey: string;
  readonly snapshotKey: string;
}

type ZeroPhase = "active" | "pending" | "revoked" | "absent";

/** Classify the active Zero read lifecycle state for transition tracking. */
function resolveZeroPhase(zeroActive: boolean, zeroPending: boolean, revokedAt: number): ZeroPhase {
  if (zeroActive) return "active";
  if (zeroPending) return "pending";
  if (revokedAt > 0) return "revoked";
  return "absent";
}

/** Combine Zero display data with same-snapshot REST overrides or same-access capability downgrades. */
function mergeZeroDetail(
  zeroData: CustomBenchmark,
  postZeroRestDetail: CustomBenchmark | undefined,
  postZeroCapabilityDowngrade: CustomBenchmark | undefined,
): CustomBenchmark {
  if (postZeroRestDetail) {
    return {
      ...zeroData,
      ...postZeroRestDetail,
      ownerName: zeroData.ownerName ?? postZeroRestDetail.ownerName,
    };
  }
  if (postZeroCapabilityDowngrade) {
    return {
      ...zeroData,
      canEdit: postZeroCapabilityDowngrade.canEdit === false ? false : zeroData.canEdit,
      canShare: postZeroCapabilityDowngrade.canShare === false ? false : zeroData.canShare,
      canLaunch: postZeroCapabilityDowngrade.canLaunch === false ? false : zeroData.canLaunch,
      canPublish: postZeroCapabilityDowngrade.canPublish === false ? false : zeroData.canPublish,
      locked: postZeroCapabilityDowngrade.locked === true ? true : zeroData.locked,
    };
  }
  return zeroData;
}

interface RecordedPostZeroRefusal {
  readonly accessKey: string;
  readonly error: Error;
  readonly errorUpdatedAt: number;
  readonly refusalOrder: number;
}

interface RecordedPostZeroDetail {
  readonly accessKey: string;
  readonly permKey: string;
  readonly data: CustomBenchmark;
}

interface PostZeroCacheEntry {
  readonly refusal?: RecordedPostZeroRefusal;
  readonly detail?: RecordedPostZeroDetail;
}

const postZeroOverrides = new WeakMap<QueryClient, Map<string, PostZeroCacheEntry>>();
const subscribedOverrideClients = new WeakSet<QueryClient>();

/** Evict remembered post-Zero overrides when QueryCache removes or garbage-collects the detail query. */
function subscribePostZeroOverrideEviction(queryClient: QueryClient): void {
  if (subscribedOverrideClients.has(queryClient)) return;
  subscribedOverrideClients.add(queryClient);
  queryClient.getQueryCache().subscribe(
    /** Remove per-detail override records once their QueryCache entry is evicted. */
    (event) => {
      if (event.type !== "removed") return;
      const key = event.query.queryKey;
      if (!Array.isArray(key) || key.length !== 3 || key[0] !== "custom-benchmarks") return;
      if (typeof key[1] !== "string" || typeof key[2] !== "string") return;
      if (key[2] === "shared" || key[2] === "list") return;
      postZeroOverrides.get(queryClient)?.delete(`${key[1]}:${key[2]}`);
    },
  );
}

/** Update or clear a field in the per-QueryClient post-Zero override cache. */
function updatePostZeroOverrides(
  queryClient: QueryClient,
  detailKey: string,
  updater: (current: PostZeroCacheEntry | undefined) => PostZeroCacheEntry | undefined,
): void {
  let byDetail = postZeroOverrides.get(queryClient);
  const next = updater(byDetail?.get(detailKey));
  if (!next || (!next.refusal && !next.detail)) {
    byDetail?.delete(detailKey);
    return;
  }
  subscribePostZeroOverrideEviction(queryClient);
  if (!byDetail) {
    byDetail = new Map();
    postZeroOverrides.set(queryClient, byDetail);
  }
  byDetail.set(detailKey, next);
}

/** Return the remembered post-Zero refusal for the current Zero access key, if any. */
function readRecordedRefusal(
  queryClient: QueryClient,
  detailKey: string,
  accessKey: string,
): RecordedPostZeroRefusal | undefined {
  const recorded = postZeroOverrides.get(queryClient)?.get(detailKey)?.refusal;
  return recorded?.accessKey === accessKey ? recorded : undefined;
}

/** Return the remembered post-Zero detail metadata when it matches the active or evicted QueryCache state. */
function readRecordedPostZeroDetail(
  queryClient: QueryClient,
  detailKey: string,
  data: CustomBenchmark | undefined,
): RecordedPostZeroDetail | undefined {
  const recorded = postZeroOverrides.get(queryClient)?.get(detailKey)?.detail;
  if (!recorded) return undefined;
  return data === undefined || recorded.data === data ? recorded : undefined;
}

/** Resolve the next post-Zero refusal override entry without nested conditionals. */
function resolveNextRefusal(
  current: RecordedPostZeroRefusal | undefined,
  accessKey: string,
  confirmedSuccess: boolean,
  hasActiveAccessError: boolean,
  error: Error | null,
  errorUpdatedAt: number,
  errorOrder: number,
): RecordedPostZeroRefusal | undefined {
  if (hasActiveAccessError && error !== null) {
    return { accessKey, error, errorUpdatedAt, refusalOrder: errorOrder };
  }
  if (confirmedSuccess) return undefined;
  if (current?.accessKey === accessKey) return current;
  return undefined;
}

/** Resolve the next post-Zero REST detail override entry without nested conditionals. */
function resolveNextDetail(
  current: RecordedPostZeroDetail | undefined,
  restDataPostZero: boolean | undefined,
  restZeroAccessKey: string,
  restZeroPermKey: string,
  data: CustomBenchmark | undefined,
): RecordedPostZeroDetail | undefined {
  if (restDataPostZero === false) return undefined;
  if (restDataPostZero === true && data !== undefined) {
    return { accessKey: restZeroAccessKey, permKey: restZeroPermKey, data };
  }
  return current;
}

/** Clear all remembered post-Zero overrides for a benchmark detail key on this QueryClient. */
function clearPostZeroOverrides(queryClient: QueryClient, detailKey: string): void {
  postZeroOverrides.get(queryClient)?.delete(detailKey);
}

interface ZeroSnapshotTrackerInput {
  readonly queryClient: QueryClient;
  readonly devUserId: string;
  readonly benchmarkId: string;
  readonly detailKey: string;
  readonly zeroPhase: ZeroPhase;
  readonly revokedAt: number;
  readonly zeroActive: boolean;
  readonly accessKey: string;
  readonly snapshotKey: string;
  readonly zeroActiveSinceRef: { current: { key: string; order: number; accessKey: string; permKey: string } | null };
}

/** Track Zero revocation and snapshot boundaries while evicting access-stale REST overrides. */
function useZeroSnapshotTracker({
  queryClient,
  devUserId,
  benchmarkId,
  detailKey,
  zeroPhase,
  revokedAt,
  zeroActive,
  accessKey,
  snapshotKey,
  zeroActiveSinceRef,
}: ZeroSnapshotTrackerInput) {
  const [revocationBoundary, setRevocationBoundary] = useState<{
    key: string;
    order: number;
    revokedAt: number;
  } | null>(null);
  const [prevPhase, setPrevPhase] = useState<{ key: string; phase: ZeroPhase }>({ key: detailKey, phase: zeroPhase });
  if (prevPhase.key !== detailKey || prevPhase.phase !== zeroPhase) {
    const wasZeroLive = prevPhase.key === detailKey && (prevPhase.phase === "pending" || prevPhase.phase === "active");
    setPrevPhase({ key: detailKey, phase: zeroPhase });
    if (zeroPhase === "absent" && wasZeroLive) {
      setRevocationBoundary({ key: detailKey, order: ++nextFallbackOrder, revokedAt: 0 });
    } else if (zeroPhase === "active") {
      setRevocationBoundary(null);
    }
  }
  if (revokedAt > 0 && (revocationBoundary?.key !== detailKey || revocationBoundary.revokedAt !== revokedAt)) {
    setRevocationBoundary({ key: detailKey, order: ++nextFallbackOrder, revokedAt });
  }
  const [zeroSnapshot, setZeroSnapshot] = useState<{ key: string; accessKey: string; order: number } | null>(null);
  if (zeroActive && (zeroSnapshot?.key !== detailKey || zeroSnapshot.accessKey !== accessKey)) {
    setZeroSnapshot({ key: detailKey, accessKey, order: ++nextFallbackOrder });
  } else if (!zeroActive && zeroSnapshot !== null) {
    setZeroSnapshot(null);
  }
  const [displaySnapshot, setDisplaySnapshot] = useState<{ key: string; snapshotKey: string; order: number } | null>(
    null,
  );
  if (zeroActive && (displaySnapshot?.key !== detailKey || displaySnapshot.snapshotKey !== snapshotKey)) {
    setDisplaySnapshot({ key: detailKey, snapshotKey, order: ++nextFallbackOrder });
  } else if (!zeroActive && displaySnapshot !== null) {
    setDisplaySnapshot(null);
  }
  useEffect(
    /** Sync active Zero snapshot ref and evict stale REST overrides without wiping refusal errors on display updates. */
    () => {
      if (!zeroActive || !zeroSnapshot) {
        zeroActiveSinceRef.current = null;
        return;
      }
      const prev = zeroActiveSinceRef.current;
      zeroActiveSinceRef.current = { ...zeroSnapshot, permKey: snapshotKey };
      const recorded = postZeroOverrides.get(queryClient)?.get(detailKey);
      const staleMountedOverride =
        prev === null &&
        ((recorded?.refusal !== undefined && recorded.refusal.accessKey !== accessKey) ||
          (recorded?.detail !== undefined && recorded.detail.accessKey !== accessKey));
      if (staleMountedOverride || (prev?.key === detailKey && prev.permKey !== snapshotKey)) {
        const accessChanged = staleMountedOverride || prev?.accessKey !== accessKey;
        const queryKey = customBenchmarkKeys.detail(devUserId, benchmarkId);
        if (accessChanged) {
          clearPostZeroOverrides(queryClient, detailKey);
          queryClient.removeQueries({ queryKey, exact: true });
          return;
        }
        const cached = queryClient.getQueryCache().find<CustomBenchmark>({ queryKey, exact: true });
        if (cached?.state.status === "error" && !accessFailure(cached.state.error)) {
          const latched = readRecordedRefusal(queryClient, detailKey, accessKey);
          if (latched !== undefined) {
            cached.setState({
              data: cached.state.data,
              dataUpdatedAt: cached.state.dataUpdatedAt,
              error: latched.error,
              errorUpdatedAt: latched.errorUpdatedAt,
              status: "error",
            });
          } else if (cached.state.data !== undefined) {
            cached.setState({
              data: cached.state.data,
              dataUpdatedAt: cached.state.dataUpdatedAt,
              error: null,
              status: "success",
            });
          } else {
            queryClient.removeQueries({ queryKey, exact: true });
          }
        }
      }
    },
    [queryClient, devUserId, benchmarkId, detailKey, zeroActive, zeroSnapshot, accessKey, snapshotKey, zeroActiveSinceRef],
  );
  return {
    revocationBoundary,
    activeSnapshotOrder: zeroSnapshot?.key === detailKey ? zeroSnapshot.order : 0,
    activeDisplayOrder: displaySnapshot?.key === detailKey ? displaySnapshot.order : 0,
  };
}

/** Manage REST fallback fetching, epoch cancellation, revocation masking, and post-Zero recheck overlays. */
function useCustomBenchmarkRestFallback({
  devUserId,
  benchmarkId,
  readEpoch,
  revokedAt,
  zeroActive,
  zeroPending,
  zeroDataPresent,
  accessKey,
  snapshotKey,
}: BenchmarkRestFallbackInput) {
  const queryClient = useQueryClient();
  const away = !Number.isFinite(readEpoch);
  const detailKey = `${devUserId}:${benchmarkId}`;
  const zeroPhase = resolveZeroPhase(zeroActive, zeroPending, revokedAt);
  const zeroActiveSinceRef = useRef<{ key: string; order: number; accessKey: string; permKey: string } | null>(null);
  const inFlightStartOrderRef = useRef<number | null>(null);
  const [externalErrorOrder, setExternalErrorOrder] = useState<{
    key: string;
    updatedAt: number;
    error: unknown;
    order: number;
  } | null>(null);
  const [restState, setRestState] = useState<{
    key: string;
    dataStartedAt?: number;
    dataStartOrder?: number;
    dataPostZero?: boolean;
    dataZeroAccessKey?: string;
    dataZeroPermKey?: string;
    latest?: {
      kind: "data" | "error";
      settleOrder: number;
      postZero: boolean;
      zeroPermKey: string;
    };
  } | null>(null);
  const query = useBenchmarkQuery({
    queryKey: customBenchmarkKeys.detail(devUserId, benchmarkId),
    queryFn: /** Fetch benchmark detail over REST and record request order/timing for revocation masking. */ async ({
      signal,
    }) => {
      const startedAt = Date.now();
      const startOrder = ++nextFallbackOrder;
      inFlightStartOrderRef.current = startOrder;
      const since = zeroActiveSinceRef.current;
      const postZero = since?.key === detailKey && startOrder > since.order;
      const zeroAccessKeyAtStart = since?.key === detailKey ? since.accessKey : "";
      const zeroPermKeyAtStart = since?.key === detailKey ? since.permKey : "";
      try {
        const result = await fetchCustomBenchmark(benchmarkId, signal);
        const settleOrder = ++nextFallbackOrder;
        setRestState({
          key: detailKey,
          dataStartedAt: startedAt,
          dataStartOrder: startOrder,
          dataPostZero: postZero,
          dataZeroAccessKey: zeroAccessKeyAtStart,
          dataZeroPermKey: zeroPermKeyAtStart,
          latest: { kind: "data", settleOrder, postZero, zeroPermKey: zeroPermKeyAtStart },
        });
        return result;
      } catch (error) {
        if (!signal.aborted) {
          const settleOrder = ++nextFallbackOrder;
          setRestState(
            /** Preserve previous `dataStartedAt` while recording the latest REST error settlement. */
            (prev) => ({
              ...(prev?.key === detailKey ? prev : {}),
              key: detailKey,
              latest: { kind: "error", settleOrder, postZero, zeroPermKey: zeroPermKeyAtStart },
            }),
          );
        }
        throw error;
      } finally {
        if (inFlightStartOrderRef.current === startOrder) {
          inFlightStartOrderRef.current = null;
        }
      }
    },
    enabled: !zeroActive && !zeroPending,
    ...(away ? { refetchOnWindowFocus: false, refetchOnReconnect: false } : {}),
  });
  const readAtRef = useRef(Number.isFinite(readEpoch) ? readEpoch : 0);
  const revokedBoundaryRef = useRef(0);
  const revocationOrderRef = useRef(0);
  const refetchedStaleRef = useRef<{
    key: string;
    updatedAt: number;
    revocationOrder: number;
    revokedAt: number;
  } | null>(null);
  const mountedRef = useRef(false);
  const hasCachedDetail = query.data !== undefined;
  const currentError = query.isError ? query.error : null;
  if (
    currentError !== null &&
    (externalErrorOrder?.key !== detailKey ||
      externalErrorOrder.updatedAt !== query.errorUpdatedAt ||
      externalErrorOrder.error !== currentError)
  ) {
    setExternalErrorOrder({
      key: detailKey,
      updatedAt: query.errorUpdatedAt,
      error: currentError,
      order: ++nextFallbackOrder,
    });
  } else if (currentError === null && externalErrorOrder !== null) {
    setExternalErrorOrder(null);
  }
  // Track Zero snapshots after `externalErrorOrder` so a cached error already present on mount precedes the snapshot;
  // key only on access-grant/lifecycle fields so delayed display updates cannot clear a REST refusal.
  const { revocationBoundary, activeSnapshotOrder, activeDisplayOrder } = useZeroSnapshotTracker({
    queryClient,
    devUserId,
    benchmarkId,
    detailKey,
    zeroPhase,
    revokedAt,
    zeroActive,
    accessKey,
    snapshotKey,
    zeroActiveSinceRef,
  });
  const revocationOrder = revocationBoundary?.key === detailKey ? revocationBoundary.order : 0;
  const matchingRestState = restState?.key === detailKey ? restState : undefined;
  const effectiveDataStartedAt =
    matchingRestState?.dataStartedAt !== undefined && query.dataUpdatedAt > 0
      ? matchingRestState.dataStartedAt
      : query.dataUpdatedAt;
  const staleByOrder = revocationOrder > 0 && (matchingRestState?.dataStartOrder ?? 0) <= revocationOrder;
  const staleAfterRevocation = (revokedAt > 0 && effectiveDataStartedAt < revokedAt) || staleByOrder;
  const { refetch } = query;
  useEffect(
    /** Re-read REST across epoch updates, revocation, empty Zero settlement, and delayed stale cache restores. */
    () => {
      const mounted = mountedRef.current;
      mountedRef.current = true;
      const epochAdvanced = Number.isFinite(readEpoch) && readEpoch > readAtRef.current;
      const revokedAdvanced = revokedAt > revokedBoundaryRef.current;
      const boundaryOrderAdvanced = revocationOrder > revocationOrderRef.current;
      if (zeroActive || zeroPending) {
        if (Number.isFinite(readEpoch)) readAtRef.current = readEpoch;
        return;
      }
      const inFlightOrder = inFlightStartOrderRef.current;
      const hasStaleInFlight = inFlightOrder !== null && inFlightOrder <= revocationOrder;
      const hasFreshPostBoundaryInFlight = inFlightOrder !== null && inFlightOrder > revocationOrder;
      const staleCacheNeedsRefetch =
        staleAfterRevocation &&
        hasCachedDetail &&
        !query.isError &&
        !hasFreshPostBoundaryInFlight &&
        (refetchedStaleRef.current?.key !== detailKey ||
          refetchedStaleRef.current.updatedAt !== query.dataUpdatedAt ||
          refetchedStaleRef.current.revocationOrder !== revocationOrder ||
          refetchedStaleRef.current.revokedAt !== revokedAt);
      const shouldRefetch =
        ((epochAdvanced || revokedAdvanced) && (mounted || hasCachedDetail)) ||
        (boundaryOrderAdvanced && hasStaleInFlight) ||
        staleCacheNeedsRefetch;
      if (staleCacheNeedsRefetch) {
        refetchedStaleRef.current = { key: detailKey, updatedAt: query.dataUpdatedAt, revocationOrder, revokedAt };
      }
      if (shouldRefetch) {
        void queryClient.cancelQueries({ queryKey: customBenchmarkKeys.detail(devUserId, benchmarkId), exact: true }).then(
          /** Trigger fresh REST read once canceled in-flight query clears. */
          () => refetch(),
        );
      }
      if (Number.isFinite(readEpoch)) readAtRef.current = readEpoch;
      revokedBoundaryRef.current = Math.max(revokedBoundaryRef.current, revokedAt);
      revocationOrderRef.current = Math.max(revocationOrderRef.current, revocationOrder);
    },
    [
      queryClient,
      devUserId,
      benchmarkId,
      detailKey,
      readEpoch,
      revokedAt,
      revocationOrder,
      refetch,
      zeroActive,
      zeroPending,
      hasCachedDetail,
      staleAfterRevocation,
      query.dataUpdatedAt,
      query.isError,
    ],
  );
  const localErrorOrder = matchingRestState?.latest?.kind === "error" ? matchingRestState.latest.settleOrder : 0;
  const cacheErrorOrder = externalErrorOrder?.key === detailKey ? externalErrorOrder.order : 0;
  const errorOrder = Math.max(localErrorOrder, cacheErrorOrder);
  const latchedRefusal = readRecordedRefusal(queryClient, detailKey, accessKey);
  const latestDataOrder =
    matchingRestState?.latest?.kind === "data" ? matchingRestState.latest.settleOrder : 0;
  const confirmedSuccess =
    query.status === "success" &&
    !query.isError &&
    !query.isFetching &&
    query.data !== undefined &&
    (latchedRefusal === undefined || latestDataOrder > latchedRefusal.refusalOrder);
  const recordedRefusal = zeroDataPresent && !confirmedSuccess ? latchedRefusal : undefined;
  const postZeroRefused =
    zeroDataPresent &&
    ((query.isError && accessFailure(query.error) && errorOrder > activeSnapshotOrder) ||
      recordedRefusal !== undefined);
  const restDataPostZero = matchingRestState?.dataPostZero;
  const restZeroAccessKey = matchingRestState?.dataZeroAccessKey ?? "";
  const restZeroPermKey = matchingRestState?.dataZeroPermKey ?? "";
  useEffect(
    /** Remember post-Zero 401/403/404 refusals (through retries) and settled REST overrides across remounts. */
    () => {
      updatePostZeroOverrides(
        queryClient,
        detailKey,
        /** Keep refusal and detail override metadata synchronized with the settled QueryCache state. */
        (current) => {
          const hasActiveAccessError =
            query.isError && accessFailure(query.error) && errorOrder > activeSnapshotOrder;
          const nextRefusal = resolveNextRefusal(
            current?.refusal,
            accessKey,
            confirmedSuccess,
            hasActiveAccessError,
            query.error,
            query.errorUpdatedAt,
            errorOrder,
          );
          const nextDetail = resolveNextDetail(
            current?.detail,
            restDataPostZero,
            restZeroAccessKey,
            restZeroPermKey,
            query.data,
          );
          if (!nextRefusal && !nextDetail) return undefined;
          return {
            ...(nextRefusal ? { refusal: nextRefusal } : {}),
            ...(nextDetail ? { detail: nextDetail } : {}),
          };
        },
      );
    },
    [
      queryClient,
      detailKey,
      accessKey,
      confirmedSuccess,
      errorOrder,
      activeSnapshotOrder,
      query.isError,
      query.error,
      query.errorUpdatedAt,
      query.data,
      restDataPostZero,
      restZeroAccessKey,
      restZeroPermKey,
    ],
  );
  const postZeroTransientError =
    zeroDataPresent && query.isError && !accessFailure(query.error) && errorOrder > activeDisplayOrder
      ? query.error
      : null;
  const recordedDetail =
    zeroDataPresent ? readRecordedPostZeroDetail(queryClient, detailKey, query.data) : undefined;
  const activeDetailData =
    matchingRestState?.dataPostZero === true ? query.data : recordedDetail?.data ?? query.data;
  const activeZeroAccessKey =
    matchingRestState?.dataPostZero === true ? matchingRestState.dataZeroAccessKey : recordedDetail?.accessKey;
  const activeZeroPermKey =
    matchingRestState?.dataPostZero === true ? matchingRestState.dataZeroPermKey : recordedDetail?.permKey;
  const postZeroRestDetail =
    zeroDataPresent && activeDetailData !== undefined && activeZeroPermKey === snapshotKey ? activeDetailData : undefined;
  const postZeroCapabilityDowngrade =
    zeroDataPresent && postZeroRestDetail === undefined && activeDetailData !== undefined && activeZeroAccessKey === accessKey
      ? activeDetailData
      : undefined;
  return {
    query,
    staleAfterRevocation,
    postZeroRefused,
    latchedRefusalError: postZeroRefused && !query.isError ? recordedRefusal?.error : undefined,
    postZeroTransientError,
    postZeroRestDetail,
    postZeroCapabilityDowngrade,
  };
}

/** One of the caller's custom benchmarks: served from Zero when synced (skipping REST and
 *  `freshAfter` refetches), falling back to REST across `readEpoch` boundaries when Zero is absent. */
export function useCustomBenchmark(devUserId: string, benchmarkId: string, readEpoch = 0) {
  const { identity } = useIdentity();
  const zeroRaw = useZeroCustomBenchmark(benchmarkId, true);
  const zeroPending = zeroRaw === ZERO_PENDING;
  const zeroRevoked = isZeroRevoked(zeroRaw);
  const revokedAt = zeroRevoked ? zeroRaw.zeroReadRevokedAt : 0;
  const zeroRow = zeroRaw && !zeroPending && !zeroRevoked ? zeroRaw : undefined;
  const zeroActive = zeroRow !== undefined;
  const publicOwnerId = zeroRow?.visibility === "public" ? zeroRow.ownerId : undefined;
  const ownerIds = useMemo(
    /** Fetch owner display name only when a replicated public benchmark row is present. */
    () => (publicOwnerId ? [publicOwnerId] : []),
    [publicOwnerId],
  );
  const ownerNames = usePersonNames(ownerIds);
  const zeroData = useMemo(
    /** Build `CustomBenchmark` from replicated row fields and cached owner display name. */
    () =>
      zeroRow
        ? customBenchmarkFromZero(
            zeroRow,
            devUserId,
            identity.role,
            ownerNames.data?.get(zeroRow.ownerId)?.name ?? null,
          )
        : undefined,
    [zeroRow, devUserId, identity.role, ownerNames.data],
  );
  const accessKey = useMemo(
    /** Key replicated access-grant and lifecycle fields independently of display-only updates. */
    () => zeroBenchmarkAccessKey(zeroRow, devUserId, identity.role),
    [zeroRow, devUserId, identity.role],
  );
  const snapshotKey = useMemo(
    /** Snapshot replicated header, permission, count, and viewer role fields. */
    () => zeroBenchmarkSnapshotKey(zeroRow, zeroData?.taskCount, devUserId, identity.role),
    [zeroRow, zeroData?.taskCount, devUserId, identity.role],
  );
  const {
    query,
    staleAfterRevocation,
    postZeroRefused,
    latchedRefusalError,
    postZeroTransientError,
    postZeroRestDetail,
    postZeroCapabilityDowngrade,
  } = useCustomBenchmarkRestFallback({
      devUserId,
      benchmarkId,
      readEpoch,
      revokedAt,
      zeroActive,
      zeroPending,
      zeroDataPresent: zeroData !== undefined,
      accessKey,
      snapshotKey,
    });
  if (zeroData && !postZeroRefused) {
    const mergedZeroData = mergeZeroDetail(zeroData, postZeroRestDetail, postZeroCapabilityDowngrade);
    return {
      ...query,
      data: mergedZeroData,
      isPending: false as const,
      isLoading: false as const,
      isError: postZeroTransientError !== null,
      error: postZeroTransientError,
      status: postZeroTransientError ? ("error" as const) : ("success" as const),
      fromZero: true as const,
    };
  }
  if (zeroPending || (staleAfterRevocation && !query.error)) {
    return {
      ...query,
      data: undefined,
      isPending: true as const,
      isLoading: true as const,
      fromZero: false as const,
    };
  }
  return {
    ...query,
    ...((staleAfterRevocation || postZeroRefused) ? { data: undefined } : {}),
    ...(latchedRefusalError !== undefined
      ? { error: latchedRefusalError, isError: true as const, status: "error" as const }
      : {}),
    fromZero: false as const,
  };
}

export { useBehindForksSummary };

/** Map one replicated custom member row into the `CustomBenchmarkMember` UI shape. */
export function customMemberFromZero(row: ZeroCustomMember): CustomBenchmarkMember {
  return {
    ordinal: row.ordinal,
    runCount: 0,
    gradedTrialCount: undefined,
    canRun: false,
    task: {
      id: row.taskId,
      org: row.org,
      name: row.name,
      title: row.title,
      domain: row.domain ?? null,
      category: row.category ?? null,
      difficulty: row.difficulty ?? null,
      state: row.state as CustomBenchmarkMember["task"]["state"],
      version: row.version,
      digest: row.digest,
      tags: row.tags,
      appSlugs: row.appSlugs,
      createdAt: new Date(row.createdAt).toISOString(),
      provenance: row.provenance as CustomBenchmarkMember["task"]["provenance"],
      primaryDomainKey: row.primaryDomainKey ?? null,
      primaryCapabilityKey: row.primaryCapabilityKey ?? null,
      visibility: row.visibility as CustomBenchmarkMember["task"]["visibility"],
      contributorId: row.contributorId,
      isFork: row.forkedFromDigest !== null && row.forkedFromDigest !== undefined,
      sourceBenchmark: null,
      forkOrigin: null,
    },
  };
}

/** Every member in saved order from Zero when live, falling back to REST page walks. */
export function useCustomBenchmarkMembers(
  devUserId: string,
  benchmarkId: string,
  enabled = true,
  forceRest = false,
) {
  const zero = useZeroCustomMemberList(benchmarkId, enabled && !forceRest);
  const zeroRevoked = isZeroRevoked(zero);
  const zeroList =
    !forceRest && zero !== undefined && zero !== ZERO_PENDING && !zeroRevoked
      ? zero
      : undefined;
  const zeroPending = !forceRest && zero === ZERO_PENDING;
  const restEnabled = enabled && (forceRest || zero === undefined || zeroRevoked);
  const rest = useQuery({
    queryKey: customBenchmarkKeys.members(devUserId, benchmarkId),
    enabled: restEnabled,
    queryFn: async ({ signal }) => {
      const members: CustomBenchmarkMember[] = [];
      for (;;) {
        const page = await fetchCustomBenchmarkMembers(
          benchmarkId,
          { offset: members.length },
          signal,
        );
        members.push(...page.items);
        if (page.items.length === 0 || members.length >= page.total) return members;
      }
    },
  });
  const zeroMembers = useMemo(
    /** Map replicated Zero member rows into `CustomBenchmarkMember` objects. */
    () => (zeroList === undefined ? undefined : zeroList.items.map(customMemberFromZero)),
    [zeroList],
  );
  const zeroKey =
    zeroList === undefined
      ? undefined
      : `${devUserId}|${benchmarkId}|${zeroList.total}|${zeroList.items.map((r) => `${r.ordinal}:${r.taskId}:${r.digest}:${r.title}:${r.state}`).join(",")}`;
  // Retain settled Zero rows while the Tasks tab is hidden so MemberTable keeps unsaved drafts.
  const [retainedZero, setRetainedZero] = useState<{
    key: string;
    devUserId: string;
    benchmarkId: string;
    members: CustomBenchmarkMember[];
  } | null>(null);
  const restFallbackActive = forceRest || (enabled && zero === undefined);
  if (zeroMembers !== undefined && zeroKey !== undefined) {
    if (retainedZero?.key !== zeroKey) {
      setRetainedZero({ key: zeroKey, devUserId, benchmarkId, members: zeroMembers });
    }
  } else if (
    retainedZero !== null &&
    (zeroRevoked ||
      (restFallbackActive && (rest.data !== undefined || rest.error !== null)) ||
      retainedZero.devUserId !== devUserId ||
      retainedZero.benchmarkId !== benchmarkId)
  ) {
    setRetainedZero(null);
  }
  const sameRetained =
    retainedZero?.devUserId === devUserId && retainedZero.benchmarkId === benchmarkId
      ? retainedZero.members
      : undefined;
  const activeZeroMembers =
    zeroMembers ?? (!enabled && !forceRest && !zeroRevoked ? sameRetained : undefined);
  if (activeZeroMembers !== undefined) {
    return {
      ...rest,
      data: activeZeroMembers,
      error: null,
      isPending: false,
      isFetching: false,
      fromZero: true as const,
      restFallbackPending: false as const,
    };
  }
  // Keep settled Zero rows mounted during a non-access REST fallback (counts error or disconnect)
  // until REST answers or fails, while signalling `restFallbackPending` so selection stays gated.
  if (
    restFallbackActive &&
    !zeroRevoked &&
    rest.data === undefined &&
    !rest.error &&
    sameRetained !== undefined
  ) {
    return {
      ...rest,
      data: sameRetained,
      isPending: false,
      fromZero: false as const,
      restFallbackPending: true as const,
    };
  }
  if (zeroPending) {
    return {
      ...rest,
      data: undefined,
      error: null,
      isPending: true,
      isFetching: true,
      fromZero: false as const,
      restFallbackPending: false as const,
    };
  }
  return { ...rest, fromZero: false as const, restFallbackPending: false as const };
}

/** Stale threshold matching QueryClient default so stale refetches revalidate unrunnable ids. */
const UNRUNNABLE_STALE_MS = 30_000;

/** Batched viewer facts for the visible custom member page, caching unrunnable ids in QueryClient
 *  under the `memberCounts` prefix so invalidations or stale refetches refresh them automatically. */
export function useCustomBenchmarkMemberCounts(
  devUserId: string,
  benchmarkId: string,
  taskIds: readonly string[],
  enabled = true,
  membershipKey = "",
) {
  const queryClient = useQueryClient();
  const unrunnableKey = customBenchmarkKeys.memberUnrunnable(devUserId, benchmarkId, membershipKey);
  return useQuery<CustomBenchmarkTaskCounts>({
    queryKey: customBenchmarkKeys.memberCountsForPage(devUserId, benchmarkId, taskIds, membershipKey),
    enabled: enabled && taskIds.length > 0,
    placeholderData: /** Keep same-benchmark unrunnable ids across page flips. */ (previousData, previousQuery) =>
      previousQuery?.queryKey[1] === devUserId && previousQuery?.queryKey[2] === benchmarkId
        ? previousData
        : undefined,
    queryFn: async ({ signal }) => {
      const state = queryClient.getQueryState<readonly string[]>(unrunnableKey);
      const cacheFresh =
        state !== undefined &&
        !state.isInvalidated &&
        state.data !== undefined &&
        Date.now() - state.dataUpdatedAt < UNRUNNABLE_STALE_MS;
      const includeUnrunnable = !cacheFresh;
      const result = await fetchCustomBenchmarkTaskCounts(
        benchmarkId,
        taskIds,
        signal,
        includeUnrunnable,
      );
      if (result.unrunnableTaskIds !== null) {
        queryClient.setQueryData(unrunnableKey, result.unrunnableTaskIds);
        return result;
      }
      // Reconcile fresh visible-page readiness into the cached benchmark-wide unrunnable list.
      const merged = new Set(state?.data ?? []);
      for (const [id, fact] of result.items) {
        if (fact.runReadiness.runnable) merged.delete(id);
        else merged.add(id);
      }
      const nextUnrunnable = [...merged];
      queryClient.setQueryData(unrunnableKey, nextUnrunnable);
      return { ...result, unrunnableTaskIds: nextUnrunnable };
    },
  });
}

/** Refresh members and scores for groups seen settling after the first read, and follow
 * active groups that leave the page until they settle. */
export function useMembersRefreshOnSettle(devUserId: string, source: BenchmarkSource, benchmarkId: string) {
  const queryClient = useQueryClient();
  const groups = useRunGroups(devUserId, source, { limit: 50, offset: 0 });
  const seen = useRef<{ readonly active: ReadonlySet<string>; readonly inactive: ReadonlySet<string> } | null>(null);
  const [offPage, setOffPage] = useState<readonly string[]>([]);
  const followed = useQueries({
    queries: offPage.map((groupId) => ({
      queryKey: ["run-group", devUserId, groupId],
      queryFn: ({ signal }: { signal: AbortSignal }) => fetchRunGroup(groupId, signal),
    })),
  });
  // A followed group re-reads on its own changes until it settles.
  useLiveSubjects(offPage.filter((_, index) => {
    const group = followed[index]?.data;
    return group === undefined || groupActive(group);
  }).map((groupId) => liveSubject.runGroup(groupId)), ["run-group", devUserId]);
  const refresh = useCallback(() => {
    const filters: QueryFilters[] = [
      { queryKey: customBenchmarkKeys.leaderboard(devUserId, benchmarkId) },
      { queryKey: customBenchmarkKeys.memberCounts(devUserId, benchmarkId) },
      { queryKey: customBenchmarkKeys.members(devUserId, benchmarkId), exact: true },
      { queryKey: customBenchmarkKeys.rounds(devUserId, benchmarkId), exact: true },
    ];
    for (const filter of filters) {
      // Cancel a running read too: it may have started before grades were committed.
      void queryClient.cancelQueries(filter).then(() => queryClient.invalidateQueries(filter));
    }
  }, [benchmarkId, devUserId, queryClient]);

  useEffect(() => {
    const items = groups.data?.items;
    if (!items) return;
    const active = new Set(items.filter(groupActive).map((group) => group.groupId));
    const inactive = new Set(items.filter((group) => !groupActive(group)).map((group) => group.groupId));
    const previous = seen.current;
    seen.current = { active, inactive: new Set([...(previous?.inactive ?? []), ...inactive]) };
    // Review note: the first answer is what this page opened on, so its groups restart nothing;
    // doing so restarted three reads on every open. A group settling between those reads and this
    // answer can leave Tasks run counts behind until the next settle or reload: the leaderboard
    // follows its stored row and rounds hear `user_runs:`. Closing it needs a finish time on groups.
    if (!previous) return;
    if ([...inactive].some((id) => !previous.inactive.has(id))) refresh();
    const left = [...previous.active].filter((id) => !active.has(id) && !inactive.has(id));
    if (left.length > 0) setOffPage((current) => [...new Set([...current, ...left])]);
  }, [groups.data, refresh]);

  const settledKey = offPage
    .filter((_, index) => {
      const group = followed[index]?.data;
      return group !== undefined && !groupActive(group);
    })
    .join();
  const handled = useRef(new Set<string>());
  useEffect(() => {
    const fresh = settledKey.split(",").filter((id) => id && !handled.current.has(id));
    if (fresh.length === 0) return;
    for (const id of fresh) handled.current.add(id);
    refresh();
  }, [settledKey, refresh]);
}

/** The benchmark's rounds; they re-read as the viewer's runs change and when stored
 *  scores commit, and `useMembersRefreshOnSettle` re-reads them as each listed group settles. */
export function useCustomBenchmarkRounds(devUserId: string, benchmarkId: string) {
  const queryKey = customBenchmarkKeys.rounds(devUserId, benchmarkId);
  const rounds = useQuery({
    queryKey,
    queryFn: ({ signal }) => fetchCustomBenchmarkRounds(benchmarkId, signal),
  });
  // The open scores subject stays on while scores are settled: a rounds store
  // that marks no board never sets scoresUpdating, and that commit is the event.
  useLiveSubjects([liveSubject.userRuns(devUserId), liveSubject.scores], queryKey);
  return rounds;
}


/** Benchmarks explicitly shared with the signed-in account. */
export function useSharedBenchmarks(userId: string) {
  return useQuery({
    queryKey: customBenchmarkKeys.shared(userId),
    queryFn: ({ signal }) => fetchSharedCustomBenchmarks(signal),
  });
}

/** Published benchmarks from one live list, searched locally or through the REST fallback. */
export function useCommunityBenchmarks(userId: string, filters: CommunityFilters = {}) {
  const { identity } = useIdentity();
  const zero = useZeroCommunityBenchmarks(true);
  const rows = Array.isArray(zero) ? zero : undefined;
  const hasRows = rows !== undefined;
  const ownerIds = useMemo(/** Gather the published owners. */ () => rows ? rows.map(/** Select the owner. */ (row) => row.ownerId) : [], [rows]);
  const names = usePersonNames(ownerIds);
  const { requestSearch, search, tooLong } = normalizeCommunitySearch(filters.q ?? "");
  const searchTooLongError = useMemo(
    /** Create this hook's stable error only when local rows are available. */
    () => hasRows && tooLong ? communitySearchTooLongError() : null,
    [hasRows, tooLong],
  );
  const queryKey = customBenchmarkKeys.community(userId, filters);
  useLiveSubjects(zero !== ZERO_PENDING && !rows ? [liveSubject.community] : [], queryKey);
  const query = useQuery({
    queryKey,
    enabled: zero !== ZERO_PENDING && !rows,
    staleTime: 0,
    queryFn: /** Read the fallback list. */ ({ signal }) => fetchCommunityBenchmarks(filters, signal),
  });
  const data = useMemo(/** Keep a card list stable until its source or filters change. */ () => rows && !tooLong
    ? rows.filter(/** Apply literal text and taxonomy filters. */ (row) => (!search || row.name.toLowerCase().includes(search) || row.description.toLowerCase().includes(search))
        && (!filters.domain || row.domainKeys.includes(filters.domain))
        && (!filters.capability || row.capabilityKeys.includes(filters.capability)))
      .map(/** Build the viewer's card fields. */ (row) => customBenchmarkFromZero(row, userId, identity.role, names.data?.get(row.ownerId)?.name ?? null))
    : undefined, [rows, tooLong, search, filters.domain, filters.capability, userId, identity.role, names.data]);
  if (hasRows && tooLong) {
    const result = { ...query, data: undefined, error: searchTooLongError!, status: "error" as const,
      isError: true as const, isSuccess: false as const, isPending: false as const, isLoading: false as const };
    return { ...result, refetch: /** Retrying a local validation refusal does not read REST. */ async () => result };
  }
  if (data) return { ...query, data, isPending: false as const, isLoading: false as const, isError: false as const, isSuccess: true as const, error: null, status: "success" as const };
  if (zero === ZERO_PENDING) return { ...query, data: undefined, error: null, status: "pending" as const, isError: false as const, isSuccess: false as const, isPending: true as const, isLoading: true as const };
  // A failed fallback search can retain ids from an earlier, no longer current answer.
  if (requestSearch && query.isError) return { ...query, data: undefined };
  return query;
}
