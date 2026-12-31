import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { assembleBoard, boardFromParts } from "@/data/analyze-board";
import { laterDigest, teamLaterDigest, viewPartsDigest, type BoardPart } from "@/data/board-parts";
import { ZERO_WAIT_DEADLINE_MS } from "@/lib/zero-connection";
import { ZeroReadProvider } from "@/lib/zero-reads";
import { connectTo, listenerOf, resetSync, sync, syncJwt } from "@/lib/zero-reads.test-support";
import { fallbacks, visitFresh } from "@/test/beacons";
import { AnalyzeBoard } from "./analyze-board";
import { buildModel } from "./board-model";
import split from "./fixtures/first-view-parts.json";
import { WorthAnalyzing } from "./worth-analyzing";

vi.mock("@/lib/identity", async () => (await import("@/lib/zero-reads.test-support")).identityModule);
vi.mock("../../../../services/zero/src/queries", /** The real module with the query builders the fake replica names. */ async (importOriginal) => ({
  ...await importOriginal<object>(), queries: (await import("@/lib/zero-reads.test-support")).queriesModule.queries }));
vi.mock("@rocicorp/zero", /** The real package with a replica whose answers the test hands out. */ async (importOriginal) => ({
  ...await importOriginal<object>(), ...(await import("@/lib/zero-reads.test-support")).zeroModule }));
/** The options each chart has been given to draw, in order. */
const { given } = vi.hoisted(() => ({ given: [] as unknown[] }));
vi.mock("./echart", () => ({
  /** Print what a chart was given to draw, so two pages can be compared by their text. */
  EChart: ({ label, built }: { label: string; built: { h: number; opt?: unknown } }) => {
    if (!given.includes(built)) given.push(built);
    return <div role="img" aria-label={label}>{JSON.stringify(built.opt)}</div>;
  },
}));

const BOARD = "11111111-1111-4111-8111-111111111111", BENCHMARK = "c01beb85-f6c3-41d8-969c-cd36a344ef8e", GROUP = "00000000-0000-0000-0000-000000000000";
const SOURCE = { kind: "custom", id: BENCHMARK, groupId: GROUP, partitionId: "" } as const;
const SHARED = { ...SOURCE, shared: true };
const SELECTION = { benchmarkId: BENCHMARK, groupId: GROUP, partitionId: null };
const GRANT_SELECTION = { ownerKind: "benchmark", ownerId: BENCHMARK, groupId: GROUP, partitionId: null };
/** The stored parts of one board, as the API's `split` writes them (`test_analyze_board_text.py` holds the file to it). */
const PARTS = split as BoardPart[];
const FIRST = ['["board"]', '["tasks"]'];
const VIEW = PARTS.filter(({ part }) => FIRST.includes(part));
const LATER = PARTS.filter(({ part }) => !FIRST.includes(part) && !part.startsWith('["cells"'));
/** *parts* with *edit* made to the board-wide part. */
const withBoard = (parts: BoardPart[], digest: string, edit: (content: Record<string, unknown>) => Record<string, unknown>) =>
  parts.map((p) => (p.part === '["board"]' ? { ...p, digest, content: edit(p.content as Record<string, unknown>) } : p));
/** The same board as one stored before it had a first view: its cells, and nothing in their place. */
const WHOLE = withBoard(PARTS.filter(({ part }) => !part.startsWith('["task_values"')), "old", (content) => ({ ...content, first_view: undefined }));
const configs = (assembleBoard(VIEW).configurations as { id: string; key: string }[]), TRIALS = ["trial-a", "trial-b"];
const STATUS = { board_id: BOARD, judge_board_id: null, computed_at: "2026-12-22T14:00:00+00:00", scores_updating: false, scores_stale: false,
  regrades: { regraded: 0, graded: 6 }, replicated: true, building: false };
const REST = { ...STATUS, board: assembleBoard(WHOLE), judge: null };

/** Answer the token, the status and the REST board, counting each path. */
function serve(board: () => Response | Promise<Response> = () => Response.json(REST), status: () => object = () => STATUS) {
  const paths: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/sync/token")) return Response.json({ token: syncJwt("jwt"), expires_at: 9999999999 });
    if (url.includes("/analyze/new-trials")) return Response.json({ trial_ids: TRIALS, launch_job_ids: [], launch_trial_ids: [] });
    if (url.includes("/analyze/status")) { paths.push("status"); return Response.json(status()); }
    if (url.includes("/analyze?")) { paths.push("board"); return board(); }
    return Response.json([]);
  }));
  return paths;
}

/** Each watched element and its observer, so a test brings one near the screen. */
const watched = new Map<Element, (entries: { isIntersecting: boolean }[]) => void>();
/** Bring the loading line in *place* near the screen. */
const near = (place: HTMLElement) => act(() => { for (const [el, seen] of [...watched]) if (place.contains(el)) seen([{ isIntersecting: true }]); });

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("IntersectionObserver", class {
    /** Keep the callback for the element watched next. */
    constructor(private seen: (entries: { isIntersecting: boolean }[]) => void) {}
    /** Note the element. */
    observe(el: Element) { watched.set(el, this.seen); }
    /** Forget this observer's elements. */
    disconnect() { for (const [el, seen] of watched) if (seen === this.seen) watched.delete(el); }
  });
  navigator.sendBeacon = vi.fn(() => true);
  visitFresh(`/benchmarks/custom/${BENCHMARK}`);
  localStorage.clear();
});
afterEach(() => { cleanup(); given.length = 0; resetSync(); watched.clear(); vi.useRealTimers(); });

/** The page for *source*, its lineup every run group; with *worth*, the "Worth analyzing" block over it. */
function page(client: QueryClient, source: Parameters<typeof AnalyzeBoard>[0]["source"] = SOURCE, worth = false) {
  return <QueryClientProvider client={client}><ZeroReadProvider><AnalyzeBoard source={source} userId="alice" selected={configs.map((c) => c.id)} rowIdOf={(c) => c.id}
    select={vi.fn()} limit={20} actions={(_lineup, at) => <output>{at}</output>} attention={worth ? (model, at) => <WorthAnalyzing model={model} board={source} source={{ kind: "custom", id: BENCHMARK }} computedAt={at} userId="alice" /> : (_model, at) => <output>{at}</output>} />
  </ZeroReadProvider></QueryClientProvider>;
}
/** A fresh query client that does not retry. */
const fresh = () => new QueryClient({ defaultOptions: { queries: { retry: false } } });
/** Whether the page has opened the read *name*. */
const opened = (name: string) => sync.views.some(({ query }) => JSON.stringify(query).startsWith(`{"${name}"`));
/** Deliver *parts* as the complete answer of the board read *query*. */
const deliver = (query: unknown, parts: BoardPart[]) => act(async () => { listenerOf(query)({ parts }, "complete"); });
const view = { view: { boardId: BOARD } }, values = { values: { boardId: BOARD } }, whole = { boardId: BOARD };
/** Wait until the page has opened *query*. */
const opens = (query: unknown) => waitFor(() => listenerOf(query));
/** Every card by its sector and title, as text. */
const cards = () => Object.fromEntries([...document.querySelectorAll("article")].map((card) =>
  [`${card.closest("section")?.id ?? "fold"} ${card.querySelector("h3")!.firstChild!.textContent}`, card.textContent]));
