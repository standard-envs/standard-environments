import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { BENCHMARK, listingWire } from "@/data/prompt-workspaces.test-support";
import { PromptsWorkspace } from "./prompts-workspace";
import { createPromptWorkspaceTestFixture } from "./prompts-workspace.test-support";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

/** Saved and default proposal ticks describe scope, without requesting file content. */
it.each([false, true])("loads nine selected prompt names without file reads (saved %s)", async (saved) => {
  const fixture = createPromptWorkspaceTestFixture();
  fixture.reset();
  const paths = Array.from({ length: 9 }, (_, index) => `skills/review-${index}/SKILL.md`);
  fixture.state.listing = listingWire({
    skills: paths.map((path) => ({ folder: path.split("/")[1]!, path: path.replace("/SKILL.md", ""),
      files: [{ path, size: 120, edited: false, changed_upstream: false, digest: null }] })),
    view: { open_paths: paths, selected_task_ids: [], saved },
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}>
    <PromptsWorkspace benchmarkId={BENCHMARK} devUserId="dev-contributor" onLaunched={vi.fn()} />
  </QueryClientProvider>);

  await screen.findByRole("checkbox", { name: paths[8] });
  await waitFor(() => expect(screen.getByRole("checkbox", { name: paths[8] })).toBeChecked());
  expect(screen.queryAllByRole("textbox")).toHaveLength(0);
  expect(fixture.state.calls.filter((call) => call.url.includes("/prompts/files/"))).toEqual([]);
  expect(fixture.state.calls.filter((call) => call.url.endsWith("/prompts/view"))).toEqual([]);

  await userEvent.setup().click(screen.getByRole("button", { name: `Open ${paths[4]}` }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${paths[4]}` });
  await waitFor(() => expect(editor).toHaveValue("# Orchestrator\n"));
  expect(fixture.state.calls.filter((call) => call.url.includes("/prompts/files/")))
    .toEqual([expect.objectContaining({ method: "GET", url: expect.stringContaining(paths[4]!) })]);
  expect(screen.getAllByRole("checkbox").filter((box) => box.getAttribute("aria-label")?.includes("SKILL.md")))
    .toHaveLength(9);
  for (const path of paths) expect(screen.getByRole("checkbox", { name: path })).toBeChecked();
  expect(fixture.state.calls.filter((call) => call.url.endsWith("/prompts/view"))).toEqual([]);
});
