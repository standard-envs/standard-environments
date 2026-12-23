import { Chip } from "@/components/ui/chip";
import { isOver, isWorking, type RefinementRound, type RefinementStage } from "@/data/refinement-client";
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
  pr_opening: "Opening the PR",
  pr_opened: "PR opened",
  built: "Built",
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
  const ended = status.endsWith("_failed") ? "err" : "ok";
  return <Chip tone={isWorking(status) ? "accent" : isOver(status) ? ended : "warn"}>{words}</Chip>;
}

const STAGE_NAMES: Readonly<Record<string, string>> = { plan: "Plan", build: "Build", pull_request: "Pull request" };
const STAGE_COLORS: Readonly<Record<string, string>> = { done: "text-ok", running: "text-accent", failed: "text-err" };

/** One step in words: its state, and since when it runs or when it ended. */
function stageWords({ label, status, startedAt, endedAt }: RefinementStage): string {
  const words = `${STAGE_NAMES[label] ?? label} ${status}`;
  if (status === "running") return startedAt ? `${words}, started ${formatRelative(startedAt)}` : words;
  return endedAt ? `${words} ${formatRelative(endedAt)}` : words;
}

/** One round: its agent and age, its three steps and why it failed. */
export function WorkflowRound({ round, withStatus = false }: { round: RefinementRound; withStatus?: boolean }) {
  const { cli, model, effort } = round.agent;
  return (
    <div className="space-y-0.5">
      <p className="flex flex-wrap items-center gap-2 text-[10.5px] text-faint">
        {withStatus ? <RoundChip status={round.status} /> : null}
        <span className="min-w-0 break-words font-mono">
          Round · {cli} · {model} · {effort}
          {round.createdAt ? ` · ${formatRelative(round.createdAt)}` : ""}
        </span>
        {round.retryOf ? <span className="font-mono">tried again after a failed round</span> : null}
      </p>
      <ol aria-label="Steps" className="flex flex-wrap gap-x-3 gap-y-0.5 text-[11px]">
        {round.stages.map((stage) => (
          <li key={stage.label} className={STAGE_COLORS[stage.status] ?? "text-muted"}>
            {stageWords(stage)}
          </li>
        ))}
      </ol>
      {round.failure ? <p className="text-[11.5px] text-err">{round.failure}</p> : null}
    </div>
  );
}