/** Time and speed's By task card. */
const byTask = () => screen.getByRole("heading", { name: /^Time and speed by task/ }).closest("article")!;
/** Complete the private custom source's authorized grant reads empty so legacy board-key fallback runs. */
async function noAuthorizedGrant() {
  await opens({ grantView: GRANT_SELECTION });
  await opens({ grantState: GRANT_SELECTION });
  await act(async () => {
    listenerOf({ grantView: GRANT_SELECTION })(undefined, "complete");
    listenerOf({ grantState: GRANT_SELECTION })(undefined, "complete");
  });
  vi.mocked(navigator.sendBeacon).mockClear();
}
/** Open the page on its first view alone. */
async function openView(paths = serve(), first = VIEW, worth = false) {
  const client = fresh();
  render(page(client, SOURCE, worth));
  await noAuthorizedGrant();
  await opens(view);
  await deliver(view, first);
  await screen.findByRole("heading", { name: "Outcome and quality" });
  return { client, paths };
}
/** The whole page's cards when every cell is read, as the page drew them before it had a first view. */
async function wholeCards(parts = WHOLE) {
  render(page(fresh()));
  await noAuthorizedGrant();
  await opens(view);
  await deliver(view, parts.filter(({ part }) => FIRST.includes(part)));
  await opens(whole);
  await deliver(whole, parts);
  await screen.findByRole("heading", { name: "Outcome and quality" });
  const drawn = cards();
  cleanup();
  sync.views.length = 0;
  return drawn;
}
const LOADING = { By: "Loading task values…", Tools: "Loading tool calls…" };

it("draws every other card from the first view as from the whole board, and opens no other board read", async () => {
  serve();
  const before = await wholeCards();
  await openView();
  const now = cards(), waiting = Object.keys(now).filter((name) => Object.values(LOADING).some((text) => now[name]!.endsWith(text)));
  expect(waiting.sort()).toEqual(["fold Time and speed by task", "fold Tools called"]);
  expect(screen.queryByRole("tablist", { name: "Workflow analysis" })).toBeNull();
  expect(Object.keys(now)).toEqual(Object.keys(before));
  for (const name of Object.keys(now)) if (!waiting.includes(name)) expect(now[name], name).toBe(before[name]);
  expect(opened("values")).toBe(false);
});

it("shows only the loading line in a waiting card: no measure, chart, note or figure", async () => {
  await openView();
  expect(byTask().textContent).toBe(`Time and speed by task${LOADING.By}`);
  expect(within(byTask()).queryAllByRole("button")).toEqual([]);
});

it("asks for the values when a loading line nears the screen, then draws every card as from the cells", async () => {
  const paths = serve();
  const before = await wholeCards();
  await openView(paths);
  near(byTask());
  await opens(values);
  await deliver(values, LATER);
  await waitFor(() => expect(cards()).toEqual(before));
  fireEvent.click(within(byTask()).getByRole("button", { name: "Table" }));
  expect(byTask().textContent).toContain("5.2 min");
  expect(paths.filter((path) => path === "board")).toEqual([]);
  expect(fallbacks()).toEqual([]);
});

it.each([
  ["a changed values part", '["task_values"'],
  ["a changed field median", '["task_field"'],
  ["a changed tool name", '["tool_names"'],
])("keeps %s waiting, then draws the board from REST once and reports the mismatch", async (_name, prefix) => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const paths = serve();
  await openView(paths);
  near(byTask());
  await opens(values);
  const at = LATER.findIndex(({ part }) => part.startsWith(prefix));
  await deliver(values, LATER.map((p, i) => (i === at ? { ...p, digest: "f".repeat(64) } : p)));
  await act(async () => { await vi.advanceTimersByTimeAsync(ZERO_WAIT_DEADLINE_MS - 500); });
  expect(byTask().textContent).toBe(`Time and speed by task${LOADING.By}`);
  expect(paths).not.toContain("board");
  await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
  await waitFor(() => expect(byTask().textContent).not.toContain(LOADING.By));
  expect(paths.filter((path) => path === "board")).toHaveLength(1);
  expect(fallbacks()).toEqual(["analyzeBoards.values: mismatch"]);
});

it("draws the same page for a build that read no tool call, which stores no part for them", async () => {
  /** *parts* less their tool name parts. */
  const less = (parts: BoardPart[]) => parts.filter(({ part }) => !part.startsWith('["tool_names"'));
  const paths = serve();
  const before = await wholeCards(less(WHOLE)), later = less(LATER), digest = await laterDigest(later);
  await openView(paths, withBoard(VIEW, "b", (content) => ({ ...content, first_view: { ...(content.first_view as object), later: digest } })));
  near(byTask());
  await opens(values);
  await deliver(values, later);
  await waitFor(() => expect(byTask().textContent).not.toContain(LOADING.By));
  expect(cards()).toEqual(before);
  expect(Object.entries(before).find(([name]) => name.includes("Tools called"))![1]).toContain("No trace was read for these run groups");
});

it("gives no chart already drawn new options when the values arrive, so none is drawn again", async () => {
  await openView();
  const charts = () => document.querySelectorAll("[role=img]").length, drawn = charts(), before = given.length;
  expect(drawn).toBeGreaterThan(5);
  near(byTask());
  await opens(values);
  await deliver(values, LATER);
  await waitFor(() => expect(byTask().textContent).not.toContain(LOADING.By));
  expect(given.length - before).toBe(charts() - drawn);
});

it("gives Ranked its sector chips when the values arrive, and keeps the bars it drew from the first view", async () => {
  const task_keys = (assembleBoard(VIEW).tasks as { task: string }[]).map((t) => t.task);
  const sectors = { gate: { ok: true, tasks: 33, labelled: 33, sectors: 3, min_tasks: 30, min_sectors: 3, thin: 5 }, cross: [],
    axes: [{ axis: "domain", primaries: true, unlabelled: 0, overall_order: [], marks: [], ranks: [], balanced: [], terms: [{ key: "s1", label: "First sector", tasks: 3, thin: true, task_keys }],
      cells: configs.map((c) => ({ config: c.key, term: "s1", key: "reward", value: 0.5, mean: 0.5, n_tasks: 3, sd: 0 })) }] };
  // The stored medians are equal, and Ranked offers no measure whose bars all print one value.
  /** *rows* with the second group's median wall time at 90 s. */
  const slower = (rows: { key: string; config: string; value: number }[]) => rows.map((r) => (r.key === "wall_seconds" && r.config === configs[1].key ? { ...r, value: 90 } : r));
  await openView(serve(), withBoard(VIEW, "s", (content) => ({ ...content, sectors, configs: slower(content.configs as never) })));
  const ranked = within(screen.getByRole("region", { name: "Time and speed" })).getByRole("heading", { name: /^Ranked/ }).closest("article")!;
  const bars = within(ranked).getByRole("img").textContent, charts = document.querySelectorAll("[role=img]").length, before = given.length;
  expect(within(ranked).getByRole("status")).toHaveTextContent("Loading sector figures…");
  expect(opened("values")).toBe(false);
  near(ranked);
  await opens(values);
  await deliver(values, LATER);
  const chip = await within(ranked).findByRole("button", { name: "First sector, 3 tasks" });
  expect(within(ranked).getByRole("img").textContent).toBe(bars);
  expect(given.length - before).toBe(document.querySelectorAll("[role=img]").length - charts);
  fireEvent.click(chip);
  expect(given.at(-1)).toMatchObject({ empty: "Only 3 tasks; a sector's scores need 5" });
});

