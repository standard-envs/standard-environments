"use client";

import Link from "next/link";
import { Fragment, useEffect, useRef, useState } from "react";

import { MachineCost } from "@/components/machine-cost";
import { counted } from "@/components/workflow-refinement";
import { RoundChip, WorkflowRound } from "@/components/workflow-round";
import {
  planMaster,
  type RefinementAction,
  type RefinementGroup,
  type RefinementLane,
  type RefinementRound,
  type RefinementWorkflow,
} from "@/data/refinement-client";
import type { WorkflowRun } from "@/data/workflow-runs-client";
import { formatRelative, formatViewerTimestamp } from "@/lib/utils";

import { workflowRoundHref } from "../workflow-addresses";
import { DrawnFrom } from "./rounds/[roundId]/plan-group";
import { pressFailure, RetryBuild, usePress, useReplanPress } from "./workflow-run-actions";

/** A group's lists of lanes, in the order and words the card says them. */
const STATES = [["done", "Plan done"], ["waiting", "Planning"], ["review", "Waiting for you"], ["failed", "Failed twice"]] as const;

/** The app's name for a lane's run folder, or the folder itself when none is known. */
type Named = (lane: string, run: string, runName?: string) => string;

/** What the card is drawn from: the group of one workflow with its lanes and rounds. */
interface Card {
  workflowId: string;
  userId: string;
  workflow: RefinementWorkflow;
  group: RefinementGroup;
}

/** The group now gathering and the master plans so far, with the owner's two buttons. */
export function MasterPlan({ workflowId, userId, workflow, group, lanes, rounds, runs, linked }: Card & {
  lanes: readonly RefinementLane[];
  rounds: readonly RefinementRound[];
  runs: readonly WorkflowRun[];
  linked: boolean;
}) {
  /** The name of a lane's run from the workflow read or loaded runs, else its folder. */
  const named: Named = (lane, folder, runName) =>
    runName ?? runs.find((run) => run.lane === lane && run.folder === folder)?.name ?? folder;
  const masters = rounds
    .filter((round) => round.kind === "master")
    .sort((one, other) => (other.createdAt ?? "").localeCompare(one.createdAt ?? ""));
  const [latest, ...earlier] = masters;
  const { last } = group;
  return (
    <section aria-label="Master plan" className="surface-card space-y-3 px-4 py-3">
      <h2 className="font-mono text-[11.5px] font-medium">Master plan</h2>
      <Gathering workflowId={workflowId} group={group} lanes={lanes} />
      <Standing workflow={workflow} group={group} lanes={lanes} rounds={rounds} named={named} />
      {workflow.masterNow ? <PlanNow workflowId={workflowId} userId={userId} group={group} action={workflow.masterNow} /> : null}
      {last && last.round === null && last.note ? (
        <p className="text-[11px] text-muted">Group {last.number} had no master: {last.note}</p>
      ) : null}
      {latest ? (
        <div className="space-y-1 border-t border-border-soft pt-3">
          <Master workflowId={workflowId} userId={userId} round={latest} named={named} linked={linked} />
          {latest.status === "plan_failed" ? (
            <p className="text-[11px] text-muted">
              A master is not tried again on its own.{workflow.replan ? " Use Plan the master again." : ""}
            </p>
          ) : null}
        </div>
      ) : null}
      {earlier.length > 0 ? (
        <details className="text-[11px]">
          <summary className="cursor-pointer text-muted">{counted(earlier.length, "earlier master")}</summary>
          <div className="mt-1 space-y-3">
            {earlier.map((round) => (
              <Master key={round.id} workflowId={workflowId} userId={userId} round={round} named={named} linked={linked} />
            ))}
          </div>
        </details>
      ) : null}
      {workflow.replan?.roundIds === null ? (
        <PlanAgain
          key={group.number}
          workflowId={workflowId}
          userId={userId}
          group={group}
          action={workflow.replan}
          rounds={rounds}
          named={named}
        />
      ) : null}
    </section>
  );
}

/** Each lane of the gathering group under its state, or why there is none to list. */
function Gathering({ workflowId, group, lanes }: { workflowId: string; group: RefinementGroup; lanes: readonly RefinementLane[] }) {
  const grouped = group.missing.length > 0 || lanes.some((lane) => lane.on && lane.grouping !== "off");
  const started = group.asked || group.picked.length > 0;
  // Review note: with nothing in and no master start requested or plans picked, no lane is listed,
  // those not in yet included, as STA-1402's approved design has it.
  if (STATES.every(([key]) => group[key].length === 0) && !(started && group.missing.length > 0)) {
    return (
      <p className="text-[11.5px] text-muted">
        {grouped
          ? `Group ${group.number}, gathering. Nothing is in yet. It takes each lane's next run.`
          : "No lane is grouped. Each lane that is on plans and builds on its own."}
      </p>
    );
  }
  return (
    <div className="space-y-1 text-[11.5px]">
      <p className="text-muted">Group {group.number}, gathering</p>
      <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-0.5">
        {STATES.map(([key, words]) =>
          group[key].length > 0 ? (
            <Fragment key={key}>
              <dt className="text-faint">{words}</dt>
              <dd className="min-w-0 break-words">
                {group[key].map((member, at) => (
                  <Fragment key={member.lane}>
                    {at > 0 ? ", " : ""}
                    {member.lane}
                    {key === "review" ? (
                      <>
                        {" "}
                        <Link className="underline" href={workflowRoundHref(workflowId, member.round)}>Open its plan</Link>
                      </>
                    ) : null}
                  </Fragment>
                ))}
              </dd>
            </Fragment>
          ) : null,
        )}
        {group.missing.length > 0 ? (
          <>
            <dt className="text-faint">Not in yet</dt>
            <dd className="min-w-0 break-words">{group.missing.join(", ")}</dd>
          </>
        ) : null}
      </dl>
    </div>
  );
}

