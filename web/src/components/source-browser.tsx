"use client";

import { memo, type ReactNode, useMemo, useState } from "react";
/** A source tree as the browser reads it: every file path and the sizes it knows. */
export interface SourceTree {
  readonly paths: readonly string[];
  readonly sizes: Readonly<Record<string, number>>;
}
import type { ManifestEntry } from "@/data/dataset-client";
import { FileTree } from "@/components/file-tree";
import { PaidDownloadLink } from "@/components/paid-download-link";
import { SourceCode } from "@/components/source-code";

const PAGE_SIZE = 500;
const MAX_TREE_ENTRIES = 2000;

/** Build only one page's ancestors; unusually deep paths use the flat list. */
function pageEntries(paths: string[], sizes: Record<string, number>): ManifestEntry[] | null {
  const entries = new Map<string, ManifestEntry>();
  for (const path of paths) {
    for (let cut = path.indexOf("/"); cut !== -1; cut = path.indexOf("/", cut + 1)) {
      const directory = path.slice(0, cut);
      if (entries.size >= MAX_TREE_ENTRIES) return null;
      if (!entries.has(directory)) entries.set(directory, {
        path: directory, directory: true, sizeBytes: null, mode: null, digest: null,
      });
    }
    if (entries.size >= MAX_TREE_ENTRIES) return null;
    entries.set(path, {
      path, directory: false, sizeBytes: sizes[path] ?? null, mode: null, digest: null,
    });
  }
  return [...entries.values()];
}

/** Every folder above *paths*, each once. */
function foldersOf(paths: readonly string[]): string[] {
  const folders = new Set<string>();
  for (const path of paths) {
    for (let cut = path.indexOf("/"); cut !== -1; cut = path.indexOf("/", cut + 1)) folders.add(path.slice(0, cut));
  }
  return [...folders];
}

/** Say which of the *total* rows this page shows, and step to the pages beside it. */
function PageSteps({ page, total, unit, previous, next, onPage }: {
  page: number;
  total: number;
  unit: string;
  previous: string;
  next: string;
  onPage: (page: number) => void;
}) {
  const start = page * PAGE_SIZE;
  return (
    <>
      <p>{total ? start + 1 : 0}–{Math.min(start + PAGE_SIZE, total)} of {total} {unit}</p>
      <div className="flex justify-between gap-3">
        <button type="button" disabled={page === 0} onClick={/** Show the rows before these. */ () => onPage(page - 1)} className={actionButtonClass}>{previous}</button>
        <button type="button" disabled={start + PAGE_SIZE >= total} onClick={/** Show the rows after these. */ () => onPage(page + 1)} className={actionButtonClass}>{next}</button>
      </div>
    </>
  );
}

/** The full paths of one page of files, or of the folders above them, which get pages of their own. */
function FlatPaths({ paths, path, onSelect, onSelectFolder }: {
  paths: readonly string[];
  path?: string;
  onSelect?: (path: string) => void;
  onSelectFolder?: (path: string) => void;
}) {
  const [page, setPage] = useState(0);
  const folders = onSelectFolder !== undefined;
  const rows = useMemo(/** List the folders when a folder is what gets picked. */ () => folders ? foldersOf(paths) : paths, [paths, folders]);
  const currentPage = Math.min(page, Math.max(0, Math.ceil(rows.length / PAGE_SIZE) - 1));
  const start = currentPage * PAGE_SIZE;
  return (
    <div className="space-y-1 p-3 text-xs">
      <p>Showing full paths because this page has deeply nested folders.</p>
      {folders && <PageSteps page={currentPage} total={rows.length} unit="folders above these files" previous="Previous folders" next="Next folders" onPage={setPage} />}
      {rows.slice(start, start + PAGE_SIZE).map(/** Render a selectable full path when nesting exceeds the tree budget. */ (entry) => <button key={entry} title={entry}
        aria-current={path === entry ? "true" : undefined}
        className="block w-full break-all text-left font-mono"
        onClick={/** Pick this folder, or open this file, from the flat path list. */ () => (onSelectFolder ?? onSelect)?.(entry)}>{entry}</button>)}
    </div>
  );
}

/** Search all paths while constructing and displaying only the current page; files open with
 *  *onSelect*, and folders are offered with *onSelectFolder*. */
