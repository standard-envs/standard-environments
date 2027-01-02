import { QueryClient, QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, onTestFinished, vi } from "vitest";
import { roundWire } from "@/data/custom-benchmark-rounds.test-support";
import { modelGroupKey, modelGroupScopes } from "@/data/leaderboard-model-groups";
import { qaEvidenceChoicesKey } from "@/data/task-qa-client";
import { LeaderboardGrouping, ModelGroupsLeaderboard } from "./leaderboard-model-groups";
import { GROUP, ID, SECOND, SETUP, groupingKey, model, modelUrl, mount, opening, page, resetOpening, row, saved, settings } from "./leaderboard-model-groups.test-support";

/** Open the management panel when it is closed, then find a control inside it. */
async function findManaged(name: string) {
  const toggle = await screen.findByRole("button", { name: /Manage model groups/ });
  if (toggle.getAttribute("aria-expanded") === "false") fireEvent.click(toggle);
  return screen.findByRole("button", { name });
}

/** Open the editor from the management panel, once its choices have arrived. */
async function openEditor(name: string) {
  fireEvent.click(await findManaged(name));
  await waitFor(/** Wait out the choices read. */ () => expect(screen.queryByText("Loading model group choices…")).not.toBeInTheDocument());
}

/** Navigate to an adjacent browser history entry and wait for its popstate event. */
function navigateHistory(direction: "back" | "forward") {
  const navigation = new Promise<void>(/** Resolve when the browser changes history entries. */ (resolve) => {
    window.addEventListener("popstate", /** Release the navigation wait after one event. */ () => resolve(), { once: true });
  });
  window.history[direction]();
  return navigation;
}

afterEach(/** Reset mounted views, browser state and mocked requests. */ () => { cleanup(); vi.unstubAllGlobals(); localStorage.clear(); window.history.replaceState(null, "", "/"); resetOpening(); });

/** Count requests other than the opening-view read. */
function setupReads(fetch: ReturnType<typeof vi.fn>) { return fetch.mock.calls.filter(/** Skip the opening-view read. */ ([url]) => !String(url).endsWith("/default")); }

it.each(["dataset", "custom"] as const)("filters %s Model groups across two seat predicates and counts loaded lineups", async (kind) => {
  const workflows = { modes: ["team"], roles: ["builder", "lead"], label_keys: ["rung"], steps: [], counts: { team: 60 } };
  const matching = row({ rank: 12, competitor_kind: "team", team: { label: "Saved lineup", seats: [
    { name: "builder", role: "builder", model: "openai/astra", labels: { rung: "high" } },
    { name: "lead", role: "lead", model: "anthropic/opus" },
  ] } });
  const { fetch } = mount((url) => url.includes("/settings") ? settings({ workflows })
    : page({ workflows, items: [matching], total: 60 }), kind);
  const table = await screen.findByRole("table", { name: "Ranked configurations" });
  expect(within(table).getByText("Saved lineup")).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Group by"), { target: { value: "label:rung" } });
  expect(within(table).getByRole("rowheader", { name: "high · 1 lineup" })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Add seat filter" }));
  const first = within(screen.getByRole("group", { name: "Seat filter" }));
  const second = within(screen.getByRole("group", { name: "Second seat filter" }));
  fireEvent.change(first.getByLabelText("Label: rung"), { target: { value: "high" } });
  fireEvent.change(second.getByLabelText("Role"), { target: { value: "lead" } });
  fireEvent.change(second.getByLabelText("Model"), { target: { value: "anthropic/opus" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));
  await waitFor(() => {
    const request = setupReads(fetch).find(([url]) => String(url).includes("seat_filters="));
    expect(request).toBeDefined();
    const params = new URL(String(request![0]), "http://localhost").searchParams;
    expect(JSON.parse(params.get("seat_filters")!)).toEqual([{ labels: { rung: ["high"] } }, { role: ["lead"], model: ["anthropic/opus"] }]);
  });
  expect(await screen.findByRole("cell", { name: "12" })).toBeInTheDocument();
});

it("hides and restores a model group column with its values", /** Keep headings and cells aligned when a column is hidden. */ async () => {
  mount();
  const table = await screen.findByRole("table", { name: "Ranked configurations" }) as HTMLTableElement;
  fireEvent.click(screen.getByText("Columns", { selector: "summary" }));
  expect(within(table).getByRole("columnheader", { name: "Group" })).toBeInTheDocument();
  expect(within(table).getByText("Reliable model")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("checkbox", { name: "Group" }));
  expect(within(table).queryByRole("columnheader", { name: "Group" })).not.toBeInTheDocument();
  expect(within(table).queryByText("Reliable model")).not.toBeInTheDocument();
  expect(within(table).getByRole("columnheader", { name: "Model" })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("checkbox", { name: "Group" }));
  expect(within(table).getByText("Reliable model")).toBeInTheDocument();
  const headerCount = table.tHead!.rows[0].cells.length;
  expect(within(table).getByRole("columnheader", { name: "Harness / version" })).toBeInTheDocument();
  expect(within(table).getByText("codex / 1.0.0")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("checkbox", { name: "Harness / version" }));
  expect(within(table).queryByRole("columnheader", { name: "Harness / version" })).not.toBeInTheDocument();
  expect(table.tHead!.rows[0].cells).toHaveLength(headerCount - 1);
  Array.from(table.tBodies[0].rows).forEach((row) => {
    expect(row.cells).toHaveLength(headerCount - 1);
    expect(within(row).queryByText("codex / 1.0.0")).not.toBeInTheDocument();
  });
});

it("opens Model groups without a grouping in the URL once the benchmark has a saved group", /** Let saved groups choose the opening view while Standard URL state stays untouched. */ async () => {
  window.history.replaceState(null, "", `/?view=leaderboard&leaderboard_sort=mean_score%3Adesc&leaderboard_group=${GROUP}`);
  const { fetch } = mount();
  expect(screen.getByRole("status")).toHaveTextContent("Loading leaderboard");
  expect(screen.queryByText("Original Standard leaderboard")).not.toBeInTheDocument();
  await screen.findByRole("table", { name: "Ranked configurations" });
  expect(screen.getByRole("button", { name: "Model groups", pressed: true })).toBeInTheDocument();
  expect(String(fetch.mock.calls[0][0])).toMatch(new RegExp(`/custom-benchmarks/${ID}/leaderboard/model-groups/default$`));
  const params = new URLSearchParams(window.location.search);
  expect(params.has("leaderboard_grouping")).toBe(false);
  expect(params.get("leaderboard_sort")).toBe("mean_score:desc"); expect(params.get("leaderboard_group")).toBe(GROUP);
});

it.each([["no model group is saved", { audience: null, settings_ids: {} }], ["the opening read fails", new Response(JSON.stringify({ detail: "offline" }), { status: 500 })]] as const)("opens Standard when %s", /** Keep Standard as the view when there is nothing to open on or the read fails. */ async (_case, answer) => {
  opening.answer = answer;
  const { fetch } = mount();
  expect(await screen.findByText("Original Standard leaderboard")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Standard", pressed: true })).toBeInTheDocument();
  expect(setupReads(fetch)).toHaveLength(0);
});

it("decides the opening view again when a card remounts while its answer is still cached", /** Under the app's 30-second freshness, a remount still re-reads: groups removed while unmounted open Standard. */ async () => {
  vi.stubGlobal("fetch", vi.fn(/** Answer the opening read, settings and page. */ async (url: string) => new Response(JSON.stringify(String(url).endsWith("/default") ? opening.answer : /\/(settings|summary)/.test(url) ? settings() : page()))));
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: 30_000, refetchOnWindowFocus: false, retry: false } } });
  /** One leaderboard card under the shared client. */
  const card = () => <QueryClientProvider client={client}><LeaderboardGrouping benchmarkId={ID} devUserId="owner" standard={<p>Original Standard leaderboard</p>} /></QueryClientProvider>;
  const first = render(card());
  await screen.findByRole("table", { name: "Ranked configurations" });
  first.unmount();
  opening.answer = { audience: null, settings_ids: {} };
  render(card());
  expect(await screen.findByText("Original Standard leaderboard")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Standard", pressed: true })).toBeInTheDocument();
});

