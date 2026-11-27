import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";
import type { BenchmarkSource } from "@/data/run-groups-client";
import type { SubmitRunGroupInput } from "@/data/run-groups-client";

import { requestErrorDetail } from "./client";

const sweepStatusSchema = z.enum(["running", "done", "stopped", "cancelled"]);
const sweepTaskStateSchema = z.enum([
  "passed",
  "failed",
  "running",
  "waiting",
  "skipped",
  "stopped",
  "cancelled",
  "running elsewhere",
]);

/** Closed status values a benchmark Harbor-checks sweep transitions through. */
export type HarborCheckSweepStatus = z.infer<typeof sweepStatusSchema>;

/** Closed card state labels emitted by the sweep read API. */
export type HarborCheckSweepTaskState = z.infer<typeof sweepTaskStateSchema>;

const taskSchema = z.object({
  task_id: z.string(),
  name: z.string(),
  state: sweepTaskStateSchema,
  job_id: z.string().nullable(),
  passed: z.boolean().nullable(),
});

const sweepSchema = z.object({
  sweep_id: z.string(),
  status: sweepStatusSchema,
  stop_reason: z.string().nullable(),
  can_cancel: z.boolean(),
  tasks: z.array(taskSchema),
});

/** One task on a benchmark sweep and the state of its card. */
export type HarborCheckSweepTask = {
  readonly taskId: string;
  readonly name: string;
  readonly state: HarborCheckSweepTaskState;
  readonly jobId: string | null;
  readonly passed: boolean | null;
};

/** The sweep the benchmark page lists. */
export type HarborCheckSweep = {
  readonly sweepId: string;
  readonly status: HarborCheckSweepStatus;
  readonly stopReason: string | null;
  readonly canCancel: boolean;
  readonly tasks: readonly HarborCheckSweepTask[];
};

/** The sweep's route for a library benchmark or a custom one. */
export function harborCheckSweepPath(source: BenchmarkSource): string {
  const root = source.kind === "dataset" ? "datasets" : "custom-benchmarks";
  return `${API_BASE_URL}/${root}/${encodeURIComponent(source.id)}/harbor-checks`;
}

/** The selection the launch panel already holds, in the API's names. */
function wireSelection(selection: SubmitRunGroupInput["selection"]) {
  return selection.mode === "all"
    ? { mode: "all" as const }
    : { mode: "subset" as const, task_ids: selection.taskIds };
}

/** The API's sweep, in the names the page uses. */
function fromWire(payload: unknown): HarborCheckSweep {
  const sweep = sweepSchema.parse(payload);
  return {
    sweepId: sweep.sweep_id,
    status: sweep.status,
    stopReason: sweep.stop_reason,
    canCancel: sweep.can_cancel,
    tasks: sweep.tasks.map((task) => ({
      taskId: task.task_id,
      name: task.name,
      state: task.state,
      jobId: task.job_id,
      passed: task.passed,
    })),
  };
}

/** Read the latest sweep; a benchmark that has none answers null. */
export async function fetchHarborCheckSweep(
  source: BenchmarkSource,
  signal?: AbortSignal,
): Promise<HarborCheckSweep | null> {
  const response = await fetch(harborCheckSweepPath(source), { signal });
  if (response.status === 404) return null;
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new Error(requestErrorDetail(payload, response.status, "Harbor checks"));
  return fromWire(payload);
}

/** Queue Harbor checks on the current selection, one task at a time. */
export async function runHarborCheckSweep(
  source: BenchmarkSource,
  selection: SubmitRunGroupInput["selection"],
): Promise<HarborCheckSweep> {
  const response = await fetch(harborCheckSweepPath(source), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ selection: wireSelection(selection) }),
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new Error(requestErrorDetail(payload, response.status, "Harbor checks"));
  return fromWire(payload);
}

/** Stop enqueueing and cancel the in-flight job; finished cards stay. */
export async function cancelHarborCheckSweep(source: BenchmarkSource): Promise<HarborCheckSweep> {
  const response = await fetch(`${harborCheckSweepPath(source)}/cancel`, { method: "POST" });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new Error(requestErrorDetail(payload, response.status, "Harbor checks"));
  return fromWire(payload);
}

/** The sweep's cache key for one benchmark and the signed-in user. */
export function harborCheckSweepKey(devUserId: string, source: BenchmarkSource) {
  return ["harbor-check-sweep", devUserId, source.kind, source.id] as const;
}
