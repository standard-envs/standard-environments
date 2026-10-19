import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import * as qa from "@/data/task-qa-client";
import { TaskQa } from "./task-qa";
import { fetchBenchmarkLeaderboard, fetchLeaderboardGroupsSummary } from "@/data/custom-benchmark-leaderboard";
import { rememberQaAnalyzeSelection } from "@/data/task-qa-analyze";

/** The server's canonical two-row preview, including a baseline and exact trial membership. */
async function analyzePreview() {
  const selection = { group_id: "comparison", partition_id: "partition", revision: "revision", candidate_ids: ["row:high", "row:medium"], baseline_id: "row:high", analysis_ids: [] };
  await rememberQaAnalyzeSelection("admin", "benchmark", selection, ["trial-high", "trial-medium"]);
  const saved = JSON.parse(localStorage.getItem("ge.task-qa-analyze:admin:benchmark")!);
  return {
    ...context, group_ids: ["run"], selected_jobs: { run: ["job"] }, trial_ids: ["trial-high", "trial-medium"], analyze_selection: saved,
    analyze_snapshot: { group_name: "Shared comparison", rows: ["high", "medium"].map((effort) => ({ id: `row:${effort}`, configuration: { model_name: "gpt-6-luna", model_provider: "openai", reasoning_effort: effort, harness: "codex", harness_version: "1" }, run_ids: ["run"], trial_ids: [`trial-${effort}`] })) },
  } satisfies qa.QaContext;
}

vi.mock("@/data/custom-benchmark-leaderboard", () => ({ fetchLeaderboardGroupsSummary: vi.fn(async () => ({ groups: [{ group_id: "comparison" }] })), fetchBenchmarkLeaderboard: vi.fn(async () => ({ partition_id: "partition" })) }));

vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({
    identity: { userId: "admin" },
    capabilities: { isAdmin: true },
  }),
}));
vi.mock("@/app/(app)/runs/benchmark-run-launcher", () => ({
  BenchmarkRunLauncher: () => null,
}));
vi.mock("@/app/(app)/tasks/selection-run", () => ({
  SelectionRun: () => null,
}));
vi.mock("@/data/plugin-settings-client", () => ({
  fetchPluginSettings: vi.fn().mockResolvedValue([]),
}));
vi.mock("@/data/task-qa-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/task-qa-client")>(),
  qaRequest: vi.fn(),
  qaStream: vi.fn(),
}));
vi.mock("@/data/dataset-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/dataset-client")>(),
  fetchCorpusTask: vi.fn(async (id: string) => ({ id })),
}));
vi.mock("@/data/analyses-client", () => ({
  fetchAnalyses: vi.fn().mockResolvedValue([]),
}));

const context = {
  task_ids: ["task"],
  group_ids: [],
  job_ids: [],
  analysis_ids: [],
  editable_paths: [],
};
let row: qa.QaSession;
let queryClient: QueryClient;
let notify: Parameters<typeof qa.qaStream>[2];

/** Match the preparation endpoint before history adds evaluation and activation details. */
function preparedRevision(objective: string) {
  return { refinement_id: "prepared", objective, status: "prepared", target: {
    key: "prompts", benchmark_id: "benchmark", request: { prompt_workspace: true }, paths: ["review/SKILL.md"],
  }, candidate: {}, feedback: [], proposal_id: null, execution_status: null, error: null,
  discussion: { turn_ids: ["discussed"], omitted_turns: 0, omitted_bytes: 0 } };
}

afterEach(() => vi.restoreAllMocks());

/** Render real assistant-ui primitives against retained server state. */
function mount(benchmarkId?: string, availableTasks = [{ id: "unrunnable", title: "Broken runtime task" }]) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  queryClient = client;
  return render(
    <QueryClientProvider client={client}>
      <TaskQa
        benchmarkId={benchmarkId}
        availableTasks={availableTasks}
      />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  Object.defineProperty(HTMLElement.prototype, "scrollTo", {
    value: vi.fn(),
    configurable: true,
  });
  localStorage.clear();
  window.history.replaceState(null, "", "/");
  localStorage.setItem("ge.task-qa:admin:my-tasks", "session");
  row = {
    session_id: "session",
    title: "Question",
    context,
    context_revision: 1,
    status: "idle",
    model: "codex",
    error: null,
    turns: [
      {
        turn_id: "turn",
        message: "Why?",
        answer: "",
        status: "running",
        context_revision: 1,
        usage: {},
        evidence: [],
        feedback: null,
      },
    ],
    proposals: [],
    cursor: 3,
    artifacts: [],
  };
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body) => {
    if (path === "/sessions") return { items: [row] };
    if (path.endsWith("/prompts")) return [];
    if (path.includes("/refinements/refresh")) return [];
    if (path.includes("/task-runs")) return { items: [], next_offset: null };
    if (path.endsWith("/messages")) return { turn_id: "accepted", message: (body as { message: string }).message, answer: "", status: "queued", context_revision: row.context_revision, usage: {}, evidence: [], feedback: null };
    if (method === "PUT") {
      row = {
        ...row,
        context: (body as { context: qa.QaContext }).context,
        context_revision: 2,
      };
      return row;
    }
    return row;
  });
  vi.mocked(qa.qaStream).mockImplementation(
    (_id, _cursor, onEvent, onConnection) => {
      notify = onEvent;
      onConnection(true);
      return vi.fn();
    },
  );
});

