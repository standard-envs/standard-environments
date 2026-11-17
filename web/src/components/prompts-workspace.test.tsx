import { focusManager, QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ComponentProps } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { BenchmarkRunLauncher } from "@/app/(app)/runs/benchmark-run-launcher";
import {
  BENCHMARK,
  DRAFT,
  REVISION,
  TASK,
  listingWire,
} from "@/data/prompt-workspaces.test-support";

import { fetchPromptListing, type PromptListing } from "@/data/prompt-workspaces-client";
import { promptWorkspaceKeys } from "@/data/prompt-workspaces-hooks";
import { ViewShown } from "@/lib/page-reads";
import { loads, visitFresh } from "@/test/beacons";
import { markCases, QUERY_STATES } from "@/test/mark-cases";
import { queryMarkStates, type ReadMode } from "@/test/query-mark-states";

import { PromptsWorkspace } from "./prompts-workspace";
import {
  createPromptWorkspaceTestFixture,
  OTHER_TASK,
  SKILL,
  twoTasks,
} from "./prompts-workspace.test-support";

const launched: ComponentProps<typeof BenchmarkRunLauncher>[] = [];

vi.mock("@/app/(app)/runs/benchmark-run-launcher", () => ({
  BenchmarkRunLauncher: (props: ComponentProps<typeof BenchmarkRunLauncher>) => {
    launched.push(props);
    return <p>launcher for {props.promptArms ? "two arms" : "one run"}</p>;
  },
}));

const fixture = createPromptWorkspaceTestFixture();
const { calls, views } = fixture.state;
const { remember, savedOpen, stubListing } = fixture;

beforeEach(() => {
  window.localStorage.clear();
  launched.length = 0;
  fixture.reset();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function renderWorkspace(onLaunched = vi.fn(), readOnly = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace
        benchmarkId={BENCHMARK}
        devUserId="dev-contributor"
        onLaunched={onLaunched}
        readOnly={readOnly}
      />
    </QueryClientProvider>,
  );
  return onLaunched;
}

/** An active Task QA target query sharing the app cache with the prompt picker. */
function RefinementTargetProbe({
  calls,
  choices = false,
  refreshGate,
}: {
  calls: number[];
  choices?: boolean;
  refreshGate?: Promise<void>;
}) {
  const targets = useQuery({
    queryKey: ["refinement-targets", BENCHMARK, "session"],
    queryFn: async () => {
      calls.push(calls.length + 1);
      if (refreshGate && calls.length > 1) await refreshGate;
      return choices ? `Refinement choices: ${savedOpen().join(",")}` : `Refinement targets ${calls.length}`;
    },
    staleTime: Infinity,
  });
  return <p>{targets.data ?? "Loading refinement targets"}</p>;
}

it("opens a ticked skill file in an editor and saves it", async () => {
  const user = userEvent.setup();
  renderWorkspace();

  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  await waitFor(() => expect(editor).toHaveValue("# Orchestrator\n"));
  await user.clear(editor);
  await user.type(editor, "tighter");
  await user.click(screen.getByRole("button", { name: `Save ${SKILL}` }));

  await waitFor(() =>
    expect(
      calls.find((call) => call.method === "PUT" && call.url.includes("/prompts/files/")),
    ).toMatchObject({ body: "tighter" }),
  );
});

it("offers no picking to an account the whole repository is not shared with", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  fixture.state.listing = listingWire({ picked: true });
  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} canPick={false} />
    </QueryClientProvider>,
  );

  expect(await screen.findByRole("button", { name: /Open pull request|Push edits to GitHub/ })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Pick prompts" })).not.toBeInTheDocument();
});

it("refreshes mounted refinement targets after prompt picks are saved or reset", async () => {
  const user = userEvent.setup();
  const calls: number[] = [];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  fixture.state.listing = listingWire({ picked: true });
  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
      <RefinementTargetProbe calls={calls} />
    </QueryClientProvider>,
  );

  expect(await screen.findByText("Refinement targets 1")).toBeInTheDocument();
  await user.click(await screen.findByRole("button", { name: "Pick prompts" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Save picks" })).toBeEnabled());
  await user.click(screen.getByRole("button", { name: "Save picks" }));
  expect(await screen.findByText("Refinement targets 2")).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Pick prompts" }));
  await user.click(await screen.findByRole("button", { name: "Use se.toml" }));
  expect(await screen.findByText("Refinement targets 3")).toBeInTheDocument();
  expect(calls).toEqual([1, 2, 3]);
});

it.each([false, true])("refreshes refinement choices after an in-flight view save completes (workspace unmounted: %s)", async (unmounted) => {
  const user = userEvent.setup();
  const targetCalls: number[] = [];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  let release!: () => void;
  fixture.state.viewGate = new Promise<void>((resolve) => { release = resolve; });
  const view = (workspace: boolean) => (
    <QueryClientProvider client={client}>
      {workspace ? <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} /> : null}
      <RefinementTargetProbe calls={targetCalls} choices />
    </QueryClientProvider>
  );
  const { rerender } = render(view(true));
  expect(await screen.findByText("Refinement choices:")).toBeInTheDocument();
  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  expect(targetCalls).toEqual([1]);
  if (unmounted) rerender(view(false));
  await act(async () => { release(); });
  expect(await screen.findByText(`Refinement choices: ${SKILL}`)).toBeInTheDocument();
  expect(targetCalls).toEqual([1, 2]);
});

it("saves a pending prompt view while refinement targets are refreshing", async () => {
  const user = userEvent.setup();
  const targetCalls: number[] = [];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  let releaseView!: () => void;
  let releaseRefresh!: () => void;
  fixture.state.viewGate = new Promise<void>((resolve) => { releaseView = resolve; });
  const refreshGate = new Promise<void>((resolve) => { releaseRefresh = resolve; });
  const viewSaves = () => calls.filter((call) => call.method === "PUT" && call.url.endsWith("/prompts/view"));

  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
      <RefinementTargetProbe calls={targetCalls} choices refreshGate={refreshGate} />
    </QueryClientProvider>,
  );

  expect(await screen.findByText("Refinement choices:")).toBeInTheDocument();
  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  await waitFor(() => expect(viewSaves()).toHaveLength(1));
  await user.click(screen.getByRole("checkbox", { name: SKILL }));

  await act(async () => { releaseView(); });
  try {
    await waitFor(() => expect(targetCalls.length).toBeGreaterThanOrEqual(2));
    await waitFor(() => expect(viewSaves()).toHaveLength(2));
  } finally {
    await act(async () => { releaseRefresh(); });
  }
});

it("reopens the files ticked on this benchmark at the last visit", async () => {
  const user = userEvent.setup();
  renderWorkspace();
  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  cleanup();

  renderWorkspace();

  expect(await screen.findByRole("checkbox", { name: SKILL })).toBeChecked();
  expect(await screen.findByRole("textbox", { name: `Edit ${SKILL}` })).toBeInTheDocument();
});

it("reopens a task instruction opened at the last visit", async () => {
  const INSTRUCTION = "evals/tasks/ge-002/instruction.md";
  const user = userEvent.setup();
  fixture.state.listing = twoTasks();
  renderWorkspace();
  const [, open] = await screen.findAllByRole("button", { name: "Open" });
  await user.click(open);
  await screen.findByRole("textbox", { name: `Edit ${INSTRUCTION}` });
  cleanup();

  renderWorkspace();

  expect(await screen.findByRole("textbox", { name: `Edit ${INSTRUCTION}` })).toBeInTheDocument();
  expect(screen.getAllByRole("button", { name: "Open" })[1]).toHaveAttribute("aria-pressed", "true");
});

