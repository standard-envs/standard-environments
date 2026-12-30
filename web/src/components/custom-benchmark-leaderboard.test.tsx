import { QueryClient, QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import * as modelGroupsApi from "@/data/leaderboard-model-groups";
import { BUILDING_PAGE, fetchBenchmarkLeaderboard } from "@/data/custom-benchmark-leaderboard";
import { emitChange, FakeSource, installFakeEventSource, LiveQueryProvider, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { qaEvidenceChoicesKey } from "@/data/task-qa-client";
import { analyzeBoardKey } from "@/data/analyze-board";
import { roundWire } from "@/data/custom-benchmark-rounds.test-support";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { openWithRetainedFailure } from "@/test/retained-failure";
import { CustomBenchmarkLeaderboard } from "./custom-benchmark-leaderboard";
import { useLeaderboardComparison } from "./leaderboard-group-bar";
import { settings as modelSettings } from "./leaderboard-model-groups.test-support";

const ID = "11111111-0000-4000-8000-0000000000aa";
const CURRENT = `sha256:${"a".repeat(64)}`;
const OLD = `sha256:${"b".repeat(64)}`;
const EXTRA = "11111111-0000-4000-8000-0000000000ab";

/** A ranked configuration with two complete rounds and retained fractional evidence. */
function row(overrides: Record<string, unknown> = {}) {
  return {
    configuration_id: CURRENT, configuration: roundWire().configuration, rank: 1,
    mean_score: 0.14, completed_rounds: 2, covered_tasks: 10, task_count: 10,
    next_round_covered_tasks: 1, pass_at_k: { "2": 0.1 },
    evidence: [{ task_id: ID, task_name: "ge-d02", trial_id: ID, job_id: ID, group_id: ID, round_number: 1, score: 0.14, included: true }],
    ...overrides,
  };
}

/** The endpoint's default current-revision response. */
function page(overrides: Record<string, unknown> = {}) {
  return { items: [row()], total: 1, limit: 50, offset: 0, revision: CURRENT,
    revisions: [{ digest: CURRENT, current: true, task_count: 10 }, { digest: OLD, current: false, task_count: 10 }],
    incomplete: [], unresolved_group_ids: [], ...overrides };
}

/** Mount a live query against the supplied response handler. */
function mount(handler: (url: string, init?: RequestInit) => object | Promise<object> = () => page(), canEdit = true) {
  const fetch = vi.fn(async (url: string, init?: RequestInit) => new Response(JSON.stringify(await handler(String(url), init))));
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><CustomBenchmarkLeaderboard benchmarkId={ID} devUserId="owner" canEdit={canEdit} /></QueryClientProvider>);
  return Object.assign(fetch, { client });
}

/** The URL of the last leaderboard page read, leaving out the groups summary read beside it. */
function lastPageRead(fetch: ReturnType<typeof mount>) {
  return fetch.mock.calls.map(([url]) => String(url)).filter((url) => /\/leaderboard(?:\?|$)/.test(url)).at(-1);
}

/** These benchmarks have no saved model group, so the leaderboard opens on Standard. */
beforeEach(() => { vi.spyOn(modelGroupsApi, "fetchModelGroupDefault").mockResolvedValue({ audience: null, settings_ids: {} }); });

/** Unmount, restore stubs and spies, and reset storage and the URL between tests. */
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks(); localStorage.clear(); window.history.replaceState(null, "", "/"); });

const TEAM_WORKFLOWS = { modes: ["team"], roles: ["builder", "lead"], label_keys: ["rung"], steps: [], counts: { team: 2, single: 0, unresolved: 0 } };
const ASTRA = "openai/gpt-6-astra";

/** A configured package lineup using the public roster fields. */
function teamRow(label: string, rank: number, builderModel = ASTRA) {
  return {
    ...row(),
    configuration_id: rank === 7 ? CURRENT : OLD,
    configuration: { ...row().configuration, model_name: CURRENT },
    rank, competitor_kind: "team", mean_score: rank === 7 ? 0.4 : 0.6,
    team: { label, launcher: "package", seats: [
      { name: "builder-01", role: "builder", labels: { rung: "high" }, model: builderModel, cli: "codex", harness_version: "0.200", effective_reasoning: "high" },
      ...Array.from({ length: 10 }, (_, index) => ({ name: `lead-${index + 1}`, role: "lead", model: ASTRA, cli: "codex" })),
    ] },
  };
}

it("opens the configured team view and expands all 11 seats using the keyboard", async () => {
  mount(() => page({ workflows: TEAM_WORKFLOWS, items: [teamRow("Builder and leads", 7)] }));
  const table = await screen.findByRole("table", { name: "Ranked configurations" });
  expect(within(table).queryByText("Builder and leads")).toBeInTheDocument();
  expect(within(table).queryByText(CURRENT)).not.toBeInTheDocument();
  const toggle = within(table).getByRole("button", { name: /11 members/ });
  toggle.focus();
  await userEvent.keyboard("{Enter}");
  expect(toggle).toHaveAttribute("aria-expanded", "true");
  expect(toggle).toHaveFocus();
  const roster = screen.getByRole("table", { name: /Builder and leads/ });
  expect(within(roster).getAllByRole("row")).toHaveLength(12);
  expect(within(roster).getByRole("row", { name: /builder-01/ })).toHaveTextContent("rung: high");
  await userEvent.keyboard(" ");
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  expect(toggle).toHaveFocus();
});

it("sends role and model in the same seat predicate and returns to page one with the stored team rank", async () => {
  const match = teamRow("Astra builders", 7);
  const other = teamRow("Different builders", 2, "anthropic/claude-opus");
  const requests = mount((url) => {
    if (url.endsWith("/groups/summary")) return groupSettings();
    const params = new URL(url, "http://localhost").searchParams;
    return params.has("seat_filters")
      ? page({ workflows: TEAM_WORKFLOWS, items: [match] })
      : page({ workflows: TEAM_WORKFLOWS, items: [other, match], total: 51, offset: Number(params.get("offset")) });
  });
  expect(await screen.findByRole("table", { name: "Ranked configurations" })).toBeInTheDocument();
  expect(screen.queryByRole("group", { name: "Seat filter" })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  await waitFor(() => expect(new URL(lastPageRead(requests)!, "http://localhost").searchParams.get("offset")).toBe("50"));
  const predicate = within(screen.getByRole("group", { name: "Seat filter" }));
  fireEvent.change(predicate.getByLabelText("Role"), { target: { value: "builder" } });
  fireEvent.change(predicate.getByLabelText("Model"), { target: { value: ASTRA } });
  fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));
  await waitFor(() => expect(screen.queryByText("Different builders")).not.toBeInTheDocument());
  const sent = new URL(lastPageRead(requests)!, "http://localhost").searchParams;
  expect(sent.get("offset")).toBe("0");
  expect(JSON.parse(sent.get("seat_filters")!)).toEqual([{ role: ["builder"], model: [ASTRA] }]);
  expect(within(screen.getByRole("row", { name: /Astra builders/ })).getByRole("cell", { name: "7" })).toBeInTheDocument();
});

it("counts repeated unlabeled rosters once and distinct runtimes separately", async () => {
  const first = teamRow("", 7);
  const second = teamRow("", 8);
  const third = teamRow("", 9, "anthropic/claude-opus");
  mount(() => page({ workflows: TEAM_WORKFLOWS, total: 3,
    items: [first, { ...second, team: { ...second.team, seats: [...second.team.seats].reverse() } },
      { ...third, configuration_id: `sha256:${"d".repeat(64)}` }] }));
  const table = await screen.findByRole("table", { name: "Ranked configurations" });
  fireEvent.change(screen.getByRole("combobox", { name: "Group by" }), { target: { value: "role" } });
  const group = within(table).getByRole("rowheader", { name: "builder · 2 lineups" }).closest("tbody")!;
  expect(within(group).getAllByRole("row")).toHaveLength(4);
});

it("keeps the existing table and controls on single-agent boards", async () => {
  mount(() => page({ workflows: { ...TEAM_WORKFLOWS, modes: ["single"], counts: { single: 1 } } }));
  expect(await screen.findByRole("table", { name: "Ranked configurations" })).toHaveTextContent("0.1400");
  expect(screen.queryByRole("region", { name: "Workflow leaderboard" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /members/ })).not.toBeInTheDocument();
});

it("shows separate mixed competitor counts and can open the unresolved bucket", async () => {
  const workflows = { ...TEAM_WORKFLOWS, modes: ["single", "team", "mixed"], counts: { single: 4, team: 2, unresolved: 1 } };
  const unresolved = row({ competitor_kind: "unresolved", configuration: { ...row().configuration, model_name: CURRENT }, mean_score: 0.275 });
  const requests = mount((url) => {
    const kind = new URL(url, "http://localhost").searchParams.get("competitor_kind");
    return page({ workflows, items: kind === "unresolved" ? [unresolved] : [teamRow("Mixed lineup", 7)] });
  });
  expect(await screen.findByRole("table", { name: "Ranked configurations" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "All (7)" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Single (4)" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Teams (2)" })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Unresolved (1)" }));
  expect(await screen.findByText("0.2750")).toBeInTheDocument();
  expect(lastPageRead(requests)).toContain("competitor_kind=unresolved");
  expect(screen.queryByText(CURRENT)).not.toBeInTheDocument();
});

it("adds a step score independently of team mode and keeps the original rank", async () => {
  const workflows = { ...TEAM_WORKFLOWS, modes: ["single", "multi_step"], steps: ["review"], counts: { single: 1 } };
  const requests = mount(() => page({ workflows, items: [row({ rank: 4, competitor_kind: "single", step_scores: { review: 0.625 } })] }));
  expect(await screen.findByRole("table", { name: "Ranked configurations" })).toBeInTheDocument();
  expect(screen.queryByLabelText("Step")).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Step"), { target: { value: "review" } });
  await waitFor(() => expect(lastPageRead(requests)).toContain("step=review"));
  const table = await screen.findByRole("table", { name: "Ranked configurations" });
  expect(within(table).getByRole("cell", { name: "0.6250" })).toBeInTheDocument();
  expect(within(table).getByRole("cell", { name: "4" })).toBeInTheDocument();
  expect(screen.queryByRole("group", { name: "Seat filter" })).not.toBeInTheDocument();
});

it.each(["viewer change", "access refusal"])("drops the expanded roster and clears the scope on %s", async (transition) => {
  const { client } = boardPage();
  const board = (viewer: string) => <QueryClientProvider client={client}><CustomBenchmarkLeaderboard benchmarkId={ID} devUserId={viewer} /></QueryClientProvider>;
  let answer = ok(page({ workflows: TEAM_WORKFLOWS, items: [teamRow("Previous viewer lineup", 7)] }));
  vi.stubGlobal("fetch", (url: string) => Promise.resolve(url.endsWith("/groups/summary") ? ok(groupSettings())() : answer()));
  window.history.replaceState(null, "", `/benchmarks/custom/${ID}?compare=keep&group_by=role`);
  const mounted = render(board("owner"));
  expect(await screen.findByRole("table", { name: "Ranked configurations" })).toBeInTheDocument();
  const rosterToggle = screen.queryAllByRole("button", { name: /11 members/ })[0];
  expect(rosterToggle).toBeDefined();
  fireEvent.click(rosterToggle!);
  expect(screen.getByRole("table", { name: "Previous viewer lineup roster" })).toBeInTheDocument();
  if (transition === "viewer change") {
    answer = ok(page());
    mounted.rerender(board("another-viewer"));
  } else {
    answer = refused(403);
    await act(async () => { await client.invalidateQueries({ queryKey: customBenchmarkKeys.leaderboard("owner", ID) }); });
  }
  expect(screen.queryByText("Previous viewer lineup")).not.toBeInTheDocument();
  expect(screen.queryByRole("table", { name: "Previous viewer lineup roster" })).not.toBeInTheDocument();
  expect(window.location.search).toBe("?compare=keep");
});

// Test titles document these callbacks, matching surrounding tests; repeated prose adds no contract.
it("shows fractional mean, separate pass@k, settings and contributing evidence", async () => {
  const extra = { task_id: ID, task_name: "ge-d02", trial_id: EXTRA, job_id: EXTRA, group_id: ID, round_number: 3, score: 0, included: false };
  mount(() => page({ items: [row({ evidence: [...row().evidence, extra] })] }));
  expect(await screen.findAllByText("0.1400")).toHaveLength(1);
  expect(screen.getByRole("columnheader", { name: "pass@2" })).toBeInTheDocument();
  expect(screen.getByText("10.00%")).toBeInTheDocument();
  // A later attempt feeds pass@k; it is no round in progress.
  expect(screen.queryByText(/Next:/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByText("Details", { selector: "summary" }));
  expect(await screen.findByRole("cell", { name: "3" })).toBeInTheDocument();
  expect(screen.getAllByText("0.1400")).toHaveLength(2);
  expect(screen.queryByText(/in progress/)).not.toBeInTheDocument();
  expect(screen.getAllByRole("link", { name: "Trial" })[0]).toHaveAttribute("href", `/trials/${ID}`);
  expect(screen.getAllByRole("link", { name: "Run" })[0]).toHaveAttribute("href", `/benchmarks/custom/${ID}?view=runs&group=${ID}`);
});

it("shows Building for a group with no stored page, and reads it again once the build's subject fires", async () => {
  installFakeEventSource();
  let answer = page({ items: [], total: 0, building: true });
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(answer))));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<LiveQueryProvider client={client}><CustomBenchmarkLeaderboard benchmarkId={ID} devUserId="owner" canEdit /></LiveQueryProvider>);
  await waitFor(() => expect(streamSubjects()).toContain(`comparison_definition:${ID}:owner`));
  await act(async () => { markReady(); });
  await screen.findByText(BUILDING_PAGE);
  await waitFor(() => expect(streamSubjects()).toContain(`leaderboard:${ID}`));
  answer = page();
  await act(async () => { emitChange([`leaderboard:${ID}`]); });
  expect(await screen.findAllByText("0.1400")).toHaveLength(1);
  expect(screen.queryByText(BUILDING_PAGE)).toBeNull();
});

