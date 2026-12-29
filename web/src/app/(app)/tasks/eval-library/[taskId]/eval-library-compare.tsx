"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState } from "react";

import { Chip, type ChipProps } from "@/components/ui/chip";
import { counted, Failure } from "@/components/workflow-refinement";
import { ApiRequestError } from "@/data/client";
import {
  type EvalLibraryFile,
  type EvalLibraryPublication,
  type EvalLibraryTask,
  fetchTaskFile,
  refinementKeys,
} from "@/data/refinement-client";
import {
  type CommittedEvalTarget,
  type CommittedEvalTree,
  fetchCommittedEvalFile,
  fetchCommittedEvalTree,
  repoSourcesKeys,
  shouldRetryCommittedEval,
} from "@/data/repo-sources-client";
import { diffSequence } from "@/lib/text-diff";
import { cn } from "@/lib/utils";

import {
  DEFAULT_ENTRYPOINTS,
  isTestFile,
  missingFilesMessage,
  TaskFilesBrowser,
  TEST_ENTRYPOINTS,
} from "../../evals/[evalId]/eval-files";

type FilesMode = "original" | "current" | "compare";

const EVAL_FOLDER_PATTERN = /^evals\/[^/\0\\]+$/;
const REPO_NAME_PATTERN = /^[A-Za-z0-9._-]+\/[A-Za-z0-9._-]+$/;
// 2026-12-29 (PR #5119): Myers diffSequence allocated ~296 MiB / 1.26s on 4,000 rewritten lines.
const MAX_DIFF_SPAN_LINES = 2_000;

/** Classify whether an aligned file appears in both sides, only Git, or only original. */
function comparePresence(
  original: EvalLibraryFile | null,
  current: CommittedEvalTree["files"][number] | null,
): CompareFileEntry["presence"] {
  if (original && current) return "both";
  if (current) return "added";
  return "removed";
}

/** One aligned file entry comparing an original build file with a committed Git file. */
export interface CompareFileEntry {
  readonly key: string;
  readonly original: EvalLibraryFile | null;
  readonly current: CommittedEvalTree["files"][number] | null;
  readonly presence: "both" | "added" | "removed";
}

/** Return whether *path* is a safe single-level `evals/<name>` folder. */
function isEvalFolder(path: string | null): path is string {
  return path !== null && EVAL_FOLDER_PATTERN.test(path) && path !== "evals/." && path !== "evals/..";
}

/** Parse an ISO timestamp for receipt ordering, returning -Infinity when missing or invalid. */
function receiptTime(at: string | null): number {
  if (!at) return Number.NEGATIVE_INFINITY;
  const parsed = Date.parse(at);
  return Number.isFinite(parsed) ? parsed : Number.NEGATIVE_INFINITY;
}

/** Derive one committed-eval target strictly from confirmed receipts, preferring accepted PRs then newest. */
export function selectCommittedTarget(publications: readonly EvalLibraryPublication[]): CommittedEvalTarget | null {
  const candidates: { readonly pub: EvalLibraryPublication; readonly target: CommittedEvalTarget }[] = [];
  for (const pub of publications) {
    if (pub.unconfirmed || !isEvalFolder(pub.path)) continue;
    if (pub.repositoryId !== null && Number.isSafeInteger(pub.repositoryId) && pub.repositoryId > 0) {
      candidates.push({ pub, target: { path: pub.path, repositoryId: pub.repositoryId, repository: null } });
    } else if (pub.repository !== null && REPO_NAME_PATTERN.test(pub.repository)) {
      candidates.push({ pub, target: { path: pub.path, repositoryId: null, repository: pub.repository } });
    }
  }
  candidates.sort((a, b) => {
    const acceptDiff = Number(b.pub.action === "accept") - Number(a.pub.action === "accept");
    if (acceptDiff !== 0) return acceptDiff;
    const prDiff = Number(b.pub.pullRequest !== null) - Number(a.pub.pullRequest !== null);
    if (prDiff !== 0) return prDiff;
    return receiptTime(b.pub.at) - receiptTime(a.pub.at);
  });
  return candidates[0]?.target ?? null;
}