it("opens a listed task step without offering or fetching its synthetic root", /** Opens only the listed step file. */ async () => {
  const user = userEvent.setup();
  const root = "evals/tasks/ge-001/instruction.md";
  const step = "evals/tasks/ge-001/steps/review/instruction.md";
  const data = twoTasks();
  fixture.state.listing = {
    ...data,
    tasks: [{ ...data.tasks[0]!, instruction_paths: [step] }, ...data.tasks.slice(1)],
  };
  renderWorkspace();

  const stepOpen = await screen.findByRole("button", { name: "Open steps/review/instruction.md" });
  expect(screen.getAllByRole("button", { name: "Open" })).toHaveLength(1);
  expect(calls.filter((call) => call.method === "GET" && call.url.includes("/prompts/files/"))).toEqual([]);
  await user.click(stepOpen);

  expect(await screen.findByRole("textbox", { name: `Edit ${step}` })).toHaveValue("# Orchestrator\n");
  const fileReads = calls.filter((call) => call.method === "GET" && call.url.includes("/prompts/files/"));
  expect(fileReads.map((call) => call.url)).toEqual([expect.stringContaining(`/prompts/files/${step}`)]);
  expect(fileReads.some((call) => call.url.endsWith(`/prompts/files/${root}`))).toBe(false);
});

it("keeps root-only and step-only task instructions openable", /** Opens declared instructions from both task kinds. */ async () => {
  const user = userEvent.setup();
  const root = "evals/tasks/ge-001/instruction.md";
  const step = "evals/tasks/ge-002/steps/review/instruction.md";
  const data = twoTasks();
  fixture.state.listing = {
    ...data,
    tasks: [data.tasks[0]!, { ...data.tasks[1]!, instruction_paths: [step], edited: true,
      draft_id: "60d190f2-5161-43d9-a99f-b838288e71bb", revision_id: "7c2e4a91-3b5d-4f6e-8a1c-9d0b2e4f6a74",
      other_changes: ["steps/review/instruction.md"] }],
  };
  renderWorkspace();

  const rootOpen = await screen.findByRole("button", { name: "Open" });
  expect(rootOpen.closest("div")).toHaveTextContent("edited");
  const stepOpen = screen.getByRole("button", { name: "Open steps/review/instruction.md" });
  expect(stepOpen.closest("div")).toHaveTextContent("edited");
  await user.click(rootOpen);
  expect(await screen.findByRole("textbox", { name: `Edit ${root}` })).toHaveValue("# Orchestrator\n");
  await user.click(stepOpen);
  expect(await screen.findByRole("textbox", { name: `Edit ${step}` })).toHaveValue("# Orchestrator\n");

  const fileReads = calls.filter((call) => call.method === "GET" && call.url.includes("/prompts/files/"));
  expect(fileReads.map((call) => call.url)).toEqual([
    expect.stringContaining(`/prompts/files/${root}`),
    expect.stringContaining(`/prompts/files/${step}`),
  ]);
});

it("drops a remembered file the benchmark no longer lists", async () => {
  remember(["src/plugin/skills/removed/SKILL.md", SKILL]);
  renderWorkspace();

  expect(await screen.findByRole("textbox", { name: `Edit ${SKILL}` })).toBeInTheDocument();
  expect(screen.queryByRole("textbox", { name: "Edit src/plugin/skills/removed/SKILL.md" })).toBeNull();
  await waitFor(() => expect(savedOpen()).toEqual([SKILL]));
});

/** Keep QA-selected step instructions available when Prompts opens or refreshes. */
it.each([false, true])("retains a QA-selected step instruction and lets Prompts reopen it (already mounted: %s)", async (mounted) => {
  const user = userEvent.setup();
  const step = "evals/tasks/ge-001/steps/review/instruction.md";
  const data = twoTasks();
  fixture.state.listing = {
    ...data,
    tasks: data.tasks.map((task) => task.task_id === TASK
      ? { ...task, instruction_paths: [step], other_changes: ["steps/review/instruction.md"] }
      : task),
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = promptWorkspaceKeys.listing("dev-contributor", BENCHMARK);
  remember(mounted ? [SKILL] : [step]);
  render(<QueryClientProvider client={client}><PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} /></QueryClientProvider>);
  await waitFor(() => expect(client.getQueryState(key)?.fetchStatus).toBe("idle"));
  if (mounted) {
    remember([step]);
    await act(async () => { await client.invalidateQueries({ queryKey: key }); });
  }

  const toggle = await screen.findByRole("button", { name: "Open steps/review/instruction.md" });
  expect(toggle).toHaveAttribute("aria-pressed", "true");
  expect(await screen.findByRole("textbox", { name: `Edit ${step}` })).toBeInTheDocument();
  expect(savedOpen()).toEqual([step]);
  expect(calls.filter((call) => call.url.endsWith("/prompts/view"))).toHaveLength(0);

  await user.click(toggle);
  await waitFor(() => expect(savedOpen()).toEqual([]));
  await user.click(toggle);
  await waitFor(() => expect(savedOpen()).toEqual([step]));
  cleanup();
  renderWorkspace();
  expect(await screen.findByRole("textbox", { name: `Edit ${step}` })).toBeInTheDocument();
  expect(savedOpen()).toEqual([step]);
});

