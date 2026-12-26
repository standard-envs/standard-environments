"use client";

import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import type { ProvisioningModel } from "@/data/client";
import { sourceHref, submitRunGroup, type BenchmarkSource, type SubmitRunGroupInput } from "@/data/run-groups-client";
import { useExecutionLanes } from "@/data/run-groups-hooks";
import { wireLineup, type TeamRequest } from "@/data/team-plans-client";

type Task = { id: string; title: string };
type Result = { groupId?: string; error?: string };

/** Launch each task separately so its reviewed seat choices remain independent. */
export function TeamLaunch({
  source, user, tasks, request, confirmed, onLockChange, onLaunchingChange,
  launchRefusal = null, loadNotices = [], beforeLaunch,
}: {
  source: BenchmarkSource; user: string; tasks: readonly Task[]; request: TeamRequest; confirmed: boolean;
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
  const selected = readiness.data?.lanes.find((lane) => lane.provider === (provider || readiness.data?.lanes[0]?.provider));
  const failures = Object.values(results).some((result) => result.error);
  const available = Boolean((selected?.ready || selected?.canPrepare) && selected.supportsTeamHarness);

  /** Keep successful groups visible and retry failed requests with their original keys. */
  async function submit() {
    if (inFlight.current || !available || !confirmed || !selected || launchRefusal) return;
    const newBatch = !batch.current;
    inFlight.current = true;
    setBusy(true);
    setBatchError(null);
    onLockChange(true);
    onLaunchingChange?.(true);
    if (newBatch && beforeLaunch) {
      try {
        const verified = await beforeLaunch(tasks);
        if (!verified || !mounted.current) {
          inFlight.current = false;
          if (mounted.current) {
            setBusy(false);
            onLockChange(false);
            onLaunchingChange?.(false);
          }
          return;
        }
      } catch (error) {
        inFlight.current = false;
        if (!mounted.current) return;
        setBatchError(error instanceof Error ? error.message : "Could not verify model settings.");
        setBusy(false);
        onLockChange(false);
        onLaunchingChange?.(false);
        return;
      }
    }
    if (!batch.current) {
      batch.current = Object.fromEntries(tasks.map((task) => {
        const seats = request.tasks[task.id]?.seats ?? {};
        const input: SubmitRunGroupInput = {
          source, selection: { mode: "subset", taskIds: [task.id] }, idempotencyKey: crypto.randomUUID(),
          run: {
            teamLineup: wireLineup(seats),
            nAttempts: request.rounds, maxConcurrency: request.concurrency, sandbox: selected.provider,
            automaticRetryMaxRetries: retry ? 1 : 0,
            ...(selected.takesProvisioningModel && provisioning && { sandboxProvisioningModel: provisioning }),
            ...(request.judge && { env: request.judge.env, judgeCredentialId: request.judge.credential_id }),
          },
        };
        return [task.id, input];
      }));
    }
    const next = newBatch ? {} : { ...results };
    for (const task of tasks) {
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
    inFlight.current = false;
    if (!mounted.current) return;
    const hasFailures = Object.values(next).some((result) => result.error);
    setBusy(false);
    onLockChange(hasFailures);
    onLaunchingChange?.(false);
    if (!hasFailures) batch.current = null;
  }

  return <div className="mt-3 grid gap-2 border-t border-border pt-3">
    <div className="flex flex-wrap items-end gap-3">
      <label className="grid gap-1">Execution lane
        <select aria-label="Execution lane" className="rounded border border-border bg-elev px-2 py-1"
          value={selected?.provider ?? ""} disabled={busy || failures || !readiness.data}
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
      <label><input type="checkbox" checked={retry} disabled={busy || failures}
        onChange={(event) => setRetry(event.target.checked)} /> Automatic retry</label>
      <Button type="button" variant="primary" disabled={busy || !available || !confirmed || Boolean(launchRefusal)} onClick={() => void submit()}>
        {busy ? "Submitting…" : failures ? "Retry failed tasks" : "Submit team tasks"}
      </Button>
      {failures && <Button type="button" disabled={busy} onClick={() => { batch.current = null; setResults({}); setBatchError(null); onLockChange(false); }}>Edit setup</Button>}
    </div>
    {loadNotices.length > 0 && <p role="status" className="text-muted">{loadNotices.join(" ")}</p>}
    {launchRefusal && <p role="status" className="text-warn">{launchRefusal}</p>}
    {batchError && <p role="alert" className="text-err">{batchError}</p>}
    {readiness.error && <p role="alert" className="text-err">Could not load execution lanes. <Button type="button" size="sm" onClick={() => void readiness.refetch()}>Retry lanes</Button></p>}
    {selected && !selected.supportsTeamHarness && <p role="status" className="text-warn">This lane does not support team launches yet.</p>}
    {selected && selected.supportsTeamHarness && !selected.ready && <p role="status" className="text-warn">
      {selected.canPrepare ? `${selected.label} prepares automatically` : selected.reason ?? "This lane is not ready."}
    </p>}
    {tasks.map((task) => results[task.id] && <p key={task.id}>
      {task.title}: {results[task.id].groupId
        ? <a className="text-accent underline" href={`${sourceHref(source)}?view=runs&group=${results[task.id].groupId}`}>{results[task.id].groupId}</a>
        : <span role="alert" className="text-err">{results[task.id].error}</span>}
    </p>)}
  </div>;
}
