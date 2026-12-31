"use client";

import Link from "next/link";
import { Fragment, type ReactNode, useEffect, useRef, useState } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { MachineCost } from "@/components/machine-cost";
import { counted } from "@/components/workflow-refinement";
import {
  planMaster,
  type RefinementGroup,
  type RefinementLane,
  type RefinementRound,
  type RefinementWorkflow,
} from "@/data/refinement-client";
import { formatRelative, formatViewerTimestamp } from "@/lib/utils";

import { workflowRoundHref } from "../workflow-addresses";
import { DrawnFrom } from "./rounds/[roundId]/plan-group";
import { pressFailure, RetryBuild, usePress, useReplanPress } from "./workflow-run-actions";

/** The app's name for a lane's run folder, or the folder itself when none is known. */
export type Named = (lane: string, run: string, runName?: string) => string;

/** Active tracker-picker selection passed from the unified card into the action row. */
export interface ActionPicker {
  readonly chosen: readonly string[];
  readonly clear: (sent: readonly string[]) => void;
}

/** Whether a workflow currently has any grouped lane or waiting missing lane. */
function isGrouped(group: RefinementGroup, lanes: readonly RefinementLane[]): boolean {
  return group.missing.length > 0 || lanes.some((lane) => lane.on && lane.grouping !== "off");
}

/** Whether a group has any lane in progress, a finished plan, a start request, or saved picked plans. */
function isGroupStarted(group: RefinementGroup): boolean {
  return (
    group.asked ||
    group.picked.length > 0 ||
    group.done.length + group.waiting.length + group.review.length + group.failed.length > 0
  );
}

/** Compact one-line summary of the gathering group and its lanes by state. */
export function GroupHeader({ workflowId, group, lanes }: {
  workflowId: string;
  group: RefinementGroup;
  lanes: readonly RefinementLane[];
}) {
  const grouped = isGrouped(group, lanes);
  const requested = group.asked || group.picked.length > 0;
  const noMembers =
    group.done.length + group.waiting.length + group.review.length + group.failed.length === 0;
  // Review note: with nothing in and no master start requested or plans picked, no lane is listed,
  // those not in yet included, as STA-1402's approved design has it.
  if (noMembers && !(requested && group.missing.length > 0)) {
    return (
      <p className="text-[11.5px] text-muted">
        <span className="font-medium text-text">Group {group.number}</span>
        {grouped ? " · gathering from each lane's next run" : " · no lane is grouped"}
      </p>
    );
  }
  const apart = new Set(
    group.done
      .filter((member) => lanes.some((lane) => lane.name === member.lane && (lane.grouping === "off" || !lane.on)))
      .map((member) => member.lane),
  );
  const activeDone = group.done.filter((member) => !apart.has(member.lane));
  const heldDone = group.done.filter((member) => apart.has(member.lane));
  const parts: { key: string; node: ReactNode }[] = [];
  if (activeDone.length > 0) {
    parts.push({ key: "done", node: <>plan done: {activeDone.map((m) => m.lane).join(", ")}</> });
  }
  if (heldDone.length > 0) {
    parts.push({ key: "held", node: <>holds earlier plans from {heldDone.map((m) => m.lane).join(", ")}</> });
  }
  if (group.waiting.length > 0) {
    parts.push({ key: "waiting", node: <>planning: {group.waiting.map((m) => m.lane).join(", ")}</> });
  }
  if (group.review.length > 0) {
    parts.push({
      key: "review",
      node: (
        <>
          waiting for review:{" "}
          {group.review.map((member, at) => (
            <Fragment key={member.lane}>
              {at > 0 ? ", " : ""}
              {member.lane} (
              <Link className="text-accent underline" href={workflowRoundHref(workflowId, member.round)}>
                Open plan
              </Link>
              )
            </Fragment>
          ))}
        </>
      ),
    });
  }
  if (group.failed.length > 0) {
    parts.push({ key: "failed", node: <>failed twice: {group.failed.map((m) => m.lane).join(", ")}</> });
  }
  if (group.missing.length > 0) {
    parts.push({ key: "missing", node: <>not in yet: {group.missing.join(", ")}</> });
  }
  return (
    <p className="break-words text-[11.5px] text-muted">
      <span className="font-medium text-text">Group {group.number}</span>
      {parts.map((part) => (
        <Fragment key={part.key}> · {part.node}</Fragment>
      ))}
    </p>
  );
}

