"use client";

/**
 * Trial review (SPEC §6.4 screen 2).
 *
 * The evidence that composition works: this page shares zero rendering code
 * with the workbench and reuses the same modules. The only difference is
 * `trialReviewLayout` — thinking steps hidden, density dense, ground-truth
 * capture on, score animation off, criteria filtered to judge rubrics.
 *
 * **Nothing here wipes the page for missing data** (ticket 137.3). An ungraded
 * trial, an unstarted transcript, and a dropped stream socket each used to
 * blank the whole view through `useWorkspace.error` — the reader lost the
 * transcript they came for because the *grade* was absent. Absence is now
 * per-panel: each region says what it does not have and the rest renders.
 */

import { useQuery } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { type ReactNode, useEffect, useMemo, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { EntityChip } from "@/components/ui/entity-chip";
import { JudgeControls, useJudgeSetup } from "@/components/run-setup";
import { TrialAnalysisControl } from "@/components/trial-analysis-control";
import { TrialGradingRetryControl } from "@/components/trial-grading-retry-control";
import { OutputLinkBoundary, TrialOutputs } from "@/components/trial-outputs";
import { TASK_ID } from "@/data/fixtures";
import {
  fetchJob,
  isApiTrialId,
  type JudgeSourceCatalog,
  type PlatformJobStatus,
} from "@/data/client";
import {
  queryKeys,
  transcriptFromAtif,
  useTrialAssociation,
  useWorkspace,
} from "@/data/hooks";
import { trialReviewLayout } from "@/data/layouts";
import {
  judgeConfigurationRefusal,
  judgeSelectionEnvironment,
} from "@/data/run-setup";
import {
  fetchTrialTrace,
  fetchTrialRetryState,
  type GradingRetryRequest,
  JUDGE_FAILURE_CODES,
  fetchTrialTraceDownload,
  fetchTrialTraces,
  fetchTrialVerifier,
  parseRecordedTrajectoryText,
  retryTrialGrading,
  type TrialAttemptFailure,
  type TrialTrace,
} from "@/data/trial-stream";
import { saveBlob } from "@/lib/download";
import { useIdentity } from "@/lib/identity";
import { cn, formatUsd } from "@/lib/utils";
import { ModuleHost } from "@/modules/host";
import type { ModuleCapabilities } from "@/modules/types";
import type { Transcript } from "@/contracts";

const TRAJECTORY = "agent/trajectory.json";

export { TrialAnalysisControl, TrialGradingRetryControl };

export function shouldOfferTrialAnalysis(
  apiTrial: boolean,
  transcript: Transcript | undefined,
): transcript is Transcript {
  return Boolean(
    apiTrial && transcript?.status === "complete" && transcript.canAnalyze !== false,
  );
}

const NO_JUDGE_HINT =
  "this run had no judge; a judge-graded task stays unscored unless you change the judge";
const SELF_HOSTED_HINT =
  "the self-hosted judge of this run cannot be switched on a regrade; launch a new run";

/** One line of guidance in the 45px header: clipped, full text in the tooltip. */
function HeaderNote({ tone, text }: { tone: "faint" | "err"; text: string }) {
  return (
    <span
      className={cn(
        "block max-w-[28rem] truncate font-mono text-[10.5px]",
        tone === "err" ? "text-err" : "text-faint",
      )}
      title={text}
    >
      {text}
    </span>
  );
}

function isActiveStatus(status: PlatformJobStatus | null | undefined): boolean {
  return status === "pending" || status === "running";
}

/** One line in the 45px header: the failure text is clipped, full in the tooltip. */
function FailureNote({
  failure,
  children,
}: {
  failure: TrialAttemptFailure;
  children: ReactNode;
}) {
  const text = failure.message ?? failure.code;
  return (
    <span
      className="inline-flex min-w-0 max-w-[28rem] items-baseline gap-1 font-mono text-[10.5px] text-warn"
      title={text}
    >
      <span className="truncate">{text}</span>
      <span className="shrink-0">· {children}</span>
    </span>
  );
}

export function TrialGradingRetryControl({
  trialId,
  devUserId,
}: {
  trialId: string;
  devUserId: string;
}) {
  const queryClient = useQueryClient();
  const [pickingJudge, setPickingJudge] = useState(false);
  const state = useQuery({
    queryKey: ["trial", trialId, "grading-retry", devUserId],
    queryFn: () => fetchTrialRetryState(trialId),
  });
  const replacementJobId = state.data?.replacementJobId ?? null;
  const stateStatus = state.data?.replacementStatus ?? null;
  // Refetch-on-focus is off app-wide, so an active replacement is polled; the
  // poll reads the small job row, not the trial detail (Codex PR 395 r6).
  const replacementJob = useQuery({
    queryKey: queryKeys.job(replacementJobId ?? "", devUserId),
    queryFn: () => fetchJob(replacementJobId ?? ""),
    enabled: replacementJobId !== null && isActiveStatus(stateStatus),
    refetchInterval: (query) => {
      const status = query.state.data?.status;
      return status === undefined || isActiveStatus(status) ? 1500 : false;
    },
  });
  const replacementStatus =
    replacementJob.data?.id === replacementJobId
      ? replacementJob.data.status
      : stateStatus;
  const active = isActiveStatus(replacementStatus);
  // The job whose finish still owes a trial-wide refresh: set when a retry is
  // queued or seen active, cleared once its terminal state has been consumed.
  const watched = useRef<string | null>(null);
  const retry = useMutation({
    mutationFn: (request: GradingRetryRequest) =>
      retryTrialGrading(trialId, request),
    onSuccess: async (jobId) => {
      setPickingJudge(false);
      watched.current = jobId;
      await queryClient.invalidateQueries({
        queryKey: ["trial", trialId, "grading-retry", devUserId],
      });
    },
  });
  useEffect(() => {
    if (replacementJobId === null) return;
    if (active) {
      watched.current = replacementJobId;
      return;
    }
    if (watched.current !== replacementJobId) return;
    // The replacement just finished: the verifier, traces and outputs it
    // rewrote are stale until re-read (covers the retry-state key too).
    watched.current = null;
    void queryClient.invalidateQueries({ queryKey: ["trial", trialId] });
  }, [active, queryClient, replacementJobId, trialId]);

  if (state.isError) {
    return (
      <span className="font-mono text-[10.5px] text-err">
        {state.error.message}
      </span>
    );
  }
  if (!state.data) return null;
  const { attemptFailure, judgeSwitchable, sourceJudge } = state.data;
  const replacement = replacementJobId ? (
    <Link href={`/runs?q=${encodeURIComponent(replacementJobId)}`} className="inline-flex">
      <Chip tone={active ? "accent" : replacementStatus === "succeeded" ? "ok" : "err"}>
        {active ? "retrying grading" : `grading retry ${replacementStatus ?? "unknown"}`}
      </Chip>
    </Link>
  ) : null;
  if (!state.data.retryable) {
    // Any retained trial is regradable (2026-09-15); a reason here is a real
    // gap (no evidence, task changed, replacement active), so show it.
    return (
      <>
        {replacement}
        {state.data.reason && !active ? (
          <span className="font-mono text-[10.5px] text-faint" title={state.data.reason}>
            grading retry unavailable
          </span>
        ) : null}
      </>
    );
  }
  // Only a judge-named failure is cured by another judge; a non-retryable
  // verifier failure of any other kind (a task image that will not build)
  // repeats under every judge, so it is shown but does not steer to the picker.
  const verifierFailed =
    attemptFailure?.phase === "verifier" && !attemptFailure.retryable;
  const repeats = verifierFailed && JUDGE_FAILURE_CODES.has(attemptFailure.code);
  return (
    <>
      {replacement}
      {repeats ? (
        <FailureNote failure={attemptFailure}>
          retrying with the same judge will fail again
        </FailureNote>
      ) : verifierFailed ? (
        <FailureNote failure={attemptFailure}>
          not a judge problem; a regrade repeats it until the task is fixed
        </FailureNote>
      ) : sourceJudge === null ? (
        // A deterministic verifier regrades fine without a judge; a
        // judge-graded task finishes unscored again, so say which risk applies.
        <HeaderNote tone="faint" text={NO_JUDGE_HINT} />
      ) : null}
      {repeats ? null : (
        <Button disabled={retry.isPending} onClick={() => retry.mutate({})}>
          {retry.isPending ? "Retrying…" : "Retry grading"}
        </Button>
      )}
      {judgeSwitchable ? (
        <span className="relative inline-flex">
          <Button
            variant="ghost"
            disabled={retry.isPending}
            aria-expanded={pickingJudge}
            onClick={() => setPickingJudge((open) => !open)}
          >
            Change judge
          </Button>
          {pickingJudge ? (
            <JudgeRegradePicker
              devUserId={devUserId}
              pending={retry.isPending}
              onSubmit={(request) => retry.mutate(request)}
              onCancel={() => setPickingJudge(false)}
            />
          ) : null}
        </span>
      ) : repeats ? (
        <HeaderNote tone="faint" text={SELF_HOSTED_HINT} />
      ) : null}
      {retry.error ? <HeaderNote tone="err" text={retry.error.message} /> : null}
    </>
  );
}

/** Judges a grader-only regrade can reach: everything but a credentialless
 *  self-hosted route, which needs a gateway route the regrade only clones. */
export function regradeCanReachJudge(source: JudgeSourceCatalog): boolean {
  return source.judgeSelector !== "provider_route" || source.credentialRequired;
}

/** The launcher's judge picker, mounted only while a regrade is being
 *  configured so a trial view does not fetch the vault and catalog by default. */
function JudgeRegradePicker({
  devUserId,
  pending,
  onSubmit,
  onCancel,
}: {
  devUserId: string;
  pending: boolean;
  onSubmit: (request: GradingRetryRequest) => void;
  onCancel: () => void;
}) {
  const judge = useJudgeSetup(devUserId);
  // A regrade clones the source's gateway route and cannot build one, so a
  // credentialless self-hosted judge is never a valid pick here (Codex, PR 395 r2).
  const regradeSources = useMemo(
    () => judge.judgeSources.filter(regradeCanReachJudge),
    [judge.judgeSources],
  );
  const refusal =
    judge.judgeCatalogRefusal ??
    judgeConfigurationRefusal(
      regradeSources,
      judge.judgeBackend,
      judge.judgeModel,
      judge.judgeEffort,
      judge.judgeCredentialId,
    );
  // Anchored below the header row: the trial header is a fixed 45px strip
  // inside an overflow-hidden grid, so an inline picker would be clipped.
  return (
    <div
      className="absolute right-0 top-full z-20 mt-1 grid w-[min(92vw,560px)] gap-2 rounded-[var(--radius)] border border-border bg-panel p-3 shadow-lg"
      role="group"
      aria-label="Regrade judge"
    >
      <JudgeControls
        judgeCredentialId={judge.judgeCredentialId}
        onPickJudgeCredential={judge.setJudgeCredentialId}
        judgeBackend={judge.judgeBackend}
        onPickJudgeBackend={judge.pickJudgeBackend}
        judgeModel={judge.judgeModel}
        onPickJudgeModel={judge.pickJudgeModel}
        judgeEffort={judge.judgeEffort}
        onPickJudgeEffort={judge.setJudgeEffort}
        judgeChoices={judge.judgeChoices}
        judgeSources={regradeSources}
        judgeCatalogLoading={judge.judgeCatalogLoading}
        judgeCatalogError={judge.judgeCatalogError}
        onRetryJudgeCatalog={() => void judge.retryJudgeCatalog()}
        judgeCredentialsLoading={judge.judgeCredentialsLoading}
        judgeCredentialsError={judge.judgeCredentialsError}
        onRetryJudgeCredentials={() => void judge.retryJudgeCredentials()}
        disabled={pending}
      />
      {refusal ? (
        <span className="font-mono text-[10.5px] text-faint">{refusal}</span>
      ) : null}
      <Button
        disabled={pending || !judge.judgeBackend || Boolean(refusal)}
        onClick={() =>
          onSubmit({
            judgeCredentialId: judge.judgeCredentialId || undefined,
            env: judgeSelectionEnvironment(
              regradeSources,
              judge.judgeBackend,
              judge.judgeModel,
              judge.judgeEffort,
            ),
          })
        }
      >
        {pending ? "Retrying…" : "Regrade with this judge"}
      </Button>
      <Button variant="ghost" disabled={pending} onClick={onCancel}>
        Cancel
      </Button>
    </div>
  );
}


export function TrialReview({ trialId }: { trialId: string }) {
  const router = useRouter();
  const { capabilities, identity } = useIdentity();
  const apiTrial = isApiTrialId(trialId);
  const association = useTrialAssociation(trialId, identity.userId, apiTrial);
  const associatedTaskId = apiTrial ? association.data ?? undefined : TASK_ID;

  const intents = useMemo(
    () => ({
      openTrial: (id: string) => router.push(`/trials/${id}`),
      openCriterion: (criterionId: string) =>
        associatedTaskId &&
        router.push(`/tasks/${associatedTaskId}?criterion=${criterionId}`),
    }),
    [associatedTaskId, router],
  );

  const { resources, actions, isLoading, error } = useWorkspace(
    apiTrial ? undefined : TASK_ID,
    trialId,
    intents,
    identity.userId,
  );

  /* The verifier's verdict, for a trial the platform actually ran. Absent for
     preview trials, which have no server row to read. */
  const verifier = useQuery({
    queryKey: ["trial", trialId, "verifier", identity.userId],
    queryFn: () => fetchTrialVerifier(trialId),
    enabled: apiTrial,
  });

  /* "you see all traces available in the run" (principal, round 2). */
  const traces = useQuery({
    queryKey: ["trial", trialId, "traces", identity.userId],
    queryFn: () => fetchTrialTraces(trialId),
    enabled: apiTrial,
  });

  // Only a task that will not load leaves nothing to render around. Every
  // other failure is an absent panel, below.
  const loadError = error ?? association.error;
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

  const transcript = resources.transcript;
  const verifierData = verifier.data ?? null;

  return (
    <div className="grid h-full grid-rows-[auto_1fr] overflow-hidden">
      <div className="workspace-header flex h-[45px] shrink-0 items-center gap-2.5 px-3.5">
        <span className="text-[13px] text-muted">trial</span>
        <span className="text-faint">/</span>
        <b className="font-mono text-[12.5px] font-medium">{trialId}</b>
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
            <EntityChip kind="model" value={transcript.model} />
          </>
        ) : null}
        {transcript ? <Chip tone="cost">{formatUsd(transcript.costUsd)}</Chip> : null}
        {verifier.data?.scoreReason === "no_answer" ? (
          <Chip tone="warn" title="The agent produced no final output; the verifier scored 0 without judging.">
            no answer
          </Chip>
        ) : null}
        {verifierData?.attemptFailure ? (
          <Chip
            tone="err"
            title={verifierData.attemptFailure.message ?? verifierData.attemptFailure.code}
          >
            {verifierData.attemptFailure.phase} failed · {verifierData.attemptFailure.code}
          </Chip>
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
            trialId={trialId}
            devUserId={identity.userId}
            agent={transcript.agent}
            model={transcript.model}
          />
        ) : null}
        {apiTrial && traces.data?.some((row) => row.name === TRAJECTORY) ? (
          <DownloadTrace
            trialId={trialId}
            name={TRAJECTORY}
            label="Download ATIF"
            title="Downloads the recorded trajectory as run. This is not the generated analysis report."
          />
        ) : null}
        {capabilities.canReview ? (
          <Chip tone="accent">can_review</Chip>
        ) : (
          <Chip tone="warn">ground truth locked</Chip>
        )}
        {associatedTaskId ? (
          <Button
            variant="ghost"
            onClick={() => router.push(`/tasks/${associatedTaskId}`)}
          >
            Open task ↗
          </Button>
        ) : null}
      </div>

      <div className="grid min-h-0 grid-cols-1 overflow-hidden lg:grid-cols-[minmax(360px,1fr)_1px_minmax(380px,1fr)]">
        <OutputLinkBoundary
          className="min-h-0 overflow-auto"
          rows={traces.data}
        >
          {transcript ? (
            <ModuleHost
              layout={trialReviewLayout}
              slot="transcript"
              resources={resources}
              actions={actions}
              capabilities={capabilities}
            />
          ) : (
            <Absent
              title="No transcript yet"
              detail="This trial has not produced a timeline. It is queued, or its recorded trajectory was never written."
            />
          )}
          {apiTrial ? (
            <>
              <Traces
                trialId={trialId}
                devUserId={identity.userId}
                rows={traces.data?.filter(
                  (row) =>
                    row.kind !== "output-archive" && row.kind !== "output-file",
                )}
                isPending={traces.isPending}
                transcript={transcript}
                capabilities={capabilities}
              />
              <TrialOutputs
                trialId={trialId}
                devUserId={identity.userId}
                rows={traces.data}
              />
            </>
          ) : null}
        </OutputLinkBoundary>
        <div className="hidden bg-border lg:block" />
        <div className="min-h-0 overflow-auto border-t border-border lg:border-t-0">
          {apiTrial ? (
            verifierData ? (
              <ModuleHost
                layout={trialReviewLayout}
                slot="verifier"
                // `validityGate` is null on purpose: `showGate` is false in
                // this layout, and the gate is a fact about the task version
                // rather than about this trial.
                resources={{ ...resources, verifier: verifierData, validityGate: null }}
                actions={actions}
                capabilities={capabilities}
              />
            ) : (
              <Absent
                title={verifier.isPending ? "Loading verdict…" : "Not graded"}
                detail={
                  verifier.isPending
                    ? "Reading this trial's rewards."
                    : "No verifier result was recorded for this trial. The trajectory above is still the run that happened."
                }
              />
            )
          ) : (
            <ModuleHost
              layout={trialReviewLayout}
              slot="grading"
              resources={resources}
              actions={actions}
              capabilities={capabilities}
              className="h-full"
            />
          )}
        </div>
      </div>
    </div>
  );
}

