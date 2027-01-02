import { QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import {
  analyzePreview,
  modelsPreview,
  context,
  mount,
  preparedRevision,
  queryClient,
  setupTaskQaTest,
} from "./task-qa/test-setup";
import * as qa from "@/data/task-qa-client";
import { fetchBenchmarkLeaderboard, fetchLeaderboardGroupsSummary } from "@/data/custom-benchmark-leaderboard";
import { PromptsWorkspace } from "./prompts-workspace";
import { createPromptWorkspaceTestFixture, SKILL } from "./prompts-workspace.test-support";
import { evidenceGroups, evidencePreview } from "./task-qa/evidence-test-support";

let row: qa.QaSession;
let notify: Parameters<typeof qa.qaStream>[2];

setupTaskQaTest(() => row, (value) => { row = value; }, (value) => { notify = value; });

// Next supports Safari 16.4 and Chrome 111, which have no URLSearchParams.size.
it.each([true, false])("lists the benchmark's sessions with its query (URLSearchParams.size: %s)", /** Lists the benchmark's sessions with the query whether or not URLSearchParams.size exists. */ async (sized) => {
  const size = Object.getOwnPropertyDescriptor(URLSearchParams.prototype, "size")!;
  if (!sized) Reflect.deleteProperty(URLSearchParams.prototype, "size");
  try {
    const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
    vi.mocked(qa.qaRequest).mockImplementation(/** Answers the session list read and passes every other path to the shared mock. */ async (path, ...args) => (path.startsWith("/sessions?") ? { items: [row] } : previous(path, ...args)));
    mount("benchmark");
    await userEvent.setup().click(screen.getByRole("button", { name: "Task QA" }));
    await waitFor(() => expect(vi.mocked(qa.qaRequest).mock.calls.map(/** Names each path the mock received. */ ([path]) => path)).toContain("/sessions?benchmark_id=benchmark"));
  } finally {
    Object.defineProperty(URLSearchParams.prototype, "size", size);
  }
});

/** A completed Prompts save refreshes the mounted chat scope and refinement defaults. */
it("refreshes mounted Task QA selections after a successful Prompts view save", async () => {
  const fixture = createPromptWorkspaceTestFixture();
  fixture.reset();
  fixture.remember([SKILL], "benchmark");
  let releaseSave!: () => void;
  fixture.state.viewGate = new Promise<void>((resolve) => { releaseSave = resolve; });
  localStorage.setItem("ge.task-qa:admin:benchmark", "session");
  row = { ...row, turns: [], prompts_tab: true, context: { ...context, editable_paths: [SKILL] } };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    const selected = fixture.savedOpen("benchmark");
    if (path.startsWith("/sessions?")) return { items: [row] };
    if (path.endsWith("/evidence-groups")) return evidenceGroups({ groups: [], executions: [] });
    if (path === "/sessions/session") return { ...row, context: { ...row.context, editable_paths: selected } };
    if (path.endsWith("/refinement-targets")) return [{ key: "prompts", prompt_workspace: true,
      paths: [SKILL], default_paths: selected, label: "Prompts" }];
    return previous(path, ...args);
  });
  const user = userEvent.setup();
  try {
    mount("benchmark");
    await user.click(screen.getByRole("button", { name: "Task QA" }));
    await user.selectOptions(await screen.findByLabelText("Message action"), "refine");
    const controls = screen.getByRole("complementary", { name: "Task QA controls" });
    await waitFor(() => expect(within(controls).getByLabelText(SKILL)).toBeChecked());
    expect(within(controls).getByText("Prompt proposal access (1 files)")).toBeInTheDocument();
    expect(screen.getByText("1 files allow prompt proposals")).toBeInTheDocument();
    const workspace = render(<QueryClientProvider client={queryClient}>
      <PromptsWorkspace benchmarkId="benchmark" devUserId="admin" onLaunched={vi.fn()} />
    </QueryClientProvider>);
    await user.click(await within(workspace.container).findByRole("checkbox", { name: SKILL }));
    await waitFor(() => expect(fixture.state.calls.some((call) => call.url.endsWith("/prompts/view"))).toBe(true));
    expect(within(controls).getByLabelText(SKILL)).toBeChecked();
    await act(async () => { releaseSave(); });
    await waitFor(() => expect(fixture.savedOpen("benchmark")).toEqual([]));
    await waitFor(() => expect(within(controls).getByLabelText(SKILL)).not.toBeChecked());
    expect(within(controls).getByText("Prompt proposal access (0 files)")).toBeInTheDocument();
    expect(screen.getByText("0 files allow prompt proposals")).toBeInTheDocument();
  } finally {
    vi.unstubAllGlobals();
  }
});

