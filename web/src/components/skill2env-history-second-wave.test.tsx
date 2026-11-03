import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as benchmarks from "@/data/custom-benchmarks-client";
import * as api from "@/data/skill2env-client";
import { emitChange, installFakeEventSource, streamSubjects } from "@/lib/live-events.test-support";
import { LiveEventsProvider } from "@/lib/live-events";
import { Skill2EnvTaskHistory } from "./skill2env-task-history";

const HISTORY: api.SkillTaskHistory = {
  versions: [{ task_id: "task", digest: "a".repeat(64), version: 1, current: true }],
  runs: [{ job_id: "old-run", task_id: "earlier", status: "succeeded", earlier_task_version: true, created_at: "2026-10-01T12:00:00Z" }],
};
const PREVIEW = { preview_token: "old-preview", job_ids: ["old-run"], expires_at: "2099-10-01T12:00:00Z" };
const GENERATION: api.SkillGeneration = {
  generation_id: "old-validation", job_id: "old-validation-job", status: "pending", stage: "queued",
  source: { source_id: "source", source_kind: "upload", source_url: null, source_revision: null,
    skill_path: "review", name: "review", description: "", license: "unknown", manifest_digest: "a".repeat(64), bundle_digest: "b".repeat(64), file_count: 1, size_bytes: 10 },
  options: { model: "gpt-5.6-sol", reasoning_effort: "high", max_tasks_per_skill: 1 }, candidates: [],
  created_at: "2026-10-01T12:00:00Z", updated_at: "2026-10-01T12:00:00Z", error: null,
};
const clients: QueryClient[] = [];

/** Exposes unresolved API responses for real component navigation races. */
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}

/** Retains the same mounted wrapper and query client when its owner or task changes. */
function panel() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0, staleTime: Infinity } } });
  clients.push(client);
  const onRunsDeleted = vi.fn();
  const view = render(<QueryClientProvider client={client}><LiveEventsProvider><Skill2EnvTaskHistory taskId="task" userId="owner" onRunsDeleted={onRunsDeleted} /></LiveEventsProvider></QueryClientProvider>);
  /** Switches cached history without a loading interval hiding stale controls. */
  function navigate(context: "task" | "owner") {
    const taskId = context === "task" ? "new-task" : "task";
    const userId = context === "owner" ? "new-owner" : "owner";
    client.setQueryData(["skill2env", "history", userId, taskId], {
      versions: [{ ...HISTORY.versions[0], task_id: taskId }],
      runs: [{ ...HISTORY.runs[0], job_id: "new-run", task_id: taskId, earlier_task_version: false }],
    });
    view.rerender(<QueryClientProvider client={client}><LiveEventsProvider><Skill2EnvTaskHistory taskId={taskId} userId={userId} onRunsDeleted={onRunsDeleted} /></LiveEventsProvider></QueryClientProvider>);
  }
  return { ...view, client, navigate, onRunsDeleted };
}

/** Opens deletion controls and selects the displayed terminal run. */
async function selectRun() {
  const user = userEvent.setup();
  await user.click(await screen.findByText("Skill2Env portfolio and run history"));
  await user.click(screen.getByRole("checkbox"));
  return user;
}

