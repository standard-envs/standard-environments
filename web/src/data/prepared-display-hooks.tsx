"use client";

import { useEffect, useMemo } from "react";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { ZERO_PENDING } from "@/lib/zero-connection";
import { useZeroTrialDisplay } from "@/lib/zero-reads";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";

import { PreparedDisplayReadError, PreparedDisplayUnsupported, displaySchema, preparedChunksQuery, preparedDisplayQuery, ROOT_TRAJECTORY, retryPreparedDisplay, trajectoryFromDisplay, trimPreparedDisplayCache } from "./prepared-display";

import type { TranscriptReadState } from "@/lib/transcript-read";
export { TranscriptReadContext, type TranscriptReadState } from "@/lib/transcript-read";

/** Read the first viewport eagerly and leave later chunk pages for visible viewer intent. */
export function usePreparedDisplay(trialId: string | undefined, userId: string | undefined, enabled: boolean, artifactPath = ROOT_TRAJECTORY) {
  const client = useQueryClient();
  const zeroRow = useZeroTrialDisplay(trialId, artifactPath, enabled);
  const zeroDisplay = useMemo(() => {
    if (!zeroRow || typeof zeroRow !== "object") return undefined;
    const row = zeroRow as Record<string, unknown>;
    const parsed = displaySchema.safeParse({ ...row, chunk_count: row.chunkCount, total_bytes: row.totalBytes, reason: row.reason ?? null });
    return parsed.success && parsed.data.state === "ready" ? parsed.data : undefined;
  }, [zeroRow]);
  const revokedAt = zeroRow && typeof zeroRow === "object" && "zeroReadRevokedAt" in zeroRow
    ? Number(zeroRow.zeroReadRevokedAt) : undefined;
  const rest = useQuery({ ...preparedDisplayQuery(trialId ?? "", userId ?? "", artifactPath), staleTime: revokedAt === undefined ? 30_000 : 0, enabled: enabled && !!trialId && !!userId && !zeroDisplay && zeroRow !== ZERO_PENDING });
  // A pending preparation re-reads when its projection row is written.
  useLiveSubjects([rest.data?.state === "pending" && liveSubject.trial(trialId)],
    preparedDisplayQuery(trialId ?? "", userId ?? "", artifactPath).queryKey);
  const reauthorizing = revokedAt !== undefined && rest.dataUpdatedAt < revokedAt;
  const restError = revokedAt !== undefined && rest.error instanceof PreparedDisplayUnsupported ? new PreparedDisplayReadError(404) : rest.error;
  const restDenied = restError instanceof PreparedDisplayReadError && [401, 403, 404].includes(restError.status) || restError instanceof PreparedDisplayUnsupported;
  const metadata = { ...rest, data: zeroDisplay ?? (reauthorizing || restDenied ? undefined : rest.data), error: zeroDisplay ? null : restError };
  const canUseLegacyFallback = revokedAt === undefined && (metadata.error instanceof PreparedDisplayUnsupported || metadata.data?.state === "unavailable" || metadata.data?.state === "failed");
  const { refetch: refetchMetadata } = rest;
  useEffect(() => {
    if (revokedAt === undefined || !enabled || !userId || !trialId) return;
    client.removeQueries({ queryKey: ["prepared-display", userId, trialId, artifactPath], predicate: (query) => query.queryKey[query.queryKey.length - 1] === "chunks" });
    // Changing staleTime does not fetch an already-enabled observer; retain any automatic in-flight read.
    void refetchMetadata({ cancelRefetch: false });
  }, [client, revokedAt, userId, trialId, artifactPath, enabled, refetchMetadata]);
  const retryPreparation = useMutation({
    mutationFn: () => retryPreparedDisplay(trialId as string, artifactPath),
    onSuccess: (display) => client.setQueryData(preparedDisplayQuery(trialId as string, userId as string, artifactPath).queryKey, display),
  });
  const revision = metadata.data?.revision ?? "";
  const chunks = useInfiniteQuery({
    ...preparedChunksQuery(trialId ?? "", userId ?? "", artifactPath, revision),
    enabled: enabled && metadata.data?.state === "ready" && metadata.data.chunk_count > 0 && !!revision,
  });
  const chunkDenied = chunks.error instanceof PreparedDisplayReadError && [401, 403].includes(chunks.error.status) || chunks.error instanceof PreparedDisplayUnsupported;
  const parsed = useMemo(() => {
    try {
      return { trajectory: metadata.data && !chunkDenied ? trajectoryFromDisplay(metadata.data, chunks.data?.pages ?? []) : null, error: null };
    } catch (error) {
      return { trajectory: null, error: error as Error };
    }
  }, [metadata.data, chunks.data, chunkDenied]);
  const loadedSteps = parsed.trajectory?.steps.length ?? 0;
  const hasMore = !!chunks.hasNextPage;
  const { isFetching, error: chunkError, fetchNextPage } = chunks;
  useEffect(() => {
    if (enabled && loadedSteps === 0 && hasMore && !isFetching && !chunkError) void fetchNextPage();
  }, [enabled, loadedSteps, hasMore, isFetching, chunkError, fetchNextPage]);
  useEffect(() => {
    if (userId) trimPreparedDisplayCache(client, userId);
    return () => { if (userId) queueMicrotask(() => trimPreparedDisplayCache(client, userId)); };
  }, [client, userId, chunks.data]);
  const chunkReadError = revokedAt !== undefined && chunks.error instanceof PreparedDisplayUnsupported ? new PreparedDisplayReadError(404) : chunks.error;
  const error = retryPreparation.error ?? metadata.error ?? chunkReadError ?? parsed.error;
  const totalSteps = typeof metadata.data?.metadata?.step_count === "number" ? metadata.data.metadata.step_count : null;
  const state: TranscriptReadState = {
    isPending: enabled && !error && ((!metadata.data && (metadata.isPending || reauthorizing)) || metadata.data?.state === "pending" || (metadata.data?.state === "ready" && metadata.data.chunk_count > 0 && loadedSteps === 0 && !error)),
    error,
    hasMore,
    isFetching: chunks.isFetching,
    loadedSteps,
    totalSteps,
    /** Fetch the next bounded page after the reader reaches the loaded viewport. */
    loadMore: () => { if (hasMore && !chunks.isFetching) void chunks.fetchNextPage(); },
    /** Retry metadata as well as the failed page so a changed revision can replace the old query. */
    retry: () => {
      if (metadata.data?.state === "failed" || metadata.data?.state === "unavailable") retryPreparation.mutate();
      else { retryPreparation.reset(); void metadata.refetch(); if (revision) void chunks.refetch(); }
    },
  };
  return { ...state, state, trajectory: parsed.trajectory, metadata, canUseLegacyFallback };
}
