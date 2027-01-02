"use client";

import { useState } from "react";

import type { ManifestEntry } from "@/data/dataset-client";
import { formatBytes } from "@/lib/utils";

/**
 * A task's contents, rendered entirely from its layer manifest.
 *
 * Nothing here fetches: paths, sizes, modes, and digests are all the manifest
 * already says, which is what makes browsing a 480-task corpus cost nothing.
 *
 * Directories collapse, and start collapsed (principal, 2026-08-26): a task
 * can carry hundreds of files, and a fully expanded dump buries the handful
 * of top-level entries that orient the reader. A row is visible only while
 * every ancestor directory is open.
 */

const collator = new Intl.Collator();

/** Sorted so a directory precedes its contents and siblings read alphabetically. */
function ordered(entries: readonly ManifestEntry[]): readonly ManifestEntry[] {
  return [...entries].sort((a, b) => collator.compare(a.path, b.path));
}

/** Inset every label by 4px, then indent each directory level by 14px. */
function pathPadding(path: string): string {
  const depth = path.split("/").length - 1;
  return `calc(4px + ${depth * 14}px)`;
}

function basename(path: string): string {
  return path.slice(path.lastIndexOf("/") + 1);
}

function parentOf(path: string): string | null {
  const cut = path.lastIndexOf("/");
  return cut === -1 ? null : path.slice(0, cut);
}

function ancestorsOpen(path: string, open: ReadonlySet<string>): boolean {
  for (
    let parent = parentOf(path);
    parent !== null;
    parent = parentOf(parent)
  ) {
    if (!open.has(parent)) return false;
  }
  return true;
}

interface FileTreeProps {
  readonly entries: readonly ManifestEntry[];
  readonly selectedPath?: string | null;
  readonly onSelectFile?: (entry: ManifestEntry) => void;
  /** Offers each directory itself, beside opening it. */
  readonly onSelectDirectory?: (path: string) => void;
  readonly compact?: boolean;
  /** Open the initially selected file's ancestors when the tree mounts. */
  readonly revealSelected?: boolean;
}

/** Render manifest files with collapsible directories and optional initial selection reveal. */
export function FileTree({
  entries,
  selectedPath,
  onSelectFile,
  onSelectDirectory,
  compact = false,
  revealSelected = false,
}: FileTreeProps) {
  const [open, setOpen] = useState<ReadonlySet<string>>(/** Expand the initially selected file’s ancestor directories when requested. */ () => {
    const ancestors = new Set<string>();
    if (revealSelected && selectedPath) {
      for (
        let parent = parentOf(selectedPath);
        parent !== null;
        parent = parentOf(parent)
      )
        ancestors.add(parent);
    }
    return ancestors;
  });
  const rows = ordered(entries);
  const files = rows.filter((entry) => !entry.directory);
  const directories = rows.length - files.length;
  const foldersOnly = onSelectDirectory !== undefined && files.length === 0 && directories > 0;
  const bytes = files.reduce((total, file) => total + (file.sizeBytes ?? 0), 0);
  const visible = rows.filter((entry) => ancestorsOpen(entry.path, open));

  function toggle(path: string) {
    setOpen((current) => {
      const next = new Set(current);
      if (next.has(path)) {
        next.delete(path);
      } else {
        next.add(path);
      }
      return next;
    });
  }

  if (rows.length === 0) {
    return (
      <p className="p-3.5 font-mono text-[11.5px] text-faint">
        The manifest describes no entries.
      </p>
    );
  }

  return (
    <div>
      <table className="w-full border-collapse text-[12.5px]">
        <thead>
          <tr className="border-b border-border-soft text-left">
            {(compact ? (foldersOnly ? ["Folder", "Action"] : ["File", "Size"]) : ["Path", "Mode", "Size", "Digest"]).map((heading, index) => (
              <th key={heading} className={`section-label px-3.5 py-2 font-semibold${compact && index === 1 ? " text-right" : ""}`}>
                {heading}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {visible.map((entry) => (
            <tr
              key={entry.path}
              className={compact ? "hover:bg-elev" : "border-b border-border-soft hover:bg-elev"}
            >
              <td className="px-3.5 py-1.5">
                {entry.directory ? (
                  <button
                    type="button"
                    aria-expanded={open.has(entry.path)}
                    onClick={() => toggle(entry.path)}
                    className="flex min-h-7 w-full min-w-0 items-center text-left font-mono text-[12px]"
                    style={{ paddingLeft: pathPadding(entry.path) }}
                    title={entry.path}
                  >
                    <span className="mr-1.5 shrink-0 text-faint">
                      {open.has(entry.path) ? "▾" : "▸"}
                    </span>
                    <span className="min-w-0 truncate text-muted">
                      {basename(entry.path)}/
                    </span>
                  </button>
                ) : onSelectFile ? (
                  <button
                    type="button"
                    aria-current={selectedPath === entry.path ? "true" : undefined}
                    onClick={() => onSelectFile(entry)}
                    className={`flex min-h-7 w-full min-w-0 items-center rounded px-1 py-1 text-left font-mono text-[12px] transition-colors ${selectedPath === entry.path ? "bg-accent-dim text-accent" : "hover:text-accent"}`}
                    style={{ paddingLeft: pathPadding(entry.path) }}
                    title={entry.path}
                  >
                    <span className="mr-1.5 shrink-0 text-faint">·</span>
                    <span className="min-w-0 truncate">{basename(entry.path)}</span>
                  </button>
                ) : (
                  <span
                    className="flex min-h-7 min-w-0 items-center font-mono text-[12px]"
                    style={{ paddingLeft: pathPadding(entry.path) }}
                    title={entry.path}
                  >
                    <span className="mr-1.5 shrink-0 text-faint">·</span>
                    <span className="min-w-0 truncate">{basename(entry.path)}</span>
                  </span>
                )}
              </td>
              {!compact ? <td className="px-3.5 py-1.5 font-mono text-[11px] text-faint">
                {entry.mode ?? "—"}
              </td> : null}
              <td className="whitespace-nowrap px-3.5 py-1.5 text-right font-mono text-[11px] tabular-nums text-muted">
                {/* Review finding declined: nested ternaries are this code base's idiom and no repo rule bars them. */}
                {entry.directory && onSelectDirectory ? (
                  <button
                    type="button"
                    className="button-secondary"
                    aria-label={`Use folder ${entry.path}`}
                    onClick={/** Pick this folder. */ () => onSelectDirectory(entry.path)}
                  >
                    Use folder
                  </button>
                ) : entry.sizeBytes === null ? "—" : formatBytes(entry.sizeBytes)}
              </td>
              {!compact ? <td className="px-3.5 py-1.5 font-mono text-[11px] text-faint">
                {entry.digest ? (
                  <span title={entry.digest}>{entry.digest.slice(0, 13)}…</span>
                ) : (
                  "—"
                )}
              </td> : null}
            </tr>
          ))}
        </tbody>
      </table>
      <p className="px-3.5 py-2 font-mono text-[11px] text-faint">
        {foldersOnly
          ? `${directories} ${directories === 1 ? "directory" : "directories"}`
          : `${files.length} files · ${directories} directories · ${formatBytes(bytes)}`}
      </p>
    </div>
  );
}