beforeEach(() => {
  installFakeEventSource();
  vi.spyOn(api, "fetchSkillTaskHistory").mockResolvedValue(HISTORY);
  vi.spyOn(benchmarks, "fetchCustomBenchmarks").mockResolvedValue([]);
  vi.spyOn(api, "fetchSkillSharingRequests").mockResolvedValue([]);
});
afterEach(() => { cleanup(); for (const client of clients.splice(0)) client.clear(); vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

it.each(["task", "owner"] as const)("immediately discards selection and confirmation in a different %s scope", async (context) => {
  vi.spyOn(api, "previewOwnerRunDeletion").mockResolvedValue(PREVIEW);
  const remove = vi.spyOn(api, "deleteOwnerRuns").mockResolvedValue({ purge_id: "purge", deleted_job_ids: ["old-run"], failed_job_ids: [] });
  const view = panel();
  const user = await selectRun();
  await user.click(screen.getByRole("button", { name: "Preview selected run deletion" }));
  await screen.findByRole("alertdialog");
  view.navigate(context);
  expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  expect(screen.getByRole("checkbox", { hidden: true })).not.toBeChecked();
  expect(screen.getByRole("button", { name: "Preview selected run deletion", hidden: true })).toBeDisabled();
  expect(remove).not.toHaveBeenCalled();
});

it.each(["task", "owner"] as const)("drops pending preview results and releases controls in a different %s scope", async (context) => {
  const pending = deferred<typeof PREVIEW>();
  vi.spyOn(api, "previewOwnerRunDeletion").mockReturnValue(pending.promise);
  const view = panel();
  const user = await selectRun();
  await user.click(screen.getByRole("button", { name: "Preview selected run deletion" }));
  view.navigate(context);
  expect(screen.getByRole("button", { name: "Revalidate this version", hidden: true })).toBeEnabled();
  await act(async () => { pending.resolve(PREVIEW); await pending.promise; });
  expect(screen.queryByRole("alertdialog", { hidden: true })).not.toBeInTheDocument();
  expect(screen.getByRole("checkbox", { hidden: true })).not.toBeChecked();
});

it.each(["task", "owner"] as const)("ignores late validation notices and failures after switching %s scope", async (context) => {
  const pending = deferred<api.SkillGeneration>();
  vi.spyOn(api, "revalidateSkillTask").mockReturnValue(pending.promise);
  vi.spyOn(api, "fetchSkillGeneration").mockResolvedValue(GENERATION);
  const view = panel();
  const user = userEvent.setup();
  await user.click(await screen.findByText("Skill2Env portfolio and run history"));
  await user.click(screen.getByRole("button", { name: "Revalidate this version" }));
  view.navigate(context);
  await act(async () => { pending.resolve(GENERATION); await pending.promise; });
  expect(screen.queryByText("Validation queued for this task version.")).not.toBeInTheDocument();
  expect(screen.queryByLabelText("Validation progress")).not.toBeInTheDocument();
  const failed = deferred<api.SkillGeneration>();
  vi.mocked(api.revalidateSkillTask).mockReturnValue(failed.promise);
  fireEvent.click(screen.getByRole("button", { name: "Revalidate this version", hidden: true }));
  view.navigate(context === "task" ? "owner" : "task");
  await act(async () => { failed.reject(new Error("old private failure")); await failed.promise.catch(() => undefined); });
  expect(screen.queryByText("old private failure")).not.toBeInTheDocument();
});

it("finishes confirmed old deletion without reporting it or selecting failed runs in the new view", async () => {
  const pending = deferred<Awaited<ReturnType<typeof api.deleteOwnerRuns>>>();
  vi.spyOn(api, "previewOwnerRunDeletion").mockResolvedValue(PREVIEW);
  vi.spyOn(api, "deleteOwnerRuns").mockReturnValue(pending.promise);
  const view = panel();
  view.client.setQueryData(["job", "old-run", "owner"], { id: "old-run", trialIds: [], liveTrialIds: [] });
  const user = await selectRun();
  await user.click(screen.getByRole("button", { name: "Preview selected run deletion" }));
  await user.click(await screen.findByRole("button", { name: "Delete selected runs" }));
  view.navigate("task");
  await act(async () => { pending.resolve({ purge_id: "purge", deleted_job_ids: ["old-run"], failed_job_ids: ["failed-old-run"] }); await pending.promise; });
  await waitFor(() => expect(view.client.getQueryData(["job", "old-run", "owner"])).toBeUndefined());
  expect(view.onRunsDeleted).not.toHaveBeenCalled();
  expect(screen.queryByText(/Deleted 1 selected runs/)).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Preview selected run deletion", hidden: true })).toBeDisabled();
});

it.each([true, false])("re-reads an active earlier-version=%s row on its job's change until its checkbox enables, then stops listening", async (earlier) => {
  vi.useFakeTimers();
  const running = { ...HISTORY, runs: [{ ...HISTORY.runs[0], job_id: "already-terminal" }, { ...HISTORY.runs[0], task_id: earlier ? "earlier" : "task", earlier_task_version: earlier, status: "running" }] };
  const completed = { ...running, runs: running.runs.map((run) => ({ ...run, status: "succeeded" })) };
  const history = vi.mocked(api.fetchSkillTaskHistory).mockResolvedValueOnce(running).mockResolvedValue(completed);
  panel();
  await act(async () => { await vi.advanceTimersByTimeAsync(50); });
  expect(screen.getAllByRole("checkbox", { hidden: true })[1]).toBeDisabled();
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(history).toHaveBeenCalledTimes(1);
  expect(streamSubjects()).toEqual(["job:old-run"]);
  await act(async () => { emitChange(["job:old-run"]); await vi.advanceTimersByTimeAsync(1); });
  expect(screen.getAllByRole("checkbox", { hidden: true })[1]).toBeEnabled();
  expect(screen.getAllByRole("checkbox", { hidden: true })[1].closest("li")).toHaveTextContent("succeeded");
  expect(history).toHaveBeenCalledTimes(2);
  expect(streamSubjects()).toEqual([]);
});

it("offers Retry after a failed history read and reads nothing on a timer", async () => {
  vi.useFakeTimers();
  const history = vi.mocked(api.fetchSkillTaskHistory).mockResolvedValueOnce({ ...HISTORY, runs: [{ ...HISTORY.runs[0], status: "running" }] }).mockRejectedValue(new Error("history unavailable"));
  panel();
  await act(async () => { await vi.advanceTimersByTimeAsync(50); });
  await act(async () => { emitChange(["job:old-run"]); await vi.advanceTimersByTimeAsync(1); });
  expect(screen.getByRole("button", { name: "Retry history" })).toBeInTheDocument();
  expect(history).toHaveBeenCalledTimes(2);
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(history).toHaveBeenCalledTimes(2);
});

// 201 rows: about 1.3 s alone, past the 5 s default under the full parallel suite.
it("caps deletion at 200 while allowing deselection and a replacement run", async () => {
  vi.mocked(api.fetchSkillTaskHistory).mockResolvedValue({ ...HISTORY, runs: Array.from({ length: 201 }, (_, index) => ({ ...HISTORY.runs[0], job_id: `run-${index}` })) });
  const preview = vi.spyOn(api, "previewOwnerRunDeletion").mockResolvedValue(PREVIEW);
  panel();
  await screen.findByText("Skill2Env portfolio and run history");
  const boxes = screen.getAllByRole("checkbox", { hidden: true });
  for (const box of boxes.slice(0, 200)) fireEvent.click(box);
  expect(boxes[200]).toBeDisabled();
  expect(boxes[0]).toBeEnabled();
  expect(screen.getByText("Select up to 200 runs per deletion.")).toBeInTheDocument();
  fireEvent.click(boxes[0]);
  expect(boxes[200]).toBeEnabled();
  fireEvent.click(boxes[200]);
  fireEvent.click(screen.getByRole("button", { name: "Preview selected run deletion", hidden: true }));
  await waitFor(() => expect(preview).toHaveBeenCalledWith(Array.from({ length: 200 }, (_, index) => `run-${index + 1}`)));
}, 30000);
