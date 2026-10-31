import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { roundWire } from "@/data/custom-benchmark-rounds.test-support";
import { modelGroupKey } from "@/data/leaderboard-model-groups";
import { LeaderboardGrouping } from "./leaderboard-model-groups";

const ID = "11111111-0000-4000-8000-0000000000aa";
const GROUP = "11111111-0000-4000-8000-0000000000bb";
const SECOND = "11111111-0000-4000-8000-0000000000cc";
const model = { model_provider: "openai", model_name: "gpt-test", reasoning_effort: "high" };
const saved = { group_id: GROUP, name: "Reliable model", ...model, task_version_from: 2, task_version_to: 3, harness_versions: { codex: ["1"] } };

/** Match production settings, including exact reasoning and version choices. */
function settings(overrides: Record<string, unknown> = {}) {
  return { version: "v1", groups: [saved], task_ids: [ID], archived: false, editable: true, unavailable: false,
    tasks: [{ task_id: ID, task_name: "Task A", org: "ge", versions: [2, 3] }, { task_id: SECOND, task_name: "Task B", org: "ge", versions: [2, 3] }],
    task_versions: [2, 3], harness_versions: { codex: ["1", "2"] }, models: [model, { ...model, reasoning_effort: null }], ...overrides };
}

/** Preserve projected configuration identity and original trial evidence on each model-group row. */
function row(overrides: Record<string, unknown> = {}) {
  return { configuration_id: "sha256:projected", model_group_id: GROUP, model_group_name: saved.name, configuration: roundWire().configuration,
    rank: 1, mean_score: 0.42, completed_rounds: 2, covered_tasks: 2, task_count: 2, next_round_covered_tasks: 1, pass_at_k: { "2": 0.6 },
    evidence: [{ task_id: ID, task_name: "Task A", trial_id: ID, job_id: ID, group_id: GROUP, round_number: 1, score: 0.42, included: true, task_version: 2 }], ...overrides };
}

/** Match the aggregate page, with incomplete groups included once in items. */
function page(overrides: Record<string, unknown> = {}) {
  return { items: [row()], total: 1, limit: 50, offset: 0, revision: "sha256:tasks", revisions: [], incomplete: [], unresolved_group_ids: [], ...overrides };
}

/** Mount either public or custom owners against observable production-shaped REST responses. */
function mount(handler: (url: string, init?: RequestInit) => object = /** Return the default model settings or aggregate page. */ (url) => url.includes("/settings") ? settings() : page(), ownerKind: "custom" | "dataset" = "custom", isAdmin = false, canEdit = true) {
  const fetch = vi.fn(/** Return production-shaped JSON from the fixture handler. */ async (url: string, init?: RequestInit) => new Response(JSON.stringify(handler(String(url), init))));
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><LeaderboardGrouping benchmarkId={ID} devUserId="owner" ownerKind={ownerKind} isAdmin={isAdmin} canEdit={canEdit} standard={<p>Original Standard leaderboard</p>} /></QueryClientProvider>);
  return { fetch, client };
}

/** Select model mode through the exact explicit URL flag. */
function modelUrl() { window.history.replaceState(null, "", `/?leaderboard_grouping=models`); }

/** Navigate to an adjacent browser history entry and wait for its popstate event. */
function navigateHistory(direction: "back" | "forward") {
  const navigation = new Promise<void>(/** Resolve when the browser changes history entries. */ (resolve) => {
    window.addEventListener("popstate", /** Release the navigation wait after one event. */ () => resolve(), { once: true });
  });
  window.history[direction]();
  return navigation;
}

afterEach(/** Reset mounted views, browser state and mocked requests. */ () => { cleanup(); vi.unstubAllGlobals(); localStorage.clear(); window.history.replaceState(null, "", "/"); });

