import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { BENCHMARK, listingWire } from "@/data/prompt-workspaces.test-support";
import { promptWorkspaceKeys } from "@/data/prompt-workspaces-hooks";
import { PromptsWorkspace } from "./prompts-workspace";
import { createPromptWorkspaceTestFixture } from "./prompts-workspace.test-support";

vi.mock("@/app/(app)/runs/benchmark-run-launcher", () => ({ BenchmarkRunLauncher: () => null }));
const fixture = createPromptWorkspaceTestFixture();

beforeEach(() => { fixture.reset(); });
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

/** Make production task rows declaring either steps or their root instruction. */
function taskRows(count: number, steps: number, first = 0) {
  return Array.from({ length: count }, (_, index) => {
    index += first;
    const folder = `evals/tasks/task-${index}`;
    const id = String(index).padStart(12, "0");
    return { task_id: `00000000-0000-4000-8000-${id}`,
      name: `Task ${index}`, folder, path: `${folder}/instruction.md`,
      instruction_paths: steps ? Array.from({ length: steps }, (_, step) => `${folder}/steps/step-${step}/instruction.md`) : [`${folder}/instruction.md`],
      edited: steps > 0, draft_id: steps ? `10000000-0000-4000-8000-${id}` : null,
      revision_id: steps ? `20000000-0000-4000-8000-${id}` : null,
      other_changes: steps ? [`steps/step-${steps - 1}/instruction.md`] : [] };
  });
}

/** Mount the real workspace against a fresh listing cache. */
function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<QueryClientProvider client={client}>
    <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="pagination-user" onLaunched={vi.fn()} />
  </QueryClientProvider>);
  return { client, ...view };
}

/** Paging preserves global choices and open editors while every declared instruction remains reachable. */
it("pages tasks and steps without changing saved selections", async () => {
  const tasks = taskRows(27, 256);
  tasks[0] = taskRows(1, 0)[0];
  tasks[25] = taskRows(1, 0, 25)[0];
  const savedPath = tasks[1].instruction_paths.at(-1)!;
  fixture.state.listing = listingWire({ skills: [], files: [], tasks });
  fixture.remember([savedPath], BENCHMARK, [tasks[0].task_id]);
  const user = userEvent.setup();
  const { container } = mount();
  await screen.findByRole("checkbox", { name: "Select Task 0" });
  expect(screen.queryByRole("checkbox", { name: "Select Task 25" })).not.toBeInTheDocument();
  expect(container.querySelectorAll('button[aria-label^="Open steps/"]')).toHaveLength(480);
  const editor = await screen.findByRole("textbox", { name: `Edit ${savedPath}` });
  await user.click(screen.getByRole("button", { name: "Next tasks" }));
  expect(screen.getByRole("checkbox", { name: "Select Task 25" })).not.toBeChecked();
  expect(editor).toBeInTheDocument();
  const nextInstructions = screen.getByRole("button", { name: "Next instructions for Task 26" });
  for (let page = 1; page < 13; page++) await user.click(nextInstructions);
  expect(nextInstructions).toBeDisabled();
  const lastStep = screen.getByRole("button", { name: "Open steps/step-255/instruction.md" });
  expect(lastStep.closest("div")).toHaveTextContent("edited");
  expect(fixture.state.calls.filter((call) => call.url.endsWith("/prompts/view"))).toHaveLength(0);
  await user.click(lastStep);
  const lastPath = tasks[26].instruction_paths.at(-1)!;
  expect(await screen.findByRole("textbox", { name: `Edit ${lastPath}` })).toBeInTheDocument();
  await waitFor(() => expect(fixture.savedOpen()).toEqual([savedPath, lastPath]));
  expect(fixture.state.views.get(BENCHMARK)?.selected_task_ids).toEqual([tasks[0].task_id]);

  await user.click(screen.getByRole("checkbox", { name: "Select all 2 task instructions" }));
  await waitFor(() => expect(fixture.state.views.get(BENCHMARK)?.selected_task_ids).toEqual([tasks[0].task_id, tasks[25].task_id]));
  await user.click(screen.getByRole("button", { name: "Previous tasks" }));
  expect(screen.getByRole("checkbox", { name: "Select Task 0" })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Select all 2 task instructions" })).toBeChecked();
  expect(editor).toBeInTheDocument();
});

/** Refreshed listings cannot leave task or instruction navigation on an empty retired page. */
it("clamps task and instruction pages when refreshed listings shrink", async () => {
  const tasks = taskRows(26, 0);
  tasks[0] = taskRows(1, 21)[0];
  fixture.state.listing = listingWire({ skills: [], files: [], tasks });
  const user = userEvent.setup();
  const { client } = mount();
  await screen.findByRole("checkbox", { name: "Select Task 0" });
  await user.click(screen.getByRole("button", { name: "Next instructions for Task 0" }));
  const shortened = { ...tasks[0], instruction_paths: tasks[0].instruction_paths.slice(0, 4) };
  fixture.state.listing = listingWire({ skills: [], files: [], tasks: [shortened, ...tasks.slice(1)] });
  await act(async () => { await client.invalidateQueries({ queryKey: promptWorkspaceKeys.listing("pagination-user", BENCHMARK) }); });
  expect(await screen.findByRole("button", { name: "Open steps/step-0/instruction.md" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Next instructions for Task 0" })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Next tasks" }));
  expect(screen.getByRole("checkbox", { name: "Select Task 25" })).toBeInTheDocument();
  fixture.state.listing = listingWire({ skills: [], files: [], tasks: [shortened] });
  await act(async () => { await client.invalidateQueries({ queryKey: promptWorkspaceKeys.listing("pagination-user", BENCHMARK) }); });
  expect(await screen.findByRole("checkbox", { name: "Select Task 0" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Next tasks" })).not.toBeInTheDocument();
});
