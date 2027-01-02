"use client";

import { isZeroRevoked, useZeroAgentPickCards, useZeroAgentVerdicts, useZeroDataset, useZeroDatasetFacetCounts, useZeroDatasetFacets, useZeroDatasetRoundMembers, useZeroDatasetRounds, useZeroDatasetSearchWords, useZeroDatasets, useZeroJudgeSources, useZeroReadRevokedAt, useZeroTaskDisplay, useZeroTaskFacets, type ZeroAgentVerdict, type ZeroDatasetRounds } from "@/lib/zero-reads";
import { startLeaderboardRead } from "./leaderboard-filters";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { selectZeroIncompleteRow, selectZeroRounds, selectedZeroRoundsToPage } from "@/lib/zero-dataset-rounds";

import { accessFailure, useBenchmarkQuery } from "@/lib/benchmark-query";
import { isKeyAccessRefused, isQueryAccessRefused, nextRevocationBoundary, scopeRefusal, useQueryScopeAccessRefused, useZeroFallbackBoundary, useZeroRestQuery, useZeroRevocationGate, useZeroRevocationReset } from "@/lib/zero-revocation-gate";

import { retainedMetricsSchema } from "@/lib/retained-metrics";

import { isTeamRun } from "@/lib/team-run";
import { TERMINAL_JOB_STATUSES } from "@/lib/job-status";

import { liveSubject, useLiveEvents, useLiveSubjects } from "@/lib/live-events";
import { useLeaderboardRestEnabled } from "@/lib/first-read-wait";

/**
 * The host's data layer: TanStack Query over `client.ts`, assembled into the
 * envelopes `ModuleHost` expects.
 *
 * This is the only place that knows both "how to fetch" and "what the module
 * contract is named". Modules see neither.
 */

import {
  hashKey,
  type QueryClient,
  type UseQueryResult,
  useInfiniteQuery,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import type {
  AgentRosterEntry,
  AgentVerdict,
  CliListing,
  UnreadableAgent,
  Credential,
  CredentialDraft,
  CredentialPatch,
  EndpointDraft,
  EndpointPatch,
  StudioLoadRequest,
  StudioLoadStatus,
  Task,
  TaskProvenance,
  Transcript,
  TranscriptStep,
} from "@/contracts";
import type { AtifStep, AtifTrajectory } from "@/contracts/atif";
import {
  MISSING_RESULT_KEY,
  RESULT_ERROR_KEY,
  extractFinalThinkingTokens,
  extractStepThinkingTokens,
  mergeSteps,
  parseObservation,
  redactArtifact,
} from "@/lib/atif";
import {
  cardCovers,
  type CardPick,
  cardRowKey,
  LISTING_DEADLINE_MS,
  rowCredentials,
  rowIsListing,
  stalledIfOverdue,
  withListingWait,
} from "@/lib/harness-versions";
import type { ActionEnvelope, ResourceEnvelope } from "@/modules/types";

import * as api from "./client";
import { useVaultReplica } from "./vault-zero";
import { endpointQueryKey, useVaultEndpoints } from "./vault-endpoints";
import { taskPreviewQuery } from "./task-preview-query";
import { trialDetailQuery } from "./trial-detail-query";
import { usePreparedDisplay, type TranscriptReadState } from "./prepared-display-hooks";
import { usePersonNames } from "./person-names-hooks";
import { PreparedDisplayUnsupported } from "./prepared-display";
import type { RunLaunchRequest } from "./run-setup";
import * as authoringApi from "./authoring-client";
import * as fixtures from "./fixtures";
import * as datasetApi from "./dataset-client";
import { classifyDatasetFilters, datasetFacetsFromZero, splitSearchWords } from "./dataset-facets-zero";
import { taskFacetsFromGroups } from "./task-facets-zero";
import { useDatasetRestFallback } from "./dataset-zero-fallback";
import {
  datasetCollectionFromZero,
  datasetCollectionFromZeroMetadata,
  datasetCollectionFromZeroTaxonomy,
  datasetDetailFromZero,
} from "./datasets-zero";
import * as forkComparisonApi from "./fork-comparison-client";
import {
  fetchRecordedTrajectory,
  isLiveTrialReference,
  streamTrial,
  TrialStreamError,
  type LiveTrialState,
  type TrialStreamEvent,
} from "./trial-stream";

/** Mutation keys a draft's writers share, so Save version can wait on them. */
export const draftMutationKeys = {
  /** Any write that advances the draft's revision: instruction, apps, compile. */
  write: (draftId: string) => ["draft-write", draftId] as const,
  /** Saving the draft as its task's next private version. */
  saveVersion: (draftId: string) => ["draft-save-version", draftId] as const,
};

/** Every read of one draft is keyed under this root, so one prefix reaches them all. */
const draftRoot = (draftId: string) => ["draft", draftId] as const;

export { useCorpusTasks } from "./corpus-task-hooks";
export { useCanonicalTaskPage } from "./canonical-task-page";

export const queryKeys = {
  taskList: (
    devUserId: string,
    offset: number,
    limit: number,
    filters?: api.TaskListFilters,
  ) =>
    [
      "tasks",
      devUserId,
      offset,
      limit,
      filters?.contributorId ?? "",
      filters?.provenance ?? "",
      filters?.forked === undefined ? "" : filters.forked ? "forked" : "unforked",
    ] as const,
  task: (taskId: string | undefined) => ["task", taskId ?? ""] as const,
  previewWorkspace: (taskId: string | undefined, devUserId: string | undefined) =>
    ["task-preview-workspace", taskId ?? "", devUserId ?? ""] as const,
  authoringWorkspace: (taskId: string | undefined, devUserId: string | undefined) =>
    ["task", taskId ?? "", devUserId ?? "", "authoring"] as const,
  draft: draftRoot,
  draftAuthoring: (draftId: string, devUserId: string) =>
    [...draftRoot(draftId), devUserId, "authoring"] as const,
  draftList: (devUserId: string) => ["drafts", devUserId] as const,
  criteria: (taskId: string | undefined) => ["task", taskId ?? "", "criteria"] as const,
  trials: (taskId: string | undefined) => ["task", taskId ?? "", "trials"] as const,
  transcript: (trialId: string, devUserId = "") =>
    ["trial", trialId, devUserId, "transcript"] as const,
  grade: (trialId: string, devUserId = "") =>
    ["trial", trialId, devUserId, "grade"] as const,
  trialTask: (trialId: string, devUserId: string) =>
    ["trial", trialId, devUserId, "task"] as const,
  credentials: (devUserId: string) => ["credentials", devUserId] as const,
  credentialUsage: (devUserId: string) =>
    ["credentials", devUserId, "usage"] as const,
  credentialOptions: (devUserId: string) =>
    ["credential-options", devUserId] as const,
  endpoints: endpointQueryKey,
  // The credential is a suffix, so the bare key still invalidates every listing.
  judgeCatalog: (devUserId: string, credentialId = "") =>
    credentialId
      ? (["judge-catalog", devUserId, credentialId] as const)
      : (["judge-catalog", devUserId] as const),
  // `pluginPicks` is the plugin picker's roster, a suffix so the bare key invalidates both.
  agents: (devUserId: string, pluginPicks = false) =>
    pluginPicks ? (["agents", devUserId, "plugin-picks"] as const) : (["agents", devUserId] as const),
  // Under `agents`, so a roster invalidation refetches every picked agent; `version` is the
  // card's release ("" for newest), `credentials` the sign-ins it names (`rowCredentials`).
  agentModels: (
    devUserId: string,
    name: string,
    version = "",
    pluginPicks = false,
    credentials = "",
  ) =>
    pluginPicks
      ? (["agents", devUserId, "models", name, version, credentials, "plugin-picks"] as const)
      : (["agents", devUserId, "models", name, version, credentials] as const),
  job: (jobId: string, devUserId = "") => ["job", jobId, devUserId] as const,
  launchTask: (taskId: string, devUserId: string) =>
    ["launch-task", taskId, devUserId] as const,
  activeRun: (taskId: string, devUserId: string) =>
    ["active-run", taskId, devUserId] as const,
  forkComparisonDraft: (draftId: string, devUserId: string) =>
    [...draftRoot(draftId), devUserId, "comparison-draft"] as const,
  forkComparisonParent: (
    parentTaskId: string,
    parentDigest: string,
    devUserId: string,
  ) =>
    [
      "task",
      parentTaskId,
      parentDigest,
      devUserId,
      "comparison-parent",
    ] as const,
  datasets: (devUserId: string) => ["datasets", devUserId] as const,
  dataset: (datasetId: string, devUserId: string) =>
    ["datasets", devUserId, datasetId] as const,
  taskManifest: (taskId: string, devUserId: string) =>
    ["task", taskId, devUserId, "manifest"] as const,
  taskFile: (taskId: string, path: string | null, devUserId: string) =>
    ["task", taskId, devUserId, "file", path] as const,
  taxonomyFacets: (field: datasetApi.TaxonomyField, devUserId: string) =>
    ["taxonomy-facets", field, devUserId] as const,
  benchmarkTaxonomyFacets: (
    datasetId: string,
    field: datasetApi.TaxonomyField,
    devUserId: string,
    filterValue = "",
  ) =>
    filterValue
      ? (["benchmark-taxonomy-facets", datasetId, field, devUserId, filterValue] as const)
      : (["benchmark-taxonomy-facets", datasetId, field, devUserId] as const),
  taskRuns: (taskId: string, devUserId: string) =>
    ["task", taskId, devUserId, "runs"] as const,
};

/** Roots whose second part is a task id, named by the registry above so a rename follows. */
const TASK_ROOTS = new Set<unknown>([
  queryKeys.task("")[0],
  queryKeys.previewWorkspace("", "")[0],
  queryKeys.launchTask("", "")[0],
  queryKeys.activeRun("", "")[0],
]);
/** Whether *queryKey* reads the task version *taskId*, so deleting it can forget the read. */
export function readsTask(queryKey: readonly unknown[], taskId: string): boolean {
  return TASK_ROOTS.has(queryKey[0]) && queryKey[1] === taskId;
}

/** How long a gate start listens for its job before giving up on seeing it run. */
const STARTED_GATE_GRACE_MS = 8_000;

interface ActiveRunState {
  readonly active: api.PlatformJob | null;
  readonly trackedJobId?: string;
  readonly latestSeen?: api.PlatformJob;
}

export type PlatformRunSubject =
  | string
  | { readonly draftId: string; readonly revisionId: string };

function runSubjectKey(subject: PlatformRunSubject): string {
  return typeof subject === "string"
    ? subject
    : `draft:${subject.draftId}:${subject.revisionId}`;
}

function newestServerJob(
  current: api.PlatformJob | null | undefined,
  incoming: api.PlatformJob,
): api.PlatformJob {
  if (!current) return incoming;
  const submittedDifference =
    Date.parse(incoming.submittedAt) - Date.parse(current.submittedAt);
  if (submittedDifference !== 0) {
    return submittedDifference > 0 ? incoming : current;
  }
  if (incoming.id === current.id) return incoming;
  return incoming.id > current.id ? incoming : current;
}

function reconcileActiveRun(
  current: ActiveRunState | undefined,
  incoming: ActiveRunState,
): ActiveRunState {
  if (!incoming.active) {
    return {
      active: null,
      trackedJobId: current?.trackedJobId,
      latestSeen: current?.latestSeen ?? current?.active ?? undefined,
    };
  }
  const latestSeen = newestServerJob(
    current?.latestSeen ?? current?.active,
    incoming.active,
  );
  if (current && latestSeen.id !== incoming.active.id) return current;
  return { active: incoming.active, trackedJobId: incoming.active.id, latestSeen };
}

/** Launch one run, then follow its durable job row's changes until Harbor is terminal. */
export function usePlatformRun(
  subject: PlatformRunSubject,
  devUserId: string,
  initialJobId?: string,
) {
  const queryClient = useQueryClient();
  const taskId = typeof subject === "string" ? subject : null;
  const exactJobId = initialJobId;
  const draftSubject = typeof subject === "string" ? null : subject;
  const subjectKey = runSubjectKey(subject);
  const taskResolution = useQuery({
    queryKey: queryKeys.launchTask(subjectKey, devUserId),
    queryFn: () => api.resolveLaunchTaskId(taskId as string),
    enabled: taskId !== null,
    retry: false,
  });
  const launchKey = `${subjectKey}\u0000${devUserId}`;
  const [pending, setPending] = useState<Record<string, number>>({});
  const [launchErrors, setLaunchErrors] = useState<Record<string, Error | null>>(
    {},
  );
  const launch = useMutation({ mutationFn: api.startRun });
  const activeRunKey = useMemo(
    () => queryKeys.activeRun(subjectKey, devUserId),
    [subjectKey, devUserId],
  );
  const activeRun = useQuery<
    ActiveRunState,
    Error,
    ActiveRunState,
    ReturnType<typeof queryKeys.activeRun>
  >({
    queryKey: activeRunKey,
    queryFn: async ({ signal }) => {
      const active = await api.fetchActiveJob(
        taskId ?? { draftRevisionId: draftSubject!.revisionId },
        signal,
      );
      return {
        active,
        ...(active ? { trackedJobId: active.id, latestSeen: active } : {}),
      };
    },
    enabled: exactJobId === undefined,
    structuralSharing: (current, incoming) =>
      reconcileActiveRun(
        current as ActiveRunState | undefined,
        incoming as ActiveRunState,
      ),
  });
  const activeJob =
    exactJobId === undefined ? activeRun.data?.active : undefined;
  const launchedJobId = exactJobId ?? activeRun.data?.trackedJobId;
  // A job this viewer starts anywhere (another tab, the CLI) appears in their runs.
  useLiveSubjects([exactJobId === undefined && liveSubject.userRuns(devUserId)], activeRunKey);
  const jobKey = queryKeys.job(launchedJobId ?? "", devUserId);
  const job = useQuery({
    queryKey: jobKey,
    queryFn: () => api.fetchJob(launchedJobId as string),
    enabled: Boolean(launchedJobId),
  });
  useLiveSubjects([!(job.data && TERMINAL_JOB_STATUSES.has(job.data.status)) && liveSubject.job(launchedJobId)], jobKey);
  const exactJobMismatch =
    exactJobId !== undefined &&
    job.data !== undefined &&
    (taskId !== null
      ? job.data.taskId !== taskId
      : job.data.draftRevisionId !== draftSubject!.revisionId)
      ? new Error(
          taskId !== null
            ? "This run does not belong to the requested task."
            : "This run does not belong to the requested draft revision.",
        )
      : null;
  const visibleJob = exactJobMismatch ? undefined : (job.data ?? activeJob);
  const cancelMutation = useMutation({
    mutationFn: (jobId: string) => api.cancelRun(jobId),
    onSuccess: (cancelled) => {
      // The answer carries the cancel time, so Cancel does not come back while the refetch runs.
      queryClient.setQueryData(queryKeys.job(cancelled.id, devUserId), cancelled);
      void job.refetch();
    },
  });

  const launchAsync = launch.mutateAsync;
  const start = useCallback(
    async ({ selection, model, ...picks }: RunLaunchRequest) => {
      // Every other field is forwarded; one `StartRunInput` does not name fails the type check.
      const sent: Pick<api.StartRunInput, keyof typeof picks> = picks;
      const requestKey = `${subjectKey}\u0000${devUserId}`;
      setPending((current) => ({
        ...current,
        [requestKey]: (current[requestKey] ?? 0) + 1,
      }));
      setLaunchErrors((current) => ({ ...current, [requestKey]: null }));
      try {
        const launchedJob = await launchAsync({
          ...(taskId
            ? { taskId }
            : {
                draftId: draftSubject!.draftId,
                expectedRevisionId: draftSubject!.revisionId,
              }),
          ...(typeof selection === "string"
            ? {
                agent: selection,
                ...(model ? { model } : {}),
              }
            : {
                targets: selection.map((target) => ({
                  harness: target.harness,
                  providerModelId: target.providerModelId,
                })),
              }),
          ...sent,
        });
        await queryClient.invalidateQueries({
          queryKey: queryKeys.activeRun(subjectKey, devUserId),
        });
        return launchedJob;
      } catch (error) {
        const launchError =
          error instanceof Error ? error : new Error("Run launch failed");
        setLaunchErrors((current) => ({
          ...current,
          [requestKey]: launchError,
        }));
        throw error;
      } finally {
        setPending((current) => ({
          ...current,
          [requestKey]: Math.max(0, (current[requestKey] ?? 1) - 1),
        }));
      }
    },
    [draftSubject, launchAsync, queryClient, subjectKey, taskId, devUserId],
  );
  const cancelAsync = cancelMutation.mutateAsync;
  const cancel = useCallback(async () => {
    const trackedActiveJob =
      visibleJob && !TERMINAL_JOB_STATUSES.has(visibleJob.status)
        ? visibleJob
        : undefined;
    const target = activeJob ?? trackedActiveJob;
    if (target) await cancelAsync(target.id);
  }, [activeJob, cancelAsync, visibleJob]);

  return {
    job: visibleJob,
    start,
    cancel,
    isStarting: (pending[launchKey] ?? 0) > 0,
    isResolvingTask: taskId !== null && taskResolution.isPending,
    canStart:
      exactJobId === undefined &&
      (taskId === null || taskResolution.isSuccess) &&
      activeRun.isSuccess,
    isReentering: exactJobId !== undefined && job.isPending,
    unavailableReason:
      exactJobMismatch?.message ??
      taskResolution.error?.message ??
      activeRun.error?.message ??
      job.error?.message ??
      null,
    isCancelling: cancelMutation.isPending,
    error: (exactJobMismatch ??
      launchErrors[launchKey] ??
      activeRun.error ??
      job.error ??
      cancelMutation.error) as Error | null,
  };
}

export function useTrialAssociation(
  trialId: string,
  devUserId: string,
  enabled: boolean,
) {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: queryKeys.trialTask(trialId, devUserId),
    queryFn: async () => {
      const detail = api.isApiTrialId(trialId)
        ? await queryClient.fetchQuery(trialDetailQuery(trialId, devUserId))
        : undefined;
      return api.fetchTrialLinks(trialId, devUserId, detail);
    },
    enabled,
  });
}

export function useDraftList(devUserId: string) {
  return useQuery({
    queryKey: queryKeys.draftList(devUserId),
    queryFn: ({ signal }) => authoringApi.fetchDraftList(signal),
  });
}

export function useTaskList(
  devUserId: string,
  offset: number,
  limit: number,
  filters?: api.TaskListFilters,
) {
  const contributorId = filters?.contributorId;
  const provenance = filters?.provenance;
  const forked = filters?.forked;
  const queryKey = useMemo(
    () =>
      queryKeys.taskList(devUserId, offset, limit, {
        contributorId,
        provenance,
        forked,
      }),
    [contributorId, devUserId, forked, limit, offset, provenance],
  );
  return useQuery({
    queryKey,
    queryFn: ({ signal }) =>
      api.fetchTaskList(offset, limit, signal, {
        contributorId,
        provenance,
        forked,
      }),
    staleTime: 30_000,
    gcTime: 5 * 60_000,
  });
}

/** The caller's own task versions as corpus rows, for pages that select and run them;
 * keyed under `["tasks", devUserId]`, so every task-list refresh reaches it too. */
export function useOwnTaskRows(
  devUserId: string,
  offset: number,
  limit: number,
  filters: { readonly provenance: TaskProvenance; readonly forked?: boolean },
  enabled = true,
) {
  const scopeRefused = useQueryScopeAccessRefused(["tasks", devUserId, "rows"]);
  const { provenance, forked } = filters;
  return useQuery({
    queryKey: [
      "tasks",
      devUserId,
      "rows",
      offset,
      limit,
      provenance,
      forked === undefined ? "" : forked ? "forked" : "unforked",
    ] as const,
    queryFn: ({ signal }) =>
      datasetApi.fetchOwnTaskPage(
        { contributorId: devUserId, provenance, forked, limit, offset },
        signal,
      ),
    enabled,
    staleTime: 30_000,
    placeholderData: /** Retain previous page while loading unless the prior query or scope was refused. */ (previous, previousQuery) =>
      isQueryAccessRefused(previousQuery) || scopeRefused
        ? undefined
        : previous,
  });
}