it("brings back ticked task instructions from the last visit", async () => {
  const user = userEvent.setup();
  renderWorkspace();
  await user.click(await screen.findByRole("checkbox", { name: "Select dev-contributor/ge-002" }));
  await waitFor(() => expect(views.get(BENCHMARK)?.selected_task_ids).toEqual([OTHER_TASK]));
  cleanup();

  renderWorkspace();

  expect(await screen.findByRole("checkbox", { name: "Select dev-contributor/ge-002" })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-001" })).not.toBeChecked();
});

it("selects every task instruction at once, and clears them the same way", /** Half-tick, select all, then clear, each saved. */ async () => {
  const user = userEvent.setup();
  renderWorkspace();
  const all = await screen.findByRole("checkbox", { name: "Select all 2 task instructions" });
  await user.click(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-002" }));
  expect(all).not.toBeChecked();
  expect(all).toHaveAttribute("aria-checked", "mixed");
  expect((all as HTMLInputElement).indeterminate).toBe(true);

  await user.click(all);

  expect(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-001" })).toBeChecked();
  expect(all).toBeChecked();
  await waitFor(/** The server holds both tasks. */ () =>
    expect(new Set(views.get(BENCHMARK)?.selected_task_ids)).toEqual(new Set([TASK, OTHER_TASK])),
  );
  await user.click(all);
  expect(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-002" })).not.toBeChecked();
  await waitFor(/** The server holds none. */ () => expect(views.get(BENCHMARK)?.selected_task_ids).toEqual([]));
});

it("bulk-selects only tasks whose declared instructions include the root path", /** Step-only and undeclared roots cannot reach the root-edit endpoint. */ async () => {
  const user = userEvent.setup();
  const stepOnlyId = "fe3d0df0-a129-42a3-9af5-1a6bd25c83bf";
  const undeclaredRootId = "6c638ca3-890a-48a4-bafd-b504a15684a8";
  const valid = twoTasks();
  fixture.state.listing = {
    ...valid,
    tasks: [
      valid.tasks[0],
      { ...valid.tasks[1], instruction_paths: undefined },
      {
        ...valid.tasks[0],
        task_id: stepOnlyId,
        name: "dev-contributor/step-only",
        folder: "evals/tasks/step-only",
        path: "evals/tasks/step-only/instruction.md",
        instruction_paths: ["evals/tasks/step-only/steps/review/instruction.md"],
      },
      {
        ...valid.tasks[0],
        task_id: undeclaredRootId,
        name: "dev-contributor/undeclared-root",
        folder: "evals/tasks/undeclared-root",
        path: "evals/tasks/undeclared-root/instruction.md",
        instruction_paths: [],
      },
    ],
  };
  renderWorkspace();

  const stepOnly = await screen.findByRole("checkbox", { name: "Select dev-contributor/step-only" });
  const undeclaredRoot = screen.getByRole("checkbox", { name: "Select dev-contributor/undeclared-root" });
  expect(stepOnly).toBeDisabled();
  expect(undeclaredRoot).toBeDisabled();
  await user.click(screen.getByRole("checkbox", { name: "Select all 2 task instructions" }));

  expect(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-001" })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-002" })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Select all 2 task instructions" })).toBeChecked();
  expect(stepOnly).not.toBeChecked();
  expect(undeclaredRoot).not.toBeChecked();
  await waitFor(() =>
    expect(new Set(views.get(BENCHMARK)?.selected_task_ids)).toEqual(new Set([TASK, OTHER_TASK])),
  );
  expect(screen.getByRole("button", { name: "Edit selected instructions · 2" })).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Edit selected instructions · 2" }));
  await user.type(screen.getByRole("textbox", { name: "Replace this text" }), "old text");
  await user.type(screen.getByRole("textbox", { name: "With" }), "new text");
  await user.click(screen.getByRole("button", { name: "Apply to 2 tasks" }));

  await waitFor(() =>
    expect(calls.find((call) => call.url.endsWith("/prompts/instructions"))).toMatchObject({
      body: JSON.stringify({ op: "replace", task_ids: [TASK, OTHER_TASK], old: "old text", new: "new text" }),
    }),
  );
});

it("prunes persisted bulk selections to tasks with declared root instructions", /** A prior step-only tick cannot enter the root-edit request after reload. */ async () => {
  const stepOnlyId = "fe3d0df0-a129-42a3-9af5-1a6bd25c83bf";
  const undeclaredRootId = "6c638ca3-890a-48a4-bafd-b504a15684a8";
  const valid = twoTasks();
  fixture.state.listing = {
    ...valid,
    tasks: [
      valid.tasks[0],
      { ...valid.tasks[1], instruction_paths: undefined },
      {
        ...valid.tasks[0],
        task_id: stepOnlyId,
        name: "dev-contributor/step-only",
        folder: "evals/tasks/step-only",
        path: "evals/tasks/step-only/instruction.md",
        instruction_paths: ["evals/tasks/step-only/steps/review/instruction.md"],
      },
      {
        ...valid.tasks[0],
        task_id: undeclaredRootId,
        name: "dev-contributor/undeclared-root",
        folder: "evals/tasks/undeclared-root",
        path: "evals/tasks/undeclared-root/instruction.md",
        instruction_paths: [],
      },
    ],
  };
  remember([], BENCHMARK, [TASK, stepOnlyId, undeclaredRootId]);
  renderWorkspace();

  expect(await screen.findByRole("checkbox", { name: "Select dev-contributor/ge-001" })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Select dev-contributor/step-only" })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select dev-contributor/step-only" })).not.toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Select dev-contributor/undeclared-root" })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select dev-contributor/undeclared-root" })).not.toBeChecked();
  await waitFor(() => expect(views.get(BENCHMARK)?.selected_task_ids).toEqual([TASK]));
});

it("sends quick ticks in order, only the latest after the save in flight", async () => {
  const user = userEvent.setup();
  let release: () => void = () => {};
  fixture.state.viewGate = new Promise<void>((resolve) => (release = resolve));
  renderWorkspace();
  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  await user.click(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-001" }));
  await user.click(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-002" }));

  await act(async () => release());

  await waitFor(() =>
    expect(views.get(BENCHMARK)).toEqual({
      open_paths: [SKILL],
      selected_task_ids: [TASK, OTHER_TASK],
      saved: true,
    }),
  );
  const saves = calls.filter((call) => call.url.endsWith("/prompts/view"));
  expect(saves.map((call) => JSON.parse(String(call.body)))).toEqual([
    { open_paths: [SKILL], selected_task_ids: [] },
    { open_paths: [SKILL], selected_task_ids: [TASK, OTHER_TASK] },
  ]);
});

it("starts afresh from the next user's ticks when the identity switches", async () => {
  // The workspace stays mounted across a dev identity switch, so state kept for the first
  // user would otherwise be shown, and saved, as the second user's view.
  remember([SKILL]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The workspace as *devUserId* sees it, on one shared query client. */
  const view = (devUserId: string) => (
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId={devUserId} onLaunched={vi.fn()} />
    </QueryClientProvider>
  );
  const { rerender } = render(view("dev-contributor"));
  expect(await screen.findByRole("textbox", { name: `Edit ${SKILL}` })).toBeInTheDocument();
  views.clear();

  rerender(view("dev-admin-2"));

  expect(await screen.findByRole("checkbox", { name: SKILL })).not.toBeChecked();
  expect(screen.queryByRole("textbox", { name: `Edit ${SKILL}` })).toBeNull();
});

it("never imports a browser's old ticks, which no user owns", async () => {
  // The old key held only the benchmark id, so the first identity to open
  // the tab on that origin would have taken another user's ticks as its own.
  window.localStorage.setItem(`ge.prompts.open.${BENCHMARK}`, JSON.stringify([SKILL]));
  renderWorkspace();

  expect(await screen.findByRole("checkbox", { name: SKILL })).not.toBeChecked();
  expect(screen.queryByRole("textbox", { name: `Edit ${SKILL}` })).toBeNull();
  expect(calls.filter((call) => call.url.endsWith("/prompts/view"))).toEqual([]);
});

it("prunes against this visit's fetch even when a saver from the last visit lands first", async () => {
  // The unmounted saver's cache write counted as this visit's fetch, so the
  // one-shot prune ran against the cached listing and the fresh one never pruned.
  const REMOVED = "src/plugin/skills/review-orchestrator/OLD.md";
  const user = userEvent.setup();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const [skill] = twoTasks().skills;
  fixture.state.listing = listingWire({
    skills: [{ ...skill, files: [...skill.files, { ...skill.files[0], path: REMOVED }] }],
    tasks: twoTasks().tasks,
  });
  remember([REMOVED, SKILL]);
  await client.fetchQuery({
    queryKey: promptWorkspaceKeys.listing("dev-contributor", BENCHMARK),
    queryFn: () => fetchPromptListing(BENCHMARK),
  });
  let release: () => void = () => {};
  fixture.state.viewGate = new Promise<void>((resolve) => (release = resolve));
  /** The workspace on the one shared query client, as on a return to the tab. */
  const view = () => (
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>
  );
  // The first visit's own fetch completes; only the return visit's fetch is held.
  const first = render(view());
  await user.click(await screen.findByRole("checkbox", { name: "Select dev-contributor/ge-002" }));
  await waitFor(() => expect(client.getQueryState(promptWorkspaceKeys.listing("dev-contributor", BENCHMARK))?.fetchStatus).toBe("idle"));
  first.unmount();
  let arrive: (response: Response) => void = () => {};
  stubListing(() => new Promise<Response>((resolve) => (arrive = resolve)));
  render(view());
  await screen.findByRole("checkbox", { name: SKILL });

  await act(async () => release());
  await waitFor(() =>
    expect(
      client.getQueryData<PromptListing>(promptWorkspaceKeys.listing("dev-contributor", BENCHMARK))?.view
        .selectedTaskIds,
    ).toEqual([OTHER_TASK]),
  );
  await act(async () => arrive(Response.json({ ...twoTasks(), view: views.get(BENCHMARK) })));

  await waitFor(() => expect(screen.queryByRole("textbox", { name: `Edit ${REMOVED}` })).toBeNull());
  await waitFor(() => expect(savedOpen()).toEqual([SKILL]));
});

it("comes back to the saved ticks while this visit's listing is still loading", async () => {
  // A save left the cached listing's old view, so a return visit seeded
  // stale ticks and a tick made before the refetch landed overwrote the saved ones.
  const user = userEvent.setup();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The workspace on the one shared query client, as on a return to the tab. */
  const view = () => (
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>
  );
  const first = render(view());
  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  await waitFor(() => expect(savedOpen()).toEqual([SKILL]));
  first.unmount();
  stubListing(() => new Promise<Response>(() => {}));

  render(view());

  expect(await screen.findByRole("checkbox", { name: SKILL })).toBeChecked();
  expect(screen.getByRole("textbox", { name: `Edit ${SKILL}` })).toBeInTheDocument();
});

it("never prunes against the cached listing when a save lands before this visit's fetch", async () => {
  const ADDED = "src/plugin/skills/review-orchestrator/NEW.md";
  const user = userEvent.setup();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  remember([ADDED, SKILL]);
  await client.fetchQuery({
    queryKey: promptWorkspaceKeys.listing("dev-contributor", BENCHMARK),
    queryFn: () => fetchPromptListing(BENCHMARK),
  });
  stubListing(() => new Promise<Response>(() => {}));

  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>,
  );
  await user.click(await screen.findByRole("checkbox", { name: "Select dev-contributor/ge-002" }));
  await waitFor(() => expect(views.get(BENCHMARK)?.selected_task_ids).toEqual([OTHER_TASK]));
  await user.click(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-001" }));

  await waitFor(() => expect(views.get(BENCHMARK)?.selected_task_ids).toEqual([OTHER_TASK, TASK]));
  expect(savedOpen()).toEqual([ADDED, SKILL]);
});

it("never saves the ticks it only loaded", async () => {
  remember([SKILL]);
  renderWorkspace();

  expect(await screen.findByRole("textbox", { name: `Edit ${SKILL}` })).toBeInTheDocument();
  expect(calls.filter((call) => call.url.endsWith("/prompts/view"))).toEqual([]);
});

it("says so when the ticks could not be saved, and keeps them on screen", async () => {
  const user = userEvent.setup();
  const base = vi.mocked(fetch).getMockImplementation()!;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) =>
      String(input).endsWith("/prompts/view")
        ? Response.json({ detail: "database unavailable" }, { status: 503 })
        : base(input, init),
    ),
  );
  renderWorkspace();
  await user.click(await screen.findByRole("checkbox", { name: SKILL }));

  expect(await screen.findByText(/Your ticks were not saved/)).toHaveTextContent("database unavailable");
  expect(screen.getByRole("checkbox", { name: SKILL })).toBeChecked();
});

