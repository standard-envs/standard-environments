import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  executionContext,
  filterExecutions,
  sameSelection,
  selectionDigest,
  type EvidenceChoices,
} from "./evidence-selection";
import * as personNamesApi from "@/data/person-names-client";
import { GroupPicker } from "./group-picker";
import { evidenceGroups, evidencePreview } from "./evidence-test-support";
import { GroupingControl, useGroupingChoice } from "@/components/leaderboard-model-groups";
import { qaEvidenceChoicesKey, type QaContext } from "@/data/task-qa-client";
vi.mock("@/data/custom-benchmark-leaderboard", async (importOriginal) => ({ ...await importOriginal<typeof import("@/data/custom-benchmark-leaderboard")>(), fetchLeaderboardGroupsSummary: async () => catalog() }));
vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({ identity: { userId: "owner" } }),
}));
let opening: "custom" | null = "custom";
let openingSetup = "22222222-0000-4000-8000-0000000000aa";
vi.mock("@/data/leaderboard-model-groups", async (importOriginal) => ({ ...await importOriginal<typeof import("@/data/leaderboard-model-groups")>(), fetchModelGroupDefault: async () => ({ audience: opening, settings_ids: opening ? { custom: openingSetup } : {} }) }));
vi.mock("@/data/task-qa-client", async (importOriginal) => ({ ...await importOriginal<typeof import("@/data/task-qa-client")>(), qaRequest: async (path: string, _method: string, body: unknown) => {
  const data = await inventory();
  return path.endsWith("/evidence-groups") ? evidenceGroups(data) : evidencePreview(data, body);
} }));
const context: QaContext = {
  group_ids: [],
  task_ids: [],
  job_ids: [],
  analysis_ids: [],
  editable_paths: [],
};
const catalogData = { archived: false, groups: [{ group_id: "group", name: "Code review", legacy: false, unavailable: false, task_ids: ["task"], run_group_ids: null as string[] | null, task_version_from: 1, task_version_to: 1, harness_versions: {}, task_versions: "combine", harnesses: "combine", harness_version_mode: "combine" }] };
let catalog = async () => catalogData;
let inventory: () => Promise<EvidenceChoices> = async () => data;
beforeEach(() => { opening = "custom"; openingSetup = "22222222-0000-4000-8000-0000000000aa"; catalog = async () => catalogData; inventory = async () => data; localStorage.clear(); window.history.replaceState(null, "", "/"); });
afterEach(cleanup);

const data: EvidenceChoices = {
  groups: [
    {
      id: "group",
      name: "Code review",
      unavailable: false,
      choices: [0, 1, 2],
    },
    { id: "second", name: "Second group", unavailable: false, choices: [0, 1, 2] },
  ],
  executions: [
    {
      run_id: "run-a",
      job_id: "shared",
      task_id: "task",
      task_name: "Review",
      trial_id: "trial-a",
      model: "model-a",
      harness: "codex",
      version: "1",
      status: "succeeded",
      created_at: "2026-10-15T12:00:00Z",
    },
    {
      run_id: "run-a",
      job_id: "shared",
      task_id: "task",
      task_name: "Review",
      trial_id: "trial-b",
      model: "model-b",
      harness: "claude-code",
      version: "2",
      status: "failed",
      created_at: "2026-10-15T12:00:00Z",
    },
    {
      run_id: "run-b",
      job_id: "other",
      task_id: "task",
      task_name: "Review",
      trial_id: null,
      model: "model-a",
      harness: "codex",
      version: "2",
      status: "cancelled",
      created_at: "2026-10-15T13:00:00Z",
    },
  ],
};

/** Unavailable group previews use the same empty response shape as the API. */
it("returns an empty unavailable preview even when fixture choices contain executions", () => {
  const unavailable = { ...data, groups: [{ ...data.groups[0], unavailable: true }] };
  const filter = { comparison_id: "group", model: "", harness: "", version: "", run_id: "", model_keys: null, task_ids: null };
  expect(evidencePreview(unavailable, { filter })).toEqual({
    max_selected_runs: 100, unavailable: true, models: [], parts: null, tasks: [], harnesses: [], versions: [], runs: [],
    selected_run: null, runs_total: 0, runs_next_offset: null, run_count: 0, task_count: 0, job_count: 0,
    trial_count: 0, oversized: false, selection_digest: null, selection: null,
  });
});

/** A refused oversized choice must keep the current frozen run and direct-job draft. */
it("retains frozen evidence until an oversized choice is narrowed", async () => {
  const initial = { ...context, group_ids: ["retained-run"], job_ids: ["retained-job"], task_ids: ["retained-task"],
    trial_ids: ["retained-trial"], selected_jobs: { "retained-run": ["retained-run-job"] } };
  inventory = async () => ({ ...data, max_selected_runs: 1 });
  render(<QueryClientProvider client={new QueryClient()}><Harness initial={initial} /></QueryClientProvider>);
  fireEvent.change(await screen.findByLabelText("Evidence group"), { target: { value: "group" } });
  expect(await screen.findByText(/Select at most 1 runs/)).toBeInTheDocument();
  expect(JSON.parse(screen.getByTestId("selection").textContent!)).toEqual(initial);
  fireEvent.click(screen.getByText("Harness and run"));
  fireEvent.change(screen.getByLabelText("Evidence run"), { target: { value: "run-a" } });
  await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!)).toMatchObject({
    group_ids: ["run-a"], job_ids: [], selected_jobs: { "run-a": ["shared"] }, trial_ids: ["trial-a", "trial-b"],
  }));
});

