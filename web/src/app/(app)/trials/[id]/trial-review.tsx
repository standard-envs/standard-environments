"use client";

// This module comment runs past two lines because it records SPEC §6.4's screen description
// and ticket 137.3's rule that a missing grade, transcript or stream never blanks the page.
/**
 * Trial review (SPEC §6.4 screen 2).
 *
 * The evidence that composition works: this page shares zero rendering code
 * with the workbench and reuses the same modules. The only difference is
 * `trialReviewLayout` — collapsed thinking rows and per-step tokens on, density
 * dense, ground-truth capture on, score animation off, criteria filtered to judge rubrics.
 *
 * **Nothing here wipes the page for missing data** (ticket 137.3). An ungraded
 * trial, an unstarted transcript, and a dropped stream socket each used to
 * blank the whole view through `useWorkspace.error` — the reader lost the
 * transcript they came for because the *grade* was absent. Absence is now
 * per-panel: each region says what it does not have and the rest renders.
 */

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { useRouter } from "next/navigation";
import { Fragment, useCallback, useMemo, useRef, useState } from "react";

import { TranscriptReadContext } from "@/data/prepared-display-hooks";
import { TranscriptReadStatus } from "@/components/transcript-read-status";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { EntityChip } from "@/components/ui/entity-chip";
import { AnalyzeControl } from "@/components/analyze-control";
import { DownloadTrace } from "@/components/download-trace";
import { StoredLog } from "@/components/live-log";
import { TeamTranscripts } from "@/components/team-transcripts";
import { TraceBody } from "@/components/trace-body";
import { TrialAnalysisControl } from "@/components/trial-analysis-control";
import { TrialGradingRetryControl } from "@/components/trial-grading-retry-control";
import { TrialGradings } from "@/components/trial-gradings";
import { TrialHumanPreference } from "@/components/trial-human-preference";
import { TrialTeam } from "@/components/trial-team";
import {
  RunFolder,
  shouldOfferAgentPhaseFolder,
  shouldOfferRunFolder,
} from "@/components/run-folder";
import { OutputLinkBoundary, OutputsReadError, OutputsReadPending, TrialOutputs } from "@/components/trial-outputs";
import { TASK_ID } from "@/data/fixtures";
import { fetchJob, isApiTrialId } from "@/data/client";
import { referenceFailureMeaning } from "@/data/failure-reasons";
import {
  queryKeys,
  useTrialAssociation,
  useWorkspace,
} from "@/data/hooks";
import { trialReviewLayout } from "@/data/layouts";
import {
  AGENT_MESSAGE_KINDS,
  fetchTrialTraces,
  taskLogOf,
  tracesQueryKey,
  type TrialTrace,
} from "@/data/trial-stream";
import { TERMINAL_JOB_STATUSES } from "@/lib/job-status";
import { useIdentity } from "@/lib/identity";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { retainedCostLabel } from "@/lib/retained-metrics";
import { seatOfTrace } from "@/lib/team-run";
import { useZeroSeatScores } from "@/lib/zero-seat-scores";
import { ModuleHost } from "@/modules/host";
import { PaneResizer, usePaneShare } from "@/components/pane-resizer";

/** The trial page's column floors, which its grid reads as `--pane-floor-left` and `-right`. */
const TRIAL_PANE_FLOORS = { left: 360, right: 380 };
import type { ModuleCapabilities } from "@/modules/types";
import type { Transcript } from "@/contracts";
import { trialDetailQuery } from "@/data/trial-detail-query";
import { useWorkbenchNavigation } from "@/lib/workbench-navigation";
import { trialVerifierQuery } from "@/data/trial-verifier-query";

const TRAJECTORY = "agent/trajectory.json";

/** The seat trace an imported roster names: `agent/<seat>/trajectory.json`. */
function seatTrace(seat: string): string {
  return `agent/${seat}/trajectory.json`;
}

/** Points an import recorded, shown only when both numbers exist. */
function importedPoints(earned: number | null, available: number | null): string | null {
  return earned !== null && available !== null ? `${earned} / ${available}` : null;
}

