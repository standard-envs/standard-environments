"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import {
  analysesKey,
  fetchAnalyses,
  fetchAnalysisLaunchOptions,
  launchAnalysis,
  MAX_ANALYSIS_JOBS,
  analyzedTarget,
  type Analysis,
  type AnalysisTarget,
} from "@/data/analyses-client";
import { useAgentRoster } from "@/data/hooks";
import { fetchRunGroupRetryState, fetchRunGroups } from "@/data/run-groups-client";
import { FINISHED_RUN_STATUSES, fetchRuns, isActiveRunStatus } from "@/data/runs-client";
import { useIdentity } from "@/lib/identity";
import { trapTab, useRestoreFocus } from "@/lib/modal-focus";

/** The model a harness opens on; the reader may type any other the harness takes. */
const DEFAULT_MODEL: Record<string, string> = { "claude-code": "claude-sonnet-5-5" };

/** What to do about each refusal the launch can give, per its code. */
const REPAIR: Record<string, string> = {
  no_credential: "Register a credential for this harness in Settings, then try again.",
  credential_expired: "That credential is no longer usable. Re-register it, then try again.",
  credential_ambiguous: "You hold several credentials for this harness: choose one.",
  unsupported_route: "Choose a harness the analysis plugin runs on.",
  not_configured: "In-app analysis is not set up on this deployment yet.",
};

/** An Analyze button and its launch dialog, fetching nothing until opened; tables use
 *  it per row, and *onLaunched* hears of the queued analysis. */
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
  const [open, setOpen] = useState(false);
  const [launched, setLaunched] = useState<Analysis | null>(null);
  return (
    <>
      {/* A caller with no list of its own (the leaderboard) still links what it launched;
          nothing refreshes it, so it names no running state. */}
      {launched && !onLaunched ? (
        <Link href={`/benchmarks/analyses/${launched.analysisId}`} className="font-mono text-[11px] text-accent underline">
          Launched analysis
        </Link>
      ) : null}
      <Button variant="ghost" disabled={disabled} onClick={() => setOpen(true)}>
        {label}
      </Button>
      {open ? (
        <AnalyzeDialog
          target={target}
          onClose={() => setOpen(false)}
          onLaunched={(analysis) => (onLaunched ? onLaunched(analysis) : setLaunched(analysis))}
        />
      ) : null}
    </>
  );
}

/** An Analyze button for one target that also links its newest analysis, polling
 *  while that one is running. */
export function AnalyzeControl({
  target,
  label = "Analyze",
  blocked = false,
}: {
  target: AnalysisTarget;
  label?: string;
  /** The target cannot be analyzed yet; its existing analyses stay linked. */
  blocked?: boolean;
}) {
  const { identity } = useIdentity();
  const queryClient = useQueryClient();
  const key = analysesKey(identity.userId, target);
  const analyses = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => fetchAnalyses(target, signal),
    // A jobs list holds every analysis naming any of these jobs; this target's are the same set.
    // Review (PR 817/819, raised five times), shown edge-case: only fifty newer analyses of
    // larger sets can push this one past the list's 50 rows, and a duplicate launch is still
    // refused server-side; the principal's next step changes how a run's analyses are found.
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
        <Link
          href={`/benchmarks/analyses/${newest.analysisId}`}
          className="font-mono text-[11px] text-accent underline"
        >
          {newest.status === "queued" ? "Analyzing…" : "Analysis failed"}
        </Link>
      ) : null}
      {report ? (
        <Link
          href={`/benchmarks/analyses/${report.analysisId}`}
          className="font-mono text-[11px] text-accent underline"
        >
          View analysis
        </Link>
      ) : null}
      <AnalyzeButton
        target={target}
        label={label}
        disabled={blocked || newest?.status === "queued"}
        onLaunched={(launched) => {
          queryClient.setQueryData(key, (previous: Analysis[] | undefined) => [
            launched,
            ...(previous ?? []).filter((entry) => entry.analysisId !== launched.analysisId),
          ]);
        }}
      />
    </span>
  );
}

/** Run groups read per benchmark to find its newest finished one. */
const RECENT_GROUPS = 20;

/** A task picked on My tasks: its id, and the name a note shows. */
export interface PickedTask {
  readonly id: string;
  readonly label: string;
}

