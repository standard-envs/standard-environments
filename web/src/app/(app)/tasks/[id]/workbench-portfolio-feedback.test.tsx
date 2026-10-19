import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import type { Task, Transcript } from "@/contracts";
import type { VerifierArtifacts } from "@/contracts/atif";
import * as authoringApi from "@/data/authoring-client";
import * as api from "@/data/client";
import * as benchmarks from "@/data/custom-benchmarks-client";
import * as datasetApi from "@/data/dataset-client";
import { queryKeys } from "@/data/hooks";
import { stubAgentRoster } from "@/data/roster.test-support";
import * as lanesApi from "@/data/run-groups-client";
import * as skillsApi from "@/data/skill2env-client";
import * as trialStream from "@/data/trial-stream";
import { trialDetail } from "@/data/trial.test-support";
import { IdentityProvider } from "@/lib/identity";

import { Workbench } from "./workbench";

const navigation = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => navigation }));

const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const JOB_ID = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
const OTHER_JOB_ID = "ace064b0-5575-4d8a-a6f1-dd2481988ceb";
const TRIAL_ID = "e0500b01-e52e-4635-934f-c329c85a432c";
const TRIAL_DETAIL = {
  trial_id: TRIAL_ID,
  task_id: null,
  agent_name: "codex",
  model_name: "gpt-5.4",
  exception_type: null,
  started_at: "2026-08-27T10:00:00Z",
  finished_at: "2026-08-27T10:01:00Z",
  cost_usd: null,
};
const OWNER = "dev-contributor";
const verifierKey = ["trial", TRIAL_ID, "verifier", OWNER] as const;
const TASK: Task = {
  id: TASK_ID, org: "acme", name: "portfolio-task", version: "1",
  digest: `sha256:${"a".repeat(64)}`, title: "Portfolio task",
  instruction: "Complete the task.", domain: "finance", state: "draft",
  visibility: "private", harborVersion: "1.4", contributorId: OWNER,
  updatedAt: "2026-10-01T12:00:00Z", apps: [], gate: [], gatePassed: false,
  authorRunStatus: "not_applicable", provenance: "contributed", canEdit: true,
};
const JOB: api.PlatformJob = {
  id: JOB_ID, taskId: TASK_ID, submittedAt: "2026-10-01T10:00:00Z",
  kind: "harbor_run", status: "succeeded", environment: "docker",
  cancelRequestedAt: null, estimatedUsd: null, trialIds: [TRIAL_ID], liveTrialIds: [],
};
const TRANSCRIPT: Transcript = {
  trialId: TRIAL_ID, agent: "codex", model: "gpt-5.4", modelProvider: "openai",
  credentialSource: "byo_api_key", judge: null, status: "complete",
  startedAt: "2026-10-01T10:00:00Z", durationMs: 1000, costUsd: null,
  costMeasurementSource: null, tokens: { input: null, cache: null, output: null },
  steps: [{ id: "step-1", kind: "final", name: "Final answer", detail: "Retained portfolio answer", durationMs: 10 }],
};
const PARTIAL: VerifierArtifacts = {
  trialId: TRIAL_ID, reward: null, rewardDetails: null, exceptionType: null,
};
const FINISHED: VerifierArtifacts = { ...PARTIAL, reward: { accuracy: 0.875 } };

