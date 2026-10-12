"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";

import { Button } from "@/components/ui/button";
import {
  analysesKey,
  analyzedTarget,
  cancelAnalysis,
  fetchAnalyses,
  fetchAnalysisLaunchOptions,
  launchAnalysis,
  launchOptionsKey,
  type Analysis,
  type AnalysisTarget,
} from "@/data/analyses-client";
import { fetchRunGroups } from "@/data/run-groups-client";
import { FINISHED_RUN_STATUSES, fetchRuns, type Run } from "@/data/runs-client";
import { useIdentity } from "@/lib/identity";

/** What to do about each refusal a launch can give, per its code. */
const REPAIR: Record<string, string> = {
  not_set_up: "An admin has not chosen the analysis agent, model and credential yet.",
  launch_refused: "An admin can check how it runs in Settings → Plugins.",
  not_configured: "This deployment cannot run analyses on GCP Batch yet.",
  forbidden: "Analyzing a round needs the contributor role.",
};

/** Whether the caller may launch, from the shared launch options: hidden when an admin
 *  switched it off or limited it to admins, disabled until it is set up. */
function useLaunchable(): { shown: boolean; ready: boolean } {
  const { identity } = useIdentity();
  const options = useQuery({
    queryKey: launchOptionsKey(identity.userId, identity.role),
    queryFn: ({ signal }) => fetchAnalysisLaunchOptions(signal),
    staleTime: 60_000,
  });
  const refusal = options.data?.refusal ?? null;
  return {
    shown: options.isSuccess && refusal !== "off" && refusal !== "admins_only",
    ready: options.isSuccess && refusal === null,
  };
}

/** The launch's refusal and its repair, under the button that made it. */
function LaunchError({ error }: { error: Error | null }) {
  if (!error) return null;
  const code = (error as { code?: string | null }).code ?? null;
  return (
    <span role="alert" className="font-mono text-[11px] text-err">
      {error.message}
      {code && REPAIR[code] && REPAIR[code] !== error.message ? ` ${REPAIR[code]}` : null}
    </span>
  );
}

/** An Analyze button that launches on click; tables use it per row, and *onLaunched*
 *  hears of the queued analysis. */
export function AnalyzeButton({
  target,
  label = "Analyze",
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
  return (
    <span className="inline-flex items-center gap-2">
      {/* A caller with no list of its own (the leaderboard) still links what it launched. */}
      {launch.data && !onLaunched ? (
        <Link href={`/benchmarks/analyses/${launch.data.analysisId}`} className="font-mono text-[11px] text-accent underline">
          Launched analysis
        </Link>
      ) : null}
      <Button
        variant="ghost"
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
        <Link href={href} className="font-mono text-[11px] text-accent underline">
          Analyzing…
        </Link>
        {newest.canCancel ? (
          <Button variant="ghost" disabled={cancel.isPending || cancel.isSuccess} onClick={() => cancel.mutate()}>
            {cancel.isSuccess ? "Cancelling…" : "Cancel"}
          </Button>
        ) : null}
        <LaunchError error={cancel.error} />
      </>
    );
  }
  return (
    <Link href={href} title={newest.error ?? undefined} className="font-mono text-[11px] text-accent underline">
      {newest.status === "cancelled" ? "Analysis cancelled" : "Analysis failed"}
    </Link>
  );
}

/** An Analyze button for one target that also links its newest analysis, polling
 *  while that one is running, with Cancel beside it. */
export function AnalyzeControl({ target, label = "Analyze" }: { target: AnalysisTarget; label?: string }) {
  const { identity } = useIdentity();
  const queryClient = useQueryClient();
  const key = analysesKey(identity.userId, target);
  const analyses = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => fetchAnalyses(target, signal),
    // Review (PR 817/819, raised five times), shown edge-case: a jobs list holds every analysis
    // naming these jobs, so only fifty newer ones of larger sets can push this target's past its
    // 50 rows, and a duplicate launch is still returned server-side as the running one.
    select: (entries: Analysis[]) => entries.filter((entry) => analyzedTarget(entry, target)),
    refetchInterval: (query) =>
      (query.state.data as Analysis[] | undefined)?.find((entry) => analyzedTarget(entry, target))?.status === "queued"
        ? 5000
        : false,
  });
  const newest = analyses.data?.[0];
  // A newer launch that failed or still runs does not hide the last report.
  const report = analyses.data?.find((entry) => entry.status === "ready");

  return (
    <span className="inline-flex items-center gap-2">
      {newest && newest.status !== "ready" ? (
        <AnalysisState key={newest.analysisId} newest={newest} onCancelled={() => void queryClient.invalidateQueries({ queryKey: key })} />
      ) : null}
      {report ? (
        <Link href={`/benchmarks/analyses/${report.analysisId}`} className="font-mono text-[11px] text-accent underline">
          View analysis
        </Link>
      ) : null}
      {newest?.status === "queued" ? null : (
        <AnalyzeButton
          target={target}
          label={label}
          onLaunched={(launched) => {
            queryClient.setQueryData(key, (previous: Analysis[] | undefined) => [
              launched,
              ...(previous ?? []).filter((entry) => entry.analysisId !== launched.analysisId),
            ]);
          }}
        />
      )}
    </span>
  );
}

