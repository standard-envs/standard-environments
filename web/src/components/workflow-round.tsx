import { Chip, type ChipProps } from "@/components/ui/chip";
import type { RefinementRound, RefinementStage } from "@/data/refinement-client";
import { formatRelative } from "@/lib/utils";

/** Each round status in its words and color: working blue, done green, failed red. */
const ROUND_CHIPS: Readonly<Record<string, readonly [string, ChipProps["tone"]]>> = {
  starting: ["Round starting", "accent"],
  plan_queued: ["Plan queued", "accent"],
  planning: ["Planning", "accent"],
  plan_ready: ["Plan ready for review", "ok"],
  plan_in_master: ["Plan done · in the master plan", "ok"],
  build_queued: ["Build queued", "accent"],
  building: ["Building", "accent"],
  pr_opening: ["Opening the PR", "accent"],
  pr_opened: ["PR opened", "ok"],
  built: ["Built", "ok"],
  plan_failed: ["Plan failed", "err"],
  build_failed: ["Build failed", "err"],
  pr_failed: ["PR failed", "err"],
};

/** A round's status as a chip; one this page doesn't know shows as its word. */
export function RoundChip({ status }: { status: string }) {
  const [label, tone] = ROUND_CHIPS[status] ?? [status, "neutral"];
  return <Chip tone={tone}>{label}</Chip>;
}

const STAGE_NAMES: Readonly<Record<string, string>> = { plan: "Plan", build: "Build", pull_request: "Pull request" };
const STAGE_COLORS: Readonly<Record<string, string>> = { done: "text-ok", running: "text-accent", failed: "text-err" };

/** One step in words: its state, and since when it runs or when it ended. */
function stageWords({ label, status, startedAt, endedAt }: RefinementStage): string {
  const words = `${STAGE_NAMES[label] ?? label} ${status}`;
  if (status === "running") return startedAt ? `${words}, started ${formatRelative(startedAt)}` : words;
  return endedAt ? `${words} ${formatRelative(endedAt)}` : words;
}

/** One round: its agent and age, its three steps and why it failed. The master plan's card uses it too. */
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
