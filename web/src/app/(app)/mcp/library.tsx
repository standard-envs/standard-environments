"use client";

import Link from "next/link";
import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { WorkspaceHeader } from "@/components/workspace-header";
import { fetchMcpCatalog, type McpServer } from "@/data/mcp-catalog-client";
import { useIdentity } from "@/lib/identity";

/** Render the server's declared or statically parsed tool count. */
function formatToolCount(server: McpServer): string {
  if (server.tool_count !== null) return String(server.tool_count);
  return server.tool_names.length > 0 ? String(server.tool_names.length) : "—";
}

/** Render whether the server requires runtime credentials. */
function formatCredentials(needsCredentials: boolean | null): { label: string; className: string } {
  if (needsCredentials === true) return { label: "Required", className: "text-warn" };
  if (needsCredentials === false) return { label: "None", className: "text-ok" };
  return { label: "Unknown", className: "text-muted" };
}

/** Check whether a server matches every whitespace-separated search term. */
function matchesMcpSearch(server: McpServer, needle: string): boolean {
  const words = needle.split(/\s+/).filter(Boolean);
  if (words.length === 0) return true;
  const haystack = [
    server.name,
    server.group,
    server.upstream ?? "",
    server.description ?? "",
    ...server.tool_names,
  ]
    .join(" ")
    .toLowerCase();
  return words.every(/** Match each query word against combined server fields. */ (word) =>
    haystack.includes(word),
  );
}

/** Render explicit loading, empty, or populated states for the MCP table. */
function McpCatalogueBody({
  isPending,
  hasData,
  hasError,
  totalCount,
  items,
}: {
  isPending: boolean;
  hasData: boolean;
  hasError: boolean;
  totalCount: number;
  items: McpServer[];
}) {
  if (!hasData && isPending) return <p className="text-sm text-muted">Loading MCP servers…</p>;
  if (!hasData && hasError) return null;
  if (items.length === 0) {
    return (
      <p className="text-sm text-muted">
        {totalCount === 0 ? "No MCP servers in the catalogue yet." : "No MCP servers match your search."}
      </p>
    );
  }

  return (
    <div className="overflow-x-auto rounded-lg border border-border">
      <table className="w-full border-collapse text-left text-sm">
        <thead className="border-b border-border bg-panel text-xs text-muted">
          <tr>
            <th scope="col" className="px-4 py-3 font-medium">Name</th>
            <th scope="col" className="px-4 py-3 font-medium">Group</th>
            <th scope="col" className="px-4 py-3 font-medium">Language</th>
            <th scope="col" className="px-4 py-3 font-medium">Transport</th>
            <th scope="col" className="px-4 py-3 font-medium">Tools</th>
            <th scope="col" className="px-4 py-3 font-medium">Credentials</th>
            <th scope="col" className="px-4 py-3 font-medium">Description</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-border">
          {items.map(/** Render one MCP catalogue row linking to its source browser. */ (server) => {
            const creds = formatCredentials(server.needs_credentials);
            return (
              <tr key={server.slug} className="align-top hover:bg-panel/50">
                <td className="px-4 py-3 font-medium">
                  <Link
                    href={`/mcp/${encodeURIComponent(server.slug)}`}
                    className="inline-flex items-center rounded-md border border-border bg-panel px-2.5 py-1 text-xs font-medium text-accent hover:border-accent/60"
                  >
                    {server.name}
                  </Link>
                </td>
                <td className="px-4 py-3 font-mono text-xs text-muted">{server.group}</td>
                <td className="px-4 py-3 text-xs text-muted">{server.language}</td>
                <td className="px-4 py-3 font-mono text-xs text-muted">{server.transport}</td>
                <td className="px-4 py-3 font-mono text-xs text-muted">{formatToolCount(server)}</td>
                <td className={`px-4 py-3 text-xs font-medium ${creds.className}`}>{creds.label}</td>
                <td className="max-w-md px-4 py-3 text-muted">
                  <p>{server.description ?? "—"}</p>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

/** Searchable catalogue of real, distinct MCP servers. */
export function McpLibrary() {
  const { identity } = useIdentity();
  const [query, setQuery] = useState("");
  const catalog = useQuery({
    queryKey: ["mcp-catalog", identity.userId],
    queryFn: /** Load the MCP catalogue with request cancellation. */ ({ signal }) => fetchMcpCatalog(signal),
    staleTime: 60_000,
    retry: false,
  });

  const search = query.trim().toLowerCase();
  const items = useMemo(
    /** Filter servers over name, group, upstream, description, and tool names. */
    () => (catalog.data ?? []).filter(/** Match this server against the search query. */ (server) => matchesMcpSearch(server, search)),
    [catalog.data, search],
  );

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        title="MCP"
        description="Browse extracted MCP servers, inspect their source, and copy task configuration."
      />
      <div className="mx-auto max-w-6xl space-y-6 p-5">
        <div data-docs-target="mcp-library" tabIndex={-1} className="space-y-6">
          <div className="flex flex-wrap items-center gap-4 border-b border-border pb-4">
            <span className="text-sm text-muted">
              {items.length} {items.length === 1 ? "server" : "servers"}
            </span>
            <input
              type="search"
              aria-label="Search MCP servers"
              placeholder="Search MCP servers…"
              value={query}
              onChange={/** Update the client-side MCP search query. */ (event) => setQuery(event.target.value)}
              className="ml-auto rounded-lg border border-border bg-bg px-3 py-2 text-sm"
            />
          </div>

          {catalog.error && (
            <div role="alert" className="flex flex-wrap items-center gap-3 rounded-lg border border-border p-4 text-sm text-warn">
              <span>{catalog.error.message}</span>
              <button
                type="button"
                disabled={catalog.isFetching}
                onClick={/** Retry loading the MCP catalogue. */ () => void catalog.refetch()}
                className="rounded-md border border-border bg-panel px-3 py-1.5 text-sm font-medium text-accent disabled:opacity-50"
              >
                Retry catalogue
              </button>
            </div>
          )}

          <McpCatalogueBody
            isPending={catalog.isPending}
            hasData={catalog.data !== undefined}
            hasError={!!catalog.error}
            totalCount={catalog.data?.length ?? 0}
            items={items}
          />
        </div>
      </div>
    </div>
  );
}
