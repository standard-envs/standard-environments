"use client";

import Link from "next/link";
import { useCallback, useMemo, useState } from "react";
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
  HARNESS_VIEWS,
  type HarnessView,
} from "@/data/harness-client";
import { useIdentity } from "@/lib/identity";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { safeHttpsUrl, selectSourcePath, SourceBrowser } from "@/components/source-browser";
import { SourceIntegration } from "./source-integration";

/** Describe each source view without implying that an adapter is the original. */
function sourceDescription(privateVersion: boolean, view: HarnessView, installedSource: boolean) {
  if (privateVersion) return "Your saved source version.";
  if (view !== "original") return "Harbor integration source.";
  if (installedSource) return "Installed Harbor implementation.";
  return "Original implementation from upstream.";
}

/** Repository-style tree and file browser; integration details remain secondary. */
export function HarnessSource({
  name,
  privateVersion = false,
  initialPath = null,
  initialView,
  initialRevision = "",
}: {
  name: string;
  privateVersion?: boolean;
  initialPath?: string | null;
  initialView?: HarnessView;
  initialRevision?: string;
}) {
  const { identity } = useIdentity();
  const catalog = useAgentCatalog(identity.userId);
  const harness = catalog.data?.items.find(/** Find the catalog metadata for this harness. */ (item) => item.id === name);
  const version = useQuery({
    queryKey: ["harness-version", identity.userId, name],
    queryFn: /** Load private version metadata with request cancellation. */ ({ signal }) =>
      harnessRequest(
        `/versions/${encodeURIComponent(name)}`, harnessVersionSchema, { signal },
      ),
    enabled: privateVersion,
  });
  const [baseline, setBaseline] = useState<string | null>(null);
  // With no view in the address, open on the adapter when only the adapter has source here.
  const defaultView: HarnessView = harness?.originalUnavailable && !harness.adapterUnavailable ? "adapter" : "original";
  const [chosen, setView] = useState<HarnessView | undefined>(initialView);
  const view = chosen ?? defaultView;
  const [refresh, setRefresh] = useState(false);
  const [selected, setSelected] = useState<string | null>(initialPath);
  const [copied, setCopied] = useState(false);
  const [copyError, setCopyError] = useState<string | null>(null);
  const external = !privateVersion && view === "original"
    ? safeHttpsUrl(harness?.upstreamUrl, ["github.com"]) : null;
  // The catalog's reason a view has no source here: shown as status, with no request that would fail.
  const reason = view === "original" ? harness?.originalUnavailable : harness?.adapterUnavailable;
  const unavailable = privateVersion || external ? null : reason ?? null;
  const browsable = !external && !unavailable;
  const tree = useQuery({
    // Keyed on browsable so a view the live catalog stops browsing leaves the tree it cached behind.
    queryKey: [
      "harness-source",
      identity.userId,
      name,
      view,
      refresh,
      initialRevision,
      browsable,
    ],
    // Review finding (an unqualified revision should mean original) does not hold: the page
    // writes `view` beside every `revision` (selectFile, since #946), and a harness that opens
    // on its adapter never showed an original tree, so no link pairs it with an original revision.
    queryFn: /** Load the selected source tree with request cancellation. */ ({ signal }) =>
      harnessRequest(
        `/${privateVersion ? "versions/" : ""}${encodeURIComponent(name)}/tree?${new URLSearchParams({ view, refresh: String(refresh), ...(initialRevision && !refresh && view === (initialView ?? defaultView) ? { revision: initialRevision } : {}) })}`,
        harnessTreeSchema, { signal },
      ),
    enabled: (privateVersion || !catalog.isPending) && browsable,
    retry: false,
    staleTime: Infinity,
    refetchOnWindowFocus: false,
  });
  const path = useMemo(/** Prefer the selected file, then an entrypoint, README, or first path. */ () =>
    selectSourcePath(tree.data, selected), [selected, tree.data]);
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
    queryFn: /** Load the selected file with request cancellation. */ ({ signal }) => harnessText(
      privateVersion ? privateHarnessUrl(name, "file", path!) : harnessFileUrl(name, view, tree.data!.revision, path!), signal,
    ),
  });
  // An empty tree has no file to load, and a failed file preview replaces the code view even when cached.
  const treeReady =
    queryView(tree, { keepsData: true }) === "content" &&
    (!path || (queryView(file) === "content" && !file.isFetching));
  // Wait for catalog before marking public sources: it picks the view and says which views have no source here.
  const sourceReady = privateVersion
    ? queryView(version, { keepsData: true }) === "content" && treeReady
    : !catalog.isPending && (Boolean(external) || Boolean(unavailable) || treeReady);
  useMarkContent(sourceReady);
  const installedSource = tree.data?.kind === "harbor" || tree.data?.kind === "ge";
  const repository = tree.data?.repository.startsWith("https://github.com/")
    ? tree.data.repository
    : external;
  /** Keep the selected source and its immutable revision in the browser URL. */
  const selectFile = useCallback((path: string) => {
    setSelected(path);
    setCopied(false);
    setCopyError(null);
    if (!privateVersion && tree.data) window.history.replaceState(
      null, "", `?${new URLSearchParams({ view, revision: tree.data.revision, path })}`,
    );
  }, [privateVersion, tree.data, view, setSelected, setCopied, setCopyError]);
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
    <div data-docs-target={privateVersion ? "harnesses-mine" : "harnesses-source"} tabIndex={-1} className="h-full overflow-y-auto">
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
                      onClick={/** Copy the upstream repository clone command. */ () => void copy(`git clone ${repository}.git`)}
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
            {HARNESS_VIEWS.map(/** Render the original and Harbor adapter view controls. */ (tab) => (
              <button
                key={tab}
                aria-pressed={view === tab}
                onClick={/** Switch source views and clear the previous revision selection. */ () => {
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
            {browsable && <button
              className="ml-auto text-sm text-muted"
              onClick={/** Fetch the latest upstream revision while retaining the comparison baseline. */ () => {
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
        {unavailable && <p className="rounded-lg border border-border p-5 text-sm text-muted">{unavailable}</p>}
        {tree.isPending && browsable && <p className="text-muted">Reading source tree…</p>}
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
            <SourceBrowser
              key={`${name}-${view}-${tree.data.revision}`}
              tree={tree.data} path={path} onSelect={selectFile}
              content={file.data} loading={file.isFetching} error={file.error}
              copied={copied} onCopy={copy}
              rawUrl={path ? privateVersion
                ? `${privateHarnessUrl(name, "file", path)}&raw=true`
                : harnessFileUrl(name, view, tree.data.revision, path, true)
                : undefined}
            />
          </>
        )}
        {!privateVersion && <SourceIntegration harness={harness} />}
      </div>
    </div>
  );
}
