import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { hydrateRoot } from "react-dom/client";
import { renderToString } from "react-dom/server";
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { apiUrl } from "@/data/test-support";
import { analyzeBoardKey, BOARD_MARK, boardSourceKey } from "@/data/analyze-board";
import { viewPartsDigest, wholePartsDigest, type BoardPart } from "@/data/board-parts";
import { DOCS_TARGETS } from "@/lib/docs-targets";
import { DocsProvider, useDocs } from "@/lib/docs-context";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { fallbacks, visitFresh } from "@/test/beacons";
import { appears } from "@/test/events";
import { AnalyzeBoard, useAnalyzeBoardStatus } from "./analyze-board";
import { readTheme } from "./board-theme";
import { SECTORS } from "./board-cards";
import { labelFor } from "./board-model";
import { moved } from "./fixtures/frontier-rows";
import stored from "./fixtures/stored-board.json";
import { rewardMetricBoard } from "./fixtures/reward-metric-board";

// The document the API stored for two models over three tasks (written by the API's board path).
const BENCHMARK = "c01beb85-f6c3-41d8-969c-cd36a344ef8e";
const GROUP = "00000000-0000-0000-0000-000000000000";
const SOURCE = { kind: "custom", id: BENCHMARK, groupId: GROUP, partitionId: "" } as const;
const [A, B] = stored.configurations;
/** The selection id the page's URL carries for a stored configuration row. */
const row = (c: { id: string }) => `row:${c.id}`;

const zero = vi.hoisted(() => ({ parts: undefined as unknown[] | undefined, later: undefined as unknown[] | undefined, shared: undefined as { grant?: unknown; state?: unknown; withdrawn?: boolean } | undefined, sharedReads: [] as boolean[] }));

vi.mock("@/lib/zero-reads", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/zero-reads")>();
  return {
    ...actual,
    /** Override replica parts when a test exercises marked-board notice state. */
    useZeroBoardParts: (id?: string, enabled?: boolean) => {
      const real = actual.useZeroBoardParts(id, enabled ?? true);
      return id && zero.parts ? zero.parts : real;
    },
    /** The same override for the read the page opens a board from. */
    useZeroBoardView: (id?: string, enabled?: boolean) => {
      const real = actual.useZeroBoardView(id, enabled ?? true);
      return id && zero.parts ? zero.parts : real;
    },
    /** Override later parts when a test opens a first-view board. */
    useZeroLaterParts: (source: Parameters<typeof actual.useZeroLaterParts>[0], id?: string, grant?: Parameters<typeof actual.useZeroLaterParts>[2], digest?: string, enabled?: boolean, teamDigest?: string) => {
      const real = actual.useZeroLaterParts(source, id, grant ?? false, digest, enabled ?? false, teamDigest);
      return id && zero.later !== undefined ? zero.later : real;
    },
    /** Answer a custom selection's public/authorized grant reads as the test sets them, recording enablement. */
    useZeroAnalyzeGrant: (source: Parameters<typeof actual.useZeroAnalyzeGrant>[0], enabled: boolean) => {
      const real = actual.useZeroAnalyzeGrant(source, enabled);
      zero.sharedReads.push(enabled);
      return enabled && zero.shared ? zero.shared : real;
    },
  };
});

vi.mock("next/navigation", () => ({
  /** Return empty query params for DocsProvider in tests. */
  useSearchParams: () => new URLSearchParams(window.location.search),
  /** Return a benchmark detail pathname that hosts Analyze docs targets. */
  usePathname: () => `/benchmarks/custom/${BENCHMARK}`,
  /** Stub App Router navigation for DocsProvider tests. */
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}));

vi.mock("./echart", () => ({
  /** Charts draw on canvas, which jsdom lacks; the board's own logic is what is tested. */
  EChart: ({ label, built }: { label: string; built: { h: number; opt?: { series?: { data?: unknown[] }[] } } }) =>
    <div role="img" aria-label={label} data-height={built.h} data-rows={built.opt?.series?.[0]?.data?.length}
      data-values={built.opt?.series?.[0]?.data?.map((d) => (d as { value?: unknown } | null)?.value).join(",")} />,
}));

beforeEach(() => { zero.parts = undefined; zero.later = undefined; zero.shared = undefined; zero.sharedReads = []; localStorage.clear(); HTMLCanvasElement.prototype.getContext = () => null; });
afterEach(() => { zero.parts = undefined; zero.later = undefined; zero.shared = undefined; cleanup(); vi.unstubAllGlobals(); vi.useRealTimers(); vi.restoreAllMocks(); });

/** The status read's fields, which the board read carries too (regrade counts inside the board). */
const STATUS = { board_id: "11111111-1111-4111-8111-111111111111", judge_board_id: null, computed_at: "2026-10-23T14:00:00+00:00",
  scores_updating: false, scores_stale: false, regrades: stored.stats.regrades, replicated: false, building: false };

/** Serve the stored board and its status (one body both reads parse), recording each request. */
function serve(overrides: Record<string, unknown> = {}, status = 200) {
  const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>(async () => new Response(JSON.stringify(status === 200
    ? { ...STATUS, board: stored, judge: null, ...overrides }
    : { detail: "no statistics stored for this group yet" }), { status, headers: { "content-type": "application/json" } }));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

/** The requests *fetchMock* made, by URL. */
const urls = (fetchMock: ReturnType<typeof serve>) => fetchMock.mock.calls.map(([input]) => String(input));

/** Render the board for *selected* rows, up to *limit* in the lineup; returns the select spy. */
function mount(selected: string[], select = vi.fn(), limit = 20, standing?: () => readonly string[]) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={selected} select={select} standing={standing} limit={limit} /></QueryClientProvider>);
  return select;
}

it("reads the group's stored board and draws every sector for the lineup it is given", async () => {
  const fetchMock = serve();
  mount([row(A)]);
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(urls(fetchMock)).toEqual([apiUrl(`/custom-benchmarks/${BENCHMARK}/analyze/status?group_id=${GROUP}&include_pending=true`), apiUrl(`/custom-benchmarks/${BENCHMARK}/analyze?group_id=${GROUP}`)]);
  const lineup = screen.getByRole("region", { name: "Lineup" });
  expect(lineup.textContent).toContain(labelFor(A));
  expect(lineup.textContent).not.toContain(labelFor(B));
  expect(screen.getByText(/One run group: every chart shows it on its own/)).toBeTruthy();
});

it("keys the frontier's dashed line under the chart itself", async () => {
  // c1 cheaper than c0, so the two complete groups form a step the key can name.
  serve({ board: { ...stored, frontier: stored.frontier.map((r) => (r.config === "c1" ? moved(r, { cost: 0.1, cost_frontier: true }) : r)) } });
  mount([row(A), row(B)]);
  const chart = await screen.findByRole("img", { name: "Reward against cost" });
  const key = within(chart.closest("article")!).getByRole("list", { name: "Chart key" });
  expect(key.textContent).toContain("nothing beats on both cost and reward; each step right costs more and scores higher");
});

it("names a run group left out of the cost card under it as not drawn, with the tasks its cost covers", async () => {
  serve({ board: { ...stored, cells: stored.cells.filter((c, i) => c.config !== "c1" || c.key !== "cost_usd" || i === stored.cells.findIndex((x) => x.config === "c1" && x.key === "cost_usd")),
    frontier: stored.frontier.map((r) => (r.config === "c1" ? { ...r, cost_per_tenth: null, points: { ...r.points, cost: null } } : r)) } });
  mount([row(A), row(B)]);
  const card = (await screen.findByRole("heading", { name: /^Reward against cost/ })).closest("article")!;
  expect(within(card).getByText(/tasks\)/).textContent).toBe(`Not drawn: ${labelFor(B)} (1 of 3 tasks).`);
});

it("prints each run group's own figures in the lineup picker, not its frontier points", async () => {
  // They match the leaderboard's; the cards' shared-task figures sit beside "Shared tasks" in a hover.
  serve({ board: { ...stored, frontier: stored.frontier.map((r) => moved(r, {}, { value: 9, reward: 0.99 })) } });
  mount([row(A)]);
  fireEvent.click(await screen.findByRole("button", { name: /Add run group/ }));
  const cells = within(screen.getByRole("checkbox", { name: labelFor(A) }).closest("tr")!).getAllByRole("cell").map((c) => c.textContent);
  expect(cells.slice(-3)).toEqual(["0.60", "$0.25", "60 s"]);
});

it("gives a card with nothing to explain no (i) button", async () => {
  serve();
  mount([row(A)]);
  // The sector gate card names no info key and lists no measure, so it has no help text.
  const heading = await screen.findByRole("heading", { name: /^Sectors/ });
  expect(within(heading).queryByRole("button")).toBeNull();
});

it("spans a phone card's header with its help box, so the box never ends off the screen", async () => {
  serve();
  mount([row(A)]);
  const button = (await screen.findAllByRole("button", { name: /^About / }))[0];
  const box = document.getElementById(button.getAttribute("aria-describedby")!)!;
  /** An element's classes, one by one. */
  const classes = (el: Element) => el.className.split(" ");
  // All three together place the box against the header: the (i)'s own wrapper stops being its containing block.
  expect(classes(box)).toEqual(expect.arrayContaining(["max-sm:inset-x-0", "max-sm:top-full", "max-sm:w-auto"]));
  expect(classes(button.parentElement!)).toContain("max-sm:static");
  expect(classes(button.closest("h3")!.parentElement!.parentElement!)).toContain("max-sm:relative");
});

it("reads a public dataset group's stored board from the dataset's own route", async () => {
  const fetchMock = serve();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><AnalyzeBoard source={{ kind: "dataset", id: BENCHMARK, groupId: "group", partitionId: null }} userId="owner" selected={[row(A)]} select={vi.fn()} limit={20} /></QueryClientProvider>);
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(urls(fetchMock)).toEqual([apiUrl(`/datasets/${BENCHMARK}/analyze/status?group_id=group&include_pending=true`), apiUrl(`/datasets/${BENCHMARK}/analyze?group_id=group`)]);
});

it("names a public board's failed read a dataset request when the server sends no detail", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response("<html>bad gateway</html>", { status: 502 })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><AnalyzeBoard source={{ kind: "dataset", id: BENCHMARK, groupId: "group", partitionId: null }} userId="owner" selected={[row(A)]} select={vi.fn()} limit={20} /></QueryClientProvider>);
  expect((await screen.findByRole("alert", {}, { timeout: 4000 })).textContent).toBe("Dataset request failed with HTTP 502");
});

/** The board under one shared query client, at a score *revision* of a source. */
function boardAt(client: QueryClient, revision: number, source: Parameters<typeof AnalyzeBoard>[0]["source"] = SOURCE) {
  return <QueryClientProvider client={client}>
    <AnalyzeBoard source={source} revision={revision} userId="owner" selected={[row(A)]} select={vi.fn()} limit={20} />
  </QueryClientProvider>;
}

