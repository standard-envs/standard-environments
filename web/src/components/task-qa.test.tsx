import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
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
vi.mock("@/data/task-qa-client", () => ({
  qaRequest: vi.fn(),
  qaStream: vi.fn(),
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
let notify: Parameters<typeof qa.qaStream>[2];

/** Render real assistant-ui primitives against retained server state. */
function mount() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <TaskQa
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
  await user.click(
    screen.getByRole("button", { name: "Task QA" }),
  );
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
  await user.click(
    screen.getByRole("button", { name: "Task QA" }),
  );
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
  await user.click(
    screen.getByRole("button", { name: "Task QA" }),
  );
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
