"use client";

import { memo, useMemo, useState } from "react";
import type { HarnessTree } from "@/data/harness-client";
import type { ManifestEntry } from "@/data/dataset-client";
import { FileTree } from "@/components/file-tree";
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

/** Search all paths while constructing and displaying only the current page. */
const SourcePaths = memo(function SourcePaths({ tree, path, onSelect }: {
  tree: HarnessTree;
  path?: string;
  onSelect: (path: string) => void;
}) {
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(() => Math.floor(Math.max(0, tree.paths.indexOf(path ?? "")) / PAGE_SIZE));
  const matches = useMemo(() => {
    const needle = query.toLowerCase();
    return needle ? tree.paths.filter((path) => path.toLowerCase().includes(needle)) : tree.paths;
  }, [tree.paths, query]);
  const pageCount = Math.max(1, Math.ceil(matches.length / PAGE_SIZE));
  const currentPage = Math.min(page, pageCount - 1);
  const start = currentPage * PAGE_SIZE;
  const paths = useMemo(() => matches.slice(start, start + PAGE_SIZE), [matches, start]);
  const entries = useMemo(() => pageEntries(paths, tree.sizes), [paths, tree.sizes]);
  return (
    <aside className="max-h-[75vh] overflow-auto border-b border-border lg:border-b-0 lg:border-r">
      <div className="space-y-2 border-b border-border p-3 text-xs">
        <input type="search" aria-label="Search source paths" placeholder="Search source paths…"
          value={query} onChange={(event) => { setQuery(event.target.value); setPage(0); }}
          className="w-full rounded border border-border bg-bg px-2 py-1" />
        <p>{matches.length ? start + 1 : 0}–{Math.min(start + PAGE_SIZE, matches.length)} of {matches.length}{query ? ` matches · ${tree.paths.length} files total` : " files"}</p>
        <div className="flex justify-between gap-3">
          <button disabled={currentPage === 0} onClick={() => setPage(currentPage - 1)}>Previous files</button>
          <button disabled={currentPage + 1 >= pageCount} onClick={() => setPage(currentPage + 1)}>Next files</button>
        </div>
      </div>
      {entries ? <FileTree key={`${query}-${currentPage}`} compact revealSelected
        selectedPath={path} entries={entries} onSelectFile={(entry) => onSelect(entry.path)} /> : (
        <div className="space-y-1 p-3 text-xs">
          <p>Showing full paths because this page has deeply nested folders.</p>
          {paths.map((entry) => <button key={entry} title={entry}
            aria-current={path === entry ? "true" : undefined}
            className="block w-full break-all text-left font-mono"
            onClick={() => onSelect(entry)}>{entry}</button>)}
        </div>
      )}
    </aside>
  );
});

/** Keep source selection, preview and raw download together without expanding the full repository. */
export function SourceBrowser({ tree, path, onSelect, content, loading, error, rawUrl, copied, onCopy }: {
  tree: HarnessTree;
  path?: string;
  onSelect: (path: string) => void;
  content?: string;
  loading: boolean;
  error: Error | null;
  rawUrl?: string;
  copied: boolean;
  onCopy: (value: string) => Promise<void>;
}) {
  return (
    <div className="grid overflow-hidden rounded-lg border border-border lg:grid-cols-[300px_minmax(0,1fr)]">
      <SourcePaths tree={tree} path={path} onSelect={onSelect} />
      <section className="min-w-0">
        <div className="flex flex-wrap items-center gap-3 border-b border-border px-4 py-3 text-xs">
          <span className="mr-auto break-all font-mono">{path}</span>
          {content !== undefined && <button onClick={() => void onCopy(content)}>{copied ? "Copied" : "Copy"}</button>}
          {rawUrl && <a href={rawUrl}>Raw / download</a>}
        </div>
        {loading ? <p className="p-5 text-muted">Loading file…</p>
          : error ? <p role="alert" className="p-5 text-warn">{error.message}</p>
            : <SourceCode content={content ?? ""} path={path ?? ""} />}
      </section>
    </div>
  );
}