it("restores each benchmark's own open files when the workspace switches benchmark", async () => {
  const user = userEvent.setup();
  const OTHER = "8f6f2d3c-1b4a-4e59-9c7d-0a1b2c3d4e5f";
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The workspace for *benchmarkId* on the one shared query client. */
  const view = (benchmarkId: string) => (
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={benchmarkId} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>
  );
  const { rerender } = render(view(BENCHMARK));
  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  await screen.findByRole("textbox", { name: `Edit ${SKILL}` });

  rerender(view(OTHER));

  await waitFor(() => expect(screen.getByRole("checkbox", { name: SKILL })).not.toBeChecked());
  expect(savedOpen(OTHER)).toEqual([]);
  expect(savedOpen()).toEqual([SKILL]);
  rerender(view(BENCHMARK));
  await waitFor(() => expect(screen.getByRole("checkbox", { name: SKILL })).toBeChecked());
});

it("never carries an unsaved draft into another benchmark", async () => {
  const user = userEvent.setup();
  const OTHER = "8f6f2d3c-1b4a-4e59-9c7d-0a1b2c3d4e5f";
  remember([SKILL], OTHER);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  // The other benchmark was visited before, so its listing renders at once.
  await client.fetchQuery({
    queryKey: promptWorkspaceKeys.listing("dev-contributor", OTHER),
    queryFn: () => fetchPromptListing(OTHER),
  });
  /** The workspace for *benchmarkId* on the one shared query client. */
  const view = (benchmarkId: string) => (
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={benchmarkId} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>
  );
  const { rerender } = render(view(BENCHMARK));
  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  await waitFor(() => expect(editor).toHaveValue("# Orchestrator\n"));
  await user.type(editor, "draft");

  rerender(view(OTHER));

  await waitFor(() =>
    expect(screen.getByRole("textbox", { name: `Edit ${SKILL}` })).toHaveValue("# Orchestrator\n"),
  );
});

it("prunes remembered files against the fresh listing, not a cached one", async () => {
  const REMOVED = "src/plugin/skills/review-orchestrator/OLD.md";
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const [skill] = twoTasks().skills;
  fixture.state.listing = listingWire({
    skills: [{ ...skill, files: [...skill.files, { ...skill.files[0], path: REMOVED }] }],
    tasks: twoTasks().tasks,
  });
  remember([REMOVED, SKILL]);
  await client.fetchQuery({
    queryKey: promptWorkspaceKeys.listing("dev-contributor", BENCHMARK),
    queryFn: () => fetchPromptListing(BENCHMARK),
  });
  fixture.state.listing = twoTasks();

  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>,
  );

  await waitFor(() => expect(savedOpen()).toEqual([SKILL]));
  expect(screen.queryByRole("textbox", { name: `Edit ${REMOVED}` })).toBeNull();
});

it("prunes on a return visit while the cached listing is still fresh", async () => {
  const REMOVED = "src/plugin/skills/review-orchestrator/OLD.md";
  // The app's QueryClient keeps a listing fresh for 30 seconds (providers.tsx).
  // Review note (PR 839): the prune waits for a fetch made on this visit, never the cache,
  // so without the hook's `refetchOnMount: "always"` the saved ticks stay [REMOVED, SKILL] (red).
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  fixture.state.listing = twoTasks();
  remember([REMOVED, SKILL]);
  await client.fetchQuery({
    queryKey: promptWorkspaceKeys.listing("dev-contributor", BENCHMARK),
    queryFn: () => fetchPromptListing(BENCHMARK),
  });

  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>,
  );

  await waitFor(() => expect(savedOpen()).toEqual([SKILL]));
});

it("never prunes against the cached listing when this visit's fetch fails", async () => {
  const ADDED = "src/plugin/skills/review-orchestrator/NEW.md";
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = promptWorkspaceKeys.listing("dev-contributor", BENCHMARK);
  remember([ADDED, SKILL]);
  await client.fetchQuery({ queryKey: key, queryFn: () => fetchPromptListing(BENCHMARK) });
  stubListing(async () => Response.json({ detail: "unavailable" }, { status: 503 }));

  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>,
  );

  await waitFor(() => expect(client.getQueryState(key)?.status).toBe("error"));
  expect(savedOpen()).toEqual([ADDED, SKILL]);
  expect(calls.filter((call) => call.url.endsWith("/prompts/view"))).toEqual([]);
});

it("remembers a tick made before this visit's listing arrives", async () => {
  const user = userEvent.setup();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await client.fetchQuery({
    queryKey: promptWorkspaceKeys.listing("dev-contributor", BENCHMARK),
    queryFn: () => fetchPromptListing(BENCHMARK),
  });
  stubListing(() => new Promise<Response>(() => {}));

  const { unmount } = render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>,
  );
  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  unmount();

  await waitFor(() => expect(savedOpen()).toEqual([SKILL]));
});

