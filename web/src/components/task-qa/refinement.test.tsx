import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { qaRequest, type QaSession } from "@/data/task-qa-client";
import { Refinement } from "./refinement";

vi.mock("@/data/task-qa-client", () => ({ qaRequest: vi.fn() }));
vi.mock("@/data/plugin-settings-client", () => ({
  fetchPluginSettings: vi
    .fn()
    .mockResolvedValue([
      { plugin: "trace-to-skill", agent: "claude-code", model: "sonnet" },
    ]),
}));
vi.mock("@/data/custom-benchmarks-client", () => ({
  fetchCustomBenchmarks: vi.fn().mockResolvedValue([]),
  fetchCustomBenchmarkMembers: vi
    .fn()
    .mockResolvedValue({ items: [], total: 0 }),
}));
vi.mock("./experiment", () => ({
  Experiment: () => <p>Comparison launcher</p>,
}));
const row = { session_id: "session", context_revision: 4 } as QaSession;

/** Keep query ownership scoped to one rendered conversation. */
function mount() {
  return render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <Refinement row={row} benchmarkId="benchmark" />
    </QueryClientProvider>,
  );
}

it("prepares selected files without implicitly launching a paid job", async () => {
  const user = userEvent.setup();
  vi.mocked(qaRequest).mockImplementation(async (path, method) => {
    if (path.endsWith("refinement-targets"))
      return [
        {
          key: "plugin:run-analysis",
          plugin: "run-analysis",
          label: "Analysis",
          paths: [
            "analyze-runs/SKILL.md",
            "analyze-runs/scripts/templates/TASK-BRIEF.md.tmpl",
          ],
        },
      ];
    if (method === "POST") return { refinement_id: "revision" };
    return [];
  });
  mount();
  await user.click(screen.getByText("Refine a skill"));
  await screen.findByRole("option", { name: "Analysis" });
  await user.selectOptions(
    screen.getByLabelText("Skill"),
    "plugin:run-analysis",
  );
  await user.click(
    screen.getByLabelText("analyze-runs/scripts/templates/TASK-BRIEF.md.tmpl"),
  );
  await user.type(
    screen.getByLabelText("What should improve?"),
    "Inspect evidence first",
  );
  await user.click(screen.getByRole("button", { name: "Prepare refinement" }));
  await waitFor(() =>
    expect(qaRequest).toHaveBeenCalledWith(
      "/sessions/session/refinements",
      "POST",
      expect.objectContaining({
        objective: "Inspect evidence first",
        plugin: "run-analysis",
        editable_paths: ["analyze-runs/SKILL.md"],
        expected_context_revision: 4,
      }),
    ),
  );
  expect(
    vi.mocked(qaRequest).mock.calls.some(([path]) => path.endsWith("/launch")),
  ).toBe(false);
});

it("blocks activation before evaluation and displays the retained diff", async () => {
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    return [
      {
        refinement_id: "candidate",
        objective: "Improve causal claims",
        target: { key: "plugin:run-analysis", paths: [], request: {} },
        status: "proposed",
        execution_status: "ready",
        candidate: { rationale: "Check the cited source" },
        diffs: [
          { path: "analyze-runs/SKILL.md", diff: "+Verify the evidence" },
        ],
        feedback: [],
        proposal_id: null,
        experiment: null,
        evaluation: {},
        active_refinement_id: null,
      },
    ];
  });
  mount();
  await userEvent.click(screen.getByText("Refine a skill"));
  expect(await screen.findByText("Improve causal claims")).toBeInTheDocument();
  expect(screen.getByText("+Verify the evidence")).toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "Activate privately after review" }),
  ).not.toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Reject with feedback" }),
  ).toBeDisabled();
});