const retainedRun = { ...context, group_ids: ["saved"], selected_jobs: { saved: ["saved-job"] }, trial_ids: ["saved-trial"] };
const savedScopes = [
  { name: "saved filter", initial: { ...retainedRun, evidence_filter: { comparison_id: "group", model: "", harness: "", version: "", run_id: "" } } },
  { name: "Analyze handoff", initial: { ...retainedRun, analyze_selection: { group_id: "group", partition_id: null, revision: "r", candidate_ids: ["row:a"], evidence_digest: "d", analysis_ids: [] } } },
];

/** A disabled preview must not hide the failed catalog or strand an existing chat. */
it.each(savedScopes)("retries a failed catalog without clearing the $name", async ({ initial }) => {
  catalog = vi.fn().mockRejectedValueOnce(new Error("catalog offline")).mockResolvedValue(catalogData);
  inventory = vi.fn(async () => data);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><Harness initial={initial} /></QueryClientProvider>);
  await waitFor(() => expect(screen.queryByText("Loading groups…")).not.toBeInTheDocument(), { timeout: 600 });
  expect(screen.getByRole("alert")).toHaveTextContent("catalog offline");
  expect(inventory).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByLabelText("Evidence group")).toHaveValue("group");
  expect(screen.getByLabelText("Evidence model model-a")).toBeInTheDocument();
  expect(JSON.parse(screen.getByTestId("selection").textContent!)).toEqual(initial);
});

/** Growth of the saved group is distinct from choosing a new oversized scope. */
it.each(savedScopes)("warns only after changing an oversized $name", async ({ initial }) => {
  inventory = async () => ({ ...data, max_selected_runs: 1 });
  render(<QueryClientProvider client={new QueryClient()}><Harness initial={initial} /></QueryClientProvider>);
  await screen.findByRole("option", { name: "Code review (retained evidence)" });
  expect(screen.queryByText(/Select at most/)).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Evidence group"), { target: { value: "second" } });
  expect(await screen.findByRole("alert")).toHaveTextContent("Select at most 1 runs");
  expect(JSON.parse(screen.getByTestId("selection").textContent!)).toEqual(initial);
});

/** Retained identity comparison matches the server digest and preserves direct-job drafts. */
it("compares frozen selection identities using the server digest", async () => {
  const frozen = { ...context, group_ids: ["00000000-0000-4000-8000-000000000002"],
    selected_jobs: { "00000000-0000-4000-8000-000000000002": ["00000000-0000-4000-8000-000000000003"] },
    trial_ids: ["00000000-0000-4000-8000-000000000004"] };
  const selection = { group_ids: ["00000000-0000-4000-8000-000000000002"],
    selected_jobs: { "00000000-0000-4000-8000-000000000002": ["00000000-0000-4000-8000-000000000003"] },
    trial_ids: ["00000000-0000-4000-8000-000000000004"], task_ids: [] };
  expect(await selectionDigest(frozen)).toBe("sha256:d59490f93dcd45ed0d3274fb82d739f028d917fe408065069799caf88af1bab7");
  expect(sameSelection(frozen, selection)).toBe(true);
  expect(sameSelection({ ...frozen, trial_ids: [] }, selection)).toBe(false);
  expect(await selectionDigest({ ...frozen, job_ids: ["00000000-0000-4000-8000-000000000005"] })).toBeNull();
  expect(await selectionDigest({ ...frozen, selected_jobs: null })).toBeNull();
});

/** A run beyond the first page remains selectable after its filtered preview loads. */
it("loads later runs and keeps an off-page selected run", async () => {
  const executions = Array.from({ length: 52 }, (_, index) => ({ ...data.executions[0],
    run_id: `00000000-0000-4000-8000-${String(index + 1).padStart(12, "0")}`,
    job_id: `00000000-0000-4000-9000-${String(index + 1).padStart(12, "0")}`,
    trial_id: `00000000-0000-4000-a000-${String(index + 1).padStart(12, "0")}`,
    task_id: "00000000-0000-4000-b000-000000000001", task_org: "org", task_version: 1,
    model_key: "sha256:a0395bc0edad48364d9cdd01c36c8d7e10bd632f99a9f212a804bdd35faffb25", model_name: "model-a", model_provider: null, reasoning_effort: null }));
  inventory = async () => ({ groups: [{ id: "all", name: "All benchmark runs", unavailable: false,
    choices: executions.map((_, index) => index) }], executions });
  render(<QueryClientProvider client={new QueryClient()}><Harness /></QueryClientProvider>);
  fireEvent.change(await screen.findByLabelText("Evidence group"), { target: { value: "all" } });
  fireEvent.click(await screen.findByText("Harness and run"));
  fireEvent.click(await screen.findByRole("button", { name: "Load more runs" }));
  await screen.findByRole("option", { name: /Run 52/ });
  const selected = "00000000-0000-4000-8000-000000000052";
  fireEvent.change(screen.getByLabelText("Evidence run"), { target: { value: selected } });
  await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!).evidence_filter.run_id).toBe(selected));
  expect(screen.getByLabelText("Evidence run")).toHaveValue(selected);
  expect(screen.getByRole("option", { name: /Run 52/ })).toHaveValue(selected);
});