/** A failed prompt read blocks messages until Retry fetches the current selection. */
it("recovers Send after retrying a failed current prompt selection", async () => {
  row = { ...row, turns: [], prompt_selection_error: "Workspace is temporarily unavailable" };
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  const input = await screen.findByRole("textbox", { name: "Message Task QA" });
  await user.type(input, "Review the current prompts");

  expect(screen.getByRole("alert")).toHaveTextContent("Could not load current prompt selection: Workspace is temporarily unavailable");
  expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
  const readsBeforeRetry = vi.mocked(qa.qaRequest).mock.calls.filter(([path]) => path === "/sessions/session").length;
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/messages"))).toBe(false);

  row = { ...row, prompt_selection_error: null };
  await user.click(screen.getByRole("button", { name: "Retry prompt selection" }));

  await waitFor(() => expect(screen.getByRole("button", { name: "Send" })).toBeEnabled());
  expect(vi.mocked(qa.qaRequest).mock.calls.filter(([path]) => path === "/sessions/session")).toHaveLength(readsBeforeRetry + 1);
  expect(screen.queryByRole("button", { name: "Retry prompt selection" })).not.toBeInTheDocument();
  expect(input).toHaveValue("Review the current prompts");
  await user.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith(
    "/sessions/session/messages", "POST", expect.objectContaining({ message: "Review the current prompts" }),
  ));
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
  await screen.findByText("Evidence");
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
  await screen.findByText("Evidence");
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
  await user.click(await screen.findByText("Export", { selector: "summary" }));
  expect(await screen.findByRole("link", { name: `NATIVE trace 1 (${label})` }))
    .toHaveAttribute("href", expect.stringContaining("/artifacts/0"));
  expect(screen.getByRole("link", { name: "Export conversation and evidence" }))
    .toHaveAttribute("href", expect.stringContaining("/task-qa/sessions/session/export"));
});

/** Mode changes reuse the visible composer and do not submit a chat turn. */
it("uses one composer for questions and refinement objectives", async () => {
  row = { ...row, turns: [] };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.endsWith("/refinement-targets")) return [{ key: "prompts", prompt_workspace: true,
      paths: ["review/SKILL.md"], default_paths: ["review/SKILL.md"], label: "Prompts" }];
    if (path.includes("/refinements?")) return [];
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
    if (path.includes("/refinements?")) return [];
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
    if (path.includes("/refinements?")) return [];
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
  await screen.findByText("Evidence");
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
  await screen.findByText("Evidence");
  await user.click(screen.getByRole("button", { name: "Apply selection" }));
  await screen.findByRole("alert");
  await waitFor(() => expect(queryClient.getQueryData<qa.QaSession>(["task-qa", "admin", "session"])?.context_revision).toBe(2));
  await screen.findByText("Evidence");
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
  await screen.findByText("Evidence");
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
  await screen.findByText("Evidence");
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
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.startsWith("/sessions?")) return { items: [row], next_offset: null };
    const inventory = {
      groups: [{ id: "comparison", name: "Code review", unavailable: false, choices: [0, 1] }],
      executions: ["model-a", "model-b"].map((model, index) => ({
        run_id: "run", job_id: "shared-job", task_id: "task", task_name: "Review",
        trial_id: `trial-${index}`, model, harness: "codex", version: "1", status: "succeeded",
        created_at: "2026-10-15T12:00:00Z",
      })),
    };
    if (path.endsWith("/evidence-groups")) return evidenceGroups(inventory);
    if (path.endsWith("/evidence-selection")) return evidencePreview(inventory, body);
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText("Evidence");
  await user.selectOptions(await screen.findByLabelText("Evidence group"), "comparison");
  await user.click(await screen.findByText("Models (2/2)"));
  await user.click(screen.getByLabelText("Evidence model model-b"));
  await waitFor(() => expect(screen.getByRole("button", { name: "Apply selection" })).toBeEnabled());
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
  await screen.findByText("Evidence");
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