/** Private tasks other members made in the caller's shared organization, *organizationId*, under the shared task-list prefix. */
/** One page of teammates' private tasks in *organizationId*; disabled outside a shared organization. */
export function useOrganizationTasks(
  devUserId: string,
  organizationId: string | undefined,
  offset: number,
  limit: number,
) {
  const orgKey = organizationId ?? "";
  return useQuery({
    // A re-read needs no mask: leaving the organization empties this list with a 200, never a refusal.
    queryKey: ["tasks", devUserId, "organization", orgKey, offset, limit] as const,
    queryFn: /** Read one page. */ ({ signal }) => datasetApi.fetchOrganizationTaskPage({ limit, offset }, signal),
    enabled: Boolean(organizationId),
    staleTime: 30_000,
    placeholderData: /** Keep the last page within one org while the next loads, unless it was refused. */ (
      previous,
      previousQuery,
    ) => (previousQuery?.queryKey[3] === orgKey && !isQueryAccessRefused(previousQuery) ? previous : undefined),
  });
}

/** Append the caller's task pages under the shared task-list invalidation prefix. */
export function useInfiniteOwnTaskRows(
  devUserId: string,
  limit: number,
  filters: { readonly provenance: TaskProvenance; readonly forked?: boolean },
  enabled = true,
) {
  const { provenance, forked } = filters;
  const query = useInfiniteQuery({
    queryKey: ["tasks", devUserId, "rows-scroll", limit, provenance, forked] as const,
    initialPageParam: 0,
    queryFn: ({ pageParam, signal }) => datasetApi.fetchOwnTaskPage(
      { contributorId: devUserId, provenance, forked, limit, offset: pageParam },
      signal,
    ),
    /** Stop on an empty page or once the response's total has been reached. */
    getNextPageParam: (page) => page.items.length > 0 && page.offset + page.limit < page.total
      ? page.offset + page.limit
      : undefined,
    enabled,
    staleTime: 30_000,
  });
  const data = useMemo(() => {
    const pages = query.data?.pages;
    if (!pages?.[0]) return undefined;
    return {
      ...pages[0],
      items: Array.from(new Map(pages.flatMap((page) => page.items).map((task) => [task.id, task])).values()),
    };
  }, [query.data]);
  return { ...query, data };
}

/* ── corpus browsing ──────────────────────────────────────────────────── */

/** Read Library domain and capability facets from Zero stored pairs when signed in, falling back to REST otherwise. */
export function useDatasetFacets(devUserId: string, filters: datasetApi.DatasetFilters = {}, enabled = true) {
  const filterKey = datasetApi.datasetFilterParams(filters).toString();
  const words = useMemo(/** The search words the stored word sets are asked for. */ () => splitSearchWords(filters.q ?? ""), [filters.q]);
  const taskTextSearch = words.length > 0 && Boolean(filters.searchTasks);
  const zeroEnabled = enabled && Boolean(devUserId) && !taskTextSearch;
  const zero = useZeroDatasetFacets(zeroEnabled);
  const zeroWords = useZeroDatasetSearchWords(words, zeroEnabled);
  const found = zeroWords instanceof Map ? zeroWords : undefined;
  const zeroSnapshot = zero && typeof zero === "object" && "pairs" in zero ? zero : undefined;
  const zeroData = useMemo(
    /** Compute Library facet counts from stored Zero pairs when taxonomy version and marks are fresh. */
    () => (enabled && zeroSnapshot && (words.length === 0 || found) ? datasetFacetsFromZero(zeroSnapshot, filters, found) : undefined),
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `filterKey` captures every normalized filter value across inline objects.
    [enabled, zeroSnapshot, filterKey, found],
  );
  const zeroWaiting = zeroEnabled && (zero === ZERO_PENDING || (words.length > 0 && zeroWords === ZERO_PENDING));
  const restEnabled = enabled && !zeroWaiting && zeroData === undefined;
  const query = useDatasetRestFallback({
    queryKey: [...queryKeys.datasets(devUserId), "facets", filters] as const,
    queryFn: /** Read Library facets from REST when Zero cannot answer. */ (signal) =>
      datasetApi.fetchDatasetFacets(filters, signal),
    restEnabled,
    zeroAnswer: zeroData !== undefined ? zeroSnapshot : undefined,
  });
  if (zeroData !== undefined) {
    return {
      ...query,
      data: zeroData,
      error: null,
      isError: false as const,
      isPending: false as const,
      isLoading: false as const,
      isSuccess: true as const,
      status: "success" as const,
    };
  }
  if (zeroWaiting) {
    return {
      ...query,
      data: undefined,
      error: null,
      isError: false as const,
      isPending: true as const,
      isLoading: true as const,
      isSuccess: false as const,
      status: "pending" as const,
    };
  }
  return query;
}

/** No search words: one stable empty list, so the word read keeps its identity across renders. */
const NO_WORDS: readonly string[] = [];

/** Read Library cards from Zero for unfiltered, keyword, and single-select taxonomy views; fall back to REST for task search, multi-select, stale/unbuilt counts, or visitors. */
export function useDatasets(devUserId: string, filters: datasetApi.DatasetFilters = {}, enabled = true) {
  const filterKey = datasetApi.datasetFilterParams(filters).toString();
  const mode = useMemo(
    /** Classify active Library filters into Zero-served vs REST-only modes. */
    () => classifyDatasetFilters(filters),
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `filterKey` captures every normalized filter value across inline objects.
    [filterKey],
  );
  const signedIn = enabled && Boolean(devUserId);
  const listZeroEnabled = signedIn && (mode.kind === "unfiltered" || mode.kind === "metadata");
  const taxonomyZeroEnabled = signedIn && mode.kind === "single_taxonomy";
  const domainKey = mode.kind === "single_taxonomy" ? mode.domainKey : null;
  const capabilityKey = mode.kind === "single_taxonomy" ? mode.capabilityKey : null;
  const words = mode.kind === "metadata" || mode.kind === "single_taxonomy" ? mode.words : NO_WORDS;
  const wordsZeroEnabled = (listZeroEnabled || taxonomyZeroEnabled) && words.length > 0;
  const zeroList = useZeroDatasets(listZeroEnabled);
  const zeroFacetCounts = useZeroDatasetFacetCounts(domainKey, capabilityKey, taxonomyZeroEnabled);
  // Review finding (a new word set now waits on Zero where the metadata search answered at once) does not hold: before
  // STA-469 every keyword went to REST (`searchTasks: Boolean(q)`), which shows loading too; this read is the shorter wait.
  const zeroWords = useZeroDatasetSearchWords(words, wordsZeroEnabled);
  const found = zeroWords instanceof Map ? zeroWords : undefined;
  const wordsAnswered = words.length === 0 || found !== undefined;
  const zeroRows = listZeroEnabled && Array.isArray(zeroList) ? zeroList : undefined;
  const zeroSnapshot =
    taxonomyZeroEnabled && zeroFacetCounts && typeof zeroFacetCounts === "object" && "counts" in zeroFacetCounts
      ? zeroFacetCounts
      : undefined;
  const zeroData = useMemo(
    /** Build the REST-ordered Library collection from replicated Zero publications and stored facet counts. */
    () => {
      if (!enabled) return undefined;
      if (mode.kind === "unfiltered") return zeroRows ? datasetCollectionFromZero(zeroRows) : undefined;
      // Review finding (word answers trusted before the first build) does not hold: a task's text is found after the
      // next catalog-index build, which `catalog-search-index.md` states for users, and REST reads the same chunks.
      if (!wordsAnswered) return undefined;
      if (mode.kind === "metadata") return zeroRows ? datasetCollectionFromZeroMetadata(zeroRows, mode.words, found) : undefined;
      if (mode.kind === "single_taxonomy") {
        return zeroSnapshot ? datasetCollectionFromZeroTaxonomy(zeroSnapshot, mode, found) : undefined;
      }
      return undefined;
    },
    [enabled, mode, zeroRows, zeroSnapshot, found, wordsAnswered],
  );
  const zeroWaiting =
    (listZeroEnabled && zeroList === ZERO_PENDING) ||
    (taxonomyZeroEnabled && zeroFacetCounts === ZERO_PENDING) ||
    (wordsZeroEnabled && zeroWords === ZERO_PENDING);
  // Review note: a completed empty Zero list answers directly without calling REST;
  // `DERIVED_CORPUS_ID` only synthesizes when `/datasets` returns 404/405/501 on a
  // pre-datasets server, where `datasets.list` is also absent and Zero falls back.
  const restEnabled = enabled && !zeroWaiting && zeroData === undefined;
  // Review finding (PR 3305): keep rejected taxonomy snapshots out of `zeroAnswer`.
  // When Zero previously served (`zeroData !== undefined`), `zeroServedEpochs` already
  // forces a one-shot REST refresh on guard rejection; passing rejected snapshots would
  // re-arm REST GETs on every unrelated Zero emission for viewers with private benchmarks.
  let zeroAnswer: unknown;
  if (listZeroEnabled) zeroAnswer = zeroRows;
  else if (zeroData !== undefined) zeroAnswer = zeroSnapshot;
  const query = useDatasetRestFallback({
    queryKey: [...queryKeys.datasets(devUserId), filters] as const,
    queryFn: /** Read the REST Library collection with active filters. */ (signal) =>
      datasetApi.fetchDatasets(signal, filters),
    restEnabled,
    zeroAnswer,
  });
  if (zeroData !== undefined) {
    return {
      ...query,
      data: zeroData,
      error: null,
      isError: false as const,
      isPending: false as const,
      isLoading: false as const,
      isSuccess: true as const,
      status: "success" as const,
      fromZero: true as const,
    };
  }
  if (zeroWaiting) {
    // Review note: mask cached REST data while Zero connects, matching
    // `useCommunityBenchmarks` and `pipelinePageAnswer`; disconnects stay on REST.
    return {
      ...query,
      data: undefined,
      error: null,
      isError: false as const,
      isPending: true as const,
      isLoading: true as const,
      isSuccess: false as const,
      status: "pending" as const,
      fromZero: false as const,
    };
  }
  return { ...query, fromZero: false as const };
}

/** Read one canonical benchmark header from Zero when signed in, falling back to REST otherwise. */
export function useDataset(datasetId: string, devUserId: string) {
  const zeroEnabled = Boolean(devUserId) && datasetId !== datasetApi.DERIVED_CORPUS_ID;
  const zero = useZeroDataset(datasetId, zeroEnabled);
  const zeroRow = zero && typeof zero === "object" && "datasetId" in zero ? zero : undefined;
  const zeroData = useMemo(
    /** Map one replicated publication into the canonical header contract. */
    () => (zeroRow ? datasetDetailFromZero(zeroRow) : undefined),
    [zeroRow],
  );
  const zeroWaiting = zeroEnabled && zero === ZERO_PENDING;
  const restEnabled = !zeroWaiting && zeroData === undefined;
  // Review note: `useZeroDataset` keeps a shown row across transient reconnects;
  // fallback to REST uses `useDatasetRestFallback` without clearing shared cache.
  const query = useDatasetRestFallback({
    queryKey: queryKeys.dataset(datasetId, devUserId),
    // `null` rather than `undefined`: TanStack Query treats an `undefined`
    // resolution as a bug and throws, and "the route is not deployed" is a
    // legitimate answer this surface has to render.
    queryFn: /** Read one canonical benchmark header from REST, normalizing missing routes to null. */ async (signal) =>
      (await datasetApi.fetchDataset(datasetId, signal)) ?? null,
    restEnabled,
    zeroAnswer: zeroRow,
  });
  if (zeroData !== undefined) {
    return {
      ...query,
      data: zeroData,
      error: null,
      isError: false as const,
      isPending: false as const,
      isLoading: false as const,
      isSuccess: true as const,
      status: "success" as const,
    };
  }
  if (zeroWaiting) {
    // Review note: mask cached REST data while Zero connects, matching
    // `useCommunityBenchmarks` and `pipelinePageAnswer`; disconnects stay on REST.
    return {
      ...query,
      data: undefined,
      error: null,
      isError: false as const,
      isPending: true as const,
      isLoading: true as const,
      isSuccess: false as const,
      status: "pending" as const,
    };
  }
  return query;
}

/** Preserve per-query overrides when a feature rules out retrying one of its own errors. */
function configuredQueryRetry(client: QueryClient, queryKey: readonly unknown[], failures: number, error: Error): boolean {
  const { retry = 3 } = client.defaultQueryOptions({ queryKey });
  return typeof retry === "function" ? retry(failures, error) : retry === true || (retry !== false && failures < retry);
}

/** A refused release was already refreshed by the API; retain configured retries for other errors. */
function retryCardRead(client: QueryClient, queryKey: readonly unknown[], version: string | undefined, failures: number, error: Error): boolean {
  return !(version && error instanceof api.ApiRequestError && error.status === 422)
    && configuredQueryRetry(client, queryKey, failures, error);
}

/** Only the first load keeps the client default of two tries, and every read after the first outcome tries once.
 *  It reads the query's own success and error counts, so a re-read queued before the next render obeys too. */
function firstLoadRetries(client: QueryClient, queryKey: readonly unknown[], failures: number, error: Error): boolean {
  const state = client.getQueryState(queryKey);
  if (state && state.dataUpdateCount + state.errorUpdateCount > 0) return false;
  return configuredQueryRetry(client, queryKey, failures, error);
}

/** Combine the completed snapshot with progress metadata, propagating a current Building state. */
export function mergeLeaderboardSections(
  completed: datasetApi.DatasetLeaderboardPage | null | undefined,
  progress: Pick<UseQueryResult<datasetApi.DatasetLeaderboardPage | null>, "data" | "isError" | "isPlaceholderData" | "dataUpdatedAt">,
  allCompleted: boolean,
  completedUpdatedAt: number,
  orders: { completed: number; progress: number },
): datasetApi.DatasetLeaderboardPage | null | undefined {
  if (!allCompleted || !completed || completed.building || !progress.data) return completed;
  if (progress.data.building) {
    // A progress read that started before the completed read cannot override it, even when it
    // answers first; equal starts fall back to the completion order, where completed wins ties.
    if (progress.isError || progress.isPlaceholderData) return completed;
    if (orders.progress < orders.completed) return completed;
    if (orders.progress === orders.completed && progress.dataUpdatedAt <= completedUpdatedAt) return completed;
    return {
      ...completed,
      items: [],
      total: 0,
      nearestIncompleteRound: null,
      incompleteRoundTotal: 0,
      incompleteRoundOffset: 0,
      scoresUpdating: false,
      scoresStale: false,
      building: true,
    };
  }
  return {
    ...completed,
    // Review note: each section reports its own scores; the shared dataset wake re-reads both.
    // An older true flag remains until that section's refreshed answer lands.
    ...(!progress.isError && !progress.isPlaceholderData && progress.data.scoresUpdating && { scoresUpdating: true }),
    ...(!progress.isError && !progress.isPlaceholderData && progress.data.scoresStale && { scoresStale: true }),
    nearestIncompleteRound: progress.data.nearestIncompleteRound,
    incompleteRoundTotal: progress.data.incompleteRoundTotal,
    incompleteRoundOffset: progress.data.incompleteRoundOffset,
  };
}

/** Start order of each returned page, so a merge compares the order of the data it holds. */
const readOrders = new WeakMap<object, number>();
let readSequence = 0;

const EMPTY_ORDINALS: readonly number[] = [];
const EMPTY_IDS: readonly string[] = [];
const EMPTY_NAMES: ReadonlyMap<string, string | null> = new Map();
const COMPLETED_ONLY_QUERY: datasetApi.DatasetLeaderboardQuery = { section: "completed" };
// Review finding (retain markers in a Set per QueryClient) shown invalid: mirrors `zeroAnsweredByClient`
// (`zero-revocation-gate.ts:34`); markers must outlive empty caches for offline remount resets and GC with the client.
const zeroLeaderboardServed = new WeakMap<QueryClient, Set<string>>();

/** Collect attributed contributor account ids from the rows currently mapped out of *header*. */
function collectZeroContributorIds(header: ZeroDatasetRounds, selected: ZeroDatasetRounds["incompleteRows"][number] | undefined, query: datasetApi.DatasetLeaderboardQuery, allCompleted: boolean): readonly string[] {
  const completed = query.section === "progress" ? [] : allCompleted ? header.completedRows : header.completedRows.slice(query.offset ?? 0, query.limit == null ? undefined : (query.offset ?? 0) + query.limit);
  const ids = new Set<string>();
  for (const row of selected ? [...completed, selected] : completed) {
    const shares = (row.publicRow as { contributor_shares?: { attributed?: boolean; user_id?: string | null }[] } | null)?.contributor_shares;
    if (Array.isArray(shares)) for (const s of shares) if (s?.attributed && typeof s.user_id === "string" && s.user_id) ids.add(s.user_id);
  }
  return ids.size ? [...ids].sort() : EMPTY_IDS;
}

