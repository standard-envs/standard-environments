import { act, screen, waitFor } from "@testing-library/react";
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