it("always defaults to Standard without an explicit models URL, even with stored mode preferences", /** Ignore stale preferences unless the URL selects model mode. */ () => {
  localStorage.setItem("leaderboard_grouping", "models");
  window.history.replaceState(null, "", `/?view=leaderboard&leaderboard_sort=mean_score%3Adesc&leaderboard_group=${GROUP}`);
  const { fetch } = mount();
  expect(screen.getByText("Original Standard leaderboard")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Standard", pressed: true })).toBeInTheDocument();
  expect(fetch).not.toHaveBeenCalled();
});

it("keeps model sort independent and preserves Standard sort and group URL state across toggles", /** Retain each mode's sort and group navigation across toggles. */ async () => {
  window.history.replaceState(null, "", `/?leaderboard_sort=mean_score%3Adesc&leaderboard_group=${GROUP}`);
  const { fetch } = mount();
  fireEvent.click(screen.getByRole("button", { name: "Model groups" }));
  await screen.findByRole("table", { name: "Ranked configurations" });
  expect(fetch.mock.calls.some(/** Identify a model-group sort request. */ ([url]) => url.includes("sort="))).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "Rounds" }));
  await waitFor(/** Wait for the model sort request. */ () => expect(fetch.mock.calls.some(/** Identify a model-group sort request. */ ([url]) => url.includes("sort=rounds%3Adesc"))).toBe(true));
  fireEvent.click(screen.getByRole("button", { name: "Standard" }));
  const params = new URLSearchParams(window.location.search);
  expect(params.get("leaderboard_sort")).toBe("mean_score:desc"); expect(params.get("leaderboard_group")).toBe(GROUP);
  expect(params.get("leaderboard_models_sort")).toBe("rounds:desc"); expect(params.has("leaderboard_grouping")).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "Model groups" }));
  expect(await screen.findByRole("button", { name: /Rounds, sorted descending/ })).toBeInTheDocument();
});

it("restores the active grouping when Back and Forward navigate browser history", /** Follow Standard and model grouping entries through browser history. */ async () => {
  window.history.replaceState(null, "", "/?view=leaderboard");
  mount();
  expect(screen.getByRole("button", { name: "Standard", pressed: true })).toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "Model groups" }));
  await screen.findByRole("table", { name: "Ranked configurations" });
  expect(screen.getByRole("button", { name: "Model groups", pressed: true })).toBeInTheDocument();

  await act(/** Apply the Back navigation to the mounted grouping control. */ async () => { await navigateHistory("back"); });
  expect(new URLSearchParams(window.location.search).has("leaderboard_grouping")).toBe(false);
  expect(screen.getByRole("button", { name: "Standard", pressed: true })).toBeInTheDocument();
  expect(screen.getByText("Original Standard leaderboard")).toBeInTheDocument();

  await act(/** Apply the Forward navigation to the mounted grouping control. */ async () => { await navigateHistory("forward"); });
  expect(new URLSearchParams(window.location.search).get("leaderboard_grouping")).toBe("models");
  expect(screen.getByRole("button", { name: "Model groups", pressed: true })).toBeInTheDocument();
  expect(await screen.findByRole("table", { name: "Ranked configurations" })).toBeInTheDocument();
});

it("shows complete, incomplete and zero-attempt groups exactly once with the same full columns and evidence", /** Keep ranked and unranked evidence in one consistent table. */ async () => {
  modelUrl();
  const incomplete = row({ model_group_id: SECOND, model_group_name: "No attempts", rank: null, mean_score: null, completed_rounds: 0, covered_tasks: 0, next_round_covered_tasks: 0, evidence: [], pass_at_k: {} });
  mount(/** Return settings and evidence for this scenario. */ (url) => url.includes("/settings") ? settings() : page({ items: [row(), incomplete], total: 2, incomplete: [incomplete] }));
  const table = await screen.findByRole("table", { name: "Ranked configurations" });
  expect(within(table).getAllByText("No attempts")).toHaveLength(1);
  expect(within(table).getByText("Unranked")).toBeInTheDocument(); expect(within(table).getByText("0/2")).toBeInTheDocument();
  expect(within(table).getByText("Reliable model")).toBeInTheDocument(); expect(within(table).getAllByText("0.4200")).toHaveLength(2);
  expect(within(table).getByText("60.00%")).toBeInTheDocument();
  fireEvent.click(within(table).getAllByText("Details", { selector: "summary" })[0]);
  expect(within(table).getByRole("link", { name: "Trial" })).toHaveAttribute("href", `/trials/${ID}`);
  expect(within(table).getAllByText("Configuration: sha256:projected")).toHaveLength(2);
});