it("drops a loaded public board when a later read is refused, and asks for nothing more", async () => {
  const fetchMock = serve({ scores_updating: true });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const source = { kind: "dataset", id: BENCHMARK, groupId: "group", partitionId: null } as const;
  const { rerender } = render(boardAt(client, 1, source));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  fetchMock.mockImplementation(async () => new Response(JSON.stringify({ detail: "Trials unavailable" }), { status: 403, headers: { "content-type": "application/json" } }));
  rerender(boardAt(client, 2, source));
  expect((await screen.findByRole("alert")).textContent).toContain("Trials unavailable");
  const refused = fetchMock.mock.calls.length;
  await new Promise((resolve) => setTimeout(resolve, 50));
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
  expect(screen.getAllByRole("group", { name: "Rasch ability" })).toHaveLength(1);
  // No judge pairing stored, so its pairing charts stay hidden; opening detailed statistics reveals the group's own judge checks.
  expect(screen.queryByRole("img", { name: "Two graders, side by side" })).toBeNull();
  fireEvent.click(screen.getByText("Show detailed statistics"));
  expect(screen.getByRole("heading", { name: /Not measurable yet/ })).toBeTruthy();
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

/** The chart named *title*, or the figure that stands in for one bar, on the page or in *place*. */
const chartOf = (title: string, place: Pick<typeof screen, "queryByRole" | "getByRole"> = screen) => place.queryByRole("img", { name: title }) ?? place.getByRole("group", { name: title });
/** How many run groups the chart or figure named *title* shows, on the page or in *place*. */
const rowsOf = (title: string, place?: Parameters<typeof chartOf>[1]) => { const chart = chartOf(title, place); return Number(chart.dataset.rows ?? within(chart).getAllByRole("button").length); };
/** The large value of the figure named *title*, on the page or in *place*. */
const figureOf = (title: string, place: Pick<typeof screen, "getByRole"> = screen) => place.getByRole("group", { name: title }).querySelector("dd")!.textContent;

/** The run groups the chart named *title* draws, and which of its All/Lineup chips is pressed. */
function drawn(title: string) {
  const card = chartOf(title).closest("article")!;
  const pressed = within(card).getAllByRole("button").find((b) => ["All", "Lineup"].includes(b.textContent ?? "") && b.getAttribute("aria-pressed") === "true");
  return { rows: rowsOf(title), pressed: pressed?.textContent };
}

it("draws only the lineup on every chart while it is smaller than the board, and every run group otherwise", async () => {
  serve();
  mount([row(A)]);
  await screen.findByRole("group", { name: "Rasch ability" });
  expect(drawn("Rasch ability")).toEqual({ rows: 1, pressed: "Lineup" });
  expect(drawn("Pass rate at the line")).toEqual({ rows: 1, pressed: "Lineup" });
  cleanup();
  serve();
  mount([row(A), row(B)]);
  await screen.findByRole("img", { name: "Rasch ability" });
  expect(drawn("Rasch ability")).toEqual({ rows: 2, pressed: "All" });
  cleanup();
  serve();
  mount([]);
  await screen.findByRole("img", { name: "Rasch ability" });
  expect(drawn("Rasch ability")).toEqual({ rows: 2, pressed: "All" });
});

/** *sector*'s By task card, in the page's fold. */
const taskCard = (sector = "Time and speed") => screen.getByRole("heading", { name: new RegExp(`^${sector} by task`) }).closest("article")!;

it("draws Coverage and By task's chart through their own pickers, the lineup's bars or every run group's under All", async () => {
  /** *config*'s wall time, copied below as the turns measure. It differs by run group because a measure with one value everywhere is not offered, so its card has no chart. */
  const wall =(config: string) => (config === A.key ? 30 : 90);
  const cells = stored.cells.map((c) => (c.key === "wall_seconds" ? { ...c, mean: wall(c.config), lo: wall(c.config), hi: wall(c.config) } : c));
  serve({ board: { ...stored, configs: [...stored.configs, ...stored.configs.filter((r) => r.key === "wall_seconds").map((r) => ({ ...r, key: "turns" }))],
    cells: [...cells, ...cells.filter((c) => c.key === "wall_seconds").map((c) => ({ ...c, key: "turns" }))] } });
  mount([row(A)]);
  const cover = (await screen.findByRole("group", { name: "Share of tasks at or above τ" })).closest("article")!;
  expect(within(cover).getByRole("combobox", { name: "Line τ" })).toBeTruthy();
  expect(drawn("Share of tasks at or above τ")).toEqual({ rows: 1, pressed: "Lineup" });
  fireEvent.click(within(cover).getByRole("button", { name: "All" }));
  expect(drawn("Share of tasks at or above τ")).toEqual({ rows: 2, pressed: "All" });
  for (const sector of ["Time and speed", "Behaviour"]) {
    const byTask = taskCard(sector);
    expect(within(byTask).getByRole("combobox", { name: "Task" })).toBeTruthy();
    expect(rowsOf(`${sector} by task`, within(byTask))).toBe(1);
    fireEvent.click(within(byTask).getByRole("button", { name: "All" }));
    expect(Number(within(byTask).getByRole("img", { name: `${sector} by task` }).dataset.rows), sector).toBe(2);
  }
});

it("redraws pass@k's bars from the pass line its chips pick", async () => {
  const config = stored.stats.config as Record<string, (typeof stored.stats.config)["c0"]>;
  /** *id*'s stored stats rerun twice, with pass@k rate *low* at the line 0.3 and *mid* at 0.5. */
  const reran = (id: string, low: number, mid: number) => ({ ...config[id], k_min: 2, k_max: 2, pass: { ...config[id].pass,
    "0.3": { ...config[id].pass["0.3"], k: 2, pass_at_k: { 1: low, 2: low }, pass_hat_k: { 1: low, 2: low } },
    "0.5": { ...config[id].pass["0.5"], k: 2, pass_at_k: { 1: mid, 2: mid }, pass_hat_k: { 1: mid, 2: mid } } } });
  serve({ board: { ...stored, stats: { ...stored.stats, config: { c0: reran("c0", 0.9, 0.6), c1: reran("c1", 0.8, 0.4) } } } });
  mount([row(A), row(B)]);
  const card = (await screen.findByRole("img", { name: "pass@k and pass^k" })).closest("article")!;
  /** The pass@k bars' values, left to right. */
  const bars = () => within(card).getByRole("img", { name: "pass@k and pass^k" }).getAttribute("data-values");
  expect(bars()).toBe("0.6,0.4");
  fireEvent.click(within(within(card).getByRole("group", { name: "Pass line" })).getByRole("button", { name: "0.3" }));
  expect(bars()).toBe("0.9,0.8");
});

it("keeps the rate and attempts pick when widening an empty Lineup", async () => {
  const c = stored.stats.config.c1;
  const pass = { ...c.pass["0.5"], k: 2, pass_at_k: { 1: 0.5, 2: 0.7 }, pass_hat_k: { 1: 0.5, 2: 0.3 } };
  const c1 = { ...c, k_min: 2, k_max: 2, pass: { ...c.pass, "0.5": pass } };
  serve({ board: { ...stored, stats: { ...stored.stats, config: { ...stored.stats.config, c1 } } } });
  mount([row(A)]);
  const card = within((await screen.findByRole("heading", { name: /^pass@k and pass/ })).closest("article")!);
  fireEvent.click(card.getByRole("button", { name: "Show all" }));
  expect(figureOf("pass@k and pass^k", card)).toBe("0.70");
  fireEvent.click(card.getByRole("button", { name: "pass^k" }));
  fireEvent.click(card.getByRole("button", { name: "Lineup" }));
  fireEvent.click(card.getByRole("button", { name: "Show all" }));
  expect(figureOf("pass@k and pass^k", card)).toBe("0.30");
});

it("keeps a chart's own All or Lineup choice when the lineup changes, while the other charts follow it", async () => {
  serve();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The board for *selected* rows, re-rendered in place so each card keeps its state. */
  const board = (selected: string[]) => <QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={selected} select={vi.fn()} limit={20} /></QueryClientProvider>;
  const view = render(board([row(A)]));
  const ranked = (await screen.findByRole("group", { name: "Rasch ability" })).closest("article")!;
  fireEvent.click(within(ranked).getByRole("button", { name: "All" }));
  expect(drawn("Rasch ability")).toEqual({ rows: 2, pressed: "All" });
  expect(drawn("Pass rate at the line")).toEqual({ rows: 1, pressed: "Lineup" });
  view.rerender(board([row(B)]));
  expect(drawn("Rasch ability")).toEqual({ rows: 2, pressed: "All" });
  expect(drawn("Pass rate at the line")).toEqual({ rows: 1, pressed: "Lineup" });
});

it("says a chart set to Lineup is the exception once the lineup is cleared, since it keeps its own choice", async () => {
  serve();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The board for *selected* rows, re-rendered in place so each card keeps its state. */
  const board = (selected: string[]) => <QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={selected} select={vi.fn()} limit={20} /></QueryClientProvider>;
  const view = render(board([row(A)]));
  const ranked = (await screen.findByRole("group", { name: "Rasch ability" })).closest("article")!;
  fireEvent.click(within(ranked).getByRole("button", { name: "Lineup" }));
  view.rerender(board([]));
  expect(screen.getByText(/No run group chosen: every chart shows every run group, except one set to Lineup\./)).toBeTruthy();
  expect(within(ranked).getByRole("button", { name: "Lineup" }).getAttribute("aria-pressed")).toBe("true");
  expect(drawn("Pass rate at the line")).toEqual({ rows: 2, pressed: "All" });
});

it("tells the viewer a click on a run group's mark toggles it, since every mark is coloured", async () => {
  serve();
  mount([row(A)]);
  expect(await screen.findByText(/Click a run group's mark or name in a chart to add it to the lineup or take it out/)).toBeTruthy();
  expect(screen.queryByText(/grey mark/)).toBeNull();
});

it("sets no status timer while scores are recalculated", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const fetchMock = serve({ scores_updating: true });
  mount([row(A)]);
  expect(await screen.findByText(/Scores are being recalculated/)).toBeTruthy();
  const before = urls(fetchMock).length;
  await vi.advanceTimersByTimeAsync(120_000);
  expect(urls(fetchMock)).toHaveLength(before);
  expect(urls(fetchMock).filter((u) => u.includes("/status"))).toHaveLength(1);
});

/** The rows' own rebuild event reads this viewer's status again at the run's end, so the held notice asks for no reload. */
it("tells a viewer Zero does not serve that a run is in progress, asks for no reload, and sets no timer", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const fetchMock = serve({ scores_updating: true, run_in_progress: true });
  mount([row(A)]);
  const notice = await screen.findByText(/A run is in progress/);
  expect(notice.textContent).toBe("A run is in progress. These statistics are calculated once, when the run finishes.");
  expect(screen.queryByText(/Scores are being recalculated/)).toBeNull();
  const before = urls(fetchMock).length;
  await vi.advanceTimersByTimeAsync(120_000);
  expect(urls(fetchMock)).toHaveLength(before);
});

/** A published benchmark's shared answer is stored after the rebuild's event, with none of its own. */
it.each([
  [{ run_in_progress: true }, "reload when it finishes to see them."],
  [{ scores_updating: true }, "reload to see the new statistics."],
])("still tells a published benchmark's reader over REST to reload while %o", async (flags, advice) => {
  serve(flags);
  zero.shared = { grant: undefined, state: undefined };
  render(sharedBoard(freshClient()));
  expect((await screen.findByText(/A run is in progress|Scores are being recalculated/)).textContent).toContain(advice);
});

it("draws no board for a group still building, and asks REST for none", async () => {
  const fetchMock = serve({ building: true });
  mount([row(A)]);
  expect(await screen.findByText(/Building this board/)).toBeTruthy();
  expect(urls(fetchMock)).toEqual([apiUrl(`/custom-benchmarks/${BENCHMARK}/analyze/status?group_id=${GROUP}&include_pending=true`)]);
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
});

it("puts charts on light paper and keeps the sticky lineup compact", async () => {
  serve();
  mount([row(A), row(B)]);
  const card = (await screen.findByRole("img", { name: "Reward against cost" })).closest("article")!;
  expect(card).toHaveAttribute("data-theme", "light");
  expect(card).toHaveClass("paper", "rounded-xl", "p-5");
  const lineup = screen.getByRole("region", { name: "Lineup" });
  expect(lineup).not.toHaveAttribute("data-theme");
  expect(lineup).toHaveClass("bg-panel", "p-3", "border-b-field-border");
  expect(within(card).getByRole("button", { name: "All" })).toHaveClass("rounded-full");
});

it("reads ink and chart colors from the paper element", () => {
  const { container } = render(<article data-theme="light" className="paper" />);
  const card = container.querySelector("article")!;
  card.style.setProperty("--text", "#121212");
  card.style.setProperty("--chart-1", "#123456");
  card.style.setProperty("--chart-7", "#654321");
  const theme = readTheme(card);
  expect(theme.ink).toBe("#121212");
  expect(theme.chart?.[0]).toBe("#123456");
  expect(theme.chart?.[6]).toBe("#654321");
});

it("dismisses chart help on Escape and outside click and lets the reader reopen it", async () => {
  serve();
  mount([row(A)]);
  const [button] = await screen.findAllByRole("button", { name: /^About / });
  const tip = document.getElementById(button.getAttribute("aria-describedby")!)!;
  fireEvent.focus(button);
  expect(tip).toBeVisible();
  fireEvent.keyDown(button, { key: "Escape" });
  expect(tip).not.toBeVisible();
  fireEvent.click(button);
  expect(tip).toBeVisible();
  fireEvent.click(document.body);
  expect(tip).not.toBeVisible();
  expect(button).toHaveClass("h-6", "w-6");
});

it("dismisses help on an outside touch press even without a click", async () => {
  serve();
  mount([row(A)]);
  const [button] = await screen.findAllByRole("button", { name: /^About / });
  fireEvent.click(button);
  const tip = document.getElementById(button.getAttribute("aria-describedby")!)!;
  fireEvent.pointerDown(tip, { pointerType: "touch" });
  expect(tip).toBeVisible();
  fireEvent.pointerDown(button.closest("article")!, { pointerType: "touch" });
  expect(tip).not.toBeVisible();
});

it("keeps help open when the pointer leaves a focused trigger", async () => {
  serve();
  mount([row(A)]);
  const [button] = await screen.findAllByRole("button", { name: /^About / });
  const tip = document.getElementById(button.getAttribute("aria-describedby")!)!;
  fireEvent.focus(button);
  fireEvent.mouseEnter(button);
  fireEvent.mouseLeave(button);
  expect(tip).toBeVisible();
  fireEvent.blur(button);
  expect(tip).not.toBeVisible();
});

it("keeps help open when clicking inside the explanation until the pointer leaves", async () => {
  const user = userEvent.setup();
  serve();
  mount([row(A)]);
  const [button] = await screen.findAllByRole("button", { name: /^About / });
  const tip = document.getElementById(button.getAttribute("aria-describedby")!)!;
  await user.click(button);
  await user.click(tip);
  expect(tip).toBeVisible();
  await user.unhover(tip);
  expect(tip).not.toBeVisible();
});

it("points keyboard users to the lineup picker and toggles a run group with Space", async () => {
  const user = userEvent.setup();
  serve();
  const select = mount([row(A)]);
  const lineup = within(await screen.findByRole("region", { name: "Lineup" }));
  expect(lineup.getByText(/Add run group.*Space/)).toBeVisible();
  lineup.getByRole("button", { name: "+ Add run group" }).focus();
  await user.keyboard("{Enter}");
  lineup.getByRole("checkbox", { name: labelFor(B) }).focus();
  await user.keyboard(" ");
  expect(select).toHaveBeenCalledWith([row(A), row(B)]);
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
  expect(lineup.textContent).toContain(`${labelFor(A)} · ${A.provider}×`);
  expect(lineup.textContent).toContain(`${labelFor(A)} · azure×`);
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

it.each([401, 404])("drops the loaded board when a later read is refused (%i)", async (status) => {
  const fetchMock = serve({ scores_updating: true });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { rerender } = render(boardAt(client, 1));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  // As the API answers once the viewer can no longer read a covered trial.
  fetchMock.mockImplementation(async () => new Response(JSON.stringify({ detail: "Trials unavailable" }), { status, headers: { "content-type": "application/json" } }));
  rerender(boardAt(client, 2));
  expect((await screen.findByRole("alert")).textContent).toContain("Trials unavailable");
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
});

it("keeps a refusal on screen while a later score revision asks again, until that read answers", async () => {
  const fetchMock = serve({}, 404);
  fetchMock.mockImplementation(async () => new Response(JSON.stringify({ detail: "Trials unavailable" }), { status: 404, headers: { "content-type": "application/json" } }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { rerender } = render(boardAt(client, 1));
  expect((await screen.findByRole("alert")).textContent).toBe("Trials unavailable");
  // As a leaderboard's next REST answer moves the revision while the refused status is asked again.
  fetchMock.mockImplementation(() => new Promise(() => {}));
  rerender(boardAt(client, 2));
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  expect(screen.getByRole("alert").textContent).toBe("Trials unavailable");
  expect(screen.queryByText("Loading stored statistics…")).toBeNull();
});

it("keeps a refused board read on screen while a later score revision asks again, until that read answers", async () => {
  const fetchMock = serve();
  // As the board read answers once access is lost after the status read passed.
  fetchMock.mockImplementation(async (input) => String(input).includes("/status")
    ? new Response(JSON.stringify(STATUS), { status: 200, headers: { "content-type": "application/json" } })
    : new Response(JSON.stringify({ detail: "Trials unavailable" }), { status: 404, headers: { "content-type": "application/json" } }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { rerender } = render(boardAt(client, 1));
  expect((await screen.findByRole("alert")).textContent).toBe("Trials unavailable");
  fetchMock.mockImplementation(() => new Promise(() => {}));
  rerender(boardAt(client, 2));
  await waitFor(() => expect(urls(fetchMock).filter((u) => !u.includes("/status"))).toHaveLength(2));
  expect(screen.getByRole("alert").textContent).toBe("Trials unavailable");
  expect(screen.queryByText("Loading stored statistics…")).toBeNull();
});

it("asks a refused board again when it mounts again, keeping the refusal shown until access returns", async () => {
  const fetchMock = serve({}, 404);
  fetchMock.mockImplementation(async () => new Response(JSON.stringify({ detail: "Trials unavailable" }), { status: 404, headers: { "content-type": "application/json" } }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { unmount } = render(boardAt(client, 1));
  expect((await screen.findByRole("alert")).textContent).toBe("Trials unavailable");
  unmount();
  // As the viewer comes back to Analyze after the owner shared the group's trials.
  let answer: () => void = () => {};
  fetchMock.mockImplementation((input) => new Promise((resolve) => { answer = () => resolve(new Response(JSON.stringify(String(input).includes("/status")
    ? STATUS : { ...STATUS, board: stored, judge: null }), { status: 200, headers: { "content-type": "application/json" } })); }));
  render(boardAt(client, 1));
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  expect(screen.getByRole("alert").textContent).toBe("Trials unavailable");
  expect(screen.queryByText("Loading stored statistics…")).toBeNull();
  answer();
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
  answer();
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
});

it.each(["custom", "dataset"] as const)("hides the %s model setup board on a typed refusal", async (kind) => {
  const source = { kind, id: BENCHMARK, settingsId: GROUP } as const;
  const scope = [...analyzeBoardKey("owner", BENCHMARK), ...boardSourceKey(source)];
  const client = new QueryClient({ defaultOptions: { queries: { retryDelay: 0 } } });
  let readable = true;
  const fetchMock = serve();
  fetchMock.mockImplementation(async (input) => String(input).includes("/status")
    ? Response.json(readable ? STATUS : { kind: "refused", detail: "Trials unavailable" })
    : Response.json({ ...STATUS, board: stored, judge: null }));
  render(<QueryClientProvider client={client}><AnalyzeBoard source={source} userId="owner" selected={[row(A)]} select={vi.fn()} limit={20} /></QueryClientProvider>);
  await appears(() => screen.queryByRole("region", { name: "Lineup" }));
  expect(screen.getByRole("region", { name: "Lineup" })).toBeVisible();

  readable = false;
  const statusReads = urls(fetchMock).filter((url) => url.includes("/status")).length;
  await act(async () => {
    await client.refetchQueries({ queryKey: scope, predicate: (query) => query.queryKey.includes("status") });
  });
  await appears(() => screen.queryByRole("alert"));
  expect(screen.getByRole("alert")).toHaveTextContent("Trials unavailable");
  expect(screen.queryByRole("region", { name: "Lineup" })).toBeNull();
  expect(urls(fetchMock).filter((url) => url.includes("/status"))).toHaveLength(statusReads + 1);

  readable = true;
  await act(async () => { await client.invalidateQueries({ queryKey: scope }); });
  await appears(() => screen.queryByRole("region", { name: "Lineup" }));
  expect(screen.getByRole("region", { name: "Lineup" })).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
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
    // Run groups differ on it: a measure with one value everywhere compares nothing and is not offered.
    configs: [...stored.configs, ...stored.configurations.map((c, i) => ({ ...like, config: c.key, key: extra.key, value: 3 + i, mean: 3 + i }))],
    cells: [...stored.cells, ...stored.configurations.flatMap((c, i) => stored.tasks.map((t) => ({ config: c.key, task: t.name, key: extra.key, mean: 3 + i, n: 1, lo: 3 + i, hi: 3 + i, sd: null })))] } });
  mount([row(A)]);
  const behaviour = await screen.findByRole("region", { name: "Behaviour" });
  const ranked = within(behaviour).getByRole("heading", { name: /^Ranked/ }).closest("article")!;
  const about = within(ranked).getByRole("button", { name: "About Brand new count" });
  expect(document.getElementById(about.getAttribute("aria-describedby") ?? "")?.textContent).toContain("A measure only the registry names.");
});

/** Registry metadata for the measured trial percentile. */
const tokenMetric = (p: number) => ({
  key: `ttft_p${p}_ms`, label: `Time to first token, p${p}`, unit: "milliseconds", direction: "lower", group: "Efficiency and cost",
  method: `The ${p}th percentile of the trial's first-token delays.`, config_aggregate: "median",
});

/** The second group recorded a first token delay on each of its first tasks, optionally alongside the first group; by default on one of three. */
function timedBoard(second = [1470], first: number[] = []) {
  const metric = tokenMetric(50), key = metric.key;
  /** A run group's median delay; an even count here holds one value, so its lower middle is the median. */
  const middle = (delays: number[]) => [...delays].sort((a, b) => a - b)[(delays.length - 1) >> 1];
  const samples = [{ config: B.key, delays: second }, { config: A.key, delays: first }].filter(({ delays }) => delays.length);
  return { ...stored, configurations: [{ ...A, model: "Astra" }, { ...B, model: "Solar" }],
    metrics: [...stored.metrics, metric],
    configs: [...stored.configs, ...samples.map(({ config, delays }) => ({ key, config, value: middle(delays), median: middle(delays),
      mean: delays.reduce((s, x) => s + x, 0) / delays.length, n: delays.length, attempts: delays.length,
      lo: Math.min(...delays), hi: Math.max(...delays), q1: middle(delays), q3: middle(delays), sd: null, ci_low: null, ci_high: null }))],
    cells: [...stored.cells, ...samples.flatMap(({ config, delays }) => delays.map((x, i) => ({ key, config, task: stored.tasks[i].task, mean: x, lo: x, hi: x, n: 1, sd: null })))] };
}

/** The middle task is 400 ms at p50 and 1400 ms at p90. The means across tasks are 500 and 1500 ms. */
function firstTokenBoard() {
  const samples = [{ key: "ttft_p50_ms", offset: 0 }, { key: "ttft_p90_ms", offset: 1000 }];
  return { ...stored,
    metrics: [...stored.metrics, tokenMetric(50), tokenMetric(90)],
    configs: [...stored.configs, ...samples.map(({ key, offset }) => ({
      key, config: B.key, value: 400 + offset, median: 400 + offset, mean: 500 + offset, n: 3, attempts: 3,
      lo: 100 + offset, hi: 1000 + offset, q1: 250 + offset, q3: 700 + offset, sd: Math.sqrt(210000), ci_low: null, ci_high: null,
    }))],
    cells: [...stored.cells, ...samples.flatMap(({ key, offset }) => [100, 400, 1000].map((x, i) => ({
      key, config: B.key, task: stored.tasks[i].task, mean: x + offset, lo: x + offset, hi: x + offset, n: 1, sd: null,
    })))],
  };
}

const CONFIGURATION = "Time to first token by configuration";
/** Find the configuration card without matching the task view's percentile controls. */
const configurationCard = () => within(screen.getByRole("heading", { name: /^Time to first token by configuration/ }).closest("article")!);

it("shows first-token configuration medians independently of the filtered task, lineup and reads", async () => {
  const requests = serve({ board: firstTokenBoard() });
  const select = mount([row(A)]);
  await screen.findByRole("region", { name: "Time and speed" });
  const task = within(taskCard());
  fireEvent.click(task.getByRole("button", { name: "Time to first token, p50" }));
  fireEvent.change(task.getByRole("searchbox"), { target: { value: "9b9285" } });
  const config = configurationCard();
  expect(config.getByText(/outside (?:the|your) lineup/i)).toBeVisible();
  fireEvent.click(config.getByRole("button", { name: "Show all" }));
  expect(figureOf(CONFIGURATION, config)).toBe("400 ms");
  fireEvent.click(config.getByRole("button", { name: "Time to first token, p90" }));
  expect(figureOf(CONFIGURATION, config)).toBe("1.40 s");
  expect(task.getByRole("button", { name: "Lineup" })).toHaveAttribute("aria-pressed", "true");
  expect(task.getByRole("searchbox")).toHaveValue("9b9285");
  fireEvent.click(task.getByRole("button", { name: "Show all" }));
  expect(figureOf("Time and speed by task", task)).toBe("100 ms");
  fireEvent.click(config.getByRole("button", { name: "Lineup" }));
  expect(config.getByRole("button", { name: "Show all" })).toBeVisible();
  expect(figureOf("Time and speed by task", task)).toBe("100 ms");
  expect(select).not.toHaveBeenCalled();
  expect(urls(requests)).toEqual([apiUrl(`/custom-benchmarks/${BENCHMARK}/analyze/status?group_id=${GROUP}&include_pending=true`), apiUrl(`/custom-benchmarks/${BENCHMARK}/analyze?group_id=${GROUP}`)]);
});

it.each([
  ["custom", true], ["dataset", true], ["dataset", false],
] as const)("keeps a single first-token configuration with a measured zero on %s (model groups %s)", async (kind, model) => {
  const board = timedBoard([0, 0, 5]);
  serve({ board: model ? { ...board, group: MODEL_BOARD.group, configurations: MODEL_BOARD.configurations }
    : { ...board, group: { ...board.group, kind: "public" } } });
  const source = { kind, id: BENCHMARK, ...(model ? { settingsId: "setup" } : { groupId: GROUP, partitionId: null }) };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><AnalyzeBoard source={source} userId="owner" selected={[]} select={vi.fn()} limit={20} /></QueryClientProvider>);
  await screen.findByRole("region", { name: "Time and speed" });
  const card = configurationCard();
  expect(card.getByRole("button", { name: "Time to first token, p50" })).toHaveAttribute("aria-pressed", "true");
  expect(figureOf(CONFIGURATION, card)).toBe("0 ms");
  fireEvent.click(card.getByRole("button", { name: "Lineup" }));
  expect(card.queryByRole("group", { name: CONFIGURATION })).toBeNull();
  fireEvent.click(card.getByRole("button", { name: "Show all" }));
  expect(figureOf(CONFIGURATION, card)).toBe("0 ms");
});

it("ranks first-token configurations fastest first, including zero", async () => {
  serve({ board: timedBoard([0, 0, 5], [875, 875]) });
  mount([]);
  await screen.findByRole("region", { name: "Time and speed" });
  expect(configurationCard().getByRole("img")).toHaveAttribute("data-values", "0,875");
});

it("lists the flat first-token configuration value with its unit instead of ranking identical cells", async () => {
  serve({ board: timedBoard([875, 875], [875, 875]) });
  mount([]);
  await screen.findByRole("region", { name: "Time and speed" });
  const card = configurationCard();
  expect(card.queryByRole("img")).toBeNull();
  expect(card.queryByRole("button")).toBeNull();
  fireEvent.click(card.getByText(/no difference between the run groups drawn, once rounded/));
  expect(card.getByText(/Time to first token, p50 \(875 ms\)/)).toBeVisible();
});

it("keeps a single selectable first-token configuration measure beside a flat percentile", async () => {
  const board = firstTokenBoard();
  serve({ board: { ...board,
    cells: board.cells.map((c) => c.key === "ttft_p50_ms" ? { ...c, mean: 400, lo: 400, hi: 400 } : c),
    configs: board.configs.map((r) => r.key === "ttft_p50_ms" ? { ...r, mean: 400, lo: 400, hi: 400, q1: 400, q3: 400, sd: 0 } : r),
  } });
  mount([]);
  await screen.findByRole("region", { name: "Time and speed" });
  const card = configurationCard();
  expect(card.queryByRole("button", { name: "Time to first token, p50" })).toBeNull();
  expect(card.getByRole("button", { name: "Time to first token, p90" })).toHaveAttribute("aria-pressed", "true");
  expect(figureOf(CONFIGURATION, card)).toBe("1.40 s");
});

it("offers no first-token percentile recorded on under half of a run group's scored tasks, and lists it with its count", async () => {
  const board = firstTokenBoard(), one = board.cells.find((c) => c.key === "ttft_p50_ms");
  serve({ board: { ...board, cells: board.cells.filter((c) => c.key !== "ttft_p50_ms" || c === one),
    configs: board.configs.map((r) => r.key === "ttft_p50_ms" ? { ...r, n: 1, attempts: 1 } : r) } });
  mount([]);
  await screen.findByRole("region", { name: "Time and speed" });
  const card = configurationCard();
  expect(card.queryByRole("button", { name: "Time to first token, p50" })).toBeNull();
  expect(figureOf(CONFIGURATION, card)).toBe("1.40 s");
  fireEvent.click(card.getByText(/recorded on under half of the tasks/));
  expect(card.getByText(/Time to first token, p50 \(1 of 3 tasks\)/)).toBeVisible();
});

it("omits the first-token configuration card when only the registry names the measures", async () => {
  serve({ board: { ...stored, metrics: [...stored.metrics, tokenMetric(50), tokenMetric(90)] } });
  mount([]);
  await screen.findByRole("region", { name: "Time and speed" });
  expect(screen.queryByRole("heading", { name: /^Time to first token by configuration/ })).toBeNull();
});

/** Open Time and speed's task comparison at the first token delay. */
async function firstToken() {
  fireEvent.click(await screen.findByText("Show detailed statistics"));
  const card = within(taskCard());
  expect(card.getByRole("button", { name: "About Time to first token, p50" })).toBeVisible();
  return card;
}

it("offers measured groups outside the lineup in Chart and Table without changing picks or fetching", async () => {
  const requests = serve({ board: timedBoard() });
  const select = mount([row(A)]);
  const card = await firstToken();
  const before = urls(requests);
  expect(card.getByText(/outside (?:the|your) lineup/i)).toBeVisible();
  fireEvent.click(card.getByRole("button", { name: "Show all" }));
  expect(figureOf("Time and speed by task", card)).toBe("1.47 s");
  expect(card.getByRole("button", { name: "All" })).toHaveAttribute("aria-pressed", "true");
  expect(card.queryByRole("button", { name: "Show all" })).toBeNull();
  fireEvent.click(card.getByRole("button", { name: "Lineup" }));
  fireEvent.click(card.getByRole("button", { name: "Table" }));
  expect(card.queryByRole("table")).toBeNull();
  fireEvent.click(card.getByRole("button", { name: "Show all" }));
  expect(card.getByRole("columnheader", { name: /Solar/ })).toBeVisible();
  expect(card.getByText("1.47 s")).toBeVisible();
  expect(drawn("Rasch ability").pressed).toBe("Lineup");
  expect(select).not.toHaveBeenCalled();
  expect(urls(requests)).toEqual(before);
});

it("keeps an explicitly empty Lineup empty in both task views on a dataset", async () => {
  serve({ board: timedBoard() });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><AnalyzeBoard source={{ kind: "dataset", id: BENCHMARK, groupId: "group", partitionId: null }} userId="owner" selected={[]} select={vi.fn()} limit={20} /></QueryClientProvider>);
  const card = await firstToken();
  expect(figureOf("Time and speed by task", card)).toBe("1.47 s");
  fireEvent.click(card.getByRole("button", { name: "Lineup" }));
  for (const view of ["Chart", "Table"]) {
    fireEvent.click(card.getByRole("button", { name: view }));
    expect(card.queryByRole("img")).toBeNull();
    expect(card.queryByRole("group", { name: "Time and speed by task" })).toBeNull();
    expect(card.queryByRole("table")).toBeNull();
    expect.soft(card.queryByText(/Add a run group/), view).toBeNull();
    expect.soft(card.queryByText(/Your lineup is empty/), view).toBeVisible();
    expect(card.getByRole("button", { name: "Show all" })).toBeVisible();
  }
  fireEvent.click(card.getByRole("button", { name: "Show all" }));
  expect(card.getByText("1.47 s")).toBeVisible();
});

it("keeps an explicitly empty Lineup empty in Tools called and checks the chosen kind", async () => {
  serve({ board: { ...stored, tool_names: [{ config: B.key, kind: "tool", name: "read_file", class: "read", calls: 1, traced: 3, trials: 1, per_trial: 1 }] } });
  mount([]);
  fireEvent.click(await screen.findByText("Show detailed statistics"));
  const card = within(screen.getByRole("heading", { name: /^Tools called/ }).closest("article")!);
  fireEvent.click(card.getByRole("button", { name: "Lineup" }));
  expect(card.queryByText("read_file")).toBeNull();
  expect.soft(card.queryByText(/Add a run group/)).toBeNull();
  expect.soft(card.queryByText(/Your lineup is empty/)).toBeVisible();
  fireEvent.click(card.getByRole("button", { name: "MCP servers" }));
  expect(card.getByText(/Add a run group/)).toBeVisible();
  expect(card.queryByRole("button", { name: "Show all" })).toBeNull();
  fireEvent.click(card.getByRole("button", { name: "Tools" }));
  fireEvent.click(card.getByRole("button", { name: "Show all" }));
  expect(card.getByText("read_file")).toBeVisible();
});

it("offers measured groups for an assessed zero rate outside the model lineup", async () => {
  const assessed = { invented: 0, assessed: 1, unknown: 0, rate: 0 };
  serve({ board: MODEL_BOARD, invented_claims: { configs: [{ ...assessed, config: B.key }, { config: A.key, invented: 0, assessed: 0, unknown: 1, rate: null }],
    total: { ...assessed, unknown: 1 } } });
  mount([`group:${A.key}`]);
  const card = within((await screen.findByRole("heading", { name: /^Model-judged/ })).closest("article")!);
  fireEvent.click(card.getByRole("button", { name: "Show all" }));
  expect(figureOf("Model-judged hallucination (invented-claim) rate", card)).toBe("0%");
  expect(card.queryByRole("button", { name: "Show all" })).toBeNull();
});

/** The stored board as RandomBench stored it on 2026-12-22: both groups scored on 362 tasks, with *rows* measured on too few. */
const thinBoard = (rows: { key: string; config: string; n: number }[]) => ({ ...stored,
  configurations: stored.configurations.map((c) => ({ ...c, tasks: 362, task_count: 362 })),
  configs: [...stored.configs.map((r) => ({ ...r, n: 362, attempts: 362 })), ...rows.map(({ key, config, n }, i) => ({ key, config, n, attempts: n,
    value: i + 1, mean: i + 1, median: i + 1, lo: 0, hi: 9, q1: 1, q3: 8, sd: 1, ci_low: null, ci_high: null }))] });

it("hides the precision card when each of its dimensions was measured on 3 of 362 scored tasks", async () => {
  serve({ board: thinBoard([{ key: "reward:precision", config: A.key, n: 3 }, { key: "reward:recall", config: B.key, n: 3 }]) });
  mount([]);
  await screen.findByRole("region", { name: "Outcome and quality" });
  expect(screen.queryByRole("heading", { name: /^Agent precision, recall and F1/ })).toBeNull();
});

it("names on Ranked a measure left out as too thin with its best count, and a lineup group with no bar with its own", async () => {
  serve({ board: thinBoard([{ key: "turns", config: A.key, n: 362 }, { key: "turns", config: B.key, n: 57 },
    { key: "read_edit_ratio", config: A.key, n: 10 }, { key: "read_edit_ratio", config: B.key, n: 4 }]) });
  mount([row(A), row(B)]);
  const card = within(within(await screen.findByRole("region", { name: "Behaviour" })).getByRole("heading", { name: /^Ranked/ }).closest("article")!);
  expect(figureOf("Ranked", card)).toBe("1.0");
  expect(card.getByText(/^No value here for:.*\(57 of 362 tasks\)\.$/)).toBeVisible();
  expect(card.queryByRole("button", { name: "Read:edit ratio" })).toBeNull();
  fireEvent.click(card.getByText("1 measure not offered: recorded on under half of the tasks"));
  expect(card.getByText("Read:edit ratio (10 of 362 tasks).")).toBeVisible();
});

it("shows native agent measures by selected metric, not a missing or derived quantity", async () => {
  serve({ board: rewardMetricBoard() });
  mount([row(A)]);
  const card = within((await screen.findByRole("heading", { name: /^Agent precision, recall and F1/ })).closest("article")!);
  expect(card.queryByRole("button", { name: "findings" })).toBeNull();
  expect(card.queryByRole("button", { name: "validator/recall" })).toBeNull();
  expect(card.getByRole("button", { name: "Show all" })).toBeVisible();
  fireEvent.click(card.getByRole("button", { name: "All" }));
  expect(figureOf("Agent precision, recall and F1", card)).toBe("0.80");
  fireEvent.click(card.getByRole("button", { name: "recall" }));
  expect(card.getByRole("img", { name: "Agent precision, recall and F1" }).dataset.values).toBe("0.75,0");
  fireEvent.click(card.getByRole("button", { name: "Lineup" }));
  expect(figureOf("Agent precision, recall and F1", card)).toBe("0.00");
  expect(card.queryByRole("button", { name: "Show all" })).toBeNull();
  fireEvent.click(card.getByRole("button", { name: "All" }));
  fireEvent.click(card.getByRole("button", { name: "f1" }));
  expect(card.getByRole("img", { name: "Agent precision, recall and F1" }).dataset.values).toBe("0.5,0.5");
});

it("names the sole stored agent metric on its chip", async () => {
  serve({ board: rewardMetricBoard(["recall", "findings"]) });
  mount([]);
  const chart = await screen.findByRole("img", { name: "Agent precision, recall and F1" });
  const card = within(chart.closest("article")!);
  expect(card.getByRole("button", { name: "recall" })).toHaveAttribute("aria-pressed", "true");
  expect(card.queryByRole("button", { name: "precision" })).toBeNull();
  expect(card.queryByRole("button", { name: "f1" })).toBeNull();
});

it("omits the agent metrics card when the board has no qualifying native measure", async () => {
  serve({ board: rewardMetricBoard(["findings", "validator/recall"]) });
  mount([]);
  await screen.findByRole("heading", { name: "Outcome and quality" });
  expect(screen.queryByRole("heading", { name: /^Agent precision, recall and F1/ })).toBeNull();
});

/** The viewer's invented-claim counts as the status read returns them: run group A assessed, B never. */
const CLAIMS = { configs: [{ config: A.key, invented: 1, assessed: 4, unknown: 2, rate: 0.25 }, { config: B.key, invented: 0, assessed: 0, unknown: 3, rate: null }],
  total: { invented: 1, assessed: 4, unknown: 5, rate: 0.25 } };

it("keeps two bars fitted without narrowing their missing-value caption", async () => {
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(800);
  const C = { ...B, key: "c2", id: "c2", model: "third/model" };
  serve({ board: { ...stored, configurations: [...stored.configurations, C] },
    invented_claims: { ...CLAIMS, configs: [CLAIMS.configs[0], { ...CLAIMS.configs[0], config: B.key }, { ...CLAIMS.configs[1], config: C.key }] } });
  mount([row(A), row(B), row(C)]);
  const chart = await screen.findByRole("img", { name: "Model-judged hallucination (invented-claim) rate" });
  const caption = within(chart.closest("article")!).getByText(/^No value here for:/);
  const frame = chart.parentElement!;
  expect(frame.style.width).toBe("144px");
  expect(frame).not.toContainElement(caption);
  expect(caption.parentElement).toHaveAttribute("data-bars-row");
});

it("draws each run group's invented-claim rate from the viewer's status, its totals under (i)", async () => {
  // Only the status carries the counts: the stored board's stats hold none, as for every viewer-only stat.
  serve({ invented_claims: CLAIMS });
  mount([row(A), row(B)]);
  const card = within((await screen.findByRole("heading", { name: /^Model-judged hallucination/ })).closest("article")!);
  expect(figureOf("Model-judged hallucination (invented-claim) rate", card)).toBe("25%");
  expect(card.getByText(/^No value here for:/)).toBeTruthy();
  const about = card.getByRole("button", { name: "About Model-judged hallucination (invented-claim) rate" });
  const tip = document.getElementById(about.getAttribute("aria-describedby") ?? "")?.textContent;
  expect(tip).toContain("1 of 4 assessed attempts on this board; 5 scored attempts without a usable assessment.");
  // ADR-0034 asks for the analyzed-attempts-only label; UI rule 2 bars any caveat nobody asked for.
  expect(tip).toContain("not a rate over all agent trials");
  expect(tip).not.toMatch(/failures/);
});

it("leaves the invented-claim card out until a report the viewer can read has assessed an attempt", async () => {
  serve({ invented_claims: { configs: [], total: { invented: 0, assessed: 0, unknown: 3, rate: null } } });
  mount([row(A)]);
  await screen.findByRole("heading", { name: "Outcome and quality" });
  expect(screen.queryByRole("heading", { name: /^Model-judged hallucination/ })).toBeNull();
});

/** The board with a third run group, and *key* at *figures*, one per run group, on every task. */
function threeGroups(rows: Record<string, number[]>, metrics: unknown[] = []) {
  const C = { ...B, id: "sha256:third", key: "c2", model: "model-c" }, groups = [A, B, C];
  const like = stored.configs.find((r) => r.key === "cost_usd")!;
  /** Every figure as its measure, its run group and itself. */
  const figures = Object.entries(rows).flatMap(([key, xs]) => xs.map((x, i) => ({ key, config: groups[i].key, x })));
  serve({ board: { ...stored, configurations: groups, metrics: [...stored.metrics, ...metrics],
    configs: [...stored.configs, ...figures.map(({ key, config, x }) => ({ ...like, key, config, value: x, mean: x, median: x }))],
    cells: [...stored.cells, ...figures.flatMap(({ key, config, x }) => stored.tasks.map((t) => ({ config, task: t.task, key, mean: x, n: 1, lo: x, hi: x, sd: null })))] } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The page with the first *n* run groups in its lineup. */
  const page = (n: number) => <QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={groups.slice(0, n).map((c) => row(c))} select={vi.fn()} limit={20} /></QueryClientProvider>;
  const { rerender } = render(page(3));
  return (n: number) => rerender(page(n));
}

it("lists a picked measure while the lineup's bars read the same, shows the first one offered, and returns to the pick", async () => {
  const narrow = threeGroups({ turns: [5, 9, 12], skill_calls: [0, 0, 3] });
  const section = await screen.findByRole("region", { name: "Behaviour" });
  fireEvent.click(screen.getByText("Show detailed statistics"));
  for (const [title, article] of [["Ranked", within(section).getByRole("heading", { name: /^Ranked/ }).closest("article")!], ["Behaviour by task", taskCard("Behaviour")]] as const) {
    const card = within(article);
    fireEvent.click(card.getByRole("button", { name: "Skill calls" }));
    expect(card.getByRole("img", { name: title }).dataset.values).toBe("3,0,0");
    narrow(2);
    expect(card.queryByRole("button", { name: "Skill calls" })).toBeNull();
    expect(card.getByRole("img", { name: title }).dataset.values).toBe("9,5");
    fireEvent.click(card.getByText("1 measure not offered: no difference between the run groups drawn, once rounded"));
    expect(card.getByText(/^Skill calls \(0\.00\)/)).toBeVisible();
    narrow(3);
    expect(card.getByRole("button", { name: "Skill calls" })).toHaveAttribute("aria-pressed", "true");
    expect(card.getByRole("img", { name: title }).dataset.values).toBe("3,0,0");
  }
});

it("keeps All and Lineup on a card the lineup leaves with no measure, so All draws it again", async () => {
  const narrow = threeGroups({ ttft_p50_ms: [875, 875, 100] }, [tokenMetric(50)]);
  await screen.findByRole("region", { name: "Time and speed" });
  narrow(2);
  expect(configurationCard().queryByRole("img")).toBeNull();
  expect(configurationCard().getByRole("button", { name: "Lineup" })).toHaveAttribute("aria-pressed", "true");
  fireEvent.click(configurationCard().getByRole("button", { name: "All" }));
  expect(configurationCard().getByRole("img").dataset.values).toBe("100,875,875");
});

it("keeps a card whose every measure holds one value, naming them instead of dropping the card", async () => {
  // The stored board's agent failure rate is 0 on every task for both run groups, and it is Failure signals' only measure.
  serve();
  mount(stored.configurations.map((c) => row(c)));
  const section = await screen.findByRole("region", { name: "Consistency and reruns" });
  expect(within(section).getByText("Failure signals")).toBeTruthy();
  // A long list (110 grader dimensions on Writing Output Bench) opens from its count.
  const count = within(section).getByText("1 measure not offered: no difference between the run groups drawn, once rounded");
  expect(count.tagName).toBe("SUMMARY");
  expect(count.closest("details")!.textContent).toContain("Agent failure rate (0%)");
});

it("spans the row with a wide card whose every measure holds one value, as when it draws a chart", async () => {
  const flat = { key: "flat_count", label: "Flat count", unit: "count", direction: "neutral" as const, group: "Behaviour", method: "One value everywhere.", config_aggregate: "mean" as const };
  const like = stored.configs.find((r) => r.key === "cost_usd")!;
  serve({ board: { ...stored, metrics: [...stored.metrics.filter((r) => r.group !== "Behaviour"), flat],
    configs: [...stored.configs, ...stored.configurations.map((c) => ({ ...like, config: c.key, key: flat.key, value: 3, mean: 3 }))],
    cells: [...stored.cells, ...stored.configurations.flatMap((c) => stored.tasks.map((t) => ({ config: c.key, task: t.task, key: flat.key, mean: 3, n: 1, lo: 3, hi: 3, sd: null })))] } });
  mount([row(A)]);
  const behaviour = await screen.findByRole("region", { name: "Behaviour" });
  /** *el*, a card that draws no chart here. */
  const bare = (el: Element) => { expect(within(el as HTMLElement).queryByRole("img")).toBeNull(); return el; };
  expect(bare(within(behaviour).getByRole("heading", { name: /^Ranked/ }).closest("article")!)).toHaveClass("xl:col-span-2");
  expect(bare(taskCard("Behaviour"))).toHaveClass("xl:col-span-2");
  // Failure signals' one measure holds one value too, and that card is half a row wide.
  expect(bare(screen.getByRole("heading", { name: /^Failure signals/ }).closest("article")!)).not.toHaveClass("xl:col-span-2");
});

it("explains a grader-pair card in its (i), since the pair it shows has no description of its own", async () => {
  const [first] = stored.configurations;
  serve({ judge: { pairs: [{ a: "recall", b: "review", configs: [{ config: first.id, a: 0.8, b: 0.7 }], cases: [[0.8, 0.7]], config_level: null, case_level: null }] } });
  mount(stored.configurations.map((c) => c.key));
  fireEvent.click(await screen.findByText("Show detailed statistics"));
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
  fireEvent.click(await screen.findByText("Show detailed statistics"));
  expect(await screen.findByText(/Too few to estimate: 2 cases; needs 5/)).toBeInTheDocument();
  // Kendall's τ and its p read as `τ (p = x)`, as every inline p on the board does.
  expect(screen.getByText("0.70 (p = 0.200)")).toBeInTheDocument();
});

it("names the counts and thresholds of a judge criterion too small for either agreement level", async () => {
  const [first] = stored.configurations;
  serve({ judge: { pairs: [{ a: "recall", b: "review", configs: [{ config: first.id, a: 0.8, b: 0.7 }],
    cases: [[0.8, 0.7], [0.4, 0.5]], config_level: null, case_level: null }] } });
  mount(stored.configurations.map((c) => c.key));
  fireEvent.click(await screen.findByText("Show detailed statistics"));
  expect(await screen.findByText(/1 run group and 2 cases/)).toBeInTheDocument();
});

it("keeps truthful legacy model board wording without full_rounds, and uses complete wording with full_rounds", async () => {
  // Legacy model board without full_rounds still has complete=false, compared=true.
  serve({ board: { ...stored, group: { ...stored.group, kind: "model" }, configurations: stored.configurations.map((c, i) => ({ ...c, name: `Model group ${i + 1}`, complete: false, compared: true })) } });
  mount([row(A)]);
  fireEvent.click(await screen.findByText("Show detailed statistics"));
  expect(await screen.findByText("Needs three or more model groups with attempts sharing two or more tasks.")).toBeTruthy();
  cleanup();

  // New full_rounds model board uses complete model groups wording.
  serve({ board: { ...stored, full_rounds: true, group: { ...stored.group, kind: "model" }, configurations: stored.configurations.map((c, i) => ({ ...c, name: `Model group ${i + 1}`, complete: true, compared: true })) } });
  mount([row(A)]);
  fireEvent.click(await screen.findByText("Show detailed statistics"));
  expect(await screen.findByText("Needs three or more complete model groups sharing two or more tasks.")).toBeTruthy();
  cleanup();

  serve();
  mount([row(A)]);
  fireEvent.click(await screen.findByText("Show detailed statistics"));
  expect(await screen.findByText("Needs three or more run groups sharing two or more tasks.")).toBeTruthy();
  expect(screen.queryByText(/complete model groups?|model groups? with attempts/)).toBeNull();
});

it("keeps All compared preset on legacy model boards (with and without d.compared) and All complete on full_rounds boards", async () => {
  const every = stored.configurations.map((c) => `group:${c.key}`);
  const legacyModelConfigs = stored.configurations.map((c, i) => ({ ...c, name: `Model group ${i + 1}`, complete: false, compared: true }));

  // Legacy model board without d.compared keeps All compared (N) selecting both partial groups.
  serve({ board: { ...stored, group: { ...stored.group, kind: "model" }, configurations: legacyModelConfigs } });
  const selectLegacy = mount([]);
  fireEvent.click(await screen.findByRole("button", { name: "+ Add model group" }));
  fireEvent.click(screen.getByRole("button", { name: `All compared (${every.length})` }));
  expect(new Set(selectLegacy.mock.lastCall![0])).toEqual(new Set(every));
  cleanup();

  // Legacy model board with explicit d.compared also keeps All compared (N).
  serve({ board: { ...stored, group: { ...stored.group, kind: "model" }, configurations: legacyModelConfigs, compared: { configs: stored.configurations.map((c) => c.key), tasks: 3 } } });
  const selectLegacyCompared = mount([]);
  fireEvent.click(await screen.findByRole("button", { name: "+ Add model group" }));
  fireEvent.click(screen.getByRole("button", { name: "Top 3 by reward" }));
  expect(new Set(selectLegacyCompared.mock.lastCall![0])).toEqual(new Set(every));
  fireEvent.click(screen.getByRole("button", { name: `All compared (${every.length})` }));
  expect(new Set(selectLegacyCompared.mock.lastCall![0])).toEqual(new Set(every));
  cleanup();

  // New full_rounds model board uses All complete (N).
  serve({ board: { ...stored, full_rounds: true, group: { ...stored.group, kind: "model" }, configurations: stored.configurations.map((c, i) => ({ ...c, name: `Model group ${i + 1}`, complete: true, compared: true })) } });
  const selectNew = mount([]);
  fireEvent.click(await screen.findByRole("button", { name: "+ Add model group" }));
  fireEvent.click(screen.getByRole("button", { name: `All complete (${every.length})` }));
  expect(new Set(selectNew.mock.lastCall![0])).toEqual(new Set(every));
});

/** The stored board as a legacy model board, each row a saved model group as #1382's builder wrote it. */
const MODEL_BOARD = { ...stored, group: { ...stored.group, kind: "model" }, configurations: stored.configurations.map((c, i) => ({ ...c, name: `Model group ${i + 1}`, complete: false, compared: true })) };

it("shows 'No complete round yet.' only for known new empty statistics and never on legacy, held, stale, or filtered states", async () => {
  const emptyStats = {
    ...stored,
    full_rounds: true,
    configurations: [],
    tasks: [],
    cells: [],
    configs: [],
    pairs: [],
    outcomes: [],
    task_field: [],
    frontier: [],
    metric_field: [],
    compared: { configs: [], tasks: 0 },
    usage: { rounds: [] },
    tool_names: [],
    sectors: { gate: { ok: false, tasks: 0, labelled: 0, sectors: 0, min_tasks: 30, min_sectors: 3, thin: 5 }, axes: [], cross: [] },
    stats: { ...stored.stats, config: {}, pairs: [], omnibus: null, ranks: {}, tiers: {}, tasks: [], irt_ability: {}, irt_difficulty: {} },
  };
  serve({ board: emptyStats });
  const view = render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <AnalyzeBoard source={SOURCE} userId="u1" limit={8} selected={[]} select={vi.fn()} rowIdOf={row} attention={() => <p>Worth analyzing</p>} />
  </QueryClientProvider>);
  const emptyNotice = await screen.findByText("No complete round yet.");
  // The host's block counts the board's rows, and there are none.
  expect(screen.queryByText("Worth analyzing")).toBeNull();
  expect(emptyNotice).toBeInTheDocument();
  expect(emptyNotice.className).toContain("text-warn");
  expect(emptyNotice.className).not.toContain("text-muted");
  // A board with no run group draws that one sentence, with no lineup and no card (STA-1233).
  expect(screen.queryByRole("region", { name: "Lineup" })).toBeNull();
  expect(view.container.querySelector("section[data-docs-target], article")).toBeNull();
  cleanup();

  // Legacy board without full_rounds marker (empty or partial) must not show the empty-complete notice.
  const legacyEmpty = { ...emptyStats, full_rounds: undefined };
  serve({ board: legacyEmpty });
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <AnalyzeBoard source={SOURCE} userId="u1" limit={8} selected={[]} select={vi.fn()} rowIdOf={row} attention={() => <p>Worth analyzing</p>} />
  </QueryClientProvider>);
  await screen.findByRole("region", { name: "Lineup" });
  expect(screen.queryByText("No complete round yet.")).toBeNull();
  // A board that keeps its lineup keeps the host's block.
  expect(screen.getByText("Worth analyzing")).toBeInTheDocument();
  cleanup();

  const legacyPartial = {
    ...stored,
    configurations: stored.configurations.map((c) => ({ ...c, complete: false, tasks: 2, task_count: 3 })),
  };
  serve({ board: legacyPartial });
  mount([]);
  await screen.findByRole("region", { name: "Lineup" });
  expect(screen.queryByText("No complete round yet.")).toBeNull();
  cleanup();

  // Recalculating (scores_updating alone) hides the empty-complete notice.
  serve({ board: emptyStats, scores_updating: true });
  mount([]);
  await screen.findByText(/Scores are being recalculated/);
  expect(screen.queryByText("No complete round yet.")).toBeNull();
  cleanup();

  // In-progress run alone (scores_updating=false) hides the empty-complete notice.
  serve({ board: emptyStats, scores_updating: false, run_in_progress: true });
  mount([]);
  await screen.findByText(/A run is in progress/);
  expect(screen.queryByText("No complete round yet.")).toBeNull();
  // The notice says why, so this empty board draws no lineup or card either.
  expect(screen.queryByRole("region", { name: "Lineup" })).toBeNull();
  expect(document.querySelector("section[data-docs-target], article")).toBeNull();
  cleanup();

  // Marked replica board alone (scores_updating=false, scores_stale=false) hides it.
  zero.parts = [
    { part: '["board"]', digest: "d1", content: emptyStats },
    { part: '["stale"]', digest: "d2", content: { why: "definition" } },
  ];
  serve({ board: emptyStats, scores_updating: false, scores_stale: false, replicated: true });
  mount([]);
  await screen.findByText(/Scores are being recalculated/);
  expect(screen.queryByText("No complete round yet.")).toBeNull();
  zero.parts = undefined;
  cleanup();

  // Out-of-date (scores_stale alone) hides the empty-complete notice.
  serve({ board: emptyStats, scores_stale: true });
  mount([]);
  await screen.findByText(/Some scores are out of date/);
  expect(screen.queryByText("No complete round yet.")).toBeNull();
  cleanup();

  // Refresh error (isRefetchError) hides the empty-complete notice while keeping the board.
  let failNext = false;
  vi.stubGlobal("fetch", vi.fn(async () => new Response(
    JSON.stringify(failNext ? { detail: "gateway timeout" } : { ...STATUS, board: emptyStats, judge: null }),
    { status: failNext ? 500 : 200, headers: { "content-type": "application/json" } },
  )));
  const refetchClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={refetchClient}>
    <AnalyzeBoard source={SOURCE} userId="owner" limit={20} selected={[]} select={vi.fn()} />
  </QueryClientProvider>);
  expect(await screen.findByText("No complete round yet.")).toBeInTheDocument();
  failNext = true;
  await act(async () => { await refetchClient.refetchQueries(); });
  await screen.findByText(/Could not refresh/);
  expect(screen.queryByText("No complete round yet.")).toBeNull();
  cleanup();

  // Non-empty board with empty lineup selection must not show the empty-complete notice.
  serve({ board: { ...stored, full_rounds: true } });
  mount([]);
  await screen.findByRole("region", { name: "Lineup" });
  expect(screen.queryByText("No complete round yet.")).toBeNull();
});

it("names a model board's rows by their model, and calls them model groups", async () => {
  serve({ board: MODEL_BOARD });
  mount([`group:${A.key}`]);
  const lineup = await screen.findByRole("region", { name: "Lineup" });
  expect(lineup.textContent).toContain(labelFor(A));
  expect(lineup.textContent).not.toContain("Model group 1");
  expect(within(lineup).getByRole("button", { name: "+ Add model group" })).toBeTruthy();
  expect(screen.getByText(/One model group: every chart shows it on its own/)).toBeTruthy();
  expect(screen.queryByText(/\brun groups?\b/i)).toBeNull();
});

it("draws every run group on a card that draws only the lineup when no lineup is chosen", async () => {
  // Shaped as `usage_totals` stores it: each run group's round.
  const usage = { rounds: [{ config: "c0", key: "cost_usd", total: 0.75, tasks: 3, retried: 0, retried_tasks: 0 },
    { config: "c1", key: "cost_usd", total: 0.5, tasks: 3, retried: 0, retried_tasks: 0 }] };
  serve({ board: { ...stored, usage } });
  mount([]);
  fireEvent.click(await screen.findByText("Show detailed statistics"));
  await screen.findByRole("img", { name: "Gap on shared tasks" });
  expect(drawn("Gap on shared tasks")).toEqual({ rows: 2, pressed: "All" });
  const gap = screen.getByRole("img", { name: "Gap on shared tasks" }).closest("article")!;
  fireEvent.click(within(gap).getByRole("button", { name: "Lineup" }));
  expect(within(gap).getByRole("button", { name: "Lineup" })).toHaveAttribute("aria-pressed", "true");
  expect(within(gap).queryByRole("img")).toBeNull();
  expect(within(gap).getByText(/Your lineup is empty/)).toBeVisible();
  expect(within(gap).getByRole("button", { name: "Show all" })).toBeVisible();
  const coverage = within(screen.getByRole("img", { name: "Share of tasks at or above τ" }).closest("article")!);
  fireEvent.change(coverage.getByRole("combobox"), { target: { value: "1.0" } });
  fireEvent.click(coverage.getByRole("button", { name: "Lineup" }));
  fireEvent.click(coverage.getByRole("button", { name: "Show all" }));
  expect(coverage.getByRole("combobox")).toHaveValue("1.0");
  expect(coverage.getByRole("img")).toHaveAttribute("data-rows", "2");
  // Neither run group retried an attempt, so the retries card is left out.
  expect(screen.queryByRole("heading", { name: /Retries and relaunches per round/ })).toBeNull();
});

it("shows what retried attempts spent beside Per round once a run group retried one", async () => {
  const usage = { rounds: [{ config: "c0", key: "cost_usd", total: 0.75, tasks: 3, retried: 0.25, retried_tasks: 1 },
    { config: "c1", key: "cost_usd", total: 0.5, tasks: 3, retried: 0, retried_tasks: 0 }] };
  serve({ board: { ...stored, usage } });
  mount([]);
  const card = (await screen.findByRole("heading", { name: /Retries and relaunches per round/ })).closest("article")!;
  const retriedTip = document.getElementById(within(card).getByRole("button", { name: "About Retries and relaunches per round" }).getAttribute("aria-describedby") ?? "");
  expect(retriedTip?.textContent).toMatch(/followed them, by a retry or a new launch/);
  const round = screen.getByRole("heading", { name: /^Per round/ }).closest("article")!;
  const roundTip = document.getElementById(within(round).getByRole("button", { name: "About Per round" }).getAttribute("aria-describedby") ?? "");
  expect(roundTip?.textContent).toMatch(/counted attempts/);
});

it("draws none of the cards STA-110 removed, and folds Time's By task away, not out", async () => {
  serve();
  mount([]);
  fireEvent.click(await screen.findByText("Show detailed statistics"));
  /** The card titles in the sector named *name*, each without its (i) button. */
  const titles = (name: string) => within(screen.getByRole("region", { name })).queryAllByRole("heading", { level: 3 }).map((h) => h.firstChild?.textContent);
  const removed: Record<string, string[]> = {
    "Cost and tokens": ["Shared-task totals", "Ranked", "By task", "Where the tokens go"],
    "Outcome and quality": ["Ranked, with 95% intervals", "By task", "How even across tasks"],
    "Consistency and reruns": ["Reliability measures", "Same task, rerun"],
    "Head to head and significance": ["Every paired test"],
    "Grader agreement": ["Length bias"],
    Tasks: ["Every task, every run group", "Task correlation"],
  };
  for (const [sector, gone] of Object.entries(removed)) expect(titles(sector).filter((t) => gone.includes(t ?? ""))).toEqual([]);
  expect(titles("Time and speed")).not.toContain("Time and speed by task");
  expect(taskCard().closest("details")).toBe(screen.getByText("Hide detailed statistics").closest("details"));
});

it("leaves out the rerun cards on a board where no run group reran a task", async () => {
  // The stored board ran each task once in both run groups.
  serve();
  mount([]);
  const section = await screen.findByRole("region", { name: "Consistency and reruns" });
  expect(within(section).queryByText("pass@k and pass^k")).toBeNull();
  expect(within(section).getByText("Trial outcomes")).toBeTruthy();
});

it("explains what one round sums in Per round's (i), not what cost is", async () => {
  serve();
  mount([]);
  const about = await screen.findByRole("button", { name: "About Per round" });
  const text = document.getElementById(about.getAttribute("aria-describedby") ?? "")?.textContent;
  expect(text).toMatch(/over its counted attempts/);
  expect(text).toMatch(/Retried attempts are left out/);
});

it("renders the Efficiency card inside Cost and tokens when populated and hides it on older boards", async () => {
  const keys = ["cache_write_tokens", "uncached_input_tokens", "cache_hit_rate", "thinking_share"] as const;
  const rowOf = (key: string, config: string, value: number) =>
    ({ key, config, n: 3, attempts: 3, value, mean: value, median: value, lo: value, hi: value, q1: value, q3: value, sd: 0, ci_low: value, ci_high: value });
  const cellOf = (key: string, config: string, task: string, mean: number) => ({ key, config, task, n: 1, mean, lo: mean, hi: mean, sd: null });
  const baseConfigs = stored.configs.filter((entry) => !keys.includes(entry.key as (typeof keys)[number]));
  const baseCells = stored.cells.filter((entry) => !keys.includes(entry.key as (typeof keys)[number]));
  const [task] = stored.tasks;
  serve({ board: { ...stored,
    configs: [
      ...baseConfigs,
      rowOf("cache_write_tokens", "c0", 120), rowOf("cache_write_tokens", "c1", 340),
      rowOf("uncached_input_tokens", "c0", 400), rowOf("uncached_input_tokens", "c1", 800),
      rowOf("cache_hit_rate", "c0", 0.65), rowOf("cache_hit_rate", "c1", 0.25),
      rowOf("thinking_share", "c0", 0.4), rowOf("thinking_share", "c1", 0.1),
    ],
    cells: [
      ...baseCells,
      cellOf("cache_write_tokens", "c0", task.task, 120), cellOf("cache_write_tokens", "c1", task.task, 340),
      cellOf("uncached_input_tokens", "c0", task.task, 400), cellOf("uncached_input_tokens", "c1", task.task, 800),
      cellOf("cache_hit_rate", "c0", task.task, 0.65), cellOf("cache_hit_rate", "c1", task.task, 0.25),
      cellOf("thinking_share", "c0", task.task, 0.4), cellOf("thinking_share", "c1", task.task, 0.1),
    ] } });
  mount([]);
  const section = await screen.findByRole("region", { name: "Cost and tokens" });
  const card = within(section).getByRole("heading", { name: /^Efficiency/ }).closest("article")!;
  for (const label of ["Cache write tokens", "Uncached input tokens", "Cache hit rate", "Thinking share"]) {
    expect(within(card).getByRole("button", { name: label })).toBeTruthy();
  }
  const about = within(card).getByRole("button", { name: "About Cache write tokens" });
  expect(document.getElementById(about.getAttribute("aria-describedby") ?? "")?.textContent).toMatch(/Why it matters/);
  cleanup();
  serve({ board: { ...stored, configs: baseConfigs, cells: baseCells } });
  mount([]);
  const older = await screen.findByRole("region", { name: "Cost and tokens" });
  expect(within(older).queryByRole("heading", { name: /^Efficiency/ })).toBeNull();
});


it("collapses the lineup without losing its picker, actions, selection or chart settings", async () => {
  const fetchMock = serve(), select = vi.fn();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={[row(A)]} select={select} limit={20}
    actions={() => <input aria-label="Export name" defaultValue="Saved export" />} /></QueryClientProvider>);
  const collapse = await screen.findByRole("button", { name: "Collapse lineup" });
  const controls = document.getElementById(collapse.getAttribute("aria-controls")!)!;
  expect(collapse.getAttribute("aria-expanded")).toBe("true");
  fireEvent.click(screen.getByRole("button", { name: "+ Add run group" }));
  const checkbox = screen.getByRole("checkbox", { name: labelFor(A) });
  const name = screen.getByRole("textbox", { name: "Export name" }) as HTMLInputElement;
  fireEvent.change(name, { target: { value: "Keep this export" } });
  const ranked = screen.getByRole("group", { name: "Rasch ability" }).closest("article")!;
  fireEvent.click(within(ranked).getByRole("button", { name: "All" }));
  const requests = urls(fetchMock);
  collapse.focus();
  await userEvent.keyboard("{Enter}");
  expect(document.activeElement).toBe(collapse);
  expect(controls.hidden).toBe(true);
  expect(screen.queryByRole("button", { name: "+ Add run group" })).toBeNull();
  expect(screen.queryByRole("checkbox", { name: labelFor(A) })).toBeNull();
  expect(screen.queryByRole("textbox", { name: "Export name" })).toBeNull();
  expect(screen.getByRole("navigation", { name: "Sectors" })).toBeTruthy();
  expect(screen.getByText(/Click a run group's mark or name/)).toBeTruthy();
  const expand = screen.getByRole("button", { name: "Expand lineup" });
  expect(expand.getAttribute("aria-expanded")).toBe("false");
  expect(expand.parentElement?.textContent).toContain("Click a run group's mark or name");
  expect(expand.parentElement?.textContent).not.toContain("+ Add run group");
  expect(within(screen.getByRole("region", { name: "Lineup" })).queryByText("Lineup")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Expand lineup" }));
  expect(controls.hidden).toBe(false);
  expect(screen.getByRole("checkbox", { name: labelFor(A) })).toBe(checkbox);
  expect((screen.getByRole("checkbox", { name: labelFor(A) }) as HTMLInputElement).checked).toBe(true);
  expect(screen.getByRole("textbox", { name: "Export name" })).toBe(name);
  expect(name.value).toBe("Keep this export");
  expect(drawn("Rasch ability")).toEqual({ rows: 2, pressed: "All" });
  expect(select).not.toHaveBeenCalled();
  expect(urls(fetchMock)).toEqual(requests);
});

it("remembers collapse across custom, public and model boards while isolating users", async () => {
  serve();
  mount([row(A)]);
  fireEvent.click(await screen.findByRole("button", { name: "Collapse lineup" }));
  cleanup();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const source = { kind: "dataset", id: BENCHMARK, groupId: "public", partitionId: null } as const;
  /** Switch the board's owner in place, retaining the shared query cache. */
  const board = (userId: string) => <QueryClientProvider client={client}><AnalyzeBoard source={source} userId={userId} selected={[row(A)]} select={vi.fn()} limit={20} /></QueryClientProvider>;
  const view = render(board("owner"));
  expect(await screen.findByRole("button", { name: "Expand lineup" })).toBeTruthy();
  view.rerender(board("another-user"));
  fireEvent.click(await screen.findByRole("button", { name: "Collapse lineup" }));
  fireEvent.click(screen.getByRole("button", { name: "Expand lineup" }));
  view.rerender(board("owner"));
  expect(await screen.findByRole("button", { name: "Expand lineup" })).toBeTruthy();
  cleanup();
  serve({ board: MODEL_BOARD });
  const modelClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={modelClient}><AnalyzeBoard source={{ kind: "custom", id: BENCHMARK, settingsId: "model-setup" }} userId="owner" selected={[`group:${A.key}`]} select={vi.fn()} limit={20} /></QueryClientProvider>);
  fireEvent.click(await screen.findByRole("button", { name: "Expand lineup" }));
  expect(screen.getByRole("button", { name: "+ Add model group" })).toBeTruthy();
});

it("keeps collapse usable when browser storage is unavailable", async () => {
  vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("Blocked"); });
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("Blocked"); });
  serve();
  mount([row(A)]);
  fireEvent.click(await screen.findByRole("button", { name: "Collapse lineup" }));
  fireEvent.click(screen.getByRole("button", { name: "Expand lineup" }));
  expect(screen.getByRole("button", { name: "+ Add run group" })).toBeTruthy();
});

/** Stand in for a window below the board's desktop width, or at it, that can be resized. */
function atWidth(narrow: boolean) {
  const listeners = new Set<() => void>();
  let below = narrow;
  vi.stubGlobal("matchMedia", (query: string) => ({ get matches() { return below && query === "(max-width: 1279px)"; },
    addEventListener: (_: string, heard: () => void) => listeners.add(heard), removeEventListener: (_: string, heard: () => void) => listeners.delete(heard) }));
  return (next: boolean) => act(() => { below = next; listeners.forEach((heard) => heard()); });
}

it("starts the lineup as one line below the desktop width and opens it in full, as it is then left", async () => {
  atWidth(true);
  serve();
  mount([row(A), row(B)]);
  const expand = await screen.findByRole("button", { name: "Expand lineup" });
  const lineup = screen.getByRole("region", { name: "Lineup" });
  expect(expand.parentElement?.textContent).toBe("2 run groupsExpand lineup");
  expect(within(lineup).queryByRole("navigation", { name: "Sectors" })).toBeNull();
  expect(within(lineup).queryByText(/mark or name/)).toBeNull();
  expect(within(lineup).queryByRole("button", { name: "+ Add run group" })).toBeNull();
  fireEvent.click(expand);
  expect(within(lineup).getByRole("button", { name: "+ Add run group" })).toBeTruthy();
  expect(within(lineup).getByRole("navigation", { name: "Sectors" })).toBeTruthy();
  expect(within(lineup).getByText(/mark or name/)).toBeTruthy();
  cleanup();
  serve();
  mount([row(A)]);
  expect(await screen.findByRole("button", { name: "Collapse lineup" })).toBeTruthy();
});

it("closes the lineup for a sector jump without saving that as the viewer's choice", async () => {
  const resize = atWidth(true);
  serve();
  mount([row(A)]);
  fireEvent.click(await screen.findByRole("button", { name: "Expand lineup" }));
  fireEvent.click(within(screen.getByRole("navigation", { name: "Sectors" })).getByRole("link", { name: "Time and speed" }));
  expect(localStorage.getItem("analyze-lineup-collapsed:owner")).toBe("false");
  resize(false);
  expect(screen.getByRole("button", { name: "Collapse lineup" })).toBeTruthy();
  // Back below the width, the button still opens what the jump closed.
  resize(true);
  fireEvent.click(screen.getByRole("button", { name: "Expand lineup" }));
  expect(screen.getByRole("button", { name: "Collapse lineup" })).toBeTruthy();
});

it.each([
  ["closes the open lineup below the desktop width before the jump", true, "Expand lineup", "122px"],
  ["leaves the lineup open at the desktop width", false, "Collapse lineup", "692px"],
])("on a sector link, %s", async (_, narrow, button, margin) => {
  atWidth(narrow);
  // The open lineup is 638 px and the closed one 68, under a 42 px header.
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    const closed = !!this.querySelector(":scope > div[hidden]");
    return { height: this.matches("header") ? 42 : closed ? 68 : 638 } as DOMRect;
  });
  serve();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><section><header className="workspace-header sticky">Heading</header>
    <AnalyzeBoard source={SOURCE} userId="owner" selected={[row(A)]} select={vi.fn()} limit={20} /></section></QueryClientProvider>);
  if (narrow) fireEvent.click(await screen.findByRole("button", { name: "Expand lineup" }));
  const link = within(await screen.findByRole("navigation", { name: "Sectors" })).getByRole("link", { name: "Time and speed" });
  // Heard on the window, after React's own handler and before the browser follows the link.
  let landing = "";
  const heard = vi.fn(() => { landing = document.getElementById("analyze-time")!.style.scrollMarginTop; });
  window.addEventListener("click", heard, { once: true });
  fireEvent.click(link);
  expect(landing).toBe(margin);
  expect(screen.getByRole("button", { name: button })).toBeTruthy();
});

