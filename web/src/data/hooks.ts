"use client";

/**
 * The host's data layer: TanStack Query over `client.ts`, assembled into the
 * envelopes `ModuleHost` expects.
 *
 * This is the only place that knows both "how to fetch" and "what the module
 * contract is named". Modules see neither.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import type { TrialSummary as TaskTrialSummary,
  CredentialDraft,
  EndpointDraft,
  EndpointPatch,
  StudioLoadRequest,
  StudioLoadStatus,
  Transcript,
  TranscriptStep,
} from "@/contracts";
import type { AtifStep, AtifTrajectory } from "@/contracts/atif";
import { parseObservation, redactArtifact, redactSecrets } from "@/lib/atif";
import type { ActionEnvelope, ResourceEnvelope } from "@/modules/types";

import * as api from "./client";
import type { RunLaunchRequest } from "./run-setup";
import * as authoringApi from "./authoring-client";
import * as fixtures from "./fixtures";
import * as datasetApi from "./dataset-client";
import * as forkComparisonApi from "./fork-comparison-client";
import {
  fetchRecordedTrajectory,
  isLiveTrialReference,
  streamTrial,
  TrialStreamError,
  type LiveTrialState,
  type TrialStreamEvent,
} from "./trial-stream";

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
    ] as const,
  task: (taskId: string | undefined) => ["task", taskId ?? ""] as const,
  previewWorkspace: (taskId: string | undefined, devUserId: string | undefined) =>
    ["task-preview-workspace", taskId ?? "", devUserId ?? ""] as const,
  authoringWorkspace: (taskId: string | undefined, devUserId: string | undefined) =>
    ["task", taskId ?? "", devUserId ?? "", "authoring"] as const,
  draftAuthoring: (draftId: string, devUserId: string) =>
    ["draft", draftId, devUserId, "authoring"] as const,
  draftList: (devUserId: string) => ["drafts", devUserId] as const,
  appSelectionCatalog: (devUserId: string) =>
    ["app-selection-catalog", devUserId] as const,
  criteria: (taskId: string | undefined) => ["task", taskId ?? "", "criteria"] as const,
  trials: (taskId: string | undefined) => ["task", taskId ?? "", "trials"] as const,
  transcript: (trialId: string, devUserId = "") =>
    ["trial", trialId, devUserId, "transcript"] as const,
  grade: (trialId: string, devUserId = "") =>
    ["trial", trialId, devUserId, "grade"] as const,
  trialTask: (trialId: string, devUserId: string) =>
    ["trial", trialId, devUserId, "task"] as const,
  credentials: (devUserId: string) => ["credentials", devUserId] as const,
  credentialOptions: (devUserId: string) =>
    ["credential-options", devUserId] as const,
  endpoints: (devUserId: string) => ["endpoints", devUserId] as const,
  judgeCatalog: (devUserId: string) => ["judge-catalog", devUserId] as const,
  agents: (devUserId: string) => ["agents", devUserId] as const,
  job: (jobId: string, devUserId = "") => ["job", jobId, devUserId] as const,
  launchTask: (taskId: string, devUserId: string) =>
    ["launch-task", taskId, devUserId] as const,
  activeRun: (taskId: string, devUserId: string) =>
    ["active-run", taskId, devUserId] as const,
  forkComparisonDraft: (draftId: string, devUserId: string) =>
    ["draft", draftId, devUserId, "comparison-draft"] as const,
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
  corpusTasks: (devUserId: string, query: datasetApi.CorpusQuery) =>
    [
      "corpus-tasks",
      devUserId,
      query.q ?? "",
      query.domain ?? "",
      query.category ?? "",
      query.datasetId ?? "",
      query.offset ?? 0,
      query.limit ?? 0,
    ] as const,
  taskInspection: (taskId: string, devUserId: string) =>
    ["task", taskId, devUserId, "inspection"] as const,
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
  ) => ["benchmark-taxonomy-facets", datasetId, field, devUserId] as const,
  benchmarkTaskNames: (datasetId: string, devUserId: string) =>
    ["benchmark-task-names", datasetId, devUserId] as const,
  taskRuns: (taskId: string, devUserId: string) =>
    ["task", taskId, devUserId, "runs"] as const,
};

const TERMINAL_JOB_STATUSES: ReadonlySet<api.PlatformJobStatus> = new Set([
  "succeeded",
  "failed",
  "cancelled",
]);
const ACTIVE_GATE_POLL_INTERVAL_MS = 2_000;
const STARTED_GATE_POLLING_GRACE_MS = 8_000;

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

/** Launch one run, then poll its durable job row until Harbor is terminal. */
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
    refetchInterval: 1_000,
    structuralSharing: (current, incoming) =>
      reconcileActiveRun(
        current as ActiveRunState | undefined,
        incoming as ActiveRunState,
      ),
  });
  const activeJob =
    exactJobId === undefined ? activeRun.data?.active : undefined;
  const launchedJobId = exactJobId ?? activeRun.data?.trackedJobId;
  const job = useQuery({
    queryKey: queryKeys.job(launchedJobId ?? "", devUserId),
    queryFn: () => api.fetchJob(launchedJobId as string),
    enabled: Boolean(launchedJobId),
    refetchInterval: (query) => {
      const current = query.state.data;
      return current && TERMINAL_JOB_STATUSES.has(current.status) ? false : 1_000;
    },
  });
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
      void job.refetch();
      return cancelled;
    },
  });

  const launchAsync = launch.mutateAsync;
  const start = useCallback(
    async ({
      selection,
      model,
      agentOptions,
      credentialId,
      judgeCredentialId,
      env,
      sandbox,
      gateway,
    }: RunLaunchRequest) => {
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
          ...(agentOptions ? { agentOptions } : {}),
          ...(credentialId ? { credentialId } : {}),
          ...(judgeCredentialId ? { judgeCredentialId } : {}),
          ...(env ? { env } : {}),
          ...(sandbox ? { sandbox } : {}),
          ...(gateway ? { gateway } : {}),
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
  return useQuery({
    queryKey: queryKeys.trialTask(trialId, devUserId),
    queryFn: () => api.fetchTrialTaskId(trialId, devUserId),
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
  const queryKey = useMemo(
    () =>
      queryKeys.taskList(devUserId, offset, limit, {
        contributorId,
        provenance,
      }),
    [contributorId, devUserId, limit, offset, provenance],
  );
  return useQuery({
    queryKey,
    queryFn: ({ signal }) =>
      api.fetchTaskList(offset, limit, signal, {
        contributorId,
        provenance,
      }),
    staleTime: 30_000,
    gcTime: 5 * 60_000,
  });
}

/* ── corpus browsing ──────────────────────────────────────────────────── */

export function useDatasetFacets(devUserId: string, filters: datasetApi.DatasetFilters = {}) {
  return useQuery({
    queryKey: [...queryKeys.datasets(devUserId), "facets", filters],
    queryFn: ({ signal }) => datasetApi.fetchDatasetFacets(filters, signal),
  });
}

export function useDatasets(devUserId: string, filters: datasetApi.DatasetFilters = {}) {
  return useQuery({
    queryKey: [...queryKeys.datasets(devUserId), filters],
    queryFn: ({ signal }) => datasetApi.fetchDatasets(signal, filters),
  });
}

export function useDataset(datasetId: string, devUserId: string) {
  return useQuery({
    queryKey: queryKeys.dataset(datasetId, devUserId),
    // `null` rather than `undefined`: TanStack Query treats an `undefined`
    // resolution as a bug and throws, and "the route is not deployed" is a
    // legitimate answer this surface has to render.
    queryFn: async ({ signal }) =>
      (await datasetApi.fetchDataset(datasetId, signal)) ?? null,
  });
}

export function useCorpusTasks(
  devUserId: string,
  query: datasetApi.CorpusQuery,
  enabled = true,
) {
  return useQuery({
    queryKey: queryKeys.corpusTasks(devUserId, query),
    queryFn: ({ signal }) =>
      datasetApi.fetchCorpusTaskPage(query, signal),
    enabled,
    // Keeps `1–50 of 480` steady while the next page loads instead of
    // collapsing the header to a dash on every click.
    placeholderData: (previous) => previous,
  });
}

export function useTaskInspection(taskId: string, devUserId: string) {
  return useQuery({
    queryKey: queryKeys.taskInspection(taskId, devUserId),
    queryFn: ({ signal }) =>
      datasetApi.fetchTaskInspection(taskId, signal),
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

export function useBenchmarkTaxonomyFacets(
  datasetId: string,
  field: datasetApi.TaxonomyField,
  devUserId: string,
) {
  return useQuery({
    queryKey: queryKeys.benchmarkTaxonomyFacets(datasetId, field, devUserId),
    queryFn: ({ signal }) =>
      datasetApi.fetchBenchmarkTaxonomyFacets(
        datasetId,
        field,
        signal,
      ),
    // Same rationale as the corpus taxonomy facets: this reads the benchmark's
    // own membership, so it is worth holding onto between visits.
    staleTime: 5 * 60_000,
  });
}

/** One benchmark's membership and grade counts; refresh only when its caller opts in. */
export function useBenchmarkTaskNames(
  datasetId: string,
  devUserId: string,
  enabled: boolean,
  options: { refetchInterval?: number | false } = {},
) {
  return useQuery({
    queryKey: queryKeys.benchmarkTaskNames(datasetId, devUserId),
    queryFn: ({ signal }) =>
      datasetApi.fetchBenchmarkTaskNames(datasetId, signal),
    enabled,
    staleTime: 5 * 60_000,
    refetchInterval: options.refetchInterval ?? false,
  });
}

export function useTaskRuns(
  taskId: string,
  taskDigest: string | null,
  devUserId: string,
  enabled: boolean,
) {
  return useQuery({
    queryKey: queryKeys.taskRuns(taskId, devUserId),
    queryFn: ({ signal }) =>
      datasetApi.fetchTaskRuns(taskId, taskDigest, signal),
    enabled,
  });
}

export function useAgentRoster(devUserId: string) {
  return useQuery({
    queryKey: queryKeys.agents(devUserId),
    queryFn: ({ signal }) => api.fetchAgentRoster(signal),
    // The roster is the launcher's heaviest fetch; a minute of reuse matches
    // the judge catalog below instead of refetching on every mount and focus.
    staleTime: 60_000,
    select: (page) => page.items,
  });
}

/** Judge model catalogs — codex enumerated live from the account, agy/claude
    served from the reviewed registry. The server caches the live query. */
export function useJudgeCatalog(devUserId: string) {
  return useQuery({
    queryKey: queryKeys.judgeCatalog(devUserId),
    queryFn: ({ signal }) => api.fetchJudgeCatalog(signal),
    staleTime: 60_000,
  });
}

export interface NavigationIntents {
  openTrial: (trialId: string) => void;
  openCriterion: (criterionId: string) => void;
}

export interface Workspace {
  isLoading: boolean;
  error: Error | null;
  resources: ResourceEnvelope;
  actions: ActionEnvelope;
}

export function useForkComparison(
  draftId: string,
  devUserId: string,
): Workspace {
  const queryClient = useQueryClient();
  const startedGatePollingGrace = useRef<{
    readonly draftId: string;
    readonly devUserId: string;
    readonly until: number;
  } | null>(null);
  const draftKey = queryKeys.forkComparisonDraft(draftId, devUserId);
  const draft = useQuery({
    queryKey: draftKey,
    queryFn: ({ signal }) =>
      forkComparisonApi.loadForkDraftSnapshot(draftId, signal),
    enabled: Boolean(draftId) && Boolean(devUserId),
    refetchInterval: (query) => {
      const grace = startedGatePollingGrace.current;
      const graceUntil =
        grace?.draftId === draftId && grace.devUserId === devUserId
          ? grace.until
          : null;
      if (query.state.data?.gateRun.active) {
        if (graceUntil !== null) startedGatePollingGrace.current = null;
        return ACTIVE_GATE_POLL_INTERVAL_MS;
      }
      if (graceUntil !== null && Date.now() < graceUntil) {
        return ACTIVE_GATE_POLL_INTERVAL_MS;
      }
      if (graceUntil !== null) startedGatePollingGrace.current = null;
      return false;
    },
  });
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
      startedGatePollingGrace.current = {
        draftId,
        devUserId,
        until: Date.now() + STARTED_GATE_POLLING_GRACE_MS,
      };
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
  const previewWorkspace = useQuery({
    queryKey: queryKeys.previewWorkspace(taskId, devUserId),
    queryFn: () =>
      authoringApi.loadTaskPreviewWorkspace(taskId as string),
    enabled: liveWorkspace && !authoringMode,
  });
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
  const taskData = liveWorkspace ? previewWorkspace.data?.task : task.data;
  const criteriaData = liveWorkspace
    ? previewWorkspace.data?.criteria
    : criteria.data;
  const trials = useQuery({
    /* Identity-scoped fetch, identity-scoped key (Devin, PR 101). */
    queryKey: [...queryKeys.trials(taskId), devUserId],
    /* Live when an identity exists: the fixture list hid every real run a
       task had (principal, 2026-08-26: "it doesn't even show as run"). */
    queryFn: async () => {
      if (!devUserId) return api.fetchTrials(taskId as string);
      const runs = await datasetApi.fetchTaskRuns(taskId as string, null);
      /* Newest-first, unstarted (null) rows explicitly on top — a ￿
         localeCompare sentinel is locale-dependent (Devin, PR 101). */
      const ordered = [...runs.items].sort((a, b) => {
        if (!a.startedAt || !b.startedAt)
          return Number(!b.startedAt) - Number(!a.startedAt);
        return b.startedAt.localeCompare(a.startedAt);
      });
      return ordered.map(
        (run): TaskTrialSummary => ({
          id: run.trialId,
          taskId: taskId as string,
          agent: run.agent,
          model: run.model ?? "runtime default",
          /* "running" means not finished — never "reward missing": a
             finished unscored trial rendered as perpetually running under
             the reward heuristic (Devin, PR 101). */
          status:
            run.exceptionType || run.attemptOutcome === "failed"
              ? "error"
              : run.finishedAt
                ? "complete"
                : "running",
          score: run.reward,
          costUsd: run.costUsd,
          // The run row carries the wire started_at; null while queued —
          // never an empty string, which parses to NaN (Devin, PR 99/101).
          startedAt: run.startedAt,
        }),
      );
    },
    enabled: Boolean(taskId),
  });
  const transcript = useQuery({
    queryKey: queryKeys.transcript(trialId ?? "", devUserId),
    queryFn: async () => {
      const recorded = await api.fetchTranscript(trialId as string, devUserId);
      // `fetchTranscript` returns authoritative run metadata with an empty
      // timeline: the trials API promotes rewards, never ATIF steps. The
      // recorded trajectory does exist — sealed in the trial directory — so an
      // ingested trial shows its trajectory whether or not it ever graded,
      // which is the principal's round-2 requirement verbatim.
      if (recorded.steps.length > 0 || !devUserId || !api.isApiTrialId(trialId as string)) {
        return recorded;
      }
      const source = await fetchRecordedTrajectory(trialId as string);
      if (source === null) return recorded;
      if (source.kind === "truncated") return truncatedTranscript(recorded, source);
      const projected = transcriptFromAtif(
        recorded.trialId,
        source.trajectory,
        recorded.status === "queued" ? "running" : recorded.status,
        recorded.costUsd,
      );
      // The row's own metadata wins over anything derived from the document:
      // `cost_usd` is what the platform was billed, and a subscription-billed
      // run legitimately reports zero.
      return {
        ...recorded,
        steps: projected.steps,
        ...(projected.finalAnswer ? { finalAnswer: projected.finalAnswer } : {}),
      };
    },
    enabled: Boolean(trialId) && !liveReference,
  });
  const liveTranscript = useLiveTranscript(trialId, devUserId);
  const grade = useQuery({
    queryKey: queryKeys.grade(trialId ?? "", devUserId),
    queryFn: () => api.fetchGrade(trialId as string, devUserId),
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
      return {
        task: workspaceTask,
        authoringDocument: workspaceTask
          ? { instruction: workspaceTask.instruction }
          : undefined,
        criteria: authoringMode ? authoring.data?.criteria : criteriaData,
        trials: trials.data,
        transcript: liveTranscript.transcript ?? transcript.data,
        grade: grade.data,
      };
    },
    [
      authoring.data,
      authoringMode,
      taskData,
      criteriaData,
      trials.data,
      transcript.data,
      liveTranscript.transcript,
      grade.data,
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

  const queries = [
    authoring,
    previewWorkspace,
    task,
    criteria,
    trials,
    transcript,
    grade,
  ];

  /* Only the task load is page-fatal (with identity: the preview-workspace
     query); every other resource renders its own absence. */
  const gatingQueries = queries.filter((q) => q !== trials);
  return {
    /* Runs column is auxiliary for loading too — a slow fetch must not
       block first paint (Devin, PR 101). */
    isLoading:
      gatingQueries.some((q) => q.isPending && q.fetchStatus !== "idle") ||
      (liveReference && liveTranscript.isPending),
    error:
      ((authoringMode
        ? authoring.error
        : liveWorkspace
          ? previewWorkspace.error
          : task.error) as Error | null) ??
      /* A stream that FAILS with nothing rendered is fatal; a hidden/absent
         stream (404) is not — job state still renders (PR 102 + 137). */
      (liveReference &&
      !liveTranscript.transcript &&
      liveTranscript.error &&
      !(liveTranscript.error instanceof TrialStreamError &&
        liveTranscript.error.status === 404)
        ? liveTranscript.error
        : null),
    resources,
    actions,
  };
}

interface LiveTranscriptResult {
  readonly transcript?: Transcript;
  readonly error: Error | null;
  readonly isPending: boolean;
}

interface LiveTranscriptSnapshot extends LiveTranscriptResult {
  readonly key: string;
}

const LIVE_STEP_PREVIEW_BYTES = 16 * 1024;
const livePreviewEncoder = new TextEncoder();

/** Keep streaming mechanics in the host; modules still receive Transcript. */
export function useLiveTranscript(
  trialId: string | undefined,
  devUserId: string | undefined,
): LiveTranscriptResult {
  const streamable = Boolean(
    trialId &&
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
    const steps: AtifStep[] = [];
    let state: LiveTrialState | undefined;
    let latest: Transcript | undefined;
    let retry = 0;
    let previewTimer: ReturnType<typeof setTimeout> | undefined;

    const publish = (transcript: Transcript) => {
      latest = transcript;
      if (active) setSnapshot({ key, transcript, error: null, isPending: false });
    };
    const publishPreview = () => {
      previewTimer = undefined;
      if (!active || terminal) return;
      publish(transcriptFromPreview(trialId, state, steps, "running"));
    };
    const schedulePreview = () => {
      if (previewTimer === undefined) previewTimer = setTimeout(publishPreview, 50);
    };
    const onEvent = (event: TrialStreamEvent) => {
      if (!active) return;
      if (event.type === "state") {
        state = event.data;
        publish(transcriptFromPreview(trialId, state, steps, "running"));
        return;
      }
      if (event.type === "step") {
        retry = 0;
        cursor = event.id;
        steps.push(event.data);
        schedulePreview();
        return;
      }
      if (event.type === "degraded") {
        state = event.data;
        if (previewTimer !== undefined) {
          clearTimeout(previewTimer);
          previewTimer = undefined;
        }
        const preview = transcriptFromPreview(trialId, state, steps, "running");
        publish(
          withNotice(
            preview,
            "degraded",
            "Live preview degraded",
            event.data.detail ?? "Live preview temporarily unavailable.",
          ),
        );
        return;
      }

      terminal = true;
      retry = 0;
      if (previewTimer !== undefined) clearTimeout(previewTimer);
      if (
        (event.type === "complete" ||
          event.type === "failed" ||
          event.type === "cancelled") &&
        event.data.trajectory
      ) {
        publish(
          transcriptFromAtif(
            event.data.trial_id ?? trialId,
            event.data.trajectory,
            event.type === "complete" ? "complete" : "error",
          ),
        );
        return;
      }
      if (event.type === "complete") {
        // 419: no ATIF projector for this agent — still `complete`, never
        // "error"; fall back to the recorded transcript for a readable view.
        const forId = event.data.trial_id ?? trialId;
        const notice = (transcript: Transcript, shown: "recorded" | "preview") =>
          withNotice(
            transcript,
            "no-structured-trajectory",
            "No structured trajectory",
            shown === "recorded"
              ? "No structured trajectory for this agent; showing the recorded transcript."
              : "No structured trajectory for this agent; showing the live preview.",
          );
        // Completion is the job's word: publish it now, upgrade to the recorded
        // transcript when it arrives (Codex P2, PR 415 r2).
        publish(notice(transcriptFromPreview(trialId, state, steps, "complete"), "preview"));
        // The recorded transcript lives under the ingested UUID; a live
        // reference has none yet (Codex P2, PR 415).
        if (isLiveTrialReference(forId)) return;
        void (async () => {
          try {
            const source = await fetchRecordedTrajectory(forId);
            if (!active || source === null) return;
            if (source.kind === "truncated") {
              // Too large to seal live, still retained: the tail plus its
              // download notice, as the ingested path renders it (Codex P2, PR 415 r5).
              publish(
                notice(
                  truncatedTranscript(transcriptFromPreview(trialId, state, [], "complete"), source),
                  "recorded",
                ),
              );
              return;
            }
            publish(notice(transcriptFromAtif(forId, source.trajectory, "complete"), "recorded"));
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
          preview,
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
            // A dead socket is a gap in our view, not a verdict on the trial.
            // Where steps already arrived, keep them and say the stream
            // stopped; only a stream that never produced anything surfaces as
            // an error, and even then the page renders around it.
            if (latest) {
              setSnapshot({
                key,
                transcript: withNotice(
                  latest,
                  "disconnected",
                  "Live stream disconnected",
                  cause.message,
                ),
                error: null,
                isPending: false,
              });
              return;
            }
            setSnapshot({ key, transcript: latest, error: cause, isPending: false });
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

  if (!streamable || snapshot?.key !== key) {
    return { error: null, isPending: streamable };
  }
  return snapshot;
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
/**
 * A trajectory too large to parse still has a timeline (140.C3).
 *
 * The tail goes into the terminal pane and the notice says where the rest is;
 * before this the same trial rendered as "No transcript yet", which is the one
 * thing it demonstrably was not.
 */
function truncatedTranscript(
  recorded: Transcript,
  source: { readonly text: string; readonly sizeBytes: number },
): Transcript {
  const megabytes = (source.sizeBytes / (1024 * 1024)).toFixed(1);
  return withNotice(
    {
      ...recorded,
      steps: [
        {
          id: "trajectory-tail",
          kind: "output",
          name: "agent/trajectory.json",
          // Bounded before redaction, like every other step (181): the
          // server's own 4 MiB tail is still too large for an unbounded
          // multi-pass regex scrub to run on the main thread.
          detail: redactSecrets(boundedStepText(source.text)),
          durationMs: 0,
        },
      ],
    },
    "truncated",
    "Trajectory truncated",
    `${megabytes} MB on disk; this is the last 4 MiB. Files above the render cap are never loaded whole; download the full ATIF for the rest.`,
  );
}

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

interface LiveTrajectoryProjection {
  readonly trajectory: AtifTrajectory;
  readonly structured: boolean;
}

type LiveFrameProjector = (steps: readonly AtifStep[]) => readonly AtifStep[];

const LIVE_FRAME_PROJECTORS: Readonly<Record<string, LiveFrameProjector>> = {
  codex: projectCodexExecFrames,
  "grok-build": projectGrokBuildFrames,
};

function previewTrajectory(
  state: LiveTrialState | undefined,
  steps: readonly AtifStep[],
): LiveTrajectoryProjection {
  const projector = state ? LIVE_FRAME_PROJECTORS[state.agent_name] : undefined;
  const projected = projector ? projector(steps) : steps;
  return {
    structured: projected !== steps,
    trajectory: {
      schema_version: "ATIF-v1.7-preview",
      agent: {
        name: state?.agent_name ?? "unknown",
        model_name: state?.model_name ?? null,
      },
      steps: projected,
    },
  };
}

function transcriptFromPreview(
  trialId: string,
  state: LiveTrialState | undefined,
  steps: readonly AtifStep[],
  status: "running" | "complete" | "error",
): Transcript {
  const preview = previewTrajectory(state, steps);
  return transcriptFromAtifView(
    trialId,
    preview.trajectory,
    status,
    state?.estimated_cost_usd,
    preview.structured,
    true,
  );
}

type CompleteJsonlFrame =
  | { readonly kind: "record"; readonly record: Record<string, unknown> }
  | { readonly kind: "non-json"; readonly line: string };

function completeJsonlFrames(
  steps: readonly AtifStep[],
): readonly CompleteJsonlFrame[] {
  const text = steps
    .filter((step) => step.source === "agent" && typeof step.message === "string")
    .map((step) => step.message)
    .join("");
  const lines = text.split("\n");
  lines.pop();
  const frames: CompleteJsonlFrame[] = [];
  for (const line of lines) {
    if (!line) continue;
    try {
      const event: unknown = JSON.parse(line);
      if (!event || typeof event !== "object" || Array.isArray(event)) {
        frames.push({ kind: "non-json", line });
      } else {
        frames.push({ kind: "record", record: event as Record<string, unknown> });
      }
    } catch {
      frames.push({ kind: "non-json", line });
    }
  }
  return frames;
}

function projectCodexExecFrames(steps: readonly AtifStep[]): readonly AtifStep[] {
  const frames = completeJsonlFrames(steps);
  if (frames.some((frame) => frame.kind === "non-json")) return steps;
  const events = frames.flatMap((frame) =>
    frame.kind === "record" ? [frame.record] : [],
  );
  if (!events.some((event) => typeof event.type === "string")) return steps;

  const projected: AtifStep[] = [];
  const pushMessage = (message: string) => {
    if (!message) return;
    projected.push({
      step_id: projected.length + 1,
      source: "agent",
      message,
    });
  };
  const pushTool = (
    id: string,
    name: string,
    argumentsValue: Record<string, unknown>,
    result: string,
    message = "",
  ) => {
    projected.push({
      step_id: projected.length + 1,
      source: "agent",
      message,
      tool_calls: [
        {
          tool_call_id: id,
          function_name: name,
          arguments: argumentsValue,
        },
      ],
      observation: {
        results: [{ source_call_id: id, content: result }],
      },
    });
  };

  for (const event of events) {
    if (event.type === "error" && typeof event.message === "string") {
      pushMessage(`Error: ${event.message}`);
      continue;
    }
    if (event.type !== "item.completed") continue;
    const item = event.item;
    if (!item || typeof item !== "object" || Array.isArray(item)) continue;
    const record = item as Record<string, unknown>;
    const id = typeof record.id === "string" ? record.id : `item-${projected.length + 1}`;
    if (
      (record.type === "agent_message" || record.type === "reasoning") &&
      typeof record.text === "string"
    ) {
      pushMessage(record.text);
      continue;
    }
    if (record.type === "command_execution" && typeof record.command === "string") {
      pushTool(
        id,
        "command_execution",
        { command: record.command },
        typeof record.aggregated_output === "string"
          ? record.aggregated_output
          : "[no output recorded]",
      );
      continue;
    }
    if (
      record.type === "mcp_tool_call" &&
      typeof record.server === "string" &&
      typeof record.tool === "string"
    ) {
      const argumentsValue =
        record.arguments &&
        typeof record.arguments === "object" &&
        !Array.isArray(record.arguments)
          ? (record.arguments as Record<string, unknown>)
          : {};
      pushTool(
        id,
        `${record.server}.${record.tool}`,
        argumentsValue,
        codexMcpResultText(record),
      );
    }
  }
  return projected.length > 0 ? projected : steps;
}

function codexMcpResultText(item: Record<string, unknown>): string {
  if (item.error && typeof item.error === "object") {
    const message = (item.error as Record<string, unknown>).message;
    if (typeof message === "string") return message;
  }
  const result = item.result;
  if (!result || typeof result !== "object" || Array.isArray(result)) {
    return result === undefined ? "[no result recorded]" : String(result);
  }
  const content = (result as Record<string, unknown>).content;
  if (!Array.isArray(content)) return JSON.stringify(result);
  return content
    .map((block) => {
      if (!block || typeof block !== "object" || Array.isArray(block)) {
        return String(block);
      }
      const text = (block as Record<string, unknown>).text;
      return typeof text === "string" ? text : JSON.stringify(block);
    })
    .join("\n");
}

function projectGrokBuildFrames(steps: readonly AtifStep[]): readonly AtifStep[] {
  const frames = completeJsonlFrames(steps);
  const projected: AtifStep[] = [];
  const toolSteps = new Map<string, number>();
  let message = "";

  const flushMessage = () => {
    if (!message) return;
    projected.push({
      step_id: projected.length + 1,
      source: "agent",
      message,
    });
    message = "";
  };

  for (const frame of frames) {
    if (frame.kind === "non-json") {
      flushMessage();
      const warning = capturedGrokWarning(frame.line);
      if (warning === null) return steps;
      projected.push({
        step_id: projected.length + 1,
        source: "agent",
        message: `Status: ${warning}`,
      });
      continue;
    }
    const event = frame.record;
    if (
      event &&
      typeof event === "object" &&
      (event as Record<string, unknown>).type === "text" &&
      typeof (event as Record<string, unknown>).data === "string"
    ) {
      message += (event as { data: string }).data;
      continue;
    }
    flushMessage();
    if (!event || typeof event !== "object") continue;
    const record = event as Record<string, unknown>;
    if (
      record.type === "tool_call" &&
      typeof record.toolCallId === "string" &&
      typeof record.toolName === "string"
    ) {
      const rawInput = record.rawInput;
      const argumentsValue =
        rawInput && typeof rawInput === "object" && !Array.isArray(rawInput)
          ? (rawInput as Record<string, unknown>)
          : typeof rawInput === "string"
            ? { raw_arguments: rawInput }
            : {};
      toolSteps.set(record.toolCallId, projected.length);
      projected.push({
        step_id: projected.length + 1,
        source: "agent",
        message: typeof record.title === "string" ? record.title : "",
        tool_calls: [
          {
            tool_call_id: record.toolCallId,
            function_name: record.toolName,
            arguments: argumentsValue,
          },
        ],
        observation: { results: [] },
      });
      continue;
    }
    if (
      record.type === "tool_call_update" &&
      typeof record.toolCallId === "string"
    ) {
      const index = toolSteps.get(record.toolCallId);
      const existing = index === undefined ? undefined : projected[index];
      if (index !== undefined && existing) {
        const content =
          typeof record.rawOutput === "string"
            ? record.rawOutput
            : record.rawOutput === undefined
              ? JSON.stringify(record.content ?? null)
              : JSON.stringify(record.rawOutput);
        projected[index] = {
          ...existing,
          observation: {
            results: [
              { source_call_id: record.toolCallId, content },
            ],
          },
        };
        continue;
      }
    }
    projected.push({
      step_id: projected.length + 1,
      source: "agent",
      message: `Status: Unrecognized grok event: ${JSON.stringify(record)}`,
    });
  }
  flushMessage();
  return projected.length > 0 ? projected : steps;
}

function capturedGrokWarning(line: string): string | null {
  const ansiColor = new RegExp(`${String.fromCharCode(27)}\\[[0-9;]*m`, "g");
  const plain = line.replace(ansiColor, "");
  const captured = plain.match(
    /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z (WARN .+)$/,
  );
  return captured?.[1] ?? null;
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
export function transcriptFromAtif(
  trialId: string,
  trajectory: AtifTrajectory,
  status: "running" | "complete" | "error",
  estimatedCost?: number | null,
): Transcript {
  return transcriptFromAtifView(
    trialId,
    trajectory,
    status,
    estimatedCost,
    false,
    false,
  );
}

/** Cap on one step's text before redaction and render. A goose run recorded a
 * single 21.7-million-character step (2026-09-03) and froze the tab. */
export const MAX_STEP_CHARS = 200_000;

export function boundedStepText(text: string): string {
  if (text.length <= MAX_STEP_CHARS) return text;
  const hidden = text.length - MAX_STEP_CHARS;
  return `${text.slice(0, MAX_STEP_CHARS)}\n… ${hidden.toLocaleString()} more characters not shown; download the trace for the rest.`;
}

function transcriptFromAtifView(
  trialId: string,
  trajectory: AtifTrajectory,
  status: "running" | "complete" | "error",
  estimatedCost: number | null | undefined,
  liveProjectionStructured: boolean,
  boundLivePreview: boolean,
): Transcript {
  const visibleText = (value: string, label: string, sourceCallId?: string) =>
    boundLivePreview
      ? boundedLivePreview(value, label, sourceCallId)
      : sourceCallId
        ? `[${sourceCallId}] ${value}`
        : value;
  const model = trajectory.agent.model_name ?? "unknown";
  const modelProvider = model.includes("/") ? model.split("/", 1)[0] : null;
  const atifCost = trajectory.final_metrics?.total_cost_usd ?? null;
  let first = Number.POSITIVE_INFINITY;
  let last = Number.NEGATIVE_INFINITY;
  let lastAgent: number | undefined;
  let lastMessage: string | undefined;
  for (const step of trajectory.steps) {
    if (step.source === "agent") lastAgent = step.step_id;
    // The final answer is the last agent message, tool calls or not — the
    // toolless-last-step rule below misses it whenever a run ends on a tool.
    if (step.source === "agent" && step.message?.trim()) lastMessage = step.message;
    const timestamp = step.timestamp ? Date.parse(step.timestamp) : Number.NaN;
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
   * name. `agent_name !== "codex" → unsupported` is precisely the dead-end
   * ticket 137 retires, and it would come straight back as
   * `agent_name !== "codex" → terminal pane`. A raw stream is one that never
   * produced a tool call or an observation, because that is what "nobody
   * parsed this log" *means* — Harbor's `agent/<agent>.txt` is text and only
   * text. A structured agent keeps its step rows (principal ruling, round 2
   * item 8) from its first tool call onward.
   */
  const raw =
    !liveProjectionStructured &&
    !trajectory.steps.some(
      (step) => step.tool_calls?.length || parseObservation(step.observation).length,
    );
  const converted: TranscriptStep[] = trajectory.steps.map((step) => {
    if (step.source === "system" || step.source === "user") {
      return {
        id: String(step.step_id),
        kind: "setup",
        name: step.source === "system" ? "System context" : "User request",
        detail: "Context collapsed",
        durationMs: 0,
        ...(step.message
          ? { payload: visibleText(redactSecrets(boundedStepText(step.message)), "Context") }
          : {}),
      };
    }
    const observations = parseObservation(step.observation);
    const final = status === "complete" && step.step_id === lastAgent;
    const tool = Boolean(step.tool_calls?.length || observations.length);
    if (raw) {
      // The whole chunk, both times: `detail` is what the terminal pane
      // prints, `payload` is what a step-row renderer expands. Redaction is
      // applied here as it is everywhere else on this path.
      const text = step.message ? redactSecrets(boundedStepText(step.message)) : "";
      const preview = visibleText(text, "Raw output");
      return {
        id: String(step.step_id),
        kind: "output",
        name: trajectory.agent.name,
        detail: preview,
        durationMs: 0,
        ...(preview ? { payload: preview } : {}),
      };
    }
    const payload = visibleText(
      [
      step.tool_calls?.length
        ? visibleText(
            JSON.stringify(redactArtifact(step.tool_calls)),
            "Tool input",
          )
        : "",
      observations
        .map((result) =>
          visibleText(
            redactSecrets(boundedStepText(result.content)),
            "Tool result",
            result.source_call_id,
          ),
        )
        .join("\n"),
      ]
        .filter(Boolean)
        .join("\n\n"),
      "Tool payload",
    );
    return {
      id: String(step.step_id),
      kind: tool ? "tool" : final ? "final" : "think",
      name: visibleText(
        step.tool_calls?.[0]?.function_name ??
          (observations.length > 0 ? "Tool result" : final ? "Final answer" : "Agent"),
        "Tool name",
      ),
      detail:
        (step.message
          ? visibleText(redactSecrets(boundedStepText(step.message)), "Assistant narration")
          : null) ??
        (observations.length > 0
          ? `${observations.length} tool result${observations.length === 1 ? "" : "s"}`
          : ""),
      durationMs: 0,
      ...(payload ? { payload } : {}),
    };
  });
  return {
    trialId,
    agent: trajectory.agent.name,
    model,
    modelProvider,
    status,
    startedAt:
      hasTimestamp
        ? new Date(first).toISOString()
        : "1970-01-01T00:00:00.000Z",
    durationMs: Math.max(last - first, 0),
    costUsd: atifCost ?? estimatedCost ?? null,
    costMeasurementSource:
      atifCost !== null
        ? "atif_final_metrics"
        : estimatedCost != null
          ? "harbor_context"
          : null,
    tokens: {
      input: trajectory.final_metrics?.total_prompt_tokens ?? null,
      cache: trajectory.final_metrics?.total_cached_tokens ?? null,
      output: trajectory.final_metrics?.total_completion_tokens ?? null,
    },
    steps: converted,
    // Only for a finished, structured run: a running trial's last message is
    // its latest word, not its final one, and the raw floor has no answer to
    // promote — the terminal pane already is the whole output.
    ...(status === "complete" && !raw && lastMessage
      ? {
          finalAnswer: visibleText(
            redactSecrets(lastMessage),
            "Final answer",
          ),
        }
      : {}),
  };
}

function boundedLivePreview(
  value: string,
  label: string,
  sourceCallId?: string,
): string {
  const bytes = livePreviewEncoder.encode(value).byteLength;
  const prefix = sourceCallId ? `[${sourceCallId}] ` : "";
  if (bytes <= LIVE_STEP_PREVIEW_BYTES) return `${prefix}${value}`;
  return `${prefix}[${label} omitted from preview: ${bytes} bytes; download raw agent output for full retained evidence.]`;
}


/* ── the credential vault (SPEC §5.3c, §8.4j) ─────────────────────────── */

export interface Vault {
  isLoading: boolean;
  error: Error | null;
  /** The self-hosted server list, reported apart from the credentials so a
   *  relay outage cannot read as "your credentials failed to load". */
  endpointsLoading: boolean;
  endpointsError: Error | null;
  resources: ResourceEnvelope;
  actions: ActionEnvelope;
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
    agentRoster: loadAgentRoster = false,
  } = {},
): Vault {
  const queryClient = useQueryClient();
  const credentialKey = useMemo(
    () => queryKeys.credentials(devUserId),
    [devUserId],
  );

  const credentials = useQuery({
    queryKey: credentialKey,
    queryFn: ({ signal }) => api.fetchCredentials(signal),
  });

  const credentialOptions = useQuery({
    queryKey: queryKeys.credentialOptions(devUserId),
    queryFn: ({ signal }) => api.fetchCredentialOptions(signal),
    enabled: loadCredentialOptions,
  });

  /** The roster the self-hosted-servers module requires; opt-in, and never
   *  gating `isLoading`, so a slow roster cannot hide stored credentials. */
  const roster = useQuery({
    queryKey: queryKeys.agents(devUserId),
    queryFn: ({ signal }) => api.fetchAgentRoster(signal),
    select: (page) => page.items,
    enabled: loadAgentRoster,
  });

  const endpointKey = useMemo(() => queryKeys.endpoints(devUserId), [devUserId]);

  /**
   * Self-hosted servers (ticket 144). The list polls while any endpoint is
   * `pending`, which is how its status chip reaches "connected".
   */
  const endpoints = useQuery({
    queryKey: endpointKey,
    queryFn: ({ signal }) => api.fetchEndpoints(signal),
    refetchInterval: (query) => {
      const rows = query.state.data ?? [];
      if (
        rows.some(
          (endpoint) =>
            endpoint.status === "pending" || endpoint.status === "disconnected",
        )
      ) {
        return 5_000;
      }
      // A connected relay's status is its heartbeat; the API reports it
      // disconnected after a 3-minute window, six 30 s heartbeats.
      return rows.some(
        (endpoint) => endpoint.status === "connected" && endpoint.access === "relay",
      )
        ? 60_000
        : false;
    },
  });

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
      // The upstream key in a draft is write-only, so no useMutation here
      // either — see the credential note above.
      "endpoints.create": async (draft: EndpointDraft) => {
        const created = await api.createEndpoint(draft);
        await invalidatePrivateMetadata();
        return created;
      },
      "endpoints.revoke": async (endpointId: string) => {
        await api.revokeEndpoint(endpointId);
        await invalidatePrivateMetadata();
      },
      // The token in a patch is write-only, so no useMutation here either.
      "endpoints.update": async (endpointId: string, patch: EndpointPatch) => {
        await api.updateEndpoint(endpointId, patch);
        await invalidatePrivateMetadata();
      },
      "endpoints.refresh": async (endpointId: string) => {
        await api.refreshEndpoint(endpointId);
        await invalidatePrivateMetadata();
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
      // list still reads unloaded; refresh once the poll reaches a terminal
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
    [invalidatePrivateMetadata],
  );

  const resources: ResourceEnvelope = useMemo(
    () => ({
      credentials: credentials.data,
      credentialOptions: credentialOptions.data ?? [],
      endpoints: endpoints.data,
      ...(loadAgentRoster ? { agentRoster: roster.data ?? [] } : {}),
    }),
    [
      credentialOptions.data,
      credentials.data,
      endpoints.data,
      loadAgentRoster,
      roster.data,
    ],
  );

  return {
    isLoading: credentials.isPending && credentials.fetchStatus !== "idle",
    error: (credentials.error as Error | null) ?? null,
    endpointsLoading: endpoints.isPending && endpoints.fetchStatus !== "idle",
    endpointsError: (endpoints.error as Error | null) ?? null,
    resources,
    actions,
  };
}