it("gives no chart new options when the same values arrive again", async () => {
  await openView();
  near(byTask());
  await opens(values);
  await deliver(values, LATER);
  await waitFor(() => expect(byTask().textContent).not.toContain(LOADING.By));
  const before = given.length, taken = vi.spyOn(crypto.subtle, "digest");
  await deliver(values, LATER.map((part) => ({ ...part })));
  await waitFor(() => expect(taken).toHaveBeenCalledTimes(1));
  await act(async () => { await taken.mock.results[0].value; });
  taken.mockRestore();
  // Only the By task charts read the values, so only theirs are made again.
  expect(given.length - before).toBeLessThanOrEqual(2);
});

it("ignores a part it does not know among the later ones", async () => {
  const { paths } = await openView();
  near(byTask());
  await opens(values);
  await deliver(values, [...LATER, { part: '["one_day", "x"]', digest: "d", content: [1] }]);
  await waitFor(() => expect(byTask().textContent).not.toContain(LOADING.By));
  expect(paths).not.toContain("board");
});

it("says why the values could not be read, and keeps the rest of the page", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  await openView(serve(() => Response.json({ detail: "The board could not be read" }, { status: 400 })));
  near(byTask());
  await opens(values);
  await act(async () => { await vi.advanceTimersByTimeAsync(ZERO_WAIT_DEADLINE_MS + 500); });
  expect((await within(byTask()).findByRole("alert")).textContent).toMatch(/^Could not load the task values: /);
  expect(screen.getByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
});

it("hides the board when the values' REST read is refused", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  await openView(serve(() => Response.json({ detail: "Trials unavailable" }, { status: 403 })));
  near(byTask());
  await act(async () => { await vi.advanceTimersByTimeAsync(ZERO_WAIT_DEADLINE_MS + 500); });
  expect((await screen.findByRole("alert")).textContent).toContain("Trials unavailable");
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
});

it("reads a board stored before first views whole, with no loading line and no values read", async () => {
  const paths = serve();
  const drawn = await wholeCards();
  expect(drawn["fold Time and speed by task"]).not.toContain(LOADING.By);
  expect(paths).toEqual(["status"]);
  expect(opened("values")).toBe(false);
});

/** The next build of the board: one changed run group, its later parts and the board-wide part that names them. */
async function rebuilt(times: number) {
  const later = LATER.map((p) => {
    if (!p.part.startsWith('["task_values"')) return p;
    const held = p.content as { mean: Record<string, number[]> };
    return { ...p, digest: String(times).padStart(64, "0"), content: { ...held, mean: { ...held.mean, wall_seconds: held.mean.wall_seconds.map((seconds) => seconds * times) } } };
  });
  const digest = await laterDigest(later);
  return { later, first: withBoard(VIEW, `b${times}`, (content) => ({ ...content, first_view: { ...(content.first_view as object), later: digest } })) };
}

it("swaps a rebuilt board whole, keeping the drawn values and the search until the next ones match", async () => {
  const { paths } = await openView();
  near(byTask());
  await opens(values);
  await deliver(values, LATER);
  await waitFor(() => expect(byTask().textContent).not.toContain(LOADING.By));
  const search = () => within(byTask()).getByRole<HTMLInputElement>("searchbox", { name: "Find a task" });
  fireEvent.change(search(), { target: { value: "t-9b" } });
  const before = cards(), next = await rebuilt(120);
  await deliver(view, next.first);
  expect(cards()).toEqual(before);
  await deliver(values, next.later);
  await waitFor(() => expect(byTask().textContent).toContain("18000"));
  expect(search().value).toBe("t-9b");
  expect(paths).not.toContain("board");
});

/** The status of the build made at hour *hour*, matching *first*'s `parts_digest`. */
const built = (hour: number, first = VIEW) => ({ ...STATUS, computed_at: `2026-12-22T${hour}:00:00+00:00`, parts_digest: viewPartsDigest(first, null) });
/** The REST answer of the build made at *hour*, every wall time *times* the stored one. */
const answer = (hour: number, times: number) => Response.json({ ...built(hour), judge: null, board: assembleBoard(WHOLE.map((p) => (p.part.startsWith('["cells"')
  ? { ...p, content: (p.content as { key: string; mean: number }[]).map((c) => (c.key === "wall_seconds" ? { ...c, mean: c.mean * times } : c)) } : p))) });
/** A page that REST gave one build (wall time 3000), then the replica the next (18000); REST's later answers wait in `asked`. */
async function afterRest() {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const asked: ((response: Response) => void)[] = [], now = { status: built(14) as object };
  await openView(serve(() => new Promise((given) => { asked.push(given); }), () => now.status));
  near(byTask());
  await opens(values);
  await deliver(values, LATER.map((p) => ({ ...p, digest: "f".repeat(64) })));
  await act(async () => { await vi.advanceTimersByTimeAsync(ZERO_WAIT_DEADLINE_MS + 500); });
  await waitFor(() => expect(asked).toHaveLength(1));
  await act(async () => { asked[0](answer(14, 20)); });
  await waitFor(() => expect(byTask().textContent).toContain("3000"));
  now.status = built(15);
  const next = await rebuilt(120);
  await deliver(view, next.first);
  await deliver(values, next.later);
  await waitFor(() => expect(byTask().textContent).toContain("18000"));
  return { asked, now, drawn: cards() };
}
/** Deliver the build after those two, whose later parts never match, and wait until the page has asked REST for it. */
async function yields({ asked, now }: Awaited<ReturnType<typeof afterRest>>) {
  now.status = built(16);
  await deliver(view, (await rebuilt(240)).first);
  await act(async () => { await vi.advanceTimersByTimeAsync(ZERO_WAIT_DEADLINE_MS + 500); });
  await waitFor(() => expect(asked).toHaveLength(2));
}

it("keeps the drawn build while REST is asked for the next one, not an older REST answer, then draws REST's", async () => {
  const page = await afterRest();
  await yields(page);
  expect(cards()).toEqual(page.drawn);
  await act(async () => { page.asked[1](answer(16, 240)); });
  await waitFor(() => expect(byTask().textContent).toContain("36000"));
});

/** The calculation time the page prints, and those it hands to `actions` and `attention`. */
const times = () => [new Date(screen.getByText(/^Calculated /).textContent!.slice("Calculated ".length)), ...[...document.querySelectorAll("output")].map((o) => new Date(o.textContent!))].map((at) => at.toISOString().slice(11, 16));

it("keeps a held board's own calculation time everywhere, until the next build is drawn", async () => {
  const page = await afterRest();
  expect(times()).toEqual(["15:00", "15:00", "15:00"]);
  await yields(page);
  expect(cards()).toEqual(page.drawn);
  expect(times()).toEqual(["15:00", "15:00", "15:00"]);
  await act(async () => { page.asked[1](answer(16, 240)); });
  await waitFor(() => expect(byTask().textContent).toContain("36000"));
  expect(times()).toEqual(["16:00", "16:00", "16:00"]);
});

