import { QueryClient, useQuery } from "@tanstack/react-query";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { useLiveSubjects } from "@/lib/live-events";
import { FakeSource, installFakeEventSource, LiveQueryProvider } from "@/lib/live-events.test-support";

import { fetchApiTrial, fetchJobLogs, fetchJudgeCatalog } from "./client";
import { fetchHarborChecks } from "./harbor-checks";
import { preparedDisplayQuery } from "./prepared-display";
import {
  fetchRunGroup,
  fetchRunGroupCohort,
  fetchRunGroupLaneReadiness,
  fetchRunGroupLineage,
  fetchRunGroupRetryState,
  fetchRunGroups,
} from "./run-groups-client";
import {
  fetchTrialAnalysis,
  fetchTrialAnalysisAttempt,
  fetchTrialAnalysisHistory,
  fetchTrialAnalysisReadiness,
  fetchTrialAnalysisReport,
  fetchTrialGradings,
  fetchTrialTraceDownload,
} from "./trial-stream";

/** Live-updated reads outside the shared client error classes, with the status the API refuses each with. */
const reads: [string, number, () => Promise<unknown>][] = [
  ["trial detail", 403, () => fetchApiTrial("11111111-1111-4111-8111-111111111111", "dev-contributor")],
  ["job logs", 403, () => fetchJobLogs("job-1")],
  ["judge catalog", 403, () => fetchJudgeCatalog()],
  ["run groups", 403, () => fetchRunGroups({ kind: "dataset", id: "dataset-1" })],
  ["run group lane readiness", 403, () => fetchRunGroupLaneReadiness()],
  ["run group", 403, () => fetchRunGroup("group-1")],
  ["run group cohort", 403, () => fetchRunGroupCohort("group-1")],
  ["run group lineage", 403, () => fetchRunGroupLineage("group-1")],
  ["run group retry state", 403, () => fetchRunGroupRetryState("group-1")],
  ["Harbor checks", 403, () => fetchHarborChecks({ kind: "task", id: "task-1" })],
  ["trial analysis", 403, () => fetchTrialAnalysis("trial-1")],
  ["trial analysis readiness", 403, () => fetchTrialAnalysisReadiness("trial-1")],
  ["trial analysis history", 403, () => fetchTrialAnalysisHistory("trial-1")],
  ["trial analysis attempt", 403, () => fetchTrialAnalysisAttempt("trial-1", "job-1")],
  ["trial analysis report", 403, () => fetchTrialAnalysisReport("trial-1", "job-1")],
  ["trial gradings", 403, () => fetchTrialGradings("trial-1")],
  ["trace download", 403, () => fetchTrialTraceDownload("trial-1", "agent/trajectory.json")],
  // This route answers 404 for a display the API does not serve.
  ["prepared display", 404, () => new QueryClient().fetchQuery(preparedDisplayQuery("trial-1", "dev-contributor"))],
];

/** One read mounted as a page mounts it: a query a live subject re-reads. */
function Probe({ read }: { read: () => Promise<unknown> }) {
  useLiveSubjects(["probe:1"], ["probe"]);
  useQuery({ queryKey: ["probe"], queryFn: read });
  return null;
}

beforeEach(() => installFakeEventSource());
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it.each(reads)("asks a refused %s read once, with no second request on a heartbeat", async (_name, status, read) => {
  const request = vi.fn(async () => new Response(JSON.stringify({ detail: "refused" }), { status }));
  vi.stubGlobal("fetch", request);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<LiveQueryProvider client={client}><Probe read={read} /></LiveQueryProvider>);
  await waitFor(() => expect(client.getQueryState(["probe"])?.status).toBe("error"));
  expect(request).toHaveBeenCalledTimes(1);

  await act(async () => {
    FakeSource.instances.at(-1)!.emit("heartbeat");
    await new Promise((resolve) => setTimeout(resolve));
  });

  expect(request, "RED-WITNESS a refused read is not asked again").toHaveBeenCalledTimes(1);
  expect(client.getQueryState(["probe"])?.error).toMatchObject({ status });
});