/** Keep completed snapshots visible while independently loading, paging, and retrying round progress. */
export function useDatasetLeaderboard(
  datasetId: string,
  devUserId: string,
  enabled = true,
  query: datasetApi.DatasetLeaderboardQuery = {},
  allCompleted = false,
  includeProgress = true,
) {
  const queryClient = useQueryClient();
  const providerRevokedAt = useZeroReadRevokedAt();
  const leaderboardKey = [...queryKeys.dataset(datasetId, devUserId), "leaderboard"];
  const scopeHash = hashKey(leaderboardKey);
  /** Match every cached snapshot, section, offset, and held progress entry for this viewer and dataset. */
  const matchLeaderboardScope = (candidate: readonly unknown[]) =>
    candidate[0] === "datasets" && candidate[1] === devUserId && candidate[2] === datasetId && candidate[3] === "leaderboard";
  const { filters } = query;
  const facetKey = filters ? [filters] : [];
  const completedKey = allCompleted ? [...leaderboardKey, "snapshot", ...facetKey] : [...leaderboardKey, query];
  const scopeRefused = useQueryScopeAccessRefused(leaderboardKey, matchLeaderboardScope);

  const zeroEnabled = enabled && Boolean(devUserId) && datasetId !== datasetApi.DERIVED_CORPUS_ID;
  const withProgress = allCompleted && includeProgress;
  // Review finding (bound the Zero datasets.rounds subscription) shown invalid: CLAUDE.md Code rule 12
  // forbids adding a cap without a measured dated incident, and STA-1019/RES-1020 explicitly keep
  // datasets.rounds unbounded so >1,000 completed rows render without a client slice.
  const zeroHeaderRaw = useZeroDatasetRounds(datasetId, zeroEnabled);
  const headerRevokedAt = isZeroRevoked(zeroHeaderRaw) ? zeroHeaderRaw.zeroReadRevokedAt : undefined;
  const zeroHeader = useMemo(/** Select rounds before requesting members and names. */ () =>
    zeroEnabled && zeroHeaderRaw && zeroHeaderRaw !== ZERO_PENDING && !isZeroRevoked(zeroHeaderRaw)
      ? selectZeroRounds(zeroHeaderRaw, filters) : undefined, [zeroEnabled, zeroHeaderRaw, filters]);
  const selected = zeroHeader ? selectZeroIncompleteRow(zeroHeader.incompleteRows, query) : undefined;
  const membersEnabled = Boolean(zeroHeader && selected?.row?.missingOrdinals && selected.wanted.length > 0);
  const zeroMembersRaw = useZeroDatasetRoundMembers(datasetId, selected?.row?.rowId, selected?.wanted ?? EMPTY_ORDINALS, membersEnabled);
  const membersRevokedAt = membersEnabled && isZeroRevoked(zeroMembersRaw) ? zeroMembersRaw.zeroReadRevokedAt : undefined;
  const membersPending = membersEnabled && zeroMembersRaw === ZERO_PENDING;
  const membersReady = Boolean(zeroHeader && !(selected?.row && !selected.row.missingOrdinals) && (!membersEnabled || Array.isArray(zeroMembersRaw)));

  const contributorIds = useMemo(
    /** Collect attributed contributor ids only when a published Zero header is active. */
    () => (includeProgress && zeroHeader ? collectZeroContributorIds(zeroHeader, selected?.row, query, allCompleted) : EMPTY_IDS),
    [includeProgress, zeroHeader, selected?.row, query, allCompleted],
  );
  const personNames = usePersonNames(contributorIds);
  const zeroData = useMemo(/** Map the current Zero header and members (or pending progress shell) into the page contract. */ () => {
    if (!zeroHeader || (!membersReady && !(membersPending && allCompleted))) return undefined;
    if (!includeProgress) return selectedZeroRoundsToPage(zeroHeader, { names: EMPTY_NAMES, members: [], query: { section: "completed" } });
    const names = contributorIds.length && personNames.isSuccess && personNames.data
      ? new Map(contributorIds.map(/** Pair each attributed id with its current display name. */ (id) => [id, personNames.data!.get(id)?.name ?? null])) : EMPTY_NAMES;
    const paging = { incompleteOffset: selected?.incompleteOffset ?? query.incompleteOffset ?? 0, missingLimit: query.missingLimit ?? 20, missingOffset: selected?.missingOffset ?? query.missingOffset ?? 0 };
    const zeroQuery = allCompleted ? { ...paging, ...(query.heldRound ? { heldRound: query.heldRound } : {}) } : { ...query, ...paging };
    return selectedZeroRoundsToPage(zeroHeader, { names, members: membersReady ? (membersEnabled && Array.isArray(zeroMembersRaw) ? zeroMembersRaw : []) : null, query: zeroQuery });
  }, [zeroHeader, includeProgress, membersReady, membersPending, allCompleted, membersEnabled, zeroMembersRaw, contributorIds, personNames.isSuccess, personNames.data, selected?.incompleteOffset, selected?.missingOffset, query]);

  const progressPage = [...leaderboardKey, "progress", ...facetKey, query.incompleteOffset ?? 0, query.missingLimit ?? 20, query.missingOffset ?? 0];
  const progressKey = [...progressPage, query.heldRound ?? null];
  const completedCachedRefused = isKeyAccessRefused(queryClient, completedKey) || isQueryAccessRefused(queryClient.getQueryCache().find({ queryKey: completedKey, exact: true }));
  const progressCachedRefused = withProgress && (isKeyAccessRefused(queryClient, progressKey) || isQueryAccessRefused(queryClient.getQueryCache().find({ queryKey: progressKey, exact: true })));
  const initialRefusal = scopeRefused || completedCachedRefused || progressCachedRefused;
  const zeroLive = enabled && !initialRefusal && zeroData !== undefined;
  const zeroPending = enabled && !initialRefusal && !zeroLive && ((zeroEnabled && zeroHeaderRaw === ZERO_PENDING) || (membersPending && !allCompleted));
  const restEnabled = enabled && !zeroLive && !zeroPending;
  const rawRevokedAt = headerRevokedAt !== undefined && membersRevokedAt !== undefined ? Math.max(headerRevokedAt, membersRevokedAt) : headerRevokedAt ?? membersRevokedAt;

  const [resetState, setResetState] = useState<{ scopeHash: string; wasZero: boolean; rawRevokedAt?: number; boundary?: number }>({ scopeHash, wasZero: false });
  const baseReset = resetState.scopeHash === scopeHash ? resetState : { scopeHash, wasZero: false };
  let nextReset = baseReset;
  if (!enabled) { if (baseReset.wasZero || baseReset.rawRevokedAt !== undefined || baseReset.boundary !== undefined) nextReset = { scopeHash, wasZero: false }; }
  else if (zeroLive) { if (!baseReset.wasZero || baseReset.rawRevokedAt !== undefined || baseReset.boundary !== undefined) nextReset = { scopeHash, wasZero: true }; }
  else if (rawRevokedAt !== undefined && (baseReset.wasZero || baseReset.rawRevokedAt !== rawRevokedAt)) {
    const reuseProvider = !baseReset.wasZero && baseReset.rawRevokedAt === undefined && rawRevokedAt === providerRevokedAt;
    nextReset = { scopeHash, wasZero: false, rawRevokedAt, boundary: reuseProvider ? rawRevokedAt : Math.max(rawRevokedAt, nextRevocationBoundary(queryClient, leaderboardKey)) };
  } else if (restEnabled && rawRevokedAt === undefined) {
    const priorZero = baseReset.wasZero || (Boolean(zeroLeaderboardServed.get(queryClient)?.has(scopeHash))
      && queryClient.getQueryCache().findAll({ predicate: /** Match every leaderboard query in this viewer-dataset scope. */ (item) => matchLeaderboardScope(item.queryKey) })
        .some(/** Check whether the scope still holds cached rows or an in-flight read. */ (item) => item.state.data !== undefined || item.state.fetchStatus === "fetching"));
    if (priorZero && baseReset.boundary === undefined) nextReset = { scopeHash, wasZero: false, boundary: nextRevocationBoundary(queryClient, leaderboardKey) };
    else if (baseReset.wasZero) nextReset = { scopeHash, wasZero: false, boundary: baseReset.boundary };
  }
  if (nextReset !== resetState) setResetState(nextReset);
  const effectiveRevokedAt = enabled ? nextReset.boundary : undefined;

  const resetting = useZeroRevocationReset(completedKey, effectiveRevokedAt, { scopeKey: leaderboardKey, match: matchLeaderboardScope });
  useEffect(/** Track live Zero ownership for offline remount resets and cancel pre-Zero REST fetches. */ () => {
    if (!zeroLive) return;
    (zeroLeaderboardServed.get(queryClient) ?? zeroLeaderboardServed.set(queryClient, new Set()).get(queryClient)!).add(scopeHash);
    void queryClient.cancelQueries({ predicate: (item) => matchLeaderboardScope(item.queryKey) && item.state.fetchStatus === "fetching" });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [queryClient, scopeHash, zeroLive]);

  // Each dataset wake invalidates these reads through the shared query client (okf/architectures/live-events.md).
  const completed = useBenchmarkQuery({
    queryKey: completedKey,
    queryFn: /** Apply the same filters to the completed snapshot or the requested page. */ async ({ signal }) => {
      const order = ++readSequence;
      const withStart = startLeaderboardRead();
      const page = (await (allCompleted
        ? datasetApi.fetchAllDatasetLeaderboard(datasetId, signal, filters)
        : datasetApi.fetchDatasetLeaderboard(datasetId, signal, query))) ?? null;
      if (!page) return null;
      const received = withStart(page);
      readOrders.set(received, order);
      return received;
    },
    enabled: restEnabled && !resetting,
    staleTime: effectiveRevokedAt !== undefined || completedCachedRefused || zeroHeader !== undefined ? 0 : 30_000,
    structuralSharing: false,
    refetchOnWindowFocus: false,
  });
  const completedGate = useZeroRevocationGate({ queryKey: completedKey, revokedAt: effectiveRevokedAt, resetting, enabled: restEnabled, rest: completed });
  const visibleCompleted = completedGate.maskCachedData || scopeRefused ? undefined : completed.data;
  const progressScopeRefused = useQueryScopeAccessRefused(progressPage);
  const progressEnabled = restEnabled && !resetting && withProgress && !completedGate.maskCachedData && !!completed.data && !completed.data.building;
  const progress = useBenchmarkQuery<datasetApi.DatasetLeaderboardPage | null>({
    queryKey: progressKey,
    // Review finding (defer unheld read in test) shown invalid: `benchmarks-index.test.tsx`'s
    // Cancel test uses an `async` mock that yields while React renders `Cancel`, so removing
    // `!leaderboard.progressPlaceholder` already fails line 1076 (`1 failed | 63 skipped`).
    // Holding or releasing a round keeps the page shown until its own read answers.
    placeholderData: /** Keep same progress page while loading unless resetting or the prior query or scope was refused. */ (previous, previousQuery) =>
      !resetting && !completedGate.maskCachedData && !scopeRefused && !progressScopeRefused && !isQueryAccessRefused(previousQuery)
      && JSON.stringify(previousQuery?.queryKey.slice(0, -1)) === JSON.stringify(progressPage) ? previous : undefined,
    queryFn: async ({ signal }) => {
      let order = ++readSequence;
      let page: datasetApi.DatasetLeaderboardPage | null | undefined = await datasetApi.fetchDatasetLeaderboard(datasetId, signal, { ...query, section: "progress" });
      if (signal.aborted) return null;
      if (page && !page.building && !page.nearestIncompleteRound && (query.incompleteOffset ?? 0) > 0) {
        const offset = Math.max(0, page.incompleteRoundTotal - 1);
        if (offset !== query.incompleteOffset) {
          order = ++readSequence;
          page = (await datasetApi.fetchDatasetLeaderboard(datasetId, signal,
            { ...query, section: "progress", incompleteOffset: offset, missingOffset: 0 })) ?? null;
        }
      }
      if (page) readOrders.set(page, order);
      return page ?? null;
    },
    enabled: progressEnabled,
    ...(effectiveRevokedAt !== undefined || scopeRefused || progressCachedRefused || zeroHeader !== undefined ? { staleTime: 0 } : {}),
    structuralSharing: false,
    refetchOnWindowFocus: false,
    retry: (failures, error) => firstLoadRetries(queryClient, progressKey, failures, error),
  });
  const progressGate = useZeroRevocationGate({ queryKey: progressKey, revokedAt: effectiveRevokedAt, resetting, enabled: progressEnabled, rest: progress });
  const maskedProgress = progressGate.maskCachedData || scopeRefused ? { ...progress, data: undefined, isPlaceholderData: false } : progress;
  useEffect(/** Clear the prior-Zero marker once a fresh post-fallback REST read settles. */ () => {
    if (!zeroLive && restEnabled && !resetting && !completedGate.awaitingFreshRest && (completed.data !== undefined || completed.error !== null)) {
      zeroLeaderboardServed.get(queryClient)?.delete(scopeHash);
    }
  }, [queryClient, scopeHash, zeroLive, restEnabled, resetting, completedGate.awaitingFreshRest, completed.data, completed.error]);

  const refusalError = completedGate.refusalError ?? (withProgress ? progressGate.refusalError : undefined) ?? (scopeRefused ? scopeRefusal(queryClient, { predicate: matchLeaderboardScope }) : undefined);
  const accessRefused = refusalError !== undefined;
  // Both sections re-read on the dataset's wake and, while either says scores are updating on REST fallback, on the drain.
  // One subscription on their shared key: one per section would invalidate and notify other tabs twice.
  useLiveSubjects([restEnabled && liveSubject.leaderboard(datasetId), restEnabled && !resetting && !accessRefused && ((withProgress && maskedProgress.data?.scoresUpdating) || visibleCompleted?.scoresUpdating) && liveSubject.scores], leaderboardKey);

  const refreshToken = withProgress && restEnabled && !resetting && !zeroLive ? hashKey([progressKey, effectiveRevokedAt ?? null]) : null;
  const refreshRef = useRef<{ token: string | null; epoch: number }>({ token: null, epoch: 0 });
  useLayoutEffect(/** Invalidate awaited progress continuations on any scope, paging, mode, ownership, or unmount transition. */ () => {
    refreshRef.current = { token: refreshToken, epoch: refreshRef.current.epoch + 1 };
    return /** Invalidate in-flight continuations synchronously on unmount or dependency change. */ () => {
      refreshRef.current = { token: null, epoch: refreshRef.current.epoch + 1 };
    };
  }, [refreshToken]);
  /** Refresh both REST sections when active, skipping continuation if any scope, paging, mode, or ownership state changed. */
  const refetch: typeof completed.refetch = async (options) => {
    if (!restEnabled || resetting) return completed;
    const started = refreshRef.current;
    const result = await completed.refetch(options);
    if (started.token !== null && refreshRef.current.epoch === started.epoch && result.data && !result.data.building) await progress.refetch(options);
    return result;
  };
  /** Retry REST progress only while REST fallback is active and not resetting. */
  const refreshProgress: typeof progress.refetch = async (options) => (!withProgress || !restEnabled || resetting ? progress : progress.refetch(options));
  if (zeroLive && !accessRefused) return { ...completed, refetch, refreshProgress, data: zeroData, fromZero: true, error: null, isError: false as const, isPending: false as const, isLoading: false as const, isSuccess: true as const, status: "success" as const, isFetching: false, dataUpdatedAt: zeroHeader?.storedAt ?? 0, progressError: null, progressPending: withProgress && membersPending, progressPlaceholder: false };
  if (zeroPending || (restEnabled && (resetting || completedGate.awaitingFreshRest))) return { ...completed, refetch, refreshProgress, withdrawnAt: rawRevokedAt, data: undefined, error: null, isError: false as const, isPending: true as const, isLoading: true as const, isSuccess: false as const, status: "pending" as const, isFetching: true, progressError: null, progressPending: false, progressPlaceholder: false };
  if (accessRefused) return { ...completed, refetch, refreshProgress, data: undefined, error: (refusalError instanceof Error ? refusalError : completed.error ?? (withProgress ? progress.error : null) ?? new Error("Access refused")) as Error, isError: true as const, isPending: false as const, isLoading: false as const, isSuccess: false as const, status: "error" as const, isFetching: completed.isFetching || (withProgress && progress.isFetching), progressError: withProgress ? progress.error : null, progressPending: false, progressPlaceholder: false };
  return {
    ...completed,
    refetch,
    withdrawnAt: visibleCompleted ? undefined : rawRevokedAt,
    isFetching: completed.isFetching || (withProgress && progress.isFetching),
    data: mergeLeaderboardSections(visibleCompleted, maskedProgress, withProgress, completed.dataUpdatedAt, {
      completed: visibleCompleted ? readOrders.get(visibleCompleted) ?? 0 : 0,
      progress: maskedProgress.data ? readOrders.get(maskedProgress.data) ?? 0 : 0,
    }),
    progressError: withProgress ? progress.error : null,
    progressPending: withProgress && (progress.isPending || progressGate.awaitingFreshRest),
    // True while the progress read shows the page cached under the other `heldRound` key until its own read answers.
    progressPlaceholder: withProgress && maskedProgress.isPlaceholderData,
    refreshProgress,
  };
}

/** Read only the completed dataset rounds snapshot (Zero first, shared scoped REST reset on withdrawal). */
export function useDatasetLeaderboardSnapshot(datasetId: string, devUserId: string, enabled = true) {
  return useDatasetLeaderboard(datasetId, devUserId, enabled, COMPLETED_ONLY_QUERY, true, false);
}


/** The pinned Harbor task.toml schema; fixed for a deploy, so it is read once. */
export function useAuthoringTaskSchema(devUserId: string) {
  return useQuery({
    queryKey: ["authoring-task-schema", devUserId],
    queryFn: ({ signal }) => authoringApi.loadAuthoringTaskSchema(signal),
    staleTime: Infinity,
  });
}

export function useTaskManifest(taskId: string, devUserId: string) {
  return useQuery({
    queryKey: queryKeys.taskManifest(taskId, devUserId),
    queryFn: async ({ signal }) =>
      (await datasetApi.fetchTaskManifest(taskId, signal)) ?? null,
  });
}

export function useTaskFile(
  taskId: string,
  path: string | null,
  devUserId: string,
) {
  return useQuery({
    queryKey: queryKeys.taskFile(taskId, path, devUserId),
    queryFn: async ({ signal }) =>
      path === null
        ? null
        : datasetApi.fetchTaskFile(taskId, path, signal),
    enabled: path !== null,
  });
}

export function useTaxonomyFacets(
  field: datasetApi.TaxonomyField,
  devUserId: string,
) {
  return useQuery({
    queryKey: queryKeys.taxonomyFacets(field, devUserId),
    queryFn: ({ signal }) =>
      datasetApi.fetchTaxonomyFacets(field, signal),
    // The derived path walks the whole corpus, so re-tallying it on every
    // navigation back to the index is real waste for a set that changes only
    // when a benchmark is published.
    staleTime: 5 * 60_000,
  });
}

/** Domain or category counts for one benchmark: Zero's groups when they are complete, else `GET /tasks/facets`, with the last settled
 *  counts as placeholder until then. A pending replica, a revocation until its fresh REST read, or an error hides them; the derived corpus stays on REST. */
export function useBenchmarkTaxonomyFacets(
  datasetId: string,
  field: datasetApi.TaxonomyField,
  devUserId: string,
  enabled = true,
  filters?: { readonly domain?: string; readonly category?: string },
) {
  const derived = datasetId === datasetApi.DERIVED_CORPUS_ID;
  // The last settled counts for this benchmark, axis and viewer, whichever source answered and under whichever other filter.
  const [retained, setRetained] = useState<{ readonly scope: string; readonly data: datasetApi.TaxonomyFacets } | undefined>(undefined);
  const scope = JSON.stringify([datasetId, field, devUserId]);
  const otherValue = (field === "domain" ? filters?.category : filters?.domain)?.trim() || "";
  const otherFilter = otherValue
    ? (field === "domain" ? { category: otherValue } : { domain: otherValue })
    : undefined;
  const ask = Boolean(datasetId) && enabled && !derived
    ? { datasetId, field, ...(otherFilter ?? {}) }
    : undefined;
  const { rows: zero, held: zeroHeld } = useZeroTaskFacets(ask, ask !== undefined);
  const groups = Array.isArray(zero) ? zero : undefined;
  const facets = useMemo(() => (groups === undefined ? undefined : taskFacetsFromGroups(field, groups)), [field, groups]);
  const revoked = isZeroRevoked(zero);
  const revokedAt = revoked ? zero.zeroReadRevokedAt : undefined;
  const queryKey = queryKeys.benchmarkTaxonomyFacets(datasetId, field, devUserId, otherValue);
  const restEnabled = enabled && (derived || zero === undefined || revoked);
  const resetting = useZeroRevocationReset(queryKey, revokedAt);
  const rest = useQuery({
    queryKey,
    enabled: restEnabled && !resetting,
    queryFn: ({ signal }) => otherFilter
      ? datasetApi.fetchBenchmarkTaxonomyFacets(datasetId, field, signal, otherFilter)
      : datasetApi.fetchBenchmarkTaxonomyFacets(datasetId, field, signal),
    placeholderData: /** Keep previous facet counts on screen across filter switches unless revoked or refused. */ (
      previous,
      previousQuery,
    ) =>
      previousQuery?.queryKey[0] === "benchmark-taxonomy-facets" &&
      previousQuery?.queryKey[1] === datasetId &&
      previousQuery?.queryKey[2] === field &&
      previousQuery?.queryKey[3] === devUserId &&
      !isQueryAccessRefused(previousQuery) &&
      revokedAt === undefined
        ? previous
        : undefined,
    // Same rationale as the corpus taxonomy facets: this reads the benchmark's
    // own membership, so it is worth holding onto between visits.
    staleTime: revokedAt !== undefined ? 0 : 5 * 60_000,
  });
  const revocationGate = useZeroRevocationGate({ queryKey, revokedAt, resetting, enabled: restEnabled, rest });
  const dropRetained = !enabled || revokedAt !== undefined || revocationGate.awaitingFreshRest || revocationGate.maskCachedData || (restEnabled && rest.isError);
  const settled = facets !== undefined && !zeroHeld
    ? facets
    : restEnabled && rest.data !== undefined && !rest.isPlaceholderData ? rest.data : undefined;
  if (settled !== undefined && !dropRetained && (retained?.scope !== scope || retained.data !== settled)) setRetained({ scope, data: settled });
  else if (retained !== undefined && (dropRetained || retained.scope !== scope)) setRetained(undefined);
  // Review finding (refetch on a Zero answer still calls GET /tasks/facets) stands invalid:
  // the Tasks tab reads only `.data`, and no caller refetches this result. The spread keeps
  // the query shape the pending and REST branches already return.
  if (facets !== undefined) {
    return {
      ...rest, data: facets, error: null, isPending: false, isFetching: false, isError: false, isPlaceholderData: zeroHeld, status: "success" as const,
    };
  }
  if (zero === ZERO_PENDING || revocationGate.awaitingFreshRest) {
    return {
      ...rest, data: undefined, error: null, isPending: true, isFetching: false, isError: false, isPlaceholderData: false, status: "pending" as const,
    };
  }
  if (revocationGate.maskCachedData) return { ...rest, data: undefined };
  // Zero's held rows past the deadline hand off to a REST read with no answer yet; the select keeps the last settled counts meanwhile.
  if (rest.data === undefined && !dropRetained && retained?.scope === scope) {
    return {
      ...rest, data: retained.data, error: null, isPending: false, isError: false, isPlaceholderData: true, status: "success" as const,
    };
  }
  return rest;
}


/** Loads the complete visible task run history once per query. */
export function useTaskRuns(
  task: Task,
  devUserId: string,
  enabled: boolean,
) {
  const queryClient = useQueryClient();
  const queryKey = queryKeys.taskRuns(task.id, devUserId);
  return useQuery({
    queryKey,
    queryFn: ({ signal }) =>
      datasetApi.fetchTaskRuns(task, signal),
    enabled,
    // The loader already gives a moved boundary one immediate restart.
    retry: (failures, error) => !(error instanceof datasetApi.TaskRunBoundaryError)
      && configuredQueryRetry(queryClient, queryKey, failures, error),
  });
}

/** The one roster query both the picker and the vault read: verdicts only,
 *  since model lists load per agent once it is picked. */
function agentRosterQuery(devUserId: string, pluginPicks = false) {
  return {
    queryKey: queryKeys.agents(devUserId, pluginPicks),
    queryFn: ({ signal }: { signal: AbortSignal }) => api.fetchAgentVerdicts(signal, pluginPicks),
  };
}

// Review finding (PR #3475): the 2026-12-04 principal ruling requires a bounded failure-only retry sequence.
const REPROBE_ATTEMPTS = 3;

// Review finding (PR #3475): this hook owns the re-probe lifecycle so a viewer or authorization change
// resets the request and its event queue with the reader that observed it.
/** Ask once for a re-probe of the viewer's stale endpoints when a trial verdict newly says one is due.
 *  A failed request backs off; *scope* and *revokedAt* bind the episode to one reader and authorization. */
function useEndpointReprobe(scope: string, verdicts: readonly ZeroAgentVerdict[] | undefined, enabled: boolean, revokedAt: number | undefined): void {
  const reprobe = useRef<{ scope: string; enabled: boolean; revokedAt?: number; active: boolean;
    status: "idle" | "pending" | "done" | "exhausted"; latest: string; exhaustedAt: string; attempts: number;
    stale: Set<string>; queued: Set<string>;
    timer?: ReturnType<typeof setTimeout> }>(null);
  useEffect(/** Bind the reprobe lifecycle to the viewer and authorization epoch. */ () => {
    const previous = reprobe.current;
    const state = previous && previous.scope === scope && previous.enabled === enabled && previous.revokedAt === revokedAt
      ? previous : { scope, enabled, revokedAt, active: true, status: "idle" as const,
      latest: "", exhaustedAt: "", attempts: 0, stale: new Set<string>(), queued: new Set<string>(),
      timer: undefined as ReturnType<typeof setTimeout> | undefined };
    state.active = true;
    reprobe.current = state;
    return () => {
      state.active = false;
      if (state.timer !== undefined) {
        clearTimeout(state.timer);
        state.timer = undefined;
        state.status = "exhausted";
        state.exhaustedAt = state.latest;
      }
    };
  }, [scope, enabled, revokedAt]);
  useEffect(/** Reprobe newly stale trial rows without polling unchanged state. */ () => {
    const state = reprobe.current;
    // Review finding (PR #3475): the publisher writes reprobe_due only for trial rows;
    // test_only_self_hosted_trial_rows_ask_for_a_reprobe covers both contexts.
    if (!verdicts || !enabled || !state || state.scope !== scope || state.revokedAt !== revokedAt) return;
    const signature = JSON.stringify(verdicts);
    state.latest = signature;
    const stale = new Set(verdicts.filter(/** Keep rows asking for a probe. */ (row) => row.reprobeDue)
      .map(/** Identify each stale harness. */ (row) => row.harness));
    const newlyStale = [...stale].filter(/** Keep new stale episodes. */ (harness) => !state.stale.has(harness));
    state.stale = stale;
    for (const harness of state.queued) if (!stale.has(harness)) state.queued.delete(harness);
    if (state.status === "pending") { for (const harness of newlyStale) state.queued.add(harness); return; }
    if (stale.size === 0 || (state.status === "done" && newlyStale.length === 0)
      || (state.status === "exhausted" && state.exhaustedAt === signature && newlyStale.length === 0)) return;
    // polling-allowed: retry useEndpointReprobe.attempt 2026-12-04 ruling permits failure-only backoff.
    /** Retry only a failed request, leaving no timer after success or exhaustion. */
    const attempt = () => {
      state.attempts += 1;
      void api.reprobeAgentEndpoints().then(/** Dispatch any new stale event observed during the request. */ () => {
        if (!state.active) return;
        state.status = "done";
        if (state.queued.size > 0) start();
      }).catch(/** Back off only after failure, then leave the request exhausted. */ () => {
        if (!state.active) return;
        if (state.attempts >= REPROBE_ATTEMPTS) {
          state.status = "exhausted";
          state.exhaustedAt = state.latest;
          if (state.queued.size > 0) start();
          return;
        }
        state.timer = setTimeout(/** Clear the fired timer before retrying. */ () => { state.timer = undefined; attempt(); }, 1000 * 2 ** (state.attempts - 1));
      });
    };
    /** Start one request sequence for a newly observed stale event. */
    const start = () => { state.status = "pending"; state.attempts = 0; state.queued.clear(); attempt(); };
    start();
  }, [verdicts, enabled, scope, revokedAt]);
}

/** The viewer's verdicts from Zero, or the event-backed REST read when Zero cannot answer. */
export function useAgentRoster(devUserId: string, pluginPicks = false, enabled = true) {
  const queryClient = useQueryClient();
  const rows = useZeroAgentVerdicts(devUserId, pluginPicks, enabled);
  // Review finding (PR #3475), shown equivalent: dropping the userId test changes no reachable answer. ZeroReadProvider serves
  // only the current identity's client, whose agentVerdicts.list reads that viewer's own marker, and useZeroRows keys rows by
  // client and id without keepWhilePending, so after a viewer switch this hook sees pending, never the last viewer's marker;
  // every caller's devUserId is identity.userId.
  const rosterQuery = agentRosterQuery(devUserId, pluginPicks);
  const queryKey = rosterQuery.queryKey;
  const rosterRefused = enabled && isKeyAccessRefused(queryClient, queryKey);
  const fromZero = !rosterRefused && Array.isArray(rows) && rows.length === 1 && rows[0]?.userId === devUserId;
  const pending = !rosterRefused && rows === ZERO_PENDING;
  const revokedAt = isZeroRevoked(rows) ? rows.zeroReadRevokedAt : undefined;
  const rest = enabled && (rosterRefused || (!fromZero && !pending));
  // Events keep a cached fallback current while Zero waits, without starting a GET.
  const fallbackEvents = enabled && !fromZero;
  const scope = `${devUserId}:${pluginPicks}`;
  const [handoff, setHandoff] = useState<{ scope: string; wasZero: boolean; waitSeq?: number; resetSeq?: number }>({
    scope,
    wasZero: false,
  });
  const currentHandoff = handoff.scope === scope ? handoff : { scope, wasZero: false };
  const cachedRoster = queryClient.getQueryCache().find({ queryKey, exact: true });
  const disconnectHandoff = enabled && rest && currentHandoff.wasZero && revokedAt === undefined;
  let nextHandoff = currentHandoff;
  if (!enabled) {
    if (currentHandoff.wasZero || currentHandoff.waitSeq !== undefined || currentHandoff.resetSeq !== undefined) {
      nextHandoff = { scope, wasZero: false };
    }
  } else if (disconnectHandoff) {
    if (cachedRoster?.state.fetchStatus === "fetching") {
      nextHandoff = { scope, wasZero: false, resetSeq: nextRevocationBoundary(queryClient, queryKey) };
    } else {
      nextHandoff = { scope, wasZero: false, waitSeq: cachedRoster?.state.dataUpdateCount ?? 0 };
    }
  } else if (fromZero && (!currentHandoff.wasZero || currentHandoff.waitSeq !== undefined || currentHandoff.resetSeq !== undefined)) {
    nextHandoff = { scope, wasZero: true };
  }
  if (nextHandoff !== handoff) setHandoff(nextHandoff);
  const awaitingHandoffFetch =
    enabled
    && rest
    && nextHandoff.waitSeq !== undefined
    && (cachedRoster?.state.dataUpdateCount ?? 0) <= nextHandoff.waitSeq;
  const fallbackBoundary = useZeroFallbackBoundary(
    queryKey,
    enabled && fromZero,
    enabled && rows === undefined && nextHandoff.waitSeq === undefined && nextHandoff.resetSeq === undefined,
  );
  let effectiveRevokedAt = revokedAt;
  if (nextHandoff.resetSeq !== undefined) {
    effectiveRevokedAt = effectiveRevokedAt === undefined ? nextHandoff.resetSeq : Math.max(effectiveRevokedAt, nextHandoff.resetSeq);
  }
  if (fallbackBoundary !== undefined) {
    effectiveRevokedAt = effectiveRevokedAt === undefined ? fallbackBoundary : Math.max(effectiveRevokedAt, fallbackBoundary);
  }
  const resetting = useZeroRevocationReset(queryKey, enabled ? effectiveRevokedAt : undefined);
  useLiveSubjects([fallbackEvents && liveSubject.credentials(devUserId), fallbackEvents && liveSubject.endpoints(devUserId),
    fallbackEvents && liveSubject.platformModels], queryKeys.agents(devUserId));
  const query = useQuery({
    ...rosterQuery,
    queryKey,
    enabled: rest && !resetting,
    staleTime: rosterRefused || effectiveRevokedAt !== undefined || awaitingHandoffFetch ? 0 : 60_000,
  });
  const gate = useZeroRevocationGate({
    queryKey,
    revokedAt: enabled ? effectiveRevokedAt : undefined,
    resetting,
    enabled: rest,
    rest: query,
  });
  if (nextHandoff.resetSeq !== undefined && !resetting && query.data !== undefined && !query.isPlaceholderData) {
    setHandoff({ scope, wasZero: false });
  }
  const refused = gate.refusalError !== undefined;
  const marker = fromZero && !refused ? rows[0] : undefined;
  const data = useMemo(/** Decode the current stored verdicts once per marker. */ () => marker
    ? api.agentVerdictsFromWire(marker.verdicts.map(/** Extract the REST-shaped verdict. */ (row) => row.verdict)) : undefined, [marker]);
  useEndpointReprobe(scope, pluginPicks ? undefined : marker?.verdicts, enabled, revokedAt);
  if (fromZero && !refused) return { ...query, data, error: null, status: "success" as const, isSuccess: true,
    isError: false, isPending: false, isLoading: false, isFetching: false, isFetched: true, fallbackEvents };
  if (refused) {
    const error = query.error ?? (gate.refusalError instanceof Error ? gate.refusalError : null);
    return { ...query, data: undefined, error, status: "error" as const, isSuccess: false,
      isPending: false, isLoading: false, isError: true, fallbackEvents };
  }
  if (pending || gate.awaitingFreshRest || (awaitingHandoffFetch && query.error === null)) {
    return { ...query, data: undefined, error: null, status: "pending" as const, isSuccess: false,
      isError: false, isPending: true, isLoading: true, fallbackEvents };
  }
  if (gate.maskCachedData || awaitingHandoffFetch) return { ...query, data: undefined, fallbackEvents };
  return { ...query, fallbackEvents };
}

const NO_VERDICTS: readonly AgentVerdict[] = [];
const NO_UNREADABLE: readonly UnreadableAgent[] = [];

export interface PickedAgentRows {
  /** Full rows of picked cards by `cardRowKey`; a row keeps its last data across
   *  a failed refetch. */
  readonly rows: ReadonlyMap<string, AgentRosterEntry>;
  /** Picked cards whose full read failed with no row to fall back on. */
  readonly rowErrors: ReadonlyMap<string, Error>;
  /** Picked cards awaiting their first roster row. */
  readonly pendingRows: ReadonlySet<string>;
}

/** Everything a card's row is built from that sends a live event. */
const cardSubjects = (devUserId: string): string[] => [liveSubject.credentials(devUserId), liveSubject.endpoints(devUserId),
  liveSubject.listings(devUserId), liveSubject.platformModels].filter((subject) => subject !== null);

const NO_PICKED_ROWS: PickedAgentRows = { rows: new Map(), rowErrors: new Map(), pendingRows: new Set() };

/** Read one workflow's native sign-in lists without a roster subscription. */
export function useWorkflowPickerRow(devUserId: string, harness: string, credentialIds: readonly string[]) {
  const queryClient = useQueryClient();
  const scope = credentialIds.join(",");
  const queryKey = useMemo(() => ["agents", devUserId, "models", harness, "workflow", scope] as const,
    [devUserId, harness, scope]);
  const stored = useZeroAgentPickCards(devUserId, true, true);
  const marker = Array.isArray(stored) && stored[0]?.userId === devUserId ? stored[0] : undefined;
  const wire = marker?.cards.find((row) => row.harness === harness);
  const card = useMemo(() => wire && api.agentPickCardFromWire(harness, wire.card, true), [harness, wire]);
  const enabled = !!devUserId && credentialIds.length > 0;
  const row = enabled && card && credentialIds.every((id) => card.credentialIds.includes(id)) ? card.row : undefined;
  const withdrawal = isZeroRevoked(stored) ? stored : undefined;
  const waiting = enabled && (stored === ZERO_PENDING || (withdrawal !== undefined && "rebuilding" in withdrawal && withdrawal.rebuilding === true));
  const fallback = enabled && !waiting && row === undefined;
  const handoff = useZeroFallbackBoundary(queryKey, row !== undefined, fallback);
  const revokedAt = withdrawal?.zeroReadRevokedAt ?? handoff;
  const { rest, gate, viaRest, resetting } = useZeroRestQuery({
    queryKey,
    queryFn: ({ signal }) => api.fetchAgentModels(harness, signal, undefined, true, [...credentialIds]),
  }, { enabled, fromZero: row !== undefined, fallback, revokedAt });
  useLiveSubjects(viaRest ? cardSubjects(devUserId) : [], queryKey);
  const showReplica = row !== undefined && !gate.refusalError && !resetting;
  useEffect(/** Abort an obsolete fallback when Zero answers the same key. */ () => {
    if (showReplica && rest.isFetching) void queryClient.cancelQueries({ queryKey, exact: true });
  }, [queryClient, queryKey, rest.isFetching, showReplica]);
  const withdrawnAt = withdrawal?.zeroReadRevokedAt;
  if (showReplica) return { row, pending: false, failed: false, withdrawnAt };
  return {
    row: !enabled || waiting || gate.maskCachedData ? undefined : rest.data,
    pending: waiting || gate.awaitingFreshRest || (rest.isFetching && !rest.data),
    failed: enabled && !waiting && (rest.isError || !!gate.refusalError),
    withdrawnAt,
  };
}

/** One card's full row at its release, stamped with its wait on the main VM; a read
 *  that fails past the deadline still marks that wait stalled, then rethrows. */
async function readCardRow(
  queryClient: QueryClient,
  devUserId: string,
  pick: CardPick,
  credentials: string,
  signal: AbortSignal,
  pluginPicks = false,
): Promise<AgentRosterEntry> {
  const queryKey = queryKeys.agentModels(
    devUserId, pick.harness, pick.harnessVersion, pluginPicks, credentials);
  const startedAt = Date.now();
  const clientReadSequence = api.nextPickerReadSequence();
  try {
    const row = await api.fetchAgentModels(
      pick.harness,
      signal,
      pick.harnessVersion,
      pluginPicks,
      credentials ? credentials.split(",") : [],
    );
    const stamped = { ...withListingWait(row, queryClient.getQueryData(queryKey), Date.now()), clientReadSequence, clientReadAt: startedAt };
    // Every read lists the preferred sign-in, so it also fills that sign-in's key unless a row landed
    // there meanwhile: a card taking it reads nothing again (#1784) and shows no older list.
    const preferred = stamped.satisfyingCredentialId === credentials ? undefined : stamped.satisfyingCredentialId;
    const preferredKey = preferred && queryKeys.agentModels(
      devUserId, pick.harness, pick.harnessVersion, pluginPicks, preferred);
    // Review finding shown invalid: a row written in the millisecond this read began is as recent
    // as the read's start, so keeping it shows a current list; the preferred key comes from this
    // response, so its state cannot be captured before the await.
    if (
      preferredKey &&
      (queryClient.getQueryState(preferredKey)?.dataUpdatedAt ?? 0) < startedAt
    ) {
      queryClient.setQueryData(preferredKey, stamped);
    }
    return stamped;
  } catch (error) {
    const stalled = stalledIfOverdue(queryClient.getQueryData(queryKey), Date.now());
    if (stalled) queryClient.setQueryData(queryKey, stalled);
    throw error;
  }
}

/** The picker's roster: verdicts for options and each picked card's full row at its release, re-read
 *  as listings land; `pluginPicks` reads a plugin's roster, each pick from its stored card first. */
export function usePickerRoster(devUserId: string, picks: readonly CardPick[], pluginPicks = false) {
  const list = useAgentRoster(devUserId, pluginPicks);
  const queryClient = useQueryClient();
  const stored = useZeroAgentPickCards(devUserId, pluginPicks);
  const storedCards = Array.isArray(stored) ? stored[0] : undefined;
  const cardsPending = stored === ZERO_PENDING;
  // Once the Zero read is revoked, every plugin row is cleared, shown or cached, before a GET re-reads it.
  const pluginRows = ["agents", devUserId, "models", "plugin-picks"];
  const revoked = useZeroRevocationReset(pluginRows, isZeroRevoked(stored) ? stored.zeroReadRevokedAt : undefined, {
    scopeKey: pluginRows,
    match: /** Whether a key holds one of this viewer's plugin rows. */ (key) =>
      key[0] === "agents" && key[1] === devUserId && key[2] === "models" && key.at(-1) === "plugin-picks",
  }) && pluginPicks;
  // The REST roster subscription already invalidates model rows under the same prefix.
  useLiveSubjects([!list.fallbackEvents && liveSubject.credentials(devUserId), !list.fallbackEvents && liveSubject.endpoints(devUserId),
    !list.fallbackEvents && liveSubject.platformModels],
    ["agents", devUserId, "models"]);
  const [cardDropTick, setCardDropTick] = useState(0);
  // Only picked cards stay observed, so a roster invalidation never re-reads
  // an agent that was loaded and then dropped (CodeRabbit, PR 554).
  const keys = useMemo(() => Array.from(new Set(picks.map(cardRowKey))).sort(), [picks]);
  const reads = useMemo(() => keys.map((key) => {
    const pick = picks.find((candidate) => cardRowKey(candidate) === key) ?? {
      harness: key,
    };
    const credentials = rowCredentials(picks, key);
    const queryKey = queryKeys.agentModels(
      devUserId, pick.harness, pick.harnessVersion, pluginPicks, credentials);
    // A plugin pick that names no release opens on its stored card.
    const opensOnCard = pluginPicks && !pick.harnessVersion;
    const wire = opensOnCard ? storedCards?.cards.find((row) => row.harness === pick.harness) : undefined;
    const card = wire && api.agentPickCardFromWire(pick.harness, wire.card);
    const covered = card && cardCovers(card, credentials) ? card.row : undefined;
    const cached = opensOnCard && storedCards && !covered ? queryClient.getQueryData<AgentRosterEntry>(queryKey) : undefined;
    const cardWithdrawn = cached !== undefined && cached.clientReadSequence === undefined;
    return { pick, credentials, queryKey, card: covered, cardWithdrawn, held: Boolean(covered) || (opensOnCard && cardsPending) };
    // `cardDropTick` re-reads the cache after withdrawn Zero cards are removed.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }), [cardDropTick, cardsPending, devUserId, keys, picks, pluginPicks, queryClient, storedCards]);
  const combine = useCallback(
    /** Keep results keyed by their picked card, including rows waiting on Zero or REST. */
    (results: readonly UseQueryResult<AgentRosterEntry, Error>[]): PickedAgentRows => {
      const rows = new Map<string, AgentRosterEntry>();
      const rowErrors = new Map<string, Error>();
      const pendingRows = new Set<string>();
      results.forEach((result, index) => {
        const item = reads[index];
        if (!item) return;
        const key = cardRowKey(item.pick);
        if (result.data) rows.set(key, result.data);
        else if (result.error) rowErrors.set(key, result.error);
        else if (result.isFetching || (item.held && !item.card)) pendingRows.add(key);
      });
      return { rows, rowErrors, pendingRows };
    },
    [reads],
  );
  useEffect(/** Cache covered cards and drop withdrawn Zero cards before REST re-reads them. */ () => {
    if (!storedCards || revoked) return undefined;
    let dropped = false;
    for (const { queryKey, card, cardWithdrawn } of reads) {
      if (cardWithdrawn) {
        // Removal cancels the query synchronously. Waiting for cancellation first can delete a replacement card.
        queryClient.removeQueries({ queryKey, exact: true });
        dropped = true;
        continue;
      }
      // Review (an older card lands over a newer GET), shown invalid: it doesn't stay. Whatever made the GET newer
      // also marks the account, so a rebuilt card follows, unless the rebuild matches this card and it wasn't old.
      // Only `synced_at` and the OpenRouter list's times change with no mark, and a plugin pick shows neither.
      if (!card || (queryClient.getQueryState(queryKey)?.dataUpdatedAt ?? 0) >= storedCards.arrivedAt) continue;
      // A GET still running may hold an older answer, and nothing would re-read over it; whoever awaits it gets the card.
      void queryClient.cancelQueries({ queryKey, exact: true });
      const row = withListingWait(card, queryClient.getQueryData(queryKey), Date.now());
      queryClient.setQueryData(queryKey, row, { updatedAt: storedCards.arrivedAt });
    }
    if (!dropped) return;
    let active = true;
    queueMicrotask(/** Recompute REST eligibility once the cache changes have settled. */ () => {
      if (active) setCardDropTick((tick) => tick + 1);
    });
    return /** Ignore this notification if the picks changed or the picker closed. */ () => { active = false; };
  }, [queryClient, reads, revoked, storedCards]);
  const read = useQueries({
    queries: reads.map(({ pick, credentials, queryKey, held, cardWithdrawn }) => {
      return {
        queryKey,
        // While off, the read keeps the row it shows: a card's, or the last one while Zero is pending.
        enabled: !held && !revoked && !cardWithdrawn,
        queryFn: ({ signal }: { signal: AbortSignal }) =>
          readCardRow(queryClient, devUserId, pick, credentials, signal, pluginPicks),
        retry: (failures: number, error: Error) => retryCardRead(queryClient, queryKey, pick.harnessVersion, failures, error),
        staleTime: 0,
        // A row the pick has just read stays cached on mount; an invalidated
        // row refetches once so returning after refresh never stays stalled.
        refetchOnMount: (query: { state: { isInvalidated: boolean } }) =>
          query.state.isInvalidated,
      };
    }),
    combine,
  });
  const withdrawnKeys = useMemo(
    /** Row keys whose cached Zero card was withdrawn by a clean marker and must drop at once. */
    () => new Set(reads.filter(/** Keep picks holding a withdrawn Zero card. */ (item) => item.cardWithdrawn)
      .map(/** Map each withdrawn pick to its row key. */ (item) => cardRowKey(item.pick))),
    [reads],
  );
  const picked = useMemo(/** Hide withdrawn Zero cards synchronously before cache removal finishes. */ (): PickedAgentRows => {
    if (revoked) return NO_PICKED_ROWS;
    if (withdrawnKeys.size === 0) return read;
    const rows = new Map(read.rows);
    for (const key of withdrawnKeys) rows.delete(key);
    return { ...read, rows };
  }, [read, revoked, withdrawnKeys]);
  const waits = [...picked.rows.values()].flatMap((row) =>
    row.listingWait && !row.listingWait.stalled ? [row.listingWait.since] : []);
  // A card waiting on a listing re-reads when the sign-in's listing is stored.
  useLiveSubjects([waits.length > 0 && liveSubject.listings(devUserId)], ["agents", devUserId, "models"]);
  const firstDeadline = waits.length > 0 ? Math.min(...waits) + LISTING_DEADLINE_MS : null;
  useEffect(() => {
    if (firstDeadline === null) return;
    // The deadline is the browser's own clock: it marks waits stalled, reading nothing.
    const timer = setTimeout(() => {
      for (const key of keys) {
        const pick = picks.find((candidate) => cardRowKey(candidate) === key) ?? { harness: key };
        const rowKey = queryKeys.agentModels(
          devUserId, pick.harness, pick.harnessVersion, pluginPicks, rowCredentials(picks, key));
        const stalled = stalledIfOverdue(queryClient.getQueryData(rowKey), Date.now());
        if (stalled) queryClient.setQueryData(rowKey, stalled);
      }
    }, Math.max(0, firstDeadline - Date.now()));
    return () => clearTimeout(timer);
  }, [firstDeadline, keys, picks, devUserId, queryClient, pluginPicks]);
  const loadAgentModels = useCallback(
    // Always a fresh read (staleTime 0); an in-flight one is shared. The selector adds
    // or moves a target from the row this resolves with, read naming its sign-in.
    (name: string, credentialId = "", version?: string) => {
      const queryKey = queryKeys.agentModels(devUserId, name, version, pluginPicks, credentialId);
      return queryClient.fetchQuery({
        queryKey,
        queryFn: ({ signal }) =>
          readCardRow(
            queryClient, devUserId, { harness: name, harnessVersion: version }, credentialId,
            signal, pluginPicks),
        retry: (failures, error) => retryCardRead(queryClient, queryKey, version, failures, error),
        staleTime: 0,
      });
    },
    [devUserId, queryClient, pluginPicks],
  );
  // The picker read number of the last change heard to what a card is built from; none is known until it listens.
  const lastChange = useRef(Infinity);
  const live = useLiveEvents();
  useEffect(() => {
    if (!live) return undefined;
    /** Every read begun before now may hold what just changed. */
    const heard = () => { lastChange.current = api.nextPickerReadSequence(); };
    heard();
    return live.add(cardSubjects(devUserId), heard);
  }, [live, devUserId]);
  const heldAgentModels = useCallback(
    /** The held row a pick naming this sign-in would read, if the stream is up and its read is proved
     *  newer than the last change, expired key and failed read of the harness. A tie waits. */
    (name: string, credentialId = "", vault?: readonly Credential[]): AgentRosterEntry | undefined => {
      if (!vault || !live?.hearing(cardSubjects(devUserId))) return undefined;
      // A harness has a row for each sign-in its reads named: a failed read of one counts for all.
      const failedAt = Math.max(0, ...queryClient.getQueryCache()
        .findAll({ queryKey: queryKeys.agentModels(devUserId, name).slice(0, -1) })
        .map(({ state }) => state.errorUpdatedAt));
      /** The current row held under one sign-in's key. */
      const current = (id: string) => {
        const state = queryClient.getQueryState<AgentRosterEntry>(
          queryKeys.agentModels(devUserId, name, undefined, pluginPicks, id));
        const { data: row, isInvalidated } = state ?? {};
        if (!row || isInvalidated || (row.clientReadSequence ?? 0) <= lastChange.current) return undefined;
        const readAt = row.clientReadAt ?? 0;
        return failedAt >= readAt || vault.some(({ expiresAt }) => expiresAt &&
          Date.parse(expiresAt) >= readAt && Date.parse(expiresAt) <= Date.now()) ? undefined : row;
      };
      const plain = current("");
      // The read naming no sign-in answers for one this harness never offers, or already prefers.
      return current(credentialId) ?? (plain && cardCovers(
        { row: plain, credentialIds: [plain.satisfyingCredentialId ?? ""] }, credentialId) ? plain : undefined);
    },
    [devUserId, live, pluginPicks, queryClient],
  );
  return {
    verdicts: list.data?.verdicts ?? NO_VERDICTS,
    unreadable: list.data?.unreadable ?? NO_UNREADABLE,
    rows: picked.rows,
    rowErrors: picked.rowErrors,
    pendingRows: picked.pendingRows,
    error: list.error,
    isError: list.isError,
    isFetching: list.isFetching,
    isPending: list.isPending,
    refetch: list.refetch,
    loadAgentModels,
    heldAgentModels,
  };
}

/** Keep a refused card editable in the benchmark launcher while admission still
 *  uses the refused row. Consumers without editable versions only need the error. */
export function useVersionFallbackRows(
  devUserId: string,
  picks: readonly CardPick[],
  rowErrors: ReadonlyMap<string, Error>,
) {
  const queryClient = useQueryClient();
  const refusedVersionPicks = picks.filter((pick) => {
    const error = rowErrors.get(cardRowKey(pick));
    return pick.harnessVersion && error instanceof api.ApiRequestError && (error.status === 422 || error.status === 503);
  });
  const fallbackHarnesses = [...new Set(refusedVersionPicks.map((pick) => pick.harness))];
  const unversionedPicks = refusedVersionPicks.map((pick) => ({ ...pick, harnessVersion: undefined }));
  const fallbackResults = useQueries({
    queries: fallbackHarnesses.map((harness) => {
      const credentials = rowCredentials(unversionedPicks, harness);
      return {
        queryKey: queryKeys.agentModels(devUserId, harness, undefined, false, credentials),
        queryFn: ({ signal }: { signal: AbortSignal }) =>
          readCardRow(queryClient, devUserId, { harness }, credentials, signal, false),
      };
    }),
  });
  return new Map(refusedVersionPicks.flatMap((pick) => {
    const row = fallbackResults[fallbackHarnesses.indexOf(pick.harness)]?.data;
    return row ? [[cardRowKey(pick), row] as const] : [];
  }));
}

/** Account judge catalogs from the viewer's stored rows, or from REST when Zero has no whole answer,
 *  with a bounded wait per credential for a listing the main VM has yet to store. */
export function useJudgeCatalog(devUserId: string, credentialId = "", asksReprobe = credentialId === "") {
  const queryClient = useQueryClient();
  const key = JSON.stringify([devUserId, credentialId]);
  const [wait, setWait] = useState<{
    key: string; since: number; stalled: boolean;
  } | null>(null);
  const catalogKey = useMemo(() => queryKeys.judgeCatalog(devUserId, credentialId), [credentialId, devUserId]);
  const subjects = useMemo(
    () => [liveSubject.credentials(devUserId), liveSubject.endpoints(devUserId), liveSubject.platformModels]
      .filter((subject): subject is string => Boolean(subject)),
    [devUserId],
  );
  const stored = useZeroJudgeSources(devUserId);
  const marker = Array.isArray(stored) && stored[0]?.userId === devUserId ? stored[0] : undefined;
  const sources = useMemo(() => marker && api.judgeCatalogFromStored(marker.judgeSources, credentialId), [credentialId, marker]);
  // The form's default read asks for the re-probe the GET made; its picked read, plain too with no key picked, would repeat it.
  useEndpointReprobe(`judges:${devUserId}`, marker?.verdicts, asksReprobe, useZeroReadRevokedAt());
  const withdrawal = isZeroRevoked(stored) ? stored : undefined;
  const waiting = stored === ZERO_PENDING || (withdrawal !== undefined && "rebuilding" in withdrawal && withdrawal.rebuilding === true);
  const fromZero = sources !== undefined;
  const fallback = !waiting && !fromZero;
  // A self-hosted re-probe or a platform listing refresh finishes after the read returns; either event re-reads every judge catalog.
  useLiveSubjects(fromZero ? [] : subjects, queryKeys.judgeCatalog(devUserId));
  const restReady = useLeaderboardRestEnabled({
    key: hashKey(catalogKey),
    scope: hashKey(catalogKey),
    subject: subjects,
    enabled: fallback,
    eligible: true,
    hasRow: false,
  });
  const handoff = useZeroFallbackBoundary(catalogKey, fromZero, fallback);
  const { rest, gate, resetting } = useZeroRestQuery({
    queryKey: catalogKey,
    queryFn: ({ signal }) => api.fetchJudgeCatalog(signal, credentialId),
    staleTime: 60_000,
  }, { enabled: true, fromZero, fallback: restReady, revokedAt: withdrawal?.zeroReadRevokedAt ?? handoff });
  const showReplica = fromZero && !gate.refusalError && !resetting;
  useEffect(/** Abort an obsolete fallback when Zero answers the same key. */ () => {
    if (showReplica && rest.isFetching) void queryClient.cancelQueries({ queryKey: catalogKey, exact: true });
  }, [catalogKey, queryClient, rest.isFetching, showReplica]);
  const shown = showReplica ? sources : waiting || gate.maskCachedData ? undefined : rest.data;
  const pending = shown?.some((source) => source.reason === "listing") ?? false;
  useLiveSubjects([!fromZero && pending && !(wait?.key === key && wait.stalled) && liveSubject.listings(devUserId)], catalogKey);
  useEffect(() => {
    // A rebuild hides the rows for a moment; the wait it interrupts keeps its start.
    if ((!pending && shown !== undefined && wait !== null) || (pending && wait?.key !== key)) {
      const timer = setTimeout(() => {
        setWait(pending ? { key, since: Date.now(), stalled: false } : null);
      }, 0);
      return () => clearTimeout(timer);
    }
    if (!wait || wait.key !== key || wait.stalled || !pending) return;
    const timer = setTimeout(() => {
      setWait((current) => current?.key === key ? { ...current, stalled: true } : current);
    }, Math.max(0, wait.since + LISTING_DEADLINE_MS - Date.now()));
    return () => clearTimeout(timer);
  }, [key, pending, shown, wait]);
  const data = useMemo(() => {
    if (!pending || !wait || wait.key !== key) return shown;
    return shown?.map((source) => source.reason === "listing"
      ? { ...source, listingWait: { since: wait.since, stalled: wait.stalled } }
      : source);
  }, [key, pending, shown, wait]);
  /** An explicit retry starts a fresh bounded wait for this credential; Zero's rows are already current. */
  const refetch = async (): Promise<void> => {
    setWait({ key, since: Date.now(), stalled: false });
    if (!showReplica) await rest.refetch();
  };
  return {
    data,
    error: showReplica || waiting ? null : rest.error ?? (gate.refusalError instanceof Error ? gate.refusalError : null),
    isFetching: !showReplica && rest.isFetching,
    refetch,
  };
}

export interface NavigationIntents {
  openTrial: (trialId: string) => void;
  openCriterion: (criterionId: string) => void;
}

export interface Workspace {
  transcriptRead?: TranscriptReadState;
  /** The selected trial's successful detail for the current viewer. */
  recordedTrial?: Pick<Awaited<ReturnType<typeof api.fetchApiTrial>>, "trial_id" | "redacted" | "team_members">;
  isLoading: boolean;
  error: Error | null;
  refetch?: () => void;
  resources: ResourceEnvelope;
  actions: ActionEnvelope;
}

/** A fork draft's comparison workspace; after a gate start it follows that gate's job until the draft shows it running. */
export function useForkComparison(
  draftId: string,
  devUserId: string,
): Workspace {
  const queryClient = useQueryClient();
  // Set by a gate start until the draft shows it running; the start's job is the change.
  const [gateStarted, setGateStarted] = useState<{ draftId: string; devUserId: string } | null>(null);
  const draftKey = queryKeys.forkComparisonDraft(draftId, devUserId);
  const draft = useQuery({
    queryKey: draftKey,
    queryFn: ({ signal }) =>
      forkComparisonApi.loadForkDraftSnapshot(draftId, signal),
    enabled: Boolean(draftId) && Boolean(devUserId),
  });
  const gateActive = draft.data?.gateRun.active ?? false;
  const startedHere = gateStarted?.draftId === draftId && gateStarted.devUserId === devUserId;
  if (startedHere && gateActive) setGateStarted(null);
  useEffect(() => {
    if (!startedHere) return;
    // One deadline that reads nothing: a start whose job is never seen stops listening.
    const timer = setTimeout(() => setGateStarted(null), STARTED_GATE_GRACE_MS);
    return () => clearTimeout(timer);
  }, [startedHere]);
  useLiveSubjects([(gateActive || startedHere) && liveSubject.user(devUserId)], draftKey);
  const parentTaskId = draft.data?.parentTaskId ?? "";
  const parentDigest = draft.data?.parentDigest ?? "";
  const parentKey = queryKeys.forkComparisonParent(
    parentTaskId,
    parentDigest,
    devUserId,
  );
  const parent = useQuery({
    queryKey: parentKey,
    queryFn: ({ signal }) =>
      forkComparisonApi.loadForkParentSnapshot(
        parentTaskId,
        parentDigest,
        signal,
      ),
    enabled: Boolean(parentTaskId) && Boolean(parentDigest) && Boolean(devUserId),
    staleTime: 60_000,
  });
  const assembled = useMemo(() => {
    if (!draft.data || !parent.data) return {};
    try {
      return {
        comparison: forkComparisonApi.combineForkComparison(
          draft.data,
          parent.data,
        ),
      };
    } catch (cause) {
      return {
        error: cause instanceof Error ? cause : new Error("Comparison is incoherent."),
      };
    }
  }, [draft.data, parent.data]);
  const gate = useMutation({
    mutationFn: async () => {
      const current = queryClient.getQueryData<
        forkComparisonApi.ForkDraftComparisonSnapshot
      >(draftKey);
      if (!current) throw new Error("Fork comparison is not loaded.");
      await forkComparisonApi.runForkGate(
        draftId,
        current.gateRun.revisionId,
        current.gateRun.estimatedUsd,
      );
    },
    onError: () =>
      queryClient.invalidateQueries({ queryKey: draftKey }),
    onSuccess: () => {
      setGateStarted({ draftId, devUserId });
      return Promise.all([
        queryClient.invalidateQueries({ queryKey: draftKey }),
        queryClient.invalidateQueries({
          queryKey: queryKeys.draftAuthoring(draftId, devUserId),
        }),
      ]);
    },
  });

  return {
    isLoading:
      draft.isPending ||
      (Boolean(parentTaskId) && parent.isPending),
    error: draft.error ?? parent.error ?? assembled.error ?? null,
    resources: assembled.comparison
      ? { forkComparison: assembled.comparison }
      : {},
    actions: { "draft.runGate": gate.mutateAsync },
  };
}

/**
 * Everything the workbench and trial surfaces need, in module-contract shape.
 *
 * `trialId` is optional: a task with no runs yet resolves `transcript` and
 * `grade` to undefined, which is exactly why a layout for that state must not
 * place modules requiring them. The host makes that mismatch visible instead
 * of silently rendering an empty panel.
 */

export function useWorkspace(
  taskId: string | undefined,
  trialId: string | undefined,
  intents: NavigationIntents,
  devUserId?: string,
  mode: "preview" | "authoring" = "preview",
  context?: TranscriptContext,
): Workspace {
  const queryClient = useQueryClient();
  const liveReference = Boolean(trialId && isLiveTrialReference(trialId));
  const authoringMode = mode === "authoring";
  const authoringKey = queryKeys.authoringWorkspace(taskId, devUserId);
  /* Non-authoring writes must refresh BOTH roots: the "task" prefix and the
     preview workspace the live workbench actually displays (Devin, PR 101). */
  const invalidateTaskView = () => {
    void queryClient.invalidateQueries({ queryKey: queryKeys.task(taskId) });
    void queryClient.invalidateQueries({
      queryKey: queryKeys.previewWorkspace(taskId, devUserId),
    });
  };

  const authoring = useQuery({
    queryKey: authoringKey,
    queryFn: () =>
      authoringApi.loadAuthoringWorkspace(taskId as string),
    enabled: authoringMode && Boolean(taskId) && Boolean(devUserId),
  });

  /* One workspace fetch per load: task and criteria select from this
     single query (a query each doubled the load — Devin, PR 101). */
  /* Fixture TASK_ID is not a server task — the live workspace fetch 404s
     and wiped the demo trial view (Devin, PR 101). */
  const fixtureTask = taskId === fixtures.TASK_ID;
  const liveWorkspace = Boolean(taskId) && Boolean(devUserId) && !fixtureTask;
  const syncedTask = useZeroTaskDisplay(taskId, liveWorkspace && !authoringMode);
  const syncedTaskRevision = syncedTask && typeof syncedTask === "object" && "sourceRevision" in syncedTask
    ? String(syncedTask.sourceRevision) : undefined;
  const syncedTaskDigest = syncedTask && typeof syncedTask === "object" && "sourceDigest" in syncedTask
    ? syncedTask.sourceDigest : undefined;
  const syncedTaskArchiveDigest = syncedTask && typeof syncedTask === "object" && "archiveDigest" in syncedTask
    ? syncedTask.archiveDigest : undefined;
  const taskRevokedAt = syncedTask && typeof syncedTask === "object" && "zeroReadRevokedAt" in syncedTask
    ? Number(syncedTask.zeroReadRevokedAt) : undefined;
  const withdrawal = useMemo(/** A provider can repeat its marker after an intervening complete answer. */ () =>
    taskRevokedAt === undefined ? undefined : queryKeys.previewWorkspace(taskId, devUserId),
  [taskId, devUserId, taskRevokedAt]);
  const [clearedWithdrawal, setClearedWithdrawal] = useState<typeof withdrawal>();
  const taskReauthorizing = withdrawal !== undefined && clearedWithdrawal !== withdrawal;
  const previewWorkspace = useQuery({
    ...taskPreviewQuery(taskId as string, devUserId),
    enabled: liveWorkspace && !authoringMode && !taskReauthorizing,
  });
  const refused = withdrawal ? previewWorkspace.isError : accessFailure(previewWorkspace.error);
  const visibleWorkspace = taskReauthorizing || refused ? undefined : previewWorkspace.data;
  useEffect(/** Cancel older reads and clear this viewer's preview before enabling its next read. */ () => {
    if (!withdrawal) return;
    let active = true;
    void queryClient.resetQueries({ queryKey: withdrawal, exact: true }).then(/** Enable only the current preview. */ () => {
      if (active) setClearedWithdrawal(withdrawal);
    });
    return /** Ignore completion after a viewer or task change. */ () => { active = false; };
  }, [withdrawal, queryClient]);
  const observedTaskRevision = useRef<{ taskId: string | undefined; userId: string | undefined; revision?: string } | undefined>(undefined);
  useEffect(/** A complete replica row can restore access even when the underlying content did not change. */ () => {
    const previous = observedTaskRevision.current;
    const firstRevision = previous?.taskId !== taskId || previous?.userId !== devUserId;
    if (firstRevision || !liveWorkspace || authoringMode) observedTaskRevision.current = undefined;
    if (!liveWorkspace || authoringMode) return;
    if (taskRevokedAt !== undefined) {
      if (!firstRevision) observedTaskRevision.current = { taskId, userId: devUserId };
      return;
    }
    if (!syncedTaskRevision) return;
    if (!firstRevision && previous?.revision === syncedTaskRevision) return;
    const recovering = !firstRevision && previous?.revision === undefined;
    if (recovering && (!previewWorkspace.data || previewWorkspace.error || previewWorkspace.isFetching)) {
      observedTaskRevision.current = { taskId, userId: devUserId, revision: syncedTaskRevision };
      void queryClient.resetQueries({ queryKey: queryKeys.previewWorkspace(taskId, devUserId), exact: true });
      return;
    }
    if (!previewWorkspace.data && previewWorkspace.isFetching) return;
    observedTaskRevision.current = { taskId, userId: devUserId, revision: syncedTaskRevision };
    // The first replica row confirms matching REST content; later revision changes refresh capabilities too.
    if ((firstRevision || recovering) && syncedTaskDigest === previewWorkspace.data?.task.digest &&
      syncedTaskArchiveDigest === (previewWorkspace.data?.task.archiveDigest ?? null)) return;
    void queryClient.invalidateQueries({ queryKey: taskPreviewQuery(taskId as string, devUserId).queryKey });
  }, [syncedTaskRevision, syncedTaskDigest, syncedTaskArchiveDigest, taskRevokedAt, taskId, devUserId, liveWorkspace, authoringMode, previewWorkspace.data, previewWorkspace.error, previewWorkspace.isFetching, queryClient]);
  const task = useQuery({
    queryKey: queryKeys.task(taskId),
    queryFn: () => api.fetchTask(taskId as string),
    enabled: Boolean(taskId) && !liveWorkspace && !authoringMode,
  });
  const criteria = useQuery({
    queryKey: queryKeys.criteria(taskId),
    queryFn: () => api.fetchCriteria(taskId as string),
    enabled: Boolean(taskId) && !liveWorkspace && !authoringMode,
  });
  const taskData = liveWorkspace ? visibleWorkspace?.task : task.data;
  const criteriaData = liveWorkspace
    ? visibleWorkspace?.criteria
    : criteria.data;
  const recordedDetail = useQuery({
    ...trialDetailQuery(trialId ?? "", devUserId ?? ""),
    enabled: Boolean(trialId && devUserId && api.isApiTrialId(trialId)),
  });
  // A task that names a log streams it: its tab reads that stream while open (ADR-0097), so the page waits for the task.
  const streamsTranscript = !taskId || Boolean(taskData && !taskData.liveLog);
  const { liveTranscript, kept, followedRef } = useKeptStream(trialId, devUserId, streamsTranscript,
    liveReference || recordedDetail.isSuccess && !recordedDetail.data?.finished_at, context, recordedDetail);
  // Once the run has ended only a kept stream's steps are used: its loading and error states are dropped.
  const streaming = kept ? undefined : liveTranscript;
  const held = kept && liveTranscript.transcript?.steps.length ? liveTranscript.transcript : undefined;
  // Whether those steps stand in for the stored ones, which are then not read.
  const standsIn = Boolean(held && !liveTranscript.partial);
  // A live reference has no recorded row until its terminal event names the ingested trial.
  const recordedTrialId = liveReference ? liveTranscript.recordedTrialId : trialId;
  const transcriptKey = queryKeys.transcript(recordedTrialId ?? "", devUserId);
  const transcript = useQuery({
    queryKey: transcriptKey,
    queryFn: async () => {
      const detail = devUserId && api.isApiTrialId(recordedTrialId as string)
        ? await queryClient.fetchQuery(trialDetailQuery(recordedTrialId as string, devUserId))
        : undefined;
      const recorded = await api.fetchTranscript(recordedTrialId as string, devUserId, detail);
      // A queued trial has no transcript yet; that is absence, not an error.
      if (recorded === null) return null;
      // Completed body evidence is paged separately; this read supplies current run metadata.
      return recorded;
    },
    enabled: Boolean(recordedTrialId),
    gcTime: 5 * 60_000,
  });
  // A queued or running trial's row re-reads when the trial changes, so the page leaves that state by itself.
  useLiveSubjects([(transcript.data === null || transcript.data?.status === "running") && liveSubject.trial(recordedTrialId)], transcriptKey);
  const preparedEnabled = Boolean(recordedTrialId && devUserId && api.isApiTrialId(recordedTrialId) &&
    transcript.data && transcript.data.status !== "queued" && transcript.data.status !== "running" && transcript.data.steps.length === 0 && !standsIn);
  const prepared = usePreparedDisplay(recordedTrialId, devUserId, preparedEnabled);
  const fallback = useQuery({
    queryKey: [...queryKeys.transcript(recordedTrialId ?? "", devUserId), "fallback"],
    queryFn: ({ signal }) => fetchRecordedTrajectory(recordedTrialId as string, signal, undefined, recordedDetail.data),
    enabled: preparedEnabled && prepared.canUseLegacyFallback,
    gcTime: 0,
  });
  const legacyTrajectory = prepared.canUseLegacyFallback ? fallback.data?.trajectory : undefined;
  const recordedTranscript = useMemo(() => {
    const recorded = transcript.data;
    const trajectory = legacyTrajectory ?? (prepared.isPending ? null : prepared.trajectory);
    if (!recorded || !trajectory) return recorded;
    const completeTrajectory = !prepared.hasMore || Boolean(legacyTrajectory);
    const projected = transcriptFromAtif(
      recorded.trialId,
      trajectory,
      !completeTrajectory || recorded.status === "queued" ? "running" : recorded.status,
      recorded.costUsd,
      { sourceComplete: completeTrajectory },
    );
    const thinking = recorded.tokens.thinking ?? projected.tokens.thinking ?? null;
    return {
      ...recorded,
      tokens: { ...recorded.tokens, thinking },
      steps: projected.steps,
      ...(projected.finalAnswer ? { finalAnswer: projected.finalAnswer } : {}),
    };
  }, [transcript.data, legacyTrajectory, prepared.isPending, prepared.trajectory, prepared.hasMore]);
  // A stream that fell short of the whole run gives way once any stored step loads.
  const keptSteps = standsIn || !recordedTranscript?.steps.length ? held : undefined;
  const storedRead: TranscriptReadState = {
    ...prepared.state,
    teamSummary: isTeamRun(transcript.data?.agent, recordedDetail.data),
    isPending: transcript.isPending && transcript.fetchStatus !== "idle" || streaming?.isPending || prepared.isPending || prepared.canUseLegacyFallback && fallback.isFetching,
    error: transcript.error ?? streaming?.error ?? (prepared.canUseLegacyFallback ? fallback.error : null) ??
      (prepared.canUseLegacyFallback && prepared.metadata.error instanceof PreparedDisplayUnsupported ? null : prepared.error),
    /** Retry the failed panel reads without blocking the loaded task. */
    retry: () => { void transcript.refetch(); if (prepared.canUseLegacyFallback && fallback.isError) void fallback.refetch(); prepared.retry(); },
  };
  // Steps that stand in leave only the stored row to read.
  const transcriptRead: TranscriptReadState = standsIn
    ? { ...storedRead, isPending: false, hasMore: false, isFetching: false, error: transcript.error,
      retry: /** Read the stored row again. */ () => void transcript.refetch() }
    : storedRead;
  const grade = useQuery({
    queryKey: queryKeys.grade(trialId ?? "", devUserId),
    queryFn: async () => {
      const detail = devUserId && api.isApiTrialId(trialId as string)
        ? await queryClient.fetchQuery(trialDetailQuery(trialId as string, devUserId))
        : undefined;
      return api.fetchGrade(trialId as string, devUserId, detail);
    },
    enabled: Boolean(trialId) && !liveReference,
  });

  const setInstruction = useMutation<
    authoringApi.AuthoringWorkspace | undefined,
    Error,
    string
  >({
    mutationFn: async (instruction: string) => {
      if (!authoringMode) {
        await api.setTaskInstruction(taskId as string, instruction);
        return undefined;
      }
      const workspace = queryClient.getQueryData<authoringApi.AuthoringWorkspace>(
        authoringKey,
      );
      if (!workspace || !devUserId) throw new Error("Authoring workspace is not loaded.");
      return await authoringApi.writeAuthoringInstruction(
        workspace,
        instruction,
      );
    },
    onSuccess: (workspace) => {
      if (authoringMode && workspace) {
        queryClient.setQueryData(authoringKey, workspace);
      } else {
        invalidateTaskView();
      }
    },
  });
  const setTitle = useMutation({
    mutationFn: (title: string) => api.setTaskTitle(taskId as string, title),
    onSuccess: () => invalidateTaskView(),
  });
  const setWeight = useMutation<
    authoringApi.AuthoringWorkspace | undefined,
    Error,
    { id: string; weight: number }
  >({
    mutationFn: async ({ id, weight }) => {
      if (!authoringMode) {
        await api.setCriterionWeight(taskId as string, id, weight);
        return undefined;
      }
      const workspace = queryClient.getQueryData<authoringApi.AuthoringWorkspace>(
        authoringKey,
      );
      if (!workspace || !devUserId) throw new Error("Authoring workspace is not loaded.");
      return await authoringApi.updateAuthoringCriterion(
        workspace,
        id,
        { weight },
      );
    },
    onSuccess: (workspace) => {
      if (authoringMode && workspace) {
        queryClient.setQueryData(authoringKey, workspace);
      } else {
        invalidateTaskView();
      }
    },
  });
  const setStatement = useMutation<
    authoringApi.AuthoringWorkspace | undefined,
    Error,
    { id: string; statement: string }
  >({
    mutationFn: async ({ id, statement }) => {
      if (!authoringMode) {
        await api.setCriterionStatement(taskId as string, id, statement);
        return undefined;
      }
      const workspace = queryClient.getQueryData<authoringApi.AuthoringWorkspace>(
        authoringKey,
      );
      if (!workspace || !devUserId) throw new Error("Authoring workspace is not loaded.");
      return await authoringApi.updateAuthoringCriterion(
        workspace,
        id,
        { statement },
      );
    },
    onSuccess: (workspace) => {
      if (authoringMode && workspace) {
        queryClient.setQueryData(authoringKey, workspace);
      } else {
        invalidateTaskView();
      }
    },
  });
  const removeCriterion = useMutation<
    authoringApi.AuthoringWorkspace | undefined,
    Error,
    string
  >({
    mutationFn: async (id: string) => {
      if (!authoringMode) {
        await api.removeCriterion(taskId as string, id);
        return undefined;
      }
      const workspace = queryClient.getQueryData<authoringApi.AuthoringWorkspace>(
        authoringKey,
      );
      if (!workspace || !devUserId) throw new Error("Authoring workspace is not loaded.");
      return await authoringApi.removeAuthoringCriterion(workspace, id);
    },
    onSuccess: (workspace) => {
      if (authoringMode && workspace) {
        queryClient.setQueryData(authoringKey, workspace);
      } else {
        invalidateTaskView();
      }
    },
  });
  const setGroundTruth = useMutation({
    mutationFn: ({ id, score }: { id: string; score: number }) =>
      api.setGroundTruth(trialId as string, id, score),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: queryKeys.grade(trialId ?? "", devUserId) }),
  });

  const resources: ResourceEnvelope = useMemo(
    () => {
      const workspaceTask = authoringMode ? authoring.data?.task : taskData;
      const rows = keptSteps
        ? overStoredRow(keptSteps, transcript.data)
        : withRecordedVersion(streaming?.transcript, recordedTranscript ?? undefined) ?? recordedTranscript ?? undefined;
      return {
        task: workspaceTask,
        authoringDocument: workspaceTask
          ? { instruction: workspaceTask.instruction }
          : undefined,
        criteria: authoringMode ? authoring.data?.criteria : criteriaData,
        transcript: withTranscriptContext(followedRef && rows ? { ...rows, continues: followedRef } : rows, context),
        grade: grade.data ?? undefined,
      };
    },
    [
      authoring.data,
      authoringMode,
      taskData,
      criteriaData,
      recordedTranscript,
      streaming?.transcript,
      keptSteps,
      followedRef,
      transcript.data,
      grade.data,
      context,
    ],
  );

  /**
   * Bind `mutateAsync` up front. TanStack keeps these referentially stable,
   * whereas the mutation objects change identity on every status transition —
   * depending on those would hand every module a fresh `actions` prop on each
   * render for no reason. Naming them as consts also lets the exhaustive-deps
   * rule verify the dependency list instead of being suppressed.
   */
  const setInstructionAsync = setInstruction.mutateAsync;
  const setTitleAsync = setTitle.mutateAsync;
  const setWeightAsync = setWeight.mutateAsync;
  const setStatementAsync = setStatement.mutateAsync;
  const removeCriterionAsync = removeCriterion.mutateAsync;
  const setGroundTruthAsync = setGroundTruth.mutateAsync;

  /* The gate ladder for immutable tasks (nop -> oracle). The result lands on
     the task row, so success invalidates the task query the gate panel reads. */
  const runGate = useMutation({
    mutationFn: async () => {
      if (!taskId || !devUserId) throw new Error("No task to gate.");
      await api.startGateRun(taskId);
    },
    onSettled: () => invalidateTaskView(),
  });
  const runGateAsync = runGate.mutateAsync;

  const actions: ActionEnvelope = useMemo(
    () => ({
      "task.setInstruction": async (instruction: string) => {
        await setInstructionAsync(instruction);
      },
      "authoringDocument.setInstruction": async (instruction: string) => {
        await setInstructionAsync(instruction);
      },
      "task.setTitle": async (title: string) => {
        await setTitleAsync(title);
      },
      "criteria.setWeight": async (id: string, weight: number) => {
        await setWeightAsync({ id, weight });
      },
      "criteria.setStatement": async (id: string, statement: string) => {
        await setStatementAsync({ id, statement });
      },
      "criteria.remove": async (id: string) => {
        await removeCriterionAsync(id);
      },
      "grade.setGroundTruth": async (id: string, score: number) => {
        await setGroundTruthAsync({ id, score });
      },
      "task.runGate": async () => {
        await runGateAsync();
      },
      "ui.openTrial": intents.openTrial,
      "ui.openCriterion": intents.openCriterion,
    }),
    [
      runGateAsync,
      setInstructionAsync,
      setTitleAsync,
      setWeightAsync,
      setStatementAsync,
      removeCriterionAsync,
      setGroundTruthAsync,
      intents.openTrial,
      intents.openCriterion,
    ],
  );

  const taskQueries = authoringMode ? [authoring] : liveWorkspace ? [previewWorkspace] : [task, criteria];
  const liveRefetchBlocked = !authoringMode && liveWorkspace && taskReauthorizing;
  return {
    transcriptRead,
    recordedTrial: recordedDetail.isSuccess ? recordedDetail.data : undefined,
    isLoading: taskQueries.some((query) => query.isPending && query.fetchStatus !== "idle") || taskReauthorizing && !previewWorkspace.error,
    error: (authoringMode ? authoring.error : liveWorkspace ? previewWorkspace.error : task.error) as Error | null,
    refetch: liveRefetchBlocked
      ? undefined
      : /** Re-read the active task workspace query after a load failure. */ () => {
          if (authoringMode) void authoring.refetch();
          else if (liveWorkspace) void previewWorkspace.refetch();
          else {
            void task.refetch();
            void criteria.refetch();
          }
        },
    resources,
    actions,
  };
}

export interface LiveTranscriptResult {
  readonly transcript?: Transcript;
  /** Every step the run streamed; a final trajectory replaces the transcript, never these. */
  readonly steps?: readonly AtifStep[];
  readonly error: Error | null;
  readonly isPending: boolean;
  /** The ingested trial a terminal event named, where the recorded row lives. */
  readonly recordedTrialId?: string;
  /** The stream ended without the run's whole trajectory. */
  readonly partial?: boolean;
}

interface LiveTranscriptSnapshot extends LiveTranscriptResult {
  readonly fallback?: "preview" | "recorded";
  readonly streamAgent?: string;
  readonly key: string;
}

/** Keep recorded CLI versions, retained usage and known thinking counts across playback. */
function withRecordedVersion(
  live: Transcript | undefined,
  recorded: Transcript | undefined,
): Transcript | undefined {
  if (!live || !recorded) return live;
  // A finished row's stream is a replay: its "running" previews are history, not the trial's state.
  const replaying = live.status === "running" && (recorded.status === "complete" || recorded.status === "error");
  // Apply recorded thinking independently of retained metrics; never promote a replay subtotal.
  const baseTokens = replaying || recorded.retainedMetrics ? recorded.tokens : live.tokens;
  const tokens = {
    ...baseTokens,
    thinking: recorded.tokens.thinking ?? (replaying ? null : (live.tokens.thinking ?? null)),
  };
  return {
    ...live,
    tokens,
    // A replay also takes the row's billed cost: the live estimate would read as final.
    ...(replaying ? { status: recorded.status, phase: null, costUsd: recorded.costUsd, costMeasurementSource: recorded.costMeasurementSource } : {}),
    ...(recorded.retainedMetrics ? { retainedMetrics: recorded.retainedMetrics, costUsd: recorded.costUsd, costMeasurementSource: recorded.costMeasurementSource } : {}),
    agentVersion: recorded.agentVersion,
    reportedAgentVersion: recorded.reportedAgentVersion,
    agentVersionCheck: recorded.agentVersionCheck,
  };
}

/** The stream this page followed for a trial: who was reading, and the stored trial it said it became. */
interface FollowedStream { readonly id: string; readonly user?: string; readonly trial?: string }

type StoredTrial = Awaited<ReturnType<typeof api.fetchApiTrial>>;

/** Whether the page's stored trial is the one stream *ref* ran: its row says so, or is being read for a one-trial job. */
function rowMayBeStreamed(ref: string, page: TranscriptContext | undefined,
  { data, error }: { readonly data?: StoredTrial; readonly error: unknown }): boolean {
  // A two-VM lane stores the grader's name; the name the agent pushed under rides in the row.
  return ref.startsWith(`${page?.jobId}:`) &&
    (data ? ref === `${data.job_id}:${data.agentTrialName ?? data.trial_name}` : !error && !page?.severalTrials);
}

/**
 * The live transcript of *trialId*: *followedRef* names the stream this page follows, *kept* that one past the run's end.
 * Another job's trial never matches; a refused row or another viewer forgets the stream.
 */
function useKeptStream(
  trialId: string | undefined,
  devUserId: string | undefined,
  streams: boolean,
  unfinished: boolean,
  page: TranscriptContext | undefined,
  row: { readonly data?: StoredTrial; readonly error: unknown },
): { liveTranscript: LiveTranscriptResult; kept?: string; followedRef?: string } {
  const [followed, setFollowed] = useState<FollowedStream>();
  const refused = accessFailure(row.error);
  let stream = followed && (refused || followed.user !== devUserId) ? undefined : followed;
  const wanted = streams && unfinished;
  if (wanted && !refused && trialId && stream?.id !== trialId) stream = { id: trialId, user: devUserId };
  const same = Boolean(streams && stream && trialId && (stream.id === trialId || stream.trial === trialId ||
    !stream.trial && rowMayBeStreamed(stream.id, page, row)));
  const kept = !wanted && same ? stream!.id : undefined;
  const source = kept ?? trialId;
  const liveTranscript = useLiveTranscript(source, devUserId, wanted || Boolean(kept), row.data);
  const named = source === stream?.id ? liveTranscript.recordedTrialId : undefined;
  if (stream && named && stream.trial !== named) stream = { ...stream, trial: named };
  if (stream !== followed) setFollowed(stream);
  return { liveTranscript, kept, followedRef: wanted ? trialId : kept };
}

/** A kept stream's steps under the stored row; cost, failure and `finalAnswer` are never the stream's. */
function overStoredRow(live: Transcript, row: Transcript | null | undefined): Transcript {
  if (row) return { ...row, steps: live.steps };
  return { ...live, costUsd: null, costMeasurementSource: null, retainedMetrics: undefined, gatewayCost: undefined,
    hideMissingCost: true, attemptFailure: null, finalAnswer: undefined };
}

/** Keep streaming mechanics in the host; modules still receive Transcript. */
export function useLiveTranscript(
  trialId: string | undefined,
  devUserId: string | undefined,
  enabled = true,
  trial?: StoredTrial,
): LiveTranscriptResult {
  const streamable = Boolean(
    enabled && trialId &&
      devUserId &&
      (api.isApiTrialId(trialId) || isLiveTrialReference(trialId)),
  );
  const key = streamable ? `${devUserId}\u0000${trialId}` : "";
  const [snapshot, setSnapshot] = useState<LiveTranscriptSnapshot>();

  useEffect(() => {
    if (!streamable || !trialId || !devUserId) return;
    const controller = new AbortController();
    let active = true;
    let terminal = false;
    let cursor: number | undefined;
    let steps: readonly AtifStep[] = [];
    // Frames since the last merge: a burst merges once, not once per frame.
    let pending: AtifStep[] = [];
    const flushSteps = () => {
      if (pending.length === 0) return;
      steps = mergeSteps(steps, pending);
      pending = [];
    };
    let state: LiveTrialState | undefined;
    let retry = 0;
    let previewTimer: ReturnType<typeof setTimeout> | undefined;
    let recordedTrialId: string | undefined;
    let partial = false;

    /** Save the fallback source so late trial metadata can label it without restarting the stream. */
    const publish = (transcript: Transcript, fallback?: LiveTranscriptSnapshot["fallback"]) => {
      if (active) {
        setSnapshot({ key, transcript, steps, error: null, isPending: false, recordedTrialId, partial, fallback, streamAgent: state?.agent_name });
      }
    };
    /** Each running preview carries the current execution's notice. */
    const publishPreview = () => {
      const preview = transcriptFromPreview(trialId, state, steps, "running");
      publish(state?.state === "degraded"
        ? withNotice(preview, "degraded", "Live preview degraded", state.detail ?? "Live preview temporarily unavailable.")
        : preview);
    };
    /** Publish the steps accumulated since the batch was scheduled. */
    const flushPreview = () => {
      previewTimer = undefined;
      if (!active || terminal) return;
      flushSteps();
      publishPreview();
    };
    const schedulePreview = () => {
      if (previewTimer === undefined) previewTimer = setTimeout(flushPreview, 50);
    };
    const onEvent = (event: TrialStreamEvent) => {
      if (!active) return;
      if (event.type !== "step") flushSteps();
      if (event.type === "state" || event.type === "degraded") {
        state = event.data;
        if (event.type === "degraded" && previewTimer !== undefined) {
          clearTimeout(previewTimer);
          previewTimer = undefined;
        }
        publishPreview();
        return;
      }
      if (event.type === "step") {
        retry = 0;
        cursor = event.id;
        pending.push(event.data);
        schedulePreview();
        return;
      }
      if (event.type === "reset") {
        // 448: what follows is a new execution; the old steps are not its history.
        cursor = 0;
        steps = [];
        state = undefined;
        schedulePreview();
        return;
      }

      terminal = true;
      retry = 0;
      if (previewTimer !== undefined) clearTimeout(previewTimer);
      const ingested = "trial_id" in event.data ? event.data.trial_id : undefined;
      if (ingested && !isLiveTrialReference(ingested)) recordedTrialId = ingested;
      if (
        (event.type === "complete" ||
          event.type === "failed" ||
          event.type === "cancelled") &&
        event.data.trajectory
      ) {
        publish(
          withAttemptFailure(
            transcriptFromAtif(
              event.data.trial_id ?? trialId,
              withLiveTimestamps(event.data.trajectory, steps),
              event.type === "complete" ? "complete" : "error",
            ),
            event,
          ),
        );
        return;
      }
      partial = true;
      if (event.type === "complete") {
        // A team or a CLI without a projector can finish without a root trajectory.
        const forId = event.data.trial_id ?? trialId;
        // Completion is the job's word: publish it now, upgrade to the recorded
        // transcript when it arrives (Codex P2, PR 415 r2).
        publish(transcriptFromPreview(trialId, state, steps, "complete"), "preview");
        // The recorded transcript lives under the ingested UUID; a live
        // reference has none yet (Codex P2, PR 415).
        if (isLiveTrialReference(forId)) return;
        void (async () => {
          try {
            const source = await fetchRecordedTrajectory(forId, controller.signal);
            if (!active || source === null) return;
            publish(transcriptFromAtif(forId, source.trajectory, "complete"), "recorded");
          } catch {
            // the completed preview already stands
          }
        })();
        return;
      }
      const eventState = event.type === "unsupported" ? event.data : state;
      const preview = transcriptFromPreview(
        trialId,
        eventState,
        steps,
        // The status comes from the *job*, never from the gap in our view of
        // it. `unsupported` says the worker could not project this agent's
        // log — it says nothing about the trial, which is still running, so
        // claiming an error there is the ✗ that made every non-codex run look
        // broken. `failed`/`cancelled` are the job's own terminal states and
        // are reported as such.
        event.type === "unsupported" ? "running" : "error",
      );
      publish(
        withNotice(
          withAttemptFailure(preview, event),
          event.type,
          event.type === "unsupported" ? "Live preview ended" : "Trial stream ended",
          "detail" in event.data && event.data.detail
            ? event.data.detail
            : event.type === "unsupported"
              ? "This agent has no structured projector; reload for the recorded transcript."
              : `The trial stream ended with state: ${event.type}.`,
        ),
      );
    };

    const run = async () => {
      while (active && !terminal) {
        try {
          await streamTrial(trialId, onEvent, controller.signal, cursor);
          retry = 0;
        } catch (error) {
          if (!active || controller.signal.aborted) return;
          if (!(error instanceof TrialStreamError) || !error.retryable) {
            const cause =
              error instanceof TrialStreamError
                ? error
                : new Error("Live trial stream failed");
            // A pending preview would overwrite the notice; its steps join it instead.
            if (previewTimer !== undefined) clearTimeout(previewTimer);
            previewTimer = undefined;
            // A reset sets cursor to zero before the next execution sends any steps or state.
            if (state || cursor !== undefined) {
              flushSteps();
              setSnapshot({
                key,
                transcript: withNotice(
                  transcriptFromPreview(trialId, state, steps, "running"),
                  "disconnected",
                  "Live stream disconnected",
                  cause.message,
                ),
                steps,
                error: null,
                isPending: false,
                partial: true,
              });
              return;
            }
            setSnapshot({ key, error: cause, isPending: false });
            return;
          }
          retry += 1;
          await retryDelay(Math.min(100 * 2 ** (retry - 1), 2_000), controller.signal);
        }
      }
    };
    void run();
    return () => {
      active = false;
      if (previewTimer !== undefined) clearTimeout(previewTimer);
      controller.abort();
    };
  }, [devUserId, key, streamable, trialId]);

  return useMemo(() => {
    if (!streamable || snapshot?.key !== key) return { error: null, isPending: streamable };
    const { transcript, fallback, streamAgent } = snapshot;
    if (!transcript || !fallback) return snapshot;
    const team = isTeamRun(streamAgent, trial) || isTeamRun(transcript.agent);
    const source = fallback === "recorded" ? "recorded transcript" : "live preview";
    return {
      ...snapshot,
      transcript: team
        ? withNotice(transcript, "team-summary", "Team summary",
          `Showing the ${source}. Select an agent to read its transcript when available.`)
        : withNotice(transcript, "no-structured-trajectory", "No structured trajectory",
          `No structured trajectory for this agent; showing the ${source}.`),
    };
  }, [streamable, snapshot, key, trial]);
}

/**
 * Append a neutral notice row.
 *
 * Deliberately `kind: "setup"` rather than `"error"`. A gap in the *stream* —
 * degraded, unsupported, a dead socket, a terminal event with no sealed
 * trajectory — is a fact about our view of the trial, and painting it with the
 * ✗ made every antigravity run on the trial page read as a failed trial
 * (ticket 137: "The trial page must also stop painting a preview-stream gap as
 * a trial *error*"). The transcript's own `status` still carries the trial's
 * real outcome; this row only explains why the timeline stops where it does.
 */
function withNotice(
  transcript: Transcript,
  id: string,
  name: string,
  detail: string,
): Transcript {
  return {
    ...transcript,
    steps: [
      ...transcript.steps,
      { id: `notice:${id}`, kind: "setup", name, detail, durationMs: 0 },
    ],
  };
}

/** Live steps are already folded by the worker (414); the tier says how. */
function transcriptFromPreview(
  trialId: string,
  state: LiveTrialState | undefined,
  steps: readonly AtifStep[],
  status: "running" | "complete" | "error",
): Transcript {
  const tier = state?.live_tier ?? null;
  return transcriptFromAtifView(
    trialId,
    {
      schema_version: "ATIF-v1.7-preview",
      agent: {
        name: state?.agent_name ?? "unknown",
        model_name: state?.model_name ?? null,
      },
      steps,
    },
    status,
    state?.estimated_cost_usd,
    tier !== null && tier !== "raw",
    { liveTier: tier, phase: livePhase(steps, status), sourceComplete: false },
  );
}

/** The phase the newest phase-bearing step names; `agent` until the tail says otherwise. */
function livePhase(steps: readonly AtifStep[], status: string): string | null {
  if (status !== "running") return null;
  for (let i = steps.length - 1; i >= 0; i -= 1) {
    const phase = steps[i]?.extra?.phase;
    if (typeof phase === "string") return phase;
  }
  return "agent";
}

/** The tail's arrival stamps outlive the terminal re-fold, whose steps carry
 * no timestamps for most CLI logs (414): each unstamped step keeps its live one. */
function withLiveTimestamps(
  trajectory: AtifTrajectory,
  live: readonly AtifStep[],
): AtifTrajectory {
  const stamped = new Map<number, string>();
  for (const step of live) if (step.timestamp) stamped.set(step.step_id, step.timestamp);
  if (stamped.size === 0) return trajectory;
  return {
    ...trajectory,
    steps: trajectory.steps.map((step) =>
      step.timestamp || !stamped.has(step.step_id)
        ? step
        : { ...step, timestamp: stamped.get(step.step_id) },
    ),
  };
}

/** 166: the terminal `failed` frame names the attempt's failure; keep it on the transcript. */
function withAttemptFailure(transcript: Transcript, event: TrialStreamEvent): Transcript {
  if (event.type !== "failed" || !event.data.attempt_failure) return transcript;
  return { ...transcript, attemptFailure: event.data.attempt_failure };
}

function retryDelay(milliseconds: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const timer = window.setTimeout(done, milliseconds);
    signal.addEventListener("abort", done, { once: true });
    function done() {
      window.clearTimeout(timer);
      signal.removeEventListener("abort", done);
      resolve();
    }
  });
}