/** A newly selected group must not display the previous group's facets while loading. */
it("does not show previous group choices while the new group loads", async () => {
  let reads = 0;
  let finish!: (value: EvidenceChoices) => void;
  inventory = async () => ++reads === 3 ? new Promise((resolve) => { finish = resolve; }) : data;
  render(<QueryClientProvider client={new QueryClient()}><Harness /></QueryClientProvider>);
  fireEvent.change(await screen.findByLabelText("Evidence group"), { target: { value: "group" } });
  expect(await screen.findByLabelText("Evidence model model-a")).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Evidence group"), { target: { value: "second" } });
  await waitFor(() => expect(finish).toBeTypeOf("function"));
  expect(screen.queryByLabelText("Evidence model model-a")).not.toBeInTheDocument();
  await act(async () => finish(data));
  await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!).evidence_filter?.comparison_id).toBe("second"));
});

/** Explicit model and task subsets intersect without losing exact execution identities. */
it("intersects multiple canonical models and specific tasks, including empty subsets", () => {
  const choices = { ...data, executions: data.executions.map((row, index) => ({
    ...row, model_key: index === 1 ? "canonical-b:high" : "canonical-a:high",
    task_id: index === 2 ? "other-task" : "task",
  })) };
  const filter = { comparison_id: "group", model: "", harness: "", version: "", run_id: "",
    model_keys: ["canonical-a:high", "canonical-b:high"], task_ids: ["task"] };
  expect(filterExecutions(choices, filter).map((row) => row.trial_id)).toEqual(["trial-a", "trial-b"]);
  expect(filterExecutions(choices, { ...filter, model_keys: [] })).toEqual([]);
  expect(filterExecutions(choices, { ...filter, task_ids: [] })).toEqual([]);
});

/** Canonical aliases share one checkbox while reasoning and task subsets remain explicit. */
it("deduplicates canonical model choices and freezes the checked task intersection", async () => {
  inventory = async () => ({ ...data, executions: data.executions.map((row, index) => ({
    ...row, model_key: index === 1 ? "canonical:medium" : "canonical:high",
    model_name: "gpt-6-luna", model_provider: "openai", reasoning_effort: index === 1 ? "medium" : "high",
    task_id: index === 2 ? "other-task" : "task", task_name: index === 2 ? "Other task" : "Review",
  })) });
  render(<QueryClientProvider client={new QueryClient()}><Harness /></QueryClientProvider>);
  fireEvent.change(await screen.findByLabelText("Evidence group"), { target: { value: "group" } });
  expect(await screen.findAllByRole("checkbox", { name: /^Evidence model/ })).toHaveLength(2);
  fireEvent.click(screen.getByRole("checkbox", { name: "Evidence model gpt-6-luna · medium · openai" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "Other task · v1" }));
  await waitFor(() => {
    const selected = JSON.parse(screen.getByTestId("selection").textContent!);
    expect(selected.evidence_filter.model_keys).toEqual(["canonical:high"]);
    expect(selected.evidence_filter.task_ids).toEqual(["task"]);
    expect(selected.trial_ids).toEqual(["trial-a"]);
    expect(selected.selected_jobs).toEqual({ "run-a": ["shared"] });
  });
});

/** A fork's org is its owner's account id, so the task list names the person and keeps the raw org/name on hover. */
it("reads a personal org in the task list as the person", async () => {
  inventory = async () => ({ ...data, executions: data.executions.map((row) => ({ ...row, task_org: "dev-contributor" })) });
  vi.spyOn(personNamesApi, "fetchPersonNames").mockResolvedValue(
    new Map([["dev-contributor", { name: "Dev Contributor", role: "contributor" }]]),
  );
  render(<QueryClientProvider client={new QueryClient()}><Harness /></QueryClientProvider>);
  fireEvent.change(await screen.findByLabelText("Evidence group"), { target: { value: "group" } });

  const label = (await screen.findByText("Dev Contributor")).closest("label");
  expect(label).toHaveAttribute("title", "dev-contributor/Review");
  expect(screen.getByRole("checkbox", { name: "Dev Contributor/Review · v1" })).toBeChecked();
});

