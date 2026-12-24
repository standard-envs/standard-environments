"use client";

import { useQuery } from "@tanstack/react-query";
import { ChevronRight } from "lucide-react";
import { useState } from "react";

import { selectSourcePath, SourceBrowser } from "@/components/source-browser";
import { Failure } from "@/components/workflow-refinement";
import { fetchTaskFile, fetchTaskFiles, refinementKeys, type TaskFileList } from "@/data/refinement-client";
import { saveBlob } from "@/lib/download";
import { cn } from "@/lib/utils";

/** Why a task has no file to open, in the service's words. */
const NO_FILES: Readonly<Record<string, string>> = {
  still_running: "The eval has yet to end and save its files.",
  files_lost: "The eval's files are no longer kept.",
};

/** Which task's files, of whose eval. */
interface Of {
  readonly userId: string;
  readonly evalId: string;
  readonly taskId: string;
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
  const { files, missing } = list.data;
  if (files.length === 0) return <p className="text-muted">{(missing !== null && NO_FILES[missing]) || "No files."}</p>;
  return <Files {...of} files={files} />;
}

/** The files beside the text of the one that is open, which is saved only when it was read whole. */
function Files({ userId, evalId, taskId, files }: Of & { files: TaskFileList["files"] }) {
  const [selected, setSelected] = useState<string | null>(null);
  const [copied, setCopied] = useState<string | null>(null);
  const paths = files.map((file) => file.path);
  const tree = {
    paths,
    sizes: Object.fromEntries(files.map((file) => [file.path, file.size])),
    entrypoints: paths.includes("instruction.md") ? ["instruction.md"] : [],
  };
  const path = selectSourcePath(tree, selected) as string;
  // Review note: the app's one retry stays. This view has no Retry button of its own,
  // and a file that is gone only repeats its 404.
  const file = useQuery({
    queryKey: refinementKeys.taskFile(userId, evalId, taskId, path),
    queryFn: ({ signal }) => fetchTaskFile(evalId, taskId, path, signal),
    staleTime: Infinity,
  });
  const text = file.data?.text ?? undefined;
  const whole = file.data && !file.data.truncated ? text : undefined;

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
      loading={file.isPending}
      error={file.data?.binary ? new Error("A binary file; not shown, so there is no download.") : file.error}
      details={file.data?.truncated ? <span className="text-warn">cut at 256 KB; no download of part of a file</span> : null}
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