it("replays ordered text once and restores saved history when reopened", async () => {
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText("Reading selected evidence…");
  const delta = {
    sequence: 4,
    kind: "text",
    turn_id: "turn",
    payload: { text: "Grounded answer." },
  };
  act(() => {
    notify(delta);
    notify(delta);
  });
  expect(await screen.findByText("Grounded answer.")).toBeInTheDocument();
  expect(
    screen.queryByText("Grounded answer.Grounded answer."),
  ).not.toBeInTheDocument();
  row = {
    ...row,
    cursor: 4,
    turns: [
      { ...row.turns[0], answer: "Grounded answer.", status: "completed" },
    ],
  };
  await user.click(screen.getByRole("button", { name: "Close Task QA" }));
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  expect(await screen.findByText("Grounded answer.")).toBeInTheDocument();
  expect(
    vi
      .mocked(qa.qaRequest)
      .mock.calls.some(([path]) => path.endsWith("/messages")),
  ).toBe(false);
});

it("selects an unrunnable task only after explicit Apply", async () => {
  row = { ...row, turns: [] };
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText(/Evidence ·/);
  await user.click(screen.getByLabelText("Broken runtime task"));
  expect(
    vi.mocked(qa.qaRequest).mock.calls.filter(([, method]) => method === "PUT"),
  ).toHaveLength(0);
  await user.click(screen.getByRole("button", { name: "Apply selection" }));
  await waitFor(() =>
    expect(qa.qaRequest).toHaveBeenCalledWith(
      "/sessions/session/context",
      "PUT",
      {
        expected_revision: 1,
        context: { ...context, task_ids: ["task", "unrunnable"] },
      },
    ),
  );
});

it("does not rewind streamed text when an older history refetch resolves", async () => {
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText("Reading selected evidence…");
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  let resolve!: (value: qa.QaSession) => void;
  const delayed = new Promise<qa.QaSession>((done) => {
    resolve = done;
  });
  vi.mocked(qa.qaRequest).mockImplementation((path, ...args) =>
    path === "/sessions/session" ? delayed : previous(path, ...args),
  );
  const refresh = queryClient.invalidateQueries({
    queryKey: ["task-qa", "admin", "session"],
  });
  act(() =>
    notify({
      sequence: 4,
      kind: "text",
      turn_id: "turn",
      payload: { text: "Retain this streamed answer." },
    }),
  );
  await screen.findByText("Retain this streamed answer.");
  await act(async () => {
    resolve(row);
    await refresh;
  });
  expect(screen.getByText("Retain this streamed answer.")).toBeInTheDocument();
  expect(
    queryClient.getQueryData<qa.QaSession>(["task-qa", "admin", "session"])
      ?.cursor,
  ).toBe(4);
});

it("resets comparison selection when configuring another proposal", async () => {
  const user = userEvent.setup();
  row.turns = [];
  row.proposals = ["a", "b"].map((id) => ({
    proposal_id: id,
    rationale: id,
    status: "approved",
    changes: [],
    result: {},
  }));
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.endsWith("/experiment")) {
      const id = path.includes("/a/") ? "task-a" : "task-b";
      return {
        task_ids: [id],
        affected_task_ids: [id],
        task_drafts: {},
        prompt_diffs: [],
        committed_overlay_id: null,
        edited_overlay_id: null,
        commit: "fixture",
      };
    }
    return previous(path, ...args);
  });
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  const buttons = await screen.findAllByRole("button", {
    name: "Configure comparison",
  });
  await user.click(buttons[0]);
  expect(await screen.findByRole("checkbox", { name: "task-a" })).toBeChecked();
  await user.click(buttons[1]);
  expect(await screen.findByRole("checkbox", { name: "task-b" })).toBeChecked();
  expect(
    screen.queryByRole("checkbox", { name: "task-a" }),
  ).not.toBeInTheDocument();
});

it("creates and selects a conversation when storage writes are blocked", async () => {
  localStorage.clear();
  row.turns = [];
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, ...args) =>
    path === "/sessions" && method === "POST"
      ? row
      : previous(path, method, ...args),
  );
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new DOMException("Storage blocked", "SecurityError");
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.click(screen.getByRole("button", { name: "Start conversation" }));
  await waitFor(() =>
    expect(screen.getByRole("combobox", { name: "Conversation history" })).toHaveValue("session"),
  );
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("clears the conversation selection when storage removal is blocked", async () => {
  vi.spyOn(Storage.prototype, "removeItem").mockImplementation(() => {
    throw new DOMException("Storage blocked", "SecurityError");
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText("Reading selected evidence…");
  await user.selectOptions(screen.getByRole("combobox", { name: "Conversation history" }), "");
  expect(screen.getByRole("button", { name: "Start conversation" })).toBeInTheDocument();
});

it("loads older conversations and opens a session beyond the first history page", async () => {
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path === "/sessions") return { items: [row], next_offset: 50 };
    if (path === "/sessions?offset=50")
      return { items: [{ session_id: "older-session", title: "Older question" }], next_offset: null };
    if (path === "/sessions/older-session")
      return { ...row, session_id: "older-session", turns: [] };
    return previous(path, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.click(await screen.findByRole("button", { name: "Load older conversations" }));
  await screen.findByRole("option", { name: /Older question/ });
  expect(screen.getByRole("option", { name: /Question/ })).toBeInTheDocument();
  await user.selectOptions(screen.getByRole("combobox", { name: "Conversation history" }), "older-session");
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith(
    "/sessions/older-session", "GET", undefined, expect.any(AbortSignal),
  ));
  expect(screen.queryByRole("button", { name: "Load older conversations" })).not.toBeInTheDocument();
});

it("returns to earlier task runs to revise selections across more than fifty runs", async () => {
  row = { ...row, turns: [] };
  const runs = Array.from({ length: 51 }, (_, index) => ({
    job_id: `run-${String(index).padStart(4, "0")}`,
    task_id: "task",
    status: "succeeded",
    created_at: "2026-10-13",
  }));
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.includes("/task-runs")) {
      const offset = Number(new URL(path, "http://localhost").searchParams.get("offset"));
      return { items: runs.slice(offset, offset + 50), next_offset: offset === 0 ? 50 : null };
    }
    return previous(path, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText(/^Evidence ·/);
  await user.click(await screen.findByRole("checkbox", { name: /run-0000/ }));
  await user.click(screen.getByRole("button", { name: "More task runs" }));
  await user.click(await screen.findByRole("checkbox", { name: /run-0050/ }));
  expect(screen.getByRole("button", { name: "More task runs" })).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "Previous task runs" }));
  const first = await screen.findByRole("checkbox", { name: /run-0000/ });
  expect(first).toBeChecked();
  expect(screen.getByRole("button", { name: "Previous task runs" })).toBeDisabled();
  await user.click(first);
  await user.click(screen.getByRole("button", { name: "Apply selection" }));
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith(
    "/sessions/session/context", "PUT", {
      expected_revision: 1,
      context: { ...context, job_ids: ["run-0050"] },
    },
  ));
});


