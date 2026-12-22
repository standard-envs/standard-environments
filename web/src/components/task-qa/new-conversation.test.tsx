import { QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { analyzePreview, chatAccess, context, modelsPreview, mount, queryClient, setupTaskQaTest } from "./test-setup";
import { TaskQa } from "../task-qa";
import { evidenceGroups, evidencePreview } from "./evidence-test-support";
import * as qa from "@/data/task-qa-client";
import * as modelGroups from "@/data/leaderboard-model-groups";

vi.mock("@/data/leaderboard-model-groups", async (importOriginal) => ({ ...await importOriginal<typeof import("@/data/leaderboard-model-groups")>(),
  fetchModelGroupDefault: vi.fn(async () => ({ audience: null, settings_ids: {} })) }));

let row: qa.QaSession;

setupTaskQaTest(() => row, (value) => { row = value; });

const HANDOFF = "ge.task-qa-analyze:admin:benchmark";
const REFUSAL = "Select the completed run underlying this analysis first";

/** One completed run in the active group for the scoped preview fixture. */
const inventory = { groups: [{ id: "comparison", name: "Active group", unavailable: false, choices: [0] }],
  executions: [{ run_id: "run", job_id: "job", task_id: "task", task_name: "Task", trial_id: "trial",
    model: "gpt-6-luna", harness: "codex", version: "1", status: "completed", created_at: "2026-10-30" }] };

/** Serve an open benchmark conversation whose history lags behind newly created rows. */
function serveBenchmark(preview: () => Promise<qa.QaContext>) {
  localStorage.setItem("ge.task-qa:admin:benchmark", "session");
  row = { ...row, turns: [] };
  const opened = row;
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/analyze-context")) return preview();
    if (path.startsWith("/sessions?")) return { items: [opened], next_offset: null };
    if (path.endsWith("/evidence-groups")) return evidenceGroups(inventory);
    if (path.endsWith("/evidence-selection")) return evidencePreview(inventory, body);
    if (path.endsWith("/refinement-targets")) return [];
    if (path === "/sessions" && method === "POST") {
      row = { ...opened, session_id: "fresh", title: "Task QA", turns: [], context: (body as { context: qa.QaContext }).context };
      return row;
    }
    return previous(path, method, body, ...args);
  });
}

/** The context each POST /sessions call sent, oldest first. */
function created() {
  return vi.mocked(qa.qaRequest).mock.calls
    .filter(([path, method]) => path === "/sessions" && method === "POST")
    .map(([, , body]) => (body as { context: qa.QaContext }).context);
}

it("starts a refinement from an issue on its frozen evidence, in Refine skills, with its objective", async () => {
  const start = { title: "Refine: Ask first", objective: "Ask first Expected: Fewer misses",
    context: { ...context, issue_id: "issue", trial_ids: ["trial"], group_ids: ["run"], analysis_ids: ["report"], selected_jobs: { run: ["job"] } } };
  serveBenchmark(async () => { throw new Error("no handoff"); });
  const served = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) =>
    path.endsWith("/issues/issue/start") ? start : served(path, ...args));
  const left = vi.fn();
  const user = userEvent.setup();
  mount("benchmark", undefined, { issueId: "issue", onIssueLeft: left });
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  expect(await screen.findByText("Ask first Expected: Fewer misses")).toBeInTheDocument();
  expect(screen.getByText(/1 run · .* · 1 report · 1 attempt selected/)).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Start refinement" }));

  await waitFor(() => expect(created()).toHaveLength(1));
  expect(created()[0]!.issue_id).toBe("issue");
  await waitFor(() => expect(left).toHaveBeenCalled());
  expect(await screen.findByRole("combobox", { name: "Message action" })).toHaveValue("refine");
  expect(await screen.findByDisplayValue("Ask first Expected: Fewer misses")).toBeInTheDocument();
});

