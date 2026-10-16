import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { QaSession } from "@/data/task-qa-client";
import { EvidencePicker } from "./evidence-picker";

vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({ identity: { userId: "owner" } }),
}));
vi.mock("@/data/analyses-client", () => ({ fetchAnalyses: async () => [] }));
vi.mock("@/data/task-qa-client", () => ({
  qaRequest: async (path: string) =>
    path.endsWith("/evidence-choices")
      ? {
          groups: [
            {
              id: "empty",
              name: "Empty group",
              unavailable: false,
              choices: [],
            },
          ],
          executions: [],
        }
      : [],
}));

/** An empty preset cannot replace saved evidence, and the user can leave it. */
it("blocks an empty group selection and lets the user recover to task-only evidence", async () => {
  const onSave = vi.fn();
  const row: QaSession = {
    session_id: "chat",
    title: "Chat",
    status: "idle",
    model: "codex",
    error: null,
    turns: [],
    proposals: [],
    cursor: 0,
    artifacts: [],
    context_revision: 1,
    context: {
      task_ids: ["task"],
      group_ids: [],
      job_ids: [],
      analysis_ids: [],
      editable_paths: [],
    },
  };
  render(
    <QueryClientProvider client={new QueryClient()}>
      <EvidencePicker
        row={row}
        benchmarkId="benchmark"
        taskIds={[]}
        availableTasks={[]}
        disabled={false}
        saving={false}
        onSave={onSave}
      />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByText(/^Evidence ·/));
  fireEvent.change(await screen.findByLabelText("Evidence group"), {
    target: { value: "empty" },
  });
  await waitFor(() =>
    expect(
      screen.getByRole("button", { name: "Apply selection" }),
    ).toBeDisabled(),
  );
  expect(onSave).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Clear run evidence" }));
  await waitFor(() =>
    expect(
      screen.getByRole("button", { name: "Apply selection" }),
    ).toBeEnabled(),
  );
  fireEvent.click(screen.getByRole("button", { name: "Apply selection" }));
  expect(onSave).toHaveBeenCalledWith(
    expect.objectContaining({ evidence_filter: null, trial_ids: null }),
  );
});