it("seeds a fresh conversation with exact Analyze rows without sending a question", async () => {
  const preview = await analyzePreview();
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/analyze-context")) return preview;
    if (path.startsWith("/sessions?")) return { items: [row], next_offset: null };
    if (path.endsWith("/evidence-groups")) return evidenceGroups({ groups: [], executions: [] });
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
  expect(screen.getByText(/gpt-6-luna · high · 1 attempt/)).toBeInTheDocument();
  expect(screen.queryByText(/Baseline/)).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Start conversation" }));
  await screen.findByRole("textbox", { name: "Message Task QA" });
  const created = vi.mocked(qa.qaRequest).mock.calls.find(([path, method]) => path === "/sessions" && method === "POST")![2] as { context: qa.QaContext };
  expect(created.context.analyze_selection).toEqual(preview.analyze_selection);
  expect(created.context.trial_ids).toEqual(preview.trial_ids);
  expect(created.context).not.toHaveProperty("analyze_snapshot");
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/messages"))).toBe(false);
});

it("preserves an existing conversation until Update from Analyze explicitly applies the new selection", async () => {
  const preview = await analyzePreview();
  row = { ...row, turns: [] };
  localStorage.setItem("ge.task-qa:admin:benchmark", "session");
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.endsWith("/analyze-context")) return preview;
    if (path.startsWith("/sessions?")) return { items: [row], next_offset: null };
    if (path.endsWith("/evidence-groups")) return evidenceGroups({ groups: [], executions: [] });
    return previous(path, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText("Evidence");
  await screen.findByRole("button", { name: "Update from Analyze" });
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([, method]) => method === "PUT")).toBe(false);
  expect(row.context).toEqual(context);
  await user.click(screen.getByRole("button", { name: "Update from Analyze" }));
  await waitFor(() => expect(row.context.analyze_selection).toEqual(preview.analyze_selection));
  expect(row.context.trial_ids).toEqual(preview.trial_ids);

});


it.each(["group", "rows", "partition"])("blocks new conversations when the active %s no longer matches resolved Analyze evidence", async (changed) => {
  await analyzePreview();
  if (changed === "group") localStorage.setItem("ge.leaderboard-group:admin:benchmark", JSON.stringify(["different-group", null]));
  else if (changed === "partition") localStorage.setItem("ge.leaderboard-group:admin:benchmark", JSON.stringify(["comparison", "different-partition"]));
  else window.history.replaceState(null, "", "/?compare=row:unresolved");
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => path.startsWith("/sessions?") ? { items: [], next_offset: null } : previous(path, ...args));
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText("Open Analyze to resolve the selected rows for the active leaderboard group.");
  expect(screen.getByRole("button", { name: "Start conversation" })).toBeDisabled();
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/analyze-context"))).toBe(false);
});


