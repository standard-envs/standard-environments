"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { MachineCost } from "@/components/machine-cost";
import { safeHttpsUrl } from "@/components/source-browser";
import { Failure } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  decideEvalTask,
  type DecisionAction,
  type EvalChoice,
  type EvalDecision,
  type EvalTarget,
  type EvalTask,
  fetchEvalTarget,
  refinementKeys,
} from "@/data/refinement-client";
import { cn } from "@/lib/utils";

import { plain } from "../../evals-list";
import { pressFailure } from "../../workflows/[workflowId]/workflow-run-actions";

/** The confirmed press that can't be taken back, red as the app's other destructive confirms are. */
export const DANGER = "button-secondary border-err/50 bg-err-dim hover:border-err";

const UNDER_WAY: Readonly<Record<string, string>> = {
  accept: "Opening the pull request…",
  setup: "Opening the setup pull request…",
  take: "Pushing the branch…",
};

/** A pending or failed decision can still carry an earlier pull request in its own field. */
function pullRequestsOf(decision: EvalDecision) {
  const direct = safeHttpsUrl(decision.pull_request);
  const current = decision.state === "made" && (decision.action === "accept" || decision.action === "setup") ? direct : null;
  const earlier = new Set<string>();
  for (const push of decision.shared.toReversed()) {
    const link = safeHttpsUrl(push.pull_request);
    if (link && link !== current) earlier.add(link);
  }
  if (direct && !current) earlier.add(direct);
  return { current, earlier: [...earlier] };
}

/** Show the decision's status separately from earlier pull requests. */
function Decided({ decision }: { decision: EvalDecision }) {
  const { current, earlier } = pullRequestsOf(decision);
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
  } else if (decision.action === "setup") {
    words = "Setup PR (unscored)";
    color = "text-warn";
  } else if (decision.action === "take") {
    words = `Branch ${decision.branch ?? "pushed"}${decision.repository === null ? "" : ` on ${decision.repository}`}`;
    color = "text-ok";
  } else if (decision.action === "drop") {
    words = "Dropped";
  }
  return (
    <>
      <p role="status" className={cn("break-words text-[12px]", color)}>
        {words}
        {current && (
          <>
            {" "}
            <a className="text-accent underline" href={current} target="_blank" rel="noreferrer">
              {decision.action === "setup" ? "Setup pull request" : "Pull request"}
            </a>
          </>
        )}
      </p>
      {earlier.map((link) => (
        <a key={link} className="block w-fit text-[12px] text-accent underline" href={link} title={link} target="_blank" rel="noreferrer">
          Earlier pull request
        </a>
      ))}
    </>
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
    mutationFn: (choice: EvalChoice) => decideEvalTask(evalId, task.id, choice),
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
        onSend={(choice) => {
          setConfirming(null);
          press.mutate(choice);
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
      {press.isError ? <p role="alert" className="text-[11.5px] text-err"><CreditRefusalText text={pressFailure(press.error, "eval")} /></p> : null}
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
  onSend: (choice: EvalChoice) => void;
}) {
  const publishes = action !== "drop";
  const target = useQuery({
    queryKey: refinementKeys.target(userId, evalId, task.id),
    queryFn: ({ signal }) => fetchEvalTarget(evalId, signal),
    enabled: publishes,
    refetchOnMount: "always",
    staleTime: Infinity,
    gcTime: 0,
    // A refusal is final, and a failure has its own Retry button.
    retry: false,
  });
  const [shown, setShown] = useState<EvalTarget>();
  const back = <button type="button" className="button-secondary" onClick={onBack}>Back</button>;

  if (!publishes) {
    const links = task.decision && pullRequestsOf(task.decision);
    return (
      <div className="space-y-1 text-[12px]">
        <p className="text-muted">
          Sets it aside. Nothing is pushed.{links && (links.current || links.earlier.length > 0) ? " The pull request stays open." : null}
        </p>
        <div className="flex flex-wrap gap-2">
          {back}
          <button type="button" className={DANGER} onClick={() => onSend({ action })}>Drop task</button>
        </div>
      </div>
    );
  }

  // A later success cannot switch the displayed target. A failure withdraws it until Retry succeeds.
  const found = target.isSuccess && target.isFetchedAfterMount ? shown ?? target.data : undefined;
  if (found !== shown) setShown(found);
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
  const isSetup = action === "setup";
  let summary = `Pushes this task to a branch on ${where}. No pull request.`;
  let costWhat = "Pushing the branch";
  let sendLabel = "Push branch";
  if (action === "accept") {
    summary = `Opens a pull request on ${where} with this task, its gate report and its scores.`;
    costWhat = "Opening the pull request";
    sendLabel = "Open pull request";
  } else if (isSetup) {
    summary = `Opens an unscored setup pull request on ${where} for this team setup draft. It is not a passing eval.`;
    costWhat = "Opening the setup pull request";
    sendLabel = "Open setup pull request";
  }
  return (
    <div className="space-y-1 text-[12px]">
      <p className="break-words text-muted">
        {summary}
        {` Repository ID ${found.repository_id}.`}
        {team ? " The opening message is part of the task." : null} It takes a few minutes.
      </p>
      {isSetup ? (
        <p className="text-warn">Unscored setup scaffold only — review the setup changes and check files for private details first.</p>
      ) : (
        <>
          {unfinished ? <p className="text-err">The team run didn&apos;t finish and has no score.</p> : null}
          <p className="text-warn">Check the files for private details first.</p>
        </>
      )}
      <MachineCost what={costWhat} model={false} />
      <div className="flex flex-wrap gap-2">
        {back}
        <button type="button" className="button-secondary" onClick={() => onSend({ action, target: found })}>
          {sendLabel}
        </button>
      </div>
    </div>
  );
}
