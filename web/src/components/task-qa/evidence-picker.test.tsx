import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { qaRequest, type QaSession } from "@/data/task-qa-client";
import { ApiRequestError } from "@/data/client";
import { fetchAnalyses } from "@/data/analyses-client";
import type { QaAnalyzeHandoff } from "@/data/task-qa-analyze";
import { EvidencePicker } from "./evidence-picker";
import { evidenceGroups, evidencePreview } from "./evidence-test-support";

vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({ identity: { userId: "owner" } }),
}));
vi.mock("@/data/analyses-client", () => ({ fetchAnalyses: vi.fn(async () => []) }));
vi.mock("@/data/task-qa-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/task-qa-client")>(),
  qaRequest: vi.fn(async (path: string, _method: string, body: unknown) => {
    const inventory = { groups: [{ id: "empty", name: "Empty group", unavailable: false, choices: [] }], executions: [] };
    if (path.endsWith("/evidence-groups")) return evidenceGroups(inventory);
    if (path.endsWith("/evidence-selection")) return evidencePreview(inventory, body);
    return path.includes("/task-runs") ? { items: [], next_offset: null } : [];
  }),
}));

vi.mock("@/data/custom-benchmark-leaderboard", async (importOriginal) => ({ ...await importOriginal<typeof import("@/data/custom-benchmark-leaderboard")>(), fetchLeaderboardGroupsSummary: async () => ({ archived: false, groups: [{ group_id: "empty", name: "Empty group", legacy: false, unavailable: false, task_ids: [], run_group_ids: null, task_version_from: 1, task_version_to: 1, harness_versions: {}, task_versions: "combine", harnesses: "combine", harness_version_mode: "combine" }] }) }));

/** Repository sessions show the Prompts ticks read-only, with why any cannot be edited. */
it("lists the Prompts ticks read-only with unavailable reasons and a Prompts link", async () => {
  vi.mocked(qaRequest).mockClear();
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const context = {
    group_ids: [], task_ids: [], job_ids: [], analysis_ids: [], editable_paths: ["first/SKILL.md"],
    unavailable_prompts: [{ path: "first/run.py", reason: "Task QA edits .md and .txt prompt files only" }],
  };
  const row = { session_id: "ticks", context_revision: 1, context, prompts_tab: true } as unknown as QaSession;
  try {
    render(<QueryClientProvider client={queryClient}><EvidencePicker
      row={row} benchmarkId="bench" taskIds={[]} availableTasks={[]}
      disabled={false} saving={false} onSave={vi.fn()} initiallyOpen
    /></QueryClientProvider>);
    fireEvent.click(screen.getByText("Prompt proposal access (1 files)"));
    expect(screen.getByText("first/SKILL.md")).toBeInTheDocument();
    expect(screen.queryByLabelText("first/SKILL.md")).not.toBeInTheDocument();
    expect(screen.getByText("first/run.py · Task QA edits .md and .txt prompt files only")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Edit in Prompts" })).toHaveAttribute("href", "/benchmarks/custom/bench?view=prompts");
    expect(vi.mocked(qaRequest).mock.calls.some(([path]) => String(path).endsWith("/prompts"))).toBe(false);
  } finally {
    queryClient.clear();
  }
});

/** An Analyze update that changes a collection's tasks drops its old file picks. */
it("drops a collection's picks when Analyze changes its tasks", async () => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const context = { group_ids: [], task_ids: ["old-task"], job_ids: [], analysis_ids: [], editable_paths: ["old-task/instruction.md"] };
  const row = { session_id: "analyze-prompts", context_revision: 1, context } as unknown as QaSession;
  const analyzeContext = {
    group_ids: ["new-run"], task_ids: ["new-task"], job_ids: [], analysis_ids: ["new-report"], editable_paths: [],
    analyze_selection: { group_id: "group", partition_id: null, revision: "revision", candidate_ids: ["candidate"], evidence_digest: "digest", analysis_ids: ["new-report"] },
  };
  const analyze = { data: analyzeContext, isFetching: false } as unknown as QaAnalyzeHandoff;
  const onSave = vi.fn();
  try {
    render(<QueryClientProvider client={queryClient}><EvidencePicker
      row={row} benchmarkId="benchmark" taskIds={[]} availableTasks={[]}
      disabled={false} saving={false} onSave={onSave} analyze={analyze} initiallyOpen
    /></QueryClientProvider>);
    fireEvent.click(screen.getByRole("button", { name: "Update from Analyze" }));
    expect(onSave).toHaveBeenCalledWith({ ...analyzeContext, editable_paths: [] });
  } finally {
    queryClient.clear();
  }
});

