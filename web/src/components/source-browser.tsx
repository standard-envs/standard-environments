"use client";

import { memo, type ReactNode, useMemo, useState } from "react";
/** A source tree as the browser reads it: every file path and the sizes it knows. */
export interface SourceTree {
  readonly paths: readonly string[];
  readonly sizes: Readonly<Record<string, number>>;
}
import type { ManifestEntry } from "@/data/dataset-client";
import { CreditRefusalText } from "@/components/credit-refusal-text";
import { FileTree } from "@/components/file-tree";
import { PaidDownloadLink, useScopedDownloadError } from "@/components/paid-download-link";
import { SourceCode } from "@/components/source-code";
import { Button, buttonVariants } from "@/components/ui/button";
import { CODE_LANGUAGE_METADATA } from "@/lib/code-language-metadata";

const PAGE_SIZE = 500;
const MAX_TREE_ENTRIES = 2000;

const BINARY_EXTENSIONS = new Set([
  "bin", "zip", "tar", "gz", "tgz", "xz", "bz2", "7z", "png", "jpg", "jpeg", "gif", "webp",
  "ico", "avif", "pdf", "woff", "woff2", "ttf", "otf", "so", "dylib", "dll", "exe", "wasm",
  "pyc", "pyo", "class", "jar", "parquet", "sqlite", "db", "pt", "pth", "onnx", "safetensors",
  "npy", "npz", "mp3", "mp4", "wav", "ogg", "webm", "mov",
]);

const SOURCE_EXTENSIONS = new Set([
  ...CODE_LANGUAGE_METADATA
    .filter((lang) => !["json", "yaml"].includes(lang.id))
    .flatMap((lang) => [...(lang.extensions ?? []), ...(lang.aliases ?? [])]),
  "md", "txt", "cfg", "conf",
]);

const DATA_OR_LOCK_EXTENSIONS = new Set(["lock", "csv", "xml", "html", "sql", "json", "yaml", "yml"]);

/** Return the lowercase file extension without its leading dot, or empty string. */
function extensionOf(path: string): string {
  const base = path.slice(path.lastIndexOf("/") + 1);
  const dot = base.lastIndexOf(".");
  return dot > 0 ? base.slice(dot + 1).toLowerCase() : "";
}

/** Identify archive, image, media, and compiled extensions that cannot preview as UTF-8 text. */
function isLikelyBinaryPath(path: string): boolean {
  return BINARY_EXTENSIONS.has(extensionOf(path));
}

/** Identify source code, script, and doc extensions preferred over data or lock files. */
function isPreferredSourcePath(path: string): boolean {
  return SOURCE_EXTENSIONS.has(extensionOf(path));
}

/** Identify common extensionless entry files such as Dockerfile and Makefile. */
function isEntryFileName(path: string): boolean {
  return /(^|\/)(Dockerfile|Makefile)$/i.test(path);
}

/** Identify data, markup, and lock extensions ranked behind source files. */
function isDataOrLockPath(path: string): boolean {
  return DATA_OR_LOCK_EXTENSIONS.has(extensionOf(path));
}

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

const collator = new Intl.Collator();

/** Build directory entries and missing ancestors for one folder page within the tree budget. */
function folderEntries(folders: readonly string[]): ManifestEntry[] | null {
  const entries = new Map<string, ManifestEntry>();
  for (const folder of folders) {
    if (entries.has(folder)) continue;
    const missing: string[] = [folder];
    for (let cut = folder.lastIndexOf("/"); cut > 0; cut = folder.lastIndexOf("/", cut - 1)) {
      const parent = folder.slice(0, cut);
      if (entries.has(parent)) break;
      missing.push(parent);
    }
    if (entries.size + missing.length > MAX_TREE_ENTRIES) return null;
    for (const path of missing) {
      entries.set(path, {
        path, directory: true, sizeBytes: null, mode: null, digest: null,
      });
    }
  }
  return [...entries.values()];
}

/** Every folder above *paths*, each once, ordered shallowest-first then alphabetically. */
function foldersOf(paths: readonly string[]): string[] {
  const depths = new Map<string, number>();
  for (const path of paths) {
    let depth = 0;
    for (let cut = path.indexOf("/"); cut !== -1; cut = path.indexOf("/", cut + 1)) {
      const folder = path.slice(0, cut);
      if (!depths.has(folder)) depths.set(folder, depth);
      depth += 1;
    }
  }
  return [...depths.keys()].sort((a, b) => (depths.get(a)! - depths.get(b)!) || collator.compare(a, b));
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
      {total > PAGE_SIZE ? (
        <div className="flex justify-between gap-3">
          <Button type="button" variant="default" disabled={page === 0} onClick={/** Show the rows before these. */ () => onPage(page - 1)}>{previous}</Button>
          <Button type="button" variant="default" disabled={start + PAGE_SIZE >= total} onClick={/** Show the rows after these. */ () => onPage(page + 1)}>{next}</Button>
        </div>
      ) : null}
    </>
  );
}