/** Mounts the real workbench, history, and query observers with hermetic API seams. */
async function renderWorkbench(job: api.PlatformJob = JOB, cachedVerifier?: VerifierArtifacts) {
  vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue({ task: TASK, criteria: { aggregation: "weighted_mean", criteria: [] } });
  vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
  vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(TASK_ID);
  const fetchJob = vi.spyOn(api, "fetchJob").mockResolvedValue(job);
  vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
  vi.spyOn(api, "fetchTranscript").mockResolvedValue(TRANSCRIPT);
  vi.spyOn(api, "fetchGrade").mockResolvedValue(null);
  vi.spyOn(api, "fetchApiTrial").mockResolvedValue(trialDetail(TRIAL_ID));
  stubAgentRoster({ items: [], total: 0, limit: 100, offset: 0 });
  vi.spyOn(api, "fetchJudgeCatalog").mockReturnValue(new Promise(() => undefined));
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  vi.spyOn(lanesApi, "fetchRunGroupLaneReadiness").mockResolvedValue({ lanes: [{ provider: "docker", label: "Local Docker", description: "Local Docker", acceptsDrafts: true, ready: true, reason: null }] });
  vi.spyOn(trialStream, "streamTrial").mockImplementation(() => new Promise(() => undefined));
  const verifier = vi.spyOn(trialStream, "fetchTrialVerifier").mockResolvedValue(PARTIAL);
  vi.spyOn(trialStream, "fetchTrialTraces").mockResolvedValue([{ name: "app/answer.md", kind: "output-file", mediaType: "text/markdown", sizeBytes: 120, modifiedAt: "2026-10-01T10:01:00Z", truncated: false }]);
  vi.spyOn(trialStream, "fetchTrialFiles").mockResolvedValue({ files: [], directories: [], truncated: false });
  vi.spyOn(benchmarks, "fetchCustomBenchmarks").mockResolvedValue([]);
  vi.spyOn(skillsApi, "fetchSkillSharingRequests").mockResolvedValue([]);
  const history = vi.spyOn(skillsApi, "fetchSkillTaskHistory").mockResolvedValue({
    versions: [{ task_id: TASK_ID, digest: TASK.digest!, version: 1, current: true }],
    runs: [JOB_ID, OTHER_JOB_ID].map((id, i) => ({ job_id: id, task_id: TASK_ID, status: "succeeded", earlier_task_version: false, created_at: `2026-10-01T1${i}:00:00Z` })),
  });
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ ...TRIAL_DETAIL, grading_retryable: false, grading_retry_reason: "trial has no retryable grading failure", grading_retry_job_id: null })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  client.setQueryDefaults(verifierKey, { staleTime: Infinity });
  if (cachedVerifier) client.setQueryData(verifierKey, cachedVerifier);
  render(<IdentityProvider initialIdentity={{ userId: OWNER, displayName: "Owner", role: "contributor", canReview: false }}><QueryClientProvider client={client}><Workbench taskId={TASK_ID} initialJobId={JOB_ID} /></QueryClientProvider></IdentityProvider>);
  await waitFor(() => expect(client.getQueryData(queryKeys.job(JOB_ID, OWNER))).toEqual(job));
  return { client, fetchJob, verifier, history };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  navigation.push.mockReset();
  navigation.replace.mockReset();
});

it("reuses authorized detail when the task inspector opens retained grades", async () => {
  const { verifier } = await renderWorkbench();
  await userEvent.setup().click(await screen.findByRole("tab", { name: "Grades" }));
  await waitFor(() => expect(verifier).toHaveBeenCalledWith(TRIAL_ID, true, expect.objectContaining({ trial_id: TRIAL_ID })));
  expect(api.fetchApiTrial).toHaveBeenCalledTimes(1);
});

it("refreshes cached partial named rewards when a retained run becomes terminal", async () => {
  const user = userEvent.setup();
  const { client, fetchJob, verifier } = await renderWorkbench({ ...JOB, status: "running" });
  await user.click(await screen.findByRole("tab", { name: "Grades" }));
  await waitFor(() => expect(client.getQueryData(verifierKey)).toEqual(PARTIAL));
  expect(screen.queryByText("accuracy")).not.toBeInTheDocument();
  verifier.mockResolvedValue(FINISHED);
  fetchJob.mockResolvedValue(JOB);
  await act(async () => { await client.refetchQueries({ queryKey: queryKeys.job(JOB_ID, OWNER) }); });
  expect(await screen.findByText("accuracy")).toBeVisible();
  expect(client.getQueryData(verifierKey)).toEqual(FINISHED);
});

it("refreshes cached finished-detail grading metadata when the source job becomes terminal", async () => {
  const { client, fetchJob, verifier } = await renderWorkbench({ ...JOB, status: "running" });
  verifier.mockRestore();
  vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL) => String(url).endsWith("/rewards")
    ? Response.json([]) : Response.json({ details: null, errors: [], evidence_invalid: false })));
  await userEvent.setup().click(await screen.findByRole("tab", { name: "Grades" }));
  await waitFor(() => expect(client.getQueryData<VerifierArtifacts>(verifierKey)?.exceptionType).toBeNull());
  expect(api.fetchApiTrial).toHaveBeenCalledTimes(1);
  vi.mocked(api.fetchApiTrial).mockResolvedValue(trialDetail(TRIAL_ID, {
    exception_type: "VerifierError", score_reason: "no_answer",
  }));
  fetchJob.mockResolvedValue(JOB);
  await act(async () => { await client.refetchQueries({ queryKey: queryKeys.job(JOB_ID, OWNER) }); });
  await waitFor(() => expect(client.getQueryData<VerifierArtifacts>(verifierKey)).toMatchObject({
    exceptionType: "VerifierError", scoreReason: "no_answer",
  }));
  expect(api.fetchApiTrial).toHaveBeenCalledTimes(2);
});

it("refreshes a previously cached verifier when the retained ID arrives after terminal status", async () => {
  const { client, fetchJob, verifier } = await renderWorkbench({ ...JOB, trialIds: [] }, PARTIAL);
  expect(screen.queryByRole("tab", { name: "Grades" })).not.toBeInTheDocument();
  verifier.mockResolvedValue(FINISHED);
  fetchJob.mockResolvedValue(JOB);
  await act(async () => { await client.refetchQueries({ queryKey: queryKeys.job(JOB_ID, OWNER) }); });
  await userEvent.setup().click(await screen.findByRole("tab", { name: "Grades" }));
  expect(await screen.findByText("accuracy")).toBeVisible();
  expect(client.getQueryData(verifierKey)).toEqual(FINISHED);
});

