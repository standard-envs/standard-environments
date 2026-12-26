import { QueryClient } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";

import * as api from "./client";
import { trialRegradeQuery } from "./trial-detail-query";
import { rewardsRead, trialDetail } from "./trial.test-support";
import { trialVerifierQuery } from "./trial-verifier-query";

const TRIAL = "e8612c27-2afa-4905-b858-acbc02e06331";

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

it("shares an in-flight authorized detail while reading the verifier's current rewards", async () => {
  let resolveDetail!: (detail: ReturnType<typeof trialDetail>) => void;
  const detail = new Promise<ReturnType<typeof trialDetail>>((resolve) => { resolveDetail = resolve; });
  const fetchDetail = vi.spyOn(api, "fetchApiTrial").mockReturnValue(detail);
  const fetch = vi.fn(async (url: RequestInfo | URL) =>
    rewardsRead(String(url), [{ dimension: "reward", value: 0.75, status: "scored" }])
    ?? Response.json({ details: null, errors: [], evidence_invalid: false }));
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const shared = client.fetchQuery(trialRegradeQuery(TRIAL, "owner"));
  const verifier = client.fetchQuery(trialVerifierQuery(client, TRIAL, "owner"));
  resolveDetail(trialDetail(TRIAL, {
    rewards: [{ dimension: "reward", value: 0.25, status: "scored", error: null }],
  }));
  await shared;
  expect((await verifier)?.reward).toEqual({ reward: 0.75 });
  expect(fetchDetail).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls.map(([url]) => String(url))).toEqual([
    expect.stringContaining("/rewards"), expect.stringContaining("/grading-details"),
  ]);
  client.clear();
});

it("scopes verifier and detail reads to the current viewer", async () => {
  vi.spyOn(api, "fetchApiTrial").mockImplementation(async (_trial, viewer) =>
    trialDetail(TRIAL, { exception_type: viewer === "owner" ? "VerifierError" : null }));
  vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL) =>
    rewardsRead(String(url), []) ?? Response.json({ details: null, errors: [] })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const owner = await client.fetchQuery(trialVerifierQuery(client, TRIAL, "owner"));
  const viewer = await client.fetchQuery(trialVerifierQuery(client, TRIAL, "viewer"));
  expect(owner?.exceptionType).toBe("VerifierError");
  expect(viewer?.exceptionType).toBeNull();
  expect(api.fetchApiTrial).toHaveBeenCalledTimes(2);
  client.clear();
});

it("follows a successful regrade while sharing the original authorized detail", async () => {
  const regrade = "8d8e2862-2872-41e0-b4aa-b90ed7a027e9";
  const job = "33e5168a-b0a0-4434-a517-d99bc2ebae91";
  const fetchDetail = vi.spyOn(api, "fetchApiTrial");
  const wire = api.trialWireSchema.parse(trialDetail(TRIAL));
  const fetch = vi.fn(async (url: RequestInfo | URL) => {
    const path = String(url);
    // As the API answers: a read that leaves the regrade fields out names no regrade.
    if (path.endsWith(`/trials/${TRIAL}?grading_actions=false`)) return Response.json(wire);
    if (path.endsWith(`/trials/${TRIAL}`)) return Response.json({ ...wire, grading_retry_trial_id: regrade });
    const rewards = rewardsRead(path, [
      { dimension: "reward", value: path.includes(regrade) ? 0.9 : 0.25, status: "scored" },
    ]);
    if (rewards) return rewards;
    if (path.endsWith(`/trials/${regrade}`)) return Response.json({
      job_id: job, exception_type: null, grading_retry_trial_id: TRIAL,
    });
    if (path.endsWith("/grading-details")) return Response.json({ details: null, errors: [], evidence_invalid: false });
    throw new Error(`Unexpected verifier read: ${path}`);
  });
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const result = await client.fetchQuery(trialVerifierQuery(client, TRIAL, "owner"));
  expect(result).toMatchObject({ trialId: regrade, reward: { reward: 0.9 }, regrade: { jobId: job } });
  expect(fetchDetail).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls.map(([url]) => String(url)).filter((path) => path.endsWith(`/trials/${regrade}`))).toHaveLength(1);
  expect(fetch.mock.calls.map(([url]) => String(url)).filter((path) => path.endsWith(`/trials/${TRIAL}`))).toHaveLength(1);
  client.clear();
});

const REGRADE = "8d8e2862-2872-41e0-b4aa-b90ed7a027e9";
const ROWS = [{ dimension: "reward", value: 0.75, status: "scored" }];

/** One macrotask, after which every read the page starts without a further answer has started. */
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