/** Changing a collection's tasks drops picks that belonged to the old tasks. */
it("drops a collection's picks when its selected tasks change", async () => {
  const context = { group_ids: [], task_ids: ["old-task"], job_ids: [], analysis_ids: [], editable_paths: ["old-task/instruction.md"] };
  const row = { session_id: "task-scope", context_revision: 1, context } as unknown as QaSession;
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const onSave = vi.fn();
  try {
    render(<QueryClientProvider client={queryClient}><EvidencePicker
      row={row} taskIds={[]} availableTasks={[{ id: "old-task", title: "Old task" }, { id: "new-task", title: "New task" }]}
      disabled={false} saving={false} onSave={onSave} initiallyOpen
    /></QueryClientProvider>);
    const user = userEvent.setup();
    expect(screen.getByText("0 tasks currently selected in Hub.")).toBeVisible();
    await user.click(screen.getByText("Tasks (1 selected)"));
    await user.click(screen.getByLabelText("Old task"));
    await user.click(screen.getByLabelText("New task"));
    await waitFor(() => expect(screen.getByRole("button", { name: "Apply selection" })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "Apply selection" }));
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ task_ids: ["new-task"], editable_paths: [] }));
  } finally {
    queryClient.clear();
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
    const summary = screen.getByText("Evidence");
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
  fireEvent.click(screen.getByText("Evidence"));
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

/** A restored scope over the run limit cannot start report discovery or be reapplied. */
it("blocks oversized retained runs before fetching reports", async () => {
  vi.mocked(fetchAnalyses).mockClear();
  const onSave = vi.fn();
  const row = { session_id: "large", context_revision: 1, context: {
    group_ids: Array.from({ length: 101 }, (_, i) => `run-${i}`),
    selected_jobs: null,
    task_ids: ["task"], job_ids: [], analysis_ids: [], editable_paths: ["task/instruction.md"],
  } } as unknown as QaSession;
  render(<QueryClientProvider client={new QueryClient()}><EvidencePicker
    row={row} taskIds={[]} availableTasks={[]} disabled={false} saving={false} onSave={onSave}
  /></QueryClientProvider>);
  fireEvent.click(screen.getByText("Evidence"));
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
    if (!path.endsWith("/evidence-groups")) return previous(path, ...args);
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
    fireEvent.click(screen.getByText("Evidence"));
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
it.each(["empty", "runs"])("preserves tasks and permissions after rejecting %s staging", async (kind) => {
  const previous = vi.mocked(qaRequest).getMockImplementation()!;
  const rows = kind === "empty" ? [] : [0, 1].map((index) => ({
    run_id: kind === "runs" ? `run-${index}` : "run", job_id: `job-${index}`,
    trial_id: `trial-${index}`, task_id: "new-task", task_name: "New task",
    model: "model", harness: "codex", version: "1", status: "succeeded", created_at: "today",
  }));
  const inventory = { max_selected_runs: kind === "runs" ? 1 : 100,
    groups: [{ id: "rejected", name: "Rejected group", unavailable: false, choices: rows.map((_, i) => i) }], executions: rows };
  vi.mocked(qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/evidence-groups")) return evidenceGroups(inventory);
    if (path.endsWith("/evidence-selection")) return evidencePreview(inventory, body);
    return previous(path, method, body, ...args);
  });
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
    fireEvent.click(screen.getByText("Evidence"));
    fireEvent.change(await screen.findByLabelText("Evidence group"), { target: { value: "rejected" } });
    expect(screen.getByRole("button", { name: "Apply selection" })).toBeDisabled();
    if (kind === "runs") {
      expect(await screen.findByText(/Select at most 1 runs/)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Apply selection" })).toBeDisabled();
    }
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

/** A capacity refusal must leave retained evidence intact until a narrowed preview succeeds. */
it("recovers facets after a selection 413 and applies a narrowed selection", async () => {
  const previous = vi.mocked(qaRequest).getMockImplementation()!;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const row = { session_id: "capacity", context_revision: 1, context: {
    group_ids: [], job_ids: ["00000000-0000-4000-8000-000000000005"], task_ids: ["00000000-0000-4000-8000-000000000006"], analysis_ids: [], editable_paths: [],
    evidence_filter: { comparison_id: "all", model: "", model_keys: null, task_ids: null, harness: "", version: "", run_id: "" },
  } } as unknown as QaSession;
  const calls: { include_selection?: boolean; filter: { harness: string } }[] = [];
  let refused = true;
  let facetsUnavailable = true;
  const facets = { max_selected_runs: 100, unavailable: false, models: [{ key: "sha256:5a156166f268171aea134cc1805867b7efd8cc3747e9bf8e2c829e9623aeedf3", model: "model", model_name: "model", model_provider: "provider", reasoning_effort: null }], parts: null,
    tasks: [{ task_id: "00000000-0000-4000-8000-000000000001", task_org: "org", task_name: "Task", task_version: 1 }],
    harnesses: ["codex"], versions: ["1"], runs: [{ run_id: "00000000-0000-4000-8000-000000000002", created_at: "2026-12-22T00:00:00Z", index: 1 }], selected_run: null, runs_total: 1,
    runs_next_offset: null, run_count: 1, task_count: 1, job_count: 1, trial_count: 1,
    oversized: false, selection_digest: "sha256:d59490f93dcd45ed0d3274fb82d739f028d917fe408065069799caf88af1bab7", selection: null };
  vi.mocked(qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/evidence-groups")) return { max_selected_runs: 100, groups: [{ id: "all", name: "All benchmark runs", unavailable: false, parts: null }] };
    if (path.endsWith("/evidence-selection")) {
      const request = body as { include_selection?: boolean; filter: { harness: string } };
      calls.push(request);
      if (refused && !request.filter.harness && request.include_selection !== false) throw new ApiRequestError("Evidence exceeds capacity", 413);
      if (request.include_selection === false && facetsUnavailable) {
        facetsUnavailable = false;
        throw new Error("Facets unavailable");
      }
      return request.include_selection !== false ? { ...facets, selection: {
        group_ids: ["00000000-0000-4000-8000-000000000002"],
        selected_jobs: { "00000000-0000-4000-8000-000000000002": ["00000000-0000-4000-8000-000000000003"] },
        trial_ids: ["00000000-0000-4000-8000-000000000004"], task_ids: ["00000000-0000-4000-8000-000000000001"],
      } } : facets;
    }
    return previous(path, method, body, ...args);
  });
  const onSave = vi.fn();
  try {
    render(<QueryClientProvider client={client}><EvidencePicker row={row} benchmarkId="benchmark"
      taskIds={[]} availableTasks={[]} disabled={false} saving={false} onSave={onSave} initiallyOpen /></QueryClientProvider>);
    expect(await screen.findByText(/Facets unavailable/)).toBeInTheDocument();
    expect(calls.filter((request) => request.include_selection !== false)).toHaveLength(1);
    expect(onSave).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Clear run evidence" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(calls.filter((request) => request.include_selection === false)).toHaveLength(2));
    expect(calls.filter((request) => request.include_selection !== false)).toHaveLength(1);
    expect(await screen.findByText(/selection exceeds capacity/)).toBeInTheDocument();
    refused = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(calls.filter((request) => request.include_selection !== false)).toHaveLength(2));
    fireEvent.change(await screen.findByLabelText("Evidence harness"), { target: { value: "codex" } });
    await waitFor(() => expect(screen.getByRole("button", { name: "Apply selection" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Apply selection" }));
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({
      group_ids: ["00000000-0000-4000-8000-000000000002"], job_ids: [],
      selected_jobs: { "00000000-0000-4000-8000-000000000002": ["00000000-0000-4000-8000-000000000003"] },
      trial_ids: ["00000000-0000-4000-8000-000000000004"],
    }));
  } finally {
    client.clear();
    vi.mocked(qaRequest).mockImplementation(previous);
  }
});

/** A late group preview cannot overwrite an explicit clear or enable a pending Apply. */
it("keeps a cleared draft when an earlier group preview arrives late", async () => {
  const previous = vi.mocked(qaRequest).getMockImplementation()!;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const row = { session_id: "pending", context_revision: 1, context: {
    group_ids: ["00000000-0000-4000-8000-000000000005"], job_ids: [],
    task_ids: ["00000000-0000-4000-8000-000000000006"], analysis_ids: [], editable_paths: [],
  } } as unknown as QaSession;
  const analyze = { data: { group_ids: ["00000000-0000-4000-8000-000000000007"], job_ids: [], task_ids: [], analysis_ids: [], editable_paths: [],
    analyze_selection: { group_id: "group", partition_id: null, revision: "revision", candidate_ids: ["row"], evidence_digest: "digest", analysis_ids: [] } }, isFetching: false } as unknown as QaAnalyzeHandoff;
  let finish!: (value: unknown) => void;
  vi.mocked(qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/evidence-groups")) return { max_selected_runs: 100, groups: [{ id: "all", name: "All benchmark runs", unavailable: false, parts: null }] };
    if (path.endsWith("/evidence-selection")) return new Promise((resolve) => { finish = resolve; });
    if (path.endsWith("/prompts")) return [{ path: "instruction.md" }];
    return previous(path, method, body, ...args);
  });
  const onSave = vi.fn();
  try {
    render(<QueryClientProvider client={client}><EvidencePicker row={row} benchmarkId="benchmark"
      taskIds={[]} availableTasks={[{ id: "00000000-0000-4000-8000-000000000006", title: "Existing task" }]} disabled={false} saving={false} onSave={onSave} analyze={analyze} initiallyOpen /></QueryClientProvider>);
    fireEvent.change(await screen.findByLabelText("Evidence group"), { target: { value: "all" } });
    await waitFor(() => expect(finish).toBeTypeOf("function"));
    expect(screen.getByRole("button", { name: "Apply selection" })).toBeDisabled();
    expect(screen.getByLabelText("Existing task")).toBeDisabled();
    expect(await screen.findByLabelText("instruction.md")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Update from Analyze" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Clear run evidence" }));
    expect(screen.getByLabelText("Existing task")).toBeEnabled();
    expect(screen.getByLabelText("instruction.md")).toBeEnabled();
    expect(screen.getByRole("button", { name: "Update from Analyze" })).toBeEnabled();
    await act(async () => finish({ max_selected_runs: 100, unavailable: false, models: [{ key: "sha256:5a156166f268171aea134cc1805867b7efd8cc3747e9bf8e2c829e9623aeedf3", model: "model", model_name: "model", model_provider: "provider", reasoning_effort: null }], parts: null,
      tasks: [{ task_id: "00000000-0000-4000-8000-000000000001", task_org: "org", task_name: "Task", task_version: 1 }],
      harnesses: ["codex"], versions: ["1"], runs: [{ run_id: "00000000-0000-4000-8000-000000000002", created_at: "2026-12-22T00:00:00Z", index: 1 }], selected_run: null, runs_total: 1, runs_next_offset: null,
      run_count: 1, task_count: 1, job_count: 1, trial_count: 1, oversized: false, selection_digest: "sha256:d59490f93dcd45ed0d3274fb82d739f028d917fe408065069799caf88af1bab7",
      selection: { group_ids: ["00000000-0000-4000-8000-000000000002"], selected_jobs: { "00000000-0000-4000-8000-000000000002": ["00000000-0000-4000-8000-000000000003"] }, trial_ids: ["00000000-0000-4000-8000-000000000004"], task_ids: ["00000000-0000-4000-8000-000000000001"] } }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Apply selection" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Apply selection" }));
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ group_ids: [], job_ids: [], selected_jobs: null,
      trial_ids: null, evidence_filter: null, task_ids: ["00000000-0000-4000-8000-000000000006"] }));
  } finally {
    client.clear();
    vi.mocked(qaRequest).mockImplementation(previous);
  }
});