it("shows the new time of a refresh that changes no part", async () => {
  let status = built(14);
  const { client, paths } = await openView(serve(undefined, () => status));
  near(byTask());
  await opens(values);
  await deliver(values, LATER);
  await waitFor(() => expect(byTask().textContent).not.toContain(LOADING.By));
  const drawn = cards();
  expect(times()).toEqual(["14:00", "14:00", "14:00"]);
  status = built(15);
  await act(async () => { await client.refetchQueries({ type: "active" }); });
  await waitFor(() => expect(times()).toEqual(["15:00", "15:00", "15:00"]));
  expect(cards()).toEqual(drawn);
  expect(paths).not.toContain("board");
});

it("keeps REST figures when a first-view rebuild changes only deferred values while Zero still holds old parts", async () => {
  let status = built(14);
  const next = await rebuilt(120);
  const { client, paths } = await openView(serve(() => answer(15, 120), () => status));
  near(byTask());
  await opens(values);
  await deliver(values, LATER);
  await waitFor(() => expect(byTask().textContent).not.toContain(LOADING.By));
  expect(byTask().textContent).not.toContain("18000");
  // Zero stops, and build 15 changes only deferred values (`first_view.later` moves `parts_digest`).
  status = built(15, next.first);
  await act(async () => { await client.refetchQueries({ type: "active" }); });
  await waitFor(() => expect(byTask().textContent).toContain("18000"));
  expect(times()).toEqual(["15:00", "15:00", "15:00"]);
  expect(paths.filter((path) => path === "board")).toHaveLength(1);
});

it("shows the next build's first view and why its values are missing when REST fails after an older answer", async () => {
  const page = await afterRest();
  await yields(page);
  await act(async () => { page.asked[1](Response.json({ detail: "The board could not be read" }, { status: 400 })); });
  expect((await within(byTask()).findByRole("alert")).textContent).toMatch(/^Could not load the task values: /);
  expect(byTask().textContent).not.toMatch(/3000|18000/);
});

it("opens a board the replica does not hold from one REST read, with no loading line and no read of its parts", async () => {
  const paths = serve(() => answer(14, 20), () => ({ ...built(14), replicated: false }));
  render(page(fresh()));
  await noAuthorizedGrant();
  await screen.findByRole("heading", { name: "Outcome and quality" });
  expect(byTask().textContent).toContain("3000");
  expect(paths).toEqual(["status", "board"]);
  expect(opened("values")).toBe(false);
});

it("keeps the drawn build when the next one is stored under another board, not an older REST answer", async () => {
  const { now, drawn } = await afterRest();
  now.status = { ...built(16), board_id: BOARD.replaceAll("1", "2") };
  await deliver(view, (await rebuilt(240)).first);
  await opens({ view: { boardId: BOARD.replaceAll("1", "2") } });
  expect(cards()).toEqual(drawn);
});

/** Hold every digest taken from now on until its entry is called. */
function holdDigests() {
  const real = crypto.subtle.digest.bind(crypto.subtle), held: (() => void)[] = [];
  const digest = vi.spyOn(crypto.subtle, "digest").mockImplementation(async (name, bytes) => {
    const taken = await real(name, bytes);
    await new Promise<void>((done) => { held.push(done); });
    return taken;
  });
  return { held, restore: /** Take digests at once again. */ () => digest.mockRestore() };
}

it("applies a digest only to the parts it was taken of, whichever finishes first", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const { paths } = await openView();
  near(byTask());
  await opens(values);
  const next = await rebuilt(120), { held, restore } = holdDigests();
  await deliver(values, next.later);
  await deliver(values, LATER);
  await waitFor(() => expect(held).toHaveLength(2));
  await act(async () => { held[1](); });
  await waitFor(() => expect(byTask().textContent).not.toContain(LOADING.By));
  const drawn = byTask().textContent;
  await act(async () => { held[0](); });
  await act(async () => { await vi.advanceTimersByTimeAsync(ZERO_WAIT_DEADLINE_MS + 500); });
  expect(byTask().textContent).toBe(drawn);
  expect(paths).not.toContain("board");
  expect(fallbacks()).toEqual([]);
  restore();
});

it("draws new values that arrive before their board only once that board is in", async () => {
  await openView();
  near(byTask());
  await opens(values);
  await deliver(values, LATER);
  await waitFor(() => expect(byTask().textContent).not.toContain(LOADING.By));
  const before = cards(), next = await rebuilt(120), { held, restore } = holdDigests();
  await deliver(values, next.later);
  await waitFor(() => expect(held).toHaveLength(1));
  expect(cards()).toEqual(before);
  await act(async () => { held[0](); });
  expect(cards()).toEqual(before);
  await deliver(view, next.first);
  await waitFor(() => expect(byTask().textContent).toContain("18000"));
  restore();
});

it("takes each measure's range from the first view as it counts it from the cells", () => {
  const [first, counted] = [VIEW, WHOLE].map((parts) => buildModel(boardFromParts(STATUS, parts, null)!.board));
  /** What the cards read of every measure's range. */
  const ranges = (m: typeof first) => Object.keys(first.d.first_view!.cell_range).map((key) => [key, m.floor(key), m.peak(key), m.flat(key)]);
  expect(ranges(first)).toEqual(ranges(counted));
  expect(ranges(first)).toContainEqual(["wall_seconds", 60, 310, false]);
});

it("lists each run group under Where to look at once, with one loading line until its tasks are in", async () => {
  await openView(serve(), counted(Object.fromEntries(configs.map((c, i) => [c.key, [TRIALS[i]]]))), true);
  const fold = (await screen.findByText(/^Where to look/)).closest("details")!;
  expect(fold.querySelectorAll("ul.mt-1 > li")).toHaveLength(configs.length);
  expect(within(fold).getByRole("status").textContent).toBe(LOADING.By);
  near(fold);
  await opens(values);
  await deliver(values, LATER);
  await waitFor(() => expect(fold.textContent).toContain("field median"));
  expect(within(fold).queryByRole("status")).toBeNull();
});

/** The first view with *trials* counted under each run group, which the stored test board leaves out. */
const counted = (trials: Record<string, string[]>) => withBoard(VIEW, "counted", (content) => ({ ...content,
  configurations: (content.configurations as { key: string }[]).map((c) => ({ ...c, trial_ids: trials[c.key] })) }));

/** Deliver a shared answer's *parts* to its read *name*. */
const grants = (name: string, parts: BoardPart[] | null) => act(async () => {
  listenerOf(name === "publicSelection" ? SELECTION : { [name]: SELECTION })(parts ? { status: STATUS, parts, judgeParts: [] } : undefined, "complete");
});

it("opens a shared answer from its first view, then its values, with no status or board read", async () => {
  const paths = serve();
  render(page(fresh(), SHARED));
  await opens({ publicView: SELECTION });
  await grants("publicView", VIEW);
  expect((await screen.findAllByText(LOADING.By)).length).toBeGreaterThan(0);
  near(byTask());
  await opens({ publicValues: SELECTION });
  await grants("publicValues", LATER);
  await waitFor(() => expect(byTask().textContent).not.toContain(LOADING.By));
  expect(paths).toEqual([]);
  expect(opened("values")).toBe(false);
});

