import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import * as qa from "@/data/task-qa-client";
import type { QaContext, QaSession } from "@/data/task-qa-client";
import { Conversation, useConversationLayout } from "./conversation";

vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({ identity: { userId: "admin" }, capabilities: { isAdmin: true } }),
}));
vi.mock("@/data/task-qa-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/task-qa-client")>(),
  qaRequest: vi.fn(),
  qaStream: vi.fn(),
}));

const context: QaContext = {
  task_ids: ["task"],
  group_ids: [],
  job_ids: [],
  analysis_ids: [],
  editable_paths: [],
};
let row: QaSession;
let resizeLayout!: ResizeObserverCallback;

/** Own the layout state the workspace keeps across conversations. */
function Harness({ objective, sessionId }: { objective?: string; sessionId: string }) {
  const layout = useConversationLayout();
  return (
    <Conversation
      sessionId={sessionId}
      taskIds={["task"]}
      availableTasks={[{ id: "unrunnable", title: "Broken runtime task" }]}
      layout={layout}
      objective={objective}
    />
  );
}

/** Render the conversation with its saved session and a single available task. */
function mount(objective?: string, sessionId = "session") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return {
    ...render(
      <QueryClientProvider client={client}>
        <Harness objective={objective} sessionId={sessionId} />
      </QueryClientProvider>,
    ),
    client,
  };
}

/** Capture only the observer attached to the conversation layout element. */
function observeLayoutWidth() {
  /** Expose width notifications without observing browser layout in jsdom. */
  class LayoutResizeObserver {
    private callback: ResizeObserverCallback;
    /** Retain the callback supplied by the conversation. */
    constructor(callback: ResizeObserverCallback) { this.callback = callback; }
    /** Capture the layout observer while ignoring child observers. */
    observe(element: HTMLElement) {
      if (element.hasAttribute("data-task-qa-layout")) resizeLayout = this.callback;
    }
    /** No browser subscription needs cleanup in this test double. */
    disconnect() {}
  }
  vi.stubGlobal("ResizeObserver", LayoutResizeObserver);
}

