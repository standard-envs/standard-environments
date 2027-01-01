"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { type ReactNode, useRef } from "react";

import { RefinementAvailability } from "@/components/refinement-availability";
import { safeHttpsUrl } from "@/components/source-browser";
import { Chip } from "@/components/ui/chip";
import { counted, Failure, UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  type EvalLibraryPublication,
  type EvalLibraryTask,
  type EvalLibraryTaskDetail,
  type EvalRound,
  fetchEvalLibraryTask,
  fetchEvalReasons,
  refinementKeys,
  saveEvalBuildArtifact,
} from "@/data/refinement-client";
import { useIdentity } from "@/lib/identity";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { formatRelative } from "@/lib/utils";

import { artifactWriteFailure } from "../../eval-artifact-write";
import { builderWords, EvalChip, evalHref, isGoing, plain } from "../../evals-list";
import { TASK_WORDS } from "../../evals/[evalId]/eval-page";
import { RoundLine } from "../../evals/[evalId]/eval-round";
import { tasksSectionHref } from "../../tasks-sections";
import { canonicalUuid, isUuid, workflowHref, workflowLaneHref, workflowRoundHref } from "../../workflows/workflow-addresses";
import { EvalLibraryFilesSection } from "./eval-library-compare";

const ACTION_WORDS: Readonly<Record<string, string>> = {
  accept: "Accepted (PR)",
  take: "Taken (branch)",
  setup: "Setup PR",
  drop: "Dropped",
};

/** Where one Eval library task's UUID detail page lives. */
export function evalLibraryTaskHref(taskId: string): string {
  return `/tasks/eval-library/${encodeURIComponent(canonicalUuid(taskId))}`;
}

/** Label one safe pull-request URL with its PR number when present. */
function pullRequestLabel(url: string, action: string | null): string {
  const match = /\/pull\/(\d+)(?:\/|$|\?|#)/.exec(url);
  if (match) return action === "setup" ? `Setup PR #${match[1]}` : `PR #${match[1]}`;
  return action === "setup" ? "Setup PR" : "Pull request";
}

/** Render a task's status chip, including missing-setup counts on drafts. */
function TaskStatusChip({ task }: { readonly task: EvalLibraryTask }) {
  const [words, tone] = TASK_WORDS[task.status] ?? [plain(task.status), "neutral" as const];
  const missing = task.status === "setup_draft" ? (task.setup?.missing ?? null) : null;
  return <Chip tone={tone}>{missing === null ? words : `${words}: ${counted(missing, "thing")} missing`}</Chip>;
}

/** Owner-scoped Eval library UUID task detail page, gated on refinement availability. */
export function EvalLibraryTaskPageView({ taskId }: { readonly taskId: string }) {
  const { identity } = useIdentity();
  const canonicalId = canonicalUuid(taskId);
  return (
    <div className="h-full min-h-0 w-full overflow-y-auto">
      <div className="mx-auto w-full max-w-5xl">
        <RefinementAvailability userId={identity.userId}>
          <EvalLibraryTaskView key={`${identity.userId} ${canonicalId}`} userId={identity.userId} taskId={canonicalId} />
        </RefinementAvailability>
      </div>
    </div>
  );
}

/** Read and follow one owner library task once refinement is configured. */
function EvalLibraryTaskView({ userId, taskId }: { readonly userId: string; readonly taskId: string }) {
  const key = refinementKeys.evalLibraryTask(userId, taskId);
  const read = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => fetchEvalLibraryTask(taskId, signal),
    retry: (count, error) =>
      !(error instanceof DatasetRequestError && [401, 403, 404].includes(error.status)) && count < 1,
  });
  useLiveSubjects([liveSubject.refinementEvals(userId)], key);
  /** Re-read this library task from the API after a transient error. */
  const retry = () => void read.refetch();
  const status = read.error instanceof DatasetRequestError ? read.error.status : undefined;
  const terminal = status === 404 || status === 401 || status === 403;
  const data = terminal ? undefined : read.data;
  useMarkContent(queryView(read, { keepsData: () => !terminal }) === "content");

  let body: ReactNode;
  if (status === 404) {
    body = <Failure text="Task not found." />;
  } else if (status === 401 || status === 403) {
    body = <Failure text="You don’t have access to this task." />;
  } else if (!data) {
    body = read.isError ? (
      <Failure text={status === 503 ? UNAVAILABLE : "Could not load this task."} onRetry={retry} />
    ) : (
      <p role="status" className="text-xs text-faint">Loading task…</p>
    );
  } else {
    body = <TaskDetail userId={userId} data={data} />;
  }

  return (
    <>
      <header className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-3">
        <Link className="button-secondary" href={tasksSectionHref("evals")}>
          Evals
        </Link>
        <h1 className="min-w-0 break-all text-[15px] font-medium">
          {data?.task.name ?? "Eval library task"}
        </h1>
        {data ? <TaskStatusChip task={data.task} /> : null}
        {data ? <Link className="button-secondary ml-auto" href={evalHref(data.eval.id)}>Open eval</Link> : null}
        {data ? <SaveEvalBuildAction userId={userId} taskId={taskId} /> : null}
      </header>
      <div className="space-y-3 p-4">
        {data && read.isError ? <Failure text="Could not refresh this task." onRetry={retry} /> : null}
        {body}
      </div>
    </>
  );
}