/** Align original build files (`p`) against published committed Git files (`task/p`). */
export function alignCompareEntries(
  originalFiles: readonly EvalLibraryFile[],
  committedFiles: readonly CommittedEvalTree["files"][number][],
): CompareFileEntry[] {
  const byKey = new Map<string, { original: EvalLibraryFile | null; current: CommittedEvalTree["files"][number] | null }>();
  for (const file of originalFiles) {
    byKey.set(`task/${file.path}`, { original: file, current: null });
  }
  for (const file of committedFiles) {
    const existing = byKey.get(file.path);
    if (existing) existing.current = file;
    else byKey.set(file.path, { original: null, current: file });
  }
  return [...byKey.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([key, pair]) => ({
      key,
      original: pair.original,
      current: pair.current,
      presence: comparePresence(pair.original, pair.current),
    }));
}

/** Pick the initial file key to open in Compare mode. */
function defaultCompareKey(entries: readonly CompareFileEntry[], testsOnly: boolean): string | null {
  const preferred: readonly string[] = testsOnly ? TEST_ENTRYPOINTS : [...DEFAULT_ENTRYPOINTS, "README.md"];
  for (const candidate of preferred) {
    if (entries.some((entry) => entry.key === candidate)) return candidate;
  }
  return entries[0]?.key ?? null;
}

/** Render a presence chip for an aligned compare entry before text is loaded. */
function PresenceChip({ presence }: { readonly presence: CompareFileEntry["presence"] }) {
  const meta: Readonly<Record<CompareFileEntry["presence"], readonly [string, ChipProps["tone"]]>> = {
    both: ["In both", "neutral"],
    added: ["Added in Git", "ok"],
    removed: ["Only in original", "warn"],
  };
  const [label, tone] = meta[presence];
  return <Chip tone={tone}>{label}</Chip>;
}

/** Task files section supporting Original, Current (Git), and Compare modes on published tasks. */
export function EvalLibraryFilesSection({
  userId,
  evalId,
  taskId,
  task,
  originalFiles,
}: {
  readonly userId: string;
  readonly evalId: string;
  readonly taskId: string;
  readonly task: EvalLibraryTask;
  readonly originalFiles: readonly EvalLibraryFile[];
}) {
  const [mode, setMode] = useState<FilesMode>("original");
  const queryClient = useQueryClient();
  const target = selectCommittedTarget(task.publications);
  const effectiveMode: FilesMode = target === null ? "original" : mode;
  const treeQuery = useQuery({
    queryKey: target ? repoSourcesKeys.evalTree(userId, target) : ["repo-sources-eval-tree-disabled"],
    queryFn: ({ signal }) => fetchCommittedEvalTree(target!, undefined, signal),
    enabled: target !== null && effectiveMode !== "original",
    retry: shouldRetryCommittedEval,
  });
  /** Reload the committed tree and retry any errored committed-file reads for this target. */
  const reloadCurrent = () => {
    void treeQuery.refetch();
    if (target) {
      const filesKey = repoSourcesKeys.evalFiles(userId, target);
      const isErrored = (query: { state: { status: string } }) => query.state.status === "error";
      void queryClient.invalidateQueries({ queryKey: filesKey, predicate: isErrored });
      void queryClient.refetchQueries({ queryKey: filesKey, type: "active", predicate: isErrored });
    }
  };

  const fileSummary =
    task.files.status === "available"
      ? [
          counted(originalFiles.length, "file"),
          task.files.binaryCount > 0 ? `${task.files.binaryCount} binary` : "",
          task.files.truncatedCount > 0 ? `${task.files.truncatedCount} truncated` : "",
        ].filter(Boolean).join(" · ")
      : "";

  return (
    <section aria-label="Task files" className="surface-card space-y-2 px-4 py-3 text-[12px]">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="font-medium">Task files</h2>
        {effectiveMode === "original" && fileSummary ? (
          <span className="font-mono text-[11px] text-faint">{fileSummary}</span>
        ) : null}
        {target !== null ? (
          <div role="group" aria-label="File source" className="ml-auto flex flex-wrap items-center gap-1.5">
            {(
              [
                ["original", "Original"],
                ["current", "Current (Git)"],
                ["compare", "Compare"],
              ] as const
            ).map(([value, label]) => (
              <button
                key={value}
                type="button"
                aria-pressed={effectiveMode === value}
                className={cn(
                  "button-secondary",
                  effectiveMode === value && "border-accent/60 bg-accent-dim text-accent",
                )}
                onClick={() => setMode(value)}
              >
                {label}
              </button>
            ))}
          </div>
        ) : null}
      </div>

      {effectiveMode === "original" ? (
        <TaskFilesBrowser
          userId={userId}
          evalId={evalId}
          taskId={taskId}
          files={originalFiles}
          missing={task.files.status === "available" ? null : task.files.status}
        />
      ) : (
        <CommittedView
          userId={userId}
          evalId={evalId}
          taskId={taskId}
          target={target!}
          mode={effectiveMode}
          originalFiles={originalFiles}
          originalStatus={task.files.status}
          treeQuery={treeQuery}
          onReload={reloadCurrent}
        />
      )}
    </section>
  );
}

