"use client";

import { useQuery } from "@tanstack/react-query";
import { ChevronRight } from "lucide-react";
import { useState } from "react";

import { selectSourcePath, SourceBrowser } from "@/components/source-browser";
import { Failure } from "@/components/workflow-refinement";
import { fetchTaskFile, fetchTaskFiles, refinementKeys, type TaskFile } from "@/data/refinement-client";
import { saveBlob } from "@/lib/download";
import { cn } from "@/lib/utils";

/** Why a task has no file to open, in the service's words. */
export const NO_FILES: Readonly<Record<string, string>> = {
  still_running: "The eval has yet to end and save its files.",
  files_lost: "The eval's files are no longer kept.",
  withheld: "This task's files are withheld.",
};

const TEST_FILE_PATTERN = /(^|\/)(tests?\/|test_[^/]+$|[^/]+_test\.[^/]+$|[^/]+\.test\.[^/]+$)/i;
/** Preferred test entrypoints for original task files. */
export const TEST_ENTRYPOINTS = ["tests/test.sh", "tests/test_outputs.py"] as const;
/** Preferred instruction entrypoints for original task files. */
export const DEFAULT_ENTRYPOINTS = ["instruction.md"] as const;

/** Return whether *path* is a task test file. */
export function isTestFile(path: string): boolean {
  return TEST_FILE_PATTERN.test(path);
}

/** Explain why a task currently has no listed files. */
export function missingFilesMessage(missing: string | null): string {
  return (missing !== null && NO_FILES[missing]) || "No files.";
}

/** Which task's files, of whose eval. */
interface Of {
  readonly userId: string;
  readonly evalId: string;
  readonly taskId: string;
}

/** One listed file of an eval task, with optional pre-known flags from library detail. */
export interface TaskFileEntry {
  readonly path: string;
  readonly size: number;
  readonly binary?: boolean;
  readonly truncated?: boolean;
  readonly withheld?: boolean;
}

/** A task's files, read once opened. */
export function TaskFiles(of: Of) {
  const [open, setOpen] = useState(false);
  return (
    <div className="space-y-1 text-[12px]">
      <button type="button" aria-expanded={open} className="inline-flex items-baseline gap-1" onClick={() => setOpen(!open)}>
        <ChevronRight aria-hidden className={cn("size-3 self-center text-faint", open && "rotate-90")} />
        Files
      </button>
      {open ? <FileList {...of} /> : null}
    </div>
  );
}

/** The task's file names, or why there is none. */
function FileList(of: Of) {
  const list = useQuery({
    // Under the eval's key, so the end of the eval reads it again.
    queryKey: [...refinementKeys.eval(of.userId, of.evalId), "files", of.taskId],
    queryFn: ({ signal }) => fetchTaskFiles(of.evalId, of.taskId, signal),
  });
  if (!list.data) {
    return list.isError ? (
      <Failure text="Could not load the files." onRetry={() => void list.refetch()} />
    ) : (
      <p role="status" className="text-faint">Loading files…</p>
    );
  }
  return <TaskFilesBrowser {...of} files={list.data.files} missing={list.data.missing} />;
}

/** Custom file query key, reader, retry policy, and entrypoint priority bundled as one source contract. */
export interface TaskFileSource {
  readonly fileQueryKey: (path: string) => readonly unknown[];
  readonly readFile: (path: string, signal?: AbortSignal) => Promise<TaskFile>;
  readonly retry?: (count: number, error: Error) => boolean;
  readonly defaultEntrypoints?: readonly string[];
  readonly testEntrypoints?: readonly string[];
}

/** Browse a task's listed files with an All files / Tests filter and safe text preview. */
export function TaskFilesBrowser({
  userId,
  evalId,
  taskId,
  files,
  missing = null,
  fileSource,
  revisionKey,
}: Of & {
  readonly files: readonly TaskFileEntry[];
  readonly missing?: string | null;
  readonly fileSource?: TaskFileSource;
  readonly revisionKey?: string;
}) {
  const [view, setView] = useState<"all" | "tests">("all");
  if (files.length === 0) return <p className="text-muted">{missingFilesMessage(missing)}</p>;
  const testFiles = files.filter((file) => isTestFile(file.path));
  const visible = view === "tests" ? testFiles : files;
  return (
    <div className="space-y-2 text-[12px]">
      <div role="group" aria-label="File view" className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          aria-pressed={view === "all"}
          className={cn("button-secondary", view === "all" && "border-accent/60 bg-accent-dim text-accent")}
          onClick={() => setView("all")}
        >
          {`All files (${files.length})`}
        </button>
        <button
          type="button"
          aria-pressed={view === "tests"}
          className={cn("button-secondary", view === "tests" && "border-accent/60 bg-accent-dim text-accent")}
          onClick={() => setView("tests")}
        >
          {`Tests (${testFiles.length})`}
        </button>
      </div>
      {visible.length === 0 ? (
        <p className="rounded-lg border border-border px-4 py-3 text-muted">No test files in this task.</p>
      ) : (
        <Files
          key={`${view}:${revisionKey ?? ""}`}
          userId={userId}
          evalId={evalId}
          taskId={taskId}
          files={visible}
          testsOnly={view === "tests"}
          fileSource={fileSource}
        />
      )}
    </div>
  );
}

