"use client";

import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { CreditRefusalText } from "@/components/credit-refusal-text";
import { Button, buttonVariants } from "@/components/ui/button";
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
import { SITE_NAME } from "@/lib/site";
import { tabListKeyDown, underlineTabClass } from "@/lib/tabs";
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
  const [selected, setSelected] = useState<string | null>(initialPath);
  const [copied, setCopied] = useState<{ kind: "clone" | "file"; key: string } | null>(null);
  const [copyError, setCopyError] = useState<{ key: string; message: string } | null>(null);
  const external = !privateVersion && view === "original"
    ? safeHttpsUrl(harness?.upstreamUrl, ["github.com"]) : null;
  // The catalog's reason a view has no source here: shown as status, with no request that would fail.
  const reason = view === "original" ? harness?.originalUnavailable : harness?.adapterUnavailable;
  const unavailable = privateVersion || external ? null : reason ?? null;
  const browsable = !external && !unavailable;
  // The early tree counts only once the catalog itself opens this harness on that same browsable view.
  const possible = !!harness && browsable && !refresh;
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
      initialRevision,
      browsable,
    ],
    // Review finding (an unqualified revision should mean original) does not hold: the page
    // writes `view` beside every `revision` (selectFile, since #946), and a harness that opens
    // on its adapter never showed an original tree, so no link pairs it with an original revision.
    queryFn: /** Load the selected source tree with request cancellation; the first read takes an adopted early tree. */ ({ signal }) => {
      const offer = adopted && !early.current.treeTaken && view === earlyTree?.view && !refresh ? earlyTree : undefined;
      early.current.treeTaken = true;
      if (offer) return Promise.resolve(offer);
      return harnessRequest(
        `/${privateVersion ? "versions/" : ""}${encodeURIComponent(name)}/tree?${new URLSearchParams({ view, refresh: String(refresh), ...(initialRevision && !refresh && view === (initialView ?? defaultView) ? { revision: initialRevision } : {}) })}`,
        harnessTreeSchema, { signal },
      );
    },
    // The early tree's view is unknown until it settles and may be this view's, so wait:
    // a tree read started sooner marks the early tree taken and reads it again.
    enabled: (privateVersion || !catalog.isPending) && browsable && !defaultRead.isFetching,
    retry: false,
    staleTime: Infinity,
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
    enabled: eligible && adopted === undefined && !!earlyPath && !refresh && (chosen ?? earlyTree?.view) === earlyTree?.view,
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
    // Let the initial file read settle so the selected view can reuse it when it matches.
    enabled: !!tree.data && !!path && !earlyFile.isFetching,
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
  const copyScope = `${privateVersion}:${name}:${view}:${displayedTree?.revision ?? ""}:${path ?? ""}`;
  const cloneCopied = copied?.kind === "clone" && copied.key === copyScope;
  const fileCopied = copied?.kind === "file" && copied.key === copyScope;
  const activeCopyError = copyError?.key === copyScope ? copyError.message : null;
  const installedSource = displayedTree?.kind === "harbor" || displayedTree?.kind === "ge";
  const repository = displayedTree?.repository.startsWith("https://github.com/")
    ? displayedTree.repository
    : external;
  /** Keep the selected source and its immutable revision in the browser URL. */
  const selectFile = useCallback((path: string) => {
    setSelected(path);
    setCopied(null);
    setCopyError(null);
    if (!privateVersion && tree.data) window.history.replaceState(
      null, "", `?${new URLSearchParams({ view, revision: tree.data.revision, path })}`,
    );
  }, [privateVersion, tree.data, view, setSelected, setCopied, setCopyError]);
  /** Copy the exact displayed code or repository command for the current scope. */
  async function copy(value: string, kind: "clone" | "file") {
    const key = copyScope;
    setCopied(null);
    setCopyError(null);
    try {
      await navigator.clipboard.writeText(value);
      setCopied({ kind, key });
    } catch {
      const message = kind === "clone"
        ? `Could not copy. Copy manually: ${value}`
        : "Could not copy. Try again or use Raw / download.";
      setCopyError({ key, message });
    }
  }
  useEffect(/** Sync the browser tab title once private version metadata loads. */ () => {
    if (privateVersion && version.data?.name) {
      document.title = `${version.data.name} — ${SITE_NAME}`;
    }
  }, [privateVersion, version.data?.name]);
  /** Build one archive download pill shared by the page header and preview errors. */
  function renderArchiveDownload(label: string) {
    if (privateVersion) {
      return (
        <PaidDownloadLink
          className={buttonVariants({ variant: "secondary" })}
          href={privateHarnessUrl(name, "archive")}
          fallbackFilename={`harness-${name}.tar.gz`}
          onError={setDownloadError}
        >
          {label}
        </PaidDownloadLink>
      );
    }
    if (!displayedTree) return null;
    return (
      <PaidDownloadLink
        className={buttonVariants({ variant: "secondary" })}
        href={harnessArchiveUrl(name, view, displayedTree)}
        fallbackFilename={`${name}-${view}.tar.gz`}
        onError={setDownloadError}
      >
        {label}
      </PaidDownloadLink>
    );
  }
  const publicArchiveLabel = view === "adapter"
    ? "Download adapter source"
    : installedSource
      ? "Download installed source"
      : "Download harness source";
  return (
    <div data-docs-target={privateVersion ? "harnesses-mine" : "harnesses-source"} tabIndex={-1} className="h-full overflow-y-auto">
      <div className="mx-auto max-w-[1500px] space-y-5 p-6">
        <Link href={privateVersion ? "/harnesses?tab=mine" : "/harnesses"} className="inline-flex min-h-7 items-center text-sm text-muted hover:text-text">
          ← Harnesses
        </Link>
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <h1 className="text-[22px] font-semibold leading-[1.3]">
              {version.data?.name ?? harness?.name ?? name}
            </h1>
            {displayedView && (
              <p className="mt-2 max-w-3xl text-sm text-muted">
                {sourceDescription(privateVersion, displayedView, installedSource)}
              </p>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-2 text-sm">
            {renderArchiveDownload(privateVersion ? "Download version" : publicArchiveLabel)}
            {repository && (
              <>
                <a
                  href={repository}
                  target="_blank"
                  rel="noreferrer"
                  className={buttonVariants({ variant: "ghost" })}
                >
                  Upstream ↗
                </a>
                {repository.startsWith("https://github.com/") && (
                  <>
                    <a
                      href={`${repository}/fork`}
                      target="_blank"
                      rel="noreferrer"
                      className={buttonVariants({ variant: "ghost" })}
                    >
                      Fork
                    </a>
                    <Button
                      type="button"
                      variant="secondary"
                      onClick={/** Copy the upstream repository clone command. */ () => void copy(`git clone ${repository}.git`, "clone")}
                    >
                      {cloneCopied ? "Copied" : "Copy clone command"}
                    </Button>
                  </>
                )}
              </>
            )}
          </div>
        </div>
        {!privateVersion && (
          <div className="flex flex-wrap items-center gap-5 border-b border-border pb-3">
            <div role="tablist" aria-label="Source views" onKeyDown={tabListKeyDown} className="flex flex-wrap items-center gap-5">
              {HARNESS_VIEWS.map(/** Render the original and Harbor adapter view tabs. */ (tab) => {
                const active = displayedView === tab;
                const tabId = `harness-view-${tab}-tab`;
                return (
                  <button
                    key={tab}
                    id={tabId}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    aria-controls={active ? "harness-view-panel" : undefined}
                    tabIndex={active || (!displayedView && tab === HARNESS_VIEWS[0]) ? 0 : -1}
                    onClick={/** Switch source views and clear the previous revision selection. */ () => {
                      setView(tab);
                      setSelected(null);
                      setRefresh(false);
                      setBaseline(null);
                      setCopied(null);
                      setCopyError(null);
                      window.history.replaceState(null, "", `?view=${tab}`);
                    }}
                    className={cn("min-h-7 py-1 text-[13px]", underlineTabClass(active))}
                  >
                    {tab === "original" ? "Original source" : "Harbor adapter"}
                  </button>
                );
              })}
            </div>
            {browsable && <Button
              type="button"
              variant="default"
              className="ml-auto"
              onClick={/** Fetch the latest upstream revision while retaining the comparison baseline. */ () => {
                if (!refresh) {
                  setBaseline(tree.data?.revision ?? null);
                  setRefresh(true);
                } else void tree.refetch();
              }}
            >
              {installedSource ? "Reload source" : "Refresh upstream"}
            </Button>}
          </div>
        )}
        <div
          id={!privateVersion ? "harness-view-panel" : undefined}
          role={!privateVersion ? "tabpanel" : undefined}
          aria-labelledby={!privateVersion && displayedView ? `harness-view-${displayedView}-tab` : undefined}
          className="space-y-5"
        >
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
        {activeCopyError && <p role="alert" className="text-sm text-warn">{activeCopyError}</p>}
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
              {refresh && !installedSource && (
                <span>
                  Latest upstream preview · existing runs keep their version
                </span>
              )}
            </div>
            <SourceBrowser
              key={`${name}-${view}-${displayedTree.revision}`}
              tree={displayedTree} path={path} onSelect={selectFile}
              content={file.data} loading={file.isFetching} error={file.error}
              errorAction={renderArchiveDownload("Download archive")}
              copied={fileCopied} onCopy={/** Copy the open file preview contents. */ (value) => copy(value, "file")}
              rawUrl={path ? privateVersion
                ? `${privateHarnessUrl(name, "file", path)}&raw=true`
                : harnessFileUrl(name, view, displayedTree.revision, path, true)
                : undefined}
            />
          </>
        )}
        </div>
        {!privateVersion && <SourceIntegration harness={harness} />}
      </div>
    </div>
  );
}