/** Render either Current (Git) or Compare once the committed tree has been queried. */
function CommittedView({
  userId,
  evalId,
  taskId,
  target,
  mode,
  originalFiles,
  originalStatus,
  treeQuery,
  onReload,
}: {
  readonly userId: string;
  readonly evalId: string;
  readonly taskId: string;
  readonly target: CommittedEvalTarget;
  readonly mode: "current" | "compare";
  readonly originalFiles: readonly EvalLibraryFile[];
  readonly originalStatus: string;
  readonly treeQuery: {
    readonly data: CommittedEvalTree | undefined;
    readonly error: Error | null;
    readonly isPending: boolean;
    readonly isError: boolean;
    readonly isFetching: boolean;
  };
  readonly onReload: () => void;
}) {
  if (treeQuery.isPending && !treeQuery.data) {
    return <p role="status" className="font-mono text-[11px] text-faint">Loading committed files…</p>;
  }
  if (!treeQuery.data) {
    const status = treeQuery.error instanceof ApiRequestError ? treeQuery.error.status : undefined;
    if (status === 404) {
      return (
        <div role="status" className="flex flex-wrap items-center gap-2 text-muted">
          <span className="break-words">
            {treeQuery.error?.message || "Committed files are not on the default branch yet."}
          </span>
          <button type="button" className="button-secondary" onClick={onReload}>Retry</button>
        </div>
      );
    }
    if (status === 409) {
      return (
        <div role="alert" className="flex flex-wrap items-center gap-2 font-mono text-[11.5px] text-err">
          <span className="break-words">{treeQuery.error?.message || "The default branch moved or access changed."}</span>
          <button type="button" className="button-secondary" onClick={onReload}>Reload current files</button>
        </div>
      );
    }
    return (
      <Failure
        text={treeQuery.error?.message || "Could not load committed files."}
        onRetry={onReload}
      />
    );
  }

  const tree = treeQuery.data;
  const refreshError = treeQuery.isError ? treeQuery.error : null;
  const refreshConflict = refreshError instanceof ApiRequestError && refreshError.status === 409;
  let viewBody: React.ReactNode;
  if (mode === "current") {
    viewBody = (
      <TaskFilesBrowser
        userId={userId}
        evalId={evalId}
        taskId={taskId}
        files={tree.files}
        fileQueryKey={(path) => repoSourcesKeys.evalFile(userId, target, tree.revision, path)}
        readFile={(path, signal) => fetchCommittedEvalFile(target, tree.revision, path, signal)}
        retry={shouldRetryCommittedEval}
        revisionKey={tree.revision}
      />
    );
  } else if (originalStatus !== "available") {
    viewBody = (
      <p className="rounded-lg border border-border px-4 py-3 text-muted">
        {`${missingFilesMessage(originalStatus)} Comparison requires available original files.`}
      </p>
    );
  } else {
    viewBody = (
      <CompareFilesBrowser
        userId={userId}
        evalId={evalId}
        taskId={taskId}
        target={target}
        tree={tree}
        originalFiles={originalFiles}
      />
    );
  }
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-2 font-mono text-[11px] text-muted">
        <span className="min-w-0 break-all" title={`${tree.full_name}/${tree.path} @ ${tree.revision}`}>
          {`${tree.full_name} · ${tree.path} @ ${tree.revision.slice(0, 8)}`}
        </span>
        <button
          type="button"
          className="button-secondary ml-auto"
          disabled={treeQuery.isFetching}
          onClick={onReload}
        >
          Reload current files
        </button>
      </div>
      {refreshError ? (
        <div role="alert" className="flex flex-wrap items-center gap-2 font-mono text-[11.5px] text-err">
          <span className="break-words">{refreshError.message}</span>
          <button type="button" className="button-secondary" onClick={onReload}>
            {refreshConflict ? "Reload current files" : "Retry"}
          </button>
        </div>
      ) : null}
      {viewBody}
    </div>
  );
}