export {
  shouldOfferAgentPhaseFolder,
  shouldOfferRunFolder,
  TrialAnalysisControl,
  TrialGradingRetryControl,
};

export function shouldOfferTrialAnalysis(
  apiTrial: boolean,
  transcript: Transcript | undefined,
): transcript is Transcript {
  return Boolean(
    apiTrial && transcript?.status === "complete" && transcript.canAnalyze !== false,
  );
}

/** Keep shared run reports readable while reserving launches for its owner or an operator. */
export function TrialRunAnalyze({ trialId, devUserId }: { trialId: string; devUserId: string }) {
  const { capabilities } = useIdentity();
  const links = useTrialAssociation(trialId, devUserId, true);
  const jobId = links.data?.readableJobId ?? null;
  const runKey = queryKeys.job(jobId ?? "", devUserId);
  const run = useQuery({
    queryKey: runKey,
    queryFn: () => fetchJob(jobId as string),
    enabled: Boolean(jobId),
  });
  // A live run re-reads when its job changes; a run never read (404) waits on nothing.
  useLiveSubjects([run.data && !TERMINAL_JOB_STATUSES.has(run.data.status) && liveSubject.job(jobId)], runKey);
  return jobId && TERMINAL_JOB_STATUSES.has(run.data?.status ?? "") ? (
    <AnalyzeControl docsTarget="trial-analyze" target={{ kind: "jobs", jobIds: [jobId] }} launchable={run.data?.submittedBy === devUserId || capabilities.isAdmin} />
  ) : null;
}

