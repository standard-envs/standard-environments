"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import Link from "next/link";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { PickYourOwnLink } from "@/components/pick-your-own-link";
import { Button, buttonVariants } from "@/components/ui/button";
import { Chip, type ChipProps } from "@/components/ui/chip";
import { cn } from "@/lib/utils";
import {
  analysesKey,
  analyzedTarget,
  cancelAnalysis,
  launchAnalysis,
  type Analysis,
  type AnalysisTarget,
} from "@/data/analyses-client";
import type { DocsTargetKey } from "@/lib/docs-targets";
import { useIdentity } from "@/lib/identity";
import { analysesQuery, launchOptionsQuery } from "@/data/analysis-queries";
import { displayModelName } from "@/lib/self-hosted";
import { SITE_SHORT_NAME } from "@/lib/site";

export const ANALYSIS_TONE = {
  queued: "neutral", ready: "ok", cancelled: "warn", failed: "err",
} satisfies Record<Analysis["status"], ChipProps["tone"]>;

const CONTROL_ROW = "inline-flex min-w-0 max-w-full flex-wrap items-center justify-end gap-1.5";
const REPORT_LINK = cn(buttonVariants({ size: "sm" }), "h-7");

/** What to do about each refusal a launch can give, per its code. */
const REPAIR: Record<string, string> = {
  not_set_up: "An admin has not chosen the analysis agent, model and credential yet.",
  launch_refused: "An admin can check how it runs in Settings → Plugins.",
  not_configured: "This deployment cannot run analyses on GCP Batch yet.",
  forbidden: "Analyzing a round needs the contributor role.",
};

/** Whether the caller may launch, from the shared launch options: hidden when an admin
 *  switched it off or limited it to admins, disabled until it is set up, and a link to
 *  Settings until the caller has picked their own. */
function useLaunchable(): { shown: boolean; ready: boolean; needsPick: boolean; plugin?: string } {
  const { identity } = useIdentity();
  const options = useQuery(launchOptionsQuery(identity.userId, identity.role));
  const refusal = options.data?.refusal ?? null;
  return {
    shown: options.isSuccess && refusal !== "off" && refusal !== "admins_only",
    ready: options.isSuccess && refusal === null,
    needsPick: refusal === "not_picked",
    plugin: options.data?.plugin,
  };
}


/** The launch's refusal and its repair, under the button that made it. */
function LaunchError({ error }: { error: Error | null }) {
  if (!error) return null;
  const code = (error as { code?: string | null }).code ?? null;
  return (
    <span role="alert" className="min-w-0 whitespace-normal font-mono text-[11px] text-err [overflow-wrap:anywhere]">
      <CreditRefusalText text={error.message} />
      {code && REPAIR[code] && REPAIR[code] !== error.message ? ` ${REPAIR[code]}` : null}
    </span>
  );
}

/** A GE analyze button (the in-app plugin, not Harbor's trial Analyze) that launches on
 *  click; tables use it per row, and *onLaunched* hears of the queued analysis. */
export function AnalyzeButton({
  target,
  label = `${SITE_SHORT_NAME} analyze`,
  disabled = false,
  onLaunched,
}: {
  target: AnalysisTarget;
  label?: string;
  disabled?: boolean;
  onLaunched?: (analysis: Analysis) => void;
}) {
  const launchable = useLaunchable();
  const launch = useMutation({ mutationFn: () => launchAnalysis(target), onSuccess: onLaunched });
  if (!launchable.shown) return null;
  if (launchable.needsPick) return <PickYourOwnLink label={label} plugin={launchable.plugin} />;
  return (
    <span className={CONTROL_ROW}>
      {/* A caller with no list of its own (the leaderboard) still links what it launched. */}
      {launch.data && !onLaunched ? (
        <Link href={`/benchmarks/analyses/${launch.data.analysisId}`} className={REPORT_LINK}>
          Launched analysis
        </Link>
      ) : null}
      <Button
        size="sm"
        className="h-7"
        disabled={disabled || !launchable.ready || launch.isPending}
        title={launchable.ready ? undefined : REPAIR.not_set_up}
        onClick={() => launch.mutate()}
      >
        {launch.isPending ? "Launching…" : label}
      </Button>
      <LaunchError error={launch.error} />
    </span>
  );
}

/** The newest analysis's state: running with Cancel, failed or cancelled with why. */
function AnalysisState({ newest, onCancelled }: { newest: Analysis; onCancelled: () => void }) {
  const cancel = useMutation({ mutationFn: () => cancelAnalysis(newest.analysisId), onSuccess: onCancelled });
  const href = `/benchmarks/analyses/${newest.analysisId}`;
  if (newest.status === "queued") {
    return (
      <>
        <Link href={href} className="inline-flex rounded-full hover:underline">
          <Chip tone={ANALYSIS_TONE[newest.status]} className="h-7">Analyzing…</Chip>
        </Link>
        {newest.canCancel ? (
          <Button size="sm" variant="ghost" className="h-7" disabled={cancel.isPending || cancel.isSuccess} onClick={() => cancel.mutate()}>
            {cancel.isSuccess ? "Cancelling…" : "Cancel"}
          </Button>
        ) : null}
        <LaunchError error={cancel.error} />
      </>
    );
  }
  return (
    <Link href={href} title={newest.error ?? undefined} className="inline-flex rounded-full hover:underline">
      <Chip tone={ANALYSIS_TONE[newest.status]} className="h-7">
        {newest.status === "cancelled" ? "Analysis cancelled" : "Analysis failed"}
      </Chip>
    </Link>
  );
}

