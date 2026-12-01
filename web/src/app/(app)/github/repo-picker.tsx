"use client";

import { useState } from "react";

import { repoSourcesWriteKey, repoSourceMatches } from "@/components/repo-imports";
import { Button } from "@/components/ui/button";
import {
  addRepoSource,
  githubStart,
  type GithubConnection,
  type GithubRepository,
  type RepoSource,
} from "@/data/repo-sources-client";
import { addPendingWrite, nextWriteSequence } from "@/lib/pending-writes";
import { useIdentity } from "@/lib/identity";

/** The `postMessage` type the callback popup sends its opener. */
export const GITHUB_CONNECTION_MESSAGE = "ge-github-connection";
/** The opener's reply once it shows the connection; the popup closes only then. */
export const GITHUB_CONNECTION_ACK = "ge-github-connection-ack";
/** The popup window's name, so a second click reuses it. */
export const GITHUB_POPUP = "ge-github";
/** The `postMessage` type a callback page sends its opener for GitHub's install return. */
export const GITHUB_INSTALLED = "ge-github-installed";
/** The opener's reply once it takes the install return and signs the popup in again. */
export const GITHUB_INSTALLED_ACK = "ge-github-installed-ack";

/** The window `openGithub` opened last; an install return is taken only from it. */
let popupWindow: Window | null = null;

/** The GitHub popup this page opened, or null. */
export function githubPopup(): Window | null {
  return popupWindow;
}

/** The key a connected source is known by: its installation and repository. */
export function sourceKey(
  installationId: number,
  githubRepoId: number,
): string {
  return `${installationId}:${githubRepoId}`;
}

/** Open the GitHub popup on the click itself, then send it to the URL the API signs;
 *  a browser counts only a synchronous `window.open` as user-initiated. A blocked
 *  popup falls back to a full redirect, and a failed request closes the popup. */
export async function openGithub(
  pick: (start: Awaited<ReturnType<typeof githubStart>>) => string,
  { inPlace = false }: { readonly inPlace?: boolean } = {},
): Promise<void> {
  // Already in the popup (its callback page): navigate it, since re-opening by name
  // would blank this very window before the URL arrives.
  if (inPlace || window.name === GITHUB_POPUP) {
    window.location.assign(pick(await githubStart()));
    return;
  }
  const popup = window.open(
    "about:blank",
    GITHUB_POPUP,
    "popup,width=720,height=780",
  );
  popupWindow = popup;
  try {
    const url = pick(await githubStart());
    if (!popup) {
      window.location.assign(url);
      return;
    }
    popup.location.href = url;
    popup.focus();
  } catch (cause) {
    popup?.close();
    throw cause;
  }
}

/** Every installation's repositories with a Connect button each, or the install
 *  offer when the App is on no account the user uses. */
export function RepoPicker({
  connection,
  connectedKeys,
  onAdded,
  takesReturns = false,
}: {
  readonly connection: GithubConnection;
  /** `installation:repository` pairs already connected; a reinstall's new installation
   *  id does not match, so Connect stays open to refresh the source. */
  readonly connectedKeys?: ReadonlySet<string>;
  readonly onAdded?: () => void;
  /** The page takes GitHub's install returns from its popup and connects what was
   *  picked; without it GitHub's pages open in this window and the return lists them. */
  readonly takesReturns?: boolean;
}) {
  const { identity } = useIdentity();
  const [added, setAdded] = useState<ReadonlySet<string>>(new Set());
  const [pending, setPending] = useState<ReadonlySet<number>>(new Set());
  const [error, setError] = useState<string | null>(null);
  const connected = connectedKeys ?? added;

  /** Connect one listed repository of an installation, once per click. */
  async function add(installationId: number, repository: GithubRepository) {
    const id = repository.github_repo_id;
    const sequence = nextWriteSequence();
    setError(null);
    setPending((previous) => new Set(previous).add(id));
    try {
      const source = await addRepoSource(installationId, repository);
      addPendingWrite(repoSourcesWriteKey(identity.userId), {
        subject: `source:${source.source_id}`,
        sequence,
        kind: "add",
        apply: /** Add the connected source to the rows shown. */ (base: RepoSource[] | undefined) => [source,
          ...(base ?? []).filter((each) => each.source_id !== source.source_id)],
        matches: /** Whether the replica holds this write's fields. */ (replica) => Array.isArray(replica)
          && replica.some((row) => repoSourceMatches(row, source)),
      });
      setAdded((previous) =>
        new Set(previous).add(sourceKey(installationId, id)),
      );
      onAdded?.();
    } catch (cause) {
      setError(
        cause instanceof Error
          ? cause.message
          : "Could not connect that repository",
      );
    } finally {
      setPending((previous) => {
        const next = new Set(previous);
        next.delete(id);
        return next;
      });
    }
  }

  /** Open the App's install page, in the popup when the browser allows it. */
  async function install() {
    setError(null);
    try {
      await openGithub((start) => start.install_url, { inPlace: !takesReturns });
    } catch (cause) {
      setError(
        cause instanceof Error ? cause.message : "GitHub is not available",
      );
    }
  }

  return (
    <div className="space-y-3">
      {error ? (
        <p role="alert" className="text-[12px] text-warn">
          {error}
        </p>
      ) : null}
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
                  {repository.private ? (
                    <span className="ml-2 text-faint">private</span>
                  ) : null}
                </span>
                <Button
                  size="sm"
                  variant={
                    connected.has(
                      sourceKey(
                        installation.installation_id,
                        repository.github_repo_id,
                      ),
                    )
                      ? "ghost"
                      : "default"
                  }
                  disabled={
                    connected.has(
                      sourceKey(
                        installation.installation_id,
                        repository.github_repo_id,
                      ),
                    ) || pending.has(repository.github_repo_id)
                  }
                  onClick={() =>
                    void add(installation.installation_id, repository)
                  }
                >
                  {connected.has(
                    sourceKey(
                      installation.installation_id,
                      repository.github_repo_id,
                    ),
                  )
                    ? "Connected"
                    : "Connect"}
                </Button>
              </li>
            ))}
          </ul>
        </section>
      ))}
      {connection.installations.length > 0 ? (
        <div className="flex items-center gap-3">
          <Button size="sm" variant="ghost" onClick={() => void install()}>
            Choose repositories on GitHub
          </Button>
          <span className="text-[11.5px] text-faint">
            {takesReturns
              ? "Repositories you pick there are connected when you come back."
              : "Repositories you pick there are listed here when you come back."}
          </span>
        </div>
      ) : null}
    </div>
  );
}
