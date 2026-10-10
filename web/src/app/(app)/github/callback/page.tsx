"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useEffect, useRef, useState } from "react";

import { connectGithub, type GithubConnection } from "@/data/repo-sources-client";

import { GITHUB_CONNECTION_ACK, GITHUB_CONNECTION_MESSAGE, RepoPicker } from "../repo-picker";

/** How long the popup waits for its opener to take the result before showing it. */
const ACK_WAIT_MS = 1000;

/** `useSearchParams` needs a Suspense boundary for the page to prerender. */
export default function GithubCallbackPage() {
  return (
    <Suspense fallback={null}>
      <GithubCallback />
    </Suspense>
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