/** An Analyze button for one target that also links its newest analysis, following
 *  its `analysis:` changes while it is queued or running, with Cancel beside it. */
export function AnalyzeControl({ target, label = `${SITE_SHORT_NAME} analyze`, launchable = true, docsTarget, onView, onLaunched, picked, onPick, historyRefused }: {
  target: AnalysisTarget;
  label?: string;
  /** The documentation target this control anchors; it is hidden while it draws nothing. */
  docsTarget?: DocsTargetKey;
  /** False hides only the launch button; earlier reports and a queued analysis's Cancel stay. */
  launchable?: boolean;
  /** Shows the chosen report in place instead of opening its page. */
  onView?: (analysisId: string) => void;
  /** Hears of each analysis this control launches, after its own list is updated. */
  onLaunched?: (analysis: Analysis) => void;
  /** The ready analysis chosen to view, when not the newest. */
  picked?: string;
  /** Chooses one of the target's ready analyses to view, newest by default. */
  onPick?: (analysisId: string) => void;
  /** A list already says the history read would be refused: none is sent and none cached is shown. */
  historyRefused?: boolean;
}) {
  const { identity } = useIdentity();
  const queryClient = useQueryClient();
  const key = analysesKey(identity.userId, target);
  const analyses = useQuery({
    ...analysesQuery(identity.userId, target),
    enabled: !historyRefused,
    staleTime: 0,
    // Review (PR 817/819, raised five times), shown edge-case: a jobs list holds every analysis
    // naming these jobs, so only fifty newer ones of larger sets can push this target's past its
    // 50 rows, and a duplicate launch is still returned server-side as the running one.
    select: (entries: Analysis[]) => entries.filter((entry) => analyzedTarget(entry, target)),
  });
  // A disabled read still hands back what it cached, so a refusal drops it here.
  const listed = historyRefused ? undefined : analyses.data;
  const newest = listed?.[0];
  // A queued analysis re-reads the list when its run is filed; that write notifies its `analysis:` subject.
  useLiveSubjects([newest?.status === "queued" && liveSubject.analysis(newest.analysisId)], key);
  // A newer launch that failed or still runs does not hide the last report.
  const report = listed?.find((entry) => entry.status === "ready");
  // The picker offers only hosted run-analysis reports, the ones the in-place view renders.
  const ready = listed?.filter((entry) => entry.status === "ready" && entry.agent != null && entry.producer.startsWith("run-analysis@")) ?? [];
  const shown = ready.some((entry) => entry.analysisId === picked) ? picked! : ready[0]?.analysisId;

  return (
    <span
      className={cn(CONTROL_ROW, docsTarget && "empty:hidden")}
      data-docs-target={docsTarget}
      tabIndex={docsTarget ? -1 : undefined}
    >
      {newest && newest.status !== "ready" ? (
        <AnalysisState key={newest.analysisId} newest={newest} onCancelled={() => void queryClient.invalidateQueries({ queryKey: key })} />
      ) : null}
      {/* In place only for hosted run-analysis reports; an uploaded-only target keeps its page link. */}
      {ready.length && onView ? (
        <>
          {onPick && ready.length > 1 ? (
            <select
              aria-label="Analysis to view"
              className="input h-7 min-h-0 min-w-0 max-w-[15rem] truncate py-0 font-mono text-[11px]"
              value={shown}
              onChange={(event) => onPick(event.target.value)}
            >
              {ready.map((entry, index) => (
                <option key={entry.analysisId} value={entry.analysisId}>
                  {index === 0 ? "Newest · " : ""}{new Date(entry.createdAt).toLocaleString()}{entry.model ? ` · analyst: ${displayModelName(entry.model)}` : ""}
                </option>
              ))}
            </select>
          ) : null}
          <Button type="button" size="sm" className="h-7" onClick={() => onView(shown)}>
            View analysis
          </Button>
        </>
      ) : report ? (
        <Link href={`/benchmarks/analyses/${report.analysisId}`} className={REPORT_LINK}>
          View analysis
        </Link>
      ) : null}
      {newest?.status === "queued" || !launchable ? null : (
        <AnalyzeButton
          target={target}
          label={label}
          onLaunched={(launched) => {
            queryClient.setQueryData(key, (previous: Analysis[] | undefined) => [
              launched,
              ...(previous ?? []).filter((entry) => entry.analysisId !== launched.analysisId),
            ]);
            onLaunched?.(launched);
          }}
        />
      )}
    </span>
  );
}
