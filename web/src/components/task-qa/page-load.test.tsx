import { act, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { emptyQaSession, mount, setupTaskQaTest } from "./test-setup";
import * as qa from "@/data/task-qa-client";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";

let row: qa.QaSession;

setupTaskQaTest(() => row, (value) => { row = value; });

it("times a restored conversation when its history arrives, not when the panel mounts", async () => {
  visitFresh("/tasks/build");
  let finish!: () => void;
  const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
  vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
    if (path === "/sessions/session") await new Promise<void>((resolve) => { finish = resolve; });
    return previous(path, ...args);
  });
  mount(undefined, undefined, { inline: true });
  expect(await screen.findByText("Loading conversation…")).toBeInTheDocument();
  expect(loads()).toEqual([]);
  await act(async () => { finish(); });
  await waitFor(() => expect(loads()).toHaveLength(1));
});

it("times the start panel at once when no conversation was saved", async () => {
  visitFresh("/tasks/build");
  localStorage.removeItem("ge.task-qa:admin:my-tasks");
  row = emptyQaSession();
  mount(undefined, undefined, { inline: true });
  await waitFor(() => expect(loads()).toHaveLength(1));
});

/** How each row of the mark table is arranged: the saved session's history answers as the row names. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "restored conversation read failed": async () => {
    const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
    vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
      if (path === "/sessions/session") throw new Error("history unavailable");
      return previous(path, ...args);
    });
    mount(undefined, undefined, { inline: true });
    await screen.findByText("history unavailable");
  },
  "restored conversation read": async () => {
    mount(undefined, undefined, { inline: true });
  },
};

it("has an arrangement for every task-qa-conversation row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("task-qa-conversation").map((row) => row.state).sort());
});

it.each(markCases("task-qa-conversation"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh("/tasks/build");
  await MARK_STATES[state]!();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});
