import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as benchmarks from "@/data/custom-benchmarks-client";
import { queryKeys } from "@/data/hooks";
import * as api from "@/data/skill2env-client";
import { emitChange, installFakeEventSource, streamSubjects } from "@/lib/live-events.test-support";
import { LiveEventsProvider } from "@/lib/live-events";
import { Skill2EnvTaskHistory } from "./skill2env-task-history";

const HISTORY: api.SkillTaskHistory = {
  versions: [{ task_id: "task", digest: "a".repeat(64), version: 1, current: true }],
  runs: [{ job_id: "deleted-job", task_id: "task", status: "succeeded", earlier_task_version: false, created_at: "2026-10-01T12:00:00Z" }],
};
const GENERATION: api.SkillGeneration = {
  generation_id: "validation", job_id: "validation-job", status: "pending", stage: "queued",
  source: { source_id: "source", source_kind: "upload", source_url: null, source_revision: null,
    skill_path: "review", name: "review", description: "", license: "unknown",
    manifest_digest: "a".repeat(64), bundle_digest: "b".repeat(64), file_count: 1, size_bytes: 10 },
  options: { model: "gpt-5.6-sol", reasoning_effort: "high", max_tasks_per_skill: 1 },
  candidates: [], created_at: "2026-10-01T12:00:00Z", updated_at: "2026-10-01T12:00:00Z", error: null,
};

/** Render real query state so retry and deletion assertions inspect the retained cache. */
function panel(client = new QueryClient({ defaultOptions: { queries: { retry: false } } }), onRunsDeleted = vi.fn()) {
  const view = render(<QueryClientProvider client={client}><LiveEventsProvider><Skill2EnvTaskHistory taskId="task" userId="owner" onRunsDeleted={onRunsDeleted} /></LiveEventsProvider></QueryClientProvider>);
  return { client, onRunsDeleted, ...view };
}