it.each([
  ["one row", [row(A)], {}, "1 run group"],
  ["no row", [], {}, "No run group chosen"],
  ["a model board", [`group:${A.key}`], { board: MODEL_BOARD }, "1 model group"],
])("counts %s on the narrow lineup's one line", async (_, selected, board, line) => {
  atWidth(true);
  serve(board);
  if ("board" in board) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={client}><AnalyzeBoard source={{ kind: "custom", id: BENCHMARK, settingsId: "model-setup" }} userId="owner" selected={selected} select={vi.fn()} limit={20} /></QueryClientProvider>);
  } else mount(selected);
  expect((await screen.findByRole("button", { name: "Expand lineup" })).parentElement?.textContent).toBe(`${line}Expand lineup`);
});

it("follows the window across the desktop width while no choice is saved", async () => {
  const resize = atWidth(false);
  serve();
  mount([row(A)]);
  expect(await screen.findByRole("button", { name: "Collapse lineup" })).toBeTruthy();
  resize(true);
  expect(screen.getByRole("button", { name: "Expand lineup" })).toBeTruthy();
  resize(false);
  expect(screen.getByRole("button", { name: "Collapse lineup" })).toBeTruthy();
});

it("measures the nearest workspace header and resized lineup for sticky and sector offsets", async () => {
  let resized = () => {};
  const observe = vi.fn(), disconnect = vi.fn();
  vi.stubGlobal("ResizeObserver", class {
    /** Capture the browser's size notification for this board. */
    constructor(callback: () => void) { resized = callback; }
    observe = observe;
    disconnect = disconnect;
  });
  let headerHeight = 64, lineupHeight = 180;
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    return { height: this.tagName === "HEADER" ? headerHeight : this.getAttribute("aria-label") === "Lineup" ? lineupHeight : 0 } as DOMRect;
  });
  serve();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<div><header className="workspace-header sticky top-0" /><main><header className="workspace-header sticky top-0" /><div>
    <QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={[row(A)]} select={vi.fn()} limit={20} /></QueryClientProvider>
  </div></main></div>);
  const lineup = await screen.findByRole("region", { name: "Lineup" });
  const sector = screen.getByRole("heading", { name: "Outcome and quality" }).closest("section")!;
  expect(observe).toHaveBeenCalledWith(lineup);
  expect(observe.mock.calls.map(([element]) => element)).toContain(view.container.querySelector("main > header"));
  expect(observe.mock.calls.map(([element]) => element)).not.toContain(view.container.querySelector("div > header"));
  expect(lineup.style.top).toBe("64px");
  expect(sector.style.scrollMarginTop).toBe("256px");
  headerHeight = 88;
  lineupHeight = 94;
  fireEvent.click(screen.getByRole("button", { name: "Collapse lineup" }));
  act(() => resized());
  expect(lineup.style.top).toBe("88px");
  expect(sector.style.scrollMarginTop).toBe("194px");
  const statusKey = client.getQueryCache().findAll().find(({ queryKey }) => queryKey.includes("status"))!.queryKey;
  act(() => client.setQueryData(statusKey, { ...STATUS, building: true, scores_updating: true }));
  await screen.findByText(/Scores are being recalculated/);
  expect(screen.getByRole("region", { name: "Lineup" })).toBe(lineup);
  expect(disconnect).not.toHaveBeenCalled();
  headerHeight = 100;
  lineupHeight = 108;
  act(() => resized());
  expect(lineup.style.top).toBe("100px");
  expect(sector.style.scrollMarginTop).toBe("220px");
  act(() => client.setQueryData(statusKey, STATUS));
  await waitFor(() => expect(screen.queryByText(/Scores are being recalculated/)).toBeNull());
  expect(screen.getByRole("region", { name: "Lineup" })).toBe(lineup);
  expect(disconnect).not.toHaveBeenCalled();
  view.unmount();
  expect(disconnect).toHaveBeenCalled();
});