/** A refused preview leaves its saved evidence recoverable after a successful retry. */
it("keeps retained evidence when a preview is denied and recovers on retry", async () => {
  const previous = vi.mocked(qaRequest).getMockImplementation()!;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const row = { session_id: "denied", context_revision: 1, context: {
    group_ids: [], job_ids: ["00000000-0000-4000-8000-000000000005"], task_ids: ["00000000-0000-4000-8000-000000000006"],
    analysis_ids: [], editable_paths: [], evidence_filter: { comparison_id: "all", model: "", model_keys: null, task_ids: null, harness: "", version: "", run_id: "" },
  } } as unknown as QaSession;
  let refused = true;
  const inventory = { groups: [{ id: "all", name: "All benchmark runs", unavailable: false, choices: [0] }], executions: [{
    run_id: "00000000-0000-4000-8000-000000000002", job_id: "00000000-0000-4000-8000-000000000003",
    trial_id: "00000000-0000-4000-8000-000000000004", task_id: "00000000-0000-4000-8000-000000000001", task_org: "org", task_name: "Task", task_version: 1,
    model: "model", model_name: "model", model_provider: "provider", reasoning_effort: null, model_key: "sha256:5a156166f268171aea134cc1805867b7efd8cc3747e9bf8e2c829e9623aeedf3", harness: "codex", version: "1", status: "succeeded", created_at: "2026-12-22T00:00:00Z",
  }] };
  vi.mocked(qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/evidence-groups")) return evidenceGroups(inventory);
    if (path.endsWith("/evidence-selection")) {
      if (refused) throw new ApiRequestError("Evidence access refused", 403);
      return evidencePreview(inventory, body);
    }
    return previous(path, method, body, ...args);
  });
  const onSave = vi.fn();
  try {
    render(<QueryClientProvider client={client}><EvidencePicker row={row} benchmarkId="benchmark"
      taskIds={[]} availableTasks={[]} disabled={false} saving={false} onSave={onSave} initiallyOpen /></QueryClientProvider>);
    expect(await screen.findByRole("alert")).toHaveTextContent("Evidence access refused");
    expect(onSave).not.toHaveBeenCalled();
    refused = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText(/Current group evidence differs/)).toBeInTheDocument();
    expect(onSave).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Clear run evidence" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Apply selection" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Apply selection" }));
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ job_ids: [], group_ids: [], evidence_filter: null,
      task_ids: ["00000000-0000-4000-8000-000000000006"] }));
  } finally {
    client.clear();
    vi.mocked(qaRequest).mockImplementation(previous);
  }
});

