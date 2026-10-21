import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { mount, setupTaskQaTest } from "./test-setup";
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
    if (path.endsWith("/evidence-choices")) return inventory;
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
    if (path.endsWith("/evidence-choices")) {
      if (refreshFailed) throw new Error("Evidence refresh failed");
      return inventory;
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
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.startsWith("/sessions?")) return { items: [], next_offset: null };
    if (path.endsWith("/evidence-choices")) return { max_selected_runs: 1, groups: [
      { id: "active", name: "Large group", unavailable: false, choices: [0, 1] },
    ], executions: ["one", "two"].map((id) => ({ run_id: id, job_id: id, trial_id: id, task_id: id,
      task_name: id, model: "gpt-6-luna", model_key: id, harness: "codex", version: "0.159.2",
      status: "succeeded", created_at: "2026-10-19T12:00:00Z" })) };
    return previous(path, ...args);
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

/** An oversized real-shaped group stays staged until the user chooses exact evidence within capacity. */
it.each(["models", "tasks"])("narrows an oversized active group before creating a conversation (narrow by %s)", async (narrowBy) => {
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
  const inventory = { max_selected_runs: 100, max_selected_execution_identities: 500,
    groups: [{ id: group, name: "Group 2", unavailable: false, choices: executions.map((_, index) => index) }], executions };
  const tasks = [...new Map(executions.map((execution) => [execution.task_id,
    { id: execution.task_id, title: execution.task_name }])).values(), { id: "00000000-0000-4000-a000-000000000010", title: "Task without run evidence" }];
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.startsWith("/sessions?")) return { items: [], next_offset: null };
    if (path.endsWith("/evidence-choices")) return inventory;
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
  const selection = await screen.findByRole("region", { name: "Choose conversation evidence" });
  expect(selection).toHaveTextContent("510 jobs and trials");
  expect(within(selection).getByRole("button", { name: "Create conversation" })).toBeDisabled();
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path, method]) => path === "/sessions" && method === "POST")).toBe(false);
  await user.click(await within(selection).findByText("Models (2/2)"));
  expect(within(selection).queryByText(/Current group evidence differs/)).not.toBeInTheDocument();
  expect(within(selection).getByRole("checkbox", { name: "Evidence model gpt-6-luna · max · openai" })).toBeChecked();
  expect(within(selection).getByRole("checkbox", { name: "Evidence model gpt-6.1-sol · max · openai" })).toBeChecked();
  await user.click(within(selection).getByRole("button", { name: "Clear models" }));
  expect(within(selection).getByRole("button", { name: "Create conversation" })).toBeDisabled();
  await user.click(within(selection).getByRole("checkbox", { name: "Evidence model gpt-6-luna · max · openai" }));
  expect(selection).toHaveTextContent("255 jobs and trials");
  if (narrowBy === "tasks") {
    await user.click(within(selection).getByText("Tasks (10/10)"));
    await user.click(within(selection).getByRole("button", { name: "Clear tasks" }));
    expect(within(selection).getByRole("button", { name: "Create conversation" })).toBeDisabled();
    await user.click(within(selection).getByRole("checkbox", { name: "Task 0" }));
    expect(selection).toHaveTextContent("51 jobs and trials");
    expect(selection).toHaveTextContent("1 run · 1 task");
    await user.click(within(selection).getByRole("button", { name: "All tasks" }));
    expect(selection).toHaveTextContent("255 jobs and trials");
    expect(selection).toHaveTextContent("1 run · 11 tasks");
    await user.click(within(selection).getByRole("button", { name: "Clear tasks" }));
    await user.click(within(selection).getByRole("checkbox", { name: "Task 0" }));
  }
  await user.click(within(selection).getByRole("button", { name: "Create conversation" }));

  const selected = executions.slice(0, narrowBy === "tasks" ? 50 : 250);
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith("/sessions", "POST", expect.objectContaining({
    context: expect.objectContaining({ task_ids: narrowBy === "tasks" ? [executions[0].task_id] : tasks.map((task) => task.id), editable_paths: [],
      group_ids: [executions[0].run_id], selected_jobs: { [executions[0].run_id]: [...new Set(selected.map((execution) => execution.job_id))] },
      trial_ids: selected.map((execution) => execution.trial_id),
      evidence_filter: expect.objectContaining({ comparison_id: group, model_keys: ["gpt-6-luna"] }) }),
  })));
  expect(vi.mocked(qa.qaRequest).mock.calls.filter(([path, method]) => path === "/sessions" && method === "POST")).toHaveLength(1);
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/launch") || path.endsWith("/messages"))).toBe(false);
  expect(localStorage.getItem("ge.leaderboard-group:admin:benchmark")).toBe(preference);
});

/** Stale active group selections must be visible and must not start a conversation. */
it.each(["missing", "unavailable"])("refuses a %s active group before creating a conversation", async (state) => {
  localStorage.setItem("ge.leaderboard-group:admin:benchmark", JSON.stringify(["active", null]));
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.startsWith("/sessions?")) return { items: [], next_offset: null };
    if (path.endsWith("/evidence-choices")) return { groups: state === "missing" ? [] : [
      { id: "active", name: "Unavailable group", unavailable: true, choices: [] },
    ], executions: [] };
    return previous(path, ...args);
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
    if (path.endsWith("/evidence-choices")) return { groups: [{ id: "comparison", name: "Empty group", unavailable: false, choices: [] }], executions: [] };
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

/** An empty saved-group catalog keeps benchmark tasks and avoids evidence reads before creation. */
it.each([true, false])("starts with an empty saved-group catalog (tasks available: %s)", async (hasTasks) => {
  vi.mocked(leaderboard.fetchLeaderboardGroupsSummary).mockResolvedValue({ archived: false, groups: [] });
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  let evidenceChoicesRequests = 0;
  let evidenceChoicesBeforePost: number | undefined;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.startsWith("/sessions?")) return { items: [], next_offset: null };
    if (path.endsWith("/evidence-choices")) {
      evidenceChoicesRequests += 1;
      return { groups: [], executions: [] };
    }
    if (path === "/sessions" && method === "POST") {
      evidenceChoicesBeforePost = evidenceChoicesRequests;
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
  expect(evidenceChoicesBeforePost).toBe(0);
  if (!hasTasks) expect(await screen.findByText("No tasks or completed runs are available for this benchmark yet. You can discuss the selected Prompts files.")).toBeVisible();
});
