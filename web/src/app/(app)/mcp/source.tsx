"use client";

import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { PaidDownloadLink, useScopedDownloadError } from "@/components/paid-download-link";
import { safeHttpsUrl, selectSourcePath, SourceBrowser } from "@/components/source-browser";
import { buttonVariants } from "@/components/ui/button";
import {
  fetchMcpFile,
  fetchMcpServer,
  fetchMcpTree,
  mcpArchiveUrl,
  mcpFileUrl,
  type McpServer,
} from "@/data/mcp-catalog-client";
import { useIdentity } from "@/lib/identity";

/** Build a Harbor `[[environment.mcp_servers]]` template for supported transports. */
function taskTomlSnippet(server: McpServer): string | null {
  const normalizedTransport = server.transport === "http" ? "streamable-http" : server.transport;
  if (
    normalizedTransport !== "stdio" &&
    normalizedTransport !== "sse" &&
    normalizedTransport !== "streamable-http"
  ) {
    return null;
  }
  const lines = [
    "# Set command/args or url to match how this server runs in your task container (see README)",
    "[[environment.mcp_servers]]",
    `name = ${JSON.stringify(server.slug)}`,
    `transport = ${JSON.stringify(normalizedTransport)}`,
  ];
  if (normalizedTransport === "sse" || normalizedTransport === "streamable-http") {
    lines.push('url = "<server-url>"');
  } else {
    lines.push('command = "<command>"');
    lines.push('args = ["<entrypoint>"]');
  }
  return lines.join("\n");
}