/** The full paths of one page of files or folders, paging ancestor folders in mixed mode. */
function FlatPaths({ paths, path, onSelect, onSelectFolder, prePagedFolders = false }: {
  paths: readonly string[];
  path?: string;
  onSelect?: (path: string) => void;
  onSelectFolder?: (path: string) => void;
  prePagedFolders?: boolean;
}) {
  const [page, setPage] = useState(0);
  const listAncestors = onSelectFolder !== undefined && !prePagedFolders;
  const rows = useMemo(/** Derive ancestor folders only when caller passed file paths. */ () => listAncestors ? foldersOf(paths) : paths, [paths, listAncestors]);
  const currentPage = Math.min(page, Math.max(0, Math.ceil(rows.length / PAGE_SIZE) - 1));
  const start = currentPage * PAGE_SIZE;
  const visible = prePagedFolders ? rows : rows.slice(start, start + PAGE_SIZE);
  return (
    <div className="space-y-1 p-3 text-xs">
      <p>Showing full paths because this page has deeply nested folders.</p>
      {listAncestors && <PageSteps page={currentPage} total={rows.length} unit="folders above these files" previous="Previous folders" next="Next folders" onPage={setPage} />}
      {visible.map(/** Render a selectable full path when nesting exceeds the tree budget. */ (entry) => <button key={entry} title={entry}
        aria-current={path === entry ? "true" : undefined}
        className="block w-full break-all text-left font-mono"
        onClick={/** Pick this folder, or open this file, from the flat path list. */ () => (onSelectFolder ?? onSelect)?.(entry)}>{entry}</button>)}
    </div>
  );
}

/** Search all paths or folders while rendering one page; *onSelect* opens files and
 *  *onSelectFolder* picks folders. */
export const SourcePaths = memo(function SourcePaths({ tree, path, onSelect, onSelectFolder }: {
  tree: SourceTree;
  path?: string;
  onSelect?: (path: string) => void;
  onSelectFolder?: (path: string) => void;
}) {
  const folderMode = onSelectFolder !== undefined && onSelect === undefined;
  const allFolders = useMemo(/** Extract unique folders once when picking folders. */ () => folderMode ? foldersOf(tree.paths) : [], [folderMode, tree.paths]);
  const sourceRows = folderMode ? allFolders : tree.paths;
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(/** Open the page containing the initially selected path. */ () => Math.floor(Math.max(0, sourceRows.indexOf(path ?? "")) / PAGE_SIZE));
  const matches = useMemo(/** Filter the complete row list before pagination. */ () => {
    const needle = query.toLowerCase();
    return needle ? sourceRows.filter(/** Match a row against the case-insensitive search. */ (entry) => entry.toLowerCase().includes(needle)) : sourceRows;
  }, [sourceRows, query]);
  const pageCount = Math.max(1, Math.ceil(matches.length / PAGE_SIZE));
  const currentPage = Math.min(page, pageCount - 1);
  const start = currentPage * PAGE_SIZE;
  const pageRows = useMemo(/** Select the bounded page of matching paths or folders. */ () => matches.slice(start, start + PAGE_SIZE), [matches, start]);
  const entries = useMemo(/** Build bounded tree entries for the visible page. */ () => folderMode ? folderEntries(pageRows) : pageEntries(pageRows, tree.sizes), [folderMode, pageRows, tree.sizes]);
  const itemLabel = folderMode ? "folders" : "files";
  const unit = query ? `matches · ${sourceRows.length} ${itemLabel} total` : itemLabel;
  return (
    <aside className={`max-h-[75vh] overflow-auto bg-panel ${onSelect ? "border-b border-border lg:border-b-0" : "rounded-md"}`}>
      <div className="space-y-2 border-b border-border p-3 text-xs">
        <input type="search" aria-label="Search source paths" placeholder="Search source paths…"
          value={query} onChange={/** Restart at the first page when the path filter changes. */ (event) => { setQuery(event.target.value); setPage(0); }}
          className="w-full rounded border border-field-border bg-bg px-2 py-1" />
        <PageSteps page={currentPage} total={matches.length} unit={unit}
          previous={folderMode ? "Previous folders" : "Previous files"}
          next={folderMode ? "Next folders" : "Next files"} onPage={setPage} />
      </div>
      {folderMode && matches.length === 0 ? (
        <p className="p-3.5 font-mono text-[11.5px] text-faint">
          {query ? "No folders match." : "This repository has no folders."}
        </p>
      ) : entries ? <FileTree key={`${query}-${currentPage}`} compact revealSelected
        selectedPath={path} entries={entries} onSelectDirectory={onSelectFolder}
        onSelectFile={onSelect && (/** Open the source file selected in the tree. */ (entry) => onSelect(entry.path))} /> : (
        <FlatPaths key={`${query}-${currentPage}`} paths={pageRows} path={path} onSelect={onSelect} onSelectFolder={onSelectFolder} prePagedFolders={folderMode} />
      )}
    </aside>
  );
});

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

