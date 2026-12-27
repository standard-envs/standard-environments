import type { ReactNode } from "react";

import { Chip } from "@/components/ui/chip";
import { isOver, isWorking, type Reason, type RefinementRound, type RefinementStage } from "@/data/refinement-client";
import { formatRelative } from "@/lib/utils";

/** Each round status in the words its chip says. */
const ROUND_WORDS: Readonly<Record<string, string>> = {
  starting: "Round starting",
  plan_queued: "Plan queued",
  planning: "Planning",
  plan_ready: "Plan ready for review",
  plan_in_master: "Plan done · in the master plan",
  build_queued: "Build queued",
  building: "Building",
  pr_opening: "PR status unconfirmed",
  pr_opened: "PR opened",
  built: "Built",
  not_published: "Not published",
  plan_failed: "Plan failed",
  build_failed: "Build failed",
  pr_failed: "PR failed",
};

/**
 * A round's status as a chip: blue at work, green or failed red once over, else amber as it waits on a person.
 * A status this page doesn't know shows as its plain word.
 */
export function RoundChip({ status }: { status: string }) {
  const words = ROUND_WORDS[status];
  if (words === undefined) return <Chip>{status}</Chip>;
  // Not published is over and still the owner's to act on, so it is not green.
  // Review finding shown invalid: the repository's rules (CLAUDE.md) don't forbid a chained conditional.
  const ended = status.endsWith("_failed") ? "err" : status === "not_published" ? "warn" : "ok";
  return <Chip tone={isWorking(status) ? "accent" : isOver(status) ? ended : "warn"}>{words}</Chip>;
}

const STAGE_NAMES: Readonly<Record<string, string>> = { plan: "Plan", build: "Build", pull_request: "Pull request" };
const STAGE_COLORS: Readonly<Record<string, string>> = { done: "text-ok", running: "text-accent", failed: "text-err" };

/** One step in words: its state (unconfirmed for running pull requests), and its time if recorded. */
function stageWords({ label, status, startedAt, endedAt }: RefinementStage): string {
  const words = label === "pull_request" && status === "running"
    ? "Pull request status unconfirmed"
    : `${STAGE_NAMES[label] ?? label} ${status}`;
  if (status === "running") return startedAt ? `${words}, started ${formatRelative(startedAt)}` : words;
  return endedAt ? `${words} ${formatRelative(endedAt)}` : words;
}

/** A reason's sentence. The service has one code for a repository it can't use, and none linked is one. */
export function reasonText(reason: Reason, linked: boolean): string {
  return reason.code === "repository" && !linked ? "No repository is linked." : reason.summary;
}

/** A round's three steps in words. */
export function RoundSteps({ stages }: { stages: readonly RefinementStage[] }) {
  return (
    <ol aria-label="Steps" className="flex flex-wrap gap-x-3 gap-y-0.5 text-[11px]">
      {stages.map((stage) => (
        <li key={stage.label} className={STAGE_COLORS[stage.status] ?? "text-muted"}>
          {stageWords(stage)}
        </li>
      ))}
    </ol>
  );
}

/** One round: its agent and age, its three steps, why it failed and *children*, its button. */
export function WorkflowRound({ round, linked, withStatus = false, children }: {
  round: RefinementRound;
  /** Whether the workflow has a linked repository. */
  linked: boolean;
  withStatus?: boolean;
  children?: ReactNode;
}) {
  const { cli, model, effort } = round.agent;
  return (
    <div className="space-y-0.5">
      <p className="flex flex-wrap items-center gap-2 text-[10.5px] text-faint">
        {withStatus ? <RoundChip status={round.status} /> : null}
        <span className="min-w-0 break-words font-mono">
          {["Round", cli, model, effort, round.createdAt && formatRelative(round.createdAt)].filter(Boolean).join(" · ")}
        </span>
        {round.retryOf ? <span className="font-mono">tried again after a failed round</span> : null}
      </p>
      <RoundSteps stages={round.stages} />
      {round.failure ? <p className="text-[11.5px] text-err">{reasonText(round.failure, linked)}</p> : null}
      {children}
    </div>
  );
}
