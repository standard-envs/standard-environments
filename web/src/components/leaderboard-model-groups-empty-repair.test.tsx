import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { LeaderboardGrouping } from "./leaderboard-model-groups";

const ID = "11111111-0000-4000-8000-0000000000aa";
const SECOND = "11111111-0000-4000-8000-0000000000bb";
const SETTINGS = "11111111-0000-4000-8000-0000000000cc";

/** Match persisted unavailable settings or a new unsaved setup with visible replacement tasks. */
function settings(existing: boolean) {
  return { settings_id: existing ? SETTINGS : null, version: "v1", task_ids: [] as string[], groups: [], unavailable: existing, editable: true, archived: false, task_count: 2,
    tasks: [{ task_id: ID, task_name: "Task A", org: "ge", versions: [1] }, { task_id: SECOND, task_name: "Task B", org: "ge", versions: [1] }],
    task_versions: [1], harness_versions: {}, models: [] };
}

afterEach(/** Release mounted queries and restore request and navigation fixtures. */ () => { cleanup(); vi.unstubAllGlobals(); localStorage.clear(); window.history.replaceState(null, "", "/"); });

it.each([
  ["custom", "custom", true], ["dataset", "custom", true], ["dataset", "public", true],
  ["custom", "custom", false], ["dataset", "custom", false], ["dataset", "public", false],
] as const)("preserves %s/%s empty membership until explicit repair, existing=%s", /** Repair persisted empty membership explicitly while retaining first-save defaults for unsaved settings. */ async (ownerKind, audience, existing) => {
  localStorage.setItem(`ge.leaderboard-grouping:owner:${ownerKind}:${ID}`, "models");
  window.history.replaceState(null, "", `/?leaderboard_models_audience=${audience}`);
  let live = settings(existing);
  const writes: Array<{ version: string; task_ids: string[]; groups: unknown[] }> = [];
  const fetch = vi.fn(/** Return production-shaped settings and retain each explicit membership write. */ async (url: string, init?: RequestInit) => {
    if (init?.method === "PUT") {
      const body = JSON.parse(init.body as string); writes.push(body);
      live = { ...live, task_ids: body.task_ids, unavailable: false, settings_id: SETTINGS };
    }
    return new Response(JSON.stringify(/\/(settings|summary)/.test(url) ? live : { items: [], total: 0, limit: 50, offset: 0, revision: "sha256:tasks", revisions: [], incomplete: [], unresolved_group_ids: [] }));
  });
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const standardKey = ["standard", ownerKind, audience];
  client.setQueryData(standardKey, { task_ids: [ID] });
  render(<QueryClientProvider client={client}><LeaderboardGrouping benchmarkId={ID} devUserId="owner" ownerKind={ownerKind} isAdmin standard={<p>Original Standard leaderboard</p>} /></QueryClientProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "Edit shared tasks" }));
  const editor = await screen.findByRole("region", { name: "Model group tasks" });
  if (existing) {
    expect(screen.getByText("Shared tasks: 0 selected")).toBeInTheDocument();
    expect(within(editor).getByLabelText("Task A")).not.toBeChecked();
    expect(within(editor).getByLabelText("Task B")).not.toBeChecked();
    fireEvent.click(within(editor).getByRole("button", { name: "Save model groups" }));
    expect(await within(editor).findByText("Select at least one task.")).toBeInTheDocument();
    expect(writes).toHaveLength(0);
    fireEvent.click(within(editor).getByLabelText("Task B"));
  } else {
    expect(within(editor).getByLabelText("Task A")).toBeChecked();
    expect(within(editor).getByLabelText("Task B")).toBeChecked();
  }
  fireEvent.click(within(editor).getByRole("button", { name: "Save model groups" }));
  await waitFor(/** Complete the explicit save and close the task editor. */ () => expect(screen.queryByRole("region", { name: "Model group tasks" })).not.toBeInTheDocument());
  expect(writes).toEqual([{ version: "v1", task_ids: existing ? [SECOND] : [ID, SECOND], groups: [] }]);
  expect(fetch.mock.calls.every(/** Keep repair reads and writes inside dedicated model-group routes. */ ([url]) => url.includes("/model-groups"))).toBe(true);
  expect(client.getQueryData(standardKey)).toEqual({ task_ids: [ID] });
  expect(client.getQueryState(standardKey)?.isInvalidated).toBe(false);
});