/** Convert authoritative ATIF data without discarding retained evidence. */
export interface TranscriptContext {
  readonly lane?: string | null;
  readonly phase?: string | null;
  readonly liveTier?: "incremental" | "snapshot" | "raw" | null;
  readonly terminalError?: string | null;
  /** The page's run: a stream that has named no stored trial is matched to one only within this job. */
  readonly jobId?: string | null;
  /** The run lists more than one trial, so a stored row still being read is nobody's stream yet. */
  readonly severalTrials?: boolean;
  /** False for partial previews or paged displays whose step sum is incomplete. */
  readonly sourceComplete?: boolean;
  /** True when steps come from a structured projector, skipping the raw fallback. */
  readonly structured?: boolean;
  /** Source label for `estimatedCost`; defaults to `"harbor_context"` for trials. */
  readonly costMeasurementSource?: Transcript["costMeasurementSource"];
  /** True for live runs that omit missing cost rather than saying "cost not retained". */
  readonly hideMissingCost?: boolean;
}

export function transcriptFromAtif(
  trialId: string,
  trajectory: AtifTrajectory,
  status: "running" | "complete" | "error",
  estimatedCost?: number | null,
  context?: TranscriptContext,
): Transcript {
  return transcriptFromAtifView(
    trialId,
    trajectory,
    status,
    estimatedCost,
    context?.structured ?? false,
    context,
  );
}