it.each([
  ["failed", "ATIF conversion failed"],
  ["unavailable", "ATIF unavailable"],
] as const)("keeps the native download visible when ATIF is %s", async (status, label) => {
  // Native evidence remains downloadable when ATIF conversion is absent or fails.
  row = { ...row, artifacts: [{ path: "native.jsonl", format: "native", atif_status: status }] };
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  expect(await screen.findByRole("link", { name: `NATIVE trace 1 (${label})` }))
    .toHaveAttribute("href", expect.stringContaining("/artifacts/0"));
});

/** Mode changes reuse the visible composer and do not submit a chat turn. */
it("uses one composer for questions and refinement objectives", async () => {
  row = { ...row, turns: [] };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.endsWith("/refinement-targets")) return [{ key: "prompts", prompt_workspace: true,
      paths: ["review/SKILL.md"], default_paths: ["review/SKILL.md"], label: "Prompts" }];
    if (path.includes("/refinements/refresh")) return [];
    if (path.endsWith("/refinements")) return preparedRevision("Check evidence before proposing changes");
    return previous(path, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  const input = await screen.findByRole("textbox", { name: "Message Task QA" });
  await user.type(input, "Check evidence before proposing changes");
  await user.click(screen.getByRole("button", { name: "Hide selectors" }));
  await user.selectOptions(screen.getByLabelText("Message action"), "refine");
  expect(screen.getByRole("complementary", { name: "Task QA controls" })).toBeVisible();
  expect(screen.getAllByRole("textbox")).toHaveLength(1);
  expect(input).toHaveValue("Check evidence before proposing changes");
  await waitFor(() => expect(screen.getByRole("button", { name: "Prepare proposal" })).toBeEnabled());
  await user.click(screen.getByRole("button", { name: "Prepare proposal" }));
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith("/sessions/session/refinements", "POST",
    expect.objectContaining({ objective: "Check evidence before proposing changes", parent_id: null })));
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/messages"))).toBe(false);
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/launch"))).toBe(false);
});

/** A refused preparation leaves the shared objective available for correction or retry. */
it("restores the shared composer after a rejected refinement preparation", async () => {
  row = { ...row, turns: [] };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.endsWith("/refinement-targets")) return [{ key: "prompts", prompt_workspace: true,
      paths: ["review/SKILL.md"], label: "Prompts" }];
    if (path.includes("/refinements/refresh")) return [];
    if (path.endsWith("/refinements")) throw new Error("Current draft changed; retry");
    return previous(path, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.selectOptions(await screen.findByLabelText("Message action"), "refine");
  const input = screen.getByRole("textbox", { name: "Message Task QA" });
  await user.type(input, "Review evidence first");
  await waitFor(() => expect(screen.getByRole("button", { name: "Prepare proposal" })).toBeEnabled());
  await user.click(screen.getByRole("button", { name: "Prepare proposal" }));
  expect((await screen.findByText("Error: Current draft changed; retry")).closest("footer")).not.toBeNull();
  await waitFor(() => expect(input).toHaveValue("Review evidence first"));
  await user.selectOptions(screen.getByLabelText("Message action"), "question");
  expect(input).toHaveValue("Review evidence first");
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/messages"))).toBe(false);
});

/** Preparation keeps the shared composer in its original mode until the request settles. */
it("locks the composer action while preparing a refinement", async () => {
  row = { ...row, turns: [] };
  let finish!: () => void;
  const pending = new Promise<void>((resolve) => { finish = resolve; });
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.endsWith("/refinement-targets")) return [{ key: "prompts", prompt_workspace: true,
      paths: ["review/SKILL.md"], label: "Prompts" }];
    if (path.includes("/refinements/refresh")) return [];
    if (path.endsWith("/refinements")) { await pending; return preparedRevision("Review evidence first"); }
    return previous(path, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.selectOptions(await screen.findByLabelText("Message action"), "refine");
  await user.type(screen.getByRole("textbox", { name: "Message Task QA" }), "Review evidence first");
  await waitFor(() => expect(screen.getByRole("button", { name: "Prepare proposal" })).toBeEnabled());
  await user.click(screen.getByRole("button", { name: "Prepare proposal" }));
  await screen.findByText("Preparing refinement…");
  expect(screen.getByLabelText("Message action")).toBeDisabled();
  expect(screen.getByRole("button", { name: "Prepare proposal" })).toBeDisabled();
  await act(async () => { finish(); });
  await waitFor(() => expect(screen.getByLabelText("Message action")).toBeEnabled());
});