/** A resolved label candidate for one saved ticked round before disambiguation. */
interface PickedCandidate {
  readonly base: string;
  readonly run: string | null;
  readonly at: string | null;
}

// Review finding (SSR/hydration TZ mismatch) shown invalid: page.tsx prefetches nothing and AppLayout mounts an empty
// ViewerQueryClient, so this card renders only after client queries (folder, lanes, workflow records) settle in the browser.
/** Format a round's plan completion or creation time in the viewer's zone, or null if invalid. */
function roundTimestamp(round: RefinementRound): string | null {
  const iso = round.stages.find((stage) => stage.label === "plan")?.endedAt ?? round.createdAt;
  return iso && Number.isFinite(Date.parse(iso)) ? formatViewerTimestamp(iso) : null;
}

/** Resolve saved ticked round IDs in selected order, or null when any cannot be named safely. */
function pickedNames(picked: readonly string[], rounds: readonly RefinementRound[], named: Named): string[] | null {
  if (picked.length === 0) return [];
  const byId = new Map(rounds.map((round) => [round.id, round]));
  const items: PickedCandidate[] = [];
  for (const id of picked) {
    const round = byId.get(id);
    if (!round) return null;
    if (round.kind === "master") {
      if (round.group === null || !Number.isInteger(round.group) || round.group < 1) return null;
      items.push({ base: `Master of group ${round.group}`, run: null, at: roundTimestamp(round) });
    } else if (round.kind === "lane") {
      const lane = round.lane?.trim() ? round.lane : null;
      if (!lane) return null;
      const explicitRunName = round.runName?.trim() ? round.runName : undefined;
      const rawRun = round.run?.trim() ? named(lane, round.run, explicitRunName) : (explicitRunName ?? null);
      items.push({ base: lane, run: rawRun?.trim() ? rawRun : null, at: roundTimestamp(round) });
    } else {
      return null;
    }
  }
  const baseCounts = new Map<string, number>();
  for (const item of items) baseCounts.set(item.base, (baseCounts.get(item.base) ?? 0) + 1);
  const withRun = items.map((item) => ({
    item,
    label: (baseCounts.get(item.base) ?? 0) > 1 && item.run ? `${item.base} (${item.run})` : item.base,
  }));
  const runCounts = new Map<string, number>();
  for (const entry of withRun) runCounts.set(entry.label, (runCounts.get(entry.label) ?? 0) + 1);
  const labels: string[] = [];
  for (const { item, label } of withRun) {
    if ((runCounts.get(label) ?? 0) === 1) {
      labels.push(label);
    } else if (item.at) {
      const suffix = (baseCounts.get(item.base) ?? 0) > 1 && item.run ? `${item.run}, ${item.at}` : item.at;
      labels.push(`${item.base} (${suffix})`);
    } else {
      return null;
    }
  }
  return new Set(labels).size === labels.length ? labels : null;
}

