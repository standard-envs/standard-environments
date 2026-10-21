import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { useRef, useState } from "react";
import { qaRequest, type QaSession } from "@/data/task-qa-client";
import { Refinement, type RefinementHandle } from "./refinement";
import { forkedCopy } from "@/data/test-support";
import { fetchCustomBenchmarks, fetchCustomBenchmarkMembers, type CustomBenchmark } from "@/data/custom-benchmarks-client";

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
const row: QaSession = { session_id: "session", context_revision: 4,
  context: { task_ids: [], group_ids: [], job_ids: [], analysis_ids: [], editable_paths: [] },
  title: "Refine skills", status: "idle", model: "codex", error: null, cursor: 0,
  turns: [], proposals: [], artifacts: [] };

/** Match the preparation wire response before history adds evaluation details. */
function preparedRevision(body: unknown) {
  const request = body as { objective: string; prompt_workspace: boolean; plugin: string | null; overlay_id: string | null; editable_paths: string[] };
  return { refinement_id: "revision", objective: request.objective, status: "prepared",
    target: { key: "target", benchmark_id: "benchmark", request, paths: request.editable_paths },
    candidate: {}, feedback: [], proposal_id: null, execution_status: null, error: null };
}

/** Supply the shared composer contract without the conversation runtime. */
function RefinementComposer({ session = row }: { session?: QaSession }) {
  const ref = useRef<RefinementHandle>(null);
  const [objective, setObjective] = useState("");
  const [available, setAvailable] = useState(false);
  return <>
    <Refinement ref={ref} row={session} benchmarkId="benchmark" onObjectiveChange={setObjective} onAvailabilityChange={setAvailable} />
    <label>What should improve?<textarea value={objective} onChange={(event) => setObjective(event.target.value)} /></label>
    <button disabled={!available || !objective.trim()} onClick={() => void ref.current?.prepare(objective)}>Prepare refinement</button>
  </>;
}

/** Keep query ownership scoped to one rendered conversation. */
function mount(queryDefaults: { staleTime?: number; refetchOnWindowFocus?: boolean } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, ...queryDefaults } } });
  const view = render(
    <QueryClientProvider client={client}>
      <RefinementComposer />
    </QueryClientProvider>,
  );
  return { client, ...view };
}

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
    if (path.split("?")[0].endsWith("/refresh")) return [];
    if (method === "POST") return preparedRevision(body);
    return [];
  });
  mount();
  await user.click(screen.getByText("Refine a skill"));
  await screen.findByRole("option", { name: "Analysis" });
  expect(screen.getByRole("link", { name: "Settings → Plugins → Skill refinement" })).toHaveAttribute("href", "/settings?section=plugins");
  expect(qaRequest).toHaveBeenCalledWith(
    "/sessions/session/refinements/refresh?offset=0&limit=20&active_only=false", "POST", undefined, expect.any(AbortSignal),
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
    if (path.split("?")[0].endsWith("/refresh")) return [];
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
    if (path.includes("/refinements/refresh")) return [];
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
    if (path.split("?")[0].endsWith("/refresh")) return [{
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
      error: "Retained refinement artifacts are unavailable; retry refresh." }];
  });
  mount();
  await userEvent.click(screen.getByText("Refine a skill"));
  await screen.findByText("Retry retained artifacts");
  expect(screen.queryByPlaceholderText("Explain your decision, including quality and regressions.")).not.toBeInTheDocument();
  expect(screen.getByRole("alert")).toHaveTextContent("retry refresh");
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


