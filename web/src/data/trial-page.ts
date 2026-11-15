import { queryOptions, type QueryClient } from "@tanstack/react-query";
import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";
import { fetchGrade, fetchTranscript, fetchTrialLinks, jobFromWire, trialDetailFromWire } from "./client";
import { queryKeys } from "./hooks";
import { humanReviewKeys, trialHumanReviewFromWire } from "./human-reviews-client";
import {
  checkedChunkPage,
  displaySchema,
  preparedChunksQuery,
  preparedDisplayQuery,
  ROOT_TRAJECTORY,
  type DisplayChunkPage,
} from "./prepared-display";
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

/** Every route answer the trial page shows on load, read once (`GET /trials/{id}/page`);
 *  *chunks* false leaves the transcript's first-step pages to the viewer. */
export async function fetchTrialPage(trialId: string, signal?: AbortSignal, chunks = true): Promise<Record<string, PartAnswer>> {
  const query = chunks ? "" : "?chunks=false";
  const response = await fetch(`${API_BASE_URL}/trials/${encodeURIComponent(trialId)}/page${query}`, { cache: "no-store", signal });
  if (!response.ok) throw new Error(`Trial page read failed (${response.status}).`);
  return trialPageSchema.parse(await response.json()).parts as Record<string, PartAnswer>;
}

/** Hand each panel its own route's answer from one page read; a missing or refused answer
 *  leaves the panel to its route, and a link-intent read leaves out transcript pages. */
export function trialPageQuery(client: QueryClient, trialId: string, userId: string, intent = false) {
  return queryOptions({
    queryKey: ["trial-page", trialId, userId] as const,
    queryFn: async ({ signal }) => {
      const startedAt = Date.now();
      const earlier = new Map(client.getQueryCache().findAll({ fetchStatus: "fetching" }).map((query) => (
        [query.queryHash, { promise: query.promise, updates: query.state.dataUpdateCount }] as const
      )));
      const parts = await fetchTrialPage(trialId, signal, !intent);
      await seedTrialPage(client, trialId, userId, parts, startedAt, earlier);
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

/** Store each carried answer as that panel's own read would, unless the panel read or wrote
 *  its own answer after this page read began. */
export async function seedTrialPage(
  client: QueryClient, trialId: string, userId: string, parts: Record<string, PartAnswer>, startedAt: number,
  earlier: EarlierReads,
) {
  /** The named part when its status is one a panel reads as an answer. */
  const answer = (name: string, ...statuses: number[]) => {
    const part = parts[name];
    return part && statuses.includes(part.status) ? part : undefined;
  };
  /** A part's body, or `null` for a 404, as the panel's own fetcher returns it. */
  const found = (part: PartAnswer) => (part.status === 404 ? null : part.body);
  const detailAnswer = answer("detail", 200);
  if (!detailAnswer) return;
  const detail = trialDetailFromWire(detailAnswer.body);
  /** Store one panel's answer unless the panel read or wrote it after this read began;
   *  a running trial's answers are stored stale, so each panel rereads them when shown. */
  const put = async (key: readonly unknown[], value: unknown) => {
    if (!(await claim(client, key, startedAt, earlier))) return;
    client.setQueryData(key, value, detail.finished_at ? undefined : { updatedAt: 0 });
  };
  // Review finding shown invalid: a running trial's detail stays stale (staleTime 0) so
  // its header follows the run; its one reread on mount is the read main already made,
  // and a finished trial's detail stays fresh for 30 s from this seed.
  await put(trialDetailQuery(trialId, userId).queryKey, detail);
  await put(queryKeys.trialTask(trialId, userId), await fetchTrialLinks(trialId, userId, detail));
  // A running trial's transcript reads its own route, which follows the run to its end.
  if (detail.finished_at) await put(queryKeys.transcript(trialId, userId), await fetchTranscript(trialId, userId, detail));
  await put(queryKeys.grade(trialId, userId), await fetchGrade(trialId, userId, detail));
  await put(["trial", trialId, "grading-retry", userId], await fetchTrialRetryState(trialId, detail));
  const rewards = answer("rewards", 200, 404);
  const gradingDetails = answer("grading_details", 200, 404);
  const regrade = regradeAnswers(parts, detail.task_id);
  // A failed regrade part leaves the verifier to its own read, which follows the regrade.
  if (rewards && gradingDetails && regrade) {
    await put(["trial", trialId, "verifier", userId], await fetchTrialVerifier(
      trialId, true, detail, {
        rewards, gradingDetails, ...(parts.task_toml ? { taskToml: parts.task_toml } : {}), ...regrade,
      },
    ));
  }
  const artifacts = answer("artifacts", 200, 404);
  if (artifacts) await put(["trial", trialId, "traces", userId], tracesFromWire(found(artifacts)));
  const gradings = answer("gradings", 200, 404);
  if (gradings) await put(["trial", trialId, "gradings", userId], gradingsFromWire(found(gradings)));
  const analysis = answer("analysis", 200, 404);
  if (analysis) {
    await put(["trial", trialId, "analysis", userId], analysis.status === 404 ? null : trialAnalysisFromWire(analysis.body));
  }
  const review = answer("human_review", 200);
  if (review) await put(humanReviewKeys.trial(userId, trialId), trialHumanReviewFromWire(review.body));
  const job = answer("job", 200);
  if (job && detail.job_id) await put(queryKeys.job(detail.job_id, userId), jobFromWire(job.body));
  const display = answer("display", 200);
  if (!display) return;
  const metadata = displaySchema.parse(display.body);
  await put(preparedDisplayQuery(trialId, userId, ROOT_TRAJECTORY).queryKey, metadata);
  seedChunks(client, trialId, userId, metadata.revision, answer("chunks", 200));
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

/** Store the carried chunk pages, which run from the first until one completes a step. */
function seedChunks(client: QueryClient, trialId: string, userId: string, revision: string | null, chunks?: PartAnswer) {
  if (!chunks || !revision || !Array.isArray(chunks.body) || chunks.body.length === 0) return;
  const chunkKey = preparedChunksQuery(trialId, userId, ROOT_TRAJECTORY, revision).queryKey;
  // A revision's pages never change, so pages the viewer already loaded are kept.
  if (client.getQueryData(chunkKey)) return;
  const pageParams: number[] = [];
  const pages: DisplayChunkPage[] = [];
  try {
    for (const body of chunks.body) {
      const offset = pages.at(-1)?.next_offset ?? 0;
      pages.push(checkedChunkPage(body, revision, offset));
      pageParams.push(offset);
    }
  } catch {
    // A page that fails its checks is left to the viewer's own read, which reports it.
    return;
  }
  client.setQueryData(chunkKey, { pages, pageParams });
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
