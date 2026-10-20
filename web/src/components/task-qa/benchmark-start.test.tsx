import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { mount, setupTaskQaTest } from "./test-setup";
import * as qa from "@/data/task-qa-client";
import * as leaderboard from "@/data/custom-benchmark-leaderboard";

let row: qa.QaSession;

setupTaskQaTest(() => row, (value) => { row = value; });

/** New benchmark chats inherit the shared active group's exact evidence instead of every run. */
it("starts benchmark conversations from the active group without an Analyze handoff", async () => {
  localStorage.setItem("ge.leaderboard-group:admin:benchmark", JSON.stringify(["active", null]));
  const inventory = { groups: [
    { id: "active", name: "Current group", unavailable: false, choices: [0] },
    { id: "other", name: "Other group", unavailable: false, choices: [1] },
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

/** Limits refuse creation visibly rather than silently replacing current evidence with an empty scope. */
it("refuses an over-budget active group before creating a conversation", async () => {
  localStorage.setItem("ge.leaderboard-group:admin:benchmark", JSON.stringify(["active", null]));
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.startsWith("/sessions?")) return { items: [], next_offset: null };
    if (path.endsWith("/evidence-choices")) return { max_selected_runs: 1, groups: [
      { id: "active", name: "Large group", unavailable: false, choices: [0, 1] },
    ], executions: ["one", "two"].map((id) => ({ run_id: id, job_id: id, trial_id: id, task_id: id })) };
    return previous(path, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.click(screen.getByRole("button", { name: "Start conversation" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("active group exceeds");
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path, method]) => path === "/sessions" && method === "POST")).toBe(false);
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