/** Single concise status line for the gathering group's next master, plus any prior-group omission note. */
export function MasterStatus({ owned, workflow, group, lanes, rounds, named }: {
  owned: boolean;
  workflow: RefinementWorkflow;
  group: RefinementGroup;
  lanes: readonly RefinementLane[];
  rounds: readonly RefinementRound[];
  named: Named;
}) {
  const grouped = isGrouped(group, lanes);
  const started = isGroupStarted(group);
  const waitingCount = group.waiting.length + group.review.length + group.missing.length;
  const allIn = group.done.length > 0 && waitingCount === 0;
  const starting = group.asked && group.note === null;
  const canPlanNow = owned && Boolean(workflow.masterNow);
  const pickedSubject = group.picked.length === 1 ? "the selected plan" : counted(group.picked.length, "selected plan");
  const pickedLabels = starting && group.picked.length > 0 ? pickedNames(group.picked, rounds, named) : null;
  const { last } = group;

  let statusLine: ReactNode = null;
  if (group.note) {
    statusLine = <p className="text-[11px] text-warn">{group.note}</p>;
  } else if (starting) {
    let startingText = "Starting a master plan…";
    if (group.picked.length > 0) {
      startingText = pickedLabels
        ? `Starting a master plan from ${pickedSubject}: ${pickedLabels.join(", ")}…`
        : `Starting a master plan from ${pickedSubject}…`;
    }
    statusLine = <p role="status" className="text-[11px] text-muted">{startingText}</p>;
  } else if (allIn) {
    if (!grouped) {
      statusLine = (
        <p className="text-[11px] text-muted">
          Master of group {group.number} · no grouped lane is on{canPlanNow ? "; press Plan the master now." : "."}
        </p>
      );
    } else if (group.waitsForButton) {
      statusLine = (
        <p className="text-[11px] text-muted">
          Master of group {group.number} · every lane is in, {canPlanNow ? "press Plan the master now." : "waiting to start."}
        </p>
      );
    } else if (!group.waitsForButton && workflow.masterDue) {
      // Review finding (automatic-start fallback when !masterDue) shown invalid: master_due is computed
      // synchronously with group, and cleared only under only_a_click (with group.note), where no wake runs.
      statusLine = <p className="text-[11px] text-muted">Master of group {group.number} · every lane is in, starting shortly.</p>;
    }
  } else if (started) {
    if (!grouped) {
      statusLine = (
        <p className="text-[11px] text-muted">
          Master of group {group.number} · no grouped lane is on{canPlanNow ? "; press Plan the master now." : "."}
        </p>
      );
    } else if (waitingCount > 0) {
      let waitSuffix = ".";
      if (group.waitsForButton) {
        waitSuffix = canPlanNow ? ", then Plan the master now." : ", then waits to start.";
      }
      statusLine = (
        <p className="text-[11px] text-muted">
          Master of group {group.number} · waits on {counted(waitingCount, "lane")}
          {waitSuffix}
        </p>
      );
    } else {
      statusLine = <p className="text-[11px] text-muted">Master of group {group.number} · no lane plan is done yet.</p>;
    }
  }

  const lastLine =
    last && last.round === null && last.note ? (
      <p className="text-[11px] text-muted">Group {last.number} had no master: {last.note}</p>
    ) : null;

  if (!statusLine && !lastLine) return null;
  return (
    <div className="space-y-0.5">
      {statusLine}
      {lastLine}
    </div>
  );
}

/** Inline provenance, failure note and owner-only retry controls for a master round row. */
export function MasterRowExtras({ workflowId, userId, owned, round, named, hasReplan }: {
  workflowId: string;
  userId: string;
  owned: boolean;
  round: RefinementRound;
  named: Named;
  hasReplan: boolean;
}) {
  const hasSources = round.sources.length > 0;
  const planFailed = round.status === "plan_failed";
  const hasRetry = owned && Boolean(round.retryBuild || round.retryPullRequest);
  if (!hasSources && !planFailed && !hasRetry) return null;
  return (
    <div className="space-y-1">
      {hasSources ? (
        <DrawnFrom
          workflowId={workflowId}
          sources={round.sources.map((source) => ({
            ...source,
            run: source.lane && source.run ? named(source.lane, source.run, source.runName) : null,
          }))}
        />
      ) : null}
      {planFailed ? (
        <p className="text-[11px] text-muted">
          A master is not tried again on its own.{hasReplan ? " Use Plan the master again." : ""}
        </p>
      ) : null}
      {hasRetry ? <RetryBuild userId={userId} workflowId={workflowId} round={round} /> : null}
    </div>
  );
}

/** A finished plan a master can be made from, with the words of its box. */
interface Offered {
  readonly id: string;
  readonly words: string;
}

