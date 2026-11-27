"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import {
  cancelHarborCheckSweep,
  fetchHarborCheckSweep,
  harborCheckSweepKey,
  runHarborCheckSweep,
  type HarborCheckSweepTask,
  type HarborCheckSweepTaskState,
} from "@/data/harbor-check-sweeps";
import type { BenchmarkSource, SubmitRunGroupInput } from "@/data/run-groups-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";

/** Named flags controlling whether a launch panel offers Run Harbor Checks. */
export interface HarborCheckSweepOfferedOptions {
  source: BenchmarkSource;
  taskSelection: SubmitRunGroupInput["selection"] | undefined;
  campaign: boolean;
  promptArms: boolean;
  isAdmin: boolean;
  offered?: boolean;
}

/** Whether this launch panel offers Run Harbor Checks. */
export function harborCheckSweepOffered({
  source,
  taskSelection,
  campaign,
  promptArms,
  isAdmin,
  offered = true,
}: HarborCheckSweepOfferedOptions): boolean {
  return (
    offered &&
    !campaign &&
    !promptArms &&
    taskSelection !== undefined &&
    (source.kind === "custom" || isAdmin)
  );
}

/** The color of a task's card state on the benchmark list. */
function stateClass(state: HarborCheckSweepTaskState): string {
  switch (state) {
    case "passed":
      return "text-ok";
    case "failed":
    case "stopped":
    case "cancelled":
      return "text-err";
    case "running":
    case "waiting":
    case "running elsewhere":
      return "text-warn";
    case "skipped":
      return "text-muted";
  }
}

/** Run Harbor Checks on the panel's selection, and list each task's card. */
export function HarborCheckSweepControl({
  source,
  devUserId,
  selection,
  disabled,
}: {
  source: BenchmarkSource;
  devUserId: string;
  selection: SubmitRunGroupInput["selection"];
  disabled: boolean;
}) {
  const queryClient = useQueryClient();
  const queryKey = harborCheckSweepKey(devUserId, source);
  const sweep = useQuery({
    queryKey,
    queryFn: ({ signal }) => fetchHarborCheckSweep(source, signal),
  });
  const watchedTaskSubjects = (sweep.data?.tasks ?? [])
    .filter((task) => task.state === "running" || task.state === "running elsewhere")
    .map((task) => liveSubject.harborChecks(task.taskId));
  useLiveSubjects([liveSubject.harborSweep(source.id), ...watchedTaskSubjects], queryKey);
  const press = useMutation({
    mutationFn: () => runHarborCheckSweep(source, selection),
    onSuccess: (next) => queryClient.setQueryData(queryKey, next),
  });
  const cancel = useMutation({
    mutationFn: () => cancelHarborCheckSweep(source),
    onSuccess: (next) => queryClient.setQueryData(queryKey, next),
  });
  const error = press.error ?? cancel.error ?? (sweep.isError ? sweep.error : null);
  const current = sweep.data ?? press.data;
  return (
    <div className="flex flex-col gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <Button
          type="button"
          onClick={() => void press.mutate()}
          disabled={disabled || sweep.isError || press.isPending || current?.status === "running"}
        >
          {press.isPending ? "Starting Harbor checks…" : "Run Harbor Checks"}
        </Button>
        {current?.status === "running" && current.canCancel ? (
          <Button
            type="button"
            variant="ghost"
            onClick={() => void cancel.mutate()}
            disabled={cancel.isPending}
          >
            Cancel Harbor checks
          </Button>
        ) : null}
        {sweep.isError ? (
          <Button
            type="button"
            variant="ghost"
            onClick={() => void sweep.refetch()}
            disabled={sweep.isFetching}
          >
            Retry
          </Button>
        ) : null}
      </div>
      {error ? (
        <p role="alert" className="font-mono text-[11px] text-err">
          {error.message}
        </p>
      ) : null}
      {current?.stopReason ? (
        <p className="font-mono text-[11px] text-err">{current.stopReason}</p>
      ) : null}
      {current && current.tasks.length > 0 ? (
        <ul className="font-mono text-[11px]">
          {current.tasks.map((task) => (
            <SweepTask key={task.taskId} task={task} />
          ))}
        </ul>
      ) : null}
    </div>
  );
}

/** One task's name and the state of its Harbor checks card. */
function SweepTask({ task }: { task: HarborCheckSweepTask }) {
  return (
    <li className={stateClass(task.state)}>
      {task.name || task.taskId} · {task.state}
    </li>
  );
}
