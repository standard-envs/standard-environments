"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";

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
} from "@/data/repo-sources-client";
import { diffSequence } from "@/lib/text-diff";
import { cn } from "@/lib/utils";

import { isTestFile, TaskFilesBrowser } from "../../evals/[evalId]/eval-files";

type FilesMode = "original" | "current" | "compare";

const EVAL_FOLDER_PATTERN = /^evals\/[^/\0\\]+$/;
const REPO_NAME_PATTERN = /^[A-Za-z0-9._-]+\/[A-Za-z0-9._-]+$/;
const COMPARE_DEFAULTS = ["task/instruction.md", "instruction.md", "README.md"] as const;
const COMPARE_TEST_DEFAULTS = ["task/tests/test.sh", "task/tests/test_outputs.py", "tests/test.sh", "tests/test_outputs.py"] as const;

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

/** Derive one committed-eval query target strictly from confirmed publication receipts. */
export function selectCommittedTarget(publications: readonly EvalLibraryPublication[]): CommittedEvalTarget | null {
  for (const pub of publications) {
    if (pub.unconfirmed || !isEvalFolder(pub.path)) continue;
    if (pub.repositoryId !== null && Number.isSafeInteger(pub.repositoryId) && pub.repositoryId > 0) {
      return { path: pub.path, repositoryId: pub.repositoryId, repository: null };
    }
    if (pub.repository !== null && REPO_NAME_PATTERN.test(pub.repository)) {
      return { path: pub.path, repositoryId: null, repository: pub.repository };
    }
  }
  return null;
}

/** Align original build files (`instruction.md`) against committed Git files (`task/instruction.md`). */
export function alignCompareEntries(
  originalFiles: readonly EvalLibraryFile[],
  committedFiles: readonly CommittedEvalTree["files"][number][],
): CompareFileEntry[] {
  const byKey = new Map<string, { original: EvalLibraryFile | null; current: CommittedEvalTree["files"][number] | null }>();
  for (const file of originalFiles) {
    const key = file.path.startsWith("task/") ? file.path : `task/${file.path}`;
    byKey.set(key, { original: file, current: null });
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
      presence: pair.original && pair.current ? "both" : pair.current ? "added" : "removed",
    }));
}

/** Pick the initial file key to open in Compare mode. */
function defaultCompareKey(entries: readonly CompareFileEntry[], testsOnly: boolean): string | null {
  const preferred = testsOnly ? COMPARE_TEST_DEFAULTS : COMPARE_DEFAULTS;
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
  const target = selectCommittedTarget(task.publications);
  const effectiveMode: FilesMode = target === null ? "original" : mode;
  const treeQuery = useQuery({
    queryKey: target ? repoSourcesKeys.evalTree(userId, target) : ["repo-sources-eval-tree-disabled"],
    queryFn: ({ signal }) => fetchCommittedEvalTree(target!, undefined, signal),
    enabled: target !== null && effectiveMode !== "original",
    retry: (count, err) => !(err instanceof ApiRequestError && [401, 403, 404, 409, 422].includes(err.status)) && count < 1,
  });
  /** Reload the committed tree at the default branch's newest commit without a stale revision. */
  const reloadCurrent = () => void treeQuery.refetch();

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
  treeQuery,
  onReload,
}: {
  readonly userId: string;
  readonly evalId: string;
  readonly taskId: string;
  readonly target: CommittedEvalTarget;
  readonly mode: "current" | "compare";
  readonly originalFiles: readonly EvalLibraryFile[];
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
      {mode === "current" ? (
        <TaskFilesBrowser
          userId={userId}
          evalId={evalId}
          taskId={taskId}
          files={tree.files}
          fileQueryKey={(path) => repoSourcesKeys.evalFile(userId, target, tree.revision, path)}
          readFile={(path, signal) => fetchCommittedEvalFile(target, tree.revision, path, signal)}
          revisionKey={tree.revision}
        />
      ) : (
        <CompareFilesBrowser
          userId={userId}
          evalId={evalId}
          taskId={taskId}
          target={target}
          tree={tree}
          originalFiles={originalFiles}
        />
      )}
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
        <p className="rounded-lg border border-border px-4 py-3 text-muted">No test files to compare.</p>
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
    retry: (count, err) => !(err instanceof ApiRequestError && [401, 403, 404, 409, 422].includes(err.status)) && count < 1,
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
    body = <p role="alert" className="p-4 text-err">{err?.message || "Could not load file for comparison."}</p>;
  } else if (loading) {
    body = <p role="status" className="p-4 text-muted">Loading file…</p>;
  } else if (origBinary || gitBinary) {
    body = <p className="p-4 text-warn">Binary file — text diff unavailable.</p>;
  } else if (origWithheld || gitWithheld) {
    body = <p className="p-4 text-warn">Withheld file text — text diff unavailable.</p>;
  } else if (origTruncated || gitTruncated) {
    body = <p className="p-4 text-warn">Truncated at 256 KB — text diff unavailable.</p>;
  } else if (entry.presence === "added") {
    const lines = splitLines(gitQuery.data?.text ?? "");
    body = <UnifiedDiffLines rows={lines.map((text) => ({ kind: "insert" as const, text }))} />;
  } else if (entry.presence === "removed") {
    const lines = splitLines(origQuery.data?.text ?? "");
    body = <UnifiedDiffLines rows={lines.map((text) => ({ kind: "delete" as const, text }))} />;
  } else {
    const origLines = splitLines(origQuery.data?.text ?? "");
    const gitLines = splitLines(gitQuery.data?.text ?? "");
    const ops = diffSequence(origLines, gitLines);
    const hasChanges = ops.some((op) => op.kind !== "equal");
    statusChip = hasChanges ? <Chip tone="accent">Modified</Chip> : <Chip tone="ok">Unchanged</Chip>;
    if (!hasChanges) {
      body = <p className="p-4 text-muted">Identical text (no differences).</p>;
    } else {
      const rows = ops.map((op) => {
        if (op.kind === "equal") return { kind: "equal" as const, text: origLines[op.a] };
        if (op.kind === "delete") return { kind: "delete" as const, text: origLines[op.a] };
        return { kind: "insert" as const, text: gitLines[op.b] };
      });
      body = <UnifiedDiffLines rows={rows} />;
    }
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

/** Split text into display lines while treating empty text as zero lines. */
function splitLines(text: string): string[] {
  return text === "" ? [] : text.split("\n");
}

/** Render unified diff lines inside a horizontally scrollable monospace block. */
function UnifiedDiffLines({
  rows,
}: {
  readonly rows: readonly { readonly kind: "equal" | "delete" | "insert"; readonly text: string }[];
}) {
  return (
    <div className="max-h-[75vh] overflow-auto">
      <pre className="m-0 py-2 font-mono text-[11.5px] leading-5">
        {rows.map((row, at) => {
          const prefix = row.kind === "insert" ? "+" : row.kind === "delete" ? "-" : " ";
          const tone =
            row.kind === "insert"
              ? "bg-ok-dim text-ok"
              : row.kind === "delete"
                ? "bg-err-dim text-err"
                : "text-text";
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
