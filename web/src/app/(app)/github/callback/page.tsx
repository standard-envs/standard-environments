"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import { connectGithub, type GithubConnection } from "@/data/repo-sources-client";

import { GITHUB_CONNECTION_MESSAGE, RepoPicker } from "../repo-picker";

/** Where GitHub returns after sign-in or install. In the popup it hands the result to
 *  the page that opened it and closes; opened directly, it shows the picker itself. */
export default function GithubCallbackPage() {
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
        if (opener && !opener.closed) {
          opener.postMessage(
            { type: GITHUB_CONNECTION_MESSAGE, connection: result },
            window.location.origin,
          );
          window.close();
          return;
        }
        setConnection(result);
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
