import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { mount, setupTaskQaTest } from "./test-setup";
import { evidenceGroups, evidencePreview } from "./evidence-test-support";
import { ApiRequestError } from "@/data/client";
import * as qa from "@/data/task-qa-client";
import * as leaderboard from "@/data/custom-benchmark-leaderboard";

let row: qa.QaSession;

setupTaskQaTest(() => row, (value) => { row = value; });

/** Build a saved-group summary with the fields returned by the catalog API. */
function savedGroup(id: string) {
  return { group_id: id, name: `${id} group`, legacy: false, unavailable: false,
    task_ids: [], run_group_ids: null, task_version_from: 1, task_version_to: 1, harness_versions: {},
    task_versions: "combine" as const, harnesses: "combine" as const, harness_version_mode: "combine" as const };
}

beforeEach(() => vi.mocked(leaderboard.fetchLeaderboardGroupsSummary).mockResolvedValue({ archived: false, groups: [savedGroup("comparison")] }));

/** New benchmark chats inherit the shared active group's exact evidence instead of every run. */
it.each([true, false])("starts benchmark conversations from the active group without an Analyze handoff (saved group: %s)", async (saved) => {
  if (saved) localStorage.setItem("ge.leaderboard-group:admin:benchmark", JSON.stringify(["active", null]));
  vi.mocked(leaderboard.fetchLeaderboardGroupsSummary).mockResolvedValue({ archived: false, groups: [savedGroup("active"), savedGroup("other")] });
  const inventory = { groups: [
    { id: "other", name: "Other group", unavailable: false, choices: [1] },
    { id: "active", name: "Current group", unavailable: false, choices: [0] },
  ], executions: ["active", "other"].map((id) => ({ run_id: `${id}-run`, job_id: `${id}-job`, task_id: `${id}-task`,
    task_name: `${id} task`, trial_id: `${id}-trial`, model: "gpt-6-luna", harness: "codex", version: "1", status: "completed", created_at: "2026-10-19" })) };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.startsWith("/sessions?")) return { items: [], next_offset: null };
    if (path.endsWith("/evidence-groups")) return evidenceGroups(inventory);
    if (path.endsWith("/evidence-selection")) return evidencePreview(inventory, body);
    if (path === "/sessions" && method === "POST") {
      row = { ...row, turns: [], context: (body as { context: qa.QaContext }).context };
      return row;
    }
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.click(screen.getByRole("button", { name: "Start conversation" }));
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith("/sessions", "POST", expect.objectContaining({
    context: expect.objectContaining({ group_ids: ["active-run"], task_ids: ["active-task"], selected_jobs: { "active-run": ["active-job"] },
      trial_ids: ["active-trial"], evidence_filter: expect.objectContaining({ comparison_id: "active" }) }),
  })));
});

/** Under Model groups a new chat starts from the saved model groups, the choice the picker and Analyze open on. */
it.each([true, false])("starts from model groups when the Standard catalog is empty: %s", async (emptyStandard) => {
  localStorage.setItem("ge.leaderboard-grouping:admin:custom:benchmark", "models");
  if (emptyStandard) vi.mocked(leaderboard.fetchLeaderboardGroupsSummary).mockResolvedValue({ archived: false, groups: [] });
  const inventory = { groups: [
    { id: "comparison", name: "Standard group", unavailable: false, choices: [0] },
    { id: "models", name: "Model groups", unavailable: false, choices: [1], parts: [{ id: "early", name: "Early window", choices: [1] }] },
  ], executions: ["standard", "model"].map((id) => ({ run_id: `${id}-run`, job_id: `${id}-job`, task_id: `${id}-task`,
    task_name: `${id} task`, trial_id: `${id}-trial`, model: "gpt-6-luna", harness: "codex", version: "1", status: "completed", created_at: "2026-10-19" })) };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.startsWith("/sessions?")) return { items: [], next_offset: null };
    if (path.endsWith("/evidence-groups")) return evidenceGroups(inventory);
    if (path.endsWith("/evidence-selection")) return evidencePreview(inventory, body);
    if (path === "/sessions" && method === "POST") {
      row = { ...row, turns: [], context: (body as { context: qa.QaContext }).context };
      return row;
    }
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.click(screen.getByRole("button", { name: "Start conversation" }));
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith("/sessions", "POST", expect.objectContaining({
    context: expect.objectContaining({ group_ids: ["model-run"], trial_ids: ["model-trial"], evidence_filter: expect.objectContaining({ comparison_id: "models" }) }),
  })));
});

