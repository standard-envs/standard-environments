"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Fragment, useMemo, useState } from "react";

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
// 2026-12-29, PR #5119: 4,000 rewritten lines used ~296 MiB / 1.26s in the Myers trace.
// At 2,000 total (1,000 replaced per side), diffSequence took 66–107 ms on Node 24.22.1.
const MAX_DIFF_SPAN_LINES = 2_000;
const DIFF_CONTEXT_LINES = 3;
const COMMITTED_TEST_ENTRYPOINTS = [
  ...TEST_ENTRYPOINTS.map((path) => `task/${path}`),
  ...TEST_ENTRYPOINTS,
] as const;
const COMMITTED_DEFAULT_ENTRYPOINTS = [
  ...DEFAULT_ENTRYPOINTS.map((path) => `task/${path}`),
  ...DEFAULT_ENTRYPOINTS,
] as const;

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
interface CompareFileEntry {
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
    return receiptTime(b.pub.at) - receiptTime(a.pub.at);
  });
  return candidates[0]?.target ?? null;
}

/** Align original build files (`p`) against published committed Git files (`task/p`). */
function alignCompareEntries(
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
  const preferred: readonly string[] = testsOnly
    ? COMMITTED_TEST_ENTRYPOINTS
    : [...COMMITTED_DEFAULT_ENTRYPOINTS, "README.md"];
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
                  "button-secondary font-bold",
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

      {effectiveMode === "original" || target === null ? (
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
          target={target}
          mode={effectiveMode}
          originalFiles={originalFiles}
          originalStatus={task.files.status}
        />
      )}
    </section>
  );
}

