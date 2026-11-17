import { act, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { emptyQaSession, mount, setupTaskQaTest } from "./test-setup";
import * as qa from "@/data/task-qa-client";
import { loads, visitFresh } from "@/test/beacons";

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
