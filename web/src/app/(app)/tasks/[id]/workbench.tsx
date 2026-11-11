"use client";

import { TranscriptReadContext, type TranscriptReadState } from "@/data/prepared-display-hooks";
import { TranscriptReadStatus } from "@/components/transcript-read-status";

/**
 * The contributor workbench (SPEC §6.4 screen 1): it fetches, routes and decides what the viewer may do.
 * Layout slots (instruction, criteria, run pane) come from `workbenchLayout` modules; the other task sections from `task-sections.tsx`.
 */

import { AnalyzeControl } from "@/components/analyze-control";
import { TaskSuggestions } from "@/components/task-suggestions";
import { TaskTomlPanel } from "@/components/task-toml-panel";
import { JobLogs } from "@/components/job-logs";
import { TrialGradingRetryControl } from "@/components/trial-grading-retry-control";
import { RunFolder } from "@/components/run-folder";
import {
  TaskEnvironment,
  TaskFiles,
  TaskGateEvidence,
  TaskPageSection,
  TaskRunsSection,
} from "@/components/task-sections/task-sections";
import { OutputLinkBoundary, TrialOutputs } from "@/components/trial-outputs";
import { PaneResizer, usePaneShare } from "@/components/pane-resizer";

import { useRouter } from "next/navigation";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { StateChip } from "@/components/state-chip";
import { Skill2EnvTaskHistory } from "@/components/skill2env-task-history";
import { ForkToEditButton } from "@/components/fork-to-edit";
import { EmptyRun, useRunSetupController } from "@/components/run-setup";
import { studioLoadNoticeText } from "@/lib/harness-routing";
import {
  openTaskDraft,
  REVIEWED_VISIBILITIES,
  saveTaskConfigEdits,
  submitTaskForReview,
  type AuthoringConfigOperation,
} from "@/data/authoring-client";
import { laneLabel, useExecutionLanes } from "@/data/run-groups-hooks";
import { Button } from "@/components/ui/button";
import { HarborChecks } from "@/components/harbor-checks";
import { Chip } from "@/components/ui/chip";
import { EntityChip } from "@/components/ui/entity-chip";
import type { AuthorRunStatus } from "@/contracts";
import type { PlatformJob } from "@/data/client";
import { queryKeys, useWorkspace } from "@/data/hooks";
import { workbenchLayout, trialReviewLayout } from "@/data/layouts";
import { fetchTrialTraces } from "@/data/trial-stream";
import { trialVerifierQuery } from "@/data/trial-verifier-query";
import { trialDetailQuery } from "@/data/trial-detail-query";
import { useIdentity } from "@/lib/identity";
import type { TaskSection } from "@/lib/task-links";
import { cn } from "@/lib/utils";
import { ModuleHost } from "@/modules/host";
import { STAGE_TONE, STATUS_TONE, stageTone } from "@/app/(app)/runs/stage-tone";

export function showAuthorRunStatus(
  status: AuthorRunStatus | null | undefined,
): status is Exclude<AuthorRunStatus, "not_applicable"> {
  return status != null && status !== "not_applicable";
}

/** Shared with the terminal-status refetch below: one key, one cache entry. */
function tracesQueryKey(trialId: string | undefined, devUserId: string) {
  return ["trial", trialId, "traces", devUserId] as const;
}

/** This task's address with *query*, keeping `?toml=1` and `?view=` when the address has them. */
function sameTaskHref(taskId: string, query: Record<string, string> = {}): string {
  const params = new URLSearchParams(query);
  const current = new URL(window.location.href).searchParams;
  if (current.get("toml") === "1") params.set("toml", "1");
  const view = current.get("view");
  if (view) params.set("view", view);
  const search = params.toString();
  return `/tasks/${taskId}${search ? `?${search}` : ""}`;
}