/** Single-view source browser and task TOML snippet for an MCP server. */
export function McpSource({
  slug,
  initialPath = null,
}: {
  slug: string;
  initialPath?: string | null;
}) {
  const { identity } = useIdentity();
  const [prevNav, setPrevNav] = useState({ slug, initialPath });
  const [selected, setSelected] = useState<string | null>(initialPath);
  const [copiedPath, setCopiedPath] = useState<string | null>(null);
  const [copiedSnippet, setCopiedSnippet] = useState(false);
  const [copyError, setCopyError] = useState<string | null>(null);
  const copyTokenRef = useRef(0);
  if (slug !== prevNav.slug || initialPath !== prevNav.initialPath) {
    if (slug !== prevNav.slug) setCopiedSnippet(false);
    setPrevNav({ slug, initialPath });
    setSelected(initialPath);
    setCopiedPath(null);
    setCopyError(null);
  }

  const server = useQuery({
    queryKey: ["mcp-server", identity.userId, slug],
    queryFn: /** Load MCP server metadata with request cancellation. */ ({ signal }) => fetchMcpServer(slug, signal),
    retry: false,
  });

  const tree = useQuery({
    queryKey: ["mcp-tree", identity.userId, slug, server.data?.digest],
    enabled: !!server.data,
    queryFn: /** Load the stored CAS source tree with request cancellation. */ ({ signal }) => fetchMcpTree(slug, signal),
    retry: false,
    refetchOnWindowFocus: false,
  });

  const [downloadError, setDownloadError] = useScopedDownloadError(`${slug}:${tree.data?.revision ?? ""}`);

  const path = useMemo(
    /** Prefer the selected path, then server entrypoints, README, or the first path. */
    () => selectSourcePath(tree.data, selected),
    [selected, tree.data],
  );

  useEffect(/** Invalidate in-flight clipboard writes when the server, previewed path, or query path changes. */ () => {
    copyTokenRef.current += 1;
  }, [slug, path, initialPath]);

  const file = useQuery({
    queryKey: ["mcp-file", identity.userId, slug, tree.data?.revision, path],
    enabled: !!tree.data && !!path,
    retry: false,
    queryFn: /** Load preview text for the active source path. */ ({ signal }) =>
      fetchMcpFile(slug, tree.data!.revision, path!, signal),
  });

  /** Keep the selected file path reflected in the browser URL. */
  const selectFile = useCallback((nextPath: string) => {
    copyTokenRef.current += 1;
    setSelected(nextPath);
    setCopiedPath(null);
    setCopyError(null);
    window.history.replaceState(null, "", `?${new URLSearchParams({ path: nextPath })}`);
  }, []);

  /** Copy file contents or TOML snippet with visible clipboard denial feedback. */
  async function copyText(value: string, kind: "file" | "snippet", activeKey?: string) {
    const token = ++copyTokenRef.current;
    setCopyError(null);
    setCopiedPath(null);
    setCopiedSnippet(false);
    try {
      await navigator.clipboard.writeText(value);
      if (copyTokenRef.current !== token) return;
      if (kind === "file") setCopiedPath(activeKey ?? null);
      else setCopiedSnippet(true);
    } catch {
      if (copyTokenRef.current !== token) return;
      setCopyError(
        kind === "file"
          ? "Could not copy. Try again or use Raw / download."
          : "Could not copy snippet. Select and copy the snippet text manually.",
      );
    }
  }

  const upstream = safeHttpsUrl(server.data?.upstream);
  const snippet = server.data ? taskTomlSnippet(server.data) : null;
  const copyFileKey = tree.data && path ? `${tree.data.revision}:${path}` : null;

  return (
    <div data-docs-target="mcp-source" tabIndex={-1} className="h-full overflow-y-auto">
      <div className="mx-auto max-w-[1500px] space-y-5 p-6">
        <Link href="/mcp" className="text-sm text-muted">
          ← MCP
        </Link>

        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="space-y-2">
            <h1 className="text-2xl font-semibold">{server.data?.name ?? slug}</h1>
            {server.data?.description && (
              <p className="max-w-3xl text-sm text-muted">{server.data.description}</p>
            )}
            {server.data && (
              <div className="flex flex-wrap gap-3 font-mono text-xs text-muted">
                <span>{server.data.group}</span>
                <span>{server.data.language}</span>
                <span>{server.data.transport}</span>
                {server.data.version_or_pin && <span>{server.data.version_or_pin}</span>}
                {server.data.license && <span>{server.data.license}</span>}
                {server.data.needs_credentials === true && (
                  <span className="text-warn">Credentials required</span>
                )}
              </div>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-3 text-sm">
            {tree.data && (
              <PaidDownloadLink
                href={mcpArchiveUrl(slug)}
                fallbackFilename={`${slug}.tar.gz`}
                className="rounded-md border border-border bg-panel px-3 py-1.5 font-medium text-accent"
                onError={setDownloadError}
              >
                Download source
              </PaidDownloadLink>
            )}
            {upstream && (
              <a
                href={upstream}
                target="_blank"
                rel="noreferrer"
                className="text-accent"
              >
                Upstream ↗
              </a>
            )}
          </div>
        </div>

        {downloadError && <p role="alert" className="text-sm text-err"><CreditRefusalText text={downloadError} /></p>}
        {copyError && <p role="alert" className="text-sm text-warn">{copyError}</p>}
        {server.error && (
          <p role="alert" className="rounded-lg border border-border p-4 text-sm text-warn">
            {server.error.message}
          </p>
        )}
        {tree.error && (
          <p role="alert" className="rounded-lg border border-border p-4 text-sm text-warn">
            {tree.error.message}
          </p>
        )}

        {server.data && (
          <section aria-labelledby="mcp-use-in-task" className="space-y-2 rounded-lg border border-border bg-panel p-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h2 id="mcp-use-in-task" className="text-sm font-medium">Use in a task</h2>
              {snippet && (
                <button
                  type="button"
                  onClick={/** Copy the task.toml MCP server block. */ () => void copyText(snippet, "snippet")}
                  className="rounded-md border border-border bg-bg px-3 py-1 text-xs font-medium text-accent"
                >
                  {copiedSnippet ? "Copied snippet" : "Copy snippet"}
                </button>
              )}
            </div>
            {snippet ? (
              <pre className="overflow-x-auto rounded border border-border bg-bg p-3 font-mono text-xs">
                <code>{snippet}</code>
              </pre>
            ) : (
              <p className="text-sm text-muted">
                Transport <code>{server.data.transport}</code> requires manual <code>[[environment.mcp_servers]]</code> configuration — check the README.
              </p>
            )}
          </section>
        )}

        {server.data && tree.isPending && <p className="text-sm text-muted">Reading source tree…</p>}

        {tree.data && (
          <>
            <div className="flex flex-wrap justify-between gap-3 text-xs text-muted">
              <span className="font-mono">
                {tree.data.repository} · {tree.data.revision}
              </span>
            </div>
            <SourceBrowser
              key={`${slug}-${tree.data.revision}-${initialPath ?? ""}`}
              tree={tree.data}
              path={path}
              onSelect={selectFile}
              content={file.data}
              loading={file.isFetching}
              error={file.error}
              errorAction={
                <PaidDownloadLink
                  href={mcpArchiveUrl(slug)}
                  fallbackFilename={`${slug}.tar.gz`}
                  className={buttonVariants({ variant: "secondary" })}
                  onError={setDownloadError}
                >
                  Download archive
                </PaidDownloadLink>
              }
              copied={!!copyFileKey && copiedPath === copyFileKey}
              onCopy={/** Copy the currently previewed MCP source file. */ (value) =>
                copyText(value, "file", copyFileKey ?? undefined)
              }
              rawUrl={path ? mcpFileUrl(slug, tree.data.revision, path, true) : undefined}
            />
          </>
        )}
      </div>
    </div>
  );
}