export const SourcePaths = memo(function SourcePaths({ tree, path, onSelect, onSelectFolder }: {
  tree: SourceTree;
  path?: string;
  onSelect?: (path: string) => void;
  onSelectFolder?: (path: string) => void;
}) {
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(/** Open the page containing the initially selected path. */ () => Math.floor(Math.max(0, tree.paths.indexOf(path ?? "")) / PAGE_SIZE));
  const matches = useMemo(/** Filter the complete path list before pagination. */ () => {
    const needle = query.toLowerCase();
    return needle ? tree.paths.filter(/** Match a path against the case-insensitive search. */ (path) => path.toLowerCase().includes(needle)) : tree.paths;
  }, [tree.paths, query]);
  const pageCount = Math.max(1, Math.ceil(matches.length / PAGE_SIZE));
  const currentPage = Math.min(page, pageCount - 1);
  const start = currentPage * PAGE_SIZE;
  const paths = useMemo(/** Select the bounded page of matching paths. */ () => matches.slice(start, start + PAGE_SIZE), [matches, start]);
  const entries = useMemo(/** Build bounded file-tree entries for the visible page. */ () => pageEntries(paths, tree.sizes), [paths, tree.sizes]);
  return (
    <aside className={`max-h-[75vh] overflow-auto ${onSelect ? "border-b border-border lg:border-b-0 lg:border-r" : ""}`}>
      <div className="space-y-2 border-b border-border p-3 text-xs">
        <input type="search" aria-label="Search source paths" placeholder="Search source paths…"
          value={query} onChange={/** Restart at the first page when the path filter changes. */ (event) => { setQuery(event.target.value); setPage(0); }}
          className="w-full rounded border border-border bg-bg px-2 py-1" />
        <PageSteps page={currentPage} total={matches.length} previous="Previous files" next="Next files" onPage={setPage}
          unit={query ? `matches · ${tree.paths.length} files total` : "files"} />
      </div>
      {entries ? <FileTree key={`${query}-${currentPage}`} compact revealSelected
        selectedPath={path} entries={entries} onSelectDirectory={onSelectFolder}
        onSelectFile={onSelect && (/** Open the source file selected in the tree. */ (entry) => onSelect(entry.path))} /> : (
        <FlatPaths key={`${query}-${currentPage}`} paths={paths} path={path} onSelect={onSelect} onSelectFolder={onSelectFolder} />
      )}
    </aside>
  );
});

const actionButtonClass =
  "inline-flex items-center rounded-md border border-border bg-panel px-2.5 py-1 text-xs font-medium text-accent hover:border-accent/60 disabled:opacity-50";

/** Allow only public HTTPS URLs without embedded credentials. */
export function safeHttpsUrl(
  url: string | null | undefined,
  excludedHosts: readonly string[] = [],
): string | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" &&
      !excludedHosts.includes(parsed.hostname) &&
      !parsed.username &&
      !parsed.password
      ? parsed.href
      : null;
  } catch {
    return null;
  }
}

/** Choose the explicit path when available, otherwise entrypoint, README, or first path. */
export function selectSourcePath(
  tree: { paths: readonly string[]; entrypoints?: readonly string[] } | undefined,
  selected: string | null,
): string | undefined {
  if (!tree) return undefined;
  if (selected && tree.paths.includes(selected)) return selected;
  return (
    tree.entrypoints?.[0] ??
    tree.paths.find(/** Match README as default preview file. */ (entry) => /(^|\/)README\.md$/i.test(entry)) ??
    tree.paths[0]
  );
}

/** Keep source selection, preview and raw download together without expanding the full repository. */
export function SourceBrowser({ tree, path, details, onSelect, content, loading, error, rawUrl, onDownload, copied, onCopy }: {
  tree: SourceTree;
  path?: string;
  /** Facts about the open file shown beside its path, such as its mode and digest. */
  details?: ReactNode;
  onSelect: (path: string) => void;
  content?: string;
  loading: boolean;
  error: Error | null;
  rawUrl?: string;
  /** Saves the whole file when there is no raw URL, from text the page already read. */
  onDownload?: () => void;
  copied: boolean;
  onCopy: (value: string) => Promise<void>;
}) {
  const [downloadFailure, setDownloadFailure] = useState<{ url: string; message: string } | null>(null);
  const downloadError = downloadFailure && downloadFailure.url === rawUrl ? downloadFailure.message : null;
  const fallbackFilename = path?.split("/").at(-1) || "source";
  return (
    <div className="grid overflow-hidden rounded-lg border border-border lg:grid-cols-[300px_minmax(0,1fr)]">
      <SourcePaths tree={tree} path={path} onSelect={onSelect} />
      <section className="min-w-0" aria-label={path ? `Preview ${path}` : undefined}>
        <div className="flex flex-wrap items-center gap-3 border-b border-border px-4 py-3 text-xs">
          <span className="mr-auto break-all font-mono">{path}</span>
          {details}
          {content !== undefined && <button type="button" onClick={/** Copy the full source text. */ () => void onCopy(content)} className={actionButtonClass}>{copied ? "Copied" : "Copy"}</button>}
          {rawUrl ? (
            <PaidDownloadLink
              href={rawUrl}
              fallbackFilename={fallbackFilename}
              className={actionButtonClass}
              onError={(message) => setDownloadFailure(message ? { url: rawUrl, message } : null)}
            >
              Raw / download
            </PaidDownloadLink>
          ) : onDownload ? <button type="button" onClick={onDownload} className={actionButtonClass}>Raw / download</button> : null}
        </div>
        {downloadError ? <p role="alert" className="border-b border-border px-4 py-2 text-xs text-err">{downloadError}</p> : null}
        {loading ? <p className="p-5 text-muted">Loading file…</p>
          : error ? <p role="alert" className="p-5 text-warn">{error.message}</p>
            : <SourceCode content={content ?? ""} path={path ?? ""} download={Boolean(rawUrl || onDownload)} />}
      </section>
    </div>
  );
}
