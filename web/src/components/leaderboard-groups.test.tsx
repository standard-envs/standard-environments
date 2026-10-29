import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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


it("hides the whole editor while retaining its unsaved draft and preview", async () => {
  const { fetch, saved, close } = mount();
  fireEvent.change(screen.getByLabelText("Group name"), { target: { value: "Pending comparison" } });
  fireEvent.click(screen.getByText("Tasks (2 selected)"));
  fireEvent.click(screen.getByLabelText(/Beta/));
  fireEvent.change(screen.getByLabelText("Find group tasks"), { target: { value: "Alpha" } });
  fireEvent.change(screen.getByLabelText("Task versions To"), { target: { value: "3" } });
  fireEvent.click(screen.getByText("Harnesses and versions (2 selected)"));
  fireEvent.click(screen.getByLabelText("claude-code"));
  fireEvent.click(screen.getByRole("button", { name: "Preview comparisons" }));
  const preview = await screen.findByLabelText("Group preview");
  const input = screen.getByLabelText("Group name");
  const hide = screen.getByRole("button", { name: "Hide group settings" });
  expect(hide).toHaveAttribute("aria-expanded", "true");
  const content = document.getElementById(hide.getAttribute("aria-controls")!);
  expect(content).toContainElement(input);
  fireEvent.click(hide);
  const show = screen.getByRole("button", { name: "Show group settings" });
  expect(show).toHaveAttribute("aria-expanded", "false");
  expect(input).toBeInTheDocument();
  expect(input).not.toBeVisible();
  expect(preview).not.toBeVisible();
  expect(screen.queryByRole("button", { name: "Cancel" })).not.toBeInTheDocument();
  expect(close).not.toHaveBeenCalled();
  expect(saved).not.toHaveBeenCalled();
  expect(fetch).toHaveBeenCalledTimes(1);
  fireEvent.click(show);
  expect(screen.getByLabelText("Group name")).toBe(input);
  expect(input).toHaveValue("Pending comparison");
  expect(screen.getByLabelText("Find group tasks")).toHaveValue("Alpha");
  expect(screen.getByLabelText("Task versions To")).toHaveValue("3");
  expect(screen.getByLabelText("claude-code")).not.toBeChecked();
  expect(screen.getByText("Tasks (1 selected)").closest("details")).toHaveAttribute("open");
  expect(preview).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Save group and recalculate" }));
  await waitFor(() => expect(saved).toHaveBeenCalledOnce());
  const body = JSON.parse(String(fetch.mock.calls.find(([, init]) => init?.method === "PUT")?.[1]?.body));
  expect(body.version).toBe("opened");
  expect(body.groups[0]).toMatchObject({ name: "Pending comparison", task_ids: [ID], task_version_to: 3, harness_versions: { codex: ["1.0", "2.0"] } });
  expect(Object.keys(body.groups[0].harness_versions)).toEqual(["codex"]);
});


const TERRA: [string, string] = ["openai", "gpt-6.1-terra"];
const HAIKU: [string, string] = ["openrouter", "anthropic/claude-haiku-5.5"];
const MODEL_CHOICES = { harness_models: { codex: { "1.0": [TERRA, HAIKU] } } };

/** The request body of the editor's last call with `method`. */
function sent(fetch: ReturnType<typeof mount>["fetch"], method: string) {
  return JSON.parse(String(fetch.mock.calls.findLast(([, init]) => init?.method === method)?.[1]?.body));
}

it("lists the models that ran on a harness version and sends the picked ones", async () => {
  const { fetch, saved } = mount(MODEL_CHOICES);
  fireEvent.click(screen.getByText("Harnesses and versions (2 selected)"));
  const models = screen.getByRole("group", { name: "Models for codex 1.0" });
  expect(within(models).getByLabelText("All models")).toBeChecked();
  fireEvent.click(within(models).getByLabelText("All models"));
  fireEvent.click(within(models).getByLabelText("openrouter/anthropic/claude-haiku-5.5"));
  fireEvent.click(screen.getByRole("button", { name: "Preview comparisons" }));
  await screen.findByLabelText("Group preview");
  expect(sent(fetch, "POST").harness_models).toEqual({ codex: { "1.0": [TERRA] } });
  fireEvent.click(screen.getByRole("button", { name: "Save group and recalculate" }));
  await waitFor(() => expect(saved).toHaveBeenCalledOnce());
  expect(sent(fetch, "PUT").groups[0].harness_models).toEqual({ codex: { "1.0": [TERRA] } });
});

it("drops a version's model list with All models or the version, and refuses an empty list", async () => {
  const { fetch, saved } = mount(MODEL_CHOICES, false, { harness_models: { codex: { "1.0": [TERRA] } } });
  fireEvent.click(screen.getByText("Harnesses and versions (2 selected)"));
  const save = screen.getByRole("button", { name: "Save group and recalculate" });
  /** The codex 1.0 model choices, read afresh after each re-render. */
  const models = () => screen.getByRole("group", { name: "Models for codex 1.0" });
  fireEvent.click(within(models()).getByLabelText("openai/gpt-6.1-terra"));
  expect(save).toBeDisabled();
  expect(within(models()).getByText("Pick at least one model, or choose All models.")).toBeInTheDocument();
  fireEvent.click(within(models()).getByLabelText("All models"));
  expect(save).toBeEnabled();
  fireEvent.click(within(models()).getByLabelText("All models"));
  fireEvent.click(within(screen.getByRole("group", { name: "codex" })).getByLabelText("1.0"));
  expect(screen.queryByRole("group", { name: "Models for codex 1.0" })).not.toBeInTheDocument();
  fireEvent.click(save);
  await waitFor(() => expect(saved).toHaveBeenCalledOnce());
  expect(sent(fetch, "PUT").groups[0].harness_models).toEqual({});
});

it("combines allowed harnesses and versions without offering split controls", async () => {
  const { fetch, saved } = mount({}, false, { harnesses: "separate", harness_version_mode: "separate" });
  expect(screen.queryByLabelText("Harness comparisons")).not.toBeInTheDocument();
  expect(screen.queryByLabelText("Harness version comparisons")).not.toBeInTheDocument();
  expect(screen.getByLabelText("Task version comparisons")).toBeInTheDocument();
  expect(newComparisonGroup(settings, "New group")).toMatchObject({ harnesses: "combine", harness_version_mode: "combine" });
  fireEvent.click(screen.getByRole("button", { name: "Save group and recalculate" }));
  await waitFor(() => expect(saved).toHaveBeenCalledOnce());
  const body = JSON.parse(String(fetch.mock.calls.find(([, init]) => init?.method === "PUT")?.[1]?.body));
  expect(body.groups[0]).toMatchObject({ harnesses: "combine", harness_version_mode: "combine" });
});
