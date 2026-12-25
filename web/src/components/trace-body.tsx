"use client";

import { useQuery } from "@tanstack/react-query";
import { useMemo, type ReactNode } from "react";

import { TranscriptReadStatus } from "@/components/transcript-read-status";
import type { Transcript } from "@/contracts";
import { transcriptFromAtif } from "@/data/hooks";
import { TranscriptReadContext, usePreparedDisplay } from "@/data/prepared-display-hooks";
import { fetchTrialTrace, parseRecordedTrajectoryText, type TrialTrace } from "@/data/trial-stream";

/** Read one opened trace of a trial: *children* draws a trajectory, any other file is shown as its text. */
export function TraceBody({ trialId, devUserId, row, runStatus, children }: {
  trialId: string;
  devUserId: string;
  row: Pick<TrialTrace, "name" | "kind">;
  /** The run's own status, which its trace is shown with. */
  runStatus: Transcript["status"] | undefined;
  children: (transcript: Transcript) => ReactNode;
}) {
  const isTrajectory = row.kind === "agent-trajectory";
  const prepared = usePreparedDisplay(trialId, devUserId, isTrajectory, row.name);
  const legacyTrajectory = prepared.canUseLegacyFallback;
  const content = useQuery({
    queryKey: ["trial", trialId, "trace", row.name, devUserId],
    queryFn: ({ signal }) => fetchTrialTrace(trialId, row.name, signal),
    enabled: !isTrajectory || legacyTrajectory,
    // A whole trace leaves memory once it is closed; reopening reads it again.
    gcTime: 0,
  });
  const parsedTranscript = useMemo(() => {
    const trajectory = isTrajectory && !legacyTrajectory
      ? prepared.trajectory
      : content.data ? parseRecordedTrajectoryText(content.data.text) : null;
    if (!trajectory) return null;
    const status = runStatus === "queued" ? "running" : (runStatus ?? "complete");
    const incompletePrepared = isTrajectory && !legacyTrajectory && prepared.hasMore;
    const projected = transcriptFromAtif(
      trialId,
      trajectory,
      incompletePrepared ? "running" : status,
      undefined,
      { sourceComplete: !incompletePrepared },
    );
    return { ...projected, status };
  }, [content.data, runStatus, trialId, isTrajectory, legacyTrajectory, prepared.trajectory, prepared.hasMore]);

  if (parsedTranscript) {
    return (
      <TranscriptReadContext.Provider value={isTrajectory && !legacyTrajectory ? prepared.state : undefined}>
        {children(parsedTranscript)}
      </TranscriptReadContext.Provider>
    );
  }
  if (isTrajectory && !legacyTrajectory) return <TranscriptReadStatus state={prepared.state} />;
  return (
    <pre className="mx-3 mb-2.5 max-h-[50vh] overflow-auto whitespace-pre-wrap break-words rounded-[var(--radius)] border border-border bg-panel px-3 py-2.5 font-mono text-[11px] leading-[1.55] text-muted">
      {content.isPending
        ? "loading…"
        : content.error
          ? `Failed to read ${row.name}: ${(content.error as Error).message}`
          : (content.data?.text ?? "This file is no longer on disk.")}
    </pre>
  );
}