it("pages evaluation tasks and retains at most 200 selections across pages", async () => {
  vi.mocked(fetchCustomBenchmarks).mockResolvedValue([
    { benchmarkId: "benchmark", name: "Target cases", visibility: "private" },
  ] as CustomBenchmark[]);
  vi.mocked(fetchCustomBenchmarkMembers).mockClear();
  vi.mocked(fetchCustomBenchmarkMembers).mockImplementation(async (_id, options) => ({
    items: Array.from({ length: Math.min(options?.limit ?? 100, 201 - (options?.offset ?? 0)) }, (_, index) => ({
      ordinal: index + (options?.offset ?? 0), runCount: 0,
      task: { ...forkedCopy(`task-${index + (options?.offset ?? 0)}`),
        name: `Case ${index + (options?.offset ?? 0)}` },
    })), total: 201, limit: options?.limit ?? 100, offset: options?.offset ?? 0,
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
  expect(screen.getAllByRole("checkbox", { name: /^Case / })).toHaveLength(100);
  for (const checkbox of screen.getAllByRole("checkbox", { name: /^Case / })) fireEvent.click(checkbox);
  await userEvent.click(screen.getByRole("button", { name: "Next tasks" }));
  await screen.findByLabelText("Case 100");
  for (const checkbox of screen.getAllByRole("checkbox", { name: /^Case / })) fireEvent.click(checkbox);
  await userEvent.click(screen.getByRole("button", { name: "Next tasks" }));
  expect(await screen.findByLabelText("Case 200")).toBeDisabled();
  await userEvent.click(screen.getByRole("button", { name: "Previous tasks" }));
  expect(await screen.findByLabelText("Case 100")).toBeChecked();
  await userEvent.click(screen.getByRole("button", { name: "Configure baseline / candidate comparison" }));
  expect(qaRequest).toHaveBeenCalledWith("/sessions/session/refinements/eval/experiment", "POST", {
    benchmark_id: "benchmark", task_ids: Array.from({ length: 200 }, (_, i) => `task-${i}`),
  });
});


/** Browsing an older proposal is explicit and does not activate or prepare it. */
it("defaults history to its latest revision and opens older revisions explicitly", async () => {
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    return ["Latest objective", "Older objective"].map((objective, index) => ({
      refinement_id: `revision-${index}`, objective, status: "prepared", candidate: {},
      feedback: [], experiment: null, evaluation: {}, target: {},
    }));
  });
  mount();
  await userEvent.click(screen.getByText("Refine a skill"));
  await screen.findByText("Latest objective");
  expect(screen.queryByText("Older objective")).not.toBeInTheDocument();
  await userEvent.click(screen.getByText("Refinement history · newest first"));
  await userEvent.selectOptions(screen.getByLabelText("Saved revision"), "revision-1");
  expect(screen.getByRole("heading", { name: "Older objective" })).toBeInTheDocument();
  expect(within(screen.getByRole("region", { name: "Current proposal" })).getByRole("heading", { name: "Latest objective" })).toBeInTheDocument();
  expect(screen.getAllByRole("heading", { name: "Latest objective" })).toHaveLength(1);
  expect(vi.mocked(qaRequest).mock.calls.some(([path]) => path.endsWith("/launch") || path.endsWith("/decision") || path.endsWith("/refinements"))).toBe(false);
});

/** A restored conversation keeps its newest proposal visible without opening the selector history. */
it("restores the newest proposal as the current card after remount", async () => {
  let objective = "First saved proposal";
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    return [{ ...preparedRevision({ objective, editable_paths: [], prompt_workspace: true }), refinement_id: objective }];
  });
  const view = mount();
  expect(await screen.findByRole("region", { name: "Current proposal" })).toHaveTextContent("First saved proposal");
  view.unmount();
  objective = "Newest saved proposal";
  mount();
  const current = await screen.findByRole("region", { name: "Current proposal" });
  expect(within(current).getByRole("heading", { name: "Newest saved proposal" })).toBeInTheDocument();
  expect(screen.getAllByRole("heading", { name: "Newest saved proposal" })).toHaveLength(1);
  expect(screen.getByText("Refine a skill").closest("details")).not.toHaveAttribute("open");
  expect(vi.mocked(qaRequest).mock.calls.some(([path]) => path.endsWith("/launch") || path.endsWith("/decision"))).toBe(false);
});

