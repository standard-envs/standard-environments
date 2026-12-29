import { act, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { expect, it, onTestFinished, vi } from "vitest";
import { qaRequest } from "@/data/task-qa-client";
import { forkedCopy } from "@/data/test-support";
import { PRESETS, setIdentity } from "@/lib/identity-store";
import { fetchCustomBenchmark, fetchCustomBenchmarks, fetchCustomBenchmarkMembers, type CustomBenchmark } from "@/data/custom-benchmarks-client";
import { EVAL_TASK_PAGE_SIZE, MAX_EVAL_TASKS } from "./eval-task-limits";
import { Refinement } from "./refinement";
import { mount, preparedRevision, RefinementComposer, row } from "./refinement-test-helpers";
import { CREDIT_REFUSAL, expectUsageAlert } from "@/components/credit-refusal.test-support";

// A build with the Usage section, as the hosted one has.
vi.mock("@/app/(app)/settings/settings-extensions", () => ({
  EXTRA_SETTINGS_SECTIONS: [{ id: "usage", label: "Usage", audience: "all" }],
}));

vi.mock("@/data/task-qa-client", () => ({ qaRequest: vi.fn() }));
// The panel reads the viewer's own list: every card for an admin, those open to everyone otherwise.
vi.mock("@/data/plugin-settings-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/plugin-settings-client")>(),
  fetchPluginSettings: vi.fn().mockResolvedValue([{ plugin: "skill-refinement", agent: "claude-code", model: "sonnet" }]),
  fetchOwnPluginPicks: vi.fn().mockResolvedValue([{ plugin: "skill-refinement", agent: "codex", model: "mine" }]),
}));
vi.mock("@/data/custom-benchmarks-client", () => ({
  fetchCustomBenchmark: vi.fn().mockResolvedValue({ benchmarkId: "benchmark", visibility: "private" }),
  fetchCustomBenchmarks: vi.fn().mockResolvedValue([]),
  fetchCustomBenchmarkMembers: vi
    .fn()
    .mockResolvedValue({ items: [], total: 0 }),
}));
// The test about the picker's limits lowers them, so it ticks a few tasks instead of 200.
const picker = vi.hoisted(() => ({ page: undefined as number | undefined, max: undefined as number | undefined }));
vi.mock("./eval-task-limits", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./eval-task-limits")>();
  return {
    /** The real page size, unless the running test lowered it. */
    get EVAL_TASK_PAGE_SIZE() { return picker.page ?? actual.EVAL_TASK_PAGE_SIZE; },
    /** The real limit, unless the running test lowered it. */
    get MAX_EVAL_TASKS() { return picker.max ?? actual.MAX_EVAL_TASKS; },
  };
});
vi.mock("./experiment", () => ({
  Experiment: () => <p>Comparison launcher</p>,
}));

/** A contributor is shown their own pick, never the admin list's shared one. */
it.each([
  ["contributor", "codex · mine"],
  ["admin", "claude-code · sonnet"],
] as const)("names the pick from the %s's own plugin list", async (role, pick) => {
  setIdentity(PRESETS[role]);
  vi.mocked(qaRequest).mockResolvedValue([]);
  mount();
  await userEvent.setup().click(screen.getByText("Refine a skill"));
  expect(await screen.findByText(`Refinement runs with ${pick}.`, { exact: false })).toBeInTheDocument();
  setIdentity(PRESETS.contributor);
});

