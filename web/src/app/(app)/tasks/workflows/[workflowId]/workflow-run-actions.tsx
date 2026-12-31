"use client";

import { useIsMutating, useMutation, useQueryClient, type MutationKey } from "@tanstack/react-query";
import Link from "next/link";
import { type ReactNode, useRef } from "react";

import { settingsSectionHref } from "@/app/(app)/settings/settings-sections";
import { CreditRefusalText } from "@/components/credit-refusal-text";
import { MachineCost } from "@/components/machine-cost";
import { refusalOf, useSwitchedOn } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  markRun,
  refineRun,
  refinementKeys,
  replanMaster,
  retryBuild,
  retryPullRequest,
  type AgentPick,
  type RefinementRound,
  type RefinementRun,
} from "@/data/refinement-client";
import type { WorkflowRun } from "@/data/workflow-runs-client";
import { cn } from "@/lib/utils";

import { useRunAgent } from "./workflow-run-agent";

const NO_ANSWER = "No answer came back, so this may already be under way.";
/** The app's 503 for a press that never left it, word for word. */
const NOT_SENT = "Refinement is unavailable, so nothing was sent. Try again later.";

/** Whether an answer says the press was not done. Without one, it may have been. */
export function pressRefused(error: unknown): error is DatasetRequestError {
  // From 500 up, the web's own 502 included, or a dropped connection: it may have been done.
  return error instanceof DatasetRequestError && (error.message === NOT_SENT || error.status < 500);
}

/** The line for a press that got no yes: a refusal, what it was pressed on not found, or no answer. */
export function pressFailure(error: unknown, on: "run" | "round" | "eval" | "workflow"): string {
  if (!pressRefused(error)) return NO_ANSWER;
  if (error.message === NOT_SENT) return NOT_SENT;
  if (error.status === 404) return `This ${on} was not found.`;
  const refused = refusalOf(error);
  // The service's sentences start in lower case.
  return refused.charAt(0).toUpperCase() + refused.slice(1);
}

/** One button's press: what it was pressed on is read again however it is answered, and nothing is pressed again. */
export function usePress<Sent>(
  userId: string,
  workflowId: string,
  send: (sent: Sent) => Promise<void>,
  { roundId, mutationKey }: { roundId?: string; mutationKey?: MutationKey } = {},
) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: send,
    mutationKey,
    /** Stays "Sending…" until the workflow is read again, and the round where one was pressed on. */
    onSettled: () => Promise.all([
      client.invalidateQueries({ queryKey: refinementKeys.workflow(userId, workflowId) }),
      // An answer that was lost tells only the workflow's pages, so a round's page reads it here.
      ...(roundId ? [client.invalidateQueries({ queryKey: refinementKeys.round(userId, workflowId, roundId) })] : []),
    ]),
  });
}

/** The replan press shared by both picker layouts for one viewer and workflow. */
export function useReplanPress(userId: string, workflowId: string) {
  const client = useQueryClient();
  const mutationKey = ["replan-master", userId, workflowId] as const;
  const filters = { mutationKey, exact: true };
  const press = usePress(
    userId, workflowId, ({ n, rounds }: { n: number; rounds: readonly string[] }) => replanMaster(workflowId, n, rounds),
    { mutationKey },
  );
  const isPending = useIsMutating(filters) > 0;

  /** Send the selection once, including clicks before React renders the pending state. */
  function submit(n: number, rounds: readonly string[], onSuccess: () => void) {
    if (client.isMutating(filters) === 0) press.mutate({ n, rounds }, { onSuccess });
  }

  return { submit, isPending, isError: press.isError, error: press.error, reset: press.reset };
}

/** Why a press got no yes. */
function Refused({ error, on }: { error: unknown; on: "run" | "round" }) {
  return (
    <p role="alert" className="text-[11.5px] text-err">
      <CreditRefusalText text={pressFailure(error, on)} />
    </p>
  );
}

