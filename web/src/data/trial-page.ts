import { queryOptions, type QueryClient, type QueryFunction } from "@tanstack/react-query";
import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";
import { fetchGrade, fetchTranscript, fetchTrialLinks, jobFromWire, trialDetailFromWire } from "./client";
import { queryKeys } from "./hooks";
import { humanReviewKeys, trialHumanReviewFromWire } from "./human-reviews-client";
import { displaySchema, preparedDisplayQuery, ROOT_TRAJECTORY } from "./prepared-display";
import { trialDetailQuery } from "./trial-detail-query";
import {
  fetchTrialRetryState,
  fetchTrialVerifier,
  gradingsFromWire,
  tracesFromWire,
  trialAnalysisFromWire,
  type PartAnswer,
} from "./trial-stream";

const answerSchema = z.object({ status: z.number().int(), body: z.unknown() });
const trialPageSchema = z.object({ trial_id: z.string(), parts: z.record(z.string(), answerSchema) });

/** The server's `TRIAL_PAGE_GROUPS`, one request each on a page load; the first carries the
 *  detail the page waits for (`test_the_web_reads_every_page_group`). */
export const TRIAL_PAGE_GROUPS = ["identity", "transcript", "verifier", "run", "evaluation"] as const;

/** One read of the trial page's on-load answers (`GET /trials/{id}/page`), filtered by
 *  *search*: a group's parts, or every part without transcript pages. */
export async function fetchTrialPage(trialId: string, signal: AbortSignal | undefined, search: string): Promise<Record<string, PartAnswer>> {
  const response = await fetch(`${API_BASE_URL}/trials/${encodeURIComponent(trialId)}/page?${search}`, { cache: "no-store", signal });
  if (!response.ok) throw new Error(`Trial page read failed (${response.status}).`);
  return trialPageSchema.parse(await response.json()).parts as Record<string, PartAnswer>;
}

/** Hand each panel its own route's answer from the page's group reads, waiting only for the
 *  first; link intent makes one read of every part but transcript pages instead. */
export function trialPageQuery(client: QueryClient, trialId: string, userId: string, intent = false) {
  return queryOptions({
    queryKey: ["trial-page", trialId, userId] as const,
    queryFn: async ({ signal }) => {
      const startedAt = Date.now();
      const earlier = new Map(client.getQueryCache().findAll({ fetchStatus: "fetching" }).map((query) => (
        [query.queryHash, { promise: query.promise, updates: query.state.dataUpdateCount }] as const
      )));
      if (intent) {
        await seedTrialPage(client, trialId, userId, await fetchTrialPage(trialId, signal, "chunks=false"), startedAt, earlier);
        return true;
      }
      const [first, ...rest] = TRIAL_PAGE_GROUPS.map((group) => fetchTrialPage(trialId, signal, `group=${group}`));
      for (const read of rest) read.catch(() => undefined);
      await seedTrialPage(client, trialId, userId, await first!, startedAt, earlier, rest);
      return true;
    },
    // The panels' own keys hold the data; this entry only marks the read as done.
    staleTime: 30_000,
    gcTime: 30_000,
    retry: false,
  });
}

/** The panel reads running when a page read began: each read's promise, and its query's
 *  data update count then. */
export type EarlierReads = ReadonlyMap<string, { promise: Promise<unknown> | undefined; updates: number }>;

/** A panel's answer that the parts leave to the panel's own read. */
const OWN_READ = Symbol("own read");

/** Each panel answer the page read carries: the part that brings it, the panel's key, and
 *  its value from the parts, or `OWN_READ`. */
function pageAnswers(trialId: string, userId: string, detail: ReturnType<typeof trialDetailFromWire>) {
  /** The named part when its status is one a panel reads as an answer. */
  const answer = (parts: Record<string, PartAnswer>, name: string, ...statuses: number[]) => {
    const part = parts[name];
    return part && statuses.includes(part.status) ? part : undefined;
  };
  /** A part's body, or `null` for a 404, as the panel's own fetcher returns it. */
  const found = (part: PartAnswer) => (part.status === 404 ? null : part.body);
  type Parts = Record<string, PartAnswer>;
  const entries: { part: string; key: readonly unknown[]; value: (parts: Parts) => Promise<unknown> }[] = [
    // Review finding shown invalid: a running trial's detail stays stale (staleTime 0) so
    // its header follows the run; its one reread on mount is the read main already made,
    // and a finished trial's detail stays fresh for 30 s from this seed.
    { part: "detail", key: trialDetailQuery(trialId, userId).queryKey, value: async () => detail },
    { part: "detail", key: queryKeys.trialTask(trialId, userId), value: () => fetchTrialLinks(trialId, userId, detail) },
    { part: "detail", key: queryKeys.grade(trialId, userId), value: () => fetchGrade(trialId, userId, detail) },
    { part: "detail", key: ["trial", trialId, "grading-retry", userId], value: () => fetchTrialRetryState(trialId, detail) },
    { part: "rewards", key: ["trial", trialId, "verifier", userId], value: async (parts) => {
      const rewards = answer(parts, "rewards", 200, 404);
      const gradingDetails = answer(parts, "grading_details", 200, 404);
      const regrade = regradeAnswers(parts, detail.task_id);
      // A failed regrade or task file part leaves the verifier to its own read, which retries it.
      const taskFile = parts.task_toml;
      if (!rewards || !gradingDetails || !regrade || (taskFile && ![200, 404].includes(taskFile.status))) return OWN_READ;
      const taskToml = taskFile ? { taskToml: taskFile } : {};
      return fetchTrialVerifier(trialId, true, detail, { rewards, gradingDetails, ...taskToml, ...regrade });
    } },
    { part: "artifacts", key: ["trial", trialId, "traces", userId], value: async (parts) => {
      const artifacts = answer(parts, "artifacts", 200, 404);
      return artifacts ? tracesFromWire(found(artifacts)) : OWN_READ;
    } },
    { part: "gradings", key: ["trial", trialId, "gradings", userId], value: async (parts) => {
      const gradings = answer(parts, "gradings", 200, 404);
      return gradings ? gradingsFromWire(found(gradings)) : OWN_READ;
    } },
    { part: "analysis", key: ["trial", trialId, "analysis", userId], value: async (parts) => {
      const analysis = answer(parts, "analysis", 200, 404);
      if (!analysis) return OWN_READ;
      return analysis.status === 404 ? null : trialAnalysisFromWire(analysis.body);
    } },
    { part: "human_review", key: humanReviewKeys.trial(userId, trialId), value: async (parts) => {
      const review = answer(parts, "human_review", 200);
      return review ? trialHumanReviewFromWire(review.body) : OWN_READ;
    } },
    { part: "display", key: preparedDisplayQuery(trialId, userId, ROOT_TRAJECTORY).queryKey, value: async (parts) => {
      const display = answer(parts, "display", 200);
      return display ? displaySchema.parse(display.body) : OWN_READ;
    } },
  ];
  // A running trial's transcript reads its own route, which follows the run to its end.
  if (detail.finished_at) {
    entries.push({ part: "detail", key: queryKeys.transcript(trialId, userId), value: () => fetchTranscript(trialId, userId, detail) });
  }
  if (detail.job_id) {
    const jobId = detail.job_id;
    entries.push({ part: "job", key: queryKeys.job(jobId, userId), value: async (parts) => {
      const job = answer(parts, "job", 200);
      return job ? jobFromWire(job.body) : OWN_READ;
    } });
  }
  return entries;
}