/** A failed staged choice restores other controls without allowing stale Apply. */
it("restores edits after a staged preview fails and locks them again during retry", async () => {
  const previous = vi.mocked(qaRequest).getMockImplementation()!;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const oldTask = "00000000-0000-4000-8000-000000000006";
  const row = { session_id: "retry-stage", context_revision: 1, context: {
    group_ids: [], job_ids: [], task_ids: [oldTask], analysis_ids: [], editable_paths: [],
  } } as unknown as QaSession;
  const inventory = { groups: [{ id: "all", name: "All benchmark runs", unavailable: false, choices: [0] }], executions: [{
    run_id: "00000000-0000-4000-8000-000000000002", job_id: "00000000-0000-4000-8000-000000000003",
    trial_id: "00000000-0000-4000-8000-000000000004", task_id: "00000000-0000-4000-8000-000000000001", task_org: "org", task_name: "Task", task_version: 1,
    model: "model", model_name: "model", model_provider: "provider", reasoning_effort: null, model_key: "sha256:5a156166f268171aea134cc1805867b7efd8cc3747e9bf8e2c829e9623aeedf3", harness: "codex", version: "1", status: "succeeded", created_at: "2026-12-22T00:00:00Z",
  }] };
  let refused = true;
  let finish!: () => void;
  vi.mocked(qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/evidence-groups")) return evidenceGroups(inventory);
    if (path.endsWith("/evidence-selection")) {
      if (refused) throw new ApiRequestError("Evidence access refused", 403);
      await new Promise<void>((resolve) => { finish = resolve; });
      return evidencePreview(inventory, body);
    }
    if (path.endsWith("/prompts")) return [{ path: "instruction.md" }];
    return previous(path, method, body, ...args);
  });
  const onSave = vi.fn();
  try {
    render(<QueryClientProvider client={client}><EvidencePicker row={row} benchmarkId="benchmark"
      taskIds={[]} availableTasks={[{ id: oldTask, title: "Existing task" }]} disabled={false} saving={false} onSave={onSave} initiallyOpen /></QueryClientProvider>);
    fireEvent.change(await screen.findByLabelText("Evidence group"), { target: { value: "all" } });
    expect(await screen.findByRole("alert")).toHaveTextContent("Evidence access refused");
    await waitFor(() => expect(screen.getByLabelText("Existing task")).toBeEnabled());
    expect(screen.getByRole("button", { name: "Apply selection" })).toBeDisabled();
    fireEvent.click(screen.getByLabelText("Existing task"));
    refused = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(finish).toBeTypeOf("function"));
    expect(screen.getByLabelText("Existing task")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Apply selection" })).toBeDisabled();
    await act(async () => finish());
    await waitFor(() => expect(screen.getByRole("button", { name: "Apply selection" })).toBeEnabled());
    expect(await screen.findByLabelText("instruction.md")).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Apply selection" }));
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({
      group_ids: ["00000000-0000-4000-8000-000000000002"], task_ids: ["00000000-0000-4000-8000-000000000001"],
    }));
  } finally {
    client.clear();
    vi.mocked(qaRequest).mockImplementation(previous);
  }
});