/** A resolved label candidate for one saved ticked round before disambiguation. */
interface PickedCandidate {
  readonly base: string;
  readonly run: string | null;
  readonly at: string | null;
}

// Review finding (SSR/hydration TZ mismatch) shown invalid: page.tsx prefetches nothing and AppLayout mounts an empty
// ViewerQueryClient, so MasterPlan renders only after client queries (folder, lanes, workflow records) settle in the browser.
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

// Review note: each sentence on this card is from STA-1402's approved design and says what the group
// does or what a press will do. UI rule 2 is about notes on figures.
/** What stands between the group and its master, as the records say it. */
function Standing({ workflow, group, lanes, rounds, named }: {
  workflow: RefinementWorkflow;
  group: RefinementGroup;
  lanes: readonly RefinementLane[];
  rounds: readonly RefinementRound[];
  named: Named;
}) {
  // A plan stays in the group after its lane is set apart or turned off.
  const apart = group.done
    .filter((member) => lanes.some((lane) => lane.name === member.lane && (lane.grouping === "off" || !lane.on)))
    .map((member) => member.lane);
  // Review note: with `allIn` and no master asked for, a lane is done, so the service keeps the
  // button on (`group_actions`); a lane that failed twice holds no master back (`master_due`).
  const allIn = group.done.length > 0 && group.waiting.length + group.review.length + group.missing.length === 0;
  const starting = group.asked && group.note === null;
  const pickedSubject = group.picked.length === 1 ? "the selected plan" : counted(group.picked.length, "selected plan");
  const pickedLabels = starting && group.picked.length > 0 ? pickedNames(group.picked, rounds, named) : null;
  return (
    <div className="space-y-0.5 text-[11px] text-muted">
      {apart.length > 0 ? <p>Holds finished plans from {apart.join(", ")}, from when they were grouped.</p> : null}
      {group.done.length > 0 ? <p>Lanes whose plan is in wait for the master before their next run.</p> : null}
      {!group.waitsForButton ? <p>A master starts on its own when every lane is in.</p> : null}
      {allIn && !group.asked && workflow.masterDue && group.note === null ? <p>Every lane is in. The master starts shortly.</p> : null}
      {allIn && !group.asked && group.waitsForButton && workflow.masterNow ? <p>Every lane is in. Press Plan the master now.</p> : null}
      {starting ? (
        <p role="status">
          {group.picked.length > 0
            ? pickedLabels
              ? `Starting a master plan from ${pickedSubject}: ${pickedLabels.join(", ")}…`
              : `Starting a master plan from ${pickedSubject}…`
            : "Starting a master plan…"}
        </p>
      ) : null}
      {group.note ? <p className="text-warn">{group.note}</p> : null}
    </div>
  );
}

/** The owner's "Plan the master now", with what it costs and who it leaves for the next one. */
function PlanNow({ workflowId, userId, group, action }: Omit<Card, "workflow"> & { action: RefinementAction }) {
  const press = usePress<void>(userId, workflowId, () => planMaster(workflowId, group.number));
  const left = [...group.waiting, ...group.review].map((member) => member.lane).concat(group.missing);
  // With a note, a master that was asked for has failed to start, and the same press asks again.
  const label = group.asked && group.note !== null ? "Try again" : action.label;
  return (
    <div className="space-y-1">
      <button
        type="button"
        className="button-secondary"
        disabled={press.isPending || !action.enabled}
        onClick={() => press.mutate()}
      >
        {press.isPending ? "Sending…" : label}
      </button>
      {action.whyNot ? <p className="text-[11px] text-faint">{action.whyNot}</p> : null}
      {press.isError ? <p role="alert" className="text-[11.5px] text-err">{pressFailure(press.error, "workflow")}</p> : null}
      <MachineCost what="Starting a master" />
      {action.enabled && left.length > 0 ? (
        <p className="text-[11px] text-muted">Left for the next master: {left.join(", ")}.</p>
      ) : null}
    </div>
  );
}