it("keeps a remembered editor typed in before this visit's listing arrives", async () => {
  const REMOVED = "src/plugin/skills/review-orchestrator/OLD.md";
  const user = userEvent.setup();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const [skill] = twoTasks().skills;
  fixture.state.listing = listingWire({
    skills: [{ ...skill, files: [...skill.files, { ...skill.files[0], path: REMOVED }] }],
    tasks: twoTasks().tasks,
  });
  remember([REMOVED]);
  await client.fetchQuery({
    queryKey: promptWorkspaceKeys.listing("dev-contributor", BENCHMARK),
    queryFn: () => fetchPromptListing(BENCHMARK),
  });
  let arrive: (response: Response) => void = () => {};
  stubListing(() => new Promise<Response>((resolve) => (arrive = resolve)));

  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>,
  );
  const editor = await screen.findByRole("textbox", { name: `Edit ${REMOVED}` });
  await waitFor(() => expect(editor).toHaveValue("# Orchestrator\n"));
  await user.type(editor, "draft");
  await act(async () => arrive(Response.json(twoTasks())));

  await waitFor(() => expect(screen.queryByRole("checkbox", { name: REMOVED })).toBeNull());
  expect(screen.getByRole("textbox", { name: `Edit ${REMOVED}` })).toHaveValue("# Orchestrator\ndraft");
});

it("keeps the cached workspace and its drafts when this visit's fetch fails", async () => {
  const user = userEvent.setup();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  remember([SKILL]);
  await client.fetchQuery({
    queryKey: promptWorkspaceKeys.listing("dev-contributor", BENCHMARK),
    queryFn: () => fetchPromptListing(BENCHMARK),
  });
  let arrive: (response: Response) => void = () => {};
  stubListing(() => new Promise<Response>((resolve) => (arrive = resolve)));

  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>,
  );
  const editor = await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  await waitFor(() => expect(editor).toHaveValue("# Orchestrator\n"));
  await user.type(editor, "draft");
  await act(async () => arrive(Response.json({ detail: "unavailable" }, { status: 503 })));

  expect(await screen.findByRole("alert")).toHaveTextContent("unavailable");
  expect(screen.getByRole("textbox", { name: `Edit ${SKILL}` })).toHaveValue("# Orchestrator\ndraft");
});

it("keeps an editor with unsaved text open when a later listing drops its file", async () => {
  const user = userEvent.setup();
  renderWorkspace();
  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  await waitFor(() => expect(editor).toHaveValue("# Orchestrator\n"));
  await user.type(editor, "draft");

  fixture.state.listing = listingWire({ skills: [], tasks: listingWire().tasks });
  act(() => {
    focusManager.setFocused(false);
    focusManager.setFocused(true);
  });
  await waitFor(() => expect(screen.queryByRole("checkbox", { name: SKILL })).toBeNull());

  expect(screen.getByRole("textbox", { name: `Edit ${SKILL}` })).toHaveValue("# Orchestrator\ndraft");
});

it("holds the GitHub redirect while an editor has unsaved text", async () => {
  const user = userEvent.setup();
  renderWorkspace();

  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  await waitFor(() => expect(editor).toHaveValue("# Orchestrator\n"));
  await user.type(editor, "more");

  expect(screen.getByRole("button", { name: "Open pull request" })).toBeDisabled();
  expect(screen.getByText(/Save or discard unsaved edits/)).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: `Save ${SKILL}` }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Open pull request" })).toBeEnabled());
});

it("opens a binary file read-only instead of decoding it as text", async () => {
  const binary = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0xff, 0xfe]);
  const answer = vi.mocked(fetch).getMockImplementation();
  vi.mocked(fetch).mockImplementation(async (input, init) =>
    String(input).includes("/prompts/files/") && (init?.method ?? "GET") === "GET"
      ? new Response(binary)
      : answer!(input, init),
  );
  const user = userEvent.setup();
  renderWorkspace();

  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  expect(await screen.findByText(/not UTF-8 text/)).toBeInTheDocument();
  expect(screen.queryByRole("textbox", { name: `Edit ${SKILL}` })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: `Save ${SKILL}` })).not.toBeInTheDocument();
});

it("rereads the listing when the window regains focus, unlike the app default", async () => {
  const client = new QueryClient({
    defaultOptions: { queries: { staleTime: 0, refetchOnWindowFocus: false, retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>,
  );
  await screen.findByRole("button", { name: "Pick prompts" });
  const listings = () => calls.filter((call) => call.url.endsWith("/prompts")).length;
  expect(listings()).toBe(1);

  act(() => {
    focusManager.setFocused(false);
    focusManager.setFocused(true);
  });

  await waitFor(() => expect(listings()).toBe(2));
});

it("rereads an open file when the window regains focus, so a newer save warns", async () => {
  const client = new QueryClient({
    defaultOptions: { queries: { staleTime: 0, refetchOnWindowFocus: false, retry: false } },
  });
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>,
  );
  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  await waitFor(() => expect(editor).toHaveValue("# Orchestrator\n"));
  await user.type(editor, "mine");

  fixture.state.fileText = "# Saved in another tab\n";
  act(() => {
    focusManager.setFocused(false);
    focusManager.setFocused(true);
  });

  expect(await screen.findByText(/This file changed since you started editing/)).toBeInTheDocument();
});

/** Hold the listing reload a save or discard starts; the returned function releases it. */
function holdListingReload(): () => void {
  let release!: () => void;
  const held = new Promise<void>((resolve) => (release = resolve));
  const listing = fixture.state.listing as object;
  stubListing(async () => {
    await held;
    const view = views.get(BENCHMARK);
    return Response.json(view ? { ...listing, view } : listing);
  });
  return release;
}

/** Render the workspace on a client the test can read the file query from. */
function renderWorkspaceWithClient(): QueryClient {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>,
  );
  return client;
}

/** Wait until the open file's query holds the reread text and is done fetching, then flush renders. */
async function afterFileReread(client: QueryClient, text: string) {
  const key = promptWorkspaceKeys.file("dev-contributor", BENCHMARK, SKILL);
  await waitFor(() => {
    expect(client.getQueryData(key)).toBe(text);
    expect(client.getQueryState(key)?.fetchStatus).toBe("idle");
  });
  await act(async () => {});
}

it("never calls its own save a change underneath while the listing reloads", async () => {
  const user = userEvent.setup();
  const client = renderWorkspaceWithClient();
  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  await waitFor(() => expect(editor).toHaveValue("# Orchestrator\n"));
  await user.type(editor, "mine");

  const release = holdListingReload();
  fixture.state.fileText = "# Orchestrator\nmine";
  await user.click(screen.getByRole("button", { name: `Save ${SKILL}` }));
  await afterFileReread(client, "# Orchestrator\nmine");

  expect(screen.queryByText(/changed since you started editing/)).toBeNull();
  release();
  await waitFor(() => expect(screen.queryAllByText("unsaved")).toHaveLength(0));
  expect(screen.queryByText(/changed since you started editing/)).toBeNull();
});

it("never calls its own discard a change underneath while the listing reloads", async () => {
  const user = userEvent.setup();
  const listing = twoTasks() as { skills: { files: { edited: boolean }[] }[] };
  listing.skills[0].files[0].edited = true;
  fixture.state.listing = listing;
  fixture.state.fileText = "# Orchestrator\nedit";
  const client = renderWorkspaceWithClient();
  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  await waitFor(() => expect(editor).toHaveValue("# Orchestrator\nedit"));
  await user.type(editor, " more");

  const release = holdListingReload();
  fixture.state.fileText = "# Orchestrator\n";
  await user.click(screen.getByRole("button", { name: `Discard ${SKILL}` }));
  await afterFileReread(client, "# Orchestrator\n");

  expect(screen.queryByText(/changed since you started editing/)).toBeNull();
  release();
  await waitFor(() => expect(editor).toHaveValue("# Orchestrator\n"));
  expect(screen.queryByText(/changed since you started editing/)).toBeNull();
});

it("keeps the bulk edit folded until asked, then opens it on paper", /** Folded start, text kept across a close, paper card. */ async () => {
  const user = userEvent.setup();
  renderWorkspace();
  const toggle = await screen.findByRole("button", { name: "Edit selected instructions · 0" });
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByRole("textbox", { name: "Replace this text" })).toBeNull();

  await user.click(toggle);
  await user.type(screen.getByRole("textbox", { name: "Replace this text" }), "kept");
  await user.click(toggle);
  await user.click(toggle);

  const replace = screen.getByRole("textbox", { name: "Replace this text" });
  expect(toggle).toHaveAttribute("aria-expanded", "true");
  expect(replace).toHaveValue("kept");
  expect(replace.closest(".paper")).not.toBeNull();
});