beforeEach(() => {
  // The transcript viewport scrolls to new content; jsdom has no scrollTo.
  Object.defineProperty(HTMLElement.prototype, "scrollTo", { value: vi.fn(), configurable: true });
  row = {
    session_id: "session",
    title: "Question",
    context,
    context_revision: 1,
    status: "idle",
    model: "codex",
    error: null,
    turns: [],
    proposals: [],
    cursor: 3,
    artifacts: [],
  };
  vi.mocked(qa.qaRequest).mockReset().mockImplementation(async (path, method, body) => {
    if (path === "/sessions/session") return row;
    if (path.endsWith("/prompts")) return [];
    if (path.includes("/refinements?")) return [];
    if (path.includes("/task-runs")) return { items: [], next_offset: null };
    if (method === "PUT") {
      row = { ...row, context: (body as { context: QaContext }).context, context_revision: 2 };
      return row;
    }
    return row;
  });
  vi.mocked(qa.qaStream).mockReset().mockImplementation((_id, _cursor, _onEvent, onConnection) => {
    onConnection(true);
    return vi.fn();
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

/** Pending history cannot present a numeric prompt permission count as saved state. */
it.each([{ paths: [] }, { paths: ["review/SKILL.md"] }])("waits for saved prompt permissions before showing their count ($paths)", async ({ paths }) => {
  row = { ...row, context: { ...context, editable_paths: paths } };
  let finish!: (session: QaSession) => void;
  const pending = new Promise<QaSession>((resolve) => { finish = resolve; });
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation((path, ...args) =>
    path === "/sessions/session" ? pending : previous(path, ...args));
  mount();
  const summary = screen.getByRole("region", { name: "Attached evidence" });
  try {
    expect(within(summary).getByText("Loading saved prompt selection…")).toBeInTheDocument();
    expect(within(summary).queryByText(/files allow prompt proposals/)).not.toBeInTheDocument();
  } finally { await act(async () => { finish(row); }); }
  await waitFor(() => expect(within(summary).getByText(`${paths.length} files allow prompt proposals`)).toBeInTheDocument());
});

/** Successful context writes advance the picker key before the next evidence-only Apply. */
it("keeps an applied collection narrowing through the next task evidence Apply", async () => {
  row = { ...row, context: { ...context, editable_paths: ["review/SKILL.md"] } };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/prompts")) return [{ path: "review/SKILL.md" }];
    if (path.endsWith("/context") && method === "PUT") {
      const requested = (body as { context: QaContext }).context;
      row = { ...row, context_revision: row.context_revision + 1, context: requested };
      return row;
    }
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(await screen.findByText("Prompt proposal access (1 files)"));
  await user.click(screen.getByLabelText("review/SKILL.md"));
  await user.click(screen.getByRole("button", { name: "Apply selection" }));
  await screen.findByText("Prompt proposal access (0 files)");
  await user.click(screen.getByText("Tasks (1 selected)"));
  await user.click(screen.getByLabelText("Broken runtime task"));
  await user.click(screen.getByRole("button", { name: "Apply selection" }));
  await screen.findByText("0 runs · 2 tasks · 0 reports");
  const saves = vi.mocked(qa.qaRequest).mock.calls.filter(([path, method]) => path.endsWith("/context") && method === "PUT");
  expect(saves).toHaveLength(2);
  expect(saves[1][2]).toMatchObject({ expected_revision: 2, context: { editable_paths: [] } });
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

/** Hiding selection preserves local choices while the chat keeps the saved evidence scope. */
it("hides selectors without changing evidence or losing draft choices", async () => {
  const user = userEvent.setup();
  mount();
  await screen.findByText("Tasks (1 selected)");
  const summary = await screen.findByRole("region", { name: "Attached evidence" });
  const input = screen.getByRole("textbox", { name: "Message Task QA" });
  await user.click(screen.getByText("Tasks (1 selected)"));
  await user.click(screen.getByLabelText("Broken runtime task"));
  expect(within(summary).getByText("0 runs · 1 task · 0 reports")).toBeInTheDocument();
  await user.type(input, "Keep this question");
  await user.click(screen.getByRole("button", { name: "Hide selectors" }));
  const edit = screen.getByRole("button", { name: "Show selection" });
  expect(edit).toHaveFocus();
  expect(edit).toHaveAttribute("aria-expanded", "false");
  // With the rail hidden, the saved counts stay beside the control that reopens it.
  expect(within(screen.getByRole("region", { name: "Attached evidence" })).getByText("0 runs · 1 task · 0 reports")).toBeInTheDocument();
  expect(screen.queryByRole("complementary", { name: "Task QA controls" })).not.toBeInTheDocument();
  expect(input).toHaveValue("Keep this question");
  expect(screen.getByRole("button", { name: "Send" })).toBeEnabled();
  expect(vi.mocked(qa.qaRequest).mock.calls.filter(([, method]) => method === "PUT")).toHaveLength(0);
  await user.click(edit);
  expect(screen.getByLabelText("Broken runtime task")).toBeChecked();
  await user.click(screen.getByRole("button", { name: "Apply selection" }));
  await waitFor(() => expect(within(screen.getByRole("region", { name: "Attached evidence" })).getByText("0 runs · 2 tasks · 0 reports")).toBeInTheDocument());
});

/** Format singular and plural model counts from either saved evidence source. */
it.each([
  { source: "Analyze snapshot", count: 1 },
  { source: "Analyze snapshot", count: 2 },
  { source: "saved model keys", count: 1 },
  { source: "saved model keys", count: 2 },
])("formats $count selected model rows from $source", async ({ source, count }) => {
  const rows = Array.from({ length: count }, (_, index) => ({
    id: `row-${index}`,
    configuration: {
      model_name: "gpt-6-luna",
      model_provider: "openai",
      reasoning_effort: null,
      harness: "codex",
      harness_version: "1",
    },
    run_ids: [],
    trial_ids: [],
  }));
  row.context = source === "Analyze snapshot"
    ? { ...context, analyze_snapshot: { group_name: "Group", rows } }
    : {
        ...context,
        evidence_filter: {
          comparison_id: "comparison",
          model: "gpt-6-luna",
          harness: "codex",
          version: "1",
          run_id: "run",
          model_keys: rows.map(({ id }) => id),
        },
      };

  mount();
  await screen.findByText("Tasks (1 selected)");
  const summary = await screen.findByRole("region", { name: "Attached evidence" });
  expect(within(summary).getByText(`0 runs · 1 task · 0 reports · ${count} model row${count === 1 ? "" : "s"}`)).toBeInTheDocument();
});

/** Panel width collapses selection independently of the viewport or composer state. */
it("collapses narrow selectors and keeps the composer available after reopening them", async () => {
  observeLayoutWidth();
  const { container } = mount();
  await screen.findByText("Tasks (1 selected)");
  act(() => resizeLayout([{ contentRect: { width: 480 } } as ResizeObserverEntry], {} as ResizeObserver));
  expect(container.querySelector('[data-compact="true"]')).toBeInTheDocument();
  const edit = screen.getByRole("button", { name: "Show selection" });
  expect(edit).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByRole("complementary", { name: "Task QA controls" })).not.toBeInTheDocument();
  expect(screen.getAllByRole("textbox")).toHaveLength(1);
  const user = userEvent.setup();
  await user.click(edit);
  expect(screen.getByRole("complementary", { name: "Task QA controls" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Hide selectors" })).toHaveFocus();
  expect(screen.getByLabelText("Message action")).toHaveValue("question");
  const input = screen.getByRole("textbox", { name: "Message Task QA" });
  await user.type(input, "Keep the composer available");
  act(() => resizeLayout([{ contentRect: { width: 390 } } as ResizeObserverEntry], {} as ResizeObserver));
  expect(screen.getByRole("textbox", { name: "Message Task QA" })).toBe(input);
  expect(input).toBeVisible();
  expect(input).toHaveValue("Keep the composer available");
  expect(screen.getByRole("button", { name: "Send" })).toBeEnabled();
  await user.click(screen.getByRole("button", { name: "Hide selectors" }));
  expect(screen.getByRole("button", { name: "Show selection" })).toHaveFocus();
  expect(vi.mocked(qa.qaRequest).mock.calls.filter(([, method]) => method === "PUT")).toHaveLength(0);
});

/** Automatic collapse returns rail focus to its trigger without interrupting the composer. */
it.each(["selectors", "composer"])("preserves usable focus when resizing with focus in %s", async (focused) => {
  observeLayoutWidth();
  mount();
  await screen.findByText("Tasks (1 selected)");
  const user = userEvent.setup();
  const input = screen.getByRole("textbox", { name: "Message Task QA" });
  await user.click(focused === "selectors"
    ? screen.getByRole("button", { name: "Use selected tasks" })
    : input);
  act(() => resizeLayout([{ contentRect: { width: 480 } } as ResizeObserverEntry], {} as ResizeObserver));
  expect(screen.queryByRole("complementary", { name: "Task QA controls" })).not.toBeInTheDocument();
  expect(focused === "selectors"
    ? screen.getByRole("button", { name: "Show selection" })
    : input).toHaveFocus();
});

/** The rail width stays bounded and preserves chat drafts while selectors are hidden. */
it("resizes selectors with the keyboard and retains their width across hide and show", async () => {
  observeLayoutWidth();
  mount();
  await screen.findByText("Tasks (1 selected)");
  act(() => resizeLayout([{ contentRect: { width: 1000 } } as ResizeObserverEntry], {} as ResizeObserver));
  const divider = screen.getByRole("separator", { name: "Selection panel width" });
  const panel = document.getElementById(divider.getAttribute("aria-controls")!)!;
  expect(divider).toHaveAttribute("aria-orientation", "vertical");
  expect(divider).toHaveAttribute("aria-valuenow", "304");
  fireEvent.keyDown(divider, { key: "ArrowRight" });
  expect(panel).toHaveStyle({ flexBasis: "328px" });
  fireEvent.keyDown(divider, { key: "Home" });
  fireEvent.keyDown(divider, { key: "ArrowLeft" });
  expect(divider).toHaveAttribute("aria-valuenow", "240");
  fireEvent.keyDown(divider, { key: "End" });
  fireEvent.keyDown(divider, { key: "ArrowRight" });
  expect(divider).toHaveAttribute("aria-valuenow", "512");
  const user = userEvent.setup();
  const input = screen.getByRole("textbox", { name: "Message Task QA" });
  await user.type(input, "Keep my question");
  await user.click(screen.getByRole("button", { name: "Hide selectors" }));
  expect(screen.queryByRole("separator")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Show selection" }));
  expect(screen.getByRole("separator")).toHaveAttribute("aria-valuenow", "512");
  expect(input).toHaveValue("Keep my question");
  expect(vi.mocked(qa.qaRequest).mock.calls.filter(([, method]) => method === "PUT")).toHaveLength(0);
});

/** Resizing the workspace reserves chat width and removes the desktop divider on compact panels. */
it("clamps the rail to available space and returns divider focus when compact", async () => {
  observeLayoutWidth();
  mount();
  await screen.findByText("Tasks (1 selected)");
  act(() => resizeLayout([{ contentRect: { width: 1000 } } as ResizeObserverEntry], {} as ResizeObserver));
  const divider = screen.getByRole("separator", { name: "Selection panel width" });
  fireEvent.keyDown(divider, { key: "End" });
  act(() => resizeLayout([{ contentRect: { width: 800 } } as ResizeObserverEntry], {} as ResizeObserver));
  expect(divider).toHaveAttribute("aria-valuemax", "428");
  expect(divider).toHaveAttribute("aria-valuenow", "428");
  act(() => divider.focus());
  act(() => resizeLayout([{ contentRect: { width: 480 } } as ResizeObserverEntry], {} as ResizeObserver));
  expect(screen.queryByRole("separator")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Show selection" })).toHaveFocus();
  await userEvent.setup().click(screen.getByRole("button", { name: "Show selection" }));
  expect(screen.getByRole("complementary", { name: "Task QA controls" })).toBeVisible();
  expect(screen.queryByRole("separator")).not.toBeInTheDocument();
});

/** Captured pointer drags adjust only the rail until release or cancellation. */
it("drags selectors with pointer capture and stops on release or cancellation", async () => {
  /** Preserve the pointer identity and coordinates used by captured browser drags. */
  class TestPointerEvent extends MouseEvent {
    pointerId: number;
    /** Initialize each event with a stable pointer identity. */
    constructor(type: string, init: PointerEventInit = {}) {
      super(type, init);
      this.pointerId = init.pointerId ?? 1;
    }
  }
  vi.stubGlobal("PointerEvent", TestPointerEvent);
  observeLayoutWidth();
  mount();
  await screen.findByText("Tasks (1 selected)");
  act(() => resizeLayout([{ contentRect: { width: 1000 } } as ResizeObserverEntry], {} as ResizeObserver));
  const divider = screen.getByRole("separator", { name: "Selection panel width" });
  divider.setPointerCapture = vi.fn();
  divider.releasePointerCapture = vi.fn();
  fireEvent.pointerDown(divider, { button: 0, clientX: 304 });
  fireEvent.pointerMove(divider, { clientX: 420 });
  expect(divider).toHaveAttribute("aria-valuenow", "420");
  expect(divider.setPointerCapture).toHaveBeenCalledWith(1);
  fireEvent.pointerUp(divider);
  fireEvent.pointerMove(divider, { clientX: 500 });
  expect(divider).toHaveAttribute("aria-valuenow", "420");
  fireEvent.pointerDown(divider, { button: 0, clientX: 420 });
  fireEvent.pointerMove(divider, { clientX: 100 });
  expect(divider).toHaveAttribute("aria-valuenow", "240");
  fireEvent.pointerCancel(divider);
  fireEvent.pointerMove(divider, { clientX: 500 });
  expect(divider).toHaveAttribute("aria-valuenow", "240");
});

/** A completed turn as the session history returns it. */
function savedTurn(id: string, created_at: string, status = "completed") {
  return { turn_id: id, request_id: id, message: `Question ${id}`, answer: `Answer ${id}`, status, context_revision: 1,
    context: { ...context, intent: "refine" as const }, usage: {}, evidence: [{ path: `trials/${id}.json` }], feedback: null, created_at };
}

/** Coming back to a started conversation must not offer its first message again. */
it("leaves the composer empty when the conversation already has a turn", async () => {
  row = { ...row, turns: [savedTurn("t1", "2026-11-01T12:00:00Z")] };
  mount("Ask first");
  await screen.findByText("Answer t1");
  expect(screen.getByRole("textbox", { name: "Message Task QA" })).toHaveValue("");
});

/** The id is read back from browser storage, so it must not change where a download link points. */
it("keeps the conversation id inside its own part of the export links", async () => {
  row = { ...row, artifacts: [{ path: "native.jsonl", format: "native", atif_status: "failed" }] };
  mount(undefined, "../x?y#z");
  await userEvent.setup().click(await screen.findByText("Export", { selector: "summary" }));
  expect(await screen.findByRole("link", { name: /^NATIVE trace 1/ }))
    .toHaveAttribute("href", expect.stringMatching(/\/task-qa\/sessions\/\.\.%2Fx%3Fy%23z\/artifacts\/0$/));
  expect(screen.getByRole("link", { name: /^Export conversation/ }))
    .toHaveAttribute("href", expect.stringMatching(/\/task-qa\/sessions\/\.\.%2Fx%3Fy%23z\/export$/));
});

/** Stop replaces Send only while a turn is queued or running. */
it.each(["completed", "running"])("shows Send or Stop for a %s turn, never both", async (status) => {
  row = { ...row, turns: [savedTurn("t1", "2026-10-30T14:00:00Z", status)] };
  mount();
  await screen.findByText("Question t1");
  expect(screen.queryByRole("button", { name: "Send" }) !== null).toBe(status === "completed");
  expect(screen.queryByRole("button", { name: "Stop" }) !== null).toBe(status === "running");
});

/** The status names the stream's real state instead of claiming a reconnect on first load. */
it("says Connecting before the first stream opens and Reconnecting only after it drops", async () => {
  let connect!: (open: boolean) => void;
  vi.mocked(qa.qaStream).mockImplementation((_id, _cursor, _onEvent, onConnection) => {
    connect = onConnection;
    return vi.fn();
  });
  mount();
  expect(screen.queryByText(/Connecting…|Reconnecting…/)).not.toBeInTheDocument();
  expect(await screen.findByText("Connecting…")).toBeInTheDocument();
  act(() => connect(true));
  expect(screen.getByText("codex · ready")).toBeInTheDocument();
  act(() => connect(false));
  expect(screen.getByText("Reconnecting…")).toBeInTheDocument();
});

/** Tool activity reads as plain progress, never a runtime's internal event name. */
it("describes tool activity in words", async () => {
  let emit!: Parameters<typeof qa.qaStream>[2];
  vi.mocked(qa.qaStream).mockImplementation((_id, _cursor, onEvent) => {
    emit = onEvent;
    return vi.fn();
  });
  row = { ...row, cursor: 0, turns: [savedTurn("t1", "2026-10-30T14:00:00Z", "running")] };
  mount();
  await screen.findByText("Question t1");
  await waitFor(() => expect(emit).toBeDefined());
  act(() => emit({ sequence: 1, turn_id: "t1", kind: "activity", payload: { type: "dynamicToolCall", status: "completed" } }));
  expect(screen.queryByText(/dynamicToolCall/)).not.toBeInTheDocument();
  expect(screen.getAllByText("Reading selected evidence…").length).toBeGreaterThan(0);
});

/** A run's progress reaches an open conversation as an event, with no timer behind it. */
it("re-reads the refinement list when the stream announces a revision", async () => {
  let emit!: Parameters<typeof qa.qaStream>[2];
  vi.mocked(qa.qaStream).mockImplementation((_id, _cursor, onEvent) => {
    emit = onEvent;
    return vi.fn();
  });
  /** How many times the page has read the refinement list. */
  const reads = () => vi.mocked(qa.qaRequest).mock.calls.filter(([path]) => path.includes("/refinements?")).length;
  row = { ...row, cursor: 0, turns: [savedTurn("t1", "2026-10-30T14:00:00Z")] };
  mount();
  await screen.findByText("Question t1");
  await waitFor(() => expect(emit).toBeDefined());
  await waitFor(() => expect(reads()).toBeGreaterThan(0));
  const before = reads();
  act(() => emit({ sequence: 1, turn_id: null, kind: "refinement", payload: { refinement_id: "revision" } }));
  await waitFor(() => expect(reads()).toBe(before + 1));
});

/** A slow history read shows progress instead of an empty sheet of paper. */
it("says the conversation is loading until its history arrives", async () => {
  let finish!: () => void;
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path === "/sessions/session") await new Promise<void>((resolve) => { finish = resolve; });
    return previous(path, ...args);
  });
  mount();
  expect(await screen.findByText("Loading conversation…")).toBeInTheDocument();
  act(() => finish());
  await waitFor(() => expect(screen.queryByText("Loading conversation…")).not.toBeInTheDocument());
});

/** Revision cards sit between the turns they followed, and each turn keeps its own sources. */
it("renders proposals inline in time order with each turn's sources collapsed under it", async () => {
  row = { ...row, turns: [savedTurn("t1", "2026-10-30T14:00:00Z"), savedTurn("t2", "2026-10-30T14:10:00Z")] };
  /** A prepared revision as the refinement list returns it. */
  const revision = (id: string, objective: string, created_at: string) => ({ refinement_id: id, objective, status: "prepared",
    target: { key: "prompts", benchmark_id: "benchmark", request: { prompt_workspace: true }, paths: ["review/SKILL.md"] },
    candidate: {}, feedback: [], proposal_id: null, execution_status: null, error: null,
    discussion: { turn_ids: ["t1"], omitted_turns: 0, omitted_bytes: 0 }, created_at });
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => path.includes("/refinements?")
    ? [revision("newer", "Second proposal", "2026-10-30T14:12:00+00:00"), revision("older", "First proposal", "2026-10-30T14:05:00+00:00")]
    : previous(path, ...args));
  mount();
  const current = await screen.findByRole("region", { name: "Current proposal" });
  const earlier = screen.getByRole("region", { name: "Earlier proposal" });
  expect(current).toHaveTextContent("Second proposal");
  expect(earlier).toHaveTextContent("First proposal");
  const [first, second] = ["Answer t1", "Answer t2"].map((text) => screen.getByText(text));
  /** Whether *a* comes before *b* in document order. */
  const before = (a: Node, b: Node) => Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
  expect(before(first, earlier) && before(earlier, second) && before(second, current)).toBe(true);
  const sources = screen.getAllByText(/^Sources · 1$/).map((summary) => summary.closest("details")!);
  expect(sources).toHaveLength(2);
  expect(sources.every((details) => !details.open)).toBe(true);
  expect(before(first, sources[0]) && before(sources[0], second)).toBe(true);
});

it("does not label a plugin conversation as Task QA", /** Distinguish plugin chats from the default Task QA context. */ async () => {
  row = { ...row, plugin: "benchmark-builder", plugin_title: "Benchmark builder", evidence: false };
  const view = mount();
  await waitFor(/** Wait until the saved plugin identity is loaded. */ () => expect(view.container.querySelector("[data-task-qa-layout]")).not.toHaveAttribute("data-docs-target"));
});

/** Opening a builder chat asks once for its runtime; a later event does not ask again. */
it("starts a builder chat once when it opens", async () => {
  row = { ...row, plugin: "benchmark-builder", plugin_title: "Benchmark builder", evidence: false, status: "idle" };
  let emit!: Parameters<typeof qa.qaStream>[2];
  vi.mocked(qa.qaStream).mockImplementation((_id, _cursor, onEvent, onConnection) => {
    emit = onEvent;
    onConnection?.(true);
    return vi.fn();
  });
  mount();
  await screen.findByRole("textbox", { name: "Message Benchmark builder" });
  const opens = () => vi.mocked(qa.qaRequest).mock.calls.filter(
    ([path, method]) => path === "/sessions/session/open" && method === "POST",
  );
  const reads = () => vi.mocked(qa.qaRequest).mock.calls.filter(
    ([path, method]) => path === "/sessions/session" && method === "GET",
  ).length;
  await waitFor(() => expect(opens()).toHaveLength(1));
  const before = reads();
  act(() => emit({ sequence: 4, turn_id: null, kind: "checkpoint", payload: {} }));
  await waitFor(() => expect(reads()).toBeGreaterThan(before));
  expect(opens()).toHaveLength(1);
});

/** A successful open replaces the saved failure; the page must not keep showing it. */
it("drops a failed builder chat's warning after it starts", async () => {
  row = {
    ...row,
    plugin: "benchmark-builder",
    plugin_title: "Benchmark builder",
    evidence: false,
    status: "failed",
    error: "launch failed",
  };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body) => {
    if (path === "/sessions/session/open" && method === "POST") {
      return { ...row, status: "queued", error: null };
    }
    return previous(path, method, body);
  });
  mount();
  await screen.findByRole("textbox", { name: "Message Benchmark builder" });
  await waitFor(() => expect(screen.queryByText("launch failed")).not.toBeInTheDocument());
});

/** A late open response must not cover a failure read while it was in flight. */
it("keeps a newer launch failure when the open response arrives late", async () => {
  row = {
    ...row,
    plugin: "benchmark-builder",
    plugin_title: "Benchmark builder",
    evidence: false,
    status: "failed",
    error: "launch failed",
  };
  let finish!: (saved: typeof row) => void;
  const pending = new Promise<typeof row>((resolve) => { finish = resolve; });
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body) => {
    if (path === "/sessions/session/open" && method === "POST") return pending;
    return previous(path, method, body);
  });
  const { client } = mount();
  expect(await screen.findByRole("alert")).toHaveTextContent("launch failed");
  client.setQueryData(["task-qa", "admin", "session"], (current: typeof row | undefined) =>
    current ? { ...current, status: "failed", error: "setup refused" } : current);
  finish({ ...row, status: "queued", error: null });
  expect(await screen.findByRole("alert")).toHaveTextContent("setup refused");
});

/** A refused open is the reason the page shows, which the guide promises. */
it("shows why a builder chat did not start", async () => {
  row = { ...row, plugin: "benchmark-builder", plugin_title: "Benchmark builder", evidence: false, status: "idle" };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body) => {
    if (path === "/sessions/session/open" && method === "POST") {
      throw new Error("Benchmark builder is disabled or restricted to admins");
    }
    return previous(path, method, body);
  });
  mount();
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Benchmark builder is disabled or restricted to admins",
  );
});

