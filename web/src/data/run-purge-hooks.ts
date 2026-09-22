import { useMutation, useQueryClient } from "@tanstack/react-query";

import {
  executeRunPurge,
  previewRunPurge,
  type RunPurgeFilter,
} from "./run-purge-client";

export function usePreviewRunPurge() {
  return useMutation({
    mutationFn: (filter: RunPurgeFilter) => previewRunPurge(filter),
  });
}

export function useExecuteRunPurge() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (previewToken: string) => executeRunPurge(previewToken),
    // A purged run leaves the default runs list, so every cached page is stale.
    onSettled: async () => {
      await queryClient.invalidateQueries({ queryKey: ["runs"] });
    },
  });
}
