"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { Chip } from "@/components/ui/chip";
import { counted, Failure, UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  cancelEval,
  type EvalDetail,
  type EvalReasons,
  type EvalRound,
  type EvalStage,
  type EvalTask,
  fetchEval,
  fetchEvalReasons,
  type RefinementEval,
  refinementKeys,
} from "@/data/refinement-client";
import { useIdentity } from "@/lib/identity";
import { useFollowPlugins } from "@/data/plugin-cards-hooks";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { cn, formatRelative } from "@/lib/utils";

import { builderWords, EvalChip, evalHref, isGoing, plain } from "../../evals-list";
import { EVAL_TASK_WORDS } from "../../eval-words";
import { MakeVariationLink, useEvalVariation, VariationSource } from "../../eval-variation";
import { tasksSectionHref } from "../../tasks-sections";
import { pressFailure } from "../../workflows/[workflowId]/workflow-run-actions";
import { DANGER, TaskDecision } from "./eval-decision";
import { TaskFiles } from "./eval-files";
import { WorkflowMap } from "./eval-map";
import { EvalResume } from "./eval-resume";
import { EvalRetry } from "./eval-retry";
import { RoundLine } from "./eval-round";

const STAGE_WORDS: Readonly<Record<string, string>> = {
  evidence: "Evidence", map: "Map", plan: "Plan", create: "Create", gates: "Gates", repair: "Repair", result: "Result",
};

/** The colors of the stage states that stand out; any other is muted. */
const STATE_COLORS: Readonly<Record<string, string>> = { running: "text-accent", done: "text-ok", failed: "text-err" };

/** Task status words and chip tones shared across eval detail pages. */
export const TASK_WORDS = EVAL_TASK_WORDS;

/** The DOM anchor id for one task section, matching earlier-attempt links. */
function taskAnchor(taskId: string): string {
  return `task-${encodeURIComponent(taskId)}`;
}

/** A task of the eval with the rounds to show under it. */
interface TaskBlock {
  readonly name: string;
  /** Null for a task a stage or a round names before it has a record. */
  readonly task: EvalTask | null;
  readonly rounds: EvalRound[];
  /** The round being run, while it has no verdict. */
  running: number | null;
  /** The rounds the task may have, where a stage says. */
  of: number | null;
}

/** Each task with its gate rounds, and the round a stage says is being run. */
function taskBlocks({ eval: record, tasks, rounds }: EvalDetail): TaskBlock[] {
  const blocks: TaskBlock[] = tasks.map((task) => ({ name: task.name, task, rounds: [], running: null, of: null }));
  // Review note: a name is all there is to go by. The service fills a round's `task_id` from the
  // task's name and leaves it null only while no record has that name, so two tasks of one name
  // would be mixed up there already, and this page couldn't tell them apart.
  /** The block of the task *name*, made when no record names it. */
  const named = (name: string): TaskBlock => {
    const found = blocks.find((block) => block.name === name);
    if (found) return found;
    const block: TaskBlock = { name, task: null, rounds: [], running: null, of: null };
    blocks.push(block);
    return block;
  };
  for (const round of rounds) {
    const own = blocks.find((block) => block.task !== null && block.task.id === round.taskId);
    (own ?? named(round.task ?? "A task")).rounds.push(round);
  }
  for (const stage of record.stages) {
    if (stage.task === null) continue;
    const running = stage.state === "running" && stage.round !== null && isGoing(record);
    if (!running && !blocks.some((block) => block.name === stage.task)) continue;
    const block = named(stage.task);
    block.of = stage.of ?? block.of;
    if (running && !block.rounds.some((round) => round.number === stage.round)) block.running = stage.round;
  }
  return blocks;
}

/** The page of one eval: its stages, its tasks and their gate rounds, why it stopped, and Cancel. */
export function EvalPageView({ evalId }: { evalId: string }) {
  const { identity } = useIdentity();
  return <EvalView key={`${identity.userId} ${evalId}`} userId={identity.userId} evalId={evalId} />;
}