it("treats server-reordered Analyze selector keys as the same retained selection", async () => {
  const preview = await analyzePreview();
  const selected = preview.analyze_selection!;
  const reordered: qa.QaAnalyzeSelection = { analysis_ids: selected.analysis_ids, evidence_digest: selected.evidence_digest, grouping: selected.grouping, candidate_ids: selected.candidate_ids, revision: selected.revision, partition_id: selected.partition_id, group_id: selected.group_id };
  row = { ...row, turns: [], context: { ...preview, analyze_selection: reordered } };
  localStorage.setItem("ge.task-qa:admin:benchmark", "session");
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path.endsWith("/analyze-context")) return preview;
    if (path.startsWith("/sessions?")) return { items: [row], next_offset: null };
    if (path.endsWith("/evidence-groups")) return evidenceGroups({ groups: [], executions: [] });
    return previous(path, ...args);
  });
  const user = userEvent.setup();
  mount("benchmark");
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText("Evidence");
  await waitFor(() => expect(queryClient.getQueryCache().findAll({ queryKey: ["task-qa-analyze-context"] })[0]?.state.status).toBe("success"));
  expect(screen.getByText(/gpt-6-luna · high · 1 attempt/)).toBeInTheDocument();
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
  await screen.findByText("Open Analyze to resolve the selected rows for the active leaderboard group.");
  expect(screen.getByRole("button", { name: "Start conversation" })).toBeDisabled();
});


it("blocks stale Analyze evidence after the default partition changes", async () => {
  await analyzePreview();
  vi.mocked(fetchBenchmarkLeaderboard).mockResolvedValueOnce({ partition_id: "new-default" } as Awaited<ReturnType<typeof fetchBenchmarkLeaderboard>>);
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => path.startsWith("/sessions?") ? { items: [], next_offset: null } : previous(path, ...args));
  mount("benchmark");
  await userEvent.setup().click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText("Open Analyze to resolve the selected rows for the active leaderboard group.");
  expect(screen.getByRole("button", { name: "Start conversation" })).toBeDisabled();
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/analyze-context"))).toBe(false);
});


it("waits for the canonical default partition before previewing ordered rows", async () => {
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


it("keeps a Model groups handoff available whatever compare and baseline say, and reads no Standard group", async () => {
  const preview = await modelsPreview();
  window.history.replaceState(null, "", "/?compare=row:unrelated&baseline=row:other");
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => path.endsWith("/analyze-context") ? preview : path.startsWith("/sessions?") ? { items: [], next_offset: null } : previous(path, ...args));
  mount("benchmark");
  await userEvent.setup().click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText("Model groups", { selector: "strong" });
  expect(screen.getByText(/Early window/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Start conversation" })).toBeEnabled();
  expect(fetchBenchmarkLeaderboard).not.toHaveBeenCalled();
});

/** A handoff saved under one grouping is not used once the shared grouping is the other one. */
it.each([["models", "standard", "Open Analyze to resolve the selected rows for the active leaderboard group."],
  ["standard", "models", "Open Analyze to resolve the selected model groups."]])("blocks a %s handoff once the grouping is %s", async (saved, active, message) => {
  if (saved === "models") await modelsPreview(); else await analyzePreview();
  localStorage.setItem("ge.leaderboard-grouping:admin:custom:benchmark", active);
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => path.startsWith("/sessions?") ? { items: [], next_offset: null } : previous(path, ...args));
  mount("benchmark");
  await userEvent.setup().click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText(message);
  expect(screen.getByRole("button", { name: "Start conversation" })).toBeDisabled();
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/analyze-context"))).toBe(false);
});

/** Analyze shows Standard rows while Model groups has no usable group, so that handoff stands under Model groups. */
it("keeps a Standard handoff Analyze saved as its fallback while Model groups is the grouping", async () => {
  const preview = await analyzePreview("models");
  localStorage.setItem("ge.leaderboard-grouping:admin:custom:benchmark", "models");
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => path.endsWith("/analyze-context") ? preview : path.startsWith("/sessions?") ? { items: [], next_offset: null } : previous(path, ...args));
  mount("benchmark");
  await userEvent.setup().click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText("Shared comparison", { selector: "strong" });
  expect(screen.queryByText(/Open Analyze to resolve/)).not.toBeInTheDocument();
  const posted = vi.mocked(qa.qaRequest).mock.calls.find(([path]) => path.endsWith("/analyze-context"))![2];
  expect(posted).not.toHaveProperty("preference");
});

it("blocks a Model groups handoff once the Analyze lineup names other groups", async () => {
  await modelsPreview();
  window.history.replaceState(null, "", "/?model_lineup=group:late");
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => path.startsWith("/sessions?") ? { items: [], next_offset: null } : previous(path, ...args));
  mount("benchmark");
  await userEvent.setup().click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByText("Open Analyze to resolve the selected model groups.");
  expect(screen.getByRole("button", { name: "Start conversation" })).toBeDisabled();
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/analyze-context"))).toBe(false);
});