it("prepares selected files without implicitly launching a paid job", async () => {
  const user = userEvent.setup();
  vi.mocked(qaRequest).mockImplementation(async (path, method, body) => {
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
    if (path.includes("/refinements?")) return [];
    if (method === "POST") return preparedRevision(body);
    return [];
  });
  mount();
  await user.click(screen.getByText("Refine a skill"));
  await screen.findByRole("option", { name: "Analysis" });
  expect(screen.getByRole("link", { name: "Settings → Plugins → Skill refinement" })).toHaveAttribute("href", "/settings?section=plugins&plugin=skill-refinement");
  expect(qaRequest).toHaveBeenCalledWith(
    "/sessions/session/refinements?offset=0&limit=20&active_only=false", "GET", undefined, expect.any(AbortSignal),
  );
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

it.each([false, true])("applies reviewed Prompts drafts before evaluation, handling refusal=%s", async (refused) => {
  const user = userEvent.setup();
  let finish!: () => void;
  const applying = new Promise<void>((resolve) => { finish = resolve; });
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    if (path.endsWith("/decision")) {
      await applying;
      if (refused) throw new Error("Prompts changed; prepare a new refinement");
      return { saved: true };
    }
    return [{
      refinement_id: "candidate", candidate_overlay_id: "immutable-overlay",
      objective: "Improve repository prompts",
      target: { key: "benchmark:benchmark", benchmark_id: "benchmark", paths: ["skill/SKILL.md"], request: { prompt_workspace: true } },
      status: "proposed", execution_status: "ready", candidate: {},
      diffs: [{ path: "skill/SKILL.md", diff: "+Check evidence" }],
      feedback: [], proposal_id: null, experiment: null, evaluation: {},
      active_refinement_id: null,
    }];
  });
  const { client } = mount();
  client.setQueryData(["custom-benchmarks", "owner", "benchmark", "prompts"], { edited: false });
  client.setQueryData(["custom-benchmarks", "owner", "benchmark", "prompts", "file", "skill/SKILL.md"], "old");
  await user.click(screen.getByText("Refine a skill"));
  const apply = await screen.findByRole("button", { name: "Apply to Prompts" });
  await user.type(screen.getByLabelText("Review feedback"), "Reviewed evidence and diff");
  expect(apply).toBeDisabled();
  await user.click(screen.getByText("skill/SKILL.md"));
  await waitFor(() => expect(apply).toBeEnabled());
  expect(screen.getAllByLabelText("Review feedback")).toHaveLength(1);
  expect(screen.getByRole("button", { name: "Reject with feedback" })).toBeInTheDocument();
  expect(screen.getByLabelText("Evaluation benchmark")).toBeInTheDocument();
  await user.click(apply);
  try {
    expect(apply).toHaveTextContent("Saving drafts…");
    expect(apply).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Loading skills…" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Revise proposal" })).toBeDisabled();
  } finally { await act(async () => { finish(); }); }
  await waitFor(() => expect(qaRequest).toHaveBeenCalledWith(
    "/sessions/session/refinements/candidate/decision", "POST", {
      decision: "apply_draft", reason: "Reviewed evidence and diff",
      reviewed_candidate_overlay_id: "immutable-overlay",
    },
  ));
  if (refused) {
    expect(await screen.findByRole("alert")).toHaveTextContent("Prompts changed");
    expect(screen.queryByRole("link", { name: "Open Prompts to test changes" })).not.toBeInTheDocument();
  } else {
    expect(await screen.findByRole("link", { name: "Open Prompts to test changes" })).toHaveAttribute("href", "/benchmarks/custom/benchmark?view=prompts");
    expect(client.getQueryState(["custom-benchmarks", "owner", "benchmark", "prompts"])?.isInvalidated).toBe(true);
    expect(client.getQueryState(["custom-benchmarks", "owner", "benchmark", "prompts", "file", "skill/SKILL.md"])?.isInvalidated).toBe(true);
    expect(screen.getByRole("button", { name: "Refine these drafts with feedback" })).toBeInTheDocument();
  }
  expect(vi.mocked(qaRequest).mock.calls.some(([path]) => path.endsWith("/launch") || path.endsWith("/experiment"))).toBe(false);
  expect(screen.queryByRole("button", { name: "Activate privately after review" })).not.toBeInTheDocument();
});

it("rejects a Prompts candidate with its review feedback", async () => {
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    if (path.endsWith("/decision")) return { saved: true };
    return [{ refinement_id: "candidate", objective: "Reject this Prompts candidate",
      status: "proposed", execution_status: "ready", candidate: {}, diffs: [],
      feedback: [], proposal_id: null, experiment: null, evaluation: {},
      target: { request: { prompt_workspace: true } } }];
  });
  mount();
  await userEvent.click(screen.getByText("Refine a skill"));
  await screen.findByText("Reject this Prompts candidate");
  await userEvent.type(screen.getByLabelText("Review feedback"), "Keep the existing prompt");
  await userEvent.click(screen.getByRole("button", { name: "Reject with feedback" }));
  await waitFor(() => expect(qaRequest).toHaveBeenCalledWith("/sessions/session/refinements/candidate/decision", "POST", {
    decision: "reject", reason: "Keep the existing prompt",
  }));
});

it("reuses the prepare request after response loss", async () => {
  const user = userEvent.setup();
  const requests: { request_id: string }[] = [];
  vi.mocked(qaRequest).mockImplementation(async (path, method, body) => {
    if (path.endsWith("refinement-targets"))
      return [
        {
          key: "plugin:run-analysis",
          plugin: "run-analysis",
          label: "Analysis",
          paths: ["analyze-runs/SKILL.md"],
        },
      ];
    if (path.includes("/refinements?")) return [];
    if (method === "POST") {
      requests.push(body as { request_id: string });
      if (requests.length === 1) throw new Error("Response lost");
      return preparedRevision(body);
    }
    return [];
  });
  mount();
  await user.click(screen.getByText("Refine a skill"));
  await screen.findByRole("option", { name: "Analysis" });
  await user.selectOptions(
    screen.getByLabelText("Skill"),
    "plugin:run-analysis",
  );
  await user.type(
    screen.getByLabelText("What should improve?"),
    "Check evidence",
  );
  await user.click(screen.getByRole("button", { name: "Prepare refinement" }));
  await screen.findByText("Error: Response lost");
  await user.click(screen.getByRole("button", { name: "Prepare refinement" }));
  await waitFor(() => expect(requests).toHaveLength(2));
  expect(requests[0].request_id).toBe(requests[1].request_id);
});

