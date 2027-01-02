"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useEffect, useRef, useState } from "react";

import { pushPullRequest, type PromptPullRequest } from "@/data/prompt-workspaces-client";
import { connectGithub, githubStart, type GithubConnection } from "@/data/repo-sources-client";
import { useDocumentTitle } from "@/lib/page-title";

import {
  GITHUB_CONNECTION_ACK,
  GITHUB_CONNECTION_MESSAGE,
  GITHUB_INSTALLED,
  GITHUB_INSTALLED_ACK,
  RepoPicker,
} from "../repo-picker";

/** How long the popup waits for its opener to take the result before showing it. */
const ACK_WAIT_MS = 1000;

/** `useSearchParams` needs a Suspense boundary for the page to prerender. */
export default function GithubCallbackPage() {
  return (
    <Suspense fallback={null}>
      <GithubReturn />
    </Suspense>
  );
}

/** A benchmark id; the state's id goes into an API path, so nothing else may. */
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

/** A pull-request sign-in pushes the benchmark its `pr.<id>.` state names; any other
 *  state connects GitHub. */
function GithubReturn() {
  const params = useSearchParams();
  const code = params.get("code");
  const state = params.get("state");
  const [tag, benchmarkId = ""] = (state ?? "").split(".");
  const isPrReturn = tag === "pr" && Boolean(code) && Boolean(state);
  useDocumentTitle(isPrReturn ? "Pull request" : "Connect GitHub");
  if (!isPrReturn || !code || !state) return <GithubCallback />;
  if (!UUID.test(benchmarkId)) {
    return (
      <p role="alert" className="mx-auto max-w-3xl p-6 text-[12.5px] text-warn">
        This is not a pull request sign-in from a benchmark; start again from its Prompts tab.
      </p>
    );
  }
  return <PullRequestReturn benchmarkId={benchmarkId} code={code} state={state} />;
}

/** Hands GitHub's code to the push once, then links the pull request it made. */
function PullRequestReturn({
  benchmarkId,
  code,
  state,
}: {
  readonly benchmarkId: string;
  readonly code: string;
  readonly state: string;
}) {
  const [pull, setPull] = useState<PromptPullRequest | null>(null);
  const [error, setError] = useState<string | null>(null);
  const started = useRef(false);

  useEffect(() => {
    // The code is single-use, so a re-render must not send it twice.
    if (started.current) return;
    started.current = true;
    pushPullRequest(benchmarkId, { code, state }).then(setPull, (cause: unknown) =>
      setError(cause instanceof Error ? cause.message : "GitHub refused the pull request"),
    );
  }, [benchmarkId, code, state]);

  return (
    <div className="mx-auto max-w-3xl space-y-4 p-6">
      <h1 className="text-[15px] font-medium">Pull request</h1>
      {error ? <p role="alert" className="text-[12.5px] text-warn">{error}</p> : null}
      {pull ? (
        <p className="text-[12.5px]">
          Pushed {pull.files.length} file{pull.files.length === 1 ? "" : "s"} to{" "}
          <code>{pull.branch}</code>:{" "}
          <a href={pull.url} target="_blank" rel="noreferrer" className="underline">
            Pull request #{pull.number}
          </a>
        </p>
      ) : null}
      {!pull && !error ? (
        <p className="font-mono text-[11px] text-faint">pushing to GitHub…</p>
      ) : null}
      <Link href={`/benchmarks/custom/${benchmarkId}?view=prompts`} className="text-[12px] underline">
        Back to the benchmark&apos;s prompts
      </Link>
    </div>
  );
}

/** Hand GitHub's install return to the window that opened the popup, which signs in again
 *  for its own origin; resolves whether it acknowledged within `ACK_WAIT_MS`. */
function handBack(opener: Window, installationId: number, setupAction: string): Promise<boolean> {
  return new Promise((resolve) => {
    const timer = window.setTimeout(() => finish(false), ACK_WAIT_MS);
    /** Settle once and stop listening. */
    function finish(taken: boolean) {
      window.clearTimeout(timer);
      window.removeEventListener("message", acknowledged);
      resolve(taken);
    }
    /** The opener's reply; it may be another deployment's page, so its window is checked. */
    function acknowledged(event: MessageEvent) {
      if (event.source !== opener) return;
      if ((event.data as { type?: unknown } | null)?.type === GITHUB_INSTALLED_ACK) finish(true);
    }
    window.addEventListener("message", acknowledged);
    opener.postMessage({ type: GITHUB_INSTALLED, installationId, setupAction }, "*");
  });
}