/** Save this owned task and link to its artifact in the library. */
function SaveEvalBuildAction({ userId, taskId }: { readonly userId: string; readonly taskId: string }) {
  const queryClient = useQueryClient();
  const submitting = useRef(false);
  const save = useMutation({
    mutationFn: /** Submit the selected task with the request UUID for this attempt. */ (requestId: string) =>
      saveEvalBuildArtifact(taskId, { request_id: requestId }),
    onSuccess: /** Mark the owner's library queries stale before opening the saved copy. */ () => {
      void queryClient.invalidateQueries({ queryKey: refinementKeys.evalArtifactsAll(userId) });
    },
    onSettled: /** Release the submission guard when the request finishes. */ () => { submitting.current = false; },
  });
  const failure = save.error ? artifactWriteFailure(save.error) : undefined;
  const retry = failure?.recovery === "retry";
  const target = save.data && new URLSearchParams({
    section: "eval-library",
    view: "artifacts",
    artifactSection: "eval-builds",
    artifact: save.data.id,
  });

  /** Reuse the request UUID when the previous write might already have committed. */
  function submit() {
    if (submitting.current) return;
    submitting.current = true;
    save.mutate((retry ? save.variables : undefined) ?? crypto.randomUUID());
  }

  return (
    <>
      <button type="button" className="button-primary" disabled={save.isPending} onClick={submit}>
        {save.isPending ? "Saving…" : retry ? "Retry save" : "Save to library"}
      </button>
      {failure ? <Failure text={failure.message} /> : null}
      {target ? (
        <p role="status" className="flex flex-wrap items-center gap-2 text-xs text-ok">
          Build saved. <Link className="text-accent underline" href={`/tasks?${target}`}>Open saved artifact</Link>
        </p>
      ) : null}
    </>
  );
}

/** One labeled provenance or detail row that stacks cleanly on 390px viewports. */
function DetailRow({ label, children }: { readonly label: string; readonly children: ReactNode }) {
  return (
    <div className="grid grid-cols-1 gap-0.5 sm:grid-cols-[9rem_minmax(0,1fr)] sm:gap-3">
      <dt className="text-muted">{label}</dt>
      <dd className="min-w-0 break-words">{children}</dd>
    </div>
  );
}