/** Run evidence supplies task scope even when the benchmark-member fallback cannot load. */
it.each(["pending", "failed", "changed", "removed", "refresh failed"])("rechecks run evidence before starting without benchmark members (%s)", async (state) => {
  let inventory = { groups: [
    { id: "comparison", name: "Available group", unavailable: false, choices: [0] },
  ], executions: [{ run_id: "run", job_id: "job", trial_id: "trial", task_id: "run-task",
    task_name: "Run task", model: "gpt-6-luna", harness: "codex", version: "1", status: "completed", created_at: "2026-10-19" }] };
  let refreshFailed = false;
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.startsWith("/sessions?")) return { items: [], next_offset: null };
    if (path.endsWith("/evidence-groups") || path.endsWith("/evidence-selection")) {
      if (refreshFailed) throw new Error("Evidence refresh failed");
      return path.endsWith("/evidence-groups") ? evidenceGroups(inventory) : evidencePreview(inventory, body);
    }
    if (path === "/sessions" && method === "POST") {
      row = { ...row, turns: [], context: (body as { context: qa.QaContext }).context };
      return row;
    }
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark", [], { availableTasksPending: state === "pending", availableTasksError: state !== "pending" ? "Member read failed" : undefined });
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  const start = screen.getByRole("button", { name: "Start conversation" });
  await waitFor(() => expect(start).toBeEnabled());
  if (state === "changed") inventory = { ...inventory, executions: inventory.executions.map((execution) => ({ ...execution, trial_id: "fresh-trial" })) };
  if (state === "removed") inventory = { groups: [{ ...inventory.groups[0], choices: [] }], executions: [] };
  if (state === "refresh failed") refreshFailed = true;
  await user.click(start);
  if (state === "refresh failed") {
    expect(await screen.findByRole("alert")).toHaveTextContent("Evidence refresh failed");
    expect(vi.mocked(qa.qaRequest).mock.calls.some(([path, method]) => path === "/sessions" && method === "POST")).toBe(false);
    return;
  }
  if (state === "removed") {
    await waitFor(() => expect(start).toBeDisabled());
    expect(vi.mocked(qa.qaRequest).mock.calls.some(([path, method]) => path === "/sessions" && method === "POST")).toBe(false);
    return;
  }
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith("/sessions", "POST", expect.objectContaining({
    context: expect.objectContaining({ task_ids: ["run-task"], group_ids: ["run"], selected_jobs: { run: ["job"] }, trial_ids: [state === "changed" ? "fresh-trial" : "trial"] }),
  })));
});

/** Limits refuse creation visibly rather than silently replacing current evidence with an empty scope. */
it("refuses an over-budget active group before creating a conversation", async () => {
  localStorage.setItem("ge.leaderboard-group:admin:benchmark", JSON.stringify(["active", null]));
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.startsWith("/sessions?")) return { items: [], next_offset: null };
    const inventory = { max_selected_runs: 1, groups: [
      { id: "active", name: "Large group", unavailable: false, choices: [0, 1] },
    ], executions: ["one", "two"].map((id) => ({ run_id: id, job_id: id, trial_id: id, task_id: id,
      task_name: id, model: "gpt-6-luna", model_key: id, harness: "codex", version: "0.159.2",
      status: "succeeded", created_at: "2026-10-19T12:00:00Z" })) };
    if (path.endsWith("/evidence-groups")) return evidenceGroups(inventory);
    if (path.endsWith("/evidence-selection")) return evidencePreview(inventory, body);
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.click(screen.getByRole("button", { name: "Start conversation" }));
  const selection = await screen.findByRole("region", { name: "Choose conversation evidence" });
  expect(selection).toHaveTextContent("2 runs");
  expect(await within(selection).findByText(/Select at most 1 runs/)).toBeInTheDocument();
  expect(within(selection).getByRole("button", { name: "Create conversation" })).toBeDisabled();
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path, method]) => path === "/sessions" && method === "POST")).toBe(false);
});

