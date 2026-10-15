import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { LeaderboardGroupEditor, newComparisonGroup } from "./leaderboard-groups";
import type { ComparisonGroup, LeaderboardGroups } from "@/data/custom-benchmark-leaderboard";

const ID = "00000000-0000-4000-8000-000000000001";
const OTHER = "00000000-0000-4000-8000-000000000002";
const settings: LeaderboardGroups = { version: "opened", archived: false, groups: [], tasks: [{ task_id: ID, task_name: "Alpha", org: "owner", versions: [1, 2, 3, 4] }, { task_id: OTHER, task_name: "Beta", org: "owner", versions: [1, 2] }], run_groups: [{ group_id: ID, created_at: "2026-10-01", eligible_trials: 2 }], task_versions: [1, 2, 3, 4], harness_versions: { codex: ["1.0", "2.0"], "claude-code": ["1.0"] } };

/** Mount an editor whose preview and saves can be inspected. */
function mount(overrides: Partial<LeaderboardGroups> = {}, refuse = false, initial: Partial<ComparisonGroup> = {}) {
  const config = { ...settings, ...overrides };
  const group = { ...newComparisonGroup(config, "Group 2"), ...initial };
  const saved = vi.fn(async () => {});
  const close = vi.fn();
  const fetch = vi.fn(async (_url: string, init?: RequestInit) => new Response(JSON.stringify(init?.method === "POST" ? { items: [], total: 0, limit: 50, offset: 0, revision: "preview", revisions: [], incomplete: [], unresolved_group_ids: [], partitions: [{ partition_id: "partition", label: "codex v1", run_group_ids: [ID], covered_tasks: 1, task_count: 2, eligible_trials: 1 }], exclusions: { "Task version outside range": 2 } } : refuse ? { detail: "groups changed; reload settings" } : { ...config, groups: [group] }), { status: refuse && init?.method === "PUT" ? 409 : 200 }));
  vi.stubGlobal("fetch", fetch);
  const view = render(<LeaderboardGroupEditor benchmarkId={ID} settings={config} initial={group} onSaved={saved} onClose={close} />);
  return { ...view, fetch, saved, close, group, config };
}

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("previews group-wide ranges and saves task and allowed harness filters", async () => {
  const { fetch, saved } = mount();
  expect(screen.getByLabelText("Group name")).toHaveAttribute("maxlength", "200");
  fireEvent.click(screen.getByText("Tasks (2 selected)"));
  fireEvent.click(screen.getByLabelText(/Beta/));
  fireEvent.change(screen.getByLabelText("Task versions To"), { target: { value: "3" } });
  fireEvent.change(screen.getByLabelText("Task version comparisons"), { target: { value: "separate" } });
  expect(screen.queryByRole("heading", { name: "Contributing runs" })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Preview comparisons" }));
  expect(await screen.findByLabelText("Group preview")).toHaveTextContent("1 independent leaderboards");
  expect(screen.getByLabelText("Group preview")).toHaveTextContent("Task version outside range: 2");
  expect(fetch.mock.calls.some(([, init]) => init?.method === "PUT")).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "Save group and recalculate" }));
  await waitFor(() => expect(saved).toHaveBeenCalledOnce());
  const body = JSON.parse(String(fetch.mock.calls.find(([, init]) => init?.method === "PUT")?.[1]?.body));
  expect(body.version).toBe("opened");
  expect(body.groups[0]).toMatchObject({ task_ids: [ID], task_version_from: 1, task_version_to: 3, task_versions: "separate", run_group_ids: null });
});

it("keeps the opened concurrency token when the parent refreshes choices", async () => {
  const { rerender, group, config, fetch, saved, close } = mount();
  fireEvent.change(screen.getByLabelText("Group name"), { target: { value: "Pending edit" } });
  rerender(<LeaderboardGroupEditor benchmarkId={ID} settings={{ ...config, version: "refreshed" }} initial={group} onSaved={saved} onClose={close} />);
  fireEvent.click(screen.getByRole("button", { name: "Save group and recalculate" }));
  await waitFor(() => expect(saved).toHaveBeenCalledOnce());
  const body = JSON.parse(String(fetch.mock.calls.find(([, init]) => init?.method === "PUT")?.[1]?.body));
  expect(body.version).toBe("opened");
  expect(body.groups[0].name).toBe("Pending edit");
});

it("preserves pending edits on conflicts and refuses reversed ranges", async () => {
  mount({}, true);
  fireEvent.change(screen.getByLabelText("Group name"), { target: { value: "Pending edit" } });
  fireEvent.click(screen.getByRole("button", { name: "Save group and recalculate" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("groups changed");
  expect(screen.getByLabelText("Group name")).toHaveValue("Pending edit");
  fireEvent.change(screen.getByLabelText("Task versions From"), { target: { value: "4" } });
  fireEvent.change(screen.getByLabelText("Task versions To"), { target: { value: "2" } });
  expect(screen.getByRole("button", { name: "Save group and recalculate" })).toBeDisabled();
});

it("makes archived settings read-only", () => {
  mount({ archived: true });
  expect(screen.getByLabelText("Group name")).toBeDisabled();
  expect(screen.getByRole("button", { name: "Save group and recalculate" })).toBeDisabled();
});


it("clears an older explicit run filter when saving task and version settings", async () => {
  const { fetch, saved } = mount({}, false, { run_group_ids: [ID] });
  expect(screen.queryByLabelText("Selected run groups")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Save group and recalculate" }));
  await waitFor(() => expect(saved).toHaveBeenCalledOnce());
  const body = JSON.parse(String(fetch.mock.calls.find(([, init]) => init?.method === "PUT")?.[1]?.body));
  expect(body.groups[0].run_group_ids).toBeNull();
});
