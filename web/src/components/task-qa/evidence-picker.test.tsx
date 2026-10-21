import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { qaRequest, type QaSession } from "@/data/task-qa-client";
import { fetchAnalyses } from "@/data/analyses-client";
import type { QaAnalyzeHandoff } from "@/data/task-qa-analyze";
import { EvidencePicker } from "./evidence-picker";

vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({ identity: { userId: "owner" } }),
}));
vi.mock("@/data/analyses-client", () => ({ fetchAnalyses: vi.fn(async () => []) }));
vi.mock("@/data/task-qa-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/task-qa-client")>(),
  qaRequest: vi.fn(async (path: string) =>
    path.endsWith("/evidence-choices")
      ? {
          groups: [
            {
              id: "empty",
              name: "Empty group",
              unavailable: false,
              choices: [],
            },
          ],
          executions: [],
        }
      : path.includes("/task-runs") ? { items: [], next_offset: null } : []),
}));

vi.mock("@/data/custom-benchmark-leaderboard", () => ({ fetchLeaderboardGroupsSummary: async () => ({ archived: false, groups: [{ group_id: "empty", name: "Empty group", legacy: false, unavailable: false, task_ids: [], run_group_ids: null, task_version_from: 1, task_version_to: 1, harness_versions: {}, task_versions: "combine", harnesses: "combine", harness_version_mode: "combine" }] }) }));

/** Prompt refetches refresh untouched ticks without discarding staged evidence. */
it.each([true, false])("follows Prompts selections while retaining local task choices (saved baseline: %s)", async (savedBaseline) => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const context = { group_ids: [], task_ids: [], job_ids: [], analysis_ids: [], editable_paths: savedBaseline ? ["first/SKILL.md"] : [], ...(savedBaseline ? { prompt_selection: ["first/SKILL.md"] } : {}) };
  const row = { session_id: "sync", context_revision: 1, context } as unknown as QaSession;
  const onSave = vi.fn();
  const props = { row, taskIds: [], availableTasks: [{ id: "task", title: "Current task" }], disabled: false, saving: false, onSave, initiallyOpen: true };
  const view = render(<QueryClientProvider client={queryClient}><EvidencePicker {...props} /></QueryClientProvider>);
  fireEvent.click(screen.getByText("Tasks (0 selected)"));
  fireEvent.click(screen.getByLabelText("Current task"));
  view.rerender(<QueryClientProvider client={queryClient}><EvidencePicker {...props} row={{ ...row, context: { ...context, editable_paths: ["second/SKILL.md"], prompt_selection: ["second/SKILL.md"] } }} /></QueryClientProvider>);
  await waitFor(() => expect(screen.getByRole("button", { name: "Apply selection" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Apply selection" }));
  expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ task_ids: ["task"], editable_paths: ["second/SKILL.md"], prompt_selection: ["second/SKILL.md"] }));
  queryClient.clear();
});

/** An explicit empty Prompts selection replaces untouched ticks at the same context revision. */
it("applies an explicitly empty refreshed prompt selection with staged evidence", async () => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const context = { group_ids: [], task_ids: [], job_ids: [], analysis_ids: [], editable_paths: ["first/SKILL.md"], prompt_selection: ["first/SKILL.md"] };
  const row = { session_id: "empty-prompts", context_revision: 1, context } as unknown as QaSession;
  const onSave = vi.fn();
  const props = { row, taskIds: [], availableTasks: [{ id: "task", title: "Current task" }], disabled: false, saving: false, onSave, initiallyOpen: true };
  try {
    const view = render(<QueryClientProvider client={queryClient}><EvidencePicker {...props} /></QueryClientProvider>);
    fireEvent.click(screen.getByText("Tasks (0 selected)"));
    fireEvent.click(screen.getByLabelText("Current task"));
    view.rerender(<QueryClientProvider client={queryClient}><EvidencePicker {...props} row={{ ...row, context: { ...context, editable_paths: [], prompt_selection: [] } }} /></QueryClientProvider>);
    expect(screen.getByText("Prompt proposal access (0 files)")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: "Apply selection" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Apply selection" }));
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ task_ids: ["task"], editable_paths: [], prompt_selection: [] }));
  } finally {
    queryClient.clear();
  }
});

