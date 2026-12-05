"use client";

import { queryView, useMarkContent } from "@/lib/page-reads";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useRef, useState } from "react";

import { RepoImportCell, markRepoWrite, repoManifestQuery, useRepoSources } from "@/components/repo-imports";
import { Button } from "@/components/ui/button";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import { orgKeys } from "@/data/orgs-hooks";
import {
  addRepoSource,
  githubStart,
  parseGithubConnection,
  removeRepoSource,
  type GithubConnection,
  type RepoManifestStatus,
  type RepoSet,
  type RepoSource,
} from "@/data/repo-sources-client";

import { nextWriteSequence } from "@/lib/pending-writes";
import { useIdentity } from "@/lib/identity";

import {
  GITHUB_CONNECTION_ACK,
  GITHUB_CONNECTION_MESSAGE,
  GITHUB_INSTALLED,
  GITHUB_INSTALLED_ACK,
  githubPopup,
  openGithub,
  RepoPicker,
  sourceKey,
} from "../github/repo-picker";

const MANIFEST_TEXT = {
  found: "se.toml found",
  missing: "no se.toml: evals/ is read",
  invalid: "se.toml is invalid",
  disconnected: "App removed on GitHub",
  "no-access": "you no longer have access on GitHub",
} as const;

/** One eval set's manifest: found (with its path when away from the root), missing,
 *  or invalid with the reason. */
function SetStatus({ set, source }: { readonly set: RepoSet; readonly source: RepoSource }) {
  return (
    <span title={set.reason ?? undefined}>
      {MANIFEST_TEXT[set.status]}
      {/* A found or invalid set away from the source's path says where it is. */}
      {set.status !== "missing" && set.path !== source.manifest_path ? (
        <span className="block font-mono text-[10.5px] text-muted">{set.path}</span>
      ) : null}
      {set.reason && set.status === "invalid" ? (
        <span className="block font-mono text-[10.5px] text-warn">{set.reason}</span>
      ) : null}
    </span>
  );
}

/** One eval set's manifest, fallback repository status, or loading placeholder. */
function ManifestStatus({
  set,
  source,
  data,
  error,
}: {
  readonly set: RepoSet | null;
  readonly source: RepoSource;
  readonly data: Pick<RepoManifestStatus, "status" | "reason"> | undefined;
  readonly error: Error | null;
}) {
  if (set) return <SetStatus set={set} source={source} />;
  if (data) return <span title={data.reason ?? undefined}>{MANIFEST_TEXT[data.status]}</span>;
  if (!error) return <span className="text-faint">reading…</span>;
  return null;
}