/** A terminal user correction changes a lost-response retry's frozen discussion identity. */
it.each(["completed", "failed", "interrupted"])("starts a new preparation after a %s correction", async (status) => {
  const requests: { request_id: string }[] = [];
  vi.mocked(qaRequest).mockImplementation(async (path, method, body) => {
    if (path.endsWith("refinement-targets")) return [{ key: "prompts", label: "Prompts", prompt_workspace: true, paths: ["review/SKILL.md"] }];
    if (path.includes("/refinements?")) return [];
    if (method === "POST" && path.endsWith("/refinements")) {
      requests.push(body as { request_id: string });
      if (requests.length === 1) throw new Error("Response lost");
      return preparedRevision(body);
    }
    return [];
  });
  const user = userEvent.setup();
  const { client, rerender } = mount();
  await user.click(screen.getByText("Refine a skill"));
  await user.type(screen.getByLabelText("What should improve?"), "Check evidence");
  await user.click(screen.getByRole("button", { name: "Prepare refinement" }));
  await screen.findByText("Error: Response lost");
  const changed = { ...row, turns: [{ turn_id: "correction", message: "Preserve the examples", answer: "",
    status, context_revision: row.context_revision, usage: {}, evidence: [], feedback: null }] };
  rerender(<QueryClientProvider client={client}><RefinementComposer session={changed} /></QueryClientProvider>);
  await user.click(screen.getByRole("button", { name: "Prepare refinement" }));
  await waitFor(() => expect(requests).toHaveLength(2));
  expect(requests[1].request_id).not.toBe(requests[0].request_id);
});

/** Each target has one revise action retaining its explicit parent and editable scope. */
it.each(["unapplied", "applied", "plugin"])("offers one revise action retaining file scope for %s", async (state) => {
  const promptWorkspace = state !== "plugin";
  const path = promptWorkspace ? "review/SKILL.md" : "analyze-runs/SKILL.md";
  const target = promptWorkspace
    ? { key: "benchmark:benchmark", label: "Prompts", prompt_workspace: true, paths: [path], default_paths: [path] }
    : { key: "plugin:run-analysis", label: "Analysis", plugin: "run-analysis", paths: [path] };
  vi.mocked(qaRequest).mockImplementation(async (path, method, body) => {
    if (path.endsWith("refinement-targets")) return [target];
    if (path.includes("/refinements?")) return [{
      refinement_id: "candidate", objective: "Narrow the claims", status: "proposed", execution_status: "completed",
      target: { ...target, benchmark_id: promptWorkspace ? "benchmark" : undefined, request: promptWorkspace ? { prompt_workspace: true } : { plugin: "run-analysis" } },
      candidate: { rationale: "Review before applying" }, candidate_overlay_id: "overlay", diffs: [{ path, diff: "+candidate" }],
      feedback: state === "applied" ? [{ decision: "apply_draft", refinement_id: "candidate" }] : [], proposal_id: null, experiment: null, evaluation: {},
    }];
    if (method === "POST" && path.endsWith("/refinements")) return preparedRevision(body);
    return [];
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByText("Refine a skill"));
  await screen.findByRole("heading", { name: "Narrow the claims" });
  if (!promptWorkspace) await user.selectOptions(screen.getByLabelText("Skill"), target.key);
  const revise = screen.getAllByRole("button", { name: /Revise proposal|Refine these drafts with feedback/ });
  expect(revise).toHaveLength(1);
  await user.click(revise[0]);
  const input = screen.getByRole("textbox", { name: "What should improve?" });
  expect(input).toHaveValue("Narrow the claims");
  await user.clear(input);
  await user.type(input, "Keep the evidence check and only change the wording");
  await user.click(screen.getByRole("button", { name: "Prepare refinement" }));
  await waitFor(() => expect(qaRequest).toHaveBeenCalledWith("/sessions/session/refinements", "POST", expect.objectContaining({
    objective: "Keep the evidence check and only change the wording", parent_id: "candidate", editable_paths: [path],
  })));
  expect(vi.mocked(qaRequest).mock.calls.some(([path]) => path.endsWith("/decision") || path.endsWith("/launch"))).toBe(false);
});

it.each(["failed", "cancelled"])("offers revision after a %s execution", async (status) => {
  vi.mocked(qaRequest).mockImplementation(async (path) =>
    path.endsWith("refinement-targets")
      ? []
      : [
          {
            refinement_id: "cancelled",
            objective: "Cancelled refinement",
            target: { key: "plugin:run-analysis", paths: [], request: {} },
            status: "queued",
            execution_status: status,
            candidate: {},
            feedback: [],
            evaluation: {},
            experiment: null,
          },
        ],
  );
  mount();
  await userEvent.click(screen.getByText("Refine a skill"));
  await screen.findByText("Cancelled refinement");
  expect(screen.getByRole("button", { name: /Revise/ })).toBeInTheDocument();
});

it("keeps rollback available for a metadata-only revoked revision", async () => {
  const user = userEvent.setup();
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    return [{ refinement_id: "revoked", objective: "Evidence unavailable", status: "active",
      active_refinement_id: "revoked", evidence_unavailable: true, candidate: {},
      feedback: [], experiment: null, evaluation: {}, target: {} }];
  });
  mount();
  await user.click(screen.getByText("Refine a skill"));
  await screen.findByText("Evidence unavailable");
  await user.type(screen.getByPlaceholderText("Explain your decision, including quality and regressions."), "Recover default");
  await user.click(screen.getByRole("button", { name: "Roll back" }));
  expect(qaRequest).toHaveBeenCalledWith("/sessions/session/refinements/revoked/decision", "POST", {
    decision: "rollback", reason: "Recover default", expected_active_id: "revoked",
  });
});

