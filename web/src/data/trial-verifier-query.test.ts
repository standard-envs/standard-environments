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
