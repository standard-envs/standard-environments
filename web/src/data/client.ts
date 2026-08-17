/**
 * The API seam.
 *
 * Every function here is the shape of an eventual `openapi-fetch` call
 * against the FastAPI server (SPEC §6.1, §7). Today they resolve fixtures
 * behind a small delay so loading states are real. Swapping in the generated
 * client is a change to this file only — the TanStack Query hooks, the host,
 * and every module stay untouched, because none of them know where data comes
 * from.
 *
 * Mutations mutate the in-memory store so optimistic paths and invalidation
 * behave like the real thing.
 */

import type {
  CriteriaSet,
  GradeReport,
  Task,
  TaskSummary,
  Transcript,
  TrialSummary,
} from "@/contracts";

import * as fixtures from "./fixtures";

const LATENCY_MS = 120;

function delay<T>(value: T): Promise<T> {
  return new Promise((resolve) => setTimeout(() => resolve(value), LATENCY_MS));
}

/** Mutable dev store. Replaced wholesale by the server. */
const store = {
  task: { ...fixtures.task } as Task,
  criteria: {
    ...fixtures.criteria,
    criteria: [...fixtures.criteria.criteria],
  } as CriteriaSet,
  grade: { ...fixtures.grade, entries: [...fixtures.grade.entries] } as GradeReport,
};

export async function fetchTaskList(): Promise<readonly TaskSummary[]> {
  return delay(fixtures.taskList);
}

export async function fetchTask(taskId: string): Promise<Task> {
  if (taskId !== store.task.id) {
    const summary = fixtures.taskList.find((t) => t.id === taskId);
    if (!summary) throw new Error(`Task ${taskId} not found`);
    // Other rows in the list are index-only in the fixtures; render the one
    // fully-authored task's shape with the summary's identity.
    return delay({
      ...store.task,
      id: summary.id,
      org: summary.org,
      name: summary.name,
      title: summary.title,
      state: summary.state,
      version: summary.version,
    });
  }
  return delay(store.task);
}

export async function fetchCriteria(_taskId: string): Promise<CriteriaSet> {
  void _taskId;
  return delay(store.criteria);
}

export async function fetchTrials(_taskId: string): Promise<readonly TrialSummary[]> {
  void _taskId;
  return delay(fixtures.trials);
}

export async function fetchTranscript(trialId: string): Promise<Transcript> {
  return delay({ ...fixtures.transcript, trialId });
}

export async function fetchGrade(trialId: string): Promise<GradeReport> {
  return delay({ ...store.grade, trialId });
}

/* ── mutations ────────────────────────────────────────────────────────── */

export async function setTaskInstruction(
  taskId: string,
  instruction: string,
): Promise<void> {
  void taskId;
  store.task = { ...store.task, instruction, updatedAt: new Date().toISOString() };
  await delay(undefined);
}

export async function setTaskTitle(taskId: string, title: string): Promise<void> {
  void taskId;
  store.task = { ...store.task, title };
  await delay(undefined);
}

export async function setCriterionWeight(
  taskId: string,
  criterionId: string,
  weight: number,
): Promise<void> {
  void taskId;
  store.criteria = {
    ...store.criteria,
    criteria: store.criteria.criteria.map((c) =>
      c.id === criterionId ? { ...c, weight } : c,
    ),
  };
  await delay(undefined);
}

export async function setCriterionStatement(
  taskId: string,
  criterionId: string,
  statement: string,
): Promise<void> {
  void taskId;
  store.criteria = {
    ...store.criteria,
    criteria: store.criteria.criteria.map((c) =>
      c.id === criterionId ? { ...c, statement } : c,
    ),
  };
  await delay(undefined);
}

export async function removeCriterion(
  taskId: string,
  criterionId: string,
): Promise<void> {
  void taskId;
  store.criteria = {
    ...store.criteria,
    criteria: store.criteria.criteria.filter((c) => c.id !== criterionId),
  };
  await delay(undefined);
}

export async function setGroundTruth(
  trialId: string,
  criterionId: string,
  score: number,
): Promise<void> {
  void trialId;
  store.grade = {
    ...store.grade,
    entries: store.grade.entries.map((e) =>
      e.criterionId === criterionId ? { ...e, groundTruth: score } : e,
    ),
  };
  await delay(undefined);
}
