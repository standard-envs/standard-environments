import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";

import { ApiRequestError, requestErrorDetail } from "./client";
import { queryKeys } from "./hooks";

/** What a card belongs to: a task version, or a draft at the revision its presser saw. */
export type HarborChecksSubject =
  | { readonly kind: "task"; readonly id: string }
  | { readonly kind: "draft"; readonly id: string; readonly revisionId: string };

const lineSchema = z.object({
  number: z.number(),
  step: z.string(),
  label: z.string(),
  passed: z.boolean().nullable(),
  result: z.string(),
});

const runSchema = z.object({
  job_id: z.string(),
  digest: z.string(),
  agent: z.string(),
  model: z.string(),
  harbor_version: z.string(),
  job_status: z.string(),
  created_at: z.string(),
  recorded_at: z.string().nullable(),
  lines: z.array(lineSchema),
  report: z.record(z.string(), z.unknown()).nullable(),
  nop_trial_id: z.string().nullable(),
  oracle_trial_id: z.string().nullable(),
  judge: z.string().nullish(),
  judge_needed: z.boolean().nullish(),
});

const cardSchema = z.object({
  state: z.enum(["none", "running", "failed_lines", "passed"]),
  can_run: z.boolean(),
  has_pick: z.boolean().default(false),
  refusal: z.string().nullish(),
  estimated_usd: z.number(),
  run: runSchema.nullable().optional(),
});

/** One numbered line; `passed` is null until the run reaches its step. */
export type HarborChecksLine = z.infer<typeof lineSchema>;

/** A version's card: its state, whether the viewer may press, and the latest run. */
export type HarborChecksCard = {
  readonly state: "none" | "running" | "failed_lines" | "passed";
  readonly canRun: boolean;
  /** The switch lets the viewer press and a pick is in place for it; otherwise `refusal` says why not. */
  readonly hasPick: boolean;
  readonly refusal: string | null;
  readonly estimatedUsd: number;
  readonly run: {
    readonly jobId: string;
    readonly agent: string;
    readonly model: string;
    readonly harborVersion: string;
    readonly recordedAt: string | null;
    readonly lines: readonly HarborChecksLine[];
    readonly report: Record<string, unknown> | null;
    readonly nopTrialId: string | null;
    readonly oracleTrialId: string | null;
    /** The judge the grader ran with ("claude-code claude-sonnet-5-5 medium"), or null for none. */
    readonly judge: string | null;
    /** The task's grader calls an AI judge; null for a run from before this was recorded. */
    readonly judgeNeeded: boolean | null;
  } | null;
};

/** The card's route for a task version or a draft. */
function path(subject: HarborChecksSubject): string {
  return `${API_BASE_URL}/${subject.kind === "task" ? "tasks" : "drafts"}/${encodeURIComponent(subject.id)}/harbor-checks`;
}

/** The API's card, in the names the page uses. */
function fromWire(payload: unknown): HarborChecksCard {
  const card = cardSchema.parse(payload);
  const run = card.run ?? null;
  return {
    state: card.state,
    canRun: card.can_run,
    hasPick: card.has_pick,
    refusal: card.refusal ?? null,
    estimatedUsd: card.estimated_usd,
    run: run && {
      jobId: run.job_id,
      agent: run.agent,
      model: run.model,
      harborVersion: run.harbor_version,
      recordedAt: run.recorded_at,
      lines: run.lines,
      report: run.report,
      nopTrialId: run.nop_trial_id,
      oracleTrialId: run.oracle_trial_id,
      judge: run.judge ?? null,
      judgeNeeded: run.judge_needed ?? null,
    },
  };
}

/** Read a version's card; anyone who can see the version may. */
export async function fetchHarborChecks(subject: HarborChecksSubject, signal?: AbortSignal): Promise<HarborChecksCard> {
  // A draft's card is read for the revision its cache key names, not whichever is current.
  const url = subject.kind === "draft" ? `${path(subject)}?revision_id=${encodeURIComponent(subject.revisionId)}` : path(subject);
  const response = await fetch(url, { signal });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new ApiRequestError(requestErrorDetail(payload, response.status, "Harbor checks"), response.status);
  return fromWire(payload);
}

/** Queue nop, oracle, analyze, check and lint on the pick the switch names; the server finds the task's judge. */
export async function runHarborChecks(subject: HarborChecksSubject): Promise<HarborChecksCard> {
  const response = await fetch(path(subject), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(subject.kind === "draft" ? { expected_revision_id: subject.revisionId } : {}),
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new Error(requestErrorDetail(payload, response.status, "Harbor checks"));
  return fromWire(payload);
}

/** The card's cache key; a draft's card is per revision. */
export function harborChecksKey(devUserId: string, subject: HarborChecksSubject) {
  return ["harbor-checks", devUserId, subject.kind, subject.id, subject.kind === "draft" ? subject.revisionId : null] as const;
}

/** The page's reads that a recorded run changes: the task's gate rows, or the draft's Submit gate. */
function viewKeys(devUserId: string, subject: HarborChecksSubject) {
  return subject.kind === "task"
    ? [queryKeys.task(subject.id), queryKeys.previewWorkspace(subject.id, devUserId)]
    : [queryKeys.draftAuthoring(subject.id, devUserId), queryKeys.forkComparisonDraft(subject.id, devUserId)];
}

/** A version's card, re-read when a run is queued or recorded, and the press that queues one. */
export function useHarborChecks(devUserId: string, subject: HarborChecksSubject) {
  const queryClient = useQueryClient();
  const queryKey = harborChecksKey(devUserId, subject);
  useLiveSubjects([liveSubject.harborChecks(subject.id)], queryKey);
  const card = useQuery({ queryKey, queryFn: ({ signal }) => fetchHarborChecks(subject, signal) });
  // The first read only notes what was there; a run recorded after it refreshes the page.
  // Review finding shown invalid: one subject runs one job at a time, each for minutes,
  // so two recordings never share this microsecond `recorded_at`.
  const recordedAt = card.data ? card.data.run?.recordedAt ?? null : undefined;
  // Review finding shown invalid: a remount first reads the cached card (it outlives the
  // 30 s stale time), so the baseline is the old recording; the stream re-reads a subject
  // it newly hears on ready, so a run recorded while unmounted still refreshes the views.
  const seen = useRef<string | null | undefined>(undefined);
  const views = JSON.stringify(viewKeys(devUserId, subject));
  useEffect(() => {
    if (recordedAt === undefined) return;
    const before = seen.current;
    seen.current = recordedAt;
    if (before === undefined || recordedAt === null || recordedAt === before) return;
    for (const key of JSON.parse(views) as unknown[][]) void queryClient.invalidateQueries({ queryKey: key });
  }, [queryClient, recordedAt, views]);
  // The pressed subject rides as the variables, so a draft that moves mid-press keeps its answer.
  const run = useMutation({
    mutationFn: (pressed: HarborChecksSubject) => runHarborChecks(pressed),
    onSuccess: (next, pressed) => queryClient.setQueryData(harborChecksKey(devUserId, pressed), next),
  });
  return { card, run };
}