/** Each task's newest finished run of the caller's, and the tasks that have none. */
export async function latestFinishedJobs(
  tasks: readonly PickedTask[],
  userId: string,
): Promise<{ jobIds: string[]; missing: PickedTask[] }> {
  const pages = await Promise.all(
    tasks.map((task) =>
      fetchRuns({ taskId: task.id, submittedBy: userId, status: FINISHED_RUN_STATUSES, limit: 1 }),
    ),
  );
  const jobIds: string[] = [];
  const missing: PickedTask[] = [];
  pages.forEach((page, index) => {
    const run = page?.items[0];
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

/** An Analyze button whose target is looked up on click, then the launch dialog for it. */
function ResolvingAnalyze({ label, resolve }: { label: string; resolve: () => Promise<Resolved> }) {
  const [open, setOpen] = useState(false);
  const [launched, setLaunched] = useState<Analysis | null>(null);
  const lookup = useMutation({
    mutationFn: resolve,
    onSuccess: (resolved) => setOpen(resolved.target !== null),
  });
  const target = lookup.data?.target ?? null;
  return (
    <span className="inline-flex items-center gap-2">
      <Button variant="ghost" disabled={lookup.isPending} onClick={() => lookup.mutate()}>
        {lookup.isPending ? "Finding runs…" : label}
      </Button>
      {lookup.error ? <span role="alert" className="font-mono text-[11px] text-err">Could not read your runs.</span> : null}
      {lookup.data?.note ? (
        <span role="status" className="font-mono text-[11px] text-faint">{lookup.data.note}</span>
      ) : null}
      {/* The launch stays reachable after its dialog closes; nothing refreshes it, so it
          names no running state. */}
      {launched ? (
        <Link href={`/benchmarks/analyses/${launched.analysisId}`} className="font-mono text-[11px] text-accent underline">
          Launched analysis
        </Link>
      ) : null}
      {open && target ? (
        <AnalyzeDialog target={target} onClose={() => setOpen(false)} onLaunched={setLaunched} />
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
        if (tasks.length > MAX_ANALYSIS_JOBS) {
          return { target: null, note: `One analysis reads at most ${MAX_ANALYSIS_JOBS} tasks; ${tasks.length} are selected.` };
        }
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

/** Analyze a custom benchmark's newest run group whose runs have all ended. */
export function AnalyzeBenchmark({ benchmarkId }: { benchmarkId: string }) {
  return (
    <ResolvingAnalyze
      label="Analyze latest run"
      resolve={async () => {
        const page = await fetchRunGroups({ kind: "custom", id: benchmarkId }, { limit: RECENT_GROUPS });
        const finished = page.items.filter((item) => !item.children.some((child) => isActiveRunStatus(child.status)));
        // The launch's rule too: a failure still awaiting an automatic retry is not final.
        let group: (typeof finished)[number] | undefined;
        for (const candidate of finished) {
          if ((await fetchRunGroupRetryState(candidate.groupId)).pendingCount === 0) {
            group = candidate;
            break;
          }
        }
        return group
          ? { target: { kind: "run_group", groupId: group.groupId }, note: null }
          : { target: null, note: "No finished run of this benchmark yet." };
      }}
    />
  );
}

/** The launch form: harness, model and credential, then a link to the queued analysis. */
function AnalyzeDialog({
  target,
  onClose,
  onLaunched,
}: {
  target: AnalysisTarget;
  onClose: () => void;
  onLaunched: (analysis: Analysis) => void;
}) {
  const dialogRef = useRef<HTMLElement>(null);
  const { identity } = useIdentity();
  const roster = useAgentRoster(identity.userId);
  // Declared before the focus effect, so it records the opener, not the dialog.
  useRestoreFocus();
  const options = useQuery({
    queryKey: ["analyses", "launch-options"],
    queryFn: ({ signal }) => fetchAnalysisLaunchOptions(signal),
  });
  const [agent, setAgent] = useState<string | null>(null);
  const [model, setModel] = useState<string | null>(null);
  const [credentialId, setCredentialId] = useState("");
  const chosenAgent = agent ?? options.data?.agents[0] ?? "";
  const chosenModel = model ?? DEFAULT_MODEL[chosenAgent] ?? "";
  // The roster's runnable credentials for this harness, as a run's launcher offers them.
  const choices = roster.data?.verdicts.find((verdict) => verdict.name === chosenAgent)?.credentialChoices ?? [];
  const launch = useMutation({
    mutationFn: () =>
      launchAnalysis(target, {
        agent: chosenAgent,
        model: chosenModel,
        credentialId: credentialId || undefined,
      }),
    onSuccess: onLaunched,
  });

  useEffect(() => {
    dialogRef.current?.focus();
  }, []);

  const code = (launch.error as { code?: string | null } | null)?.code ?? null;
  return (
    <div
      role="dialog"
      aria-label="Analyze runs"
      aria-modal="true"
      className="fixed inset-0 z-50 grid place-items-center bg-black/60 p-6"
      onKeyDown={(event) => {
        if (event.key === "Escape") {
          event.stopPropagation();
          onClose();
        }
        trapTab(event, dialogRef.current);
      }}
    >
      <section
        ref={dialogRef}
        tabIndex={-1}
        className="w-full max-w-lg border border-border bg-panel p-5 shadow-xl outline-none"
      >
        <div className="mb-4 flex items-center gap-3">
          <h2 className="text-[15px] font-semibold">Analyze runs</h2>
          {options.data?.pluginVersion ? <Chip>run-analysis {options.data.pluginVersion}</Chip> : null}
          <div className="flex-1" />
          <Button variant="ghost" onClick={onClose}>
            Close
          </Button>
        </div>
        {options.isLoading ? <p className="font-mono text-[12px] text-muted">Checking what can run…</p> : null}
        {options.isError ? (
          <p role="alert" className="text-err">Could not read the analysis options.</p>
        ) : null}
        {options.data && !options.data.runnable ? (
          <p role="alert" className="whitespace-pre-wrap text-err">
            {options.data.blockedReason}
          </p>
        ) : null}
        {launch.data ? (
          <p role="status" className="font-mono text-[12px] text-muted">
            Queued on {launch.data.agent}.{" "}
            <Link href={`/benchmarks/analyses/${launch.data.analysisId}`} className="text-accent underline">
              Open the analysis
            </Link>
          </p>
        ) : options.data?.runnable ? (
          <form
            className="space-y-3"
            onSubmit={(event) => {
              event.preventDefault();
              launch.mutate();
            }}
          >
            <p className="text-[12.5px] text-muted">
              Runs the analysis plugin on a lane machine with your harness, model and credential.
              It reads earlier suggestions for these runs, if any, and grades them.
            </p>
            <label className="grid gap-1 font-mono text-[10.5px] text-faint">
              harness
              <select
                className="input"
                value={chosenAgent}
                onChange={(event) => {
                  // A model and credential belong to one harness; a new harness starts over.
                  setAgent(event.target.value);
                  setModel(null);
                  setCredentialId("");
                }}
              >
                {options.data.agents.map((name) => (
                  <option key={name} value={name}>
                    {name}
                  </option>
                ))}
              </select>
            </label>
            <label className="grid gap-1 font-mono text-[10.5px] text-faint">
              model
              <input
                className="input"
                value={chosenModel}
                required
                onChange={(event) => setModel(event.target.value)}
              />
            </label>
            <label className="grid gap-1 font-mono text-[10.5px] text-faint">
              credential
              <select className="input" value={credentialId} onChange={(event) => setCredentialId(event.target.value)}>
                <option value="">your default for this harness</option>
                {choices.map((choice) => (
                  <option key={choice.credentialId} value={choice.credentialId}>
                    {choice.label}
                  </option>
                ))}
              </select>
            </label>
            {launch.error ? (
              <div role="alert" className="space-y-1">
                <p className="whitespace-pre-wrap text-err">{launch.error.message}</p>
                {code && REPAIR[code] ? <p className="text-[12px] text-muted">{REPAIR[code]}</p> : null}
              </div>
            ) : null}
            <Button type="submit" variant="primary" disabled={launch.isPending || !chosenModel}>
              {launch.isPending ? "Launching…" : "Launch analysis"}
            </Button>
          </form>
        ) : null}
      </section>
    </div>
  );
}