it("clears a shared filter while Custom Standard is building", async () => {
  window.history.replaceState(null, "", `/benchmarks/custom/${ID}?view=leaderboard&kind=team`);
  const fetch = mount((url) => {
    if (url.endsWith("/groups/summary")) return groupSettings();
    if (url.includes("competitor_kind=team")) return page({ items: [], total: 0, building: true });
    return page();
  });

  expect(await screen.findByText(BUILDING_PAGE)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
  expect(await screen.findByText("0.1400")).toBeVisible();
  expect(lastPageRead(fetch)).not.toContain("competitor_kind");
});

it("clears a grouping-only link while Custom Standard is building without workflow metadata", async () => {
  window.history.replaceState(null, "", `/benchmarks/custom/${ID}?view=leaderboard&group_by=role`);
  mount((url) => url.endsWith("/groups/summary") ? groupSettings() : page({ items: [], total: 0, building: true }));

  expect(await screen.findByText(BUILDING_PAGE)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Clear grouping" }));
  expect(window.location.search).toBe("?view=leaderboard");
  expect(screen.getByText(BUILDING_PAGE)).toBeVisible();
});

it("hides current scores while the selected historical revision loads", async () => {
  const history = Promise.withResolvers<object>();
  const fetch = mount((url) => {
    if (/\/groups(?:\/summary)?$/.test(url)) return groupSettings();
    return new URL(url, "http://localhost").searchParams.has("revision") ? history.promise : page();
  });

  expect(await screen.findByText("0.1400")).toBeVisible();
  fireEvent.change(screen.getByLabelText("Benchmark revision"), { target: { value: OLD } });
  await waitFor(() => expect(lastPageRead(fetch)).toContain(encodeURIComponent(OLD)));
  expect(screen.queryByText("0.1400")).not.toBeInTheDocument();
  await act(async () => history.resolve(page({ revision: OLD, items: [row({ mean_score: 0.625 })] })));
  expect(await screen.findByText("0.6250")).toBeVisible();
});

it("does not group a non-team multi-step board by a role from a shared link", async () => {
  window.history.replaceState(null, "", `/benchmarks/custom/${ID}?view=leaderboard&group_by=role`);
  const workflows = { ...TEAM_WORKFLOWS, modes: ["single", "multi_step"], steps: ["review"], counts: { single: 1 } };
  mount((url) => url.endsWith("/groups/summary") ? groupSettings() : page({ workflows }));

  const table = await screen.findByRole("table", { name: "Ranked configurations" });
  const grouping = screen.getByRole("combobox", { name: "Group by" });
  expect(grouping).toHaveValue("");
  expect(within(table).queryByRole("rowheader")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Clear grouping" }));
  expect(window.location.search).toBe("?view=leaderboard");
  fireEvent.change(grouping, { target: { value: "score_bucket" } });
  expect(within(table).getByRole("rowheader")).toHaveTextContent("1 lineup");
});

/** Use the Standard comparison hook for a Library dataset without a Zero page. */
function LibraryComparison() {
  const comparison = useLeaderboardComparison({ benchmarkId: ID, ownerKind: "dataset", devUserId: "owner" });
  return <output>{comparison.effectiveGroupId ?? "No saved comparison"}</output>;
}

it("reads the Standard group list when the first and last Library comparisons change", /** Definition events cover both edges where no page can supply a wake. */ async () => {
  installFakeEventSource();
  let groups = groupSettings().groups.slice(0, 0);
  const list = vi.fn(() => ({ ...groupSettings(), groups }));
  vi.stubGlobal("fetch", vi.fn(async (url: string) =>
    new Response(JSON.stringify(url.endsWith("/groups") ? list() : page()))));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<LiveQueryProvider client={client}><LibraryComparison /></LiveQueryProvider>);
  await waitFor(() => expect(streamSubjects()).toContain(`comparison_definition:${ID}:owner`));
  await act(async () => { markReady(); });
  await waitFor(() => expect(list).toHaveBeenCalledTimes(1));
  expect(screen.getByText("No saved comparison")).toBeInTheDocument();

  groups = groupSettings().groups.slice(0, 1);
  await act(async () => {
    FakeSource.instances.at(-1)?.changed([`comparison_definition:${ID}`]);
  });
  await waitFor(() => expect(list).toHaveBeenCalledTimes(2));
  expect(await screen.findByText(groups[0].group_id)).toBeInTheDocument();

  groups = [];
  await act(async () => {
    FakeSource.instances.at(-1)?.changed([`comparison_definition:${ID}`]);
  });
  await waitFor(() => expect(list).toHaveBeenCalledTimes(3));
  expect(await screen.findByText("No saved comparison")).toBeInTheDocument();
});

it("reads an already shown Standard REST page when its stored page changes", /** The page wake updates the visible score without a focus event. */ async () => {
  installFakeEventSource();
  let answer = page();
  const scores = vi.fn(() => answer);
  vi.stubGlobal("fetch", vi.fn(async (url: string) => new Response(JSON.stringify(
    /\/groups\/summary$/.test(url) ? groupSettings() : scores(),
  ))));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<LiveQueryProvider client={client}><CustomBenchmarkLeaderboard benchmarkId={ID} devUserId="owner" /></LiveQueryProvider>);
  await waitFor(() => expect(streamSubjects()).toContain(`comparison_definition:${ID}:owner`));
  await act(async () => { markReady(); });
  expect(await screen.findByRole("table", { name: "Ranked configurations" })).toHaveTextContent("0.1400");
  answer = page({ items: [row({ mean_score: 0.42 })] });
  await act(async () => {
    FakeSource.instances.at(-1)?.changed([`leaderboard:${ID}`]);
  });
  await waitFor(() => expect(scores).toHaveBeenCalledTimes(2));
  expect(screen.getByRole("table", { name: "Ranked configurations" })).toHaveTextContent("0.4200");
});

it("offers Complete this round for a partly covered round on the current revision only", /** A new run joins the current revision, so a historical one offers no round. */ async () => {
  mount();
  const round = await screen.findByRole("region", { name: "Incomplete benchmark round" });
  // The ranked row has one task into its third round.
  expect(round).toHaveTextContent("1/10 tasks complete · 9 remaining");
  expect(within(round).getByRole("button", { name: "Complete this round (9 tasks)" })).toBeEnabled();
  fireEvent.change(screen.getByLabelText("Benchmark revision"), { target: { value: OLD } });
  await waitFor(() => expect(screen.queryByRole("region", { name: "Incomplete benchmark round" })).not.toBeInTheDocument());
});

it("opens the Leaderboard tab on the first saved group, whichever one the list says Analyze opens", /** Its rows need no complete round, so an empty group on Analyze may not be empty here. */ async () => {
  const [first, second] = groupSettings().groups;
  const fetch = mount((url) => /\/groups\/summary$/.test(url) ? { ...groupSettings(), opens_group_id: second.group_id } : page());
  expect(await screen.findByLabelText("Leaderboard group")).toHaveValue(first.group_id);
  await screen.findByRole("table", { name: "Ranked configurations" });
  expect(fetch.mock.calls.map(([url]) => String(url)).filter((url) => url.includes(second.group_id))).toEqual([]);
});

it("drops a held round's confirm when the viewer switches the comparison group", /** Review (#2901): a round held under one group never launches under another, even when that group's page is already read. */ async () => {
  const group = { group_id: ID, name: "Group 1", legacy: false, task_ids: [ID], run_group_ids: null, task_version_from: 1, task_version_to: 3, harness_versions: { codex: ["1.0"] }, task_versions: "combine", harnesses: "combine", harness_version_mode: "combine" };
  mount((url) => {
    if (/\/groups(?:\/summary)?$/.test(url)) return { version: "groups", archived: false, groups: [group, { ...group, group_id: SECOND, name: "Group 2" }], tasks: [], run_groups: [], task_versions: [1, 2, 3], harness_versions: { codex: ["1.0"] } };
    if (url.includes("/completion")) return { progress: { missing_task_total: 9 }, requests: [{}] };
    // Each page names the group it was read for, as the API's does.
    const groupId = new URL(url, "http://localhost").searchParams.get("group_id");
    return groupId === SECOND ? page({ group_id: SECOND, items: [row({ next_round_covered_tasks: 6 })] }) : page({ group_id: groupId });
  });
  const round = () => screen.findByRole("region", { name: "Incomplete benchmark round" });
  const select = await screen.findByLabelText<HTMLSelectElement>("Leaderboard group");
  const first = select.value;
  expect(await round()).toHaveTextContent("1/10 tasks complete · 9 remaining");
  fireEvent.change(select, { target: { value: SECOND } });
  await waitFor(async () => expect(await round()).toHaveTextContent("6/10 tasks complete · 4 remaining"));
  fireEvent.change(select, { target: { value: first } });
  await waitFor(async () => expect(await round()).toHaveTextContent("1/10 tasks complete · 9 remaining"));
  fireEvent.click(within(await round()).getByRole("button", { name: "Complete this round (9 tasks)" }));
  await screen.findByRole("group", { name: "Confirm round completion" });

  fireEvent.change(select, { target: { value: SECOND } });

  await waitFor(async () => expect(await round()).toHaveTextContent("6/10 tasks complete · 4 remaining"));
  expect(screen.queryByRole("group", { name: "Confirm round completion" })).not.toBeInTheDocument();
  window.history.replaceState(null, "", "/");
});

it("shows a reader who cannot run the benchmark its round without Complete this round", /** Review 1444: a view-only share or an archived benchmark cannot launch it. */ async () => {
  mount(undefined, false);
  const round = await screen.findByRole("region", { name: "Incomplete benchmark round" });
  expect(round).toHaveTextContent("1/10 tasks complete · 9 remaining");
  expect(within(round).queryByRole("button", { name: /^Complete this round/ })).not.toBeInTheDocument();
});

it("keeps a configuration's task grades in a four-row scroll region", async () => {
  mount();
  fireEvent.click(await screen.findByText("Details", { selector: "summary" }));
  const grades = await screen.findByRole("region", { name: `Task grades by round for ${CURRENT.slice(7, 19)}` });
  expect(within(grades).getByRole("link", { name: "Trial" })).toHaveAttribute("href", `/trials/${ID}`);
  expect(within(grades).getByRole("link", { name: "ge-d02" })).toHaveAttribute("href", `/tasks/${ID}`);
});

it("shows unranked coverage and excluded historical runs", async () => {
  mount(() => page({ items: [], total: 0, incomplete: [row({ mean_score: null, rank: null, completed_rounds: 0, covered_tasks: 9, pass_at_k: {} })], unresolved_group_ids: [ID] }));
  expect(await screen.findByText("In progress · unranked")).toBeInTheDocument();
  expect(screen.getByText(/· 9\/10 tasks/)).toBeInTheDocument();
  expect(screen.getByText(/historical runs have no verifiable/)).toBeInTheDocument();
  expect(screen.queryByText("pass@2")).not.toBeInTheDocument();
});

it("shows an unfinished configuration's mean and usage so far in the lighter font", /** A row with no complete round shows its mean and covered usage, both muted. */ async () => {
  const usage = { scored_attempts: 9, rounds: 0, retained_metrics: null,
    per_round: { input_tokens: 300, output_tokens: 50, cached_input_tokens: 100, total_tokens: 350, cost_usd: 0.4, completion_seconds: 30 },
    input_tokens: 300, input_covered_attempts: 9, output_tokens: 50, output_covered_attempts: 9, cached_input_tokens: 100, cached_input_covered_attempts: 9,
    total_tokens: 350, total_tokens_covered_attempts: 9, cost_usd: 0.4, cost_covered_attempts: 9, cost_complete_attempts: 8, cost_is_estimated: false,
    average_agent_seconds: null, agent_duration_covered_attempts: 0, total_completion_seconds: 30, average_completion_seconds: 3.3, completion_duration_covered_attempts: 9 };
  mount(() => page({ items: [], total: 0, incomplete: [row({ mean_score: 0.684, rank: null, completed_rounds: 0, covered_tasks: 9, pass_at_k: {}, unfinished: true, usage })] }));
  const line = (await screen.findByText(/· 9\/10 tasks/)).closest("p")!;
  expect(line).toHaveClass("text-muted");
  expect(line).toHaveTextContent("mean 0.6840");
  const spent = line.nextElementSibling!;
  expect(spent).toHaveClass("text-muted");
  expect(spent.textContent).toBe("tokens 350 · completion 30.0s · cost $0.40");
  expect(spent).not.toHaveTextContent(/partial|over 9 of 10/);
});

it("shows an unfinished configuration's pass@1 so far when its row carries one", /** pass@1 joins the mean on the unfinished line when the row has it. */ async () => {
  mount(() => page({ items: [], total: 0, incomplete: [row({ mean_score: 0.5, rank: null, completed_rounds: 0, covered_tasks: 9, pass_at_k: { "1": 1 / 3 }, unfinished: true })] }));
  const line = (await screen.findByText(/· 9\/10 tasks/)).closest("p")!;
  expect(line).toHaveTextContent("mean 0.5000 · pass@1 33.33%");
});

it.each([
  [{ scores_updating: true }, "Scores are still updating."],
  [{ scores_updating: true, scores_stale: true }, "Scores may be stale: their last update failed."],
])("says when its stored scores are not current (%o)", async (flags, label) => {
  mount(() => page(flags));
  expect(await screen.findByText(label)).toHaveAttribute("role", "status");
});

it("selects history and resets pagination to its first page", async () => {
  const fetch = mount(() => page({ total: 51 }));
  await screen.findAllByText("0.1400");
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.includes("offset=50"))).toBe(true));
  fireEvent.change(await screen.findByLabelText("Benchmark revision"), { target: { value: OLD } });
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.includes("offset=0") && url.includes(encodeURIComponent(OLD)))).toBe(true));
});

