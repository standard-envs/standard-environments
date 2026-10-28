import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { apiUrl } from "@/data/test-support";
import { AnalyzeBoard } from "./analyze-board";
import { labelFor } from "./board-model";
import stored from "./fixtures/stored-board.json";

// The document the API stored for two models over three tasks (written by test_analyze_board's path).
const BENCHMARK = "c01beb85-f6c3-41d8-969c-cd36a344ef8e";
const GROUP = "00000000-0000-0000-0000-000000000000";
const SOURCE = { kind: "custom", id: BENCHMARK, groupId: GROUP, partitionId: "" } as const;
const [A, B] = stored.configurations;
/** The selection id the page's URL carries for a stored configuration row. */
const row = (c: { id: string }) => `row:${c.id}`;

vi.mock("./echart", () => ({
  /** Charts draw on canvas, which jsdom lacks; the board's own logic is what is tested. */
  EChart: ({ label, built }: { label: string; built: { h: number; opt?: { series?: { data?: unknown[] }[] } } }) =>
    <div role="img" aria-label={label} data-height={built.h} data-rows={built.opt?.series?.[0]?.data?.length} />,
}));

beforeEach(() => { HTMLCanvasElement.prototype.getContext = () => null; });
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.useRealTimers(); });

/** Serve the stored board, recording each request. */
function serve(overrides: Record<string, unknown> = {}, status = 200) {
  const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>(async () => new Response(JSON.stringify(status === 200
    ? { computed_at: "2026-10-23T14:00:00+00:00", scores_updating: false, scores_stale: false, board: stored, judge: null, ...overrides }
    : { detail: "no statistics stored for this group yet" }), { status, headers: { "content-type": "application/json" } }));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

/** Render the board for *selected* rows, up to *limit* in the lineup; returns the select spy. */
function mount(selected: string[], select = vi.fn(), limit = 20) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={selected} select={select} limit={limit} /></QueryClientProvider>);
  return select;
}

it("reads the group's stored board and draws every sector for the lineup it is given", async () => {
  const fetchMock = serve();
  mount([row(A)]);
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(String(fetchMock.mock.calls[0][0])).toBe(apiUrl(`/custom-benchmarks/${BENCHMARK}/analyze?group_id=${GROUP}`));
  const lineup = screen.getByRole("region", { name: "Lineup" });
  expect(lineup.textContent).toContain(labelFor(A));
  expect(lineup.textContent).not.toContain(labelFor(B));
  expect(screen.getByText(/One run group: every chart shows it on its own/)).toBeTruthy();
});

it("reads a public dataset's one stored board from the dataset's own route", async () => {
  const fetchMock = serve();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><AnalyzeBoard source={{ kind: "dataset", id: BENCHMARK }} userId="owner" selected={[row(A)]} select={vi.fn()} limit={20} /></QueryClientProvider>);
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(String(fetchMock.mock.calls[0][0])).toBe(apiUrl(`/datasets/${BENCHMARK}/analyze`));
});

it("names a public board's failed read a dataset request when the server sends no detail", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response("<html>bad gateway</html>", { status: 502 })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><AnalyzeBoard source={{ kind: "dataset", id: BENCHMARK }} userId="owner" selected={[row(A)]} select={vi.fn()} limit={20} /></QueryClientProvider>);
  expect((await screen.findByRole("alert", {}, { timeout: 4000 })).textContent).toBe("Dataset request failed with HTTP 502");
});

it("drops a loaded public board and stops polling when a later read is refused", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const fetchMock = serve({ scores_updating: true });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><AnalyzeBoard source={{ kind: "dataset", id: BENCHMARK }} userId="owner" selected={[row(A)]} select={vi.fn()} limit={20} /></QueryClientProvider>);
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  fetchMock.mockImplementation(async () => new Response(JSON.stringify({ detail: "Trials unavailable" }), { status: 403, headers: { "content-type": "application/json" } }));
  await vi.advanceTimersByTimeAsync(10_000);
  expect((await screen.findByRole("alert")).textContent).toContain("Trials unavailable");
  const refused = fetchMock.mock.calls.length;
  await vi.advanceTimersByTimeAsync(30_000);
  expect(fetchMock.mock.calls.length).toBe(refused);
});

