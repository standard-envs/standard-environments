import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { BUILDING_PAGE } from "@/data/custom-benchmark-leaderboard";
import * as datasetApi from "@/data/dataset-client";
import * as modelGroupsApi from "@/data/leaderboard-model-groups";
import { GROUP_OWNERS } from "@/data/leaderboard-group-owners";
import * as runGroupsApi from "@/data/run-groups-client";
import * as identityStore from "@/lib/identity-store";
import { connectTo, resetSync, sync } from "@/lib/zero-reads.test-support";
import { APEX_AGENTS, boardListener, keyedProgress, renderLeaderboard, renderWithZero, settledBoard, zeroCompleted } from "./benchmark-leaderboard.test-support";

vi.mock("../../../services/zero/src/schema", async () => (await import("@/lib/zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../../services/zero/src/queries")>()),
  ...(await import("@/lib/zero-reads.test-support")).queriesModule,
}));

beforeEach(() => {
  vi.spyOn(modelGroupsApi, "fetchModelGroupDefault").mockResolvedValue({ audience: null, settings_ids: {} });
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  resetSync();
  localStorage.clear();
});

describe("Library Standard workflow controls", () => {
  it("clears a shared filter while Library Standard is building", async () => {
    window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS.id}?view=leaderboard&kind=team`);
    onTestFinished(() => window.history.replaceState(null, "", "/"));
    const snapshot = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockImplementation(async (_id, _signal, filters) =>
      settledBoard({ building: filters?.competitor_kind === "team" }));
    vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(settledBoard());
    renderLeaderboard();

    expect(await screen.findByText(BUILDING_PAGE)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(await screen.findByText("No completed benchmark rounds yet.")).toBeVisible();
    expect(snapshot.mock.lastCall?.[2]).toBeUndefined();
  });

  it("clears a grouping-only link while Library Standard is building without workflow metadata", async () => {
    window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS.id}?view=leaderboard&group_by=role`);
    onTestFinished(() => window.history.replaceState(null, "", "/"));
    vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(settledBoard({ building: true }));
    renderLeaderboard();

    expect(await screen.findByText(BUILDING_PAGE)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Clear grouping" }));
    expect(window.location.search).toBe("?view=leaderboard");
    expect(screen.getByText(BUILDING_PAGE)).toBeVisible();
  });

  it("keeps a launching Library round through shared filter navigation", async () => {
    vi.spyOn(datasetApi, "fetchRoundCompletion").mockResolvedValue({
      kind: "ready", missingTaskCount: 4, regrades: [], requests: [{ idempotency_key: "complete-round:filter", selection: { mode: "subset", task_ids: ["t1", "t2", "t3", "t4"] } }],
    });
    const result = Promise.withResolvers<runGroupsApi.RunGroup>();
    const submit = vi.spyOn(runGroupsApi, "submitRunGroupBody").mockReturnValue(result.promise);
    const workflows: datasetApi.DatasetLeaderboardPage["workflows"] = {
      modes: ["team", "mixed", "single"], roles: [], label_keys: [], steps: [], counts: { single: 1, team: 1 },
    };
    const groupId = "11111111-1111-4111-8111-111111111111";
    const first = keyedProgress(1, 236);
    vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(settledBoard({ workflows }));
    const progress = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockImplementation(async (_id, _signal, query) =>
      settledBoard({ incompleteRoundTotal: 1, nearestIncompleteRound: query?.filters?.competitor_kind === "team" ? keyedProgress(2, 238) : first }));
    onTestFinished(() => window.history.replaceState(null, "", "/"));
    renderLeaderboard();

    fireEvent.click(await screen.findByRole("button", { name: "Complete this round (4 tasks)" }));
    fireEvent.click(await screen.findByRole("button", { name: "Launch 4 tasks" }));
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1), { timeout: 400 });
    act(() => {
      window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS.id}?view=leaderboard&kind=team`);
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await act(async () => result.resolve({ groupId } as runGroupsApi.RunGroup));

    expect(await screen.findByRole("link", { name: "Open run group" }, { timeout: 400 })).toHaveAttribute("href", `/benchmarks/${APEX_AGENTS.id}?view=runs&group=${groupId}`);
    expect(progress.mock.lastCall?.[2]?.filters).toBeUndefined();
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(await screen.findByRole("button", { name: "Complete this round (2 tasks)" })).toBeVisible();
    expect(progress.mock.lastCall?.[2]?.filters?.competitor_kind).toBe("team");
  });

  it("retires the step on a same-millisecond Library snapshot refresh", async () => {
    window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS.id}?view=leaderboard&step=review&min_score=0.25`);
    onTestFinished(() => window.history.replaceState(null, "", "/"));
    vi.spyOn(Date, "now").mockReturnValue(Date.now());
    const workflows: NonNullable<datasetApi.DatasetLeaderboardPage["workflows"]> = {
      modes: ["single", "multi_step"], roles: [], label_keys: [], steps: ["review"], counts: { single: 1 },
    };
    const snapshot = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(settledBoard({ workflows }));
    const progress = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(settledBoard());
    const { client } = renderLeaderboard();
    await waitFor(() => expect(progress.mock.lastCall?.[2]?.filters?.step).toBe("review"));
    snapshot.mockResolvedValue(settledBoard({ workflows: { ...workflows, steps: [] } }));
    await act(() => client.invalidateQueries({ queryKey: ["datasets", "dev-contributor", APEX_AGENTS.id, "leaderboard", "snapshot"] }));
    await waitFor(() => expect(screen.getByLabelText("Step")).toHaveValue(""));
    expect(snapshot.mock.lastCall?.[2]).toMatchObject({ step: undefined, min_score: 0.25 });
    expect(window.location.search).toContain("step=review");
  });

  it.each(["retired", "review"])("applies a shared Library %s step according to the settled snapshot", async (requested) => {
    window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS.id}?view=leaderboard&step=${requested}&min_score=0.25`);
    onTestFinished(() => window.history.replaceState(null, "", "/"));
    const workflows: datasetApi.DatasetLeaderboardPage["workflows"] = {
      modes: ["single", "multi_step"], roles: [], label_keys: [], steps: ["review"], counts: { single: 1 },
    };
    const snapshot = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(settledBoard({ workflows }));
    const progress = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(settledBoard({ workflows }));
    renderLeaderboard();

    const step = await screen.findByRole("combobox", { name: "Step" });
    expect(snapshot.mock.calls[0][2]).toMatchObject({ step: requested, min_score: 0.25 });
    if (requested === "review") {
      await waitFor(() => expect(progress.mock.lastCall?.[2]?.filters).toMatchObject({ step: requested, min_score: 0.25 }));
      expect(step).toHaveValue(requested);
      fireEvent.change(step, { target: { value: "" } });
    } else {
      await waitFor(() => expect(step).toHaveValue(""));
      expect(window.location.search).toContain("step=retired");
    }
    await waitFor(() => {
      expect(progress.mock.lastCall?.[2]?.filters).toMatchObject({ step: undefined, min_score: 0.25 });
      expect(snapshot.mock.lastCall?.[2]).toMatchObject({ step: undefined, min_score: 0.25 });
    });
  });

  it.each([
    { button: "Next incomplete round", pagedTask: "Review task 2:0" },
    { button: "Next missing tasks", pagedTask: "Review task 1:20" },
  ])("restarts Library Standard pagination after $button when the viewer selects Overall", async ({ button, pagedTask }) => {
    window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS.id}?view=leaderboard&step=review&min_score=0.25`);
    onTestFinished(() => window.history.replaceState(null, "", "/"));
    const workflows: datasetApi.DatasetLeaderboardPage["workflows"] = {
      modes: ["single", "multi_step"], roles: [], label_keys: [], steps: ["review"], counts: { single: 2 },
    };
    vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(settledBoard({ workflows }));
    const progress = vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockImplementation(async (_id, _signal, query) => {
      const incompleteRoundOffset = query?.incompleteOffset ?? 0;
      const missingTaskOffset = query?.missingOffset ?? 0;
      const roundNumber = incompleteRoundOffset + 1;
      const name = `${query?.filters?.step ? "Review" : "Overall"} task ${roundNumber}:${missingTaskOffset}`;
      return settledBoard({
        incompleteRoundTotal: 2, incompleteRoundOffset,
        nearestIncompleteRound: {
          configuration: {
            digest: `sha256:${"a".repeat(64)}`, modelProvider: "openai", modelName: "gpt-6.1-sol",
            modelQuantization: null, harness: "codex", harnessVersion: "0.159.2",
            reasoningEffort: "high", agentOptions: {}, credentialSource: "byo_oauth", judges: [],
          },
          contributors: [], roundNumber, coveredTaskCount: 459, olderVersionTaskCount: 0,
          taskCount: 480, latestCompletedAt: "2026-10-02T10:00:00Z", missingTaskTotal: 21,
          missingTaskLimit: 20, missingTaskOffset,
          missingTasks: [{ taskId: `missing-${roundNumber}-${missingTaskOffset}`, name, taskVersion: 1 }],
        },
      });
    });
    renderLeaderboard();

    const missing = await screen.findByText("21 missing tasks", { selector: "summary" });
    missing.closest("details")!.open = true;
    fireEvent.click(screen.getByRole("button", { name: button }));
    const paged = await screen.findByRole("link", { name: pagedTask });
    paged.closest("details")!.open = true;
    expect(paged).toBeVisible();
    fireEvent.change(screen.getByLabelText("Step"), { target: { value: "" } });

    const overall = await screen.findByRole("link", { name: /^Overall task/ });
    overall.closest("details")!.open = true;
    expect(overall).toBeVisible();
    expect(overall).toHaveTextContent("Overall task 1:0");
    expect(progress.mock.lastCall?.[2]).toMatchObject({ incompleteOffset: 0, missingOffset: 0, filters: { min_score: 0.25 } });
    expect(progress.mock.lastCall?.[2]?.filters?.step).toBeUndefined();
  });
});