/** Refinement is a normal dialogue even when no editable proposal target is selected yet. */
it("sends refinement discussion through QA while retaining the user's exact words", async () => {
  row = { ...row, turns: [] };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.endsWith("/refinement-targets") || path.includes("/refinements/refresh")) return [];
    return previous(path, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.selectOptions(await screen.findByLabelText("Message action"), "refine");
  await user.type(screen.getByRole("textbox", { name: "Message Task QA" }), "Let's discuss a smaller correction");
  expect(screen.getByRole("button", { name: "Send" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Prepare proposal" })).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith("/sessions/session/messages", "POST",
    expect.objectContaining({ message: "Let's discuss a smaller correction", intent: "refine" })));
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/refinements"))).toBe(false);
});

/** The returned proposal is reviewable immediately even if the older history collection is still pending. */
it("shows a prepared proposal in chat before history refresh and keeps its objective", async () => {
  row = { ...row, turns: [] };
  let finishHistory!: () => void;
  const history = new Promise<never[]>((resolve) => { finishHistory = () => resolve([]); });
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.endsWith("/refinement-targets")) return [{ key: "prompts", prompt_workspace: true,
      paths: ["review/SKILL.md"], label: "Prompts" }];
    if (path.includes("/refinements/refresh")) return history;
    if (path.endsWith("/refinements")) return preparedRevision("Keep explicit evidence checks");
    if (path.endsWith("/launch")) return { ...preparedRevision("Keep explicit evidence checks"), status: "queued", execution_status: "queued" };
    return previous(path, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.selectOptions(await screen.findByLabelText("Message action"), "refine");
  const input = screen.getByRole("textbox", { name: "Message Task QA" });
  await user.type(input, "Keep explicit evidence checks");
  const prepare = screen.getByRole("button", { name: "Prepare proposal" });
  await waitFor(() => expect(prepare).toBeEnabled());
  try {
    await user.click(prepare);
    const proposal = await screen.findByRole("region", { name: "Current proposal" });
    expect(proposal).toHaveTextContent("Keep explicit evidence checks");
    expect(proposal).toHaveTextContent("1 discussion turn");
    expect(screen.getAllByRole("heading", { name: "Keep explicit evidence checks" })).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Launch refinement" })).toBeVisible();
    expect(proposal).toHaveFocus();
    expect(input).toHaveValue("Keep explicit evidence checks");
    expect(screen.getByLabelText("Message action")).toBeEnabled();
    await user.click(screen.getByRole("button", { name: "Hide selectors" }));
    expect(proposal).toBeVisible();
    expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/launch"))).toBe(false);
    await user.click(screen.getByRole("button", { name: "Launch refinement" }));
    await waitFor(() => expect(proposal).toHaveTextContent("execution queued"));
    expect(screen.queryByRole("button", { name: "Launch refinement" })).not.toBeInTheDocument();
  } finally { await act(async () => { finishHistory(); }); }
});

/** Completed dialogue supplies the objective when the composer has been cleared by Send. */
it("prepares the latest discussed correction after a two-turn refinement conversation", async () => {
  row = { ...row, turns: [] };
  let messageCount = 0;
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/refinement-targets")) return [{ key: "prompts", prompt_workspace: true,
      paths: ["review/SKILL.md"], label: "Prompts" }];
    if (path.includes("/refinements/refresh")) return [];
    if (path.endsWith("/messages")) {
      const turn = { ...row.turns[0], turn_id: `discussion-${++messageCount}`, message: (body as { message: string }).message,
        answer: messageCount === 1 ? "I can narrow the scope." : "I will keep the evidence checks.", status: "completed",
        context_revision: 1, usage: {}, evidence: [], feedback: null };
      row = { ...row, turns: [...row.turns, turn], cursor: row.cursor + 1 };
      return turn;
    }
    if (path.endsWith("/refinements")) return preparedRevision((body as { objective: string }).objective);
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.selectOptions(await screen.findByLabelText("Message action"), "refine");
  const input = screen.getByRole("textbox", { name: "Message Task QA" });
  await user.type(input, "Make the wording more direct{Enter}");
  await screen.findByText("I can narrow the scope.");
  await user.type(input, "Keep explicit evidence checks{Enter}");
  await screen.findByText("I will keep the evidence checks.");
  expect(input).toHaveValue("");
  const prepare = screen.getByRole("button", { name: "Prepare proposal" });
  await waitFor(() => expect(prepare).toBeEnabled());
  await user.click(prepare);
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith("/sessions/session/refinements", "POST",
    expect.objectContaining({ objective: "Keep explicit evidence checks" })));
  expect(vi.mocked(qa.qaRequest).mock.calls.filter(([path]) => path.endsWith("/messages"))).toHaveLength(2);
  expect(await screen.findByRole("region", { name: "Current proposal" })).toBeVisible();
});