/** Provider names keep otherwise identical model choices individually accessible. */
it("includes the provider in model checkbox names", async () => {
  inventory = async () => ({ ...data, groups: data.groups.map((group) => ({ ...group, choices: [0, 1] })), executions: ["openai", "azure"].map((provider, index) => ({
    ...data.executions[0],
    model_key: `canonical:${provider}`,
    model_name: "gpt-6-luna",
    model_provider: provider,
    reasoning_effort: "high",
    trial_id: `trial-${index}`,
  })) });
  render(<QueryClientProvider client={new QueryClient()}><Harness /></QueryClientProvider>);
  fireEvent.change(await screen.findByLabelText("Evidence group"), { target: { value: "group" } });
  expect(await screen.findByRole("checkbox", { name: "Evidence model gpt-6-luna · high · openai" })).toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: "Evidence model gpt-6-luna · high · azure" })).toBeInTheDocument();
});
/** Retain staged context exactly as the surrounding evidence picker does. */
function Harness({ initial = context }: { initial?: QaContext }) {
  const [draft, setDraft] = useState(initial);
  return (
    <>
      <GroupPicker benchmarkId="benchmark" draft={draft} onChange={setDraft} />
      <output data-testid="selection">{JSON.stringify(draft)}</output>
    </>
  );
}
/** Model and harness narrowing preserves exact identities within shared jobs. */
it("starts with a named group and narrows through model, harness version and one run", async () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <Harness />
    </QueryClientProvider>,
  );
  fireEvent.change(await screen.findByLabelText("Evidence group"), {
    target: { value: "group" },
  });
  expect(await screen.findByText("2 runs · 1 task · 2 trials")).toBeInTheDocument();
  expect(
    screen.getByText("Harness and run").closest("details"),
  ).not.toHaveAttribute("open");
  fireEvent.click(screen.getByLabelText("Evidence model model-b"));
  fireEvent.change(screen.getByLabelText("Evidence harness"), {
    target: { value: "codex" },
  });
  fireEvent.change(screen.getByLabelText("Evidence harness version"), {
    target: { value: "1" },
  });
  fireEvent.change(screen.getByLabelText("Evidence run"), {
    target: { value: "run-a" },
  });
  await waitFor(() => {
    const saved = JSON.parse(screen.getByTestId("selection").textContent!);
    expect(saved.group_ids).toEqual(["run-a"]);
    expect(saved.selected_jobs).toEqual({ "run-a": ["shared"] });
    expect(saved.trial_ids).toEqual(["trial-a"]);
    expect(saved.evidence_filter.run_id).toBe("run-a");
  });
  fireEvent.click(screen.getByText("Use whole group"));
  await waitFor(() => expect(
    JSON.parse(screen.getByTestId("selection").textContent!).trial_ids,
  ).toEqual(["trial-a", "trial-b"]));
});

/** Changing model or task subsets clears harness choices that may no longer apply. */
it.each([
  "All models",
  "Clear models",
  "All tasks",
  "Clear tasks",
])("clears narrower filters when %s changes its subset", async (action) => {
  render(<QueryClientProvider client={new QueryClient()}><Harness /></QueryClientProvider>);
  fireEvent.change(await screen.findByLabelText("Evidence group"), { target: { value: "group" } });
  fireEvent.change(await screen.findByLabelText("Evidence harness"), { target: { value: "claude-code" } });
  fireEvent.change(screen.getByLabelText("Evidence harness version"), { target: { value: "2" } });
  await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!).evidence_filter)
    .toMatchObject({ harness: "claude-code", version: "2" }));

  fireEvent.click(screen.getByRole("button", { name: action }));

  await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!).evidence_filter)
    .toMatchObject({ harness: "", version: "", run_id: "" }));
});

/** Model and task subset changes clear harness filters from the previous scope. */
it.each(["model", "task"] as const)("clears narrower filters when the %s checkbox changes its subset", async (subset) => {
  const otherTask = {
    ...data.executions[0],
    run_id: "run-c",
    job_id: "other-task-job",
    task_id: "other-task",
    task_name: "Other task",
    trial_id: "trial-c",
    harness: "opencode",
    version: "3",
  };
  inventory = async () => ({
    ...data,
    groups: data.groups.map((group) => ({ ...group, choices: [0, 1, 2, 3] })),
    executions: [...data.executions, otherTask],
  });
  render(<QueryClientProvider client={new QueryClient()}><Harness /></QueryClientProvider>);
  fireEvent.change(await screen.findByLabelText("Evidence group"), { target: { value: "group" } });

  fireEvent.change(await screen.findByLabelText("Evidence harness"), {
    target: { value: subset === "model" ? "claude-code" : "codex" },
  });
  fireEvent.change(screen.getByLabelText("Evidence harness version"), { target: { value: "2" } });
  await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!).evidence_filter)
    .toMatchObject({ harness: subset === "model" ? "claude-code" : "codex", version: "2" }));
  fireEvent.click(screen.getByLabelText(subset === "model" ? "Evidence model model-b" : "Review · v1"));
  await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!).evidence_filter)
    .toMatchObject({ harness: "", version: "", run_id: "" }));
});
/** Changing scope drops reports instead of carrying them into another comparison. */
it("keeps empty results empty and removes reports belonging to the previous scope", () => {
  const filter = {
    comparison_id: "group",
    model: "absent",
    harness: "",
    version: "",
    run_id: "",
  };
  const selected = executionContext(
    { ...context, analysis_ids: ["old"] },
    filterExecutions(data, filter),
    filter,
  );
  expect(selected.selected_jobs).toEqual({});
  expect(selected.trial_ids).toEqual([]);
  expect(selected.analysis_ids).toEqual([]);
  expect(data.groups[0].choices).toEqual([0, 1, 2]);
});

