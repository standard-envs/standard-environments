"use client";

import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import type { RunLaunchRequest } from "@/data/run-setup";
import type { ProvisioningModel } from "@/data/client";
import { sourceHref, submitRunGroup, type BenchmarkSource, type SubmitRunGroupInput } from "@/data/run-groups-client";
import { useExecutionLanes } from "@/data/run-groups-hooks";
import { wireLineup, type TeamRequest } from "@/data/team-plans-client";

type Task = { id: string; title: string };
type Result = { groupId?: string; error?: string };

/** One job tracked by the task workbench. */
export type TeamJob = {
  start: (request: RunLaunchRequest) => Promise<void>;
  disabled: boolean;
  refusal: string | null;
  onRouteChange?: (ordinary: boolean) => void;
};

/** Share lane selection and preparation across single jobs and benchmark groups. */
export function TeamLaunch({
  destination, user, tasks, request, packages, taskSelection, valid, onLockChange, onLaunchingChange,
  launchRefusal = null, loadNotices = [], beforeLaunch,
}: {
  destination: BenchmarkSource | TeamJob; user: string; tasks: readonly Task[]; request: TeamRequest; valid: boolean;
  packages?: Record<string, RunLaunchRequest>; taskSelection?: SubmitRunGroupInput["selection"];
  onLockChange: (locked: boolean) => void; onLaunchingChange?: (launching: boolean) => void;
  launchRefusal?: string | null; loadNotices?: readonly string[];
  beforeLaunch?: (tasks: readonly Task[]) => Promise<boolean>;
}) {
  const readiness = useExecutionLanes(user);
  const [provider, setProvider] = useState("");
  const [retry, setRetry] = useState(true);
  const [provisioning, setProvisioning] = useState<ProvisioningModel | "">("");
  const [busy, setBusy] = useState(false);
  const [batchError, setBatchError] = useState<string | null>(null);
  const [results, setResults] = useState<Record<string, Result>>({});
  const batch = useRef<Record<string, SubmitRunGroupInput> | null>(null);
  const inFlight = useRef(false);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; onLaunchingChange?.(false); };
  }, [onLaunchingChange]);
  const lanes = readiness.data?.lanes;
  const packageJob = packages?.[tasks[0].id];
  const units = packages ? [{ id: "group", title: "Run group" }] : tasks;
  const needsTeam = !packages || Boolean(packageJob?.teamSeats);
  const batchLane = lanes?.find((lane) => lane.provider === "gcpbatch");
  const selected = packages ? batchLane : provider
    ? lanes?.find((lane) => lane.provider === provider)
    : lanes?.find((lane) => lane.supportsTeamHarness && (lane.ready || lane.canPrepare)) ?? lanes?.[0];
  const job = "start" in destination ? destination : undefined;
  const failures = Object.values(results).some((result) => result.error);
  const available = Boolean((selected?.ready || selected?.canPrepare) && (!needsTeam || selected.supportsTeamHarness));

  const disabled = busy || !available || !valid || Boolean(launchRefusal || job?.disabled);

  /** Keep successful groups visible and retry failed requests with their original keys. */
  async function submit() {
    if (inFlight.current || disabled || !selected) return;
    const newBatch = !batch.current;
    inFlight.current = true;
    setBusy(true);
    setBatchError(null);
    onLockChange(true);
    onLaunchingChange?.(true);
    const options = {
      sandbox: selected.provider,
      ...(selected.takesProvisioningModel && provisioning && { sandboxProvisioningModel: provisioning }),
      ...(packages ? { env: packageJob?.env, judgeCredentialId: packageJob?.judgeCredentialId }
        : request.judge && { env: request.judge.env, judgeCredentialId: request.judge.credential_id }),
    };
    try {
      if (newBatch && beforeLaunch && (!await beforeLaunch(tasks) || !mounted.current)) return;
      if ("start" in destination) {
        // The workbench already displays the job submission error beside its run.
        await destination.start(packageJob ? { ...packageJob, ...options }
          : { selection: [], teamSeats: request.tasks[tasks[0].id].seats ?? {}, ...options })
          .catch(() => undefined);
        return;
      }
      await submitGroups(destination, options);
    } catch (error) {
      if (mounted.current) setBatchError(error instanceof Error ? error.message : "Could not launch the team.");
    } finally {
      inFlight.current = false;
      if (mounted.current) {
        setBusy(false);
        onLockChange(Boolean(batch.current));
        onLaunchingChange?.(false);
      }
    }
  }

  /** Freeze each group's request on the first attempt, including the retry key. */
  async function submitGroups(source: BenchmarkSource, options: Pick<SubmitRunGroupInput["run"], "sandbox" | "sandboxProvisioningModel" | "env" | "judgeCredentialId">) {
    const next = batch.current ? { ...results } : {};
    if (!batch.current) {
      batch.current = Object.fromEntries(units.map((task) => {
        const seats = packages ? packageJob?.teamSeats : request.tasks[task.id]?.seats ?? {};
        const input: SubmitRunGroupInput = {
          source, packages, idempotencyKey: crypto.randomUUID(),
          selection: packages ? taskSelection ?? { mode: "subset", taskIds: tasks.map(({ id }) => id) }
            : { mode: "subset", taskIds: [task.id] },
          run: {
            ...options, ...(seats && { teamLineup: wireLineup(seats) }),
            ...(packages && { agents: ["team-harness"] }),
            nAttempts: request.rounds, maxConcurrency: request.concurrency,
            automaticRetryMaxRetries: retry ? 1 : 0,
          },
        };
        return [task.id, input];
      }));
    }
    for (const task of units) {
      if (next[task.id]?.groupId) continue;
      try {
        const group = await submitRunGroup(batch.current[task.id]);
        next[task.id] = { groupId: group.groupId };
      } catch (error) {
        next[task.id] = { error: error instanceof Error ? error.message : "Could not submit this task." };
      }
      if (!mounted.current) break;
      setResults({ ...next });
    }
    if (!Object.values(next).some((result) => result.error)) batch.current = null;
  }

  return <div className="mt-3 grid gap-2 border-t border-border pt-3">
    <div className="flex flex-wrap items-end gap-3">
      <label className="grid gap-1">Execution lane
        <select aria-label="Execution lane" className="rounded border border-border bg-elev px-2 py-1"
          value={selected?.provider ?? ""} disabled={busy || failures || !readiness.data || Boolean(packages)}
          onChange={(event) => setProvider(event.target.value)}>
          {!selected && <option value="">Select a lane</option>}
          {readiness.data?.lanes.map((lane) => <option key={lane.provider} value={lane.provider}>{lane.label}</option>)}
        </select>
      </label>
      {selected?.takesProvisioningModel && <label className="grid gap-1">VM provisioning
        <select aria-label="VM provisioning" className="rounded border border-border bg-elev px-2 py-1"
          value={provisioning} disabled={busy || failures}
          onChange={(event) => setProvisioning(event.target.value as ProvisioningModel | "")}>
          <option value="">Default</option>
          <option value="STANDARD">Standard</option>
          <option value="SPOT">Spot</option>
        </select>
      </label>}
      {"kind" in destination && <label><input type="checkbox" checked={retry} disabled={busy || failures}
        onChange={(event) => setRetry(event.target.checked)} /> Automatic retry</label>}
      <Button type="button" variant="primary" disabled={disabled} onClick={() => void submit()}>
        {busy ? "Submitting…" : failures ? "Retry failed tasks" : "Launch"}
      </Button>
      {failures && <Button type="button" disabled={busy} onClick={() => { batch.current = null; setResults({}); setBatchError(null); onLockChange(false); }}>Edit setup</Button>}
    </div>
    {loadNotices.length > 0 && <p role="status" className="text-muted">{loadNotices.join(" ")}</p>}
    {job?.refusal && <p role="status" className="text-warn">{job.refusal}</p>}
    {launchRefusal && <p role="status" className="text-warn">{launchRefusal}</p>}
    {batchError && <p role="alert" className="text-err">{batchError}</p>}
    {readiness.error && <p role="alert" className="text-err">Could not load execution lanes. <Button type="button" size="sm" onClick={() => void readiness.refetch()}>Retry lanes</Button></p>}
    {packages && readiness.data && !batchLane && <p role="status" className="text-warn">start.sh requires GCP Batch.</p>}
    {selected && needsTeam && !selected.supportsTeamHarness && <p role="status" className="text-warn">This lane does not support team launches yet.</p>}
    {selected && (!needsTeam || selected.supportsTeamHarness) && !selected.ready && <p role="status" className="text-warn">
      {selected.canPrepare ? `${selected.label} prepares automatically` : selected.reason ?? "This lane is not ready."}
    </p>}
    {"kind" in destination && units.map((task) => results[task.id] && <p key={task.id}>
      {task.title}: {results[task.id].groupId
        ? <a className="text-accent underline" href={`${sourceHref(destination)}?view=runs&group=${results[task.id].groupId}`}>{results[task.id].groupId}</a>
        : <span role="alert" className="text-err">{results[task.id].error}</span>}
    </p>)}
  </div>;
}