/** Explicitly opening history refreshes a stable shared page even while its cache is fresh. */
it("refreshes the shared first page when saved history opens", async () => {
  const revision = preparedRevision({ objective: "First saved proposal", editable_paths: [], prompt_workspace: true });
  let history = [revision];
  vi.mocked(qaRequest).mockImplementation(async (path) => path.endsWith("refinement-targets") ? [] : history);
  const reads = () => vi.mocked(qaRequest).mock.calls.filter(([path]) => path.includes("/refinements/refresh")).length;
  const user = userEvent.setup();
  const { client } = mount({ staleTime: 30_000, refetchOnWindowFocus: false });
  await screen.findByRole("heading", { name: revision.objective });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(reads()).toBe(1);
  history = [{ ...revision, refinement_id: "remote", objective: "Newer proposal from another tab" }, revision];
  await user.click(screen.getByText("Refine a skill"));
  await user.click(screen.getByText("Refinement history · newest first"));
  await waitFor(() => expect(reads()).toBe(2));
  expect(within(screen.getByRole("region", { name: "Current proposal" })).getByRole("heading", { name: history[0].objective })).toBeInTheDocument();
  await user.click(screen.getByText("Refinement history · newest first"));
  history = [{ ...revision, refinement_id: "newest", objective: "Newest proposal after reopening history" }, ...history];
  await user.click(screen.getByText("Refinement history · newest first"));
  await waitFor(() => expect(reads()).toBe(3));
  expect(within(screen.getByRole("region", { name: "Current proposal" })).getByRole("heading", { name: history[0].objective })).toBeInTheDocument();
});

/** A local proposal survives history lag, then yields to newer revisions from another tab. */
it("reconciles a prepared proposal after server history contains it", async () => {
  const local = preparedRevision({ objective: "Local proposal", editable_paths: ["review/SKILL.md"], prompt_workspace: true });
  const remote = { ...local, refinement_id: "remote", objective: "Newer proposal from another tab" };
  let history: typeof local[] = [];
  vi.mocked(qaRequest).mockImplementation(async (path, _method, body) => {
    if (path.endsWith("refinement-targets")) return [{ key: "prompts", label: "Prompts", prompt_workspace: true,
      paths: ["review/SKILL.md"], default_paths: ["review/SKILL.md"] }];
    if (path.split("?")[0].endsWith("/refresh")) return history;
    if (path.endsWith("/refinements")) return preparedRevision(body);
    return [];
  });
  const user = userEvent.setup();
  const { client } = mount();
  await user.click(screen.getByText("Refine a skill"));
  await screen.findByLabelText("review/SKILL.md");
  await user.type(screen.getByLabelText("What should improve?"), local.objective);
  await user.click(screen.getByRole("button", { name: "Prepare refinement" }));
  const current = await screen.findByRole("region", { name: "Current proposal" });
  await waitFor(() => expect(client.isFetching({ queryKey: ["refinements", row.session_id] })).toBe(0));
  expect(within(current).getByRole("heading", { name: local.objective })).toBeInTheDocument();

  history = [local];
  await act(async () => { await client.invalidateQueries({ queryKey: ["refinements", row.session_id] }); });
  history = [remote, local];
  await act(async () => { await client.invalidateQueries({ queryKey: ["refinements", row.session_id] }); });

  expect(within(current).getByRole("heading", { name: remote.objective })).toBeInTheDocument();
  expect(within(current).queryByRole("heading", { name: local.objective })).not.toBeInTheDocument();
  history = [remote];
  await act(async () => { await client.invalidateQueries({ queryKey: ["refinements", row.session_id] }); });
  expect(within(current).getByRole("heading", { name: remote.objective })).toBeInTheDocument();
  expect(vi.mocked(qaRequest).mock.calls.some(([path]) => path.endsWith("/launch") || path.endsWith("/decision"))).toBe(false);
});

/** Failed proposal reads stay visible outside collapsed controls and can be retried. */
it("shows and retries restored proposal failures with collapsed controls", async () => {
  const proposal = preparedRevision({ objective: "Restored proposal", editable_paths: [], prompt_workspace: true });
  let available = false;
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    if (!available) throw new Error("Proposal service unavailable");
    return [proposal];
  });
  const user = userEvent.setup();
  mount();

  const alert = await screen.findByRole("alert");
  const controls = screen.getByText("Refine a skill").closest("details");
  expect(controls).not.toHaveAttribute("open");
  expect(controls).not.toContainElement(alert);
  expect(alert).toHaveTextContent("Proposal service unavailable");
  await user.click(screen.getByText("Refine a skill"));
  expect(vi.mocked(qaRequest).mock.calls.filter(([path]) => path.includes("/refinements/refresh"))).toHaveLength(1);
  expect(screen.getAllByRole("alert")).toHaveLength(1);

  available = true;
  await user.click(screen.getByRole("button", { name: "Retry current proposal" }));

  expect(await screen.findByRole("region", { name: "Current proposal" })).toHaveTextContent("Restored proposal");
  await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
});

