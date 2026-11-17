// okf/architectures/prompt-workspaces.md lists the other Prompts test files, not this one: it states no page_load rule,
// which okf/architectures/gcp-control-plane.md owns, so these rows are not a source for that note.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { BENCHMARK } from "@/data/prompt-workspaces.test-support";
import { promptWorkspaceKeys } from "@/data/prompt-workspaces-hooks";
import { ViewShown } from "@/lib/page-reads";
import { loads, visitFresh } from "@/test/beacons";
import { markCases, QUERY_STATES } from "@/test/mark-cases";
import { queryMarkStates, type ReadMode } from "@/test/query-mark-states";

import { PromptsWorkspace } from "./prompts-workspace";
import { createPromptWorkspaceTestFixture, SKILL } from "./prompts-workspace.test-support";

const fixture = createPromptWorkspaceTestFixture();

beforeEach(() => {
  window.localStorage.clear();
  fixture.reset();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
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