it("opens Standard from a choice made under the current model setup",/** Check the opening before honoring a remembered choice. */ async () => {
  localStorage.setItem(groupingKey("custom"), JSON.stringify({ mode: "standard", opening: JSON.stringify(["custom", SETUP]) }));
  const { fetch } = mount();
  expect(await screen.findByText("Original Standard leaderboard")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Standard", pressed: true })).toBeInTheDocument();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(String(fetch.mock.calls[0][0])).toContain("/model-groups/default");
});

it("keeps the opening Model groups view after its last group is deleted", /** Decide the opening view once so a save never swaps the view under the editor. */ async () => {
  let groups = [saved];
  mount(/** Return the live saved groups and a page. */ (url, init) => {
    if (init?.method === "PUT") groups = [];
    return url.includes("/settings") ? settings({ groups }) : page();
  });
  await openEditor("Edit Reliable model");
  opening.answer = { audience: null, settings_ids: {} };
  fireEvent.click(screen.getByRole("button", { name: "Delete model group" }));
  fireEvent.click(screen.getByRole("button", { name: "Confirm delete model group" }));
  await waitFor(/** Wait for the saved deletion to close the editor. */ () => expect(screen.queryByRole("region", { name: "Model group editor" })).not.toBeInTheDocument());
  expect(screen.getByRole("button", { name: "Model groups", pressed: true })).toBeInTheDocument();
  expect(screen.queryByText("Original Standard leaderboard")).not.toBeInTheDocument();
});

it.each([false, true])("opens a dataset on public groups when the viewer has none (remembered Model groups %s), and writes an explicit audience choice", /** Show the audience that holds groups unless the URL names one. */ async (remembered) => {
  if (remembered) modelUrl();
  opening.answer = { audience: "public", settings_ids: { custom: SETUP, public: SETUP } };
  const { fetch } = mount(/** Return distinct public and personal pages. */ (url) => url.includes("/settings") ? settings() : page({ items: [row({ model_group_name: url.includes("kind=public") ? "Public model" : "Personal model" })] }), "dataset");
  expect(await screen.findByText("Public model")).toBeInTheDocument();
  expect(screen.getByLabelText("Model group audience")).toHaveValue("public");
  expect(setupReads(fetch).every(/** Read only the public audience before a choice. */ ([url]) => String(url).includes("kind=public"))).toBe(true);
  fireEvent.change(screen.getByLabelText("Model group audience"), { target: { value: "custom" } });
  expect(await screen.findByText("Personal model")).toBeInTheDocument();
  expect(new URLSearchParams(window.location.search).get("leaderboard_models_audience")).toBe("custom");
});

it("keeps model sort independent and preserves Standard sort and group URL state across toggles", /** Retain each mode's sort and group navigation across toggles. */ async () => {
  localStorage.setItem(groupingKey("custom"), "standard");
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
  expect(JSON.parse(localStorage.getItem(groupingKey("custom"))!)).toMatchObject({ mode: "standard" });
  fireEvent.click(screen.getByRole("button", { name: "Model groups" }));
  expect(await screen.findByRole("button", { name: /Rounds, sorted descending/ })).toBeInTheDocument();
});

it("reopens the viewer's last grouping choice after leaving, without writing it to the URL", /** Keep the choice per viewer and owner, so a return or reload never falls back to the saved setup's opening view. */ async () => {
  window.history.replaceState(null, "", "/?view=leaderboard");
  vi.stubGlobal("fetch", vi.fn(/** Answer the opening read, settings and page. */ async (url: string) => new Response(JSON.stringify(String(url).endsWith("/default") ? opening.answer : /\/(settings|summary)/.test(url) ? settings() : page()))));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** One leaderboard card under the shared client. */
  const card = () => <QueryClientProvider client={client}><LeaderboardGrouping benchmarkId={ID} devUserId="owner" standard={<p>Original Standard leaderboard</p>} /></QueryClientProvider>;
  const first = render(card());
  await screen.findByRole("table", { name: "Ranked configurations" });
  fireEvent.click(screen.getByRole("button", { name: "Standard" }));
  expect(await screen.findByText("Original Standard leaderboard")).toBeInTheDocument();
  expect(window.location.search).toBe("?view=leaderboard");
  first.unmount();
  const second = render(card());
  expect(await screen.findByText("Original Standard leaderboard")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Standard", pressed: true })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Model groups" }));
  await screen.findByRole("table", { name: "Ranked configurations" });
  second.unmount();
  render(card());
  expect(await screen.findByRole("table", { name: "Ranked configurations" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Model groups", pressed: true })).toBeInTheDocument();
  expect(new URLSearchParams(window.location.search).has("leaderboard_grouping")).toBe(false);
});

it("lets no old link's grouping parameter override the viewer's remembered choice", /** An old shared link names Standard; the remembered Model groups choice still opens. */ async () => {
  modelUrl();
  window.history.replaceState(null, "", "/?leaderboard_grouping=standard");
  mount();
  expect(await screen.findByRole("table", { name: "Ranked configurations" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Model groups", pressed: true })).toBeInTheDocument();
  expect(screen.queryByText("Original Standard leaderboard")).not.toBeInTheDocument();
});

it("shows complete, incomplete and zero-attempt groups exactly once with the same full columns and evidence", /** Keep ranked and unranked evidence in one consistent table. */ async () => {
  modelUrl();
  const incomplete = row({ model_group_id: SECOND, model_group_name: "No attempts", rank: null, mean_score: null, completed_rounds: 0, covered_tasks: 0, next_round_covered_tasks: 0, evidence: [], pass_at_k: {} });
  mount(/** Return settings and evidence for this scenario. */ (url) => url.includes("/settings") ? settings() : page({ items: [row(), incomplete], total: 2, incomplete: [incomplete] }));
  const table = await screen.findByRole("table", { name: "Ranked configurations" });
  expect(within(table).getAllByText("No attempts")).toHaveLength(1);
  expect(within(within(table).getByText("No attempts").closest("tr")!).getAllByRole("cell")[0]).toHaveTextContent("—"); expect(within(table).getByText("0/2")).toBeInTheDocument();
  expect(within(table).getByText("Reliable model")).toBeInTheDocument(); expect(within(table).getAllByText("0.4200")).toHaveLength(1);
  expect(within(table).getByText("60.00%")).toBeInTheDocument();
  fireEvent.click(within(table).getAllByText("Details", { selector: "summary" })[0]);
  expect(await within(table).findByRole("link", { name: "Trial" })).toHaveAttribute("href", `/trials/${ID}`);
  expect(within(table).getAllByText("0.4200")).toHaveLength(2);
  expect(within(table).getAllByText("Configuration: sha256:projected")).toHaveLength(2);
});

it("shows an unfinished group's figures so far in the lighter font, with no rank", /** A group with attempts but no complete round fills its mean, pass@1 and usage, marked only by a muted row. */ async () => {
  modelUrl();
  const usage = { ...NO_ROUND_USAGE, scored_attempts: 1, rounds: 0, per_round: { input_tokens: 300, output_tokens: 50, cached_input_tokens: 100, total_tokens: 350, cost_usd: 0.4, completion_seconds: 30 },
    total_tokens: 350, total_tokens_covered_attempts: 1, cost_usd: 0.4, cost_covered_attempts: 1, cost_complete_attempts: 1, total_completion_seconds: 30, average_completion_seconds: 30, completion_duration_covered_attempts: 1 };
  const unfinished = row({ model_group_id: SECOND, model_group_name: "So far", rank: null, mean_score: 0.684, completed_rounds: 0, covered_tasks: 1, next_round_covered_tasks: 1, pass_at_k: { "1": 0.5238 }, unfinished: true, usage });
  mount(/** Return one ranked and one unfinished group. */ (url) => url.includes("/settings") ? settings() : page({ items: [row(), unfinished], total: 2, incomplete: [unfinished] }));
  const table = await screen.findByRole("table", { name: "Ranked configurations" });
  const line = within(table).getByText("So far").closest("tr")!;
  expect(line).toHaveClass("text-muted");
  expect(within(table).getByText("Reliable model").closest("tr")).not.toHaveClass("text-muted");
  expect(within(line).getAllByRole("cell")[0]).toHaveTextContent("—");
  expect(within(line).getByText("0.6840")).toBeInTheDocument();
  expect(within(line).getByText("52.38%")).toBeInTheDocument();
  expect(within(line).getByText("350")).toBeInTheDocument();
  expect(within(line).getByText("$0.40")).toBeInTheDocument();
  expect(within(line).queryByText(/partial|Unfinished|Next|over 1 of 2/)).not.toBeInTheDocument();
});

it("offers the closest partly covered group round under the group's name and completes it as that group", /** Model groups pick up a group's round, as Standard picks up a setup's. */ async () => {
  modelUrl();
  const unfinished = row({ model_group_id: SECOND, model_group_name: "So far", rank: null, mean_score: 0.5, completed_rounds: 0, covered_tasks: 1, next_round_covered_tasks: 1, pass_at_k: {}, unfinished: true });
  const { fetch } = mount(/** Return one ranked and one unfinished group, and the group's plan. */ (url) => url.includes("/settings") ? settings() : url.includes("/completion") ? { progress: { missing_task_total: 1 }, requests: [{}] } : page({ items: [row({ next_round_covered_tasks: 0 }), unfinished], total: 2, incomplete: [unfinished] }));
  const round = await screen.findByRole("region", { name: "Incomplete benchmark round" });
  expect(within(round).getByRole("heading")).toHaveTextContent("Closest incomplete round · So far");
  expect(round).toHaveTextContent("1/2 tasks complete · 1 remaining");
  fireEvent.click(within(round).getByRole("button", { name: "Complete this round (1 task)" }));
  await screen.findByRole("group", { name: "Confirm round completion" });
  expect(fetch.mock.calls.map(([url]) => String(url)).find((url) => url.includes("/completion"))).toContain(
    `/custom-benchmarks/${ID}/leaderboard/model-groups/completion?model_group_id=${SECOND}&round_number=1`,
  );
});

it("drops a held round's confirm when the viewer switches the dataset's group audience", /** Review (#2901): a round held under one audience never launches under the other, even when the other's page is already read. */ async () => {
  modelUrl();
  const unfinished = /** One partly covered group named for its audience. */ (name: string) => row({ model_group_id: SECOND, model_group_name: name, rank: null, mean_score: 0.5, completed_rounds: 0, covered_tasks: 1, next_round_covered_tasks: 1, pass_at_k: {}, unfinished: true });
  mount(/** Answer each audience with its own group, and its round's plan. */ (url) => url.includes("/settings") ? settings() : url.includes("/completion") ? { progress: { missing_task_total: 1 }, requests: [{}] } : page({ items: [unfinished(url.includes("kind=public") ? "Public so far" : "Yours so far")], total: 1 }), "dataset");
  const heading = /** The round panel's heading once it names `name`. */ (name: string) => screen.findByRole("heading", { name: `Closest incomplete round · ${name}` });
  await heading("Yours so far");
  const audience = screen.getByLabelText("Model group audience");
  fireEvent.change(audience, { target: { value: "public" } });
  await heading("Public so far");
  fireEvent.change(audience, { target: { value: "custom" } });
  await heading("Yours so far");
  fireEvent.click(screen.getByRole("button", { name: "Complete this round (1 task)" }));
  await screen.findByRole("group", { name: "Confirm round completion" });

  fireEvent.change(audience, { target: { value: "public" } });

  expect(await heading("Public so far")).toBeInTheDocument();
  expect(screen.queryByRole("group", { name: "Confirm round completion" })).not.toBeInTheDocument();
});

it("offers a group round's Complete only to a reader who may run the benchmark, and on any dataset", /** Review 1444: a view-only share cannot launch it. */ async () => {
  modelUrl();
  const unfinished = row({ model_group_id: SECOND, model_group_name: "So far", rank: null, mean_score: 0.5, completed_rounds: 0, covered_tasks: 1, next_round_covered_tasks: 1, pass_at_k: {}, unfinished: true });
  const handler = /** Return one unfinished group beside its settings. */ (url: string) => url.includes("/settings") ? settings() : page({ items: [unfinished], total: 1, incomplete: [unfinished] });
  const { client } = mount(handler, "custom", false, false);
  const round = await screen.findByRole("region", { name: "Incomplete benchmark round" });
  expect(round).toHaveTextContent("1/2 tasks complete · 1 remaining");
  expect(within(round).queryByRole("button", { name: /^Complete this round/ })).not.toBeInTheDocument();
  cleanup();
  client.clear();
  mount(handler, "dataset", false, false);
  const dataset = await screen.findByRole("region", { name: "Incomplete benchmark round" });
  expect(within(dataset).getByRole("button", { name: "Complete this round (1 task)" })).toBeEnabled();
});

it("keeps the requested ascending score order within a role, including unfinished groups", async () => {
  modelUrl();
  window.history.replaceState(null, "", "/?group_by=role&leaderboard_models_sort=mean_score%3Adesc");
  const workflows = { modes: ["team"], roles: ["builder"], label_keys: [], steps: [], counts: { team: 3 } };
  const team = { label: "Builder lineup", seats: [{ name: "builder-01", role: "builder" }] };
  const high = row({ rank: 1, mean_score: 0.8, competitor_kind: "team", team });
  const low = row({ model_group_id: SECOND, model_group_name: "Lower score", rank: 2, mean_score: 0.4, competitor_kind: "team", team });
  const unfinished = row({ model_group_id: ID, model_group_name: "Unfinished", rank: null, mean_score: 0.2,
    completed_rounds: 0, covered_tasks: 1, unfinished: true, competitor_kind: "team", team });
  const { fetch } = mount((url) => {
    if (url.includes("/settings")) return settings({ workflows });
    const ascending = new URL(url, "http://localhost").searchParams.get("sort") === "mean_score:asc";
    return page({ workflows, items: ascending ? [unfinished, low, high] : [high, low, unfinished], total: 3, incomplete: [unfinished] });
  });

  const table = await screen.findByRole("table", { name: "Ranked configurations" });
  fireEvent.click(within(table).getByRole("button", { name: "Mean score, sorted descending" }));
  await waitFor(() => {
    const sortedTable = within(screen.getByRole("table", { name: "Ranked configurations" }));
    const role = sortedTable.getByRole("rowheader", { name: "builder · 1 lineup" }).closest("tbody")!;
    const names = within(role).getAllByRole("row").slice(1).map((entry) => within(entry).getAllByRole("cell")[1].textContent);
    expect(sortedTable.getByRole("button", { name: "Mean score, sorted ascending" }).closest("th")).toHaveAttribute("aria-sort", "ascending");
    expect(names).toEqual(["Unfinished", "Lower score", "Reliable model"]);
  });
  expect(setupReads(fetch).some(([url]) => new URL(String(url), "http://localhost").searchParams.get("sort") === "mean_score:asc")).toBe(true);
});

it("keeps a ranked mean at four digits when an unranked group's mean so far matches it", /** Only ranks share a displayed mean; an unfinished row holds none. */ async () => {
  modelUrl();
  const unfinished = row({ model_group_id: SECOND, model_group_name: "So far", rank: null, completed_rounds: 0, covered_tasks: 1, pass_at_k: {}, unfinished: true });
  mount(/** Return one ranked group and one unfinished group with the same mean. */ (url) => url.includes("/settings") ? settings() : page({ items: [row(), unfinished], total: 2, incomplete: [unfinished] }));
  const table = await screen.findByRole("table", { name: "Ranked configurations" });
  const mean = /** The Mean score cell of a group's row (after Rank, Group, Model, Harness, Reasoning). */ (name: string) => within(within(table).getByText(name).closest("tr")!).getAllByRole("cell")[5];
  expect(mean("Reliable model")).toHaveTextContent(/^0\.4200$/);
  expect(mean("So far")).toHaveTextContent(/^0\.4200$/);
});

const NO_ROUND_USAGE = { scored_attempts: 0, rounds: 0, per_round: null, retained_metrics: null, input_tokens: null, input_covered_attempts: 0,
  output_tokens: null, output_covered_attempts: 0, cached_input_tokens: null, cached_input_covered_attempts: 0, total_tokens: null, total_tokens_covered_attempts: 0,
  cost_usd: null, cost_covered_attempts: 0, cost_complete_attempts: 0, cost_is_estimated: false, average_agent_seconds: null, agent_duration_covered_attempts: 0,
  total_completion_seconds: null, average_completion_seconds: null, completion_duration_covered_attempts: 0 };

it.each([["no included attempt on the page", null], ["a zero-round usage summary", NO_ROUND_USAGE]] as const)("shows no per-round usage for a partial group with %s instead of calling it not recorded", /** Follow Standard, which shows no usage until a configuration completes a round. */ async (_shape, usage) => {
  modelUrl();
  const partial = row({ rank: null, mean_score: null, completed_rounds: 0, covered_tasks: 1, next_round_covered_tasks: 1, pass_at_k: {}, usage,
    evidence: [{ ...row().evidence[0], included: false, completion_seconds: 42 }] });
  mount(/** Return one partial group, the shape a benchmark has before any round completes. */ (url) => url.includes("/settings") ? settings() : page({ items: [partial], incomplete: [partial] }));
  const table = await screen.findByRole("table", { name: "Ranked configurations" });
  expect(within(table).queryAllByText("Not recorded")).toHaveLength(0);
  const cells = within(table).getAllByText("—").filter(/** Keep the three usage cells, which carry a title. */ (cell) => cell.hasAttribute("title"));
  expect(cells).toHaveLength(3);
  expect(cells.map(/** Read one usage cell's title. */ (cell) => cell.getAttribute("title"))).toEqual(Array(3).fill(usage ? "Input: 0/0 complete attempts; output: 0/0; cached input: 0/0. Total tokens = input + output. Cached input is included in input. Cost: 0/0 attempts with known cost; 0/0 complete. Agent execution: 0/0 attempts. Trial completion: 0/0. Completion time includes setup and grading; queue time and earlier retries are excluded." : "Usage not recorded"));
});

/** Usage of a row with no complete round, which sums each covered task's mean. */
const COVERED_USAGE = { ...NO_ROUND_USAGE, scored_attempts: 3, per_round: { input_tokens: 400, output_tokens: 100, cached_input_tokens: 0, total_tokens: 500, cost_usd: 0.6, completion_seconds: 110 },
  input_covered_attempts: 3, output_covered_attempts: 3, cached_input_covered_attempts: 3, total_tokens_covered_attempts: 3, cost_covered_attempts: 3, cost_complete_attempts: 3, completion_duration_covered_attempts: 3 };

it("shows a partial group's usage over the tasks it covered, with no coverage caveat", /** Its Tasks cell already reads 1/2, so the summed means stand alone. */ async () => {
  modelUrl();
  const partial = row({ rank: null, mean_score: null, completed_rounds: 0, covered_tasks: 1, next_round_covered_tasks: 1, pass_at_k: {}, usage: COVERED_USAGE,
    evidence: [{ ...row().evidence[0], included: false, completion_seconds: 42 }] });
  mount(/** Return one partial group whose usage covers one of two tasks. */ (url) => url.includes("/settings") ? settings() : page({ items: [partial], incomplete: [partial] }));
  const table = await screen.findByRole("table", { name: "Ranked configurations" });
  const cells = ["500", "1:50", "$0.60"].map(/** Find each usage cell by its value alone. */ (text) => within(table).getByText(text));
  expect(cells.map(/** Read one usage cell's title. */ (cell) => cell.getAttribute("title"))).toEqual(Array(3).fill("Input: 3/3 complete attempts; output: 3/3; cached input: 3/3. Total tokens = input + output. Cached input is included in input. Cost: 3/3 attempts with known cost; 3/3 complete. Agent execution: 0/3 attempts. Trial completion: 3/3. Completion time includes setup and grading; queue time and earlier retries are excluded."));
});

it("prints a complete model group's cost bare even when cost_is_estimated is true", /** One estimated receipt sets cost_is_estimated for the whole row (#2115), so the table and Details omit 'estimated'. */ async () => {
  modelUrl();
  const estimatedRow = row({
    completed_rounds: 1, covered_tasks: 330, task_count: 330,
    usage: {
      ...COVERED_USAGE, scored_attempts: 330, rounds: 1, total_tokens: 205828943, total_tokens_covered_attempts: 330,
      cost_usd: 209.57, cost_covered_attempts: 330, cost_complete_attempts: 330, cost_is_estimated: true,
      per_round: { input_tokens: 200000000, output_tokens: 5828943, cached_input_tokens: 150000000, total_tokens: 205828943, cost_usd: 209.57, completion_seconds: 109249 },
    },
  });
  mount(/** Return one complete 330/330 group with an estimated cost flag. */ (url) => url.includes("/settings") ? settings() : page({ items: [estimatedRow], total: 1 }));
  const table = await screen.findByRole("table", { name: "Ranked configurations" });
  expect(within(table).getByRole("cell", { name: "$209.57" })).toBeInTheDocument();
  fireEvent.click(within(table).getByText("Details", { selector: "summary" }));
  expect(within(table).getByText(/205,828,943 tokens · \$209\.57\. Total tokens/)).toBeInTheDocument();
  expect(within(table).queryByText(/estimated/)).not.toBeInTheDocument();
});

it("paints the management region gray, its rules white, and its actions Action Soft", /** The rules are the material; the region and the actions step back. */ async () => {
  modelUrl(); mount();
  fireEvent.click(await screen.findByRole("button", { name: /Manage model groups/ }));
  const region = screen.getByRole("region", { name: "Manage model groups" });
  expect(region).toHaveClass("bg-elev");
  const rule = within(region).getByText("Reliable model").closest("li")!;
  expect(rule).toHaveClass("bg-panel");
  for (const name of [/Manage model groups/, "Edit shared tasks", "Edit Reliable model", "Duplicate Reliable model"]) {
    expect(screen.getByRole("button", { name })).toHaveClass("bg-action-soft");
  }
  expect(screen.getByRole("button", { name: "Create model group" })).toHaveClass("bg-accent");
  expect(screen.getByRole("button", { name: "Standard" })).toHaveClass("text-accent");
  expect(screen.getByRole("button", { name: "Model groups", pressed: true })).toHaveClass("aria-pressed:bg-accent");
});

it("keeps management behind one control that is closed with groups, open without, and held open by an editor", /** Show the panel only on request, unless a first-time user has no group yet. */ async () => {
  modelUrl(); mount();
  const toggle = await screen.findByRole("button", { name: /Manage model groups/ });
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByRole("button", { name: "Create model group" })).not.toBeInTheDocument();
  expect(screen.queryByText(/All groups share one task selection/)).not.toBeInTheDocument();
  fireEvent.click(toggle);
  expect(toggle).toHaveAttribute("aria-expanded", "true");
  fireEvent.click(screen.getByRole("button", { name: "Edit Reliable model" }));
  expect(await screen.findByRole("region", { name: "Model group editor" })).toBeInTheDocument();
  expect(toggle).toBeDisabled(); expect(toggle).toHaveAttribute("aria-expanded", "true");
});

/** Spy on the form's one scroll, restored when the test ends. */
function spyScroll() {
  const scrolled = vi.fn(function (this: Element) { return this; });
  Object.defineProperty(Element.prototype, "scrollIntoView", { configurable: true, value: scrolled });
  onTestFinished(() => void delete (Element.prototype as Partial<Element>).scrollIntoView);
  return scrolled;
}

it("scrolls a newly opened model group form into view once", /** A form below a long list would otherwise open out of view. */ async () => {
  const scrolled = spyScroll();
  modelUrl(); mount();
  await openEditor("Create model group");
  expect(scrolled).toHaveBeenCalledTimes(1);
  expect(scrolled.mock.contexts[0]).toBe(screen.getByRole("region", { name: "Model group editor" }));
  expect(scrolled).toHaveBeenCalledWith({ block: "start" });
});

it("does not scroll the form again when its name is typed", /** Typing edits the open draft; it does not open a new one. */ async () => {
  const scrolled = spyScroll();
  modelUrl(); mount();
  await openEditor("Create model group");
  expect(scrolled).toHaveBeenCalledTimes(1);
  fireEvent.change(screen.getByRole("textbox", { name: "Group name" }), { target: { value: "Renamed model" } });
  expect(scrolled).toHaveBeenCalledTimes(1);
});

it("does not scroll the form again when newer settings arrive while it is open", /** A refreshed read updates the choices under the draft, not its opening. */ async () => {
  const scrolled = spyScroll();
  let version = "v1";
  modelUrl();
  const { fetch, client } = mount((url) => url.includes("/settings") ? settings({ version }) : page());
  const settingsReads = () => fetch.mock.calls.filter(/** Count settings reads, not summary reads. */ ([url]) => String(url).includes("/settings")).length;
  await openEditor("Create model group");
  expect(scrolled).toHaveBeenCalledTimes(1);
  const before = settingsReads(); version = "v2";
  await act(/** Deliver owner-scoped settings invalidation. */ async () => { await client.invalidateQueries({ queryKey: modelGroupKey("custom", "owner", ID, "custom") }); });
  await waitFor(/** Wait for the newer settings read to land. */ () => expect(settingsReads()).toBeGreaterThan(before));
  expect(scrolled).toHaveBeenCalledTimes(1);
});

it("opens the management panel by default when the setup has no group yet", /** Give a first-time user the Create action without an extra click. */ async () => {
  modelUrl(); mount(/** Return an empty setup. */ (url) => url.includes("/settings") ? settings({ settings_id: null, groups: [], task_ids: [] }) : page({ items: [], total: 0 }));
  expect(await screen.findByRole("button", { name: "Create model group" })).toBeEnabled();
  expect(screen.getByRole("button", { name: /Manage model groups/ })).toHaveAttribute("aria-expanded", "true");
});

it("opens the management panel by default when saved tasks are unavailable", /** Show the Edit shared tasks control the unavailable-tasks alert points to. */ async () => {
  modelUrl(); mount(/** Return a saved setup whose tasks are no longer visible. */ (url) => url.includes("/settings") ? settings({ unavailable: true }) : page());
  expect(await screen.findByText(/includes unavailable tasks/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: /Manage model groups/ })).toHaveAttribute("aria-expanded", "true");
  expect(screen.getByRole("button", { name: "Edit shared tasks" })).toBeInTheDocument();
});

it("reopens a collapsed panel when a refresh reports the saved tasks unavailable", /** Keep the alert's Edit shared tasks in view once access to the saved tasks is lost. */ async () => {
  modelUrl(); let unavailable = false;
  const { client } = mount(/** Report the saved tasks available, then unavailable. */ (url) => url.includes("/settings") ? settings(unavailable ? { version: "v2", unavailable: true } : {}) : page());
  const toggle = await screen.findByRole("button", { name: /Manage model groups/ });
  fireEvent.click(toggle); fireEvent.click(toggle);
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  unavailable = true;
  await act(/** Deliver the owner-scoped settings refresh. */ async () => { await client.invalidateQueries({ queryKey: modelGroupKey("custom", "owner", ID, "custom") }); });
  expect(await screen.findByText(/includes unavailable tasks/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: /Manage model groups/ })).toHaveAttribute("aria-expanded", "true");
});

it("reopens a collapsed panel with no group when its saved tasks become unavailable", /** Treat newly lost tasks as a new reason to show the panel even when it already defaulted open. */ async () => {
  modelUrl(); let unavailable = false;
  const { client } = mount(/** Report a saved task selection with no group, then its tasks unavailable. */ (url) => url.includes("/settings") ? settings(unavailable ? { version: "v2", groups: [], unavailable: true } : { groups: [] }) : page({ items: [], total: 0 }));
  const toggle = await screen.findByRole("button", { name: /Manage model groups/ });
  expect(toggle).toHaveAttribute("aria-expanded", "true");
  fireEvent.click(toggle);
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  unavailable = true;
  await act(/** Deliver the owner-scoped settings refresh. */ async () => { await client.invalidateQueries({ queryKey: modelGroupKey("custom", "owner", ID, "custom") }); });
  expect(await screen.findByText(/includes unavailable tasks/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: /Manage model groups/ })).toHaveAttribute("aria-expanded", "true");
});

it("starts each dataset audience's panel from its own default", /** Keep a panel choice made on one audience from hiding another audience's setup. */ async () => {
  modelUrl();
  mount(/** Return an empty personal setup and a public setup with one group. */ (url) => url.includes("/settings") ? (url.includes("kind=public") ? settings() : settings({ settings_id: null, groups: [], task_ids: [] })) : page(), "dataset");
  const toggle = /** Read the current panel toggle. */ () => screen.getByRole("button", { name: /Manage model groups/ });
  await screen.findByRole("button", { name: "Create model group" });
  expect(toggle()).toHaveAttribute("aria-expanded", "true");
  fireEvent.change(screen.getByLabelText("Model group audience"), { target: { value: "public" } });
  await waitFor(/** Wait for the public setup's closed default. */ () => expect(toggle()).toHaveAttribute("aria-expanded", "false"));
  fireEvent.click(toggle()); fireEvent.click(toggle());
  expect(toggle()).toHaveAttribute("aria-expanded", "false");
  fireEvent.change(screen.getByLabelText("Model group audience"), { target: { value: "custom" } });
  await waitFor(/** Wait for the cached personal setup with no group. */ () => expect(toggle()).toHaveTextContent(/groups\s*0$/));
  expect(toggle()).toHaveAttribute("aria-expanded", "true");
});

it("refreshes mounted Task QA choices after a model group save", /** Task QA's Model groups choice is built from these groups, so a save reads it again. */ async () => {
  modelUrl();
  const { client } = mount(/** Return settings and evidence for this scenario. */ (url, init) => url.includes("/settings") ? settings(init?.method === "PUT" ? {} : { settings_id: null, groups: [], task_ids: [] }) : page({ items: [], total: 0 }));
  const inventory = vi.fn(async () => ({ groups: [], executions: [] }));
  const observer = new QueryObserver(client, { queryKey: qaEvidenceChoicesKey("owner", ID), queryFn: inventory, staleTime: Infinity });
  const unsubscribe = observer.subscribe(() => {});
  try {
    await waitFor(() => expect(inventory).toHaveBeenCalledTimes(1));
    await openEditor("Create model group");
    const editor = screen.getByRole("region", { name: "Model group editor" });
    fireEvent.change(within(editor).getByLabelText("Group name"), { target: { value: "First model" } });
    fireEvent.click(within(editor).getByRole("button", { name: "Save model groups" }));
    await waitFor(() => expect(inventory).toHaveBeenCalledTimes(2));
  } finally { unsubscribe(); }
});

it("captures all current task families and explicit versions on the first setup save", /** Freeze the first setup's current task and version choices. */ async () => {
  modelUrl();
  const { fetch } = mount(/** Return settings and evidence for this scenario. */ (url, init) => url.includes("/settings") ? settings(init?.method === "PUT" ? {} : { settings_id: null, groups: [], task_ids: [] }) : page({ items: [], total: 0 }));
  await openEditor("Create model group");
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
  await openEditor("Edit Reliable model");
  expect(screen.getByLabelText("codex 2")).not.toBeChecked();
  fireEvent.change(screen.getByLabelText("Model and reasoning"), { target: { value: "1" } });
  fireEvent.click(screen.getByRole("button", { name: "Preview" }));
  await screen.findByRole("heading", { name: "Preview" });
  const previewCall = fetch.mock.calls.find(/** Identify the preview request. */ ([url]) => url.includes("/preview"))!;
  expect(JSON.parse(previewCall[1]!.body as string)).toMatchObject({ task_ids: [ID], groups: [{ ...saved, reasoning_effort: null }] });
  expect(fetch.mock.calls.some(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")).toBe(false);
});

it("offers a default identity by the level it ran at and writes only the request", /** The label is for reading; a draft keeps the three identity fields. */ async () => {
  modelUrl();
  const asked = { ...model, reasoning_effort: "provider_default", effective_reasoning_effort: "medium" };
  const { fetch } = mount(/** Offer the identity a default run group saved with its observed level. */ (url) => url.includes("/settings") ? settings({ models: [model, asked] }) : page());
  await openEditor("Edit Reliable model");
  const picker = screen.getByLabelText("Model and reasoning");
  expect(within(picker).getByText("openai / gpt-test · medium (not requested)")).toBeInTheDocument();
  fireEvent.change(picker, { target: { value: "1" } });
  fireEvent.click(screen.getByRole("button", { name: "Preview" }));
  await screen.findByRole("heading", { name: "Preview" });
  const previewCall = fetch.mock.calls.find(/** Identify the preview request. */ ([url]) => url.includes("/preview"))!;
  const [group] = JSON.parse(previewCall[1]!.body as string).groups;
  expect(group.reasoning_effort).toBe("provider_default");
  expect(group).not.toHaveProperty("effective_reasoning_effort");
});

it.each([["a level the run group ran at", { effective_reasoning_effort: "medium" }, "medium"], ["a page stored before the label", {}, "default effort"]])("shows %s in the table, never the stored request", /** The table prints the label; an older row falls back to the shared default. */ async (_name, label, shown) => {
  modelUrl();
  const configuration = { ...roundWire().configuration, reasoning_effort: "provider_default", ...label };
  mount(/** Serve one default row. */ (url) => url.includes("/settings") ? settings() : page({ items: [row({ configuration })] }));
  const table = await screen.findByRole("table", { name: "Ranked configurations" });
  await waitFor(/** The row arrives after the setup. */ () => expect(within(table).getAllByRole("cell").map((cell) => cell.textContent)).toContain(shown));
  expect(table).not.toHaveTextContent("provider_default");
});

it("lists a default group's effort as its row shows it", /** The rules list reads the level the group's runs ran at. */ async () => {
  modelUrl();
  const defaults = { ...saved, reasoning_effort: "provider_default" };
  const configuration = { ...roundWire().configuration, reasoning_effort: "provider_default", effective_reasoning_effort: "medium" };
  mount(/** Save a default group whose page row names the level. */ (url) => url.includes("/settings") ? settings({ groups: [defaults] }) : page({ items: [row({ configuration })] }));
  await findManaged("Edit Reliable model");
  const line = within(screen.getByRole("region", { name: "Manage model groups" })).getByText("Reliable model").closest("p")!;
  await waitFor(/** The page row arrives after the summary. */ () => expect(line).toHaveTextContent("openai / gpt-test · medium"));
  expect(line).not.toHaveTextContent("provider_default");
});

it.each([null, "adaptive"] as const)("creates and previews an unobserved exact identity with reasoning %s before the first model run", /** Submit a manually entered future identity with the first setup's captured rules. */ async (reasoning) => {
  modelUrl();
  const { fetch } = mount(/** Return the empty model and harness catalogs before the first run. */ (url) => url.includes("/settings") ? settings({ settings_id: null, groups: [], task_ids: [], models: [], harness_versions: {} }) : page({ items: [], total: 0 }));
  await openEditor("Create model group");
  expect(screen.getByLabelText("Model provider")).toHaveValue("");
  expect(screen.getByLabelText("Model name")).toHaveValue("");
  expect(screen.getByLabelText("Reasoning setting (optional)")).toHaveValue("");
  expect(screen.getByRole("button", { name: "Add allowed harness version" })).toBeDisabled();
  fireEvent.change(screen.getByLabelText("Group name"), { target: { value: "Future model" } });
  fireEvent.change(screen.getByLabelText("Model provider"), { target: { value: "future-provider" } });
  fireEvent.change(screen.getByLabelText("Model name"), { target: { value: "future/model-v2" } });
  if (reasoning) fireEvent.change(screen.getByLabelText("Reasoning setting (optional)"), { target: { value: reasoning } });
  fireEvent.change(screen.getByLabelText("Harness name"), { target: { value: " future-harness " } });
  fireEvent.change(screen.getByLabelText("Harness version"), { target: { value: " build-v2 " } });
  fireEvent.click(screen.getByRole("button", { name: "Add allowed harness version" }));
  expect(screen.getByLabelText("future-harness build-v2")).toBeChecked();
  fireEvent.click(screen.getByLabelText("future-harness build-v2"));
  expect(screen.queryByLabelText("future-harness build-v2")).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Harness name"), { target: { value: "future-harness" } });
  fireEvent.change(screen.getByLabelText("Harness version"), { target: { value: "build-v2" } });
  fireEvent.click(screen.getByRole("button", { name: "Add allowed harness version" }));
  fireEvent.change(screen.getByLabelText("Harness name"), { target: { value: "future-harness" } });
  fireEvent.change(screen.getByLabelText("Harness version"), { target: { value: "build-v2" } });
  fireEvent.click(screen.getByRole("button", { name: "Add allowed harness version" }));
  fireEvent.click(screen.getByRole("button", { name: "Preview" }));
  await screen.findByRole("heading", { name: "Preview" });
  const preview = fetch.mock.calls.find(/** Read the unsaved future-model preview request. */ ([url]) => url.includes("/preview"))!;
  const body = JSON.parse(preview[1]!.body as string);
  expect(body).toEqual({ version: "v1", task_ids: [ID, SECOND], groups: [{ group_id: expect.any(String), name: "Future model", model_provider: "future-provider", model_name: "future/model-v2", reasoning_effort: reasoning, task_version_from: 2, task_version_to: 3, harness_versions: { "future-harness": ["build-v2"] } }] });
  expect(fetch.mock.calls.some(/** Detect an unexpected write during preview. */ ([, init]) => init?.method === "PUT")).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  await waitFor(/** Wait for the future-model settings write. */ () => expect(fetch.mock.calls.some(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")).toBe(true));
  expect(JSON.parse(fetch.mock.calls.find(/** Read the saved future-model setup. */ ([, init]) => init?.method === "PUT")![1]!.body as string)).toEqual(body);
});

it("edits an unobserved saved identity and can return to an observed exact tuple", /** Preserve saved rules while manual identity edits and observed choices update the same draft. */ async () => {
  modelUrl();
  const unknown = { ...saved, model_provider: "future-provider", model_name: "future/model-v1", reasoning_effort: "adaptive" };
  const { fetch } = mount(/** Keep the saved identity outside the observed model catalog. */ (url) => url.includes("/settings") ? settings({ groups: [unknown] }) : page());
  await openEditor("Edit Reliable model");
  expect(screen.getByLabelText("Model and reasoning")).toHaveDisplayValue("future-provider / future/model-v1 · adaptive");
  expect(screen.getByLabelText("Model provider")).toHaveValue(unknown.model_provider);
  expect(screen.getByLabelText("Model name")).toHaveValue(unknown.model_name);
  expect(screen.getByLabelText("Reasoning setting (optional)")).toHaveValue(unknown.reasoning_effort);
  fireEvent.change(screen.getByLabelText("Model name"), { target: { value: "future/model-v2" } });
  fireEvent.change(screen.getByLabelText("Reasoning setting (optional)"), { target: { value: "" } });
  fireEvent.click(screen.getByRole("button", { name: "Preview" }));
  await screen.findByRole("heading", { name: "Preview" });
  const preview = fetch.mock.calls.find(/** Read the edited unobserved-model preview request. */ ([url]) => url.includes("/preview"))!;
  expect(JSON.parse(preview[1]!.body as string)).toEqual({ version: "v1", task_ids: [ID], groups: [{ ...unknown, model_name: "future/model-v2", reasoning_effort: null }] });
  fireEvent.change(screen.getByLabelText("Model and reasoning"), { target: { value: "0" } });
  expect(screen.queryByRole("heading", { name: "Preview" })).not.toBeInTheDocument();
  expect(screen.getByLabelText("Model provider")).toHaveValue(model.model_provider);
  expect(screen.getByLabelText("Model name")).toHaveValue(model.model_name);
  expect(screen.getByLabelText("Reasoning setting (optional)")).toHaveValue(model.reasoning_effort);
  fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  await waitFor(/** Wait for the observed tuple to replace the saved identity. */ () => expect(fetch.mock.calls.some(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")).toBe(true));
  expect(JSON.parse(fetch.mock.calls.find(/** Read the saved observed-model setup. */ ([, init]) => init?.method === "PUT")![1]!.body as string)).toEqual({ version: "v1", task_ids: [ID], groups: [{ ...saved }] });
});

it("duplicates exact saved rules with a new identity and deletes only the chosen dedicated group", /** Keep copy and delete operations scoped to the selected model group. */ async () => {
  modelUrl(); const { fetch } = mount();
  await openEditor("Duplicate Reliable model");
  fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  await waitFor(/** Wait for the settings write. */ () => expect(fetch.mock.calls.some(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")).toBe(true));
  const copy = JSON.parse(fetch.mock.calls.find(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")![1]!.body as string);
  expect(copy.groups).toHaveLength(2); expect(copy.groups[1]).toMatchObject({ ...saved, group_id: expect.any(String), name: "Reliable model copy" });
  expect(copy.groups[1].group_id).not.toBe(GROUP);
  await waitFor(/** Wait for the saved editor to close. */ () => expect(screen.queryByRole("region", { name: "Model group editor" })).not.toBeInTheDocument());
  await openEditor("Edit Reliable model");
  fireEvent.click(screen.getByRole("button", { name: "Delete model group" }));
  fireEvent.click(screen.getByRole("button", { name: "Confirm delete model group" }));
  await waitFor(/** Wait for the settings write. */ () => expect(fetch.mock.calls.filter(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")).toHaveLength(2));
  const deleted = JSON.parse(fetch.mock.calls.filter(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")[1][1]!.body as string);
  expect(deleted).toEqual({ version: "v1", task_ids: [ID], groups: [] });
});

it("names a repeat duplicate so the draft can be saved unchanged", /** Skip taken names, compared as the API compares them, within its name limit. */ async () => {
  modelUrl();
  const long = { ...saved, group_id: SECOND, name: "x".repeat(200) };
  const groups = [saved, { ...saved, group_id: ID, name: " reliable MODEL copy " }, long];
  mount(/** Return settings that already hold a copy and a full-length name. */ (url) => url.includes("/settings") ? settings({ groups }) : page());
  await openEditor("Duplicate Reliable model");
  expect(screen.getByLabelText("Group name")).toHaveValue("Reliable model copy 2");
  fireEvent.click(screen.getByRole("button", { name: `Duplicate ${long.name}` }));
  expect(screen.getByLabelText("Group name")).toHaveValue(`${"x".repeat(195)} copy`);
});

it("keeps a failed draft and exposes retry and reload actions", /** Preserve unsaved input after an optimistic settings conflict. */ async () => {
  modelUrl(); mount(/** Reject writes while preserving readable settings. */ (url, init) => { if (init?.method === "PUT") throw new Error("Settings changed; reload"); return url.includes("/settings") ? settings() : page(); });
  await openEditor("Edit Reliable model");
  fireEvent.change(screen.getByLabelText("Group name"), { target: { value: "Unsaved edit" } });
  fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Settings changed; reload");
  expect(screen.getByLabelText("Group name")).toHaveValue("Unsaved edit");
  expect(screen.getByRole("button", { name: "Reload model group settings" })).toBeInTheDocument();
});

it("leaves a closed Model group editor closed when its reload returns", /** A pending reload belongs to the editor that requested it. */ async () => {
  modelUrl();
  const pending = Promise.withResolvers<object>();
  let reloadRequested = false;
  let reloadStarted = false;
  const { client } = mount(/** Refuse the save and hold the requested choices reload. */ (url, init) => {
    if (init?.method === "PUT") return Response.json({ detail: "Settings changed; reload" }, { status: 409 });
    if (!url.includes("/settings")) return page();
    if (!reloadRequested) return settings();
    reloadStarted = true;
    return pending.promise;
  });
  await openEditor("Edit Reliable model");
  fireEvent.change(screen.getByLabelText("Group name"), { target: { value: "Unsaved edit" } });
  fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  const reload = await screen.findByRole("button", { name: "Reload model group settings" });
  await waitFor(/** Complete the opening requests before holding the reload. */ () => expect(client.isFetching()).toBe(0));
  reloadRequested = true;
  fireEvent.click(reload);
  await waitFor(/** Make the close happen while the reload is outstanding. */ () => expect(reloadStarted).toBe(true));
  fireEvent.click(screen.getByRole("button", { name: "Close editor" }));
  const editor = { name: "Model group editor" };
  expect(screen.queryByRole("region", editor)).not.toBeInTheDocument();

  const version = "v2";
  await act(/** Return the current choices to the closed editor's request. */ async () => pending.resolve(settings({ version })));
  await waitFor(/** Wait for the reload to land in the cache. */ () => expect(
    client.getQueryData([...modelGroupKey("custom", "owner", ID, "custom"), "settings"]),
  ).toMatchObject({ version }));
  expect(screen.queryByRole("region", editor), "CLOSED_MODEL_RELOAD_STAYS_CLOSED").not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: /Manage model groups/ })).toBeEnabled();
});

it.each([
  ["custom", "custom", "write"], ["custom", "custom", "refresh"],
  ["dataset", "custom", "write"], ["dataset", "custom", "refresh"],
  ["dataset", "public", "write"], ["dataset", "public", "refresh"],
] as const)("preserves a newer %s/%s draft when an earlier save finishes its %s", /** Complete an unmounted editor's write or refresh without closing the replacement draft. */ async (ownerKind, audience, boundary) => {
  modelUrl();
  if (audience === "public") window.history.replaceState(null, "", "/?leaderboard_models_audience=public");
  let release!: (value: object) => void;
  const pending = new Promise<object>(/** Hold one save completion until a newer editor is open. */ (resolve) => { release = resolve; });
  let saving = false; let held = false;
  const { client } = mount(/** Delay either the settings write or its first settings refresh. */ (url, init) => {
    if (init?.method === "PUT") { saving = true; if (boundary === "write") { held = true; return pending; } return settings(); }
    if (saving && boundary === "refresh" && !held && url.includes("/settings")) { held = true; return pending; }
    return url.includes("/settings") ? settings() : page();
  }, ownerKind, true);
  await openEditor("Edit Reliable model");
  fireEvent.change(screen.getByLabelText("Group name"), { target: { value: "Earlier saved name" } });
  fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  await waitFor(/** Wait until the requested save boundary is in flight. */ () => expect(held).toBe(true));
  if (ownerKind === "dataset" && boundary === "write") {
    fireEvent.change(screen.getByLabelText("Model group audience"), { target: { value: audience === "public" ? "custom" : "public" } });
    expect(screen.queryByRole("region", { name: "Model group editor" })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Model group audience"), { target: { value: audience } });
  }
  await openEditor("Create model group");
  expect(screen.getByLabelText("Group name")).toHaveValue("Model group 2");
  fireEvent.change(screen.getByLabelText("Group name"), { target: { value: "New unsaved draft" } });
  await act(/** Deliver the earlier editor's completion after the replacement mounts. */ async () => { release(settings()); });
  await waitFor(/** Finish the saved owner's refresh before inspecting its replacement editor. */ () => expect(client.isFetching()).toBe(0));
  expect(screen.getByRole("region", { name: "Model group editor" })).toBeInTheDocument();
  expect(screen.getByLabelText("Group name")).toHaveValue("New unsaved draft");
});

it("reports aggregate and settings read errors with separate retry actions", /** Expose independent recovery for settings and aggregate failures. */ async () => {
  modelUrl(); mount(/** Fail both model-group reads. */ () => { throw new Error("offline"); });
  expect(await screen.findByRole("button", { name: "Retry model group leaderboard" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Retry model group settings" })).toBeInTheDocument();
});

it("retries the saved setup's own read, not the editor's choices", async () => {
  modelUrl();
  let summaryUp = false;
  // `mount` hands this handler a summary read under the settings URL.
  const { fetch } = mount((url) => {
    if (url.includes("/settings") && !summaryUp) throw new Error("offline");
    return url.includes("/settings") ? settings() : page();
  });
  const retry = await screen.findByRole("button", { name: "Retry model group settings" });
  summaryUp = true;
  fireEvent.click(retry);
  await waitFor(() => expect(screen.queryByRole("button", { name: "Retry model group settings" })).not.toBeInTheDocument());
  expect(fetch.mock.calls.filter(([url]) => url.includes("/settings"))).toEqual([]);
});

it("uses the public dataset model-group trial and omits its pooled run link", /** Link public evidence to its original trial and restrict public edits. */ async () => {
  modelUrl();
  const pooledEvidence = row().evidence.map(/** Read the saved group order. */ (item) => ({ ...item, trial_id: SECOND, group_id: ID }));
  const { fetch } = mount(/** Return distinct personal and public aggregate evidence. */ (url) => url.includes("/settings") ? settings() : url.includes("kind=public")
    ? page({ items: [row({ model_group_name: "Public model", evidence: pooledEvidence })] })
    : page({ items: [row({ model_group_name: "Personal model", evidence: [] })] }), "dataset");
  await screen.findByText("Personal model");
  expect(setupReads(fetch).every(/** Require personal dataset model-group endpoints for every setup read. */ ([url]) => url.includes(`/datasets/${ID}/leaderboard/model-groups`) && url.includes("kind=custom"))).toBe(true);
  fireEvent.change(screen.getByLabelText("Model group audience"), { target: { value: "public" } });
  await waitFor(/** Wait for the public audience request. */ () => expect(fetch.mock.calls.some(/** Identify the public audience request. */ ([url]) => url.includes("kind=public"))).toBe(true));
  await screen.findByText("Public model");
  fireEvent.click(screen.getByText("Details", { selector: "summary" }));
  expect(await screen.findByRole("link", { name: "Trial" })).toHaveAttribute("href", `/trials/${SECOND}`);
  expect(screen.getByRole("link", { name: "Task A" })).toHaveAttribute("href", `/tasks/${ID}`);
  expect(screen.queryByRole("link", { name: "Run" })).not.toBeInTheDocument();
  expect(await findManaged("Create model group")).toBeDisabled();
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
  await openEditor("Edit Reliable model");
  fireEvent.click(screen.getByLabelText("codex 1")); fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  await waitFor(/** Wait for the settings write. */ () => expect(fetch.mock.calls.some(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")).toBe(true));
  expect(JSON.parse(fetch.mock.calls.find(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")![1]!.body as string).groups[0].harness_versions).toEqual({ other: ["5"] });
});

it("preserves saved group order when editing an earlier group", /** Replace an edited group at its original position. */ async () => {
  modelUrl();
  const { fetch } = mount(/** Return settings and evidence for this scenario. */ (url) => url.includes("/settings") ? settings({ groups: [saved, { ...saved, group_id: SECOND, name: "Later model" }] }) : page());
  await openEditor("Edit Reliable model");
  fireEvent.change(screen.getByLabelText("Group name"), { target: { value: "Renamed model" } });
  fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  await waitFor(/** Wait for the settings write. */ () => expect(fetch.mock.calls.some(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")).toBe(true));
  const body = JSON.parse(fetch.mock.calls.find(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")![1]!.body as string);
  expect(body.groups.map(/** Read the saved group order. */ (group: { group_id: string }) => group.group_id)).toEqual([GROUP, SECOND]);
  expect(body.groups[0].name).toBe("Renamed model");
});

it("reads the saved setup once when Model groups opens", /** The page's first answer is the page arriving, not a change to it, as Standard's group bar treats it. */ async () => {
  modelUrl(); const { fetch } = mount();
  await screen.findAllByText("0.4200");
  await act(/** Let any effect the first answer starts make its read. */ async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
  expect(setupReads(fetch).filter(/** Count summary reads. */ ([url]) => String(url).includes("/summary"))).toHaveLength(1);
});

it("reads the saved setup again when the shown page changes after another editor's save", /** Follow Standard, which re-reads its groups summary whenever the shown page changes. */ async () => {
  modelUrl(); let name = saved.name;
  const { client } = mount(/** Return settings and evidence for this scenario. */ (url) => url.includes("/settings") ? settings({ groups: [{ ...saved, name }] }) : page({ items: [row({ model_group_name: name })] }));
  await findManaged(`Edit ${saved.name}`); name = "Renamed elsewhere";
  await act(/** Deliver only the page read, as the REST refetch or a new Zero row does. */ async () => { await client.invalidateQueries({ queryKey: [...modelGroupKey("custom", "owner", ID, "custom"), "page"] }); });
  expect(await screen.findByRole("button", { name: "Edit Renamed elsewhere" })).toBeInTheDocument();
});

it("reads the saved setup again when the shown page is refused after a saved task is hidden", /** A refused read is a change too: it is how a lost task reaches the panel when Zero drops the row. */ async () => {
  modelUrl(); let hidden = false;
  const { fetch, client } = mount(/** Refuse the page with 409 once a saved task is hidden. */ (url) => url.includes("/settings") ? settings(hidden ? { unavailable: true } : {})
    : hidden ? new Response(JSON.stringify({ detail: "saved tasks unavailable" }), { status: 409 }) : page());
  await screen.findAllByText("0.4200");
  /** How many times the panel has read the saved setup so far, writes left out. */
  const reads = () => setupReads(fetch).filter(/** Count summary reads. */ ([url]) => String(url).includes("/summary")).length;
  const before = reads(); hidden = true;
  await act(/** Deliver only the page read, as Zero dropping the row does. */ async () => { await client.invalidateQueries({ queryKey: [...modelGroupKey("custom", "owner", ID, "custom"), "page"] }); });
  await waitFor(/** Wait for the settings to be read again. */ () => expect(reads()).toBeGreaterThan(before));
});

it("keeps the editor's original token when live settings update beneath an unsaved draft", /** Submit an open draft with the token it originally read. */ async () => {
  modelUrl(); let version = "v1";
  const { fetch, client } = mount(/** Return settings and evidence for this scenario. */ (url) => url.includes("/settings") ? settings({ version }) : page());
  await openEditor("Edit Reliable model");
  version = "v2";
  await act(/** Deliver owner-scoped settings invalidation. */ async () => { await client.invalidateQueries({ queryKey: modelGroupKey("custom", "owner", ID, "custom") }); });
  fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  await waitFor(/** Wait for the settings write. */ () => expect(fetch.mock.calls.some(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")).toBe(true));
  expect(JSON.parse(fetch.mock.calls.find(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")![1]!.body as string).version).toBe("v1");
});

it("edits the saved group from the read that carries the save token, not the panel's older copy", /** A draft mixing an older group with a newer token would undo another editor's save. */ async () => {
  modelUrl(); let name = saved.name, version = "v1";
  const { fetch } = mount(/** Answer the setup as it stands, and accept the write. */ (url, init) => init?.method === "PUT" || url.includes("/settings") ? settings({ version, groups: [{ ...saved, name }] }) : page());
  const edit = await findManaged(`Edit ${saved.name}`);
  name = "Renamed elsewhere"; version = "v2";
  fireEvent.click(edit);
  expect(await screen.findByLabelText("Group name")).toHaveValue("Renamed elsewhere");
  fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  await waitFor(/** Wait for the settings write. */ () => expect(fetch.mock.calls.some(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")).toBe(true));
  const body = JSON.parse(fetch.mock.calls.find(/** Identify settings writes. */ ([, init]) => init?.method === "PUT")![1]!.body as string);
  expect(body.version).toBe("v2"); expect(body.groups[0].name).toBe("Renamed elsewhere");
});

it("copies the saved group from the read that carries the save token, not the panel's older copy", /** Standard's duplicate reads the fresh snapshot too. */ async () => {
  modelUrl(); let name = saved.name;
  mount(/** Answer the setup as it stands. */ (url) => url.includes("/settings") ? settings({ groups: [{ ...saved, name }] }) : page());
  const copy = await findManaged(`Duplicate ${saved.name}`);
  name = "Renamed elsewhere";
  fireEvent.click(copy);
  expect(await screen.findByLabelText("Group name")).toHaveValue("Renamed elsewhere copy");
});

it.each(["Edit", "Duplicate"])("says the group was removed and refreshes the list when another save took it before %s opened", /** As Standard does: saving the panel's copy would bring the deleted group back. */ async (action) => {
  modelUrl(); let groups = [saved];
  mount(/** Answer the setup as it stands. */ (url) => url.includes("/settings") ? settings({ groups }) : page());
  const open = await findManaged(`${action} ${saved.name}`);
  groups = [];
  fireEvent.click(open);
  expect(await screen.findByRole("alert")).toHaveTextContent("This group was removed. Choose another group from the refreshed list.");
  expect(screen.queryByRole("button", { name: "Save model groups" })).not.toBeInTheDocument();
  await waitFor(/** Wait for the panel to drop the group. */ () => expect(screen.queryByRole("button", { name: `Edit ${saved.name}` })).not.toBeInTheDocument());
  fireEvent.click(screen.getByRole("button", { name: "Close editor" }));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("keeps an open draft when a later save removes its group", /** An open draft stays intact until its save reports the conflict. */ async () => {
  modelUrl(); let groups = [saved];
  const { client } = mount(/** Answer the setup as it stands. */ (url) => url.includes("/settings") ? settings({ groups }) : page());
  await openEditor("Edit Reliable model");
  fireEvent.change(screen.getByLabelText("Group name"), { target: { value: "Unsaved edit" } });
  groups = [];
  await act(/** Deliver the later save's settings. */ async () => { await client.invalidateQueries({ queryKey: modelGroupKey("custom", "owner", ID, "custom") }); });
  await waitFor(/** Wait for the panel to drop the group. */ () => expect(screen.queryByRole("button", { name: `Edit ${saved.name}` })).not.toBeInTheDocument());
  expect(screen.getByLabelText("Group name")).toHaveValue("Unsaved edit");
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("recovers unavailable saved tasks by explicitly replacing them with current visible families", /** Recover saved membership only through an explicit visible-task selection. */ async () => {
  modelUrl();
  const { fetch } = mount(/** Return settings and evidence for this scenario. */ (url) => url.includes("/settings") ? settings({ unavailable: true, task_ids: [] }) : page());
  await openEditor("Edit shared tasks");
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
  expect(await findManaged("Create model group")).toBeDisabled();
  expect(screen.getByRole("button", { name: "Edit shared tasks" })).toBeDisabled();
});

it("honors model settings editability for personal dataset audiences", /** Deny editor actions when the API denies this personal setup. */ async () => {
  modelUrl(); mount(/** Return denied settings with otherwise valid choices. */ (url) => url.includes("/settings") ? settings({ editable: false }) : page(), "dataset");
  expect(await findManaged("Create model group")).toBeDisabled();
  expect(screen.getByRole("button", { name: "Edit shared tasks" })).toBeDisabled();
});

it.each(["settings", "page"] as const)("hides cached scores and previews when %s first reports unavailable tasks", /** Remove evidence as soon as either owner read reports lost task access. */ async (first) => {
  modelUrl(); let unavailable = false; let recovered = false;
  window.history.pushState(null, "", "/?leaderboard_models_sort=rounds%3Adesc");
  let release!: () => void;
  const delayed = new Promise<void>(/** Hold the second owner read until the first has rendered. */ (resolve) => { release = resolve; });
  const { client, fetch } = mount(/** Return visible evidence, then race the scope warning against its aggregate conflict. */ async (url, init) => {
    if (init?.method === "PUT") { unavailable = false; recovered = true; }
    if (!unavailable) return url.includes("/settings") ? settings(recovered ? { version: "v3", task_ids: [SECOND], tasks: [settings().tasks[1]] } : {})
      : page(recovered ? { items: [row({ mean_score: 0.81, evidence: [{ ...row().evidence[0], task_id: SECOND, trial_id: SECOND, score: 0.81 }] })] } : {});
    const read = url.includes("/settings") ? "settings" : "page";
    if (read !== first) await delayed;
    return read === "settings" ? settings({ version: "v2", unavailable: true, task_ids: [], tasks: [settings().tasks[1]] })
      : new Response(JSON.stringify({ detail: "saved model-group tasks are unavailable; choose visible tasks" }), { status: 409 });
  });
  const ownerKey = modelGroupKey("custom", "owner", ID, "custom");
  const currentPageKey = [...ownerKey, "page", { offset: 0, sort: "rounds:desc", freshAfter: 0 }];
  const previousPageKey = [...ownerKey, "page", { offset: 0, sort: "", freshAfter: 0 }];
  const standardKey = [...ownerKey.slice(0, -2), "snapshot"];
  const standard = { scores: "Standard saved scores" };
  client.setQueryData(standardKey, standard);
  client.setQueryData(previousPageKey, page());
  await openEditor("Edit Reliable model");
  fireEvent.change(screen.getByLabelText("Group name"), { target: { value: "Unsaved name" } });
  fireEvent.click(screen.getByRole("button", { name: "Preview" }));
  await screen.findByRole("heading", { name: "Preview" });
  screen.getAllByText("Details", { selector: "summary" }).forEach(/** Open original trial links in the aggregate and preview. */ (summary) => fireEvent.click(summary));
  await waitFor(/** Wait for both Details panels to open. */ () => expect(screen.getAllByRole("link", { name: "Trial" })).toHaveLength(2));
  unavailable = true;
  let refresh!: Promise<void>;
  await act(/** Start both owner reads without resolving the delayed response. */ async () => { refresh = client.invalidateQueries({ queryKey: ownerKey }); });
  try {
    await waitFor(/** Wait for the first scope response to remove both scored tables. */ () => {
      if (first === "settings") expect(client.getQueryData([...ownerKey, "summary"])).toMatchObject({ unavailable: true });
      else expect(client.getQueryState(currentPageKey)?.error).toMatchObject({ status: 409 });
      expect(screen.queryAllByRole("table", { name: "Ranked configurations" })).toHaveLength(0);
    });
    expect(screen.queryAllByRole("link", { name: "Trial" })).toHaveLength(0);
    expect(screen.queryAllByText("0.4200")).toHaveLength(0);
    expect(screen.getByRole("region", { name: "Model group editor" })).toBeInTheDocument();
    expect(screen.getByLabelText("Group name")).toHaveValue("Unsaved name");
    expect(screen.getByRole("button", { name: "Edit shared tasks" })).toBeEnabled();
    expect(client.getQueryData(standardKey)).toEqual(standard);
    expect(client.getQueryState(standardKey)?.isInvalidated).toBe(false);
    expect(client.getQueryData(currentPageKey)).toBeUndefined();
    expect(client.getQueryData(previousPageKey)).toBeUndefined();
    expect(fetch.mock.calls.filter(/** Count aggregate reads without setup or preview requests. */ ([url]) => !/\/(settings|summary|default)/.test(url) && !url.includes("/preview"))).toHaveLength(2);
    await act(/** Revisit the earlier cached sort through browser history. */ async () => { await navigateHistory("back"); });
    expect(screen.queryAllByRole("table", { name: "Ranked configurations" })).toHaveLength(0);
    expect(screen.queryAllByRole("link", { name: "Trial" })).toHaveLength(0);
  } finally {
    await act(/** Finish the remaining owner read before leaving the scenario. */ async () => { release(); await refresh; });
  }
  fireEvent.click(screen.getByRole("button", { name: "Close editor" }));
  fireEvent.click(screen.getByRole("button", { name: "Edit shared tasks" }));
  expect(await screen.findByRole("region", { name: "Model group tasks" })).toBeInTheDocument();
  expect(screen.queryByLabelText("Task A")).not.toBeInTheDocument();
  expect(screen.getByLabelText("Task B")).not.toBeChecked();
  fireEvent.click(screen.getByRole("button", { name: "Select all current tasks" }));
  fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  await screen.findByRole("table", { name: "Ranked configurations" });
  fireEvent.click(screen.getByText("Details", { selector: "summary" }));
  expect(await screen.findByRole("link", { name: "Trial" })).toHaveAttribute("href", `/trials/${SECOND}`);
  expect(screen.getAllByText("0.8100")).toHaveLength(2);
  expect(screen.queryAllByText("0.4200")).toHaveLength(0);
  expect(client.getQueryData(standardKey)).toEqual(standard);
});

it("hides a denied aggregate immediately while the production retry is waiting", /** Remove saved evidence on the first denied response before retry exhaustion. */ async () => {
  modelUrl(); let denied = false;
  const { client, fetch } = mount(/** Deny the later aggregate while settings remain readable. */ (url) => url.includes("/settings") ? settings()
    : denied ? new Response(JSON.stringify({ detail: "saved model-group tasks are unavailable; choose visible tasks" }), { status: 409 }) : page(), "custom", false, true, 1);
  await screen.findByRole("table", { name: "Ranked configurations" });
  const ownerKey = modelGroupKey("custom", "owner", ID, "custom");
  const pageKey = [...ownerKey, "page", { offset: 0, sort: "", freshAfter: 0 }];
  denied = true;
  let refresh!: Promise<void>;
  await act(/** Start a refresh whose first response schedules a delayed retry. */ async () => { refresh = client.invalidateQueries({ queryKey: ownerKey }); });
  try {
    await waitFor(/** Hide the saved aggregate before the delayed retry can run. */ () => {
      expect(screen.queryByRole("table", { name: "Ranked configurations" })).not.toBeInTheDocument();
      expect(client.getQueryData(pageKey)).toBeUndefined();
      expect(client.getQueryState(pageKey)?.error).toMatchObject({ status: 409 });
    });
    expect(fetch.mock.calls.filter(/** Count only aggregate requests. */ ([url]) => !/\/(settings|summary|default)/.test(url))).toHaveLength(2);
  } finally {
    await act(/** Release any remaining retry timer before leaving the test. */ async () => { await client.cancelQueries({ queryKey: ownerKey }); await refresh; });
  }
});

it("discards a preview when its task loses access while the saved task selection remains available", /** Keep valid saved scores while removing evidence from an unavailable draft task. */ async () => {
  modelUrl(); let revoked = false;
  const { client } = mount(/** Revoke only the preview's task without invalidating the saved task family. */ (url) => {
    if (url.includes("/settings")) return settings(revoked ? { version: "v2", tasks: [settings().tasks[0]] } : {});
    if (url.includes("/preview")) return page({ items: [row({ mean_score: 0.88, evidence: [{ ...row().evidence[0], task_id: SECOND, trial_id: SECOND }] })] });
    return page();
  });
  const ownerKey = modelGroupKey("custom", "owner", ID, "custom");
  await openEditor("Edit Reliable model");
  fireEvent.change(screen.getByLabelText("Group name"), { target: { value: "Unsaved name" } });
  fireEvent.click(screen.getByLabelText("Task A")); fireEvent.click(screen.getByLabelText("Task B"));
  fireEvent.click(screen.getByRole("button", { name: "Preview" }));
  await screen.findByText("0.8800");
  revoked = true;
  await act(/** Refresh the visible catalog after losing the unsaved task family. */ async () => { await client.invalidateQueries({ queryKey: ownerKey }); });
  await waitFor(/** Remove the old preview while retaining the readable aggregate. */ () => {
    expect(screen.queryByLabelText("Task B")).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Preview" })).not.toBeInTheDocument();
    expect(screen.getAllByRole("table", { name: "Ranked configurations" })).toHaveLength(1);
  });
  expect(screen.getByLabelText("Group name")).toHaveValue("Unsaved name");
  revoked = false;
  await act(/** Restore the catalog without restoring the discarded preview result. */ async () => { await client.invalidateQueries({ queryKey: ownerKey }); });
  await screen.findByLabelText("Task B");
  expect(screen.queryByRole("heading", { name: "Preview" })).not.toBeInTheDocument();
});

it("ignores pre-revocation preview responses after recovery and permits newly authorized repair previews", /** Keep draft tokens while preview results follow live access and visible task choices. */ async () => {
  modelUrl(); let unavailable = false; let editable = true; let previewCalls = 0;
  let release!: (value: object) => void;
  const pending = new Promise<object>(/** Hold a preview that began before task access changed. */ (resolve) => { release = resolve; });
  const { fetch, client } = mount(/** Return changing access with an independently delayed preview response. */ (url) => {
    if (url.includes("/preview")) {
      previewCalls += 1;
      if (previewCalls === 2) return pending;
      return page({ items: [row({ mean_score: previewCalls === 1 ? 0.11 : 0.88, evidence: [{ ...row().evidence[0], trial_id: SECOND }] })] });
    }
    if (url.includes("/settings")) return settings(unavailable ? { version: "v2", unavailable, editable, task_ids: [], tasks: [settings().tasks[1]] } : {});
    return unavailable ? new Response(JSON.stringify({ detail: "saved model-group tasks are unavailable; choose visible tasks" }), { status: 409 }) : page();
  });
  const ownerKey = modelGroupKey("custom", "owner", ID, "custom");
  await openEditor("Edit Reliable model");
  fireEvent.change(screen.getByLabelText("Group name"), { target: { value: "Unsaved name" } });
  fireEvent.click(screen.getByRole("button", { name: "Preview" }));
  await screen.findByText("0.1100");
  fireEvent.click(screen.getByRole("button", { name: "Preview" }));
  await waitFor(/** Wait for the delayed preview to start. */ () => expect(previewCalls).toBe(2));
  unavailable = true;
  await act(/** Revoke the task family while the second preview is in flight. */ async () => { await client.invalidateQueries({ queryKey: ownerKey }); });
  await waitFor(/** Wait for the live access transition to reach the open editor. */ () => expect(screen.queryByRole("heading", { name: "Preview" })).not.toBeInTheDocument());
  unavailable = false;
  await act(/** Restore access before the earlier preview response arrives. */ async () => { await client.invalidateQueries({ queryKey: ownerKey }); });
  await screen.findByRole("table", { name: "Ranked configurations" });
  await act(/** Deliver the response authorized under the old access generation. */ async () => { release(page({ items: [row({ mean_score: 0.17 })] })); });
  await waitFor(/** Wait for the old request to release the editor controls. */ () => expect(screen.getByRole("button", { name: "Preview" })).toBeEnabled());
  expect(screen.queryByRole("heading", { name: "Preview" })).not.toBeInTheDocument();
  expect(screen.queryByText("0.1700")).not.toBeInTheDocument();
  expect(screen.getByLabelText("Group name")).toHaveValue("Unsaved name");
  unavailable = true;
  await act(/** Expose only the currently visible replacement family. */ async () => { await client.invalidateQueries({ queryKey: ownerKey }); });
  await waitFor(/** Wait for the current visible choices to replace the old catalog. */ () => expect(screen.queryByLabelText("Task A")).not.toBeInTheDocument());
  fireEvent.click(screen.getByRole("button", { name: "Select all current tasks" }));
  fireEvent.click(screen.getByRole("button", { name: "Preview" }));
  expect(await screen.findByText("0.8800")).toBeInTheDocument();
  const body = JSON.parse(fetch.mock.calls.filter(/** Read only preview writes. */ ([url]) => url.includes("/preview")).at(-1)![1]!.body as string);
  expect(body).toMatchObject({ version: "v1", task_ids: [SECOND], groups: [{ ...saved, name: "Unsaved name" }] });
  editable = false;
  await act(/** Apply a live edit restriction without replacing the draft. */ async () => { await client.invalidateQueries({ queryKey: ownerKey }); });
  await waitFor(/** Wait for the live edit restriction to reach the draft. */ () => expect(screen.getByRole("button", { name: "Save model groups" })).toBeDisabled());
});

it.each(["offline", 500] as const)("keeps cached evidence after an ordinary %s refresh failure", /** Preserve saved aggregate evidence when task access has not changed. */ async (failure) => {
  modelUrl(); let failing = false;
  const { client } = mount(/** Fail the later owner reads without changing task access. */ (url) => {
    if (!failing) return url.includes("/settings") ? settings() : page();
    if (failure === "offline") throw new Error("offline");
    return new Response(JSON.stringify({ detail: "temporary server failure" }), { status: failure });
  });
  await openEditor("Edit Reliable model");
  fireEvent.click(screen.getByRole("button", { name: "Preview" }));
  await screen.findByRole("heading", { name: "Preview" });
  screen.getAllByText("Details", { selector: "summary" }).forEach(/** Open original trial links in both saved results. */ (summary) => fireEvent.click(summary));
  failing = true;
  await act(/** Refresh this model-group owner after the transport failure. */ async () => { await client.invalidateQueries({ queryKey: modelGroupKey("custom", "owner", ID, "custom") }); });
  expect(screen.getAllByRole("table", { name: "Ranked configurations" })).toHaveLength(2);
  screen.getAllByRole("link", { name: "Trial" }).forEach(/** Retain each original evidence destination. */ (link) => expect(link).toHaveAttribute("href", `/trials/${ID}`));
  expect(screen.getAllByText("0.4200")).toHaveLength(4);
});

it.each(["dataset", "custom"] as const)("applies Overall automatically for a retired %s Model groups step", async (kind) => {
  window.history.replaceState(null, "", "/?view=leaderboard&step=retired&min_score=0.25");
  const workflows = { modes: ["single", "multi_step"], roles: [], label_keys: [], steps: ["review"], counts: { single: 1 } };
  const { fetch } = mount((url) => {
    if (url.includes("/settings")) return settings({ workflows: { ...workflows, steps: [] } });
    const filters = new URL(url, "http://localhost").searchParams;
    if (filters.get("step") === "retired") return page({ workflows, items: [], total: 0 });
    return page({ workflows, items: [row({ competitor_kind: "single", step_scores: { review: 0.7 } })] });
  }, kind);

  await waitFor(() => expect(screen.getByRole("combobox", { name: "Step" })).toHaveValue(""));
  expect(window.location.search).toContain("step=retired");
  expect(await screen.findByRole("cell", { name: "0.4200" })).toBeVisible();
  const reads = setupReads(fetch).filter(([url]) => String(url).includes("/model-groups?"));
  const filters = new URL(reads.at(-1)![0], "http://localhost").searchParams;
  expect(filters.get("min_score")).toBe("0.25");
  expect(filters.has("step")).toBe(false);
});

it.each(["dataset", "custom"] as const)("restarts %s Model groups pagination when a later page retires the step", async (kind) => {
  const clock = vi.spyOn(Date, "now").mockReturnValue(Date.now());
  onTestFinished(() => { clock.mockRestore(); });
  window.history.replaceState(null, "", "/?view=leaderboard&step=review&min_score=0.25");
  const workflows = { modes: ["single", "multi_step"], roles: [], label_keys: [], steps: ["review"], counts: { single: 2 } };
  const updated = { ...workflows, steps: ["verify"] };
  const { fetch } = mount((url) => {
    if (url.includes("/settings")) return settings();
    const params = new URL(url, "http://localhost").searchParams;
    const offset = Number(params.get("offset"));
    if (params.get("step") === "review") {
      if (offset) return page({ workflows: updated, offset, items: [], total: 0, limit: 1 });
      return page({ workflows, total: 2, limit: 1, items: [row({ step_scores: { review: 0.7 } })] });
    }
    return page({ workflows: updated, total: 2, limit: 1, offset, items: [row({ mean_score: offset ? 0.28 : 0.42 })] });
  }, kind);

  expect(await screen.findByRole("cell", { name: "0.7000" })).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  await waitFor(() => expect(screen.getByLabelText("Step")).toHaveValue(""));
  expect(await screen.findByRole("cell", { name: /0\.(2800|4200)/ })).toHaveTextContent("0.4200");
  expect(screen.getByRole("button", { name: "Previous" })).toBeDisabled();
  const reads = setupReads(fetch).filter(([url]) => String(url).includes("/model-groups?"));
  const params = new URL(reads.at(-1)![0], "http://localhost").searchParams;
  expect(params.get("offset")).toBe("0");
  expect(params.has("step")).toBe(false);
  expect(params.get("min_score")).toBe("0.25");
});

it.each(["benchmark", "owner kind", "setup"])("starts Model groups at the first page after changing the %s", async (change) => {
  const fetch = vi.fn(async (url: string) => {
    const { pathname, searchParams } = new URL(url, "http://localhost");
    if (pathname.endsWith("/default")) return Response.json(opening.answer);
    if (pathname.endsWith("/summary")) return Response.json(settings());
    const offset = Number(searchParams.get("offset"));
    return Response.json(page({ offset, total: 2, limit: 1 }));
  });
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Reuse the same mounted Model groups view while the selected owner changes. */
  const view = (benchmarkId = ID, ownerKind: "custom" | "dataset" = "custom") => <QueryClientProvider client={client}>
    <ModelGroupsLeaderboard benchmarkId={benchmarkId} devUserId="owner" ownerKind={ownerKind} />
  </QueryClientProvider>;
  const { rerender } = render(view());
  fireEvent.click(await screen.findByRole("button", { name: "Next" }));
  expect(await screen.findByText("2–2 of 2")).toBeVisible();

  if (change === "setup") {
    act(() => client.setQueryData(modelGroupScopes.summary(modelGroupKey("custom", "owner", ID, "custom")), settings({ settings_id: SECOND })));
  } else {
    rerender(view(change === "benchmark" ? SECOND : ID, change === "owner kind" ? "dataset" : "custom"));
  }

  expect(await screen.findByText("1–1 of 2", {}, { timeout: 400 })).toBeVisible();
  expect(screen.getByRole("button", { name: "Previous" })).toBeDisabled();
  if (change === "setup") {
    act(() => client.setQueryData(modelGroupScopes.summary(modelGroupKey("custom", "owner", ID, "custom")), settings()));
  } else {
    rerender(view());
  }
  expect(await screen.findByText("1–1 of 2")).toBeVisible();
});
