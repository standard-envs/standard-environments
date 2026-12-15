import { BOARD_READ, BOARD_STATUS, groupsResponse, mount, SECOND, synced } from "./benchmark-analyze.test-support";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { focusManager } from "@tanstack/react-query";
import { CustomBenchmarkRequestError, fetchCustomBenchmarkJson } from "@/data/custom-benchmarks-client";
import { fetchAnalyzeBoard, fetchAnalyzeBoardStatus } from "@/data/analyze-board";
import * as identityStore from "@/lib/identity-store";
import { pageReplica, pageRow } from "@/lib/zero-leaderboard-page.test-support";

/** The stored board with the second configuration's wall time apart, so By task offers it, and with first-token p50 and p90 unless `p90` is false. */
function firstTokenRead(p90 = true) {
  const read = structuredClone(BOARD_READ), board = read.board, config = board.configurations[1].key;
  for (const row of [...board.cells, ...board.configs] as Record<string, unknown>[]) {
    if (row.config === config && row.key === "wall_seconds") for (const k of Object.keys(row)) if (row[k] === 60) row[k] = 75;
  }
  if (!p90) return read;
  for (const [key, label, scale] of [["ttft_p90_ms", "Time to first token, p90", 1], ["ttft_p50_ms", "Time to first token, p50", 0.5]] as const) {
    board.metrics.push({ key, label, unit: "milliseconds", direction: "lower", group: "Efficiency and cost", method: label.endsWith("p90") ? "90th percentile" : "median", config_aggregate: "median" } as never);
    board.configs.push({ key, config, value: 1400 * scale, median: 1400 * scale, mean: 1500 * scale, n: 3, attempts: 3, lo: 1100 * scale, hi: 2000 * scale, q1: 1250 * scale, q3: 1700 * scale, sd: 458 * scale, ci_low: null, ci_high: null } as never);
    [1100, 1400, 2000].forEach((mean, i) => board.cells.push({ key, config, task: board.tasks[i].task, mean: mean * scale, lo: mean * scale, hi: mean * scale, n: 1, sd: null } as never));
  }
  return read;
}

/** The Time and speed section's By task card once the board has drawn it. */
async function byTask() {
  const section = await screen.findByRole("region", { name: "Time and speed" });
  return within(within(section).getByRole("heading", { name: /^By task/ }).closest("article")!);
}

/** The By task card's pressed controls, its table's task search and its chart's task, as a viewer sees them. */
function choices(card: ReturnType<typeof within>) {
  return { pressed: card.getAllByRole("button", { pressed: true }).map((b: HTMLElement) => b.textContent),
    search: card.queryByRole("textbox", { name: "Search tasks" })?.getAttribute("value") ?? null,
    find: card.queryByRole("searchbox", { name: "Find a task" })?.getAttribute("value") ?? null,
    task: (card.queryByRole("combobox", { name: "Task" }) as HTMLSelectElement | null)?.value ?? null };
}

/** Hold each REST leaderboard page read until the test settles it, with `error` or with the page `change` makes. */
function holdPages() {
  const held: ((error?: Error, change?: (page: Record<string, unknown>) => unknown) => void)[] = [];
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation((path) => /\/leaderboard\?/.test(path)
    ? new Promise((resolve, reject) => held.push((error, change = (page) => page) => error ? reject(error) : resolve(change(groupsResponse(path) as Record<string, unknown>))))
    : Promise.resolve(groupsResponse(path)));
  return held;
}

/** The stored page row with its rows' evidence split into parts, as the writer stores it, so the page reads REST for it. */
function splitRow(args: Parameters<typeof pageRow>[0]) {
  const row = pageRow(args, { total: 81 });
  /** One row with its evidence moved into a part. */
  const split = <T extends { configuration_id: string; evidence: unknown[] }>(item: T) =>
    ({ ...item, evidence: [], evidence_part: JSON.stringify(["pageEvidence", row.pageId, item.configuration_id]), evidence_count: item.evidence.length });
  return { ...row, page: { ...row.page, evidence_board_id: row.benchmarkId, items: row.page.items.map(split), incomplete: row.page.incomplete.map(split) } };
}