/** Present trial identity, retained evidence and grading without conflating access. */
export function TrialReview({ trialId }: { trialId: string }) {
  const queryClient = useQueryClient();
  const router = useRouter();
  const { capabilities, identity } = useIdentity();
  const apiTrial = isApiTrialId(trialId);
  const association = useTrialAssociation(trialId, identity.userId, apiTrial);
  const associatedTaskId = apiTrial ? association.data?.taskId ?? undefined : TASK_ID;
  const detailQuery = trialDetailQuery(trialId, identity.userId);
  const detail = useQuery({ ...detailQuery, enabled: apiTrial });
  const { open, notice } = useWorkbenchNavigation(detailQuery.queryKey, detail.refetch, apiTrial);
  const taskTarget = apiTrial
    ? (detail.isSuccess && detail.fetchStatus === "idle" ? detail.data.navigation_task_id : null)
    : TASK_ID;
  /** Recheck the trial's exact task before either task action. */
  const openTask = useCallback((suffix = "") => {
    if (!apiTrial) router.push(`/tasks/${TASK_ID}${suffix}`);
    else if (taskTarget) {
      void open((read) => read.navigation_task_id ? `/tasks/${read.navigation_task_id}${suffix}` : null);
    }
  }, [apiTrial, open, router, taskTarget]);
  const paneRow = useRef<HTMLDivElement>(null);
  const panes = usePaneShare("ge.trial-pane-share", TRIAL_PANE_FLOORS);

  const intents = useMemo(
    () => ({
      openTrial: (id: string) => router.push(`/trials/${id}`),
      openCriterion: (criterionId: string) => openTask(`?criterion=${encodeURIComponent(criterionId)}`),
    }),
    [openTask, router],
  );

  const { resources, actions, isLoading, error, transcriptRead } = useWorkspace(
    apiTrial ? undefined : TASK_ID,
    trialId,
    intents,
    identity.userId,
  );

  /* The verifier's verdict, for a trial the platform actually ran. Absent for
     preview trials, which have no server row to read. */
  const verifier = useQuery({
    ...trialVerifierQuery(queryClient, trialId, identity.userId),
    enabled: apiTrial,
  });
  /* "you see all traces available in the run" (principal, round 2). */
  const traces = useQuery({
    queryKey: tracesQueryKey(trialId, identity.userId, false),
    queryFn: () => fetchTrialTraces(trialId, { outputs: false }),
    enabled: apiTrial,
  });
  /* The API reads an archive whole to name its files (STA-1602), so only the outputs wait for it. */
  const outputs = useQuery({
    queryKey: tracesQueryKey(trialId, identity.userId),
    queryFn: () => fetchTrialTraces(trialId),
    enabled: apiTrial,
  });

  const seatScores = useZeroSeatScores(trialId, apiTrial && Boolean(detail.data?.team_members.length));

  const [drawn, setDrawn] = useState<{ trialId: string; transcript: boolean; verifier: boolean; grading: boolean }>();
  const drawnFor = drawn?.trialId === trialId ? drawn : undefined;
  /** Note that one content module has drawn for this trial, resetting an earlier trial's flags. */
  const markDrawn = useCallback((slot: "transcript" | "verifier" | "grading") => {
    setDrawn((current) => {
      const base = current?.trialId === trialId ? current : { trialId, transcript: false, verifier: false, grading: false };
      return base[slot] ? base : { ...base, [slot]: true };
    });
  }, [trialId]);
  /** Stable per-slot callbacks so each ModuleHost signals once for the current trial. */
  const noteTranscriptDrawn = useCallback(() => markDrawn("transcript"), [markDrawn]);
  const noteVerifierDrawn = useCallback(() => markDrawn("verifier"), [markDrawn]);
  const noteGradingDrawn = useCallback(() => markDrawn("grading"), [markDrawn]);

  // Only a task that will not load leaves nothing to render around. Every other failure
  // is an absent panel, below, and a failed re-read keeps the page it already loaded.
  // Review finding (a lost trial stays on the page) shown invalid: `dropRefusedRows` clears
  // `association.data` on a 403 or 404, so that error shows here.
  const loadError = error ?? (association.data ? null : association.error);
  const transcript = resources.transcript;
  const verifierData = verifier.data ?? null;
  const transcriptDrawn = !transcript || Boolean(drawnFor?.transcript);
  const verdictDrawn = !apiTrial || !verifierData || Boolean(drawnFor?.verifier);
  const gradingDrawn = apiTrial || Boolean(drawnFor?.grading);
  // The page's content is its header, the transcript's first steps (or that there are none) and the verdict.
  // Review finding (a failed verdict read sends nothing) shown invalid: a failed read is
  // timed only where what it had read stays drawn.
  useMarkContent(
    !loadError && !isLoading && !(apiTrial && association.isPending) &&
    !transcriptRead?.isPending && (!transcriptRead?.error || Boolean(resources.transcript?.steps.length)) &&
    transcriptDrawn && verdictDrawn && gradingDrawn &&
    (!apiTrial || queryView(verifier, { keepsData: true }) === "content"),
  );
  if (loadError) {
    return (
      <p className="p-4 font-mono text-[12px] text-err">
        Failed to load trial: {loadError.message}
      </p>
    );
  }
  if (isLoading || (apiTrial && association.isPending)) {
    return <p className="p-4 font-mono text-[11.5px] text-faint">loading trial…</p>;
  }
  const log = taskLogOf(traces.data);
  const hasSeats = traces.data?.some((row) => seatOfTrace(row.name)) ?? false;
  /** A verifier refusal that blames the task's own reference solution says what that means. */
  const referenceMeaning = referenceFailureMeaning(
    verifierData?.attemptFailure?.message,
    verifierData?.attemptFailure?.phase,
    verifierData?.attemptFailure?.code,
  );

  return (
    <div className="grid h-full grid-cols-1 grid-rows-[auto_auto_1fr] min-h-0 min-w-0 overflow-clip">
      <div className="workspace-header flex min-h-[64px] shrink-0 flex-wrap items-center gap-x-3 gap-y-2 px-3.5 py-2">
        <TrialIdentity key={trialId} trialId={trialId} taskName={transcript?.taskName} />
        {/* The header renders from whatever exists. A trial whose transcript
            has not started yet is a real state, not a load failure. */}
        <Chip
          tone={
            transcript === undefined
              ? "neutral"
              : transcript.status === "complete"
                ? "ok"
                : transcript.status === "error"
                  ? "err"
                  : "accent"
          }
        >
          {transcript?.status ?? "queued"}
        </Chip>
        {transcript ? (
          <>
            <EntityChip kind="agent" value={transcript.agent} />
            {transcript.model ? <EntityChip kind="model" value={transcript.model} /> : null}
          </>
        ) : null}
        {transcript ? <Chip tone="cost">{retainedCostLabel(transcript.costUsd, transcript.retainedMetrics)}</Chip> : null}
        {detail.data?.imported?.label ? (
          <Chip tone="neutral">{detail.data.imported.label}</Chip>
        ) : null}
        {detail.data?.imported && importedPoints(detail.data.imported.earned, detail.data.imported.available) ? (
          <Chip tone="accent">{importedPoints(detail.data.imported.earned, detail.data.imported.available)}</Chip>
        ) : null}
        {detail.data?.imported?.sourceTrialId ? (
          <a
            href={`/trials/${detail.data.imported.sourceTrialId}`}
            className="font-mono text-[11.5px] text-accent"
          >
            original trial
          </a>
        ) : null}
        {verifier.data?.scoreReason === "no_answer" ? (
          <Chip
            tone="warn"
            title={verifier.data?.noAnswerCounts
              ? "The agent worked but wrote no final answer, so the verifier scored it 0 without judging."
              : "The agent produced no final output; the verifier scored 0 without judging."}
          >
            no answer
          </Chip>
        ) : null}
        {verifier.data?.scoreReason === "refusal" ? <Chip tone="warn">refusal</Chip> : null}
        {verifierData?.attemptFailure ? (
          <Chip
            tone="err"
            title={verifierData.attemptFailure.message ?? verifierData.attemptFailure.code}
          >
            {verifierData.attemptFailure.phase ?? "attempt"} failed · {verifierData.attemptFailure.code}
          </Chip>
        ) : null}
        {referenceMeaning ? (
          <span
            className="max-w-[44rem] truncate font-mono text-[10.5px] text-err"
            title={referenceMeaning}
          >
            {referenceMeaning}
          </span>
        ) : null}
        <div className="flex-1" />
        {apiTrial ? (
          <TrialGradingRetryControl
            trialId={trialId}
            devUserId={identity.userId}
          />
        ) : null}
        {shouldOfferTrialAnalysis(apiTrial, transcript) ? (
          <TrialAnalysisControl
            panelTargetId="harbor-analysis-panel"
            trialId={trialId}
            devUserId={identity.userId}
            agent={transcript.agent}
            model={transcript.model}
          />
        ) : null}
        {apiTrial ? <TrialRunAnalyze trialId={trialId} devUserId={identity.userId} /> : null}
        {apiTrial && traces.data?.some((row) => row.name === TRAJECTORY) ? (
          <DownloadTrace
            trialId={trialId}
            name={TRAJECTORY}
            label="Download trajectory"
            title="Download the recorded trajectory as ATIF JSON."
          />
        ) : null}
        {notice && <span role="alert" className="text-err">{notice}</span>}
        {taskTarget ? (
          <Button
            variant="ghost"
            onClick={() => openTask()}
          >
            Open task ↗
          </Button>
        ) : null}
      </div>

      <div id="harbor-analysis-panel" className="max-h-[60vh] overflow-auto" />
      <div
        ref={paneRow}
        style={panes.style}
        className="grid min-h-0 grid-cols-1 min-w-0 overflow-x-auto lg:grid-cols-[minmax(var(--pane-floor-left),var(--pane-left,1fr))_1px_minmax(var(--pane-floor-right),1fr)]"
      >
        <OutputLinkBoundary
          className="min-h-0 overflow-auto"
          docsTarget="trial-transcript"
          rows={outputs.data}
        >
          {transcript ? (
            <TranscriptReadContext.Provider value={transcriptRead}>
            <ModuleHost
              key={`${trialId}:transcript`}
              layout={trialReviewLayout}
              slot="transcript"
              resources={resources}
              actions={actions}
              capabilities={capabilities}
              onModuleDrawn={noteTranscriptDrawn}
            />
            </TranscriptReadContext.Provider>
          ) : transcriptRead?.isPending || transcriptRead?.error ? (
            <TranscriptReadStatus state={transcriptRead} />
          ) : (
            <Absent
              title="No transcript yet"
              detail="This trial has not produced a timeline. It is queued, or its recorded trajectory was never written."
            />
          )}
          {apiTrial ? (
            <>
              <TrialTeam
                trialId={trialId}
                devUserId={identity.userId}
                members={detail.data?.team_members ?? []}
                scores={seatScores}
                errors={detail.data?.ending?.seatErrors ?? {}}
                canReadFolder={shouldOfferRunFolder(apiTrial, transcript)}
                /* Review finding shown invalid: "agent" is the agent machine's folder of this trial's own job,
                   where the seats and the hub wrote (`trial_artifacts.agent_phase_source`). */
                phase={transcript?.agentPhaseFolder ? "agent" : undefined}
              />
              {log ? (
                <div className="border-t border-border">
                  <h3 className="section-label px-3 py-2.5">combined log</h3>
                  <div className="h-[50vh]">
                    <StoredLog trialId={trialId} devUserId={identity.userId} name={log.name} />
                  </div>
                </div>
              ) : null}
              {hasSeats ? (
                <section aria-label="Transcripts" className="border-t border-border">
                  <h3 className="section-label px-3 py-2.5">transcripts</h3>
                  <TeamTranscripts
                    trialId={trialId}
                    devUserId={identity.userId}
                    runStatus={transcript?.status}
                    capabilities={capabilities}
                    autoSelect={false}
                  />
                </section>
              ) : null}
              <Traces
                trialId={trialId}
                devUserId={identity.userId}
                rows={traces.data?.filter(
                  (row) =>
                    row.kind !== "output-archive" && row.kind !== "output-file" &&
                    row.kind !== "task-log" && !seatOfTrace(row.name),
                )}
                shownAbove={hasSeats || log !== undefined}
                missingSeats={traces.data
                  ? Object.keys(detail.data?.imported?.seats ?? {}).filter(
                      (seat) => !traces.data.some((row) => seatOfTrace(row.name)?.seat === seat),
                    )
                  : []}
                isPending={traces.isPending}
                error={traces.data ? null : traces.error}
                onRetry={() => void traces.refetch()}
                transcript={transcript}
                capabilities={capabilities}
              />
              {outputs.isPending ? (
                <OutputsReadPending />
              ) : outputs.error && !outputs.data ? (
                <OutputsReadError error={outputs.error} onRetry={() => void outputs.refetch()} />
              ) : (
                <TrialOutputs
                  trialId={trialId}
                  devUserId={identity.userId}
                  rows={outputs.data}
                />
              )}
              {/* The folder is the submitter's and an admin's only (PR 445 C5). */}
              {shouldOfferRunFolder(apiTrial, transcript) ? (
                <RunFolder trialId={trialId} devUserId={identity.userId} />
              ) : null}
              {shouldOfferAgentPhaseFolder(apiTrial, transcript) ? (
                <RunFolder trialId={trialId} devUserId={identity.userId} phase="agent" />
              ) : null}
            </>
          ) : null}
        </OutputLinkBoundary>
        <PaneResizer
          rowRef={paneRow}
          share={panes.share}
          onShare={panes.setShare}
          label="Resize the transcript and grading panes"
          floors={TRIAL_PANE_FLOORS}
        />
        <div className="min-h-0 overflow-auto border-t border-border lg:border-t-0" data-docs-target="trial-grades" tabIndex={-1}>
          {apiTrial ? (
            <>
              {verifierData ? (
                <>
                  <ModuleHost
                    key={`${trialId}:verifier`}
                    layout={trialReviewLayout}
                    slot="verifier"
                    // `validityGate` is null on purpose: `showGate` is false in
                    // this layout, and the gate is a fact about the task version
                    // rather than about this trial.
                    resources={{ ...resources, verifier: verifierData, validityGate: null }}
                    actions={actions}
                    capabilities={capabilities}
                    onModuleDrawn={noteVerifierDrawn}
                  />
                  <TrialGradings trialId={trialId} devUserId={identity.userId} />
                </>
              ) : verifier.isError ? (
                // A failed read says so: "Not graded" is left to a read that answered with no verdict.
                <p role="alert" className="m-3 text-xs text-err">
                  Unable to load Harbor rewards: {verifier.error.message}{" "}
                  <button type="button" className="text-accent underline" onClick={() => void verifier.refetch()}>Retry</button>
                </p>
              ) : (
                <Absent
                  title={verifier.isPending ? "Loading verdict…" : "Not graded"}
                  detail={
                    verifier.isPending
                      ? "Reading this trial's rewards."
                      : "No verifier result was recorded for this trial. The trajectory above is still the run that happened."
                  }
                />
              )}
              {/* People's decisions stand apart from the grader's: an unreadable verdict hides none. */}
              <TrialHumanPreference
                trialId={trialId}
                role={detail.data?.human_preference?.machine_result_role}
                reviewEnabled={detail.data?.human_preference?.review_enabled}
                taskId={associatedTaskId ?? null}
                taskName={transcript?.taskName ?? null}
                devUserId={identity.userId}
              />
            </>
          ) : (
            <ModuleHost
              key={`${trialId}:grading`}
              layout={trialReviewLayout}
              slot="grading"
              resources={resources}
              actions={actions}
              capabilities={capabilities}
              className="h-full"
              onModuleDrawn={noteGradingDrawn}
            />
          )}
        </div>
      </div>
    </div>
  );
}