/** A task picked on My tasks: its id, and the name a note shows. */
export interface PickedTask {
  readonly id: string;
  readonly label: string;
}

/** How many of a task's newest finished runs are searched for one the analysis can read. */
const RUNS_SEARCHED = 20;

/** Whether the analysis reads *run*: it ran trials, or it failed (its error is evidence);
 *  a run cancelled before it started has neither. */
function analyzable(run: Pick<Run, "status" | "trialIds">): boolean {
  return run.status === "failed" || run.trialIds.length > 0;
}

/** How many tasks' runs are looked up at once: a 500-task pick must not open 500 requests. */
const LOOKUPS_AT_ONCE = 8;

/** Each task's newest analyzable finished run of the caller's, and the tasks with none. */
export async function latestFinishedJobs(
  tasks: readonly PickedTask[],
  userId: string,
): Promise<{ jobIds: string[]; missing: PickedTask[] }> {
  const pages: Awaited<ReturnType<typeof fetchRuns>>[] = new Array(tasks.length);
  let next = 0;
  /** Look up tasks in turn until none are left; a failed lookup fails the click. */
  async function lookUp(): Promise<void> {
    while (next < tasks.length) {
      const index = next++;
      pages[index] = await fetchRuns({
        taskId: tasks[index].id,
        submittedBy: userId,
        status: FINISHED_RUN_STATUSES,
        limit: RUNS_SEARCHED,
      });
    }
  }
  await Promise.all(Array.from({ length: Math.min(LOOKUPS_AT_ONCE, tasks.length) }, lookUp));
  const jobIds: string[] = [];
  const missing: PickedTask[] = [];
  pages.forEach((page, index) => {
    const run = page?.items.find(analyzable);
    if (run) jobIds.push(run.jobId);
    else missing.push(tasks[index]);
  });
  return { jobIds, missing };
}

/** What a click resolves to: the target to analyze, or none, and a note on what was left out. */
interface Resolved {
  readonly target: AnalysisTarget | null;
  readonly note: string | null;
}

/** An Analyze button whose target is looked up on click, then launched. */
function ResolvingAnalyze({ label, resolve }: { label: string; resolve: () => Promise<Resolved> }) {
  const launchable = useLaunchable();
  const run = useMutation({
    mutationFn: async () => {
      const resolved = await resolve();
      return { ...resolved, launched: resolved.target ? await launchAnalysis(resolved.target) : null };
    },
  });
  if (!launchable.shown) return null;
  return (
    <span className="inline-flex items-center gap-2">
      <Button
        variant="ghost"
        disabled={run.isPending || !launchable.ready}
        title={launchable.ready ? undefined : REPAIR.not_set_up}
        onClick={() => run.mutate()}
      >
        {run.isPending ? "Launching…" : label}
      </Button>
      <LaunchError error={run.error} />
      {run.data?.note ? <span role="status" className="font-mono text-[11px] text-faint">{run.data.note}</span> : null}
      {run.data?.launched ? (
        <Link href={`/benchmarks/analyses/${run.data.launched.analysisId}`} className="font-mono text-[11px] text-accent underline">
          Launched analysis
        </Link>
      ) : null}
    </span>
  );
}

/** Analyze chosen tasks as one report over each one's latest finished run. */
export function AnalyzeTasks({ tasks }: { tasks: readonly PickedTask[] }) {
  const { identity } = useIdentity();
  return (
    <ResolvingAnalyze
      // A new selection starts over: no note or launch link from the last one.
      key={tasks.map((task) => task.id).sort().join(",")}
      label={`Analyze ${tasks.length} selected`}
      resolve={async () => {
        const { jobIds, missing } = await latestFinishedJobs(tasks, identity.userId);
        const note =
          missing.length === 0
            ? null
            : missing.length === tasks.length
              ? "None of these tasks has a finished run of yours."
              : `Left out, no finished run of yours: ${missing.map((task) => task.label).join(", ")}.`;
        return { target: jobIds.length > 0 ? { kind: "jobs", jobIds } : null, note };
      }}
    />
  );
}

/** Analyze a custom benchmark's newest run group, finished or not, since an analysis
 *  explains the failures a run still has. */
export function AnalyzeBenchmark({ benchmarkId }: { benchmarkId: string }) {
  return (
    <ResolvingAnalyze
      label="Analyze latest run"
      resolve={async () => {
        const page = await fetchRunGroups({ kind: "custom", id: benchmarkId }, { limit: 1 });
        const group = page.items[0];
        return group
          ? { target: { kind: "run_group", groupId: group.groupId }, note: null }
          : { target: null, note: "This benchmark has no run yet." };
      }}
    />
  );
}