describe("Library Standard workflow replica", () => {
  it("activates declared team and multi-step workflows on an empty Zero board without inventing steps", async () => {
    const summary = vi.spyOn(GROUP_OWNERS.dataset, "summary").mockResolvedValue({ archived: false, groups: [] });
    renderWithZero();
    await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: APEX_AGENTS.id } }))).toBe(true));
    act(() => boardListener()({ datasetId: APEX_AGENTS.id, published: true, publicRows: true, storedAt: 1_790_000_000_000, taskModes: ["team", "multi_step"],
      taskCount: 12, completeRoundCount: 0, scoresUpdating: false, scoresStale: false, completedRows: [], incompleteRows: [] }, "complete"));
    expect(await screen.findByText("No completed benchmark rounds yet.")).toBeInTheDocument();
    const workflow = await screen.findByRole("region", { name: "Workflow leaderboard" }, { timeout: 300 });
    expect(workflow).toHaveTextContent("Team leaderboard");
    expect(workflow).toHaveTextContent("Multi-step");
    expect(within(workflow).queryByLabelText("Step")).not.toBeInTheDocument();
    expect(summary).not.toHaveBeenCalled();
  });

  it("combines observed Library counts and steps with the modes the tasks declare", async () => {
    renderWithZero();
    await waitFor(() => expect(sync.views.some((view) => JSON.stringify(view.query) === JSON.stringify({ rounds: { datasetId: APEX_AGENTS.id } }))).toBe(true));
    const row = zeroCompleted("gpt-5");
    act(() => boardListener()({
      datasetId: APEX_AGENTS.id, published: true, publicRows: true, storedAt: 1_790_000_000_000, taskModes: ["team"],
      taskCount: 4, completeRoundCount: 1, scoresUpdating: false, scoresStale: false, incompleteRows: [],
      completedRows: [{ ...row, publicRow: { ...row.publicRow, competitor_kind: "single", step_scores: { review: 0.8 }, workflow_enriched: true } }],
    }, "complete"));

    const controls = within(await screen.findByRole("region", { name: "Workflow leaderboard" }));
    expect(await controls.findByRole("button", { name: "Single (1)" })).toBeVisible();
    expect(controls.getByRole("button", { name: "Teams (0)" })).toBeVisible();
    expect(controls.getByRole("button", { name: "All (1)" })).toBeVisible();
    expect(controls.getByRole("option", { name: "review" })).toBeVisible();
  });

  it("answers every team filter from the Zero board without a leaderboard GET", async () => {
    window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS.id}?view=leaderboard`);
    onTestFinished(() => window.history.replaceState(null, "", "/"));
    const gets = [vi.spyOn(GROUP_OWNERS.dataset, "summary"), vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard"), vi.spyOn(datasetApi, "fetchDatasetLeaderboard")];
    renderWithZero();
    await waitFor(() => expect(sync.views.some((view) => JSON.stringify(view.query) === JSON.stringify({ rounds: { datasetId: APEX_AGENTS.id } }))).toBe(true));
    const row = zeroCompleted("gpt-5");
    const team = { label: "Builders", launcher: "package", seats: [{ name: "builder-01", role: "builder", labels: { rung: "high" } }] };
    act(() => boardListener()({
      datasetId: APEX_AGENTS.id, published: true, publicRows: true, storedAt: 1_790_000_000_000, taskModes: ["team", "multi_step"],
      taskCount: 4, completeRoundCount: 1, scoresUpdating: false, scoresStale: false, incompleteRows: [],
      completedRows: [{ ...row, publicRow: { ...row.publicRow, competitor_kind: "team", team, step_scores: { review: 0.8 }, workflow_enriched: true } }],
    }, "complete"));
    await screen.findByRole("table", { name: "Benchmark leaderboard" });

    /** Open a shared filter link and report whether the one team row still shows. */
    const shows = async (filter: string) => {
      act(() => {
        window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS.id}?view=leaderboard&${filter}`);
        window.dispatchEvent(new PopStateEvent("popstate"));
      });
      await waitFor(() => expect(screen.queryByText("Loading leaderboard…")).not.toBeInTheDocument());
      return screen.queryByText("No completed rounds match these filters.") === null;
    };
    const seat = (fields: object) => `seat_filter=${encodeURIComponent(JSON.stringify([fields]))}`;
    expect(await shows("kind=team")).toBe(true);
    expect(await shows("kind=single")).toBe(false);
    expect(await shows(seat({ role: ["builder"] }))).toBe(true);
    expect(await shows(seat({ role: ["reviewer"] }))).toBe(false);
    expect(await shows(seat({ labels: { rung: ["high"] } }))).toBe(true);
    expect(await shows(seat({ labels: { rung: ["low"] } }))).toBe(false);
    expect(await shows("step=review&min_score=0.5")).toBe(true);
    expect(await shows("step=review&min_score=0.9")).toBe(false);
    for (const get of gets) expect(get).not.toHaveBeenCalled();
  });

  it("shows a completed Library team's stored rank and roster", async () => {
    renderWithZero();
    await waitFor(() => expect(sync.views.some((view) => JSON.stringify(view.query) === JSON.stringify({ rounds: { datasetId: APEX_AGENTS.id } }))).toBe(true));
    const row = zeroCompleted("gpt-5");
    const team = { label: "Builder and reviewer", launcher: "package", seats: [{ name: "builder-01", role: "builder", reasoning: "high", effective_reasoning: "medium" }] };
    act(() => boardListener()({
      datasetId: APEX_AGENTS.id, published: true, publicRows: true, storedAt: 1_790_000_000_000,
      taskCount: 4, completeRoundCount: 1, scoresUpdating: false, scoresStale: false, incompleteRows: [],
      completedRows: [{ ...row, rank: 7, publicRow: { ...row.publicRow, competitor_kind: "team", team, workflow_enriched: true } }],
    }, "complete"));

    const table = await screen.findByRole("table", { name: "Benchmark leaderboard" });
    expect(within(table).getByRole("columnheader", { name: "Rank" })).toBeVisible();
    expect(within(within(table).getByRole("row", { name: /Builder and reviewer/ })).getByRole("cell", { name: "7" })).toBeVisible();
    fireEvent.click(within(table).getByRole("button", { name: /member.*Builder and reviewer/ }));
    const roster = within(screen.getByRole("table", { name: "Builder and reviewer roster" }));
    expect(roster.getByText("builder-01")).toBeVisible();
    expect(roster.getByRole("cell", { name: /^medium \(planned high\)$/ })).toBeVisible();
  });

  it.each([
    { roles: ["builder", "reviewer", "reviewer", "reviewer"], height: "140px" },
    { roles: ["builder", "lead", "observer", "reviewer", "writer"], height: "180px" },
  ])("fits four Library results plus their group headers ($height)", async ({ roles, height }) => {
    window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS.id}?view=leaderboard&group_by=role`);
    onTestFinished(() => window.history.replaceState(null, "", "/"));
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({ height: 20 } as DOMRect);
    renderWithZero();
    await waitFor(() => expect(sync.views.some((view) => JSON.stringify(view.query) === JSON.stringify({ rounds: { datasetId: APEX_AGENTS.id } }))).toBe(true));
    const rows = roles.map((role, index) => {
      const row = zeroCompleted("gpt-5", index + 1);
      const team = { label: `Team ${index + 1}`, launcher: "package", seats: [{ name: `${role}-01`, role }] };
      return { ...row, rank: index + 1, publicRow: { ...row.publicRow, competitor_kind: "team", team, workflow_enriched: true } };
    });
    act(() => boardListener()({
      datasetId: APEX_AGENTS.id, published: true, publicRows: true, storedAt: 1_790_000_000_000,
      taskCount: 4, completeRoundCount: rows.length, scoresUpdating: false, scoresStale: false, incompleteRows: [], completedRows: rows,
    }, "complete"));

    const table = await screen.findByRole("table", { name: "Benchmark leaderboard" });
    expect(within(table).getByRole("rowheader", { name: "builder · 1 lineup" })).toBeVisible();
    expect(screen.getByRole("region", { name: "Benchmark leaderboard rounds" })).toHaveStyle({ maxHeight: height });
  });

  it("applies Overall automatically when a stored Library leaderboard omits the shared step", async () => {
    window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS.id}?view=leaderboard&step=retired&min_score=0.5`);
    onTestFinished(() => window.history.replaceState(null, "", "/"));
    const rest = vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard");
    renderWithZero();
    await waitFor(() => expect(sync.views.some((view) => JSON.stringify(view.query) === JSON.stringify({ rounds: { datasetId: APEX_AGENTS.id } }))).toBe(true));
    const row = zeroCompleted("gpt-5");
    act(() => boardListener()({
      datasetId: APEX_AGENTS.id, published: true, publicRows: true, storedAt: 1_790_000_000_000,
      taskCount: 4, completeRoundCount: 1, scoresUpdating: false, scoresStale: false, incompleteRows: [],
      completedRows: [{ ...row, publicRow: { ...row.publicRow, competitor_kind: "single", step_scores: { review: 0.8 }, workflow_enriched: true } }],
    }, "complete"));

    expect(screen.getByRole("combobox", { name: "Step" })).toHaveValue("");
    expect(screen.getByRole("cell", { name: "0.800" })).toBeVisible();
    expect(window.location.search).toBe("?view=leaderboard&step=retired&min_score=0.5");
    expect(rest).not.toHaveBeenCalled();
  });

  it("takes an older-stamped Library Zero step list over the previous REST receipt", async () => {
    window.history.replaceState(null, "", `/benchmarks/${APEX_AGENTS.id}?view=leaderboard&step=review&min_score=0.5`);
    onTestFinished(() => window.history.replaceState(null, "", "/"));
    const receipt = 1_800_000_000_000;
    vi.spyOn(Date, "now").mockReturnValue(receipt);
    const rest = settledBoard({ workflows: {
      modes: ["single", "multi_step"], roles: [], label_keys: [], steps: ["review"], counts: { single: 1 },
    } });
    vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(rest);
    vi.spyOn(datasetApi, "fetchDatasetLeaderboard").mockResolvedValue(rest);
    connectTo("offline");
    renderWithZero();
    expect(await screen.findByText("No completed rounds match these filters.")).toBeVisible();
    expect(screen.getByLabelText("Step")).toHaveValue("review");

    await act(async () => { connectTo("connected"); });
    await waitFor(() => expect(sync.views.some((view) => JSON.stringify(view.query) === JSON.stringify({ rounds: { datasetId: APEX_AGENTS.id } }))).toBe(true));
    const row = zeroCompleted("gpt-5");
    act(() => boardListener()({
      datasetId: APEX_AGENTS.id, published: true, publicRows: true, storedAt: receipt - 100,
      taskCount: 4, completeRoundCount: 1, scoresUpdating: false, scoresStale: false, incompleteRows: [],
      completedRows: [{ ...row, publicRow: { ...row.publicRow, competitor_kind: "single", step_scores: { verify: 0.7 }, workflow_enriched: true } }],
    }, "complete"));
    expect(screen.getByLabelText("Step")).toHaveValue("");
    expect(screen.getByRole("cell", { name: "0.800" })).toBeVisible();
  });

  it("clears a dataset workflow scope when the served Zero header is withdrawn", async () => {
    window.history.replaceState(null, "", "/?view=leaderboard");
    vi.spyOn(datasetApi, "fetchAllDatasetLeaderboard").mockResolvedValue(undefined);
    renderWithZero();
    await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ rounds: { datasetId: APEX_AGENTS.id } }))).toBe(true));
    try {
      act(() => boardListener()({ datasetId: APEX_AGENTS.id, published: true, publicRows: true, storedAt: 1_790_000_000_000, taskModes: ["team"],
        taskCount: 12, completeRoundCount: 0, scoresUpdating: false, scoresStale: false, completedRows: [], incompleteRows: [] }, "complete"));
      fireEvent.change(await screen.findByLabelText("Group by"), { target: { value: "role" } });
      expect(window.location.search).toBe("?view=leaderboard&group_by=role");
      act(() => boardListener()(undefined, "complete"));
      expect(await screen.findByText("Leaderboard unavailable.")).toBeInTheDocument();
      expect(window.location.search).toBe("?view=leaderboard");
    } finally { window.history.replaceState(null, "", "/"); }
  });
});