beforeEach(() => {
  installFakeEventSource();
  vi.spyOn(api, "fetchSkillTaskHistory").mockResolvedValue(HISTORY);
  vi.spyOn(benchmarks, "fetchCustomBenchmarks").mockResolvedValue([]);
  vi.spyOn(api, "fetchSkillSharingRequests").mockResolvedValue([]);
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

it("shows history infrastructure failures and retries without hiding owner controls permanently", async () => {
  const history = vi.mocked(api.fetchSkillTaskHistory).mockRejectedValueOnce(new Error("temporary history failure"));
  const user = userEvent.setup();
  panel();
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load Skill2Env history");
  await user.click(screen.getByRole("button", { name: "Retry history" }));
  expect(await screen.findByText("Skill2Env portfolio and run history")).toBeInTheDocument();
  expect(history).toHaveBeenCalledTimes(2);
});

it("distinguishes pending history from the intentional ordinary-task null response", async () => {
  let resolve!: (value: api.SkillTaskHistory | null) => void;
  vi.mocked(api.fetchSkillTaskHistory).mockReturnValueOnce(new Promise((done) => { resolve = done; }));
  panel();
  expect(screen.getByText("Loading Skill2Env history…")).toBeInTheDocument();
  resolve(null);
  await waitFor(() => expect(screen.queryByText("Loading Skill2Env history…")).not.toBeInTheDocument());
  expect(screen.queryByText("Skill2Env portfolio and run history")).not.toBeInTheDocument();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("re-reads the queued exact validation on its changes until its terminal outcome is visible here", async () => {
  vi.spyOn(api, "revalidateSkillTask").mockResolvedValue(GENERATION);
  const fetch = vi.fn().mockResolvedValueOnce(Response.json({ ...GENERATION, status: "running", stage: "validation" }))
    .mockResolvedValue(Response.json({ ...GENERATION, status: "succeeded", stage: "completed", candidates: [{ variant: 0, task_name: "review", status: "retained", task_id: "task", task_digest: "a".repeat(64) }] }));
  vi.stubGlobal("fetch", fetch);
  const user = userEvent.setup();
  panel();
  await user.click(await screen.findByText("Skill2Env portfolio and run history"));
  await user.click(screen.getByRole("button", { name: "Revalidate this version" }));
  expect(await screen.findByLabelText("Validation progress")).toHaveTextContent("running");
  // Past the old 1 s poll, nothing re-reads until the generation's job changes.
  await new Promise((resolve) => setTimeout(resolve, 1200));
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(streamSubjects()).toEqual(["job:validation-job", "skill2env:owner"]);
  await act(async () => { emitChange(["skill2env:owner"]); });
  await waitFor(() => expect(screen.getByLabelText("Validation progress")).toHaveTextContent("succeeded"));
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/skill2env/generations/validation"), expect.objectContaining({ signal: expect.any(AbortSignal), cache: "no-store" }));
  expect(screen.queryByText(/Track progress in My Tasks/)).not.toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Version 1" })).toBeInTheDocument();
});

it("reports a progress read failure with retry and preserves the generation's failure reason", async () => {
  vi.spyOn(api, "revalidateSkillTask").mockResolvedValue(GENERATION);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json({ detail: "status unavailable" }, { status: 503 }))
    .mockResolvedValue(Response.json({ ...GENERATION, status: "failed", stage: "failed", error: "verifier rejected the edited task" })));
  const user = userEvent.setup();
  panel();
  await user.click(await screen.findByText("Skill2Env portfolio and run history"));
  await user.click(screen.getByRole("button", { name: "Revalidate this version" }));
  expect(await screen.findByRole("button", { name: "Retry validation status" })).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Retry validation status" }));
  expect(await screen.findByText("verifier rejected the edited task")).toBeInTheDocument();
  expect(screen.getByLabelText("Validation progress")).toHaveTextContent("failed");
});

it.each(["task", "owner"])("does not carry exact-version validation progress into a different %s context", async (context) => {
  vi.spyOn(api, "revalidateSkillTask").mockResolvedValue(GENERATION);
  vi.spyOn(api, "fetchSkillGeneration").mockResolvedValue({ ...GENERATION, status: "running", stage: "private validation" });
  const user = userEvent.setup();
  const { client, rerender } = panel();
  await user.click(await screen.findByText("Skill2Env portfolio and run history"));
  await user.click(screen.getByRole("button", { name: "Revalidate this version" }));
  expect(await screen.findByLabelText("Validation progress")).toBeInTheDocument();
  rerender(<QueryClientProvider client={client}><LiveEventsProvider><Skill2EnvTaskHistory taskId={context === "task" ? "other-task" : "task"} userId={context === "owner" ? "other-owner" : "owner"} /></LiveEventsProvider></QueryClientProvider>);
  await screen.findByText("Skill2Env portfolio and run history");
  expect(screen.queryByLabelText("Validation progress")).not.toBeInTheDocument();
});

it("removes only actual deleted owner job/trial caches and notifies the visible view", async () => {
  const job = { id: "deleted-job", taskId: "task", status: "succeeded", kind: "harbor_run", environment: "docker", submittedAt: "2026-10-01T12:00:00Z", cancelRequestedAt: null, estimatedUsd: null, trialIds: ["deleted-trial"], liveTrialIds: [] };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.mocked(api.fetchSkillTaskHistory).mockResolvedValue({ ...HISTORY, runs: [...HISTORY.runs, { ...HISTORY.runs[0], job_id: "failed-job" }] });
  client.setQueryData(queryKeys.job("deleted-job", "owner"), job);
  client.setQueryData(queryKeys.activeRun("task", "owner"), { trackedJobId: job.id, latestSeen: job });
  const keys = [queryKeys.transcript("deleted-trial", "owner"), queryKeys.grade("deleted-trial", "owner"),
    ["trial", "deleted-trial", "traces", "owner"], ["trial", "deleted-trial", "verifier", "owner"],
    ["trial", "deleted-trial", "files", "", "owner"], ["trial", "deleted-trial", "file", "report.json", "owner"],
    ["trial", "deleted-trial", "output", "archive", "answer", "owner"], ["job-logs", "owner", "deleted-job", true]];
  for (const key of keys) client.setQueryData(key, { retained: true });
  const preserved = [queryKeys.job("failed-job", "owner"), queryKeys.grade("other-trial", "owner"),
    queryKeys.grade("deleted-trial", "other-owner"), ["trial", "deleted-trial", "verifier", "other-owner"], queryKeys.job("deleted-job", "other-owner")];
  for (const key of preserved) client.setQueryData(key, { retained: true });
  const failedJob = { ...job, id: "failed-job", trialIds: ["other-trial"] };
  const foreignJob = { ...job, id: "deleted-job" };
  client.setQueryData(queryKeys.job("failed-job", "owner"), failedJob);
  client.setQueryData(queryKeys.job("deleted-job", "other-owner"), foreignJob);
  vi.spyOn(api, "previewOwnerRunDeletion").mockResolvedValue({ preview_token: "preview", job_ids: [job.id, "failed-job"], expires_at: "2099-10-01T12:00:00Z" });
  vi.spyOn(api, "deleteOwnerRuns").mockResolvedValue({ purge_id: "purge", deleted_job_ids: [job.id], failed_job_ids: ["failed-job"] });
  const user = userEvent.setup();
  const { onRunsDeleted } = panel(client);
  await user.click(await screen.findByText("Skill2Env portfolio and run history"));
  for (const checkbox of screen.getAllByRole("checkbox")) await user.click(checkbox);
  await user.click(screen.getByRole("button", { name: "Preview selected run deletion" }));
  await user.click(await screen.findByRole("button", { name: "Delete selected runs" }));
  await waitFor(() => expect(onRunsDeleted).toHaveBeenCalledWith([job.id]));
  for (const key of keys) expect(client.getQueryData(key)).toBeUndefined();
  expect(client.getQueryData(queryKeys.job(job.id, "owner"))).toBeUndefined();
  expect(client.getQueryData(queryKeys.activeRun("task", "owner"))).toBeUndefined();
  expect(client.getQueryData(queryKeys.job("failed-job", "owner"))).toEqual(failedJob);
  expect(client.getQueryData(queryKeys.job("deleted-job", "other-owner"))).toEqual(foreignJob);
  for (const key of preserved.filter((key) => key[0] !== "job")) expect(client.getQueryData(key)).toEqual({ retained: true });
});
