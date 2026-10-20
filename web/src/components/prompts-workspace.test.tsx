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

import { PromptsWorkspace } from "./prompts-workspace";

const launched: ComponentProps<typeof BenchmarkRunLauncher>[] = [];

vi.mock("@/app/(app)/runs/benchmark-run-launcher", () => ({
  BenchmarkRunLauncher: (props: ComponentProps<typeof BenchmarkRunLauncher>) => {
    launched.push(props);
    return <p>launcher for {props.promptArms ? "two arms" : "one run"}</p>;
  },
}));

const SKILL = "src/plugin/skills/review-orchestrator/SKILL.md";
const OTHER_TASK = "f07f28e8-da90-4480-8e4e-f9d278a876f3";

/** A second, unedited task beside the fixture's edited one. */
const twoTasks = (edited = true) =>
  listingWire({
    skills: [
      {
        folder: "review-orchestrator",
        path: "src/plugin/skills/review-orchestrator",
        files: [{ path: SKILL, size: 120, edited: false, changed_upstream: false, digest: null }],
      },
    ],
    tasks: [
      { ...listingWire().tasks[0], edited, ...(edited ? {} : { draft_id: null, revision_id: null, other_changes: [] }) },
      {
        task_id: OTHER_TASK,
        name: "dev-contributor/ge-002",
        folder: "evals/tasks/ge-002",
        path: "evals/tasks/ge-002/instruction.md",
        instruction_paths: ["evals/tasks/ge-002/instruction.md"],
        edited: false,
        draft_id: null,
        revision_id: null,
        other_changes: [],
      },
    ],
  });

let listing: unknown;
let fileText = "# Orchestrator\n";
const calls: { method: string; url: string; body?: unknown }[] = [];

/** Each benchmark's saved ticks, as `PUT /prompts/view` keeps them in the database. */
interface ViewWire {
  readonly open_paths: string[];
  readonly selected_task_ids: string[];
  readonly saved: boolean;
}
const views = new Map<string, ViewWire>();
/** Seeds *benchmarkId*'s saved ticks, as if saved on an earlier visit. */
const remember = (open_paths: string[], benchmarkId = BENCHMARK, selected_task_ids: string[] = []) =>
  views.set(benchmarkId, { open_paths, selected_task_ids, saved: true });
/** The open files the server holds for *benchmarkId*. */
const savedOpen = (benchmarkId = BENCHMARK) => views.get(benchmarkId)?.open_paths ?? [];
/** The benchmark id a prompts route names. */
const benchmarkOf = (url: string) => url.split("/custom-benchmarks/")[1]?.split("/")[0] ?? "";
/** Holds view saves until released, to test their order; null answers at once. */
let viewGate: Promise<void> | null = null;

beforeEach(() => {
  window.localStorage.clear();
  launched.length = 0;
  calls.length = 0;
  views.clear();
  viewGate = null;
  listing = twoTasks();
  fileText = "# Orchestrator\n";
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      calls.push({ method, url, body: init?.body });
      if (url.endsWith("/prompts") && method === "GET") {
        const view = views.get(benchmarkOf(url));
        return Response.json(view ? { ...(listing as object), view } : listing);
      }
      if (url.endsWith("/prompts/view") && method === "PUT") {
        await viewGate;
        const body = JSON.parse(String(init?.body)) as Omit<ViewWire, "saved">;
        views.set(benchmarkOf(url), { ...body, saved: true });
        return Response.json({ ...body, saved: true });
      }
      if (url.includes("/prompts/files/") && method === "GET") return new Response(fileText);
      if (url.includes("/prompts/files/") && method === "DELETE") return new Response(null, { status: 204 });
      if (url.includes("/prompts/files/") && method === "PUT") {
        return Response.json({ path: SKILL, edited: true, size: 4, draft_id: null });
      }
      if (url.endsWith("/prompts/instructions")) {
        return Response.json({
          items: [
            { task_id: TASK, path: "evals/tasks/ge-001/instruction.md", edited: true, reason: null, draft_id: DRAFT },
            {
              task_id: OTHER_TASK,
              path: "evals/tasks/ge-002/instruction.md",
              edited: false,
              reason: "the text to replace is not in this instruction",
              draft_id: null,
            },
          ],
        });
      }
      if (url.endsWith("/prompts/tree")) {
        return Response.json({
          commit: "a".repeat(40),
          entries: [
            { path: "src", kind: "folder", size: 0 },
            { path: "src/plugin/skills", kind: "folder", size: 0 },
            { path: "src/plugin/skills/review-orchestrator", kind: "folder", size: 0 },
            { path: SKILL, kind: "file", size: 120 },
            { path: "src/plugin/skills/review-security", kind: "folder", size: 0 },
            { path: "src/plugin/skills/review-security/SKILL.md", kind: "file", size: 90 },
          ],
        });
      }
      if (url.endsWith("/prompts/picks") && method === "PUT") {
        return Response.json(JSON.parse(String(init?.body)));
      }
      if (url.endsWith("/prompts/picks") && method === "DELETE") return new Response(null, { status: 204 });
      if (new URL(url, "http://x").pathname.endsWith("/prompts/pull-request/start")) {
        return Response.json({ authorize_url: "https://github.com/login/oauth/authorize?state=pr.x" });
      }
      if (url.endsWith("/prompts/overlays")) {
        return Response.json({
          committed_overlay_id: "1f0e2d3c-4b5a-4968-8776-655443322110",
          edited_overlay_id: "2a1b3c4d-5e6f-4a8b-9c0d-1e2f3a4b5c6d",
        });
      }
      return new Response("not stubbed", { status: 500 });
    }),
  );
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