/** Store each answer *parts* carries as that panel's own read would, unless the panel read
 *  or wrote it after this read began; *rest* are the other group reads, still in flight. */
export async function seedTrialPage(
  client: QueryClient, trialId: string, userId: string, parts: Record<string, PartAnswer>, startedAt: number,
  earlier: EarlierReads, rest: Promise<Record<string, PartAnswer>>[] = [],
) {
  const detailAnswer = parts.detail?.status === 200 ? parts.detail : undefined;
  if (!detailAnswer) return;
  const detail = trialDetailFromWire(detailAnswer.body);
  for (const { part, key, value } of pageAnswers(trialId, userId, detail)) {
    if (!(await claim(client, key, startedAt, earlier))) continue;
    if (part in parts || rest.length === 0) {
      const answer = await value(parts);
      // A running trial's answers move until it ends, so each panel rereads them when shown.
      if (answer !== OWN_READ) client.setQueryData(key, answer, detail.finished_at ? undefined : { updatedAt: 0 });
      continue;
    }
    const carrying = groupCarrying(part, rest);
    /** The panel's answer once its group lands, else the panel's own read once it mounts. */
    const read: QueryFunction = async (context) => {
      const group = await carrying;
      const answer = group ? await value({ ...parts, ...group }) : OWN_READ;
      if (answer !== OWN_READ) return answer;
      const own = client.getQueryCache().find({ queryKey: key, exact: true })?.options.queryFn;
      if (typeof own === "function" && own !== read) return own(context);
      // No panel has mounted yet: undo this read, so the panel reads its route when it does.
      void client.cancelQueries({ queryKey: key, exact: true });
      return new Promise<never>(() => undefined);
    };
    void client.prefetchQuery({ queryKey: key, queryFn: read, retry: false });
  }
}

/** The first of *reads* that carries *part*, or `undefined` once all have settled without. */
function groupCarrying(part: string, reads: Promise<Record<string, PartAnswer>>[]) {
  return new Promise<Record<string, PartAnswer> | undefined>((resolve) => {
    let left = reads.length;
    for (const read of reads) {
      read.then((parts) => { if (part in parts) resolve(parts); }, () => undefined).finally(() => {
        left -= 1;
        if (left === 0) resolve(undefined);
      });
    }
  });
}

/** Whether a page read begun at *startedAt* may store *key*: the panel's own read running
 *  since before then is cancelled, and anything the panel read or wrote later wins. */
async function claim(client: QueryClient, key: readonly unknown[], startedAt: number, earlier: EarlierReads) {
  const query = client.getQueryCache().find({ queryKey: key, exact: true });
  if (!query) return true;
  const before = earlier.get(query.queryHash);
  if (query.state.fetchStatus === "fetching") {
    if (!before || query.promise !== before.promise) return false;
    await client.cancelQueries({ queryKey: key, exact: true });
    return true;
  }
  // One update since then is that earlier read finishing, which this read is newer than.
  return query.state.dataUpdatedAt <= startedAt || (before !== undefined && query.state.dataUpdateCount === before.updates + 1);
}

/** The counted regrade's carried reads for the verifier: `null` for a regrade it cannot
 *  read (404), `undefined` when a part failed, `{}` when the verifier reads it itself. */
function regradeAnswers(parts: Record<string, PartAnswer>, taskId: string | null) {
  const detail = parts.regrade_detail;
  if (!detail) return {};
  if (detail.status === 404) return { regrade: null };
  if (detail.status !== 200) return undefined;
  const regrade = trialDetailFromWire(detail.body);
  if (regrade.task_id !== taskId) return {};
  const rewards = parts.regrade_rewards;
  const gradingDetails = parts.regrade_grading_details;
  if (!rewards || !gradingDetails || ![rewards, gradingDetails].every((part) => [200, 404].includes(part.status))) {
    return undefined;
  }
  return {
    regrade: { detail: regrade, answers: { rewards, gradingDetails, ...(parts.task_toml ? { taskToml: parts.task_toml } : {}) } },
  };
}
