import type { Role } from "@/contracts";
import { accessFailure, ownAccessFailure, useBenchmarkQuery } from "@/lib/benchmark-query";
import { type QueryClient, type QueryFilters, type UseQueryResult, hashKey, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { benchmarkFlags, isAdminRole, MEMBER_KEY } from "../../../services/zero/src/benchmark-flags";
import { useFirstReadsEnabled } from "@/lib/first-read-wait";
import { useIdentity } from "@/lib/identity";
import { liveSubject, useLiveReads, useLiveSubjects } from "@/lib/live-events";
import { refusedRun } from "@/lib/query-client";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { useZeroFallbackBoundary, useZeroRestQuery } from "@/lib/zero-revocation-gate";
import { useScoreReadEnabled } from "@/lib/zero-leaderboard-page";
import {
  isZeroRevoked,
  useZeroBenchmarkList,
  useZeroCommunityBenchmarks,
  useZeroCustomBenchmark,
  useZeroAuthorizedBenchmarkRounds,
  useZeroCustomBenchmarkRounds,
  useZeroCustomMemberPage,
  useZeroRunGroupActivity,
  type ZeroCustomBenchmark,
} from "@/lib/zero-reads";

import { useBehindForksSummary } from "./behind-forks-hooks";
import { communitySearchTooLongError, normalizeCommunitySearch } from "./community-search";
import { customBenchmarkKeys } from "./custom-benchmark-keys";
import {
  fetchCommunityBenchmarks,
  fetchCustomBenchmark,
  fetchCustomBenchmarks,
  fetchOrganizationBenchmarks,
  fetchSharedCustomBenchmarks,
  type CommunityFilters,
  type CustomBenchmark,
} from "./custom-benchmarks-client";
import { useCustomBenchmarkMembers } from "./custom-benchmark-members-hooks";
import { authorizedRoundsFromZero, fetchCustomBenchmarkRounds, roundsFromZero } from "./custom-benchmark-rounds-client";
import { usePersonNames } from "./person-names-hooks";
import { fetchRunGroup, type BenchmarkSource, type RunGroup } from "./run-groups-client";
import { groupActive, ownRunGroupsQuery, useRestRunGroups } from "./run-groups-hooks";
import { BUNDLED_TAXONOMY_REGISTRY } from "./taxonomy-registry";

export { customBenchmarkKeys };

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

/** Whether the viewer is in the shared organization the benchmark belongs to. */
function isMember(row: ZeroCustomBenchmark): boolean {
  return [...(row.keys ?? [])].some(/** A key of the viewer's own organization. */ (held) => held.key.startsWith(MEMBER_KEY));
}

/** Whether only the organization opens the row to the viewer, who may then not read every task in it. */
function readsAsMember(row: ZeroCustomBenchmark, viewerUserId: string, viewerRole: Role): boolean {
  const shared = [...(row.viewerShare ?? [])].some(/** A grant to the viewer by name. */ (share) => share.userId === viewerUserId);
  return isMember(row) && row.visibility === "private" && row.ownerId !== viewerUserId && !shared && !isAdminRole(viewerRole);
}

/** The replicated header, which counts for a member only the tasks open to them, once the replica has counted those. */
function useZeroHeader(benchmarkId: string, viewerUserId: string, viewerRole: Role): ReturnType<typeof useZeroCustomBenchmark> {
  const header = useZeroCustomBenchmark(benchmarkId, true);
  const asMember =
    header !== undefined && header !== ZERO_PENDING && !isZeroRevoked(header) && readsAsMember(header, viewerUserId, viewerRole)
      ? header
      : undefined;
  const open = useZeroCustomMemberPage(asMember && { benchmarkId: asMember.benchmarkId, limit: 1 }, asMember !== undefined);
  return useMemo(
    /** Replace a member's stored counts with the total their own keys open. */
    () => {
      if (asMember === undefined) return header;
      if (open === undefined || open === ZERO_PENDING || isZeroRevoked(open)) return open;
      return { ...asMember, approvedTaskCount: open.total, unapprovedCounts: [] };
    },
    [asMember, header, open],
  );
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
    member: isMember(row),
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

/** Read the signed-in account's own custom benchmarks. */
export function useCustomBenchmarks(devUserId: string, enabled = true) {
  return useBenchmarkList("own", devUserId, enabled);
}

/** Read a viewer's benchmark list live, clearing out-of-date REST data before falling back. */
function useBenchmarkList(list: "own" | "shared", userId: string, enabled = true) {
  const { identity } = useIdentity();
  const client = useQueryClient();
  const active = enabled && identity.userId === userId;
  const zero = useZeroBenchmarkList(list, active);
  const rows = active && Array.isArray(zero) ? zero : undefined;
  const ownerIds = useMemo(/** Get the owner of each current card. */ () =>
    rows?.map(/** Select the owner. */ row => row.ownerId) ?? [], [rows]);
  const names = usePersonNames(ownerIds);
  const fromZero = rows !== undefined;
  const fallback = active && !fromZero && zero !== ZERO_PENDING;
  const queryKey = useMemo(/** Scope REST cancellation to this viewer and list. */ () =>
    list === "own" ? customBenchmarkKeys.list(userId) : customBenchmarkKeys.shared(userId), [list, userId]);
  const lost = useZeroFallbackBoundary(queryKey, fromZero, fallback);
  const revokedAt = isZeroRevoked(zero) ? Math.max(zero.zeroReadRevokedAt, lost ?? 0) : lost;
  const fetchList = list === "own" ? fetchCustomBenchmarks : fetchSharedCustomBenchmarks;
  const { rest, gate, viaRest } = useZeroRestQuery({
    queryKey,
    queryFn: /** Request the matching REST list. */ ({ signal }) => fetchList(signal),
    ...(list === "own" ? { refetchOnWindowFocus: true } : {}),
  }, { enabled: active, fromZero, fallback, revokedAt });
  useEffect(/** Abort an obsolete fallback after Zero answers. */ () => {
    if (fromZero && !viaRest && rest.isFetching) void client.cancelQueries({ queryKey, exact: true });
  }, [client, fromZero, queryKey, rest.isFetching, viaRest]);
  const data = useMemo(/** Build cards from the current replica rows and owner names. */ () =>
    rows?.map(/** Map one card with its owner name. */ row => customBenchmarkFromZero(row, userId, identity.role, names.data?.get(row.ownerId)?.name ?? null)),
  [rows, userId, identity.role, names.data]);

  if (active && gate.refusalError instanceof Error) {
    return { ...rest, data: undefined, error: gate.refusalError, status: "error" as const,
      isError: true, isSuccess: false, isPending: false, isLoading: false };
  }
  if (data !== undefined) {
    return { ...rest, data, error: null, status: "success" as const,
      isError: false, isSuccess: true, isPending: false, isLoading: false };
  }
  if (!viaRest || gate.maskCachedData) {
    return { ...rest, data: undefined, error: null, status: "pending" as const,
      isError: false, isSuccess: false, isPending: true, isLoading: active };
  }
  return rest;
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
    String(isMember(row)),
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
  // Review finding (an identity change leaves Zero's rows up) shown invalid: a changed identity
  // gets a new query client, and only another read's refusal leaves the 401 stand-in.
  const postZeroRefused =
    zeroDataPresent &&
    ((query.isError && ownAccessFailure(query.error) && errorOrder > activeSnapshotOrder) ||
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
            query.isError && ownAccessFailure(query.error) && errorOrder > activeSnapshotOrder;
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
  const header = useCustomBenchmarkHeader(devUserId, benchmarkId);
  return useCustomBenchmarkDetail(devUserId, benchmarkId, readEpoch, header.zeroRaw);
}

/** Resolve ownership before the leaderboard read that supplies the detail's REST boundary. */
export function useCustomBenchmarkHeader(devUserId: string, benchmarkId: string) {
  const { identity } = useIdentity();
  const zeroRaw = useZeroHeader(benchmarkId, devUserId, identity.role);
  const ownerId = zeroRaw === ZERO_PENDING ? null : zeroRaw && !isZeroRevoked(zeroRaw) ? zeroRaw.ownerId : undefined;
  return {zeroRaw, ownerId};
}

/** Combine the replicated header with the fallback for the current authorization epoch. */
export function useCustomBenchmarkDetail(devUserId: string, benchmarkId: string, readEpoch: number, zeroRaw: ReturnType<typeof useZeroHeader>) {
  const { identity } = useIdentity();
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

export { useBehindForksSummary, useCustomBenchmarkMembers };

/** How many groups the settle watcher reads in one request. */
const SETTLE_PAGE = 50;

/** Whether *group* has work queued or running, null when its trial data is withheld. */
const knownActive = (group: RunGroup) => (group.trialDataVisible === false ? null : groupActive(group));

/** What *read* answered, or undefined while it is read again or after it failed: a cached answer can predate a run.
 *  Its query needs `staleTime: 0`, or a recent cached answer is used with no new read. */
const currentAnswer = <Data>(read: Pick<UseQueryResult<Data>, "data" | "status" | "fetchStatus">) =>
  (read.status === "success" && read.fetchStatus === "idle" ? read.data : undefined);

/** Each group's activity by id: every listed group from Zero, with the viewer's own withheld ones read over REST,
 *  else REST's first page. Undefined while neither answers. */
function useGroupActivity(devUserId: string, source: BenchmarkSource, benchmarkId: string, enabled: boolean) {
  const rows = useZeroRunGroupActivity(benchmarkId, enabled);
  const { groups, gate, viaRest } = useRestRunGroups(devUserId, source, { limit: SETTLE_PAGE, offset: 0 }, enabled, rows, Array.isArray(rows), 0);
  const listed = Array.isArray(rows) && !viaRest ? rows : undefined;
  // A withheld group's stored row is one unknown for every reader (ADR-0127); one stored under someone else is not asked for.
  const ownIds = (listed ?? []).filter(({ active, submittedBy }) => active === null && (submittedBy ?? devUserId) === devUserId).map(({ groupId }) => groupId);
  const ownPages = Array.from({ length: Math.ceil(ownIds.length / SETTLE_PAGE) }, (_, index) => ownIds.slice(index * SETTLE_PAGE, (index + 1) * SETTLE_PAGE));
  const ownReads = ownPages.map((ids) => ownRunGroupsQuery(devUserId, source, SETTLE_PAGE, ids));
  const ownSubjects = ownPages.map((ids) => ids.map(liveSubject.runGroup).filter((subject): subject is string => subject !== null));
  // The usual catch-up stays: a withheld row never says whether anything is still running.
  useLiveReads(ownReads.map(({ queryKey }, index) => ({ subjects: ownSubjects[index], queryKey })));
  const ownEnabled = useFirstReadsEnabled(ownReads.map(({ queryKey }, index) => ({
    key: hashKey(queryKey),
    subjects: ownSubjects[index],
  })));
  const own = useQueries({
    queries: ownReads.map((read, index) => ({ ...read, staleTime: 0, enabled: ownEnabled[index] })),
    combine: (reads) => reads.flatMap((read) => currentAnswer(read)?.items ?? []),
  });
  const page = viaRest && !gate.maskCachedData ? currentAnswer(groups)?.items : undefined;
  const active = useMemo(() => {
    /** Each group's id with its known activity. */
    const read = (items: readonly RunGroup[]) => items.map((group) => [group.groupId, knownActive(group)] as const);
    if (listed) return new Map([...listed.map((row) => [row.groupId, row.active] as const), ...read(own)]);
    return page && new Map(read(page));
  }, [listed, own, page]);
  return { active, whole: listed !== undefined };
}

/** Refresh members, rounds and scores as each group settles after the first answer, and follow active groups
 *  that leave REST's page until they settle; groups are read only once `enabled`. */
export function useMembersRefreshOnSettle(devUserId: string, source: BenchmarkSource, benchmarkId: string, enabled = true) {
  const queryClient = useQueryClient();
  const { active, whole } = useGroupActivity(devUserId, source, benchmarkId, enabled);
  // Review finding (`seen` outlives a closed gate, so reopening can reread), shown invalid: a group that settled meanwhile left
  // the cached members behind, so that reread is the update and a reset would miss it; with nothing settled, none happens.
  const seen = useRef<{ readonly viewer: string; readonly active: Map<string, boolean | null> } | null>(null);
  const [offPage, setOffPage] = useState<readonly string[]>([]);
  // Review finding (followed groups keep reading while `enabled` is false), shown invalid: a followed group was already seen
  // active, and following it until it settles is this hook's job; its REST read and live subject never queue in Zero's sync
  // worker, which the wait is for, and a first open of Tasks follows none, since `offPage` fills only from groups read.
  const followed = useQueries({
    queries: offPage.map((groupId) => ({
      queryKey: ["run-group", devUserId, groupId],
      queryFn: ({ signal }: { signal: AbortSignal }) => fetchRunGroup(groupId, signal),
      staleTime: 0,
    })),
    /** Each followed group's current activity, null once its detail is withheld or refused. */
    combine: (reads) => reads.flatMap((read, index) => {
      const group = currentAnswer(read);
      if (group) return [{ groupId: group.groupId, active: knownActive(group) }];
      return read.fetchStatus === "idle" && refusedRun(read.error) ? [{ groupId: offPage[index], active: null }] : [];
    }),
  });
  // A followed group re-reads on its own changes, and no other's, until it settles.
  useLiveReads(offPage.map((groupId) => ({ subjects: [liveSubject.runGroup(groupId)], queryKey: ["run-group", devUserId, groupId] })));
  const refresh = useCallback(() => {
    const filters: QueryFilters[] = [
      { queryKey: customBenchmarkKeys.leaderboard(devUserId, benchmarkId) },
      { queryKey: customBenchmarkKeys.members(devUserId, benchmarkId), exact: true },
      { queryKey: customBenchmarkKeys.rounds(devUserId, benchmarkId), exact: true },
    ];
    for (const filter of filters) {
      // Cancel a running read too: it may have started before grades were committed.
      void queryClient.cancelQueries(filter).then(() => queryClient.invalidateQueries(filter));
    }
  }, [benchmarkId, devUserId, queryClient]);

  useEffect(() => {
    if (!active) return;
    // Review note: the first answer is what this page opened on, so its groups restart nothing;
    // doing so restarted three reads on every open. A group settling between those reads and this
    // answer can leave Tasks run counts behind until the next settle or reload: the leaderboard
    // follows its stored row and rounds hear `user_runs:`. Closing it needs a finish time on groups.
    const before = seen.current?.viewer === devUserId ? seen.current.active : undefined;
    // Zero lists every group, so one it no longer names is forgotten; REST's page leaves the others as they were.
    const known = new Map(whole ? [] : before);
    let settled = false;
    for (const [groupId, now] of active) {
      const last = before?.get(groupId);
      // An unknown never settles a group: it keeps what was known, or is only noted on the first answer.
      if (now !== null) known.set(groupId, now);
      else if (last !== undefined || !before) known.set(groupId, last ?? null);
      if (before && now === false && (last === undefined || last)) settled = true;
    }
    seen.current = { viewer: devUserId, active: known };
    if (settled) refresh();
    const left = [...known].flatMap(([groupId, now]) => (now && !active.has(groupId) ? [groupId] : []));
    setOffPage((current) => (current.join() === left.join() ? current : left));
  }, [active, whole, devUserId, refresh]);

  useEffect(() => {
    const known = seen.current?.active;
    const ended = followed.filter(({ groupId, active }) => !active && known?.get(groupId));
    if (!known || ended.length === 0) return;
    for (const { groupId, active } of ended) {
      // One this viewer can no longer read is forgotten, so it counts as new if it comes back finished.
      if (active === null) known.delete(groupId);
      else known.set(groupId, false);
    }
    setOffPage((current) => current.filter((groupId) => !ended.some((group) => group.groupId === groupId)));
    if (ended.some(({ active }) => active === false)) refresh();
  }, [followed, refresh]);
}

/** Prefer the signed-in grant, then the viewer's own audience's. Keep the checked read subscribed to run and score changes during fallback. */
export function useCustomBenchmarkRounds(devUserId: string, benchmarkId: string) {
  const client = useQueryClient();
  const queryKey = useMemo(/** Scope both cancellation and refresh to this tab. */ () =>
    customBenchmarkKeys.rounds(devUserId, benchmarkId), [devUserId, benchmarkId]);
  const shared = useZeroCustomBenchmarkRounds(benchmarkId);
  const authorized = useZeroAuthorizedBenchmarkRounds(benchmarkId);
  const page = useMemo(/** Decode each new answer once; a wait or a withdrawal decodes to none. */ () =>
    roundsFromZero(benchmarkId, shared) ?? authorizedRoundsFromZero(devUserId, benchmarkId, authorized), [authorized, benchmarkId, devUserId, shared]);
  // A withdrawn answer also waits for the other read, which may be about to replace it; each wait ends at its own deadline.
  const fallback = !page && shared !== ZERO_PENDING && authorized !== ZERO_PENDING;
  const lost = useZeroFallbackBoundary(queryKey, !!page, fallback);
  const withdrawals = [shared, authorized].flatMap(/** When either answer was withdrawn. */ (row) => isZeroRevoked(row) ? [row.zeroReadRevokedAt] : []);
  const revokedAt = withdrawals.length ? Math.max(...withdrawals, lost ?? 0) : lost;
  const subscribed = useScoreReadEnabled(queryKey, devUserId);
  const { rest, gate, viaRest } = useZeroRestQuery({
    queryKey,
    queryFn: /** Read the benchmark rounds. */ ({ signal }) => fetchCustomBenchmarkRounds(benchmarkId, signal),
  }, { enabled: subscribed, fromZero: !!page, fallback, revokedAt });
  const fromZero = !!page && !gate.refusalError;
  useEffect(/** A late reply must not populate the cache after a grant takes over. */ () => {
    if (fromZero) void client.cancelQueries({ queryKey, exact: true });
  }, [client, fromZero, queryKey]);

  if (fromZero) return { data: page, error: null, isPending: false as const };
  if (gate.refusalError instanceof Error) return { data: undefined, error: gate.refusalError, isPending: false as const };
  if (!viaRest || gate.maskCachedData) return { data: undefined, error: null, isPending: true as const };
  return rest;
}


/** Benchmarks explicitly shared with the signed-in account. */
export function useSharedBenchmarks(userId: string) {
  return useBenchmarkList("shared", userId);
}

/** Private benchmarks other members made in the signed-in account's shared organization, *organizationId*. */
export function useOrganizationBenchmarks(userId: string, organizationId: string | undefined) {
  return useQuery({
    queryKey: customBenchmarkKeys.organization(userId, organizationId ?? ""),
    queryFn: /** Read the whole list. */ ({ signal }) => fetchOrganizationBenchmarks(signal),
    enabled: Boolean(organizationId),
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