it("reads a shared answer stored before first views whole", async () => {
  const paths = serve();
  render(page(fresh(), SHARED));
  await opens({ publicView: SELECTION });
  await grants("publicView", WHOLE.filter(({ part }) => FIRST.includes(part)));
  await opens(SELECTION);
  await grants("publicSelection", WHOLE);
  await screen.findByRole("heading", { name: "Outcome and quality" });
  expect(byTask().textContent).not.toContain(LOADING.By);
  expect(paths).toEqual([]);
});

it("hides a shared answer withdrawn while its values load", async () => {
  serve(() => Response.json({ detail: "gone" }, { status: 404 }));
  render(page(fresh(), SHARED));
  await opens({ publicView: SELECTION });
  await grants("publicView", VIEW);
  await screen.findByRole("heading", { name: "Outcome and quality" });
  near(byTask());
  await opens({ publicValues: SELECTION });
  await act(async () => { for (const name of ["publicView", "publicValues"]) listenerOf({ [name]: SELECTION })(undefined, "complete"); });
  expect(screen.queryByRole("heading", { name: "Outcome and quality" })).toBeNull();
});

it("opens a private custom benchmark's authorized grant from grantView then grantValues with zero REST calls", async () => {
  const paths = serve();
  render(page(fresh(), SOURCE));
  await opens({ grantView: GRANT_SELECTION });
  await act(async () => { listenerOf({ grantView: GRANT_SELECTION })({ status: STATUS, parts: VIEW, judgeParts: [] }, "complete"); });
  expect((await screen.findAllByText(LOADING.By)).length).toBeGreaterThan(0);
  near(byTask());
  await opens({ grantValues: GRANT_SELECTION });
  await act(async () => { listenerOf({ grantValues: GRANT_SELECTION })({ status: STATUS, parts: LATER, judgeParts: [] }, "complete"); });
  await waitFor(() => expect(byTask().textContent).not.toContain(LOADING.By));
  expect(paths).toEqual([]);
  expect(opened("publicView")).toBe(false);
  expect(opened("values")).toBe(false);
});

it("keeps the drawn values through a lost connection", async () => {
  await openView();
  near(byTask());
  await opens(values);
  await deliver(values, LATER);
  await waitFor(() => expect(byTask().textContent).not.toContain(LOADING.By));
  const before = byTask().textContent;
  act(() => connectTo("disconnected"));
  expect(byTask().textContent).toBe(before);
});

const TEAM_ROLES = { appearances: [{
  role: "Reviewer", labels: { rung: "HIGH" }, cli: "codex", model: "openai/gpt-test", reasoning: "high",
  lineups: 1, seat_instances: 1, seat_trials: 2, scored_trials: 2, assigned_trials: 2,
  lifecycle: { completed: 2, unassigned: 0, startup_failed: 0, errored: 0, timed_out: 0, unknown: 0 },
  assignment_rate: 1, cost_priced_trials: 1, priced_calls: 1, total_calls: 2, estimated_cost_trials: 1,
  ttft_trials: 2, tool_errors_total: 0, unpriced_requests_total: 0, cost_coverage: 0.5,
  ttft_p50_ms_median: 271, ttft_p90_ms_median: 812, cost_usd_mean: 0.12, estimated_cost_usd_mean: 0.23, tool_calls_mean: 7,
}], matched_substitutions: [] };
// Digests from the producer's compact sorted Python JSON, for the part and then its name-to-digest map.
const TEAM_PART: BoardPart = {
  part: '["team_roles"]', digest: "86e263140a3e32d75a835a72b53264bd54db35a0116bd302779bdb38a97860f1", content: TEAM_ROLES,
};
const STALE_TEAM_PART: BoardPart = {
  ...TEAM_PART, digest: "03e18701d87ec6f782ee375109470e8999bf01fe04162f984328ec728a564cfd",
  content: { ...TEAM_ROLES, appearances: [{ ...TEAM_ROLES.appearances[0], ttft_p50_ms_median: 999 }] },
};
const TEAM_DIGEST = "e8939a39dde0ccb9822b073dac2d460e4163bf0fe2b25762ca0db4d9e4069af1";

/** A team build in which the ordinary deferred parts and their digest are unchanged. */
const teamFirst = (includeDigest = true) => withBoard(VIEW, "team-board", (content) => ({
  ...content, workflow_modes: ["single", "team", "mixed"],
  configurations: (content.configurations as object[]).map((row, i) => i ? row : {
    ...row, team: { lineup_digest: "team-lineup", lineup_label: "Review team", launcher: "team", n_seats: 1,
      seats: { reviewer: { role: "Reviewer", labels: { rung: "HIGH" }, cli: "codex", model: "openai/gpt-test", reasoning: "high", drifted: false } } },
  }),
  first_view: { ...(content.first_view as object), ...(includeDigest ? { team_later: TEAM_DIGEST } : {}) },
}));

/** Choose the stored team role figures. */
const openRoles = () => fireEvent.click(screen.getByRole("tab", { name: "By Role / Seat Viability" }));

it("draws team roles only when their Python digest matches, alongside the same ordinary values", async () => {
  const { paths } = await openView(serve(), teamFirst());
  near(byTask());
  await opens(values);
  await deliver(values, [...LATER, STALE_TEAM_PART]);
  openRoles();
  expect(screen.queryByText("999 ms")).toBeNull();
  await deliver(values, [...LATER, TEAM_PART]);
  expect(await screen.findByText("271 ms")).toBeVisible();
  expect(screen.getByText("812 ms")).toBeVisible();
  fireEvent.click(screen.getByRole("tab", { name: "Team Comparison" }));
  expect(byTask().textContent).not.toContain(LOADING.By);
  expect(paths).toEqual(["status"]);
});

it("opens the ordinary values when a team board has no team digest", async () => {
  const { paths } = await openView(serve(), teamFirst(false));
  expect(screen.getByText("Review team")).toBeVisible();
  near(byTask());
  await opens(values);
  await deliver(values, LATER);
  await waitFor(() => expect(byTask().textContent).not.toContain(LOADING.By));
  expect(paths).toEqual(["status"]);
});

it("displays the REST team figures when the team digest does not match before the deadline", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const answer = { ...REST, board: { ...REST.board, ...assembleBoard(teamFirst()),
    cells: REST.board.cells, task_field: REST.board.task_field, tool_names: REST.board.tool_names,
    first_view: undefined, team_roles: TEAM_ROLES } };
  const { paths } = await openView(serve(() => Response.json(answer)), teamFirst());
  openRoles();
  await opens(values);
  await deliver(values, [...LATER, STALE_TEAM_PART]);
  await act(async () => { await vi.advanceTimersByTimeAsync(ZERO_WAIT_DEADLINE_MS - 500); });
  expect(screen.queryByText("999 ms")).toBeNull();
  expect(paths).toEqual(["status"]);
  await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
  expect(await screen.findByText("271 ms")).toBeVisible();
  expect(paths).toEqual(["status", "board"]);
  expect(fallbacks()).toEqual(["analyzeBoards.values: mismatch"]);
});