/** Where GitHub returns after sign-in or install. In the popup it hands the result to
 *  the page that opened it and closes once acknowledged; else it shows the picker. */
function GithubCallback() {
  const params = useSearchParams();
  const [connection, setConnection] = useState<GithubConnection | null>(null);
  const [error, setError] = useState<string | null>(null);
  // "returning": the opener took the install return; "handed": it took the connection.
  const [stage, setStage] = useState<"checking" | "returning" | "handed">("checking");
  const started = useRef(false);
  // Cleared when the user leaves the page, so a late hand-back answer navigates nothing.
  const mounted = useRef(true);
  const code = params.get("code");
  const state = params.get("state");
  const setupAction = params.get("setup_action");
  const installationId = Number(params.get("installation_id") ?? Number.NaN);
  // An install return without `state` signs in again instead of reporting it missing.
  const missing = (!code || !state) && !setupAction;

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    // The code is single-use, so a re-render must not send it twice.
    if (started.current) return;
    started.current = true;
    /** Spend the code here and hand the connection to the opener, or show it. */
    function connect() {
      if (!code || !state) {
        if (setupAction) signInAgain();
        return;
      }
      connectGithub({ code, state }).then(
        (result) => {
          const opener = window.opener as Window | null;
          if (!opener || opener.closed) {
            setConnection(result);
            return;
          }
          // The code is spent, so the result must land somewhere: close only on the
          // opener's acknowledgement, else show the picker here.
          const fallback = window.setTimeout(() => {
            window.removeEventListener("message", acknowledged);
            setConnection(result);
          }, ACK_WAIT_MS);
          /** Close once the opener says it holds the connection. */
          function acknowledged(event: MessageEvent) {
            if (event.origin !== window.location.origin) return;
            if ((event.data as { type?: unknown } | null)?.type !== GITHUB_CONNECTION_ACK) return;
            window.clearTimeout(fallback);
            window.removeEventListener("message", acknowledged);
            // A browser may refuse the close; the page then says where the list went.
            setStage("handed");
            window.close();
          }
          window.addEventListener("message", acknowledged);
          opener.postMessage(
            { type: GITHUB_CONNECTION_MESSAGE, connection: result },
            window.location.origin,
          );
        },
        (cause: unknown) =>
          setError(cause instanceof Error ? cause.message : "GitHub refused the connection"),
      );
    }
    /** An install return with no `state` (GitHub's settings page sends none) and no
     *  opener to take it signs in again here, so the change is listed with no extra click. */
    function signInAgain() {
      setStage("returning");
      githubStart().then(
        (start) => {
          if (mounted.current) window.location.assign(start.authorize_url);
        },
        (cause: unknown) =>
          setError(cause instanceof Error ? cause.message : "GitHub is not available"),
      );
    }
    const opener = window.opener as Window | null;
    if (!setupAction || !opener || opener.closed || !Number.isSafeInteger(installationId)) {
      connect();
      return;
    }
    // GitHub sends every install return to the App's first callback, perhaps another
    // deployment's; the opener signs in again for itself, so this code stays unspent.
    void handBack(opener, installationId, setupAction).then((taken) => {
      if (!mounted.current) return;
      if (taken) setStage("returning");
      else connect();
    });
  }, [code, state, setupAction, installationId]);

  return (
    <div className="mx-auto max-w-3xl space-y-4 p-6">
      <h1 className="text-[15px] font-medium">Connect GitHub repositories</h1>
      {missing ? (
        <p role="alert" className="text-[12.5px] text-warn">
          GitHub did not return a sign-in; connect again from Settings.
        </p>
      ) : null}
      {error ? <p role="alert" className="text-[12.5px] text-warn">{error}</p> : null}
      {connection ? <RepoPicker connection={connection} /> : null}
      {stage === "returning" && !error ? (
        <p className="font-mono text-[11px] text-faint">Back to GitHub sign-in…</p>
      ) : null}
      {stage === "handed" ? (
        <p className="text-[12.5px]">
          Connected. Your repositories are on the page you came from; you can close this
          window.
        </p>
      ) : null}
      {stage === "checking" && !connection && !error && !missing ? (
        <p className="font-mono text-[11px] text-faint">checking with GitHub…</p>
      ) : null}
      <Link href="/settings?section=repositories" className="text-[12px] underline">
        Back to Repositories
      </Link>
    </div>
  );
}
