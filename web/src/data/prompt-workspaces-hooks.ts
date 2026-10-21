"use client";

import { useQuery } from "@tanstack/react-query";

import { customBenchmarkKeys } from "./custom-benchmarks-hooks";
import { fetchPromptFile, fetchPromptListing, fetchPromptTree, PromptFileAdmissionError, type PromptRecoveryVersion } from "./prompt-workspaces-client";

/** Query keys for a benchmark's prompt workspace, under the benchmark's own key. */
export const promptWorkspaceKeys = {
  listing: (devUserId: string, benchmarkId: string) =>
    [...customBenchmarkKeys.detail(devUserId, benchmarkId), "prompts"] as const,
  tree: (devUserId: string, benchmarkId: string) =>
    [...customBenchmarkKeys.detail(devUserId, benchmarkId), "prompts", "tree"] as const,
  file: (devUserId: string, benchmarkId: string, path: string) =>
    [...customBenchmarkKeys.detail(devUserId, benchmarkId), "prompts", "file", path] as const,
};

/** The benchmark's declared prompts, each marked when the workspace edited it. */
export function usePromptListing(devUserId: string, benchmarkId: string) {
  return useQuery({
    queryKey: promptWorkspaceKeys.listing(devUserId, benchmarkId),
    queryFn: ({ signal }) => fetchPromptListing(benchmarkId, signal),
    // Edits made in another tab show on return, so built arms are checked against them.
    refetchOnWindowFocus: true,
    // The workspace prunes remembered files against a listing fetched on this visit.
    refetchOnMount: "always",
  });
}

/** One file's text as the workspace has it. */
export function usePromptFile(devUserId: string, benchmarkId: string, path: string, recovery?: PromptRecoveryVersion, enabled = true) {
  const key = promptWorkspaceKeys.file(devUserId, benchmarkId, path);
  return useQuery({
    queryKey: recovery ? [...key, "recovery", recovery.draftId, recovery.revisionId] : key,
    queryFn: ({ signal }) => fetchPromptFile(benchmarkId, path, signal, recovery),
    enabled,
    retryDelay: (attempt, error) => error instanceof PromptFileAdmissionError ? error.retryAfterMs : Math.min(1_000 * 2 ** attempt, 30_000),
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