/** Task QA keeps its own rule: opening the chat starts nothing. */
it("does not start a Task QA chat when it opens", async () => {
  row = { ...row, plugin: "task-qa", plugin_title: "Task QA" };
  mount();
  await screen.findByRole("textbox", { name: "Message Task QA" });
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => String(path).endsWith("/open"))).toBe(false);
});

it("keeps Task QA context for the default saved plugin", /** Preserve the target when the API supplies the default plugin title. */ async () => {
  row = { ...row, plugin: "task-qa", plugin_title: "Task QA" };
  const view = mount();
  await screen.findByText("0 files allow prompt proposals");
  await waitFor(/** Keep the registered target after the response. */ () => expect(view.container.querySelector("[data-task-qa-layout]")).toHaveAttribute("data-docs-target", "task-qa"));
});

it("shows the HTTP 402 remedy outside the closed export menu for a paid conversation artifact", async () => {
  const remedy =
    "The organization paying for this download has no prepaid credit left. Ask an owner to add credit in Settings → Usage, then retry.";
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response(JSON.stringify({ detail: remedy }), {
          status: 402,
          headers: { "content-type": "application/json" },
        }),
    ),
  );
  row = { ...row, artifacts: [{ path: "native.jsonl", format: "native", atif_status: "converted" }] };
  const user = userEvent.setup();
  mount();
  await user.click(await screen.findByText("Export", { selector: "summary" }));
  await user.click(await screen.findByRole("link", { name: /^NATIVE trace 1/ }));
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent(remedy);
  expect(alert.closest("details")).toBeNull();
  vi.unstubAllGlobals();
});