/** One connected repository, a row per eval set at the default branch. */
function SourceRow({ source }: { readonly source: RepoSource }) {
  const queryClient = useQueryClient();
  const { identity, capabilities } = useIdentity();
  // The stored snapshot answers while it is current; a missing or stale one falls back
  // to the REST read. Refresh is the one-shot way to reread a current snapshot.
  const [refreshing, setRefreshing] = useState(false);
  const [refreshFailed, setRefreshFailed] = useState(false);
  const [refreshFrom, setRefreshFrom] = useState<RepoSource["snapshot"]>();
  const [refreshVersion, setRefreshVersion] = useState(0);
  const refreshId = useId();
  const refreshKey = refreshVersion === 0 ? 0 : `${refreshId}:${refreshVersion}`;
  const refreshActive = refreshing && source.snapshot === refreshFrom;
  const stored =
    source.snapshot !== null && source.snapshot_stale_at === null && !refreshActive;
  const settleRefresh = (failed: boolean) => {
    setRefreshing(false);
    setRefreshFailed(failed);
  };
  const manifest = useQuery({
    ...repoManifestQuery(identity.userId, source, queryClient, refreshKey, settleRefresh),
    enabled: !stored,
  });
  const refreshed = manifest.data;
  const moved =
    refreshed !== undefined &&
    (refreshed.full_name !== source.full_name ||
      refreshed.default_branch !== source.default_branch);
  useEffect(() => {
    // The read stored a rename or new branch; reload the list so the row shows it.
    if (moved)
      void queryClient.invalidateQueries({ queryKey: ["repo-sources"] });
  }, [moved, queryClient]);
  const remove = useMutation({
    mutationFn: () => removeRepoSource(source.source_id),
    onMutate: /** The request's start order, so a late answer cannot win. */ () => ({ sequence: nextWriteSequence() }),
    onSuccess: /** Drop the removed row until the replica confirms it. */ (_done, _vars, context) => {
      markRepoWrite(identity.userId, source, "remove", context?.sequence);
      return Promise.all([
        queryClient.invalidateQueries({ queryKey: ["repo-sources"] }),
        // The source's links go with it, and a benchmark read states whether one remains.
        queryClient.invalidateQueries({ queryKey: customBenchmarkKeys.all(identity.userId) }),
      ]);
    },
  });
  // One row per eval set; before the read lands, or when the repository is
  // unreadable, a single row says why.
  const cachedManifest = queryClient
    .getQueryCache()
    .findAll({ queryKey: ["repo-manifest", identity.userId, source.source_id] })
    .filter((query) => query.state.data !== undefined)
    .sort((left, right) => right.state.dataUpdatedAt - left.state.dataUpdatedAt)[0]
    ?.state.data as RepoManifestStatus | undefined;
  const currentSnapshot =
    source.snapshot !== null && source.snapshot_stale_at === null
      ? source.snapshot
      : undefined;
  const manualResult =
    source.snapshot === refreshFrom && manifest.data !== undefined
      ? manifest.data
      : undefined;
  const shown = stored
    ? manualResult ?? source.snapshot
    : manifest.data ?? currentSnapshot ?? cachedManifest ?? source.snapshot;
  const refreshError = refreshFailed && source.snapshot === refreshFrom;
  const sets: readonly (RepoSet | null)[] = shown?.sets.length ? shown.sets : [null];
  return (
    <>
      {sets.map((set, index) => (
        <tr
          key={index === 0 ? "repository" : set?.path}
          className={
            index === sets.length - 1 ? "border-b border-border-soft align-top" : "align-top"
          }
        >
          {index === 0 ? (
            <>
              <td rowSpan={sets.length} className="px-3 py-1.5 font-mono text-[11.5px]">
                {source.full_name}
              </td>
              <td
                rowSpan={sets.length}
                className="px-3 py-1.5 font-mono text-[11px] text-muted"
              >
                {source.default_branch}
              </td>
            </>
          ) : null}
          <td className="px-3 py-1.5 text-[11.5px]">
            <ManifestStatus
              set={set}
              source={source}
              data={shown ?? undefined}
              error={stored && !refreshError ? null : manifest.error}
            />
            {index === 0 && (refreshError || !stored) && manifest.error ? (
              <p role="alert" className="text-[11px] text-err">
                {manifest.error.message}
              </p>
            ) : null}
          </td>
          <td className="px-3 py-1.5">
            {set ? (
              <RepoImportCell
                key={set.path}
                source={source}
                manifestPath={set.path}
                canWrite={capabilities.canWrite}
              />
            ) : null}
          </td>
          {index === 0 ? (
            <td rowSpan={sets.length} className="px-3 py-1.5 text-right">
              <Button
                variant="ghost"
                size="sm"
                disabled={manifest.isFetching}
                onClick={() => {
                  setRefreshFailed(false);
                  setRefreshFrom(source.snapshot);
                  setRefreshing(true);
                  setRefreshVersion((version) => version + 1);
                }}
              >
                Refresh
              </Button>
              <Button
                variant="ghost"
                size="sm"
                disabled={remove.isPending}
                onClick={() => remove.mutate()}
              >
                Remove
              </Button>
              {remove.error ? (
                <p role="alert" className="text-[11px] text-err">
                  {remove.error.message}
                </p>
              ) : null}
            </td>
          ) : null}
        </tr>
      ))}
    </>
  );
}

