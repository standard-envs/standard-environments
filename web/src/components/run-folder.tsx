"use client";

import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";

import {
  fetchRunFolderDownload,
  fetchTrialFile,
  fetchTrialFileDownload,
  fetchTrialFiles,
  type TrialFile,
} from "@/data/trial-stream";
import { saveBlob } from "@/lib/download";
import { cn } from "@/lib/utils";

export function runFolderQueryKey(trialId: string, devUserId: string) {
  return ["trial", trialId, "files", devUserId] as const;
}

/** Files grouped by their directory, directories in path order, root first. */
export function groupByDirectory(
  files: readonly TrialFile[],
): readonly { readonly directory: string; readonly files: readonly TrialFile[] }[] {
  const groups = new Map<string, TrialFile[]>();
  for (const file of files) {
    const cut = file.path.lastIndexOf("/");
    const directory = cut < 0 ? "" : file.path.slice(0, cut);
    const bucket = groups.get(directory);
    if (bucket) bucket.push(file);
    else groups.set(directory, [file]);
  }
  return [...groups.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([directory, grouped]) => ({ directory, files: grouped }));
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/** JSON reads better indented; anything that does not parse stays as written. */
export function readable(text: string, mediaType: string, truncated: boolean): string {
  if (truncated || mediaType !== "application/json") return text;
  try {
    return JSON.stringify(JSON.parse(text), null, 2);
  } catch {
    return text;
  }
}

function Download({
  label,
  fetchFile,
}: {
  label: string;
  fetchFile: () => Promise<{ readonly filename: string; readonly blob: Blob }>;
}) {
  const [state, setState] = useState<"idle" | "busy" | "failed">("idle");
  return (
    <button
      type="button"
      disabled={state === "busy"}
      onClick={async () => {
        setState("busy");
        try {
          const file = await fetchFile();
          saveBlob(file.filename, file.blob);
          setState("idle");
        } catch {
          setState("failed");
        }
      }}
      className={cn(
        "font-mono text-[10.5px] uppercase tracking-wide",
        state === "failed" ? "text-err" : "text-faint hover:text-muted",
      )}
    >
      {state === "busy" ? "downloading…" : state === "failed" ? "failed" : label}
    </button>
  );
}

function FilePreview({
  trialId,
  devUserId,
  file,
}: {
  trialId: string;
  devUserId: string;
  file: TrialFile;
}) {
  const content = useQuery({
    queryKey: ["trial", trialId, "file", file.path, devUserId],
    queryFn: () => fetchTrialFile(trialId, file.path),
  });
  return (
    <div className="mx-3 mb-2.5 max-h-[60vh] overflow-auto border-l border-border bg-panel px-3 py-2.5">
      {content.isPending ? (
        <p className="font-mono text-[11px] text-faint">loading…</p>
      ) : content.error ? (
        <p role="alert" className="font-mono text-[11px] text-err">
          Failed to read {file.path}: {(content.error as Error).message}
        </p>
      ) : content.data ? (
        <>
          {content.data.truncated ? (
            <p className="mb-2 font-mono text-[10.5px] text-faint">
              Showing the last 4 MB. Download for the complete file.
            </p>
          ) : null}
          <pre className="whitespace-pre-wrap break-words font-mono text-[11.5px] leading-relaxed">
            {readable(content.data.text, content.data.mediaType, content.data.truncated)}
          </pre>
        </>
      ) : (
        <p className="text-[12px] text-faint">This file is no longer available.</p>
      )}
    </div>
  );
}

/** 451: the whole run folder, previewable and downloadable file by file or at once. */
export function RunFolder({
  trialId,
  devUserId,
  defaultShown = false,
}: {
  trialId: string;
  devUserId: string;
  /** True where the folder already sits behind a tab the reader chose. */
  defaultShown?: boolean;
}) {
  // Fetched only once opened: a listing opens every retained file (ce-code-review #6).
  const [shown, setShown] = useState(defaultShown);
  const listing = useQuery({
    queryKey: runFolderQueryKey(trialId, devUserId),
    queryFn: () => fetchTrialFiles(trialId),
    enabled: shown,
  });
  const [open, setOpen] = useState<string | null>(null);
  const files = listing.data?.files;
  const groups = useMemo(() => groupByDirectory(files ?? []), [files]);

  const header = (
    <div className="flex items-center gap-2 px-3 py-2.5">
      <h3 className="section-label">run folder</h3>
      {files ? (
        <span className="font-mono text-[10.5px] text-faint">{files.length} files</span>
      ) : null}
      <div className="flex-1" />
      {files && files.length > 0 ? (
        <Download
          label="download folder"
          fetchFile={() => fetchRunFolderDownload(trialId)}
        />
      ) : null}
      <button
        type="button"
        aria-expanded={shown}
        onClick={() => setShown((value) => !value)}
        className="font-mono text-[10.5px] uppercase tracking-wide text-faint hover:text-muted"
      >
        {shown ? "hide" : "show"} run folder
      </button>
    </div>
  );
  if (!shown) return <section className="border-b border-border">{header}</section>;
  return (
    <section className="border-b border-border">
      {header}
      {listing.isPending ? (
        <p className="p-3 font-mono text-[11.5px] text-faint">loading run folder…</p>
      ) : listing.isError ? (
        <p role="alert" className="p-3 font-mono text-[11.5px] text-err">
          Failed to load the run folder: {(listing.error as Error).message}
        </p>
      ) : groups.length === 0 ? (
        <p className="p-3 text-[12px] text-faint">This run left no retained files.</p>
      ) : null}
      {listing.data?.truncated ? (
        <p className="px-3 pb-2 font-mono text-[10.5px] text-warn">
          This folder holds more files than are listed; the archive names the cut.
        </p>
      ) : null}
      {groups.map(({ directory, files: grouped }) => (
        <div key={directory} className="border-t border-border-soft">
          <p className="px-3 pt-2 font-mono text-[10.5px] text-faint">{directory || "."}/</p>
          {grouped.map((file) => {
            const name = file.path.slice(directory ? directory.length + 1 : 0);
            const selected = open === file.path;
            return (
              <div key={file.path}>
                <div className="flex items-baseline gap-2.5 px-3 py-1.5 hover:bg-elev">
                  {file.previewable ? (
                    <button
                      type="button"
                      aria-expanded={selected}
                      onClick={() => setOpen(selected ? null : file.path)}
                      className="min-w-0 flex-1 truncate text-left font-mono text-[12px]"
                    >
                      {name}
                    </button>
                  ) : (
                    <span className="min-w-0 flex-1 truncate font-mono text-[12px] text-muted">
                      {name}
                    </span>
                  )}
                  <span className="font-mono text-[10.5px] text-faint">
                    {formatBytes(file.sizeBytes)}
                  </span>
                  {file.downloadable ? (
                    <Download
                      label="download"
                      fetchFile={() => fetchTrialFileDownload(trialId, file.path)}
                    />
                  ) : (
                    <span
                      title="A binary this large cannot be scrubbed, so it is not served."
                      className="font-mono text-[10.5px] uppercase tracking-wide text-faint"
                    >
                      too large
                    </span>
                  )}
                </div>
                {selected ? (
                  <FilePreview trialId={trialId} devUserId={devUserId} file={file} />
                ) : null}
              </div>
            );
          })}
        </div>
      ))}
    </section>
  );
}