/** Facts the page knows and the stream does not: the lane and the job's error. */
export function withTranscriptContext(
  transcript: Transcript | undefined,
  context: TranscriptContext | undefined,
): Transcript | undefined {
  if (!transcript || !context) return transcript;
  return {
    ...transcript,
    lane: context.lane ?? transcript.lane ?? null,
    terminalError: context.terminalError ?? transcript.terminalError ?? null,
  };
}

/** Does an agent step show a row: narration, reasoning, a call or a result? */
function agentStepShowsRow(step: AtifStep): boolean {
  return Boolean(
    step.message?.trim() ||
      step.reasoning_content?.trim() ||
      step.tool_calls?.length ||
      parseObservation(step.observation).length,
  );
}

/** Was the step cancelled? Session readers and Harbor's saved Pi runs write this one value. */
function isAborted(step: AtifStep): boolean {
  return step.extra?.stop_reason === "aborted";
}

/** Project an ATIF trajectory into the viewer's transcript: ordered rows, per-step tokens, and
 * header totals, whose thinking count is shown only when sealed or summed over a whole source. */
function transcriptFromAtifView(
  trialId: string,
  trajectory: AtifTrajectory,
  status: "running" | "complete" | "error",
  estimatedCost: number | null | undefined,
  liveProjectionStructured: boolean,
  context?: TranscriptContext,
): Transcript {
  /** A result's text as shown, prefixed with its call id when one is known. */
  const visibleText = (value: string, sourceCallId?: string) =>
    sourceCallId ? `[${sourceCallId}] ${value}` : value;
  const model = trajectory.agent.model_name ?? "unknown";
  const modelProvider = model.includes("/") ? model.split("/", 1)[0] : null;
  const atifCost = trajectory.final_metrics?.total_cost_usd ?? null;
  const retained = retainedMetricsSchema.safeParse(trajectory.extra?._ge_retained_metrics);
  // Sorted by `step_id`, never trusted in arrival order: a late batch cannot
  // land above an earlier one (414).
  const ordered = [...trajectory.steps].sort((a, b) => a.step_id - b.step_id);
  let first = Number.POSITIVE_INFINITY;
  let last = Number.NEGATIVE_INFINITY;
  let lastAgent: number | undefined;
  let lastMessage: string | undefined;
  const at: number[] = [];
  for (const step of ordered) {
    // A usage-only step shows no row, so it is never the step the answer ends on.
    if (step.source === "agent" && agentStepShowsRow(step)) lastAgent = step.step_id;
    // The final answer is the last agent message, tool calls or not — the
    // toolless-last-step rule below misses it whenever a run ends on a tool.
    if (step.source === "agent" && step.message?.trim()) lastMessage = step.message;
    // Nothing said up to a cancelled step is the run's final answer (STA-1462).
    if (isAborted(step)) lastAgent = lastMessage = undefined;
    const timestamp = step.timestamp ? Date.parse(step.timestamp) : Number.NaN;
    at.push(timestamp);
    if (Number.isFinite(timestamp)) {
      first = Math.min(first, timestamp);
      last = Math.max(last, timestamp);
    }
  }
  const hasTimestamp = Number.isFinite(first);
  if (!hasTimestamp) first = last = 0;
  /**
   * Is this a raw floor stream or a structured projection?
   *
   * Answered from the trajectory's own shape rather than from the agent's
   * name (ticket 137): a raw stream is one that never produced a tool call
   * or an observation, and whose worker did not say it parsed the log.
   */
  const raw =
    !liveProjectionStructured &&
    !ordered.some(
      (step) =>
        step.tool_calls?.length ||
        step.reasoning_content?.trim() ||
        parseObservation(step.observation).length,
    );
  const converted: TranscriptStep[] = [];
  ordered.forEach((step, index) => {
    const started = at[index] ?? Number.NaN;
    const next = ordered[index + 1]?.extra?.trajectory_name === step.extra?.trajectory_name ? at[index + 1] ?? Number.NaN : Number.NaN;
    const durationMs =
      Number.isFinite(started) && Number.isFinite(next) ? Math.max(next - started, 0) : 0;
    const id = String(step.step_id);
    const base = {
      stepId: step.step_id,
      ...(step.timestamp ? { timestamp: step.timestamp } : {}),
    };
    if (step.source === "system" && step.extra?.channel === "stdout") {
      // The verifier's own output streams inline (the tail marks it so);
      // only its phase announcement is context.
      const text = step.message ? step.message : "";
      const preview = visibleText(text);
      converted.push({
        id,
        kind: "output",
        name: "verifier",
        detail: preview,
        durationMs,
        ...base,
        ...(preview ? { payload: preview } : {}),
      });
      return;
    }
    if (step.source === "system" || step.source === "user") {
      converted.push({
        id,
        kind: "setup",
        name: step.source === "system" ? "System context" : "User request",
        detail: "Context collapsed",
        durationMs,
        ...base,
        ...(step.message
          ? { payload: visibleText(step.message) }
          : {}),
        ...(isAborted(step) ? { cancelled: true } : {}),
      });
      return;
    }
    if (raw) {
      // The whole chunk, both times: `detail` is the inline text, `payload`
      // is what a step-row renderer expands. The viewer masks it when the row mounts.
      const text = step.message ? step.message : "";
      const preview = visibleText(text);
      converted.push({
        id,
        kind: "output",
        name: trajectory.agent.name,
        detail: preview,
        durationMs,
        ...base,
        ...(preview ? { payload: preview } : {}),
        ...(isAborted(step) ? { cancelled: true } : {}),
      });
      return;
    }
    const stepThinking = extractStepThinkingTokens(step.metrics);
    const tokens =
      step.metrics &&
      (step.metrics.prompt_tokens != null ||
        step.metrics.completion_tokens != null ||
        stepThinking !== null)
        ? {
            ...(step.metrics.prompt_tokens != null
              ? { input: step.metrics.prompt_tokens }
              : {}),
            ...(step.metrics.completion_tokens != null
              ? { output: step.metrics.completion_tokens }
              : {}),
            ...(stepThinking !== null ? { thinking: stepThinking } : {}),
          }
        : undefined;
    // One response, one token count, duration and cancel mark: on its narration, else
    // on its first row; its other rows show none of them.
    const aborted = isAborted(step);
    let claimed = false;
    const claim = () => {
      const first = !claimed;
      claimed = true;
      return {
        durationMs: first ? durationMs : 0,
        ...(first && tokens ? { tokens } : {}),
        ...(first && aborted ? { cancelled: true } : {}),
      };
    };
    // Trimmed only to test for presence: the agent's whitespace is its own.
    const messageText = step.message ?? "";
    const message = messageText.trim() ? messageText : undefined;
    const reasoningText = step.reasoning_content ?? "";
    const reasoning = reasoningText.trim() ? reasoningText : undefined;
    if (reasoning) {
      converted.push({
        id: `${id}:reasoning`,
        kind: "reasoning",
        name: "thinking",
        detail: visibleText(reasoning),
        ...base,
        ...(message ? { durationMs: 0 } : claim()),
      });
    }
    const final = status === "complete" && step.step_id === lastAgent;
    // A cancelled step with nothing in it still gets a row, or its cancel would not show.
    if (message || (aborted && !agentStepShowsRow(step))) {
      converted.push({
        id: `${id}:message`,
        kind: final ? "final" : "think",
        name: final ? "Final answer" : "Agent",
        detail: visibleText(message ?? ""),
        ...base,
        ...claim(),
      });
    }
    const observations = parseObservation(step.observation);
    const used = new Set<number>();
    const calls = step.tool_calls ?? [];
    // Results indexed once per step: matching stays linear in a call-heavy step.
    const keyed = new Map<string, number[]>();
    const unkeyed: number[] = [];
    observations.forEach((result, i) => {
      if (result.source_call_id) {
        const queue = keyed.get(result.source_call_id) ?? [];
        queue.push(i);
        keyed.set(result.source_call_id, queue);
      } else unkeyed.push(i);
    });
    // A cursor per id, so calls sharing one id never reindex its queue.
    const taken = new Map<string, number>();
    calls.forEach((call, callIndex) => {
      const queue = keyed.get(call.tool_call_id);
      const next = taken.get(call.tool_call_id) ?? 0;
      let pick = queue !== undefined && next < queue.length ? queue[next]! : -1;
      if (pick >= 0) taken.set(call.tool_call_id, next + 1);
      // A lone call may claim an unkeyed result; one keyed to another call is
      // evidence of its own and stays a separate row.
      if (pick < 0 && calls.length === 1) pick = unkeyed.shift() ?? -1;
      if (pick >= 0) used.add(pick);
      const result = pick >= 0 ? observations[pick] : undefined;
      const missing = result?.extra?.[MISSING_RESULT_KEY] === true;
      const argumentsRedacted = redactArtifact(call.arguments ?? {});
      const input = visibleText(prettyArguments(argumentsRedacted));
      const resultText =
        result !== undefined && !missing
          ? visibleText(
              result.content,
              result.source_call_id || undefined,
            )
          : undefined;
      converted.push({
        id: `${id}:call:${callIndex}`,
        kind: "tool",
        name: visibleText(call.function_name),
        detail: summarizeArguments(argumentsRedacted),
        input,
        ...(resultText !== undefined ? { result: resultText } : {}),
        ...(missing
          ? {}
          : { failed: result !== undefined && resultFailed(result.content, result.extra) }),
        ...base,
        ...claim(),
      });
    });
    observations.forEach((result, i) => {
      if (used.has(i)) return;
      const missing = result.extra?.[MISSING_RESULT_KEY] === true;
      const text = visibleText(
        result.content,
        result.source_call_id || undefined,
      );
      converted.push({
        id: `${id}:result:${i}`,
        kind: "tool",
        name: "Tool result",
        detail: result.source_call_id || "",
        ...(missing
          ? {}
          : { result: text, failed: resultFailed(result.content, result.extra) }),
        ...base,
        ...claim(), // an observation-only step's first row carries its metrics
      });
    });
  });
  return {
    trialId,
    agent: trajectory.agent.name,
    model,
    modelProvider,
    // The live tail streams from the running job, before ingest records the
    // launch snapshot (430); neither is known yet, so both say so honestly.
    credentialSource: "unknown",
    judge: null,
    status,
    startedAt:
      hasTimestamp
        ? new Date(first).toISOString()
        : "1970-01-01T00:00:00.000Z",
    durationMs: Math.max(last - first, 0),
    costUsd: atifCost ?? estimatedCost ?? null,
    retainedMetrics: retained.success ? retained.data : null,
    costMeasurementSource:
      atifCost !== null
        ? "atif_final_metrics"
        : estimatedCost != null
          ? (context?.costMeasurementSource ?? "harbor_context")
          : null,
    tokens: {
      input: trajectory.final_metrics?.total_prompt_tokens ?? null,
      cache: trajectory.final_metrics?.total_cached_tokens ?? null,
      output: trajectory.final_metrics?.total_completion_tokens ?? null,
      thinking: (() => {
        const extracted = extractFinalThinkingTokens(trajectory, ordered);
        if (extracted.sealed) return extracted.total;
        // A sum is a total only when every expected trajectory was read (`complete_metrics`).
        if (retained.success && (retained.data.missing_trajectory_inventory || retained.data.observed_trajectories !== retained.data.total_trajectories)) return null;
        return context?.sourceComplete !== false ? extracted.total : null;
      })(),
    },
    steps: converted,
    ...(context?.lane !== undefined ? { lane: context.lane } : {}),
    ...(context?.phase !== undefined ? { phase: context.phase } : {}),
    ...(context?.liveTier !== undefined ? { liveTier: raw ? "raw" : context.liveTier } : {}),
    ...(context?.terminalError !== undefined ? { terminalError: context.terminalError } : {}),
    ...(context?.hideMissingCost !== undefined ? { hideMissingCost: context.hideMissingCost } : {}),
    // Only for a finished, structured run: a running trial's last message is
    // its latest word, not its final one, and the raw floor has no answer to
    // promote — the inline output already is the whole output.
    ...(status === "complete" && !raw && lastMessage
      ? {
          finalAnswer: visibleText(
            lastMessage,
          ),
        }
      : {}),
  };
}