/** Clearing runs retains task choices for open-ended source questions. */
it("clears run evidence while preserving task-only context", async () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <Harness />
    </QueryClientProvider>,
  );
  fireEvent.change(await screen.findByLabelText("Evidence group"), {
    target: { value: "group" },
  });
  await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!).task_ids).toEqual(["task"]));
  fireEvent.click(screen.getByRole("button", { name: "Clear run evidence" }));
  expect(
    JSON.parse(screen.getByTestId("selection").textContent!),
  ).toMatchObject({
    group_ids: [],
    job_ids: [],
    task_ids: ["task"],
    selected_jobs: null,
    trial_ids: null,
    evidence_filter: null,
  });
});

/** Broad groups must be narrowed before any run context can be staged. */
it("refuses oversized group expansion without silently selecting a subset", () => {
  const rows = Array.from({ length: 101 }, (_, i) => ({ ...data.executions[0], run_id: `run-${i}` }));
  const filter = { comparison_id: "group", model: "", harness: "", version: "", run_id: "" };
  const next = executionContext(context, rows, filter);
  expect(next.group_ids).toEqual([]);
  expect(next.selected_jobs).toEqual({});
  expect(next.trial_ids).toEqual([]);
  expect(next.evidence_filter).toEqual(filter);
  expect(executionContext(context, rows.slice(0, 100), filter).group_ids).toHaveLength(100);
});

/** Server-published capacity drives guidance while a narrower single run still works. */
it("uses the published run limit and supports narrowing an oversized group", async () => {
  data.max_selected_runs = 1;
  try {
    render(<QueryClientProvider client={new QueryClient()}><Harness /></QueryClientProvider>);
    fireEvent.change(await screen.findByLabelText("Evidence group"), { target: { value: "group" } });
    expect(await screen.findByRole("alert")).toHaveTextContent("Select at most 1 runs");
    expect(JSON.parse(screen.getByTestId("selection").textContent!).group_ids).toEqual([]);
    fireEvent.change(screen.getByLabelText("Evidence run"), { target: { value: "run-a" } });
    await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!).group_ids).toEqual(["run-a"]));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  } finally { delete data.max_selected_runs; }
});


/** A chat keeping its own small selection is not staging the larger group behind it. */
it("warns about a group's size only when the group is what would be applied", async () => {
  data.max_selected_runs = 1;
  localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["group", null]));
  const filter = { comparison_id: "group", model: "", harness: "", version: "", run_id: "" };
  const retained = { ...context, evidence_filter: filter, group_ids: ["original-run"], selected_jobs: { "original-run": ["original-job"] } };
  try {
    render(<QueryClientProvider client={new QueryClient()}><Harness initial={retained} /></QueryClientProvider>);
    await screen.findByLabelText("Evidence group");
    expect(screen.getByText(/Current group evidence differs/)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  } finally { delete data.max_selected_runs; }
});

/** A new task scope cannot inherit permissions for the previous task files. */
it("clears prompt permissions only when the derived task scope changes", () => {
  const filter = { comparison_id: "group", model: "", harness: "", version: "", run_id: "" };
  const previous = { ...context, task_ids: ["previous"], editable_paths: ["previous/instruction.md"] };
  expect(executionContext(previous, data.executions, filter).editable_paths).toEqual([]);
  const same = { ...previous, task_ids: ["task"] };
  expect(executionContext(same, data.executions, filter).editable_paths).toEqual(previous.editable_paths);
});

/** A large run stages every job and trial; only the run count is bounded. */
it("stages every identity of a large run", () => {
  const rows = Array.from({ length: 501 }, (_, index) => ({ ...data.executions[0], trial_id: `trial-${index}` }));
  const filter = { comparison_id: "group", model: "", harness: "", version: "", run_id: "" };
  const result = executionContext(context, rows, filter);
  expect(result.group_ids).toEqual(["run-a"]);
  expect(result.selected_jobs).toEqual({ "run-a": ["shared"] });
  expect(result.trial_ids).toHaveLength(501);
});


/** Global model/harness filters retain exact matching evidence in every run. */
it("freezes matching jobs and trials across multiple runs", () => {
  const executions = ["run-a", "run-b"].flatMap((run_id) =>
    ["model-a", "model-b"].map((model) => ({
      ...data.executions[0],
      run_id,
      model,
      job_id: `${run_id}-${model}`,
      trial_id: `${run_id}-${model}-trial`,
      harness: model === "model-a" ? "codex" : "claude-code",
    })),
  );
  const choices = {
    ...data,
    groups: [{ ...data.groups[0], choices: [0, 1, 2, 3] }],
    executions,
  };
  const filter = {
    comparison_id: "group", model: "model-a", harness: "codex",
    version: "1", run_id: "",
  };
  const saved = executionContext(context, filterExecutions(choices, filter), filter);
  expect(saved.group_ids).toEqual(["run-a", "run-b"]);
  expect(saved.selected_jobs).toEqual({
    "run-a": ["run-a-model-a"], "run-b": ["run-b-model-a"],
  });
  expect(saved.trial_ids).toEqual(["run-a-model-a-trial", "run-b-model-a-trial"]);
});

