import { fetchApiTrial } from "@/data/client";
import { fetchTrialFileDownload } from "@/data/trial-stream";
import { createTaskRunPageLoader } from "@/data/task-run-page-loader";
import { fetchTaskRunBatch, type TaskRunBatchPage } from "@/data/runs-client";
import { fetchRunGroup } from "@/data/run-groups-client";
import { fetchCampaignTasks } from "@/data/campaigns-client";
import { fetchCustomBenchmarkMembers } from "@/data/custom-benchmarks-client";
import { fetchPublicationTaskPage, type CorpusTask } from "@/data/dataset-client";
import { conversation, type Attempt, type Issue } from "./records";
import reviewed from "./reviewed.json";

export type Scope = {
  id: string; custom: boolean; viewer: string; name: string;
  selected?: readonly string[]; page?: readonly string[]; total: number;
};
export type Source = { kind: "all" | "campaign" | "group"; id: string };
export type Snapshot = {
  attempts: Attempt[]; issues: Issue[]; tasks: number; trials: number;
};

const reviews = new Map(reviewed.map((item) => [item.digest, item]));

/** Re-read authorized members, including tasks outside the current table page. */
async function members(scope: Scope, signal: AbortSignal) {
  const tasks = new Map<string, CorpusTask>();
  for (let offset = 0; ; ) {
    const page = scope.custom
      ? await fetchCustomBenchmarkMembers(scope.id, { offset }, signal)
      : await fetchPublicationTaskPage(scope.id, { offset, limit: 500 }, signal);
    for (const row of page.items) {
      const task = "task" in row ? row.task : row;
      tasks.set(task.id, task);
    }
    offset += page.items.length;
    if (offset >= page.total) return tasks;
    if (!page.items.length) throw new Error("Membership changed. Refresh the benchmark.");
  }
}

/** Resolve the user's optional source through the same authorized reads as the campaign and group pages. */
async function sourceJobs(source: Source, signal: AbortSignal) {
  if (source.kind === "all") return null;
  if (!/^[a-f0-9-]{36}$/i.test(source.id)) throw new Error("Enter a campaign or run group UUID.");
  if (source.kind === "campaign") {
    return new Set((await fetchCampaignTasks(source.id, signal)).map((entry) => entry.jobId));
  }
  return new Set((await fetchRunGroup(source.id, signal)).children.map((entry) => entry.currentJobId ?? entry.jobId));
}

/** Read the attempt's own grade and scrubbed artifact, never a job-level aggregate or display excerpt. */
async function readAttempt(task: CorpusTask, id: string, viewer: string, signal: AbortSignal): Promise<Attempt> {
  const review = reviews.get(task.digest);
  if (!review) throw new Error("Task version outside reviewed scope");
  signal.throwIfAborted();
  const t = await fetchApiTrial(id, viewer);
  if (t.redacted || !t.can_analyze || t.submitted_by !== viewer || t.task_id !== task.id || t.task_digest !== task.digest ||
      t.trial_id !== id || !t.job_id || !t.trial_name) throw new Error("Unavailable evidence or changed task version");
  if (!t.finished_at || t.exception_type || t.attempt_failure || t.attempt_outcome || t.score_reason || t.reward === null ||
      t.solved === null || t.rewards.some((r) => r.status === "errored")) throw new Error("Failed or incomplete grade");
  if (!t.model_name || !t.judge || !t.reward_dimension) throw new Error("Missing model or grading context");
  const scores = t.rewards.filter((item) => item.dimension === t.reward_dimension);
  if (scores.length !== 1 || scores[0].value !== t.reward) throw new Error("Inconsistent reward");
  signal.throwIfAborted();
  const { blob } = await fetchTrialFileDownload(id, t.trial_name + "/agent/trajectory.json");
  const raw = await blob.text();
  let trace: unknown;
  try {
    trace = JSON.parse(raw);
  } catch {
    throw new Error("Invalid trajectory JSON");
  }
  const messages = conversation(trace, review.tools);
  return {
    task: task.id, name: task.name, digest: task.digest, trial: id, job: t.job_id, family: review.family,
    harness: t.agent_name, model: t.resolved_model_name ?? t.model_name,
    judge: JSON.stringify([t.judge, t.reward_dimension]), reward: t.reward, solved: t.solved, messages,
  };
}

/** A retained trial can still report the previous reward while a task is being regraded. */
function settled(page: TaskRunBatchPage | undefined): TaskRunBatchPage {
  if (!page || page.scoresStale || page.scoresUpdating) throw new Error("Grades unavailable or changing. Try again once settled.");
  return page;
}

/** Snapshot submitted trials once on demand. Only reviewed task versions reach the artifact reader. */
export async function loadExport(
  scope: Scope, ids: readonly string[] | undefined, source: Source, signal: AbortSignal,
  onProgress?: (trials: number) => void,
): Promise<Snapshot> {
  const tasks = await members(scope, signal);
  const jobs = await sourceJobs(source, signal);
  const picks = new Set(ids ?? tasks.keys());
  const snapshot: Snapshot = { tasks: picks.size, trials: 0, attempts: [], issues: [] };
  for (const id of picks) {
    const task = tasks.get(id);
    if (!task || !reviews.has(task.digest)) {
      snapshot.issues.push({ task: task?.name ?? id, reason: task ? "Task version outside reviewed scope" : "No longer a member" });
      continue;
    }
    const seen = new Set<string>();
    for (let offset = 0; ; ) {
      const page = settled((await fetchTaskRunBatch([id], 20, signal, offset))?.get(id));
      for (const run of page.items) {
        if (jobs && !jobs.has(run.jobId)) continue;
        if (run.submittedBy !== scope.viewer) {
          snapshot.issues.push({ task: task.name, reason: "Another submitter" });
          continue;
        }
        for (const trial of run.trialIds) {
          if (seen.has(trial)) continue;
          seen.add(trial);
          snapshot.trials++;
          try {
            const attempt = await readAttempt(task, trial, scope.viewer, signal);
            if (attempt.job !== run.jobId) throw new Error("Run identity changed");
            snapshot.attempts.push(attempt);
          } catch (error) {
            signal.throwIfAborted();
            const reason = error instanceof Error && error.constructor === Error ? error.message : "Missing or unreadable trial evidence";
            snapshot.issues.push({ task: task.name, trial, reason });
          }
          onProgress?.(snapshot.trials);
        }
      }
      if (!page.hasMore) break;
      if (page.limit <= 0 || !page.items.length) throw new Error("Run list changed. Preview again.");
      offset += page.limit;
    }
    if (!seen.size) snapshot.issues.push({ task: task.name, reason: "No matching graded trials" });
  }
  return snapshot;
}

/** Recheck only the reviewed sources, so new trials cannot enter the download. */
export async function verifyExport(scope: Scope, rows: Attempt[], source: Source, signal: AbortSignal) {
  const tasks = await members(scope, signal);
  const jobs = await sourceJobs(source, signal);
  for (const row of rows) {
    const task = tasks.get(row.task);
    if (!task || task.digest !== row.digest || (jobs && !jobs.has(row.job))) return false;
    const current = await readAttempt(task, row.trial, scope.viewer, signal);
    if (JSON.stringify(current) !== JSON.stringify(row)) return false;
  }
  // Read task-wide grade flags last. Later attempts never become candidates for this download.
  const loadPage = createTaskRunPageLoader();
  const ids = new Set(rows.map((row) => row.task));
  await Promise.all([...ids].map((id) => loadPage(id, 1, signal, 0).then(settled)));
  return true;
}