/** Choose default preview entrypoints for the active file filter and source. */
function entrypointsFor(
  paths: readonly string[],
  testsOnly: boolean,
  fileSource?: TaskFileSource,
): string[] {
  const candidates = testsOnly
    ? (fileSource?.testEntrypoints ?? TEST_ENTRYPOINTS)
    : (fileSource?.defaultEntrypoints ?? DEFAULT_ENTRYPOINTS);
  return candidates.filter((candidate) => paths.includes(candidate));
}

/** The files beside the text of the one that is open, which is saved only when it was read whole. */
function Files({
  userId,
  evalId,
  taskId,
  files,
  testsOnly,
  fileSource,
}: Of & {
  readonly files: readonly TaskFileEntry[];
  readonly testsOnly: boolean;
  readonly fileSource?: TaskFileSource;
}) {
  const [selected, setSelected] = useState<string | null>(null);
  const [copied, setCopied] = useState<string | null>(null);
  const paths = files.map((file) => file.path);
  const tree = {
    paths,
    sizes: Object.fromEntries(files.map((file) => [file.path, file.size])),
    entrypoints: entrypointsFor(paths, testsOnly, fileSource),
  };
  const path = selectSourcePath(tree, selected) as string;
  const entry = files.find((file) => file.path === path);
  const knownBinary = entry?.binary === true;
  const knownWithheld = entry?.withheld === true;
  // Review note: the app's one retry stays for eval task files because this view has no Retry button
  // of its own and a gone file only repeats its 404; committed-eval callers pass their own retry guard.
  const file = useQuery({
    queryKey: fileSource ? fileSource.fileQueryKey(path) : refinementKeys.taskFile(userId, evalId, taskId, path),
    queryFn: ({ signal }) => (fileSource ? fileSource.readFile(path, signal) : fetchTaskFile(evalId, taskId, path, signal)),
    staleTime: Infinity,
    enabled: !knownBinary && !knownWithheld,
    ...(fileSource?.retry !== undefined ? { retry: fileSource.retry } : {}),
  });
  const isBinary = knownBinary || file.data?.binary === true;
  const isWithheld =
    !isBinary &&
    (knownWithheld || file.data?.withheld === true || (file.data !== undefined && file.data.text === null));
  const isTruncated = !isBinary && !isWithheld && (entry?.truncated === true || file.data?.truncated === true);
  const text = isBinary || isWithheld ? undefined : (file.data?.text ?? undefined);
  const whole = !isBinary && !isWithheld && !isTruncated && file.data ? text : undefined;
  let error: Error | null = file.error;
  if (isBinary) error = new Error("A binary file; not shown, so there is no download.");
  else if (isWithheld) error = new Error("This file's text is withheld and cannot be shown or downloaded.");

  /** Copy what is shown; the text stays selectable when the clipboard refuses. */
  async function copy(value: string) {
    setCopied(null);
    try {
      await navigator.clipboard.writeText(value);
      setCopied(path);
    } catch {
      // Nothing to do: the preview still holds the text.
    }
  }

  return (
    <SourceBrowser
      tree={tree}
      path={path}
      onSelect={setSelected}
      content={text}
      loading={!isBinary && !isWithheld && file.isPending}
      error={error}
      details={isTruncated ? <span className="text-warn">cut at 256 KB; no download of part of a file</span> : null}
      onDownload={
        whole === undefined
          ? undefined
          : () => saveBlob(path.slice(path.lastIndexOf("/") + 1), new Blob([whole], { type: "text/plain;charset=utf-8" }))
      }
      copied={copied === path}
      onCopy={copy}
    />
  );
}