/** Open the page on a Zero page answer (its evidence split when `split`), hold REST pages, and set By task to the table of first-token p90 over All, searched. */
async function chooseTable(split = false, read = firstTokenRead()) {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze");
  const replica = pageReplica((args) => split ? splitRow(args) : pageRow(args, { total: 81 }));
  synced.zero = replica;
  vi.mocked(fetchAnalyzeBoard).mockResolvedValue(read as never);
  const pages = holdPages();
  mount("custom");
  if (split) await waitFor(() => { for (const settle of pages) act(() => settle()); expect(screen.getByRole("region", { name: "Time and speed" })).toBeTruthy(); });
  const card = await byTask();
  const opening = choices(card);
  fireEvent.click(card.getByRole("button", { name: "Time to first token, p90" }));
  fireEvent.click(card.getByRole("button", { name: "Table" }));
  fireEvent.click(card.getByRole("button", { name: opening.pressed.includes("All") ? "Lineup" : "All" }));
  fireEvent.change(card.getByRole("textbox", { name: "Search tasks" }), { target: { value: "af76ff" } });
  const chosen = choices(card);
  expect(chosen.pressed).toEqual(expect.arrayContaining(["Table", "Time to first token, p90"]));
  expect(chosen.search).toBe("af76ff");
  return { replica, pages, opening, chosen };
}

/** *read* as REST serves it to a viewer who may no longer see the task keyed *key*: key and name aliased, org gone. */
function masked(read: ReturnType<typeof firstTokenRead>, key: string) {
  const out = JSON.parse(JSON.stringify(read).replaceAll(key, "hidden task 1")) as typeof read;
  Object.assign(out.board.tasks.find((t) => t.task === "hidden task 1")!, { name: "hidden task 1", org: null });
  return out;
}

/** The key of the stored task whose name ends `af76ff`, the one `chooseTable` searches for. */
const searchedKey = () => firstTokenRead().board.tasks.find((t) => t.task.endsWith("af76ff"))!.task;

/** Watch the page's text boxes from now on; the returned call lists every value any of them showed, earlier ones included. */
function watchInputs() {
  const seen = new Set<string>();
  /** Note every input inside *node* as it reads now. */
  const look = (node: Node) => { if (node instanceof Element) for (const i of node.querySelectorAll("input")) seen.add(i.value); };
  /** Note the values each record shows, an attribute's previous value included. */
  const note = (records: MutationRecord[]) => records.forEach((r) => { if (r.oldValue !== null) seen.add(r.oldValue); r.addedNodes.forEach(look); look(r.target); });
  const observer = new MutationObserver(note);
  observer.observe(document.body, { subtree: true, childList: true, attributes: true, attributeFilter: ["value"], attributeOldValue: true });
  return () => { note(observer.takeRecords()); observer.disconnect(); return [...seen]; };
}

/** Have Zero answer that the shown page is gone, so the board leaves until REST answers. */
function withdraw(replica: ReturnType<typeof pageReplica>) {
  act(() => replica.publish(() => undefined));
  expect(screen.queryByRole("region", { name: "Time and speed" })).toBeNull();
}

it("keeps By task's display choices, not its search, when Zero withdraws the shown page and REST answers the same group, each time", async () => {
  const { replica, pages, chosen } = await chooseTable();
  withdraw(replica);
  expect(pages).toHaveLength(1);
  act(() => pages[0]());
  expect(choices(await byTask())).toEqual({ ...chosen, search: "" });
  // The row comes back and leaves again: the second return reopens the same choices.
  act(() => replica.publish((args) => pageRow(args, { total: 81 })));
  withdraw(replica);
  for (const settle of pages.slice(1)) act(() => settle());
  expect(choices(await byTask())).toEqual({ ...chosen, search: "" });
});