it("omits the removed stored-calculation and Sources footer", async () => {
  serve();
  mount([row(A)]);
  await screen.findByRole("heading", { name: "Outcome and quality" });
  expect(screen.queryByText(/Every value here was calculated/)).toBeNull();
  expect(screen.queryByText(/Sources: Miller/)).toBeNull();
});


it("hydrates a cached board with a browser-only collapsed preference without a recoverable error", async () => {
  const fetchMock = serve(), recoverable = vi.fn();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const board = [...analyzeBoardKey("owner", BENCHMARK), ...boardSourceKey(SOURCE)];
  client.setQueryData([...board, null, "status", null, null, null, null, 0], STATUS);
  client.setQueryData([...board, null, STATUS.computed_at, 0], { ...STATUS, board: stored, judge: null });
  const tree = <QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={[row(A)]} select={vi.fn()} limit={20} /></QueryClientProvider>;
  const browserStorage = localStorage;
  browserStorage.setItem("analyze-lineup-collapsed:owner", "true");
  let markup = "";
  vi.stubGlobal("localStorage", undefined);
  try { markup = renderToString(tree); } finally { vi.stubGlobal("localStorage", browserStorage); }
  // Both reads are already cached: the theme guard, rather than a pending request, omits server markup.
  expect(markup).toBe("");
  const container = document.createElement("div");
  container.innerHTML = markup;
  document.body.append(container);
  let root: ReturnType<typeof hydrateRoot> | undefined;
  try {
    await act(async () => { root = hydrateRoot(container, tree, { onRecoverableError: recoverable }); });
    const expand = await within(container).findByRole("button", { name: "Expand lineup" });
    expect(expand.getAttribute("aria-expanded")).toBe("false");
    expect(within(container).getByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
    expect(recoverable).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
  } finally {
    act(() => root?.unmount());
    container.remove();
    client.clear();
  }
});

it("draws the term bars inside the composition card through the board's own chart, a term chip switching them, and anchors the Sector section for the docs", async () => {
  const [a, b] = stored.configurations.map((c) => c.key);
  /** A domain sector as the build stores it. */
  const term = (key: string, tasks: number) => ({ key, label: key.toUpperCase(), tasks, thin: false, task_keys: [] });
  /** A reward cell as the build stores it. */
  const cell = (config: string, key: string, mean: number, n: number) => ({ config, term: key, key: "reward", mean, n_tasks: n, sd: 0.1 });
  const cells = [cell(a, "s1", 0.9, 20), cell(a, "s2", 0.4, 10), cell(b, "s2", 0.7, 10)];
  const axis = (name: string) => ({ axis: name, primaries: true, unlabelled: 0, overall_order: [a, b], terms: [term("s1", 20), term("s2", 10), term("s3", 6)], cells, marks: [], ranks: [], balanced: [] });
  const sectors = { gate: { ok: true, tasks: 36, labelled: 36, sectors: 3, min_tasks: 30, min_sectors: 3, thin: 5 }, axes: [axis("domain"), axis("capability")],
    cross: [{ domain: "s1", capability: "s1", tasks: 8, cells: [{ config: a, mean: 0.9, n_tasks: 8 }] },
      { domain: "s2", capability: "s1", tasks: 6, cells: [{ config: a, mean: 0.4, n_tasks: 6 }, { config: b, mean: 0.7, n_tasks: 6 }] }] };
  serve({ board: { ...stored, sectors } });
  mount([]);
  const heading = await screen.findByRole("heading", { name: /^What the benchmark is made of/ });
  const section = heading.closest("section")!;
  expect(section.id).toBe("analyze-sectors");
  expect(section.getAttribute("data-docs-target")).toBe("analyze-sectors");
  expect(section.getAttribute("tabindex")).toBe("-1");
  const titles = within(section).getAllByRole("heading", { level: 3 }).map((h) => h.textContent ?? "");
  expect(titles.some((t) => t.startsWith("Scores by domain and capability"))).toBe(false);
  const card = heading.closest("article")!;
  // The board's chart takes the card's title; the ring beside it names its axis.
  expect(within(card).getByRole("img", { name: "What the benchmark is made of, by domain" })).toBeTruthy();
  // All opens on every run group's overall reward; the largest term holds one run group's cell.
  expect(within(card).getByRole("img", { name: "What the benchmark is made of" }).getAttribute("data-rows")).toBe("2");
  fireEvent.click(within(card).getByRole("button", { name: "S1, 20 tasks" }));
  expect(figureOf("What the benchmark is made of", within(card))).toBe("0.90");
  fireEvent.click(within(card).getByRole("button", { name: "S2, 10 tasks" }));
  expect(within(card).getByRole("img", { name: "What the benchmark is made of" }).getAttribute("data-rows")).toBe("2");
  fireEvent.click(within(card).getByRole("button", { name: "Lineup" }));
  fireEvent.click(within(card).getByRole("button", { name: "Show all" }));
  expect(within(card).getByRole("button", { name: "S2, 10 tasks" })).toHaveAttribute("aria-pressed", "true");
  expect(within(card).getByRole("img", { name: "What the benchmark is made of" })).toHaveAttribute("data-values", "0.7,0.4");
  // The card's title is its only text about its figures: the frame draws no empty sub line and no why line.
  expect(within(card).queryByText(/Mean reward per run group/)).toBeNull();
  expect(within(card).queryByText(/Shows which sectors/)).toBeNull();
  expect(card.querySelectorAll("p.text-xs.text-muted:empty")).toHaveLength(0);
});

it("draws the composition card's ring alone when the board stores no sector cell for any measure", async () => {
  /** A domain sector as the build stores it. */
  const term = (key: string, tasks: number) => ({ key, label: key.toUpperCase(), tasks, thin: false, task_keys: [] });
  const axis = { axis: "domain", primaries: true, unlabelled: 0, overall_order: [], terms: [term("s1", 20), term("s2", 16)], cells: [], marks: [], ranks: [], balanced: [] };
  serve({ board: { ...stored, sectors: { gate: { ok: true, tasks: 36, labelled: 36, sectors: 2, min_tasks: 30, min_sectors: 2, thin: 5 }, axes: [axis], cross: [] } } });
  mount([]);
  const card = (await screen.findByRole("heading", { name: /^What the benchmark is made of/ })).closest("article")!;
  expect(within(card).getByRole("img", { name: "What the benchmark is made of, by domain" })).toBeTruthy();
});

it("redraws the composition card's term bars on the measure its Metric chip picks, cost cheapest first", async () => {
  const [a, b] = stored.configurations.map((c) => c.key);
  /** A domain sector as the build stores it. */
  const term = (key: string, tasks: number) => ({ key, label: key.toUpperCase(), tasks, thin: false, task_keys: [] });
  /** A cell of *measure* on term s1 as the build stores it. */
  const cell = (config: string, measure: string, mean: number) => ({ config, term: "s1", key: measure, mean, n_tasks: 20, sd: 0.1 });
  // a scores higher and costs more, so the two measures rank the run groups in opposite orders.
  const cells = [cell(a, "reward", 0.9), cell(b, "reward", 0.4), cell(a, "cost_usd", 2), cell(b, "cost_usd", 0.5)];
  const axis = { axis: "domain", primaries: true, unlabelled: 0, overall_order: [a, b], terms: [term("s1", 20), term("s2", 16)], cells, marks: [], ranks: [], balanced: [] };
  serve({ board: { ...stored, sectors: { gate: { ok: true, tasks: 36, labelled: 36, sectors: 2, min_tasks: 30, min_sectors: 2, thin: 5 }, axes: [axis], cross: [] } } });
  mount([]);
  const card = (await screen.findByRole("heading", { name: /^What the benchmark is made of/ })).closest("article")!;
  fireEvent.click(within(card).getByRole("button", { name: "S1, 20 tasks" }));
  /** The term bars' values, left to right. */
  const bars = () => within(card).getByRole("img", { name: "What the benchmark is made of" }).getAttribute("data-values");
  expect(bars()).toBe("0.9,0.4");
  fireEvent.click(within(within(card).getByRole("group", { name: "Metric" })).getByRole("button", { name: "Cost" }));
  expect(bars()).toBe("0.5,2");
});

/** The Sector section the board drew, for the docs reader's anchor. */
const sectorSection = async () => (await screen.findByRole("heading", { level: 2, name: "Sector" })).closest("section")!;

it("keeps the Sector section, and its docs anchor, on a board whose sector gate fails", async () => {
  const gate = { ok: false, tasks: 12, labelled: 12, sectors: 1, min_tasks: 30, min_sectors: 3, thin: 5 };
  serve({ board: { ...stored, sectors: { gate, axes: [], cross: [] } } });
  mount([]);
  const section = await sectorSection();
  expect(section.getAttribute("data-docs-target")).toBe("analyze-sectors");
  expect(within(section).getByText(/Sector figures need 30 tasks/)).toBeTruthy();
});

it("keeps the Sector section, and its docs anchor, on a board stored before sectors existed", async () => {
  serve();
  mount([]);
  const section = await sectorSection();
  expect(section.getAttribute("data-docs-target")).toBe("analyze-sectors");
  expect(within(section).getByText("This board was stored before sectors; it is rebuilt with them.")).toBeTruthy();
});

it("draws every board section with its id, docs anchor and focus stop", /** The stored board draws each SECTORS entry (detailed ones once opened), so a section that loses its anchor fails here. */ async () => {
  serve();
  mount([row(A), row(B)]);
  await screen.findByRole("heading", { name: "Outcome and quality" });
  fireEvent.click(screen.getByText("Show detailed statistics"));
  for (const s of SECTORS) {
    const section = (await screen.findByRole("heading", { level: 2, name: s.name })).closest("section")!;
    expect(section.id, s.id).toBe(`analyze-${s.id}`);
    expect(section.getAttribute("data-docs-target"), s.id).toBe(s.docsTarget);
    expect(section.getAttribute("tabindex"), s.id).toBe("-1");
  }
});

it("anchors every board section for the docs, each bound to a heading of the Analyze guide that carries its name", /** The SECTORS entries, the registry rows and the guide headings must agree, so none can drift. */ () => {
  // Vitest always starts in web/; the path is spelled whole so an edit to the guide selects this test.
  const guidePath = resolve(process.cwd(), "../services/api/src/ge_api/docs_seed/analyze.json");
  const guide = JSON.parse(readFileSync(guidePath, "utf8")) as {
    blocks: { id: string; type: string; content: { text?: string }[] }[]; targets: { key: string; block_id: string }[];
  };
  for (const s of SECTORS) {
    expect(s.docsTarget, s.id).toBe(`analyze-${s.id}`);
    const row = DOCS_TARGETS.find((target) => target.key === s.docsTarget);
    expect(row?.slug, s.id).toBe("analyze");
    // The Sectors row keeps its older plural wording; the others name the section as the board does.
    if (s.id !== "sectors") {
      expect(row?.label, s.id).toBe(`Analyze: ${s.name}`);
      expect(row && "contextNotice" in row ? row.contextNotice : "", s.id).toContain(`its ${s.name} section`);
    }
    const block = guide.blocks.find((b) => b.id === guide.targets.find((t) => t.key === s.docsTarget)?.block_id);
    expect(block?.type, s.id).toBe("heading");
    // The Sectors section keeps its older plural heading; the others read as the board names them.
    if (s.id !== "sectors") expect(block?.content.map((c) => c.text ?? "").join(""), s.id).toBe(s.name);
  }
});

it("places Sector first, opens By task on Chart, keeps frontier scatters in main view, and folds detailed tables behind one toggle", async () => {
  const [a, b] = stored.configurations.map((c) => c.key);
  const term = (key: string, tasks: number) => ({ key, label: key.toUpperCase(), tasks, thin: false, task_keys: [] });
  const cells = [{ config: a, term: "s1", key: "reward", mean: 0.9, n_tasks: 20, sd: 0.1 }];
  // One real mark, so the marks card is among the folded tables.
  const marks = [{ config: a, term: "s1", diff: 0.2, p: 0.001, q: 0.002, mark: "strong", contrasts: 1 }];
  const axis = { axis: "domain", primaries: true, unlabelled: 0, overall_order: [a, b], terms: [term("s1", 20), term("s2", 10), term("s3", 6)], cells, marks, ranks: [], balanced: [] };
  const sectors = { gate: { ok: true, tasks: 36, labelled: 36, sectors: 3, min_tasks: 30, min_sectors: 3, thin: 5 }, axes: [axis], cross: [] };
  const wallCells = stored.cells.map((c) => (c.key === "wall_seconds" ? { ...c, mean: c.config === A.key ? 30 : 90, lo: c.config === A.key ? 30 : 90, hi: c.config === A.key ? 30 : 90 } : c));
  serve({ board: { ...stored, shuffled_marks: true, cells: wallCells, sectors } });
  const view = render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><AnalyzeBoard source={SOURCE} userId="owner" selected={[row(A), row(B)]} select={vi.fn()} limit={20} /></QueryClientProvider>);
  await screen.findByRole("heading", { name: "Outcome and quality" });
  const mainSections = [...view.container.querySelectorAll("section[id^='analyze-']")].filter((el) => !el.closest("details"));
  expect(mainSections[0]?.id).toBe("analyze-sectors");
  // Frontier scatters stay in the main view.
  expect(screen.getByRole("img", { name: "Reward against cost" })).toBeTruthy();
  expect(screen.getByRole("img", { name: "Reward against waiting time" })).toBeTruthy();
  // By task opens on Chart, not Table.
  const byTask = taskCard();
  expect(within(byTask).getByRole("button", { name: "Chart" }).getAttribute("aria-pressed")).toBe("true");
  expect(within(byTask).getByRole("button", { name: "Table" }).getAttribute("aria-pressed")).toBe("false");
  // Heavy tables and detailed sectors sit inside the closed Show detailed statistics fold until toggled.
  const details = screen.getByText("Show detailed statistics").closest("details")!;
  expect(details.open).toBe(false);
  expect(details.contains(byTask)).toBe(true);
  expect(details.contains(screen.getByRole("heading", { name: /^Tools called/ }))).toBe(true);
  expect(details.contains(screen.getByRole("heading", { name: /^Strong and weak sectors/ }))).toBe(true);
  expect(details.contains(screen.getByRole("heading", { level: 2, name: "Head to head and significance" }))).toBe(true);
  expect(details.contains(screen.getByRole("heading", { level: 2, name: "Grader agreement" }))).toBe(true);
  expect(details.contains(screen.getByRole("heading", { level: 2, name: "Tasks" }))).toBe(true);
  fireEvent.click(screen.getByText("Show detailed statistics"));
  expect(details.open).toBe(true);
  expect(screen.getByText("Hide detailed statistics")).toBeTruthy();
  // Task discrimination also opens on Chart.
  const disc = screen.getByRole("heading", { name: /^Task discrimination/ }).closest("article")!;
  expect(within(disc).getByRole("button", { name: "Chart" }).getAttribute("aria-pressed")).toBe("true");
});