/** The eval as it was last read, or why there is nothing to show. */
function EvalView({ userId, evalId }: { userId: string; evalId: string }) {
  const key = refinementKeys.eval(userId, evalId);
  const read = useQuery({ queryKey: key, queryFn: ({ signal }) => fetchEval(evalId, signal) });
  // The subject names no eval, so a change to any of the reader's evals reads this one again.
  useLiveSubjects([liveSubject.refinementEvals(userId)], key);
  const retry = () => void read.refetch();
  const status = read.error instanceof DatasetRequestError ? read.error.status : undefined;
  const data = status === 404 ? undefined : read.data;

  let body;
  if (status === 404) body = <Failure text="Eval not found." />;
  else if (!data) {
    body = read.isError ? (
      <Failure text={status === 503 ? UNAVAILABLE : "Could not load this eval."} onRetry={retry} />
    ) : (
      <p role="status" className="font-mono text-[11px] text-faint">Loading eval…</p>
    );
  } else {
    body = <Detail userId={userId} data={data} />;
  }

  return (
    <div className="h-full overflow-y-auto">
      <div className="mx-auto w-full max-w-5xl">
        <header className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-3">
          <Link className="button-secondary" href={tasksSectionHref("evals")}>
            Evals
          </Link>
          <h1 className="min-w-0 break-words text-[15px] font-medium">{data?.eval.label ?? "Eval"}</h1>
          {data ? <EvalChip record={data.eval} /> : null}
          {data ? <CancelEval userId={userId} record={data.eval} /> : null}
        </header>
        <div className="space-y-3 p-4">
          {data && read.isError ? <Failure text="Could not refresh this eval." onRetry={retry} /> : null}
          {body}
        </div>
      </div>
    </div>
  );
}

/** Cancel, asked for a second time in place, and why a press got no yes. */
function CancelEval({ userId, record }: { userId: string; record: RefinementEval }) {
  const [confirming, setConfirming] = useState(false);
  const client = useQueryClient();
  const cancel = useMutation({
    mutationFn: () => cancelEval(record.id),
    /** Stays "Sending…" until the eval is read again, however the press was answered. */
    onSettled: () => client.invalidateQueries({ queryKey: refinementKeys.eval(userId, record.id) }),
  });
  const offer = record.cancelAsked ? null : record.cancel;
  if (!offer && !cancel.isPending && !cancel.isError) return null;

  let buttons = null;
  if (cancel.isPending) {
    buttons = <button type="button" className={DANGER} disabled>Sending…</button>;
  } else if (offer && confirming) {
    buttons = (
      <span className="flex flex-wrap items-center gap-2">
        <span className="text-[11px] text-muted">This stops the job.</span>
        <button type="button" className="button-secondary" onClick={() => setConfirming(false)}>
          Keep running
        </button>
        <button
          type="button"
          className={DANGER}
          disabled={!offer.enabled}
          onClick={() => {
            setConfirming(false);
            cancel.mutate();
          }}
        >
          Cancel eval
        </button>
      </span>
    );
  } else if (offer) {
    buttons = (
      <button
        type="button"
        className="button-secondary"
        disabled={!offer.enabled}
        onClick={() => {
          // An earlier refusal is not about this press.
          cancel.reset();
          setConfirming(true);
        }}
      >
        Cancel eval
      </button>
    );
  }

  return (
    <>
      <span className="ml-auto">{buttons}</span>
      {offer?.whyNot ? <p className="basis-full text-[11px] text-faint">{offer.whyNot}</p> : null}
      {cancel.isError ? <p role="alert" className="basis-full text-[11.5px] text-err"><CreditRefusalText text={pressFailure(cancel.error, "eval")} /></p> : null}
    </>
  );
}