it("refreshes mounted refinement targets after prompt picks are saved or reset", async () => {
  const user = userEvent.setup();
  const calls: number[] = [];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  listing = listingWire({ picked: true });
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
  await user.click(await screen.findByRole("button", { name: "Use ge.toml" }));
  expect(await screen.findByText("Refinement targets 3")).toBeInTheDocument();
  expect(calls).toEqual([1, 2, 3]);
});

it.each([false, true])("refreshes refinement choices after an in-flight view save completes (workspace unmounted: %s)", async (unmounted) => {
  const user = userEvent.setup();
  const targetCalls: number[] = [];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  let release!: () => void;
  viewGate = new Promise<void>((resolve) => { release = resolve; });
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
  viewGate = new Promise<void>((resolve) => { releaseView = resolve; });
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
  listing = twoTasks();
  renderWorkspace();
  const [, open] = await screen.findAllByRole("button", { name: "Open" });
  await user.click(open);
  await screen.findByRole("textbox", { name: `Edit ${INSTRUCTION}` });
  cleanup();

  renderWorkspace();

  expect(await screen.findByRole("textbox", { name: `Edit ${INSTRUCTION}` })).toBeInTheDocument();
  expect(screen.getAllByRole("button", { name: "Open" })[1]).toHaveAttribute("aria-pressed", "true");
});

it("drops a remembered file the benchmark no longer lists", async () => {
  remember(["src/plugin/skills/removed/SKILL.md", SKILL]);
  renderWorkspace();

  expect(await screen.findByRole("textbox", { name: `Edit ${SKILL}` })).toBeInTheDocument();
  expect(screen.queryByRole("textbox", { name: "Edit src/plugin/skills/removed/SKILL.md" })).toBeNull();
  await waitFor(() => expect(savedOpen()).toEqual([SKILL]));
});