it("keeps rollback available for a historical active Prompts revision", async () => {
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    if (path.endsWith("/decision")) return { saved: true };
    return [{ refinement_id: "active-prompt", objective: "Historical Prompts revision", status: "active",
      active_refinement_id: "active-prompt", candidate: {}, feedback: [], experiment: null,
      evaluation: {}, target: { request: { prompt_workspace: true } } }];
  });
  mount();
  await userEvent.click(screen.getByText("Refine a skill"));
  await screen.findByText("Historical Prompts revision");
  await userEvent.type(screen.getByPlaceholderText("Explain your decision, including quality and regressions."), "Restore the previous drafts");
  await userEvent.click(screen.getByRole("button", { name: "Roll back" }));
  await waitFor(() => expect(qaRequest).toHaveBeenCalledWith("/sessions/session/refinements/active-prompt/decision", "POST", {
    decision: "rollback", reason: "Restore the previous drafts", expected_active_id: "active-prompt",
  }));
});

it("withholds adoption while retained review artifacts are unavailable", async () => {
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    return [{ refinement_id: "broken", objective: "Retry retained artifacts", status: "proposed",
      execution_status: "ready", artifact_unavailable: true, candidate: {},
      feedback: [], experiment: null, evaluation: {}, target: {},
      error: "Retained refinement artifacts are unavailable; retry to read them." }];
  });
  mount();
  await userEvent.click(screen.getByText("Refine a skill"));
  await screen.findByText("Retry retained artifacts");
  expect(screen.queryByPlaceholderText("Explain your decision, including quality and regressions.")).not.toBeInTheDocument();
  expect(screen.getByRole("alert")).toHaveTextContent("retry to read them");
});


/** With no timer, the card is the only way back from a storage failure on its one read. */
it("reads retained artifacts again from the card after a storage failure", async () => {
  const saved = { refinement_id: "broken", objective: "Check the evidence", status: "proposed",
    execution_status: "ready", candidate: {}, feedback: [], experiment: null, evaluation: {}, target: {} };
  let reads = 0;
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    reads += 1;
    return [reads === 1 ? { ...saved, artifact_unavailable: true,
      error: "Retained refinement artifacts are unavailable; retry to read them." } : saved];
  });
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByText("Refine a skill"));
  await user.click(await screen.findByRole("button", { name: "Retry artifacts" }));
  await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
  expect(screen.queryByRole("button", { name: "Retry artifacts" })).not.toBeInTheDocument();
});

it("activates an evaluated candidate with review feedback and the expected active revision", async () => {
  const user = userEvent.setup();
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    if (path.endsWith("/decision")) return { saved: true };
    return [{
      refinement_id: "reviewed", objective: "Improve checked claims", status: "proposed",
      execution_status: "ready", candidate: { rationale: "Require checked sources" },
      diffs: [], feedback: [], experiment: null, target: {},
      evaluation: { group_ids: ["baseline", "candidate"] },
      active_refinement_id: "previous",
    }];
  });
  mount();
  await user.click(screen.getByText("Refine a skill"));
  const activate = await screen.findByRole("button", { name: "Activate privately after review" });
  expect(activate).toBeDisabled();
  await user.type(
    screen.getByPlaceholderText("Explain your decision, including quality and regressions."),
    "Reviewed both arms; no regressions",
  );
  expect(activate).toBeEnabled();
  await user.click(activate);
  await waitFor(() => expect(qaRequest).toHaveBeenCalledWith(
    "/sessions/session/refinements/reviewed/decision", "POST", {
      decision: "activate", reason: "Reviewed both arms; no regressions",
      expected_active_id: "previous",
    },
  ));
});


it.each([undefined, "benchmark"])("offers eligible evaluation benchmarks for target %s", async (targetBenchmark) => {
  vi.mocked(fetchCustomBenchmarks).mockResolvedValue([
    { benchmarkId: "public", name: "Public cases", visibility: "public" },
    { benchmarkId: "benchmark", name: "Target cases", visibility: "private" },
    { benchmarkId: "other", name: "Other cases", visibility: "private" },
  ] as CustomBenchmark[]);
  vi.mocked(fetchCustomBenchmark).mockResolvedValue(
    { benchmarkId: "benchmark", name: "Target cases", visibility: "private" } as CustomBenchmark,
  );
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    return [{ refinement_id: "eval", objective: "Choose compatible cases", status: "proposed",
      candidate: {}, diffs: [], feedback: [], experiment: null, evaluation: {},
      target: { key: targetBenchmark ? "benchmark:benchmark" : "plugin:run-analysis", benchmark_id: targetBenchmark },
    }];
  });
  mount();
  await userEvent.click(screen.getByText("Refine a skill"));
  await screen.findByRole("option", { name: "Target cases" });
  expect(screen.queryByRole("option", { name: "Public cases" })).not.toBeInTheDocument();
  if (targetBenchmark) expect(screen.queryByRole("option", { name: "Other cases" })).not.toBeInTheDocument();
  else expect(screen.getByRole("option", { name: "Other cases" })).toBeInTheDocument();
});