/** Floating drawer aligns under the mobile bar, closes on Escape, and restores trigger focus. */
it("positions the floating drawer under the mobile bar, dismisses on Escape, and restores focus to the trigger", async () => {
  const user = userEvent.setup();
  mount();
  const trigger = screen.getByRole("button", { name: "Task QA" });
  expect(trigger).toHaveClass("rounded-full");
  await user.click(trigger);

  const dialog = await screen.findByRole("dialog", { name: "Task QA" });
  expect(dialog).toHaveClass("top-12", "md:top-0");
  expect(dialog).not.toHaveClass("top-14");

  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog", { name: "Task QA" })).not.toBeInTheDocument();
  expect(trigger).toHaveFocus();

  await user.click(trigger);
  await screen.findByRole("dialog", { name: "Task QA" });
  await user.click(screen.getByRole("button", { name: "Close Task QA" }));
  expect(screen.queryByRole("dialog", { name: "Task QA" })).not.toBeInTheDocument();
  expect(trigger).toHaveFocus();
});

/** Floating width slider lives in a popover outside the header and handles Escape first. */
it("keeps the Panel width range slider out of the floating header and adjusts width from its popover", async () => {
  const user = userEvent.setup();
  mount();
  const trigger = screen.getByRole("button", { name: "Task QA" });
  await user.click(trigger);

  const dialog = await screen.findByRole("dialog", { name: "Task QA" });
  const header = dialog.querySelector("header")!;
  expect(header.querySelector('input[type="range"]')).toBeNull();

  await user.click(within(header).getByRole("button", { name: "Width" }));
  const slider = await screen.findByLabelText("Panel width");
  expect(header.contains(slider)).toBe(false);
  fireEvent.change(slider, { target: { value: "680" } });
  expect(dialog.style.width).toBe("min(680px, 100vw)");

  await user.keyboard("{Escape}");
  await waitFor(() => expect(screen.queryByLabelText("Panel width")).not.toBeInTheDocument());
  await waitFor(() => expect(within(header).getByRole("button", { name: "Width" })).toHaveFocus());
  expect(screen.getByRole("dialog", { name: "Task QA" })).toBeInTheDocument();

  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog", { name: "Task QA" })).not.toBeInTheDocument();
  expect(trigger).toHaveFocus();
});

/** Escape preserves active composer drafts and closes open Export menus before closing the drawer. */
it("keeps the floating drawer open on Escape from the composer and closes an open Export menu first", async () => {
  row = { ...row, turns: [] };
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await screen.findByRole("dialog", { name: "Task QA" });

  const input = await screen.findByRole("textbox", { name: "Message Task QA" });
  await user.type(input, "Unsent draft");
  await user.keyboard("{Escape}");
  expect(screen.getByRole("dialog", { name: "Task QA" })).toBeInTheDocument();
  expect(input).toHaveValue("Unsent draft");

  const exportSummary = screen.getByText("Export", { selector: "summary" });
  await user.click(exportSummary);
  const exportLink = await screen.findByRole("link", { name: /^Export conversation/ });
  exportLink.focus();
  await user.keyboard("{Escape}");
  expect(exportSummary.closest("details")?.open).toBe(false);
  expect(exportSummary).toHaveFocus();
  expect(screen.getByRole("dialog", { name: "Task QA" })).toBeInTheDocument();
});

