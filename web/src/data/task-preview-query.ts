import { queryOptions } from "@tanstack/react-query";
import { loadTaskPreviewWorkspace } from "./authoring-client";

/** Keep route intent and the workbench on the same authorized prepared task read. */
export function taskPreviewQuery(taskId: string, userId: string | undefined) {
  return queryOptions({
    queryKey: ["task-preview-workspace", taskId ?? "", userId ?? ""] as const,
    queryFn: () => loadTaskPreviewWorkspace(taskId),
    staleTime: 30_000,
    gcTime: 5 * 60_000,
  });
}
