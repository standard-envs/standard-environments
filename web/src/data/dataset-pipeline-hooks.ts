import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { ZERO_PENDING } from "@/lib/zero-connection";
import { useZeroDatasetPipelineDefinitions, useZeroDatasetPipelineRuns } from "@/lib/zero-reads";

import { liveSubject, useLiveSubjects } from "@/lib/live-events";

import {
  cancelDatasetPipelineRun,
  fetchDatasetPipelineDefinitions,
  fetchDatasetPipelineRuns,
  startDatasetPipelineRun,
  syncDatasetPipelineCatalog,
  type PipelinePageRequest,
  type DatasetPipelinePage,
} from "./dataset-pipeline-client";

export const datasetPipelineKeys = {
  definitions: (userId: string, page: PipelinePageRequest) =>
    ["dataset-pipelines", "definitions", userId, page] as const,
  runs: (userId: string, page: PipelinePageRequest) =>
    ["dataset-pipelines", "runs", userId, page] as const,
};

/** Prefer the complete live catalog page, with REST when no replica can answer. */
export function useDatasetPipelineDefinitions(
  userId: string,
  page: PipelinePageRequest,
  enabled: boolean,
) {
  const zero = useZeroDatasetPipelineDefinitions(page, enabled);
  const queryKey = datasetPipelineKeys.definitions(userId, page);
  const fallback = enabled && zero === undefined;
  const query = useQuery({
    queryKey,
    queryFn: ({ signal }) => fetchDatasetPipelineDefinitions(page, signal),
    enabled: fallback,
    // Zero can advance while this query is disabled, so a returning fallback must re-read REST.
    staleTime: 0,
  });
  return pipelinePageAnswer(query, zero);
}

/** One page of dataset pipeline runs, re-read when any run changes while `enabled`. */
export function useDatasetPipelineRuns(
  userId: string,
  page: PipelinePageRequest,
  enabled: boolean,
) {
  const zero = useZeroDatasetPipelineRuns(page, enabled);
  const queryKey = datasetPipelineKeys.runs(userId, page);
  const fallback = enabled && zero === undefined;
  useLiveSubjects([fallback && liveSubject.pipelines], queryKey);
  const query = useQuery({
    queryKey,
    queryFn: ({ signal }) => fetchDatasetPipelineRuns(page, signal),
    enabled: fallback,
    staleTime: 0,
  });
  return pipelinePageAnswer(query, zero);
}

/** Expose the selected transport using the query result shape the Settings page already reads. */
function pipelinePageAnswer<T, Q extends { data: DatasetPipelinePage<T> | undefined }>(query: Q, zero: DatasetPipelinePage<T> | typeof ZERO_PENDING | undefined) {
  if (zero === ZERO_PENDING) return { ...query, data: undefined, error: null, status: "pending" as const, isPending: true, isLoading: true, isError: false, isSuccess: false };
  if (zero) return { ...query, data: zero, error: null, status: "success" as const, isPending: false, isLoading: false, isError: false, isSuccess: true };
  return query;
}

export function useSyncDatasetCatalog(userId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => syncDatasetPipelineCatalog(),
    onSettled: async () => {
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: ["dataset-pipelines", "definitions", userId],
        }),
        queryClient.invalidateQueries({
          queryKey: ["dataset-pipelines", "runs", userId],
        }),
      ]);
    },
  });
}

export function useStartDatasetPipelineRun(userId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (definitionId: string) =>
      startDatasetPipelineRun(definitionId),
    onSettled: async () => {
      await queryClient.invalidateQueries({
        queryKey: ["dataset-pipelines", "runs", userId],
      });
    },
  });
}

export function useCancelDatasetPipelineRun(userId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (runId: string) => cancelDatasetPipelineRun(runId),
    onSettled: async () => {
      await queryClient.invalidateQueries({
        queryKey: ["dataset-pipelines", "runs", userId],
      });
    },
  });
}