it("keeps By task's display choices through a server failure while the page is away, once Refresh reads it", async () => {
  const { replica, pages, chosen } = await chooseTable();
  withdraw(replica);
  await act(async () => pages[0](new CustomBenchmarkRequestError("Service unavailable", 503)));
  expect(screen.getByText("Service unavailable")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  for (const settle of pages.slice(1)) act(() => settle());
  expect(choices(await byTask())).toEqual({ ...chosen, search: "" });
});

/** Open the page as `chooseTable` does, then pick By task's second task in its chart and find it by its last characters. */
async function pickInChart(read = firstTokenRead()) {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze");
  const replica = pageReplica((args) => pageRow(args, { total: 81 }));
  synced.zero = replica;
  vi.mocked(fetchAnalyzeBoard).mockResolvedValue(read as never);
  const pages = holdPages();
  mount("custom");
  const card = await byTask();
  const picker = card.getByRole("combobox", { name: "Task" }) as HTMLSelectElement;
  const first = picker.value, other = [...picker.options].map((o) => o.value).find((t) => t !== first)!;
  fireEvent.change(picker, { target: { value: other } });
  fireEvent.change(card.getByRole("searchbox", { name: "Find a task" }), { target: { value: other.slice(-4) } });
  const chosen = choices(card);
  expect(chosen.task).toBe(other);
  return { replica, pages, first, other, chosen };
}

/** The By task card's article as drawn now. */
const byTaskArticle = () => within(screen.getByRole("region", { name: "Time and speed" })).getByRole("heading", { name: /^By task/ }).closest("article")!;

it("opens By task's chart on its first task with no search after the same return, as either could name a task now hidden", async () => {
  const { replica, pages, first, chosen } = await pickInChart();
  withdraw(replica);
  act(() => pages[0]());
  expect(choices(await byTask())).toEqual({ ...chosen, find: "", task: first });
});

it("keeps the first-token configuration card's measure and rows across the same return", async () => {
  const { replica, pages } = await chooseTable();
  const section = within(screen.getByRole("region", { name: "Time and speed" }));
  /** The configuration card, found afresh after each mount. */
  const card = () => within(within(screen.getByRole("region", { name: "Time and speed" })).getByRole("heading", { name: /^Time to first token by configuration/ }).closest("article")!);
  expect(section.getByRole("heading", { name: /^Time to first token by configuration/ })).toBeTruthy();
  const opening = card().getAllByRole("button", { pressed: true }).map((b: HTMLElement) => b.textContent);
  fireEvent.click(card().getByRole("button", { name: opening.includes("Time to first token, p50") ? "Time to first token, p90" : "Time to first token, p50" }));
  fireEvent.click(card().getByRole("button", { name: opening.includes("All") ? "Lineup" : "All" }));
  const chosen = card().getAllByRole("button", { pressed: true }).map((b: HTMLElement) => b.textContent);
  expect(chosen).not.toEqual(opening);
  withdraw(replica);
  act(() => pages[0]());
  await byTask();
  expect(card().getAllByRole("button", { pressed: true }).map((b: HTMLElement) => b.textContent)).toEqual(chosen);
});

it("reopens By task's chart on the first listed task when the picked one is gone", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  window.history.replaceState(null, "", "/?view=analyze");
  const replica = pageReplica((args) => pageRow(args, { total: 81 }));
  synced.zero = replica;
  vi.mocked(fetchAnalyzeBoard).mockResolvedValue(firstTokenRead() as never);
  const pages = holdPages();
  mount("custom");
  const card = await byTask();
  const picker = card.getByRole("combobox", { name: "Task" }) as HTMLSelectElement;
  const first = picker.value, other = [...picker.options].map((o) => o.value).find((t) => t !== first)!;
  fireEvent.change(picker, { target: { value: other } });
  // The same board comes back with the picked task renamed, as a task replaced in place would be.
  const renamed = JSON.parse(JSON.stringify(firstTokenRead()).replaceAll(other, "dev-contributor/t-fresh977"));
  vi.mocked(fetchAnalyzeBoard).mockResolvedValue(renamed as never);
  withdraw(replica);
  act(() => pages[0]());
  const back = choices(await byTask());
  expect(back.task).not.toBe(other);
  expect(back.task).toBe((within(screen.getByRole("region", { name: "Time and speed" })).getAllByRole("combobox", { name: "Task" })[0] as HTMLSelectElement).options[0].value);
});

it("reopens By task's choices on what the returned board still offers", async () => {
  const { replica, pages, chosen } = await chooseTable();
  // The same board comes back without first-token p90, so the card falls back to the measure it still lists.
  vi.mocked(fetchAnalyzeBoard).mockResolvedValue(firstTokenRead(false) as never);
  withdraw(replica);
  act(() => pages[0]());
  const back = choices(await byTask());
  expect(back.pressed).toEqual(chosen.pressed.filter((p: string | null) => p !== "Time to first token, p90"));
  expect(back.search).toBe("");
});

it("drops By task's choices when the group's page comes back on another board", async () => {
  const { replica, pages, opening } = await chooseTable();
  const other = { ...BOARD_STATUS, board_id: SECOND };
  vi.mocked(fetchAnalyzeBoardStatus).mockResolvedValue(other as never);
  vi.mocked(fetchAnalyzeBoard).mockResolvedValue({ ...firstTokenRead(), board_id: SECOND } as never);
  withdraw(replica);
  act(() => pages[0]());
  expect(choices(await byTask())).toEqual(opening);
});