/** Opening retained evidence cannot replace exact jobs, reports or task permissions. */
it("preserves retained draft evidence on mount before staging a later shared group change", async () => {
  localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["group", null]));
  const retained = { ...context, task_ids: ["original-task"], job_ids: ["original-job"], analysis_ids: ["original-report"], editable_paths: ["prompt.md"] };
  render(<QueryClientProvider client={new QueryClient()}><Harness initial={retained} /></QueryClientProvider>);
  await screen.findByLabelText("Evidence group");
  expect(JSON.parse(screen.getByTestId("selection").textContent!)).toEqual(retained);
  await act(async () => {
    localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["second", null]));
    window.dispatchEvent(new StorageEvent("storage", { key: "ge.leaderboard-group:owner:benchmark" }));
  });
  await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!).evidence_filter.comparison_id).toBe("second"));
  await act(async () => {
    localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["group", null]));
    window.dispatchEvent(new StorageEvent("storage", { key: "ge.leaderboard-group:owner:benchmark" }));
  });
  await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!).group_ids).toEqual(["run-a", "run-b"]));
});

/** All is an explicit picker scope until another active group is chosen. */
it("preserves an explicit All scope through inventory updates and stages later shared changes", async () => {
  const all = { id: "all", name: "All runs", unavailable: false, choices: [0, 1, 2] };
  data.groups.push(all);
  try {
    localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["group", null]));
    const client = new QueryClient();
    render(<QueryClientProvider client={client}><Harness /></QueryClientProvider>);
    fireEvent.change(await screen.findByLabelText("Evidence group"), { target: { value: "all" } });
    await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!).evidence_filter?.comparison_id).toBe("all"));
    await act(async () => { await client.invalidateQueries(); });
    expect(JSON.parse(screen.getByTestId("selection").textContent!).evidence_filter.comparison_id).toBe("all");
    await act(async () => {
      localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["second", null]));
      window.dispatchEvent(new StorageEvent("storage", { key: "ge.leaderboard-group:owner:benchmark" }));
    });
    await act(async () => {
      localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["group", null]));
      window.dispatchEvent(new StorageEvent("storage", { key: "ge.leaderboard-group:owner:benchmark" }));
    });
    await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!).evidence_filter.comparison_id).toBe("group"));
  } finally { data.groups.pop(); }
});


it("keeps an explicit clear made before the inventory finishes loading", async () => {
  let finish!: (value: EvidenceChoices) => void;
  inventory = () => new Promise((resolve) => { finish = resolve; });
  render(<QueryClientProvider client={new QueryClient()}><Harness initial={{ ...context, group_ids: ["old"] }} /></QueryClientProvider>);
  fireEvent.click(screen.getByRole("button", { name: "Clear run evidence" }));
  await waitFor(() => expect(finish).toBeTypeOf("function"));
  await act(async () => { finish(data); });
  await screen.findByLabelText("Evidence group");
  expect(JSON.parse(screen.getByTestId("selection").textContent!).group_ids).toEqual([]);
});

it("refetches and stages an externally created group after its inventory arrives", async () => {
  let finish!: (value: EvidenceChoices) => void;
  let reads = 0;
  let current = data;
  inventory = async () => ++reads === 2 ? new Promise((resolve) => { finish = resolve; }) : current;
  localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["group", null]));
  render(<QueryClientProvider client={new QueryClient()}><Harness /></QueryClientProvider>);
  await screen.findByLabelText("Evidence group");
  await act(async () => {
    localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["created", null]));
    window.dispatchEvent(new StorageEvent("storage", { key: "ge.leaderboard-group:owner:benchmark" }));
  });
  await waitFor(() => expect(reads).toBe(2));
  expect(JSON.parse(screen.getByTestId("selection").textContent!).group_ids).toEqual([]);
  current = { ...data, groups: [...data.groups, { ...data.groups[0], id: "created", name: "Created group" }] };
  await act(async () => { finish(current); });
  await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!).evidence_filter.comparison_id).toBe("created"));
});

it("labels retained group evidence after its current inventory changes and updates only on request", async () => {
  const filter = { comparison_id: "group", model: "model-a", harness: "", version: "", run_id: "" };
  const initial = executionContext(context, filterExecutions(data, filter), filter);
  let current = data;
  let reads = 0;
  inventory = async () => { reads += 1; return current; };
  const client = new QueryClient();
  render(<QueryClientProvider client={client}><Harness initial={initial} /></QueryClientProvider>);
  await screen.findByLabelText("Evidence group");
  await waitFor(() => expect(reads).toBeGreaterThanOrEqual(2));
  const before = reads;
  current = { ...data, groups: data.groups.map((g) => ({ ...g, choices: [0] })) };
  await act(async () => { await client.invalidateQueries({ queryKey: qaEvidenceChoicesKey("owner", "benchmark") }); });
  expect(reads).toBeGreaterThanOrEqual(before + 2);
  expect(JSON.parse(screen.getByTestId("selection").textContent!)).toEqual(initial);
  expect(await screen.findByRole("option", { name: "Code review (retained evidence)" })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Update from group" }));
  await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!).group_ids).toEqual(["run-a"]));
});