it.each([false, true])("retains a QA-selected step instruction and lets Prompts reopen it (already mounted: %s)", async (mounted) => {
  const user = userEvent.setup();
  const root = "evals/tasks/ge-001/instruction.md";
  const step = "evals/tasks/ge-001/steps/review/instruction.md";
  const data = twoTasks();
  listing = {
    ...data,
    tasks: data.tasks.map((task) => task.task_id === TASK
      ? { ...task, instruction_paths: [root, step] }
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

it("sends quick ticks in order, only the latest after the save in flight", async () => {
  const user = userEvent.setup();
  let release: () => void = () => {};
  viewGate = new Promise<void>((resolve) => (release = resolve));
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
  listing = listingWire({
    skills: [{ ...skill, files: [...skill.files, { ...skill.files[0], path: REMOVED }] }],
    tasks: twoTasks().tasks,
  });
  remember([REMOVED, SKILL]);
  await client.fetchQuery({
    queryKey: promptWorkspaceKeys.listing("dev-contributor", BENCHMARK),
    queryFn: () => fetchPromptListing(BENCHMARK),
  });
  let release: () => void = () => {};
  viewGate = new Promise<void>((resolve) => (release = resolve));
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

/** A fresh server default replaces an untouched old cache without saving a choice. */
it("refreshes enabled prompt defaults from the current listing", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = promptWorkspaceKeys.listing("dev-contributor", BENCHMARK);
  await client.fetchQuery({ queryKey: key, queryFn: () => fetchPromptListing(BENCHMARK) });
  listing = { ...twoTasks(), view: { open_paths: [SKILL], selected_task_ids: [], saved: false } };
  render(<QueryClientProvider client={client}><PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} /></QueryClientProvider>);
  await waitFor(() => expect(screen.getByRole("checkbox", { name: SKILL })).toBeChecked());
  expect(calls.filter((call) => call.url.endsWith("/prompts/view"))).toEqual([]);
  client.clear();
});

/** Refetched shared selections replace saved ticks without saving them back or losing dirty editors. */
it.each([
  { paths: ["evals/tasks/ge-002/instruction.md"], dirty: false },
  { paths: [], dirty: false },
  { paths: ["evals/tasks/ge-002/instruction.md"], dirty: true },
])("reconciles QA prompt selections after earlier local saves ($paths, dirty: $dirty)", async ({ paths, dirty }) => {
  remember([SKILL]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = promptWorkspaceKeys.listing("dev-contributor", BENCHMARK);
  const user = userEvent.setup();
  render(<QueryClientProvider client={client}><PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} /></QueryClientProvider>);
  const editor = await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  await waitFor(() => expect(client.getQueryState(key)?.fetchStatus).toBe("idle"));
  await user.click(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-001" }));
  await waitFor(() => expect(views.get(BENCHMARK)?.selected_task_ids).toEqual([TASK]));
  if (dirty) await user.type(editor, "unsaved correction");
  const savesBeforeRefresh = calls.filter((call) => call.url.endsWith("/prompts/view")).length;
  remember(paths, BENCHMARK, [TASK]);
  await act(async () => { await client.invalidateQueries({ queryKey: key }); });
  await waitFor(() => expect(screen.getByRole("checkbox", { name: SKILL })).not.toBeChecked());
  expect(screen.getAllByRole("button", { name: "Open" })[1]).toHaveAttribute("aria-pressed", String(paths.length > 0));
  if (dirty) expect(screen.getByRole("textbox", { name: `Edit ${SKILL}` })).toHaveValue("# Orchestrator\nunsaved correction");
  else expect(screen.queryByRole("textbox", { name: `Edit ${SKILL}` })).not.toBeInTheDocument();
  expect(calls.filter((call) => call.url.endsWith("/prompts/view"))).toHaveLength(savesBeforeRefresh);
  await user.click(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-002" }));
  await waitFor(() => expect(views.get(BENCHMARK)).toEqual({ open_paths: paths, selected_task_ids: [TASK, OTHER_TASK], saved: true }));
});

/** A late listing preserves local intent, then the next fetch adopts shared selections. */
it.each([false, true])("keeps local ticks during a refetch and reconciles the next saved view (save pending first: %s)", async (savePendingFirst) => {
  remember([SKILL]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = promptWorkspaceKeys.listing("dev-contributor", BENCHMARK);
  const user = userEvent.setup();
  render(<QueryClientProvider client={client}><PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} /></QueryClientProvider>);
  await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  await waitFor(() => expect(client.getQueryState(key)?.fetchStatus).toBe("idle"));
  let arrive!: (response: Response) => void;
  stubListing(() => new Promise<Response>((resolve) => { arrive = resolve; }));
  let releaseSave!: () => void;
  if (savePendingFirst) {
    viewGate = new Promise<void>((resolve) => { releaseSave = resolve; });
    await user.click(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-002" }));
    await waitFor(() => expect(calls.some((call) => call.url.endsWith("/prompts/view"))).toBe(true));
  }
  const refresh = client.invalidateQueries({ queryKey: key });
  await waitFor(() => expect(arrive).toBeTypeOf("function"));
  if (savePendingFirst) await act(async () => { releaseSave(); });
  else await user.click(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-002" }));
  await waitFor(() => expect(views.get(BENCHMARK)?.selected_task_ids).toEqual([OTHER_TASK]));
  await act(async () => {
    arrive(Response.json({ ...twoTasks(), commit: "b".repeat(40), view: { open_paths: [SKILL], selected_task_ids: [], saved: true } }));
    await refresh;
  });
  await screen.findByText(/at bbbbbbb/);
  expect(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-002" })).toBeChecked();
  expect(views.get(BENCHMARK)?.selected_task_ids).toEqual([OTHER_TASK]);
  const savesBeforeRefresh = calls.filter((call) => call.url.endsWith("/prompts/view")).length;
  remember([], BENCHMARK, [TASK]);
  stubListing(async () => Response.json({ ...twoTasks(), view: views.get(BENCHMARK) }));
  await act(async () => { await client.invalidateQueries({ queryKey: key }); });
  await waitFor(() => expect(screen.getByRole("checkbox", { name: SKILL })).not.toBeChecked());
  expect(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-001" })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-002" })).not.toBeChecked();
  expect(calls.filter((call) => call.url.endsWith("/prompts/view"))).toHaveLength(savesBeforeRefresh);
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
  listing = listingWire({
    skills: [{ ...skill, files: [...skill.files, { ...skill.files[0], path: REMOVED }] }],
    tasks: twoTasks().tasks,
  });
  remember([REMOVED, SKILL]);
  await client.fetchQuery({
    queryKey: promptWorkspaceKeys.listing("dev-contributor", BENCHMARK),
    queryFn: () => fetchPromptListing(BENCHMARK),
  });
  listing = twoTasks();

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
  listing = twoTasks();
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

/** Answers the listing GET with *answer*, every other request as the suite's stub. */
function stubListing(answer: () => Promise<Response>): void {
  const base = vi.mocked(fetch).getMockImplementation()!;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) =>
      String(input).endsWith("/prompts") && (init?.method ?? "GET") === "GET"
        ? answer()
        : base(input, init),
    ),
  );
}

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
  listing = listingWire({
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

  listing = listingWire({ skills: [], tasks: listingWire().tasks });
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

  fileText = "# Saved in another tab\n";
  act(() => {
    focusManager.setFocused(false);
    focusManager.setFocused(true);
  });

  expect(await screen.findByText(/This file changed since you started editing/)).toBeInTheDocument();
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
  listing = twoTasks(false);
  renderWorkspace();

  const run = await screen.findByRole("button", { name: "Run edited against committed" });
  expect(run).toBeDisabled();
  expect(screen.getByText(/Edit a skill file or an instruction first/)).toBeInTheDocument();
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
  listing = { ...(listing as Record<string, unknown>), roots: { skills: ["src/plugin/skills"], files: ["src/**/*.tmpl"] } };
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
  listing = {
    ...(listing as Record<string, unknown>),
    unlisted: [{ path: gone, size: 12, edited: true, changed_upstream: true, digest: `sha256:${"d".repeat(64)}` }],
  };
  const user = userEvent.setup();
  renderWorkspace();

  const stray = await screen.findByRole("region", { name: "Edits not in this listing" });
  expect(within(stray).getByText(gone)).toBeInTheDocument();
  expect(within(stray).getByText(/gone or changed in the repository/)).toBeInTheDocument();
  await user.click(within(stray).getByRole("button", { name: `Discard ${gone}` }));

  await waitFor(() =>
    expect(
      calls.find((call) => call.method === "DELETE" && call.url.endsWith(`/prompts/files/${gone}`)),
    ).toBeDefined(),
  );
});

it("holds both Save picks and Use ge.toml while either is in flight", async () => {
  const user = userEvent.setup();
  const answer = vi.mocked(fetch).getMockImplementation();
  vi.mocked(fetch).mockImplementation(async (input, init) =>
    String(input).endsWith("/prompts/picks") ? new Promise<Response>(() => {}) : answer!(input, init),
  );
  listing = { ...(listing as Record<string, unknown>), picked: true };
  renderWorkspace();

  await user.click(await screen.findByRole("button", { name: "Pick prompts" }));
  const picker = await screen.findByRole("region", { name: "Pick prompts" });
  await waitFor(() => expect(within(picker).getByRole("button", { name: "Save picks" })).toBeEnabled());
  await user.click(within(picker).getByRole("button", { name: "Save picks" }));

  expect(within(picker).getByRole("button", { name: "Use ge.toml" })).toBeDisabled();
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
  listing = {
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
  fileText = "# Changed by a bulk edit\n";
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
  listing = changed;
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

  listing = { ...(listing as Record<string, unknown>), commit: "b".repeat(40) };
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
  listing = {
    ...(listing as Record<string, unknown>),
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