it("hands its actions the lineup's stored run groups, in lineup order, and when they were calculated", async () => {
  serve();
  const actions = vi.fn(() => null);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={[row(B), row(A)]} select={vi.fn()} limit={20} actions={actions} /></QueryClientProvider>);
  await screen.findByRole("region", { name: "Lineup" });
  expect(actions).toHaveBeenLastCalledWith([expect.objectContaining({ id: B.id }), expect.objectContaining({ id: A.id })], "2026-10-23T14:00:00+00:00");
});

it("hands its actions only the first run groups of a longer selection, up to the lineup limit", async () => {
  serve();
  const actions = vi.fn(() => null);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={[row(B), row(A)]} select={vi.fn()} limit={1} actions={actions} /></QueryClientProvider>);
  await screen.findByRole("region", { name: "Lineup" });
  expect(actions).toHaveBeenLastCalledWith([expect.objectContaining({ id: B.id })], expect.any(String));
  expect(screen.getAllByRole("img", { name: "Ranked, with 95% intervals" })).toHaveLength(1);
  // No judge pairing stored, so its pairing charts stay hidden; the group's own length bias stays.
  expect(screen.queryByRole("img", { name: "Two graders, side by side" })).toBeNull();
  expect(screen.getByRole("img", { name: "Length bias" })).toBeTruthy();
});

it("adds and removes run groups through the page's selection, by run group row id", async () => {
  serve();
  const select = mount([row(A)]);
  fireEvent.click(await screen.findByRole("button", { name: "+ Add run group" }));
  fireEvent.click(screen.getByRole("checkbox", { name: labelFor(B) }));
  expect(select).toHaveBeenLastCalledWith([row(A), row(B)]);
  fireEvent.click(screen.getByRole("button", { name: `Remove ${labelFor(A)}` }));
  expect(select).toHaveBeenLastCalledWith([]);
  fireEvent.click(screen.getByRole("button", { name: `Select all ${stored.configurations.length}` }));
  expect(new Set(select.mock.lastCall![0])).toEqual(new Set([row(A), row(B)]));
});

it("colours every run group whether or not a lineup is chosen, and never repaints one for joining it", async () => {
  /** The colour swatch beside run group *c* in the picker. */
  const swatch = (c: (typeof stored.configurations)[number]) => (screen.getByRole("checkbox", { name: labelFor(c) }).closest("tr")!.querySelector("span") as HTMLElement).style.background;
  serve();
  mount([]);
  fireEvent.click(await screen.findByRole("button", { name: "+ Add run group" }));
  const [a, b] = [swatch(A), swatch(B)];
  expect([a, b]).not.toContain("transparent");
  expect(a).not.toBe(b);
  cleanup();
  serve();
  mount([row(B)]);
  fireEvent.click(await screen.findByRole("button", { name: "+ Add run group" }));
  expect([swatch(A), swatch(B)]).toEqual([a, b]);
});

/** The run groups the chart named *title* draws, and which of its All/Lineup chips is pressed. */
function drawn(title: string) {
  const card = screen.getByRole("img", { name: title }).closest("article")!;
  const pressed = within(card).getAllByRole("button").find((b) => ["All", "Lineup"].includes(b.textContent ?? "") && b.getAttribute("aria-pressed") === "true");
  return { rows: Number(within(card).getByRole("img", { name: title }).dataset.rows), pressed: pressed?.textContent };
}

it("draws only the lineup on every chart while it is smaller than the board, and every run group otherwise", async () => {
  serve();
  mount([row(A)]);
  await screen.findByRole("img", { name: "Ranked, with 95% intervals" });
  expect(drawn("Ranked, with 95% intervals")).toEqual({ rows: 1, pressed: "Lineup" });
  expect(drawn("Pass rate at the line")).toEqual({ rows: 1, pressed: "Lineup" });
  cleanup();
  serve();
  mount([row(A), row(B)]);
  await screen.findByRole("img", { name: "Ranked, with 95% intervals" });
  expect(drawn("Ranked, with 95% intervals")).toEqual({ rows: 2, pressed: undefined });
  cleanup();
  serve();
  mount([]);
  await screen.findByRole("img", { name: "Ranked, with 95% intervals" });
  expect(drawn("Ranked, with 95% intervals")).toEqual({ rows: 2, pressed: undefined });
});