it("stages a real shared group change made while the first inventory is loading", async () => {
  let finish!: (value: EvidenceChoices) => void;
  let first = true;
  inventory = () => {
    if (!first) return Promise.resolve(data);
    first = false;
    return new Promise((resolve) => { finish = resolve; });
  };
  localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["group", null]));
  render(<QueryClientProvider client={new QueryClient()}><Harness /></QueryClientProvider>);
  await act(async () => {
    localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["second", null]));
    window.dispatchEvent(new StorageEvent("storage", { key: "ge.leaderboard-group:owner:benchmark" }));
  });
  await waitFor(() => expect(finish).toBeTypeOf("function"));
  await act(async () => { finish(data); });
  await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!).evidence_filter?.comparison_id).toBe("second"));
});


it("offers the shared active group without automatically replacing an empty draft", async () => {
  localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["second", null]));
  render(<QueryClientProvider client={new QueryClient()}><Harness /></QueryClientProvider>);
  const useActive = await screen.findByRole("button", { name: "Use active group · Second group" });
  expect(JSON.parse(screen.getByTestId("selection").textContent!)).toEqual(context);
  fireEvent.click(useActive);
  await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!).evidence_filter?.comparison_id).toBe("second"));
});

it("labels retained legacy run identities without an explicit selected job map", async () => {
  const initial = { ...context, group_ids: ["old-run"], evidence_filter: { comparison_id: "group", model: "", harness: "", version: "", run_id: "" } };
  render(<QueryClientProvider client={new QueryClient()}><Harness initial={initial} /></QueryClientProvider>);
  expect(await screen.findByRole("option", { name: "Code review (retained evidence)" })).toBeInTheDocument();
  expect(JSON.parse(screen.getByTestId("selection").textContent!)).toEqual(initial);
  fireEvent.click(screen.getByRole("button", { name: "Update from group" }));
  expect(JSON.parse(screen.getByTestId("selection").textContent!).group_ids).toEqual(["run-a", "run-b"]);
});


it("stages a selected unavailable group when its repaired inventory arrives", async () => {
  let current = { ...data, groups: data.groups.map((g) => g.id === "second" ? { ...g, unavailable: true } : g) };
  inventory = async () => current;
  localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["group", null]));
  const client = new QueryClient();
  render(<QueryClientProvider client={client}><Harness /></QueryClientProvider>);
  await screen.findByLabelText("Evidence group");
  await act(async () => {
    localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["second", null]));
    window.dispatchEvent(new StorageEvent("storage", { key: "ge.leaderboard-group:owner:benchmark" }));
  });
  expect(JSON.parse(screen.getByTestId("selection").textContent!).group_ids).toEqual([]);
  current = data;
  await act(async () => { await client.invalidateQueries(); });
  await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!).evidence_filter?.comparison_id).toBe("second"));
});

it("keeps the active partition when the same evidence group is reselected", async () => {
  window.history.replaceState(null, "", "/?leaderboard_group=group&leaderboard_partition=pinned");
  render(<QueryClientProvider client={new QueryClient()}><Harness /></QueryClientProvider>);
  fireEvent.change(await screen.findByLabelText("Evidence group"), { target: { value: "group" } });
  expect(new URL(window.location.href).searchParams.get("leaderboard_partition")).toBe("pinned");
});

it("keeps an All draft when the implicit default is normalized to its explicit group ID", async () => {
  const initial = { ...context, group_ids: ["saved-run"], evidence_filter: { comparison_id: "all", model: "", harness: "", version: "", run_id: "" } };
  render(<QueryClientProvider client={new QueryClient()}><Harness initial={initial} /></QueryClientProvider>);
  await screen.findByLabelText("Evidence group");
  await act(async () => {
    localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["group", null]));
    window.dispatchEvent(new StorageEvent("storage", { key: "ge.leaderboard-group:owner:benchmark" }));
  });
  expect(JSON.parse(screen.getByTestId("selection").textContent!)).toEqual(initial);
});


it("preserves a clear while the default catalog is pending", async () => {
  let finish!: (value: typeof catalogData) => void;
  catalog = () => new Promise((resolve) => { finish = resolve; });
  render(<QueryClientProvider client={new QueryClient()}><Harness initial={{ ...context, group_ids: ["retained"] }} /></QueryClientProvider>);
  fireEvent.click(screen.getByRole("button", { name: "Clear run evidence" }));
  await act(async () => { finish(catalogData); });
  await screen.findByLabelText("Evidence group");
  expect(JSON.parse(screen.getByTestId("selection").textContent!).group_ids).toEqual([]);
  expect(JSON.parse(screen.getByTestId("selection").textContent!).evidence_filter).toBeNull();
});

it("keeps retained evidence recoverable when the catalog fails and retries without reading inventory early", async () => {
  const summary = vi.fn().mockRejectedValue(new Error("catalog offline"));
  catalog = summary;
  const reads = vi.fn(async () => data); inventory = reads;
  const initial = { ...context, group_ids: ["retained"] };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><Harness initial={initial} /></QueryClientProvider>);
  expect(await screen.findByRole("alert")).toHaveTextContent("catalog offline");
  expect(JSON.parse(screen.getByTestId("selection").textContent!)).toEqual(initial);
  expect(reads).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Clear run evidence" }));
  summary.mockResolvedValue(catalogData);
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await screen.findByLabelText("Evidence group");
  expect(reads).toHaveBeenCalledTimes(1);
  expect(JSON.parse(screen.getByTestId("selection").textContent!).group_ids).toEqual([]);
});

