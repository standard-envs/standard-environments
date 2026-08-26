import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  cancelDatasetPipelineRun,
  fetchDatasetPipelineDefinitions,
  fetchDatasetPipelineRuns,
  startDatasetPipelineRun,
  syncDatasetPipelineCatalog,
  type DatasetPipelineRun,
  type PipelinePageRequest,
} from "./dataset-pipeline-client";

export const datasetPipelineKeys = {
  definitions: (userId: string, page: PipelinePageRequest) =>
    ["dataset-pipelines", "definitions", userId, page] as const,
  runs: (userId: string, page: PipelinePageRequest) =>
    ["dataset-pipelines", "runs", userId, page] as const,
};

const ACTIVE_STATUSES = new Set<DatasetPipelineRun["status"]>([
  "dispatching",
  "queued",
  "running",
  "cancel_requested",
]);

export function useDatasetPipelineDefinitions(
  userId: string,
  page: PipelinePageRequest,
  enabled: boolean,
) {
  return useQuery({
    queryKey: datasetPipelineKeys.definitions(userId, page),
    queryFn: ({ signal }) =>
      fetchDatasetPipelineDefinitions(userId, page, signal),
    enabled,
  });
}

export function useDatasetPipelineRuns(
  userId: string,
  page: PipelinePageRequest,
  enabled: boolean,
) {
  return useQuery({
    queryKey: datasetPipelineKeys.runs(userId, page),
    queryFn: ({ signal }) => fetchDatasetPipelineRuns(userId, page, signal),
    enabled,
    refetchInterval: (query) =>
      query.state.data?.items.some((run) => ACTIVE_STATUSES.has(run.status))
        ? 2_000
        : false,
  });
}

export function useSyncDatasetCatalog(userId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => syncDatasetPipelineCatalog(userId),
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
      startDatasetPipelineRun(definitionId, userId),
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
    mutationFn: (runId: string) => cancelDatasetPipelineRun(runId, userId),
    onSettled: async () => {
      await queryClient.invalidateQueries({
        queryKey: ["dataset-pipelines", "runs", userId],
      });
    },
  });
}
