"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CreditRefusalText } from "@/components/credit-refusal-text";
import { PaidDownloadLink, useScopedDownloadError } from "@/components/paid-download-link";
import { Button, buttonVariants } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { paletteForEntity } from "@/components/ui/entity-chip";
import { Tile, TileGrid } from "@/components/ui/tile-grid";
import type { AgentCatalogEntry } from "@/data/agent-catalog-client";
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
import { tabListKeyDown, underlineTabClass } from "@/lib/tabs";
import { cn, formatViewerTimestamp } from "@/lib/utils";

const STATUS_META = {
  discovered: ["Discovered", "neutral"],
  adapting: ["Adapting", "warn"],
  validated: ["Validated", "ok"],
  blocked: ["Blocked", "err"],
} as const satisfies Record<AgentCatalogEntry["status"], readonly [string, "neutral" | "warn" | "ok" | "err"]>;

const PALETTE_COLOR = {
  aqua: "var(--entity-aqua)",
  teal: "var(--entity-teal)",
  lime: "var(--entity-lime)",
  amber: "var(--entity-amber)",
  coral: "var(--entity-coral)",
  rose: "var(--entity-rose)",
} as const;

const CATEGORIES = [
  { origin: "harbor_native", title: "Harbor built-ins" },
  { origin: "benchmark_native", title: "Benchmark-native" },
] as const satisfies readonly { origin: AgentCatalogEntry["origin"]; title: string }[];

const CLI_PUSH_COMMAND = "se harness push ./my-harness";

/** Derive a concise two-character monogram from a harness display name. */
function harnessMonogram(name: string): string {
  const parts = name.trim().split(/[\s\-_]+/).filter(Boolean);
  if (parts.length >= 2) return `${parts[0]![0] ?? ""}${parts[1]![0] ?? ""}`.toUpperCase();
  return name.trim().slice(0, 2).toUpperCase() || "?";
}

/** Describe browsable source availability from the catalog's unavailability reasons. */
function sourceAvailability(item: AgentCatalogEntry): readonly [string, "neutral" | "warn"] {
  const hasOriginal = !item.originalUnavailable;
  const hasAdapter = !item.adapterUnavailable;
  if (hasOriginal && hasAdapter) return ["Original + adapter", "neutral"];
  if (hasOriginal) return ["Original only", "neutral"];
  if (hasAdapter) return ["Adapter only", "neutral"];
  return ["No source", "warn"];
}

/** Deterministic monogram badge colored from the shared entity palette. */
function HarnessMark({ id, name }: { id: string; name: string }) {
  const color = PALETTE_COLOR[paletteForEntity("harness", id)];
  return (
    <span
      aria-hidden="true"
      className="grid h-9 w-9 shrink-0 place-items-center rounded-[8px] font-mono text-xs font-semibold tracking-tight"
      style={{
        background: `color-mix(in oklab, ${color} 14%, transparent)`,
        color: `color-mix(in oklab, ${color} 84%, var(--text))`,
      }}
    >
      {harnessMonogram(name)}
    </span>
  );
}