it("offers a target benchmark absent from the caller's own list", async () => {
  // An admin refines benchmarks other accounts own; the list holds only their own.
  vi.mocked(fetchCustomBenchmarks).mockResolvedValue([]);
  vi.mocked(fetchCustomBenchmark).mockResolvedValue(
    { benchmarkId: "benchmark", name: "Someone else's cases", visibility: "private" } as CustomBenchmark,
  );
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    return [{ refinement_id: "eval", objective: "Evaluate in place", status: "proposed",
      candidate: {}, diffs: [], feedback: [], experiment: null, evaluation: {},
      target: { key: "benchmark:benchmark", benchmark_id: "benchmark" },
    }];
  });
  mount();
  await userEvent.click(screen.getByText("Refine a skill"));
  expect(await screen.findByRole("option", { name: "Someone else's cases" })).toBeInTheDocument();
  expect(fetchCustomBenchmark).toHaveBeenCalledWith("benchmark", expect.any(AbortSignal));
});

it("offers no archived target benchmark", async () => {
  vi.mocked(fetchCustomBenchmarks).mockResolvedValue([]);
  const archived = {
    benchmarkId: "benchmark", name: "Retired cases", visibility: "private", archivedAt: "2026-11-01T12:00:00Z",
  } as CustomBenchmark;
  vi.mocked(fetchCustomBenchmark).mockReset();
  vi.mocked(fetchCustomBenchmark).mockResolvedValue(archived);
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    return [{ refinement_id: "eval", objective: "Evaluate in place", status: "proposed",
      candidate: {}, diffs: [], feedback: [], experiment: null, evaluation: {},
      target: { key: "benchmark:benchmark", benchmark_id: "benchmark" },
    }];
  });
  mount();
  await userEvent.click(screen.getByText("Refine a skill"));
  await waitFor(() => expect(fetchCustomBenchmark).toHaveBeenCalled());
  await act(async () => {
    await vi.mocked(fetchCustomBenchmark).mock.results[0]?.value;
  });
  expect(screen.queryByRole("option", { name: "Retired cases" })).not.toBeInTheDocument();
});


it("pages evaluation tasks and retains at most 200 selections across pages", async () => {
  expect([EVAL_TASK_PAGE_SIZE, MAX_EVAL_TASKS]).toEqual([100, 200]);
  Object.assign(picker, { page: 2, max: 4 });
  onTestFinished(() => { Object.assign(picker, { page: undefined, max: undefined }); });
  vi.mocked(fetchCustomBenchmarks).mockResolvedValue([
    { benchmarkId: "benchmark", name: "Target cases", visibility: "private" },
  ] as CustomBenchmark[]);
  vi.mocked(fetchCustomBenchmarkMembers).mockClear();
  vi.mocked(fetchCustomBenchmarkMembers).mockImplementation(async (_id, options) => ({
    items: Array.from({ length: Math.min(options?.limit ?? 100, 5 - (options?.offset ?? 0)) }, (_, index) => ({
      ordinal: index + (options?.offset ?? 0), runCount: 0,
      task: { ...forkedCopy(`task-${index + (options?.offset ?? 0)}`),
        name: `Case ${index + (options?.offset ?? 0)}` },
    })), total: 5, limit: options?.limit ?? 100, offset: options?.offset ?? 0,
  }));
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    return [{ refinement_id: "eval", objective: "Choose bounded cases", status: "proposed",
      candidate: {}, diffs: [], feedback: [], experiment: null, evaluation: {}, target: {} }];
  });
  mount();
  await userEvent.click(screen.getByText("Refine a skill"));
  await screen.findByLabelText("Case 0");
  expect(fetchCustomBenchmarkMembers).toHaveBeenCalledTimes(1);
  expect(screen.getAllByRole("checkbox", { name: /^Case / })).toHaveLength(2);
  for (const checkbox of screen.getAllByRole("checkbox", { name: /^Case / })) await userEvent.click(checkbox);
  await userEvent.click(screen.getByRole("button", { name: "Next tasks" }));
  await screen.findByLabelText("Case 2");
  for (const checkbox of screen.getAllByRole("checkbox", { name: /^Case / })) await userEvent.click(checkbox);
  await userEvent.click(screen.getByRole("button", { name: "Next tasks" }));
  expect(await screen.findByLabelText("Case 4")).toBeDisabled();
  await userEvent.click(screen.getByRole("button", { name: "Previous tasks" }));
  expect(await screen.findByLabelText("Case 2")).toBeChecked();
  await userEvent.click(screen.getByRole("button", { name: "Configure baseline / candidate comparison" }));
  expect(qaRequest).toHaveBeenCalledWith("/sessions/session/refinements/eval/experiment", "POST", {
    benchmark_id: "benchmark", task_ids: Array.from({ length: 4 }, (_, i) => `task-${i}`),
  });
});