export function Workbench({
  taskId,
  initialJobId,
  initialTomlOpen = false,
  initialView,
  initialFile,
}: {
  taskId: string;
  initialJobId?: string;
  /** `?toml=1`: open with task.toml beside the run. */
  initialTomlOpen?: boolean;
  /** `?view=`: the task section to open at. */
  initialView?: TaskSection;
  /** `?file=`: the bundle file the Files section opens with. */
  initialFile?: string;
}) {
  // A `?file=` with no `?view=` still opens Files, where the file is.
  const openView = initialView ?? (initialFile ? "files" : undefined);
  const router = useRouter();
  const queryClient = useQueryClient();
  const refreshedJobState = useRef<string | null>(null);
  const [deletedJobIds, setDeletedJobIds] = useState<ReadonlySet<string>>(new Set());
  const visibleInitialJobId = initialJobId && !deletedJobIds.has(initialJobId)
    ? initialJobId : undefined;
  const { capabilities, identity } = useIdentity();
  /* The preview workspace saves instruction and criteria edits only to the in-memory
     store, so this page shows them read-only; editing happens on /tasks/drafts/{id}. */
  const definitionCapabilities = useMemo(() => ({ ...capabilities, canWrite: false }), [capabilities]);
  const setup = useRunSetupController(taskId, identity.userId, visibleInitialJobId);
  const executionLanes = useExecutionLanes(identity.userId);
  const lanes = executionLanes.data?.lanes ?? [];
  const {
    run: observedRun,
    picker,
    agentsLoading,
    agentsError,
    loadAgentModels,
    relistCard,
    vaultCredentials,
    endpoints,
    judgeChoices,
    judgeSources,
    judgeCatalogLoading,
    judgeCatalogError,
    retryJudgeCatalog,
    judgeCredentialsLoading,
    judgeCredentialsError,
    retryJudgeCredentials,
    chosenTargets,
    selectedTargets,
    targetRefusal,
    targetStudioLoadNotices,
    sandboxProvider,
    setSandboxProvider,
    sandboxDiskGb,
    setSandboxDiskGb,
    continueUntilBudget,
    setContinueUntilBudget,
    judgeBackend,
    pickJudgeBackend,
    judgeModel,
    pickJudgeModel,
    judgeEffort,
    setJudgeEffort,
    judgeCredentialId,
    setJudgeCredentialId,
    setTarget,
    setCredentialListings,
    start,
  } = setup;
  const run = {
    ...observedRun,
    job: observedRun.job && deletedJobIds.has(observedRun.job.id)
      ? undefined : observedRun.job,
  };
  const activeTrial = run.job?.trialIds[0] ?? run.job?.liveTrialIds[0];
  /* A live reference (`<job uuid>:<trial name>`, jobs.py's stream_ref) is not
     a trial UUID: the artifacts and trial-detail routes both 422 on it. Only
     a retained trial id (trialIds[0]) can back Outputs or grading retry;
     the transcript module keeps reading activeTrial for its live preview. */
  const retainedTrial = run.job?.trialIds[0];
  /* retryTrialGrading only refuses an *already-retrying* replacement, not a
     still-running source job (server-side: retry_grading_job) — a retained
     trial can exist before the job it belongs to finishes, and offering
     retry then queues a second grader against the first (double judge
     spend, a race on the outcome). Outputs has no such hazard and stays
     available as soon as a trial is retained. */
  const sourceJobTerminal = ["failed", "cancelled", "succeeded"].includes(
    run.job?.status ?? "",
  );
  const trackedJobId = run.job?.id ?? visibleInitialJobId;
  /** Hides confirmed deletions immediately, including while exact-job route props persist. */
  const onRunsDeleted = useCallback((jobIds: string[]) => {
    if (!jobIds.length) return;
    setDeletedJobIds((previous) => new Set([...previous, ...jobIds]));
    if ((trackedJobId && jobIds.includes(trackedJobId)) ||
        (visibleInitialJobId && jobIds.includes(visibleInitialJobId))) {
      router.replace(sameTaskHref(taskId));
    }
  }, [router, taskId, trackedJobId, visibleInitialJobId]);

  /**
   * Navigation intents. Modules express "open this" and the host decides it
   * means a route push — which is why the same modules work unchanged inside
   * the trial page, where "open" could mean something else entirely.
   */
  const intents = useMemo(
    () => ({
      openTrial: (trialId: string) => router.push(`/trials/${trialId}`),
      openCriterion: (criterionId: string) =>
        router.push(sameTaskHref(taskId, { criterion: criterionId })),
    }),
    [router, taskId],
  );

  const transcriptContext = useMemo(
    () => ({
      lane: run.job?.environment ?? null,
      terminalError: run.job?.lastError ?? null,
    }),
    [run.job?.environment, run.job?.lastError],
  );
  const { resources, actions, isLoading, error, transcriptRead } = useWorkspace(
    taskId,
    activeTrial,
    intents,
    identity.userId,
    /* "preview", not "authoring": authoring force-creates a successor draft
       (POST /tasks/{id}/drafts), a WRITE that imported benchmark tasks
       refuse with 404 — which killed this page before Run could fire.
       Running a task needs the read-only workspace; editing lives at
       /tasks/drafts/{id}, which keeps its authoring mode. */
    "preview",
    transcriptContext,
  );
  /* A finished run buried the setup panel forever ("won't allow me to
     pick anything"); New run flips back. */
  const [configuring, setConfiguring] = useState(false);
  const definitionPane = useRef<HTMLDivElement>(null);
  const paneRow = useRef<HTMLDivElement>(null);
  const panes = usePaneShare("ge.task-pane-share");
  const [tomlOpen, setTomlOpen] = useState(initialTomlOpen);
  /** Shows or hides task.toml, keeping `?toml=1` in the address so a reload or link keeps it. */
  const toggleToml = useCallback((open: boolean) => {
    setTomlOpen(open);
    const url = new URL(window.location.href);
    if (open) url.searchParams.set("toml", "1");
    else url.searchParams.delete("toml");
    window.history.replaceState(null, "", url);
  }, []);
  const [submitting, setSubmitting] = useState(false);
  const [submissionError, setSubmissionError] = useState<string | null>(null);
  const [openingDraft, setOpeningDraft] = useState(false);
  // Leaving the page aborts a pending Edit, so it never navigates the reader back.
  const draftController = useRef<AbortController | undefined>(undefined);
  useEffect(() => () => draftController.current?.abort(), []);
  // The same for a pending task.toml save.
  const tomlSaveController = useRef<AbortController | undefined>(undefined);
  useEffect(() => () => tomlSaveController.current?.abort(), []);
  const [draftError, setDraftError] = useState<string | null>(null);
  const task = resources.task;
  const taskRunRefusal = task?.canRun === false ? "You do not have permission to run this task." : null;
  const runHasError = run.job?.status === "failed" || resources.transcript?.status === "error";
  const startRun = useCallback(() => {
    if (taskRunRefusal) return;
    setConfiguring(false);
    start();
  }, [start, taskRunRefusal]);

  const runIsActive = run.job?.status === "pending" || run.job?.status === "running";
  useEffect(() => {
    const job = run.job;
    if (!job) {
      return;
    }
    const observed = `${job.id}:${job.status}:${retainedTrial ?? ""}`;
    if (refreshedJobState.current === observed) return;
    refreshedJobState.current = observed;
    void queryClient.invalidateQueries({
      queryKey: queryKeys.previewWorkspace(taskId, identity.userId),
    });
    void queryClient.invalidateQueries({
      queryKey: queryKeys.skill2envHistory(identity.userId, taskId),
    });
    void queryClient.invalidateQueries({
      queryKey: queryKeys.taskRuns(taskId, identity.userId),
    });
    /* A retained trial ingested before the job's own status turns terminal
       can still have a partial archive; re-read once it does. */
    if (retainedTrial && ["failed", "cancelled", "succeeded"].includes(job.status)) {
      void queryClient.invalidateQueries({
        queryKey: tracesQueryKey(retainedTrial, identity.userId),
      });
      void queryClient.invalidateQueries({
        queryKey: trialDetailQuery(retainedTrial, identity.userId).queryKey,
      });
      void queryClient.invalidateQueries({
        queryKey: trialVerifierQuery(queryClient, retainedTrial, identity.userId).queryKey,
      });
    }
  }, [retainedTrial, identity.userId, queryClient, run.job, taskId]);

  /* The server's `passed`, not a client-side recount of the chips. The
     database defines that column (all five checks, canary and schema
     included) and Submit is the one place a disagreement would matter --
     ticket 135 kept the derived verdict on the wire precisely so the UI
     would not have to invent a second one. */
  const gatePassed = task?.gatePassed ?? false;
  const authorRunComplete =
    task?.authorRunStatus === "completed" ||
    task?.authorRunStatus === "not_applicable";
  const taskIsSubmittable = task?.state === "draft";
  /* The owner's private task (a fork) is saved without review, so no version of it
     offers Submit; only the current one (`canEdit`) offers Edit in its place. */
  const ownsPrivately =
    capabilities.canWrite &&
    task?.visibility === "private" &&
    (task.contributorId === identity.userId || task.canSavePrivate === true);
  const editsPrivately = ownsPrivately && task?.canEdit === true;
  /** Saves staged task.toml edits as this task's next private version and opens it. */
  const saveTomlEdits = useCallback(
    async (schemaDigest: string, operations: readonly AuthoringConfigOperation[]) => {
      if (!task) return;
      const controller = new AbortController();
      tomlSaveController.current = controller;
      const nextTaskId = await saveTaskConfigEdits(task, schemaDigest, operations, controller.signal);
      if (controller.signal.aborted) return;
      // The same caches a draft's Save version refreshes: this version is now superseded.
      void queryClient.invalidateQueries({
        queryKey: queryKeys.previewWorkspace(taskId, identity.userId),
      });
      void queryClient.invalidateQueries({ queryKey: ["tasks", identity.userId] });
      void queryClient.invalidateQueries({ queryKey: ["custom-benchmarks", identity.userId] });
      router.push(`/tasks/${nextTaskId}?toml=1`);
    },
    [identity.userId, queryClient, router, task, taskId],
  );
  // Review is the way to public (#908): only a public task's version is submitted.
  const offersSubmit =
    task?.visibility !== undefined && REVIEWED_VISIBILITIES.has(task.visibility);

  if (error) {
    return (
      <p className="p-4 font-mono text-[12px] text-err">
        Failed to load task: {error.message}
      </p>
    );
  }

  if (isLoading || !task) {
    return <p className="p-4 font-mono text-[11.5px] text-faint">loading workspace…</p>;
  }

  return (
    <div className="grid h-full grid-cols-1 grid-rows-[auto_1fr_auto] min-h-0 min-w-0 overflow-clip">
      <div className="workspace-header flex h-[45px] shrink-0 items-center gap-2.5 overflow-x-auto px-3.5">
        <span className="text-[13px] text-muted">{task.org}</span>
        <span className="text-faint">/</span>
        <b className="font-mono text-[12.5px] font-medium">{task.name}</b>
        {task.title && task.title !== task.name ? <span className="truncate text-[13px] text-muted" title={task.title}>{task.title}</span> : null}
        <Chip title="task version">v{task.version}</Chip>
        <StateChip state={task.state} provenance={task.provenance} />
        {task.domain ? <Chip tone="taxonomy">Domain · {task.domain}</Chip> : null}
        {task.category ? <Chip tone="taxonomy">Category · {task.category}</Chip> : null}

        <Chip title={task.digest}>{task.digest.slice(0, 13)}…</Chip>
        {showAuthorRunStatus(task.authorRunStatus) ? (
          <Chip>authored run: {task.authorRunStatus.replaceAll("_", " ")}</Chip>
        ) : null}
        <HarborChecks
          devUserId={identity.userId}
          subject={{ kind: "task", id: task.id }}
          canWrite={capabilities.canWrite}
        />
        <div className="flex-1" />
        {/* Run configuration lives in the Set-up-a-run panel (principal,
            2026-08-26) -- the header shows a compact summary of the picks. */}
        {chosenTargets?.[0] ? (
          <div className="flex items-center gap-1.5">
            <EntityChip kind="harness" value={chosenTargets[0].harness} />
            {chosenTargets[0].providerModelId ? (
              <EntityChip kind="model" value={chosenTargets[0].providerModelId} />
            ) : null}
            <Chip title="judge backend, model, and effort">
              {judgeCredentialId
                ? `judge: ${judgeBackend}${judgeModel ? ` · ${judgeModel}` : ""}${
                    judgeEffort ? ` · ${judgeEffort}` : ""
                  }`
                : "unjudged"}
            </Chip>
            <Chip title="execution lane">
              {laneLabel(lanes, run.job?.environment ?? sandboxProvider)}
            </Chip>
          </div>
        ) : null}
        {activeTrial && !configuring && run.job?.stage ? (
          // The pending panel carries the stage until a trial replaces it.
          <Chip title="sandbox stage" tone={STAGE_TONE[run.job.stage]}>
            {run.job.stage}
          </Chip>
        ) : null}
        {(activeTrial || (trackedJobId && !runIsActive)) && !configuring ? (
          <Button
            variant="ghost"
            onClick={() => {
              if (initialJobId) {
                router.replace(sameTaskHref(taskId));
                return;
              }
              setConfiguring(true);
            }}
          >
            New run
          </Button>
        ) : null}
        <Button
          onClick={startRun}
          disabled={
            Boolean(taskRunRefusal) ||
            selectedTargets.length === 0 ||
            Boolean(targetRefusal) ||
            runIsActive ||
            run.isStarting ||
            run.isResolvingTask ||
            !run.canStart
          }
          title={
            taskRunRefusal ??
            targetRefusal ??
            run.unavailableReason ??
            (targetStudioLoadNotices.length > 0
              ? targetStudioLoadNotices.map(studioLoadNoticeText).join(" ")
              : undefined)
          }
        >
          ▸{" "}
          {runIsActive || run.isStarting
            ? "Running…"
            : targetStudioLoadNotices.length > 0
              ? "Load and run"
              : "Run"}
        </Button>
        {runIsActive ? (
          <Button
            variant="danger"
            onClick={() => void run.cancel().catch(() => undefined)}
            disabled={run.isCancelling}
          >
            {run.isCancelling ? "Cancelling…" : "Cancel"}
          </Button>
        ) : null}
        {editsPrivately ? (
          <Button
            disabled={openingDraft}
            onClick={() => {
              const controller = new AbortController();
              draftController.current?.abort();
              draftController.current = controller;
              setOpeningDraft(true);
              setDraftError(null);
              void openTaskDraft(task.id, controller.signal)
                .then((draftId) => {
                  // My tasks lists drafts; the one just opened may be new, and a
                  // resumed one may have moved on since its workspace was cached.
                  void queryClient.invalidateQueries({
                    queryKey: queryKeys.draftList(identity.userId),
                  });
                  void queryClient.invalidateQueries({
                    queryKey: queryKeys.draftAuthoring(draftId, identity.userId),
                  });
                  if (!controller.signal.aborted) router.push(`/tasks/drafts/${draftId}`);
                })
                .catch((cause: unknown) => {
                  if (controller.signal.aborted) return;
                  setDraftError(cause instanceof Error ? cause.message : "Request failed");
                  setOpeningDraft(false);
                });
            }}
          >
            {openingDraft ? "Opening…" : "Edit"}
          </Button>
        ) : null}
        {capabilities.canWrite && task && !ownsPrivately && !offersSubmit ? (
          <ForkToEditButton taskId={task.id} />
        ) : null}
        {!offersSubmit ? null : (
          <Button
            variant="primary"
            disabled={
              !taskIsSubmittable ||
              !gatePassed ||
              !authorRunComplete ||
              !capabilities.canWrite ||
              submitting
            }
            title={
              !capabilities.canWrite
                ? "Read-only identity"
                : !taskIsSubmittable
                  ? "This task has already been submitted"
                : !authorRunComplete
                  ? "Run this exact authored task before submitting"
                  : gatePassed
                  ? "Ready to submit"
                  : "Validity gate must pass first"
            }
            onClick={() => {
              setSubmitting(true);
              setSubmissionError(null);
              void submitTaskForReview(task.id)
                .then(() =>
                  queryClient.invalidateQueries({
                    queryKey: queryKeys.previewWorkspace(taskId, identity.userId),
                  }),
                )
                .catch((cause: unknown) => {
                  setSubmissionError(
                    cause instanceof Error ? cause.message : "Submission failed",
                  );
                })
                .finally(() => setSubmitting(false));
            }}
          >
            {submitting ? "Submitting…" : "Submit"}
          </Button>
        )}
      </div>

      <div
        ref={paneRow}
        style={panes.style}
        className="grid min-h-0 grid-cols-1 min-w-0 overflow-x-auto lg:grid-cols-[minmax(var(--pane-floor-left),var(--pane-left,1fr))_1px_minmax(var(--pane-floor-right),1.1fr)]"
      >
        <section aria-label="Task definition" className="flex min-h-0 flex-col min-w-0 overflow-clip">
          <div className="workspace-header flex h-[40px] shrink-0 items-center gap-2 overflow-x-auto px-3">
            <span className="section-label">Task definition</span>
            <div className="flex-1" />
            <Button
              size="sm"
              variant="ghost"
              aria-pressed={tomlOpen}
              title={tomlOpen ? "Hide task.toml" : "Show task.toml beside the run"}
              onClick={() => toggleToml(!tomlOpen)}
              className={cn("font-mono text-[11px]", tomlOpen && "bg-elev text-text")}
            >
              task.toml
            </Button>
          </div>
          <div ref={definitionPane} data-testid="task-definition-scroll" data-docs-scroll-root className="min-h-0 flex-1 overflow-y-auto">
            <TaskPageSection id="instruction" label="Instruction" root={definitionPane} focused={openView === "instruction"}>
              {ownsPrivately ? <Skill2EnvTaskHistory taskId={taskId} userId={identity.userId} onRunsDeleted={onRunsDeleted} /> : null}
              {run.job && sourceJobTerminal ? <TaskSuggestions jobId={run.job.id} taskId={taskId} /> : null}
              <ModuleHost
                layout={workbenchLayout}
                slot="author"
                resources={resources}
                actions={actions}
                capabilities={definitionCapabilities}
              />
              {task.tags?.length ? (
                <div className="flex flex-wrap gap-1 px-3 pb-3">
                  {task.tags.map((tag) => <Chip key={tag} tone="taxonomy">{tag}</Chip>)}
                </div>
              ) : null}
            </TaskPageSection>
            {workbenchLayout.slots.criteria ? (
              <TaskPageSection id="criteria" label="Criteria" root={definitionPane} focused={openView === "criteria"}>
                <ModuleHost
                  layout={workbenchLayout}
                  slot="criteria"
                  resources={resources}
                  actions={actions}
                  capabilities={definitionCapabilities}
                />
              </TaskPageSection>
            ) : null}
            <TaskPageSection id="environment" label="Environment" root={definitionPane} focused={openView === "environment"}>
              <TaskEnvironment task={task} />
            </TaskPageSection>
            {/* Keyed by the address so a new `?file=` reopens Files at that file and scrolls to it. */}
            <TaskPageSection key={`${task.id}:${initialFile ?? ""}`} id="files" label="Files" root={definitionPane} lazy focused={openView === "files"}>
              <TaskFiles task={task} devUserId={identity.userId} initialFile={initialFile} />
            </TaskPageSection>
            <TaskPageSection id="runs" label="Runs" root={definitionPane} lazy focused={openView === "runs"}>
              <TaskRunsSection task={task} devUserId={identity.userId} />
            </TaskPageSection>
            <TaskPageSection id="gate" label="Gate checks" root={definitionPane} focused={openView === "gate"}>
              <TaskGateEvidence task={task} />
            </TaskPageSection>
          </div>
        </section>

        <PaneResizer rowRef={paneRow} share={panes.share} onShare={panes.setShare} label="Resize the task definition and run panes" />

        <section className="flex min-h-0 flex-col min-w-0 overflow-clip border-t border-border lg:border-t-0">
          {/* A finished run of this task can be analyzed on its own. */}
          {run.job && sourceJobTerminal && !configuring ? (
            <div className="flex shrink-0 items-center justify-end border-b border-border-soft px-3 py-1">
              <AnalyzeControl target={{ kind: "jobs", jobIds: [run.job.id] }} launchable={run.job.submittedBy === identity.userId || capabilities.isAdmin} />
            </div>
          ) : null}
          <div className="flex min-h-0 flex-1 flex-col min-w-0 overflow-clip">
          {trackedJobId && !activeTrial && !configuring ? (
            <ExactRunPending
              lanes={lanes}
              jobId={trackedJobId}
              job={run.job ?? undefined}
              loading={run.isReentering}
              error={run.unavailableReason}
            />
          ) : activeTrial && !configuring ? (
            <TranscriptReadContext.Provider value={transcriptRead}>
            <ModuleHost
              key={`${run.job?.id}:${runHasError}`}
              initialTabId={runHasError ? "wb-logs" : undefined}
              layout={workbenchLayout}
              slot="run"
              resources={resources}
              additionalTabs={run.job ? [
                ...(retainedTrial ? [{
                  id: "wb-outputs",
                  title: "Outputs",
                  content: (
                    <WorkbenchOutputsTab
                      trialId={retainedTrial}
                      devUserId={identity.userId}
                    />
                  ),
                }] : []),
                {
                  id: "wb-logs",
                  title: "Logs",
                  content: <div className="p-3"><JobLogs jobId={run.job.id}
                    terminal={["failed", "cancelled", "succeeded"].includes(run.job.status)} /></div>,
                },
              ] : []}
              actions={actions}
              capabilities={capabilities}
              className="min-h-0 flex-1"
              missingResourceFallback={(missing) => (
                <RunDataPending missing={missing} trialId={retainedTrial} userId={identity.userId} transcriptRead={transcriptRead} />
              )}
              toolbar={
                <div className="flex items-center gap-1.5">
                  <EntityChip
                    kind="agent"
                    value={resources.transcript?.agent ?? "unknown agent"}
                  />
                  <EntityChip
                    kind="model"
                    value={resources.transcript?.model ?? "unknown model"}
                  />
                  {retainedTrial && sourceJobTerminal ? (
                    <TrialGradingRetryControl
                      trialId={retainedTrial}
                      devUserId={identity.userId}
                    />
                  ) : null}
                </div>
              }
            />
            </TranscriptReadContext.Provider>
          ) : (
            <EmptyRun
              picker={picker}
              agentsLoading={agentsLoading}
              agentsError={agentsError}
              /* The RAW pick, not the validated one: a fresh agent pick has
                 no model yet (no defaults), which resolveRunTargets rejects
                 -- feeding it back here made the select snap to empty, so
                 "when i select an agent it does nothing" (principal,
                 2026-08-26). Validation still gates the Run button. */
              target={chosenTargets?.[0] ?? null}
              onTargetChange={setTarget}
              onCredentialListingsChange={setCredentialListings}
              loadAgentModels={loadAgentModels}
              relistCard={relistCard}
              devUserId={identity.userId}
              credentials={vaultCredentials}
              endpoints={endpoints}
              sandboxProvider={sandboxProvider}
              onPickSandbox={setSandboxProvider}
              sandboxDiskGb={sandboxDiskGb}
              onPickSandboxDiskGb={setSandboxDiskGb}
              continueUntilBudget={continueUntilBudget ?? task.continueUntilBudget ?? false}
              onPickContinueUntilBudget={setContinueUntilBudget}
              lanes={lanes}
              lanesLoading={executionLanes.isPending}
              lanesError={executionLanes.error}
              judgeCredentialId={judgeCredentialId}
              onPickJudgeCredential={setJudgeCredentialId}
              judgeBackend={judgeBackend}
              onPickJudgeBackend={pickJudgeBackend}
              judgeModel={judgeModel}
              onPickJudgeModel={pickJudgeModel}
              judgeEffort={judgeEffort}
              onPickJudgeEffort={setJudgeEffort}
              judgeChoices={judgeChoices}
              judgeSources={judgeSources}
              judgeCatalogLoading={judgeCatalogLoading}
              judgeCatalogError={judgeCatalogError}
              onRetryJudgeCatalog={() => void retryJudgeCatalog()}
              judgeCredentialsLoading={judgeCredentialsLoading}
              judgeCredentialsError={judgeCredentialsError}
              onRetryJudgeCredentials={() => void retryJudgeCredentials()}
              onRun={startRun}
              disabled={
                Boolean(taskRunRefusal) ||
                selectedTargets.length === 0 ||
                Boolean(targetRefusal) ||
                runIsActive ||
                run.isStarting ||
                run.isResolvingTask ||
                !run.canStart
              }
              status={run.isReentering ? "pending" : run.job?.status}
              jobError={run.job?.lastError ?? null}
              unavailableReason={taskRunRefusal ?? targetRefusal ?? run.unavailableReason}
            />
          )}
          </div>
          {/* task.toml shares the run pane, so the run stays in view while it is open. */}
          {tomlOpen && task.taskToml !== undefined ? (
            <div className="flex min-h-0 flex-1 flex-col border-t border-border">
              <TaskTomlPanel
                // Staged edits belong to one task version; a new version starts clean.
                key={task.id}
                taskToml={task.taskToml}
                config={task.config ?? null}
                verifierModes={task.verifierModes ?? null}
                devUserId={identity.userId}
                onSave={editsPrivately ? saveTomlEdits : undefined}
                onClose={() => toggleToml(false)}
              />
            </div>
          ) : null}
        </section>
      </div>

      {run.error ? (
        <p role="alert" className="border-t border-border px-3 py-2 text-xs text-err">
          {run.error.message}
        </p>
      ) : null}
      {draftError ? (
        <p role="alert" className="border-t border-border px-3 py-2 text-xs text-err">
          Could not open a draft: {draftError}
        </p>
      ) : null}
      {submissionError ? (
        <p role="alert" className="border-t border-border px-3 py-2 text-xs text-err">
          Submission failed: {submissionError}
        </p>
      ) : null}
    </div>
  );
}