// Runs after a case that answers with another board, so each case must start on the shared default answers again.
it("starts the next case on the stored board's own status and read", async () => {
  const [status, read] = [fetchAnalyzeBoardStatus, fetchAnalyzeBoard] as unknown as (() => Promise<unknown>)[];
  expect([await status(), await read()]).toEqual([BOARD_STATUS, BOARD_READ]);
});

it("drops By task's choices when the group's page comes back on another partition of the same board", async () => {
  const { replica, pages, opening } = await chooseTable();
  withdraw(replica);
  act(() => pages[0](undefined, (page) => ({ ...page, partition_id: "sha256:467b9" })));
  expect(choices(await byTask())).toEqual(opening);
});

it("drops By task's choices when REST refuses the withdrawn page, and a later answer does not bring them back", async () => {
  const { replica, pages, opening } = await chooseTable();
  withdraw(replica);
  await act(async () => pages[0](new CustomBenchmarkRequestError("Forbidden", 403)));
  expect(screen.queryByRole("region", { name: "Time and speed" })).toBeNull();
  expect(screen.getByText("Forbidden")).toBeTruthy();
  // Access returns: the page row comes back, the refused read is asked again, and REST answers.
  act(() => replica.publish((args) => pageRow(args, { total: 81 })));
  for (const settle of pages.slice(1)) act(() => settle());
  expect(choices(await byTask())).toEqual(opening);
});

it.each([["role changes", { role: "dev" }], ["viewer signs out and another signs in", { userId: "dev-other" }]] as const)(
  "drops By task's choices when the %s while the page is away, even once the first viewer is back", async (_change, away) => {
    const { replica, pages, opening } = await chooseTable();
    withdraw(replica);
    const viewer = identityStore.getSnapshot();
    act(() => identityStore.setIdentity({ ...viewer, ...away }));
    act(() => identityStore.setIdentity(viewer));
    for (const settle of pages) act(() => settle());
    expect(choices(await byTask())).toEqual(opening);
  });

it("drops By task's choices when the viewer leaves Metrics and comes back", async () => {
  const { opening } = await chooseTable();
  fireEvent.click(screen.getByRole("tab", { name: "SE Analyze" }));
  expect(screen.queryByRole("region", { name: "Time and speed" })).toBeNull();
  fireEvent.click(screen.getByRole("tab", { name: "Metrics" }));
  expect(choices(await byTask())).toEqual(opening);
});

it("reopens By task's table without its search when the same board comes back with the searched task hidden", async () => {
  const { replica, pages, chosen } = await chooseTable();
  vi.mocked(fetchAnalyzeBoard).mockResolvedValue(masked(firstTokenRead(), searchedKey()) as never);
  withdraw(replica);
  const inputs = watchInputs();
  act(() => pages[0]());
  const card = await byTask();
  expect(choices(card)).toEqual({ ...chosen, search: "" });
  expect(card.getByTitle("hidden task 1")).toBeTruthy();
  // No commit after the return, first or later, showed the old search.
  expect(inputs()).not.toContain("af76ff");
});

it("opens By task's chart on the board's first task, offering the alias, when the same board comes back with the picked task hidden", async () => {
  const { replica, pages, other } = await pickInChart();
  vi.mocked(fetchAnalyzeBoard).mockResolvedValue(masked(firstTokenRead(), other) as never);
  withdraw(replica);
  const inputs = watchInputs();
  act(() => pages[0]());
  const card = await byTask(), back = choices(card);
  expect(back.find).toBe("");
  expect(back.task).not.toBe(other);
  expect([...(card.getByRole("combobox", { name: "Task" }) as HTMLSelectElement).options].map((o) => o.value)).toContain("hidden task 1");
  expect(inputs()).not.toContain(other.slice(-4));
});

it.each([["without", false], ["with", true]] as const)("keeps By task's display choices when a page with split evidence returns %s a focus refresh", async (_how, focus) => {
  const { replica, pages, chosen } = await chooseTable(true);
  withdraw(replica);
  if (focus) act(() => { focusManager.setFocused(false); focusManager.setFocused(true); });
  await waitFor(() => { for (const settle of pages) act(() => settle()); expect(screen.getByRole("region", { name: "Time and speed" })).toBeTruthy(); });
  expect(choices(await byTask())).toEqual({ ...chosen, search: "" });
  act(() => focusManager.setFocused(undefined));
});