it("keeps an unavailable pass@k distinct from a measured zero", async () => {
  mount(() => page({ items: [row({ pass_at_k: { "2": 0 } }), row({ configuration_id: OLD, completed_rounds: 1, pass_at_k: {} })], total: 2 }));
  expect(await screen.findByText("0.00%")).toBeInTheDocument();
  expect(screen.getByText("—")).toBeInTheDocument();
});

it("reports fetch errors with a retry action", async () => {
  mount(() => { throw new Error("offline"); });
  expect(await screen.findByRole("alert")).toHaveTextContent("offline");
  expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
});

it("retries the refused Standard summary instead of the disabled page", /** The visible retry repeats only the request that failed. */ async () => {
  const summary = vi.fn(/** Refuse the group summary while the page stays disabled. */ () =>
    new Response(JSON.stringify({ detail: "Comparison access refused" }), { status: 403 }));
  const scores = vi.fn(/** Count a request to the disabled page. */ () =>
    new Response(JSON.stringify(page())));
  vi.stubGlobal("fetch", /** Separate the summary and page requests. */ async (url: string) =>
    new URL(url, "http://localhost").pathname.endsWith("/leaderboard/groups/summary") ? summary() : scores());
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><CustomBenchmarkLeaderboard benchmarkId={ID} devUserId="owner" /></QueryClientProvider>);
  expect(await screen.findByRole("alert")).toHaveTextContent("Comparison access refused");
  expect(summary).toHaveBeenCalledTimes(1);
  expect(scores).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "Try again" }));

  await waitFor(() => expect({
    summary: summary.mock.calls.length,
    page: scores.mock.calls.length,
  }, "STANDARD_REFUSAL_RETRY_REQUESTS").toEqual({ summary: 2, page: 0 }));
});

it("recovers to the current revision after a historical fetch fails", async () => {
  mount((url) => {
    if (url.includes(encodeURIComponent(OLD))) throw new Error("revision unavailable");
    return page();
  });
  fireEvent.change(await screen.findByLabelText("Benchmark revision"), { target: { value: OLD } });
  await screen.findByRole("alert");
  fireEvent.click(screen.getByRole("button", { name: "Show current revision" }));
  expect(await screen.findByLabelText("Benchmark revision")).toHaveValue(CURRENT);
});

it("keeps navigation and evidence mounted while a new page loads", async () => {
  let finish!: (value: object) => void;
  mount((url) => url.includes("offset=50") ? new Promise<object>((resolve) => { finish = resolve; }) : page({ total: 51 }));
  const next = await screen.findByRole("button", { name: "Next" });
  const details = screen.getByText("Details", { selector: "summary" }).closest("details")!;
  details.open = true;
  next.focus();
  fireEvent.click(next);
  await waitFor(() => expect(screen.getByRole("region", { name: "Overall leaderboard" })).toHaveAttribute("aria-busy", "true"));
  expect(next).toHaveFocus();
  expect(details).toBeInTheDocument();
  expect(details.open).toBe(true);
  finish(page({ total: 51, offset: 50 }));
  await waitFor(() => expect(screen.getByRole("region", { name: "Overall leaderboard" })).toHaveAttribute("aria-busy", "false"));
});

it("does not skip a page when Next is pressed again while the next page loads", async () => {
  let finish!: (value: object) => void;
  const fetch = mount((url) => (url.includes("offset=50") ? new Promise<object>((resolve) => { finish = resolve; }) : page({ total: 51 })));
  const next = await screen.findByRole("button", { name: "Next" });
  fireEvent.click(next);
  await waitFor(() => expect(lastPageRead(fetch)).toContain("offset=50"));
  expect(next).toBeEnabled();
  fireEvent.click(next);
  finish(page({ total: 51, offset: 50 }));
  await waitFor(() => expect(screen.getByRole("region", { name: "Overall leaderboard" })).toHaveAttribute("aria-busy", "false"));
  expect(fetch.mock.calls.some(([url]) => String(url).includes("offset=100"))).toBe(false);
});

it("refreshes the current leaderboard when repository membership changes", async () => {
  let reads = 0;
  const fetch = mount((url) => {
    const isPage = /\/leaderboard(?:\?|$)/.test(url);
    return page({ items: [row({ mean_score: isPage && ++reads === 1 ? 0.14 : 0.42 })] });
  });
  await screen.findByText("0.1400");
  await fetch.client.invalidateQueries({ queryKey: customBenchmarkKeys.all("owner") });
  expect(await screen.findByText("0.4200")).toBeInTheDocument();
});

it("returns to a live Current selection after browsing history", async () => {
  const fetch = mount();
  fireEvent.change(await screen.findByLabelText("Benchmark revision"), { target: { value: OLD } });
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.includes(encodeURIComponent(OLD)))).toBe(true));
  fireEvent.change(screen.getByLabelText("Benchmark revision"), { target: { value: CURRENT } });
  await fetch.client.invalidateQueries({ queryKey: customBenchmarkKeys.all("owner") });
  await waitFor(() => expect(lastPageRead(fetch)).not.toContain("revision="));
});

it("can return from an out-of-range page after membership changes", async () => {
  let total = 51;
  const fetch = mount((url) => page({ total, items: url.includes("offset=50") && total < 51 ? [] : [row()] }));
  fireEvent.click(await screen.findByRole("button", { name: "Next" }));
  await waitFor(() => expect(lastPageRead(fetch)).toContain("offset=50"));
  total = 1;
  await fetch.client.invalidateQueries({ queryKey: customBenchmarkKeys.all("owner") });
  fireEvent.click(await screen.findByRole("button", { name: "Previous" }));
  await waitFor(() => expect(lastPageRead(fetch)).toContain("offset=0"));
});

it("shows extra mean precision when rounded scores have distinct ranks", async () => {
  mount(() => page({ items: [row({ mean_score: 0.140002, rank: 1 }), row({ configuration_id: OLD, mean_score: 0.140001, rank: 2 })], total: 2 }));
  expect(await screen.findByText("0.140002000000")).toBeInTheDocument();
  expect(screen.getByText("0.140001000000")).toBeInTheDocument();
});

it("uses the server page size for navigation and displayed ranges", async () => {
  const fetch = mount(() => page({ limit: 20, total: 45 }));
  fireEvent.click(await screen.findByRole("button", { name: "Next" }));
  await waitFor(() => expect(lastPageRead(fetch)).toContain("offset=20"));
  expect(screen.getByText("21–40 of 45")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Previous" }));
  await waitFor(() => expect(lastPageRead(fetch)).toContain("offset=0"));
});

it("reads the page once and re-reads nothing on a timer; Zero carries later changes", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    const fetch = mount(() => page({ items: [row({ mean_score: 0.14 })] }));
    await screen.findAllByText("0.1400");
    const reads = fetch.mock.calls.length;
    await act(() => vi.advanceTimersByTimeAsync(120_000));
    expect(fetch).toHaveBeenCalledTimes(reads);
  } finally {
    vi.useRealTimers();
  }
});