it("sends an open question without selected evidence", async () => {
  row = { ...row, context: { ...context, task_ids: [] }, turns: [] };
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.type(await screen.findByRole("textbox", { name: "Message Task QA" }), "How can I improve an analysis skill?");
  const send = screen.getByRole("button", { name: "Send" });
  expect(send).toBeEnabled();
  await user.click(send);
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith(
    "/sessions/session/messages", "POST", expect.objectContaining({
      message: "How can I improve an analysis skill?", context_revision: 1,
    }),
  ));
});
it("blocks duplicate evidence saves and sending until the saved revision is loaded", async () => {
  /** A delayed save excludes duplicate Apply and Send until history catches up. */
  row = { ...row, turns: [] };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  let finish!: () => void;
  const saving = new Promise<void>((resolve) => { finish = resolve; });
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, ...args) => {
    if (path.endsWith("/context") && method === "PUT") await saving;
    return previous(path, method, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText(/^Evidence ·/);
  await user.type(screen.getByRole("textbox", { name: "Message Task QA" }), "Compare these tasks");
  await user.dblClick(screen.getByRole("button", { name: "Apply selection" }));
  expect(screen.getByRole("button", { name: /Saving selection/ })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
  expect(vi.mocked(qa.qaRequest).mock.calls.filter(([path, method]) => path.endsWith("/context") && method === "PUT")).toHaveLength(1);
  await act(async () => { finish(); });
  await waitFor(() => expect(screen.getByRole("button", { name: "Send" })).toBeEnabled());
  await user.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith(
    "/sessions/session/messages", "POST", expect.objectContaining({ context_revision: 2 }),
  ));
});

it("refreshes evidence after a rejected save so Apply does not stay stuck on an old revision", async () => {
  /** A conflict reloads the saved revision before the next explicit Apply. */
  row = { ...row, turns: [] };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  let conflict = true;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, ...args) => {
    if (path.endsWith("/context") && method === "PUT" && conflict) {
      conflict = false;
      row = { ...row, context_revision: 2, cursor: 4 };
      throw new Error("Evidence selection changed in another tab");
    }
    return previous(path, method, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText(/^Evidence ·/);
  await user.click(screen.getByRole("button", { name: "Apply selection" }));
  await screen.findByRole("alert");
  await waitFor(() => expect(queryClient.getQueryData<qa.QaSession>(["task-qa", "admin", "session"])?.context_revision).toBe(2));
  await screen.findByText(/^Evidence ·/);
  await user.click(screen.getByRole("button", { name: "Apply selection" }));
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith(
    "/sessions/session/context", "PUT", { expected_revision: 2, context },
  ));
});

it("refreshes a stale evidence revision when sending is rejected", async () => {
  /** A rejected question refreshes evidence even without a working event stream. */
  row = { ...row, turns: [] };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, ...args) => {
    if (path.endsWith("/messages") && method === "POST") {
      row = { ...row, context_revision: 2, cursor: 4 };
      throw new Error("Evidence selection changed; review it before sending");
    }
    return previous(path, method, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText(/^Evidence ·/);
  await user.type(screen.getByRole("textbox", { name: "Message Task QA" }), "Compare these tasks");
  await user.click(screen.getByRole("button", { name: "Send" }));
  await screen.findByRole("alert");
  await waitFor(() => expect(queryClient.getQueryData<qa.QaSession>(["task-qa", "admin", "session"])?.context_revision).toBe(2));
});

it("keeps newer evidence from history even when streamed text advances its cursor", async () => {
  /** A delayed history response must update evidence without rewinding streamed text. */
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText("Reading selected evidence…");
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  let finish!: (value: qa.QaSession) => void;
  const history = new Promise<qa.QaSession>((resolve) => { finish = resolve; });
  vi.mocked(qa.qaRequest).mockImplementation((path, ...args) =>
    path === "/sessions/session" ? history : previous(path, ...args),
  );
  const refresh = queryClient.invalidateQueries({ queryKey: ["task-qa", "admin", "session"] });
  act(() => notify({ sequence: 5, kind: "text", turn_id: "turn", payload: { text: "New streamed answer" } }));
  await act(async () => {
    finish({ ...row, context_revision: 2, context: { ...context, task_ids: ["unrunnable"] }, cursor: 4 });
    await refresh;
  });
  expect(queryClient.getQueryData<qa.QaSession>(["task-qa", "admin", "session"])?.context_revision).toBe(2);
  expect(await screen.findByText("New streamed answer")).toBeInTheDocument();
  expect(queryClient.getQueryData<qa.QaSession>(["task-qa", "admin", "session"])?.cursor).toBe(5);
});

it("applies streamed evidence revisions before a history refresh completes", async () => {
  /** Context events carry the selection that their cursor already acknowledges. */
  row = { ...row, turns: [] };
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText(/^Evidence ·/);
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  let finish!: (value: qa.QaSession) => void;
  const history = new Promise<qa.QaSession>((resolve) => { finish = resolve; });
  vi.mocked(qa.qaRequest).mockImplementation((path, ...args) =>
    path === "/sessions/session" ? history : previous(path, ...args),
  );
  act(() => notify({ sequence: 4, kind: "context", turn_id: null, payload: { revision: 2, context: { ...context, task_ids: ["unrunnable"] } } }));
  expect(queryClient.getQueryData<qa.QaSession>(["task-qa", "admin", "session"])?.context_revision).toBe(2);
  await act(async () => { finish(row); });
  expect(queryClient.getQueryData<qa.QaSession>(["task-qa", "admin", "session"])?.context.task_ids).toEqual(["unrunnable"]);
});


/** Failed transport must return the draft for either submission gesture. */
it.each(["Enter", "Send"])("restores a rejected %s submission for retry", async (trigger) => {
  row = { ...row, turns: [] };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  const requests: string[] = [];
  const retained = new Map<string, qa.QaTurn>();
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.endsWith("/messages")) {
      const id = (args[1] as { request_id: string }).request_id;
      requests.push(id);
      if (!retained.has(id)) retained.set(id, {
        ...(await previous(path, ...args) as qa.QaTurn), turn_id: id, request_id: id,
      });
      if (requests.length === 1) throw new Error("Service unavailable");
      row = { ...row, turns: [...retained.values()] };
      return retained.get(id);
    }
    return previous(path, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  const input = await screen.findByRole("textbox", { name: "Message Task QA" });
  await user.type(input, "Keep my question");
  if (trigger === "Enter") await user.keyboard("{Enter}");
  else await user.click(screen.getByRole("button", { name: "Send" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Service unavailable");
  await waitFor(() => expect(input).toHaveValue("Keep my question"));
  await user.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(requests).toHaveLength(2));
  expect(requests[1]).toBe(requests[0]);
  expect(retained.size).toBe(1);
  await waitFor(() => expect(queryClient.getQueryData<qa.QaSession>(["task-qa", "admin", "session"])?.turns).toHaveLength(1));
});

/** Acknowledged turns remain visible while retained history catches up. */
it("shows a pending question and acknowledgement before history catches up", async () => {
  row = { ...row, turns: [] };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  let finish!: (turn: qa.QaTurn) => void;
  const response = new Promise<qa.QaTurn>((resolve) => { finish = resolve; });
  vi.mocked(qa.qaRequest).mockImplementation((path, ...args) =>
    path.endsWith("/messages") ? response : previous(path, ...args),
  );
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.type(await screen.findByRole("textbox", { name: "Message Task QA" }), "Review my tasks{Enter}");
  expect(await screen.findByText("Sending your message…")).toBeInTheDocument();
  expect(screen.getByText("Review my tasks")).toBeInTheDocument();
  await act(async () => { finish({ turn_id: "accepted", message: "Review my tasks", answer: "", status: "queued", context_revision: 1, usage: {}, evidence: [], feedback: null }); });
  expect(await screen.findByText("Waiting for the conversation runtime…")).toBeInTheDocument();
  expect(screen.getByText("Review my tasks")).toBeInTheDocument();
});


/** Applying a narrowed group must preserve its exact jobs and trials in the request. */
it("persists narrowed group evidence through the chat Apply request", async () => {
  const frozen = { ...context, group_ids: ["run"], selected_jobs: { run: ["old-job"] },
    trial_ids: ["old-trial"], jobs_by_group: { run: ["old-job"] } };
  row = { ...row, turns: [], context: frozen };
  localStorage.setItem("ge.task-qa:admin:benchmark", "session");
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.startsWith("/sessions?")) return { items: [row], next_offset: null };
    if (path.endsWith("/evidence-choices")) return {
      groups: [{ id: "comparison", name: "Code review", unavailable: false, choices: [0, 1] }],
      executions: ["model-a", "model-b"].map((model, index) => ({
        run_id: "run", job_id: "shared-job", task_id: "task", task_name: "Review",
        trial_id: `trial-${index}`, model, harness: "codex", version: "1", status: "succeeded",
        created_at: "2026-10-15T12:00:00Z",
      })),
    };
    return previous(path, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText(/^Evidence ·/);
  await user.selectOptions(await screen.findByLabelText("Evidence group"), "comparison");
  await user.click(screen.getByText("Models (2/2)"));
  await user.click(screen.getByLabelText("Evidence model model-b"));
  await user.click(screen.getByRole("button", { name: "Apply selection" }));
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith("/sessions/session/context", "PUT", {
    expected_revision: 1,
    context: {
      group_ids: ["run"], task_ids: ["task"], job_ids: [], analysis_ids: [], editable_paths: [],
      selected_jobs: { run: ["shared-job"] }, trial_ids: ["trial-0"],
      evidence_filter: { comparison_id: "comparison", model: "", model_keys: ["model-a"], task_ids: null, harness: "", version: "", run_id: "" },
    },
  }));
});

/** Durable request IDs distinguish a repeated question from its optimistic duplicate. */
it("reconciles SSE history before POST without collapsing repeated questions", async () => {
  const question = "Review these tasks";
  row = { ...row, turns: [{ ...row.turns[0], message: question, status: "completed", answer: "Previous answer" }] };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  let finish!: (turn: qa.QaTurn) => void;
  let requestId = "";
  const response = new Promise<qa.QaTurn>((resolve) => { finish = resolve; });
  vi.mocked(qa.qaRequest).mockImplementation((path, ...args) => {
    if (path.endsWith("/messages")) {
      requestId = (args[1] as { request_id: string }).request_id;
      return response;
    }
    return previous(path, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.type(await screen.findByRole("textbox", { name: "Message Task QA" }), `${question}{Enter}`);
  await screen.findByText("Sending your message…");
  const accepted = { ...row.turns[0], turn_id: "accepted", request_id: requestId, answer: "", status: "queued" };
  row = { ...row, cursor: 4, turns: [...row.turns, accepted] };
  act(() => notify({ sequence: 4, kind: "user", turn_id: "accepted", payload: { message: question } }));
  await waitFor(() => expect(queryClient.getQueryData<qa.QaSession>(["task-qa", "admin", "session"])?.turns).toHaveLength(2));
  try {
    expect(screen.getAllByText(question)).toHaveLength(2);
    expect(screen.queryByText("Sending your message…")).not.toBeInTheDocument();
  } finally {
    await act(async () => { finish(accepted); });
  }
});

/** Enter racing Apply must restore the question and explain the pending save. */
it("explains a send that races the evidence-save render", async () => {
  row = { ...row, turns: [] };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  let finish!: () => void;
  const saving = new Promise<void>((resolve) => { finish = resolve; });
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, ...args) => {
    if (path.endsWith("/context") && method === "PUT") await saving;
    return previous(path, method, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText(/^Evidence ·/);
  const input = screen.getByRole("textbox", { name: "Message Task QA" });
  await user.type(input, "Keep this question during Apply");
  try {
    act(() => {
      screen.getByRole("button", { name: "Apply selection" }).click();
      input.dispatchEvent(new KeyboardEvent("keydown", {
        key: "Enter", code: "Enter", bubbles: true,
      }));
    });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Wait for the evidence selection to finish saving.",
    );
    await waitFor(() => expect(input).toHaveValue("Keep this question during Apply"));
    expect(vi.mocked(qa.qaRequest).mock.calls.filter(([path]) => path.endsWith("/messages"))).toHaveLength(0);
  } finally {
    await act(async () => { finish(); });
  }
});

it("names empty conversations without session IDs and preserves meaningful titles", async () => {
  row = { ...row, title: "Task QA", turns: [] };
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  expect(await screen.findByRole("option", { name: "New conversation" })).toBeInTheDocument();
  expect(screen.queryByRole("option", { name: /session/ })).not.toBeInTheDocument();
  row = { ...row, title: "Review\nprompt  costs" };
  await act(() => queryClient.invalidateQueries({ queryKey: ["task-qa-history"] }));
  expect(await screen.findByRole("option", { name: "Review prompt costs" })).toBeInTheDocument();
  expect(screen.getByRole("combobox", { name: "Conversation history" })).toHaveAttribute("title", "Review prompt costs");
});

it("refreshes the conversation name as soon as its first message is accepted", async () => {
  row = { ...row, title: "Task QA", turns: [] };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    const result = await previous(path, ...args);
    if (path.endsWith("/messages")) row = { ...row, title: "Compare the prompt costs" };
    return result;
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByRole("option", { name: "New conversation" });
  await user.type(await screen.findByRole("textbox", { name: "Message Task QA" }), "Compare the prompt costs{Enter}");
  expect(await screen.findByRole("option", { name: "Compare the prompt costs" })).toBeInTheDocument();
});


it("distinguishes duplicate untitled and named conversations without session IDs", async () => {
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  const items = [
    { ...row, session_id: "session", title: "Task QA" },
    { ...row, session_id: "other-session", title: "Task QA" },
    { ...row, session_id: "named-one", title: "Review prompt costs" },
    { ...row, session_id: "named-two", title: "Review prompt costs" },
  ];
  vi.mocked(qa.qaRequest).mockImplementation((path, ...args) =>
    path === "/sessions" ? Promise.resolve({ items, next_offset: null }) : previous(path, ...args),
  );
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  for (const label of ["New conversation · 1", "New conversation · 2", "Review prompt costs · 1", "Review prompt costs · 2"]) {
    expect(await screen.findByRole("option", { name: label })).toBeInTheDocument();
  }
  expect(screen.queryByRole("option", { name: /session|named-one|named-two/ })).not.toBeInTheDocument();
});

it("seeds a fresh conversation with exact Analyze rows and baseline without sending a question", async () => {
  const preview = await analyzePreview();
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/analyze-context")) return preview;
    if (path.startsWith("/sessions?")) return { items: [row], next_offset: null };
    if (path.endsWith("/evidence-choices")) return { groups: [], executions: [] };
    if (path === "/sessions" && method === "POST") {
      row = { ...row, turns: [], context: { ...(body as { context: qa.QaContext }).context, analyze_snapshot: preview.analyze_snapshot } };
      return row;
    }
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText("Shared comparison", { selector: "strong" });
  expect(screen.getByText(/Baseline · gpt-6-luna · high/)).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Start conversation" }));
  await screen.findByRole("textbox", { name: "Message Task QA" });
  const created = vi.mocked(qa.qaRequest).mock.calls.find(([path, method]) => path === "/sessions" && method === "POST")![2] as { context: qa.QaContext };
  expect(created.context.analyze_selection).toEqual(preview.analyze_selection);
  expect(created.context.trial_ids).toEqual(preview.trial_ids);
  expect(created.context).not.toHaveProperty("analyze_snapshot");
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/messages"))).toBe(false);
});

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

/** Benchmarks without eligible runs still start with their current tasks and explain truly empty evidence. */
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

it("preserves an existing conversation until Update from Analyze explicitly applies the new selection", async () => {
  const preview = await analyzePreview();
  row = { ...row, turns: [] };
  localStorage.setItem("ge.task-qa:admin:benchmark", "session");
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.endsWith("/analyze-context")) return preview;
    if (path.startsWith("/sessions?")) return { items: [row], next_offset: null };
    if (path.endsWith("/evidence-choices")) return { groups: [], executions: [] };
    return previous(path, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText(/^Evidence ·/);
  await screen.findByRole("button", { name: "Update from Analyze" });
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([, method]) => method === "PUT")).toBe(false);
  expect(row.context).toEqual(context);
  await user.click(screen.getByRole("button", { name: "Update from Analyze" }));
  await waitFor(() => expect(row.context.analyze_selection).toEqual(preview.analyze_selection));
  expect(row.context.trial_ids).toEqual(preview.trial_ids);

});


it.each(["group", "rows", "baseline", "partition"])("blocks new conversations when the active %s no longer matches resolved Analyze evidence", async (changed) => {
  await analyzePreview();
  if (changed === "group") localStorage.setItem("ge.leaderboard-group:admin:benchmark", JSON.stringify(["different-group", null]));
  else if (changed === "partition") localStorage.setItem("ge.leaderboard-group:admin:benchmark", JSON.stringify(["comparison", "different-partition"]));
  else window.history.replaceState(null, "", changed === "rows" ? "/?compare=row:unresolved" : "/?baseline=row:medium");
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => path.startsWith("/sessions?") ? { items: [], next_offset: null } : previous(path, ...args));
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText("Open Analyze to resolve the selected rows and baseline for the active leaderboard group.");
  expect(screen.getByRole("button", { name: "Start conversation" })).toBeDisabled();
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/analyze-context"))).toBe(false);
});


it("treats server-reordered Analyze selector keys as the same retained selection", async () => {
  const preview = await analyzePreview();
  const selected = preview.analyze_selection!;
  const reordered: qa.QaAnalyzeSelection = { analysis_ids: selected.analysis_ids, evidence_digest: selected.evidence_digest, baseline_id: selected.baseline_id, candidate_ids: selected.candidate_ids, revision: selected.revision, partition_id: selected.partition_id, group_id: selected.group_id };
  row = { ...row, turns: [], context: { ...preview, analyze_selection: reordered } };
  localStorage.setItem("ge.task-qa:admin:benchmark", "session");
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.endsWith("/analyze-context")) return preview;
    if (path.startsWith("/sessions?")) return { items: [row], next_offset: null };
    if (path.endsWith("/evidence-choices")) return { groups: [], executions: [] };
    return previous(path, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText(/^Evidence ·/);
  await waitFor(() => expect(queryClient.getQueryCache().findAll({ queryKey: ["task-qa-analyze-context"] })[0]?.state.status).toBe("success"));
  expect(screen.getByText(/Baseline · gpt-6-luna · high/)).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Update from Analyze" })).not.toBeInTheDocument();
});


it("rejects a stale Analyze selection after clearing the shared group to a different default", async () => {
  const preview = await analyzePreview();
  localStorage.setItem("ge.leaderboard-group:admin:benchmark", JSON.stringify(["comparison", null]));
  vi.mocked(fetchLeaderboardGroupsSummary).mockResolvedValueOnce({ groups: [{ group_id: "default-group" }] } as Awaited<ReturnType<typeof fetchLeaderboardGroupsSummary>>);
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.endsWith("/analyze-context")) return preview;
    if (path.startsWith("/sessions?")) return { items: [], next_offset: null };
    return previous(path, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText("Shared comparison", { selector: "strong" });
  await act(async () => {
    localStorage.removeItem("ge.leaderboard-group:admin:benchmark");
    window.dispatchEvent(new StorageEvent("storage", { key: "ge.leaderboard-group:admin:benchmark" }));
  });
  await screen.findByText("Open Analyze to resolve the selected rows and baseline for the active leaderboard group.");
  expect(screen.getByRole("button", { name: "Start conversation" })).toBeDisabled();
});


it.each(["default partition", "implicit baseline"])("blocks stale Analyze evidence after the %s changes", async (changed) => {
  await analyzePreview();
  if (changed === "default partition") vi.mocked(fetchBenchmarkLeaderboard).mockResolvedValueOnce({ partition_id: "new-default" } as Awaited<ReturnType<typeof fetchBenchmarkLeaderboard>>);
  else window.history.replaceState(null, "", "/?compare=row:medium&compare=row:high");
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => path.startsWith("/sessions?") ? { items: [], next_offset: null } : previous(path, ...args));
  mount("benchmark");
  await userEvent.setup().click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText("Open Analyze to resolve the selected rows and baseline for the active leaderboard group.");
  expect(screen.getByRole("button", { name: "Start conversation" })).toBeDisabled();
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/analyze-context"))).toBe(false);
});


it("waits for the canonical default partition before previewing an ordered implicit baseline", async () => {
  const preview = await analyzePreview();
  window.history.replaceState(null, "", "/?compare=row:high&compare=row:medium");
  let resolve!: (value: Awaited<ReturnType<typeof fetchBenchmarkLeaderboard>>) => void;
  vi.mocked(fetchBenchmarkLeaderboard).mockImplementationOnce(() => new Promise((done) => { resolve = done; }));
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.endsWith("/analyze-context")) return preview;
    return path.startsWith("/sessions?") ? { items: [], next_offset: null } : previous(path, ...args);
  });
  mount("benchmark");
  await userEvent.setup().click(screen.getByRole("button", { name: "Task QA" }));
  await waitFor(() => expect(fetchBenchmarkLeaderboard).toHaveBeenCalledWith("benchmark", expect.objectContaining({ groupId: "comparison", partitionId: null, revision: null, offset: 0 })));
  expect(screen.getByRole("button", { name: "Start conversation" })).toBeDisabled();
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/analyze-context"))).toBe(false);
  await act(async () => resolve({ partition_id: "partition" } as Awaited<ReturnType<typeof fetchBenchmarkLeaderboard>>));
  await screen.findByText("Shared comparison", { selector: "strong" });
  expect(screen.getByRole("button", { name: "Start conversation" })).toBeEnabled();
});
