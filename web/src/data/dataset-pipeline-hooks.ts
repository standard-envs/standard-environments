import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { liveSubject, useLiveSubjects } from "@/lib/live-events";

import {
  cancelDatasetPipelineRun,
  fetchDatasetPipelineDefinitions,
  fetchDatasetPipelineRuns,
  startDatasetPipelineRun,
  syncDatasetPipelineCatalog,
  type PipelinePageRequest,
} from "./dataset-pipeline-client";

export const datasetPipelineKeys = {
  definitions: (userId: string, page: PipelinePageRequest) =>
    ["dataset-pipelines", "definitions", userId, page] as const,
  runs: (userId: string, page: PipelinePageRequest) =>
    ["dataset-pipelines", "runs", userId, page] as const,
};

export function useDatasetPipelineDefinitions(
  userId: string,
  page: PipelinePageRequest,
  enabled: boolean,
) {
  return useQuery({
    queryKey: datasetPipelineKeys.definitions(userId, page),
    queryFn: ({ signal }) =>
      fetchDatasetPipelineDefinitions(page, signal),
    enabled,
  });
}

/** One page of dataset pipeline runs, re-read when any run changes while `enabled`. */
export function useDatasetPipelineRuns(
  userId: string,
  page: PipelinePageRequest,
  enabled: boolean,
) {
  const queryKey = datasetPipelineKeys.runs(userId, page);
  // Every signed-in viewer reads every run, so a run's change is one shared subject.
  useLiveSubjects([enabled && liveSubject.pipelines], queryKey);
  return useQuery({
    queryKey,
    queryFn: ({ signal }) => fetchDatasetPipelineRuns(page, signal),
    enabled,
  });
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