it("lets in-app guides reveal a folded section inside Show detailed statistics before scrollIntoView runs", async () => {
  serve();
  let stateAtScroll: { id: string; detailsOpen: boolean; hasTargetHeading: boolean; hasEarlierHeading: boolean } | null = null;
  Element.prototype.scrollIntoView = vi.fn(function (this: Element) {
    stateAtScroll = {
      id: this.id,
      detailsOpen: this.closest("details")?.open === true,
      hasTargetHeading: !!this.querySelector("h2"),
      hasEarlierHeading: !!document.getElementById("analyze-significance")?.querySelector("h2"),
    };
  });
  /** Trigger DocsProvider.showInApp for the last folded Analyze section. */
  function RevealTrigger() {
    const docs = useDocs();
    return <button type="button" onClick={() => docs.showInApp("analyze-tasks")}>Reveal tasks</button>;
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<DocsProvider><RevealTrigger /><QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={[row(A), row(B)]} select={vi.fn()} limit={20} /></QueryClientProvider></DocsProvider>);
  await screen.findByRole("heading", { name: "Outcome and quality" });
  const details = document.getElementById("analyze-tasks")?.closest("details");
  expect(details?.open).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "Reveal tasks" }));
  const heading = await screen.findByRole("heading", { level: 2, name: "Tasks" });
  const section = heading.closest("section")!;
  expect(stateAtScroll).toEqual({ id: "analyze-tasks", detailsOpen: true, hasTargetHeading: true, hasEarlierHeading: true });
  expect(section.closest("details")?.open).toBe(true);
  expect(document.activeElement).toBe(section);
});

