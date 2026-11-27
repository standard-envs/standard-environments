"use client";

/**
 * The grading-retry control shared by the trial page and the workbench:
 * one live follow of the replacement job, one refresh rule, one judge picker.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import Link from "next/link";
import { type ReactNode, type RefObject, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import { Button, buttonVariants } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { JudgeControls, LaneReadinessRecheck, useJudgeSetup } from "@/components/run-setup";
import {
  fetchJob,
  isActiveStatus,
} from "@/data/client";
import { queryKeys } from "@/data/hooks";
import {
  latestVersionKey,
  RerunHttpError,
  rerunRunGroup,
  runGroupSource,
  sourceHref,
  type LatestVersionKey,
  type RunGroup,
} from "@/data/run-groups-client";
import { useExecutionLanes } from "@/data/run-groups-hooks";
import { invalidateTrialDetail, trialDetailQuery } from "@/data/trial-detail-query";
import {
  judgeConfigurationRefusal,
  judgeSelectionEnvironment,
} from "@/data/run-setup";
import {
  fetchTrialRetryState,
  type GradingRetryRequest,
  JUDGE_FAILURE_CODES,
  type LatestVersionRerun,
  retryTrialGrading,
  type TrialAttemptFailure,
} from "@/data/trial-stream";
import { useRestoreFocus } from "@/lib/modal-focus";
import { cn } from "@/lib/utils";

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
  judgePickerToolbar,
}: {
  trialId: string;
  devUserId: string;
  judgePickerToolbar?: RefObject<HTMLDivElement | null>;
}) {
  const queryClient = useQueryClient();
  const [pickingJudge, setPickingJudge] = useState(false);
  // "" keeps the run's own lane; a lane is admitted as a fresh run's would be.
  const [pickedLane, setPickedLane] = useState("");
  const state = useQuery({
    queryKey: ["trial", trialId, "grading-retry", devUserId],
    queryFn: async () => {
      const detail = await queryClient.fetchQuery(trialDetailQuery(trialId, devUserId));
      return fetchTrialRetryState(trialId, detail);
    },
  });
  const replacementJobId = state.data?.replacementJobId ?? null;
  const stateStatus = state.data?.replacementStatus ?? null;
  // An active replacement re-reads the small job row when that job changes, not the
  // trial detail (Codex PR 395 r6).
  const replacementKey = queryKeys.job(replacementJobId ?? "", devUserId);
  const replacementJob = useQuery({
    queryKey: replacementKey,
    queryFn: () => fetchJob(replacementJobId ?? ""),
    enabled: replacementJobId !== null && isActiveStatus(stateStatus),
  });
  const replacementMoving = replacementJobId !== null && isActiveStatus(stateStatus)
    && (replacementJob.data?.status === undefined || isActiveStatus(replacementJob.data.status));
  useLiveSubjects([replacementMoving && liveSubject.job(replacementJobId)], replacementKey);
  const replacementStatus =
    replacementJob.data?.id === replacementJobId
      ? replacementJob.data.status
      : stateStatus;
  const active = isActiveStatus(replacementStatus);
  // Readiness probes the daemon and Batch, so only a regradable trial asks (Codex).
  const executionLanes = useExecutionLanes(devUserId, { enabled: state.data?.retryable === true });
  const lanes = executionLanes.data?.lanes ?? [];
  const selectedLane = lanes.find((lane) => lane.provider === pickedLane);
  const blockedLane = pickedLane !== "" && (executionLanes.isFetching
    || executionLanes.isError || !(selectedLane?.ready || selectedLane?.canPrepare));
  // The job whose finish still owes a trial-wide refresh: set when a retry is
  // queued or seen active, cleared once its terminal state has been consumed.
  const watched = useRef<string | null>(null);
  const retry = useMutation({
    mutationFn: (request: GradingRetryRequest) =>
      retryTrialGrading(trialId, request),
    onSuccess: async (jobId) => {
      setPickingJudge(false);
      watched.current = jobId;
      await invalidateTrialDetail(queryClient, trialId, devUserId, "retry");
    },
  });
  /** Keep the explicit lane selection and submit only while it can accept a regrade. */
  function submitRetry(request: GradingRetryRequest = {}) {
    if (blockedLane || retry.isPending) return;
    retry.mutate({ ...request, environment: pickedLane || undefined });
  }
  // A no-output trial's one-task rerun; the kept key replays a lost response.
  const latestIntents = useRef<Record<string, LatestVersionKey>>({});
  const [latestPendingTrials, setLatestPendingTrials] = useState<
    Record<string, boolean>
  >({});
  const [latestOutcomes, setLatestOutcomes] = useState<
    Record<string, { done?: RunGroup; error?: Error }>
  >({});
  const latestVersion = useMutation({
    /** Record the target before the request so a failure stays on its trial. */
    mutationFn: ({
      offer,
      trialId: target,
    }: {
      offer: LatestVersionRerun;
      trialId: string;
    }) => {
      setLatestPendingTrials((pending) => ({ ...pending, [target]: true }));
      const key = latestVersionKey(latestIntents.current[target], [offer.taskId]);
      latestIntents.current[target] = key;
      return rerunRunGroup(offer.groupId, key.key, "newer_versions", offer.taskId);
    },
    /** Show the run and hold the button until the refresh drops its offer. */
    onSuccess: async (group, { trialId: target }) => {
      setLatestOutcomes((outcomes) => ({
        ...outcomes,
        [target]: { done: group },
      }));
      // Keep the button disabled until the refresh removes the now-held offer.
      await Promise.all([
        invalidateTrialDetail(queryClient, target, devUserId),
        queryClient.invalidateQueries({ queryKey: ["runs"] }),
      ]);
      delete latestIntents.current[target];
      setLatestPendingTrials((pending) => {
        const next = { ...pending };
        delete next[target];
        return next;
      });
    },
    /** Refresh a definite refusal; an ambiguous failure keeps its replay key. */
    onError: async (error, { trialId: target }) => {
      setLatestOutcomes((outcomes) => ({
        ...outcomes,
        [target]: { error },
      }));
      // A refused launch leaves the version open; an ambiguous failure may have
      // started it, so keep the same-key button for a replay.
      if (error instanceof RerunHttpError && error.status < 500) {
        await invalidateTrialDetail(queryClient, target, devUserId);
      }
      setLatestPendingTrials((pending) => {
        const next = { ...pending };
        delete next[target];
        return next;
      });
    },
  });
  const latestDone = latestOutcomes[trialId]?.done ?? null;
  const latestError = latestOutcomes[trialId]?.error ?? null;
  const latestPending = latestPendingTrials[trialId] === true;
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
    void invalidateTrialDetail(queryClient, trialId, devUserId);
  }, [active, queryClient, replacementJobId, trialId, devUserId]);

  if (state.isError) {
    // Refetch-on-focus is off app-wide, so a failed first read needs a hand
    // (Codex PR 396 late review): the message plus a way to ask again.
    return (
      <>
        <HeaderNote tone="err" text={state.error.message} />
        <Button
          variant="ghost"
          disabled={state.isFetching}
          onClick={() => void state.refetch()}
        >
          Retry
        </Button>
      </>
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
    const offer = state.data.latestVersionRerun;
    // No agent output: the offer runs this trial's task alone, and a finished press
    // keeps its notice; a stale offer is refused by the API rather than launching.
    if (offer || latestDone || latestError) {
      return (
        <>
          {replacement}
          {offer ? (
            <>
              <Button
                disabled={latestPending}
                onClick={() => latestVersion.mutate({ offer, trialId })}
              >
                {latestPending ? "Starting…" : "Use latest version"}
              </Button>
              <HeaderNote
                tone="faint"
                text={`this trial's task has a newer version (v${offer.version}); runs it as a new run on that version`}
              />
            </>
          ) : null}
          {latestDone ? (
            <span
              role="status"
              aria-label="Use latest version result"
              className="flex flex-wrap items-center gap-2 text-ok"
            >
              Started a new run on this trial&apos;s newer version.
              <Link
                href={`${sourceHref(runGroupSource(latestDone))}?view=runs&group=${latestDone.groupId}`}
                className={buttonVariants({ size: "sm" })}
              >
                Open the new run
              </Link>
            </span>
          ) : null}
          {latestError ? (
            <span role="alert" className="text-err">
              {latestError.message}
            </span>
          ) : null}
        </>
      );
    }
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
  const latest = state.data.taskVersions.find((row) => row.isDefault);
  const verifierFailed =
    attemptFailure?.phase === "verifier" && !attemptFailure.retryable;
  const repeats = verifierFailed && JUDGE_FAILURE_CODES.has(attemptFailure.code);
  const judgePicker = pickingJudge ? (
    <JudgePicker
      devUserId={devUserId}
      pending={retry.isPending}
      submitDisabled={blockedLane}
      className={judgePickerToolbar ? "border-0" : undefined}
      onSubmit={submitRetry}
      onCancel={() => setPickingJudge(false)}
    />
  ) : null;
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
      {/* Shown whenever the task has other versions, so the version that will
          grade the trial is never out of sight (security review). */}
      {state.data.taskVersions.length > 1 && latest ? (
        <span
          className="font-mono text-[10.5px] text-faint"
          title="Harbor regrades the recorded run against the latest version of the task"
        >
          {`task v${latest.version} (latest)`}
        </span>
      ) : null}
      {lanes.length > 0 || pickedLane ? (
        <select
          className="input h-7 font-mono text-[10.5px]"
          aria-label="Lane to grade on"
          title="Where the regrade runs; the run's own lane unless you pick another"
          value={pickedLane}
          disabled={retry.isPending}
          onChange={(event) => setPickedLane(event.target.value)}
        >
          <option value="">the run&apos;s lane</option>
          {pickedLane && !selectedLane ? (
            <option value={pickedLane} disabled>{pickedLane} — unavailable</option>
          ) : null}
          {lanes.map((lane) => (
            <option
              key={lane.provider}
              value={lane.provider}
              disabled={!lane.ready && !lane.canPrepare}
            >
              {lane.ready || lane.canPrepare
                ? lane.label
                : `${lane.label} — unavailable${lane.reason ? `: ${lane.reason}` : ""}`}
            </option>
          ))}
        </select>
      ) : null}
      <LaneReadinessRecheck
        disabled={executionLanes.isFetching || retry.isPending}
        onRecheck={() => void executionLanes.refetch()}
      />
      {executionLanes.error ? (
        <HeaderNote tone="err" text={executionLanes.error.message} />
      ) : null}
      {repeats ? null : (
        <Button
          disabled={retry.isPending || blockedLane}
          onClick={() => submitRetry()}
        >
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
          {judgePicker && judgePickerToolbar ? (
            <WorkbenchJudgePanel
              toolbar={judgePickerToolbar}
              onEscape={/** Keep a pending grading submission visible. */ () => {
                if (!retry.isPending) setPickingJudge(false);
              }}
            >
              {judgePicker}
              {retry.error ? <p role="status" className="px-3 pb-3 text-xs text-err">{retry.error.message}</p> : null}
            </WorkbenchJudgePanel>
          ) : judgePicker}
        </span>
      ) : repeats ? (
        <HeaderNote tone="faint" text={SELF_HOSTED_HINT} />
      ) : null}
      {retry.error ? <HeaderNote tone="err" text={retry.error.message} /> : null}
    </>
  );
}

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
    return () => {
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

/** The launcher's judge picker, mounted only while a grading is being configured so a
 *  view does not fetch the vault and catalog by default; Add a judge reuses it inline. */
export function JudgePicker({
  devUserId,
  pending,
  submitDisabled = false,
  onSubmit,
  onCancel,
  label = "Regrade judge",
  submitLabel = "Regrade with this judge",
  pendingLabel = "Retrying…",
  className = "absolute right-0 top-full z-20 mt-1 w-[min(92vw,560px)] shadow-lg",
}: {
  devUserId: string;
  pending: boolean;
  submitDisabled?: boolean;
  onSubmit: (request: { env: Record<string, string>; judgeCredentialId?: string }) => void;
  onCancel: () => void;
  label?: string;
  submitLabel?: string;
  pendingLabel?: string;
  className?: string;
}) {
  const judge = useJudgeSetup(devUserId);
  // 445: a regrade rebuilds the gateway route for a switched judge, so every
  // judge a fresh run offers is offered here, gateway-routed ones included.
  const regradeSources = judge.judgeSources;
  const refusal =
    judge.judgeCatalogRefusal ??
    judgeConfigurationRefusal(
      regradeSources,
      judge.judgeBackend,
      judge.judgeModel,
      judge.judgeEffort,
      judge.judgeCredentialId,
    );
  // No backend picked yet means no selectors, so nothing to submit.
  const env = judge.judgeBackend
    ? judgeSelectionEnvironment(
        regradeSources,
        judge.judgeBackend,
        judge.judgeModel,
        judge.judgeEffort,
        judge.judgeCredentialId,
      )
    : undefined;
  // Anchored below the header row: the trial header is a fixed 45px strip
  // inside an overflow-clip grid, so an inline picker would be clipped.
  return (
    <div
      className={cn("grid gap-2 rounded-[var(--radius)] border border-border bg-panel p-3", className)}
      role="group"
      aria-label={label}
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
        disabled={pending || submitDisabled || !env || Boolean(refusal)}
        onClick={() => {
          if (env) onSubmit({ judgeCredentialId: judge.judgeCredentialId || undefined, env });
        }}
      >
        {pending ? pendingLabel : submitLabel}
      </Button>
      <Button variant="ghost" disabled={pending} onClick={onCancel}>
        Cancel
      </Button>
    </div>
  );
}
