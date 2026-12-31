import type { ReactNode } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { Chip, type ChipProps } from "@/components/ui/chip";
import { isOver, isWorking, type BatchLaunch, type Reason, type RefinementRound, type RefinementStage } from "@/data/refinement-client";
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

type RoundState = "working" | "failed" | "done" | "waiting";

/** Each state's mark, name and color, shared by a round's chip, a lane's mark and the legend. */
export const STATE_MARKS = {
  done: { glyph: "✓", label: "Done", tone: "ok", color: "text-ok" },
  working: { glyph: "●", label: "Working", tone: "accent", color: "text-accent" },
  failed: { glyph: "✕", label: "Failed", tone: "err", color: "text-err" },
  waiting: { glyph: "○", label: "Waiting", tone: "warn", color: "text-warn" },
} as const satisfies Readonly<Record<RoundState, { glyph: string; label: string; tone: ChipProps["tone"]; color: string }>>;

/** Where a round stands. Not published is over and still the owner's to act on, so it waits; so does a status added later. */
export function roundState(status: string): RoundState {
  if (isWorking(status)) return "working";
  if (!isOver(status) || status === "not_published") return "waiting";
  return status.endsWith("_failed") ? "failed" : "done";
}

/** A round's status as a chip in its state's color. A status this page doesn't know shows as its plain word. */
export function RoundChip({ status }: { status: string }) {
  const words = ROUND_WORDS[status];
  if (words === undefined) return <Chip>{status}</Chip>;
  return <Chip tone={STATE_MARKS[roundState(status)].tone}>{words}</Chip>;
}

/** The Batch job can be scheduled before the worker reports its process ID. */
export function BatchChip({ launch }: { launch: BatchLaunch }) {
  if (!launch.launchPhase) return null;
  const phase = launch.launchPhase === "SCHEDULED" ? "Scheduled" : "Running";
  return <Chip tone="accent">Batch · {phase}{launch.pid === undefined ? "" : ` · PID ${launch.pid}`}</Chip>;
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

/** A repository the service can't use. The five named causes, and the general one old rows still carry.
 * The service names them in trace-to-skill `page_records.SUMMARIES` (STA-1934, on its main at 5f672bf3). */
export const REPOSITORY_CAUSES = ["no_repository", "disconnected", "no_access", "no_commit", "folder_missing", "repository"] as const;

/** A reason's sentence. Rows from before the split name every repository cause `repository`. */
export function reasonText(reason: Reason, linked: boolean): string {
  return reason.code === "repository" && !linked ? "No repository is linked." : reason.summary;
}

/** Whether a waiting note is the service refusing the linked repository. */
export function repositoryRefusal(reason: Reason): boolean {
  return reason.code !== undefined && (REPOSITORY_CAUSES as readonly string[]).includes(reason.code);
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
    <div className="space-y-1.5 rounded-[var(--radius)] border border-border-soft/80 bg-elev/30 px-3 py-2">
      <p className="flex flex-wrap items-center gap-2 text-[11px] text-faint">
        {withStatus ? <RoundChip status={round.status} /> : null}
        <BatchChip launch={round} />
        <span className="min-w-0 break-words font-mono tabular-nums text-muted">
          {["Round", cli, model, effort, round.createdAt && formatRelative(round.createdAt)].filter(Boolean).join(" · ")}
        </span>
        {round.retryOf ? <span className="font-mono text-faint">tried again after a failed round</span> : null}
      </p>
      <RoundSteps stages={round.stages} />
      {round.failure ? (
        <p className="rounded-[var(--radius)] border border-err/40 bg-err-dim px-2.5 py-1 text-[11.5px] text-err">
          <CreditRefusalText text={reasonText(round.failure, linked)} />
        </p>
      ) : null}
      {children ? <div className="space-y-1.5 pt-0.5">{children}</div> : null}
    </div>
  );
}
