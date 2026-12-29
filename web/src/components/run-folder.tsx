"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { ApiRequestError } from "@/data/client";
import type { Transcript } from "@/contracts";
import {
  fetchRunFolderDownload,
  fetchTrialFile,
  fetchTrialFileDownload,
  fetchTrialFiles,
  type RunFolderPhase,
  type TrialFile,
  type TrialFileListing,
} from "@/data/trial-stream";
import { Button } from "@/components/ui/button";
import { saveBlob } from "@/lib/download";

/** The run folder is the submitter's and an admin's only: a redacted viewer's
 *  request is a deliberate 404, which must not read as "no files" (PR 445 C5). */
export function shouldOfferRunFolder(
  apiTrial: boolean,
  transcript: Pick<Transcript, "canAnalyze"> | undefined,
): boolean {
  return apiTrial && transcript !== undefined && transcript.canAnalyze !== false;
}

/** #2281: the agent-tree folder a regraded trial came from, where its build log sits. */
export function shouldOfferAgentPhaseFolder(
  apiTrial: boolean,
  transcript: Pick<Transcript, "canAnalyze" | "agentPhaseFolder"> | undefined,
): boolean {
  return shouldOfferRunFolder(apiTrial, transcript) && transcript?.agentPhaseFolder === true;
}

/** The tree a run-folder cache key names: *phase*, or `run` for the trial's own folder. */
function treeKey(phase?: RunFolderPhase): string {
  return phase ?? "run";
}

/** The cache key of one run-folder listing, kept apart per tree *phase* and viewer. */
export function runFolderQueryKey(
  trialId: string,
  devUserId: string,
  directory: string | null,
  phase?: RunFolderPhase,
) {
  return ["trial", trialId, "files", treeKey(phase), directory, devUserId] as const;
}