it("clears matched role figures and the roster when a shared team grant is withdrawn", async () => {
  const paths = serve(() => Response.json({ detail: "gone" }, { status: 404 }));
  render(page(fresh(), SHARED));
  await opens({ publicView: SELECTION });
  await grants("publicView", teamFirst());
  await screen.findByRole("heading", { name: "Outcome and quality" });
  openRoles();
  await opens({ publicValues: SELECTION });
  await grants("publicValues", [...LATER, TEAM_PART]);
  expect(await screen.findByText("271 ms")).toBeVisible();
  expect(paths).toEqual([]);
  await act(async () => {
    for (const name of ["publicView", "publicValues"]) listenerOf({ [name]: SELECTION })(undefined, "complete");
  });
  expect(screen.queryByText("271 ms")).toBeNull();
  expect(screen.queryByText("Review team")).toBeNull();
});

/** A whole REST board with two compatible lineups and one stored step. */
function teamRest() {
  const first = assembleBoard(teamFirst(false));
  const [left, right] = first.configurations as { key: string; team?: { seats: Record<string, object> } }[];
  const [role] = TEAM_ROLES.appearances;
  return {
    ...STATUS, replicated: false, judge: null,
    board: { ...REST.board, first_view: undefined, workflow_modes: ["team", "multi_step"],
      configurations: [
        { ...left, trial_ids: ["trial-a"] },
        { ...right, team: { ...left.team, lineup_digest: "other-team", lineup_label: "Other review team",
          seats: { reviewer: { ...left.team?.seats.reviewer, model: "anthropic/claude-test" } } } },
      ],
      team_roles: {
        appearances: [role, { ...role, labels: { rung: "LOW" }, model: "anthropic/claude-test", ttft_p50_ms_median: 395 }],
        matched_substitutions: [{ config_a: left.key, config_b: right.key, seat_name: "reviewer", fixed_seats: 0,
          metrics: { reward: { mean_a: 0.3, mean_b: 0.5, delta: 0.2, shared_tasks: 3 } } }],
      },
      team_seats: [{ ...role, config: left.key, seat_name: "reviewer", drifted: true, planned_model: "openai/gpt-test",
        observed_model: "anthropic/claude-test", tool_mix: { read: 0.5 }, skill_names: { review: 5 },
        skill_names_other: { other_count: 2, other_calls: 3 }, mcp_servers: { workbench: 4 },
        team_reward_when_assigned: 0.5, steps: [{ step: "review", trials: 2, ttft_p50_ms_median: 490 }] }],
      team_seat_tasks: [{ config: left.key, tasks: ["dev-contributor/t-9b9285", "dev-contributor/t-af76ff", "dev-contributor/t-de7910"],
        seats: { reviewer: { task_indices: [1, 2], mean: { ttft_p50_ms: [660, null] }, n: [2, 1] } } }],
      workflow_steps: [{ config: left.key, step: "review", trials: 2, ttft_p90_ms_median: 710 }],
    },
  };
}

/** Open a workflow board that the replica does not hold. */
async function openTeamRest(answer: { board: object } = teamRest()) {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "");
  serve(() => Response.json(answer), () => ({ ...STATUS, replicated: false }));
  render(page(fresh()));
  await screen.findByRole("tab", { name: "Team Comparison" });
}