/** Side-by-side list and unified line diff comparing original build files with committed Git files. */
function CompareFilesBrowser({
  userId,
  evalId,
  taskId,
  target,
  tree,
  originalFiles,
}: {
  readonly userId: string;
  readonly evalId: string;
  readonly taskId: string;
  readonly target: CommittedEvalTarget;
  readonly tree: CommittedEvalTree;
  readonly originalFiles: readonly EvalLibraryFile[];
}) {
  const [view, setView] = useState<"all" | "tests">("all");
  const [selected, setSelected] = useState<string | null>(null);
  const allEntries = alignCompareEntries(originalFiles, tree.files);
  const testEntries = allEntries.filter((entry) => isTestFile(entry.key));
  const visible = view === "tests" ? testEntries : allEntries;
  const activeKey =
    selected !== null && visible.some((entry) => entry.key === selected)
      ? selected
      : defaultCompareKey(visible, view === "tests");
  const active = visible.find((entry) => entry.key === activeKey) ?? null;

  return (
    <div className="space-y-2">
      <div role="group" aria-label="Compare file view" className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          aria-pressed={view === "all"}
          className={cn("button-secondary", view === "all" && "border-accent/60 bg-accent-dim text-accent")}
          onClick={() => setView("all")}
        >
          {`All files (${allEntries.length})`}
        </button>
        <button
          type="button"
          aria-pressed={view === "tests"}
          className={cn("button-secondary", view === "tests" && "border-accent/60 bg-accent-dim text-accent")}
          onClick={() => setView("tests")}
        >
          {`Tests (${testEntries.length})`}
        </button>
      </div>
      {visible.length === 0 ? (
        <p className="rounded-lg border border-border px-4 py-3 text-muted">
          {view === "tests" ? "No test files to compare." : "No files to compare."}
        </p>
      ) : (
        <div className="grid grid-cols-1 overflow-hidden rounded-lg border border-border lg:grid-cols-[300px_minmax(0,1fr)]">
          <aside className="max-h-[75vh] overflow-y-auto border-b border-border lg:border-b-0 lg:border-r">
            <ul aria-label="Compared files" className="divide-y divide-border-soft">
              {visible.map((entry) => {
                const chosen = entry.key === active?.key;
                return (
                  <li key={entry.key}>
                    <button
                      type="button"
                      aria-current={chosen ? "true" : undefined}
                      onClick={() => setSelected(entry.key)}
                      className={cn(
                        "flex w-full flex-wrap items-center justify-between gap-2 px-3 py-2 text-left transition-colors hover:bg-elev",
                        chosen && "bg-accent-dim text-accent",
                      )}
                    >
                      <span className="min-w-0 break-all font-mono text-[11.5px]">{entry.key}</span>
                      <PresenceChip presence={entry.presence} />
                    </button>
                  </li>
                );
              })}
            </ul>
          </aside>
          <section className="min-w-0" aria-label={active ? `Compare ${active.key}` : "Compare preview"}>
            {active ? (
              <CompareFilePane
                key={`${tree.revision}:${active.key}`}
                userId={userId}
                evalId={evalId}
                taskId={taskId}
                target={target}
                revision={tree.revision}
                entry={active}
              />
            ) : null}
          </section>
        </div>
      )}
    </div>
  );
}