it("waits for a refreshing catalog before staging a newly selected edited group", async () => {
  localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["group", null]));
  let current = data; inventory = async () => current;
  const client = new QueryClient();
  render(<QueryClientProvider client={client}><Harness /></QueryClientProvider>);
  await screen.findByLabelText("Evidence group");
  let finish!: (value: typeof catalogData) => void;
  catalog = () => new Promise((resolve) => { finish = resolve; });
  await act(async () => {
    void client.invalidateQueries({ queryKey: ["custom-benchmarks", "owner", "benchmark", "leaderboard", "groups-summary"] });
    localStorage.setItem("ge.leaderboard-group:owner:benchmark", JSON.stringify(["second", null]));
    window.dispatchEvent(new StorageEvent("storage", { key: "ge.leaderboard-group:owner:benchmark" }));
  });
  expect(JSON.parse(screen.getByTestId("selection").textContent!).group_ids).toEqual([]);
  current = { ...data, groups: data.groups.map((group) => group.id === "second" ? { ...group, choices: [2] } : group) };
  await act(async () => { finish({ ...catalogData, groups: [...catalogData.groups, { ...catalogData.groups[0], group_id: "second", run_group_ids: ["run-b"] }] }); });
  await waitFor(() => expect(JSON.parse(screen.getByTestId("selection").textContent!).group_ids).toEqual(["run-b"]));
});


/** The Model groups entry as `evidence_choices` writes it: one part per saved model group. */
const withModelGroups = (): EvidenceChoices => ({ ...data, groups: [...data.groups, {
  id: "models", name: "Model groups", unavailable: false, choices: [0, 1],
  parts: [{ id: "early", name: "Early window", choices: [0] }, { id: "late", name: "Late window", choices: [1] }],
}] });

it("lists the saved model groups as the Models choices and admits only the ticked ones", async () => {
  inventory = async () => withModelGroups();
  render(<QueryClientProvider client={new QueryClient()}><Harness /></QueryClientProvider>);
  fireEvent.change(await screen.findByLabelText("Evidence group"), { target: { value: "models" } });
  expect(await screen.findByText("1 run · 1 task · 2 trials")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("checkbox", { name: "Evidence model group Late window" }));
  await waitFor(() => {
    const selected = JSON.parse(screen.getByTestId("selection").textContent!);
    expect(selected.evidence_filter.model_keys).toEqual(["early"]);
    expect(selected.trial_ids).toEqual(["trial-a"]);
  });
});

it("opens on Model groups when the viewer's grouping is Model groups", async () => {
  localStorage.setItem("ge.leaderboard-grouping:owner:custom:benchmark", "models");
  inventory = async () => withModelGroups();
  render(<QueryClientProvider client={new QueryClient()}><Harness /></QueryClientProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "Use active group · Model groups" }));
  expect(await screen.findByLabelText("Evidence group")).toHaveValue("models");
  expect(screen.getByRole("checkbox", { name: "Evidence model group Early window" })).toBeChecked();
});

/** Exercise the same grouping control that Leaderboard and Analyze render. */
function SharedGrouping() {
  return <GroupingControl {...useGroupingChoice({ benchmarkId: "benchmark", devUserId: "owner", ownerKind: "custom" })} />;
}

it("carries a Task QA choice to the same setup and follows a replacement setup", async () => {
  inventory = async () => withModelGroups();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const picker = render(<QueryClientProvider client={client}><Harness /></QueryClientProvider>);
  await screen.findByRole("button", { name: "Use active group · Model groups" });
  fireEvent.change(screen.getByLabelText("Evidence group"), { target: { value: "group" } });
  picker.unmount();
  const first = render(<QueryClientProvider client={client}><SharedGrouping /></QueryClientProvider>);
  expect(await screen.findByRole("button", { name: "Standard", pressed: true })).toBeInTheDocument();
  first.unmount();
  openingSetup = "33333333-0000-4000-8000-0000000000aa";
  render(<QueryClientProvider client={client}><SharedGrouping /></QueryClientProvider>);
  expect(await screen.findByRole("button", { name: "Model groups", pressed: true })).toBeInTheDocument();
});

it("keeps a stored model key filter valid on a group that lists model groups", () => {
  const stored = { comparison_id: "models", model: "", harness: "", version: "", run_id: "", model_keys: ["canonical-a:high"], task_ids: null };
  expect(filterExecutions(withModelGroups(), stored)).toEqual([]);
  expect(filterExecutions(withModelGroups(), { ...stored, model_keys: ["late"] }).map((row) => row.trial_id)).toEqual(["trial-b"]);
});

it("opens on the Standard group when the setup opens on Standard and no grouping is remembered", async () => {
  opening = null;
  inventory = async () => withModelGroups();
  render(<QueryClientProvider client={new QueryClient()}><Harness /></QueryClientProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "Use active group · Code review" }));
  expect(await screen.findByLabelText("Evidence group")).toHaveValue("group");
});