it("defaults to every enabled Prompts skill without saved file choices and permits narrowing", async () => {
  const user = userEvent.setup();
  vi.mocked(qaRequest).mockImplementation(async (path, method, body) => {
    if (path.endsWith("refinement-targets")) return [{
      key: "benchmark:benchmark", label: "Benchmark Prompts skills", prompt_workspace: true,
      paths: ["review-orchestrator/SKILL.md", "review-security/SKILL.md"],
    }];
    if (method === "POST" && path.endsWith("/refinements")) return preparedRevision(body);
    return [];
  });
  mount();
  await user.click(screen.getByText("Refine a skill"));
  const orchestrator = await screen.findByLabelText("review-orchestrator/SKILL.md");
  expect(orchestrator).toBeChecked();
  expect(screen.getByLabelText("review-security/SKILL.md")).toBeChecked();
  expect(screen.getByRole("group", { name: "review-orchestrator" })).toBeInTheDocument();
  expect(screen.queryByRole("option", { name: "Run analysis" })).not.toBeInTheDocument();
  expect(screen.queryByText(/upload the complete skill/)).not.toBeInTheDocument();
  await user.click(screen.getByLabelText("review-security"));
  await user.type(screen.getByLabelText("What should improve?"), "Check cited evidence");
  await user.click(screen.getByRole("button", { name: "Prepare refinement" }));
  await waitFor(() => expect(qaRequest).toHaveBeenCalledWith(
    "/sessions/session/refinements", "POST", expect.objectContaining({
      prompt_workspace: true, plugin: null, overlay_id: null,
      editable_paths: ["review-orchestrator/SKILL.md"],
    }),
  ));
});

/** Task instruction paths as Prompts lists them (Task QA, 2026-10-19): repo-relative and deep. */
it("lists every file in a scrolling list that names files below their shared folder", async () => {
  const user = userEvent.setup();
  const root = "packages/plugins/code-review/evals/team-tasks/ge-x766-llm-judge";
  const paths = [`${root}/instruction.md`, `${root}/steps/architecture/instruction.md`, `${root}/steps/validator/instruction.md`];
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [{
      key: "benchmark:benchmark", label: "Benchmark Prompts skills", prompt_workspace: true, paths,
    }];
    return [];
  });
  mount();
  await user.click(screen.getByText("Refine a skill"));
  await user.click(await screen.findByText(/^Skill files ·/));
  const list = await screen.findByRole("region", { name: "Skill files" });
  const architecture = within(list).getByRole("checkbox", { name: paths[1] });
  expect(architecture).toBeChecked();
  expect(architecture.closest("label")).toHaveTextContent(/^steps\/architecture\/instruction\.md$/);
  expect(within(list).getByRole("group", { name: "packages" })).toHaveTextContent(`${root}/`);
  expect(within(list).getByText("3/3")).toBeInTheDocument();
  await user.click(architecture);
  expect(within(list).getByText("2/3")).toBeInTheDocument();
});

it.each(["SKILL.md", "references/checklist.md"])("uses the sticky Prompts selection for editable %s while retaining all enabled skills", async (file) => {
  const user = userEvent.setup();
  const selected = `review-orchestrator/${file}`;
  vi.mocked(qaRequest).mockImplementation(async (path, method, body) => {
    if (path.endsWith("refinement-targets")) return [{
      key: "benchmark:benchmark", label: "Benchmark Prompts skills", prompt_workspace: true,
      paths: ["review-orchestrator/SKILL.md", "review-orchestrator/references/checklist.md", "review-security/SKILL.md"],
      default_paths: [selected],
    }];
    if (method === "POST" && path.endsWith("/refinements")) return preparedRevision(body);
    return [];
  });
  mount();
  await user.click(screen.getByText("Refine a skill"));
  expect(await screen.findByLabelText(selected)).toBeChecked();
  expect(screen.getByLabelText("review-orchestrator")).toBePartiallyChecked();
  expect(screen.getByLabelText("review-security/SKILL.md")).not.toBeChecked();
  const other = file === "SKILL.md" ? "references/checklist.md" : "SKILL.md";
  expect(screen.getByLabelText(`review-orchestrator/${other}`)).not.toBeChecked();
  expect(screen.getByText("Skills from Prompts · 2 enabled")).toBeInTheDocument();
  await user.type(screen.getByLabelText("What should improve?"), "Check cited evidence");
  await user.click(screen.getByRole("button", { name: "Prepare refinement" }));
  await waitFor(() => expect(qaRequest).toHaveBeenCalledWith(
    "/sessions/session/refinements", "POST", expect.objectContaining({ editable_paths: [selected] }),
  ));
});

it("refreshes saved Prompts defaults and clears local overrides after persisted choices change", async () => {
  const user = userEvent.setup();
  let defaults: string[] = [];
  vi.mocked(qaRequest).mockImplementation(async (path) => path.endsWith("refinement-targets") ? [{
    key: "benchmark:benchmark", label: "Benchmark Prompts skills", prompt_workspace: true,
    paths: ["review-orchestrator/SKILL.md", "review-orchestrator/CITATIONS.md"], default_paths: defaults,
  }] : []);
  const { client } = mount();
  await user.click(screen.getByText("Refine a skill"));
  const skill = await screen.findByLabelText("review-orchestrator/SKILL.md");
  expect(skill).not.toBeChecked();
  await user.type(screen.getByLabelText("What should improve?"), "Check evidence");
  expect(screen.getByRole("button", { name: "Prepare refinement" })).toBeDisabled();
  defaults = ["review-orchestrator/SKILL.md"];
  await act(async () => { await client.invalidateQueries({ queryKey: ["refinement-targets"] }); });
  await waitFor(() => expect(skill).toBeChecked());
  await user.click(skill);
  expect(skill).not.toBeChecked();
  defaults = ["review-orchestrator/CITATIONS.md"];
  await act(async () => { await client.invalidateQueries({ queryKey: ["refinement-targets"] }); });
  await waitFor(() => expect(screen.getByLabelText("review-orchestrator/CITATIONS.md")).toBeChecked());
  defaults = ["review-orchestrator/SKILL.md"];
  await act(async () => { await client.invalidateQueries({ queryKey: ["refinement-targets"] }); });
  await waitFor(() => expect(skill).toBeChecked());
});