/** Only the projectors' own marks, which lead a result (universal `[error]`,
 * goose `[tool error]`) or close it (claude-code's trailing note); a word in
 * ordinary output is not a verdict. */
const FAILURE_MARKS = ["[error]", "[tool error]"];
/** True when `extra.tool_result_is_error === true` or content carries a failure mark. */
function resultFailed(
  content: string,
  extra?: Readonly<Record<string, unknown>> | null,
): boolean {
  if (extra?.[RESULT_ERROR_KEY] === true) return true;
  if (FAILURE_MARKS.some((mark) => content.startsWith(mark))) return true;
  // The last line is read in place: a result is inspected at its two ends,
  // never split into a line array (a 64 MiB body is legal on the admin stream).
  let end = content.length;
  while (end > 0 && WHITESPACE.test(content[end - 1] ?? "")) end -= 1;
  const lastLineStart = content.lastIndexOf("\n", end - 1) + 1;
  return FAILURE_MARKS.some((mark) => content.startsWith(mark, lastLineStart));
}
const WHITESPACE = /\s/;

const COMMAND_KEYS = ["command", "cmd", "script", "code"] as const;
const LEAD_KEYS = [
  ...COMMAND_KEYS,
  "query",
  "pattern",
  "path",
  "file_path",
  "filepath",
  "TargetFile",
  "AbsolutePath",
] as const;