/** Fetch the whole scrubbed artifact with the caller's identity, then save it. */
function DownloadTrace({
  trialId,
  name,
  label,
  title,
}: {
  trialId: string;
  name: string;
  label: string;
  title?: string;
}) {
  const [state, setState] = useState<"idle" | "busy" | "failed">("idle");

  return (
    <button
      type="button"
      title={title}
      disabled={state === "busy"}
      onClick={async () => {
        setState("busy");
        try {
          const file = await fetchTrialTraceDownload(trialId, name);
          saveBlob(file.filename, file.blob);
          setState("idle");
        } catch {
          setState("failed");
        }
      }}
      className={cn(
        "shrink-0 font-mono text-[10.5px] uppercase tracking-wide",
        state === "failed" ? "text-err" : "text-faint hover:text-muted",
      )}
    >
      {state === "busy" ? "downloading…" : state === "failed" ? "download failed" : label}
    </button>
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
  "harbor-log": "harbor process log",
  "reward-details": "verifier detail",
  "output-archive": "retained output archive",
  "output-file": "retained output",
};

/**
 * Every file the run left on disk, clickable.
 *
 * The list is what exists, not what should exist: an ungraded trial has no
 * `reward-details.json` and simply has one fewer row. Content arrives already
 * scrubbed and already bounded — the server serves the tail of anything too
 * large and says so, which is why the pane can print it verbatim.
 */
export function Traces({
  trialId,
  devUserId,
  rows,
  isPending,
  transcript,
  capabilities,
}: {
  trialId: string;
  devUserId: string;
  rows: readonly TrialTrace[] | undefined;
  isPending: boolean;
  transcript: Transcript | undefined;
  capabilities: ModuleCapabilities;
}) {
  const [open, setOpen] = useState<string | null>(null);
  const content = useQuery({
    queryKey: ["trial", trialId, "trace", open, devUserId],
    queryFn: () => fetchTrialTrace(trialId, open as string),
    enabled: open !== null,
  });
  const parsedTranscript = useMemo(() => {
    if (!content.data || content.data.truncated) return null;
    const trajectory = parseRecordedTrajectoryText(content.data.text);
    if (!trajectory) return null;
    const status =
      transcript?.status === "queued"
        ? "running"
        : (transcript?.status ?? "complete");
    return transcriptFromAtif(trialId, trajectory, status);
  }, [content.data, transcript, trialId]);

  return (
    <section className="border-t border-border">
      <h3 className="section-label px-3 py-2.5">traces</h3>
      {isPending ? (
        <p className="px-3 pb-3 font-mono text-[11.5px] text-faint">loading traces…</p>
      ) : !rows || rows.length === 0 ? (
        <p className="px-3 pb-3 text-[12px] text-faint">
          This run left no readable files, or they have been cleaned up.
        </p>
      ) : (
        rows.map((row) => (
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
                <span className="min-w-0 flex-1 font-mono text-[12px]">{row.name}</span>
                <span className="shrink-0 font-mono text-[10.5px] text-muted">
                  {KIND_LABEL[row.kind]} · {formatBytes(row.sizeBytes)}
                  {row.truncated ? " · tail only" : ""}
                </span>
              </button>
              {/* Per-artifact, because the tail the pane shows is not the file:
                  only the download serves the whole thing. */}
              <DownloadTrace
                trialId={trialId}
                name={row.name}
                label="download"
              />
            </div>
            {open === row.name && parsedTranscript ? (
              <div className="mx-3 mb-2.5 overflow-hidden rounded-[var(--radius)] border border-border bg-panel">
                <ModuleHost
                  layout={trialReviewLayout}
                  slot="transcript"
                  resources={{ transcript: parsedTranscript }}
                  actions={{}}
                  capabilities={capabilities}
                />
              </div>
            ) : open === row.name ? (
              <pre className="mx-3 mb-2.5 max-h-[50vh] overflow-auto whitespace-pre-wrap break-words rounded-[var(--radius)] border border-border bg-panel px-3 py-2.5 font-mono text-[11px] leading-[1.55] text-muted">
                {content.isPending
                  ? "loading…"
                  : content.error
                    ? `Failed to read ${row.name}: ${(content.error as Error).message}`
                    : (content.data?.text ?? "This file is no longer on disk.")}
              </pre>
            ) : null}
          </div>
        ))
      )}
    </section>
  );
}

function formatBytes(value: number): string {
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${Math.round(value / 1024)} KB`;
  return `${(value / (1024 * 1024)).toFixed(1)} MB`;
}
