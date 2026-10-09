"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  addRepoSource,
  connectGithub,
  githubStart,
  type GithubConnection,
  type GithubRepository,
} from "@/data/repo-sources-client";

/** Where GitHub returns after sign-in or install: proves which installations are the
 *  user's, then lets them pick repositories, or sends them to install the App. */
export default function GithubCallbackPage() {
  const params = useSearchParams();
  const [connection, setConnection] = useState<GithubConnection | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [added, setAdded] = useState<ReadonlySet<number>>(new Set());
  const started = useRef(false);
  const code = params.get("code");
  const state = params.get("state");
  const missing = !code || !state;

  useEffect(() => {
    // The code is single-use, so a re-render must not send it twice.
    if (started.current || !code || !state) return;
    started.current = true;
    connectGithub({ code, state }).then(setConnection, (cause: unknown) =>
      setError(cause instanceof Error ? cause.message : "GitHub refused the connection"),
    );
  }, [code, state]);

  /** Connect one listed repository of an installation. */
  async function add(installationId: number, repository: GithubRepository) {
    try {
      await addRepoSource(installationId, repository);
      setAdded((previous) => new Set(previous).add(repository.github_repo_id));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not connect that repository");
    }
  }

  /** Send the browser to the App's install page with a fresh `state`. */
  async function install() {
    try {
      window.location.assign((await githubStart()).install_url);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "GitHub is not available");
    }
  }

  return (
    <div className="mx-auto max-w-3xl space-y-4 p-6">
      <h1 className="text-[15px] font-medium">Connect GitHub repositories</h1>
      {missing ? (
        <p role="alert" className="text-[12.5px] text-warn">
          GitHub did not return a sign-in; connect again from Settings.
        </p>
      ) : null}
      {error ? <p role="alert" className="text-[12.5px] text-warn">{error}</p> : null}
      {connection && connection.installations.length === 0 ? (
        <div className="space-y-2">
          <p className="text-[12.5px] text-muted">
            The App is not installed on any account you use yet.
          </p>
          <Button onClick={() => void install()}>Install on GitHub</Button>
        </div>
      ) : null}
      {connection?.installations.map((installation) => (
        <section key={installation.installation_id} className="space-y-2">
          <p className="text-[12.5px] text-muted">
            {`Installed on ${installation.account_login}. Pick the repositories to connect.`}
          </p>
          <ul className="divide-y divide-border-soft border-y border-border-soft">
            {installation.repositories.map((repository) => (
              <li
                key={repository.github_repo_id}
                className="flex items-center justify-between px-3 py-1.5"
              >
                <span className="font-mono text-[11.5px]">
                  {repository.full_name}
                  {repository.private ? <span className="ml-2 text-faint">private</span> : null}
                </span>
                <Button
                  size="sm"
                  variant={added.has(repository.github_repo_id) ? "ghost" : "default"}
                  disabled={added.has(repository.github_repo_id)}
                  onClick={() => void add(installation.installation_id, repository)}
                >
                  {added.has(repository.github_repo_id) ? "Connected" : "Connect"}
                </Button>
              </li>
            ))}
          </ul>
        </section>
      ))}
      {!connection && !error && !missing ? (
        <p className="font-mono text-[11px] text-faint">checking with GitHub…</p>
      ) : null}
      <Link href="/settings?section=repositories" className="text-[12px] underline">
        Back to Repositories
      </Link>
    </div>
  );
}