/** The last segment of a run-folder path. */
export function leafName(path: string): string {
  const cut = path.lastIndexOf("/");
  return cut < 0 ? path : path.slice(cut + 1);
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/** Past this nesting, input or result length, indenting costs more than it helps: the text stays raw. */
const MAX_JSON_DEPTH = 64;
const MAX_JSON_INPUT_CHARS = 1024 * 1024;
const MAX_INDENTED_CHARS = 8 * 1024 * 1024;

/** Valid JSON text indented by two spaces: strings are decoded as `JSON.stringify` shows them,
 * every other token is kept as written. Throws a RangeError past either limit above. */
function indentJson(text: string): string {
  const out: string[] = [];
  let pending: string[] = [];
  let depth = 0;
  let size = 0;
  /** Appends *parts* to the result, refusing one that outgrows the length limit; small
   * pieces are joined in batches so the pieces held at once stay few (Codex, PR 772). */
  const emit = (...parts: string[]) => {
    for (const part of parts) size += part.length;
    if (size > MAX_INDENTED_CHARS) throw new RangeError("indented JSON is too long");
    pending.push(...parts);
    if (pending.length >= 4096) {
      out.push(pending.join(""));
      pending = [];
    }
  };
  /** A line break indented to the current depth. */
  const line = () => `\n${"  ".repeat(depth)}`;
  /** The index of the first character at or after *from* that is not white space. */
  const skipSpace = (from: number) => {
    let at = from;
    while (/\s/.test(text[at] ?? "")) at += 1;
    return at;
  };
  for (let at = skipSpace(0); at < text.length; at = skipSpace(at + 1)) {
    const char = text[at];
    if (char === '"') {
      let end = at + 1;
      while (text[end] !== '"') end += text[end] === "\\" ? 2 : 1;
      emit(JSON.stringify(JSON.parse(text.slice(at, end + 1))));
      at = end;
    } else if (char === "{" || char === "[") {
      const next = skipSpace(at + 1);
      if (text[next] === "}" || text[next] === "]") {
        emit(char, text[next]);
        at = next;
      } else {
        depth += 1;
        if (depth > MAX_JSON_DEPTH) throw new RangeError("JSON is nested too deeply");
        emit(char, line());
      }
    } else if (char === "}" || char === "]") {
      depth -= 1;
      emit(line(), char);
    } else if (char === ",") {
      emit(char, line());
    } else if (char === ":") {
      emit(": ");
    } else {
      emit(char);
    }
  }
  return out.join("") + pending.join("");
}

/** JSON reads better indented; anything that does not parse stays as written. */
export function readable(text: string, mediaType: string, truncated: boolean): string {
  if (truncated || mediaType !== "application/json" || text.length > MAX_JSON_INPUT_CHARS) {
    return text;
  }
  try {
    JSON.parse(text);
    return indentJson(text);
  } catch {
    return text;
  }
}

/** A button that saves one scrubbed file or folder; a failure is announced beside it. */
export function Download({
  label,
  ariaLabel,
  fetchFile,
}: {
  label: string;
  ariaLabel?: string;
  fetchFile: () => Promise<{ readonly filename: string; readonly blob: Blob }>;
}) {
  const [state, setState] = useState<"idle" | "busy" | "failed">("idle");
  const [error, setError] = useState<string | null>(null);
  return (
    <>
      <Button
        size="sm"
        aria-label={ariaLabel}
        disabled={state === "busy"}
        onClick={async () => {
          setState("busy");
          setError(null);
          try {
            const file = await fetchFile();
            saveBlob(file.filename, file.blob);
            setState("idle");
          } catch (cause) {
            // Review (2026-11-18), shown invalid: CLAUDE.md has no "log errors" rule, and
            // the alert beside the button reports the failure.
            setError(
              cause instanceof ApiRequestError && cause.status === 402
                ? cause.message
                : null,
            );
            setState("failed");
          }
        }}
      >
        {state === "busy" ? "downloading…" : label}
      </Button>
      {state === "failed" ? (
        <span role="alert" className="text-xs text-err">
          <CreditRefusalText text={error ?? "Download failed"} />
        </span>
      ) : null}
    </>
  );
}

/** One run-folder file's scrubbed text, fetched when shown; JSON reads indented. */
export function FilePreview({
  trialId,
  devUserId,
  path,
  phase,
}: {
  trialId: string;
  devUserId: string;
  path: string;
  phase?: RunFolderPhase;
}) {
  const content = useQuery({
    queryKey: ["trial", trialId, "file", treeKey(phase), path, devUserId],
    queryFn: () => fetchTrialFile(trialId, path, phase),
  });
  return (
    <div className="mx-3 mb-2.5 max-h-[60vh] overflow-auto border-l border-border bg-panel px-3 py-2.5">
      {content.isPending ? (
        <p className="font-mono text-[11px] text-faint">loading…</p>
      ) : content.error ? (
        <p role="alert" className="font-mono text-[11px] text-err">
          Failed to read {path}: {(content.error as Error).message}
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

/** The mark in place of a download: "not served", or with *here* the Outputs tab's
 *  "no download here". */
export function NotServed({ here = false }: { here?: boolean }) {
  return (
    <span
      title={here ? undefined : "The site cannot check this file, so it is not served."}
      className="font-mono text-[10.5px] uppercase tracking-wide text-faint"
    >
      {here ? "no download here" : "not served"}
    </span>
  );
}

/** One file row: previewable names open, unservable ones say why not. */
export function FileRow({
  trialId,
  devUserId,
  file,
  indent,
  phase,
  label,
}: {
  trialId: string;
  devUserId: string;
  file: TrialFile;
  indent: number;
  phase?: RunFolderPhase;
  /** Shown in place of the file's own name. */
  label?: string;
}) {
  const [open, setOpen] = useState(false);
  const name = label ?? leafName(file.path);
  return (
    <div>
      <div
        style={{ paddingLeft: `${12 + indent * 14}px` }}
        className="flex items-baseline gap-2.5 py-1.5 pr-3 hover:bg-elev"
      >
        {file.previewable ? (
          <button
            type="button"
            aria-expanded={open}
            onClick={() => setOpen((value) => !value)}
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
            fetchFile={() => fetchTrialFileDownload(trialId, file.path, phase)}
          />
        ) : (
          <NotServed />
        )}
      </div>
      {open ? (
        <FilePreview trialId={trialId} devUserId={devUserId} path={file.path} phase={phase} />
      ) : null}
    </div>
  );
}

/** 452: one directory's own rows; a child directory is fetched when expanded. */
function Entries({
  trialId,
  devUserId,
  listing,
  depth,
  phase,
}: {
  trialId: string;
  devUserId: string;
  listing: TrialFileListing;
  depth: number;
  phase?: RunFolderPhase;
}) {
  const [expanded, setExpanded] = useState<readonly string[]>([]);
  return (
    <>
      {listing.directories.map((directory) => {
        const open = expanded.includes(directory);
        return (
          <div key={directory}>
            <button
              type="button"
              aria-expanded={open}
              onClick={() =>
                setExpanded((value) =>
                  open ? value.filter((item) => item !== directory) : [...value, directory],
                )
              }
              style={{ paddingLeft: `${12 + depth * 14}px` }}
              className="flex w-full items-baseline gap-1.5 py-1.5 pr-3 text-left font-mono text-[12px] hover:bg-elev"
            >
              <span aria-hidden className="text-faint">
                {open ? "\u25be" : "\u25b8"}
              </span>
              {leafName(directory)}/
            </button>
            {open ? (
              <Directory
                trialId={trialId}
                devUserId={devUserId}
                directory={directory}
                depth={depth + 1}
                phase={phase}
              />
            ) : null}
          </div>
        );
      })}
      {listing.files.map((file) => (
        <FileRow
          key={file.path}
          trialId={trialId}
          devUserId={devUserId}
          file={file}
          indent={depth}
          phase={phase}
        />
      ))}
    </>
  );
}

/** One listed directory of the run folder or, with *phase*, of the agent tree's folder. */
function Directory({
  trialId,
  devUserId,
  directory,
  depth,
  phase,
}: {
  trialId: string;
  devUserId: string;
  directory: string;
  depth: number;
  phase?: RunFolderPhase;
}) {
  const listing = useQuery({
    queryKey: runFolderQueryKey(trialId, devUserId, directory, phase),
    queryFn: () => fetchTrialFiles(trialId, directory, phase),
  });
  const indent = { paddingLeft: `${12 + depth * 14}px` };
  if (listing.isPending) {
    return (
      <p style={indent} className="py-1.5 font-mono text-[11px] text-faint">
        loading…
      </p>
    );
  }
  if (listing.isError) {
    return (
      <p role="alert" style={indent} className="py-1.5 font-mono text-[11px] text-err">
        Failed to load {directory}: {(listing.error as Error).message}
      </p>
    );
  }
  return (
    <>
      {listing.data.truncated ? (
        <p style={indent} className="py-1 font-mono text-[10.5px] text-warn">
          Not every file in this directory is listed.
        </p>
      ) : null}
      <Entries
        trialId={trialId}
        devUserId={devUserId}
        listing={listing.data}
        depth={depth}
        phase={phase}
      />
    </>
  );
}

/** 451/452: the run folder, opened one directory at a time; #2281: with *phase*
 *  `agent`, the agent-tree folder a regraded trial came from. */
export function RunFolder({
  trialId,
  devUserId,
  defaultShown = false,
  phase,
}: {
  trialId: string;
  devUserId: string;
  /** True where the folder already sits behind a tab the reader chose. */
  defaultShown?: boolean;
  phase?: RunFolderPhase;
}) {
  // Fetched only once opened, and only the root directory (452).
  const [shown, setShown] = useState(defaultShown);
  const listing = useQuery({
    queryKey: runFolderQueryKey(trialId, devUserId, "", phase),
    queryFn: () => fetchTrialFiles(trialId, "", phase),
    enabled: shown,
  });
  const title = phase ? `${phase} phase folder` : "run folder";
  const root = listing.data;
  const populated = Boolean(root && (root.files.length || root.directories.length));

  const header = (
    <div className="flex items-center gap-2 px-3 py-2.5">
      <h3 className="section-label">{title}</h3>
      <div className="flex-1" />
      {/* Offered before the folder is opened; hidden only once it is known empty. */}
      {populated || !root || root.truncated ? (
        <Download
          label="download folder"
          fetchFile={() => fetchRunFolderDownload(trialId, phase)}
        />
      ) : null}
      <Button size="sm" aria-expanded={shown} onClick={() => setShown((value) => !value)}>
        {shown ? "hide" : "show"} {title}
      </Button>
    </div>
  );
  if (!shown) return <section className="border-b border-border">{header}</section>;
  return (
    <section className="border-b border-border">
      {header}
      {listing.isPending ? (
        <p className="p-3 font-mono text-[11.5px] text-faint">loading {title}…</p>
      ) : listing.isError ? (
        <p role="alert" className="p-3 font-mono text-[11.5px] text-err">
          Failed to load the {title}: {(listing.error as Error).message}
        </p>
      ) : root?.unavailable && phase ? (
        <p role="alert" className="p-3 font-mono text-[11.5px] text-warn">
          This trial&apos;s {title} is unavailable in storage.
        </p>
      ) : !populated && !root?.truncated ? (
        <p className="p-3 text-[12px] text-faint">
          {phase
            ? `This trial's ${title} left no retained files.`
            : "This run left no retained files."}
        </p>
      ) : null}
      {root?.truncated ? (
        <p className="px-3 pb-2 font-mono text-[10.5px] text-warn">
          This folder holds more files than are listed; the archive names the cut.
        </p>
      ) : null}
      {root ? (
        <Entries
          trialId={trialId}
          devUserId={devUserId}
          listing={root}
          depth={0}
          phase={phase}
        />
      ) : null}
    </section>
  );
}