/** Run the page's verifier query; *answer* takes over a path, the rest read as scored with no report. */
function readVerifier(answer: (path: string) => Promise<Response> | null, regrade: string | null = null) {
  // `fetchApiTrial` passes the regrade pointer through beside its typed fields.
  vi.spyOn(api, "fetchApiTrial").mockResolvedValue({ ...trialDetail(TRIAL), ...{ grading_retry_trial_id: regrade } });
  const asked: string[] = [];
  vi.stubGlobal("fetch", vi.fn((url: RequestInfo | URL) => {
    const path = String(url).split("/trials/")[1].split("?")[0];
    asked.push(path);
    return answer(path) ?? Promise.resolve(rewardsRead(String(url), ROWS) ?? Response.json(
      path.endsWith("/grading-details") ? { details: null, errors: [] } : { exception_type: null }));
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return { asked, client, result: client.fetchQuery(trialVerifierQuery(client, TRIAL, "owner")) };
}

it("asks for the grading details while the rewards read is still open", async () => {
  const rewards = Promise.withResolvers<Response>();
  const { asked, client, result } = readVerifier((path) => path.endsWith("/rewards") ? rewards.promise : null);
  await settle();
  expect(asked).toEqual([`${TRIAL}/rewards`, `${TRIAL}/grading-details`]);
  rewards.resolve(Response.json({ rewards: ROWS, declared_grading_type: null }));
  expect((await result)?.reward).toEqual({ reward: 0.75 });
  expect(asked).toHaveLength(2);
  client.clear();
});

it("reads a followed regrade, report included, while the original's rewards read is open", async () => {
  const rewards = Promise.withResolvers<Response>();
  const { asked, client, result } = readVerifier(
    (path) => path === `${TRIAL}/rewards` ? rewards.promise : null, REGRADE);
  await settle();
  expect(asked).toEqual([`${TRIAL}/rewards`, `${REGRADE}/rewards`, REGRADE, `${REGRADE}/grading-details`]);
  rewards.resolve(Response.json(ROWS));
  expect((await result)?.trialId).toBe(REGRADE);
  expect(asked).toHaveLength(4);
  client.clear();
});

it.each([[404, null], [500, "HTTP 500"]] as const)(
  "answers as before when rewards answer %i and the report started early fails late", async (status, error) => {
    const report = Promise.withResolvers<Response>();
    const { asked, client, result } = readVerifier((path) => path.endsWith("/grading-details") ? report.promise
      : path.endsWith("/rewards") ? Promise.resolve(new Response("{}", { status })) : null);
    if (error) await expect(result).rejects.toThrow(error);
    else await expect(result).resolves.toBeNull();
    expect(asked).toContain(`${TRIAL}/grading-details`);
    // Vitest fails the run on a rejection nothing handles.
    report.reject(new TypeError("network"));
    await settle();
    client.clear();
  });

it("keeps the scores when the report read fails", async () => {
  const { client, result } = readVerifier(
    (path) => path.endsWith("/grading-details") ? Promise.reject(new TypeError("network")) : null);
  await expect(result).resolves.toMatchObject({
    reward: { reward: 0.75 }, detailsError: "Grading details could not be loaded. Refresh to retry.",
  });
  client.clear();
});

it.each([500, 403])("says the rest could not be loaded when the regrade its detail names answers %i", async (status) => {
  const { client, result } = readVerifier(
    (path) => path.startsWith(REGRADE) ? Promise.resolve(new Response("{}", { status })) : null, REGRADE);
  await expect(result).resolves.toMatchObject({
    trialId: TRIAL, reward: { reward: 0.75 }, detailsError: "Grading details could not be loaded. Refresh to retry.",
  });
  client.clear();
});

it("shows the original's grading when the regrade its detail names cannot be read", async () => {
  const { asked, client, result } = readVerifier(
    (path) => path.startsWith(REGRADE) ? Promise.resolve(new Response("{}", { status: 404 })) : null, REGRADE);
  await expect(result).resolves.toMatchObject({ trialId: TRIAL, reward: { reward: 0.75 }, detailsError: null });
  expect(asked.filter((path) => path === `${TRIAL}/grading-details`)).toHaveLength(1);
  client.clear();
});

it("asks for neither rewards nor report when the detail read is refused", async () => {
  vi.spyOn(api, "fetchApiTrial").mockRejectedValue(new api.ApiRequestError("no trial", 404));
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await expect(client.fetchQuery(trialVerifierQuery(client, TRIAL, "owner"))).rejects.toThrow("no trial");
  expect(fetch).not.toHaveBeenCalled();
  client.clear();
});

it("reads a refused trial's score reason off the wire", () => {
  // Review (PR 2066): `fetchApiTrial` parses every trial detail through this schema.
  const trial = api.trialWireSchema.parse({
    trial_id: TRIAL,
    task_id: null,
    agent_name: "claude-code",
    model_name: "claude-sonnet-5-5",
    exception_type: "AgentSafetyRefusalError",
    started_at: "2026-11-16T14:00:00Z",
    finished_at: "2026-11-16T14:01:00Z",
    cost_usd: null,
    score_reason: "refusal",
  });

  expect(trial.score_reason).toBe("refusal");
});