it("replaces text in the selected tasks and lists the ones left alone", async () => {
  const user = userEvent.setup();
  renderWorkspace();

  await user.click(await screen.findByRole("checkbox", { name: "Select dev-contributor/ge-001" }));
  await user.click(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-002" }));
  expect(screen.queryByRole("radio", { name: "Append" })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Edit selected instructions · 2" }));
  await user.type(screen.getByRole("textbox", { name: "Replace this text" }), "Review the diff.");
  await user.type(screen.getByRole("textbox", { name: "With" }), "Review with the plugin.");
  await user.click(screen.getByRole("button", { name: "Apply to 2 tasks" }));

  const outcome = await screen.findByRole("region", { name: "Bulk edit outcome" });
  expect(within(outcome).getByText(/Edited 1/)).toBeInTheDocument();
  expect(within(outcome).getByText(/Left as they were 1/)).toBeInTheDocument();
  expect(within(outcome).getByText(/not in this instruction/)).toBeInTheDocument();
  const sent = calls.find((call) => call.url.endsWith("/instructions"));
  expect(JSON.parse(String(sent?.body))).toEqual({
    op: "replace",
    task_ids: [TASK, OTHER_TASK],
    old: "Review the diff.",
    new: "Review with the plugin.",
  });
});

it("keeps Run disabled, with its reason, until something is edited", async () => {
  fixture.state.listing = twoTasks(false);
  renderWorkspace();

  const run = await screen.findByRole("button", { name: "Run edited against committed" });
  expect(run).toBeDisabled();
  expect(screen.getByText(/Edit a skill file or an instruction first/)).toBeInTheDocument();
});

it.each(["instruction.md", "steps/legacy/instruction.md", "tests/test.sh"])("does not run a draft whose only change is %s outside declared prompts", /** Retained files remain editable without becoming an Edited instruction arm. */ async (relative) => {
  const data = twoTasks();
  fixture.state.listing = {
    ...data,
    tasks: [{ ...data.tasks[0]!, instruction_paths: ["evals/tasks/ge-001/steps/review/instruction.md"],
      instruction_edited: false, other_changes: [relative] }],
  };
  renderWorkspace();
  expect(await screen.findByRole("button", { name: "Run edited against committed" })).toBeDisabled();
  expect(screen.getByText(/Edit a skill file or an instruction first/)).toBeInTheDocument();
});

it("omits a legacy-only draft when edited skills enable the comparison", /** A skills comparison keeps the task on its committed instruction bytes. */ async () => {
  const user = userEvent.setup();
  fixture.state.listing = listingWire({
    tasks: [{ ...listingWire().tasks[0]!, instruction_paths: ["evals/tasks/ge-001/steps/review/instruction.md"],
      instruction_edited: false, other_changes: ["instruction.md"] }],
  });
  renderWorkspace();
  await user.click(await screen.findByRole("button", { name: "Run edited against committed" }));
  await screen.findByText("launcher for two arms");
  expect(launched.at(-1)!.promptArms!.taskDrafts).toEqual({});
  expect(screen.getByText(/Edited prompts: 0 instructions and skill files/)).toBeInTheDocument();
});

it.each([false, true])("warns only about changes outside declared step instructions (grader edited: %s)", /** Keep instruction edits marked while naming only additional task edits. */ async (graderEdited) => {
  const data = twoTasks();
  const step = "steps/review/instruction.md";
  fixture.state.listing = {
    ...data,
    tasks: data.tasks.map((task) => task.task_id === TASK
      ? { ...task, instruction_paths: [`${task.folder}/${step}`],
        other_changes: [step, ...(graderEdited ? ["tests/test.sh"] : [])] }
      : task),
  };
  renderWorkspace();

  const open = await screen.findByRole("button", { name: `Open ${step}` });
  expect(open.closest("div")).toHaveTextContent("edited");
  expect(screen.getByRole("button", { name: "Run edited against committed" })).toBeEnabled();
  if (graderEdited) {
    expect(screen.getByText("dev-contributor/ge-001 also changes tests/test.sh")).toBeInTheDocument();
  } else {
    expect(screen.queryByText(/also changes/)).not.toBeInTheDocument();
  }
});

it("launches both arms with the drafts and names a draft that changes its grader", async () => {
  const user = userEvent.setup();
  const onLaunched = renderWorkspace();

  await user.click(await screen.findByRole("button", { name: "Run edited against committed" }));

  await screen.findByText("launcher for two arms");
  const props = launched.at(-1)!;
  expect(props.promptArms).toEqual({
    committedOverlayId: "1f0e2d3c-4b5a-4968-8776-655443322110",
    editedOverlayId: "2a1b3c4d-5e6f-4a8b-9c0d-1e2f3a4b5c6d",
    taskDrafts: { [TASK]: { draftId: DRAFT, expectedRevisionId: REVISION } },
  });
  expect(props.taskSelection).toEqual({ mode: "all" });
  expect(screen.getByText(/dev-contributor\/ge-001 also changes tests\/test\.sh/)).toBeInTheDocument();
  props.onLaunched?.([]);
  expect(onLaunched).toHaveBeenCalledOnce();
});

it("picks prompts from the repository tree, starting from the current ones", async () => {
  const user = userEvent.setup();
  renderWorkspace();

  await user.click(await screen.findByRole("button", { name: "Pick prompts" }));
  const picker = await screen.findByRole("region", { name: "Pick prompts" });
  await user.type(within(picker).getByRole("searchbox", { name: "Filter paths" }), "review-");
  expect(
    within(picker).getByRole("checkbox", { name: "src/plugin/skills/review-orchestrator" }),
  ).toBeChecked();
  await user.click(
    within(picker).getByRole("checkbox", { name: "src/plugin/skills/review-security" }),
  );
  await user.click(within(picker).getByRole("button", { name: "Save picks" }));

  await waitFor(() =>
    expect(calls.find((call) => call.url.endsWith("/prompts/picks"))).toBeDefined(),
  );
  const saved = calls.find((call) => call.url.endsWith("/prompts/picks"));
  expect(JSON.parse(String(saved?.body))).toEqual({
    skills: ["src/plugin/skills/review-orchestrator", "src/plugin/skills/review-security"],
    files: ["src/review_core/launcher/prompt.md"],
  });
});

it("re-saves the configured roots, not the skills a parent folder expanded to", async () => {
  fixture.state.listing = { ...(fixture.state.listing as Record<string, unknown>), roots: { skills: ["src/plugin/skills"], files: ["src/**/*.tmpl"] } };
  const user = userEvent.setup();
  renderWorkspace();

  await user.click(await screen.findByRole("button", { name: "Pick prompts" }));
  const picker = await screen.findByRole("region", { name: "Pick prompts" });
  await user.click(within(picker).getByRole("button", { name: "Save picks" }));

  await waitFor(() =>
    expect(calls.find((call) => call.url.endsWith("/prompts/picks"))).toBeDefined(),
  );
  const saved = calls.find((call) => call.url.endsWith("/prompts/picks"));
  expect(JSON.parse(String(saved?.body))).toEqual({
    skills: ["src/plugin/skills"],
    files: ["src/**/*.tmpl"],
  });
});

it("lists an edit the listing no longer shows, so it can be discarded", async () => {
  const gone = "src/plugin/skills/review-old/SKILL.md";
  fixture.state.listing = {
    ...(fixture.state.listing as Record<string, unknown>),
    unlisted: [{ path: gone, size: 12, edited: true, changed_upstream: true, digest: `sha256:${"d".repeat(64)}` }],
  };
  const user = userEvent.setup();
  renderWorkspace();

  const stray = await screen.findByRole("region", { name: "Edits not in this listing" });
  expect(within(stray).getByText(gone)).toBeInTheDocument();
  expect(within(stray).queryByRole("button", { name: `Open ${gone}` })).not.toBeInTheDocument();
  expect(within(stray).getByText(/gone or changed in the repository/)).toBeInTheDocument();
  await user.click(within(stray).getByRole("button", { name: `Discard ${gone}` }));

  await waitFor(() =>
    expect(
      calls.find((call) => call.method === "DELETE" && call.url.endsWith(`/prompts/files/${gone}`)),
    ).toBeDefined(),
  );
});

/** Retained instruction edits stay inspectable without becoming executable selections. */
it.each(["instruction.md", "steps/legacy/instruction.md"].flatMap((relative) =>
  [true, false, undefined].map((marker) => ({ relative, marker })),
))("opens an unlisted legacy instruction only with API permission ($relative, $marker)", async ({ relative, marker }) => {
  const path = `evals/tasks/ge-001/${relative}`;
  const step = "evals/tasks/ge-001/steps/review/instruction.md";
  fixture.state.fileText = "Saved legacy instruction.";
  fixture.state.listing = {
    ...twoTasks(),
    tasks: [{ ...twoTasks().tasks[0]!, instruction_paths: [step], other_changes: [relative] }],
    unlisted: [{ path, size: 25, edited: true, changed_upstream: false, digest: `sha256:${"d".repeat(64)}`, instruction_recovery: marker }],
  };
  const user = userEvent.setup();
  renderWorkspace();
  const unlisted = await screen.findByRole("region", { name: "Edits not in this listing" });
  if (marker !== true) {
    expect(within(unlisted).queryByRole("button", { name: `Open ${path}` })).not.toBeInTheDocument();
    expect(within(unlisted).getByRole("button", { name: `Discard ${path}` })).toBeEnabled();
    return;
  }
  await user.click(within(unlisted).getByRole("button", { name: `Open ${path}` }));
  const editor = await screen.findByRole("region", { name: path });
  const text = within(editor).getByRole("textbox", { name: `Edit ${path}` });
  await waitFor(() => expect(text).toHaveValue("Saved legacy instruction."));
  expect(within(editor).getByRole("button", { name: `Discard ${path}` })).toBeEnabled();
  await user.type(text, " Reviewed.");
  expect(within(editor).getByRole("button", { name: `Close ${path}` })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Open pull request" })).toBeDisabled();
  await user.click(within(editor).getByRole("button", { name: `Save ${path}` }));
  await waitFor(() => expect(calls.some((call) => call.method === "PUT" && call.url.endsWith(`/prompts/files/${path}`))).toBe(true));
  await waitFor(() => expect(within(editor).getByRole("button", { name: `Close ${path}` })).toBeEnabled());
  expect(calls.filter((call) => call.url.endsWith("/prompts/view"))).toEqual([]);
});

/** Revoking the API marker keeps an already-open recovery buffer local and read-only. */
it("uses API permission when a retained instruction editor loses recovery eligibility", async () => {
  const path = "evals/tasks/ge-001/steps/legacy/instruction.md";
  const entry = { path, size: 25, edited: true, changed_upstream: false, digest: `sha256:${"d".repeat(64)}`, instruction_recovery: true };
  const listing = { ...twoTasks(), tasks: [{ ...twoTasks().tasks[0]!,
    instruction_paths: ["evals/tasks/ge-001/steps/current/instruction.md"], other_changes: ["steps/legacy/instruction.md"] }], unlisted: [entry] };
  fixture.state.listing = listing;
  fixture.state.fileText = "Retained instruction";
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><PromptsWorkspace benchmarkId={BENCHMARK}
    devUserId="dev-contributor" onLaunched={vi.fn()} /></QueryClientProvider>);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: `Open ${path}` }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${path}` });
  await user.type(editor, " local correction");
  fixture.state.listing = { ...listing, unlisted: [{ ...entry, instruction_recovery: false }] };
  await act(async () => { await client.invalidateQueries({ queryKey: promptWorkspaceKeys.listing("dev-contributor", BENCHMARK) }); });
  await waitFor(() => expect(editor).toHaveAttribute("readonly"));
  expect(editor).toHaveValue("Retained instruction local correction");
  const card = screen.getByRole("region", { name: path });
  expect(within(card).getByRole("button", { name: `Save ${path}` })).toBeDisabled();
  await user.click(within(card).getByRole("button", { name: `Discard ${path}` }));
  expect(calls.some(({ method, url }) => ["PUT", "DELETE"].includes(method) && url.endsWith(`/prompts/files/${path}`))).toBe(false);
});

it("holds both Save picks and Use se.toml while either is in flight", async () => {
  const user = userEvent.setup();
  const answer = vi.mocked(fetch).getMockImplementation();
  vi.mocked(fetch).mockImplementation(async (input, init) =>
    String(input).endsWith("/prompts/picks") ? new Promise<Response>(() => {}) : answer!(input, init),
  );
  fixture.state.listing = { ...(fixture.state.listing as Record<string, unknown>), picked: true };
  renderWorkspace();

  await user.click(await screen.findByRole("button", { name: "Pick prompts" }));
  const picker = await screen.findByRole("region", { name: "Pick prompts" });
  await waitFor(() => expect(within(picker).getByRole("button", { name: "Save picks" })).toBeEnabled());
  await user.click(within(picker).getByRole("button", { name: "Save picks" }));

  expect(within(picker).getByRole("button", { name: "Use se.toml" })).toBeDisabled();
});

it("leaves an excluded task out of both arms", async () => {
  const user = userEvent.setup();
  renderWorkspace();

  await user.click(await screen.findByRole("checkbox", { name: "Run dev-contributor/ge-002" }));
  await user.click(screen.getByRole("button", { name: "Run edited against committed" }));

  await screen.findByText("launcher for two arms");
  const props = launched.at(-1)!;
  expect(props.taskSelection).toEqual({ mode: "subset", taskIds: [TASK] });
  expect(props.selectedTaskCount).toBe(1);
  expect(Object.keys(props.promptArms!.taskDrafts)).toEqual([TASK]);
});

it("sends the owner to GitHub to open the pull request, or names the open one", async () => {
  const assign = vi.fn();
  vi.stubGlobal("location", { ...window.location, assign });
  const user = userEvent.setup();
  renderWorkspace();

  await user.click(await screen.findByRole("button", { name: "Open pull request" }));
  await waitFor(() =>
    expect(assign).toHaveBeenCalledWith("https://github.com/login/oauth/authorize?state=pr.x"),
  );

  cleanup();
  fixture.state.listing = {
    ...twoTasks(),
    pull_request: { number: 7, url: "https://github.com/o/r/pull/7", branch: "ge/prompts/x" },
  };
  renderWorkspace();
  expect(await screen.findByRole("button", { name: "Push edits to GitHub" })).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "#7" })).toHaveAttribute("href", "https://github.com/o/r/pull/7");
});

it("warns when the file changed under an unsaved draft", async () => {
  const user = userEvent.setup();
  renderWorkspace();

  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  await waitFor(() => expect(editor).toHaveValue("# Orchestrator\n"));
  await user.type(editor, "mine");
  fixture.state.fileText = "# Changed by a bulk edit\n";
  await user.click(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-001" }));
  await user.click(screen.getByRole("button", { name: "Edit selected instructions · 1" }));
  await user.type(screen.getByRole("textbox", { name: "Replace this text" }), "a");
  await user.click(screen.getByRole("button", { name: "Apply to 1 task" }));

  expect(await screen.findByText(/changed since you started editing/)).toBeInTheDocument();
});

it("drops built arms once an edit changes, so a launch never runs stale prompts", async () => {
  const user = userEvent.setup();
  renderWorkspace();

  await user.click(await screen.findByRole("button", { name: "Run edited against committed" }));
  await screen.findByText("launcher for two arms");

  const changed = twoTasks() as { skills: { files: { edited: boolean; digest: string | null }[] }[] };
  changed.skills[0]!.files[0]!.edited = true;
  changed.skills[0]!.files[0]!.digest = `sha256:${"b".repeat(64)}`;
  fixture.state.listing = changed;
  await user.click(screen.getByRole("checkbox", { name: SKILL }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  await user.type(editor, "x");
  await user.click(screen.getByRole("button", { name: `Save ${SKILL}` }));

  await waitFor(() => expect(screen.queryByText("launcher for two arms")).not.toBeInTheDocument());
  expect(screen.getByText(/edits changed since/i)).toBeInTheDocument();
});

it("drops built arms once a newer commit is imported, even with the same edits", async () => {
  const user = userEvent.setup();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>,
  );
  await user.click(await screen.findByRole("button", { name: "Run edited against committed" }));
  await screen.findByText("launcher for two arms");

  fixture.state.listing = { ...(fixture.state.listing as Record<string, unknown>), commit: "b".repeat(40) };
  await act(() => client.invalidateQueries());

  await waitFor(() => expect(screen.queryByText("launcher for two arms")).not.toBeInTheDocument());
});

it("holds Close and the tree's untick while an editor has unsaved text", async () => {
  const user = userEvent.setup();
  renderWorkspace();
  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  await waitFor(() => expect(editor).toHaveValue("# Orchestrator\n"));
  await user.type(editor, "more");

  expect(screen.getByRole("button", { name: `Close ${SKILL}` })).toBeDisabled();
  await user.click(screen.getByRole("checkbox", { name: SKILL }));
  expect(screen.getByRole("textbox", { name: `Edit ${SKILL}` })).toHaveValue("# Orchestrator\nmore");
});

it("lists a configured glob in the picker so it can be unticked", async () => {
  fixture.state.listing = {
    ...(fixture.state.listing as Record<string, unknown>),
    roots: { skills: ["src/plugin/skills/review-orchestrator"], files: ["src/**/*.tmpl"] },
  };
  const user = userEvent.setup();
  renderWorkspace();
  await user.click(await screen.findByRole("button", { name: "Pick prompts" }));
  const picker = await screen.findByRole("region", { name: "Pick prompts" });
  await waitFor(() => expect(within(picker).getByRole("button", { name: "Save picks" })).toBeEnabled());

  await user.click(within(picker).getByRole("checkbox", { name: "src/**/*.tmpl" }));
  await user.click(within(picker).getByRole("button", { name: "Save picks" }));

  await waitFor(() => expect(calls.find((call) => call.url.endsWith("/prompts/picks"))).toBeDefined());
  const saved = calls.find((call) => call.url.endsWith("/prompts/picks"));
  expect(JSON.parse(String(saved?.body))).toEqual({
    skills: ["src/plugin/skills/review-orchestrator"],
    files: [],
  });
});

it("reads prompts but offers no edit, run, pick or push when the benchmark is read-only", async () => {
  const user = userEvent.setup();
  renderWorkspace(vi.fn(), true);

  await user.click(await screen.findByRole("checkbox", { name: SKILL }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  await waitFor(() => expect(editor).toHaveValue("# Orchestrator\n"));
  expect(editor).toHaveAttribute("readonly");
  expect(screen.queryByRole("button", { name: `Save ${SKILL}` })).not.toBeInTheDocument();
  for (const name of ["Pick prompts", "Open pull request", "Run edited against committed"]) {
    expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
  }
  expect(screen.queryByRole("region", { name: "Bulk instruction edit" })).not.toBeInTheDocument();
  expect(screen.getByText(/read-only/)).toBeInTheDocument();
});

/** The workspace over *client*, in a view that is *shown* or kept mounted behind `hidden` as the benchmark page does. */
function workspaceUi(client: QueryClient, shown = true) {
  return (
    <QueryClientProvider client={client}>
      <ViewShown.Provider value={shown}>
        <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
      </ViewShown.Provider>
    </QueryClientProvider>
  );
}

/** The workspace and its query client, ready to render. */
function openWorkspace() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return { ui: workspaceUi(client), client };
}

/** Answer the prompt listing as *mode* says; every other request keeps the fixture's answer. */
function serveListing(mode: ReadMode) {
  const base = vi.mocked(fetch).getMockImplementation()!;
  let answered = false;
  fixture.stubListing(async () => {
    if (mode === "pending") return new Promise<Response>(() => undefined);
    const fail = mode === "failed" || (mode === "answered-then-failed" && answered);
    answered = true;
    return fail ? Response.json({ detail: "Server error" }, { status: 500 }) : base("/benchmarks/prompts");
  });
}

/** How each row of the shared mark table puts the prompt listing in its state. A new view's `refetchOnMount: "always"` clears
 *  a cached error before its first mark, so the cached-failure row keeps one view mounted hidden, fails its reread, then shows it. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  ...queryMarkStates({
    serve: serveListing,
    open: openWorkspace,
    key: promptWorkspaceKeys.listing("dev-contributor", BENCHMARK),
    url: `/benchmarks/custom/${BENCHMARK}`,
    loaded: () => screen.findByRole("checkbox", { name: SKILL }),
    failed: () => screen.findByRole("alert"),
  }),
  [QUERY_STATES[3]]: async () => {
    serveListing("answered-then-failed");
    const { client } = openWorkspace();
    const view = render(workspaceUi(client, false));
    await screen.findByRole("checkbox", { name: SKILL });
    await act(async () => {
      await client.refetchQueries({ queryKey: promptWorkspaceKeys.listing("dev-contributor", BENCHMARK) });
    });
    await screen.findByRole("alert");
    expect(loads()).toEqual([]);
    view.rerender(workspaceUi(client, true));
  },
};

it("has an arrangement for every prompts-workspace row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("prompts-workspace").map((row) => row.state).sort());
});

it.each(markCases("prompts-workspace"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh(`/benchmarks/custom/${BENCHMARK}`);
  await MARK_STATES[state]!();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});
