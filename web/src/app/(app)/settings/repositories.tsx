"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";

import { RepoImportCell, useRepoSources } from "@/components/repo-imports";
import { Button } from "@/components/ui/button";
import { orgKeys } from "@/data/orgs-hooks";
import {
  fetchRepoManifest,
  MAX_REPO_SOURCES,
  parseGithubConnection,
  removeRepoSource,
  type GithubConnection,
  type RepoSource,
} from "@/data/repo-sources-client";

import { useIdentity } from "@/lib/identity";

import {
  GITHUB_CONNECTION_ACK,
  GITHUB_CONNECTION_MESSAGE,
  openGithub,
  RepoPicker,
  sourceKey,
} from "../github/repo-picker";

const MANIFEST_TEXT = {
  found: "ge.toml found",
  missing: "no ge.toml: evals/ is read",
  invalid: "ge.toml is invalid",
  disconnected: "App removed on GitHub",
  "no-access": "you no longer have access on GitHub",
} as const;

/** One connected repository with its manifest status at the default branch. */
function SourceRow({ source }: { readonly source: RepoSource }) {
  const queryClient = useQueryClient();
  const { identity, capabilities } = useIdentity();
  // Review note (PR 797): one manifest read per row is deliberate; a user's sources are
  // the handful they connected, and the list stops at 200 with a notice.
  const manifest = useQuery({
    queryKey: ["repo-manifest", identity.userId, source.source_id],
    queryFn: ({ signal }) => fetchRepoManifest(source.source_id, signal),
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
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: ["repo-sources"] }),
  });
  return (
    <tr className="border-b border-border-soft align-top">
      <td className="px-3 py-1.5 font-mono text-[11.5px]">
        {source.full_name}
      </td>
      <td className="px-3 py-1.5 font-mono text-[11px] text-muted">
        {source.default_branch}
      </td>
      <td className="px-3 py-1.5 text-[11.5px]">
        {manifest.data ? (
          <span title={manifest.data.reason ?? undefined}>
            {MANIFEST_TEXT[manifest.data.status]}
            {/* Found away from the root (a plugin's ge.toml), so the row says where. */}
            {manifest.data.status === "found" && manifest.data.path && manifest.data.path !== source.manifest_path ? (
              <span className="block font-mono text-[10.5px] text-muted">
                {manifest.data.path}
              </span>
            ) : null}
            {manifest.data.reason && manifest.data.status === "invalid" ? (
              <span className="block font-mono text-[10.5px] text-warn">
                {manifest.data.reason}
              </span>
            ) : null}
          </span>
        ) : manifest.error ? (
          <span className="text-warn">{manifest.error.message}</span>
        ) : (
          <span className="text-faint">reading…</span>
        )}
      </td>
      <td className="px-3 py-1.5">
        <RepoImportCell source={source} canWrite={capabilities.canWrite} />
      </td>
      <td className="px-3 py-1.5 text-right">
        <Button
          variant="ghost"
          size="sm"
          disabled={remove.isPending}
          onClick={() => remove.mutate()}
        >
          Remove
        </Button>
        {remove.error ? (
          <p role="alert" className="text-[11px] text-warn">
            {remove.error.message}
          </p>
        ) : null}
      </td>
    </tr>
  );
}

/** Settings → Repositories: connect GitHub repositories through the platform's App. */
export function Repositories() {
  const queryClient = useQueryClient();
  const { identity } = useIdentity();
  const userId = identity.userId;
  const sources = useRepoSources();
  const [error, setError] = useState<string | null>(null);
  // Held per user, so switching identity never shows another account's repositories.
  const [received, setReceived] = useState<{
    userId: string;
    value: GithubConnection;
  } | null>(null);
  const connection = received?.userId === userId ? received.value : null;

  useEffect(() => {
    /** Take the connection the callback popup posts; anything else is ignored. */
    function receive(event: MessageEvent) {
      if (event.origin !== window.location.origin) return;
      const data = event.data as {
        type?: unknown;
        connection?: unknown;
      } | null;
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
    }
    window.addEventListener("message", receive);
    return () => window.removeEventListener("message", receive);
  }, [userId, queryClient]);

  /** Open GitHub's sign-in in a popup (a full redirect when blocked); it returns
   *  whether or not the App is installed. */
  async function connect() {
    setError(null);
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
      <p className="max-w-prose text-[12.5px] text-muted">
        Connect a repository through the platform&apos;s GitHub App. The
        platform reads it with a short-lived token for that repository alone.
        Import evals reads every folder holding a <code>task.toml</code> under{" "}
        <code>evals/</code>, or under the folder a <code>ge.toml</code> at its
        root names, into your tasks.
      </p>
      <Button onClick={() => void connect()}>Connect GitHub</Button>
      {error ? (
        <p role="alert" className="text-[12px] text-warn">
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
        />
      ) : null}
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
      {sources.data && sources.data.length >= MAX_REPO_SOURCES ? (
        <p className="text-[11.5px] text-faint">
          {`Showing the newest ${MAX_REPO_SOURCES} repositories; remove some to see older ones.`}
        </p>
      ) : null}
      {sources.data && sources.data.length > 0 ? null : sources.data ? (
        <p className="font-mono text-[11px] text-faint">
          No repositories connected yet.
        </p>
      ) : sources.error ? (
        <p role="alert" className="text-[12px] text-warn">
          {sources.error.message}
        </p>
      ) : null}
    </div>
  );
}
