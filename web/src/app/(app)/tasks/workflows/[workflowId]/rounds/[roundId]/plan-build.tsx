"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import { useId } from "react";

import { useSwitchedOn } from "@/components/workflow-refinement";
import { RoundSteps } from "@/components/workflow-round";
import { fetchEvalForm, fetchPullRequestState, fetchRoundPatch, refinementKeys, type RoundPlan } from "@/data/refinement-client";
import { saveBlob } from "@/lib/download";

import { RetryBuild } from "../../workflow-run-actions";
import { MakeEvalLink } from "./eval/make-eval-link";
import { ReasonLine } from "./plan-actions";
import type { CommentPlace } from "./plan-comment";

/** The one shape of address the card makes a link of; anything else a record holds stays unlinked. */
const PULL_REQUEST = /^https:\/\/github\.com\/[\w.-]+\/[\w.-]+\/pull\/([1-9]\d*)$/;
const STANDINGS: Readonly<Record<string, string>> = { open: "Open", merged: "Merged", closed: "Closed" };
const NOT_KNOWN = "State not known";

/** How the build of an approved plan stands: its steps, its pull request, what failed and what its owner can do. */
export function PlanBuild({ place, data, owned }: { place: CommentPlace; data: RoundPlan; owned: boolean }) {
  const id = useId();
  const { userId, workflowId, roundId } = place;
  const link = data.pullRequest?.url?.match(PULL_REQUEST);
  // Review finding shown invalid: this sentence says what a failed pull request still has. On other
  // states the download button says it by itself, so the two have their own conditions.
  const kept = data.status === "pr_failed" && data.kept ? keptWords(data.kept) : null;
  return (
    <section aria-labelledby={id} className="surface-card space-y-1.5 px-4 py-2.5">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5">
        <h2 id={id} className="section-label">Build</h2>
        {/* Review finding shown invalid: the list is never empty, a round always has its three steps. */}
        <RoundSteps stages={data.stages} />
        {link ? <PullRequest place={place} url={link[0]} number={link[1]} /> : null}
        {owned ? (
          <div className="ml-auto flex flex-wrap items-center gap-2">
            {data.kept?.patch ? <Patch place={place} /> : null}
            <MakeEval place={place} />
          </div>
        ) : null}
      </div>
      {data.failure !== null ? <ReasonLine reason={data.failure} owned={owned} /> : null}
      {data.status === "not_published" ? <NotPublished files={data.pullRequest?.files ?? []} /> : null}
      {kept ? <p className="text-[12px] text-muted">{kept}</p> : null}
      {owned ? (
        <RetryBuild
          userId={userId}
          workflowId={workflowId}
          round={{ id: roundId, retryBuild: data.retryBuild, retryPullRequest: data.retryPullRequest }}
        />
      ) : null}
    </section>
  );
}

/** The way to the eval form, while the service offers an eval of this round: asked when shown and on its notices. */
function MakeEval({ place }: { place: CommentPlace }) {
  const { userId, workflowId, roundId } = place;
  const starts = useSwitchedOn("eval-creator") === true;
  const form = useQuery({
    // Under the round's key, so what reads the round again asks this again too.
    queryKey: [...refinementKeys.round(userId, workflowId, roundId), "eval-offer"],
    queryFn: ({ signal }) => fetchEvalForm(workflowId, roundId, signal),
    enabled: starts,
  });
  const offered = starts && !form.isError && form.data?.actions.some((action) => action.id === "start");
  return offered ? <MakeEvalLink workflowId={workflowId} roundId={roundId} /> : null;
}

/** What a failed pull request still has of its build, in words. */
function keptWords({ branch, patch }: { branch: boolean; patch: boolean }) {
  if (branch && patch) return "The build's branch and patch are kept.";
  if (branch) return "The build's branch is kept.";
  return patch ? "The build's patch is kept." : null;
}

/** The pull request's link, with how GitHub says it stands: asked when shown, on the round's notices and on focus. */
function PullRequest({ place, url, number }: { place: CommentPlace; url: string; number: string }) {
  const standing = useQuery({
    // Under the round's key, so what reads the round again asks this again too.
    // Review finding shown invalid: no record holds how a pull request stands (ADR-0086), so each read
    // of the round is a time to ask. Asking less would leave an old state on the page.
    queryKey: [...refinementKeys.round(place.userId, place.workflowId, place.roundId), "pull-request", url],
    queryFn: ({ signal }) => fetchPullRequestState(place.workflowId, place.roundId, signal),
    // Merged is final, so it is not asked again.
    enabled: (query) => query.state.data !== "merged",
    refetchOnWindowFocus: "always",
  });
  const known = standing.data === undefined ? null : (STANDINGS[standing.data] ?? NOT_KNOWN);
  const words = standing.isError ? NOT_KNOWN : known;
  return (
    <p className="flex flex-wrap items-center gap-2 text-[12.5px]">
      <a className="text-accent underline underline-offset-2" href={url} target="_blank" rel="noopener noreferrer">
        Pull request #{number}
      </a>
      {words ? <span role="status" className="text-muted">{words}</span> : null}
    </p>
  );
}

/** Why a finished build was not published, with the files that stopped it where they are known. */
function NotPublished({ files }: { files: readonly string[] }) {
  if (files.length === 0) {
    return (
      <p className="text-[12.5px]">
        Workflow files changed in the repository since the build, and the app may not push them. The final build was not pushed.
      </p>
    );
  }
  return (
    <div className="space-y-1">
      <p className="text-[12.5px]">It changes workflow files, which the app may not push. The final build was not pushed.</p>
      <ul aria-label="Workflow files" className="font-mono text-[11px] text-muted">
        {files.map((file) => <li key={file} className="break-all">{file}</li>)}
      </ul>
    </div>
  );
}

/** What the build changed, saved as a file for `git apply`. */
function Patch({ place }: { place: CommentPlace }) {
  const download = useMutation({
    mutationFn: async () => saveBlob(`${place.roundId}.patch`, await fetchRoundPatch(place.workflowId, place.roundId)),
  });
  return (
    <div className="space-y-1">
      <button type="button" className="button-secondary" disabled={download.isPending} onClick={() => download.mutate()}>
        {download.isPending ? "Downloading…" : "Download the change"}
      </button>
      {download.isError ? <p role="alert" className="text-[11.5px] text-err">Could not download the change. Try again.</p> : null}
    </div>
  );
}
