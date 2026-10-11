"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import {
  fetchAnalyses,
  fetchAnalysisLaunchOptions,
  launchAnalysis,
  type Analysis,
  type AnalysisTarget,
} from "@/data/analyses-client";
import { fetchCredentials } from "@/data/client";
import { fetchRunGroups } from "@/data/run-groups-client";
import { fetchRuns, isActiveRunStatus } from "@/data/runs-client";
import { useIdentity } from "@/lib/identity";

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

/** The key a target's analyses are cached under, shared by every control on it. */
export function analysesKey(userId: string | undefined, target: AnalysisTarget) {
  return ["analyses", userId, "target", target] as const;
}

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
  const triggerRef = useRef<HTMLButtonElement>(null);
  return (
    <>
      {/* A caller with no list of its own (the leaderboard) still links what it launched. */}
      {launched && !onLaunched ? (
        <Link href={`/benchmarks/analyses/${launched.analysisId}`} className="font-mono text-[11px] text-accent underline">
          Analyzing…
        </Link>
      ) : null}
      <Button ref={triggerRef} variant="ghost" disabled={disabled} onClick={() => setOpen(true)}>
        {label}
      </Button>
      {open ? (
        <AnalyzeDialog
          target={target}
          onClose={() => {
            setOpen(false);
            triggerRef.current?.focus();
          }}
          onLaunched={(analysis) => (onLaunched ? onLaunched(analysis) : setLaunched(analysis))}
        />
      ) : null}
    </>
  );
}

/** An Analyze button for one target that also links its newest analysis, polling
 *  while that one is running. */
export function AnalyzeControl({ target, label = "Analyze" }: { target: AnalysisTarget; label?: string }) {
  const { identity } = useIdentity();
  const queryClient = useQueryClient();
  const key = analysesKey(identity.userId, target);
  const analyses = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => fetchAnalyses(target, signal),
    refetchInterval: (query) =>
      (query.state.data as Analysis[] | undefined)?.[0]?.status === "queued" ? 5000 : false,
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
        disabled={newest?.status === "queued"}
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

/** Runs read per task to find its newest finished one; older runs are not analyzed. */
const RECENT_RUNS = 20;

/** Each task's newest finished run of the caller's, and the tasks that have none. */
export async function latestFinishedJobs(
  taskIds: readonly string[],
  userId: string,
): Promise<{ jobIds: string[]; missing: string[] }> {
  const pages = await Promise.all(
    taskIds.map((taskId) => fetchRuns({ taskId, submittedBy: userId, limit: RECENT_RUNS })),
  );
  const jobIds: string[] = [];
  const missing: string[] = [];
  pages.forEach((page, index) => {
    const run = page?.items.find((item) => !isActiveRunStatus(item.status));
    if (run) jobIds.push(run.jobId);
    else missing.push(taskIds[index]);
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
      {/* The launch stays reachable after its dialog closes; the page holds no list. */}
      {launched ? (
        <Link href={`/benchmarks/analyses/${launched.analysisId}`} className="font-mono text-[11px] text-accent underline">
          Analyzing…
        </Link>
      ) : null}
      {open && target ? (
        <AnalyzeDialog target={target} onClose={() => setOpen(false)} onLaunched={setLaunched} />
      ) : null}
    </span>
  );
}

/** Analyze chosen tasks as one report over each one's latest finished run. */
export function AnalyzeTasks({ taskIds }: { taskIds: readonly string[] }) {
  const { identity } = useIdentity();
  return (
    <ResolvingAnalyze
      // A new selection starts over: no note or launch link from the last one.
      key={[...taskIds].sort().join(",")}
      label={`Analyze ${taskIds.length} selected`}
      resolve={async () => {
        const { jobIds, missing } = await latestFinishedJobs(taskIds, identity.userId);
        const note =
          missing.length === 0
            ? null
            : missing.length === taskIds.length
              ? "None of these tasks has a finished run of yours."
              : `${missing.length} of ${taskIds.length} have no finished run and are left out.`;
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
        const page = await fetchRunGroups({ kind: "custom", id: benchmarkId }, { limit: RECENT_RUNS });
        const group = page.items.find((item) => !item.children.some((child) => isActiveRunStatus(child.status)));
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
  const options = useQuery({
    queryKey: ["analyses", "launch-options"],
    queryFn: ({ signal }) => fetchAnalysisLaunchOptions(signal),
  });
  const credentials = useQuery({
    queryKey: ["settings", "credentials"],
    queryFn: ({ signal }) => fetchCredentials(signal),
  });
  const [agent, setAgent] = useState<string | null>(null);
  const [model, setModel] = useState<string | null>(null);
  const [credentialId, setCredentialId] = useState("");
  const chosenAgent = agent ?? options.data?.agents[0] ?? "";
  const chosenModel = model ?? DEFAULT_MODEL[chosenAgent] ?? "";
  const usable = (credentials.data ?? []).filter((credential) => credential.usable);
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
              <select className="input" value={chosenAgent} onChange={(event) => setAgent(event.target.value)}>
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
                {usable.map((credential) => (
                  <option key={credential.id} value={credential.id}>
                    {credential.label} ({credential.provider})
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
