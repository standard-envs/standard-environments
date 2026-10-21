import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { BENCHMARK, listingWire } from "@/data/prompt-workspaces.test-support";
import { PromptsWorkspace } from "./prompts-workspace";
import { createPromptWorkspaceTestFixture } from "./prompts-workspace.test-support";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

/** Saved and default ticks open every editor with its text, with no click. */
it.each([false, true])("opens all nine ticked prompt files on load (saved %s)", async (saved) => {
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

  for (const path of paths) {
    const editor = await screen.findByRole("textbox", { name: `Edit ${path}` });
    await waitFor(() => expect(editor).toHaveValue("# Orchestrator\n"));
  }
  expect(screen.queryAllByRole("button", { name: /^Open skills\// })).toHaveLength(0);
  const reads = fixture.state.calls.filter((call) => call.url.includes("/prompts/files/"));
  expect(new Set(reads.map((call) => paths.find((path) => call.url.includes(path))))).toEqual(new Set(paths));
  expect(fixture.state.calls.filter((call) => call.url.endsWith("/prompts/view"))).toEqual([]);
});
