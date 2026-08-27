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
import { useMemo, useState } from "react";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { Markdown } from "@/components/ui/markdown";
import { TASK_ID } from "@/data/fixtures";
import { isApiTrialId } from "@/data/client";
import { useTrialAssociation, useWorkspace } from "@/data/hooks";
import { trialReviewLayout } from "@/data/layouts";
import {
  fetchTrialTrace,
  fetchTrialTraceDownload,
  fetchTrialTraces,
  fetchTrialVerifier,
  type TrialTrace,
} from "@/data/trial-stream";
import { saveBlob } from "@/lib/download";
import { useIdentity } from "@/lib/identity";
import { cn, formatUsd } from "@/lib/utils";
import { ModuleHost } from "@/modules/host";

import {
  OutputLinkBoundary,
  TrialOutputs,
  resolveOutputHref,
} from "./trial-outputs";

const TRAJECTORY = "agent/trajectory.json";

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
    queryFn: () => fetchTrialVerifier(trialId, identity.userId),
    enabled: apiTrial,
  });

  /* "you see all traces available in the run" (principal, round 2). */
  const traces = useQuery({
    queryKey: ["trial", trialId, "traces", identity.userId],
    queryFn: () => fetchTrialTraces(trialId, identity.userId),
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
      <div className="flex h-[37px] shrink-0 items-center gap-2.5 border-b border-border bg-panel px-3.5">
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
        {transcript ? <Chip>{transcript.model}</Chip> : null}
        {transcript ? <Chip>{formatUsd(transcript.costUsd)}</Chip> : null}
        <div className="flex-1" />
        {apiTrial && traces.data?.some((row) => row.name === TRAJECTORY) ? (
          <DownloadTrace
            trialId={trialId}
            devUserId={identity.userId}
            name={TRAJECTORY}
            label="Download ATIF"
          />
        ) : null}
        {capabilities.canReview ? (
          <Chip tone="accent">can_review</Chip>
        ) : (
          <Chip>ground truth locked</Chip>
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
          {transcript?.finalAnswer ? (
            <FinalAnswer text={transcript.finalAnswer} outputs={traces.data} />
          ) : null}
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

/**
 * The agent's answer, above the timeline rather than inside it (140.A).
 *
 * Clamped to roughly six lines so it never pushes the trajectory off screen,
 * and open by default because the whole complaint was having to hunt for it.
 * A section label and one hairline — no card, no fill, no bubble.
 */
function FinalAnswer({
  text,
  outputs,
}: {
  text: string;
  outputs: readonly TrialTrace[] | undefined;
}) {
  const [expanded, setExpanded] = useState(false);

  return (
    <section className="border-b border-border px-3 py-2.5">
      <div className="flex items-baseline gap-2">
        <h3 className="section-label">final answer</h3>
        <div className="flex-1" />
        <button
          type="button"
          aria-expanded={expanded}
          onClick={() => setExpanded((value) => !value)}
          className="font-mono text-[10.5px] uppercase tracking-wide text-faint hover:text-muted"
        >
          {expanded ? "collapse" : "expand"}
        </button>
      </div>
      <Markdown
        resolveHref={(href) => resolveOutputHref(href, outputs)}
        className={cn(
          "mt-1.5 text-text",
          !expanded && "max-h-[9.5rem] overflow-hidden",
        )}
      >
        {text}
      </Markdown>
    </section>
  );
}

/** Fetch the whole scrubbed artifact with the caller's identity, then save it. */
function DownloadTrace({
  trialId,
  devUserId,
  name,
  label,
}: {
  trialId: string;
  devUserId: string;
  name: string;
  label: string;
}) {
  const [state, setState] = useState<"idle" | "busy" | "failed">("idle");

  return (
    <button
      type="button"
      disabled={state === "busy"}
      onClick={async () => {
        setState("busy");
        try {
          const file = await fetchTrialTraceDownload(trialId, name, devUserId);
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
function Traces({
  trialId,
  devUserId,
  rows,
  isPending,
}: {
  trialId: string;
  devUserId: string;
  rows: readonly TrialTrace[] | undefined;
  isPending: boolean;
}) {
  const [open, setOpen] = useState<string | null>(null);
  const content = useQuery({
    queryKey: ["trial", trialId, "trace", open, devUserId],
    queryFn: () => fetchTrialTrace(trialId, open as string, devUserId),
    enabled: open !== null,
  });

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
                <span className="shrink-0 font-mono text-[10.5px] text-faint">
                  {KIND_LABEL[row.kind]} · {formatBytes(row.sizeBytes)}
                  {row.truncated ? " · tail only" : ""}
                </span>
              </button>
              {/* Per-artifact, because the tail the pane shows is not the file:
                  only the download serves the whole thing. */}
              <DownloadTrace
                trialId={trialId}
                devUserId={devUserId}
                name={row.name}
                label="download"
              />
            </div>
            {open === row.name ? (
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