it("keeps a Sector section, nav link, and analyze-sectors docs target inside Show detailed statistics when mixAxes is empty", async () => {
  const sectors = { gate: { ok: true, tasks: 100, labelled: 36, sectors: 3, min_tasks: 30, min_sectors: 3, thin: 5 }, axes: [], cross: [] };
  serve({ board: { ...stored, sectors } });
  Element.prototype.scrollIntoView = vi.fn();
  /** Trigger DocsProvider.showInApp for analyze-sectors when all sector cards are folded. */
  function RevealSector() {
    const docs = useDocs();
    return <button type="button" onClick={() => docs.showInApp("analyze-sectors")}>Reveal sectors</button>;
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<DocsProvider><RevealSector /><QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={[row(A), row(B)]} select={vi.fn()} limit={20} /></QueryClientProvider></DocsProvider>);
  await screen.findByRole("heading", { name: "Outcome and quality" });
  const nav = screen.getByRole("navigation", { name: "Sectors" });
  const navLink = within(nav).getByRole("link", { name: "Sector" });
  expect(navLink.getAttribute("href")).toBe("#analyze-sectors");
  const section = view.container.querySelector("section#analyze-sectors[data-docs-target='analyze-sectors']");
  expect(section).not.toBeNull();
  const details = section!.closest("details");
  expect(details?.open).toBe(false);
  expect(screen.getAllByRole("heading", { name: /^Where the order changes/ })).toHaveLength(1);
  // A board with no axis has no mark, so the marks card is left off.
  expect(screen.queryByRole("heading", { name: /^Strong and weak sectors/ })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Reveal sectors" }));
  expect(details?.open).toBe(true);
  expect(document.activeElement).toBe(section);
  fireEvent.click(await screen.findByText("Hide detailed statistics"));
  expect(details?.open).toBe(false);
  fireEvent.click(navLink);
  expect(details?.open).toBe(true);
});

it("renders Agreement with a reference judge in Grader agreement when comparable pairs exist, and lists it under Not measurable yet otherwise", async () => {
  const judging = {
    judges: [{ judge: "codex gpt-6-luna", grades: 5, runs: 5 }, { judge: "claude-code claude-haiku-5-5", grades: 5, runs: 5 }],
    pairs: [],
    retest: [],
    fleiss: null,
    groups: [],
    reference_agreement: [
      {
        reference: "codex gpt-6-luna",
        threshold: 0.5,
        candidates: [{ judge: "claude-code claude-haiku-5-5", runs: 5, reference_positive: 3, reference_negative: 2, roc_auc: 0.75, precision: 0.67, recall: 0.67 }],
      },
    ],
  };
  serve({ board: { ...stored, stats: { ...stored.stats, judging } } });
  mount([]);
  fireEvent.click(await screen.findByText("Show detailed statistics"));
  const section = screen.getByRole("region", { name: "Grader agreement" });
  const heading = within(section).getByRole("heading", { level: 3, name: /^Agreement with a reference judge/ });
  expect(heading.firstChild?.textContent).toBe("Agreement with a reference judge");
  const missingCard = within(section).getByRole("heading", { level: 3, name: /^Not measurable yet/ }).closest("article")!;
  expect(within(missingCard).queryByText(/Agreement with a reference judge/)).toBeNull();

  cleanup();
  serve({ board: { ...stored, stats: { ...stored.stats, judging: { ...judging, reference_agreement: [] } } } });
  mount([]);
  fireEvent.click(await screen.findByText("Show detailed statistics"));
  const emptySection = screen.getByRole("region", { name: "Grader agreement" });
  expect(within(emptySection).queryByRole("heading", { level: 3, name: /Agreement with a reference judge/ })).toBeNull();
  const emptyMissing = within(emptySection).getByRole("heading", { level: 3, name: /^Not measurable yet/ }).closest("article")!;
  expect(within(emptyMissing).getByText(/Agreement with a reference judge/)).toBeTruthy();
});

it("shows a one-group board as figures a click and a keyboard reach, under a header in the singular", async () => {
  // Its tasks' wall times differ, since Ranked leaves out a measure that holds one value on every task.
  const cells = stored.cells.filter((c) => c.config === "c0").map((c, i) => (c.key === "wall_seconds" ? { ...c, mean: 60 + i, lo: 60 + i, hi: 60 + i } : c));
  serve({ board: { ...stored, configurations: [A], configs: stored.configs.filter((r) => r.config === "c0"), cells } });
  const select = mount([]);
  const card = within(await screen.findByRole("region", { name: "Time and speed" })).getByRole("heading", { name: /^Ranked/ }).closest("article")!;
  expect(document.body.textContent).toContain("1 run group,");
  const figure = within(card).getByRole("group", { name: "Ranked" });
  expect(within(card).queryByRole("img")).toBeNull();
  expect([...figure.querySelectorAll("dd")].map((d) => d.textContent)).toContain("60 s");
  const name = within(figure).getByRole("button", { name: labelFor(A) });
  name.focus();
  expect(name).toHaveFocus();
  await userEvent.keyboard("{Enter}");
  expect(select).toHaveBeenCalledWith([row(A)]);
});

/** A published custom benchmark's Standard selection, whose shared answer the replica may hold. */
const SHARED = { ...SOURCE, shared: true } as const;
/** The status the API stores for a public selection's grant, as `_status` writes it for the stand-in reader. */
const GRANT_STATUS = { board_id: STATUS.board_id, judge_board_id: null, computed_at: "2026-12-21T10:00:00+00:00", scores_updating: false,
  scores_stale: false, run_in_progress: false, building: false, regrades: stored.stats.regrades, judging: null, invented_claims: null };
/** One replicated grant row: its stored status and the board's parts. */
const grant = (status: Record<string, unknown> = GRANT_STATUS) => ({ status, parts: [{ part: '["board"]', digest: "g1", content: stored }], judgeParts: [] });
/** The shared Standard board under *client*, rendered again on each call so a changed replica answer shows. */
const sharedBoard = (client: QueryClient, source: Parameters<typeof AnalyzeBoard>[0]["source"] = SHARED, rows?: Parameters<typeof AnalyzeBoard>[0]["rows"]) =>
  <QueryClientProvider client={client}><AnalyzeBoard source={source} rows={rows} userId="reader" selected={[row(A)]} select={vi.fn()} limit={20} /></QueryClientProvider>;
/** A fresh query client that does not retry. */
const freshClient = () => new QueryClient({ defaultOptions: { queries: { retry: false } } });
/** Answer every request with *body* at *status*. */
const answer = (fetchMock: ReturnType<typeof serve>, body: unknown, status = 200) =>
  fetchMock.mockImplementation(async () => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } }));
const SHARED_STATUS = apiUrl(`/custom-benchmarks/${BENCHMARK}/analyze/status?group_id=${GROUP}&include_pending=true`);

it("draws a dataset board's authorized grant with zero REST calls, keeps charts on rebuild, and hides on withdrawal", async () => {
  const datasetSource = { kind: "dataset", id: BENCHMARK, groupId: GROUP, partitionId: "" } as const;
  const datasetStatus = apiUrl(`/datasets/${BENCHMARK}/analyze/status?group_id=${GROUP}&include_pending=true`);
  const fetchMock = serve({}, 404);
  zero.shared = { grant: { ...grant(), channel: "authorized" }, state: undefined };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client, datasetSource));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(fetchMock).not.toHaveBeenCalled();
  expect(zero.sharedReads.some(Boolean)).toBe(true);
  zero.shared = { grant: { zeroReadRevokedAt: 1 }, state: { waiting: true }, withdrawn: true };
  rerender(sharedBoard(client, datasetSource));
  expect(screen.getByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(screen.getByText("Scores are being recalculated; this board refreshes when the new statistics are stored.")).toBeTruthy();
  expect(fetchMock).not.toHaveBeenCalled();
  zero.shared = { grant: { zeroReadRevokedAt: 2 }, state: undefined, withdrawn: true };
  rerender(sharedBoard(client, datasetSource));
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
  expect((await screen.findByRole("alert")).textContent).toBe("no statistics stored for this group yet");
  expect(urls(fetchMock)).toEqual([datasetStatus]);
});

it("draws a private custom benchmark's authorized grant with zero REST calls, keeps charts on rebuild, and hides on withdrawal", async () => {
  const fetchMock = serve({}, 404);
  zero.shared = { grant: { ...grant(), channel: "authorized" }, state: undefined };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client, SOURCE));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(fetchMock).not.toHaveBeenCalled();
  zero.shared = { grant: { zeroReadRevokedAt: 1 }, state: { waiting: true }, withdrawn: true };
  rerender(sharedBoard(client, SOURCE));
  expect(screen.getByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(screen.getByText("Scores are being recalculated; this board refreshes when the new statistics are stored.")).toBeTruthy();
  expect(fetchMock).not.toHaveBeenCalled();
  zero.shared = { grant: { zeroReadRevokedAt: 2 }, state: undefined, withdrawn: true };
  rerender(sharedBoard(client, SOURCE));
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
  expect((await screen.findByRole("alert")).textContent).toBe("no statistics stored for this group yet");
  expect(urls(fetchMock)).toEqual([SHARED_STATUS]);
});

it("hides a withdrawn public grant while authorized grant syncs, then draws the replacement authorized grant with zero REST calls", async () => {
  const fetchMock = serve({}, 404);
  zero.shared = { grant: { ...grant(), channel: "public" }, state: undefined, withdrawn: false };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(fetchMock).not.toHaveBeenCalled();
  // Public grant withdrawn while authorized channel is syncing -> board is masked immediately.
  zero.shared = { grant: ZERO_PENDING, state: { waiting: false }, withdrawn: true };
  rerender(sharedBoard(client));
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
  expect(fetchMock).not.toHaveBeenCalled();
  // Replacement authorized grant arrives (even if a caller still carries withdrawn: true) -> draws immediately without REST.
  zero.shared = { grant: { ...grant(), channel: "authorized" }, state: undefined, withdrawn: true };
  rerender(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(fetchMock).not.toHaveBeenCalled();
});

it("draws a shared selection's grant from the replica with no status or board read", async () => {
  const fetchMock = serve();
  zero.shared = { grant: grant(), state: undefined };
  render(sharedBoard(freshClient()));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(screen.getByText(`Calculated ${new Date(GRANT_STATUS.computed_at).toLocaleString()}`)).toBeTruthy();
  expect(fetchMock).not.toHaveBeenCalled();
});

it("shows a building grant, or an outcome still waiting, as being built without asking the API", async () => {
  const fetchMock = serve();
  zero.shared = { grant: grant({ ...GRANT_STATUS, building: true }), state: undefined };
  render(sharedBoard(freshClient()));
  expect((await screen.findByRole("status")).textContent).toBe("Building this board…");
  cleanup();
  zero.shared = { grant: undefined, state: { waiting: true } };
  render(sharedBoard(freshClient()));
  expect((await screen.findByRole("status")).textContent).toBe("Building this board…");
  expect(fetchMock).not.toHaveBeenCalled();
});

it("asks for a pending answer when the replica holds no grant, and draws the grant once it arrives", async () => {
  const fetchMock = serve();
  answer(fetchMock, { kind: "pending" });
  zero.shared = { grant: undefined, state: undefined };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client));
  expect((await screen.findByRole("status")).textContent).toBe("Building this board; reload in a moment to see it.");
  expect(urls(fetchMock)).toEqual([SHARED_STATUS]);
  zero.shared = { grant: grant(), state: undefined };
  rerender(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(urls(fetchMock)).toEqual([SHARED_STATUS]);
});

it("reads the stored answer and its board over REST, as old clients do, while the replica is unavailable", async () => {
  const fetchMock = serve();
  zero.shared = { grant: undefined, state: undefined };
  render(sharedBoard(freshClient()));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(urls(fetchMock)).toEqual([SHARED_STATUS, apiUrl(`/custom-benchmarks/${BENCHMARK}/analyze?group_id=${GROUP}`)]);
});

it("names a shared model setup's status read with both opt-ins", async () => {
  const fetchMock = serve();
  zero.shared = { grant: undefined, state: undefined };
  const settingsId = "22222222-2222-4222-8222-222222222222";
  render(sharedBoard(freshClient(), { kind: "custom", id: BENCHMARK, settingsId, shared: true }));
  await screen.findByRole("heading", { name: "Outcome and quality" });
  expect(urls(fetchMock)[0]).toBe(apiUrl(`/custom-benchmarks/${BENCHMARK}/analyze/status?settings_id=${settingsId}&include_refusal=true&include_pending=true`));
});

