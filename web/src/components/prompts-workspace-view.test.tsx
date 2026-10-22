import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { BENCHMARK, TASK } from "@/data/prompt-workspaces.test-support";
import { fetchPromptListing, type PromptListing } from "@/data/prompt-workspaces-client";
import { promptWorkspaceKeys } from "@/data/prompt-workspaces-hooks";

import { PromptsWorkspace } from "./prompts-workspace";
import { createPromptWorkspaceTestFixture, OTHER_TASK, SKILL, twoTasks } from "./prompts-workspace.test-support";

const fixture = createPromptWorkspaceTestFixture();
const { calls, views } = fixture.state;
const { remember, stubListing } = fixture;

beforeEach(() => {
  window.localStorage.clear();
  fixture.reset();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

/** A server default replaces an untouched cached view without writing a choice. */
it("refreshes enabled prompt defaults from the current listing", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = promptWorkspaceKeys.listing("dev-contributor", BENCHMARK);
  await client.fetchQuery({ queryKey: key, queryFn: () => fetchPromptListing(BENCHMARK) });
  fixture.state.listing = { ...twoTasks(), view: { open_paths: [SKILL], selected_task_ids: [], saved: false } };

  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>,
  );

  await waitFor(() => expect(screen.getByRole("checkbox", { name: SKILL })).toBeChecked());
  expect(calls.filter((call) => call.url.endsWith("/prompts/view"))).toEqual([]);
  client.clear();
});

/** Removes a retained bulk tick when its task no longer executes a root instruction. */
it("drops a saved bulk tick when the refreshed listing no longer declares its root", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = promptWorkspaceKeys.listing("dev-contributor", BENCHMARK);
  remember([], BENCHMARK, [TASK]);

  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>,
  );

  expect(await screen.findByRole("checkbox", { name: "Select dev-contributor/ge-001" })).toBeChecked();
  await waitFor(() => expect(client.getQueryState(key)?.fetchStatus).toBe("idle"));
  fixture.state.listing = {
    ...twoTasks(),
    tasks: twoTasks().tasks.map((task) => task.task_id === TASK
      ? { ...task, instruction_paths: [`${task.folder}/steps/review/instruction.md`] }
      : task),
  };
  remember([], BENCHMARK, [TASK]);
  await act(async () => { await client.invalidateQueries({ queryKey: key }); });

  expect(client.getQueryData<PromptListing>(key)?.tasks.find((task) => task.taskId === TASK)?.instructionPaths)
    .toEqual(["evals/tasks/ge-001/steps/review/instruction.md"]);
  await waitFor(() => expect(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-001" })).toBeDisabled());
  const root = screen.getByRole("checkbox", { name: "Select dev-contributor/ge-001" });
  expect(root).toBeDisabled();
  expect(root).not.toBeChecked();
  await waitFor(() => expect(views.get(BENCHMARK)?.selected_task_ids).toEqual([]));
});

/** Refetched saved selections replace old ticks without losing unsaved editor text. */
it.each([
  { paths: ["evals/tasks/ge-002/instruction.md"], dirty: false },
  { paths: [], dirty: false },
  { paths: ["evals/tasks/ge-002/instruction.md"], dirty: true },
])("reconciles QA prompt selections after earlier local saves ($paths, dirty: $dirty)", async ({ paths, dirty }) => {
  remember([SKILL]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = promptWorkspaceKeys.listing("dev-contributor", BENCHMARK);
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>,
  );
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
  if (dirty) {
    expect(screen.getByRole("textbox", { name: `Edit ${SKILL}` })).toHaveValue("# Orchestrator\nunsaved correction");
  } else {
    expect(screen.queryByRole("textbox", { name: `Edit ${SKILL}` })).not.toBeInTheDocument();
  }
  expect(calls.filter((call) => call.url.endsWith("/prompts/view"))).toHaveLength(savesBeforeRefresh);
  await user.click(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-002" }));
  await waitFor(() => expect(views.get(BENCHMARK)).toEqual({
    open_paths: paths,
    selected_task_ids: [TASK, OTHER_TASK],
    saved: true,
  }));
});

/** A late listing preserves local ticks, then adopts shared selections on the next fetch. */
it.each([false, true])("keeps local ticks during a refetch and reconciles the next saved view (save pending first: %s)", async (savePendingFirst) => {
  remember([SKILL]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = promptWorkspaceKeys.listing("dev-contributor", BENCHMARK);
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>,
  );
  await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  await waitFor(() => expect(client.getQueryState(key)?.fetchStatus).toBe("idle"));
  let arrive!: (response: Response) => void;
  stubListing(() => new Promise<Response>((resolve) => { arrive = resolve; }));
  let releaseSave!: () => void;
  if (savePendingFirst) {
    fixture.state.viewGate = new Promise<void>((resolve) => { releaseSave = resolve; });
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

/** Repeating an old acknowledged selection must save after a different fetched view. */
it("saves an earlier acknowledged choice again after adopting another tab's view", async () => {
  remember([SKILL]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = promptWorkspaceKeys.listing("dev-contributor", BENCHMARK);
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={client}>
      <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
    </QueryClientProvider>,
  );
  await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  await user.click(screen.getByRole("checkbox", { name: "Select dev-contributor/ge-001" }));
  await waitFor(() => expect(views.get(BENCHMARK)).toEqual({
    open_paths: [SKILL], selected_task_ids: [TASK], saved: true,
  }));
  remember([], BENCHMARK, [TASK]);
  await act(async () => { await client.invalidateQueries({ queryKey: key }); });
  await waitFor(() => expect(screen.getByRole("checkbox", { name: SKILL })).not.toBeChecked());
  const before = calls.filter((call) => call.url.endsWith("/prompts/view")).length;
  await user.click(screen.getByRole("checkbox", { name: SKILL }));
  await waitFor(() => expect(calls.filter((call) => call.url.endsWith("/prompts/view"))).toHaveLength(before + 1));
  expect(views.get(BENCHMARK)).toEqual({ open_paths: [SKILL], selected_task_ids: [TASK], saved: true });
  await act(async () => { await client.invalidateQueries({ queryKey: key }); });
  expect(screen.getByRole("checkbox", { name: SKILL })).toBeChecked();
});
