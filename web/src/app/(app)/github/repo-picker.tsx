"use client";

import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  addRepoSource,
  githubStart,
  type GithubConnection,
  type GithubRepository,
} from "@/data/repo-sources-client";

/** The `postMessage` type the callback popup sends its opener. */
export const GITHUB_CONNECTION_MESSAGE = "ge-github-connection";
/** The popup window's name, so a second click reuses it. */
export const GITHUB_POPUP = "ge-github";

/** Open *url* in the GitHub popup; false when the browser blocked it. */
export function openGithubPopup(url: string): boolean {
  const popup = window.open(url, GITHUB_POPUP, "popup,width=720,height=780");
  if (!popup) return false;
  popup.focus();
  return true;
}

/** Every installation's repositories with a Connect button each, or the install
 *  offer when the App is on no account the user uses. */
export function RepoPicker({
  connection,
  onAdded,
}: {
  readonly connection: GithubConnection;
  readonly onAdded?: () => void;
}) {
  const [added, setAdded] = useState<ReadonlySet<number>>(new Set());
  const [error, setError] = useState<string | null>(null);

  /** Connect one listed repository of an installation. */
  async function add(installationId: number, repository: GithubRepository) {
    setError(null);
    try {
      await addRepoSource(installationId, repository);
      setAdded((previous) => new Set(previous).add(repository.github_repo_id));
      onAdded?.();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not connect that repository");
    }
  }

  /** Open the App's install page, in the popup when the browser allows it. */
  async function install() {
    setError(null);
    try {
      const { install_url } = await githubStart();
      if (!openGithubPopup(install_url)) window.location.assign(install_url);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "GitHub is not available");
    }
  }

  return (
    <div className="space-y-3">
      {error ? <p role="alert" className="text-[12px] text-warn">{error}</p> : null}
      {connection.installations.length === 0 ? (
        <div className="space-y-2">
          <p className="text-[12.5px] text-muted">
            The App is not installed on any account you use yet.
          </p>
          <Button onClick={() => void install()}>Install on GitHub</Button>
        </div>
      ) : null}
      {connection.installations.map((installation) => (
        <section key={installation.installation_id} className="space-y-2">
          <p className="text-[12.5px] text-muted">
            {`Installed on ${installation.account_login}. Pick the repositories to connect.`}
          </p>
          <ul className="max-h-80 divide-y divide-border-soft overflow-y-auto border-y border-border-soft">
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
    </div>
  );
}