/** Restored proposal actions load their file choices before checking eligibility. */
it("loads skills before revising a restored proposal with collapsed controls", async () => {
  const candidate = { ...preparedRevision({ objective: "Restored proposal", editable_paths: ["review/SKILL.md"], prompt_workspace: true }),
    refinement_id: "candidate", status: "proposed" };
  const options = [{ key: "prompts", label: "Prompts", prompt_workspace: true, paths: ["review/SKILL.md"] }];
  let finish!: (value: typeof options) => void;
  const loading = new Promise<typeof options>((resolve) => { finish = resolve; });
  vi.mocked(qaRequest).mockImplementation(async (path, _method, body) => {
    if (path.endsWith("refinement-targets")) return loading;
    if (path.endsWith("/refinements")) return preparedRevision(body);
    return [candidate];
  });
  const user = userEvent.setup();
  mount();
  await screen.findByRole("region", { name: "Current proposal" });
  expect(screen.getByText("Refine a skill").closest("details")).not.toHaveAttribute("open");
  expect(vi.mocked(qaRequest).mock.calls.some(([path]) => path.endsWith("refinement-targets"))).toBe(false);
  try {
    await user.click(screen.getByRole("button", { name: "Revise proposal" }));
    expect(vi.mocked(qaRequest).mock.calls.some(([path]) => path.endsWith("refinement-targets"))).toBe(true);
    expect(screen.queryByText(/outside the current Prompts selection/)).not.toBeInTheDocument();
  } finally { await act(async () => { finish(options); }); }
  expect(screen.getByRole("textbox", { name: "What should improve?" })).toHaveValue("Restored proposal");
  await user.click(screen.getByRole("button", { name: "Prepare refinement" }));
  await waitFor(() => expect(qaRequest).toHaveBeenCalledWith("/sessions/session/refinements", "POST", expect.objectContaining({
    parent_id: "candidate", editable_paths: ["review/SKILL.md"],
  })));
});

/** Revision restoration must recheck server choices even when an earlier selection remains cached. */
it.each(["disabled files", "lookup failure"])("refreshes cached skill choices before revision restoration: %s", async (change) => {
  const candidate = { ...preparedRevision({ objective: "Restored proposal", editable_paths: ["review/SKILL.md"], prompt_workspace: true }),
    refinement_id: "candidate", status: "proposed" };
  let changed = false;
  let targetRequests = 0;
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) {
      targetRequests += 1;
      if (changed && change === "lookup failure") throw new Error("Current skills unavailable");
      return [{ key: "prompts", label: "Prompts", prompt_workspace: true,
        paths: changed ? ["security/SKILL.md"] : ["review/SKILL.md"] }];
    }
    return [candidate];
  });
  const user = userEvent.setup();
  mount({ staleTime: 30_000, refetchOnWindowFocus: false });
  await user.click(screen.getByText("Refine a skill"));
  await screen.findByLabelText("review/SKILL.md");
  expect(targetRequests).toBe(1);
  changed = true;

  await user.click(screen.getByRole("button", { name: "Revise proposal" }));

  expect(await within(screen.getByRole("region", { name: "Current proposal" })).findByRole("alert"))
    .toHaveTextContent(change === "lookup failure" ? "Current skills unavailable" : "files no longer enabled in Prompts");
  expect(targetRequests).toBe(2);
  expect(screen.getByLabelText("What should improve?")).toHaveValue("");
  expect(screen.queryByText(/Using feedback from revision/)).not.toBeInTheDocument();
  if (change === "disabled files") expect(screen.getByLabelText("security/SKILL.md")).toBeChecked();
  expect(vi.mocked(qaRequest).mock.calls.some(([path]) => path.endsWith("/refinements"))).toBe(false);
});