/** Press Refresh and answer each page read it asks, so the board is read again where it stands. */
async function refresh(pages: ReturnType<typeof holdPages>) {
  const asked = pages.length;
  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  await act(async () => {});
  for (const settle of pages.slice(asked)) act(() => settle());
}

it("opens By task on its defaults when another board is drawn where the old one stood", async () => {
  const { pages, opening } = await chooseTable();
  const article = byTaskArticle();
  vi.mocked(fetchAnalyzeBoardStatus).mockResolvedValue({ ...BOARD_STATUS, board_id: SECOND } as never);
  vi.mocked(fetchAnalyzeBoard).mockResolvedValue({ ...firstTokenRead(), board_id: SECOND } as never);
  await refresh(pages);
  await waitFor(() => expect(choices(within(article))).toEqual(opening));
  expect(byTaskArticle()).toBe(article);
});

it("clears By task's search, keeping its display choices, when the same board is drawn again in place with the searched task hidden", async () => {
  const { pages, chosen } = await chooseTable();
  const article = byTaskArticle();
  vi.mocked(fetchAnalyzeBoard).mockResolvedValue(masked(firstTokenRead(), searchedKey()) as never);
  await refresh(pages);
  await waitFor(() => expect(choices(within(article)).search).toBe(""));
  expect(choices(within(article))).toEqual({ ...chosen, search: "" });
  expect(within(article).getByTitle("hidden task 1")).toBeTruthy();
  expect(byTaskArticle()).toBe(article);
});

it("keeps By task's search while a refresh draws the same board with the same names in place", async () => {
  const { pages, chosen } = await chooseTable();
  const article = byTaskArticle(), read = vi.mocked(fetchAnalyzeBoard).mock.calls.length;
  await refresh(pages);
  await waitFor(() => expect(fetchAnalyzeBoard).toHaveBeenCalledTimes(read + 1));
  await act(async () => {});
  expect(choices(within(article))).toEqual(chosen);
  expect(byTaskArticle()).toBe(article);
});

it("reads nothing more while the viewer types in By task's search", async () => {
  await chooseTable();
  /** How many times each read has been asked so far. */
  const reads = () => [fetchCustomBenchmarkJson, fetchAnalyzeBoard, fetchAnalyzeBoardStatus].map((f) => vi.mocked(f).mock.calls.length);
  const before = reads();
  for (const text of ["a", "af", "af7"]) fireEvent.change(within(byTaskArticle()).getByRole("textbox", { name: "Search tasks" }), { target: { value: text } });
  await act(async () => {});
  expect(reads()).toEqual(before);
});

/** A tool or MCP server row as the writer stores it, on configuration `config`. */
const toolRow = (config: string, kind: "tool" | "server", name: string, calls = 4) => ({ config, kind, name, calls, trials: 2, traced: 2, per_trial: calls / 2 });

/** The board read with the tool rows `rows` makes from its two configurations' keys. */
function tooled(rows: (a: string, b: string) => ReturnType<typeof toolRow>[]) {
  const read = firstTokenRead(), [a, b] = read.board.configurations.map((c) => c.key);
  return { ...read, board: { ...read.board, tool_names: rows(a, b) } };
}

/** An MCP server on the first configuration and a tool on the second. */
const TOOLS = (a: string, b: string) => [toolRow(a, "server", "review_server977"), toolRow(b, "tool", "review_tool977")];

/** Press Refresh with the board read answering `read`, and wait until the board has been read again where it stands. */
async function redraw(pages: ReturnType<typeof holdPages>, read: unknown) {
  const asked = vi.mocked(fetchAnalyzeBoard).mock.calls.length;
  vi.mocked(fetchAnalyzeBoard).mockResolvedValue(read as never);
  await refresh(pages);
  await waitFor(() => expect(fetchAnalyzeBoard).toHaveBeenCalledTimes(asked + 1));
  await act(async () => {});
}

it.each([
  ["come back reversed", (a: string, b: string) => [...TOOLS(a, b)].reverse()],
  ["list the server under a second configuration too", (a: string, b: string) => [...TOOLS(a, b), toolRow(b, "server", "review_server977")]],
  ["rename the server", (a: string, b: string) => [toolRow(a, "server", "new_review_server977"), TOOLS(a, b)[1]]],
  ["move the server to the tools", (a: string, b: string) => [toolRow(a, "tool", "review_server977"), TOOLS(a, b)[1]]],
] as const)("keeps By task's search and picked task when the same board's tool rows %s in place", async (_how, rows) => {
  const { pages, chosen } = await pickInChart(tooled(TOOLS));
  const article = byTaskArticle();
  await redraw(pages, tooled(rows));
  expect(choices(within(article))).toEqual(chosen);
  expect(byTaskArticle()).toBe(article);
});