/** Searchable upstream library and the caller's immutable local modifications. */
export function HarnessLibrary() {
  const { identity } = useIdentity();
  const searchParams = useSearchParams();
  const catalog = useAgentCatalog(identity.userId);
  const [query, setQuery] = useState("");
  const tabParam = searchParams.get("tab");
  const [prevTabParam, setPrevTabParam] = useState(tabParam);
  const [mine, setMine] = useState(/** Start on My harnesses when ?tab=mine is in the URL. */ () => tabParam === "mine");
  if (tabParam !== prevTabParam) {
    setPrevTabParam(tabParam);
    setMine(tabParam === "mine");
  }
  const [offset, setOffset] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [copiedCli, setCopiedCli] = useState(false);
  const [cliError, setCliError] = useState<string | null>(null);
  const [downloadFailure, setDownloadFailure] = useScopedDownloadError<{ id: string; message: string }>(
    `${mine}:${offset}:${query}`,
  );
  const [uploading, setUploading] = useState(false);
  const cache = useQueryClient();
  const [sourceId, setSourceId] = useState("");
  const [ref, setRef] = useState("");
  /** Switch tabs while keeping ?tab=mine synced in the browser URL. */
  function selectTab(nextMine: boolean) {
    setMine(nextMine);
    setPrevTabParam(nextMine ? "mine" : null);
    setCopiedCli(false);
    setCliError(null);
    const params = new URLSearchParams(window.location.search);
    if (nextMine) params.set("tab", "mine");
    else params.delete("tab");
    const suffix = params.toString();
    window.history.replaceState(null, "", suffix ? `${window.location.pathname}?${suffix}` : window.location.pathname);
  }
  /** Copy the CLI push snippet with feedback scoped beside the button. */
  async function copyCli() {
    setCopiedCli(false);
    setCliError(null);
    try {
      await navigator.clipboard.writeText(CLI_PUSH_COMMAND);
      setCopiedCli(true);
    } catch {
      setCliError("Could not copy command. Copy it manually.");
    }
  }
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
  const grouped = CATEGORIES.map(/** Partition filtered harnesses by origin while hiding empty sections. */ (category) => ({
    ...category,
    entries: items.filter(/** Select items belonging to this category. */ (item) => item.origin === category.origin),
  })).filter(/** Omit empty category sections. */ (category) => category.entries.length > 0);
  const libraryStatus = catalog.isPending && !catalog.data
    ? "Loading harnesses…"
    : catalog.error && !catalog.data
      ? ""
      : items.length === 0
        ? "No harnesses match your search."
        : `${items.length} ${items.length === 1 ? "harness" : "harnesses"} · Original source and Harbor integrations`;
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
      <div className="mx-auto max-w-6xl space-y-6 p-5">
        <h1 className="text-[22px] font-semibold leading-[1.3] text-text">Harnesses</h1>
        <div className="flex flex-col gap-3 border-b border-border pb-4 sm:flex-row sm:items-center sm:gap-4">
          <div role="tablist" aria-label="Harness views" onKeyDown={tabListKeyDown} className="flex items-center gap-4">
            <button
              type="button"
              role="tab"
              id="harnesses-library-tab"
              aria-selected={!mine}
              aria-controls={!mine ? "harnesses-library-panel" : undefined}
              tabIndex={!mine ? 0 : -1}
              data-docs-follow-target="harnesses-library"
              onClick={/** Show the public harness catalog. */ () => selectTab(false)}
              className={cn("min-h-7 py-1 text-[13px]", underlineTabClass(!mine))}
            >
              Library
            </button>
            <button
              type="button"
              role="tab"
              id="harnesses-mine-tab"
              aria-selected={mine}
              aria-controls={mine ? "harnesses-mine-panel" : undefined}
              tabIndex={mine ? 0 : -1}
              data-docs-follow-target="harnesses-mine"
              onClick={/** Show the user’s private harness versions. */ () => selectTab(true)}
              className={cn("min-h-7 py-1 text-[13px]", underlineTabClass(mine))}
            >
              My harnesses
            </button>
          </div>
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
            className="w-full rounded-lg border border-field-border bg-panel px-3 py-1.5 text-sm text-text sm:ml-auto sm:w-64"
          />
        </div>
        {(error || (!mine && catalog.error) || (mine && versions.error)) && (
          <div role="alert" className="flex flex-wrap items-center gap-3 text-sm text-warn">
            <span>{error || (mine ? versions.error?.message : catalog.error?.message)}</span>
            {!mine && catalog.error && (
              <Button
                type="button"
                variant="default"
                disabled={catalog.isFetching}
                onClick={/** Retry loading the public catalog. */ () => void catalog.refetch()}
              >
                Retry library
              </Button>
            )}
          </div>
        )}
        {mine ? (
          <div
            role="tabpanel"
            id="harnesses-mine-panel"
            aria-labelledby="harnesses-mine-tab"
            data-docs-target="harnesses-mine"
            tabIndex={-1}
            className="space-y-6"
          >
            <section className="surface-card space-y-4 p-5">
              <div className="flex flex-wrap items-center justify-between gap-3 text-sm">
                <p className="flex flex-wrap items-center gap-2 text-muted">
                  <span>Edit locally, then</span>
                  <code className="rounded bg-elev px-2 py-0.5 font-mono text-xs text-text">{CLI_PUSH_COMMAND}</code>
                  <Button type="button" variant="default" onClick={/** Copy the CLI push command. */ () => void copyCli()}>
                    {copiedCli ? "Copied" : "Copy"}
                  </Button>
                  <span>Versions are private.</span>
                  {cliError ? <span role="alert" className="text-xs text-warn">{cliError}</span> : null}
                </p>
                <label className={cn(
                  buttonVariants({ variant: "secondary" }),
                  "cursor-pointer focus-within:outline-2 focus-within:outline-offset-1 focus-within:outline-accent",
                  uploading && "pointer-events-none opacity-40",
                )}>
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
              <div className="flex flex-wrap items-center gap-2.5 border-t border-border-soft pt-4 text-sm">
                <span className="text-muted">Import</span>
                <select
                  aria-label="Connected repository"
                  value={sourceId}
                  onChange={/** Remember the repository selected for import. */ (event) => setSourceId(event.target.value)}
                  className="h-7 rounded-lg border border-field-border bg-elev px-2.5 text-xs text-text"
                >
                  <option value="">Choose connected repository</option>
                  {repositories.data?.map(/** Render a connected repository option. */ (repo) => (
                    <option key={repo.source_id} value={repo.source_id}>
                      {repo.full_name}
                    </option>
                  ))}
                </select>
                <span className="text-muted">at</span>
                <input
                  aria-label="Repository revision"
                  placeholder="Default branch, tag, or commit"
                  value={ref}
                  onChange={/** Remember the requested branch, tag, or revision. */ (event) => setRef(event.target.value)}
                  className="h-7 min-w-[16rem] flex-1 rounded-lg border border-field-border bg-elev px-2.5 text-xs text-text sm:w-64 sm:flex-none"
                />
                <Button
                  type="button"
                  variant="primary"
                  disabled={!sourceId || uploading}
                  onClick={/** Start importing the selected repository. */ () => void importRepository()}
                >
                  Import version
                </Button>
                <Link href="/settings?section=repositories" className={buttonVariants({ variant: "ghost" })}>
                  Connect a repository
                </Link>
                {repositories.error && (
                  <p role="alert" className="w-full text-xs text-warn">{repositories.error.message}</p>
                )}
              </div>
            </section>
            {versions.isPending ? (
              <p role="status" className="text-sm text-muted">Loading your harnesses…</p>
            ) : (
              <>
                {versions.data && versions.data.length > 0 && (
                  <TileGrid as="ul">
                    {versions.data.map(/** Render a saved version card with source link and download pill. */ (item) => (
                      <Tile as="li" key={item.version_id} className="gap-3 p-4">
                        <div>
                          <h2 className="text-[14px] font-semibold leading-[1.4]">
                            <Link href={`/harnesses/versions/${item.version_id}`} className="hover:text-accent">
                              {item.name}
                            </Link>
                          </h2>
                          <p className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-muted tabular-nums">
                            <span className="font-mono" title={item.digest}>{item.digest.slice(0, 19)}</span>
                            <span aria-hidden="true">·</span>
                            <time dateTime={item.created_at} suppressHydrationWarning>
                              {formatViewerTimestamp(item.created_at)}
                            </time>
                          </p>
                        </div>
                        <div className="mt-auto flex flex-wrap items-center gap-2 pt-1">
                          <PaidDownloadLink
                            className={buttonVariants({ variant: "secondary" })}
                            href={privateHarnessUrl(item.version_id, "archive")}
                            fallbackFilename={`harness-${item.version_id}.tar.gz`}
                            onError={(message) =>
                              setDownloadFailure(message ? { id: item.version_id, message } : null)
                            }
                          >
                            Download version
                          </PaidDownloadLink>
                        </div>
                        {downloadFailure?.id === item.version_id ? (
                          <p role="alert" className="text-xs text-err">
                            <CreditRefusalText text={downloadFailure.message} />
                          </p>
                        ) : null}
                      </Tile>
                    ))}
                  </TileGrid>
                )}
                {versions.data?.length === 0 && (
                  <p className="py-12 text-sm text-muted">
                    {query ? "No saved versions match your search." : offset > 0
                      ? "No more saved versions. Return to the previous page."
                      : "Your modified harnesses will appear here after you push or upload them."}
                  </p>
                )}
              </>
            )}
            <nav aria-label="Saved versions pages" className="flex flex-wrap items-center justify-between gap-4 text-sm">
              <Button
                type="button"
                variant="default"
                disabled={offset === 0 || versions.isFetching || uploading}
                onClick={/** Show the previous page of private versions. */ () => setOffset(Math.max(0, offset - 200))}
              >
                Previous page
              </Button>
              <span className="text-xs text-muted tabular-nums">Page {offset / 200 + 1} · Up to 200 versions per page</span>
              <Button
                type="button"
                variant="default"
                disabled={versions.data?.length !== 200 || versions.isFetching || uploading}
                onClick={/** Show the next page of private versions. */ () => setOffset(offset + 200)}
              >
                Next page
              </Button>
            </nav>
          </div>
        ) : (
          <div
            role="tabpanel"
            id="harnesses-library-panel"
            aria-labelledby="harnesses-library-tab"
            data-docs-target="harnesses-library"
            tabIndex={-1}
            className="space-y-6"
          >
            <p role="status" aria-live="polite" className="min-h-4 text-xs text-muted tabular-nums">
              {libraryStatus}
            </p>
            {grouped.map(/** Render each populated origin category as a TileGrid section. */ (category) => (
              <section key={category.origin} className="space-y-3">
                <div className="flex items-baseline gap-2">
                  <h2 className="section-label">{category.title}</h2>
                  <span className="font-mono text-xs text-faint tabular-nums">{category.entries.length}</span>
                </div>
                <TileGrid as="ul">
                  {category.entries.map(/** Render a categorized harness card linking to its source browser. */ (item) => {
                    const [availabilityLabel, availabilityTone] = sourceAvailability(item);
                    const statusMeta = item.status ? STATUS_META[item.status] : null;
                    return (
                      <Tile as="li" key={item.id}>
                        <Link
                          href={`/harnesses/${item.id}`}
                          className="group flex h-full flex-col gap-3 rounded-[16px] p-4 transition-colors hover:bg-elev"
                        >
                          <div className="flex items-start gap-3">
                            <HarnessMark id={item.id} name={item.name} />
                            <div className="min-w-0 flex-1">
                              <h3 className="truncate text-[14px] font-semibold leading-[1.4] text-text group-hover:text-accent">
                                {item.name}
                              </h3>
                              <p className="truncate text-xs text-faint">
                                {item.origin === "harbor_native" ? "Harbor" : item.family}
                              </p>
                            </div>
                          </div>
                          {item.description ? (
                            <p className="line-clamp-2 text-[13px] leading-snug text-muted">
                              {item.description}
                            </p>
                          ) : null}
                          <div className="mt-auto flex flex-wrap items-center gap-1.5 pt-1">
                            <Chip tone={availabilityTone}>{availabilityLabel}</Chip>
                            {statusMeta ? <Chip tone={statusMeta[1]}>{statusMeta[0]}</Chip> : null}
                          </div>
                        </Link>
                      </Tile>
                    );
                  })}
                </TileGrid>
              </section>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