/** The call's input as a person reads it: a command as itself, the rest as JSON. */
export function prettyArguments(args: unknown): string {
  const value = parsedArguments(args);
  if (value && typeof value === "object" && !Array.isArray(value)) {
    const record = value as Record<string, unknown>;
    const keys = Object.keys(record);
    const command = keys.find(
      (k) => (COMMAND_KEYS as readonly string[]).includes(k) && typeof record[k] === "string",
    );
    if (command !== undefined) {
      const rest = Object.fromEntries(keys.filter((k) => k !== command).map((k) => [k, record[k]]));
      return (
        String(record[command]) +
        (Object.keys(rest).length ? `\n${JSON.stringify(rest)}` : "")
      );
    }
    return JSON.stringify(record, null, 2);
  }
  return typeof value === "string" ? value : JSON.stringify(value ?? {});
}

/** One line of what the call was given: the command, or key=value pairs. */
export function summarizeArguments(args: unknown): string {
  let value = parsedArguments(args);
  if (value && typeof value === "object" && !Array.isArray(value)) {
    let record = value as Record<string, unknown>;
    // The MCP wrapper (antigravity): the real arguments sit one level down.
    if (record.Arguments && typeof record.Arguments === "object" && !Array.isArray(record.Arguments)) {
      record = record.Arguments as Record<string, unknown>;
    }
    const keys = [...Object.keys(record)].sort(
      (a, b) => leadRank(a) - leadRank(b),
    );
    const lead = keys.find((k) => (COMMAND_KEYS as readonly string[]).includes(k));
    const parts: string[] = [];
    if (lead !== undefined) parts.push(firstLine(record[lead]));
    for (const key of keys) {
      if (key === lead || parts.length >= 4) continue;
      const item = record[key];
      if (item === null || item === undefined || item === "") continue;
      parts.push(`${key}=${clip(firstLine(item), 60)}`);
    }
    return clip(parts.join("  "), 160);
  }
  value = value ?? "";
  return clip(firstLine(value), 160);
}