/** New conversations can narrow by run even when the full filter lists do not fit. */
it("starts from a run page when facets exceed capacity", async () => {
  localStorage.setItem("ge.leaderboard-group:admin:benchmark", JSON.stringify(["active", null]));
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  const executions = ["one", "two"].map((id) => ({ run_id: id, job_id: "job-" + id, trial_id: "trial-" + id,
    task_id: "task-" + id, task_name: id, model: "model", harness: "codex", version: "1",
    status: "succeeded", created_at: "2026-10-19T12:00:00Z" }));
  const inventory = { groups: [{ id: "active", name: "Large group", unavailable: false, choices: [0, 1] }], executions };
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.startsWith("/sessions?")) return { items: [], next_offset: null };
    if (path.endsWith("/evidence-groups")) return evidenceGroups(inventory);
    if (path.endsWith("/evidence-selection")) {
      const request = body as { filter: qa.QaEvidenceFilter; include_selection: boolean };
      if (!request.filter.run_id && request.include_selection) throw new ApiRequestError("Too large", 413);
      return { ...evidencePreview(inventory, body), runs_only: true, models: [], tasks: [], harnesses: [], versions: [] };
    }
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.click(screen.getByRole("button", { name: "Start conversation" }));
  const picker = within(await screen.findByRole("region", { name: "Choose conversation evidence" }));
  const submit = picker.getByRole("button", { name: "Create conversation" });
  const run = await picker.findByLabelText("Evidence run");
  expect(run).toBeVisible();
  expect(picker.queryByLabelText("Evidence harness")).toBeNull();
  expect(submit).toBeDisabled();
  await user.selectOptions(run, "two");
  await waitFor(() => expect(submit).toBeEnabled());
  await user.click(submit);
  expect(qa.qaRequest).toHaveBeenCalledWith("/sessions", "POST", expect.objectContaining({
    context: expect.objectContaining({ group_ids: ["two"], selected_jobs: { two: ["job-two"] }, trial_ids: ["trial-two"] }),
  }));
});

/** A real-shaped group of 510 jobs and trials starts its conversation whole, with no narrowing step. */
it("creates a conversation from a large active group without narrowing it", async () => {
  const group = "00000000-0000-0000-0000-000000000000";
  const preference = JSON.stringify([group, null]);
  localStorage.setItem("ge.leaderboard-group:admin:benchmark", preference);
  const executions = Array.from({ length: 500 }, (_, index) => {
    const model = index < 250 ? "gpt-6-luna" : "gpt-6.1-sol";
    const job = Math.floor(index / 50);
    return { run_id: `00000000-0000-4000-8000-00000000000${index < 250 ? 1 : 2}`,
      job_id: `00000000-0000-4000-9000-${job.toString().padStart(12, "0")}`,
      task_id: `00000000-0000-4000-a000-${job.toString().padStart(12, "0")}`, task_name: `Task ${job}`,
      trial_id: `00000000-0000-4000-b000-${index.toString().padStart(12, "0")}`,
      model, model_name: model, model_key: model, model_provider: "openai", reasoning_effort: "max",
      harness: "codex", version: "0.159.2", status: "succeeded", created_at: "2026-10-19T12:00:00Z" };
  });
  const inventory = { max_selected_runs: 100,
    groups: [{ id: group, name: "Group 2", unavailable: false, choices: executions.map((_, index) => index) }], executions };
  const tasks = [...new Map(executions.map((execution) => [execution.task_id,
    { id: execution.task_id, title: execution.task_name }])).values(), { id: "00000000-0000-4000-a000-000000000010", title: "Task without run evidence" }];
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.startsWith("/sessions?")) return { items: [], next_offset: null };
    if (path.endsWith("/evidence-groups")) return evidenceGroups(inventory);
    if (path.endsWith("/evidence-selection")) return evidencePreview(inventory, body);
    if (path === "/sessions" && method === "POST") {
      row = { ...row, turns: [], context: (body as { context: qa.QaContext }).context };
      return row;
    }
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark", tasks);
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.click(screen.getByRole("button", { name: "Start conversation" }));
  const runs = [...new Set(executions.map((execution) => execution.run_id))];
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith("/sessions", "POST", expect.objectContaining({
    context: expect.objectContaining({
      group_ids: runs,
      selected_jobs: Object.fromEntries(runs.map((run) => [run,
        [...new Set(executions.filter((execution) => execution.run_id === run).map((execution) => execution.job_id))]])),
      trial_ids: executions.map((execution) => execution.trial_id),
      evidence_filter: expect.objectContaining({ comparison_id: group }) }),
  })));
  expect(screen.queryByRole("region", { name: "Choose conversation evidence" })).not.toBeInTheDocument();
  expect(vi.mocked(qa.qaRequest).mock.calls.filter(([path, method]) => path === "/sessions" && method === "POST")).toHaveLength(1);
  expect(localStorage.getItem("ge.leaderboard-group:admin:benchmark")).toBe(preference);
});

