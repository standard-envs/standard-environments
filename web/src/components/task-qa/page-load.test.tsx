import { screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { emptyQaSession, mount, setupTaskQaTest } from "./test-setup";
import * as qa from "@/data/task-qa-client";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";

let row: qa.QaSession;

setupTaskQaTest(() => row, (value) => { row = value; });

/** How each row of the mark table is arranged: the saved session's history answers as the row names. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "restored conversation history pending": async () => {
    const previous = vi.mocked(qa.qaRequest).getMockImplementation()!;
    vi.mocked(qa.qaRequest).mockImplementation(async (path, ...args) => {
      if (path === "/sessions/session") await new Promise<void>(() => undefined);
      return previous(path, ...args);
    });
    mount(undefined, undefined, { inline: true });
    await screen.findByText("Loading conversation…");
  },
  "no conversation saved, start panel": async () => {
    localStorage.removeItem("ge.task-qa:admin:my-tasks");
    row = emptyQaSession();
    mount(undefined, undefined, { inline: true });
  },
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