/** Query the committed tree on mount and render either Current (Git) or Compare. */
function CommittedView({
  userId,
  evalId,
  taskId,
  target,
  mode,
  originalFiles,
  originalStatus,
}: {
  readonly userId: string;
  readonly evalId: string;
  readonly taskId: string;
  readonly target: CommittedEvalTarget;
  readonly mode: "current" | "compare";
  readonly originalFiles: readonly EvalLibraryFile[];
  readonly originalStatus: string;
}) {
  const queryClient = useQueryClient();
  const treeQuery = useQuery({
    queryKey: repoSourcesKeys.evalTree(userId, target),
    queryFn: ({ signal }) => fetchCommittedEvalTree(target, undefined, signal),
    staleTime: Infinity,
    refetchOnMount: "always",
    retry: shouldRetryCommittedEval,
  });
  /** Reload the committed tree and retry any errored committed-file reads for this target. */
  const onReload = () => {
    void treeQuery.refetch();
    const filesKey = repoSourcesKeys.evalFiles(userId, target);
    /** Match cached committed-file queries currently in an error state. */
    const isErrored = (query: { state: { status: string } }) => query.state.status === "error";
    void queryClient.invalidateQueries({ queryKey: filesKey, predicate: isErrored });
  };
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
        fileSource={{
          fileQueryKey: (path) => repoSourcesKeys.evalFile(userId, target, tree.revision, path),
          readFile: (path, signal) => fetchCommittedEvalFile(target, tree.revision, path, signal),
          retry: shouldRetryCommittedEval,
          defaultEntrypoints: COMMITTED_DEFAULT_ENTRYPOINTS,
          testEntrypoints: COMMITTED_TEST_ENTRYPOINTS,
        }}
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

/** Side-by-side list and file status summary comparing original build files with committed Git files. */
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

/** Load original and committed versions of *entry* and render their line diff or status notice. */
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
  const bothPresent = entry.presence === "both" && entry.original !== null && entry.current !== null;
  const origEntry = bothPresent ? entry.original : null;
  const currentEntry = bothPresent ? entry.current : null;
  const origKnownBinary = origEntry?.binary === true;
  const origKnownWithheld = origEntry?.withheld === true;
  const origQuery = useQuery({
    queryKey: origEntry
      ? refinementKeys.taskFile(userId, evalId, taskId, origEntry.path)
      : ["compare-orig-absent"],
    queryFn: ({ signal }) => {
      if (origEntry === null) throw new Error("No original file.");
      return fetchTaskFile(evalId, taskId, origEntry.path, signal);
    },
    staleTime: Infinity,
    enabled: origEntry !== null && !origKnownBinary && !origKnownWithheld,
  });
  const gitQuery = useQuery({
    queryKey: currentEntry
      ? repoSourcesKeys.evalFile(userId, target, revision, currentEntry.path)
      : ["compare-git-absent"],
    queryFn: ({ signal }) => {
      if (currentEntry === null) throw new Error("No committed file.");
      return fetchCommittedEvalFile(target, revision, currentEntry.path, signal);
    },
    staleTime: Infinity,
    enabled: currentEntry !== null,
    retry: shouldRetryCommittedEval,
  });

  const gitConflict = gitQuery.error instanceof ApiRequestError && gitQuery.error.status === 409 ? gitQuery.error : null;
  const loading =
    (origEntry !== null && !origKnownBinary && !origKnownWithheld && origQuery.isPending) ||
    (currentEntry !== null && gitQuery.isPending);

  const origBinary = origKnownBinary || origQuery.data?.binary === true;
  const gitBinary = gitQuery.data?.binary === true;
  const origWithheld =
    !origBinary &&
    (origKnownWithheld ||
      origQuery.data?.withheld === true ||
      (origQuery.data !== undefined && origQuery.data.text === null));
  const gitWithheld = !gitBinary && gitQuery.data !== undefined && gitQuery.data.text === null;
  const origTruncated = !origBinary && !origWithheld && (origEntry?.truncated === true || origQuery.data?.truncated === true);
  const gitTruncated = !gitBinary && !gitWithheld && gitQuery.data?.truncated === true;

  const origText = origQuery.data?.text ?? "";
  const gitText = gitQuery.data?.text ?? "";

  let body: React.ReactNode;
  let statusChip: React.ReactNode = <PresenceChip presence={entry.presence} />;

  if (entry.presence === "added") {
    body = <p className="p-4 text-muted">Added in Git. Switch to Current (Git) to view the file.</p>;
  } else if (entry.presence === "removed") {
    body = <p className="p-4 text-muted">Only in original. Switch to Original to view the file.</p>;
  } else if (gitConflict !== null) {
    body = (
      <p role="alert" className="break-words p-4 font-mono text-[11.5px] text-err">
        {gitConflict.message}
      </p>
    );
  } else if (origQuery.isError || gitQuery.isError) {
    const err = gitQuery.error ?? origQuery.error;
    /** Refetch whichever side of the comparison failed to load. */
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
    body = <p className="p-4 text-warn">Binary file — text comparison unavailable.</p>;
  } else if (origWithheld || gitWithheld) {
    body = <p className="p-4 text-warn">Withheld file text — text comparison unavailable.</p>;
  } else if (origTruncated || gitTruncated) {
    body = <p className="p-4 text-warn">Truncated at 256 KB — text comparison unavailable.</p>;
  } else if (origText === gitText) {
    // Both eval_tree.py and trace-to-skill task_files.py intentionally return server-scrubbed display
    // text without redaction flags, so Compare compares those safe display texts.
    statusChip = <Chip tone="ok">Matches</Chip>;
    body = <p className="p-4 text-muted">Displayed text matches (no visible differences).</p>;
  } else {
    statusChip = <Chip tone="accent">Modified</Chip>;
    body = <ModifiedDiff original={origText} current={gitText} />;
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

type DiffRow =
  | { readonly kind: "equal" | "delete" | "insert"; readonly text: string }
  | { readonly kind: "skip"; readonly count: number };

const ROW_PREFIX: Record<Exclude<DiffRow["kind"], "skip">, string> = {
  equal: "  ",
  delete: "- ",
  insert: "+ ",
};

/** Reuse the line diff until either displayed version changes. */
function ModifiedDiff({ original, current }: { readonly original: string; readonly current: string }) {
  const rows = useMemo(() => boundedLineDiff(original, current), [original, current]);
  return rows === null ? (
    <p className="p-4 text-warn">
      Files differ, but the changed section is too large for an inline line diff. Switch to Original or Current (Git) to view the files.
    </p>
  ) : <UnifiedDiffLines rows={rows} />;
}

/** Trim shared lines, bound the changed span, and collapse equal runs around changes. */
function boundedLineDiff(original: string, current: string): DiffRow[] | null {
  // Keep each LF with its line so a final terminator cannot create another blank row.
  const line = /[^\n]+\n?|\n/g;
  const oldLines = original.match(line) ?? [];
  const newLines = current.match(line) ?? [];
  let prefix = 0;
  while (prefix < Math.min(oldLines.length, newLines.length) && oldLines[prefix] === newLines[prefix]) prefix += 1;
  let suffix = 0;
  while (
    suffix < Math.min(oldLines.length - prefix, newLines.length - prefix) &&
    oldLines[oldLines.length - 1 - suffix] === newLines[newLines.length - 1 - suffix]
  ) suffix += 1;

  const oldMid = oldLines.slice(prefix, oldLines.length - suffix);
  const newMid = newLines.slice(prefix, newLines.length - suffix);
  // Count even unchanged lines between distant edits to bound both inputs before Myers runs.
  if (oldMid.length + newMid.length > MAX_DIFF_SPAN_LINES) return null;

  const rows: DiffRow[] = [];
  if (prefix > DIFF_CONTEXT_LINES) rows.push({ kind: "skip", count: prefix - DIFF_CONTEXT_LINES });
  for (let i = Math.max(0, prefix - DIFF_CONTEXT_LINES); i < prefix; i += 1) {
    rows.push({ kind: "equal", text: oldLines[i] });
  }
  const ops = diffSequence(oldMid, newMid);
  for (let i = 0; i < ops.length;) {
    const op = ops[i];
    if (op.kind !== "equal") {
      rows.push(op.kind === "delete" ? { kind: "delete", text: oldMid[op.a] } : { kind: "insert", text: newMid[op.b] });
      i += 1;
      continue;
    }
    let end = i;
    while (end < ops.length && ops[end].kind === "equal") end += 1;
    for (let j = i; j < end; j += 1) {
      if (j === i + DIFF_CONTEXT_LINES && end - i > 2 * DIFF_CONTEXT_LINES) {
        rows.push({ kind: "skip", count: end - i - 2 * DIFF_CONTEXT_LINES });
        j = end - DIFF_CONTEXT_LINES;
      }
      const equal = ops[j];
      if (equal.kind === "equal") rows.push({ kind: "equal", text: oldMid[equal.a] });
    }
    i = end;
  }
  for (let i = oldLines.length - suffix; i < Math.min(oldLines.length, oldLines.length - suffix + DIFF_CONTEXT_LINES); i += 1) {
    rows.push({ kind: "equal", text: oldLines[i] });
  }
  if (suffix > DIFF_CONTEXT_LINES) rows.push({ kind: "skip", count: suffix - DIFF_CONTEXT_LINES });
  return rows;
}

/** Highlight tabs, carriage returns and trailing spaces while leaving literal symbols unmarked. */
function displayDiffText(text: string) {
  const parts: React.ReactNode[] = [];
  let start = 0;
  for (const match of text.matchAll(/[ \t\r]+/g)) {
    const run = match[0];
    const end = match.index + run.length;
    let markers = run.replaceAll("\t", "→").replaceAll("\r", "␍");
    if (end === text.length) markers = markers.replaceAll(" ", "·");
    if (markers === run) continue;
    parts.push(text.slice(start, match.index));
    parts.push(
      <mark
        key={match.index}
        className="bg-accent-dim text-accent underline decoration-dotted"
        title="→ tab, ␍ carriage return, · trailing space"
      >
        {markers}
      </mark>,
    );
    start = end;
  }
  if (start === 0) return text;
  parts.push(text.slice(start));
  return parts;
}

/** Display one unified diff in a scrollable, selectable text region. */
function UnifiedDiffLines({ rows }: { readonly rows: readonly DiffRow[] }) {
  return (
    <div role="region" aria-label="Unified line diff" tabIndex={0} className="max-h-[75vh] overflow-auto">
      <pre className="m-0 py-2 font-mono text-[11.5px] leading-5">
        {rows.map((row, index) => {
          if (row.kind === "skip") {
            return (
              <div key={index} data-diff-row="" className="px-4 text-muted">
                {`… ${counted(row.count, "unchanged line")} …`}
              </div>
            );
          }
          const terminated = row.text.endsWith("\n");
          return (
            <Fragment key={index}>
              <div
                data-diff-row=""
                className={cn(
                  "whitespace-pre px-4",
                  row.kind === "insert" && "bg-ok-dim text-ok",
                  row.kind === "delete" && "bg-err-dim text-err",
                )}
              >
                {ROW_PREFIX[row.kind]}
                {displayDiffText(terminated ? row.text.slice(0, -1) : row.text)}
              </div>
              {row.kind !== "equal" && !terminated && (
                <div className="px-4 text-muted">\ No newline at end of file</div>
              )}
            </Fragment>
          );
        })}
      </pre>
    </div>
  );
}
