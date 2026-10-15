import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { QaExperiment } from "@/data/task-qa-client";
import { Experiment } from "./experiment";

const { launcher } = vi.hoisted(() => ({ launcher: vi.fn(() => null) }));
vi.mock("@/app/(app)/runs/benchmark-run-launcher", () => ({
  BenchmarkRunLauncher: launcher,
}));
vi.mock("@/app/(app)/tasks/selection-run", () => ({ SelectionRun: () => null }));
vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({ identity: { userId: "owner" } }),
}));

it.each([
  ["skill_refinement", "Review skill comparison", "Baseline versus candidate skill", "Both arms use the frozen complete skill bundles."],
  [undefined, "Review prompt comparison", "Committed versus edited prompts", "Includes existing workspace edits as well as this proposal."],
] as const)("reviews %s comparison inputs and forwards both frozen arms", (kind, heading, framing, contents) => {
  const spec: QaExperiment = {
    kind, prompt_diffs: [{ path: "skill/SKILL.md", diff: "+Check evidence" }],
    task_ids: ["task"], affected_task_ids: ["task"], task_drafts: {},
    committed_overlay_id: "frozen-baseline", edited_overlay_id: "frozen-candidate",
    commit: "abc123456789",
  };
  render(
    <QueryClientProvider client={new QueryClient()}>
      <Experiment benchmarkId="benchmark" experiment={{ proposalId: "proposal", spec }} onLaunched={vi.fn()} />
    </QueryClientProvider>,
  );
  expect(screen.getByRole("heading", { name: heading })).toBeInTheDocument();
  expect(screen.getByText(new RegExp(framing))).toHaveTextContent("abc12345");
  expect(screen.getByText(contents)).toBeInTheDocument();
  expect(screen.getByText("+Check evidence")).toBeInTheDocument();
  expect(launcher).toHaveBeenLastCalledWith(expect.objectContaining({
    taskSelection: { mode: "subset", taskIds: ["task"] },
    promptArms: {
      qaProposalId: "proposal", committedOverlayId: "frozen-baseline",
      editedOverlayId: "frozen-candidate", taskDrafts: {},
    },
  }), undefined);
});