/**
 * The Outputs tab's own fetch, not the host's: mounted only while this tab
 * is selected (`ModuleHost` renders inactive `additionalTabs` content lazily),
 * so a trial view does not fetch artifacts by default. Reads the same
 * `/trials/{id}/artifacts` listing the trial page's `TrialOutputs` does.
 */
export function WorkbenchOutputsTab({
  trialId,
  devUserId,
}: {
  trialId: string;
  devUserId: string;
}) {
  const traces = useQuery({
    queryKey: tracesQueryKey(trialId, devUserId),
    queryFn: () => fetchTrialTraces(trialId),
  });

  if (traces.isPending) {
    return (
      <p className="p-3 font-mono text-[11.5px] text-faint">loading outputs…</p>
    );
  }
  if (traces.isError) {
    return (
      <div className="p-3">
        <p role="alert" className="font-mono text-[11.5px] text-err">
          Failed to load outputs: {(traces.error as Error).message}
        </p>
        <button
          type="button"
          onClick={() => void traces.refetch()}
          className="mt-2 font-mono text-[10.5px] uppercase tracking-wide text-faint hover:text-muted"
        >
          Retry
        </button>
      </div>
    );
  }
  /* An output-archive row is not itself an output: every member over the
     archive's cap is dropped server-side (_archive_members), which leaves
     `members: []` on a row whose `kind` still says "output-archive". Match
     TrialOutputs's own flattening (`row.members ?? []`) or the tab goes
     blank instead of naming the empty state. */
  const hasOutputs = traces.data.some(
    (row) =>
      row.kind === "output-file" ||
      (row.kind === "output-archive" && (row.members?.length ?? 0) > 0),
  );
  return (
    <>
      {hasOutputs ? (
        <OutputLinkBoundary rows={traces.data}>
          <TrialOutputs trialId={trialId} devUserId={devUserId} rows={traces.data} />
        </OutputLinkBoundary>
      ) : (
        <p className="border-b border-border p-3 text-[12px] text-faint">
          This run left no retained outputs.
        </p>
      )}
      {/* 451: the whole run folder, whatever the agent was asked to retain. */}
      <RunFolder trialId={trialId} devUserId={devUserId} defaultShown />
    </>
  );
}

