import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import * as authoringApi from "@/data/authoring-client";
import * as forkApi from "@/data/custom-benchmarks-client";
import { forkedCopy } from "@/data/test-support";

import { ForkToEditButton } from "./fork-to-edit";

const push = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

const TASK_A = "a0000000-0000-4000-8000-00000000000a";
const TASK_B = "b0000000-0000-4000-8000-00000000000b";
const REMEDY = "Finish billing setup in Settings, then retry.";

afterEach(() => {
  push.mockReset();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

/** Renders the button in a fresh query client, as both workbenches mount it. */
function providers({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>;
}

/** A fork of `taskId` whose copy is named after it. */
function forked(taskId: string): forkApi.ForkResult {
  return { forks: [forkedCopy(`copy-of-${taskId}`)], benchmark: null };
}

it("forks the new task, not the old one's copy, after its task changes", async () => {
  const fork = vi
    .spyOn(forkApi, "forkTasks")
    .mockImplementation(async (ids) => {
      const [id] = ids;
      if (id === undefined) throw new Error("forkTasks was called with no task id");
      return forked(id);
    });
  const open = vi
    .spyOn(authoringApi, "openTaskDraft")
    .mockRejectedValueOnce(new Error("draft unavailable"))
    .mockResolvedValueOnce("draft-b")
    .mockResolvedValue("draft-a");

  const { rerender } = render(<ForkToEditButton taskId={TASK_A} />, { wrapper: providers });
  fireEvent.click(screen.getByRole("button", { name: "Fork to edit" }));
  expect(await screen.findByText(/draft did not open/)).toBeInTheDocument();

  rerender(<ForkToEditButton taskId={TASK_B} />);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Fork to edit" }));

  await waitFor(() => expect(push).toHaveBeenCalledWith("/tasks/drafts/draft-b"));
  expect(fork).toHaveBeenLastCalledWith([TASK_B], { kind: "none" });
  expect(open).toHaveBeenLastCalledWith(`copy-of-${TASK_B}`);

  // Back on task A, its kept copy opens; no second fork of A is made.
  rerender(<ForkToEditButton taskId={TASK_A} />);
  fireEvent.click(screen.getByRole("button", { name: "Fork to edit" }));
  await waitFor(() => expect(push).toHaveBeenCalledWith("/tasks/drafts/draft-a"));
  expect(open).toHaveBeenLastCalledWith(`copy-of-${TASK_A}`);
  expect(fork.mock.calls.filter(([ids]) => ids[0] === TASK_A)).toHaveLength(1);
});

it("calls a reused copy's failed draft open a draft failure, not a failed fork", async () => {
  vi.spyOn(forkApi, "forkTasks").mockImplementation(async (ids) => {
    const [id] = ids;
    if (id === undefined) throw new Error("forkTasks was called with no task id");
    return forked(id);
  });
  vi.spyOn(authoringApi, "openTaskDraft").mockRejectedValue(new Error("draft unavailable"));

  const { rerender } = render(<ForkToEditButton taskId={TASK_A} />, { wrapper: providers });
  fireEvent.click(screen.getByRole("button", { name: "Fork to edit" }));
  expect(await screen.findByText(/draft did not open/)).toBeInTheDocument();
  rerender(<ForkToEditButton taskId={TASK_B} />);
  fireEvent.click(screen.getByRole("button", { name: "Fork to edit" }));
  expect(await screen.findByText(/draft did not open/)).toBeInTheDocument();

  rerender(<ForkToEditButton taskId={TASK_A} />);
  fireEvent.click(screen.getByRole("button", { name: "Fork to edit" }));

  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Forked, but its draft did not open: draft unavailable",
  );
});

it("shows the server's reason, and opens no draft, when the fork is refused for billing", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response(JSON.stringify({ detail: REMEDY }), {
          status: 402,
          headers: { "content-type": "application/json" },
        }),
    ),
  );
  const open = vi.spyOn(authoringApi, "openTaskDraft");

  render(<ForkToEditButton taskId={TASK_A} />, { wrapper: providers });
  fireEvent.click(screen.getByRole("button", { name: "Fork to edit" }));

  expect(await screen.findByRole("alert")).toHaveTextContent(`Fork failed: ${REMEDY}`);
  expect(open).not.toHaveBeenCalled();
  expect(push).not.toHaveBeenCalled();
});

it("makes the fork on a retry after a refusal, since a refused fork left no copy", async () => {
  const { CustomBenchmarkRequestError } = forkApi;
  const fork = vi
    .spyOn(forkApi, "forkTasks")
    .mockRejectedValueOnce(new CustomBenchmarkRequestError(REMEDY, 402))
    .mockResolvedValue(forked(TASK_A));
  const open = vi.spyOn(authoringApi, "openTaskDraft").mockResolvedValue("draft-a");

  render(<ForkToEditButton taskId={TASK_A} />, { wrapper: providers });
  fireEvent.click(screen.getByRole("button", { name: "Fork to edit" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(REMEDY);
  fireEvent.click(screen.getByRole("button", { name: "Fork to edit" }));

  await waitFor(() => expect(push).toHaveBeenCalledWith("/tasks/drafts/draft-a"));
  expect(fork).toHaveBeenCalledTimes(2);
  expect(open).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});