it("offers All and Lineup only while they draw different run groups", async () => {
  // An empty or full lineup draws every run group either way, so the switch would change nothing.
  serve();
  mount([]);
  await screen.findByRole("img", { name: "Ranked, with 95% intervals" });
  expect(screen.queryAllByRole("group", { name: "Rows shown" })).toHaveLength(0);
  cleanup();
  serve();
  mount([row(A), row(B)]);
  await screen.findByRole("img", { name: "Ranked, with 95% intervals" });
  expect(screen.queryAllByRole("group", { name: "Rows shown" })).toHaveLength(0);
  cleanup();
  serve();
  mount([row(A)]);
  await screen.findByRole("img", { name: "Ranked, with 95% intervals" });
  expect(screen.getAllByRole("group", { name: "Rows shown" }).length).toBeGreaterThan(0);
});

it("leaves the grader's own time out of the time charts, which measure the agent on the task", async () => {
  // Verifier time stored as the live boards store it: a value per run group and per task.
  const like = stored.configs.find((r) => r.key === "cost_usd")!;
  serve({ board: { ...stored, configs: [...stored.configs, ...stored.configurations.map((c) => ({ ...like, config: c.key, key: "verifier_seconds", value: 40, mean: 40 }))],
    cells: [...stored.cells, ...stored.configurations.flatMap((c) => stored.tasks.map((t) => ({ config: c.key, task: t.name, key: "verifier_seconds", mean: 40, n: 1, lo: 40, hi: 40, sd: null })))] } });
  mount([row(A)]);
  const time = await screen.findByRole("img", { name: "Where the time goes" });
  expect(screen.queryAllByRole("button", { name: "Verifier time" })).toHaveLength(0);
  expect(within(time.closest("article")!).getByText(/Mean time per trial in each phase/).textContent).not.toMatch(/grading/i);
});

it("keeps a chart's own All or Lineup choice when the lineup changes, while the other charts follow it", async () => {
  serve();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The board for *selected* rows, re-rendered in place so each card keeps its state. */
  const board = (selected: string[]) => <QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={selected} select={vi.fn()} limit={20} /></QueryClientProvider>;
  const view = render(board([row(A)]));
  const ranked = (await screen.findByRole("img", { name: "Ranked, with 95% intervals" })).closest("article")!;
  fireEvent.click(within(ranked).getByRole("button", { name: "All" }));
  expect(drawn("Ranked, with 95% intervals")).toEqual({ rows: 2, pressed: "All" });
  expect(drawn("Pass rate at the line")).toEqual({ rows: 1, pressed: "Lineup" });
  view.rerender(board([row(B)]));
  expect(drawn("Ranked, with 95% intervals")).toEqual({ rows: 2, pressed: "All" });
  expect(drawn("Pass rate at the line")).toEqual({ rows: 1, pressed: "Lineup" });
});