it("keeps By task's table search when the same board's tools are renamed in place", async () => {
  const { pages, chosen } = await chooseTable(false, tooled(TOOLS));
  const article = byTaskArticle();
  await redraw(pages, tooled((a, b) => [toolRow(a, "server", "new_review_server977"), toolRow(b, "tool", "new_review_tool977")]));
  expect(choices(within(article))).toEqual(chosen);
  expect(byTaskArticle()).toBe(article);
});

it("keeps By task's search when the same board adds a task in place, and clears it once that task goes again", async () => {
  const { pages, chosen } = await chooseTable();
  const article = byTaskArticle();
  const added = firstTokenRead();
  added.board.tasks.push({ ...added.board.tasks[0], task: "dev-contributor/t-added977", name: "t-added977" });
  await redraw(pages, added);
  expect(choices(within(article))).toEqual(chosen);
  await redraw(pages, firstTokenRead());
  expect(choices(within(article))).toEqual({ ...chosen, search: "" });
  expect(byTaskArticle()).toBe(article);
});

/** `firstTokenRead` with its tasks keyed `alpha/twin`, `beta/twin` and `gamma/twin` and named `twin`, as twins in three orgs are stored, less the row of `gone`. */
function twinRead(gone?: string) {
  const twins = ["alpha/twin", "beta/twin", "gamma/twin"], keys = firstTokenRead().board.tasks.map((t) => t.task);
  const read = JSON.parse(keys.reduce((text, key, i) => text.replaceAll(key, twins[i]), JSON.stringify(firstTokenRead()))) as ReturnType<typeof firstTokenRead>;
  read.board.tasks = read.board.tasks.filter((t) => t.task !== gone).map((t) => ({ ...t, org: t.task.split("/")[0], name: "twin" }));
  return read;
}

it("clears By task's find and pick in place when the same board drops a twin task's row but keeps its cells", async () => {
  const { pages, first, other, chosen } = await pickInChart(twinRead());
  const article = byTaskArticle();
  await redraw(pages, twinRead(other));
  expect(choices(within(article))).toEqual({ ...chosen, find: "", task: first });
  expect(byTaskArticle()).toBe(article);
});

it("clears By task's table search in place when the same board drops a twin task's row but keeps its cells", async () => {
  const { pages, chosen } = await chooseTable(false, twinRead());
  const article = byTaskArticle();
  await redraw(pages, twinRead("beta/twin"));
  expect(choices(within(article))).toEqual({ ...chosen, search: "" });
  expect(byTaskArticle()).toBe(article);
});

/** *read* without first-token p90, so By task still offers p50 but not the p90 `chooseTable` presses. */
function withoutP90(read = firstTokenRead()) {
  /** Whether *row* is not a first-token p90 row. */
  const kept = (row: { key: string }) => row.key !== "ttft_p90_ms";
  Object.assign(read.board, { metrics: read.board.metrics.filter(kept), configs: read.board.configs.filter(kept), cells: read.board.cells.filter(kept) });
  return read;
}

it("shows By task's first listed measure while the same board drops the pressed one in place, that one once it is back, and a measure pressed meanwhile instead", async () => {
  const { pages, chosen } = await chooseTable();
  const article = byTaskArticle(), card = within(article);
  /** The measure chips as drawn now, the first listed first. */
  const measures = () => within(card.getByRole("group", { name: "Metric" })).getAllByRole("button");
  await redraw(pages, withoutP90());
  expect(card.queryByRole("button", { name: "Time to first token, p90" })).toBeNull();
  expect(measures().map((b) => b.getAttribute("aria-pressed"))[0]).toBe("true");
  await redraw(pages, firstTokenRead());
  expect(choices(card)).toEqual(chosen);
  await redraw(pages, withoutP90());
  fireEvent.click(card.getByRole("button", { name: "Time to first token, p50" }));
  await redraw(pages, firstTokenRead());
  expect(choices(card).pressed).toEqual(expect.arrayContaining(["Time to first token, p50"]));
  expect(choices(card).pressed).not.toContain("Time to first token, p90");
  expect(byTaskArticle()).toBe(article);
});