/** Skill lookup failures stay visible on the restored card that initiated the action. */
it("shows restored proposal skill-loading failures beside its revision action", async () => {
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) throw new Error("Could not load the current skills");
    return [{ ...preparedRevision({ objective: "Restored proposal", editable_paths: ["review/SKILL.md"], prompt_workspace: true }), status: "proposed" }];
  });
  const user = userEvent.setup();
  mount();
  const current = await screen.findByRole("region", { name: "Current proposal" });
  await user.click(screen.getByRole("button", { name: "Revise proposal" }));
  expect(await within(current).findByRole("alert")).toHaveTextContent("Could not load the current skills");
  expect(within(current).queryByText(/outside the current Prompts selection/)).not.toBeInTheDocument();
});

/** Current and default history share one five-second refresh schedule. */
it.each(["latest", "older"])("polls the first page once per interval while default history is open (pending: %s)", async (pending) => {
  vi.useFakeTimers();
  const revision = { ...preparedRevision({ objective: "Pending proposal", editable_paths: ["review/SKILL.md"], prompt_workspace: true }), status: "queued", execution_status: "running" };
  const entries = pending === "latest" ? [revision] : [
    { ...revision, refinement_id: "latest", objective: "Latest complete proposal", status: "proposed", execution_status: "ready" }, revision,
  ];
  vi.mocked(qaRequest).mockImplementation(async (path) => path.endsWith("refinement-targets") ? [] : entries);
  const reads = () => vi.mocked(qaRequest).mock.calls.filter(([path]) => path.includes("/refinements/refresh?offset=0&limit=20&active_only=false")).length;
  const { client } = mount();
  try {
    await act(async () => {});
    fireEvent.click(screen.getByText("Refine a skill"));
    await act(async () => {});
    const before = reads();
    await act(async () => { await vi.advanceTimersByTimeAsync(15000); });
    expect(reads() - before).toBe(3);
    expect(screen.getByRole("region", { name: "Current proposal" })).toHaveTextContent(entries[0].objective);
    fireEvent.click(screen.getByText("Refine a skill"));
    await act(async () => {});
    const closed = reads();
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(reads() - closed).toBe(pending === "latest" ? 2 : 0);
  } finally {
    client.clear();
    vi.useRealTimers();
  }
});

/** Both cards poll pending executions and unavailable artifacts; only the current card polls queued preparation. */
it.each(["history", "current"].flatMap((surface) => [
  { execution: "queued", status: "proposed", artifact: false, polls: true },
  { execution: "launched", status: "proposed", artifact: false, polls: true },
  { execution: "running", status: "proposed", artifact: false, polls: true },
  { execution: "ready", status: "proposed", artifact: false, polls: false },
  { execution: "failed", status: "failed", artifact: false, polls: false },
  { execution: "cancelled", status: "cancelled", artifact: false, polls: false },
  { execution: null, status: "prepared", artifact: false, polls: false },
  { execution: "ready", status: "proposed", artifact: true, polls: true },
  { execution: null, status: "queued", artifact: false, polls: surface === "current" },
].map((state) => ({ surface, ...state }))))("refreshes $surface with execution=$execution, status=$status, artifact=$artifact", async ({ surface, execution, status, artifact, polls }) => {
  vi.useFakeTimers();
  const prepared = preparedRevision({ objective: "Follow the launched execution", editable_paths: ["review/SKILL.md"], prompt_workspace: true });
  const refreshed = { ...prepared, status, execution_status: execution, artifact_unavailable: artifact };
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [{ key: "prompts", prompt_workspace: true, label: "Prompts", paths: ["review/SKILL.md"] }];
    if (path.endsWith("/refinements")) return prepared;
    if (surface === "history") return path.includes("offset=20")
      ? [{ ...refreshed, refinement_id: "older" }]
      : Array.from({ length: 20 }, (_, index) => ({ ...prepared, refinement_id: `recent-${index}` }));
    return [refreshed];
  });
  try {
    mount();
    await act(async () => {
      fireEvent.click(screen.getByText("Refine a skill"));
      await vi.advanceTimersByTimeAsync(10);
    });
    if (surface === "current") {
      fireEvent.change(screen.getByRole("textbox", { name: "What should improve?" }), { target: { value: "Follow the launched execution" } });
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Prepare refinement" }));
        await vi.advanceTimersByTimeAsync(10);
      });
      await act(async () => {
        fireEvent.click(screen.getByText("Refine a skill"));
        await vi.advanceTimersByTimeAsync(10);
      });
    } else {
      await act(async () => {
        fireEvent.click(screen.getByText("Refinement history · newest first"));
        fireEvent.click(screen.getByRole("button", { name: "Older revisions" }));
        await vi.advanceTimersByTimeAsync(10);
      });
    }
    if (execution) expect(screen.getByText(new RegExp(`execution ${execution}`))).toBeVisible();
    const offset = surface === "history" ? "offset=20" : "offset=0";
    const before = vi.mocked(qaRequest).mock.calls.filter(([path]) => path.includes("/refinements/refresh") && path.includes(offset)).length;
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(vi.mocked(qaRequest).mock.calls.filter(([path]) => path.includes("/refinements/refresh") && path.includes(offset)).length).toBe(before + Number(polls));
  } finally { vi.useRealTimers(); }
});

