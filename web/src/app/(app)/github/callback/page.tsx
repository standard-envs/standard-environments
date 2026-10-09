"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  addRepoSource,
  connectGithub,
  type GithubConnection,
  type GithubRepository,
} from "@/data/repo-sources-client";

/** Where GitHub returns after installing the App: proves the installation is the
 *  user's, then lets them pick which repositories to connect. */
export default function GithubCallbackPage() {
  const params = useSearchParams();
  const [connection, setConnection] = useState<GithubConnection | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [added, setAdded] = useState<ReadonlySet<number>>(new Set());
  const started = useRef(false);
  const installationId = Number(params.get("installation_id"));
  const code = params.get("code");
  const state = params.get("state");
  const missing = !installationId || !code || !state;

  useEffect(() => {
    // The code is single-use, so a re-render must not send it twice.
    if (started.current || !installationId || !code || !state) return;
    started.current = true;
    connectGithub({ installationId, code, state }).then(setConnection, (cause: unknown) =>
      setError(cause instanceof Error ? cause.message : "GitHub refused the connection"),
    );
  }, [installationId, code, state]);

  /** Connect one listed repository. */
  async function add(repository: GithubRepository) {
    if (!connection) return;
    try {
      await addRepoSource(connection.installation_id, repository);
      setAdded((previous) => new Set(previous).add(repository.github_repo_id));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not connect that repository");
    }
  }

  return (
    <div className="mx-auto max-w-3xl space-y-4 p-6">
      <h1 className="text-[15px] font-medium">Connect GitHub repositories</h1>
      {missing ? (
        <p role="alert" className="text-[12.5px] text-warn">
          GitHub did not return an installation; connect again from Settings.
        </p>
      ) : null}
      {error ? <p role="alert" className="text-[12.5px] text-warn">{error}</p> : null}
      {connection ? (
        <>
          <p className="text-[12.5px] text-muted">
            {`Installed on ${connection.account_login}. Pick the repositories to connect.`}
          </p>
          <ul className="divide-y divide-border-soft border-y border-border-soft">
            {connection.repositories.map((repository) => (
              <li key={repository.github_repo_id} className="flex items-center justify-between px-3 py-1.5">
                <span className="font-mono text-[11.5px]">
                  {repository.full_name}
                  {repository.private ? <span className="ml-2 text-faint">private</span> : null}
                </span>
                <Button
                  size="sm"
                  variant={added.has(repository.github_repo_id) ? "ghost" : "default"}
                  disabled={added.has(repository.github_repo_id)}
                  onClick={() => void add(repository)}
                >
                  {added.has(repository.github_repo_id) ? "Connected" : "Connect"}
                </Button>
              </li>
            ))}
          </ul>
        </>
      ) : !error && !missing ? (
        <p className="font-mono text-[11px] text-faint">checking with GitHub…</p>
      ) : null}
      <Link href="/settings?section=repositories" className="text-[12px] underline">
        Back to Repositories
      </Link>
    </div>
  );
}
