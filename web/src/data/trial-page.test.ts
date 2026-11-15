import { QueryClient } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";

import { fetchApiTrial, fetchJob, fetchTrialLinks } from "./client";
import { queryKeys } from "./hooks";
import { fetchTrialHumanReview, humanReviewKeys } from "./human-reviews-client";
import { preparedChunksQuery, preparedDisplayQuery, type DisplayChunkPage } from "./prepared-display";
import { trialDetailQuery } from "./trial-detail-query";
import { trialPageQuery } from "./trial-page";
import { trialVerifierQuery } from "./trial-verifier-query";
import { fetchTrialAnalysis, fetchTrialGradings, fetchTrialTraces, fetchTrialVerifier } from "./trial-stream";

const TRIAL = "3806df7b-7112-4f63-b9ae-315e40d8d529";
const JOB = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
const TASK = "0d3c1f6e-2b8a-4c9d-9e1f-5a6b7c8d9e0f";
const USER = "dev-admin";
const REVISION = "rev-1";

/** Each on-load route's answer, shaped as the API serializes it. */
const ROUTES: Record<string, { status: number; body: unknown }> = {
  [`/trials/${TRIAL}`]: { status: 200, body: {
    trial_id: TRIAL, task_id: TASK, job_id: JOB, agent_name: "claude-code", model_name: "claude-sonnet-5",
    exception_type: null, started_at: "2026-11-14T10:00:00Z", finished_at: "2026-11-14T10:03:18Z", cost_usd: 0.96,
    can_analyze: true, rewards: [{ dimension: "reward", value: 1, status: "scored", error: null }],
    harbor_payload: { agent_result: { n_input_tokens: 10 } },
  } },
  [`/trials/${TRIAL}/rewards`]: { status: 200, body: [{ dimension: "reward", value: 1, status: "scored" }] },
  [`/trials/${TRIAL}/grading-details`]: { status: 200, body: { details: null, errors: [], evidence_invalid: false } },
  [`/trials/${TRIAL}/gradings`]: { status: 200, body: [] },
  [`/trials/${TRIAL}/analysis`]: { status: 404, body: { detail: "No analysis for this trial." } },
  [`/trials/${TRIAL}/artifacts`]: { status: 200, body: [] },
  [`/trials/${TRIAL}/human-review`]: { status: 200, body: { trial_id: TRIAL, job_id: JOB, human_preference: null, decisions: [], leaders: [] } },
  [`/jobs/${JOB}`]: { status: 200, body: {
    job_id: JOB, task_id: TASK, submitted_at: "2026-11-14T09:59:00Z", submitted_by: USER, kind: "run", status: "succeeded",
    trial_ids: [TRIAL],
  } },
  [`/tasks/${TASK}/file`]: { status: 200, body: { path: "task.toml", content: "[metadata]\ngrading_type = \"rubric\"\n", digest: "sha256:0", size_bytes: 36, mode: "0644" } },
  [`/trials/${TRIAL}/display`]: { status: 200, body: { state: "ready", revision: REVISION, metadata: { step_count: 1 }, chunk_count: 1, total_bytes: 40, reason: null } },
  [`/trials/${TRIAL}/display/chunks`]: { status: 200, body: { state: "ready", revision: REVISION, next_offset: null, chunks: [
    { chunk_index: 0, step_index: 0, part_index: 0, part_count: 1, content: JSON.stringify({ step_id: 0, source: "user", message: "hi" }) },
  ] } },
};

/** The page read's answer: each part keyed as `GET /trials/{id}/page` names it. */
const PAGE = { trial_id: TRIAL, parts: {
  detail: ROUTES[`/trials/${TRIAL}`], rewards: ROUTES[`/trials/${TRIAL}/rewards`],
  grading_details: ROUTES[`/trials/${TRIAL}/grading-details`], gradings: ROUTES[`/trials/${TRIAL}/gradings`],
  analysis: ROUTES[`/trials/${TRIAL}/analysis`], artifacts: ROUTES[`/trials/${TRIAL}/artifacts`],
  human_review: ROUTES[`/trials/${TRIAL}/human-review`], job: ROUTES[`/jobs/${JOB}`],
  task_toml: ROUTES[`/tasks/${TASK}/file`], display: ROUTES[`/trials/${TRIAL}/display`],
  chunks: { status: 200, body: [ROUTES[`/trials/${TRIAL}/display/chunks`]!.body] },
} };

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