/** Command-like keys lead the summary, then paths and queries, then the rest. */
function leadRank(key: string): number {
  const index = (LEAD_KEYS as readonly string[]).indexOf(key);
  return index < 0 ? LEAD_KEYS.length : index;
}

function parsedArguments(args: unknown): unknown {
  if (typeof args !== "string") return args;
  try {
    return JSON.parse(args) as unknown;
  } catch {
    return args;
  }
}

/** The first non-blank line of *value*, found by walking lines, never splitting it whole. */
function firstLine(value: unknown): string {
  const text = (typeof value === "string" ? value : JSON.stringify(value)) ?? "";
  for (let start = 0; start <= text.length; ) {
    const end = text.indexOf("\n", start);
    const line = text.slice(start, end < 0 ? text.length : end);
    if (line.trim()) return line;
    if (end < 0) break;
    start = end + 1;
  }
  return "";
}

function clip(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max)}…` : text;
}

/* ── the credential vault (SPEC §5.3c, §8.4j) ─────────────────────────── */

/** Restart stalled listing waits for the sign-in this refresh queued, so those
 *  cards hear the listing. An empty queue restarts nothing. */
function restartQueuedListingWaits(
  queryClient: QueryClient,
  devUserId: string,
  credentialId: string,
  queued: readonly CliListing[],
): void {
  if (queued.length === 0) return;
  const harnesses = new Set(queued.map((item) => item.harness));
  const now = Date.now();
  for (const [key, row] of queryClient.getQueriesData<AgentRosterEntry>({
    queryKey: ["agents", devUserId, "models"],
  })) {
    if (!row?.listingWait?.stalled || !rowIsListing(row)) continue;
    if (!Array.isArray(key) || typeof key[3] !== "string" || !harnesses.has(key[3])) continue;
    const suffix = typeof key[5] === "string" ? key[5] : "";
    const named = suffix.length > 0 && suffix.split(",").includes(credentialId);
    if (!named && row.satisfyingCredentialId !== credentialId) continue;
    queryClient.setQueryData(key, {
      ...row,
      listingWait: { since: now, stalled: false },
    });
  }
}

export interface Vault {
  /** Credentials or a requested options or usage feed is still loading. */
  isLoading: boolean;
  error: Error | null;
  /** The self-hosted server list, reported apart from the credentials so a
   *  relay outage cannot read as "your credentials failed to load". */
  endpointsLoading: boolean;
  endpointsError: Error | null;
  /** The last stored Check usage answers failed to load; the credentials still show. */
  credentialUsageError: Error | null;
  resources: ResourceEnvelope;
  actions: ActionEnvelope;
}

/** Gate one Vault feed across Zero withdrawal, offline remount fallback, and persistent HTTP refusal. */
function useVaultFeed<T>(
  queryKey: readonly unknown[],
  replica: readonly T[] | { readonly zeroReadRevokedAt: number } | string | undefined,
  queryFn: (signal: AbortSignal) => Promise<readonly T[]>,
  enabled = true,
) {
  const queryClient = useQueryClient();
  const revokedAt = enabled && isZeroRevoked(replica) ? replica.zeroReadRevokedAt : undefined;
  const refused = enabled && isKeyAccessRefused(queryClient, queryKey);
  const restEnabled = enabled && (refused || replica === undefined || revokedAt !== undefined);
  const fallbackAt = useZeroFallbackBoundary(queryKey, enabled && !refused && Array.isArray(replica), enabled && replica === undefined);
  const boundary = revokedAt !== undefined && fallbackAt !== undefined ? Math.max(revokedAt, fallbackAt) : revokedAt ?? fallbackAt;
  const resetting = useZeroRevocationReset(queryKey, enabled ? boundary : undefined);
  const query = useQuery({
    queryKey,
    queryFn: ({ signal }) => queryFn(signal),
    enabled: restEnabled && !resetting,
    ...(refused || boundary !== undefined ? { staleTime: 0 } : {}),
  });
  const gate = useZeroRevocationGate({ queryKey, revokedAt: enabled ? boundary : undefined, resetting, enabled: restEnabled, rest: query });
  const accessRefused = gate.refusalError !== undefined;
  let data: readonly T[] | undefined;
  if (enabled && !accessRefused) {
    if (Array.isArray(replica)) data = replica;
    else if (!gate.maskCachedData) data = query.data;
  }
  let error: Error | null = null;
  if (enabled && accessRefused) {
    error = query.error ?? (gate.refusalError instanceof Error ? gate.refusalError : null);
  } else if (restEnabled && !resetting) {
    error = query.error;
  }
  const isLoading = enabled && (
    (!accessRefused && replica === ZERO_PENDING)
    || gate.awaitingFreshRest
    || (restEnabled && query.isPending && query.fetchStatus !== "idle")
  );
  return { data, error, isLoading, restEnabled };
}

/** The viewer's removed sign-in `credentialId`, read only once their `live` list no longer holds it.
 *  The API returns the viewer's own rows alone, so another person's sign-in stays unnamed. */
export function useRemovedCredential(
  devUserId: string,
  credentialId: string | undefined,
  live: readonly Credential[] | undefined,
): Credential | undefined {
  const gone = credentialId !== undefined && live !== undefined && !live.some((row) => row.id === credentialId);
  const rows = useQuery({
    // Under the credentials key, so a credential edit reads it again.
    queryKey: [...queryKeys.credentials(devUserId), "removed", credentialId],
    queryFn: ({ signal }) => api.fetchCredentials(signal, true),
    enabled: gone,
  });
  return gone ? rows.data?.find((row) => row.id === credentialId && row.revokedAt) : undefined;
}

/**
 * Everything the settings surface needs, in module-contract shape.
 *
 * Its own hook rather than a branch inside `useWorkspace`: the vault has no
 * task and no trial, and threading a `taskId` of `""` through the workspace to
 * reach it would make every existing query fire for a page that wants none of
 * them.
 *
 * Actions deliberately do **not** swallow errors. They also bypass TanStack's
 * mutation cache because it retains variables, and credential drafts contain a
 * write-only secret.
 */
export function useVault(
  devUserId: string,
  {
    credentialOptions: loadCredentialOptions = false,
    credentialUsage: loadCredentialUsage = false,
    agentRoster: loadAgentRoster = false,
  } = {},
): Vault {
  const queryClient = useQueryClient();
  const replica = useVaultReplica(devUserId, loadCredentialOptions, loadCredentialUsage);
  const credentialKey = useMemo(() => queryKeys.credentials(devUserId), [devUserId]);
  const optionsKey = useMemo(() => queryKeys.credentialOptions(devUserId), [devUserId]);
  /** The last Check usage answers the server stored. Review: the key sits under the
   *  credentials prefix, so every credential edit and every click re-reads it. */
  const usageKey = useMemo(() => queryKeys.credentialUsage(devUserId), [devUserId]);

  const credentials = useVaultFeed(credentialKey, replica.metadata, api.fetchCredentials);
  const credentialOptions = useVaultFeed(optionsKey, replica.options, api.fetchCredentialOptions, loadCredentialOptions);
  const credentialUsage = useVaultFeed(usageKey, replica.usage, api.fetchStoredCredentialUsage, loadCredentialUsage);
  useLiveSubjects([(credentials.restEnabled || credentialUsage.restEnabled) && liveSubject.credentials(devUserId)], credentialKey);

  // The self-hosted module's opt-in roster never gates the Vault.
  const roster = useAgentRoster(devUserId, false, loadAgentRoster);

  const {
    queryKey: endpointKey,
    data: endpointData,
    isLoading: endpointsLoading,
    error: endpointsError,
    listRevoked,
  } = useVaultEndpoints(devUserId, replica.endpoints);

  const invalidatePrivateMetadata = useCallback(
    () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: credentialKey }),
        queryClient.invalidateQueries({ queryKey: endpointKey }),
        queryClient.invalidateQueries({ queryKey: queryKeys.agents(devUserId) }),
        queryClient.invalidateQueries({
          queryKey: queryKeys.judgeCatalog(devUserId),
        }),
      ]),
    [credentialKey, devUserId, endpointKey, queryClient],
  );

  // Deliberately no useMutation: TanStack retains mutation variables, which
  // would put a write-only credential secret into its inspectable cache.
  const actions: ActionEnvelope = useMemo(
    () => ({
      "credentials.add": async (draft: CredentialDraft) => {
        await api.addCredential(draft);
        await invalidatePrivateMetadata();
      },
      "credentials.revoke": async (credentialId: string) => {
        await api.revokeCredential(credentialId);
        await invalidatePrivateMetadata();
      },
      "credentials.setDefault": async (credentialId: string) => {
        await api.setDefaultCredential(credentialId);
        await invalidatePrivateMetadata();
      },
      // A patch may carry a secret, so no useMutation here either.
      "credentials.update": async (credentialId: string, patch: CredentialPatch) => {
        await api.updateCredential(credentialId, patch);
        await invalidatePrivateMetadata();
      },
      "credentials.tailnets": (change) => api.savedTailnets(change),
      // Re-read the list and the stored answers: the server drops an answer whose secret
      // changed mid-check, and a rotated sign-in's health follows its new token.
      "credentials.checkUsage": async () => {
        const reported = await api.checkCredentialUsage();
        await queryClient.invalidateQueries({ queryKey: credentialKey });
        return reported;
      },
      // The agents invalidation refetches picked cards; a stalled card restarts its wait when queued.
      // An empty queue also re-reads credentials in case the key was revoked.
      "credentials.refreshModels": async (credentialId: string) => {
        const queued = await api.refreshCredentialModels(credentialId);
        if (queued && queued.length > 0) {
          restartQueuedListingWaits(queryClient, devUserId, credentialId, queued);
        }
        if (queued?.length === 0) {
          // An empty queue may mean the credential was revoked elsewhere, so re-read credentials.
          await queryClient.invalidateQueries({ queryKey: credentialKey });
        }
        await queryClient.invalidateQueries({ queryKey: queryKeys.agents(devUserId) });
        return queued;
      },
      // The server names each provider it stored or cleared in `cleared`; pickers
      // refetch on `platform_models`, not this click.
      "credentials.refreshCatalog": async () => api.refreshCredentialCatalog(),
      // The upstream key in a draft is write-only, so no useMutation here
      // either — see the credential note above.
      "endpoints.listRevoked": listRevoked,
      "endpoints.create": async (draft: EndpointDraft) => {
        const created = await api.createEndpoint(draft);
        await invalidatePrivateMetadata();
        return created;
      },
      "endpoints.revoke": async (endpointId: string) => {
        // A 409 revoke commits partial endpoint state: re-read either way.
        try {
          return await api.revokeEndpoint(endpointId);
        } finally {
          await invalidatePrivateMetadata();
        }
      },
      // The token in a patch is write-only, so no useMutation here either.
      "endpoints.update": async (endpointId: string, patch: EndpointPatch) => {
        await api.updateEndpoint(endpointId, patch);
        await invalidatePrivateMetadata();
      },
      "endpoints.refresh": async (endpointId: string) => {
        // A 409 refresh commits partial endpoint state: re-read either way.
        try {
          await api.refreshEndpoint(endpointId);
        } finally {
          await invalidatePrivateMetadata();
        }
      },
      "endpoints.certifyJudge": async (endpointId: string, gatewayAlias: string) => {
        await api.certifyEndpointJudge(endpointId, gatewayAlias);
        await invalidatePrivateMetadata();
      },
      "endpoints.declareQuantization": async (
        endpointId: string,
        gatewayAlias: string,
        declaredQuantization: string | null,
      ) => {
        await api.declareEndpointModelQuantization(
          endpointId,
          gatewayAlias,
          declaredQuantization,
        );
        await invalidatePrivateMetadata();
      },
      "endpoints.setSampling": async (
        endpointId: string,
        gatewayAlias: string,
        sampling: Readonly<Record<string, number | string | null>>,
      ) => {
        // A save the gateway did not confirm hides the model: re-read either way.
        try {
          await api.setEndpointModelSampling(endpointId, gatewayAlias, sampling);
        } finally {
          await invalidatePrivateMetadata();
        }
      },
      "endpoints.load": async (
        endpointId: string,
        gatewayAlias: string,
        request: StudioLoadRequest,
      ): Promise<StudioLoadStatus> => {
        const loadStatus = await api.loadStudioModel(
          endpointId,
          gatewayAlias,
          request,
        );
        await invalidatePrivateMetadata();
        return loadStatus;
      },
      "endpoints.unload": async (endpointId: string, gatewayAlias: string) => {
        await api.unloadStudioModel(endpointId, gatewayAlias);
        await invalidatePrivateMetadata();
      },
      // The 202 from "load" invalidates before the job finishes, so the
      // list still reads unloaded; refresh once a progress read reaches a terminal
      // state instead (PR 409 finding 2).
      "endpoints.loadProgress": async (
        endpointId: string,
        gatewayAlias: string,
      ): Promise<StudioLoadStatus> => {
        const progress = await api.studioLoadProgress(endpointId, gatewayAlias);
        if (progress.state !== "loading") {
          await invalidatePrivateMetadata();
        }
        return progress;
      },
    }),
    [credentialKey, devUserId, listRevoked, invalidatePrivateMetadata, queryClient],
  );

  const resources: ResourceEnvelope = useMemo(
    () => ({
      credentials: credentials.data,
      credentialOptions: credentialOptions.data ?? [],
      credentialUsage: credentialUsage.data ?? [],
      endpoints: endpointData,
      ...(loadAgentRoster ? { agentRoster: roster.data?.verdicts ?? NO_VERDICTS } : {}),
    }),
    [
      credentials.data,
      credentialOptions.data,
      credentialUsage.data,
      endpointData,
      loadAgentRoster,
      roster.data,
    ],
  );

  return {
    isLoading: credentials.isLoading || credentialOptions.isLoading || credentialUsage.isLoading,
    error: credentials.error,
    endpointsLoading,
    endpointsError,
    credentialUsageError: credentialUsage.error,
    resources,
    actions,
  };
}