/** Render a task's metadata, provenance, publications, gate rounds, and original files. */
function TaskDetail({ userId, data }: { readonly userId: string; readonly data: EvalLibraryTaskDetail }) {
  const { task, eval: record, files } = data;
  const ownRounds = data.rounds.filter(
    (round) => round.taskId === task.id || (round.taskId === null && round.task === task.name),
  );
  const why = useQuery({
    queryKey: [...refinementKeys.evalLibraryTask(userId, task.id), "reasons"],
    queryFn: ({ signal }) => fetchEvalReasons(record.id, signal),
    // Draft setup lines come out of the eval's rounds list, matching eval-page.tsx.
    enabled: data.rounds.length > 0,
  });
  let running: number | null = null;
  let totalRounds: number | null = null;
  for (const stage of record.stages) {
    if (stage.task !== task.name) continue;
    totalRounds = stage.of ?? totalRounds;
    if (
      stage.state === "running" &&
      stage.round !== null &&
      isGoing(record) &&
      !ownRounds.some((round) => round.number === stage.round)
    ) {
      running = stage.round;
    }
  }
  /** Match a reason record to this task by UUID first, else by task name. */
  const ownReason = (each: { task: string | null; task_id: string | null }) =>
    each.task_id !== null ? each.task_id === task.id : each.task === task.name;
  const draft = task.status === "setup_draft" ? why.data?.drafts.filter(ownReason).at(-1) : undefined;
  const roundReasons = why.data?.rounds.filter(ownReason) ?? [];
  /** Match each gate round to its corresponding reasons entry in order. */
  const reasonForRound = (round: EvalRound, at: number) =>
    roundReasons.filter((each) => each.number === round.number)[
      ownRounds.slice(0, at).filter((one) => one.number === round.number).length
    ];

  const summaryBits = [
    task.org,
    ...builderWords({ ...record, type: task.type ?? record.type }),
    record.effort,
    task.createdAt === null ? "" : `created ${formatRelative(task.createdAt)}`,
    task.updatedAt === null || task.updatedAt === task.createdAt ? "" : `updated ${formatRelative(task.updatedAt)}`,
  ].filter(Boolean);
  const ofLabel = totalRounds === null ? "" : ` of ${totalRounds}`;
  const team = (task.type ?? record.type) === "mac";

  return (
    <>
      <div className="flex flex-wrap items-center gap-2 text-[12px] text-muted">
        <span className="min-w-0 break-words font-medium text-text">{record.label}</span>
        <EvalChip record={record} />
        {summaryBits.length > 0 ? <span className="break-words">{summaryBits.join(" · ")}</span> : null}
      </div>
      {task.reason !== null ? <p className="break-words text-[12.5px] text-muted">{task.reason.summary}</p> : null}

      <ProvenanceSection task={task} evalLabel={record.label} />
      <PublicationsSection publications={task.publications} />

      <section aria-label="Gate rounds" className="surface-card space-y-2 px-4 py-3 text-[12px]">
        <h2 className="font-medium">Gate rounds</h2>
        {why.isError ? <Failure text="Could not read the reasons." onRetry={() => void why.refetch()} /> : null}
        {ownRounds.length > 0 || running !== null ? (
          <ul className="space-y-0.5">
            {ownRounds.map((round, at) => (
              <RoundLine
                key={`${at} ${round.number}`}
                round={round}
                label={round.number === null ? "A round" : `Round ${round.number}${ofLabel}`}
                team={team}
                why={reasonForRound(round, at)}
              />
            ))}
            {running !== null ? (
              <li>
                <span>{`Round ${running}${ofLabel}`}</span>{" "}
                <span className="text-xs text-accent">running</span>
              </li>
            ) : null}
          </ul>
        ) : (
          <p className="text-muted">No gate rounds recorded.</p>
        )}
        {draft ? (
          <>
            <SetupLines title="Missing setup" lines={draft.missing} />
            <SetupLines title="Suggested fixes" lines={draft.next} />
          </>
        ) : null}
      </section>

      <EvalLibraryFilesSection
        userId={userId}
        evalId={record.id}
        taskId={task.id}
        task={task}
        originalFiles={files}
      />
    </>
  );
}