/** Display retained Harbor dimensions when no aggregate grade was reported. */
function RetainedHarborVerifier({ trialId, userId }: { trialId: string; userId?: string }) {
  const queryClient = useQueryClient();
  const verifier = useQuery(trialVerifierQuery(queryClient, trialId, userId));
  if (verifier.isError) {
    return <p role="alert" className="p-3 text-xs text-err">Unable to load Harbor rewards: {verifier.error.message}</p>;
  }
  if (!verifier.data) return <RunDataPending missing={["grade"]} />;
  return <ModuleHost
    layout={trialReviewLayout}
    slot="verifier"
    resources={{ verifier: verifier.data, validityGate: null }}
    actions={{}}
    capabilities={{ canWrite: false, canReview: false, isAdmin: false, isOwner: false }}
  />;
}

/** Show an ingestion state or the retained trial's own verifier verdict. */
export function RunDataPending({ missing, trialId, userId, transcriptRead }: {
  missing: readonly string[]; trialId?: string; userId?: string; transcriptRead?: TranscriptReadState;
}) {
  if (missing.includes("transcript") && transcriptRead && (transcriptRead.isPending || transcriptRead.error)) return <TranscriptReadStatus state={transcriptRead} />;
  if (missing.includes("grade") && trialId) {
    return <RetainedHarborVerifier trialId={trialId} userId={userId} />;
  }
  return (
    <div className="m-3 rounded-[var(--radius)] border border-border-soft bg-panel p-3.5">
      <div className="text-[12.5px] font-medium text-muted">
        {missing.includes("grade")
          ? "Grades awaiting ingestion"
          : "Run data awaiting ingestion"}
      </div>
      <p className="mt-1 text-[12px] leading-relaxed text-faint">
        Harbor has started this run, but this panel&apos;s retained data is not
        available yet.
      </p>
    </div>
  );
}