/** Shift+Tab from a fresh drawer stays inside it, off the covered trigger, so Escape still dismisses. */
it("keeps Tab inside the floating drawer and off its covered trigger until Escape closes it", async () => {
  const user = userEvent.setup();
  mount();
  const trigger = screen.getByRole("button", { name: "Task QA" });
  await user.click(trigger);
  const dialog = await screen.findByRole("dialog", { name: "Task QA" });
  await screen.findByRole("textbox", { name: "Message Task QA" });
  expect(dialog).toHaveFocus();

  await user.tab({ shift: true });
  expect(dialog).toContainElement(document.activeElement as HTMLElement);
  expect(dialog).not.toHaveFocus();
  await user.tab();
  expect(within(dialog).getByRole("button", { name: "Width" })).toHaveFocus();

  // A click on the page beside the drawer can leave focus outside it, where the trigger is still covered.
  expect(trigger).toHaveAttribute("tabindex", "-1");
  await user.tab({ shift: true });
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog", { name: "Task QA" })).not.toBeInTheDocument();
  expect(trigger).toHaveFocus();
  expect(trigger).not.toHaveAttribute("tabindex");
});

/** The portalled Width popover keeps its own Tab order; the drawer's wrap must not pull focus out of it. */
it("leaves Shift+Tab to the open Width popover and lets Escape close only the popover", async () => {
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  const dialog = await screen.findByRole("dialog", { name: "Task QA" });
  await user.click(within(dialog).getByRole("button", { name: "Width" }));
  const slider = await screen.findByLabelText("Panel width");
  slider.focus();

  await user.tab({ shift: true });
  expect(screen.getByRole("dialog", { name: "Panel width settings" })).toContainElement(document.activeElement as HTMLElement);
  await user.keyboard("{Escape}");
  await waitFor(() => expect(screen.queryByLabelText("Panel width")).not.toBeInTheDocument());
  expect(screen.getByRole("dialog", { name: "Task QA" })).toBeInTheDocument();
});

/** Shift+Tab inside an open disclosure or from the composer moves normally, and Escape keeps its first step. */
it("keeps disclosure and composer Escape rules after Shift+Tab in the floating drawer", async () => {
  row = { ...row, turns: [] };
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  const dialog = await screen.findByRole("dialog", { name: "Task QA" });
  const input = await screen.findByRole("textbox", { name: "Message Task QA" });

  const summary = screen.getByText("Export", { selector: "summary" });
  await user.click(summary);
  (await screen.findByRole("link", { name: /^Export conversation/ })).focus();
  await user.tab({ shift: true });
  expect(summary).toHaveFocus();
  await user.keyboard("{Escape}");
  expect(summary.closest("details")?.open).toBe(false);
  expect(dialog).toBeInTheDocument();

  await user.type(input, "Unsent draft");
  await user.tab({ shift: true });
  expect(input).not.toHaveFocus();
  expect(dialog).toContainElement(document.activeElement as HTMLElement);
  await user.tab();
  expect(input).toHaveFocus();
  await user.keyboard("{Escape}");
  expect(dialog).toBeInTheDocument();
  expect(input).toHaveValue("Unsent draft");
});

/** Retry buttons in workspace and conversation use the shared pill Button primitive. */
it("uses shared Button styling on benchmark-task retry and prompt-selection retry actions", async () => {
  localStorage.setItem("ge.task-qa:admin:benchmark", "session");
  row = { ...row, turns: [], prompt_selection_error: "Workspace unavailable" };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) =>
    path.startsWith("/sessions?") ? { items: [row], next_offset: null } : previous(path, ...args),
  );
  const user = userEvent.setup();
  mount("benchmark", [], { availableTasksError: "List failed", onRetryAvailableTasks: vi.fn() });
  await user.click(screen.getByRole("button", { name: "Task QA" }));

  const retryTasks = await screen.findByRole("button", { name: "Retry benchmark tasks" });
  const retryPrompt = await screen.findByRole("button", { name: "Retry prompt selection" });
  expect(retryTasks).toHaveClass("rounded-full");
  expect(retryPrompt).toHaveClass("rounded-full");
});
