"use client";

import { useQueries } from "@tanstack/react-query";
import { type ComponentProps, type ReactNode, useCallback, useRef, useState } from "react";

import type { VerifierModes } from "@/contracts";
import { sourceHref, submitRunGroup, type BenchmarkSource } from "@/data/run-groups-client";
import type { RunLaunchRequest } from "@/data/run-setup";
import { startShBody } from "@/data/start-env-client";
import { startEnvQuery } from "@/data/start-env-query";
import { wireLineup } from "@/data/team-plans-client";
import { mayRunStartSh, TEAM_HARNESS } from "@/lib/team-run";
import { StartShSetup } from "./start-sh-setup";
import { TeamSetup } from "./team-planner";

type Version = ComponentProps<typeof TeamSetup>["tasks"][number] & {
  contributorId?: string; verifierModes?: VerifierModes | null;
};
type Shared = { devUserId: string; onLaunchingChange?: (launching: boolean) => void };

/** A benchmark selection's setup: each package the person added runs its own start.sh, the rest launch as before. */
export function BenchmarkTeamSetup({ tasks, source, children, onLaunchingChange, ...shared }: {
  tasks: readonly Version[]; children: ReactNode;
  /** Absent for a prompt comparison, whose arms share one launch, so no package runs by its script there. */
  source?: BenchmarkSource;
} & Shared) {
  const own = source ? tasks.filter((task) => mayRunStartSh(task.tags) && task.contributorId === shared.devUserId) : [];
  const reads = useQueries({ queries: own.map(({ id }) => startEnvQuery(id, shared.devUserId)) });
  const packages = own.filter((_, index) => reads[index].data || reads[index].isError);
  const reading = reads.some((read) => read.isPending);
  const rest = tasks.filter((task) => !own.includes(task) || reads[own.indexOf(task)].data === null);
  const teams = rest.some((task) => task.tags?.includes(TEAM_HARNESS));
  const launching = useRef(new Set<string>());
  /** Hold the selection until every setup that started a launch has its answer. Stable, as `TeamLaunch` resets on a new one. */
  const hold = useCallback((setup: string, busy: boolean) => {
    launching.current[busy ? "add" : "delete"](setup);
    onLaunchingChange?.(launching.current.size > 0);
  }, [onLaunchingChange]);
  const holdRest = useCallback((busy: boolean) => hold("rest", busy), [hold]);
  return <>
    {source && packages.map((task) => <PackageSetup key={`${shared.devUserId}:${task.id}`} task={task} source={source} hold={hold} {...shared} />)}
    {reading && <p className="p-3 text-xs text-muted">Reading team workflows…</p>}
    {/* The ordinary launcher runs the whole selection, so it stays away from one that holds a package. Beside a team,
        `TeamSetup` never mounts it, so a package and a team started here each launch alone. */}
    {teams || (!packages.length && !reading) ? <TeamSetup tasks={rest} source={source} onLaunchingChange={holdRest} {...shared}>{children}</TeamSetup>
      : rest.length > 0 && packages.length > 0 && <p className="p-3 text-xs text-warn">
        Only the {packages.length} tasks above are included. Select ordinary tasks separately to run them.
      </p>}
  </>;
}

/** One package's start.sh setup; Run submits it as a run group of its own. */
function PackageSetup({ task, devUserId, source, hold }: {
  task: Version; devUserId: string; source: BenchmarkSource; hold: (setup: string, busy: boolean) => void;
}) {
  const onLaunchingChange = useCallback((launching: boolean) => hold(task.id, launching), [hold, task.id]);
  const [rounds, setRounds] = useState("1");
  const [parallel, setParallel] = useState("1");
  const [busy, setBusy] = useState(false);
  const [groupId, setGroupId] = useState<string>();
  const [error, setError] = useState<string | null>(null);
  const attempt = useRef<{ sent: string; key: string } | null>(null);
  const valid = [rounds, parallel].every((value) => Number.isSafeInteger(Number(value)) && Number(value) > 0);

  /** Submit the setup, sending an unchanged failed request again under its first key. */
  async function start(request: RunLaunchRequest) {
    const run = {
      sandbox: "gcpbatch", nAttempts: Number(rounds), maxConcurrency: Number(parallel),
      // A retry would run and bill the whole team again, so a person starts one.
      automaticRetryMaxRetries: 0,
      startSh: { [task.id]: startShBody(request.startEnv, request.startArgs) ?? {} },
      ...(request.teamSeats && { teamLineup: wireLineup(request.teamSeats) }),
      ...(request.env && { env: request.env }),
      ...(request.judgeCredentialId && { judgeCredentialId: request.judgeCredentialId }),
    };
    const sent = JSON.stringify(run);
    if (attempt.current?.sent !== sent) attempt.current = { sent, key: crypto.randomUUID() };
    setBusy(true);
    setError(null);
    onLaunchingChange(true);
    try {
      const group = await submitRunGroup({
        source, selection: { mode: "subset", taskIds: [task.id] }, idempotencyKey: attempt.current.key, run,
      });
      attempt.current = null;
      setGroupId(group.groupId);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not submit this task.");
    } finally {
      setBusy(false);
      onLaunchingChange(false);
    }
  }

  return <section aria-label={`${task.title} setup`} className="border-b border-border">
    <StartShSetup taskId={task.id} contributorId={devUserId} devUserId={devUserId} verifierModes={task.verifierModes}
      start={start} disabled={busy || !valid}
      refusal={valid ? null : "Enter positive whole numbers for rounds and concurrency."}>
      {(startSh) => <>
        {startSh && <div className="flex flex-wrap items-end gap-3 px-4 pt-3 text-xs">
          <label className="grid gap-1">Rounds
            <input className="input w-24" type="number" min={1} value={rounds} onChange={(event) => setRounds(event.target.value)} />
          </label>
          <label className="grid gap-1">Max concurrent trials
            <input className="input w-32" type="number" min={1} value={parallel} onChange={(event) => setParallel(event.target.value)} />
          </label>
        </div>}
        <TeamSetup tasks={[task]} devUserId={devUserId} source={source} onLaunchingChange={onLaunchingChange} startSh={startSh}>
          {null}
        </TeamSetup>
      </>}
    </StartShSetup>
    {error && <p role="alert" className="px-4 pb-3 text-xs text-err">{error}</p>}
    {groupId && <p className="px-4 pb-3 text-xs">
      {task.title}: <a className="text-accent underline" href={`${sourceHref(source)}?view=runs&group=${groupId}`}>{groupId}</a>
    </p>}
  </section>;
}
