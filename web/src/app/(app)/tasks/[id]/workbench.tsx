"use client";

import { TranscriptReadContext, type TranscriptReadState } from "@/data/prepared-display-hooks";
import { TranscriptReadStatus } from "@/components/transcript-read-status";

/**
 * The contributor workbench (SPEC §6.4 screen 1): it fetches, routes and decides what the viewer may do.
 * Layout slots (instruction, criteria, run pane) come from `workbenchLayout` modules; the other task sections from `task-sections.tsx`.
 */

import { AnalyzeControl } from "@/components/analyze-control";
import { CancelRequested } from "@/components/cancel-requested";
import { CreditRefusalText } from "@/components/credit-refusal-text";
import { TaskSuggestions } from "@/components/task-suggestions";
import { TaskTomlPanel } from "@/components/task-toml-panel";
import { TeamTranscripts, teamTracesQuery } from "@/components/team-transcripts";
import { JobLogs } from "@/components/job-logs";
import { LiveLog } from "@/components/live-log";
import { TrialGradingRetryControl } from "@/components/trial-grading-retry-control";
import { RunFolder, shouldOfferAgentPhaseFolder } from "@/components/run-folder";
import {
  TaskEnvironment,
  TaskFiles,
  TaskGateEvidence,
  TaskPageSection,
  TaskRunsSection,
} from "@/components/task-sections/task-sections";
import { OutputLinkBoundary, OutputsReadError, OutputsReadPending, TrialOutputs, listsOutputs } from "@/components/trial-outputs";
import { PaneResizer, usePaneShare } from "@/components/pane-resizer";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from "react";
import { createPortal } from "react-dom";

import { ForkOriginChip } from "@/components/fork-origin-chip";
import { ForkUpdateButton } from "@/components/fork-update";
import { StateChip } from "@/components/state-chip";
import { OrgSlot, rawTitle } from "@/components/task-label";
import { ForkToEditButton } from "@/components/fork-to-edit";
import { bootDiskRefusal, EmptyRun, useRunSetupController } from "@/components/run-setup";
import { TeamLineup, TeamNames, TeamReadError, teamJob, teamLane, useTeamLineup } from "@/components/team-lineup";
import { studioLoadNoticeText } from "@/lib/harness-routing";
import {
  openTaskDraft,
  REVIEWED_VISIBILITIES,
  saveTaskConfigEdits,
  setForkPublication,
  submitTaskForReview,
  type AuthoringConfigOperation,
} from "@/data/authoring-client";
import { usePersonNames } from "@/data/person-names-hooks";
import { laneLabel, useExecutionLanes } from "@/data/run-groups-hooks";
import { Button, buttonVariants } from "@/components/ui/button";
import { HarborChecks } from "@/components/harbor-checks";
import { Chip } from "@/components/ui/chip";
import { EntityChip } from "@/components/ui/entity-chip";
import type { AuthorRunStatus, GateCheck } from "@/contracts";
import type { PlatformJob } from "@/data/client";
import { queryKeys, useWorkspace } from "@/data/hooks";
import { workbenchLayout, trialReviewLayout } from "@/data/layouts";
import { fetchTrialTraces, taskLogOf, tracesQueryKey } from "@/data/trial-stream";
import { trialVerifierQuery } from "@/data/trial-verifier-query";
import { trialDetailQuery } from "@/data/trial-detail-query";
import type { RunLaunchRequest } from "@/data/run-setup";
import { useIdentity } from "@/lib/identity";
import { canForkTask } from "@/lib/task-forks";
import { useMarkContent } from "@/lib/page-reads";
import { useDocumentTitle } from "@/lib/page-title";
import { useRestoreFocus } from "@/lib/modal-focus";
import { displayModelName } from "@/lib/self-hosted";
import type { TaskSection } from "@/lib/task-links";
import { isTeamRun } from "@/lib/team-run";
import { cn } from "@/lib/utils";
import { ModuleHost } from "@/modules/host";
import { STAGE_TONE, STATUS_TONE, stageTone } from "@/app/(app)/runs/stage-tone";

/** The owner changes this version's catalog access without changing benchmark grants. */
function ForkPublication({ taskId, published }: { taskId: string; published: boolean }) {
  const { identity } = useIdentity();
  const client = useQueryClient();
  const change = useMutation({
    /** Toggle the grant shown on the version the owner opened. */
    mutationFn: () => setForkPublication(taskId, !published),
    /** Reload permissions and any lists affected by the change. */
    onSuccess: async () => {
      await Promise.all([
        client.invalidateQueries({ queryKey: queryKeys.previewWorkspace(taskId, identity.userId) }),
        client.invalidateQueries({ queryKey: queryKeys.task(taskId) }),
        client.invalidateQueries({ queryKey: ["tasks", identity.userId] }),
        client.invalidateQueries({ queryKey: ["corpus-tasks", identity.userId] }),
      ]);
    },
  });
  return (
    <>
      <Chip role="status" tone={published ? "ok" : "warn"}>
        {published ? "Published to signed-in users" : "Private fork"}
      </Chip>
      <Button
        type="button"
        size="sm"
        variant="primary"
        disabled={change.isPending}
        title={published ? "Remove this version from the signed-in catalog" : "Let signed-in users read this version"}
        onClick={/** Apply the owner's choice. */ () => change.mutate()}
      >
        {published ? "Unpublish fork" : "Publish fork"}
      </Button>
      {change.error ? <span role="alert" className="text-xs text-err">{change.error.message}</span> : null}
    </>
  );
}