it("hides a withdrawn grant at once, asks once per withdrawal, and draws a restored grant", async () => {
  const fetchMock = serve({}, 404);
  zero.shared = { grant: grant(), state: undefined };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  zero.shared = { grant: { zeroReadRevokedAt: 1 }, state: undefined };
  rerender(sharedBoard(client));
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
  expect((await screen.findByRole("alert")).textContent).toBe("no statistics stored for this group yet");
  expect(urls(fetchMock)).toEqual([SHARED_STATUS]);
  zero.shared = { grant: { zeroReadRevokedAt: 2 }, state: undefined };
  rerender(sharedBoard(client));
  await waitFor(() => expect(urls(fetchMock)).toEqual([SHARED_STATUS, SHARED_STATUS]));
  expect((await screen.findByRole("alert")).textContent).toBe("no statistics stored for this group yet");
  zero.shared = { grant: grant(), state: undefined };
  rerender(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(fetchMock).toHaveBeenCalledTimes(2);
});

const RECALCULATING = "Scores are being recalculated; this board refreshes when the new statistics are stored.";

it("keeps the charts and says they are being recalculated while a rebuild withdraws a grant and leaves it waiting, until the next grant", async () => {
  const fetchMock = serve();
  zero.shared = { grant: grant(), state: undefined };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(screen.queryByText(RECALCULATING)).toBeNull();
  zero.shared = { grant: { zeroReadRevokedAt: 1 }, state: { waiting: true } };
  rerender(sharedBoard(client));
  expect(screen.getByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(screen.getByText(RECALCULATING)).toBeTruthy();
  expect(screen.getByText(`Calculated ${new Date(GRANT_STATUS.computed_at).toLocaleString()}`)).toBeTruthy();
  const rebuilt = "2026-09-09T09:09:09Z";
  zero.shared = { grant: grant({ ...GRANT_STATUS, computed_at: rebuilt }), state: undefined };
  rerender(sharedBoard(client));
  expect(screen.getByText(`Calculated ${new Date(rebuilt).toLocaleString()}`)).toBeTruthy();
  expect(screen.queryByText(RECALCULATING)).toBeNull();
  expect(fetchMock).not.toHaveBeenCalled();
});

it("hides the kept charts at once when access ends while a rebuild waits, and a later wait does not bring them back", async () => {
  const fetchMock = serve({}, 404);
  zero.shared = { grant: grant(), state: undefined };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  zero.shared = { grant: { zeroReadRevokedAt: 1 }, state: { waiting: true } };
  rerender(sharedBoard(client));
  expect(screen.getByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  zero.shared = { grant: { zeroReadRevokedAt: 1 }, state: { zeroReadRevokedAt: 2 } };
  rerender(sharedBoard(client));
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
  expect(screen.queryByText(RECALCULATING)).toBeNull();
  expect((await screen.findByRole("alert")).textContent).toBe("no statistics stored for this group yet");
  zero.shared = { grant: { zeroReadRevokedAt: 1 }, state: { waiting: true } };
  rerender(sharedBoard(client));
  expect((await screen.findByRole("status")).textContent).toBe("Building this board…");
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
  expect(urls(fetchMock)).toEqual([SHARED_STATUS]);
});

it("asks once for a shared answer withdrawn by a rebuild, though the rows show the new build while it is prepared", async () => {
  const fetchMock = serve();
  answer(fetchMock, { kind: "pending" });
  zero.shared = { grant: grant(), state: undefined };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client, SHARED, { at: 1, named: true, updating: false }));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  zero.shared = { grant: { zeroReadRevokedAt: 1 }, state: undefined };
  rerender(sharedBoard(client, SHARED, { at: 1, named: true, updating: false }));
  await screen.findByText(/Building this board/);
  await act(async () => { rerender(sharedBoard(client, SHARED, { at: 2, named: true, updating: false })); });
  zero.shared = { grant: grant(), state: undefined };
  rerender(sharedBoard(client, SHARED, { at: 2, named: true, updating: false }));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(urls(fetchMock)).toEqual([SHARED_STATUS]);
});

it("lets a delivered grant win over a status read still in flight", async () => {
  const fetchMock = serve();
  let late: (response: Response) => void = () => {};
  fetchMock.mockImplementation(() => new Promise<Response>((resolve) => { late = resolve; }));
  zero.shared = { grant: undefined, state: undefined };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client));
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
  zero.shared = { grant: grant(), state: undefined };
  rerender(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  await act(async () => { late(new Response(JSON.stringify({ kind: "pending" }), { status: 200, headers: { "content-type": "application/json" } })); });
  expect(screen.getByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(screen.queryByText(/Building this board/)).toBeNull();
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("asks again at each new replica answer rather than keeping a pending answer", async () => {
  const fetchMock = serve();
  answer(fetchMock, { kind: "pending" });
  zero.shared = { grant: undefined, state: undefined };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client));
  await screen.findByText(/Building this board/);
  answer(fetchMock, { ...STATUS, board: stored, judge: null });
  zero.shared = { grant: undefined, state: { waiting: false } };
  rerender(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(urls(fetchMock)).toEqual([SHARED_STATUS, SHARED_STATUS, apiUrl(`/custom-benchmarks/${BENCHMARK}/analyze?group_id=${GROUP}`)]);
});

it("draws a grant over a board read the viewer was refused at the same calculation time", async () => {
  const fetchMock = serve();
  const boardUrl = apiUrl(`/custom-benchmarks/${BENCHMARK}/analyze?group_id=${GROUP}`);
  fetchMock.mockImplementation(async (input) => String(input) === boardUrl
    ? new Response(JSON.stringify({ detail: "no statistics stored for this group yet" }), { status: 404, headers: { "content-type": "application/json" } })
    : new Response(JSON.stringify({ ...STATUS, computed_at: GRANT_STATUS.computed_at }), { status: 200, headers: { "content-type": "application/json" } }));
  zero.shared = { grant: undefined, state: undefined };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client));
  expect((await screen.findByRole("alert")).textContent).toBe("no statistics stored for this group yet");
  zero.shared = { grant: grant(), state: undefined };
  rerender(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(urls(fetchMock)).toEqual([SHARED_STATUS, boardUrl]);
});

it("draws a shared Standard board's judge pairing from the grant's own parts", async () => {
  const fetchMock = serve();
  const judgeBoardId = "33333333-3333-4333-8333-333333333333";
  zero.shared = { grant: { ...grant({ ...GRANT_STATUS, judge_board_id: judgeBoardId }),
    judgeParts: [{ part: '["board"]', digest: "j1", content: { pairs: [{ a: "recall", b: "review",
      configs: [{ config: stored.configurations[0].id, a: 0.8, b: 0.7 }], cases: [[0.8, 0.7]], config_level: null, case_level: null }] } }] }, state: undefined };
  render(sharedBoard(freshClient()));
  fireEvent.click(await screen.findByText("Show detailed statistics"));
  expect(await screen.findByRole("button", { name: "About Two graders, side by side" })).toBeTruthy();
  expect(fetchMock).not.toHaveBeenCalled();
});

it("reads a grant's board over REST when the judge it names has no parts, or only its mark, in the grant", async () => {
  const judge_board_id = "33333333-3333-4333-8333-333333333333";
  const boardUrl = apiUrl(`/custom-benchmarks/${BENCHMARK}/analyze?group_id=${GROUP}`);
  for (const judgeParts of [[], [{ part: BOARD_MARK, digest: "j0", content: { why: "data" } }]]) {
    const fetchMock = serve();
    answer(fetchMock, { ...GRANT_STATUS, judge_board_id, board: stored, judge: null });
    zero.shared = { grant: { ...grant({ ...GRANT_STATUS, judge_board_id }), judgeParts }, state: undefined };
    render(sharedBoard(freshClient()));
    expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
    expect(urls(fetchMock)).toEqual([boardUrl]);
    cleanup();
  }
});

it("shows a mark the kept grant's parts gain or lose before its stored status is rewritten, with no read", async () => {
  const fetchMock = serve();
  const calculated = `Calculated ${new Date(GRANT_STATUS.computed_at).toLocaleString()}`;
  const marked = (why: string) => ({ ...grant(), parts: [...grant().parts, { part: BOARD_MARK, digest: "m1", content: { why } }] });
  zero.shared = { grant: grant(), state: undefined };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client));
  expect(await screen.findByText(calculated)).toBeTruthy();
  expect(screen.queryByText(/Scores are being recalculated/)).toBeNull();
  zero.shared = { grant: marked("data"), state: undefined };
  rerender(sharedBoard(client));
  expect((await screen.findByText(/Scores are being recalculated/)).textContent).toBe("Scores are being recalculated; this board refreshes when the new statistics are stored.");
  zero.shared = { grant: marked("score"), state: undefined };
  rerender(sharedBoard(client));
  expect(await screen.findByText(/A run is in progress/)).toBeTruthy();
  expect(screen.queryByText(/Scores are being recalculated/)).toBeNull();
  zero.shared = { grant: grant(), state: undefined };
  rerender(sharedBoard(client));
  await waitFor(() => expect(screen.queryByText(/A run is in progress|Scores are being recalculated/)).toBeNull());
  expect(screen.getByText(calculated)).toBeTruthy();
  expect(fetchMock).not.toHaveBeenCalled();
});

it("reads a grant's board over REST afresh when its parts are not drawn, past the viewer's earlier refusal", async () => {
  const fetchMock = serve();
  const boardUrl = apiUrl(`/custom-benchmarks/${BENCHMARK}/analyze?group_id=${GROUP}`);
  let granted = false;
  fetchMock.mockImplementation(async (input) => String(input) === boardUrl
    ? new Response(JSON.stringify(granted ? { ...GRANT_STATUS, board: stored, judge: null } : { detail: "no statistics stored for this group yet" }),
      { status: granted ? 200 : 404, headers: { "content-type": "application/json" } })
    : new Response(JSON.stringify({ ...STATUS, computed_at: GRANT_STATUS.computed_at }), { status: 200, headers: { "content-type": "application/json" } }));
  zero.shared = { grant: undefined, state: undefined };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client));
  expect((await screen.findByRole("alert")).textContent).toBe("no statistics stored for this group yet");
  granted = true;
  zero.shared = { grant: { ...grant(), parts: [] }, state: undefined };
  rerender(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(urls(fetchMock)).toEqual([SHARED_STATUS, boardUrl, boardUrl]);
});