it.each(["Transcript", "Grades", "Outputs"])("immediately hides deleted %s and all run tabs before exact-job props change", async (tab) => {
  const user = userEvent.setup();
  const { client, history, verifier, fetchJob } = await renderWorkbench();
  verifier.mockResolvedValue(FINISHED);
  await user.click(await screen.findByRole("tab", { name: tab }));
  if (tab === "Transcript") expect(await screen.findByText("Retained portfolio answer")).toBeVisible();
  if (tab === "Grades") expect(await screen.findByText("accuracy")).toBeVisible();
  if (tab === "Outputs") {
    await user.click(await screen.findByRole("button", { name: /show 1 output/i }));
    expect(await screen.findByRole("button", { name: "app/answer.md" })).toBeVisible();
  }
  const preview = vi.spyOn(skillsApi, "previewOwnerRunDeletion").mockResolvedValue({ preview_token: "owned-preview", job_ids: [JOB_ID], expires_at: "2099-10-01T12:00:00Z" });
  vi.spyOn(skillsApi, "deleteOwnerRuns").mockImplementation(async () => {
    history.mockResolvedValue({ versions: [{ task_id: TASK_ID, digest: TASK.digest!, version: 1, current: true }], runs: [{ job_id: OTHER_JOB_ID, task_id: TASK_ID, status: "succeeded", earlier_task_version: false, created_at: "2026-10-01T11:00:00Z" }] });
    return { purge_id: "owned-purge", deleted_job_ids: [JOB_ID], failed_job_ids: [] };
  });
  await user.click(screen.getByText("Skill2Env portfolio and run history"));
  await user.click(screen.getAllByRole("checkbox")[0]);
  await user.click(screen.getByRole("button", { name: "Preview selected run deletion" }));
  await screen.findByRole("alertdialog");
  expect(preview).toHaveBeenCalledWith([JOB_ID]);
  await user.click(screen.getByRole("button", { name: "Delete selected runs" }));
  await screen.findByText("Deleted 1 selected runs.");
  await act(async () => { client.setQueryData(queryKeys.job(JOB_ID, OWNER), JOB); });
  await waitFor(() => expect(screen.queryByRole("tab", { name: "Transcript" })).not.toBeInTheDocument());
  expect(screen.queryByRole("tab", { name: "Grades" })).not.toBeInTheDocument();
  expect(screen.queryByRole("tab", { name: "Outputs" })).not.toBeInTheDocument();
  expect(screen.queryByText("Retained portfolio answer")).not.toBeInTheDocument();
  expect(screen.queryByText("accuracy")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "app/answer.md" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "download" })).not.toBeInTheDocument();
  expect(navigation.replace).toHaveBeenCalledWith(`/tasks/${TASK_ID}`);
  expect(fetchJob).toHaveBeenCalledWith(JOB_ID);
  expect(screen.getAllByRole("link").some((link) => link.getAttribute("href") === `/tasks/${TASK_ID}?job=${OTHER_JOB_ID}`)).toBe(true);
});

it.each(["unrelated", "failed"])("preserves the displayed run after an %s deletion result", async (outcome) => {
  const user = userEvent.setup();
  const { client } = await renderWorkbench();
  expect(await screen.findByText("Retained portfolio answer")).toBeVisible();
  const selectedJob = outcome === "unrelated" ? OTHER_JOB_ID : JOB_ID;
  vi.spyOn(skillsApi, "previewOwnerRunDeletion").mockResolvedValue({ preview_token: "owned-preview", job_ids: [selectedJob], expires_at: "2099-10-01T12:00:00Z" });
  vi.spyOn(skillsApi, "deleteOwnerRuns").mockResolvedValue({ purge_id: "owned-purge", deleted_job_ids: outcome === "unrelated" ? [OTHER_JOB_ID] : [], failed_job_ids: outcome === "failed" ? [JOB_ID] : [] });
  await user.click(screen.getByText("Skill2Env portfolio and run history"));
  await user.click(screen.getAllByRole("checkbox")[outcome === "unrelated" ? 1 : 0]);
  await user.click(screen.getByRole("button", { name: "Preview selected run deletion" }));
  await screen.findByRole("alertdialog");
  await user.click(screen.getByRole("button", { name: "Delete selected runs" }));
  await screen.findByText(outcome === "unrelated" ? "Deleted 1 selected runs." : "Deleted 0 selected runs. 1 could not be deleted.");
  expect(screen.getByText("Retained portfolio answer")).toBeVisible();
  for (const tab of ["Transcript", "Grades", "Outputs"]) {
    expect(screen.getByRole("tab", { name: tab })).toBeVisible();
  }
  expect(client.getQueryData(queryKeys.job(JOB_ID, OWNER))).toEqual(JOB);
  expect(navigation.replace).not.toHaveBeenCalled();
});
