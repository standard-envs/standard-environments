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
import { SourceBrowser } from "@/components/source-browser";
import { SourceIntegration } from "./source-integration";

/** Describe each source view without implying that an adapter is the original. */
function sourceDescription(privateVersion: boolean, view: HarnessView, installedSource: boolean) {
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
  const [pickedView, setPickedView] = useState<HarnessView | null>(null);
  const linkedView = initialView ?? (initialRevision ? "original" : undefined);
  const view = pickedView ?? linkedView ?? (!privateVersion && harness?.originalUnavailable && !harness.adapterUnavailable ? "adapter" : "original");
  const selectedUnavailable = view === "original" ? harness?.originalUnavailable : harness?.adapterUnavailable;
  const unavailable = privateVersion ? null : selectedUnavailable;
  const metadataReady = privateVersion || (!catalog.isPending && !catalog.error && !!harness);
  const [refresh, setRefresh] = useState(false);
  const requestedRevision = pickedView === null && !refresh && view === (linkedView ?? "original") ? initialRevision : "";
  const [selected, setSelected] = useState<string | null>(initialPath);
  const [copied, setCopied] = useState(false);
  const [copyError, setCopyError] = useState<string | null>(null);
  const external = !privateVersion && view === "original"
    ? externalSource(harness?.upstreamUrl) : null;
  const canRead = metadataReady && !unavailable && !external;
  const sourceMetadata = privateVersion ? null : [
    harness?.origin, harness?.upstreamUrl, harness?.upstreamRevision,
    harness?.sourcePaths, harness?.originalUnavailable, harness?.adapterUnavailable,
  ];
  const tree = useQuery({
    queryKey: [
      "harness-source",
      identity.userId,
      name,
      view,
      refresh,
      requestedRevision,
      sourceMetadata,
    ],
    queryFn: /** Load the selected source tree with request cancellation. */ ({ signal }) =>
      harnessRequest(
        `/${privateVersion ? "versions/" : ""}${encodeURIComponent(name)}/tree?${new URLSearchParams({ view, refresh: String(refresh), ...(requestedRevision ? { revision: requestedRevision } : {}) })}`,
        harnessTreeSchema, { signal },
      ),
    enabled: canRead,
    retry: false,
    staleTime: Infinity,
    refetchOnWindowFocus: false,
  });
  const sourceTree = canRead ? tree.data : undefined;
  const path = useMemo(/** Prefer the selected file, then an entrypoint, README, or first path. */ () =>
    selected && sourceTree?.paths.includes(selected)
      ? selected
      : (sourceTree?.entrypoints[0] ??
        sourceTree?.paths.find(/** Find a README as the default source preview. */ (path) => /(^|\/)README\.md$/i.test(path)) ??
        sourceTree?.paths[0]), [selected, sourceTree]);
  const file = useQuery({
    queryKey: [
      "harness-file",
      identity.userId,
      name,
      view,
      sourceTree?.revision,
      path,
      sourceMetadata,
    ],
    enabled: !!sourceTree && !!path,
    retry: false,
    queryFn: /** Load the selected file with request cancellation. */ ({ signal }) => harnessText(
      privateVersion ? privateHarnessUrl(name, "file", path!) : harnessFileUrl(name, view, sourceTree!.revision, path!), signal,
    ),
  });
  const installedSource = sourceTree?.kind === "harbor" || sourceTree?.kind === "ge";
  const repository = sourceTree?.repository.startsWith("https://github.com/")
    ? sourceTree.repository
    : external;
  /** Keep the selected source and its immutable revision in the browser URL. */
  const selectFile = useCallback((path: string) => {
    setSelected(path);
    setCopied(false);
    setCopyError(null);
    if (!privateVersion && sourceTree) window.history.replaceState(
      null, "", `?${new URLSearchParams({ view, revision: sourceTree.revision, path })}`,
    );
  }, [privateVersion, sourceTree, view, setSelected, setCopied, setCopyError]);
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
            {!privateVersion && sourceTree && (
              <a
                className="rounded border border-border px-3 py-1 text-accent"
                href={harnessArchiveUrl(name, view, sourceTree)}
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
                  setPickedView(tab);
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
            {canRead && <button
              className="ml-auto text-sm text-muted"
              onClick={/** Fetch the latest upstream revision while retaining the comparison baseline. */ () => {
                if (!refresh) {
                  setBaseline(sourceTree?.revision ?? null);
                  setRefresh(true);
                } else void tree.refetch();
              }}
            >
              {installedSource ? "Reload source" : "Refresh upstream"}
            </button>}
          </div>
        )}
        {refresh && !installedSource && baseline && sourceTree && repository && (
          <p className="text-sm text-muted">
            {baseline === sourceTree.revision ? (
              "Already at the latest upstream revision."
            ) : (
              <a
                className="text-accent"
                href={`${repository}/compare/${baseline}...${sourceTree.revision}`}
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
        {!privateVersion && catalog.error && <p role="alert" className="rounded-lg border border-border p-5 text-sm text-warn">
          {catalog.error.message}
          {catalog.canRetry && <button className="ml-3 rounded border border-border px-3 py-1 text-accent" onClick={/** Retry the unavailable catalog read. */ () => void catalog.refetch()}>Retry</button>}
        </p>}
        {!privateVersion && !catalog.isPending && !catalog.error && !harness && <p role="alert" className="text-sm text-warn">Harness not found</p>}
        {unavailable && <p className="rounded-lg border border-border p-5 text-sm text-muted">{unavailable}</p>}
        {canRead && tree.error && (
          <p
            role="alert"
            className="rounded-lg border border-border p-5 text-sm text-warn"
          >
            {tree.error.message}
          </p>
        )}
        {external && !unavailable && <p className="rounded-lg border border-border p-5 text-sm text-muted">
          In-app source browsing currently supports GitHub repositories and installed packages. Use Upstream to browse this provider’s source.
        </p>}
        {((!privateVersion && catalog.isPending) || (canRead && tree.isPending)) && <p className="text-muted">Reading source tree…</p>}
        {sourceTree && (
          <>
            <div className="flex flex-wrap justify-between gap-3 text-xs text-muted">
              <span className="font-mono">
                {sourceTree.repository} · {sourceTree.revision.slice(0, 12)}
              </span>
              {refresh && !installedSource && (
                <span>
                  Latest upstream preview · existing runs keep their version
                </span>
              )}
            </div>
            <SourceBrowser
              key={`${name}-${view}-${sourceTree.revision}`}
              tree={sourceTree} path={path} onSelect={selectFile}
              content={file.data} loading={file.isFetching} error={file.error}
              copied={copied} onCopy={copy}
              rawUrl={path ? privateVersion
                ? `${privateHarnessUrl(name, "file", path)}&raw=true`
                : harnessFileUrl(name, view, sourceTree.revision, path, true)
                : undefined}
            />
          </>
        )}
        {!privateVersion && <SourceIntegration harness={harness} />}
      </div>
    </div>
  );
}