it("filters stored appearances and keeps paired reward and its baseline on Matched Substitutions", async () => {
  await openTeamRest();
  openRoles();
  const appearances = screen.getByRole("table", { name: "All Appearances" });
  expect(within(appearances).getByText("395 ms")).toBeVisible();
  fireEvent.change(screen.getByLabelText("Label · rung"), { target: { value: "HIGH" } });
  expect(within(appearances).queryByText("395 ms")).toBeNull();
  expect(within(appearances).getByText("271 ms")).toBeVisible();
  fireEvent.change(screen.getByLabelText("Measures"), { target: { value: "Cost and tokens" } });
  expect(within(appearances).getByText("$0.12")).toBeVisible();
  expect(within(appearances).getByText("$0.23")).toBeVisible();
  expect(within(appearances).getByText("50%")).toBeVisible();
  fireEvent.change(screen.getByLabelText("Measures"), { target: { value: "Behaviour" } });
  expect(within(appearances).getByRole("columnheader", { name: "Mean tool calls" })).toBeVisible();
  expect(within(appearances).getByText("7.0")).toBeVisible();
  expect(within(appearances).queryByText("Team reward")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Matched Substitutions" }));
  const matches = screen.getByRole("table", { name: "Matched Substitutions" });
  const paired = within(matches).getByRole("row", { name: /reviewer Review team Other review team/ });
  expect(within(paired).getAllByRole("cell").map((cell) => cell.textContent)).toEqual([
    "Review team", "Other review team", "0", "Team reward", "3", "0.30", "0.50", "+0.20",
  ]);
  expect(screen.queryByRole("table", { name: "All Appearances" })).toBeNull();
});

it("maps sparse task positions, separates step measures and links only to existing configuration trials", async () => {
  await openTeamRest();
  fireEvent.click(screen.getByRole("tab", { name: "Member Breakdown" }));
  fireEvent.change(screen.getByLabelText("Lineup", { exact: true }), { target: { value: configs[0].key } });
  expect(screen.getByText("Drift observed")).toBeVisible();
  fireEvent.click(screen.getByText("By task", { exact: true }));
  const tasks = screen.getByRole("table", { name: "Seat measures by task" });
  expect(within(tasks).getByRole("row", { name: /t-af76ff/ })).toHaveTextContent("660 ms");
  expect(within(tasks).queryByRole("row", { name: /t-9b9285/ })).toBeNull();
  expect(within(tasks).getByRole("row", { name: /t-de7910/ })).not.toHaveTextContent("660 ms");
  fireEvent.click(screen.getByText("Skills called", { exact: true }));
  expect(screen.getByText("Other (2 names)")).toBeVisible();
  fireEvent.click(screen.getByText("MCP servers called", { exact: true }));
  expect(screen.getByText("workbench")).toBeVisible();
  fireEvent.click(screen.getByText("Trials for this configuration", { exact: true }));
  expect(screen.getByRole("link", { name: "Open trial trial-a" })).toHaveAttribute("href", "/trials/trial-a");
  fireEvent.change(screen.getByLabelText("Step"), { target: { value: "review" } });
  expect(screen.getByText("490 ms")).toBeVisible();
  expect(screen.getByText("710 ms")).toBeVisible();
  expect(screen.queryByRole("table", { name: "Seat measures by task" })).toBeNull();
  expect(screen.queryByText("271 ms")).toBeNull();
});

it.each([false, true])("labels the pooled step and keeps it separate from a retained __other__ step (collision: %s)", async (collision) => {
  const answer = teamRest();
  const [workflowStep] = answer.board.workflow_steps;
  const [seat] = answer.board.team_seats;
  const overflow = collision ? "Other / overflow" : "__other__";
  const retained = collision ? [{ ...workflowStep, step: "__other__", ttft_p90_ms_median: 760 }] : [];
  const pooled = { ...workflowStep, step: overflow, ttft_p90_ms_median: 890, is_other: true };
  const pooledSeat = { step: overflow, trials: 2, ttft_p50_ms_median: 810, is_other: true };
  answer.board.workflow_steps.push(...retained, pooled);
  seat.steps.push(pooledSeat);
  await openTeamRest(answer);
  fireEvent.click(screen.getByRole("tab", { name: "Member Breakdown" }));
  fireEvent.change(screen.getByLabelText("Lineup", { exact: true }), { target: { value: configs[0].key } });
  const step = screen.getByLabelText("Step");
  expect(within(step).getByRole("option", { name: "Other / overflow" })).toHaveValue(overflow);
  if (collision) {
    fireEvent.change(step, { target: { value: "__other__" } });
    expect(screen.getByText("760 ms")).toBeVisible();
    expect(screen.queryByText("890 ms")).toBeNull();
  }
  fireEvent.change(step, { target: { value: overflow } });
  expect(screen.getByText("810 ms")).toBeVisible();
  expect(within(screen.getByRole("region", { name: "Other / overflow" })).getByText("890 ms")).toBeVisible();
  expect(screen.queryByText("760 ms")).toBeNull();
});

it("keeps ordinary seat measures when REST aliases tasks and withholds pooled steps", async () => {
  const answer = teamRest();
  const board = { ...answer.board, workflow_steps: undefined,
    team_seats: answer.board.team_seats.map((seat) => ({ ...seat, steps: undefined })) };
  await openTeamRest({ ...answer, board });
  fireEvent.click(screen.getByRole("tab", { name: "Member Breakdown" }));
  fireEvent.change(screen.getByLabelText("Lineup", { exact: true }), { target: { value: configs[0].key } });
  expect(screen.getByText("271 ms")).toBeVisible();
  expect(screen.queryByLabelText("Step")).toBeNull();
});

it("displays the verified team figures from a private authorized grant", async () => {
  const paths = serve();
  render(page(fresh()));
  await opens({ grantView: GRANT_SELECTION });
  await act(async () => {
    listenerOf({ grantView: GRANT_SELECTION })({ status: STATUS, parts: teamFirst(), judgeParts: [] }, "complete");
  });
  await screen.findByRole("heading", { name: "Outcome and quality" });
  openRoles();
  await opens({ grantValues: GRANT_SELECTION });
  await act(async () => {
    listenerOf({ grantValues: GRANT_SELECTION })({ status: STATUS, parts: [...LATER, STALE_TEAM_PART], judgeParts: [] }, "complete");
  });
  expect(screen.getByText("Loading workflow measures…")).toBeVisible();
  expect(screen.queryByText("999 ms")).toBeNull();
  await act(async () => {
    listenerOf({ grantValues: GRANT_SELECTION })({ status: STATUS, parts: [...LATER, TEAM_PART], judgeParts: [] }, "complete");
  });
  expect(await screen.findByText("271 ms")).toBeVisible();
  expect(paths).toEqual([]);
});

it("requests the deferred member breakdown again when returning to its group", async () => {
  const paths = serve();
  const client = fresh();
  const another = { ...SHARED, groupId: "22222222-2222-4222-8222-222222222222" };
  const otherSelection = { ...SELECTION, groupId: another.groupId };
  const ownValues = { publicValues: SELECTION };
  const { rerender } = render(page(client, SHARED));
  await opens({ publicView: SELECTION });
  await grants("publicView", teamFirst());
  await screen.findByRole("tab", { name: "Member Breakdown" });
  fireEvent.click(screen.getByRole("tab", { name: "Member Breakdown" }));
  const former = await opens(ownValues);
  expect(screen.getByText("Loading workflow measures…")).toBeVisible();

  rerender(page(client, another));
  await opens({ publicView: otherSelection });
  await act(async () => {
    listenerOf({ publicView: otherSelection })({ status: STATUS, parts: VIEW, judgeParts: [] }, "complete");
  });
  await screen.findByRole("heading", { name: "Outcome and quality" });
  near(byTask());
  await opens({ publicValues: otherSelection });

  rerender(page(client, SHARED));
  await opens({ publicView: SELECTION });
  await grants("publicView", teamFirst());
  expect(await screen.findByRole("tab", { name: "Member Breakdown", selected: true })).toBeVisible();
  expect(listenerOf(ownValues)).not.toBe(former);
  await grants("publicValues", [...LATER, TEAM_PART]);
  expect(await screen.findByLabelText("Seat")).toHaveValue("reviewer");
  expect(paths).toEqual([]);
});

it("omits shell measures when role appearances mix known and unknown CLIs", async () => {
  const answer = teamRest();
  const [known, other] = answer.board.team_roles.appearances;
  const appearances = [
    { ...known, read_edit_ratio: 2, tool_mix: { read: 0.6, edit: 0.4 } },
    { ...other, cli: null, read_edit_ratio: 1, tool_mix: { read: 0.5, edit: 0.5 } },
  ];
  const board = { ...answer.board, team_roles: { ...answer.board.team_roles, appearances } };
  await openTeamRest({ ...answer, board });
  openRoles();
  fireEvent.change(screen.getByLabelText("Measures"), { target: { value: "Behaviour" } });
  const table = screen.getByRole("table", { name: "All Appearances" });
  expect(within(table).getByRole("columnheader", { name: "Tool mix · edit" })).toBeVisible();
  expect(within(table).queryByRole("columnheader", { name: "Read-to-edit ratio" })).toBeNull();
  expect(within(table).queryByRole("columnheader", { name: "Tool mix · read" })).toBeNull();
  fireEvent.change(screen.getByLabelText("Harness"), { target: { value: "codex" } });
  expect(within(table).getByRole("columnheader", { name: "Read-to-edit ratio" })).toBeVisible();
  expect(within(table).getByRole("columnheader", { name: "Tool mix · read" })).toBeVisible();
});

it("renders individual seat scores as not used, 0.00 with coverage, or Ungraded in By Role and Member Breakdown without inventing step scores", async () => {
  const answer = teamRest();
  const [role] = answer.board.team_roles.appearances;
  const [seat] = answer.board.team_seats;
  const board = {
    ...answer.board,
    team_roles: {
      ...answer.board.team_roles,
      appearances: [
        { ...role, role: "idle", seat_score_mean: null, seat_scored_count: 0, seat_used_ungraded_count: 0, seat_not_used_count: 2, seat_unknown_count: 0, seat_conflict_count: 0 },
        { ...role, role: "zero", model: "openai/gpt-zero", seat_score_mean: 0, seat_scored_count: 1, seat_used_ungraded_count: 0, seat_not_used_count: 1, seat_unknown_count: 0, seat_conflict_count: 0 },
        { ...role, role: "mixed-ungraded", model: "openai/gpt-ungraded", seat_score_mean: null, seat_scored_count: 0, seat_used_ungraded_count: 0, seat_not_used_count: 1, seat_unknown_count: 1, seat_conflict_count: 0 },
        { ...role, role: "legacy-pre-s4", model: "openai/gpt-legacy" },
      ],
    },
    team_seats: [
      { ...seat, seat_name: "reviewer", seat_score_mean: 0, seat_scored_count: 1, seat_used_ungraded_count: 0, seat_not_used_count: 1, seat_unknown_count: 0, seat_conflict_count: 0 },
      { ...seat, seat_name: "helper", steps: undefined, seat_score_mean: null, seat_scored_count: 0, seat_used_ungraded_count: 0, seat_not_used_count: 2, seat_unknown_count: 0, seat_conflict_count: 0 },
    ],
    team_seat_tasks: [
      {
        config: configs[0].key,
        tasks: ["dev-contributor/t-9b9285", "dev-contributor/t-af76ff", "dev-contributor/t-de7910"],
        seats: {
          reviewer: {
            task_indices: [0, 1, 2],
            mean: { seat_score: [0, null, null] },
            n: [1, 1, 1],
            seat_score: { scored: [1, 0, 0], used_ungraded: [0, 0, 0], not_used: [0, 1, 0], unknown: [0, 0, 1], conflict: [0, 0, 0] },
          },
          helper: {
            task_indices: [0],
            mean: {},
            n: [2],
            seat_score: { scored: [0], used_ungraded: [0], not_used: [2], unknown: [0], conflict: [0] },
          },
        },
      },
    ],
  };
  await openTeamRest({ ...answer, board });
  openRoles();
  const table = screen.getByRole("table", { name: "All Appearances" });
  expect(within(table).getByRole("columnheader", { name: "Seat score" })).toBeVisible();
  const idleRow = within(table).getByRole("row", { name: /^idle\b/ });
  expect(within(idleRow).getByText("not used")).toBeVisible();
  expect(within(idleRow).queryByText("0.00")).toBeNull();
  const zeroRow = within(table).getByRole("row", { name: /^zero\b/ });
  expect(within(zeroRow).getByText("0.00")).toBeVisible();
  expect(within(zeroRow).getByText(/1 graded/)).toBeVisible();
  expect(within(zeroRow).getByText(/1 not used/)).toBeVisible();
  const mixedRow = within(table).getByRole("row", { name: /^mixed-ungraded\b/ });
  expect(within(mixedRow).getByLabelText("Ungraded")).toBeVisible();
  const legacyRow = within(table).getByRole("row", { name: /^legacy-pre-s4\b/ });
  expect(within(legacyRow).getByLabelText("Ungraded")).toBeVisible();

  fireEvent.click(screen.getByRole("tab", { name: "Member Breakdown" }));
  fireEvent.change(screen.getByLabelText("Lineup", { exact: true }), { target: { value: configs[0].key } });
  const scoreRegion = screen.getByLabelText("Seat score");
  expect(within(scoreRegion).getByText("0.00")).toBeVisible();
  expect(within(scoreRegion).getByText(/1 graded/)).toBeVisible();
  fireEvent.click(screen.getByText("By task", { exact: true }));
  const byTask = screen.getByRole("table", { name: "Seat measures by task" });
  expect(within(byTask).getByRole("columnheader", { name: "Seat score" })).toBeVisible();
  expect(within(within(byTask).getByRole("row", { name: /t-9b9285/ })).getByText("0.00")).toBeVisible();
  expect(within(within(byTask).getByRole("row", { name: /t-af76ff/ })).getByText("not used")).toBeVisible();
  expect(within(within(byTask).getByRole("row", { name: /t-de7910/ })).getByLabelText("Ungraded")).toBeVisible();

  // Selecting a step hides the whole-seat score (never invents step-level seat scores).
  fireEvent.change(screen.getByLabelText("Step"), { target: { value: "review" } });
  expect(screen.queryByLabelText("Seat score")).toBeNull();

  // Switching to an all-inactive seat shows "not used" in both summary and By task even with no mean.seat_score.
  fireEvent.change(screen.getByLabelText("Step"), { target: { value: "" } });
  fireEvent.change(screen.getByLabelText("Seat"), { target: { value: "helper" } });
  expect(within(screen.getByLabelText("Seat score")).getByText("not used")).toBeVisible();
  expect(within(screen.getByLabelText("Seat score")).queryByText("0.00")).toBeNull();
  fireEvent.click(screen.getByText("By task", { exact: true }));
  const helperTasks = screen.getByRole("table", { name: "Seat measures by task" });
  expect(within(within(helperTasks).getByRole("row", { name: /t-9b9285/ })).getByText("not used")).toBeVisible();
});

it("delivers individual seat scores to By Role and Member Breakdown purely through Zero with zero browser GETs", async () => {
  const paths = serve();
  const [baseRole] = TEAM_ROLES.appearances;
  const zeroRoles = {
    appearances: [
      { ...baseRole, role: "Reviewer", seat_score_mean: 0, seat_scored_count: 2, seat_used_ungraded_count: 0, seat_not_used_count: 1, seat_unknown_count: 0, seat_conflict_count: 0 },
      { ...baseRole, role: "Idle", model: "openai/gpt-idle", seat_score_mean: null, seat_scored_count: 0, seat_used_ungraded_count: 0, seat_not_used_count: 3, seat_unknown_count: 0, seat_conflict_count: 0 },
    ],
    matched_substitutions: [],
  };
  const zeroSeats = [
    { ...baseRole, config: configs[0].key, seat_name: "reviewer", drifted: false, seat_score_mean: 0, seat_scored_count: 2, seat_used_ungraded_count: 0, seat_not_used_count: 1, seat_unknown_count: 0, seat_conflict_count: 0 },
  ];
  const zeroSeatTasks = [
    {
      config: configs[0].key,
      tasks: ["dev-contributor/t-9b9285"],
      seats: {
        reviewer: {
          task_indices: [0],
          mean: { seat_score: [0] },
          n: [2],
          seat_score: { scored: [2], used_ungraded: [0], not_used: [1], unknown: [0], conflict: [0] },
        },
      },
    },
  ];
  const teamParts: BoardPart[] = [
    { part: '["team_roles"]', digest: "d-roles", content: zeroRoles },
    { part: '["team_seats"]', digest: "d-seats", content: zeroSeats },
    { part: '["team_seat_tasks"]', digest: "d-tasks", content: zeroSeatTasks },
  ];
  const digest = await teamLaterDigest(teamParts);
  const firstView = withBoard(VIEW, "team-zero-scores", (content) => ({
    ...content,
    workflow_modes: ["single", "team", "mixed"],
    configurations: (content.configurations as object[]).map((row, i) => i ? row : {
      ...row,
      team: {
        lineup_digest: "team-lineup", lineup_label: "Review team", launcher: "team", n_seats: 1,
        seats: { reviewer: { role: "Reviewer", labels: { rung: "HIGH" }, cli: "codex", model: "openai/gpt-test", reasoning: "high", drifted: false } },
      },
    }),
    first_view: { ...(content.first_view as object), team_later: digest },
  }));
  render(page(fresh(), SHARED));
  await opens({ publicView: SELECTION });
  await grants("publicView", firstView);
  await screen.findByRole("heading", { name: "Outcome and quality" });
  openRoles();
  await opens({ publicValues: SELECTION });
  await grants("publicValues", [...LATER, ...teamParts]);
  const roleTable = await screen.findByRole("table", { name: "All Appearances" });
  expect(within(within(roleTable).getByRole("row", { name: /^Reviewer\b/ })).getByText("0.00")).toBeVisible();
  expect(within(within(roleTable).getByRole("row", { name: /^Idle\b/ })).getByText("not used")).toBeVisible();
  fireEvent.click(screen.getByRole("tab", { name: "Member Breakdown" }));
  expect(within(screen.getByLabelText("Seat score")).getByText("0.00")).toBeVisible();
  expect(within(screen.getByLabelText("Seat score")).getByText(/2 graded · 1 not used/)).toBeVisible();
  expect(paths).toEqual([]);
});