it("tells the viewer a click on a run group's mark toggles it, since every mark is coloured", async () => {
  serve();
  mount([row(A)]);
  expect(await screen.findByText(/Click a run group's mark or name in a chart to add it to the lineup or take it out/)).toBeTruthy();
  expect(screen.queryByText(/grey mark/)).toBeNull();
});

it("polls while the group's scores are being recalculated and says so", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const fetchMock = serve({ scores_updating: true });
  mount([row(A)]);
  expect(await screen.findByText(/Scores are being recalculated/)).toBeTruthy();
  const before = fetchMock.mock.calls.length;
  await vi.advanceTimersByTimeAsync(10_000);
  await waitFor(() => expect(fetchMock.mock.calls.length).toBeGreaterThan(before));
});

it("ties each chart's (i) button to the tooltip a screen reader announces", async () => {
  serve();
  mount([row(A)]);
  const [about] = await screen.findAllByRole("button", { name: /^About / });
  const tip = document.getElementById(about.getAttribute("aria-describedby") ?? "");
  expect(tip).toHaveAttribute("role", "tooltip");
});

it("shows the API's reason when the group has no stored statistics", async () => {
  serve({}, 404);
  mount([row(A)]);
  expect((await screen.findByRole("alert")).textContent).toContain("no statistics stored for this group yet");
});

it("tells apart run groups that differ only by provider", async () => {
  const twin = { ...B, model: A.model, effort: A.effort, harness: A.harness, harness_version: A.harness_version, provider: "azure" };
  serve({ board: { ...stored, configurations: [A, twin] } });
  mount([row(A), row(twin)]);
  const lineup = await screen.findByRole("region", { name: "Lineup" });
  expect(lineup.textContent).toContain(`${labelFor(A)} · ${A.harness} · ${A.provider}`);
  expect(lineup.textContent).toContain(`${labelFor(A)} · ${A.harness} · azure`);
});

it("stops adding at the lineup limit", async () => {
  serve();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={[row(A)]} select={vi.fn()} limit={1} /></QueryClientProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "+ Add run group" }));
  expect(screen.getByRole("checkbox", { name: labelFor(B) })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: labelFor(A) })).toBeEnabled();
});