it("offers Set up, not a refinement, to a caller with no pick who arrives from an issue", async () => {
  chatAccess.needsPick = true;
  serveBenchmark(async () => { throw new Error("no handoff"); });
  const user = userEvent.setup();
  const left = vi.fn();
  mount("benchmark", undefined, { issueId: "issue", onIssueLeft: left });
  await user.click(screen.getByRole("button", { name: "Task QA" }));

  expect(await screen.findByRole("link", { name: "Set up" })).toHaveAttribute("href", "/settings?section=plugins&plugin=task-qa");
  expect(screen.queryByRole("button", { name: "Start refinement" })).not.toBeInTheDocument();
  expect(left).not.toHaveBeenCalled();
  // Choosing anything else lets the issue go, so a saved conversation can open.
  await user.click(screen.getByRole("button", { name: "New" }));
  expect(left).toHaveBeenCalled();
  expect(created()).toHaveLength(0);
});

/** New waits for the grouping the chat starts from, so a saved Model groups setup is not read as Standard. */
it("holds New until the opening grouping resolves, then starts from the model groups", async () => {
  serveBenchmark(async () => { throw new Error("no handoff"); });
  let open!: (opening: { audience: "custom"; settings_ids: object }) => void;
  vi.mocked(modelGroups.fetchModelGroupDefault).mockReturnValueOnce(new Promise((done) => { open = done; }));
  const served = vi.mocked(qa.qaRequest).getMockImplementation()!;
  const modelInventory = { groups: [
    { id: "comparison", name: "Standard group", unavailable: false, choices: [0] },
    { id: "models", name: "Model groups", unavailable: false, choices: [1] },
  ], executions: ["standard", "model"].map((id) => ({ ...inventory.executions[0], run_id: `${id}-run`, job_id: `${id}-job`, trial_id: `${id}-trial` })) };
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/evidence-groups")) return evidenceGroups(modelInventory);
    if (path.endsWith("/evidence-selection")) return evidencePreview(modelInventory, body);
    return served(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByRole("option", { name: "Question" });
  expect(screen.getByRole("button", { name: "New" })).toBeDisabled();
  open({ audience: "custom", settings_ids: {} });
  await waitFor(() => expect(screen.getByRole("button", { name: "New" })).toBeEnabled());
  await user.click(screen.getByRole("button", { name: "New" }));
  await waitFor(() => expect(created()).toHaveLength(1));
  expect(created()[0]).toMatchObject({ group_ids: ["model-run"], evidence_filter: expect.objectContaining({ comparison_id: "models" }) });
});

it("opens a new conversation from New and selects it before history refreshes", async () => {
  serveBenchmark(async () => { throw new Error("no handoff"); });
  let release!: () => void;
  const refreshed = new Promise<void>((done) => { release = done; });
  const served = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.startsWith("/sessions?") && created().length) {
      await refreshed;
      return { items: [row, { ...row, session_id: "session", title: "Question" }], next_offset: null };
    }
    return served(path, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByRole("option", { name: "Question" });
  await user.click(screen.getByRole("button", { name: "New" }));
  await waitFor(() => expect(created()).toHaveLength(1));
  const picker = screen.getByRole("combobox", { name: "Conversation history" });
  await waitFor(() => expect(picker).toHaveValue("fresh"));
  expect(within(picker).getByRole("option", { name: "New conversation" })).toBeInTheDocument();
  release();
  await waitFor(() => expect(within(picker).getAllByRole("option")).toHaveLength(3));
  expect(picker).toHaveValue("fresh");
});

/** Analyze's rows stay in the URL after a chat used them, and they are no new request. */
it("starts a plain conversation after a handoff whose rows stay in the URL", async () => {
  const preview = await analyzePreview();
  const saved = JSON.parse(localStorage.getItem(HANDOFF)!) as { candidate_ids: string[] };
  const rows = saved.candidate_ids.map((id) => `compare=${encodeURIComponent(id)}`).join("&");
  window.history.pushState({}, "", `?view=qa&${rows}`);
  serveBenchmark(async () => preview);
  localStorage.removeItem("ge.task-qa:admin:benchmark");
  const user = userEvent.setup();
  mount("benchmark");
  try {
    await user.click(screen.getByRole("button", { name: "Task QA" }));
    await user.click(await screen.findByRole("button", { name: "Start conversation" }));
    await waitFor(() => expect(created()).toHaveLength(1));
    await waitFor(() => expect(localStorage.getItem(HANDOFF)).toBeNull());
    await user.click(screen.getByRole("button", { name: "New" }));
    await waitFor(() => expect(created()).toHaveLength(2));
    expect(created()[1]).not.toHaveProperty("analyze_selection");
    expect(screen.queryByText(/Open Analyze to resolve/)).not.toBeInTheDocument();
  } finally {
    window.history.pushState({}, "", "/");
  }
});

/** Analyze keeps each grouping's rows in its own URL field, so a used Model groups handoff leaves Standard rows behind too. */
it("starts a plain conversation after a Model groups handoff while Standard rows stay in the URL", async () => {
  const preview = await modelsPreview();
  let open!: (opening: { audience: "custom"; settings_ids: { custom: string } }) => void;
  vi.mocked(modelGroups.fetchModelGroupDefault).mockReturnValueOnce(new Promise((done) => { open = done; }));
  window.history.pushState({}, "", "?view=qa&compare=row%3Astale&model_lineup=group%3Aearly");
  serveBenchmark(async () => preview);
  localStorage.removeItem("ge.task-qa:admin:benchmark");
  const user = userEvent.setup();
  mount("benchmark");
  try {
    await user.click(screen.getByRole("button", { name: "Task QA" }));
    const start = await screen.findByRole("button", { name: "Start conversation" });
    expect(start).toBeDisabled();
    expect(created()).toHaveLength(0);
    expect(screen.queryByText(/Open Analyze to resolve/)).not.toBeInTheDocument();
    open({ audience: "custom", settings_ids: { custom: "b0b48ef2-67f2-4d72-9d93-193a74ea8660" } });
    await waitFor(() => expect(start).toBeEnabled());
    await user.click(start);
    await waitFor(() => expect(created()).toHaveLength(1));
    await waitFor(() => expect(localStorage.getItem(HANDOFF)).toBeNull());
    await user.click(screen.getByRole("button", { name: "New" }));
    await waitFor(() => expect(created()).toHaveLength(2));
    expect(created()[1]).not.toHaveProperty("analyze_selection");
    expect(screen.queryByText(/Open Analyze to resolve/)).not.toBeInTheDocument();
  } finally {
    window.history.pushState({}, "", "/");
  }
});

/** A conversation started before history arrives still has its row in the picker. */
it("lists a conversation created before history loaded", async () => {
  serveBenchmark(async () => { throw new Error("no handoff"); });
  let release!: () => void;
  const loaded = new Promise<void>((done) => { release = done; });
  const served = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.startsWith("/sessions?")) await loaded;
    return served(path, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.click(await screen.findByRole("button", { name: "New" }));
  try {
    await waitFor(() => expect(created()).toHaveLength(1));
    const picker = screen.getByRole("combobox", { name: "Conversation history" });
    await waitFor(() => expect(picker).toHaveValue("fresh"));
    expect(within(picker).getByRole("option", { name: "New conversation" })).toBeInTheDocument();
  } finally { release(); }
});

it("keeps New enabled for a refused handoff and offers to start without it", async () => {
  await analyzePreview();
  serveBenchmark(async () => { throw new Error(REFUSAL); });
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByRole("option", { name: "Question" });
  await waitFor(() => expect(queryClient.getQueryCache().findAll({ queryKey: ["task-qa-analyze-context"] })[0]?.state.status).toBe("error"));
  const fresh = screen.getByRole("button", { name: "New" });
  expect(fresh).toBeEnabled();
  await user.click(fresh);
  expect(await screen.findByText(REFUSAL)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Retry Analyze selection" })).toBeInTheDocument();
  expect(created()).toHaveLength(0);
  await user.click(screen.getByRole("button", { name: "Start without Analyze selection" }));
  await waitFor(() => expect(created()).toHaveLength(1));
  expect(created()[0]).not.toHaveProperty("analyze_selection");
  expect(created()[0]).toMatchObject({ group_ids: ["run"], selected_jobs: { run: ["job"] } });
  expect(localStorage.getItem(HANDOFF)).toBeNull();
});

it("consumes the handoff once a conversation is created from it", async () => {
  const preview = await analyzePreview();
  serveBenchmark(async () => preview);
  localStorage.removeItem("ge.task-qa:admin:benchmark");
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText("Shared comparison", { selector: "strong" });
  await user.click(screen.getByRole("button", { name: "Start conversation" }));
  await waitFor(() => expect(created()).toHaveLength(1));
  expect(created()[0].analyze_selection).toEqual(preview.analyze_selection);
  await waitFor(() => expect(localStorage.getItem(HANDOFF)).toBeNull());
  await user.click(screen.getByRole("button", { name: "New" }));
  await waitFor(() => expect(created()).toHaveLength(2));
  expect(created()[1]).not.toHaveProperty("analyze_selection");
});

it("keeps the composer mode and a hidden rail when switching conversations", async () => {
  serveBenchmark(async () => { throw new Error("no handoff"); });
  const served = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => path.startsWith("/sessions?")
    ? { items: [row, { ...row, session_id: "other", title: "Other question" }], next_offset: null }
    : served(path, ...args));
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.selectOptions(await screen.findByLabelText("Message action"), "refine");
  await user.click(screen.getByRole("button", { name: "Hide selectors" }));
  await user.selectOptions(screen.getByRole("combobox", { name: "Conversation history" }), "other");
  await waitFor(() => expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path === "/sessions/other")).toBe(true));
  expect(await screen.findByLabelText("Message action")).toHaveValue("refine");
  expect(screen.getByRole("button", { name: "Show selection" })).toBeInTheDocument();
  expect(screen.queryByRole("complementary", { name: "Task QA controls" })).not.toBeInTheDocument();
});