/** Close committed edits even when the subsequent score read fails. */
it("closes a successful settings save when the score refresh fails", async () => {
  let offline = false;
  const fetch = mount(/** Commit the save before simulating a score-read failure. */ (url, init) => {
    if (url.endsWith("/leaderboard/settings")) {
      if (init?.method === "PUT") offline = true;
      return { version: CURRENT, task_ids: null, tasks: [{ task_id: ID, task_name: "task", task_digest: CURRENT }], archived: false };
    }
    if (offline) throw new Error("score refresh offline");
    return page();
  });
  await screen.findAllByText("0.1400");
  fireEvent.click(screen.getByRole("button", { name: "Leaderboard settings" }));
  fireEvent.click(await screen.findByRole("button", { name: "Save and recalculate" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("score refresh offline Showing saved results.");
  expect(screen.queryByRole("button", { name: "Save and recalculate" })).not.toBeInTheDocument();
  expect(fetch.mock.calls.filter(/** Count only save requests. */ ([, init]) => init?.method === "PUT")).toHaveLength(1);
});

/** Keep unsaved edits and their token through a failed score poll and recovery. */
it("preserves settings edits when background scores fail and recover", async () => {
  let offline = false;
  const fetch = mount(/** Serve settings independently from score availability. */ (url) => {
    if (url.endsWith("/leaderboard/settings")) return { version: offline ? OLD : CURRENT, task_ids: null, tasks: [{ task_id: ID, task_name: "task", task_digest: CURRENT }], archived: false };
    if (offline) throw new Error("poll offline");
    return page();
  });
  await screen.findAllByText("0.1400");
  fireEvent.click(screen.getByRole("button", { name: "Leaderboard settings" }));
  fireEvent.click(await screen.findByLabelText("Selected tasks"));
  fireEvent.change(screen.getByLabelText("Find leaderboard tasks"), { target: { value: "task" } });
  const input = screen.getByLabelText("Find leaderboard tasks");
  offline = true;
  await act(/** Refresh scores without touching settings. */ () => fetch.client.invalidateQueries({ predicate: /** Exclude the settings query. */ (query) => query.queryKey.at(-1) !== "settings" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("poll offline");
  expect(screen.getByLabelText("Find leaderboard tasks")).toBe(input);
  expect(input).toHaveValue("task");
  offline = false;
  fireEvent.click(screen.getByRole("button", { name: "Refresh now" }));
  await screen.findAllByText("0.1400");
  expect(screen.getByLabelText("Find leaderboard tasks")).toBe(input);
  fireEvent.click(screen.getByRole("button", { name: "Save and recalculate" }));
  await waitFor(/** Wait for the save request. */ () => expect(fetch.mock.calls.some(/** Detect the submitted save. */ ([, init]) => init?.method === "PUT")).toBe(true));
  expect(JSON.parse(String(fetch.mock.calls.find(/** Locate the submitted token. */ ([, init]) => init?.method === "PUT")?.[1]?.body)).version).toBe(CURRENT);
});


it("keeps history selectable when the current source is unavailable", async () => {
  const fetch = mount((url) => url.includes("revision=") ? page({ revision: OLD }) : page({ source_unavailable: true, items: [], total: 0 }));
  expect(await screen.findByRole("alert")).toHaveTextContent("saved task source is unavailable");
  expect(screen.queryByText(/No configuration has completed/)).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Benchmark revision"), { target: { value: OLD } });
  await screen.findAllByText("0.1400");
  expect(fetch.mock.calls.some(([url]) => url.includes(encodeURIComponent(OLD)))).toBe(true);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});


it("keeps group and partition navigation in requests and URLs without stale comparison scores", async () => {
  const second = "11111111-0000-4000-8000-0000000000bb";
  const group = { group_id: ID, name: "Group 1", legacy: false, task_ids: [ID], run_group_ids: null, task_version_from: 1, task_version_to: 3, harness_versions: { codex: ["1.0"] }, task_versions: "combine", harnesses: "combine", harness_version_mode: "combine" };
  let finish!: (value: object) => void;
  const fetch = mount((url) => {
    if (/\/groups(?:\/summary)?$/.test(url)) return { version: "groups", archived: false, groups: [group, { ...group, group_id: second, name: "Group 2" }], tasks: [], run_groups: [], task_versions: [1, 2, 3], harness_versions: { codex: ["1.0"] } };
    if (url.includes(`group_id=${second}`)) return new Promise<object>((resolve) => { finish = resolve; });
    return page();
  });
  await screen.findByLabelText("Leaderboard group");
  await screen.findAllByText("0.1400");
  fireEvent.change(screen.getByLabelText("Leaderboard group"), { target: { value: second } });
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.includes(`group_id=${second}`))).toBe(true));
  expect(screen.queryByText("0.1400")).not.toBeInTheDocument();
  expect(new URLSearchParams(window.location.search).get("leaderboard_group")).toBe(second);
  finish(page({ items: [row({ mean_score: 0.95 })], partition_id: CURRENT, partitions: [{ partition_id: CURRENT, label: "Combined", run_group_ids: [ID], covered_tasks: 10, task_count: 10, eligible_trials: 10 }] }));
  expect(await screen.findByText("0.9500")).toBeInTheDocument();
  expect(screen.queryByLabelText("Comparison partition")).not.toBeInTheDocument();
  expect(screen.getByText("Tasks: 10/10 · Contributing runs: 1")).toBeInTheDocument();
  window.history.replaceState(null, "", "/");
});


const SECOND = "11111111-0000-4000-8000-0000000000bb";

/** Saved comparison choices with realistic task and harness settings. */
function groupSettings() {
  const group = { group_id: ID, name: "Group 1", legacy: false, unavailable: false, task_ids: [ID], run_group_ids: null, task_version_from: 1, task_version_to: 3, harness_versions: { codex: ["1.0"] }, task_versions: "combine", harnesses: "combine", harness_version_mode: "combine" };
  return { version: "token-0", archived: false, groups: [group, { ...group, group_id: SECOND, name: "Group 2" }], tasks: [{ task_id: ID, task_name: "Alpha", org: "owner", versions: [1, 2, 3] }], run_groups: [], task_versions: [1, 2, 3], harness_versions: { codex: ["1.0"] } };
}

/** Build a score response for the partition requested by the browser. */
function partitionPage(url: string) {
  const params = new URL(url, "http://localhost").searchParams;
  const partition = params.get("partition_id") ?? CURRENT;
  return page({ partition_id: partition, partitions: [CURRENT, OLD].map((id) => ({ partition_id: id, label: id === CURRENT ? "First comparison" : "Second comparison", run_group_ids: [ID], covered_tasks: 10, task_count: 10, eligible_trials: 10 })) });
}

it("restores the group and partition from an initial shared URL", async () => {
  window.history.replaceState(null, "", `/?leaderboard_group=${SECOND}&leaderboard_partition=${encodeURIComponent(OLD)}`);
  const fetch = mount((url) => /\/groups(?:\/summary)?$/.test(url) ? groupSettings() : partitionPage(url));
  await waitFor(() => expect(screen.getByLabelText("Leaderboard group")).toHaveValue(SECOND));
  await waitFor(() => expect(screen.getByLabelText("Comparison partition")).toHaveValue(OLD));
  expect(fetch.mock.calls.some(([url]) => { const params = new URL(url, "http://localhost").searchParams; return params.get("group_id") === SECOND && params.get("partition_id") === OLD; })).toBe(true);
});

it("restores group and partition requests after browser history navigation", async () => {
  const fetch = mount((url) => /\/groups(?:\/summary)?$/.test(url) ? groupSettings() : partitionPage(url));
  await screen.findByLabelText("Leaderboard group");
  await act(async () => {
    window.history.pushState(null, "", `/?leaderboard_group=${SECOND}&leaderboard_partition=${encodeURIComponent(OLD)}`);
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
  await waitFor(() => expect(screen.getByLabelText("Leaderboard group")).toHaveValue(SECOND));
  await waitFor(() => expect(screen.getByLabelText("Comparison partition")).toHaveValue(OLD));
  expect(fetch.mock.calls.some(([url]) => { const params = new URL(url, "http://localhost").searchParams; return params.get("group_id") === SECOND && params.get("partition_id") === OLD; })).toBe(true);
});

it("starts an externally selected comparison at its first page and current revision", async () => {
  localStorage.setItem(`ge.leaderboard-group:owner:${ID}`, JSON.stringify([ID, null]));
  const settings = groupSettings();
  settings.groups.forEach((group) => { group.legacy = true; });
  const fetch = mount((url) => /\/groups(?:\/summary)?$/.test(url) ? settings : page({ total: 100, limit: 50, offset: Number(new URL(url, "http://localhost").searchParams.get("offset")), revision: new URL(url, "http://localhost").searchParams.get("revision") ?? CURRENT }));
  fireEvent.change(await screen.findByLabelText("Benchmark revision"), { target: { value: OLD } });
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.includes(`revision=${encodeURIComponent(OLD)}`))).toBe(true));
  await waitFor(() => expect(screen.getByRole("button", { name: "Next" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.includes("offset=50"))).toBe(true));
  await act(async () => {
    localStorage.setItem(`ge.leaderboard-group:owner:${ID}`, JSON.stringify([SECOND, null]));
    window.dispatchEvent(new StorageEvent("storage", { key: `ge.leaderboard-group:owner:${ID}` }));
  });
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => {
    const params = new URL(url, "http://localhost").searchParams;
    return params.get("group_id") === SECOND && params.get("offset") === "0" && !params.has("revision");
  })).toBe(true));
  expect(fetch.mock.calls.some(([url]) => {
    const params = new URL(url, "http://localhost").searchParams;
    return params.get("group_id") === SECOND && (params.get("offset") === "50" || params.has("revision"));
  })).toBe(false);
  await act(async () => {
    localStorage.setItem(`ge.leaderboard-group:owner:${ID}`, JSON.stringify([ID, null]));
    window.dispatchEvent(new StorageEvent("storage", { key: `ge.leaderboard-group:owner:${ID}` }));
  });
  await waitFor(() => expect(screen.getByLabelText("Leaderboard group")).toHaveValue(ID));
  expect(screen.getByLabelText("Benchmark revision")).toHaveValue(CURRENT);
  expect(screen.getByText("1–50 of 100")).toBeInTheDocument();
});

it.each([false, true])("ignores an editor reload after cancel or replacement (%s)", async (replace) => {
  let finish!: (value: object) => void;
  let reads = 0;
  const fetch = mount((url, init) => {
    if (url.endsWith("/groups/summary")) return groupSettings();
    if (/\/groups(?:\/summary)?$/.test(url) && init?.method === "PUT") throw new Error("settings changed; reload");
    if (/\/groups(?:\/summary)?$/.test(url)) return ++reads === 1 ? groupSettings() : new Promise<object>((resolve) => { finish = resolve; });
    return page();
  });
  fireEvent.click(await screen.findByRole("button", { name: "Edit group" }));
  fireEvent.click(await screen.findByRole("button", { name: "Save group and recalculate" }));
  await screen.findByText(/settings changed; reload/);
  fireEvent.click(screen.getByRole("button", { name: "Reload settings (discard edits)" }));
  await waitFor(() => expect(fetch.mock.calls.filter(([url, init]) => url.endsWith("/groups") && init?.method !== "PUT")).toHaveLength(2));
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  if (replace) fireEvent.click(screen.getByRole("button", { name: "Create group" }));
  await act(async () => { finish({ ...groupSettings(), version: "new-token" }); });
  await waitFor(() => expect(screen.getByLabelText("Leaderboard group")).toBeInTheDocument());
  if (replace) expect(await screen.findByLabelText("Group name")).toHaveValue("Group 3");
  else expect(screen.queryByLabelText("Comparison group settings")).not.toBeInTheDocument();
});

it("refreshes saved groups and uses the fresh token for a second save", async () => {
  let settings = groupSettings();
  const versions: string[] = [];
  mount((url, init) => {
    if (!/\/groups(?:\/summary)?$/.test(url)) return page();
    if (init?.method === "PUT") {
      const body = JSON.parse(String(init.body));
      versions.push(body.version);
      settings = { ...settings, version: `token-${versions.length}`, groups: body.groups };
    }
    return settings;
  });
  fireEvent.click(await screen.findByRole("button", { name: "Create group" }));
  fireEvent.change(await screen.findByLabelText("Group name"), { target: { value: "Added comparison" } });
  fireEvent.click(await screen.findByRole("button", { name: "Save group and recalculate" }));
  await screen.findByRole("option", { name: "Added comparison" });
  await waitFor(() => expect(screen.queryByLabelText("Comparison group settings")).not.toBeInTheDocument());
  fireEvent.click(screen.getByRole("button", { name: "Edit group" }));
  expect(await screen.findByLabelText("Group name")).toHaveValue("Added comparison");
  fireEvent.change(await screen.findByLabelText("Group name"), { target: { value: "Renamed comparison" } });
  fireEvent.click(await screen.findByRole("button", { name: "Save group and recalculate" }));
  await screen.findByRole("option", { name: "Renamed comparison" });
  expect(versions).toEqual(["token-0", "token-1"]);
});


it("marks the benchmark's stored Analyze boards stale after a group save", async () => {
  let settings = groupSettings();
  const fetch = mount((url, init) => {
    if (!/\/groups(?:\/summary)?$/.test(url)) return page();
    if (init?.method === "PUT") settings = { ...settings, version: "token-1", groups: JSON.parse(String(init.body)).groups };
    return settings;
  });
  // Without Zero no score source version moves, so the save itself must mark the board stale.
  const board = [...analyzeBoardKey("owner", ID), ID, null];
  fetch.client.setQueryData(board, { board: null });
  fireEvent.click(await screen.findByRole("button", { name: "Edit group" }));
  fireEvent.click(await screen.findByRole("button", { name: "Save group and recalculate" }));
  await waitFor(() => expect(fetch.client.getQueryState(board)?.isInvalidated).toBe(true));
});


it("recovers from a stale partition link without changing the selected group", async () => {
  window.history.replaceState(null, "", `/?leaderboard_group=${SECOND}&leaderboard_partition=missing`);
  const fetch = mount((url) => {
    if (/\/groups(?:\/summary)?$/.test(url)) return groupSettings();
    const params = new URL(url, "http://localhost").searchParams;
    if (params.get("partition_id") === "missing") throw new Error("unknown comparison partition");
    return partitionPage(url);
  });
  await screen.findByRole("alert");
  fireEvent.click(screen.getByRole("button", { name: "Show available partitions" }));
  await screen.findByLabelText("Comparison partition");
  expect(screen.getByLabelText("Leaderboard group")).toHaveValue(SECOND);
  const params = new URLSearchParams(window.location.search);
  expect(params.get("leaderboard_group")).toBe(SECOND);
  expect(params.has("leaderboard_partition")).toBe(false);
  expect(fetch.mock.calls.some(([url]) => {
    const request = new URL(url, "http://localhost");
    return request.searchParams.get("group_id") === SECOND && !request.searchParams.has("partition_id");
  })).toBe(true);
});