it("reconciles a narrowed file selection when Prompt targets refresh", async () => {
  const user = userEvent.setup();
  let currentTargets = [{
    key: "benchmark:benchmark", label: "Benchmark Prompts skills", prompt_workspace: true,
    paths: ["review-orchestrator/SKILL.md", "review-security/SKILL.md"],
  }];
  vi.mocked(qaRequest).mockImplementation(async (path, method, body) => {
    if (path.endsWith("refinement-targets")) return currentTargets;
    if (path.includes("/refinements?")) return [];
    if (method === "POST" && path.endsWith("/refinements")) return preparedRevision(body);
    return [];
  });
  const { client } = mount();
  await user.click(screen.getByText("Refine a skill"));
  const orchestrator = await screen.findByLabelText("review-orchestrator/SKILL.md");
  await user.click(screen.getByLabelText("review-security/SKILL.md"));
  expect(orchestrator).toBeChecked();
  await user.type(screen.getByLabelText("What should improve?"), "Check the cited evidence");

  currentTargets = [{
    key: "benchmark:benchmark", label: "Benchmark Prompts skills", prompt_workspace: true,
    paths: ["review-security/SKILL.md", "review-security/EXAMPLES.md", "review-new/SKILL.md"],
  }];
  await act(async () => {
    await client.invalidateQueries({ queryKey: ["refinement-targets"] });
  });

  await screen.findByLabelText("review-new/SKILL.md");
  expect(screen.queryByLabelText("review-orchestrator/SKILL.md")).not.toBeInTheDocument();
  expect(screen.getByLabelText("review-security/SKILL.md")).not.toBeChecked();
  expect(screen.getByLabelText("review-security/EXAMPLES.md")).not.toBeChecked();
  expect(screen.getByLabelText("review-new/SKILL.md")).not.toBeChecked();
  expect(screen.getByRole("group", { name: "review-security" })).toHaveTextContent("0/2");
  expect(screen.getByRole("group", { name: "review-new" })).toHaveTextContent("0/1");
  expect(screen.getByLabelText("What should improve?")).toHaveValue("Check the cited evidence");

  await user.click(screen.getByLabelText("review-security/SKILL.md"));
  await user.click(screen.getByRole("button", { name: "Prepare refinement" }));
  await waitFor(() => expect(qaRequest).toHaveBeenCalledWith(
    "/sessions/session/refinements", "POST", expect.objectContaining({
      editable_paths: ["review-security/SKILL.md"],
    }),
  ));
});

it("shows target loading errors and lets the user retry", async () => {
  let targetRequests = 0;
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) {
      targetRequests += 1;
      if (targetRequests === 1) throw new Error("Workspace access failed");
      return [{
        key: "benchmark:benchmark", label: "Benchmark Prompts skills", prompt_workspace: true,
        paths: ["review-orchestrator/SKILL.md"],
      }];
    }
    return [];
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByText("Refine a skill"));
  expect(await screen.findByRole("alert")).toHaveTextContent("Workspace access failed");
  await user.click(screen.getByRole("button", { name: "Retry loading skills" }));
  expect(await screen.findByLabelText("review-orchestrator/SKILL.md")).toBeChecked();
  await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
});

/** A slow skills read shows progress on the button that started it. */
it("shows progress while Revise with feedback reloads the skills", async () => {
  let release!: () => void;
  const held = new Promise<void>((resolve) => { release = resolve; });
  let targetReads = 0;
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) {
      targetReads += 1;
      if (targetReads > 1) await held;
      return [{
        key: "benchmark:benchmark", label: "Benchmark Prompts skills", prompt_workspace: true,
        paths: ["review-security/SKILL.md"],
      }];
    }
    if (path.includes("/refinements?")) return [{
      refinement_id: "historical", objective: "Check the evidence", target: {
        key: "benchmark:benchmark", paths: ["review-security/SKILL.md"],
        request: { prompt_workspace: true },
      },
      status: "prepared", execution_status: "failed", error: null,
      active_refinement_id: null, candidate: {}, feedback: [], proposal_id: null,
      experiment: null, evaluation: {},
    }];
    return [];
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByText("Refine a skill"));
  await user.click(await screen.findByRole("button", { name: "Revise with feedback" }));
  expect(await screen.findByRole("button", { name: "Loading skills…" })).toBeDisabled();
  release();
  await screen.findByText(/Using feedback from revision historic/);
});