it("captures all current task families and explicit versions on the first setup save", /** Freeze the first setup's current task and version choices. */ async () => {
  modelUrl();
  const { fetch } = mount(/** Return settings and evidence for this scenario. */ (url, init) => url.includes("/settings") ? settings(init?.method === "PUT" ? {} : { groups: [], task_ids: [] }) : page({ items: [], total: 0 }));
  fireEvent.click(await screen.findByRole("button", { name: "Create model group" }));
  const editor = screen.getByRole("region", { name: "Model group editor" });
  expect(within(editor).getByLabelText("Task A")).toBeChecked(); expect(within(editor).getByLabelText("Task B")).toBeChecked();
  fireEvent.change(within(editor).getByLabelText("Group name"), { target: { value: "First model" } });
  fireEvent.click(within(editor).getByRole("button", { name: "Save model groups" }));
  await waitFor(/** Wait for the settings write. */ () => expect(fetch.mock.calls.some(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")).toBe(true));
  const body = JSON.parse(fetch.mock.calls.find(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")![1]!.body as string);
  expect(body.task_ids).toEqual([ID, SECOND]); expect(body.version).toBe("v1");
  expect(body.groups[0]).toMatchObject({ name: "First model", ...model, task_version_from: 2, task_version_to: 3, harness_versions: { codex: ["1", "2"] } });
});

it("edits saved closed version rules and previews without changing Standard settings", /** Preview the exact unsaved model tuple without persisting it. */ async () => {
  modelUrl(); const { fetch } = mount();
  fireEvent.click(await screen.findByRole("button", { name: "Edit Reliable model" }));
  expect(screen.getByLabelText("codex 2")).not.toBeChecked();
  fireEvent.change(screen.getByLabelText("Model and reasoning"), { target: { value: "1" } });
  fireEvent.click(screen.getByRole("button", { name: "Preview" }));
  await screen.findByRole("heading", { name: "Preview" });
  const previewCall = fetch.mock.calls.find(/** Identify the preview request. */ ([url]) => url.includes("/preview"))!;
  expect(JSON.parse(previewCall[1]!.body as string)).toMatchObject({ task_ids: [ID], groups: [{ ...saved, reasoning_effort: null }] });
  expect(fetch.mock.calls.some(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")).toBe(false);
});

it("duplicates exact saved rules with a new identity and deletes only the chosen dedicated group", /** Keep copy and delete operations scoped to the selected model group. */ async () => {
  modelUrl(); const { fetch } = mount();
  fireEvent.click(await screen.findByRole("button", { name: "Duplicate Reliable model" }));
  fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  await waitFor(/** Wait for the settings write. */ () => expect(fetch.mock.calls.some(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")).toBe(true));
  const copy = JSON.parse(fetch.mock.calls.find(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")![1]!.body as string);
  expect(copy.groups).toHaveLength(2); expect(copy.groups[1]).toMatchObject({ ...saved, group_id: expect.any(String), name: "Reliable model copy" });
  expect(copy.groups[1].group_id).not.toBe(GROUP);
  await waitFor(/** Wait for the saved editor to close. */ () => expect(screen.queryByRole("region", { name: "Model group editor" })).not.toBeInTheDocument());
  fireEvent.click(screen.getByRole("button", { name: "Edit Reliable model" }));
  fireEvent.click(screen.getByRole("button", { name: "Delete model group" }));
  fireEvent.click(screen.getByRole("button", { name: "Confirm delete model group" }));
  await waitFor(/** Wait for the settings write. */ () => expect(fetch.mock.calls.filter(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")).toHaveLength(2));
  const deleted = JSON.parse(fetch.mock.calls.filter(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")[1][1]!.body as string);
  expect(deleted).toEqual({ version: "v1", task_ids: [ID], groups: [] });
});

it("keeps a failed draft and exposes retry and reload actions", /** Preserve unsaved input after an optimistic settings conflict. */ async () => {
  modelUrl(); mount(/** Reject writes while preserving readable settings. */ (url, init) => { if (init?.method === "PUT") throw new Error("Settings changed; reload"); return url.includes("/settings") ? settings() : page(); });
  fireEvent.click(await screen.findByRole("button", { name: "Edit Reliable model" }));
  fireEvent.change(screen.getByLabelText("Group name"), { target: { value: "Unsaved edit" } });
  fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Settings changed; reload");
  expect(screen.getByLabelText("Group name")).toHaveValue("Unsaved edit");
  expect(screen.getByRole("button", { name: "Reload model group settings" })).toBeInTheDocument();
});

it("reports aggregate and settings read errors with separate retry actions", /** Expose independent recovery for settings and aggregate failures. */ async () => {
  modelUrl(); mount(/** Fail both model-group reads. */ () => { throw new Error("offline"); });
  expect(await screen.findByRole("button", { name: "Retry model group leaderboard" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Retry model group settings" })).toBeInTheDocument();
});

it("uses the public dataset model-group trial and omits its pooled run link", /** Link public evidence to its original trial and restrict public edits. */ async () => {
  modelUrl();
  const pooledEvidence = row().evidence.map(/** Read the saved group order. */ (item) => ({ ...item, trial_id: SECOND, group_id: ID }));
  const { fetch } = mount(/** Return distinct personal and public aggregate evidence. */ (url) => url.includes("/settings") ? settings() : url.includes("kind=public")
    ? page({ items: [row({ model_group_name: "Public model", evidence: pooledEvidence })] })
    : page({ items: [row({ model_group_name: "Personal model", evidence: [] })] }), "dataset");
  await screen.findByText("Personal model");
  expect(fetch.mock.calls.every(/** Require personal dataset model-group endpoints for every request. */ ([url]) => url.includes(`/datasets/${ID}/leaderboard/model-groups`) && url.includes("kind=custom"))).toBe(true);
  fireEvent.change(screen.getByLabelText("Model group audience"), { target: { value: "public" } });
  await waitFor(/** Wait for the public audience request. */ () => expect(fetch.mock.calls.some(/** Identify the public audience request. */ ([url]) => url.includes("kind=public"))).toBe(true));
  await screen.findByText("Public model");
  fireEvent.click(screen.getByText("Details", { selector: "summary" }));
  expect(screen.getByRole("link", { name: "Trial" })).toHaveAttribute("href", `/trials/${SECOND}`);
  expect(screen.queryByRole("link", { name: "Run" })).not.toBeInTheDocument();
  expect(await screen.findByRole("button", { name: "Create model group" })).toBeDisabled();
});

it("refreshes a mounted model leaderboard through owner-scoped invalidation", /** Refresh the mounted owner after its aggregate evidence changes. */ async () => {
  modelUrl(); let score = 0.42;
  const { client } = mount(/** Return settings and evidence for this scenario. */ (url) => url.includes("/settings") ? settings() : page({ items: [row({ mean_score: score })] }));
  await screen.findAllByText("0.4200"); score = 0.73;
  await act(/** Deliver owner-scoped settings invalidation. */ async () => { await client.invalidateQueries({ queryKey: modelGroupKey("custom", "owner", ID, "custom") }); });
  expect(await screen.findByText("0.7300")).toBeInTheDocument();
});

it("removes an unchecked harness key while retaining other explicit allowed versions", /** Remove an empty harness selection without changing other allowed versions. */ async () => {
  modelUrl();
  const { fetch } = mount(/** Return settings and evidence for this scenario. */ (url) => url.includes("/settings") ? settings({ groups: [{ ...saved, harness_versions: { codex: ["1"], other: ["5"] } }], harness_versions: { codex: ["1"], other: ["5"] } }) : page());
  fireEvent.click(await screen.findByRole("button", { name: "Edit Reliable model" }));
  fireEvent.click(screen.getByLabelText("codex 1")); fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  await waitFor(/** Wait for the settings write. */ () => expect(fetch.mock.calls.some(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")).toBe(true));
  expect(JSON.parse(fetch.mock.calls.find(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")![1]!.body as string).groups[0].harness_versions).toEqual({ other: ["5"] });
});

it("preserves saved group order when editing an earlier group", /** Replace an edited group at its original position. */ async () => {
  modelUrl();
  const { fetch } = mount(/** Return settings and evidence for this scenario. */ (url) => url.includes("/settings") ? settings({ groups: [saved, { ...saved, group_id: SECOND, name: "Later model" }] }) : page());
  fireEvent.click(await screen.findByRole("button", { name: "Edit Reliable model" }));
  fireEvent.change(screen.getByLabelText("Group name"), { target: { value: "Renamed model" } });
  fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  await waitFor(/** Wait for the settings write. */ () => expect(fetch.mock.calls.some(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")).toBe(true));
  const body = JSON.parse(fetch.mock.calls.find(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")![1]!.body as string);
  expect(body.groups.map(/** Read the saved group order. */ (group: { group_id: string }) => group.group_id)).toEqual([GROUP, SECOND]);
  expect(body.groups[0].name).toBe("Renamed model");
});

it("keeps the editor's original token when live settings update beneath an unsaved draft", /** Submit an open draft with the token it originally read. */ async () => {
  modelUrl(); let version = "v1";
  const { fetch, client } = mount(/** Return settings and evidence for this scenario. */ (url) => url.includes("/settings") ? settings({ version }) : page());
  fireEvent.click(await screen.findByRole("button", { name: "Edit Reliable model" }));
  version = "v2";
  await act(/** Deliver owner-scoped settings invalidation. */ async () => { await client.invalidateQueries({ queryKey: modelGroupKey("custom", "owner", ID, "custom") }); });
  fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  await waitFor(/** Wait for the settings write. */ () => expect(fetch.mock.calls.some(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")).toBe(true));
  expect(JSON.parse(fetch.mock.calls.find(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")![1]!.body as string).version).toBe("v1");
});

it("recovers unavailable saved tasks by explicitly replacing them with current visible families", /** Recover saved membership only through an explicit visible-task selection. */ async () => {
  modelUrl();
  const { fetch } = mount(/** Return settings and evidence for this scenario. */ (url) => url.includes("/settings") ? settings({ unavailable: true, task_ids: [] }) : page());
  fireEvent.click(await screen.findByRole("button", { name: "Edit shared tasks" }));
  expect(screen.getByText(/includes unavailable tasks/)).toBeInTheDocument();
  expect(screen.getByLabelText("Task A")).not.toBeChecked();
  fireEvent.click(screen.getByRole("button", { name: "Select all current tasks" }));
  fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  await waitFor(/** Wait for the settings write. */ () => expect(fetch.mock.calls.some(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")).toBe(true));
  const body = JSON.parse(fetch.mock.calls.find(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")![1]!.body as string);
  expect(body.task_ids).toEqual([ID, SECOND]); expect(body.groups).toEqual([saved]);
});

it("retains shared benchmark edit restrictions even when model settings are editable", /** Keep the shared benchmark caller's read-only permission authoritative. */ async () => {
  modelUrl(); mount(undefined, "custom", false, false);
  expect(await screen.findByRole("button", { name: "Create model group" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Edit shared tasks" })).toBeDisabled();
});

it("honors model settings editability for personal dataset audiences", /** Deny editor actions when the API denies this personal setup. */ async () => {
  modelUrl(); mount(/** Return denied settings with otherwise valid choices. */ (url) => url.includes("/settings") ? settings({ editable: false }) : page(), "dataset");
  expect(await screen.findByRole("button", { name: "Create model group" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Edit shared tasks" })).toBeDisabled();
});
