import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { mount, preparedRevision, setupTaskQaTest } from "./test-setup";
import * as qa from "@/data/task-qa-client";

let row: qa.QaSession;

setupTaskQaTest(() => row, (value) => { row = value; });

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

/** Changing intent after a transport failure starts a distinct request for the same text. */
it("uses a fresh request id when the same failed message changes intent", async () => {
  row = { ...row, turns: [] };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  const requests: { request_id: string; message: string; intent?: string }[] = [];
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/refinement-targets") || path.includes("/refinements/refresh")) return [];
    if (path.endsWith("/messages")) {
      requests.push(body as { request_id: string; message: string; intent?: string });
      if (requests.length === 1) throw new Error("Service unavailable");
    }
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  const input = await screen.findByRole("textbox", { name: "Message Task QA" });
  await user.type(input, "Keep the prompt advice focused");
  await user.click(screen.getByRole("button", { name: "Send" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Service unavailable");
  await waitFor(() => expect(input).toHaveValue("Keep the prompt advice focused"));

  await user.selectOptions(screen.getByLabelText("Message action"), "refine");
  expect(input).toHaveValue("Keep the prompt advice focused");
  await user.click(screen.getByRole("button", { name: "Send" }));

  await waitFor(() => expect(requests).toHaveLength(2));
  expect(requests.map(({ message, intent }) => ({ message, intent }))).toEqual([
    { message: "Keep the prompt advice focused", intent: undefined },
    { message: "Keep the prompt advice focused", intent: "refine" },
  ]);
  expect(requests[1].request_id).not.toBe(requests[0].request_id);
});

/** Retry prompt selection clears a restored session error and re-enables the composer. */
it("restores sending after retrying a failed prompt-selection load", async () => {
  row = { ...row, turns: [], prompt_selection_error: "The saved prompt selection is unavailable." };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  let sessionReads = 0;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/refinement-targets") || path.includes("/refinements/refresh")) return [];
    if (path === "/sessions/session" && method === "GET" && ++sessionReads > 1) {
      row = { ...row, prompt_selection_error: null };
    }
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  const input = await screen.findByRole("textbox", { name: "Message Task QA" });
  expect(await screen.findByRole("alert")).toHaveTextContent("The saved prompt selection is unavailable.");
  expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
  expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/messages"))).toBe(false);

  await user.click(screen.getByRole("button", { name: "Retry prompt selection" }));

  await waitFor(() => expect(screen.queryByText(/Could not load current prompt selection:/)).not.toBeInTheDocument());
  expect(sessionReads).toBe(2);
  await user.type(input, "Try again after refreshing");
  expect(screen.getByRole("button", { name: "Send" })).toBeEnabled();
  await user.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith("/sessions/session/messages", "POST",
    expect.objectContaining({ message: "Try again after refreshing" })));
});

/** A returned proposal stays reviewable while older refinement history is still loading. */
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
      const turn: qa.QaTurn = { ...row.turns[0], turn_id: `discussion-${++messageCount}`, message: (body as { message: string }).message,
        answer: messageCount === 1 ? "I can narrow the scope." : "I will keep the evidence checks.", status: "completed",
        context_revision: 1, context: { ...row.context, intent: "refine" }, usage: {}, evidence: [], feedback: null };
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

/** Terminal turns keep their user requirement available after the composer clears. */
it.each(["failed", "interrupted"])("prepares the user's correction after a %s assistant turn", async (status) => {
  const objective = "Correction: preserve the existing examples.";
  row = { ...row, turns: [{ ...row.turns[0], turn_id: "terminal-correction", message: objective,
    answer: "Partial assistant answer", context: { ...row.context, intent: "refine" }, status }] };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/refinement-targets")) return [{ key: "prompts", prompt_workspace: true,
      paths: ["review/SKILL.md"], label: "Prompts" }];
    if (path.includes("/refinements/refresh")) return [];
    if (path.endsWith("/refinements")) return preparedRevision((body as { objective: string }).objective);
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.selectOptions(await screen.findByLabelText("Message action"), "refine");
  expect(screen.getByRole("textbox", { name: "Message Task QA" })).toHaveValue("");
  const prepare = screen.getByRole("button", { name: "Prepare proposal" });
  await waitFor(() => expect(prepare).toBeEnabled());
  await user.click(prepare);
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith("/sessions/session/refinements", "POST",
    expect.objectContaining({ objective })));
});