/** Load original and committed versions of *entry* and render a unified line diff or status notice. */
function CompareFilePane({
  userId,
  evalId,
  taskId,
  target,
  revision,
  entry,
}: {
  readonly userId: string;
  readonly evalId: string;
  readonly taskId: string;
  readonly target: CommittedEvalTarget;
  readonly revision: string;
  readonly entry: CompareFileEntry;
}) {
  const origKnownBinary = entry.original?.binary === true;
  const origKnownWithheld = entry.original?.withheld === true;
  const origQuery = useQuery({
    queryKey: entry.original
      ? refinementKeys.taskFile(userId, evalId, taskId, entry.original.path)
      : ["compare-orig-absent"],
    queryFn: ({ signal }) => fetchTaskFile(evalId, taskId, entry.original!.path, signal),
    staleTime: Infinity,
    enabled: entry.original !== null && !origKnownBinary && !origKnownWithheld,
  });
  const gitQuery = useQuery({
    queryKey: entry.current
      ? repoSourcesKeys.evalFile(userId, target, revision, entry.current.path)
      : ["compare-git-absent"],
    queryFn: ({ signal }) => fetchCommittedEvalFile(target, revision, entry.current!.path, signal),
    staleTime: Infinity,
    enabled: entry.current !== null,
    retry: shouldRetryCommittedEval,
  });

  const gitConflict = gitQuery.error instanceof ApiRequestError && gitQuery.error.status === 409 ? gitQuery.error : null;
  const loading =
    (entry.original !== null && !origKnownBinary && !origKnownWithheld && origQuery.isPending) ||
    (entry.current !== null && gitQuery.isPending);

  const origBinary = origKnownBinary || origQuery.data?.binary === true;
  const gitBinary = gitQuery.data?.binary === true;
  const origWithheld =
    !origBinary &&
    (origKnownWithheld ||
      origQuery.data?.withheld === true ||
      (origQuery.data !== undefined && origQuery.data.text === null));
  const gitWithheld = !gitBinary && gitQuery.data !== undefined && gitQuery.data.text === null;
  const origTruncated = !origBinary && !origWithheld && (entry.original?.truncated === true || origQuery.data?.truncated === true);
  const gitTruncated = !gitBinary && !gitWithheld && gitQuery.data?.truncated === true;

  const canDiffBoth =
    entry.presence === "both" &&
    gitConflict === null &&
    !origQuery.isError &&
    !gitQuery.isError &&
    !loading &&
    !origBinary &&
    !gitBinary &&
    !origWithheld &&
    !gitWithheld &&
    !origTruncated &&
    !gitTruncated;
  const origText = origQuery.data?.text ?? "";
  const gitText = gitQuery.data?.text ?? "";
  const bothDiff = useMemo(
    () => (canDiffBoth ? boundedLineDiff(splitLines(origText), splitLines(gitText)) : null),
    [canDiffBoth, origText, gitText],
  );

  let body: React.ReactNode;
  let statusChip: React.ReactNode = <PresenceChip presence={entry.presence} />;

  if (gitConflict !== null) {
    body = (
      <p role="alert" className="break-words p-4 font-mono text-[11.5px] text-err">
        {gitConflict.message}
      </p>
    );
  } else if (origQuery.isError || gitQuery.isError) {
    const err = gitQuery.error ?? origQuery.error;
    const retryFailed = () => {
      if (origQuery.isError) void origQuery.refetch();
      if (gitQuery.isError) void gitQuery.refetch();
    };
    body = (
      <div role="alert" className="flex flex-wrap items-center gap-2 p-4 text-err">
        <span className="break-words">{err?.message || "Could not load file for comparison."}</span>
        <button type="button" className="button-secondary" onClick={retryFailed}>
          Retry
        </button>
      </div>
    );
  } else if (loading) {
    body = <p role="status" className="p-4 text-muted">Loading file…</p>;
  } else if (origBinary || gitBinary) {
    body = <p className="p-4 text-warn">Binary file — text diff unavailable.</p>;
  } else if (origWithheld || gitWithheld) {
    body = <p className="p-4 text-warn">Withheld file text — text diff unavailable.</p>;
  } else if (origTruncated || gitTruncated) {
    body = <p className="p-4 text-warn">Truncated at 256 KB — text diff unavailable.</p>;
  } else if (entry.presence === "added") {
    const lines = splitLines(gitText);
    body = <UnifiedDiffLines rows={lines.map((text) => ({ kind: "insert" as const, text }))} />;
  } else if (entry.presence === "removed") {
    const lines = splitLines(origText);
    body = <UnifiedDiffLines rows={lines.map((text) => ({ kind: "delete" as const, text }))} />;
  } else if (bothDiff?.kind === "unchanged") {
    statusChip = <Chip tone="ok">Unchanged</Chip>;
    body = <p className="p-4 text-muted">Identical text (no differences).</p>;
  } else if (bothDiff?.kind === "too_large") {
    statusChip = <Chip tone="accent">Modified</Chip>;
    body = (
      <p className="p-4 text-warn">
        Files differ, but the changed section is too large for an inline line diff. Switch to Original or Current (Git) to inspect full files.
      </p>
    );
  } else if (bothDiff?.kind === "diff") {
    statusChip = <Chip tone="accent">Modified</Chip>;
    body = <UnifiedDiffLines rows={bothDiff.rows} />;
  }

  return (
    <div className="min-w-0">
      <div className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-2.5 text-xs">
        <span className="mr-auto break-all font-mono">{entry.key}</span>
        {statusChip}
      </div>
      {body}
    </div>
  );
}