it.each([null, OLD])("recovers a removed group link with a sole remaining group (%s)", async (partition) => {
  const params = new URLSearchParams({ leaderboard_group: SECOND });
  if (partition) params.set("leaderboard_partition", partition);
  window.history.replaceState(null, "", `/?${params}`);
  const fetch = mount((url) => {
    if (/\/groups(?:\/summary)?$/.test(url)) return { ...groupSettings(), groups: groupSettings().groups.slice(0, 1) };
    const request = new URL(url, "http://localhost");
    if (request.searchParams.get("group_id") === SECOND) throw new Error("unknown comparison group");
    return partitionPage(url);
  });
  await screen.findByRole("alert");
  fireEvent.click(screen.getByRole("button", { name: "Show available groups" }));
  await screen.findByLabelText("Comparison partition");
  expect(screen.getByLabelText("Leaderboard group")).toHaveValue(ID);
  const restored = new URLSearchParams(window.location.search);
  expect(restored.has("leaderboard_group")).toBe(false);
  expect(restored.has("leaderboard_partition")).toBe(false);
  expect(fetch.mock.calls.some(([url]) => {
    const request = new URL(url, "http://localhost");
    return request.searchParams.get("group_id") === ID && !request.searchParams.has("partition_id");
  })).toBe(true);
});


it("keeps saved scores while group edits are hidden and discards them only on cancel", async () => {
  const fetch = mount((url) => /\/groups(?:\/summary)?$/.test(url) ? groupSettings() : page());
  fireEvent.click(await screen.findByRole("button", { name: "Edit group" }));
  fireEvent.change(await screen.findByLabelText("Group name"), { target: { value: "Unsaved comparison" } });
  fireEvent.change(screen.getByLabelText("Task versions To"), { target: { value: "2" } });
  fireEvent.click(screen.getByRole("button", { name: "Hide group settings" }));
  await act(async () => { await fetch.client.invalidateQueries({ queryKey: customBenchmarkKeys.leaderboard("owner", ID) }); });
  expect(screen.getByRole("option", { name: "Group 1" })).toBeInTheDocument();
  expect(screen.getByText("Task versions: v1–v3 · Combined")).toBeInTheDocument();
  expect(screen.getByRole("table", { name: "Ranked configurations" })).toHaveTextContent("0.1400");
  expect(fetch.mock.calls.some(([, init]) => init?.method === "PUT")).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "Show group settings" }));
  expect(await screen.findByLabelText("Group name")).toHaveValue("Unsaved comparison");
  expect(screen.getByLabelText("Task versions To")).toHaveValue("2");
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.queryByRole("button", { name: "Show group settings" })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Edit group" }));
  expect(await screen.findByLabelText("Group name")).toHaveValue("Group 1");
  expect(screen.getByLabelText("Task versions To")).toHaveValue("3");
});


it("preserves saved groups when creating and saving a second comparison", async () => {
  let settings = { ...groupSettings(), groups: groupSettings().groups.slice(0, 1) };
  const writes: string[][] = [];
  const fetch = mount((url, init) => {
    if (!/\/groups(?:\/summary)?$/.test(url)) return page();
    if (init?.method === "PUT") {
      const body = JSON.parse(String(init.body));
      expect(body.version).toBe(settings.version);
      writes.push(body.groups.map((group: { name: string }) => group.name));
      settings = { ...settings, version: `token-${writes.length}`, groups: body.groups };
    }
    return settings;
  });
  for (const name of ["First comparison", "Second comparison"]) {
    fireEvent.click(await screen.findByRole("button", { name: "Create group" }));
    fireEvent.change(await screen.findByLabelText("Group name"), { target: { value: name } });
    fireEvent.click(await screen.findByRole("button", { name: "Save group and recalculate" }));
    await screen.findByRole("option", { name });
    await waitFor(() => expect(screen.queryByLabelText("Comparison group settings")).not.toBeInTheDocument());
  }
  expect(writes).toEqual([["Group 1", "First comparison"], ["Group 1", "First comparison", "Second comparison"]]);
  expect(new Set(settings.groups.map((group) => group.group_id)).size).toBe(3);
  for (const name of ["Group 1", "First comparison", "Second comparison"]) {
    expect(screen.getByRole("option", { name })).toBeInTheDocument();
  }
  await act(async () => { await fetch.client.invalidateQueries({ queryKey: customBenchmarkKeys.leaderboard("owner", ID) }); });
  expect(screen.getByRole("option", { name: "First comparison" })).toBeInTheDocument();
  expect(screen.getByRole("option", { name: "Second comparison" })).toBeInTheDocument();
});


it("describes model and reasoning aggregation and labels mixed execution settings", async () => {
  mount((url) => /\/groups(?:\/summary)?$/.test(url) ? groupSettings() : page({ items: [row({
    configuration: { ...roundWire().configuration, model_quantization: "Mixed (q4, q8)", model_parameters: null, model_load_settings: null, agent_options: { max_steps: "Mixed" } },
    original_configurations: [{ configuration_id: CURRENT, model_parameters: { temperature: 0.1 } }, { configuration_id: OLD, model_parameters: { temperature: 0.8 } }],
  })] }));
  expect(await screen.findByText(/Runs aggregate into one row per model and reasoning setting/)).toBeInTheDocument();
  expect(screen.queryByText(/Model, reasoning and other frozen settings remain distinct/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByText("Details", { selector: "summary" }));
  expect(screen.getByText(/Execution settings vary across contributing runs/)).toBeVisible();
  expect(within(screen.getByRole("table", { name: "Ranked configurations" })).getByText(/max_steps="Mixed"/)).toBeVisible();
  expect(screen.getByText("Original configurations (2)")).toBeVisible();
  expect(screen.getByRole("table", { name: "Ranked configurations" })).toHaveTextContent("Mixed (q4, q8)");
});


it("shows single-comparison coverage and pass@1 without a partition selector", async () => {
  mount((url) => /\/groups(?:\/summary)?$/.test(url) ? groupSettings() : page({
    partition_id: CURRENT,
    partitions: [{ partition_id: CURRENT, label: "All allowed values combined", run_group_ids: [ID], covered_tasks: 10, task_count: 10, eligible_trials: 10 }],
    items: [row({ completed_rounds: 1, pass_at_k: { "1": 0.5 } })],
  }));
  expect(await screen.findByRole("columnheader", { name: "pass@1" })).toBeInTheDocument();
  expect(screen.getByRole("table", { name: "Ranked configurations" })).toHaveTextContent("50.00%");
  expect(screen.queryByLabelText("Comparison partition")).not.toBeInTheDocument();
  expect(screen.getByText("Tasks: 10/10 · Contributing runs: 1")).toBeInTheDocument();
});

it("names no run count for a public benchmark, whose rounds are not run groups", async () => {
  mount((url) => /\/groups(?:\/summary)?$/.test(url) ? groupSettings() : page({
    partition_id: CURRENT,
    partitions: [{ partition_id: CURRENT, label: "All allowed values combined", run_group_ids: [], covered_tasks: 4, task_count: 4, eligible_trials: 4 }],
    items: [row({ completed_rounds: 1 })],
  }));
  expect(await screen.findByText("Tasks: 4/4")).toBeInTheDocument();
});


it("reads the page once per change while the groups summary keeps failing", async () => {
  const fetch = mount((url) => { if (url.endsWith("/groups/summary")) throw new Error("summary down"); return page(); });
  await screen.findByRole("table", { name: "Ranked configurations" });
  const pageReads = () => fetch.mock.calls.filter(([url]) => /\/leaderboard(?:\?|$)/.test(String(url))).length;
  expect(pageReads()).toBe(1);
  // A second answer moves the change signal, which reads the summary again; the page must not follow it.
  await act(() => fetch.client.invalidateQueries({ queryKey: customBenchmarkKeys.leaderboard("owner", ID) }));
  await waitFor(() => expect(pageReads()).toBe(2));
  await act(() => new Promise((resolve) => setTimeout(resolve, 200)));
  expect(pageReads()).toBe(2);
});

it("requests restored comparison scores beside the group metadata, not after it", async () => {
  window.history.replaceState(null, "", `/?leaderboard_group=${SECOND}`);
  let finish!: (value: object) => void;
  const fetch = mount((url) => /\/groups(?:\/summary)?$/.test(url) ? new Promise<object>((resolve) => { finish = resolve; }) : page());
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => /\/groups(?:\/summary)?$/.test(url))).toBe(true));
  await screen.findByRole("table", { name: "Ranked configurations" });
  const scores = fetch.mock.calls.filter(([url]) => !/\/groups(?:\/summary)?$/.test(url));
  expect(scores).toHaveLength(1);
  expect(new URL(scores[0][0], "http://localhost").searchParams.get("group_id")).toBe(SECOND);
  await act(async () => { finish(groupSettings()); });
  expect(fetch.mock.calls.filter(([url]) => !/\/groups(?:\/summary)?$/.test(url))).toHaveLength(1);
});

it("shows when the page was calculated, and no line for a live-computed page", async () => {
  mount(() => page({ computed_at: "2026-10-28T14:30:00Z" }));
  expect(await screen.findByText(/^Calculated /)).toHaveTextContent(new Date("2026-10-28T14:30:00Z").toLocaleString());
  cleanup();
  mount(() => page({ computed_at: null }));
  await screen.findByRole("table", { name: "Ranked configurations" });
  expect(screen.queryByText(/^Calculated /)).not.toBeInTheDocument();
});


it("restores a cached comparison link before requesting or displaying scores", async () => {
  window.history.replaceState(null, "", `/?leaderboard_group=${SECOND}&leaderboard_partition=${encodeURIComponent(OLD)}`);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const prefix = customBenchmarkKeys.leaderboard("owner", ID);
  client.setQueryData([...prefix, "groups-summary"], groupSettings());
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(page({ items: [row({ mean_score: 0.99 })] })))));
  const cachedScores = await fetchBenchmarkLeaderboard(ID, { groupId: ID, revision: null, offset: 0 });
  client.setQueryData([...prefix, ID, null, null, 0], cachedScores);
  let finishGroups!: (value: Response) => void;
  let finishScores!: (value: Response) => void;
  const fetch = vi.fn(async (url: string) => /\/groups(?:\/summary)?$/.test(url)
    ? new Promise<Response>((resolve) => { finishGroups = resolve; })
    : new URL(url, "http://localhost").searchParams.get("group_id") === SECOND
      ? new Promise<Response>((resolve) => { finishScores = resolve; })
      : new Response(JSON.stringify(page({ items: [row({ mean_score: 0.99 })] }))));
  vi.stubGlobal("fetch", fetch);
  const container = document.createElement("div");
  document.body.appendChild(container);
  let showedWrongComparison = false;
  const observer = new MutationObserver((records) => {
    showedWrongComparison ||= records.some((record) => [...record.addedNodes, ...record.removedNodes].some((node) => node.textContent?.includes("0.9900")));
  });
  observer.observe(container, { childList: true, subtree: true });
  try {
    render(<QueryClientProvider client={client}><CustomBenchmarkLeaderboard benchmarkId={ID} devUserId="owner" /></QueryClientProvider>, { container });
    await waitFor(() => expect(fetch.mock.calls.some(([url]) => new URL(url, "http://localhost").searchParams.get("group_id") === SECOND)).toBe(true));
    expect.soft(showedWrongComparison).toBe(false);
    expect(screen.queryByRole("table", { name: "Ranked configurations" })).not.toBeInTheDocument();
    const scores = fetch.mock.calls.filter(([url]) => !/\/groups(?:\/summary)?$/.test(url));
    expect.soft(scores).toHaveLength(1);
    const params = new URL(scores[0][0], "http://localhost").searchParams;
    expect.soft(params.get("group_id")).toBe(SECOND);
    expect.soft(params.get("partition_id")).toBe(OLD);
    await act(async () => {
      finishGroups(new Response(JSON.stringify(groupSettings())));
      finishScores(new Response(JSON.stringify(page({ items: [row({ mean_score: 0.42 })] }))));
    });
    expect(await screen.findByRole("table", { name: "Ranked configurations" })).toHaveTextContent("0.4200");
    expect(screen.queryByText("0.9900")).not.toBeInTheDocument();
  } finally {
    observer.disconnect();
  }
});


it.each([null, SECOND])("loads scores after group metadata fails (%s)", async (group) => {
  if (group) window.history.replaceState(null, "", `/?leaderboard_group=${group}&leaderboard_partition=${encodeURIComponent(OLD)}`);
  const fetch = mount((url) => {
    if (/\/groups(?:\/summary)?$/.test(url)) throw new Error("group metadata offline");
    return page();
  });
  expect(await screen.findByRole("table", { name: "Ranked configurations" })).toHaveTextContent("0.1400");
  expect(screen.getByRole("status")).toHaveTextContent("Could not load comparison groups: group metadata offline");
  expect(screen.getByRole("button", { name: "Retry groups" })).toBeInTheDocument();
  const scores = fetch.mock.calls.filter(([url]) => !/\/groups(?:\/summary)?$/.test(url));
  expect(scores).toHaveLength(1);
  const params = new URL(scores[0][0], "http://localhost").searchParams;
  expect(params.get("group_id")).toBe(group);
  expect(params.get("partition_id")).toBe(group ? OLD : null);
});