/** Format one finished plan choice for the fallback replan checkbox list. */
function formatOffered(
  round: RefinementRound,
  plan: RefinementRound["stages"][number],
  named: Named,
): Offered {
  const name = round.lane === null
    ? `Master of group ${round.group ?? "?"}`
    : `${round.lane} ${named(round.lane, round.run ?? round.id, round.runName)}`;
  const done = plan.endedAt ? `plan done ${formatRelative(plan.endedAt)}` : "plan done";
  const published = round.stages.some((stage) => stage.label === "pull_request" && stage.status === "done");
  const pull = published ? " · It already has a pull request" : "";
  return { id: round.id, words: `${name} · ${done}${pull}` };
}

/** Finished plans offered by the fallback chooser, constrained to *allowIds* when supplied. */
function offeredPlans(
  rounds: readonly RefinementRound[],
  named: Named,
  allowIds: ReadonlySet<string> | null,
): Offered[] {
  const finished = rounds
    .flatMap((round) => {
      const plan = round.stages.find((stage) => stage.label === "plan");
      const eligible = plan?.status === "done" && (round.kind === "lane" || round.kind === "master");
      return eligible && (!allowIds || allowIds.has(round.id)) ? [{ round, plan }] : [];
    })
    .sort((one, other) => (other.round.createdAt ?? "").localeCompare(one.round.createdAt ?? ""));
  if (allowIds) {
    return finished.map(({ round, plan }) => formatOffered(round, plan, named));
  }
  const lanes = new Map<string, (typeof finished)[number]>();
  for (const each of finished) {
    if (each.round.lane !== null && !lanes.has(each.round.lane)) lanes.set(each.round.lane, each);
  }
  const newest = [...lanes].sort(([one], [other]) => one.localeCompare(other)).map(([, each]) => each);
  return [...newest, ...finished.filter((each) => each.round.kind === "master")].map(({ round, plan }) =>
    formatOffered(round, plan, named),
  );
}