/** Choose the explicit path, else a non-binary entrypoint, README, config, text, or first path. */
export function selectSourcePath(
  tree: { paths: readonly string[]; entrypoints?: readonly string[] } | undefined,
  selected: string | null,
): string | undefined {
  if (!tree) return undefined;
  if (selected && tree.paths.includes(selected)) return selected;
  const entrypoint = tree.entrypoints?.[0];
  return (
    (entrypoint && !isLikelyBinaryPath(entrypoint) ? entrypoint : undefined) ??
    tree.paths.find(/** Match README as default preview file. */ (entry) => /(^|\/)README\.md$/i.test(entry)) ??
    tree.paths.find(/** Match project manifest config before other files. */ (entry) => /(^|\/)(se|ge|task)\.toml$/i.test(entry)) ??
    tree.paths.find(/** Match source code and doc extensions ahead of data or lock files. */ (entry) => isPreferredSourcePath(entry)) ??
    tree.paths.find(/** Match extensionless entry files before data or lock files. */ (entry) => isEntryFileName(entry)) ??
    tree.paths.find(/** Prefer non-binary non-data files before YAML/JSON/lock/CSV files. */ (entry) => !isLikelyBinaryPath(entry) && !isDataOrLockPath(entry)) ??
    tree.paths.find(/** Skip known binary extensions when any other file exists. */ (entry) => !isLikelyBinaryPath(entry)) ??
    entrypoint ??
    tree.paths[0]
  );
}

/** Keep source selection, preview and raw download together without expanding the full repository. */
export function SourceBrowser({ tree, path, details, onSelect, content, loading, error, errorAction, rawUrl, onDownload, copied, onCopy }: {
  tree: SourceTree;
  path?: string;
  /** Facts about the open file shown beside its path, such as its mode and digest. */
  details?: ReactNode;
  onSelect: (path: string) => void;
  content?: string;
  loading: boolean;
  error: Error | null;
  /** Optional inline action rendered beside a preview error, such as Download archive. */
  errorAction?: ReactNode;
  rawUrl?: string;
  /** Saves the whole file when there is no raw URL, from text the page already read. */
  onDownload?: () => void;
  copied: boolean;
  onCopy: (value: string) => Promise<void>;
}) {
  const [downloadError, setDownloadError] = useScopedDownloadError(rawUrl);
  const fallbackFilename = path?.split("/").at(-1) || "source";
  return (
    <div className="grid overflow-hidden rounded-lg border border-border bg-panel lg:grid-cols-[300px_minmax(0,1fr)]">
      <SourcePaths tree={tree} path={path} onSelect={onSelect} />
      <section className="min-w-0 border-border lg:border-l" aria-label={path ? `Preview ${path}` : undefined}>
        <div className="flex flex-wrap items-center gap-3 border-b border-border px-4 py-3 text-xs">
          <span className="mr-auto break-all font-mono">{path}</span>
          {details}
          {content !== undefined && (
            <Button type="button" variant="secondary"
              onClick={/** Copy the full source text. */ () => void onCopy(content)}>
              {copied ? "Copied" : "Copy"}
            </Button>
          )}
          {rawUrl ? (
            <PaidDownloadLink
              href={rawUrl}
              fallbackFilename={fallbackFilename}
              className={buttonVariants({ variant: "secondary" })}
              onError={setDownloadError}
            >
              Raw / download
            </PaidDownloadLink>
          ) : onDownload ? (
            <Button type="button" variant="secondary" onClick={onDownload}>
              Raw / download
            </Button>
          ) : null}
        </div>
        {downloadError ? <p role="alert" className="border-b border-border px-4 py-2 text-xs text-err"><CreditRefusalText text={downloadError} /></p> : null}
        {loading ? <p className="p-5 text-muted">Loading file…</p>
          : error ? (
            <div role="alert" className="flex flex-wrap items-center gap-3 p-5 text-sm text-warn">
              <span>{error.message}</span>
              {errorAction}
            </div>
          ) : <SourceCode content={content ?? ""} path={path ?? ""} download={Boolean(rawUrl || onDownload)} />}
      </section>
    </div>
  );
}