export function showAuthorRunStatus(
  status: AuthorRunStatus | null | undefined,
): status is Exclude<AuthorRunStatus, "not_applicable"> {
  return status != null && status !== "not_applicable";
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
  const { capabilities, identity } = useIdentity();
  /* The preview workspace saves instruction and criteria edits only to the in-memory
     store, so this page shows them read-only; editing happens on /tasks/drafts/{id}. */
  const definitionCapabilities = useMemo(() => ({ ...capabilities, canWrite: false }), [capabilities]);
  const setup = useRunSetupController(taskId, identity.userId, initialJobId);
  const {
    run,
    picker,
    agentsLoading,
    agentsError,
    loadAgentModels,
    heldAgentModels,
    vaultCredentials,
    endpoints,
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
    provisioning,
    setProvisioning,
    judgeBackend,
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
  const trackedJobId = run.job?.id ?? initialJobId;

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

  // Stored and live ids are two listings of one run's trials, so they are never added together.
  const severalTrials = (run.job?.trialIds.length ?? 0) > 1 || (run.job?.liveTrialIds.length ?? 0) > 1;
  const transcriptContext = useMemo(
    () => ({
      lane: run.job?.environment ?? null,
      terminalError: run.job?.lastError ?? null,
      jobId: run.job?.id,
      severalTrials,
    }),
    [run.job?.environment, run.job?.lastError, run.job?.id, severalTrials],
  );
  const { resources, actions, isLoading, error, transcriptRead, recordedTrial, refetch } = useWorkspace(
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
  const canReadRunFolder = recordedTrial?.redacted === false && recordedTrial.trial_id === retainedTrial;
  const trialRead = useQuery({ ...trialDetailQuery(retainedTrial ?? "", identity.userId), enabled: Boolean(retainedTrial) });
  const isTeamTrial = isTeamRun(resources.transcript?.agent, trialRead.data);
  /* A finished run buried the setup panel forever ("won't allow me to
     pick anything"); New run flips back. */
  const [configuring, setConfiguring] = useState(false);
  const showRunSetup = configuring || (!trackedJobId && !activeTrial);
  const executionLanes = useExecutionLanes(identity.userId, { watchChanges: showRunSetup });
  const lanes = executionLanes.data?.lanes ?? [];
  const definitionPane = useRef<HTMLDivElement>(null);
  const gradingToolbar = useRef<HTMLDivElement>(null);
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
  useDocumentTitle(task?.name, "Task");
  const people = usePersonNames(task ? [task.org] : []);
  const taskRunRefusal = task?.canRun === false ? "You do not have permission to run this task." : null;
  const runHasError = run.job?.status === "failed" || resources.transcript?.status === "error";
  // task.toml says whether the version names its own agents; the form then holds its roster in place of the agent picker.
  const lineup = useTeamLineup({ user: identity.userId, tasks: task ? [task] : [], judge: setup, enabled: showRunSetup });
  const { judge } = lineup;
  const namesAgents = lineup.teams.length > 0 || lineup.unread.size > 0;
  const teamLanes = lanes.filter(lineup.fitsLane);
  const currentLane = lanes.find((lane) => lane.provider === sandboxProvider);
  /** Why no team can start on the lane shown, which the header's Run needs as much as the form's. */
  const teamLaneRefusal = () => {
    if (!lanes.length) return executionLanes.error?.message ?? "Checking execution lane readiness…";
    if (!teamLanes.length) return "No lane here can run this team.";
    if (!currentLane?.ready && !currentLane?.canPrepare) return currentLane?.reason ?? "Selected execution lane is unavailable.";
    return currentLane.sizesBootDisk ? bootDiskRefusal(sandboxDiskGb) : null;
  };
  const setupRefusal = namesAgents ? lineup.refusal ?? teamLaneRefusal() : targetRefusal;
  // The page opens on Docker before anyone picks a lane, so one that is down gives way to one that can start the team.
  const lane = teamLane(lineup, lanes, currentLane?.ready || currentLane?.canPrepare ? sandboxProvider : null);
  if (lane && lane !== sandboxProvider) setSandboxProvider(lane as typeof sandboxProvider);
  // The run whose open live log has a line, so its reader has a place to keep when the run fails.
  const [loggedJob, setLoggedJob] = useState<string>();
  const markLogged = useCallback(() => setLoggedJob(run.job?.id), [run.job?.id]);
  // The run whose log ended without a line, so the page opens on what it does have.
  const [emptyJob, setEmptyJob] = useState<string>();
  const markEmpty = useCallback(() => setEmptyJob(run.job?.id), [run.job?.id]);
  // The run this page saw live: its failure moves a reader to Logs. Opening a run that had failed does not.
  // Review (PR 4823, JEf27), shown invalid: guarded by `liveJob !== run.job.id` (runs at most once per live job)
  // and passes ESLint with `react-hooks/set-state-in-render` and `react-hooks/purity` enabled.
  const [liveJob, setLiveJob] = useState<string>();
  if (run.job && !sourceJobTerminal && liveJob !== run.job.id) setLiveJob(run.job.id);
  // A regrade's log is the graded run's, which another version may have named, so once it has ended its file list decides;
  // a list that could not be read keeps the tab, which says so and offers Retry.
  const regradeTrial = sourceJobTerminal && run.job?.retryOfTrialId ? retainedTrial : undefined;
  const regradeFiles = useQuery({ ...teamTracesQuery(regradeTrial ?? "", identity.userId), enabled: Boolean(regradeTrial) });
  const regradeHasLog = Boolean(regradeFiles.data && taskLogOf(regradeFiles.data) !== undefined);
  const logEmpty = !regradeHasLog && emptyJob !== undefined && emptyJob === run.job?.id;
  const hasLog = regradeFiles.data ? regradeHasLog : regradeFiles.errorUpdateCount > 0 || Boolean(task?.liveLog);
  const opensOnLog = hasLog && !logEmpty && !(runHasError && liveJob === run.job?.id);
  // The Retry control's slow read waits for a team's file list, except on a failed run that opens on Logs, which need not wait.
  const listFirst = Boolean(retainedTrial && sourceJobTerminal && isTeamTrial && (opensOnLog || !runHasError));
  const teamList = useQuery({ ...teamTracesQuery(retainedTrial ?? "", identity.userId), enabled: listFirst });
  // Fetched is answered or refused at least once, so a re-read after a failure never takes the control away.
  const retryWaits = !trialRead.isFetched || listFirst && !teamList.isFetched;
  const launch = run.start;
  /** Start a team; a refused start leaves the setup and its picks open. */
  const startTask = useCallback(async (request: RunLaunchRequest) => {
    await launch(request);
    setConfiguring(false);
  }, [launch]);
  /** Run what the form holds, from the header or the form itself. */
  const startRun = () => {
    if (taskRunRefusal) return;
    if (!namesAgents) {
      setConfiguring(false);
      start();
      return;
    }
    const [team] = lineup.launches();
    if (!team || setupRefusal) return;
    // The page already shows the submission error beside its run.
    void startTask({
      ...teamJob(team), sandbox: sandboxProvider, sandboxDiskGb,
      ...(provisioning && { sandboxProvisioningModel: provisioning }),
    }).catch(() => undefined);
  };

  // A teammate's run, opened by its link, is not the viewer's to cancel or wait for.
  const controlsRun = run.job?.submittedBy === identity.userId || capabilities.isAdmin;
  const runIsActive = controlsRun && (run.job?.status === "pending" || run.job?.status === "running");
  // What stops any start from this page, whatever the setup picks.
  const runBlocked =
    Boolean(taskRunRefusal) || runIsActive || run.isStarting || run.isResolvingTask || !run.canStart;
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

  /* One gate action exists: POST /tasks/{id}/gate queues the ladder from the
     free rung. It is offered while any rung has never run (principal,
     2026-08-26: a clean prior result makes re-running pointless, so the
     button gives way to the recorded result). */
  const runGate = actions["task.runGate"];
  const gateOfferable =
    task?.gate.some((check) => check.offerable) ?? false;

  const drawKey = `${taskId}:${activeTrial ?? ""}`;
  const [drawn, setDrawn] = useState<{ key: string; author: boolean; criteria: boolean; run: boolean }>();
  const drawnFor = drawn?.key === drawKey ? drawn : undefined;
  /** Note one workbench content module drew for this task run, resetting another run's flags. */
  const markDrawn = useCallback((slot: "author" | "criteria" | "run") => {
    setDrawn((current) => {
      const base = current?.key === drawKey ? current : { key: drawKey, author: false, criteria: false, run: false };
      return base[slot] ? base : { ...base, [slot]: true };
    });
  }, [drawKey]);
  /** Stable per-slot callbacks so each ModuleHost signals once for this task run. */
  const noteAuthorDrawn = useCallback(() => markDrawn("author"), [markDrawn]);
  const noteCriteriaDrawn = useCallback(() => markDrawn("criteria"), [markDrawn]);
  const noteRunDrawn = useCallback(() => markDrawn("run"), [markDrawn]);
  const runModuleShown = !showRunSetup && Boolean(activeTrial);
  // The `files` and `runs` sections read apart from the workspace; opened on one, the page is timed by it.
  useMarkContent(
    !error && !isLoading && !!task && openView !== "files" && openView !== "runs" &&
    Boolean(drawnFor?.author) && (!workbenchLayout.slots.criteria || Boolean(drawnFor?.criteria)) &&
    (!runModuleShown || Boolean(drawnFor?.run)),
  );

  if (error) {
    return (
      <div role="alert" className="mx-auto flex max-w-lg flex-col gap-3 p-6">
        <h1 className="text-[18px] font-semibold tracking-tight text-err">Failed to load task</h1>
        <p className="text-[13.5px] leading-relaxed text-muted">
          {error.message || "The task workspace could not be loaded."}
        </p>
        <div className="flex flex-wrap items-center gap-2 pt-1">
          {refetch ? (
            <Button type="button" onClick={refetch}>
              Retry
            </Button>
          ) : null}
          <Link href="/tasks" className={buttonVariants({ variant: "ghost" })}>
            Back to tasks
          </Link>
        </div>
      </div>
    );
  }

  if (isLoading || !task) {
    return <p className="p-4 font-mono text-[11.5px] text-faint">loading workspace…</p>;
  }

  /* One control, in the page's header and beside the live log. */
  const cancelRun = !runIsActive ? null : run.job?.cancelRequestedAt ? (
    <CancelRequested at={run.job.cancelRequestedAt} />
  ) : (
    <Button
      variant="danger"
      onClick={() => void run.cancel().catch(() => undefined)}
      disabled={run.isCancelling}
    >
      {run.isCancelling ? "Cancelling…" : "Cancel"}
    </Button>
  );

  return (
    <div className="grid h-full grid-cols-1 grid-rows-[auto_1fr_auto] min-h-0 min-w-0 overflow-clip">
      <div className="workspace-header flex min-h-[45px] shrink-0 flex-wrap items-center gap-x-2.5 gap-y-1.5 px-3.5 py-1.5">
        <span className="whitespace-nowrap text-[13px] text-muted" title={rawTitle(task.org, task.name, people.data)}><OrgSlot org={task.org} people={people.data} /></span>
        <span className="text-faint">/</span>
        <b className="whitespace-nowrap font-mono text-[12.5px] font-medium">{task.name}</b>
        {task.title && task.title !== task.name ? <span className="truncate text-[13px] text-muted" title={task.title}>{task.title}</span> : null}
        <Chip title="task version">v{task.version}</Chip>
        <StateChip state={task.state} provenance={task.provenance} />
        <ForkOriginChip origin={task.forkOrigin} />
        <ForkUpdateButton task={task} />
        {capabilities.canWrite && task.isFork && task.contributorId === identity.userId &&
          (task.visibility === "private" || task.visibility === "public_fork") ? (
            <ForkPublication key={task.id} taskId={task.id} published={task.visibility === "public_fork"} />
          ) : null}
        {task.domain ? <Chip tone="taxonomy">Domain · {task.domain}</Chip> : null}
        {task.category ? <Chip tone="taxonomy">Category · {task.category}</Chip> : null}

        <Chip title={task.digest}>{task.digest.slice(0, 13)}…</Chip>
        {showAuthorRunStatus(task.authorRunStatus) ? (
          <Chip>authored run: {task.authorRunStatus.replaceAll("_", " ")}</Chip>
        ) : null}
        <HarborChecks
          devUserId={identity.userId}
          subject={{ kind: "task", id: task.id }}
        />
        <div className="flex-1" />
        {/* Run configuration lives in the Set-up-a-run panel (principal,
            2026-08-26) -- the header shows a compact summary of the picks. */}
        {chosenTargets?.[0] ? (
          <div className="flex min-w-0 flex-wrap items-center gap-1.5">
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
            runBlocked ||
            (!namesAgents && selectedTargets.length === 0) ||
            Boolean(setupRefusal)
          }
          title={
            taskRunRefusal ??
            setupRefusal ??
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
        {cancelRun}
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
        {canForkTask(capabilities.canWrite, task.visibility, task.canRun !== false) && !ownsPrivately && !offersSubmit ? (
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
              {/* Review (PR 2565), shown invalid: the removed Skill2Env panel's revalidate button
                  called an endpoint that answers 409 unless `skill2env.enabled`, which no deployment
                  sets, so an edited generated version could not run before this removal either. */}
              {run.job && sourceJobTerminal ? <TaskSuggestions jobId={run.job.id} taskId={taskId} /> : null}
              <ModuleHost
                key={`${taskId}:author`}
                layout={workbenchLayout}
                slot="author"
                resources={resources}
                actions={actions}
                capabilities={definitionCapabilities}
                onModuleDrawn={noteAuthorDrawn}
              />
              {task.tags?.length ? (
                <details className="px-3 pb-3">
                  <summary className="cursor-pointer text-xs text-muted hover:text-accent">
                    Task metadata · {task.tags.length} {task.tags.length === 1 ? "tag" : "tags"}
                  </summary>
                  <div className="mt-2 flex flex-wrap gap-1">
                    {task.tags.map((tag) => <Chip key={tag} tone="taxonomy">{tag}</Chip>)}
                  </div>
                </details>
              ) : null}
            </TaskPageSection>
            {workbenchLayout.slots.criteria ? (
              <TaskPageSection id="criteria" label="Criteria" root={definitionPane} focused={openView === "criteria"}>
                <ModuleHost
                  key={`${taskId}:criteria`}
                  layout={workbenchLayout}
                  slot="criteria"
                  resources={resources}
                  actions={actions}
                  capabilities={definitionCapabilities}
                  onModuleDrawn={noteCriteriaDrawn}
                />
              </TaskPageSection>
            ) : null}
            <TaskPageSection id="environment" label="Environment" root={definitionPane} focused={openView === "environment"}>
              <TaskEnvironment task={task} />
            </TaskPageSection>
            {/* Keyed by the address so a new `?file=` reopens Files at that file and scrolls to it. */}
            <TaskPageSection key={`${task.id}:${initialFile ?? ""}`} id="files" label="Files" root={definitionPane} lazy focused={openView === "files"}>
              <TaskFiles task={task} devUserId={identity.userId} initialFile={initialFile} marks={openView === "files"} />
            </TaskPageSection>
            <TaskPageSection id="runs" label="Runs" root={definitionPane} lazy focused={openView === "runs"}>
              <TaskRunsSection task={task} devUserId={identity.userId} scrollRoot={definitionPane} marks={openView === "runs"} />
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
              <AnalyzeControl target={{ kind: "jobs", jobIds: [run.job.id] }} launchable={controlsRun} />
            </div>
          ) : null}
          <div className="flex min-h-0 flex-1 flex-col min-w-0 overflow-clip">
          {!showRunSetup && trackedJobId && !activeTrial ? (
            <ExactRunPending
              lanes={lanes}
              jobId={trackedJobId}
              job={run.job ?? undefined}
              loading={run.isReentering}
              error={run.unavailableReason}
            />
          ) : !showRunSetup && activeTrial ? (
            <TranscriptReadContext.Provider value={transcriptRead}>
            <ModuleHost
              key={run.job?.id}
              reopenKey={`${runHasError}:${logEmpty}:${hasLog}`}
              initialTabId={opensOnLog ? "wb-live-log" : runHasError ? "wb-logs" : undefined}
              layout={workbenchLayout}
              slot="run"
              resources={resources}
              additionalTabs={run.job ? [
                ...(hasLog ? [{
                  id: "wb-live-log",
                  title: sourceJobTerminal ? "Combined log" : "Live log",
                  staysOpen: loggedJob === run.job.id,
                  content: (
                    <LiveLog
                      key={regradeTrial}
                      trialId={activeTrial}
                      devUserId={identity.userId}
                      running={!sourceJobTerminal}
                      cancel={cancelRun}
                      onText={markLogged}
                      onEmpty={markEmpty}
                    />
                  ),
                }] : []),
                ...(retainedTrial ? [{
                  id: "wb-outputs",
                  title: "Outputs",
                  content: (
                    <WorkbenchOutputsTab
                      trialId={retainedTrial}
                      devUserId={identity.userId}
                      canReadRunFolder={canReadRunFolder}
                      agentPhaseFolder={resources.transcript?.trialId === retainedTrial &&
                        shouldOfferAgentPhaseFolder(true, resources.transcript)}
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
              below={retainedTrial && isTeamTrial ? {
                "wb-transcript": (
                  <TeamTranscripts
                    key={retainedTrial}
                    trialId={retainedTrial}
                    devUserId={identity.userId}
                    runStatus={resources.transcript?.status}
                    capabilities={capabilities}
                  />
                ),
              } : undefined}
              actions={actions}
              capabilities={capabilities}
              className="min-h-0 flex-1"
              onModuleDrawn={noteRunDrawn}
              missingResourceFallback={(missing) => (
                <RunDataPending missing={missing} trialId={retainedTrial} userId={identity.userId} transcriptRead={transcriptRead} jobError={run.job?.lastError} />
              )}
              toolbar={
                <div ref={gradingToolbar} className="flex min-w-0 max-w-full flex-wrap items-center gap-1.5 [&>*]:max-w-full">
                  {/* Only a stored trial names the agent and model of a run whose stream is its log. */}
                  {task.liveLog && !retainedTrial ? null : (
                    <EntityChip
                      kind="agent"
                      value={resources.transcript?.agent ?? "unknown agent"}
                    />
                  )}
                  {task.liveLog && !retainedTrial || resources.transcript?.model === null ? null : (
                    <EntityChip
                      kind="model"
                      value={resources.transcript?.model ?? "unknown model"}
                    />
                  )}
                  {retainedTrial && sourceJobTerminal && !retryWaits ? (
                    <TrialGradingRetryControl
                      trialId={retainedTrial}
                      devUserId={identity.userId}
                      renderJudgePicker={/** Mount the picker and its refusal in the workbench panel. */ ({ picker, onEscape, refusal }) => (
                        <WorkbenchJudgePanel toolbar={gradingToolbar} onEscape={onEscape}>
                          {picker}
                          {refusal ? <p role="status" className="px-3 pb-3 text-xs text-err"><CreditRefusalText text={refusal} /></p> : null}
                        </WorkbenchJudgePanel>
                      )}
                    />
                  ) : null}
                </div>
              }
            />
            </TranscriptReadContext.Provider>
          ) : (
              <EmptyRun
                alert={namesAgents ? null : <TeamReadError lineup={lineup} />}
                team={namesAgents ? {
                  agent: <TeamLineup lineup={lineup} user={identity.userId} endpoints={endpoints} />,
                  settings: <TeamNames lineup={lineup} />,
                  judge: lineup.judgeDefaults,
                  notices: lineup.notices,
                } : undefined}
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
                heldAgentModels={heldAgentModels}
                devUserId={identity.userId}
                credentials={vaultCredentials}
                endpoints={endpoints}
                sandboxProvider={sandboxProvider}
                onPickSandbox={setSandboxProvider}
                sandboxDiskGb={sandboxDiskGb}
                onPickSandboxDiskGb={setSandboxDiskGb}
                provisioning={provisioning}
                onPickProvisioning={setProvisioning}
                lanes={teamLanes.length ? teamLanes : lanes}
                lanesLoading={executionLanes.isPending}
                lanesError={executionLanes.error}
                readinessRecheck={{
                  disabled: executionLanes.isFetching,
                  onRecheck: /** Refresh the lane verdicts from the saved-task setup form. */ () => void executionLanes.refetch(),
                }}
                judgeCredentialId={judge.judgeCredentialId}
                onPickJudgeCredential={setJudgeCredentialId}
                judgeBackend={judge.judgeBackend}
                onPickJudgeBackend={judge.pickJudgeBackend}
                judgeModel={judgeModel}
                onPickJudgeModel={pickJudgeModel}
                judgeEffort={judgeEffort}
                onPickJudgeEffort={setJudgeEffort}
                judgeChoices={judge.judgeChoices}
                judgeSources={judge.judgeSources}
                judgeCatalogLoading={judgeCatalogLoading}
                judgeCatalogError={judgeCatalogError}
                onRetryJudgeCatalog={() => void retryJudgeCatalog()}
                judgeCredentialsLoading={judgeCredentialsLoading}
                judgeCredentialsError={judgeCredentialsError}
                onRetryJudgeCredentials={() => void retryJudgeCredentials()}
                onRun={startRun}
                disabled={
                  runBlocked ||
                  (!namesAgents && selectedTargets.length === 0) ||
                  Boolean(setupRefusal)
                }
                status={run.isReentering ? "pending" : run.job?.status}
                jobError={run.job?.lastError ?? null}
                unavailableReason={taskRunRefusal ?? setupRefusal ?? run.unavailableReason}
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

      <GatePanel
        checks={task.gate}
        outcome={task.gateOutcome ?? null}
        canRun={task.canRunGate === true && gateOfferable && runGate !== undefined}
        onRunGate={runGate}
        runError={run.error?.message ?? null}
      />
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

// Review finding (688mID) shown invalid: the workbench owns this panel's
// toolbar anchor, workspace portal and focus. The repo sets no file-size limit.
/** Keep the anchored picker scrollable within the viewport when the run pane clips. */
function WorkbenchJudgePanel({ toolbar, onEscape, children }: {
  toolbar: RefObject<HTMLDivElement | null>;
  onEscape: () => void;
  children: ReactNode;
}) {
  const panel = useRef<HTMLDivElement>(null);
  useRestoreFocus();
  useLayoutEffect(/** Track the toolbar's bounds and viewport while the panel is open. */ () => {
    const anchor = toolbar.current;
    const element = panel.current;
    if (!anchor || !element) return;
    /** Align below the toolbar while reserving room to scroll on a short screen. */
    const place = () => {
      const box = anchor.getBoundingClientRect();
      const { clientWidth, clientHeight } = document.documentElement;
      const margin = 8;
      // Review finding (6878If) shown invalid. This layout bound matches the shared
      // JudgePicker width. Scrolling keeps every option and control reachable.
      const width = Math.min(box.width, 560, clientWidth - 2 * margin);
      const left = Math.max(margin, Math.min(box.right - width, clientWidth - width - margin));
      const top = Math.max(margin, Math.min(box.bottom + 4, clientHeight / 2));
      Object.assign(element.style, {
        top: `${top}px`, left: `${left}px`, width: `${width}px`,
        maxHeight: `${clientHeight - top - margin}px`,
      });
    };
    place();
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(place);
    observer?.observe(anchor);
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    return /** Release the placement listeners when the picker closes. */ () => {
      observer?.disconnect();
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
    };
  }, [toolbar]);
  useEffect(/** Start keyboard navigation inside the open panel. */ () => {
    panel.current?.focus({ preventScroll: true });
  }, []);
  const workspace = document.querySelector("[data-docs-workspace]");
  if (!workspace) return null;
  return createPortal(
    <div
      ref={panel}
      aria-label="Grading judge panel"
      role="region"
      tabIndex={-1}
      className="fixed z-20 overflow-y-auto rounded-[var(--radius)] border border-border bg-panel shadow-lg"
      onKeyDown={/** Close on Escape without also dismissing an enclosing surface. */ (event) => {
        if (event.key !== "Escape") return;
        event.stopPropagation();
        onEscape();
      }}
    >
      {children}
    </div>,
    workspace,
  );
}

/** List retained outputs and offer the folder when the selected trial authorizes it. */
export function WorkbenchOutputsTab({
  trialId,
  devUserId,
  canReadRunFolder,
  agentPhaseFolder = false,
}: {
  trialId: string;
  devUserId: string;
  /** The current detail explicitly authorizes the viewer's folder access. */
  canReadRunFolder: boolean;
  agentPhaseFolder?: boolean;
}) {
  const traces = useQuery({
    queryKey: tracesQueryKey(trialId, devUserId),
    queryFn: () => fetchTrialTraces(trialId),
  });

  if (traces.isPending) return <OutputsReadPending />;
  if (traces.isError) {
    return <OutputsReadError error={traces.error} onRetry={() => void traces.refetch()} />;
  }
  const hasOutputs = listsOutputs(traces.data);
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
      {canReadRunFolder ? (
        <>
          <RunFolder trialId={trialId} devUserId={devUserId} defaultShown />
          {agentPhaseFolder ? (
            <RunFolder trialId={trialId} devUserId={devUserId} phase="agent" />
          ) : null}
        </>
      ) : null}
    </>
  );
}

/** Display retained Harbor dimensions when no aggregate grade was reported. A failed re-read keeps them,
 *  except after a 403 or 404, which drops the cached rows first (`dropRefusedRows`). */
function RetainedHarborVerifier({ trialId, userId }: { trialId: string; userId?: string }) {
  const queryClient = useQueryClient();
  const verifier = useQuery(trialVerifierQuery(queryClient, trialId, userId));
  if (verifier.isError && !verifier.data) {
    return (
      <p role="alert" className="p-3 text-xs text-err">
        Unable to load Harbor rewards: {verifier.error.message}{" "}
        <button type="button" className="text-accent underline" onClick={() => void verifier.refetch()}>Retry</button>
      </p>
    );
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
export function RunDataPending({ missing, trialId, userId, transcriptRead, jobError }: {
  missing: readonly string[]; trialId?: string; userId?: string; transcriptRead?: TranscriptReadState;
  /** Why the job failed, which a transcript shows when there is one. */
  jobError?: string;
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
      {jobError && missing.includes("transcript") ? <p role="alert" className="mt-3 text-[12px] text-err">{jobError}</p> : null}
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

/* Per-check tone. `not_run` is muted rather than warning-coloured: a rung
   nobody has asked has told us nothing, and painting it amber made every
   imported task read as broken (ticket 135). `info` is never a verdict. */
const GATE_TONE: Record<GateCheck["status"], { text: string; dot: string }> = {
  pass: { text: "text-ok", dot: "bg-ok" },
  fail: { text: "text-err", dot: "bg-err" },
  void: { text: "text-warn", dot: "bg-warn" },
  running: { text: "text-accent", dot: "bg-accent pulse-dot" },
  not_run: { text: "text-faint", dot: "bg-faint" },
};

const GATE_STATUS_WORD: Record<GateCheck["status"], string> = {
  pass: "passed",
  fail: "failed",
  void: "void",
  running: "running",
  not_run: "not run",
};

export function GateIndicator({ check }: { check: GateCheck }) {
  const tone = GATE_TONE[check.status];
  const title = [
    check.kind === "info" ? null : GATE_STATUS_WORD[check.status],
    check.detail,
  ]
    .filter(Boolean)
    .join(" — ");

  return (
    <span
      className={cn(
        "flex items-center gap-1.5",
        check.kind === "info" ? "text-faint" : tone.text,
      )}
      title={title || undefined}
      data-check={check.id}
      data-status={check.status}
    >
      <span
        className={cn(
          "h-1.5 w-1.5 rounded-full",
          check.kind === "info" ? "bg-faint" : tone.dot,
        )}
      />
      {check.label}
    </span>
  );
}

/* The server's own reading, in its own vocabulary. Kept as a footnote rather
   than the headline (ticket 135 ruling 12): a task many people run with many
   models is not summarised by one verdict, but the derived field is still the
   thing Submit is gated on, so it is shown rather than hidden. */
const GATE_OUTCOME_WORDS: Record<string, string> = {
  passing: "server outcome: passing",
  not_run: "server outcome: gate not finished",
  nop_positive: "server outcome: nop scored above zero",
  oracle_below_one: "server outcome: oracle scored below one",
  checks_failed: "server outcome: a check is unsatisfied",
  void: "server outcome: void — a rung could not answer",
};

export function GatePanel({
  checks,
  outcome,
  canRun,
  onRunGate,
  runError,
}: {
  checks: readonly GateCheck[];
  outcome: string | null;
  canRun: boolean;
  onRunGate?: () => Promise<void>;
  runError: string | null;
}) {
  /* Which rungs the button would actually run, named on the button itself so
     pressing it is not a guess about what gets spent. */
  const offered = checks
    .filter((check) => check.offerable)
    .map((check) => check.id)
    .join(" → ");
  /* Keyed to the offered set it was queued FOR — success changes the set
     and the flag derives false (plain boolean never reset; PR 102). */
  const [queuedFor, setQueuedFor] = useState<string | null>(null);
  const queued = queuedFor === offered;
  const setQueued = (value: boolean) => setQueuedFor(value ? offered : null);
  const [gateError, setGateError] = useState<string | null>(null);
  const [reportOpen, setReportOpen] = useState(false);
  const qualityCheck = checks.find(
    (check) => check.id === "check" && check.trialId && check.report,
  );

  return (
    <footer className="relative flex h-[33px] shrink-0 items-center gap-3.5 border-t border-border bg-panel px-3 font-mono text-[11px] text-faint">
      {checks.map((check) => (
        <GateIndicator key={check.id} check={check} />
      ))}
      {canRun && offered ? (
        <Button
          variant="ghost"
          onClick={() => {
            if (!onRunGate) return;
            setGateError(null);
            setQueued(true);
            onRunGate().catch((cause: unknown) => {
              setQueued(false);
              setGateError(
                cause instanceof Error ? cause.message : "Gate run failed to queue",
              );
            });
          }}
          disabled={queued}
        >
          {queued ? "Gate queued…" : `Run ${offered}`}
        </Button>
      ) : null}
      {qualityCheck?.report ? (
        <Button
          variant="ghost"
          onClick={() => setReportOpen((open) => !open)}
          title={`${qualityCheck.report?.criteria.length ?? 0} criteria · ${qualityCheck.report?.agent ?? "quality check"} · ${displayModelName(qualityCheck.report?.model) ?? "unknown model"}`}
        >
          View task quality report
        </Button>
      ) : null}
      {reportOpen && qualityCheck?.report ? (
        <section
          role="dialog"
          aria-label="Task quality report"
          className="absolute bottom-full right-3 z-20 mb-2 max-h-[60vh] w-[min(620px,calc(100vw-24px))] overflow-auto rounded border border-border bg-panel p-3 text-text shadow-xl"
        >
          <div className="mb-2 flex items-center justify-between gap-3">
            <strong>Task quality report</strong>
            <span>{qualityCheck.report.agent} · {displayModelName(qualityCheck.report.model)}</span>
          </div>
          <div className="space-y-2">
            {qualityCheck.report.criteria.map((criterion) => (
              <article key={criterion.id} className="rounded border border-border p-2">
                <div className="flex justify-between gap-3 text-text">
                  <span>{criterion.id}</span>
                  <span>{criterion.outcome.replace("_", " ")}</span>
                </div>
                <p className="mt-1 whitespace-pre-wrap text-muted">
                  {criterion.explanation ?? "No explanation retained."}
                </p>
              </article>
            ))}
          </div>
        </section>
      ) : null}
      {gateError ? (
        <span role="alert" className="text-err">
          <CreditRefusalText text={gateError} />
        </span>
      ) : null}
      <div className="flex-1" />
      {runError ? <span className="text-err"><CreditRefusalText text={runError} /></span> : null}
      <span title="Derived from the per-check facts by the server.">
        {outcome ? (GATE_OUTCOME_WORDS[outcome] ?? `server outcome: ${outcome}`) : "no gate row yet"}
      </span>
    </footer>
  );
}