it("shows per-round means, bare estimated costs with no partial or estimated label, independent timing coverage and cache inclusion", /** Estimated provenance stays in pricing_basis on the hover title and Details, not beside the figure. */ async () => {
  const basis = "Frozen catalog token rates (observed 2026-10-01); context tiers and non-token fees excluded";
  mount(/** Return one two-round row whose cost was estimated from catalog rates. */ () => page({ items: [row({ completed_rounds: 2, usage: {
    scored_attempts: 20, rounds: 2, retained_metrics: {
      total_trajectories: 20, observed_trajectories: 20, known_prompt_tokens: 200, prompt_tokens_covered_trajectories: 20,
      known_cached_tokens: 160, cached_tokens_covered_trajectories: 20, known_completion_tokens: 20, completion_tokens_covered_trajectories: 20,
      known_cost_usd: null, cost_usd_covered_trajectories: 0, estimated_cost_usd: 0.5, estimated_trajectories: 20, pricing_basis: basis,
    },
    per_round: { input_tokens: 100, output_tokens: 10, cached_input_tokens: 80, total_tokens: 110, cost_usd: 0.25, completion_seconds: 1200 },
    input_tokens: 200, input_covered_attempts: 20,
    output_tokens: 20, output_covered_attempts: 20,
    cached_input_tokens: 160, cached_input_covered_attempts: 20,
    total_tokens: 220, total_tokens_covered_attempts: 20,
    cost_usd: 0.5, cost_covered_attempts: 19, cost_complete_attempts: 18, cost_is_estimated: true,
    average_agent_seconds: 90, agent_duration_covered_attempts: 19,
    total_completion_seconds: 2400, average_completion_seconds: 120, completion_duration_covered_attempts: 20,
  } })] }));
  expect(await screen.findByRole("columnheader", { name: "Tokens / round" })).toBeInTheDocument();
  expect(screen.getByRole("cell", { name: "110" })).toBeInTheDocument();
  expect(screen.queryByRole("cell", { name: "220" })).not.toBeInTheDocument();
  expect(screen.getByRole("cell", { name: "$0.25" })).toBeInTheDocument();
  expect(screen.queryByText(/estimated/)).not.toBeInTheDocument();
  expect(screen.queryByText(/· partial/)).not.toBeInTheDocument();
  expect(screen.getByText("20:00")).toBeInTheDocument();
  fireEvent.click(screen.getByText("Details", { selector: "summary" }));
  expect(screen.getByText(/cached input 80 \(included in input\)/)).toBeInTheDocument();
  expect(screen.getByText(/Across all 20 scored attempts, earlier retried attempts not counted: 220 tokens · \$0\.50\. Total tokens/)).toBeInTheDocument();
  expect(screen.getByText(basis)).toBeInTheDocument();
  expect(screen.queryByText(/estimated/)).not.toBeInTheDocument();
  expect(screen.getByText(/Average trial completion: 2:00/)).toBeInTheDocument();
  expect(screen.getAllByTitle(/Cost: 19\/20 attempts with known cost; 18\/20 complete/).length).toBeGreaterThan(0);
});


it.each(["group", "settings"])("refreshes mounted Task QA inventory after a %s save", async (kind) => {
  const fetch = mount((url) => {
    if (url.endsWith("/leaderboard/settings")) return { version: CURRENT, task_ids: null, tasks: [{ task_id: ID, task_name: "task", task_digest: CURRENT }], archived: false };
    if (/\/groups(?:\/summary)?$/.test(url)) return kind === "group" ? groupSettings() : { ...groupSettings(), groups: groupSettings().groups.map((group) => ({ ...group, legacy: true })) };
    return page();
  });
  const inventory = vi.fn(async () => ({ groups: [], executions: [] }));
  const observer = new QueryObserver(fetch.client, { queryKey: qaEvidenceChoicesKey("owner", ID), queryFn: inventory, staleTime: Infinity });
  const unsubscribe = observer.subscribe(() => {});
  try {
    await waitFor(() => expect(inventory).toHaveBeenCalledTimes(1));
    fireEvent.click(await screen.findByRole("button", { name: kind === "group" ? "Edit group" : "Leaderboard settings" }));
    fireEvent.click(await screen.findByRole("button", { name: kind === "group" ? "Save group and recalculate" : "Save and recalculate" }));
    await waitFor(() => expect(inventory).toHaveBeenCalledTimes(2));
  } finally { unsubscribe(); }
});

it("shows no per-round usage for an in-progress row with no complete round", async () => {
  mount(() => page({ items: [], total: 0, incomplete: [row({ mean_score: null, rank: null, completed_rounds: 0, covered_tasks: 3, pass_at_k: {}, usage: {
    scored_attempts: 0, rounds: 0, per_round: null, retained_metrics: null,
    input_tokens: null, input_covered_attempts: 0, output_tokens: null, output_covered_attempts: 0,
    cached_input_tokens: null, cached_input_covered_attempts: 0, total_tokens: null, total_tokens_covered_attempts: 0,
    cost_usd: null, cost_covered_attempts: 0, cost_complete_attempts: 0, cost_is_estimated: false,
    average_agent_seconds: null, agent_duration_covered_attempts: 0,
    total_completion_seconds: null, average_completion_seconds: null, completion_duration_covered_attempts: 0,
  } })] }));
  fireEvent.click(await screen.findByText("Details", { selector: "summary" }));
  expect(screen.queryByText(/Means per complete round/)).not.toBeInTheDocument();
  expect(screen.queryByText(/Per round:/)).not.toBeInTheDocument();
});


it("shows an in-progress row's usage over the tasks it covered, as Model groups does", /** A Standard row with no complete round shows its covered tasks' summed means, with no coverage caveat. */ async () => {
  mount(/** Return one in-progress row that covered three tasks. */ () => page({ items: [], total: 0, incomplete: [row({ mean_score: null, rank: null, completed_rounds: 0, covered_tasks: 3, pass_at_k: {}, usage: {
    scored_attempts: 3, rounds: 0, per_round: { input_tokens: 400, output_tokens: 100, cached_input_tokens: 0, total_tokens: 500, cost_usd: 0.6, completion_seconds: 110 },
    retained_metrics: null, input_tokens: 1200, input_covered_attempts: 3, output_tokens: 300, output_covered_attempts: 3,
    cached_input_tokens: 0, cached_input_covered_attempts: 3, total_tokens: 1500, total_tokens_covered_attempts: 3,
    cost_usd: 1.8, cost_covered_attempts: 3, cost_complete_attempts: 3, cost_is_estimated: false,
    average_agent_seconds: null, agent_duration_covered_attempts: 0,
    total_completion_seconds: 330, average_completion_seconds: 110, completion_duration_covered_attempts: 3,
  } })] }));
  const spent = await screen.findByText("tokens 500 · completion 1:50 · cost $0.60");
  expect(spent.getAttribute("title")).toBe("Input: 3/3 complete attempts; output: 3/3; cached input: 3/3. Total tokens = input + output. Cached input is included in input. Cost: 3/3 attempts with known cost; 3/3 complete. Agent execution: 0/3 attempts. Trial completion: 3/3. Completion time includes setup and grading; queue time and earlier retries are excluded.");
});


it("refreshes edited inactive group evidence before sharing its selection", async () => {
  let settings = groupSettings();
  const fetch = mount((url, init) => {
    if (!/\/groups(?:\/summary)?$/.test(url)) return page();
    if (init?.method === "PUT") settings = { ...settings, version: "saved", groups: JSON.parse(String(init.body)).groups };
    return settings;
  });
  let finish!: (value: object) => void;
  const result = { groups: groupSettings().groups.map((group) => ({ id: group.group_id, name: group.name, unavailable: false, choices: [] })), executions: [] };
  const inventory = vi.fn<() => Promise<object>>().mockResolvedValueOnce(result).mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
  const observer = new QueryObserver(fetch.client, { queryKey: qaEvidenceChoicesKey("owner", ID), queryFn: inventory, staleTime: Infinity });
  const unsubscribe = observer.subscribe(() => {});
  try {
    fireEvent.click(await screen.findByRole("button", { name: "Edit group" }));
    fireEvent.change(await screen.findByLabelText("Group name"), { target: { value: "Edited first group" } });
    await act(async () => {
      window.history.replaceState(null, "", `/?leaderboard_group=${SECOND}`);
      localStorage.setItem(`ge.leaderboard-group:owner:${ID}`, JSON.stringify([SECOND, null]));
      window.dispatchEvent(new StorageEvent("storage", { key: `ge.leaderboard-group:owner:${ID}` }));
    });
    await waitFor(() => expect(screen.getByLabelText("Leaderboard group")).toHaveValue(SECOND));
    fireEvent.click(screen.getByRole("button", { name: "Save group and recalculate" }));
    await waitFor(() => expect(inventory).toHaveBeenCalledTimes(2));
    expect(new URL(window.location.href).searchParams.get("leaderboard_group")).toBe(SECOND);
    await act(async () => { finish(result); });
    await waitFor(() => expect(new URL(window.location.href).searchParams.get("leaderboard_group")).toBe(ID));
  } finally { unsubscribe(); }
});

/** Whether some leaderboard page request asked for this order. */
function requested(fetch: ReturnType<typeof mount>, sort: string) {
  return fetch.mock.calls.some(([url]) => url.includes("/leaderboard?") && url.includes(`sort=${encodeURIComponent(sort)}`));
}

it("cycles a column through descending, ascending and unsorted in the URL and the request", async () => {
  const fetch = mount();
  fireEvent.click(await screen.findByRole("button", { name: "Mean score" }));
  await waitFor(() => expect(requested(fetch, "mean_score:desc")).toBe(true));
  expect(new URLSearchParams(window.location.search).get("leaderboard_sort")).toBe("mean_score:desc");
  expect(screen.getByRole("columnheader", { name: /Mean score/ })).toHaveAttribute("aria-sort", "descending");
  fireEvent.click(screen.getByRole("button", { name: "Mean score, sorted descending" }));
  await waitFor(() => expect(requested(fetch, "mean_score:asc")).toBe(true));
  expect(screen.getByRole("columnheader", { name: /Mean score/ })).toHaveAttribute("aria-sort", "ascending");
  fireEvent.click(screen.getByRole("button", { name: "Mean score, sorted ascending" }));
  await waitFor(() => expect(window.location.search).toBe(""));
  expect(screen.getByRole("columnheader", { name: "Mean score" })).toHaveAttribute("aria-sort", "none");
  expect(screen.queryByRole("group", { name: "Leaderboard sort" })).not.toBeInTheDocument();
});

it("stacks later columns as tie-breakers, removes one key and clears back to rank order", async () => {
  const fetch = mount();
  fireEvent.click(await screen.findByRole("button", { name: "Mean score" }));
  fireEvent.click(await screen.findByRole("button", { name: "Completion time / round" }));
  fireEvent.click(await screen.findByRole("button", { name: "Completion time / round, sorted descending, priority 2" }));
  fireEvent.click(await screen.findByRole("button", { name: "Cost / round" }));
  await waitFor(() => expect(requested(fetch, "mean_score:desc,completion:asc,cost:desc")).toBe(true));
  const bar = screen.getByRole("group", { name: "Leaderboard sort" });
  expect(bar).toHaveTextContent("1. Mean score ↓");
  expect(bar).toHaveTextContent("2. Completion time / round ↑");
  expect(bar).toHaveTextContent("3. Cost / round ↓");
  expect(screen.getByRole("button", { name: "Cost / round, sorted descending, priority 3" })).toBeInTheDocument();
  expect(screen.getByRole("columnheader", { name: /^Cost \/ round/ })).toHaveAttribute("aria-sort", "none");
  fireEvent.click(within(bar).getByRole("button", { name: "Remove Mean score sort" }));
  await waitFor(() => expect(requested(fetch, "completion:asc,cost:desc")).toBe(true));
  expect(screen.getByRole("columnheader", { name: /Completion time/ })).toHaveAttribute("aria-sort", "ascending");
  fireEvent.click(within(screen.getByRole("group", { name: "Leaderboard sort" })).getByRole("button", { name: "Clear sort" }));
  await waitFor(() => expect(screen.queryByRole("group", { name: "Leaderboard sort" })).not.toBeInTheDocument());
  expect(window.location.search).toBe("");
});

