"use client";

import { useEffect, useMemo } from "react";
import { useQuery } from "@tanstack/react-query";

import { ZERO_PENDING } from "@/lib/zero-connection";
import { useZeroAnalysisFiles } from "@/lib/zero-reads";

import { analysisFilesQuery } from "./analysis-queries";
import type { ManifestEntry } from "./dataset-client";

/** An analysis's files: from the replica once it holds every page, else from REST; a replica
 *  read that is revoked is answered by a fresh REST read. */
export function useAnalysisFiles(userId: string | undefined, analysisId: string, enabled: boolean) {
  const synced = useZeroAnalysisFiles(analysisId, enabled);
  // A ready analysis always has files, so only a non-empty walk is trusted; an empty one
  // means its rows or grant have not reached the replica, and REST answers instead.
  const zeroFiles = useMemo<ManifestEntry[] | undefined>(
    () => Array.isArray(synced) && synced.length > 0
      ? synced.map((file) => ({ path: file.path, directory: false, sizeBytes: file.sizeBytes, digest: file.digest, mode: null }))
      : undefined,
    [synced],
  );
  const revokedAt = typeof synced === "object" && !Array.isArray(synced) ? synced.zeroReadRevokedAt : undefined;
  const rest = useQuery({
    ...analysisFilesQuery(userId, analysisId),
    staleTime: revokedAt === undefined ? 30_000 : 0,
    enabled: enabled && !zeroFiles && synced !== ZERO_PENDING,
  });
  const { refetch } = rest;
  useEffect(() => {
    if (revokedAt !== undefined && enabled) void refetch({ cancelRefetch: false });
  }, [revokedAt, enabled, refetch]);
  const reauthorizing = revokedAt !== undefined && rest.dataUpdatedAt < revokedAt;
  const files = zeroFiles ?? (reauthorizing ? undefined : rest.data);
  return { files, error: zeroFiles ? null : rest.error };
}