/** Stale active group selections must be visible and must not start a conversation. */
it.each(["missing", "unavailable"])("refuses a %s active group before creating a conversation", async (state) => {
  localStorage.setItem("ge.leaderboard-group:admin:benchmark", JSON.stringify(["active", null]));
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.startsWith("/sessions?")) return { items: [], next_offset: null };
    const inventory = { groups: state === "missing" ? [] : [
      { id: "active", name: "Unavailable group", unavailable: true, choices: [] },
    ], executions: [] };
    if (path.endsWith("/evidence-groups")) return evidenceGroups(inventory);
    if (path.endsWith("/evidence-selection")) return evidencePreview(inventory, body);
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.click(screen.getByRole("button", { name: "Start conversation" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("The active group is unavailable");
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path, method]) => path === "/sessions" && method === "POST")).toBe(false);
});

/** Benchmarks without eligible runs still start with their current tasks and explain empty evidence. */
it.each([true, false])("starts from benchmark tasks without runs (tasks available: %s)", async (hasTasks) => {
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.startsWith("/sessions?")) return { items: [], next_offset: null };
    const inventory = { groups: [{ id: "comparison", name: "Empty group", unavailable: false, choices: [] }], executions: [] };
    if (path.endsWith("/evidence-groups")) return evidenceGroups(inventory);
    if (path.endsWith("/evidence-selection")) return evidencePreview(inventory, body);
    if (path === "/sessions" && method === "POST") {
      row = { ...row, turns: [], context: (body as { context: qa.QaContext }).context };
      return row;
    }
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark", hasTasks ? [{ id: "benchmark-task", title: "Current task" }] : []);
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.click(screen.getByRole("button", { name: "Start conversation" }));
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith("/sessions", "POST", expect.objectContaining({
    context: expect.objectContaining({ task_ids: hasTasks ? ["benchmark-task"] : [] }),
  })));
  if (!hasTasks) expect(await screen.findByText("No tasks or completed runs are available for this benchmark yet. You can discuss the selected Prompts files.")).toBeVisible();
});

/** An empty Standard catalog starts with tasks even if evidence endpoints are unavailable. */
it.each([true, false])("starts with an empty saved-group catalog (tasks available: %s)", async (hasTasks) => {
  vi.mocked(leaderboard.fetchLeaderboardGroupsSummary).mockResolvedValue({ archived: false, groups: [] });
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  let evidenceRequests = 0;
  let evidenceBeforePost: number | undefined;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.startsWith("/sessions?")) return { items: [], next_offset: null };
    if (path.endsWith("/evidence-groups") || path.endsWith("/evidence-selection")) {
      evidenceRequests += 1;
      throw new Error("Evidence service unavailable");
    }
    if (path === "/sessions" && method === "POST") {
      evidenceBeforePost = evidenceRequests;
      row = { ...row, turns: [], context: (body as { context: qa.QaContext }).context };
      return row;
    }
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark", hasTasks ? [{ id: "benchmark-task", title: "Current task" }] : []);
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.click(screen.getByRole("button", { name: "Start conversation" }));
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith("/sessions", "POST", expect.objectContaining({
    context: expect.objectContaining({ task_ids: hasTasks ? ["benchmark-task"] : [] }),
  })));
  expect(evidenceBeforePost).toBe(0);
  if (!hasTasks) expect(await screen.findByText("No tasks or completed runs are available for this benchmark yet. You can discuss the selected Prompts files.")).toBeVisible();
});
