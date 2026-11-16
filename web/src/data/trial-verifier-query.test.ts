import { QueryClient } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";

import * as api from "./client";
import { trialDetailQuery } from "./trial-detail-query";
import { trialDetail } from "./trial.test-support";
import { trialVerifierQuery } from "./trial-verifier-query";

const TRIAL = "e8612c27-2afa-4905-b858-acbc02e06331";

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

it("shares an in-flight authorized detail while reading the verifier's current rewards", async () => {
  let resolveDetail!: (detail: ReturnType<typeof trialDetail>) => void;
  const detail = new Promise<ReturnType<typeof trialDetail>>((resolve) => { resolveDetail = resolve; });
  const fetchDetail = vi.spyOn(api, "fetchApiTrial").mockReturnValue(detail);
  const fetch = vi.fn(async (url: RequestInfo | URL) => String(url).endsWith("/rewards")
    ? Response.json([{ dimension: "reward", value: 0.75, status: "scored" }])
    : Response.json({ details: null, errors: [], evidence_invalid: false }));
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const shared = client.fetchQuery(trialDetailQuery(TRIAL, "owner"));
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
  vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL) => String(url).endsWith("/rewards")
    ? Response.json([]) : Response.json({ details: null, errors: [] })));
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
    if (path.endsWith(`/trials/${TRIAL}`)) return Response.json({ ...wire, grading_retry_trial_id: regrade });
    if (path.endsWith("/rewards")) return Response.json([
      { dimension: "reward", value: path.includes(regrade) ? 0.9 : 0.25, status: "scored" },
    ]);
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