it.each(["pick", "closed"] as const)("skips benchmark evidence while %s blocks starting and resumes after unblocking", async (blocked) => {
  localStorage.setItem("ge.leaderboard-grouping:admin:custom:benchmark", "standard");
  chatAccess.needsPick = blocked === "pick";
  chatAccess.closed = blocked === "closed";
  serveBenchmark(async () => { throw new Error("no handoff"); });
  localStorage.removeItem("ge.task-qa:admin:benchmark");
  const user = userEvent.setup();
  const view = mount("benchmark", [], { availableTasksPending: true });
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  const picker = await screen.findByRole("combobox", { name: "Conversation history" });
  await waitFor(() => expect(within(picker).getByRole("option", { name: "Question" })).toBeInTheDocument());
  expect(picker).toHaveValue("");
  /** Count scoped QA evidence reads; the blocked start panel must issue none. */
  const evidenceCalls = () => vi.mocked(qa.qaRequest).mock.calls.filter(([path]) => path.endsWith("/evidence-groups") || path.endsWith("/evidence-selection"));
  /** Find the workspace start-evidence query in the client cache. */
  const startQuery = () => queryClient.getQueryCache().findAll({ predicate: (query) => query.queryKey[0] === "task-qa-start-evidence" })[0];
  await waitFor(() => expect(startQuery()).toBeDefined());
  expect(startQuery()!.state.fetchStatus).toBe("idle");
  expect(startQuery()!.state.data).toBeUndefined();
  expect(evidenceCalls()).toHaveLength(0);
  const fresh = screen.getByRole("button", { name: "New" });
  expect(fresh).toBeEnabled();
  if (blocked === "pick") {
    expect(screen.getByRole("link", { name: "Set up" })).toHaveAttribute("href", "/settings?section=plugins&plugin=task-qa");
  } else {
    expect(screen.getByText(/Task QA is off or limited to admins/)).toBeInTheDocument();
  }
  expect(screen.queryByText("Loading benchmark tasks…")).not.toBeInTheDocument();
  await user.click(fresh);
  expect(evidenceCalls()).toHaveLength(0);
  expect(created()).toHaveLength(0);
  chatAccess.needsPick = false;
  chatAccess.closed = false;
  view.rerender(
    <QueryClientProvider client={queryClient}>
      <TaskQa benchmarkId="benchmark" availableTasks={[]} availableTasksPending />
    </QueryClientProvider>,
  );
  await waitFor(() => expect(evidenceCalls().length).toBeGreaterThan(0));
  await user.selectOptions(picker, "session");
  await waitFor(() => expect(picker).toHaveValue("session"));
  expect(await screen.findByLabelText("Message action")).toBeInTheDocument();
});