/** A new saved context cancels the previous context's in-flight group choice. */
it("does not stage an old preview after the saved context changes", async () => {
  const previous = vi.mocked(qaRequest).getMockImplementation()!;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const context = { group_ids: [], job_ids: [], task_ids: ["00000000-0000-4000-8000-000000000006"], analysis_ids: [], editable_paths: [] };
  const row = { session_id: "scope", context_revision: 1, context } as unknown as QaSession;
  const inventory = { groups: [{ id: "all", name: "All benchmark runs", unavailable: false, choices: [0] }], executions: [{
    run_id: "00000000-0000-4000-8000-000000000002", job_id: "00000000-0000-4000-8000-000000000003",
    trial_id: "00000000-0000-4000-8000-000000000004", task_id: "00000000-0000-4000-8000-000000000001", task_org: "org", task_name: "Task", task_version: 1,
    model: "model", model_name: "model", model_provider: "provider", reasoning_effort: null, model_key: "sha256:5a156166f268171aea134cc1805867b7efd8cc3747e9bf8e2c829e9623aeedf3", harness: "codex", version: "1", status: "succeeded", created_at: "2026-12-22T00:00:00Z",
  }] };
  let finish!: () => void;
  vi.mocked(qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/evidence-groups")) return evidenceGroups(inventory);
    if (path.endsWith("/evidence-selection")) {
      await new Promise<void>((resolve) => { finish = resolve; });
      return evidencePreview(inventory, body);
    }
    return previous(path, method, body, ...args);
  });
  const onSave = vi.fn();
  try {
    const view = render(<QueryClientProvider client={client}><EvidencePicker key={1} row={row} benchmarkId="benchmark"
      taskIds={[]} availableTasks={[]} disabled={false} saving={false} onSave={onSave} initiallyOpen /></QueryClientProvider>);
    fireEvent.change(await screen.findByLabelText("Evidence group"), { target: { value: "all" } });
    await waitFor(() => expect(finish).toBeTypeOf("function"));
    const next = { ...row, context_revision: 2, context: { ...context, task_ids: ["00000000-0000-4000-8000-000000000008"] } };
    view.rerender(<QueryClientProvider client={client}><EvidencePicker key={2} row={next} benchmarkId="benchmark"
      taskIds={[]} availableTasks={[]} disabled={false} saving={false} onSave={onSave} initiallyOpen /></QueryClientProvider>);
    await act(async () => finish());
    await waitFor(() => expect(screen.getByRole("button", { name: "Apply selection" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Apply selection" }));
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ group_ids: [], job_ids: [],
      task_ids: ["00000000-0000-4000-8000-000000000008"] }));
  } finally {
    client.clear();
    vi.mocked(qaRequest).mockImplementation(previous);
  }
});