/** Analyze updates carry both saved prompt permissions and their conflict baseline. */
it("preserves prompt permissions and their baseline when updating from Analyze", async () => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const editablePaths = ["first/SKILL.md"];
  const promptSelection = ["first/SKILL.md", "shared/README.md"];
  const context = { group_ids: [], task_ids: ["old-task"], job_ids: [], analysis_ids: [], editable_paths: editablePaths, prompt_selection: promptSelection };
  const row = { session_id: "analyze-prompts", context_revision: 1, context } as unknown as QaSession;
  const analyzeContext = {
    group_ids: ["new-run"], task_ids: ["new-task"], job_ids: [], analysis_ids: ["new-report"], editable_paths: [],
    analyze_selection: { group_id: "group", partition_id: null, revision: "revision", candidate_ids: ["candidate"], baseline_id: "candidate", evidence_digest: "digest", analysis_ids: ["new-report"] },
  };
  const analyze = { data: analyzeContext, isFetching: false } as unknown as QaAnalyzeHandoff;
  const onSave = vi.fn();
  try {
    render(<QueryClientProvider client={queryClient}><EvidencePicker
      row={row} benchmarkId="benchmark" taskIds={[]} availableTasks={[]}
      disabled={false} saving={false} onSave={onSave} analyze={analyze} initiallyOpen
    /></QueryClientProvider>);
    fireEvent.click(screen.getByRole("button", { name: "Update from Analyze" }));
    expect(onSave).toHaveBeenCalledWith({ ...analyzeContext, editable_paths: editablePaths, prompt_selection: promptSelection });
  } finally {
    queryClient.clear();
  }
});

/** Changing task evidence preserves the exact saved prompt edit permissions. */
it("retains prompt permissions when selected tasks change", async () => {
  const editablePaths = ["first/SKILL.md", "shared/README.md"];
  const context = { group_ids: [], task_ids: ["old-task"], job_ids: [], analysis_ids: [], editable_paths: editablePaths, prompt_selection: editablePaths };
  const row = { session_id: "task-scope", context_revision: 1, context } as unknown as QaSession;
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const onSave = vi.fn();
  try {
    render(<QueryClientProvider client={queryClient}><EvidencePicker
      row={row} taskIds={[]} availableTasks={[{ id: "old-task", title: "Old task" }, { id: "new-task", title: "New task" }]}
      disabled={false} saving={false} onSave={onSave} initiallyOpen
    /></QueryClientProvider>);
    const user = userEvent.setup();
    await user.click(screen.getByText("Tasks (1 selected)"));
    await user.click(screen.getByLabelText("Old task"));
    await user.click(screen.getByLabelText("New task"));
    await waitFor(() => expect(screen.getByRole("button", { name: "Apply selection" })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "Apply selection" }));
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ task_ids: ["new-task"], editable_paths: editablePaths }));
  } finally {
    queryClient.clear();
  }
});