/** Show the task identity and a copyable trial reference without hiding long names. */
export function TrialIdentity({ trialId, taskName }: { trialId: string; taskName?: string | null }) {
  const [copyState, setCopyState] = useState<"idle" | "copied" | "failed">("idle");
  return (
    <div className="min-w-0 max-w-full basis-80">
      <h1 className="break-words text-base font-semibold text-text">{taskName || "Trial"}</h1>
      <div className="flex flex-wrap items-center gap-x-2 text-xs text-muted">
        <span className="break-all font-mono">{trialId}</span>
        <button type="button" className="text-accent underline underline-offset-2" onClick={async () => {
          try {
            await navigator.clipboard.writeText(trialId);
            setCopyState("copied");
          } catch {
            setCopyState("failed");
          }
        }}>Copy trial ID</button>
        <span role="status">{copyState === "copied" ? "Copied" : copyState === "failed" ? "Could not copy; select the ID above." : ""}</span>
      </div>
    </div>
  );
}

function Absent({ title, detail }: { title: string; detail: string }) {
  return (
    <div className="m-3 rounded-[var(--radius)] border border-border-soft bg-panel p-3.5">
      <div className="text-[12.5px] font-medium text-muted">{title}</div>
      <p className="mt-1 text-[12px] leading-relaxed text-faint">{detail}</p>
    </div>
  );
}