type DiffRow = { readonly kind: "equal" | "delete" | "insert"; readonly text: string };
type LineDiffResult =
  | { readonly kind: "unchanged" }
  | { readonly kind: "too_large" }
  | { readonly kind: "diff"; readonly rows: readonly DiffRow[] };

/** Trim shared prefix/suffix and bound Myers trace size so large rewrites never freeze the tab. */
function boundedLineDiff(origLines: readonly string[], gitLines: readonly string[]): LineDiffResult {
  let prefix = 0;
  const maxPrefix = Math.min(origLines.length, gitLines.length);
  while (prefix < maxPrefix && origLines[prefix] === gitLines[prefix]) prefix += 1;

  let suffix = 0;
  const maxSuffix = Math.min(origLines.length - prefix, gitLines.length - prefix);
  while (
    suffix < maxSuffix &&
    origLines[origLines.length - 1 - suffix] === gitLines[gitLines.length - 1 - suffix]
  ) {
    suffix += 1;
  }

  const origMid = origLines.slice(prefix, origLines.length - suffix);
  const gitMid = gitLines.slice(prefix, gitLines.length - suffix);
  if (origMid.length === 0 && gitMid.length === 0) return { kind: "unchanged" };
  if (origMid.length + gitMid.length > MAX_DIFF_SPAN_LINES) return { kind: "too_large" };

  const rows: DiffRow[] = [];
  for (let i = 0; i < prefix; i += 1) rows.push({ kind: "equal", text: origLines[i] });
  for (const op of diffSequence(origMid, gitMid)) {
    if (op.kind === "equal") rows.push({ kind: "equal", text: origMid[op.a] });
    else if (op.kind === "delete") rows.push({ kind: "delete", text: origMid[op.a] });
    else rows.push({ kind: "insert", text: gitMid[op.b] });
  }
  for (let i = origLines.length - suffix; i < origLines.length; i += 1) {
    rows.push({ kind: "equal", text: origLines[i] });
  }
  return { kind: "diff", rows };
}

/** Return the prefix marker and color classes for one unified diff row. */
function diffRowStyle(kind: DiffRow["kind"]): readonly [string, string] {
  if (kind === "insert") return ["+", "bg-ok-dim text-ok"];
  if (kind === "delete") return ["-", "bg-err-dim text-err"];
  return [" ", "text-text"];
}

/** Split text into display lines while treating empty text as zero lines. */
function splitLines(text: string): string[] {
  return text === "" ? [] : text.split("\n");
}

/** Render unified diff lines inside a horizontally scrollable monospace block. */
function UnifiedDiffLines({ rows }: { readonly rows: readonly DiffRow[] }) {
  return (
    <div className="max-h-[75vh] overflow-auto">
      <pre className="m-0 py-2 font-mono text-[11.5px] leading-5">
        {rows.map((row, at) => {
          const [prefix, tone] = diffRowStyle(row.kind);
          return (
            <div key={at} className={cn("whitespace-pre px-4", tone)}>
              {`${prefix} ${row.text}`}
            </div>
          );
        })}
      </pre>
    </div>
  );
}
