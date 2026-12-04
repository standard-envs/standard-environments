import { QueryClient, useQuery } from "@tanstack/react-query";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { useLiveSubjects } from "@/lib/live-events";
import { FakeSource, installFakeEventSource, LiveQueryProvider } from "@/lib/live-events.test-support";

import { fetchApiTrial, fetchJobLogs, fetchJudgeCatalog, fetchTaskList } from "./client";
import { fetchHarborChecks } from "./harbor-checks";
import { harnessRequest, harnessText, harnessVersionsSchema } from "./harness-client";
import { fetchPersonNames } from "./person-names-client";
import { fetchPluginSettings } from "./plugin-settings-client";
import { fetchSources, fetchSourceSuggestions } from "./plugin-sources-client";
import { preparedDisplayQuery } from "./prepared-display";
import { fetchTrialRecord } from "./real";
import { fetchTrialSetObservability } from "./run-observability";
import {
  fetchRunGroup,
  fetchRunGroupCohort,
  fetchRunGroupLaneReadiness,
  fetchRunGroupLineage,
  fetchRunGroupRetryState,
  fetchRunGroups,
} from "./run-groups-client";
import { qaRequest } from "./task-qa-client";
import { fetchTraceFolder, fetchTraceFolders, fetchTraceGroup, fetchTraceLaneTrajectory } from "./traces-client";
import {
  fetchTrialAnalysis,
  fetchTrialAnalysisAttempt,
  fetchTrialAnalysisHistory,
  fetchTrialAnalysisReadiness,
  fetchTrialAnalysisReport,
  fetchTrialGradings,
  fetchTrialTraceDownload,
} from "./trial-stream";

/** Query reads with the status the API refuses each with: each must put that status on its error,
 *  so a heartbeat does not ask it again. */
const reads: [string, number, () => Promise<unknown>][] = [
  // Review finding (these rows' callbacks carry no docstring), shown invalid: each is the read its label
  // names, written in place like every row below, and the array's docstring covers them (Code rule 1).
  ["task list", 403, () => fetchTaskList()],
  ["harness versions", 403, () => harnessRequest("/versions", harnessVersionsSchema)],
  ["harness file", 403, () => harnessText("/harnesses/codex/file")],
  ["person names", 403, () => fetchPersonNames(["user-1"])],
  ["plugin settings", 403, () => fetchPluginSettings()],
  ["plugin sources", 403, () => fetchSources("plugin-1")],
  ["plugin source suggestions", 403, () => fetchSourceSuggestions("plugin-1")],
  ["bench trial record", 403, () => fetchTrialRecord("trial-1")],
  ["trial set observability", 403, () => fetchTrialSetObservability("group-1", ["trial-1"], new AbortController().signal)],
  ["Task QA", 403, () => qaRequest("/sessions")],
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
  // The trace routes answer 404 for a resource the caller may not read.
  ["trace folders", 404, () => fetchTraceFolders()],
  ["trace folder", 404, () => fetchTraceFolder("folder-1")],
  ["trace group", 404, () => fetchTraceGroup("group-1")],
  ["trace lane display", 404, () => fetchTraceLaneTrajectory("lane-1")],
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