/** A bounded precreate can proceed when benchmark members become unavailable. */
it.each([["pending", false], ["failed", false], ["pending", true], ["failed", true]] as const)("creates from narrowed evidence while benchmark tasks are %s (initially unavailable: %s)", async (state, initiallyUnavailable) => {
  /** Build one completed run for the scoped preview. */
  const execution = (id: string) => ({ run_id: id, job_id: `${id}-job`, task_id: `${id}-task`, task_name: id,
    trial_id: `${id}-trial`, model: "gpt-6-luna", harness: "codex", version: "1", status: "completed", created_at: "2026-10-30" });
  const overBudget = { max_selected_runs: 1, groups: [{ id: "comparison", name: "Active group", unavailable: false, choices: [0, 1] }],
    executions: [execution("run-a"), execution("run-b")] };
  serveBenchmark(async () => { throw new Error("no handoff"); });
  const served = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/evidence-groups")) return evidenceGroups(overBudget);
    if (path.endsWith("/evidence-selection")) return evidencePreview(overBudget, body);
    return served(path, method, body, ...args);
  });
  localStorage.removeItem("ge.task-qa:admin:benchmark");
  const user = userEvent.setup();
  const view = initiallyUnavailable
    ? mount("benchmark", [], { availableTasksPending: state === "pending", availableTasksError: state === "failed" ? "Members unavailable" : undefined })
    : mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  const start = await screen.findByRole("button", { name: "Start conversation" });
  await waitFor(() => expect(start).toBeEnabled());
  await user.click(start);
  const region = await screen.findByRole("region", { name: "Choose conversation evidence" });
  await user.selectOptions(await within(region).findByLabelText("Evidence run"), "run-a");
  const createButton = within(region).getByRole("button", { name: "Create conversation" });
  await waitFor(() => expect(createButton).toBeEnabled());
  if (!initiallyUnavailable) view.rerender(<QueryClientProvider client={queryClient}><TaskQa benchmarkId="benchmark" availableTasks={[]}
    availableTasksPending={state === "pending"} availableTasksError={state === "failed" ? "Members unavailable" : undefined} /></QueryClientProvider>);
  const startQuery = () => queryClient.getQueryCache().findAll({ predicate: (query) => query.queryKey[0] === "task-qa-start-evidence" })[0];
  await waitFor(() => expect(startQuery()?.state.status).toBe("success"));
  await waitFor(() => expect(createButton).toBeEnabled());
  await user.click(createButton);
  await waitFor(() => expect(created()).toHaveLength(1));
  expect(created()[0]).toMatchObject({ task_ids: ["run-a-task"], group_ids: ["run-a"],
    selected_jobs: { "run-a": ["run-a-job"] }, trial_ids: ["run-a-trial"] });
});