it("says at once when no board is stored, without retrying the refusal", async () => {
  const fetchMock = serve({}, 404);
  // The app's own default, which retries a failed read once.
  const client = new QueryClient({ defaultOptions: { queries: { retry: 1, retryDelay: 0 } } });
  render(<QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={[]} select={vi.fn()} limit={20} /></QueryClientProvider>);
  expect((await screen.findByRole("alert")).textContent).toContain("no statistics stored for this group yet");
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("leaves out a measure picker that has no measure with values, instead of an unnamed chart", async () => {
  // The stored board carries no trace measures (turns, tool calls), as before a trace is read.
  serve();
  mount([row(A)]);
  const behaviour = await screen.findByRole("region", { name: "Behaviour" });
  expect(within(behaviour).queryByText(/^, mean per trial/)).toBeNull();
  expect(within(behaviour).queryByRole("heading", { name: "Ranked" })).toBeNull();
});

it("draws the board for a viewer shown a hidden task, whose org the API leaves out", async () => {
  // As `read_group_stats` aliases a task the viewer cannot see: name replaced, org null.
  const [first, ...rest] = stored.tasks;
  serve({ board: { ...stored, tasks: [{ ...first, org: null, name: "hidden task 1" }, ...rest] } });
  mount([row(A)]);
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("keeps the board on screen while a new score revision is read, but not across groups", async () => {
  const fetchMock = serve();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The board at one score revision of a group, under one shared query client. */
  const board = (revision: number, groupId = GROUP) => <QueryClientProvider client={client}>
    <AnalyzeBoard source={{ ...SOURCE, groupId }} revision={revision} userId="owner" selected={[row(A)]} select={vi.fn()} limit={20} />
  </QueryClientProvider>;
  const { rerender } = render(board(1));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  fetchMock.mockImplementation(() => new Promise(() => {}));
  rerender(board(2));
  expect(screen.getByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  rerender(board(2, "11111111-1111-1111-1111-111111111111"));
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
});

it("keeps the loaded board when one poll fails, and says the refresh failed", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const fetchMock = serve({ scores_updating: true });
  mount([row(A)]);
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  fetchMock.mockImplementation(async () => new Response(JSON.stringify({ detail: "upstream unavailable" }), { status: 503, headers: { "content-type": "application/json" } }));
  await vi.advanceTimersByTimeAsync(10_000);
  expect(await screen.findByText(/Could not refresh/)).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
});

it.each([401, 404])("drops the loaded board and stops polling when a later read is refused (%i)", async (status) => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const fetchMock = serve({ scores_updating: true });
  mount([row(A)]);
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  // As the API answers once the viewer can no longer read a covered trial.
  fetchMock.mockImplementation(async () => new Response(JSON.stringify({ detail: "Trials unavailable" }), { status, headers: { "content-type": "application/json" } }));
  await vi.advanceTimersByTimeAsync(10_000);
  expect((await screen.findByRole("alert")).textContent).toContain("Trials unavailable");
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
  // The refused read keeps the last board's updating flag, which must not keep the poll running.
  const refused = fetchMock.mock.calls.length;
  await vi.advanceTimersByTimeAsync(30_000);
  expect(fetchMock.mock.calls.length).toBe(refused);
});

it("sweeps effort alone in an every-effort preset, leaving out another version of the agent", async () => {
  /** A stored codex configuration of model-a at *version* and *effort*, keyed *key*. */
  const cfg = (key: string, version: string, effort: string) => ({ ...A, id: `sha256:${key}`, key, harness: "codex", harness_version: version, effort });
  serve({ board: { ...stored, configurations: [cfg("c0", "1.0.0", "high"), cfg("c1", "2.0.0", "high"), cfg("c2", "1.0.0", "low")] } });
  const select = mount([]);
  fireEvent.click(await screen.findByRole("button", { name: "+ Add run group" }));
  const [preset, ...more] = screen.getAllByRole("button", { name: /every effort/ });
  expect(more).toHaveLength(0);
  fireEvent.click(preset);
  expect(new Set(select.mock.lastCall![0])).toEqual(new Set(["row:sha256:c0", "row:sha256:c2"]));
});

it("names apart the every-effort presets of two models that shorten alike", async () => {
  /** A stored configuration of *model* at *effort*, keyed *key*. */
  const cfg = (key: string, model: string, effort: string) => ({ ...A, id: `sha256:${key}`, key, model, effort });
  serve({ board: { ...stored, configurations: [cfg("c0", "gpt-4o", "high"), cfg("c1", "gpt-4o", "low"), cfg("c2", "claude-4o", "high"), cfg("c3", "claude-4o", "low")] } });
  mount([]);
  fireEvent.click(await screen.findByRole("button", { name: "+ Add run group" }));
  const names = screen.getAllByRole("button", { name: /every effort/ }).map((b) => b.textContent);
  expect(names).toHaveLength(2);
  expect(new Set(names).size).toBe(2);
});

it("names the harness in each every-effort preset of a model run under two harnesses", async () => {
  /** A stored configuration of model-a under *harness* at *effort*, keyed *key*. */
  const cfg = (key: string, harness: string, effort: string) => ({ ...A, id: `sha256:${key}`, key, harness, effort });
  serve({ board: { ...stored, configurations: [cfg("c0", "codex", "high"), cfg("c1", "codex", "low"), cfg("c2", "claude-code", "high"), cfg("c3", "claude-code", "low")] } });
  mount([]);
  fireEvent.click(await screen.findByRole("button", { name: "+ Add run group" }));
  const names = screen.getAllByRole("button", { name: /every effort/ }).map((b) => b.textContent);
  expect(names).toHaveLength(2);
  expect(new Set(names).size).toBe(2);
});

it("keeps a restored selection longer than the limit to the limit", async () => {
  serve();
  mount([row(A), row(B)], vi.fn(), 1);
  expect(await screen.findByText(/One run group: every chart shows it/)).toBeTruthy();
});

it("draws a measure the registry adds to a group with no board list to edit", async () => {
  // A registry row the board has never named, stored the way `_document` stores every row.
  const extra = { key: "brand_new_count", label: "Brand new count", unit: "count", direction: "neutral" as const, group: "Behaviour", method: "A measure only the registry names.", config_aggregate: "mean" as const };
  const like = stored.configs.find((r) => r.key === "cost_usd")!;
  serve({ board: { ...stored, metrics: [...stored.metrics, extra],
    configs: [...stored.configs, ...stored.configurations.map((c) => ({ ...like, config: c.key, key: extra.key, value: 3, mean: 3 }))],
    cells: [...stored.cells, ...stored.configurations.flatMap((c) => stored.tasks.map((t) => ({ config: c.key, task: t.name, key: extra.key, mean: 3, n: 1, lo: 3, hi: 3, sd: null })))] } });
  mount([row(A)]);
  const behaviour = await screen.findByRole("region", { name: "Behaviour" });
  expect(within(behaviour).getAllByText(/Brand new count, per trial, mean over tasks/).length).toBeGreaterThan(0);
});

it("offers a key the grader named only when some run group was scored on it in two or more tasks", async () => {
  // Rows as `metric_row` stores a reward dimension and a criteria dimension: one item of one task's
  // rubric, and one dimension every task records.
  const row_ = (key: string, label: string) => ({ key, label, unit: "fraction", direction: "higher" as const, group: "Quality", method: `Scored ${label}.`, config_aggregate: "mean" as const });
  const like = stored.configs.find((r) => r.key === "reward")!;
  const scored = (key: string, n: number) => stored.configurations.map((c) => ({ ...like, config: c.key, key, n, value: 0.5, mean: 0.5 }));
  serve({ board: { ...stored,
    metrics: [...stored.metrics, row_("reward:ver_0062c1fb", "ver_0062c1fb"), row_("reward:accuracy", "accuracy"),
      row_("criteria_pass:ver_0062c1fb", "ver_0062c1fb pass rate"), row_("criteria_pass:accuracy", "accuracy pass rate")],
    configs: [...stored.configs, ...scored("reward:ver_0062c1fb", 1), ...scored("reward:accuracy", 3),
      ...scored("criteria_pass:ver_0062c1fb", 1), ...scored("criteria_pass:accuracy", 3)] } });
  mount([row(A)]);
  expect((await screen.findAllByRole("button", { name: "accuracy" })).length).toBeGreaterThan(0);
  expect(screen.getAllByRole("button", { name: "accuracy pass rate" }).length).toBeGreaterThan(0);
  expect(screen.queryAllByRole("button", { name: "ver_0062c1fb" })).toHaveLength(0);
  expect(screen.queryAllByRole("button", { name: "ver_0062c1fb pass rate" })).toHaveLength(0);
});

it("explains a grader-pair card in its (i), since the pair it shows has no description of its own", async () => {
  const [first] = stored.configurations;
  serve({ judge: { pairs: [{ a: "recall", b: "review", configs: [{ config: first.id, a: 0.8, b: 0.7 }], cases: [[0.8, 0.7]], config_level: null, case_level: null }] } });
  mount(stored.configurations.map((c) => c.key));
  const about = await screen.findByRole("button", { name: "About Two graders, side by side" });
  expect(document.getElementById(about.getAttribute("aria-describedby") ?? "")?.textContent).toMatch(/Per run group/);
});

it("names what the missing agreement level needs when only the other one can be estimated", async () => {
  // A pairing spans the benchmark, so its third run group may sit on another board.
  const ids = [...stored.configurations.map((c) => c.id), "sha256:a-row-on-another-board"];
  const level = { n: 3, pearson: 0.9, spearman: 0.8, kendall: 0.7, kendall_p: 0.2, mean_abs_gap: 0.1 };
  serve({ judge: { pairs: [{ a: "recall", b: "review", configs: ids.map((config) => ({ config, a: 0.8, b: 0.7 })),
    cases: [[0.8, 0.7], [0.4, 0.5]], config_level: level, case_level: null }] } });
  mount(stored.configurations.map((c) => c.key));
  expect(await screen.findByText(/Too few to estimate: 2 cases; needs 5/)).toBeInTheDocument();
  // Kendall's τ and its p read as `τ (p = x)`, as every inline p on the board does.
  expect(screen.getByText("0.70 (p = 0.200)")).toBeInTheDocument();
});

it("names the counts and thresholds of a judge criterion too small for either agreement level", async () => {
  const [first] = stored.configurations;
  serve({ judge: { pairs: [{ a: "recall", b: "review", configs: [{ config: first.id, a: 0.8, b: 0.7 }],
    cases: [[0.8, 0.7], [0.4, 0.5]], config_level: null, case_level: null }] } });
  mount(stored.configurations.map((c) => c.key));
  expect(await screen.findByText(/1 run group and 2 cases/)).toBeInTheDocument();
});