/** Serve requests by path, recording each one. */
function serve(answers: Record<string, { status: number; body: unknown }>) {
  const paths: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL) => {
    const path = new URL(String(url), "http://api").pathname.replace(/^\/api\/ge/, "");
    paths.push(path);
    const answer = answers[path];
    if (!answer) throw new Error(`Unexpected read: ${path}`);
    return Response.json(answer.body, { status: answer.status });
  }));
  return paths;
}

it("hands every panel the same value its own route read gives, from one request", async () => {
  serve(ROUTES);
  const detail = await fetchApiTrial(TRIAL, USER);
  const expected = {
    detail,
    links: await fetchTrialLinks(TRIAL, USER, detail),
    verifier: await fetchTrialVerifier(TRIAL, true, detail),
    traces: await fetchTrialTraces(TRIAL),
    gradings: await fetchTrialGradings(TRIAL),
    analysis: await fetchTrialAnalysis(TRIAL),
    review: await fetchTrialHumanReview(TRIAL),
    job: await fetchJob(JOB),
    display: await new QueryClient().fetchQuery(preparedDisplayQuery(TRIAL, USER)),
  };
  vi.unstubAllGlobals();

  const paths = serve({ [`/trials/${TRIAL}/page`]: { status: 200, body: PAGE } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await client.fetchQuery(trialPageQuery(client, TRIAL, USER));

  expect(paths).toEqual([`/trials/${TRIAL}/page`]);
  expect(client.getQueryData(trialDetailQuery(TRIAL, USER).queryKey)).toEqual(expected.detail);
  expect(client.getQueryData(queryKeys.trialTask(TRIAL, USER))).toEqual(expected.links);
  expect(client.getQueryData(["trial", TRIAL, "verifier", USER])).toEqual(expected.verifier);
  expect(expected.verifier?.gradingType).toBe("rubric");
  expect(client.getQueryData(["trial", TRIAL, "traces", USER])).toEqual(expected.traces);
  expect(client.getQueryData(["trial", TRIAL, "gradings", USER])).toEqual(expected.gradings);
  expect(client.getQueryData(["trial", TRIAL, "analysis", USER])).toEqual(expected.analysis);
  expect(client.getQueryData(humanReviewKeys.trial(USER, TRIAL))).toEqual(expected.review);
  expect(client.getQueryData(queryKeys.job(JOB, USER))).toEqual(expected.job);
  expect(client.getQueryData(preparedDisplayQuery(TRIAL, USER).queryKey)).toEqual(expected.display);
  expect(client.getQueryData(preparedChunksQuery(TRIAL, USER, "agent/trajectory.json", REVISION).queryKey)).toEqual({
    pages: [ROUTES[`/trials/${TRIAL}/display/chunks`]!.body], pageParams: [0],
  });
  client.clear();
});

it("leaves a refused part to its panel's own read", async () => {
  serve({ [`/trials/${TRIAL}/page`]: { status: 200, body: { ...PAGE, parts: {
    ...PAGE.parts, human_review: { status: 403, body: { detail: "Reviewers only." } },
  } } } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await client.fetchQuery(trialPageQuery(client, TRIAL, USER));
  expect(client.getQueryData(humanReviewKeys.trial(USER, TRIAL))).toBeUndefined();
  expect(client.getQueryData(["trial", TRIAL, "gradings", USER])).toEqual([]);
  client.clear();
});

it("seeds nothing when the trial itself is not readable", async () => {
  serve({ [`/trials/${TRIAL}/page`]: { status: 404, body: { detail: "Trial not found" } } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await expect(client.fetchQuery(trialPageQuery(client, TRIAL, USER))).rejects.toThrow("404");
  expect(client.getQueryData(trialDetailQuery(TRIAL, USER).queryKey)).toBeUndefined();
  client.clear();
});

it("keeps transcript pages the viewer already loaded", async () => {
  const loaded = { pages: [ROUTES[`/trials/${TRIAL}/display/chunks`]!.body, { state: "ready", revision: REVISION, next_offset: null, chunks: [] }] as DisplayChunkPage[], pageParams: [0, 1] };
  serve({ [`/trials/${TRIAL}/page`]: { status: 200, body: PAGE } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = preparedChunksQuery(TRIAL, USER, "agent/trajectory.json", REVISION).queryKey;
  client.setQueryData(key, loaded);
  await client.fetchQuery(trialPageQuery(client, TRIAL, USER));
  expect(client.getQueryData(key)).toBe(loaded);
  client.clear();
});

it("leaves a chunk page that fails its checks to the viewer and seeds the rest", async () => {
  serve({ [`/trials/${TRIAL}/page`]: { status: 200, body: { ...PAGE, parts: {
    ...PAGE.parts, chunks: { status: 200, body: [{ state: "pending", revision: null, next_offset: null, chunks: [] }] },
  } } } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await client.fetchQuery(trialPageQuery(client, TRIAL, USER));
  expect(client.getQueryData(preparedChunksQuery(TRIAL, USER, "agent/trajectory.json", REVISION).queryKey)).toBeUndefined();
  expect(client.getQueryData(preparedDisplayQuery(TRIAL, USER).queryKey)).toMatchObject({ revision: REVISION });
  client.clear();
});

it("keeps a panel's answer that is newer than the page read", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = ["trial", TRIAL, "gradings", USER];
  vi.stubGlobal("fetch", vi.fn(async () => {
    // A live event refreshes the gradings panel while the page read is in flight.
    await new Promise((resolve) => setTimeout(resolve, 5));
    client.setQueryData(key, [{ newer: true }]);
    return Response.json(PAGE, { status: 200 });
  }));
  await client.fetchQuery(trialPageQuery(client, TRIAL, USER));
  expect(client.getQueryData(key)).toEqual([{ newer: true }]);
  client.clear();
});

it("leaves a running trial's transcript to its own read", async () => {
  const running = { ...ROUTES[`/trials/${TRIAL}`]!, body: { ...(ROUTES[`/trials/${TRIAL}`]!.body as object), finished_at: null } };
  serve({ [`/trials/${TRIAL}/page`]: { status: 200, body: { ...PAGE, parts: { ...PAGE.parts, detail: running } } } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await client.fetchQuery(trialPageQuery(client, TRIAL, USER));
  expect(client.getQueryData(queryKeys.transcript(TRIAL, USER))).toBeUndefined();
  expect(client.getQueryData(trialDetailQuery(TRIAL, USER).queryKey)).toBeDefined();
  client.clear();
});

it("shows the verdict a trial hovered while running has reached by the time it opens", async () => {
  const graded = ROUTES[`/trials/${TRIAL}`]!;
  const running = { status: 200, body: { ...(graded.body as object), finished_at: null, rewards: [] } };
  const parts = { ...PAGE.parts, detail: running, rewards: { status: 200, body: [] } };
  serve({ [`/trials/${TRIAL}/page`]: { status: 200, body: { ...PAGE, parts } } });
  // The app's own query defaults (`components/providers.tsx`).
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: 30_000, refetchOnWindowFocus: false, retry: false } } });
  await client.prefetchQuery(trialPageQuery(client, TRIAL, USER));

  serve(ROUTES);
  const verdict = await fetchTrialVerifier(TRIAL, true, await fetchApiTrial(TRIAL, USER));

  expect(await client.fetchQuery(trialVerifierQuery(client, TRIAL, USER))).toEqual(verdict);
  const seeded = [["trial", TRIAL, "grading-retry", USER], queryKeys.grade(TRIAL, USER), ["trial", TRIAL, "gradings", USER],
    ["trial", TRIAL, "traces", USER], preparedDisplayQuery(TRIAL, USER).queryKey];
  for (const key of seeded) expect(client.getQueryCache().find({ queryKey: key })?.isStaleByTime(30_000)).toBe(true);
  client.clear();
});

it("keeps a first step past the playback cache's byte limit for the viewer about to mount", async () => {
  // 140 parts of 127 KiB: over the 16 MiB the cache keeps for inactive playback queries,
  // under the 64 MiB a prepared first step may reach.
  const part = "x".repeat(127 * 1024);
  const page = { state: "ready", revision: REVISION, next_offset: null, chunks: Array.from({ length: 140 }, (_, index) => (
    { chunk_index: index, step_index: 0, part_index: index, part_count: 140, content: part }
  )) };
  serve({ [`/trials/${TRIAL}/page`]: { status: 200, body: { ...PAGE, parts: { ...PAGE.parts, chunks: { status: 200, body: [page] } } } } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await client.fetchQuery(trialPageQuery(client, TRIAL, USER));
  expect(client.getQueryData(preparedChunksQuery(TRIAL, USER, "agent/trajectory.json", REVISION).queryKey)).toBeDefined();
  client.clear();
});

it("fills a regraded trial's verifier from the one page read", async () => {
  const REGRADE = "5b0e7a52-6f1d-4c3a-9a2e-8d4f6c1b2a90";
  const regradeDetail = { ...(ROUTES[`/trials/${TRIAL}`]!.body as object), trial_id: REGRADE, rewards: [{ dimension: "reward", value: 0.25, status: "scored", error: null }] };
  const original = { ...(ROUTES[`/trials/${TRIAL}`]!.body as object), grading_retry_trial_id: REGRADE };
  const regradeRoutes = {
    ...ROUTES,
    [`/trials/${TRIAL}`]: { status: 200, body: original },
    [`/trials/${REGRADE}`]: { status: 200, body: regradeDetail },
    [`/trials/${REGRADE}/rewards`]: { status: 200, body: [{ dimension: "reward", value: 0.25, status: "scored" }] },
    [`/trials/${REGRADE}/grading-details`]: { status: 200, body: { details: null, errors: [], evidence_invalid: false } },
  };
  serve(regradeRoutes);
  const expected = await fetchTrialVerifier(TRIAL, true, await fetchApiTrial(TRIAL, USER));
  vi.unstubAllGlobals();

  const paths = serve({ [`/trials/${TRIAL}/page`]: { status: 200, body: { ...PAGE, parts: {
    ...PAGE.parts,
    detail: regradeRoutes[`/trials/${TRIAL}`],
    regrade_detail: regradeRoutes[`/trials/${REGRADE}`],
    regrade_rewards: regradeRoutes[`/trials/${REGRADE}/rewards`],
    regrade_grading_details: regradeRoutes[`/trials/${REGRADE}/grading-details`],
  } } } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await client.fetchQuery(trialPageQuery(client, TRIAL, USER));
  expect(paths).toEqual([`/trials/${TRIAL}/page`]);
  expect(client.getQueryData(["trial", TRIAL, "verifier", USER])).toEqual(expected);
  client.clear();
});

it("leaves the verifier to its own read when a regrade part fails", async () => {
  const REGRADE = "5b0e7a52-6f1d-4c3a-9a2e-8d4f6c1b2a90";
  const original = { ...(ROUTES[`/trials/${TRIAL}`]!.body as object), grading_retry_trial_id: REGRADE };
  const regradeDetail = { ...(ROUTES[`/trials/${TRIAL}`]!.body as object), trial_id: REGRADE };
  const failed = { status: 500, body: { detail: "This part of the page failed." } };
  for (const parts of [
    { regrade_detail: failed },
    { regrade_detail: { status: 200, body: regradeDetail }, regrade_rewards: failed, regrade_grading_details: { status: 200, body: { details: null, errors: [], evidence_invalid: false } } },
  ]) {
    serve({ [`/trials/${TRIAL}/page`]: { status: 200, body: { ...PAGE, parts: { ...PAGE.parts, detail: { status: 200, body: original }, ...parts } } } });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    await client.fetchQuery(trialPageQuery(client, TRIAL, USER));
    // A stored original score would stand in for the regrade's for 30 s.
    expect(client.getQueryData(["trial", TRIAL, "verifier", USER])).toBeUndefined();
    expect(client.getQueryData(trialDetailQuery(TRIAL, USER).queryKey)).toBeDefined();
    client.clear();
    vi.unstubAllGlobals();
  }
});

it("keeps the original grade, from the one page read, when the regrade cannot be read", async () => {
  const REGRADE = "5b0e7a52-6f1d-4c3a-9a2e-8d4f6c1b2a90";
  const original = { ...(ROUTES[`/trials/${TRIAL}`]!.body as object), grading_retry_trial_id: REGRADE };
  const missing = { status: 404, body: { detail: "Trial not found." } };
  serve({ ...ROUTES, [`/trials/${TRIAL}`]: { status: 200, body: original }, [`/trials/${REGRADE}`]: missing });
  const expected = await fetchTrialVerifier(TRIAL, true, await fetchApiTrial(TRIAL, USER));
  vi.unstubAllGlobals();

  const paths = serve({ [`/trials/${TRIAL}/page`]: { status: 200, body: { ...PAGE, parts: {
    ...PAGE.parts, detail: { status: 200, body: original }, regrade_detail: missing,
  } } } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await client.fetchQuery(trialPageQuery(client, TRIAL, USER));
  const verifier = client.getQueryData(["trial", TRIAL, "verifier", USER]);
  expect(paths).toEqual([`/trials/${TRIAL}/page`]);
  expect(verifier).toEqual(expected);
  expect(verifier).toMatchObject({ trialId: TRIAL, reward: { reward: 1 } });
  client.clear();
});

it("lets the page answer win over a panel read that began before it and ends after it", async () => {
  serve({ [`/trials/${TRIAL}/page`]: { status: 200, body: PAGE } });
  const reference = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await reference.fetchQuery(trialPageQuery(reference, TRIAL, USER));
  const key = ["trial", TRIAL, "gradings", USER];
  const pageAnswer = reference.getQueryData(key);
  reference.clear();

  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  let finish: (value: unknown) => void = () => {};
  const slow = client.fetchQuery({ queryKey: key, queryFn: () => new Promise((resolve) => { finish = resolve; }) }).catch(() => undefined);
  await client.fetchQuery(trialPageQuery(client, TRIAL, USER));
  finish([{ older: true }]);
  await slow;
  expect(client.getQueryData(key)).toEqual(pageAnswer);
  client.clear();
});

it("keeps a panel read that began after the panel's earlier read finished", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = ["trial", TRIAL, "gradings", USER];
  let finishFirst: (value: unknown) => void = () => {};
  let finishSecond: (value: unknown) => void = () => {};
  let second: Promise<unknown> = Promise.resolve();
  const first = client.fetchQuery({ queryKey: key, queryFn: () => new Promise((resolve) => { finishFirst = resolve; }) });
  vi.stubGlobal("fetch", vi.fn(async () => {
    // While the page read is in flight the panel's first read ends and a refresh begins.
    finishFirst([{ first: true }]);
    await first;
    second = client.fetchQuery({ queryKey: key, queryFn: () => new Promise((resolve) => { finishSecond = resolve; }) }).catch(() => undefined);
    return Response.json(PAGE, { status: 200 });
  }));
  await client.fetchQuery(trialPageQuery(client, TRIAL, USER));
  finishSecond([{ second: true }]);
  await second;
  expect(client.getQueryData(key)).toEqual([{ second: true }]);
  client.clear();
});
