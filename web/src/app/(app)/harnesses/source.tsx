"use client";

import Link from "next/link";
import { useCallback, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { CreditRefusalText } from "@/components/credit-refusal-text";
import { useAgentCatalog } from "@/data/agent-catalog-hooks";
import {
  defaultHarnessView,
  harnessDefaultSchema,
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
import { underlineTabClass } from "@/lib/tabs";
import { cn } from "@/lib/utils";
import { useZeroReadStarting } from "@/lib/zero-connection";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { PaidDownloadLink, useScopedDownloadError } from "@/components/paid-download-link";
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
  const starting = useZeroReadStarting();
  // A bare address opened while this reader's replica starts reads its default view beside the catalog.
  const [opened] = useState(() => ({ name, userId: identity.userId, early: !privateVersion && !initialView && !initialRevision && !initialPath && catalog.isPending && starting }));
  const eligible = opened.early && opened.name === name && opened.userId === identity.userId;
  const defaultRead = useQuery({
    queryKey: ["harness-default", identity.userId, name],
    queryFn: /** Read the default view's tree, or why it has no source here, with request cancellation. */ ({ signal }) =>
      harnessRequest(`/${encodeURIComponent(name)}/tree?view=default`, harnessDefaultSchema, { signal }),
    enabled: eligible,
    // After an early fetch error, the selected view starts its own tree read.
    retry: false,
    staleTime: Infinity,
    gcTime: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  const earlyTree = defaultRead.data && "paths" in defaultRead.data ? defaultRead.data : undefined;
  // With no view in the address, open on the adapter when only the adapter has source here.
  const defaultView = defaultHarnessView(harness);
  const [chosen, setView] = useState<HarnessView | undefined>(initialView);
  const view = chosen ?? defaultView;
  const [refresh, setRefresh] = useState(false);
  const [revision, setRevision] = useState(initialRevision);
  const [revisionView, setRevisionView] = useState(initialView);
  const [selected, setSelected] = useState<string | null>(initialPath);
  const [copied, setCopied] = useState(false);
  const [copyError, setCopyError] = useState<string | null>(null);
  const external = !privateVersion && view === "original"
    ? safeHttpsUrl(harness?.upstreamUrl, ["github.com"]) : null;
  // The catalog's reason a view has no source here: shown as status, with no request that would fail.
  const reason = view === "original" ? harness?.originalUnavailable : harness?.adapterUnavailable;
  const unavailable = privateVersion || external ? null : reason ?? null;
  const browsable = !external && !unavailable;
  // The early tree counts only once the catalog itself opens this harness on that same browsable view.
  const possible = !!harness && browsable && !refresh && !revision;
  const confirmed = possible && earlyTree?.view === view;
  // The first catalog answer decides for good, waiting for the early read only while it could still match.
  const [adopted, setAdopted] = useState<boolean>();
  if (eligible && adopted === undefined && !catalog.isPending && (!possible || !defaultRead.isFetching)) setAdopted(confirmed);
  // The page's first tree and file reads take the adopted early ones, once each.
  const early = useRef({ treeTaken: false, fileTaken: false });
  const tree = useQuery({
    // Keyed on browsable so a view the live catalog stops browsing leaves the tree it cached behind.
    queryKey: [
      "harness-source",
      identity.userId,
      name,
      view,
      refresh,
      revision,
      browsable,
    ],
    // Review finding (an unqualified revision should mean original) does not hold: the page
    // writes `view` beside every `revision` (selectFile, since #946), and a harness that opens
    // on its adapter never showed an original tree, so no link pairs it with an original revision.
    queryFn: /** Load the selected source tree with request cancellation; the first read takes an adopted early tree. */ ({ signal }) => {
      const offer = adopted && !early.current.treeTaken && view === earlyTree?.view && !refresh && !revision ? earlyTree : undefined;
      early.current.treeTaken = true;
      if (offer) return Promise.resolve(offer);
      return harnessRequest(
        `/${privateVersion ? "versions/" : ""}${encodeURIComponent(name)}/tree?${new URLSearchParams({ view, refresh: String(refresh), ...(revision && !refresh && view === (revisionView ?? defaultView) ? { revision } : {}) })}`,
        harnessTreeSchema, { signal },
      );
    },
    // The early tree's view is unknown until it settles and may be this view's, so wait:
    // a tree read started sooner marks the early tree taken and reads it again; a selected revision bypasses it.
    enabled: (privateVersion || !catalog.isPending) && browsable && (!defaultRead.isFetching || !!revision),
    retry: false,
    staleTime: revision && !refresh && view === (revisionView ?? defaultView) ? Infinity : 0,
    refetchOnWindowFocus: false,
  });
  const path = useMemo(/** Prefer the selected file, then an entrypoint, README, or first path. */ () =>
    selectSourcePath(tree.data, selected), [selected, tree.data]);
  const earlyPath = earlyTree ? selectSourcePath(earlyTree, null) : null;
  const earlyFile = useQuery({
    queryKey: ["harness-default-file", identity.userId, name, earlyTree?.view, earlyTree?.revision, earlyPath],
    queryFn: /** Read the early tree's selected file with request cancellation. */ ({ signal }) =>
      harnessText(harnessFileUrl(name, earlyTree!.view as HarnessView, earlyTree!.revision, earlyPath!), signal),
    // Only until the catalog decides, and not once a tab or Refresh rules the early tree out.
    enabled: eligible && adopted === undefined && !!earlyPath && !refresh && !revision && (chosen ?? earlyTree?.view) === earlyTree?.view,
    retry: false,
    staleTime: Infinity,
    gcTime: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  const file = useQuery({
    queryKey: [
      "harness-file",
      identity.userId,
      name,
      view,
      tree.data?.revision,
      path,
    ],
    // Let the initial file settle for reuse, unless a revision was selected.
    enabled: !!tree.data && !!path && (!earlyFile.isFetching || !!revision),
    retry: false,
    queryFn: /** Load the selected file with request cancellation; the first read after adoption takes the early file. */ ({ signal }) => {
      const offer = adopted && !early.current.fileTaken ? earlyFile.data : undefined;
      early.current.fileTaken = true;
      return offer !== undefined && view === earlyTree?.view && tree.data?.revision === earlyTree.revision && path === earlyPath
        ? Promise.resolve(offer)
        : harnessText(privateVersion ? privateHarnessUrl(name, "file", path!) : harnessFileUrl(name, view, tree.data!.revision, path!), signal);
    },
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
  // A pending catalog leaves the default undecided even if the query already has a cached tree.
  const displayedView = privateVersion || !catalog.isPending ? view : chosen;
  const displayedTree = displayedView && tree.data;
  const [downloadError, setDownloadError] = useScopedDownloadError(
    `${privateVersion}:${name}:${view}:${displayedTree?.revision ?? ""}`,
  );
  const installedSource = displayedTree?.kind === "harbor" || displayedTree?.kind === "ge";
  const repository = displayedTree?.repository.startsWith("https://github.com/")
    ? displayedTree.repository
    : external;
  /** Keep the selected source and its immutable revision in the browser URL. */
  const selectFile = useCallback((path: string) => {
    setSelected(path);
    setCopied(false);
    setCopyError(null);
    if (!privateVersion && tree.data) {
      setRevision(tree.data.revision);
      setRevisionView(view);
      setRefresh(false);
      window.history.replaceState(
        null, "", `?${new URLSearchParams({ view, revision: tree.data.revision, path })}`,
      );
    }
  }, [privateVersion, tree.data, view, setSelected, setCopied, setCopyError, setRevision, setRevisionView, setRefresh]);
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
            {displayedView && (
              <p className="mt-2 max-w-3xl text-sm text-muted">
                {sourceDescription(privateVersion, displayedView, installedSource)}
              </p>
            )}
          </div>
          <div className="flex flex-wrap gap-3 text-sm">
            {privateVersion && (
              <PaidDownloadLink
                className="text-accent"
                href={privateHarnessUrl(name, "archive")}
                fallbackFilename={`harness-${name}.tar.gz`}
                onError={setDownloadError}
              >
                Download version
              </PaidDownloadLink>
            )}
            {!privateVersion && displayedTree && (
              <PaidDownloadLink
                className="rounded border border-border px-3 py-1 text-accent"
                href={harnessArchiveUrl(name, view, displayedTree)}
                fallbackFilename={`${name}-${view}.tar.gz`}
                onError={setDownloadError}
              >
                {view === "adapter"
                  ? "Download adapter source"
                  : installedSource
                    ? "Download installed source"
                    : "Download harness source"}
              </PaidDownloadLink>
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
                aria-pressed={displayedView === tab}
                onClick={/** Switch source views and clear the previous revision selection. */ () => {
                  setView(tab);
                  setSelected(null);
                  setRefresh(false);
                  setRevision("");
                  setBaseline(null);
                  window.history.replaceState(null, "", `?view=${tab}`);
                }}
                className={cn("py-1", underlineTabClass(displayedView === tab))}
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
        {refresh && !installedSource && baseline && displayedTree && repository && (
          <p className="text-sm text-muted">
            {baseline === displayedTree.revision ? (
              "Already at the latest upstream revision."
            ) : (
              <a
                className="text-accent"
                href={`${repository}/compare/${baseline}...${displayedTree.revision}`}
                target="_blank"
                rel="noreferrer"
              >
                Review changes from {baseline.slice(0, 12)} ↗
              </a>
            )}
          </p>
        )}
        {downloadError && <p role="alert" className="text-sm text-err"><CreditRefusalText text={downloadError} /></p>}
        {copyError && <p role="alert" className="text-sm text-warn">{copyError}</p>}
        {version.error && <p role="alert">{version.error.message}</p>}
        {displayedView && tree.error && (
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
        {(!displayedView || tree.isPending) && browsable && <p className="text-muted">Reading source tree…</p>}
        {displayedTree && (
          <>
            <div className="flex flex-wrap justify-between gap-3 text-xs text-muted">
              <span className="font-mono">
                {displayedTree.repository} · {displayedTree.revision.slice(0, 12)}
              </span>
            </div>
            <SourceBrowser
              key={`${name}-${view}-${displayedTree.revision}`}
              tree={displayedTree} path={path} onSelect={selectFile}
              content={file.data} loading={file.isFetching} error={file.error}
              copied={copied} onCopy={copy}
              rawUrl={path ? privateVersion
                ? `${privateHarnessUrl(name, "file", path)}&raw=true`
                : harnessFileUrl(name, view, displayedTree.revision, path, true)
                : undefined}
            />
          </>
        )}
        {!privateVersion && <SourceIntegration harness={harness} onSelectRevision={/** Open the reviewed original even when the address already names it. */ (selectedRevision) => {
          setView("original");
          setSelected(null);
          setCopied(false);
          setCopyError(null);
          setRefresh(false);
          setBaseline(null);
          setRevision(selectedRevision);
          setRevisionView("original");
        }} />}
      </div>
    </div>
  );
}