it("shows no kept body once a withdrawn answer stops waiting, while its status read waits or is refused, and redraws the restored grant", async () => {
  const fetchMock = serve();
  const boardUrl = apiUrl(`/custom-benchmarks/${BENCHMARK}/analyze?group_id=${GROUP}`);
  const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
  let late: (response: Response) => void = () => {};
  let withdrawn = false;
  fetchMock.mockImplementation((input) => String(input) === boardUrl ? Promise.resolve(json({ ...STATUS, computed_at: GRANT_STATUS.computed_at, board: stored, judge: null }))
    : withdrawn ? new Promise<Response>((resolve) => { late = resolve; }) : Promise.resolve(json({ ...STATUS, computed_at: GRANT_STATUS.computed_at })));
  zero.shared = { grant: undefined, state: undefined };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  zero.shared = { grant: grant(), state: undefined };
  rerender(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  withdrawn = true;
  zero.shared = { grant: { zeroReadRevokedAt: 1 }, state: { waiting: true } };
  rerender(sharedBoard(client));
  expect(screen.getByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  zero.shared = { grant: { zeroReadRevokedAt: 1 }, state: undefined };
  rerender(sharedBoard(client));
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
  await waitFor(() => expect(urls(fetchMock)).toEqual([SHARED_STATUS, boardUrl, SHARED_STATUS]));
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
  await act(async () => { late(json({ detail: "no statistics stored for this group yet" }, 404)); });
  expect((await screen.findByRole("alert")).textContent).toBe("no statistics stored for this group yet");
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
  zero.shared = { grant: grant(), state: undefined };
  rerender(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(urls(fetchMock)).toEqual([SHARED_STATUS, boardUrl, SHARED_STATUS]);
});

it("draws a grant whose parts arrive after its own REST read was refused at the same calculation time", async () => {
  const fetchMock = serve();
  const boardUrl = apiUrl(`/custom-benchmarks/${BENCHMARK}/analyze?group_id=${GROUP}`);
  answer(fetchMock, { detail: "no statistics stored for this group yet" }, 404);
  zero.shared = { grant: { ...grant(), parts: [] }, state: undefined };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client));
  expect((await screen.findByRole("alert")).textContent).toBe("no statistics stored for this group yet");
  zero.shared = { grant: grant(), state: undefined };
  rerender(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(urls(fetchMock)).toEqual([boardUrl]);
});

it("drops the kept board when an undrawn grant's REST read is refused, so a rebuild then shows as building", async () => {
  const fetchMock = serve();
  const boardUrl = apiUrl(`/custom-benchmarks/${BENCHMARK}/analyze?group_id=${GROUP}`);
  zero.shared = { grant: undefined, state: undefined };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  answer(fetchMock, { detail: "no statistics stored for this group yet" }, 404);
  zero.shared = { grant: { ...grant(), parts: [] }, state: undefined };
  rerender(sharedBoard(client));
  expect((await screen.findByRole("alert")).textContent).toBe("no statistics stored for this group yet");
  zero.shared = { grant: grant({ ...GRANT_STATUS, building: true }), state: undefined };
  rerender(sharedBoard(client));
  expect((await screen.findByRole("status")).textContent).toBe("Building this board…");
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
  expect(urls(fetchMock)).toEqual([SHARED_STATUS, boardUrl, boardUrl]);
});

/** Serve the board read *board* and the status read *status*, each a body or a status code with the not-found detail. */
const route = (fetchMock: ReturnType<typeof serve>, board: () => unknown, status: () => unknown) => {
  const boardUrl = apiUrl(`/custom-benchmarks/${BENCHMARK}/analyze?group_id=${GROUP}`);
  fetchMock.mockImplementation(async (input) => {
    const body = String(input) === boardUrl ? board() : status();
    return typeof body === "number" ? new Response(JSON.stringify({ detail: "no statistics stored for this group yet" }), { status: body, headers: { "content-type": "application/json" } })
      : new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
  });
  return boardUrl;
};

it("never draws an undrawn grant's cached REST body once that grant is withdrawn and comes back building at the same time", async () => {
  const fetchMock = serve();
  const boardUrl = route(fetchMock, () => ({ ...GRANT_STATUS, board: stored, judge: null }), () => ({ kind: "pending" }));
  zero.shared = { grant: { ...grant(), parts: [] }, state: undefined };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  zero.shared = { grant: { zeroReadRevokedAt: 1 }, state: undefined };
  rerender(sharedBoard(client));
  expect(await screen.findByText("Building this board; reload in a moment to see it.")).toBeTruthy();
  zero.shared = { grant: { ...grant({ ...GRANT_STATUS, building: true }), parts: [] }, state: undefined };
  rerender(sharedBoard(client));
  expect((await screen.findByRole("status")).textContent).toBe("Building this board…");
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
  expect(urls(fetchMock)).toEqual([boardUrl, SHARED_STATUS]);
});

it("reads the viewer's own board afresh after a withdrawn grant at the same time, and the grant again without a read", async () => {
  const fetchMock = serve();
  const boardUrl = route(fetchMock, () => ({ ...STATUS, computed_at: GRANT_STATUS.computed_at, board: stored, judge: null }),
    () => ({ ...STATUS, computed_at: GRANT_STATUS.computed_at }));
  zero.shared = { grant: grant(), state: undefined };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  zero.shared = { grant: { zeroReadRevokedAt: 1 }, state: undefined };
  rerender(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  await waitFor(() => expect(urls(fetchMock)).toEqual([SHARED_STATUS, boardUrl]));
  zero.shared = { grant: grant(), state: undefined };
  rerender(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(urls(fetchMock)).toEqual([SHARED_STATUS, boardUrl]);
});

it("falls back to REST when a drawn grant's parts go missing at the same time, and back to the grant once they return", async () => {
  const fetchMock = serve();
  const boardUrl = route(fetchMock, () => ({ ...GRANT_STATUS, board: stored, judge: null }), () => 404);
  zero.shared = { grant: grant(), state: undefined };
  const client = freshClient();
  const { rerender } = render(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  zero.shared = { grant: { ...grant(), parts: [] }, state: undefined };
  rerender(sharedBoard(client));
  await waitFor(() => expect(urls(fetchMock)).toEqual([boardUrl]));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  zero.shared = { grant: grant(), state: undefined };
  rerender(sharedBoard(client));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(urls(fetchMock)).toEqual([boardUrl]);
});

it("answers nothing from the viewer's own status while a shared outcome waits, and asks the API nothing", async () => {
  const fetchMock = serve();
  zero.shared = { grant: undefined, state: undefined };
  const client = freshClient();
  const { result, rerender } = renderHook(() => useAnalyzeBoardStatus(SHARED, "reader"),
    { wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider> });
  await waitFor(() => expect(result.current.data?.board_id).toBe(STATUS.board_id));
  zero.shared = { grant: undefined, state: { waiting: true } };
  rerender();
  expect(result.current.data).toBeUndefined();
  expect(result.current.pending).toBe(true);
  await act(async () => { await result.current.refetch(); });
  expect(result.current.data).toBeUndefined();
  expect(urls(fetchMock)).toEqual([SHARED_STATUS]);
});

it("keeps the drawn board through a waiting outcome only for the same viewer and selection", async () => {
  const fetchMock = serve();
  zero.shared = { grant: undefined, state: undefined };
  const client = freshClient();
  /** The shared board for *userId* on *groupId*. */
  const view = (userId: string, groupId = GROUP) => <QueryClientProvider client={client}>
    <AnalyzeBoard source={{ ...SHARED, groupId }} userId={userId} selected={[row(A)]} select={vi.fn()} limit={20} /></QueryClientProvider>;
  const { rerender } = render(view("reader"));
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  const asked = urls(fetchMock).length;
  zero.shared = { grant: undefined, state: { waiting: true } };
  rerender(view("reader"));
  expect(screen.getByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  rerender(view("someone-else"));
  expect((await screen.findByRole("status")).textContent).toBe("Building this board…");
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
  rerender(view("reader", "44444444-4444-4444-8444-444444444444"));
  expect((await screen.findByRole("status")).textContent).toBe("Building this board…");
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
  expect(urls(fetchMock)).toHaveLength(asked);
});

it.each([["", false], [" in a view opened after every read was asked again with none open", true]])("never draws a stale cached REST answer from before a grant once the replica stops answering, and draws the next stored answer%s", async (_, refetchAll) => {
  const fetchMock = serve();
  const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
  const statusUrl = SHARED_STATUS;
  let hold = false;
  let late: (response: Response) => void = () => {};
  let current = STATUS;
  fetchMock.mockImplementation((input) => String(input) === statusUrl && hold
    ? new Promise<Response>((resolve) => { late = resolve; }) : Promise.resolve(json({ ...current, board: stored, judge: null })));
  const old = `Calculated ${new Date(STATUS.computed_at).toLocaleString()}`;
  const granted = `Calculated ${new Date(GRANT_STATUS.computed_at).toLocaleString()}`;
  zero.shared = { grant: undefined, state: undefined };
  const client = freshClient();
  const { rerender, unmount } = render(sharedBoard(client));
  expect(await screen.findByText(old)).toBeTruthy();
  zero.shared = { grant: grant(), state: undefined };
  rerender(sharedBoard(client));
  expect(await screen.findByText(granted)).toBeTruthy();
  hold = true;
  zero.shared = { grant: undefined, state: undefined };
  if (refetchAll) {
    unmount();
    hold = false;
    await act(async () => { await client.refetchQueries(); });
    hold = true;
    render(sharedBoard(client));
  } else rerender(sharedBoard(client));
  await waitFor(() => expect(urls(fetchMock).filter((url) => url === statusUrl)).toHaveLength(refetchAll ? 3 : 2));
  expect(screen.queryByText(old)).toBeNull();
  await act(async () => { late(json({ kind: "pending" })); });
  expect(screen.queryByText(old)).toBeNull();
  expect(screen.queryByText(granted)).toBeNull();
  expect((await screen.findByRole("status")).textContent).toBe("Building this board; reload in a moment to see it.");
  // The stored rebuild lands and the status is read again, as its live event asks.
  hold = false;
  current = { ...STATUS, computed_at: "2026-12-22T09:00:00Z" };
  await act(async () => { await client.refetchQueries({ predicate: (query) => query.queryKey.includes("status") }); });
  expect(await screen.findByText(`Calculated ${new Date(current.computed_at).toLocaleString()}`)).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(screen.queryByText(old)).toBeNull();
  expect(screen.queryByText(granted)).toBeNull();
});

it("keeps the first add when a second made before the redraw would pass the limit", async () => {
  serve();
  let written: string[] = [];
  mount([], vi.fn((ids: string[]) => { written = ids; }), 1, () => written);
  await userEvent.setup().click(await screen.findByRole("button", { name: "+ Add run group" }));
  // The page's limit is 20 and 1 stands for it here: as with a seventh add at a limit of six, the add past it is dropped.
  const boxes = [A, B].map((config) => screen.getByRole("checkbox", { name: labelFor(config) }));
  act(() => { boxes.forEach((box) => { fireEvent.click(box); }); });
  expect(written).toEqual([row(A)]);
});

/** The status one build answers, stored at *at*; the board read's fields ride along, as in `serve`. */
const buildAt = (at: string) => ({ ...STATUS, computed_at: at, board: stored, judge: null });
const OLD_BUILD = STATUS.computed_at, NEW_BUILD = "2026-10-23T15:00:00+00:00";
/** The line a board drawn from the build stored at *at* shows. */
const calculatedLine = (at: string) => `Calculated ${new Date(at).toLocaleString()}`;

/** Hold every status read until the test answers it, in order; board reads answer at once. */
function holdStatus() {
  const held: { url: string; answer: (body: object) => Promise<void> }[] = [];
  const fetchMock = serve();
  /** One JSON answer. */
  const json = (body: object) => new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
  fetchMock.mockImplementation((input) => !String(input).includes("/status") ? Promise.resolve(json(buildAt(NEW_BUILD)))
    : new Promise((resolve) => { held.push({ url: String(input), answer: (body) => act(async () => { resolve(json(body)); await new Promise((done) => setTimeout(done)); }) }); }));
  return held;
}

/** A board whose rows come from the build stored at *at*. */
const rowsAt = (client: QueryClient, at: string, groupId: string = GROUP) => <QueryClientProvider client={client}>
  <AnalyzeBoard source={{ ...SOURCE, groupId }} rows={{ at: Date.parse(at), named: true, updating: false }} userId="owner" selected={[row(A)]} select={vi.fn()} limit={20} /></QueryClientProvider>;

it("reads the status again when its rows show a new build while the first status read still runs", async () => {
  const held = holdStatus();
  const client = freshClient();
  const { rerender } = render(rowsAt(client, OLD_BUILD));
  rerender(rowsAt(client, NEW_BUILD));
  expect(held, "READ_BESIDE_THE_FIRST").toHaveLength(1);
  await held[0].answer({ ...buildAt(OLD_BUILD), scores_updating: true });
  expect(held, "ASK_LOST").toHaveLength(2);
  await held[1].answer(buildAt(NEW_BUILD));
  expect(await screen.findByText(calculatedLine(NEW_BUILD))).toBeTruthy();
  expect(screen.queryByText(/Scores are being recalculated/)).toBeNull();
  expect(held).toHaveLength(2);
});

it("reads the status again when its parts show a new build while a new revision's first status read still runs", async () => {
  const held = holdStatus();
  const client = freshClient();
  /** The board's parts at *digest*, as the replica delivers them. */
  const partsAt = (digest: string) => [{ part: '["board"]', digest, content: stored }];
  zero.parts = partsAt("old");
  const { rerender } = render(boardAt(client, 1));
  await held[0].answer({ ...buildAt(OLD_BUILD), replicated: true });
  expect(await screen.findByText(calculatedLine(OLD_BUILD))).toBeTruthy();
  rerender(boardAt(client, 2));
  zero.parts = partsAt("new");
  rerender(boardAt(client, 2));
  expect(held, "READ_BESIDE_THE_FIRST").toHaveLength(2);
  await held[1].answer({ ...buildAt(OLD_BUILD), replicated: true });
  expect(held, "ASK_LOST").toHaveLength(3);
  await held[2].answer({ ...buildAt(NEW_BUILD), replicated: true });
  expect(await screen.findByText(calculatedLine(NEW_BUILD))).toBeTruthy();
  expect(held).toHaveLength(3);
});

it.each(["parts", "rows"] as const)("reads the status once for a build its %s show just before both do", async (first) => {
  const held = holdStatus();
  const client = freshClient();
  /** Show the build stored at *at* in the board's parts, its rows or both. */
  const show = (parts: string, rows: string) => { zero.parts = [{ part: '["board"]', digest: parts, content: stored }]; return rowsAt(client, rows); };
  const { rerender } = render(show(OLD_BUILD, OLD_BUILD));
  await held[0].answer({ ...buildAt(OLD_BUILD), replicated: true });
  rerender(first === "parts" ? show(NEW_BUILD, OLD_BUILD) : show(OLD_BUILD, NEW_BUILD));
  rerender(show(NEW_BUILD, NEW_BUILD));
  expect(held, "ASK_LOST").toHaveLength(2);
  await held[1].answer({ ...buildAt(NEW_BUILD), replicated: true });
  expect(await screen.findByText(calculatedLine(NEW_BUILD))).toBeTruthy();
  expect(held, "ASKED_TWICE_FOR_ONE_BUILD").toHaveLength(2);
});

const LATER_BUILD = "2026-10-23T16:00:00+00:00";
const BUILDS = { oldboard: OLD_BUILD, newboard: NEW_BUILD, laterboard: LATER_BUILD };
/** *stored* with every run group's model named after its *build*, so a test can tell whose figures are drawn. */
const storedWith = (build: string) => ({ ...stored, configurations: stored.configurations.map((config) => ({ ...config, model: build })) });
/** The build whose time the page shows, over the build whose figures it draws. */
const drawnBoard = () => [Object.entries(BUILDS).find(([, at]) => screen.queryByText(calculatedLine(at)))?.[0],
  Object.keys(BUILDS).find((build) => screen.queryAllByText(new RegExp(build, "i")).length > 0)].join(" over ");
/** Hold every status and figures read until the test answers it, in order. */
function holdReads() {
  const status: Held[] = [], figures: Held[] = [];
  serve().mockImplementation((input) => new Promise((resolve) => {
    (String(input).includes("/status") ? status : figures).push({ answer: (body) => act(async () => {
      resolve(new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } }));
      await new Promise((done) => setTimeout(done));
    }) });
  }));
  return { status, figures };
}
type Held = { answer: (body: object) => Promise<void> };
/** A board's parts holding *build*'s document, marked as being recalculated or not. */
const partsOf = (build: string, marked = false): BoardPart[] => [{ part: '["board"]', digest: build, content: storedWith(build) }, ...(marked ? [{ part: '["stale"]', digest: "mark", content: { why: "dirty" } }] : [])];
/** `parts_digest` for the whole-board parts of *build*. */
const digestOf = (build: string) => wholePartsDigest(partsOf(build), null);

it("draws a new build's figures over REST under its time while the live copy keeps the parts from before it", async () => {
  const { status, figures } = holdReads();
  const client = freshClient();
  visitFresh("/datasets/demo?tab=benchmark&view=analyze");
  const [dOld, dNew, dLater] = [digestOf("oldboard"), digestOf("newboard"), digestOf("laterboard")];
  zero.parts = partsOf("oldboard", true);
  const { rerender } = render(rowsAt(client, OLD_BUILD));
  await status[0].answer({ ...buildAt(OLD_BUILD), replicated: true, parts_digest: dOld });
  expect(drawnBoard()).toBe("oldboard over oldboard");
  expect(fallbacks()).toEqual([]);
  // The live copy has stopped, so only the rows tell of the build.
  rerender(rowsAt(client, NEW_BUILD));
  await status[1].answer({ ...buildAt(NEW_BUILD), replicated: true, parts_digest: dNew });
  expect(drawnBoard(), "NEW_TIME_OVER_OLD_FIGURES").toBe("oldboard over oldboard");
  expect(figures).toHaveLength(1);
  await figures[0].answer({ ...buildAt(NEW_BUILD), board: storedWith("newboard") });
  expect(drawnBoard()).toBe("newboard over newboard");
  expect(fallbacks()).toEqual(["analyzeBoards.view: mismatch"]);
  expect(screen.queryByText(/Scores are being recalculated/), "THE_OLD_PARTS_MARK").toBeNull();
  rerender(rowsAt(client, LATER_BUILD));
  await status[2].answer({ ...buildAt(LATER_BUILD), replicated: true, parts_digest: dLater });
  await figures[1].answer({ ...buildAt(LATER_BUILD), board: storedWith("laterboard") });
  expect(drawnBoard(), "A_SECOND_BUILD_MEANWHILE").toBe("laterboard over laterboard");
  // It runs again and catches up one build at a time; only the last one's parts match `parts_digest`.
  zero.parts = partsOf("newboard");
  rerender(rowsAt(client, LATER_BUILD));
  expect(drawnBoard(), "NEW_TIME_OVER_AN_OLDER_BUILDS_PARTS").toBe("laterboard over laterboard");
  zero.parts = partsOf("laterboard", true);
  rerender(rowsAt(client, LATER_BUILD));
  expect(drawnBoard()).toBe("laterboard over laterboard");
  expect(await screen.findByText(/Scores are being recalculated/), "THE_LIVE_COPY_DRAWS_AGAIN").toBeTruthy();
  expect(figures).toHaveLength(2);
  expect(status, "NO_EXTRA_STATUS_ON_CATCHUP").toHaveLength(3);
});

it("keeps REST figures when a first-view rebuild changes only deferred details while aggregate statistics stay equal", async () => {
  const { status, figures } = holdReads();
  const client = freshClient();
  const firstView = (later: string) => ({ ...stored, cells: [], task_field: [], first_view: { cell_range: {}, frontier_tasks: {}, task_values: {}, later } });
  const parts1: BoardPart[] = [{ part: '["board"]', digest: "d1", content: firstView("later-1") }, { part: '["stale"]', digest: "m1", content: { why: "dirty" } }];
  const parts2: BoardPart[] = [{ part: '["board"]', digest: "d2", content: firstView("later-2") }, { part: '["stale"]', digest: "m2", content: { why: "dirty" } }];
  zero.parts = parts1;
  zero.later = [];
  const { rerender } = render(rowsAt(client, OLD_BUILD));
  await status[0].answer({ ...buildAt(OLD_BUILD), replicated: true, parts_digest: viewPartsDigest(parts1, null) });
  expect(screen.getByText(/Scores are being recalculated/)).toBeTruthy();
  expect(figures).toHaveLength(0);
  // Build 2 changes only deferred details (`["board"]` digest moves d1 -> d2) while aggregate stats match REST.
  rerender(rowsAt(client, NEW_BUILD));
  await status[1].answer({ ...buildAt(NEW_BUILD), replicated: true, parts_digest: viewPartsDigest(parts2, null) });
  expect(figures).toHaveLength(1);
  await figures[0].answer({ ...buildAt(NEW_BUILD), board: stored });
  expect(await screen.findByText(calculatedLine(NEW_BUILD))).toBeTruthy();
  // Stale Zero parts (d1) carry a stale mark and old deferred digest: must stay outrun until d2 arrives.
  expect(screen.queryByText(/Scores are being recalculated/), "STALE_FIRST_VIEW_TREATED_AS_CURRENT").toBeNull();
  zero.parts = parts2;
  rerender(rowsAt(client, NEW_BUILD));
  expect(await screen.findByText(/Scores are being recalculated/), "MATCHING_FIRST_VIEW_DRAWS_AGAIN").toBeTruthy();
  expect(status, "NO_EXTRA_STATUS_ON_CATCHUP").toHaveLength(2);
});

it("stays on the live copy after a rebuild that leaves every part as it was, and draws the next one from it", async () => {
  const { status, figures } = holdReads();
  const client = freshClient();
  const [dNew, dLater] = [digestOf("newboard"), digestOf("laterboard")];
  zero.parts = partsOf("newboard");
  const { rerender } = render(rowsAt(client, OLD_BUILD));
  await status[0].answer({ ...buildAt(OLD_BUILD), replicated: true, parts_digest: dNew });
  // Its time moves, its parts do not: `parts_digest` stays identical, so no REST figures read is needed.
  rerender(rowsAt(client, NEW_BUILD));
  await status[1].answer({ ...buildAt(NEW_BUILD), replicated: true, parts_digest: dNew });
  expect(drawnBoard()).toBe("newboard over newboard");
  zero.parts = partsOf("newboard", true);
  rerender(rowsAt(client, NEW_BUILD));
  expect(await screen.findByText(/Scores are being recalculated/), "THE_LIVE_COPYS_MARK").toBeTruthy();
  await status[2].answer({ ...buildAt(NEW_BUILD), replicated: true, scores_updating: true, parts_digest: dNew });
  zero.parts = partsOf("laterboard");
  rerender(rowsAt(client, NEW_BUILD));
  await status[3].answer({ ...buildAt(LATER_BUILD), replicated: true, parts_digest: dLater });
  rerender(rowsAt(client, LATER_BUILD));
  expect(drawnBoard()).toBe("laterboard over laterboard");
  expect(screen.queryByText(/Scores are being recalculated/)).toBeNull();
  expect([status.length, figures.length], "NO_FIGURES_READ_ON_NO_CHANGE_OR_NEXT_BUILD").toEqual([4, 0]);
});

it.each([["its parts, then its rows", ["parts", "status", "rows"]], ["its parts before the status its rows ask for", ["rows", "parts", "status"]], ["its parts just after that status", ["rows", "status", "parts"]]] as const)(
  "draws a new build that shows in %s from the live copy", async (_, order) => {
  const { status, figures } = holdReads();
  const client = freshClient();
  const [dOld, dNew] = [digestOf("oldboard"), digestOf("newboard")];
  zero.parts = partsOf("oldboard");
  let rows = OLD_BUILD;
  const { rerender } = render(rowsAt(client, rows));
  await status[0].answer({ ...buildAt(OLD_BUILD), replicated: true, parts_digest: dOld });
  for (const step of order) {
    if (step === "status") await status[1].answer({ ...buildAt(NEW_BUILD), replicated: true, parts_digest: dNew });
    if (step === "parts") { zero.parts = partsOf("newboard"); }
    if (step === "rows") rows = NEW_BUILD;
    rerender(rowsAt(client, rows));
    expect(drawnBoard(), "NEW_TIME_OVER_OLD_FIGURES").not.toBe("newboard over oldboard");
  }
  // Its figures were asked for before its parts came, and the parts are drawn once their digest matches.
  if (order[2] === "parts") await figures[0].answer({ ...buildAt(NEW_BUILD), board: storedWith("newboard") });
  expect(drawnBoard()).toBe("newboard over newboard");
  expect([status.length, figures.length]).toEqual([2, order[2] === "parts" ? 1 : 0]);
});

it("reads the status once for each of many builds, and no more while it names an older one", async () => {
  const held = holdStatus();
  const client = freshClient();
  const { rerender } = render(rowsAt(client, OLD_BUILD));
  await held[0].answer(buildAt(OLD_BUILD));
  for (let build = 1; build <= 5; build += 1) {
    const at = `2026-10-23T15:0${build}:00+00:00`;
    rerender(rowsAt(client, at));
    expect(held, "ONE_READ_PER_BUILD").toHaveLength(build + 1);
    await held[build].answer(buildAt(OLD_BUILD));
    rerender(rowsAt(client, at));
    expect(held, "ASKED_AGAIN_FOR_AN_OLDER_ANSWER").toHaveLength(build + 1);
  }
});

it("reads no status for rows from an older build than the board drawn", async () => {
  const held = holdStatus();
  const client = freshClient();
  const { rerender } = render(rowsAt(client, NEW_BUILD));
  await held[0].answer(buildAt(NEW_BUILD));
  rerender(rowsAt(client, OLD_BUILD));
  expect(await screen.findByText(calculatedLine(NEW_BUILD))).toBeTruthy();
  expect(held).toHaveLength(1);
});

it.each([["before", 2], ["after", 3]] as const)("reads a published board's status once more when a rebuild stored %s the read in between brings back the answer kept from before it", async (order, reads) => {
  const held = holdStatus();
  // The app's client keeps an answer fresh for 30 s, so the first one is drawn again with no read of its own.
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  /** The board whose shared answer is refused, or whose refusal a rebuild has taken away, beside rows stored at *at*. */
  const refused = (state: object | undefined, at: string) => { zero.shared = { grant: undefined, state }; return sharedBoard(client, SHARED, { at: Date.parse(at), named: true, updating: false }); };
  const { rerender } = render(refused({ waiting: false }, OLD_BUILD));
  await held[0].answer(buildAt(OLD_BUILD));
  rerender(refused(undefined, OLD_BUILD));
  await held[1].answer(buildAt(order === "before" ? NEW_BUILD : OLD_BUILD));
  rerender(refused(undefined, NEW_BUILD));
  expect(held, "ONE_READ_FOR_A_BUILD_NOT_DRAWN").toHaveLength(reads);
  await held[2]?.answer(buildAt(NEW_BUILD));
  rerender(refused({ waiting: false }, NEW_BUILD));
  expect(held, "OLD_ANSWER_DRAWN_AGAIN").toHaveLength(reads + 1);
  await held[reads].answer(buildAt(NEW_BUILD));
  expect(await screen.findByText(calculatedLine(NEW_BUILD))).toBeTruthy();
  expect(held).toHaveLength(reads + 1);
});

it("reads the status once after a running read, however many builds its rows showed meanwhile", async () => {
  const held = holdStatus();
  const client = freshClient();
  const { rerender } = render(rowsAt(client, OLD_BUILD));
  rerender(rowsAt(client, "2026-10-23T14:30:00+00:00"));
  rerender(rowsAt(client, NEW_BUILD));
  await held[0].answer(buildAt(OLD_BUILD));
  expect(held, "ONE_READ_FOR_BOTH_ASKS").toHaveLength(2);
  await held[1].answer(buildAt(NEW_BUILD));
  expect(await screen.findByText(calculatedLine(NEW_BUILD))).toBeTruthy();
  expect(held).toHaveLength(2);
});

it("reads neither board again for an ask whose board the page left while its status read ran", async () => {
  const held = holdStatus();
  // Answers stay fresh, so only the ask could read a board again.
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const other = "44444444-4444-4444-8444-444444444444";
  const { rerender } = render(rowsAt(client, OLD_BUILD, other));
  await held[0].answer(buildAt(OLD_BUILD));
  rerender(rowsAt(client, OLD_BUILD));
  await held[1].answer(buildAt(OLD_BUILD));
  rerender(rowsAt(client, "2026-10-23T14:30:00+00:00"));
  expect(held, "NO_READ_RUNNING").toHaveLength(3);
  rerender(rowsAt(client, NEW_BUILD));
  rerender(rowsAt(client, OLD_BUILD, other));
  await held[2].answer(buildAt(NEW_BUILD));
  expect(await screen.findByText(calculatedLine(OLD_BUILD))).toBeTruthy();
  expect(held.map(({ url }) => new URL(url, "https://example.test").searchParams.get("group_id"))).toEqual([other, GROUP, GROUP]);
});