export function ExactRunPending({
  jobId,
  job,
  loading,
  error,
  lanes,
}: {
  jobId: string;
  job?: PlatformJob;
  loading: boolean;
  error: string | null;
  lanes?: readonly { readonly provider: string; readonly label: string }[];
}) {
  const terminal = Boolean(job && ["failed", "cancelled", "succeeded"].includes(job.status));
  const environment = job?.environment
    ? laneLabel(lanes, job.environment)
    : undefined;

  return (
    <div className="flex h-full flex-col overflow-y-auto p-5">
      <div className="rounded-[var(--radius)] border border-border bg-panel p-4">
        <div className="flex flex-wrap items-center gap-2">
          <span className="section-label">Exact run</span>
          {/* Draft pages show no run-status chip to extend: EmptyRun reads status only
              to gate its form and print a failure (review, PR 523). */}
          {job ? (
            <Chip tone={stageTone(job.stage, STATUS_TONE[job.status])}>{job.stage ?? job.status}</Chip>
          ) : null}
          {environment ? <Chip>{environment}</Chip> : null}
        </div>
        <code className="mt-3 block break-all font-mono text-[12px] text-muted">
          {jobId}
        </code>
        <p className="mt-3 text-[12.5px] leading-relaxed text-faint">
          {loading
            ? "Loading this job’s retained execution state…"
            : error
              ? error
              : terminal
                ? "This job ended before a trial was retained. Available execution logs appear below."
                : job?.cancelRequestedAt
                ? "Cancellation was requested. Waiting for the execution lane to confirm it."
                : "This job has not produced a retained trial yet. Execution details will appear here without changing this URL."}
        </p>
        {job?.lastError ? (
          <p role="alert" className="mt-3 text-[12px] text-err">
            {job.lastError}
          </p>
        ) : null}
        {job ? <JobLogs jobId={jobId} terminal={terminal} /> : null}
      </div>
    </div>
  );
}

