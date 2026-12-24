"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";

import { MachineCost } from "@/components/machine-cost";
import { safeHttpsUrl } from "@/components/source-browser";
import { Failure } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  decideEvalTask,
  type DecisionAction,
  type EvalDecision,
  type EvalTask,
  fetchEvalTarget,
  refinementKeys,
} from "@/data/refinement-client";
import { cn } from "@/lib/utils";

import { plain } from "../../evals-list";
import { pressFailure } from "../../workflows/[workflowId]/workflow-run-actions";

/** The confirmed press that can't be taken back, red as the app's other destructive confirms are. */
export const DANGER = "button-secondary border-err/50 bg-err-dim hover:border-err";

const UNDER_WAY: Readonly<Record<string, string>> = { accept: "Opening the pull request…", take: "Pushing the branch…" };

/** The task's pull request: the decision's own, else the newest one its pushes opened. */
function pullRequestOf(decision: EvalDecision): string | null {
  return safeHttpsUrl(decision.pull_request ?? decision.shared.findLast((push) => push.pull_request !== null)?.pull_request);
}

/** How far a decision got, in words and color, with the pull request the task has. */
function Decided({ decision }: { decision: EvalDecision }) {
  const link = pullRequestOf(decision);
  let words = plain(decision.state);
  let color = "text-muted";
  if (decision.state === "started") {
    words = UNDER_WAY[decision.action] ?? "Under way…";
    color = "text-accent";
  } else if (decision.state === "failed") {
    words = decision.error?.summary ?? "It did not go through.";
    color = "text-err";
  } else if (decision.state === "unconfirmed") {
    words = "It may not have gone through. Press again: it looks first and opens no second pull request.";
    color = "text-warn";
  } else if (decision.action === "accept") {
    words = "Accepted";
    color = "text-ok";
  } else if (decision.action === "take") {
    words = `Branch ${decision.branch ?? "pushed"}${decision.repository === null ? "" : ` on ${decision.repository}`}`;
    color = "text-ok";
  } else if (decision.action === "drop") {
    words = "Dropped";
  }
  return (
    <p role="status" className={cn("break-words text-[12px]", color)}>
      {words}
      {link !== null ? (
        <>
          {" "}
          <a className="text-accent underline" href={link} target="_blank" rel="noreferrer">Pull request</a>
        </>
      ) : null}
    </p>
  );
}

/** A task of the reader's eval: what was decided on it, and the buttons its record offers. */
export function TaskDecision({ userId, evalId, task, team, unfinished }: {
  userId: string;
  evalId: string;
  task: EvalTask;
  team: boolean;
  /** The team's run stopped before it had a score. */
  unfinished: boolean;
}) {
  const [confirming, setConfirming] = useState<DecisionAction | null>(null);
  const client = useQueryClient();
  const press = useMutation({
    /** Send the decision; a drop names no repository. */
    mutationFn: ({ action, repository }: { action: DecisionAction; repository?: string }) =>
      decideEvalTask(evalId, task.id, action, repository),
    /** Stays "Sending…" until the eval is read again, however the press was answered. */
    onSettled: () => client.invalidateQueries({ queryKey: refinementKeys.eval(userId, evalId) }),
  });
  const reasons = new Set(task.buttons.flatMap((button) => (button.enabled || button.whyNot === null ? [] : [button.whyNot])));

  let buttons: ReactNode = null;
  if (press.isPending) {
    buttons = <button type="button" className="button-secondary" disabled>Sending…</button>;
  } else if (confirming !== null) {
    buttons = (
      <Confirm
        userId={userId}
        evalId={evalId}
        task={task}
        action={confirming}
        team={team}
        unfinished={unfinished}
        onBack={() => setConfirming(null)}
        onSend={(repository) => {
          setConfirming(null);
          press.mutate({ action: confirming, repository });
        }}
      />
    );
  } else if (task.buttons.length > 0) {
    buttons = (
      <div className="flex flex-wrap gap-2">
        {task.buttons.map((button) => (
          <button
            key={button.id}
            type="button"
            className="button-secondary"
            disabled={!button.enabled}
            onClick={() => {
              // An earlier refusal is not about this press.
              press.reset();
              setConfirming(button.id);
            }}
          >
            {button.label}
          </button>
        ))}
      </div>
    );
  }

  return (
    <div className="space-y-1">
      {task.decision !== null ? <Decided decision={task.decision} /> : null}
      {buttons}
      {Array.from(reasons, (why) => <p key={why} className="text-[11px] text-faint">{why}</p>)}
      {press.isError ? <p role="alert" className="text-[11.5px] text-err">{pressFailure(press.error, "eval")}</p> : null}
    </div>
  );
}

/** What the press will do, said before it is sent. Accept and Take read the repository anew. */
function Confirm({ userId, evalId, task, action, team, unfinished, onBack, onSend }: {
  userId: string;
  evalId: string;
  task: EvalTask;
  action: DecisionAction;
  team: boolean;
  unfinished: boolean;
  onBack: () => void;
  onSend: (repository?: string) => void;
}) {
  const publishes = action !== "drop";
  const target = useQuery({
    queryKey: refinementKeys.target(userId, evalId, task.id),
    queryFn: ({ signal }) => fetchEvalTarget(evalId, signal),
    enabled: publishes,
    // What the person reads is what is sent: it is not read again while they decide, and not kept after.
    staleTime: Infinity,
    gcTime: 0,
    // A refusal is final, and a failure has its own Retry button.
    retry: false,
  });
  const back = <button type="button" className="button-secondary" onClick={onBack}>Back</button>;

  if (!publishes) {
    return (
      <div className="space-y-1 text-[12px]">
        <p className="text-muted">
          Sets it aside. Nothing is pushed.{task.decision !== null && pullRequestOf(task.decision) !== null ? " The pull request stays open." : null}
        </p>
        <div className="flex flex-wrap gap-2">
          {back}
          <button type="button" className={DANGER} onClick={() => onSend()}>Drop task</button>
        </div>
      </div>
    );
  }

  const found = target.data;
  if (!found) {
    const refused = target.error instanceof DatasetRequestError && target.error.status === 409;
    return (
      <div className="space-y-1 text-[12px]">
        {target.isError ? (
          <Failure text={refused ? target.error.message : "Could not read the repository."} onRetry={() => void target.refetch()} />
        ) : (
          <p role="status" className="text-faint">Reading the repository…</p>
        )}
        {back}
      </div>
    );
  }

  // Review note: the refusal above is shown as it comes: this read's one 409 sentence,
  // and the app's stand-in for none, both start with a capital.
  const where = `${found.repository} (${found.visibility})`;
  return (
    <div className="space-y-1 text-[12px]">
      <p className="break-words text-muted">
        {action === "accept"
          ? `Opens a pull request on ${where} with this task, its gate report and its scores.`
          : `Pushes this task to a branch on ${where}. No pull request.`}
        {team ? " The opening message is part of the task." : null} It takes a few minutes.
      </p>
      {unfinished ? <p className="text-err">The team run didn&apos;t finish and has no score.</p> : null}
      <p className="text-warn">Check the files for private details first.</p>
      <MachineCost what={action === "accept" ? "Opening the pull request" : "Pushing the branch"} model={false} />
      <div className="flex flex-wrap gap-2">
        {back}
        <button type="button" className="button-secondary" onClick={() => onSend(found.repository)}>
          {action === "accept" ? "Open pull request" : "Push branch"}
        </button>
      </div>
    </div>
  );
}