/** The owner's buttons on one finished run. */
export function RunActions({
  userId,
  run,
  record,
  disabled = false,
  layout = "stack",
  trailing,
}: {
  userId: string;
  run: WorkflowRun;
  record: RefinementRun | undefined;
  disabled?: boolean;
  /** `"grid"` places controls in column 2 and any override/feedback panel across `sm:col-span-2`. */
  layout?: "stack" | "grid";
  /** Optional aligned button (such as `Logs`) placed on the same `h-8` action bar. */
  trailing?: ReactNode;
}) {
  const submitting = useRef(false);
  const markPending = useRef(false);
  const pressed = { lane: run.lane, run: run.folder };
  const refine = usePress(userId, run.workflow_id, ({ seen, agent }: { seen: string | null; agent?: AgentPick }) =>
    agent ? refineRun(run.workflow_id, pressed, seen, agent) : refineRun(run.workflow_id, pressed, seen),
  );
  const mark = usePress(userId, run.workflow_id, (refined: boolean) => markRun(run.workflow_id, pressed, refined));
  // Review note: a run the service has no record of offers nothing, and can be refined all the same:
  // also where it holds nothing of the workflow, which a click makes known to it, and with no
  // repository linked, as the service offers Refine then and the run's row says why not.
  const starts = useSwitchedOn("workflow-refinement");
  const unknown = starts ? { label: "Refine this run", enabled: true, whyNot: null } : null;
  const offer = record ? record.refine : unknown;
  const refineDisabled = disabled || refine.isPending || !offer?.enabled;
  // The owner's catalog is not a Refine offer. Unknown runs and older actions keep the three-argument press.
  const { cliControl, modelPanel, agent } = useRunAgent(record?.refine?.acceptsAgent === true, refineDisabled);
  const marking = record?.mark;
  if (!offer && !marking) {
    if (!trailing) return null;
    return (
      <div className={cn("flex min-w-0 max-w-full flex-wrap items-center gap-2", layout === "grid" && "sm:justify-end")}>
        {trailing}
      </div>
    );
  }
  const reasons = [...new Set([offer?.whyNot, marking?.whyNot])].filter(Boolean);
  const markLabel = record?.refined ? "Mark as not refined" : "Mark as refined";

  /** Block a second click before the pending render and through the workflow refresh. */
  function submit() {
    if (disabled || submitting.current) return;
    submitting.current = true;
    if (!markPending.current && mark.isError) mark.reset();
    refine.mutate({ seen: record?.rounds.at(-1) ?? record?.round ?? null, agent }, {
      /** A later press can retry a refusal. */
      onSettled: () => { submitting.current = false; },
    });
  }

  const controls = (
    /* Review note: one press leaves the other button on: the service takes a mark while a
       Refine is being asked, and the run's row says how it then stands. */
    <div className={cn("flex min-w-0 max-w-full flex-wrap items-center gap-2", layout === "grid" && "sm:justify-end")}>
      {cliControl}
      {offer ? (
        <button
          type="button"
          className={cn(refineDisabled ? "button-secondary" : "button-primary", "h-8 whitespace-nowrap disabled:opacity-50")}
          disabled={refineDisabled}
          onClick={submit}
        >
          {refine.isPending ? "Sending…" : offer.label}
        </button>
      ) : null}
      {record && marking ? (
        <button
          type="button"
          className="button-secondary h-8 whitespace-nowrap disabled:opacity-50"
          disabled={disabled || mark.isPending || !marking.enabled}
          onClick={() => {
            if (disabled || markPending.current) return;
            markPending.current = true;
            if (!submitting.current && refine.isError) refine.reset();
            mark.mutate(!record.refined, {
              /** Release Mark after the workflow refresh, including on refusal. */
              onSettled: () => { markPending.current = false; },
            });
          }}
        >
          {mark.isPending ? "Sending…" : markLabel}
        </button>
      ) : null}
      {trailing}
    </div>
  );
  const hasPanel = Boolean(modelPanel || reasons.length > 0 || refine.isError || mark.isError);
  const panel = hasPanel ? (
    <div className={cn("min-w-0 max-w-full space-y-1.5", layout === "grid" && "sm:col-span-2")}>
      {modelPanel}
      {reasons.map((why) => <p key={why} className="text-[11px] text-faint">{why}</p>)}
      {refine.isError ? <Refused error={refine.error} on="run" /> : null}
      {mark.isError ? <Refused error={mark.error} on="run" /> : null}
    </div>
  ) : null;

  if (layout === "grid") {
    return (
      <>
        {controls}
        {panel}
      </>
    );
  }
  return (
    <div className="min-w-0 max-w-full space-y-2">
      {controls}
      {panel}
    </div>
  );
}

/** The owner's buttons on a round whose build or pull request can be tried again, sharing one cost line when both show. */
export function RetryBuild({ userId, workflowId, round, disabled = false }: {
  userId: string;
  workflowId: string;
  round: Pick<RefinementRound, "id" | "retryBuild" | "retryPullRequest">;
  disabled?: boolean;
}) {
  const buildRetry = usePress<void>(userId, workflowId, () => retryBuild(workflowId, round.id), { roundId: round.id });
  const prRetry = usePress<void>(userId, workflowId, () => retryPullRequest(workflowId, round.id), { roundId: round.id });
  // The service also offers these switched off while a build runs; the page draws each only when it can be pressed.
  const buildShown = buildRetry.isPending || round.retryBuild?.enabled === true;
  const prShown = prRetry.isPending || round.retryPullRequest?.enabled === true;
  if (!buildShown && !prShown && !buildRetry.isError && !prRetry.isError) return null;
  const notes = [
    buildShown ? round.retryBuild?.note : null,
    prShown ? round.retryPullRequest?.note : null,
  ].filter((note): note is string => Boolean(note));
  let costLine: ReactNode;
  if (buildShown && prShown) {
    costLine = (
      <p className="text-[11px] text-muted">
        Each retry runs on a new machine. Its time is charged to your balance; only building runs a model on your saved{" "}
        <Link className="text-accent underline" href={settingsSectionHref("credentials")}>key or sign-in</Link>.
      </p>
    );
  } else if (buildShown) {
    costLine = <MachineCost what="Building" />;
  } else {
    costLine = <MachineCost what="Opening the pull request" model={false} />;
  }
  return (
    <div className="space-y-1">
      {buildShown || prShown ? (
        <>
          <div className="flex flex-wrap items-center gap-2">
            {buildShown ? (
              <button
                type="button"
                className="button-secondary h-8 whitespace-nowrap disabled:opacity-50"
                disabled={disabled || buildRetry.isPending}
                onClick={() => { if (!disabled) buildRetry.mutate(); }}
              >
                {buildRetry.isPending ? "Sending…" : round.retryBuild?.label}
              </button>
            ) : null}
            {prShown ? (
              <button
                type="button"
                className="button-secondary h-8 whitespace-nowrap disabled:opacity-50"
                disabled={disabled || prRetry.isPending}
                onClick={() => { if (!disabled) prRetry.mutate(); }}
              >
                {prRetry.isPending ? "Sending…" : round.retryPullRequest?.label}
              </button>
            ) : null}
            {notes.map((note) => <span key={note} className="text-[11px] text-warn">{note}</span>)}
          </div>
          {costLine}
        </>
      ) : null}
      {buildRetry.isError ? <Refused error={buildRetry.error} on="round" /> : null}
      {prRetry.isError ? <Refused error={prRetry.error} on="round" /> : null}
    </div>
  );
}