it("reads a shared link's sort on its first request and drops unknown or malformed keys", async () => {
  window.history.replaceState(null, "", `/?leaderboard_sort=${encodeURIComponent("price:asc,cost:asc,bogus,cost:desc,pass@0:asc")}`);
  const fetch = mount();
  await screen.findAllByText("0.1400");
  const pages = fetch.mock.calls.filter(([url]) => url.includes("/leaderboard?"));
  expect(pages.length).toBeGreaterThan(0);
  expect(pages.every(([url]) => url.includes(`sort=${encodeURIComponent("cost:asc")}`))).toBe(true);
  expect(screen.getByRole("columnheader", { name: /Cost \/ round/ })).toHaveAttribute("aria-sort", "ascending");
});

it("returns to the first page when the sort changes", async () => {
  const fetch = mount(() => page({ total: 51 }));
  fireEvent.click(await screen.findByRole("button", { name: "Next" }));
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.includes("offset=50"))).toBe(true));
  fireEvent.click(screen.getByRole("button", { name: "Rounds" }));
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.includes("offset=0") && url.includes(`sort=${encodeURIComponent("rounds:desc")}`))).toBe(true));
});

/** The Standard leaderboard in a fresh query client, as each mark row opens it. */
function boardPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const ui = <QueryClientProvider client={client}><CustomBenchmarkLeaderboard benchmarkId={ID} devUserId="owner" canEdit /></QueryClientProvider>;
  return { client, ui };
}

/** An answer to a read: *body* as success, or the refusal with *status*. */
const ok = (body: object) => () => new Response(JSON.stringify(body));
const refused = (status: number) => () => new Response(JSON.stringify({ detail: "Not allowed" }), { status });

/** Answer the nth leaderboard page read with the nth of *answers*, the last one repeating; every other read gets the default page. */
function serveBoard(...answers: (() => Response | Promise<Response>)[]) {
  let reads = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => (/\/leaderboard(?:\?|$)/.test(String(url)) ? answers[Math.min(reads++, answers.length - 1)]!() : new Response(JSON.stringify(page())))));
}

/** How each row of the mark table is arranged: the leaderboard read answers as the row names. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "leaderboard pending": async () => {
    serveBoard(() => new Promise<Response>(() => undefined));
    render(boardPage().ui);
    await screen.findByText("Loading leaderboard…");
  },
  "leaderboard read failed": async () => {
    serveBoard(refused(500));
    render(boardPage().ui);
    await screen.findByRole("alert");
  },
  "leaderboard cached with a retained access failure": async () => {
    serveBoard(ok(page()), refused(403));
    const { client, ui } = boardPage();
    await openWithRetainedFailure({ ui, client, key: customBenchmarkKeys.leaderboard("owner", ID), url: `/benchmarks/custom/${ID}?view=leaderboard`, loaded: () => screen.findAllByText("0.1400"), failed: () => screen.findByRole("alert") });
  },
  "leaderboard building": async () => {
    serveBoard(ok(page({ items: [], total: 0, building: true })));
    render(boardPage().ui);
    await screen.findByText(BUILDING_PAGE);
  },
  "leaderboard with its saved task source unavailable": async () => {
    serveBoard(ok(page({ source_unavailable: true, items: [], total: 0 })));
    render(boardPage().ui);
    await screen.findByText(/saved task source is unavailable/);
  },
  "leaderboard cached with a retained ordinary failure": async () => {
    serveBoard(ok(page()), refused(500));
    const { client, ui } = boardPage();
    await openWithRetainedFailure({ ui, client, key: customBenchmarkKeys.leaderboard("owner", ID), url: `/benchmarks/custom/${ID}?view=leaderboard`, loaded: () => screen.findAllByText("0.1400"), failed: () => screen.findAllByText("0.1400") });
  },
  "leaderboard read": async () => {
    serveBoard(ok(page()));
    render(boardPage().ui);
    await screen.findAllByText("0.1400");
  },
};

it("has an arrangement for every custom-benchmark-leaderboard row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("custom-benchmark-leaderboard").map((row) => row.state).sort());
});

it.each(markCases("custom-benchmark-leaderboard"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh(`/benchmarks/custom/${ID}?view=leaderboard`);
  await MARK_STATES[state]!();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});

/** Answer Standard's reads, and a model setup with no saved group for the reads Model groups makes. */
function noModelGroups(setup: Record<string, unknown> = {}, saved: Record<string, unknown> = {}) {
  return (url: string) => {
    if (url.includes("/model-groups/")) return modelSettings({ groups: [], ...setup });
    return /\/groups(?:\/summary)?$/.test(url) ? { ...groupSettings(), ...saved } : page();
  };
}

it("offers Create model group beside Create group and opens a new model group in one click", async () => {
  const fetch = mount(noModelGroups());
  const create = await screen.findByRole("button", { name: "Create group" });
  const model = screen.getByRole("button", { name: "Create model group" });
  expect(create.nextElementSibling).toBe(model);
  // Standard reads nothing about model groups to offer the button.
  expect(fetch.mock.calls.filter(([url]) => url.includes("/model-groups"))).toEqual([]);
  fireEvent.click(model);
  expect(await screen.findByRole("heading", { name: "Create model group" })).toBeInTheDocument();
  expect(screen.getByLabelText("Group name")).toHaveValue("Model group 1");
  expect(screen.getByRole("button", { name: "Model groups" })).toHaveAttribute("aria-pressed", "true");
});

