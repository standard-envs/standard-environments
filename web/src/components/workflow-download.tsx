"use client";

import { useState, type ReactNode } from "react";

import { RowMenu } from "@/components/ui/row-menu";
import { fetchWorkflowArchive, type TraceFolder } from "@/data/traces-client";
import { saveBlob } from "@/lib/download";

/** One workflow's download: whether it runs, why the last one failed, and what starts it. */
export interface WorkflowDownload {
  readonly running: boolean;
  readonly error: string | null;
  readonly start: () => Promise<void>;
}

/** Export a workflow as one .zip, saved under its name. */
export function useWorkflowDownload(folder: TraceFolder): WorkflowDownload {
  return useZipDownload(folder.name, () => fetchWorkflowArchive(folder.folder_id));
}

/** Download the zip that *read* fetches, saved as *name* only once all of it is here. */
export function useZipDownload(name: string, read: () => Promise<Blob>): WorkflowDownload {
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);

  /** Fetch the zip, then save it. */
  async function start(): Promise<void> {
    setRunning(true);
    setError(null);
    try {
      saveBlob(`${name}.zip`, await read());
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "The download failed.");
    } finally {
      setRunning(false);
    }
  }

  return { running, error, start };
}

/** Header actions group with Export workflow (.zip) inside the workflow's `⋯` menu.
 * Progress and any download failure show on a line beneath the group. */
export function WorkflowExportMenu({
  folder,
  children,
}: {
  readonly folder: TraceFolder;
  readonly children: ReactNode;
}) {
  const download = useWorkflowDownload(folder);
  return (
    <>
      <div className="ml-auto flex flex-wrap items-center gap-2">
        {children}
        <RowMenu
          label={`Actions for ${folder.name}`}
          items={[
            {
              label: "Export workflow (.zip)",
              disabled: download.running,
              onSelect: () => void download.start(),
            },
          ]}
        />
      </div>
      {download.running ? (
        <p role="status" className="w-full font-mono text-[11px] text-muted">
          Downloading…
        </p>
      ) : null}
      {download.error ? (
        <p role="alert" className="w-full font-mono text-[11.5px] text-err">
          {download.error}
        </p>
      ) : null}
    </>
  );
}