/** What the record says of the eval, under the head of its page. */
function Detail({ userId, data }: { userId: string; data: EvalDetail }) {
  const record = data.eval;
  const unfinishedTeam = record.type === "mac" && (record.status === "failed" || record.status === "cancelled");
  useFollowPlugins(unfinishedTeam);
  const why = useQuery({
    // Under the eval's key, so a new round's reasons are read with it.
    queryKey: [...refinementKeys.eval(userId, record.id), "reasons"],
    queryFn: ({ signal }) => fetchEvalReasons(record.id, signal),
    // Review note: a draft's lines come out of its rounds (the service builds both from one list),
    // so an eval with no round has no lines to read.
    enabled: data.rounds.length > 0,
  });
  const blocks = taskBlocks(data);
  const taskAnchors = blocks.flatMap((block) => block.task ? [taskAnchor(block.task.id)] : []).join(" ");
  const seed = useEvalVariation(userId, record.round ? record.id : undefined);
  const variation = record.round && seed.isSuccess && seed.data.round === record.round && seed.data.workflow
    ? { workflow: seed.data.workflow, round: record.round }
    : undefined;
  const scrolledRef = useRef<string | null>(null);
  // The browser tries the URL's hash before this eval's task sections render; retry as tasks appear.
  useEffect(() => {
    const raw = window.location.hash.slice(1);
    if (!raw) return;
    let targetId = raw;
    try {
      targetId = decodeURIComponent(raw);
    } catch {
      return;
    }
    const key = `${record.id}#${targetId}`;
    if (!targetId.startsWith("task-") || scrolledRef.current === key) return;
    const node = document.getElementById(targetId);
    if (!node) return;
    scrolledRef.current = key;
    node.scrollIntoView?.({ block: "start" });
  }, [record.id, taskAnchors]);
  const about = [
    ...builderWords(record),
    record.effort,
    record.createdAt === null ? "" : `started ${formatRelative(record.createdAt)}`,
  ].filter(Boolean);
  return (
    <>
      <p className="text-[12px] text-muted">{about.join(" · ")}</p>
      {record.round ? <p className="break-all font-mono text-[11.5px] text-muted">{`Round ${record.round}`}</p> : null}
      {variation && !data.tasks.length ? <MakeVariationLink {...variation} source={record.id} /> : null}
      {record.fromMap !== null || record.retryOf !== null || record.variationOf ? (
        <p className="flex flex-wrap gap-3 text-[12px]">
          {record.variationOf ? <VariationSource source={record.variationOf} /> : null}
          {record.fromMap !== null ? <Link className="text-accent" href={evalHref(record.fromMap)}>From an earlier map</Link> : null}
          {record.retryOf !== null ? <Link className="text-accent" href={evalHref(record.retryOf)}>Retry of an earlier eval</Link> : null}
        </p>
      ) : null}
      {record.cancelAsked && isGoing(record) ? <p className="text-[12.5px] text-muted">Stopping the job and its containers.</p> : null}
      {record.failure !== null ? <p className="break-words text-[12.5px] text-err"><CreditRefusalText text={record.failure} /></p> : null}
      {unfinishedTeam ? (
        <EvalResume userId={userId} record={record} />
      ) : null}
      {/* Review note: this sentence and the mapped eval's are states from the approved state table (the ticket asks the
          page to say why a team eval was held), not notes about figures (UI rule 2). */}
      {record.status === "held" && record.type === "mac" ? (
        <p className="text-[12.5px] text-muted">A team eval never passes by itself: it waits for your decision.</p>
      ) : null}
      {record.status === "done" && record.mapOnly ? <p className="text-[12.5px] text-muted">Workflow mapped. No tasks.</p> : null}
      {record.stages.length > 0 ? <Stages stages={record.stages} /> : null}
      {(record.mapOnly && !isGoing(record)) || record.status === "failed" ? (
        <WorkflowMap userId={userId} evalId={record.id} canBuildFromMap={record.mapOnly && record.status === "done"} />
      ) : null}
      {unfinishedTeam && !record.mapOnly ? (
        <EvalRetry userId={userId} evalId={record.id} />
      ) : null}
      {why.isError ? <Failure text="Could not read the reasons." onRetry={() => void why.refetch()} /> : null}
      {blocks.map((block) => (
        <Task
          key={block.task?.id ?? block.name}
          userId={userId}
          evalId={record.id}
          block={block}
          variation={variation}
          retryOf={record.retryOf}
          team={record.type === "mac"}
          why={why.data}
        />
      ))}
      {record.attempts.length > 0 ? <NotKept attempts={record.attempts} /> : null}
      {isGoing(record) && blocks.length === 0 && !record.mapOnly ? <p className="text-[12.5px] text-muted">No task written yet.</p> : null}
    </>
  );
}

/** The stages the record lists, in its order. */
function Stages({ stages }: { stages: readonly EvalStage[] }) {
  return (
    <ul aria-label="Stages" className="surface-card flex flex-wrap gap-x-4 gap-y-1 px-4 py-3 text-[12px]">
      {stages.map((stage, at) => (
        // A stage has no id of its own, and the list only ever changes in place.
        <li key={`${at} ${stage.code}`}>
          <span>{STAGE_WORDS[stage.code] ?? plain(stage.code)}</span>{" "}
          <span className={cn("font-mono text-[11px]", STATE_COLORS[stage.state] ?? "text-faint")}>
            {stage.state === "pending" ? "waiting" : plain(stage.state)}
          </span>
        </li>
      ))}
    </ul>
  );
}

