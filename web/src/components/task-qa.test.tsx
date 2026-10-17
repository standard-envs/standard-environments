import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import * as qa from "@/data/task-qa-client";
import { TaskQa } from "./task-qa";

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

vi.mock("@/data/custom-benchmark-leaderboard", () => ({ fetchLeaderboardGroupsSummary: async () => ({ archived: false, groups: [] }) }));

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

afterEach(() => vi.restoreAllMocks());

/** Render real assistant-ui primitives against retained server state. */
function mount(benchmarkId?: string) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  queryClient = client;
  return render(
    <QueryClientProvider client={client}>
      <TaskQa
        benchmarkId={benchmarkId}
        availableTasks={[{ id: "unrunnable", title: "Broken runtime task" }]}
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
  await user.click(await screen.findByText(/Evidence ·/));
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
  await user.click(await screen.findByText(/^Evidence ·/));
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
  await user.click(await screen.findByText(/^Evidence ·/));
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
  await user.click(await screen.findByText(/^Evidence ·/));
  await user.click(screen.getByRole("button", { name: "Apply selection" }));
  await screen.findByRole("alert");
  await waitFor(() => expect(queryClient.getQueryData<qa.QaSession>(["task-qa", "admin", "session"])?.context_revision).toBe(2));
  await user.click(screen.getByText(/^Evidence ·/));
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
  await user.click(await screen.findByText(/^Evidence ·/));
  await user.selectOptions(await screen.findByLabelText("Evidence group"), "comparison");
  await user.click(screen.getByText("Narrow selection"));
  await user.selectOptions(screen.getByLabelText("Evidence model"), "model-a");
  await user.click(screen.getByRole("button", { name: "Apply selection" }));
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith("/sessions/session/context", "PUT", {
    expected_revision: 1,
    context: {
      group_ids: ["run"], task_ids: ["task"], job_ids: [], analysis_ids: [], editable_paths: [],
      selected_jobs: { run: ["shared-job"] }, trial_ids: ["trial-0"],
      evidence_filter: { comparison_id: "comparison", model: "model-a", harness: "", version: "", run_id: "" },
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
  await user.click(await screen.findByText(/^Evidence ·/));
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