/** Side-by-side owner master buttons with one shared MachineCost line and legacy picker fallback. */
export function MasterActions({ workflowId, userId, workflow, group, rounds, named, picker }: {
  workflowId: string;
  userId: string;
  workflow: RefinementWorkflow;
  group: RefinementGroup;
  rounds: readonly RefinementRound[];
  named: Named;
  picker?: ActionPicker;
}) {
  const masterNow = workflow.masterNow;
  const replan = workflow.replan;
  const nowPress = usePress<void>(userId, workflowId, () => planMaster(workflowId, group.number));
  const replanPress = useReplanPress(userId, workflowId);
  const [open, setOpen] = useState(false);
  const [ticked, setTicked] = useState<ReadonlySet<string>>(new Set());
  const first = useRef<HTMLInputElement>(null);
  const legacy = Boolean(replan && !picker);
  useEffect(() => {
    if (legacy && open) first.current?.focus();
  }, [legacy, open]);

  const allowIds = replan?.roundIds ? new Set(replan.roundIds) : null;
  const offered = legacy ? offeredPlans(rounds, named, allowIds) : [];
  const legacyChosen = offered.filter((plan) => ticked.has(plan.id)).map((plan) => plan.id);
  const legacyBlocked = allowIds !== null && offered.length === 0;
  // A plan that left the list (or a legacy chooser that became unavailable) clears its tick.
  if (legacyChosen.length < ticked.size) setTicked(new Set(legacyChosen));
  if ((!legacy || legacyBlocked) && open) setOpen(false);

  if (!masterNow && !replan) return null;

  /** Open or close the legacy picker and clear any prior refusal on toggle. */
  const toggleLegacy = (next: boolean) => {
    if (replanPress.isError) replanPress.reset();
    setOpen(next);
  };

  /** Tick or untick one plan in the legacy picker. */
  const tickLegacy = (id: string, on: boolean) => {
    setTicked((before) => {
      const after = new Set(before);
      if (on) after.add(id);
      else after.delete(id);
      return after;
    });
  };

  const started = isGroupStarted(group);
  const nowLabel = group.asked && group.note !== null ? "Try again" : (masterNow?.label ?? "");
  const left = [...group.waiting, ...group.review].map((member) => member.lane).concat(group.missing);
  // On empty unstarted groups, keep disabled reasons on button tooltips to avoid empty-group boilerplate.
  const inlineReasons = started || (legacy && open)
    ? [...new Set([masterNow?.whyNot, replan?.whyNot].filter((why): why is string => Boolean(why)))]
    : [];

  return (
    <div className="space-y-1.5 border-t border-border-soft pt-2">
      <div className="flex flex-wrap items-center gap-2">
        {masterNow ? (
          <button
            type="button"
            className="button-secondary"
            disabled={nowPress.isPending || !masterNow.enabled}
            title={masterNow.whyNot ?? undefined}
            onClick={() => nowPress.mutate()}
          >
            {nowPress.isPending ? "Sending…" : nowLabel}
          </button>
        ) : null}
        {replan && picker ? (
          <button
            type="button"
            className="button-secondary"
            disabled={replanPress.isPending || !replan.enabled || picker.chosen.length === 0}
            title={replan.whyNot ?? undefined}
            onClick={() => {
              const sent = [...picker.chosen];
              replanPress.submit(group.number, sent, () => picker.clear(sent));
            }}
          >
            {replanPress.isPending ? "Sending…" : replan.label}
          </button>
        ) : null}
        {replan && legacy ? (
          <button
            type="button"
            className="button-secondary"
            aria-expanded={open}
            disabled={(!open && !replan.enabled) || legacyBlocked}
            title={replan.whyNot ?? undefined}
            onClick={() => toggleLegacy(!open)}
          >
            Plan the master again…
          </button>
        ) : null}
      </div>
      {inlineReasons.map((why) => <p key={why} className="text-[11px] text-faint">{why}</p>)}
      {masterNow?.enabled && left.length > 0 ? (
        <p className="text-[11px] text-muted">Left for the next master: {left.join(", ")}.</p>
      ) : null}
      {replan && legacy && open ? (
        <fieldset className="space-y-1.5 pt-1">
          <legend className="text-[11px] text-muted">
            Pick the plans the master reads. Your comments on each go with it, sent or not.
          </legend>
          {offered.map((plan, at) => (
            <div key={plan.id} className="flex flex-wrap items-center gap-2 text-[11.5px]">
              <label className="flex min-w-0 items-center gap-1.5 break-words">
                <input
                  ref={at === 0 ? first : undefined}
                  type="checkbox"
                  checked={ticked.has(plan.id)}
                  onChange={(event) => tickLegacy(plan.id, event.target.checked)}
                />
                {plan.words}
              </label>
              <Link className="underline" href={workflowRoundHref(workflowId, plan.id)} aria-label={`Open the plan: ${plan.words}`}>
                Open
              </Link>
            </div>
          ))}
          <div className="flex flex-wrap items-center gap-2">
            {/* Review note: a lost answer leaves this off until the workflow is read again (usePress), and the
                service refuses a repeat while ticked plans wait. A later press asks for another master. */}
            <button
              type="button"
              className="button-secondary"
              disabled={replanPress.isPending || !replan.enabled || legacyChosen.length === 0}
              onClick={() =>
                replanPress.submit(group.number, legacyChosen, () => {
                  setOpen(false);
                  setTicked(new Set());
                })
              }
            >
              {replanPress.isPending ? "Sending…" : replan.label}
            </button>
            <button type="button" className="button-secondary" onClick={() => toggleLegacy(false)}>
              Cancel
            </button>
          </div>
        </fieldset>
      ) : null}
      {nowPress.isError ? <p role="alert" className="text-[11.5px] text-err"><CreditRefusalText text={pressFailure(nowPress.error, "workflow")} /></p> : null}
      {replanPress.isError ? <p role="alert" className="text-[11.5px] text-err"><CreditRefusalText text={pressFailure(replanPress.error, "workflow")} /></p> : null}
      <MachineCost what="Starting a master" />
    </div>
  );
}
