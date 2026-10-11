"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useEffect, useRef, useState } from "react";

import { pushPullRequest, type PromptPullRequest } from "@/data/prompt-workspaces-client";
import { connectGithub, type GithubConnection } from "@/data/repo-sources-client";

import { GITHUB_CONNECTION_ACK, GITHUB_CONNECTION_MESSAGE, RepoPicker } from "../repo-picker";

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
  if (tag !== "pr" || !code || !state) return <GithubCallback />;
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

/** Where GitHub returns after sign-in or install. In the popup it hands the result to
 *  the page that opened it and closes once acknowledged; else it shows the picker. */
function GithubCallback() {
  const params = useSearchParams();
  const [connection, setConnection] = useState<GithubConnection | null>(null);
  const [error, setError] = useState<string | null>(null);
  const started = useRef(false);
  const code = params.get("code");
  const state = params.get("state");
  const missing = !code || !state;

  useEffect(() => {
    // The code is single-use, so a re-render must not send it twice.
    if (started.current || !code || !state) return;
    started.current = true;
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
  }, [code, state]);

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
      {!connection && !error && !missing ? (
        <p className="font-mono text-[11px] text-faint">checking with GitHub…</p>
      ) : null}
      <Link href="/settings?section=repositories" className="text-[12px] underline">
        Back to Repositories
      </Link>
    </div>
  );
}