/** Settings → Repositories: connect GitHub repositories through the platform's App. */
export function Repositories() {
  const queryClient = useQueryClient();
  const { identity } = useIdentity();
  const userId = identity.userId;
  const sources = useRepoSources();
  useMarkContent(queryView(sources, { keepsData: true }) === "content");
  const [error, setError] = useState<string | null>(null);
  // Held per user, so switching identity never shows another account's repositories.
  const [received, setReceived] = useState<{
    userId: string;
    value: GithubConnection;
  } | null>(null);
  const connection = received?.userId === userId ? received.value : null;
  // The installation GitHub's install page returned from, until its sign-in arrives.
  const returnedFrom = useRef<number | null>(null);

  useEffect(() => {
    // An install return belongs to the identity that took it, like the connection.
    returnedFrom.current = null;
    /** Take the connection the callback popup posts, or its install return; anything
     *  else is ignored. */
    function receive(event: MessageEvent) {
      const data = event.data as {
        type?: unknown;
        connection?: unknown;
        installationId?: unknown;
      } | null;
      if (data?.type === GITHUB_INSTALLED) {
        void signInAgain(event, data.installationId);
        return;
      }
      if (event.origin !== window.location.origin) return;
      if (data?.type !== GITHUB_CONNECTION_MESSAGE) return;
      const parsed = parseGithubConnection(data.connection);
      if (!parsed) return;
      setReceived({ userId, value: parsed });
      // The connect rewrote the user's grants, which name their GitHub orgs and memberships.
      void queryClient.invalidateQueries({ queryKey: orgKeys.own(userId) });
      (event.source as Window | null)?.postMessage(
        { type: GITHUB_CONNECTION_ACK },
        window.location.origin,
      );
      const installationId = returnedFrom.current;
      returnedFrom.current = null;
      if (installationId !== null) void connectPicked(parsed, installationId);
    }

    /** GitHub sends its install page's return to the App's first callback, perhaps another
     *  deployment's, so this page signs its own popup in again to list the change here. */
    async function signInAgain(event: MessageEvent, installationId: unknown) {
      const popup = githubPopup();
      if (!popup || event.source !== popup || typeof installationId !== "number") return;
      popup.postMessage({ type: GITHUB_INSTALLED_ACK }, event.origin);
      setError(null);
      returnedFrom.current = installationId;
      try {
        popup.location.href = (await githubStart()).authorize_url;
      } catch (cause) {
        returnedFrom.current = null;
        popup.close();
        setError(cause instanceof Error ? cause.message : "GitHub is not available");
      }
    }

    /** Connect the repositories newly picked on GitHub in the installation it returned from. */
    async function connectPicked(connection: GithubConnection, installationId: number) {
      const picked =
        connection.installations
          .find((installation) => installation.installation_id === installationId)
          ?.repositories.filter((repository) => repository.added) ?? [];
      if (picked.length === 0) return;
      // An All-repositories pick connects every repository it lists, at once and uncapped;
      // the owner chose automatic connection knowing that.
      const sequence = nextWriteSequence();
      const results = await Promise.allSettled(
        picked.map(/** Connect one picked repository. */ (repository) => addRepoSource(installationId, repository)),
      );
      for (const result of results) {
        if (result.status !== "fulfilled") continue;
        const source = result.value;
        markRepoWrite(userId, source, "add", sequence);
      }
      void queryClient.invalidateQueries({ queryKey: ["repo-sources"] });
      const failed = results.flatMap(/** Name each refused repository. */ (result, index) =>
        result.status === "rejected"
          ? [
              `${picked[index].full_name}: ${
                result.reason instanceof Error ? result.reason.message : "not connected"
              }`,
            ]
          : [],
      );
      if (failed.length > 0) setError(failed.join("; "));
    }
    window.addEventListener("message", receive);
    return () => window.removeEventListener("message", receive);
  }, [userId, queryClient]);

  /** Open GitHub's sign-in in a popup (a full redirect when blocked); it returns
   *  whether or not the App is installed. */
  async function connect() {
    setError(null);
    // Only a sign-in the install return started may connect what was picked there.
    returnedFrom.current = null;
    try {
      await openGithub((start) => start.authorize_url);
    } catch (cause) {
      setError(
        cause instanceof Error ? cause.message : "GitHub is not available",
      );
    }
  }

  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      <div data-docs-target="settings-repositories-connect" tabIndex={-1} className="space-y-4">
        <p className="max-w-prose text-[12.5px] text-muted">
          Connect a repository through the platform&apos;s GitHub App. The
          platform reads it with a short-lived token for that repository alone.
          Each <code>se.toml</code> in it is an eval set, imported and kept on a
          benchmark of its own: Import evals reads every folder holding a{" "}
          <code>task.toml</code> under the folder it names (<code>evals/</code>{" "}
          when the repository has none) into your tasks.
        </p>
        <Button onClick={() => void connect()}>Connect GitHub</Button>
      </div>
      {error ? (
        <p role="alert" className="text-[12px] text-err">
          {error}
        </p>
      ) : null}
      {connection ? (
        <RepoPicker
          connection={connection}
          connectedKeys={
            new Set(
              (sources.data ?? []).map((source) =>
                sourceKey(source.installation_id, source.github_repo_id),
              ),
            )
          }
          onAdded={() =>
            void queryClient.invalidateQueries({ queryKey: ["repo-sources"] })
          }
          takesReturns
        />
      ) : null}
      <div data-docs-target="settings-repositories-import" tabIndex={-1} className="space-y-4">
        {sources.data && sources.data.length > 0 ? (
          <table className="w-full max-w-4xl text-left">
            <thead className="border-y border-border-soft bg-elev text-[10.5px] text-faint">
              <tr>
                <th className="px-3 py-2 font-medium">Repository</th>
                <th className="px-3 py-2 font-medium">Branch</th>
                <th className="px-3 py-2 font-medium">Manifest</th>
                <th className="px-3 py-2 font-medium">Evals</th>
                <th className="px-3 py-2" />
              </tr>
            </thead>
            <tbody>
              {sources.data.map((source) => (
                <SourceRow key={source.source_id} source={source} />
              ))}
            </tbody>
          </table>
        ) : null}
        {sources.data && sources.data.length === 0 ? (
          <p className="font-mono text-[11px] text-faint">
            No repositories connected yet.
          </p>
        ) : null}
        {/* Review finding shown invalid: docs_seed Settings guides omit generic transient
            refresh-error alerts, so this alert stays beside cached rows with no guide edit. */}
        {sources.error ? (
          <p role="alert" className="text-[12px] text-err">
            {sources.error.message}
          </p>
        ) : null}
      </div>
    </div>
  );
}