/** A local prompt edit carries its old baseline so the API can refuse conflicts. */
it("retains staged prompt narrowing and its snapshot after Prompts changes", async () => {
  const previous = vi.mocked(qaRequest).getMockImplementation()!;
  vi.mocked(qaRequest).mockImplementation(async (path, ...args) => path.endsWith("/prompts") ? [{ path: "first/SKILL.md" }] : previous(path, ...args));
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const context = { group_ids: [], task_ids: [], job_ids: [], analysis_ids: [], editable_paths: ["first/SKILL.md"], prompt_selection: ["first/SKILL.md"] };
  const row = { session_id: "narrow", context_revision: 1, context } as unknown as QaSession;
  const onSave = vi.fn();
  const props = { row, taskIds: [], availableTasks: [], disabled: false, saving: false, onSave, initiallyOpen: true };
  try {
    const view = render(<QueryClientProvider client={queryClient}><EvidencePicker {...props} /></QueryClientProvider>);
    fireEvent.click(screen.getByText("Prompt proposal access (1 files)"));
    fireEvent.click(await screen.findByLabelText("first/SKILL.md"));
    view.rerender(<QueryClientProvider client={queryClient}><EvidencePicker {...props} row={{ ...row, context: { ...context, editable_paths: ["second/SKILL.md"], prompt_selection: ["second/SKILL.md"] } }} /></QueryClientProvider>);
    await waitFor(() => expect(screen.getByRole("button", { name: "Apply selection" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Apply selection" }));
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ editable_paths: [], prompt_selection: ["first/SKILL.md"] }));
  } finally {
    queryClient.clear();
    vi.mocked(qaRequest).mockImplementation(previous);
  }
});

/** Native disclosure choices survive query completion and unchanged initial-open props. */
it("keeps collapsed evidence closed through query and parent rerenders", async () => {
  const previous = vi.mocked(qaRequest).getMockImplementation()!;
  let resolvePrompts!: (prompts: { path: string }[]) => void;
  const prompts = new Promise<{ path: string }[]>((resolve) => { resolvePrompts = resolve; });
  vi.mocked(qaRequest).mockImplementation(async (path, ...args) =>
    path.endsWith("/prompts") ? prompts : previous(path, ...args));
  const row = { session_id: "disclosure", context_revision: 1, context: {
    group_ids: [], task_ids: ["task"], job_ids: [], analysis_ids: [], editable_paths: [],
  } } as unknown as QaSession;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const props = { row, taskIds: [], availableTasks: [], disabled: false, saving: false, onSave: vi.fn(), initiallyOpen: true };
  try {
    const view = render(<QueryClientProvider client={client}><EvidencePicker {...props} /></QueryClientProvider>);
    const summary = screen.getByText(/^Evidence ·/);
    const disclosure = summary.closest("details")!;
    expect(disclosure).toHaveAttribute("open");
    await userEvent.setup().click(summary);
    expect(disclosure).not.toHaveAttribute("open");
    resolvePrompts([{ path: "task/instruction.md" }]);
    await screen.findByText("task/instruction.md");
    expect(disclosure).not.toHaveAttribute("open");
    view.rerender(<QueryClientProvider client={client}><EvidencePicker {...props} saving /></QueryClientProvider>);
    expect(screen.getByRole("button", { name: "Saving selection…", hidden: true })).toBeInTheDocument();
    expect(disclosure).not.toHaveAttribute("open");
  } finally {
    client.clear();
    vi.mocked(qaRequest).mockImplementation(previous);
  }
});

/** An empty preset cannot replace saved evidence, and the user can leave it. */
it("blocks an empty group selection and lets the user recover to task-only evidence", async () => {
  const onSave = vi.fn();
  const row: QaSession = {
    session_id: "chat",
    title: "Chat",
    status: "idle",
    model: "codex",
    error: null,
    turns: [],
    proposals: [],
    cursor: 0,
    artifacts: [],
    context_revision: 1,
    context: {
      task_ids: ["task"],
      group_ids: [],
      job_ids: [],
      analysis_ids: [],
      editable_paths: [],
    },
  };
  render(
    <QueryClientProvider client={new QueryClient()}>
      <EvidencePicker
        row={row}
        benchmarkId="benchmark"
        taskIds={[]}
        availableTasks={[]}
        disabled={false}
        saving={false}
        onSave={onSave}
      />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByText(/^Evidence ·/));
  fireEvent.change(await screen.findByLabelText("Evidence group"), {
    target: { value: "empty" },
  });
  await waitFor(() =>
    expect(
      screen.getByRole("button", { name: "Apply selection" }),
    ).toBeDisabled(),
  );
  expect(onSave).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Clear run evidence" }));
  await waitFor(() =>
    expect(
      screen.getByRole("button", { name: "Apply selection" }),
    ).toBeEnabled(),
  );
  fireEvent.click(screen.getByRole("button", { name: "Apply selection" }));
  expect(onSave).toHaveBeenCalledWith(
    expect.objectContaining({ evidence_filter: null, trial_ids: null }),
  );
});

/** Restored oversized scopes cannot start report discovery or be reapplied. */
it.each(["runs", "executions"])("blocks oversized retained %s before fetching reports", async (kind) => {
  vi.mocked(fetchAnalyses).mockClear();
  const onSave = vi.fn();
  const row = { session_id: "large", context_revision: 1, context: {
    group_ids: kind === "runs" ? Array.from({ length: 101 }, (_, i) => `run-${i}`) : ["run"],
    selected_jobs: kind === "executions" ? { run: Array.from({ length: 501 }, (_, i) => `job-${i}`) } : null,
    task_ids: ["task"], job_ids: [], analysis_ids: [], editable_paths: ["task/instruction.md"],
  } } as unknown as QaSession;
  render(<QueryClientProvider client={new QueryClient()}><EvidencePicker
    row={row} taskIds={[]} availableTasks={[]} disabled={false} saving={false} onSave={onSave}
  /></QueryClientProvider>);
  fireEvent.click(screen.getByText(/^Evidence ·/));
  expect(await screen.findByRole("alert")).toHaveTextContent("Select at most 100 runs");
  expect(screen.getByRole("button", { name: "Apply selection" })).toBeDisabled();
  expect(fetchAnalyses).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Clear run evidence" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Apply selection" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Apply selection" }));
  expect(onSave).toHaveBeenCalledWith(expect.objectContaining({
    group_ids: [], job_ids: [], selected_jobs: null, trial_ids: null,
    task_ids: ["task"], editable_paths: ["task/instruction.md"],
  }));
});

/** Report discovery never fans out beyond four requests and stops after cancellation. */
it("bounds report concurrency and stops batches after abort", async () => {
  vi.mocked(fetchAnalyses).mockClear();
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  vi.mocked(fetchAnalyses).mockImplementation(async () => { await pending; return []; });
  const row = { session_id: "bounded", context_revision: 1, context: {
    group_ids: Array.from({ length: 8 }, (_, i) => `run-${i}`),
    task_ids: [], job_ids: [], analysis_ids: [], editable_paths: [],
  } } as unknown as QaSession;
  const view = render(<QueryClientProvider client={new QueryClient()}><EvidencePicker
    row={row} taskIds={[]} availableTasks={[]} disabled={false} saving={false} onSave={vi.fn()}
  /></QueryClientProvider>);
  await waitFor(() => expect(fetchAnalyses).toHaveBeenCalledTimes(4));
  view.unmount();
  release();
  await pending;
  expect(fetchAnalyses).toHaveBeenCalledTimes(4);
  vi.mocked(fetchAnalyses).mockResolvedValue([]);
});

/** Recovery does not depend on inventory or report requests succeeding. */
it.each(["pending", "capacity", "network", "direct"])("clears evidence while inventory is %s", async (state) => {
  const previous = vi.mocked(qaRequest).getMockImplementation()!;
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const groups = Array.from({ length: state === "capacity" ? 101 : state === "direct" ? 0 : 2 }, (_, i) => `run-${i}`);
  const row = { session_id: "recovery", context_revision: 1, context: {
    group_ids: groups, task_ids: ["task"], job_ids: state === "direct" ? ["job"] : [], analysis_ids: ["report"],
    editable_paths: [], selected_jobs: {}, trial_ids: ["trial"],
  } } as unknown as QaSession;
  vi.mocked(qaRequest).mockImplementation(async (path, ...args) => {
    if (!path.endsWith("/evidence-choices")) return previous(path, ...args);
    if (state === "pending") return new Promise(() => {});
    throw new Error(state === "capacity" ? "413 inventory capacity" : "Network unavailable");
  });
  vi.mocked(fetchAnalyses).mockImplementation(async () => {
    if (state === "network") return new Promise(() => {});
    throw new Error("Report discovery failed");
  });
  const onSave = vi.fn();
  try {
    render(<QueryClientProvider client={queryClient}><EvidencePicker
      row={row} benchmarkId="benchmark" taskIds={[]} availableTasks={[]}
      disabled={false} saving={false} onSave={onSave}
    /></QueryClientProvider>);
    fireEvent.click(screen.getByText(/^Evidence ·/));
    if (state !== "pending") await screen.findByText(/Could not load groups:/);
    else await screen.findByText("Report discovery failed");
    fireEvent.click(screen.getByRole("button", { name: "Clear run evidence" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Apply selection" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Apply selection" }));
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({
      group_ids: [], job_ids: [], analysis_ids: [], task_ids: ["task"],
      selected_jobs: null, trial_ids: null, evidence_filter: null,
    }));
  } finally {
    queryClient.clear();
    vi.mocked(qaRequest).mockImplementation(previous);
    vi.mocked(fetchAnalyses).mockResolvedValue([]);
  }
});