it("saves nothing when the new draft closes, and opens none on a later hand switch", async () => {
  const fetch = mount(noModelGroups());
  fireEvent.click(await screen.findByRole("button", { name: "Create model group" }));
  await screen.findByRole("heading", { name: "Create model group" });
  fireEvent.click(screen.getByRole("button", { name: "Close editor" }));
  expect(screen.queryByRole("heading", { name: "Create model group" })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Standard" }));
  await screen.findByRole("button", { name: "Create group" });
  fireEvent.click(screen.getByRole("button", { name: "Model groups" }));
  await screen.findByRole("region", { name: "Manage model groups" });
  expect(screen.queryByRole("heading", { name: "Create model group" })).not.toBeInTheDocument();
  expect(fetch.mock.calls.filter(([, init]) => init?.method === "PUT")).toEqual([]);
});

it("opens no draft when the model setup turns out not writable", async () => {
  const fetch = mount(noModelGroups({ task_count: 0 }));
  fireEvent.click(await screen.findByRole("button", { name: "Create model group" }));
  expect(await screen.findByText(/No visible task families are available/)).toBeInTheDocument();
  expect(screen.queryByRole("heading", { name: "Create model group" })).not.toBeInTheDocument();
  expect(fetch.mock.calls.filter(([url]) => url.includes("/model-groups/settings"))).toEqual([]);
});

it("takes no choices read left in flight by a draft since closed", async () => {
  let name = "Old task", holding = true, release = () => {};
  mount((url) => {
    if (!url.includes("/model-groups/settings")) return noModelGroups()(url);
    const answer = modelSettings({ groups: [], tasks: [{ ...modelSettings().tasks[0], task_name: name }] });
    if (!holding) return answer;
    holding = false;
    return new Promise<object>((resolve) => { release = () => resolve(answer); });
  });
  await screen.findByRole("button", { name: "Create group" });
  fireEvent.click(screen.getByRole("button", { name: "Model groups" }));
  const panel = await screen.findByRole("region", { name: "Manage model groups" });
  fireEvent.click(within(panel).getByRole("button", { name: "Create model group" }));
  fireEvent.click(await screen.findByRole("button", { name: "Close editor" }));
  name = "New task";
  fireEvent.click(within(panel).getByRole("button", { name: "Create model group" }));
  await act(async () => release());
  expect(await screen.findByRole("checkbox", { name: /New task/ })).toBeInTheDocument();
  expect(screen.queryByRole("checkbox", { name: /Old task/ })).not.toBeInTheDocument();
});

it.each([
  ["opens the asked draft when tasks were added since the setup was last read", 0, 1],
  ["drops the asked draft when a new read still finds no task", 0, 0],
  ["opens no draft when the tasks are gone since the setup was last read", 1, 0],
])("%s", async (_, first, later) => {
  let tasks = first;
  const fetch = mount((url) => noModelGroups({ task_count: tasks })(url));
  // A read stays fresh for 30 s, as on the app's client, so no remount reads it again by itself.
  fetch.client.setDefaultOptions({ queries: { retry: false, staleTime: 30_000 } });
  let clock = Date.now();
  vi.spyOn(Date, "now").mockImplementation(() => clock);
  const reads = () => fetch.mock.calls.filter(([url]) => String(url).includes("/model-groups/summary")).length;
  await screen.findByRole("button", { name: "Create group" });
  fireEvent.click(screen.getByRole("button", { name: "Model groups" }));
  await screen.findByRole("region", { name: "Manage model groups" });
  await waitFor(() => expect(fetch.client.isFetching()).toBe(0));
  fireEvent.click(screen.getByRole("button", { name: "Standard" }));
  tasks = later;
  clock += 1000;
  const before = reads();
  fireEvent.click(await screen.findByRole("button", { name: "Create model group" }));
  await waitFor(() => expect(reads() - before).toBe(1));
  await waitFor(() => expect(fetch.client.isFetching()).toBe(0));
  // Only the read made for the click decides it: a later writable answer opens nothing.
  tasks = 1;
  await act(() => fetch.client.invalidateQueries());
  await waitFor(() => expect(screen.queryByText(/No visible task families are available/)).not.toBeInTheDocument());
  expect(screen.queryAllByRole("heading", { name: "Create model group" })).toHaveLength(later);
});

it.each([
  ["a viewer without Edit access", false, {}],
  ["an archived benchmark", true, { archived: true }],
])("offers no model group to %s", async (_, canEdit, saved) => {
  mount(noModelGroups({}, saved), canEdit);
  await screen.findByRole("button", { name: "Create group" });
  expect(screen.queryByRole("button", { name: "Create model group" })).not.toBeInTheDocument();
});

it("draws every action of the group bar as an outlined button", async () => {
  // A legacy group also keeps Leaderboard settings on the bar.
  mount(noModelGroups({}, { groups: [{ ...groupSettings().groups[0], legacy: true }] }));
  await screen.findByRole("button", { name: "Create group" });
  for (const name of ["Create group", "Create model group", "Edit group", "Duplicate group", "Leaderboard settings"]) {
    expect(screen.getByRole("button", { name })).toHaveClass("border", "border-border", "disabled:opacity-45");
  }
});

it("keeps a team filter clearable after switching to a single-agent comparison", async () => {
  const fetch = mount((url) => {
    if (/\/groups(?:\/summary)?$/.test(url)) return groupSettings();
    const params = new URL(url, "http://localhost").searchParams;
    if (params.get("group_id") === SECOND) {
      const items = params.has("competitor_kind") ? [] : [row()];
      return page({ workflows: { ...TEAM_WORKFLOWS, modes: ["single"], counts: { single: 1 } }, items, total: items.length });
    }
    return page({ workflows: { ...TEAM_WORKFLOWS, modes: ["single", "team", "mixed"], counts: { single: 1, team: 1 } }, items: [teamRow("Current team", 7)] });
  });
  await screen.findByRole("button", { name: "Teams (1)" });
  fireEvent.click(screen.getByRole("button", { name: "Teams (1)" }));
  fireEvent.change(screen.getByLabelText("Leaderboard group"), { target: { value: SECOND } });
  await waitFor(() => expect(lastPageRead(fetch)).toContain(`group_id=${SECOND}`));
  await waitFor(() => expect(screen.queryByRole("button", { name: "Teams (1)" })).toBeNull());
  const summary = screen.getByRole("region", { name: "Workflow leaderboard" });
  expect(summary).toHaveTextContent("Filters active");
  fireEvent.click(within(summary).getByRole("button", { name: "Clear filters" }));
  expect(await screen.findByText("0.1400")).toBeVisible();
  expect(new URLSearchParams(window.location.search).has("kind")).toBe(false);
});

it("keeps a shared predicate's alternative roles and label values when applying a score bound", async () => {
  const predicate = { role: ["builder", "lead"], labels: { rung: ["high", "medium"] } };
  const shared = new URLSearchParams({ seat_filter: JSON.stringify([predicate]) });
  window.history.replaceState(null, "", `/benchmarks/custom/${ID}?${shared}`);
  const fetch = mount((url) => /\/groups(?:\/summary)?$/.test(url)
    ? groupSettings() : page({ workflows: TEAM_WORKFLOWS, items: [teamRow("Shared lineup", 7)] }));
  fireEvent.change(await screen.findByLabelText("Minimum score"), { target: { value: "0.25" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));
  await waitFor(() => {
    const query = new URL(lastPageRead(fetch)!, "http://localhost").searchParams;
    expect(query.get("min_score")).toBe("0.25");
    expect(JSON.parse(query.get("seat_filters")!)).toEqual([predicate]);
  });
});

it("hides a previous filter's rows while applying or narrowing a workflow filter", async () => {
  const workflows = { ...TEAM_WORKFLOWS, modes: ["single", "team", "mixed"], counts: { single: 1, team: 1 } };
  const unfiltered = page({ workflows, items: [row(), teamRow("Astra builders", 8)] });
  const chosen = Promise.withResolvers<object>(), narrowed = Promise.withResolvers<object>();
  const requests = mount((url) => {
    if (/\/groups(?:\/summary)?$/.test(url)) return groupSettings();
    const params = new URL(url, "http://localhost").searchParams;
    if (params.has("min_score")) return narrowed.promise;
    if (params.get("competitor_kind") === "team") return chosen.promise;
    return unfiltered;
  });
  await screen.findByText("0.1400");
  fireEvent.click(screen.getByRole("button", { name: "Teams (1)" }));
  await waitFor(() => expect(lastPageRead(requests)).toContain("competitor_kind=team"));
  expect(screen.queryByText("0.1400")).not.toBeInTheDocument();
  await act(async () => chosen.resolve(page({ workflows, items: [teamRow("Astra builders", 8)] })));
  expect(await screen.findByText("Astra builders")).toBeVisible();
  fireEvent.change(screen.getByLabelText("Minimum score"), { target: { value: "0.5" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));
  await waitFor(() => expect(lastPageRead(requests)).toContain("min_score=0.5"));
  expect(screen.queryByText("Astra builders")).not.toBeInTheDocument();
  await act(async () => narrowed.resolve(page({ workflows, items: [], total: 0 })));
});

it.each(["retired", "review"])("keeps the score bound when a shared %s step is retired or cleared", async (requested) => {
  const workflows = { ...TEAM_WORKFLOWS, modes: ["single", "multi_step"], steps: ["review"], counts: { single: 1 } };
  window.history.replaceState(null, "", `/benchmarks/custom/${ID}?view=leaderboard&step=${requested}&min_score=0.1`);
  const fetch = mount((url) => {
    if (/\/groups(?:\/summary)?$/.test(url)) return { ...groupSettings(), workflows: { ...workflows, steps: [] } };
    const filters = new URL(url, "http://localhost").searchParams;
    if (filters.get("step") === "retired") return page({ workflows, items: [], total: 0 });
    return page({ workflows, items: [row({ competitor_kind: "single", step_scores: { review: 0.625 } })] });
  });

  const step = await screen.findByRole("combobox", { name: "Step" });
  if (requested === "retired") {
    await waitFor(() => expect(step).toHaveValue(""));
    expect(window.location.search).toContain("step=retired");
    expect(fetch.mock.calls.some(([url]) => url.includes("step=retired"))).toBe(true);
  } else {
    expect(await screen.findByText("0.6250")).toBeVisible();
    expect(step).toHaveValue(requested);
    expect(lastPageRead(fetch)).toContain(`step=${requested}`);
    fireEvent.change(step, { target: { value: "" } });
  }
  expect(await screen.findByText("0.1400")).toBeVisible();
  const filters = new URL(lastPageRead(fetch)!, "http://localhost").searchParams;
  expect(filters.get("min_score")).toBe("0.1");
  expect(filters.has("step")).toBe(false);
});

it("restarts Custom Standard pagination when a later page retires the step", async () => {
  window.history.replaceState(null, "", `/benchmarks/custom/${ID}?view=leaderboard&step=review&min_score=0.1`);
  const workflows = { ...TEAM_WORKFLOWS, modes: ["single", "multi_step"], steps: ["review"], counts: { single: 2 } };
  const updated = { ...workflows, steps: ["verify"] };
  const fetch = mount((url) => {
    if (/\/groups(?:\/summary)?$/.test(url)) return groupSettings();
    const params = new URL(url, "http://localhost").searchParams;
    const offset = Number(params.get("offset"));
    if (params.get("step") === "review") {
      if (offset) return page({ workflows: updated, offset, items: [], total: 0, limit: 1 });
      return page({ workflows, total: 2, limit: 1, items: [row({ step_scores: { review: 0.625 } })] });
    }
    return page({ workflows: updated, total: 2, limit: 1, offset, items: [row({ mean_score: offset ? 0.28 : 0.42 })] });
  });

  expect(await screen.findByText("0.6250")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  await waitFor(() => expect(screen.getByLabelText("Step")).toHaveValue(""));
  expect(await screen.findByText(/0\.(2800|4200)/)).toHaveTextContent("0.4200");
  expect(screen.getByRole("button", { name: "Previous" })).toBeDisabled();
  const params = new URL(lastPageRead(fetch)!, "http://localhost").searchParams;
  expect(params.get("offset")).toBe("0");
  expect(params.has("step")).toBe(false);
  expect(params.get("min_score")).toBe("0.1");
});

it("keeps the applied range and page when the draft score bounds are reversed", async () => {
  window.history.replaceState(null, "", `/benchmarks/custom/${ID}?view=leaderboard&min_score=0.1`);
  const fetch = mount((url) => url.endsWith("/groups/summary") ? groupSettings()
    : page({ workflows: TEAM_WORKFLOWS, items: [teamRow("Builder and leads", 7)] }));
  expect(await screen.findByText("Builder and leads")).toBeVisible();
  const address = window.location.search;
  const pageRead = lastPageRead(fetch);
  fireEvent.change(screen.getByLabelText("Minimum score"), { target: { value: "0.8" } });
  fireEvent.change(screen.getByLabelText("Maximum score"), { target: { value: "0.2" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));

  expect(screen.getByRole("alert")).toHaveTextContent("Minimum score must be at most the maximum score.");
  expect(window.location.search).toBe(address);
  expect(lastPageRead(fetch)).toBe(pageRead);
  expect(screen.getByText("Builder and leads")).toBeVisible();
});

it("explains that no completed configurations match while a matching team is in progress", async () => {
  const workflows = TEAM_WORKFLOWS;
  mount((url) => {
    if (/\/groups(?:\/summary)?$/.test(url)) return groupSettings();
    if (new URL(url, "http://localhost").searchParams.has("min_score")) {
      const incomplete = teamRow("Matching incomplete team", 7);
      return page({ workflows, items: [], total: 0, incomplete: [{ ...incomplete, rank: null, completed_rounds: 0, covered_tasks: 3 }] });
    }
    return page({ workflows, items: [row({ competitor_kind: "single" })] });
  });
  expect(await screen.findByText("0.1400")).toBeVisible();
  fireEvent.change(screen.getByLabelText("Minimum score"), { target: { value: "0.9" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));

  expect(await screen.findByText("No completed configurations match these filters.")).toBeVisible();
  expect(screen.getByRole("heading", { name: "In progress · unranked" })).toBeVisible();
  expect(screen.getAllByRole("button", { name: /members in Matching incomplete team/ }).length).toBeGreaterThan(0);
});

it("rejects an oversized seat value in the form without applying it to the read", async () => {
  window.history.replaceState(null, "", `/benchmarks/custom/${ID}?view=leaderboard&min_score=0.1`);
  const fetch = mount((url) => url.endsWith("/groups/summary") ? groupSettings()
    : page({ workflows: TEAM_WORKFLOWS, items: [teamRow("Builder and leads", 7)] }));
  expect(await screen.findByText("Builder and leads")).toBeVisible();
  const address = window.location.search;
  const previous = lastPageRead(fetch);

  fireEvent.change(within(screen.getByRole("group", { name: "Seat filter" })).getByLabelText("Role"),
    { target: { value: "界".repeat(1400) } });
  fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));

  expect(screen.getByRole("alert")).toHaveTextContent("Reduce the number or length of seat filter values");
  expect(window.location.search).toBe(address);
  expect(lastPageRead(fetch)).toBe(previous);
});

it("includes an unscored team when the form applies a score bound and Include unscored", async () => {
  const fetch = mount((url) => {
    if (url.endsWith("/groups/summary")) return groupSettings();
    const params = new URL(url, "http://localhost").searchParams;
    const scored = teamRow("Scored team", 7);
    const unscored = { ...teamRow("Unscored team", 8), mean_score: null };
    const rows = !params.has("min_score") || params.get("include_unscored") === "true" ? [scored, unscored] : [scored];
    return page({ workflows: TEAM_WORKFLOWS, items: rows, total: rows.length });
  });

  expect(await screen.findByText("Scored team")).toBeVisible();
  fireEvent.change(screen.getByLabelText("Minimum score"), { target: { value: "0.2" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));
  await waitFor(() => expect(screen.queryByText("Unscored team")).not.toBeInTheDocument());
  fireEvent.click(screen.getByRole("checkbox", { name: "Include unscored" }));
  fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));

  expect(await screen.findByText("Unscored team")).toBeVisible();
  expect(lastPageRead(fetch)).toContain("include_unscored=true");
  expect(lastPageRead(fetch)).toContain("min_score=0.2");
});

it("offers known single-agent competitors alongside unresolved rows without teams", async () => {
  const workflows = { ...TEAM_WORKFLOWS, modes: ["single"], counts: { single: 1, unresolved: 1 } };
  const known = row({ competitor_kind: "single" });
  const unresolved = row({ competitor_kind: "unresolved", configuration_id: OLD, mean_score: 0.275 });
  const fetch = mount((url) => {
    if (/\/groups(?:\/summary)?$/.test(url)) return groupSettings();
    const kind = new URL(url, "http://localhost").searchParams.get("competitor_kind");
    return page({ workflows, items: kind === "single" ? [known] : [known, unresolved] });
  });
  expect(await screen.findByText("0.2750")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Single (1)" }));
  await waitFor(() => expect(lastPageRead(fetch)).toContain("competitor_kind=single"));
  expect(await screen.findByText("0.1400")).toBeVisible();
  expect(screen.queryByText("0.2750")).not.toBeInTheDocument();
});

it.each([0, -1000])("applies a fresh REST step list when the clock moves by %i ms", async (delta) => {
  window.history.replaceState(null, "", `/?leaderboard_group=${ID}&step=review&min_score=0.1`);
  const now = Date.now();
  const clock = vi.spyOn(Date, "now").mockReturnValue(now);
  let retired = false;
  const fetch = mount((url) => {
    if (url.endsWith("/groups/summary")) return groupSettings();
    const workflows = { ...TEAM_WORKFLOWS, modes: ["single", "multi_step"], steps: retired ? [] : ["review"], counts: { single: 1 } };
    if (retired && url.includes("step=review")) return page({ workflows, items: [], total: 0 });
    return page({ workflows, items: [row({ competitor_kind: "single", step_scores: retired ? {} : { review: 0.625 } })] });
  });
  expect(await screen.findByText("0.6250")).toBeVisible();
  retired = true;
  clock.mockReturnValue(now + delta);
  await act(() => fetch.client.invalidateQueries({ queryKey: customBenchmarkKeys.leaderboard("owner", ID) }));
  await screen.findByText(/0\.1400|No completed configurations match/);
  expect(screen.getByLabelText("Step")).toHaveValue("");
  expect(await screen.findByText("0.1400")).toBeVisible();
  expect(lastPageRead(fetch)).not.toContain("step=");
  expect(lastPageRead(fetch)).toContain("min_score=0.1");
});

it("reuses the URL step on a comparison that offers it after an empty step list", async () => {
  window.history.replaceState(null, "", `/?leaderboard_group=${ID}&step=review`);
  const fetch = mount((url) => {
    if (/\/groups(?:\/summary)?$/.test(url)) return groupSettings();
    const second = new URL(url, "http://localhost").searchParams.get("group_id") === SECOND;
    const workflows = { ...TEAM_WORKFLOWS, modes: ["single", "multi_step"], steps: second ? ["review"] : [], counts: { single: 1 } };
    return page({ workflows, items: [row({ competitor_kind: "single", step_scores: second ? { review: 0.625 } : {} })] });
  });
  await screen.findByText("0.1400");
  await waitFor(() => expect(lastPageRead(fetch)).not.toContain("step="));
  expect(await screen.findByText("0.1400")).toBeVisible();
  expect(screen.queryByRole("combobox", { name: "Step" })).toHaveValue("");
  expect(window.location.search).toContain("step=review");
  fireEvent.change(screen.getByLabelText("Minimum score"), { target: { value: "0.1" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));
  await waitFor(() => expect(lastPageRead(fetch)).toContain("min_score=0.1"));
  expect(lastPageRead(fetch)).not.toContain("step=");
  expect(window.location.search).toContain("step=review");
  fireEvent.change(screen.getByLabelText("Leaderboard group"), { target: { value: SECOND } });
  expect(await screen.findByText("0.6250")).toBeVisible();
  expect(lastPageRead(fetch)).toContain("step=review");
  expect(lastPageRead(fetch)).toContain("min_score=0.1");
});
