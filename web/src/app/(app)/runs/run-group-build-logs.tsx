"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { FilePreview, formatBytes, leafName } from "@/components/run-folder";
import { Button } from "@/components/ui/button";
import {
  fetchTrialBuildLogs,
  fetchTrialFileDownload,
  type TrialBuildLog,
} from "@/data/trial-stream";
import { saveBlob } from "@/lib/download";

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
  const [download, setDownload] = useState<"idle" | "busy" | "failed">("idle");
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
        <Button
          size="sm"
          aria-label={`Download ${name}`}
          disabled={download === "busy"}
          onClick={async () => {
            setDownload("busy");
            try {
              const file = await fetchTrialFileDownload(trialId, log.path, phase);
              saveBlob(file.filename, file.blob);
              setDownload("idle");
            } catch {
              setDownload("failed");
            }
          }}
        >
          {download === "busy" ? "Downloading…" : "Download"}
        </Button>
        {download === "failed" ? (
          <span role="alert" className="text-err">
            Download failed
          </span>
        ) : null}
      </div>
      {shown ? (
        <FilePreview trialId={trialId} devUserId={devUserId} path={log.path} phase={phase} />
      ) : null}
    </div>
  );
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
      {!shown ? null : logs.isPending ? (
        <span className="text-faint">Loading build logs…</span>
      ) : logs.isError ? (
        <span role="alert" className="text-err">
          Failed to list build logs: {(logs.error as Error).message}
        </span>
      ) : logs.data.length === 0 ? (
        <span className="text-faint">This run kept no build log.</span>
      ) : (
        logs.data.map((log) => (
          <BuildLogRow
            key={`${log.phase ?? "run"}:${log.path}`}
            trialId={trialId}
            devUserId={devUserId}
            log={log}
          />
        ))
      )}
    </div>
  );
}
