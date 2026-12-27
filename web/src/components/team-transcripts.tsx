"use client";

import { queryOptions, useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";

import { DownloadTrace } from "@/components/download-trace";
import { TraceBody } from "@/components/trace-body";
import { Button } from "@/components/ui/button";
import type { Transcript } from "@/contracts";
import { workbenchLayout } from "@/data/layouts";
import { fetchTrialTraces, tracesQueryKey } from "@/data/trial-stream";
import { seatTraces } from "@/lib/team-run";
import { cn } from "@/lib/utils";
import { ModuleInstance } from "@/modules/host";
import type { ModuleCapabilities } from "@/modules/types";

/** The task page's own transcript viewer, so an agent of a team reads as a run with one agent does. */
const VIEWER = workbenchLayout.slots.run!.instances.find((instance) => instance.moduleId === "transcript-viewer")!;

/** The list a team's agent buttons are drawn from, which also names the task's log. */
export function teamTracesQuery(trialId: string, devUserId: string) {
  return queryOptions({
    queryKey: tracesQueryKey(trialId, devUserId, false),
    queryFn: () => fetchTrialTraces(trialId, { outputs: false }),
  });
}

/** A team run's agents, one button each, and the chosen one's transcript, the only one that is read. */
export function TeamTranscripts({ trialId, devUserId, runStatus, capabilities, autoSelect = true }: {
  trialId: string;
  devUserId: string;
  runStatus: Transcript["status"] | undefined;
  capabilities: ModuleCapabilities;
  /** Open the first agent automatically; false waits for an explicit click. */
  autoSelect?: boolean;
}) {
  const traces = useQuery(teamTracesQuery(trialId, devUserId));
  const scope = `${trialId}:${devUserId}`;
  const [selection, setSelection] = useState<{ scope: string; name: string } | null>(null);
  const chosen = selection?.scope === scope ? selection.name : null;
  const seats = useMemo(() => seatTraces(traces.data ?? []), [traces.data]);
  const shown = seats.find((seat) => seat.row.name === chosen) ?? (autoSelect ? seats[0] : undefined);

  if (traces.isPending) return <p role="status" className="p-3 text-xs text-muted">Loading transcripts…</p>;
  if (traces.error && !traces.data) {
    return (
      <p role="alert" className="p-3 text-xs text-err">
        Failed to load transcripts: {traces.error.message}{" "}
        <button type="button" className="text-accent underline" onClick={() => void traces.refetch()}>Retry</button>
      </p>
    );
  }
  if (seats.length === 0) return null;
  return (
    <>
      {autoSelect ? <h3 className="section-label px-3 pt-3">Agent transcripts</h3> : null}
      <div className="flex items-center gap-2 border-b border-border-soft px-3 py-2">
        <div role="group" aria-label="Show the transcript of" className="flex flex-1 flex-wrap items-center gap-1">
          {seats.map(({ row, label }) => (
            <Button
              key={row.name}
              size="sm"
              variant="ghost"
              aria-pressed={row === shown?.row}
              className={cn(row === shown?.row && "border-accent bg-accent-dim text-accent")}
              onClick={() => setSelection({ scope, name: row.name })}
            >
              {label}
            </Button>
          ))}
        </div>
        {shown ? <DownloadTrace key={shown.row.name} trialId={trialId} name={shown.row.name} label="download" /> : null}
      </div>
      {shown ? (
        <TraceBody key={shown.row.name} trialId={trialId} devUserId={devUserId} row={shown.row} runStatus={runStatus}>
          {(transcript) => (
            <ModuleInstance instance={VIEWER} resources={{ transcript }} actions={{}} capabilities={capabilities} />
          )}
        </TraceBody>
      ) : null}
    </>
  );
}