/** Rejected group previews must not erase the task-only scope used by recovery. */
it.each(["empty", "runs", "executions"])("preserves tasks and permissions after rejecting %s staging", async (kind) => {
  const previous = vi.mocked(qaRequest).getMockImplementation()!;
  const rows = kind === "empty" ? [] : [0, 1].map((index) => ({
    run_id: kind === "runs" ? `run-${index}` : "run", job_id: `job-${index}`,
    trial_id: `trial-${index}`, task_id: "new-task", task_name: "New task",
    model: "model", harness: "codex", version: "1", status: "succeeded", created_at: "today",
  }));
  vi.mocked(qaRequest).mockImplementation(async (path, ...args) =>
    path.endsWith("/evidence-choices") ? {
      max_selected_runs: kind === "runs" ? 1 : 100,
      max_selected_execution_identities: kind === "executions" ? 1 : 500,
      groups: [{ id: "rejected", name: "Rejected group", unavailable: false, choices: rows.map((_, i) => i) }],
      executions: rows,
    } : previous(path, ...args));
  const row = { session_id: "preserve", context_revision: 1, context: {
    group_ids: ["old-run"], task_ids: ["old-task"], job_ids: [], analysis_ids: ["old-report"],
    editable_paths: ["old-task/instruction.md"],
  } } as unknown as QaSession;
  const onSave = vi.fn();
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  try {
    render(<QueryClientProvider client={queryClient}><EvidencePicker
      row={row} benchmarkId="benchmark" taskIds={[]} availableTasks={[]}
      disabled={false} saving={false} onSave={onSave}
    /></QueryClientProvider>);
    fireEvent.click(screen.getByText(/^Evidence ·/));
    fireEvent.change(await screen.findByLabelText("Evidence group"), { target: { value: "rejected" } });
    expect(screen.getByRole("button", { name: "Apply selection" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Clear run evidence" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Apply selection" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Apply selection" }));
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({
      task_ids: ["old-task"], editable_paths: ["old-task/instruction.md"],
      group_ids: [], job_ids: [], analysis_ids: [], selected_jobs: null, trial_ids: null,
    }));
  } finally {
    queryClient.clear();
    vi.mocked(qaRequest).mockImplementation(previous);
  }
});
