"use client";

import Link from "next/link";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useAgentCatalog } from "@/data/agent-catalog-hooks";
import {
  harnessRequest,
  harnessText,
  privateHarnessUrl,
  harnessFileUrl,
  harnessArchiveUrl,
  harnessTreeSchema,
  harnessVersionSchema,
} from "@/data/harness-client";
import { useIdentity } from "@/lib/identity";
import { SourceCode } from "@/components/source-code";
import type { ManifestEntry } from "@/data/dataset-client";
import { FileTree } from "@/components/file-tree";

/** Describe each source view without implying that an adapter is the original. */
function sourceDescription(privateVersion: boolean, view: string, installedSource: boolean) {
  if (privateVersion) return "Your saved source version.";
  if (view !== "original") return "Harbor integration source.";
  if (installedSource) return "Installed Harbor implementation.";
  return "Original implementation from upstream.";
}

/** Keep external provider links limited to public HTTPS URLs. */
function externalSource(url: string | null | undefined) {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" && parsed.hostname !== "github.com" &&
      !parsed.username && !parsed.password ? parsed.href : null;
  } catch {
    return null;
  }
}

/** Repository-style tree and file browser; integration details remain secondary. */
export function HarnessSource({
  name,
  privateVersion = false,
  initialPath = null,
  initialView = "original",
  initialRevision = "",
}: {
  name: string;
  privateVersion?: boolean;
  initialPath?: string | null;
  initialView?: string;
  initialRevision?: string;
}) {
  const { identity } = useIdentity();
  const catalog = useAgentCatalog(identity.userId);
  const harness = catalog.data?.items.find((item) => item.id === name);
  const version = useQuery({
    queryKey: ["harness-version", identity.userId, name],
    queryFn: () =>
      harnessRequest(
        `/versions/${encodeURIComponent(name)}`, harnessVersionSchema,
      ),
    enabled: privateVersion,
  });
  const [baseline, setBaseline] = useState<string | null>(null);
  const [view, setView] = useState(initialView);
  const [refresh, setRefresh] = useState(false);
  const [selected, setSelected] = useState<string | null>(initialPath);
  const [copied, setCopied] = useState(false);
  const [copyError, setCopyError] = useState<string | null>(null);
  const external = !privateVersion && view === "original"
    ? externalSource(harness?.upstreamUrl) : null;
  const tree = useQuery({
    queryKey: [
      "harness-source",
      identity.userId,
      name,
      view,
      refresh,
      initialRevision,
    ],
    queryFn: () =>
      harnessRequest(
        `/${privateVersion ? "versions/" : ""}${encodeURIComponent(name)}/tree?${new URLSearchParams({ view, refresh: String(refresh), ...(initialRevision && !refresh && view === initialView ? { revision: initialRevision } : {}) })}`,
        harnessTreeSchema,
      ),
    enabled: (privateVersion || !catalog.isPending) && !external,
    retry: false,
    staleTime: Infinity,
    refetchOnWindowFocus: false,
  });
  const path =
    selected && tree.data?.paths.includes(selected)
      ? selected
      : (tree.data?.entrypoints[0] ??
        tree.data?.paths.find((path) => /(^|\/)README\.md$/i.test(path)) ??
        tree.data?.paths[0]);
  const file = useQuery({
    queryKey: [
      "harness-file",
      identity.userId,
      name,
      view,
      tree.data?.revision,
      path,
    ],
    enabled: !!tree.data && !!path,
    retry: false,
    queryFn: ({ signal }) => harnessText(
      privateVersion ? privateHarnessUrl(name, "file", path!) : harnessFileUrl(name, view, tree.data!.revision, path!), signal,
    ),
  });
  const installedSource = tree.data?.kind === "harbor" || tree.data?.kind === "ge";
  const repository = tree.data?.repository.startsWith("https://github.com/")
    ? tree.data.repository
    : external;
  /** Copy the exact displayed code or repository command. */
  async function copy(value: string) {
    setCopied(false);
    setCopyError(null);
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
    } catch {
      setCopyError("Could not copy. Try again or use Raw / download.");
    }
  }
  return (
    <div className="mx-auto max-w-[1500px] space-y-5 p-6">
      <Link href="/harnesses" className="text-sm text-muted">
        ← Harnesses
      </Link>
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold">
            {version.data?.name ?? harness?.name ?? name}
          </h1>
          <p className="mt-2 max-w-3xl text-sm text-muted">
            {sourceDescription(privateVersion, view, installedSource)}
          </p>
        </div>
        <div className="flex flex-wrap gap-3 text-sm">
          {privateVersion && (
            <a
              className="text-accent"
              href={privateHarnessUrl(name, "archive")}
            >
              Download version
            </a>
          )}
          {!privateVersion && tree.data && (
            <a
              className="rounded border border-border px-3 py-1 text-accent"
              href={harnessArchiveUrl(name, view, tree.data)}
            >
              {view === "adapter"
                ? "Download adapter source"
                : installedSource
                  ? "Download installed source"
                  : "Download harness source"}
            </a>
          )}
          {repository && (
            <>
              <a
                href={repository}
                target="_blank"
                rel="noreferrer"
                className="text-accent"
              >
                Upstream ↗
              </a>
              {repository.startsWith("https://github.com/") && (
                <>
                  <a
                    href={`${repository}/fork`}
                    target="_blank"
                    rel="noreferrer"
                    className="text-accent"
                  >
                    Fork
                  </a>
                  <button
                    onClick={() => void copy(`git clone ${repository}.git`)}
                    className="text-accent"
                  >
                    {copied ? "Copied" : "Copy clone command"}
                  </button>
                </>
              )}
            </>
          )}
        </div>
      </div>
      {!privateVersion && (
        <div className="flex flex-wrap items-center gap-5 border-b border-border pb-3">
          {["original", "adapter"].map((tab) => (
            <button
              key={tab}
              aria-pressed={view === tab}
              onClick={() => {
                setView(tab);
                setSelected(null);
                setRefresh(false);
                setBaseline(null);
                window.history.replaceState(null, "", `?view=${tab}`);
              }}
              className={view === tab ? "text-accent" : "text-muted"}
            >
              {tab === "original" ? "Original source" : "Harbor adapter"}
            </button>
          ))}
          {!external && <button
            className="ml-auto text-sm text-muted"
            onClick={() => {
              if (!refresh) {
                setBaseline(tree.data?.revision ?? null);
                setRefresh(true);
              } else void tree.refetch();
            }}
          >
            {installedSource ? "Reload source" : "Refresh upstream"}
          </button>}
        </div>
      )}
      {refresh && !installedSource && baseline && tree.data && repository && (
        <p className="text-sm text-muted">
          {baseline === tree.data.revision ? (
            "Already at the latest upstream revision."
          ) : (
            <a
              className="text-accent"
              href={`${repository}/compare/${baseline}...${tree.data.revision}`}
              target="_blank"
              rel="noreferrer"
            >
              Review changes from {baseline.slice(0, 12)} ↗
            </a>
          )}
        </p>
      )}
      {copyError && <p role="alert" className="text-sm text-warn">{copyError}</p>}
      {version.error && <p role="alert">{version.error.message}</p>}
      {tree.error && (
        <p
          role="alert"
          className="rounded-lg border border-border p-5 text-sm text-warn"
        >
          {tree.error.message}
        </p>
      )}
      {external && <p className="rounded-lg border border-border p-5 text-sm text-muted">
        In-app source browsing currently supports GitHub repositories and installed packages. Use Upstream to browse this provider’s source.
      </p>}
      {tree.isPending && !external && <p className="text-muted">Reading source tree…</p>}
      {tree.data && (
        <>
          <div className="flex flex-wrap justify-between gap-3 text-xs text-muted">
            <span className="font-mono">
              {tree.data.repository} · {tree.data.revision.slice(0, 12)}
            </span>
            {refresh && !installedSource && (
              <span>
                Latest upstream preview · existing runs keep their version
              </span>
            )}
          </div>
          <div className="grid overflow-hidden rounded-lg border border-border lg:grid-cols-[300px_minmax(0,1fr)]">
            <aside className="max-h-[75vh] overflow-auto border-b border-border lg:border-b-0 lg:border-r">
              <FileTree
                key={`${name}-${view}`}
                compact
                revealSelected
                selectedPath={path}
                entries={[
                  ...new Set(
                    tree.data.paths.flatMap((path) =>
                      path
                        .split("/")
                        .slice(0, -1)
                        .map((_, index) =>
                          path
                            .split("/")
                            .slice(0, index + 1)
                            .join("/"),
                        ),
                    ),
                  ),
                ]
                  .map<ManifestEntry>((path) => ({
                    path,
                    directory: true,
                    sizeBytes: null,
                    mode: null,
                    digest: null,
                  }))
                  .concat(
                    tree.data.paths.map((path) => ({
                      path,
                      directory: false,
                      sizeBytes: tree.data!.sizes?.[path] ?? null,
                      mode: null,
                      digest: null,
                    })),
                  )}
                onSelectFile={(entry) => {
                  setSelected(entry.path);
                  setCopied(false);
                  setCopyError(null);
                  if (!privateVersion)
                    window.history.replaceState(
                      null,
                      "",
                      `?${new URLSearchParams({ view, revision: tree.data!.revision, path: entry.path })}`,
                    );
                }}
              />
            </aside>
            <section className="min-w-0">
              <div className="flex flex-wrap items-center gap-3 border-b border-border px-4 py-3 text-xs">
                <span className="mr-auto break-all font-mono">{path}</span>
                {file.data !== undefined && (
                  <button onClick={() => void copy(file.data!)}>
                    {copied ? "Copied" : "Copy"}
                  </button>
                )}
                {path && (
                  <a
                    href={
                      privateVersion
                        ? privateHarnessUrl(name, "file", path)
                        : harnessFileUrl(
                            name,
                            view,
                            tree.data.revision,
                            path,
                            true,
                          )
                    }
                  >
                    Raw / download
                  </a>
                )}
              </div>
              {file.isFetching ? (
                <p className="p-5 text-muted">Loading file…</p>
              ) : file.error ? (
                <p role="alert" className="p-5 text-warn">
                  {file.error.message}
                </p>
              ) : (
                <SourceCode content={file.data ?? ""} path={path ?? ""} />
              )}
            </section>
          </div>
        </>
      )}
      <details className="text-sm">
        <summary className="cursor-pointer text-muted">
          Integration and license
        </summary>
        <div className="mt-3 space-y-2 text-muted">
          <p>{harness?.license}</p>
          <p>{harness?.blockers.join(" ")}</p>
          <p>
            Edit your clone locally, then use <code>ge harness init</code> and{" "}
            <code>ge harness push .</code> to save a private version.
          </p>
        </div>
      </details>
    </div>
  );
}
