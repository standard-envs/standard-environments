"use client";

import Link from "next/link";
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CreditRefusalText } from "@/components/credit-refusal-text";
import { PaidDownloadLink, useScopedDownloadError } from "@/components/paid-download-link";
import { WorkspaceHeader } from "@/components/workspace-header";
import { useAgentCatalog } from "@/data/agent-catalog-hooks";
import {
  harnessRequest,
  privateHarnessUrl,
  harnessVersionSchema,
  harnessVersionsSchema,
} from "@/data/harness-client";
import { useIdentity } from "@/lib/identity";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { fetchRepoSources } from "@/data/repo-sources-client";

/** Searchable upstream library and the caller's immutable local modifications. */
export function HarnessLibrary() {
  const { identity } = useIdentity();
  const catalog = useAgentCatalog(identity.userId);
  const [query, setQuery] = useState("");
  const [mine, setMine] = useState(false);
  const [offset, setOffset] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [downloadFailure, setDownloadFailure] = useScopedDownloadError<{ id: string; message: string }>(
    `${mine}:${offset}:${query}`,
  );
  const [uploading, setUploading] = useState(false);
  const cache = useQueryClient();
  const [sourceId, setSourceId] = useState("");
  const [ref, setRef] = useState("");
  const repositories = useQuery({
    queryKey: ["harness-repositories", identity.userId],
    queryFn: /** Load connected repositories with request cancellation. */ ({ signal }) => fetchRepoSources(signal),
    enabled: mine,
  });
  /** Save either transport with one loading, error and cache refresh lifecycle. */
  async function saveVersion(request: () => Promise<unknown>, fallback: string) {
    setUploading(true);
    setError(null);
    try {
      await request();
      setOffset(0);
      setQuery("");
      await cache.invalidateQueries({
        queryKey: ["harness-versions", identity.userId],
      });
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : fallback);
    } finally {
      setUploading(false);
    }
  }
  /** Import a selected repository revision without updating earlier versions. */
  async function importRepository() {
    await saveVersion(/** Import the selected repository at the requested ref. */ () => harnessRequest("/imports", harnessVersionSchema, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source_id: sourceId, ref: ref || null }),
    }), "Import failed");
  }
  const versions = useQuery({
    queryKey: ["harness-versions", identity.userId, offset, query],
    queryFn: /** Load the current page of matching private versions. */ ({ signal }) => harnessRequest(`/versions?${new URLSearchParams({ limit: "200", offset: String(offset), q: query })}`, harnessVersionsSchema, { signal }),
    enabled: mine,
  });
  // Both Library and My harnesses keep cached rows beside a failed reread, so either tab marks once its list has data.
  useMarkContent(queryView(mine ? versions : catalog, { keepsData: true }) === "content");
  const search = query.trim().toLowerCase();
  const items = (catalog.data?.items ?? []).filter(/** Match catalog identifiers, descriptions, and associated benchmarks. */ (item) =>
    [item.name, item.id, item.family, item.description, ...item.benchmarkIds]
      .join(" ")
      .toLowerCase()
      .includes(search),
  );
  /** Upload through the same bounded archive endpoint used by se harness push. */
  async function upload(file: File) {
    await saveVersion(/** Upload the selected gzip archive as a private version. */ () => harnessRequest("/versions", harnessVersionSchema, {
      method: "POST",
      body: file,
      headers: { "Content-Type": "application/gzip" },
    }), "Upload failed");
  }
  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        title="Harnesses"
        description="Explore the code. Make it your own."
      />
      <div className="mx-auto max-w-6xl space-y-6 p-5">
        <div className="flex flex-wrap items-center gap-4 border-b border-border pb-4">
          <button
            data-docs-follow-target="harnesses-library"
            aria-pressed={!mine}
            onClick={/** Show the public harness catalog. */ () => setMine(false)}
            className={!mine ? "text-accent" : "text-muted"}
          >
            Library
          </button>
          <button
            data-docs-follow-target="harnesses-mine"
            aria-pressed={mine}
            onClick={/** Show the user’s private harness versions. */ () => setMine(true)}
            className={mine ? "text-accent" : "text-muted"}
          >
            My harnesses
          </button>
          <input
            type="search"
            aria-label="Search harnesses"
            placeholder="Search harnesses…"
            value={query}
            maxLength={200}
            onChange={/** Restart pagination when the search changes. */ (event) => {
              setQuery(event.target.value);
              setOffset(0);
            }}
            className="ml-auto rounded-lg border border-border bg-bg px-3 py-2 text-sm"
          />
        </div>
        {(error || (!mine && catalog.error) || (mine && versions.error)) && (
          <p role="alert" className="text-warn">
            {error || (mine ? versions.error?.message : catalog.error?.message)}
            {!mine && catalog.error && (
              <button
                className="ml-3 text-accent disabled:opacity-50"
                disabled={catalog.isFetching}
                onClick={/** Retry loading the public catalog. */ () => void catalog.refetch()}
              >
                Retry library
              </button>
            )}
          </p>
        )}
        {mine ? (
          <div data-docs-target="harnesses-mine" tabIndex={-1} className="space-y-6">
            <div className="flex flex-wrap items-center justify-between gap-4 text-sm">
              <p className="text-muted">
                Edit locally, then <code>se harness push ./my-harness</code>.
                Versions are private.
              </p>
              <label className="cursor-pointer rounded-lg border border-border px-3 py-2">
                {uploading ? "Uploading…" : "Upload .tar.gz"}
                <input
                  disabled={uploading}
                  type="file"
                  accept=".tar.gz,.tgz"
                  className="sr-only"
                  onChange={/** Upload the chosen file and allow selecting it again. */ (event) => {
                    const file = event.target.files?.[0];
                    if (file) void upload(file);
                    event.target.value = "";
                  }}
                />
              </label>
            </div>
            <div className="flex flex-wrap items-center gap-3 text-sm">
              <select
                aria-label="Connected repository"
                value={sourceId}
                onChange={/** Remember the repository selected for import. */ (event) => setSourceId(event.target.value)}
                className="rounded border border-border bg-bg p-2"
              >
                <option value="">Choose connected repository</option>
                {repositories.data?.map(/** Render a connected repository option. */ (repo) => (
                  <option key={repo.source_id} value={repo.source_id}>
                    {repo.full_name}
                  </option>
                ))}
              </select>
              <input
                aria-label="Repository revision"
                placeholder="Default branch, tag, or commit"
                value={ref}
                onChange={/** Remember the requested branch, tag, or revision. */ (event) => setRef(event.target.value)}
                className="rounded border border-border bg-bg p-2"
              />
              <button
                disabled={!sourceId || uploading}
                onClick={/** Start importing the selected repository. */ () => void importRepository()}
                className="text-accent disabled:opacity-50"
              >
                Import version
              </button>
              <Link href="/settings?section=repositories" className="text-muted">
                Connect a repository
              </Link>
              {repositories.error && (
                <p role="alert">{repositories.error.message}</p>
              )}
            </div>
            {versions.isPending ? (
              <p>Loading your harnesses…</p>
            ) : (
              <div className="divide-y divide-border">
                {versions.data?.map(/** Render a saved version with its source and download actions. */ (item) => (
                    <article
                      key={item.version_id}
                      className="flex flex-wrap items-center justify-between gap-3 py-4"
                    >
                      <div>
                        <h2 className="font-medium">
                          <Link href={`/harnesses/versions/${item.version_id}`}>
                            {item.name}
                          </Link>
                        </h2>
                        <p className="mt-1 font-mono text-xs text-muted">
                          {item.digest.slice(0, 19)} ·{" "}
                          {new Date(item.created_at).toLocaleString()}
                        </p>
                      </div>
                      <PaidDownloadLink
                        className="text-sm text-accent"
                        href={privateHarnessUrl(item.version_id, "archive")}
                        fallbackFilename={`harness-${item.version_id}.tar.gz`}
                        onError={(message) =>
                          setDownloadFailure(message ? { id: item.version_id, message } : null)
                        }
                      >
                        Download version
                      </PaidDownloadLink>
                      {downloadFailure?.id === item.version_id ? (
                        <p role="alert" className="w-full text-xs text-err">
                          <CreditRefusalText text={downloadFailure.message} />
                        </p>
                      ) : null}
                    </article>
                  ))}
                {versions.data?.length === 0 && (
                  <p className="py-12 text-muted">
                    {query ? "No saved versions match your search." : offset > 0
                      ? "No more saved versions. Return to the previous page."
                      : "Your modified harnesses will appear here after you push or upload them."}
                  </p>
                )}
              </div>
            )}
            <nav aria-label="Saved versions pages" className="flex items-center justify-between gap-4 text-sm">
              <button
                disabled={offset === 0 || versions.isFetching || uploading}
                onClick={/** Show the previous page of private versions. */ () => setOffset(Math.max(0, offset - 200))}
                className="text-accent disabled:opacity-50"
              >Previous page</button>
              <span className="text-muted">Page {offset / 200 + 1} · Up to 200 versions per page</span>
              <button
                disabled={versions.data?.length !== 200 || versions.isFetching || uploading}
                onClick={/** Show the next page of private versions. */ () => setOffset(offset + 200)}
                className="text-accent disabled:opacity-50"
              >Next page</button>
            </nav>
          </div>
        ) : (
          <div data-docs-target="harnesses-library" tabIndex={-1} className="space-y-6">
            <p className="text-xs text-muted">
              {items.length} harnesses · Original source and Harbor integrations
            </p>
            {catalog.isPending && <p>Loading harnesses…</p>}
            <div className="divide-y divide-border">
              {items.map(/** Link each catalog result to its source browser. */ (item) => (
                <Link
                  key={item.id}
                  href={`/harnesses/${item.id}`}
                  className="group grid gap-2 py-4 sm:grid-cols-[220px_1fr_24px]"
                >
                  <div>
                    <h2 className="font-medium group-hover:text-accent">
                      {item.name}
                    </h2>
                    <p className="mt-1 text-xs text-faint">
                      {item.origin === "harbor_native" ? "Harbor" : item.family}
                    </p>
                  </div>
                  <p className="line-clamp-2 text-sm text-muted">
                    {item.description}
                  </p>
                  <span aria-hidden className="text-muted">
                    →
                  </span>
                </Link>
              ))}
            </div>
            {!catalog.isPending && !catalog.error && items.length === 0 && (
              <p>No harnesses match your search.</p>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
