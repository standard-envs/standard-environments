"use client";

import { useQuery, type UseQueryResult } from "@tanstack/react-query";
import { useState } from "react";

import { Download, FilePreview, formatBytes, leafName } from "@/components/run-folder";
import { Button } from "@/components/ui/button";
import {
  fetchTrialBuildLogs,
  fetchTrialFileDownload,
  type TrialBuildLog,
} from "@/data/trial-stream";

/** #2281: one build log, viewed in place or saved whole and scrubbed. */
function BuildLogRow({
  trialId,
  devUserId,
  log,
}: {
  trialId: string;
  devUserId: string;
  log: TrialBuildLog;
}) {
  const [shown, setShown] = useState(false);
  const phase = log.phase ?? undefined;
  const name = leafName(log.path);
  return (
    <div className="grid gap-1">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-mono text-text">{name}</span>
        <span className="font-mono text-faint">{formatBytes(log.sizeBytes)}</span>
        <Button
          size="sm"
          aria-expanded={shown}
          aria-label={`${shown ? "Hide" : "View"} ${name}`}
          onClick={() => setShown((value) => !value)}
        >
          {shown ? "Hide" : "View"}
        </Button>
        <Download
          label="Download"
          ariaLabel={`Download ${name}`}
          fetchFile={() => fetchTrialFileDownload(trialId, log.path, phase)}
        />
      </div>
      {shown ? (
        <FilePreview trialId={trialId} devUserId={devUserId} path={log.path} phase={phase} />
      ) : null}
    </div>
  );
}

/** The listing's state: loading, its error, no log, or one row per log. */
function BuildLogList({
  logs,
  trialId,
  devUserId,
}: {
  logs: UseQueryResult<readonly TrialBuildLog[]>;
  trialId: string;
  devUserId: string;
}) {
  if (logs.isPending) {
    return <span className="text-faint">Loading build logs…</span>;
  }
  if (logs.isError) {
    return (
      <span role="alert" className="text-err">
        Failed to list build logs: {logs.error.message}
      </span>
    );
  }
  if (logs.data.length === 0) {
    return <span className="text-faint">This run kept no build log.</span>;
  }
  return logs.data.map((log) => (
    <BuildLogRow
      key={`${log.phase ?? "run"}:${log.path}`}
      trialId={trialId}
      devUserId={devUserId}
      log={log}
    />
  ));
}

/** #2281: the image build logs the failed trial left, listed once the button is pressed. */
export function RunGroupBuildLogs({
  trialId,
  devUserId,
}: {
  trialId: string;
  devUserId: string;
}) {
  const [shown, setShown] = useState(false);
  const logs = useQuery({
    queryKey: ["trial", trialId, "build-logs", devUserId],
    queryFn: () => fetchTrialBuildLogs(trialId),
    enabled: shown,
  });
  return (
    <div className="grid gap-1.5">
      <div>
        <Button size="sm" aria-expanded={shown} onClick={() => setShown((value) => !value)}>
          {shown ? "Hide build log" : "Build log"}
        </Button>
      </div>
      {shown ? <BuildLogList logs={logs} trialId={trialId} devUserId={devUserId} /> : null}
    </div>
  );
}