/* ── traces ───────────────────────────────────────────────────────────── */

const KIND_LABEL: Record<TrialTrace["kind"], string> = {
  "agent-transcript": "raw agent output",
  "agent-trajectory": "recorded trajectory",
  "analysis-report": "analysis report",
  "harbor-log": "harbor process log",
  "reward-details": "verifier detail",
  "output-archive": "retained output archive",
  "output-file": "retained output",
  "task-log": "combined log",
};

/** What a cut row shows: an agent trace loads whole; a retained output its head, any other file its tail. */
function previewLabel(row: TrialTrace): string {
  if (!row.truncated || AGENT_MESSAGE_KINDS.has(row.kind)) return "";
  return row.kind === "output-file" ? " · first 4 MiB" : " · last 4 MiB";
}

/**
 * Every file the run left on disk, clickable.
 *
 * The list is what exists, not what should exist: an ungraded trial has no
 * `reward-details.json` and simply has one fewer row. Content arrives already
 * scrubbed; the server serves each trace whole, which is why the pane can
 * print it verbatim.
 */
export function Traces({
  trialId,
  devUserId,
  rows,
  missingSeats = [],
  shownAbove = false,
  isPending,
  error,
  onRetry,
  transcript,
  capabilities,
}: {
  trialId: string;
  devUserId: string;
  rows: readonly TrialTrace[] | undefined;
  /** Seats the import recorded whose `agent/<seat>/trajectory.json` is absent. */
  missingSeats?: readonly string[];
  /** The page shows the run's log or its agents' transcripts, so an empty list says nothing. */
  shownAbove?: boolean;
  isPending: boolean;
  /** Why the list could not be read, when no earlier read of it is shown. */
  error?: Error | null;
  onRetry?: () => void;
  transcript: Transcript | undefined;
  capabilities: ModuleCapabilities;
}) {
  const [open, setOpen] = useState<string | null>(null);
  const none = (!rows || rows.length === 0) && missingSeats.length === 0;
  // Review finding (this hides a failed read), shown invalid: `error` is set only with nothing
  // read, when no log or transcript is known, so `shownAbove` is false. A failed re-read keeps
  // everything the page had read, here as in every section.
  if (shownAbove && none) return null;

  return (
    <section className="border-t border-border">
      <h3 className="section-label px-3 py-2.5">traces</h3>
      {isPending ? (
        <p className="px-3 pb-3 font-mono text-[11.5px] text-faint">loading traces…</p>
      ) : error ? (
        // A failed read says so: "no readable files" is left to a read that answered with none.
        // Review finding (Retry shows nothing) shown invalid: with nothing read, a refetch goes
        // back to pending, so "loading traces…" stands until it answers.
        <p role="alert" className="px-3 pb-3 text-xs text-err">
          Failed to load traces: {error.message}{" "}
          <button type="button" className="text-accent underline" onClick={onRetry}>Retry</button>
        </p>
      ) : none ? (
        <p className="px-3 pb-3 text-[12px] text-faint">
          This run left no readable files, or they have been cleaned up.
        </p>
      ) : (
        <Fragment>
        {missingSeats.map((seat) => (
          <div key={seat} className="flex items-baseline gap-2.5 border-t border-border-soft px-3 py-2">
            <span className="min-w-0 flex-1 break-all font-mono text-[12px]">{seatTrace(seat)}</span>
            <span className="shrink-0 font-mono text-[10.5px] text-warn">trace missing</span>
          </div>
        ))}
        {(rows ?? []).map((row) => (
          <div key={row.name} className="border-t border-border-soft">
            <div className="flex items-baseline gap-2.5 px-3 hover:bg-elev">
              <button
                type="button"
                aria-expanded={open === row.name}
                onClick={() =>
                  setOpen((current) => (current === row.name ? null : row.name))
                }
                className="flex min-w-0 flex-1 items-baseline gap-2.5 py-2 text-left"
              >
                <span className="min-w-0 flex-1 break-all font-mono text-[12px]">{row.name}</span>
                <span className="shrink-0 font-mono text-[10.5px] text-muted">
                  {KIND_LABEL[row.kind]} · {formatBytes(row.sizeBytes)}
                  {previewLabel(row)}
                </span>
              </button>
              <DownloadTrace
                trialId={trialId}
                name={row.name}
                label="download"
              />
            </div>
            {open === row.name ? (
              <TraceBody trialId={trialId} devUserId={devUserId} row={row} runStatus={transcript?.status}>
                {(parsedTranscript) => (
                  <div className="mx-3 mb-2.5 overflow-hidden rounded-[var(--radius)] border border-border bg-panel">
                    <ModuleHost
                      layout={trialReviewLayout}
                      slot="transcript"
                      resources={{ transcript: parsedTranscript }}
                      actions={{}}
                      capabilities={capabilities}
                    />
                  </div>
                )}
              </TraceBody>
            ) : null}
          </div>
        ))}
        </Fragment>
      )}
    </section>
  );
}

function formatBytes(value: number): string {
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${Math.round(value / 1024)} KB`;
  return `${(value / (1024 * 1024)).toFixed(1)} MB`;
}