it("keeps an open precreate evidence read alive when blocked and the evidence key changes", async () => {
  const settingsId = "b0b48ef2-67f2-4d72-9d93-193a74ea8660";
  const opening = JSON.stringify(["custom", settingsId]);
  const groupingKey = "ge.leaderboard-grouping:admin:custom:benchmark";
  localStorage.setItem(groupingKey, JSON.stringify({ mode: "standard", opening }));
  localStorage.setItem("ge.leaderboard-group:admin:benchmark", JSON.stringify(["comparison", null]));
  vi.mocked(modelGroups.fetchModelGroupDefault).mockResolvedValue({ audience: "custom", settings_ids: { custom: settingsId } });
  /** Build one completed execution row for the precreate fixture. */
  const execution = (id: string) => ({ run_id: id, job_id: `${id}-job`, task_id: `${id}-task`, task_name: id,
    trial_id: `${id}-trial`, model: "gpt-6-luna", harness: "codex", version: "1", status: "completed", created_at: "2026-10-30" });
  const overBudget = { max_selected_runs: 1,
    groups: [{ id: "comparison", name: "Active group", unavailable: false, choices: [0, 1] }],
    executions: [execution("run-a"), execution("run-b")] };
  const inRangeModels = { max_selected_runs: 1,
    groups: [
      { id: "comparison", name: "Active group", unavailable: false, choices: [0, 1] },
      { id: "models", name: "Model groups", unavailable: false, choices: [0] },
    ],
    executions: [execution("run-a"), execution("run-b")] };
  let inventory = overBudget;
  serveBenchmark(async () => { throw new Error("no handoff"); });
  const served = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/evidence-groups")) return evidenceGroups(inventory);
    if (path.endsWith("/evidence-selection")) return evidencePreview(inventory, body);
    return served(path, method, body, ...args);
  });
  localStorage.removeItem("ge.task-qa:admin:benchmark");
  const user = userEvent.setup();
  const view = mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.click(await screen.findByRole("button", { name: "Start conversation" }));
  const region = await screen.findByRole("region", { name: "Choose conversation evidence" });
  await user.selectOptions(await within(region).findByLabelText("Evidence run"), "run-a");
  const createButton = within(region).getByRole("button", { name: "Create conversation" });
  await waitFor(() => expect(createButton).toBeEnabled());
  inventory = inRangeModels;
  chatAccess.closed = true;
  view.rerender(
    <QueryClientProvider client={queryClient}>
      <TaskQa benchmarkId="benchmark" availableTasks={[{ id: "unrunnable", title: "Broken runtime task" }]} availableTasksPending />
    </QueryClientProvider>,
  );
  /** Find the Model groups start-evidence query in the client cache. */
  const modelsQuery = () => queryClient.getQueryCache().findAll({ predicate: (query) => query.queryKey[0] === "task-qa-start-evidence" && query.queryKey[4] === true })[0];
  expect(modelsQuery()).toBeUndefined();
  localStorage.setItem(groupingKey, JSON.stringify({ mode: "models", opening }));
  window.dispatchEvent(new Event("ge-leaderboard-grouping"));
  await waitFor(() => expect(modelsQuery()?.state.status).toBe("success"));
  expect(modelsQuery()!.state.data).toBeDefined();
  await waitFor(() => expect(createButton).toBeEnabled());
  expect(screen.queryByText("Loading benchmark tasks…")).not.toBeInTheDocument();
  await user.click(createButton);
  await waitFor(() => expect(created()).toHaveLength(1));
  expect(created()[0]).toMatchObject({ group_ids: ["run-a"], selected_jobs: { "run-a": ["run-a-job"] }, trial_ids: ["run-a-trial"] });
  vi.mocked(modelGroups.fetchModelGroupDefault).mockResolvedValue({ audience: null, settings_ids: {} });
});

it("shows handoff errors only in conversations that came from Analyze", async () => {
  await analyzePreview();
  serveBenchmark(async () => { throw new Error(REFUSAL); });
  row = { ...row, context };
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText("Evidence");
  await waitFor(() => expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/analyze-context"))).toBe(true));
  expect(screen.queryByText(REFUSAL)).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Retry Analyze selection" })).not.toBeInTheDocument();
});