/** Keep a visible history card when a refresh removes the selected revision. */
it("falls back to the first revision after the selected revision is rolled back", async () => {
  let rolledBack = false;
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    if (path.endsWith("/decision")) { rolledBack = true; return { saved: true }; }
    const selected = {
      refinement_id: "selected-active", objective: "Selected active revision", status: "active",
      active_refinement_id: "selected-active", candidate: {}, feedback: [], experiment: null,
      evaluation: {}, target: {},
    };
    const latest = {
      refinement_id: "latest", objective: "Latest remaining revision", status: "prepared",
      active_refinement_id: null, candidate: {}, feedback: [], experiment: null,
      evaluation: {}, target: {},
    };
    return rolledBack ? [latest] : [latest, selected];
  });
  mount();
  await userEvent.click(screen.getByText("Refine a skill"));
  await screen.findByText("Latest remaining revision");
  await userEvent.selectOptions(screen.getByLabelText("Saved revision"), "selected-active");
  await userEvent.type(screen.getByPlaceholderText("Explain your decision, including quality and regressions."), "Restore the default");
  await userEvent.click(screen.getByRole("button", { name: "Roll back" }));
  await screen.findByRole("heading", { name: "Latest remaining revision" });
  expect(screen.getByLabelText("Saved revision")).toHaveValue("latest");
  expect(screen.queryByRole("heading", { name: "Selected active revision" })).not.toBeInTheDocument();
});

it("pages saved revisions and explicitly opens active history", async () => {
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [];
    const active = path.includes("active_only=true");
    const older = path.includes("offset=20");
    return Array.from({ length: active || older ? 1 : 20 }, (_, i) => ({
      refinement_id: active ? "active" : older ? "old" : `recent-${i}`,
      objective: active ? "Active historical revision" : older ? "Older revision" : `Recent ${i}`,
      status: "prepared", candidate: {}, feedback: [], experiment: null, evaluation: {}, target: {},
    }));
  });
  mount();
  await userEvent.click(screen.getByText("Refine a skill"));
  await screen.findByText("Recent 0");
  await userEvent.click(screen.getByRole("button", { name: "Older revisions" }));
  await screen.findByText("Older revision");
  expect(within(screen.getByText("Refinement history · newest first").closest("details")!).queryByText("Recent 0")).not.toBeInTheDocument();
  expect(within(screen.getByRole("region", { name: "Current proposal" })).getByRole("heading", { name: "Recent 0" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Older revisions" })).toBeDisabled();
  await userEvent.click(screen.getByLabelText("Currently active only"));
  await screen.findByText("Active historical revision");
  expect(screen.getByRole("button", { name: "Newer revisions" })).toBeDisabled();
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
    if (path.split("?")[0].endsWith("/refresh")) return [];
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

it("refuses to revise a historical Prompts refinement with disabled files", async () => {
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [{
      key: "benchmark:benchmark", label: "Benchmark Prompts skills", prompt_workspace: true,
      paths: ["review-security/SKILL.md"],
    }];
    if (path.split("?")[0].endsWith("/refresh")) return [{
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
    if (path.split("?")[0].endsWith("/refresh")) return [{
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