/** Long saved discussion stays intact while preparation requires an API-sized objective. */
it.each([{ length: 16000, character: "x" }, { length: 16001, character: "x" }, { length: 16000, character: "🙂" }])("recovers preparation from a saved objective of $length $character characters", async ({ length, character }) => {
  const message = character.repeat(length);
  row = { ...row, turns: [{ ...row.turns[0], turn_id: "long-discussion", message, answer: "Saved discussion", context: { ...row.context, intent: "refine" }, status: "completed" }] };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/refinement-targets")) return [{ key: "prompts", prompt_workspace: true,
      paths: ["review/SKILL.md"], label: "Prompts" }];
    if (path.includes("/refinements/refresh")) return [];
    if (path.endsWith("/refinements")) return preparedRevision((body as { objective: string }).objective);
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.selectOptions(await screen.findByLabelText("Message action"), "refine");
  await screen.findByText("Skills from Prompts · 1 enabled");
  const prepare = screen.getByRole("button", { name: "Prepare proposal" });
  if (length > 16000) {
    expect(prepare).toBeDisabled();
    expect(screen.getByRole("alert")).toHaveTextContent("16,000 characters");
    expect(screen.getByRole("alert")).toHaveTextContent("full saved discussion");
    expect(prepare).toHaveAccessibleDescription(/16,000 characters/);
    fireEvent.change(screen.getByRole("textbox", { name: "Message Task QA" }), { target: { value: message } });
    expect(prepare).toBeDisabled();
    expect(vi.mocked(qa.qaRequest).mock.calls.some(([path]) => path.endsWith("/refinements"))).toBe(false);
    fireEvent.change(screen.getByRole("textbox", { name: "Message Task QA" }), { target: { value: "Keep the evidence checks" } });
    await waitFor(() => expect(prepare).toBeEnabled());
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  } else {
    await waitFor(() => expect(prepare).toBeEnabled());
  }
  await user.click(prepare);
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith("/sessions/session/refinements", "POST",
    expect.objectContaining({ objective: length > 16000 ? "Keep the evidence checks" : message })));
  expect(row.turns[0].message).toBe(message);
});

/** Ordinary questions remain saved background and do not become an automatic improvement objective. */
it.each(["question", "missing"])("requires an explicit objective after a %s intent turn", async (intent) => {
  row = { ...row, turns: [{ ...row.turns[0], turn_id: "ordinary-question", message: "What caused this failure?",
    answer: "The retained attempt missed an assertion.", status: "completed",
    ...(intent === "question" ? { context: { ...row.context, intent: "question" } } : {}) }] };
  const savedTurns = row.turns;
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/refinement-targets")) return [{ key: "prompts", prompt_workspace: true,
      paths: ["review/SKILL.md"], label: "Prompts" }];
    if (path.includes("/refinements/refresh")) return [];
    if (path.endsWith("/refinements")) return preparedRevision((body as { objective: string }).objective);
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.selectOptions(await screen.findByLabelText("Message action"), "refine");
  await screen.findByText("Skills from Prompts · 1 enabled");
  const prepare = screen.getByRole("button", { name: "Prepare proposal" });
  expect(prepare).toBeDisabled();
  await user.type(screen.getByRole("textbox", { name: "Message Task QA" }), "Clarify evidence-backed coverage findings");
  await waitFor(() => expect(prepare).toBeEnabled());
  await user.click(prepare);
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith("/sessions/session/refinements", "POST",
    expect.objectContaining({ objective: "Clarify evidence-backed coverage findings" })));
  expect(row.turns).toEqual(savedTurns);
});

/** Later questions do not replace an earlier explicit refinement objective. */
it("uses the latest refinement objective while retaining newer ordinary dialogue", async () => {
  const turn = row.turns[0];
  row = { ...row, turns: [
    { ...turn, turn_id: "refine", message: "Keep evidence-backed coverage findings", answer: "I will preserve the examples.",
      status: "completed", context: { ...row.context, intent: "refine" } },
    { ...turn, turn_id: "question", message: "Which attempt demonstrates the gap?", answer: "The retained attempt identifies the fixture.",
      status: "completed", context: { ...row.context, intent: "question" } },
  ] };
  const savedTurns = row.turns;
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/refinement-targets")) return [{ key: "prompts", prompt_workspace: true,
      paths: ["review/SKILL.md"], label: "Prompts" }];
    if (path.includes("/refinements/refresh")) return [];
    if (path.endsWith("/refinements")) return preparedRevision((body as { objective: string }).objective);
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.selectOptions(await screen.findByLabelText("Message action"), "refine");
  const prepare = screen.getByRole("button", { name: "Prepare proposal" });
  await waitFor(() => expect(prepare).toBeEnabled());
  await user.click(prepare);
  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith("/sessions/session/refinements", "POST",
    expect.objectContaining({ objective: "Keep evidence-backed coverage findings" })));
  expect(row.turns).toEqual(savedTurns);
});

/** A new composer draft takes precedence over a saved refinement objective. */
it("prepares the current composer draft when a different refinement objective is saved", async () => {
  const savedObjective = "Keep evidence-backed coverage findings";
  const draftObjective = "Clarify the example without changing its scope";
  row = { ...row, turns: [{ ...row.turns[0], turn_id: "saved-refinement", message: savedObjective,
    answer: "I will preserve the examples.", status: "completed",
    context: { ...row.context, intent: "refine" } }] };
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body, ...args) => {
    if (path.endsWith("/refinement-targets")) return [{ key: "prompts", prompt_workspace: true,
      paths: ["review/SKILL.md"], label: "Prompts" }];
    if (path.includes("/refinements/refresh")) return [];
    if (path.endsWith("/refinements")) return preparedRevision((body as { objective: string }).objective);
    return previous(path, method, body, ...args);
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByRole("button", { name: "Task QA" }));
  await user.selectOptions(await screen.findByLabelText("Message action"), "refine");
  await screen.findByText("Skills from Prompts · 1 enabled");
  await user.type(screen.getByRole("textbox", { name: "Message Task QA" }), draftObjective);
  const prepare = screen.getByRole("button", { name: "Prepare proposal" });
  await waitFor(() => expect(prepare).toBeEnabled());

  await user.click(prepare);

  await waitFor(() => expect(qa.qaRequest).toHaveBeenCalledWith("/sessions/session/refinements", "POST",
    expect.objectContaining({ objective: draftObjective })));
  expect(row.turns[0].message).toBe(savedObjective);
});