/** One task, how it stands, its gate rounds, its files and what is decided on it. */
function Task({ userId, evalId, block, variation, retryOf, team, why }: {
  variation?: { workflow: string; round: string };
  userId: string;
  evalId: string;
  block: TaskBlock;
  retryOf: string | null;
  team: boolean;
  why?: EvalReasons;
}) {
  const { task } = block;
  const missing = task?.status === "setup_draft" ? task.missing : null;
  const [words, tone] = task ? (EVAL_TASK_WORDS[task.status] ?? [plain(task.status), "neutral" as const]) : [null, undefined];
  const of = block.of === null ? "" : ` of ${block.of}`;
  /** Whether *each*, a task's reasons, is of this block's task: by its id, or its name where neither has one. */
  const own = (each: { task: string | null; task_id: string | null }) =>
    task && each.task_id !== null ? each.task_id === task.id : each.task === block.name;
  // The latest setup round's lines are the draft's.
  const draft = task?.status === "setup_draft" ? why?.drafts.filter(own).at(-1) : undefined;
  const lastTeam = block.rounds.at(-1)?.trials.find((trial) => trial.agent === "team");
  // Review note: `no_score` is a finished run and `grader_errors` may be a finished or a timed-out one, so
  // neither is said not to have finished; the round's line names them.
  const unfinished =
    lastTeam !== undefined && lastTeam.scores.length === 0 && (lastTeam.status === "exception" || lastTeam.status === "timed_out");
  // The reasons are listed as the rounds are, so rounds of one number, or of none, pair in order.
  const said = why?.rounds.filter(own) ?? [];
  /** A round's own reasons: of those with its number, the one as far along as it is among the rounds. */
  const reasonOf = (round: EvalRound, at: number) =>
    said.filter((each) => each.number === round.number)[block.rounds.slice(0, at).filter((one) => one.number === round.number).length];
  return (
    // eslint-disable-next-line tiles/tile-card -- The rounds for one task form a row list with a linked heading.
    <section
      id={task ? taskAnchor(task.id) : undefined}
      aria-label={block.name}
      className="scroll-mt-24 surface-card space-y-1 px-4 py-3"
    >
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="min-w-0 break-all font-mono text-[12px] font-medium">{block.name}</h2>
        {words !== null ? (
          <Chip tone={tone}>{missing === null ? words : `${words}: ${counted(missing, "thing")} missing`}</Chip>
        ) : null}
        {task && variation ? <MakeVariationLink {...variation} source={task.id} /> : null}
        {task?.previous && retryOf ? (
          <Link className="text-[12px] text-accent underline" href={`${evalHref(retryOf)}#${taskAnchor(task.previous)}`}>
            Earlier attempt
          </Link>
        ) : null}
      </div>
      {task?.reason ? <p className="break-words text-[12px] text-muted">{task.reason}</p> : null}
      <ul className="space-y-0.5 text-[12px]">
        {block.rounds.map((round, at) => (
          // A round with no number has nothing else to be told apart by.
          <RoundLine
            key={`${at} ${round.number}`}
            round={round}
            label={round.number === null ? "A round" : `Round ${round.number}${of}`}
            team={team}
            why={reasonOf(round, at)}
          />
        ))}
        {block.running !== null ? (
          <li>
            <span>{`Round ${block.running}${of}`}</span> <span className="font-mono text-[11px] text-accent">running</span>
          </li>
        ) : null}
      </ul>
      {draft ? (
        <>
          <Lines title="Missing setup" lines={draft.missing} />
          <Lines title="Suggested fixes" lines={draft.next} />
        </>
      ) : null}
      {task ? <TaskFiles userId={userId} evalId={evalId} taskId={task.id} /> : null}
      {task && (task.buttons.length > 0 || task.decision !== null) ? (
        <TaskDecision userId={userId} evalId={evalId} task={task} team={team} unfinished={unfinished} />
      ) : null}
    </section>
  );
}

/** A draft's lines under their heading, counted; nothing where there are none. */
function Lines({ title, lines }: { title: string; lines: readonly string[] }) {
  if (lines.length === 0) return null;
  return (
    <div className="text-[12px]">
      <h3 className="font-medium">{`${title} (${lines.length})`}</h3>
      <ul aria-label={title} className="space-y-0.5">
        {lines.map((line, at) => (
          // Two lines may read the same.
          <li key={`${at} ${line}`} className="whitespace-pre-wrap break-words">{line}</li>
        ))}
      </ul>
    </div>
  );
}

/** The tasks the eval tried and did not keep, each with why. */
function NotKept({ attempts }: { attempts: RefinementEval["attempts"] }) {
  return (
    <div className="surface-card space-y-1 px-4 py-3">
      <h2 className="text-[12px] font-medium">Not kept</h2>
      <ul aria-label="Tasks not kept" className="space-y-0.5 text-[12px]">
        {attempts.map((attempt, at) => (
          // An attempt has no id, and may have no name.
          <li key={`${at} ${attempt.task}`}>
            <span className="font-mono">{attempt.task ?? "A task"}</span>{" "}
            <span className="font-mono text-[11px] text-muted">{plain(attempt.status)}</span>
            {attempt.reason !== null ? <>{" "}<span className="break-words text-muted">{attempt.reason}</span></> : null}
          </li>
        ))}
      </ul>
    </div>
  );
}