/** An inline card keeps its saved feedback when a history filter hides its revision. */
it("revises an inline proposal whatever history shows", async () => {
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [{
      key: "benchmark:benchmark", label: "Benchmark Prompts skills", prompt_workspace: true,
      paths: ["review-security/SKILL.md"],
    }];
    if (path.includes("active_only=true")) return [];
    const saved = {
      objective: "Check the evidence", target: {
        key: "benchmark:benchmark", paths: ["review-security/SKILL.md"],
        request: { prompt_workspace: true },
      },
      execution_status: "ready", error: null, active_refinement_id: null, candidate: {},
      proposal_id: null, experiment: null, evaluation: {},
    };
    if (path.includes("/refinements?")) return [
      { ...saved, refinement_id: "newer", status: "proposed", feedback: [] },
      { ...saved, refinement_id: "older", status: "rejected", feedback: [{ decision: "reject", reason: "Too broad" }] },
    ];
    return [];
  });
  const slot = document.body.appendChild(document.createElement("div"));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <Refinement row={row} benchmarkId="benchmark" onObjectiveChange={() => {}} revisionSlots={new Map([["older", slot]])} />
    </QueryClientProvider>,
  );
  const user = userEvent.setup();
  try {
    await user.click(screen.getByText("Refine a skill"));
    await user.click(await screen.findByText("Refinement history · newest first"));
    await user.click(screen.getByRole("checkbox", { name: "Currently active only" }));
    await user.click(await screen.findByText(/^Earlier proposal/));
    await user.click(await screen.findByRole("button", { name: "Revise with feedback" }));
    expect(await screen.findByText(/Using feedback from revision older/)).toBeInTheDocument();
  } finally {
    slot.remove();
  }
});

it("refuses to revise a historical Prompts refinement with disabled files", async () => {
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [{
      key: "benchmark:benchmark", label: "Benchmark Prompts skills", prompt_workspace: true,
      paths: ["review-security/SKILL.md"],
    }];
    if (path.includes("/refinements?")) return [{
      refinement_id: "historical", objective: "Check the evidence", target: {
        key: "benchmark:benchmark", paths: ["review-security/SKILL.md", "disabled/SKILL.md"],
        request: { prompt_workspace: true },
      },
      status: "prepared", execution_status: "cancelled", error: null,
      active_refinement_id: null, candidate: {}, feedback: [], proposal_id: null,
      experiment: null, evaluation: {},
    }];
    return [];
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByText("Refine a skill"));
  await user.click(await screen.findByRole("button", { name: "Revise with feedback" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("files no longer enabled in Prompts");
  expect(screen.queryByText(/Using feedback from revision historic/)).not.toBeInTheDocument();
  expect(screen.getByLabelText("review-security/SKILL.md")).toBeChecked();
});

it("clears an ineligible revision parent after targets change while retaining the objective", async () => {
  const user = userEvent.setup();
  let currentTargets = [{
    key: "benchmark:benchmark", label: "Benchmark Prompts skills", prompt_workspace: true,
    paths: ["review-orchestrator/SKILL.md", "review-security/SKILL.md"],
  }];
  vi.mocked(qaRequest).mockImplementation(async (path, method, body) => {
    if (path.endsWith("refinement-targets")) return currentTargets;
    if (path.includes("/refinements?")) return [{
      refinement_id: "historical", objective: "Check the evidence", target: {
        key: "benchmark:benchmark", paths: ["review-orchestrator/SKILL.md"],
        request: { prompt_workspace: true },
      },
      status: "failed", execution_status: "cancelled", error: null,
      active_refinement_id: null, candidate: {}, feedback: [], proposal_id: null,
      experiment: null, evaluation: {},
    }];
    if (method === "POST" && path.endsWith("/refinements")) return preparedRevision(body);
    return [];
  });
  const { client } = mount();
  await user.click(screen.getByText("Refine a skill"));
  await user.click(await screen.findByRole("button", { name: "Revise with feedback" }));
  expect(screen.getByText(/Using feedback from revision historic/)).toBeInTheDocument();

  currentTargets = [{
    key: "benchmark:benchmark", label: "Benchmark Prompts skills", prompt_workspace: true,
    paths: ["review-security/SKILL.md"],
  }];
  await act(async () => {
    await client.invalidateQueries({ queryKey: ["refinement-targets"] });
  });

  await screen.findByLabelText("review-security/SKILL.md");
  expect(screen.queryByText(/Using feedback from revision historic/)).not.toBeInTheDocument();
  expect(screen.getByLabelText("What should improve?")).toHaveValue("Check the evidence");
  await user.click(screen.getByLabelText("review-security/SKILL.md"));
  await user.click(screen.getByRole("button", { name: "Prepare refinement" }));
  await waitFor(() => expect(qaRequest).toHaveBeenCalledWith(
    "/sessions/session/refinements", "POST", expect.objectContaining({
      parent_id: null, editable_paths: ["review-security/SKILL.md"],
    }),
  ));
});

it("links a refinement launch refused for spent credit to the balance", async () => {
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("/launch")) throw new Error(CREDIT_REFUSAL);
    if (path.includes("/refinements?")) return [preparedRevision({ objective: "Check the evidence", plugin: "run-analysis", editable_paths: [] })];
    return [];
  });
  const user = userEvent.setup();
  mount();
  await user.click(screen.getByText("Refine a skill"));
  await user.click(await screen.findByRole("button", { name: "Launch refinement" }));
  await expectUsageAlert();
});