/** Provenance metadata and lineage links for one library task. */
function ProvenanceSection({ task, evalLabel }: { readonly task: EvalLibraryTask; readonly evalLabel: string }) {
  const { project } = task;
  const projectBits = [
    project.label,
    project.repository && project.repository !== project.label ? project.repository : null,
    project.skill ? `skill: ${project.skill}` : null,
    project.folder ? `folder: ${project.folder}` : null,
  ].filter(Boolean);
  return (
    <section aria-label="Provenance" className="surface-card space-y-2 px-4 py-3 text-[12px]">
      <h2 className="font-medium">Provenance</h2>
      <dl className="space-y-1.5">
        <DetailRow label="Project">{projectBits.join(" · ")}</DetailRow>
        {project.workflow !== null || project.lane !== null ? (
          <DetailRow label="Workflow">
            <span className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
              {project.workflow !== null ? (
                <Link className="text-accent underline" href={workflowHref(project.workflow)}>
                  {project.workflowName ?? project.workflow}
                </Link>
              ) : null}
              {project.lane !== null ? (
                project.workflow !== null ? (
                  <Link className="font-mono text-[11.5px] text-accent underline" href={workflowLaneHref(project.workflow, project.lane)}>
                    {project.lane}
                  </Link>
                ) : (
                  <span className="font-mono text-[11.5px]">{project.lane}</span>
                )
              ) : null}
            </span>
          </DetailRow>
        ) : null}
        {task.round !== null ? (
          <DetailRow label="Round">
            {project.workflow !== null ? (
              <Link className="font-mono text-[11.5px] text-accent underline" href={workflowRoundHref(project.workflow, task.round)}>
                {task.round}
              </Link>
            ) : (
              <span className="break-all font-mono text-[11.5px]">{task.round}</span>
            )}
          </DetailRow>
        ) : null}
        {task.refinements.length > 0 ? (
          <DetailRow label="Refinements">
            <span className="flex flex-wrap gap-x-3 gap-y-0.5 font-mono text-[11.5px]">
              {task.refinements.map((roundId) =>
                project.workflow !== null ? (
                  <Link key={roundId} className="break-all text-accent underline" href={workflowRoundHref(project.workflow, roundId)}>
                    {roundId}
                  </Link>
                ) : (
                  <span key={roundId} className="break-all">{roundId}</span>
                ),
              )}
            </span>
          </DetailRow>
        ) : null}
        <DetailRow label="Eval">
          <Link className="text-accent underline" href={evalHref(task.evalId)}>
            {evalLabel}
          </Link>
          <span className="ml-2 break-all font-mono text-[11px] text-faint">{task.evalId}</span>
        </DetailRow>
        {task.retryOf !== null ? (
          <DetailRow label="Retry of">
            <Link className="break-all font-mono text-[11.5px] text-accent underline" href={evalHref(task.retryOf)}>
              {task.retryOf}
            </Link>
          </DetailRow>
        ) : null}
        {task.fromMap !== null ? (
          <DetailRow label="From map">
            <Link className="break-all font-mono text-[11.5px] text-accent underline" href={evalHref(task.fromMap)}>
              {task.fromMap}
            </Link>
          </DetailRow>
        ) : null}
        {task.variationOf !== null ? (
          <DetailRow label="Variation of">
            <Link
              className="break-all font-mono text-[11.5px] text-accent underline"
              href={isUuid(task.variationOf) ? evalLibraryTaskHref(task.variationOf) : evalHref(task.variationOf)}
            >
              {task.variationOf}
            </Link>
          </DetailRow>
        ) : null}
        {task.previous !== null ? (
          <DetailRow label="Previous attempt">
            {isUuid(task.previous) ? (
              <Link className="break-all font-mono text-[11.5px] text-accent underline" href={evalLibraryTaskHref(task.previous)}>
                {task.previous}
              </Link>
            ) : (
              <span className="break-all font-mono text-[11.5px]">{task.previous}</span>
            )}
          </DetailRow>
        ) : null}
        {task.hasMap && task.mapEval !== null ? (
          <DetailRow label="Workflow map">
            <Link className="text-accent underline" href={evalHref(task.mapEval)}>
              View workflow map
            </Link>
          </DetailRow>
        ) : null}
      </dl>
    </section>
  );
}

/** Publication and pull-request receipt history with safe HTTPS links. */
function PublicationsSection({ publications }: { readonly publications: readonly EvalLibraryPublication[] }) {
  return (
    <section aria-label="Publication & PR history" className="surface-card space-y-2 px-4 py-3 text-[12px]">
      <h2 className="font-medium">Publication &amp; PR history</h2>
      {publications.length === 0 ? (
        <p className="text-muted">Not published yet.</p>
      ) : (
        <ul aria-label="Publications" className="divide-y divide-border-soft">
          {publications.map((pub, at) => {
            const prUrl = safeHttpsUrl(pub.pullRequest);
            const actionLabel = pub.action ? (ACTION_WORDS[pub.action] ?? plain(pub.action)) : "Published";
            const details = [
              pub.repository,
              pub.branch ? `branch ${pub.branch}` : null,
              pub.commit ? `commit ${pub.commit.slice(0, 8)}` : null,
              pub.path,
              pub.at ? formatRelative(pub.at) : null,
            ].filter(Boolean);
            return (
              <li key={`${at} ${pub.pullRequest ?? ""} ${pub.commit ?? ""} ${pub.branch ?? ""}`} className="space-y-1 py-2 first:pt-0 last:pb-0">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-medium">{actionLabel}</span>
                  <Chip tone={pub.unconfirmed ? "warn" : "ok"}>{pub.unconfirmed ? "Unconfirmed" : "Confirmed"}</Chip>
                  {prUrl ? (
                    <a
                      className="text-accent underline"
                      href={prUrl}
                      title={prUrl}
                      target="_blank"
                      rel="noreferrer"
                    >
                      {pullRequestLabel(prUrl, pub.action)}
                    </a>
                  ) : null}
                </div>
                {details.length > 0 ? (
                  <p className="break-all font-mono text-[11px] text-muted">{details.join(" · ")}</p>
                ) : null}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

/** A setup draft's lines under their heading, counted; nothing where there are none. */
function SetupLines({ title, lines }: { readonly title: string; readonly lines: readonly string[] }) {
  if (lines.length === 0) return null;
  return (
    <div className="space-y-0.5 text-[12px]">
      <h3 className="font-medium">{`${title} (${lines.length})`}</h3>
      <ul aria-label={title} className="space-y-0.5">
        {lines.map((line, at) => (
          <li key={`${at} ${line}`} className="whitespace-pre-wrap break-words">{line}</li>
        ))}
      </ul>
    </div>
  );
}