/** One master plan: what it drew from, how far it got, its page and, where its record offers one, a retry. */
function Master({ workflowId, userId, round, named, linked }: Pick<Card, "workflowId" | "userId"> & { round: RefinementRound; named: Named; linked: boolean }) {
  const plan = round.stages.find((stage) => stage.label === "plan");
  return (
    <div className="space-y-1">
      <p className="flex flex-wrap items-center gap-2 text-[11.5px]">
        {round.group === null ? "Master plan" : `Master of group ${round.group}`}
        <RoundChip status={round.status} />
      </p>
      <DrawnFrom
        workflowId={workflowId}
        sources={round.sources.map((source) => ({
          ...source,
          run: source.lane && source.run ? named(source.lane, source.run, source.runName) : null,
        }))}
      />
      <WorkflowRound round={round} linked={linked}>
        {plan && plan.status !== "waiting" ? (
          <div>
            <Link className="button-secondary" href={workflowRoundHref(workflowId, round.id)}>Open the master plan</Link>
          </div>
        ) : null}
        <RetryBuild userId={userId} workflowId={workflowId} round={round} />
      </WorkflowRound>
    </div>
  );
}

/** A finished plan a master can be made from, with the words of its box. */
interface Offered {
  readonly id: string;
  readonly words: string;
}

/** Each lane's newest finished plan by lane, then every master's, newest first. */
function offeredPlans(rounds: readonly RefinementRound[], named: Named): Offered[] {
  const finished = rounds
    .flatMap((round) => {
      const plan = round.stages.find((stage) => stage.label === "plan");
      return plan?.status === "done" && (round.kind === "lane" || round.kind === "master") ? [{ round, plan }] : [];
    })
    .sort((one, other) => (other.round.createdAt ?? "").localeCompare(one.round.createdAt ?? ""));
  const lanes = new Map<string, (typeof finished)[number]>();
  for (const each of finished) {
    if (each.round.lane !== null && !lanes.has(each.round.lane)) lanes.set(each.round.lane, each);
  }
  const newest = [...lanes].sort(([one], [other]) => one.localeCompare(other)).map(([, each]) => each);
  return [...newest, ...finished.filter((each) => each.round.kind === "master")].map(({ round, plan }) => {
    const name = round.lane === null
      ? `Master of group ${round.group ?? "?"}`
      : `${round.lane} ${named(round.lane, round.run ?? round.id, round.runName)}`;
    const done = plan.endedAt ? `plan done ${formatRelative(plan.endedAt)}` : "plan done";
    const published = round.stages.some((stage) => stage.label === "pull_request" && stage.status === "done");
    const pull = published ? " · It already has a pull request" : "";
    return { id: round.id, words: `${name} · ${done}${pull}` };
  });
}

/** The owner's "Plan the master again": the finished plans to tick, and the press that sends them. */
function PlanAgain({ workflowId, userId, group, action, rounds, named }: Omit<Card, "workflow"> & {
  action: RefinementAction;
  rounds: readonly RefinementRound[];
  named: Named;
}) {
  const [open, setOpen] = useState(false);
  const [ticked, setTicked] = useState<ReadonlySet<string>>(new Set());
  const first = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (open) first.current?.focus();
  }, [open]);
  const press = useReplanPress(userId, workflowId);
  const offered = offeredPlans(rounds, named);
  const chosen = offered.filter((plan) => ticked.has(plan.id)).map((plan) => plan.id);
  // A plan that left the list takes its tick with it, so it comes back unticked.
  if (chosen.length < ticked.size) setTicked(new Set(chosen));
  /** Open or close the list. An earlier press's refusal was about the list as it stood, so it goes. */
  const show = (next: boolean) => {
    if (press.isError) press.reset();
    setOpen(next);
  };
  /** Tick or untick one plan. */
  const tick = (id: string, on: boolean) => {
    setTicked((before) => {
      const after = new Set(before);
      if (on) after.add(id);
      else after.delete(id);
      return after;
    });
  };
  return (
    <div className="space-y-1">
      <button
        type="button"
        className="button-secondary"
        aria-expanded={open}
        disabled={!open && !action.enabled}
        onClick={() => show(!open)}
      >
        Plan the master again…
      </button>
      {action.whyNot ? <p className="text-[11px] text-faint">{action.whyNot}</p> : null}
      {open ? (
        <fieldset className="space-y-1.5">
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
                  onChange={(event) => tick(plan.id, event.target.checked)}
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
              disabled={press.isPending || !action.enabled || chosen.length === 0}
              onClick={() =>
                press.submit(group.number, chosen, () => {
                  setOpen(false);
                  setTicked(new Set());
                })
              }
            >
              {press.isPending ? "Sending…" : action.label}
            </button>
            <button type="button" className="button-secondary" onClick={() => show(false)}>
              Cancel
            </button>
          </div>
          <MachineCost what="Starting a master" />
        </fieldset>
      ) : null}
      {press.isError ? <p role="alert" className="text-[11.5px] text-err">{pressFailure(press.error, "workflow")}</p> : null}
    </div>
  );
}
