"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";

import { customBenchmarkKeys } from "./custom-benchmarks-hooks";
import { fetchPromptFile, fetchPromptListing, fetchPromptTree, type PromptListing, type PromptRecoveryVersion } from "./prompt-workspaces-client";

/** Query keys for a benchmark's prompt workspace, under the benchmark's own key. */
export const promptWorkspaceKeys = {
  listing: (devUserId: string, benchmarkId: string) =>
    [...customBenchmarkKeys.detail(devUserId, benchmarkId), "prompts"] as const,
  tree: (devUserId: string, benchmarkId: string) =>
    [...customBenchmarkKeys.detail(devUserId, benchmarkId), "prompts", "tree"] as const,
  file: /** Use the retained draft and revision when reading that version of a file. */ (devUserId: string, benchmarkId: string, path: string, recovery?: PromptRecoveryVersion) => {
    const key = [...customBenchmarkKeys.detail(devUserId, benchmarkId), "prompts", "file", path] as const;
    return recovery ? [...key, "recovery", recovery.draftId, recovery.revisionId] as const : key;
  },
};

/** The benchmark's declared prompts, each marked when the workspace edited it. */
export function usePromptListing(devUserId: string, benchmarkId: string, recoveryWithdrawn: boolean) {
  const queryClient = useQueryClient();
  const queryKey = promptWorkspaceKeys.listing(devUserId, benchmarkId);
  // Review finding shown invalid (OCR, PR 2918): a View share has no workspace
  // (`_workspace` in services/prompt_workspaces.py returns None when `base.can_edit` is
  // false), so any successful View read, the downgrade's own reread included, carries no
  // conflict and releases this guard, which otherwise turns off focus, reconnect and retry.
  const waitForRetry = recoveryWithdrawn && Boolean(queryClient.getQueryData<PromptListing>(queryKey)?.rebaseConflict);
  return useQuery({
    queryKey,
    queryFn: ({ signal }) => fetchPromptListing(benchmarkId, signal),
    // Edits made in another tab show on return, so built arms are checked against them.
    refetchOnWindowFocus: !waitForRetry,
    ...(waitForRetry ? { refetchOnReconnect: false, retry: false } : {}),
    // The workspace prunes remembered files against a listing fetched on this visit.
    refetchOnMount: "always",
  });
}

/** One file's text as the workspace has it. */
export function usePromptFile(devUserId: string, benchmarkId: string, path: string, recovery?: PromptRecoveryVersion) {
  return useQuery({
    queryKey: promptWorkspaceKeys.file(devUserId, benchmarkId, path, recovery),
    queryFn: ({ signal }) => fetchPromptFile(benchmarkId, path, signal, recovery),
    // A save from another tab shows on return, so an unsaved draft is warned before Save.
    refetchOnWindowFocus: true,
  });
}

/** The repository tree at the imported commit, read once the picker opens. */
export function usePromptTree(devUserId: string, benchmarkId: string) {
  return useQuery({
    queryKey: promptWorkspaceKeys.tree(devUserId, benchmarkId),
    queryFn: ({ signal }) => fetchPromptTree(benchmarkId, signal),
  });
}
