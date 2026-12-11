// The public Benchmarks page: the app's values, stored sort orders, paging, and nothing that opens further.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { parseHTML } from "linkedom";
import { startPublicBenchmark } from "../src/lib/public-benchmark/client.ts";
import {
  connectionKind, formatDuration, formatTimestamp, meanLabel, mountCards, mountPage, nextSort, runChunks, usageCells,
} from "../src/lib/public-benchmark/render.ts";

/** Every frame a page asked to be told about on resize, with the callback a browser would run. */
const observed = [];
globalThis.ResizeObserver = class {
  /** Keep the callback a resize runs. */
  constructor(callback) { this.callback = callback; }
  /** Record the target; the test fires the callback by hand. */
  observe(target) { observed.push({ target, fire: this.callback }); }
};
/** Node has no frames, so a deferred callback runs at once unless a test holds it. */
globalThis.requestAnimationFrame = callback => { callback(0); return 0; };

/** The documents the real writer stored, fresh for each test. */
const parts = () => JSON.parse(readFileSync(new URL("./fixtures/public-benchmark-parts.json", import.meta.url), "utf8"));
/** The stored document named *name*. */
const part = (stored, name) => stored.find(entry => entry.part === name);
const LISTING = "11111111-1111-4111-8111-111111111111";
/** A listing's stored card as Zero gives it, with any fields replaced. */
const card = (listingId = LISTING, fields = {}) => {
  const { content } = part(parts(), "card");
  return { listingId, part: "card", content: { ...content, ...fields } };
};
/** The first chunk's stored runs. */
const FIRST_RUNS = () => part(parts(), "runs:0").content.runs;

/** A page in a fresh document, with the chunks it last asked for. */
function page() {
  const { document, HTMLElement } = parseHTML("<!doctype html><html><body><main></main></body></html>");
  // linkedom tracks no focus, so keep what a browser's `focus()` leaves: only a control or a tab stop takes it.
  HTMLElement.prototype.focus = function () { if (this.matches("button, a[href], input, select, textarea, [tabindex]")) this.ownerDocument.activeElement = this; };
  const root = document.querySelector("main");
  const asked = [];
  const view = mountPage(root, chunks => asked.push([...chunks]));
  return { root, document, asked, view, HTMLElement };
}

/** Give every element a laid-out height of *row* px and no scrollbar until the test ends; linkedom lays nothing out. */
function layout(t, HTMLElement, row = 30) {
  const heights = { row };
  Object.defineProperty(HTMLElement.prototype, "offsetHeight", { get: () => heights.row, configurable: true });
  Object.defineProperty(HTMLElement.prototype, "clientHeight", { get: () => heights.row - 2, configurable: true });
  t.after(() => {
    delete HTMLElement.prototype.offsetHeight;
    delete HTMLElement.prototype.clientHeight;
  });
  return heights;
}

/** Stored parts whose leaderboard holds `count` finished rows, each order listing them top to bottom. */
function boardOf(count) {
  const stored = parts();
  const board = part(stored, "leaderboard").content;
  const [row] = board.rows;
  board.rows = Array.from({ length: count }, (_, index) => ({ ...row, rank: index + 1, model: `model-${index}` }));
  const order = board.rows.map((_, index) => index);
  board.orders = { "cost:desc": [...order].reverse(), "cost:asc": order, "harness:desc": [...order].reverse(), "harness:asc": order };
  return stored;
}

/** The leaderboard's scrolling frame. */
const boardFrame = root => table(root, "Leaderboard").closest(".tableWrap");
/** The label of each sort control in the leaderboard's header. */
const sortLabels = root => [...table(root, "Leaderboard").querySelectorAll("th .sortButton")].map(node => node.textContent);

/** The cell text of each row of a table. */
const cells = table => [...table.querySelectorAll(":scope > tbody > tr")].map(row => [...row.querySelectorAll(":scope > td")].map(cell => cell.textContent));
/** The table with this label. */
const table = (root, label) => root.querySelector(`table[aria-label="${label}"]`);
/** Every column heading under *found*. */
const heads = found => [...found.querySelectorAll("th")].map(cell => cell.textContent);
/** Click the button with this label. */
const click = (root, label) => [...root.querySelectorAll("button")].find(node => node.textContent === label).click();

/** `count` tasks in stored parts of fifty, each with one graded trial. */
function manyTasks(count) {
  const [sample] = part(parts(), "tasks:0").content.tasks;
  const stored = parts().filter(entry => !entry.part.startsWith("tasks:"));
  const tasks = Array.from({ length: count }, (_, ordinal) => ({ ...sample, ordinal, name: `task-${ordinal}` }));
  for (let at = 0; at < count; at += 50) stored.push({ part: `tasks:${at / 50}`, digest: "d", content: { tasks: tasks.slice(at, at + 50) } });
  return stored;
}

test("the leaderboard shows every value, with model, harness and reasoning in one cell", () => {
  const { root, view } = page();
  view.setParts(parts(), true);
  const board = table(root, "Leaderboard");
  assert.equal(board.querySelectorAll("thead th").length, 9);
  assert.deepEqual(sortLabels(root), ["Rank", "Model", "Harness", "Reasoning", "Mean score", "Rounds", "Tasks",
    "Tokens per round", "Time per round", "Cost per round", "pass@1"]);
  assert.deepEqual(cells(board), [["1", "model-acodex / 1.0.0 · high", "0.7500", "1", "2/2", "2.4K2,400", "2:00", "$0.50", "50.00%"]]);
  const model = board.querySelector("tbody td.modelCell");
  assert.deepEqual([...model.children].map(node => node.textContent), ["model-a", "codex / 1.0.0 · high"]);
});

test("token counts read compact, with the exact count on hover and for screen readers", () => {
  const stored = parts();
  part(stored, "leaderboard").content.rows[0].tokens_per_round = 454_728_459;
  const { root, view } = page();
  view.setParts(stored, true);
  const tokens = table(root, "Leaderboard").querySelectorAll("tbody td")[5];
  assert.equal(tokens.querySelector('[aria-hidden="true"]').textContent, "454.7M");
  assert.equal(tokens.querySelector(".srOnly").textContent, "454,728,459");
  assert.equal(tokens.getAttribute("title"), "454,728,459 tokens");
  assert.deepEqual(usageCells({ rounds: 1, tokens_per_round: 812, completion_seconds_per_round: null, cost_per_round: null }).tokens, "812");
});

test("compact token counts keep four significant digits across K, M and B, so rows compare fairly", () => {
  /** The compact and exact token text of a one-round row using *tokens*. */
  const shown = tokens => {
    const usage = usageCells({ rounds: 1, tokens_per_round: tokens, completion_seconds_per_round: null, cost_per_round: null });
    return [usage.tokens, usage.exactTokens];
  };
  assert.deepEqual(shown(1_476_687_786), ["1.477B", "1,476,687,786"], "1.5B beside 454.7M hid a real difference");
  assert.deepEqual(shown(454_728_459), ["454.7M", "454,728,459"]);
  assert.deepEqual(shown(39_512_345), ["39.51M", "39,512,345"]);
  assert.deepEqual(shown(2_400), ["2.4K", "2,400"]);
});

test("the leaderboard shows its header and five rows, and scrolls the rest inside its frame", t => {
  const { root, view, HTMLElement } = page();
  layout(t, HTMLElement);
  view.setParts(boardOf(6), true);
  const frame = boardFrame(root);
  assert.equal(cells(table(root, "Leaderboard")).length, 6, "every row stays in the table");
  assert.ok(frame.classList.contains("scrolls"));
  assert.equal(frame.style.maxHeight, "181px", "30 header + 5 rows of 30 + 1");
  assert.ok(observed.some(entry => entry.target === frame), "the frame is watched for resizes");
});

test("a leaderboard of five rows or fewer keeps its natural height", t => {
  const { root, view, HTMLElement } = page();
  layout(t, HTMLElement);
  view.setParts(boardOf(5), true);
  assert.equal(boardFrame(root).classList.contains("scrolls"), false);
  assert.equal(boardFrame(root).style.maxHeight, "");
});

test("the five-row frame survives a sort, a second update and a resize", t => {
  const { root, view, HTMLElement } = page();
  const heights = layout(t, HTMLElement);
  view.setParts(boardOf(8), true);
  const frame = boardFrame(root);
  frame.scrollTop = 120;
  click(root, "Cost per round");
  assert.equal(cells(table(root, "Leaderboard"))[0][1].startsWith("model-7"), true);
  assert.equal(frame.style.maxHeight, "181px");
  assert.equal(frame.scrollTop, 0, "a sort shows its first rows");
  view.setParts(boardOf(8), true);
  assert.equal(boardFrame(root), frame, "the frame is the same element after an update");
  assert.equal(frame.style.maxHeight, "181px");
  heights.row = 40;
  const frames = [];
  t.mock.method(globalThis, "requestAnimationFrame", callback => frames.push(callback));
  observed.filter(entry => entry.target === frame).at(-1).fire();
  // Refitting inside the callback would resize the watched frame, which Chrome reports as a ResizeObserver loop.
  assert.equal(frame.style.maxHeight, "181px", "the refit waits for the next frame");
  for (const callback of frames.splice(0)) callback();
  assert.equal(frame.style.maxHeight, "241px", "40 header + 5 rows of 40 + 1");
});

test("an unfinished row carries no coverage caveat, shown, spoken or in a title; its Tasks cell holds the count", /** The row's usage cells hold their figures and the exact-token title only. */ () => {
  const stored = parts();
  const board = part(stored, "leaderboard").content;
  const [row] = board.rows;
  board.rows = [row, { ...row, rank: null, rounds: 0, covered_tasks: 1, unfinished: true, mean_score: 0.5 }];
  const { root, view } = page();
  view.setParts(stored, true);
  const [, partial] = [...table(root, "Leaderboard").querySelectorAll("tbody tr")];
  const tasks = partial.querySelectorAll("td")[4];
  assert.equal(tasks.textContent, `1/${row.task_count}`);
  const usage = [...partial.querySelectorAll("td")].slice(5, 8);
  assert.deepEqual(usage.map(/** Read one usage cell's title. */ (cell) => cell.title), ["2,400 tokens", "", ""]);
  // The tokens cell holds the compact count and, for a screen reader, the exact one.
  assert.deepEqual(usage.map(/** Read one usage cell's text. */ (cell) => cell.textContent), ["2.4K2,400", "2:00", "$0.50"]);
});

test("the merged model cell still offers the model, harness and reasoning sorts", () => {
  const { root, view } = page();
  view.setParts(boardOf(3), true);
  /** The model names, top to bottom. */
  const models = () => cells(table(root, "Leaderboard")).map(line => line[1].split("codex")[0]);
  click(root, "Harness");
  assert.deepEqual(models(), ["model-2", "model-1", "model-0"]);
  const heading = root.querySelector('button[data-focus="sort:harness"]').closest("th");
  assert.equal(heading.getAttribute("aria-sort"), "descending");
  assert.equal(root.querySelector('button[data-focus="sort:harness"]').dataset.sort, "descending");
  assert.equal(root.querySelector('button[data-focus="sort:model"]'), null, "no stored model order, so no model sort");
});

test("the task list shows the app's columns, with its running position", () => {
  const { root, view } = page();
  view.setParts(parts(), true);
  const tasks = table(root, "Benchmark tasks");
  assert.deepEqual(heads(tasks), ["#", "Task", "Benchmark", "Domain", "Capability", "Graded trials"]);
  const [first] = part(parts(), "tasks:0").content.tasks;
  assert.deepEqual(cells(tasks)[0], ["1", `${first.name}v${first.version}${first.title}`, "—", "—", "—", "1"]);
});

test("a task's title line shows only when it says something the name does not", () => {
  const stored = parts();
  const [same, other] = part(stored, "tasks:0").content.tasks;
  same.title = same.name;
  other.title = "Stride piano in G major";
  const { root, view } = page();
  view.setParts(stored, true);
  const [first, second] = table(root, "Benchmark tasks").querySelectorAll("tbody td.taskCell");
  assert.equal(first.querySelector(".taskTitle"), null, "a title equal to the name would print the name twice");
  assert.equal(first.textContent, `${same.name}v${same.version}`);
  assert.equal(second.querySelector(".taskTitle").textContent, "Stride piano in G major");
});

test("a task reads by its name and version alone, with no org before it", /** Fails if every task gets its org back, as main drew it. */ () => {
  const stored = parts();
  const [task] = part(stored, "tasks:0").content.tasks;
  task.org = "dev-admin";
  task.name = "finqa-530-fork";
  task.version = 1;
  const { root, view } = page();
  view.setParts(stored, true);
  const cell = table(root, "Benchmark tasks").querySelector("tbody td.taskCell");
  assert.equal(cell.querySelectorAll(".taskOrg").length, 0);
  assert.equal(cell.firstChild.className, "taskName");
  assert.doesNotMatch(cell.textContent, /dev-admin/);
  assert.equal(`${cell.querySelector(".taskName").textContent} ${cell.querySelector(".taskVersion").textContent}`, "finqa-530-fork v1");
});

test("a name two orgs share shows each task's org, breaking after the slash, and only those tasks", /** Fails if the org is hidden on a clash too, or if the runs table loses it. */ () => {
  const stored = parts();
  const { tasks } = part(stored, "tasks:0").content;
  const [mine, theirs] = tasks;
  tasks.push({ ...theirs, ordinal: theirs.ordinal + 1, org: "dev-admin", name: "omnimath-1711" });
  Object.assign(mine, { org: "dev-admin", name: "finqa-530" });
  Object.assign(theirs, { org: "acme", name: "finqa-530" });
  const { root, view } = page();
  view.setParts(stored, true);
  const [first, second, third] = table(root, "Benchmark tasks").querySelectorAll("tbody td.taskCell");
  assert.equal(first.querySelector(".taskOrg").textContent, "dev-admin/");
  assert.equal(second.querySelector(".taskOrg").textContent, "acme/");
  // Measured at 1440px on 2026-11-13: with no break point after the slash, Chrome split "dev-" from "admin/".
  assert.equal(first.querySelector(".taskOrg").nextSibling?.nodeName, "WBR", "the slash offers no break point, so the owner's hyphen takes it");
  assert.equal(third.querySelectorAll(".taskOrg").length, 0, "a name no other org uses stays bare");
  click(root, "Show all graded runs");
  view.setRuns(0, FIRST_RUNS());
  const runs = table(root, `Graded runs of dev-admin/finqa-530 v${mine.version}`);
  assert.ok(runs, "the runs table is named as its task reads");
  assert.equal(runs.closest(".tableWrap").getAttribute("aria-label"), `Graded runs table of dev-admin/finqa-530 v${mine.version}`,
    "the scroll region a screen reader may announce first names the task as its table does");
});

test("a name two orgs share shows each task's org when the two tasks sit on different pages and parts", /** Fails if shared names are found per page or per part, not over every stored part. */ () => {
  const stored = parts();
  const first = part(stored, "tasks:0");
  const [mine] = first.content.tasks;
  Object.assign(mine, { org: "dev-admin", name: "finqa-530" });
  first.content.tasks = [mine, ...Array.from({ length: 100 }, /** Filler task *n*, after `mine`. */ (_, n) => ({ ...mine, ordinal: mine.ordinal + 1 + n, name: `filler-${n}` }))];
  stored.push({ ...first, part: "tasks:1", content: { tasks: [{ ...mine, ordinal: mine.ordinal + 101, org: "acme" }] } });
  const { root, view } = page();
  view.setParts(stored, true);
  /** The org on the cell of the task named *name* on the page on screen. */
  const orgOf = name => [...table(root, "Benchmark tasks").querySelectorAll("tbody td.taskCell")]
    .find(/** Whether *cell* names *name*. */ cell => cell.querySelector(".taskName").textContent === name)?.querySelector(".taskOrg")?.textContent;
  assert.equal(orgOf("finqa-530"), "dev-admin/", "page 1 holds only dev-admin's task, and it still shows its org");
  click(root, "Next page");
  assert.equal(orgOf("finqa-530"), "acme/", "page 2's task, from another part, shows its org too");
});

test("a partial snapshot that has not yet brought the other org's task back keeps the shared name's org", /** Fails if names are found shared over a reconnect's partial rows instead of the last complete set. */ () => {
  const stored = parts();
  const [mine] = part(stored, "tasks:0").content.tasks;
  Object.assign(mine, { org: "dev-admin", name: "finqa-530" });
  stored.push({ ...part(stored, "tasks:0"), part: "tasks:1", content: { tasks: [{ ...mine, ordinal: mine.ordinal + 101, org: "acme" }] } });
  const { root, view } = page();
  view.setParts(stored, true);
  view.setParts(stored.filter(/** Every part but acme's. */ entry => entry.part !== "tasks:1"), false);
  const [cell] = table(root, "Benchmark tasks").querySelectorAll("tbody td.taskCell");
  assert.equal(cell.querySelector(".taskOrg")?.textContent, "dev-admin/", "the partial read lacks acme's task, but the last complete set shared the name");
});

test("a cached page snapshot keeps shared task names until the server confirms completion", /** A later complete answer replaces the shared-name evidence. */ () => {
  const stored = parts();
  const [mine, theirs] = part(stored, "tasks:0").content.tasks;
  Object.assign(mine, { org: "dev-admin", name: "finqa-530" });
  Object.assign(theirs, { org: "acme", name: "finqa-530" });
  const partial = stored.map(entry => entry.part === "tasks:0" ? { ...entry, content: { tasks: [mine] } } : entry);
  const { document } = parseHTML("<!doctype html><html><body><main></main></body></html>");
  const root = document.querySelector("main");
  const { FakeZero, made } = fakeZero();
  startPublicBenchmark(root, "https://zero.example", LISTING, { Client: FakeZero });
  const [documents] = made[0].views;
  documents.fire(stored, "complete");
  documents.fire(partial, "cached");
  const cell = [...table(root, "Benchmark tasks").querySelectorAll("tbody td.taskCell")]
    .find(entry => entry.querySelector(".taskName").textContent === "finqa-530");
  assert.equal(cell.querySelector(".taskOrg")?.textContent, "dev-admin/");
  documents.fire(partial, "complete");
  const completeCell = [...table(root, "Benchmark tasks").querySelectorAll("tbody td.taskCell")]
    .find(entry => entry.querySelector(".taskName").textContent === "finqa-530");
  assert.equal(completeCell.querySelectorAll(".taskOrg").length, 0);
});

test("a complete snapshot without the other org's task drops the org from the name and its runs table", /** Fails if a complete read adds to the shared names instead of replacing them. */ () => {
  const stored = parts();
  const [mine] = part(stored, "tasks:0").content.tasks;
  Object.assign(mine, { org: "dev-admin", name: "finqa-530" });
  stored.push({ ...part(stored, "tasks:0"), part: "tasks:1", content: { tasks: [{ ...mine, ordinal: mine.ordinal + 101, org: "acme" }] } });
  const { root, view } = page();
  view.setParts(stored, true);
  view.setParts(stored.filter(/** Every part but acme's. */ entry => entry.part !== "tasks:1"), true);
  const [cell] = table(root, "Benchmark tasks").querySelectorAll("tbody td.taskCell");
  assert.equal(cell.querySelectorAll(".taskOrg").length, 0, "no other org uses the name in the complete read");
  click(root, "Show all graded runs");
  view.setRuns(0, FIRST_RUNS());
  assert.ok(table(root, `Graded runs of finqa-530 v${mine.version}`), "the runs table is named without the org too");
});

test("versions of one org's task share its name and stay bare, since no other org uses it", /** Fails if a name's owners are counted by task or by version, not by org. */ () => {
  const stored = parts();
  const [first, second] = part(stored, "tasks:0").content.tasks;
  Object.assign(first, { org: "dev-admin", name: "finqa-530", version: 1 });
  Object.assign(second, { org: "dev-admin", name: "finqa-530", version: 2 });
  const { root, view } = page();
  view.setParts(stored, true);
  const [one, two] = table(root, "Benchmark tasks").querySelectorAll("tbody td.taskCell");
  assert.deepEqual([one.querySelectorAll(".taskOrg").length, two.querySelectorAll(".taskOrg").length], [0, 0]);
  assert.deepEqual([one.querySelector(".taskVersion").textContent, two.querySelector(".taskVersion").textContent], ["v1", "v2"]);
});

test("each version of one task names its graded runs table with its version, as its cell reads", /** Fails if two versions' runs tables share one name, so a screen reader cannot tell them apart. */ () => {
  const stored = parts();
  const [first, second] = part(stored, "tasks:0").content.tasks;
  Object.assign(first, { org: "dev-admin", name: "finqa-530", version: 1 });
  Object.assign(second, { org: "dev-admin", name: "finqa-530", version: 2 });
  const { root, view } = page();
  view.setParts(stored, true);
  click(root, "Show all graded runs");
  view.setRuns(0, FIRST_RUNS());
  assert.ok(table(root, "Graded runs of finqa-530 v1"), "the first version's runs are named with v1");
  assert.ok(table(root, "Graded runs of finqa-530 v2"), "the second version's runs are named with v2");
});

test("a row with no rank shows a dash and keeps its stored order", () => {
  const stored = parts();
  const board = part(stored, "leaderboard").content;
  const [row] = board.rows;
  board.rows = [row, { ...row, rank: null, model: "model-b", mean_score: null, unfinished: true }];
  const { root, view } = page();
  view.setParts(stored, true);
  const rows = cells(table(root, "Leaderboard"));
  assert.deepEqual(rows.map(line => line[0]), ["1", "—"]);
  assert.deepEqual(rows.map(line => line[1].split("codex")[0]), ["model-a", "model-b"]);
  assert.equal(rows[1][2], "");
  assert.equal(root.querySelectorAll("tr.unfinished").length, 1);
});

test("a header click reorders from the stored list, and a third click returns to stored order", () => {
  const stored = parts();
  const board = part(stored, "leaderboard").content;
  board.rows = [board.rows[0], { ...board.rows[0], rank: 2, model: "model-b" }];
  board.orders = { "cost:desc": [1, 0], "cost:asc": [0, 1] };
  const { root, view } = page();
  view.setParts(stored, true);
  /** The model column, top to bottom. */
  const models = () => cells(table(root, "Leaderboard")).map(line => line[1].split("codex")[0]);
  assert.deepEqual(models(), ["model-a", "model-b"]);
  click(root, "Cost per round");
  assert.deepEqual(models(), ["model-b", "model-a"]);
  assert.equal(root.querySelector('button[data-focus="sort:cost"]').parentElement.getAttribute("aria-sort"), "descending");
  click(root, "Cost per round");
  assert.deepEqual(models(), ["model-a", "model-b"]);
  click(root, "Cost per round");
  assert.equal(root.querySelector('button[data-focus="sort:cost"]').parentElement.getAttribute("aria-sort"), "none");
  assert.equal(root.querySelector('button[data-focus="sort:model"]'), null);
});

test("sorting cycles descending, ascending, off", () => {
  assert.equal(nextSort(null, "cost"), "cost:desc");
  assert.equal(nextSort("cost:desc", "cost"), "cost:asc");
  assert.equal(nextSort("cost:asc", "cost"), null);
  assert.equal(nextSort("rank:asc", "cost"), "cost:desc");
});

test("two rows that read the same at four places with different ranks show twelve", () => {
  const row = { rank: 1, mean_score: 0.75001 };
  const rows = [row, { rank: 2, mean_score: 0.75002 }, { rank: null, mean_score: 0.75003 }];
  assert.equal(meanLabel(row, rows), "0.750010000000");
  assert.equal(meanLabel({ rank: 1, mean_score: 0.75 }, [{ rank: 1, mean_score: 0.75 }, { rank: 1, mean_score: 0.75 }]), "0.7500");
});

test("a row with no complete round shows its summed figures, and dashes with nothing recorded", /** usageCells labels a summed row's figures with no coverage note. */ () => {
  const row = { rounds: 0, covered_tasks: 184, task_count: 330, tokens_per_round: 1200, completion_seconds_per_round: null, cost_per_round: 0.005, cost_estimated: true };
  assert.deepEqual(usageCells(row), { tokens: "1.2K", exactTokens: "1,200", duration: "Not recorded", cost: "$0.0050" });
  assert.deepEqual(usageCells({ ...row, tokens_per_round: null, cost_per_round: null }), { tokens: "—", exactTokens: null, duration: "—", cost: "—" });
});

test("durations and dates read as the app's", () => {
  assert.equal(formatDuration(850), "850ms");
  assert.equal(formatDuration(1200), "1.2s");
  assert.equal(formatDuration(59_949), "59.9s");
  assert.equal(formatDuration(123_000), "2:03");
  assert.equal(formatDuration(3_723_000), "1:02:03");
  assert.equal(formatTimestamp("2026-10-06T17:20:00Z", "America/New_York"), "2026-10-06 13:20 EDT");
});

test("graded runs open with the app's columns and drop on hide", () => {
  const { root, asked, view } = page();
  view.setParts(parts(), true);
  assert.deepEqual(asked.at(-1), []);
  assert.equal(root.querySelector(".runsTable"), null);
  click(root, "Show all graded runs");
  assert.deepEqual(asked.at(-1), [0]);
  assert.match(root.textContent, /Loading graded runs/);
  view.setRuns(0, FIRST_RUNS());
  const [first] = part(parts(), "tasks:0").content.tasks;
  const runs = table(root, `Graded runs of ${first.name} v${first.version}`);
  const region = runs.closest(".tableWrap");
  assert.notEqual(region, table(root, "Benchmark tasks").closest(".tableWrap"), "the runs scroll sideways in a frame of their own");
  assert.equal(region.getAttribute("role"), "region");
  assert.equal(region.hasAttribute("tabindex"), false, "a runs frame with nothing to scroll is not a tab stop");
  assert.ok(region.parentElement.classList.contains("tableFade"), "the frame's host draws its edge cue");
  assert.deepEqual(heads(runs), ["Date ran", "Version", "Run elapsed", "Model", "Harness", "Reasoning", "Best grade", "pass@1", "Trials", "Tokens", "Cost"]);
  const row = cells(runs)[0];
  assert.deepEqual(row.slice(1), ["v1", "—", "openai/model-a", "codex 1.0.0", "high", "1.00", "100.00%", "1", "1,200 total", "$0.25"]);
  click(root, "Hide all graded runs");
  assert.deepEqual(asked.at(-1), []);
  assert.equal(root.querySelector(".runsTable"), null);
});

test("a runs frame wider than the page is a tab stop, so the keyboard can scroll it", t => {
  const { root, view, HTMLElement } = page();
  Object.defineProperty(HTMLElement.prototype, "scrollWidth", { get: () => 900, configurable: true });
  Object.defineProperty(HTMLElement.prototype, "clientWidth", { get: () => 600, configurable: true });
  t.after(() => { delete HTMLElement.prototype.scrollWidth; delete HTMLElement.prototype.clientWidth; });
  view.setParts(parts(), true);
  click(root, "Show all graded runs");
  view.setRuns(0, FIRST_RUNS());
  const [first] = part(parts(), "tasks:0").content.tasks;
  const region = table(root, `Graded runs of ${first.name} v${first.version}`).closest(".tableWrap");
  assert.equal(region.getAttribute("tabindex"), "0");
  assert.ok(region.classList.contains("scrollsX"), "its right edge shows the fade");
});

test("an opened runs frame keeps its sideways scroll when a live update redraws the task list", () => {
  const { root, view } = page();
  view.setParts(parts(), true);
  click(root, "Show all graded runs");
  view.setRuns(0, FIRST_RUNS());
  const [first] = part(parts(), "tasks:0").content.tasks;
  /** The scrolling frame around the first task's runs table. */
  const region = () => table(root, `Graded runs of ${first.name} v${first.version}`).closest(".tableWrap");
  const opened = region();
  opened.scrollLeft = 150;
  view.setRuns(0, FIRST_RUNS());
  assert.notEqual(region(), opened, "the update rebuilds the frame");
  assert.equal(region().scrollLeft, 150, "a reader comparing pass rates would be thrown back to the first column");
});

test("a focused runs frame keeps keyboard focus when a live update redraws it", t => {
  const { root, view, HTMLElement } = page();
  Object.defineProperty(HTMLElement.prototype, "scrollWidth", { get: () => 900, configurable: true });
  Object.defineProperty(HTMLElement.prototype, "clientWidth", { get: () => 600, configurable: true });
  t.after(() => { delete HTMLElement.prototype.scrollWidth; delete HTMLElement.prototype.clientWidth; });
  view.setParts(parts(), true);
  click(root, "Show all graded runs");
  view.setRuns(0, FIRST_RUNS());
  const [first] = part(parts(), "tasks:0").content.tasks;
  /** The scrolling frame around the first task's runs table. */
  const region = () => table(root, `Graded runs of ${first.name} v${first.version}`).closest(".tableWrap");
  assert.equal(region().getAttribute("tabindex"), "0", "a frame that scrolls sideways is where the keyboard lands");
  region().focus();
  assert.ok(root.ownerDocument.activeElement === region(), "the reader tabbed into the frame");
  view.setRuns(0, FIRST_RUNS());
  assert.equal(region().getAttribute("tabindex"), "0");
  assert.ok(root.ownerDocument.activeElement === region(), "arrow keys would stop scrolling until the reader tabs back in");
});

test("a cost shows no estimated note, whatever the part's flag says", () => {
  const stored = parts();
  const [row] = part(stored, "leaderboard").content.rows;
  part(stored, "leaderboard").content.rows = [{ ...row, cost_estimated: true }, { ...row, model: "model-b", cost_estimated: false }];
  const { root, view } = page();
  view.setParts(stored, true);
  const costs = [...table(root, "Leaderboard").querySelectorAll("tbody tr")].map(tr => tr.querySelectorAll("td")[7]);
  // One run in a hundred without its own cost figure flags a whole Claude Code row, so the flag shows nothing.
  for (const cost of costs) {
    // Any note, spoken or shown, would add an element; the value is plain text.
    assert.equal(cost.children.length, 0, "nothing but the value in the cost cell");
    assert.doesNotMatch(cost.textContent, /estimated/);
    assert.doesNotMatch(cost.title, /estimated/);
  }
  assert.ok(costs[0].title === costs[1].title, "the flag changes nothing a visitor can read");
  const shown = usageCells(row).cost;
  assert.match(shown, /^\$\d/, "the fixture row has a recorded cost to show");
  assert.equal(costs[0].textContent, shown, "a flagged row still shows its cost");
  assert.equal(costs[1].textContent, shown);
});

test("a task with two pass@k levels shows both, and a grouped row counts rounds", () => {
  const [run] = FIRST_RUNS();
  const { root, view } = page();
  view.setParts(parts(), true);
  click(root, "Show all graded runs");
  view.setRuns(0, [{ ...run, grouped: true, trials: 3, pass_at_k: { 10: 0.5, 2: 1 } }]);
  const [first] = part(parts(), "tasks:0").content.tasks;
  const runs = table(root, `Graded runs of ${first.name} v${first.version}`);
  assert.deepEqual(heads(runs).filter(heading => heading.startsWith("pass@")), ["pass@2", "pass@10"]);
  assert.equal(cells(runs)[0][2], "3 rounds");
  assert.deepEqual(cells(runs)[0].slice(7, 9), ["100.00%", "50.00%"]);
});

test("pass rates page ten columns at a time", () => {
  const [run] = FIRST_RUNS();
  const pass_at_k = Object.fromEntries(Array.from({ length: 12 }, (_, index) => [index + 1, 0.5]));
  const { root, view } = page();
  view.setParts(parts(), true);
  click(root, "Show all graded runs");
  view.setRuns(0, [{ ...run, pass_at_k }]);
  const [first] = part(parts(), "tasks:0").content.tasks;
  /** The pass columns now shown. */
  const passHeads = () => heads(table(root, `Graded runs of ${first.name} v${first.version}`)).filter(heading => heading.startsWith("pass@"));
  assert.equal(passHeads().length, 10);
  const next = [...root.querySelectorAll("button")].find(node => node.textContent === "Next pass rates");
  next.focus();
  next.click();
  assert.deepEqual(passHeads(), ["pass@11", "pass@12"]);
  assert.equal(root.ownerDocument.activeElement.textContent, "Previous pass rates");
});

test("tasks page as the app's do, and show-all follows the page", () => {
  const { root, asked, view } = page();
  view.setParts(manyTasks(120), true);
  assert.equal(cells(table(root, "Benchmark tasks")).length, 100);
  assert.match(root.textContent, /1–100 of 120/);
  click(root, "Show all graded runs");
  assert.deepEqual(asked.at(-1), [0, 1]);
  click(root, "Next page");
  assert.match(root.textContent, /101–120 of 120/);
  assert.equal(cells(table(root, "Benchmark tasks"))[0][0], "101");
  assert.deepEqual(asked.at(-1), [2]);
  assert.equal(root.querySelector("nav button:last-of-type").disabled, true);
});

test("every row of one zone shares a formatter", () => {
  const Real = Intl.DateTimeFormat;
  let built = 0;
  Intl.DateTimeFormat = function (...args) { built += 1; return new Real(...args); };
  try {
    for (let row = 0; row < 3; row += 1) formatTimestamp("2026-10-06T17:20:00Z", "Asia/Tokyo");
  } finally {
    Intl.DateTimeFormat = Real;
  }
  assert.equal(built, 1);
});

test("only tasks with graded trials ask for their runs part", () => {
  assert.deepEqual([...runChunks([{ chunk: 0, graded_trials: 0 }, { chunk: 1, graded_trials: 2 }])], [1]);
});

test("a task's runs part comes from the part that stored it, whatever size the writer splits on", () => {
  const stored = parts().filter(entry => !entry.part.startsWith("tasks:"));
  const [sample] = part(parts(), "tasks:0").content.tasks;
  stored.push({ part: "tasks:7", digest: "d", content: { tasks: [{ ...sample, ordinal: 8 }] } });
  const { root, asked, view } = page();
  view.setParts(stored, true);
  click(root, "Show all graded runs");
  assert.deepEqual(asked.at(-1), [7]);
});

test("the page says when a refresh is due and when nothing is listed", () => {
  const stored = parts();
  part(stored, "status").content.updating = true;
  const { root, view } = page();
  assert.match(root.textContent, /Connecting to live results/);
  view.setParts(stored, true);
  assert.equal(root.querySelector('[role="status"]').textContent, "Updating");
  view.setParts([], true);
  assert.equal(root.querySelector('[role="status"]').textContent, "This benchmark is not listed right now.");
  assert.equal(root.querySelector(".benchmarkResults").hidden, true);
});

test("the page warns when the last score update failed, as the app does", () => {
  const stored = parts();
  Object.assign(part(stored, "status").content, { updating: true, stale: true });
  const { root, view } = page();
  view.setParts(stored, true);
  assert.equal(root.querySelector('[role="status"]').textContent, "Scores may be stale: their last update failed.");
});

/** The list of benchmarks in a fresh document. */
function cardsPage() {
  const { document, HTMLElement } = parseHTML("<!doctype html><html><body><main></main></body></html>");
  HTMLElement.prototype.focus = function () { if (this.matches("button, a[href], input, select, textarea, [tabindex]")) this.ownerDocument.activeElement = this; };
  const root = document.querySelector("main");
  return { root, view: mountCards(root) };
}

test("a card shows the name, owner and task count, and opens that benchmark's results", () => {
  const { root, view } = cardsPage();
  view.setCards([card(LISTING, { name: "RandomBench", owner: "David Bednarczyk", task_count: 275 })], true);
  assert.equal(root.querySelector("h1").textContent, "Benchmarks");
  assert.match(root.textContent, /Some examples from the lab/);
  const [link] = root.querySelectorAll("a");
  assert.equal(link.getAttribute("href"), `/benchmarks/?listing=${LISTING}`);
  assert.equal(link.querySelector(".cardName").textContent, "RandomBench");
  assert.equal(link.querySelector(".cardChip").textContent, "community");
  assert.equal(link.querySelector(".cardOwner").textContent, "by David Bednarczyk");
  assert.equal(link.querySelector(".cardCount").textContent, "275 tasks");
});

test("cards sort by name, count one task as one, and leave out an owner they do not have", () => {
  const { root, view } = cardsPage();
  view.setCards([card("b", { name: "Zeta" }), card("a", { name: "Alpha", owner: null, task_count: 1 })], true);
  const links = [...root.querySelectorAll("a")];
  assert.deepEqual(links.map(link => link.querySelector(".cardName").textContent), ["Alpha", "Zeta"]);
  assert.equal(links[0].querySelector(".cardCount").textContent, "1 task");
  assert.equal(links[0].querySelector(".cardOwner"), null);
});

test("the list says when it is connecting, when nothing is listed, and when it is unavailable", () => {
  const { root, view } = cardsPage();
  const status = () => root.querySelector('[role="status"]').textContent;
  assert.match(status(), /Connecting to live results/);
  view.setCards([], false);
  assert.match(status(), /Connecting to live results/);
  view.setCards([], true);
  assert.equal(status(), "No benchmark is listed right now.");
  view.setCards([card()], true);
  assert.equal(root.querySelector('[role="status"]').hidden, true);
  view.setConnection("unavailable");
  assert.equal(status(), "Results are unavailable right now.");
});

test("a focused card keeps focus when the list redraws around it", () => {
  const { root, view } = cardsPage();
  view.setCards([card("a", { name: "Alpha" }), card("b", { name: "Zeta" })], true);
  root.querySelectorAll("a")[1].focus();
  view.setCards([card("a", { name: "Alpha", task_count: 3 }), card("b", { name: "Zeta", task_count: 9 })], true);
  view.setConnection("live");
  assert.ok(root.ownerDocument.activeElement === root.querySelectorAll("a")[1], "focus stays on the Zeta card");
});

test("a card's name holding markup renders as text", () => {
  const { root, view } = cardsPage();
  view.setCards([card(LISTING, { name: "<img src=x>", owner: "<b>x</b>" })], true);
  assert.equal(root.querySelector("img"), null);
  assert.equal(root.querySelector("b"), null);
});

test("a first attempt reads as connecting, and any other loss as unavailable", () => {
  assert.equal(connectionKind({ name: "connected" }, false), "live");
  assert.equal(connectionKind({ name: "connecting" }, false), "connecting");
  assert.equal(connectionKind({ name: "connecting" }, true), "unavailable");
  for (const name of ["disconnected", "error", "needs-auth", "closed"]) assert.equal(connectionKind({ name }, false), "unavailable");
});

test("a task name holding markup renders as text", () => {
  const stored = parts();
  part(stored, "tasks:0").content.tasks[0].name = '<img src=x onerror="alert(1)">';
  part(stored, "tasks:0").content.tasks[0].title = "<script>alert(1)</script>";
  part(stored, "leaderboard").content.name = "<b>bold</b>";
  const { root, view } = page();
  view.setParts(stored, true);
  assert.equal(root.querySelector("img"), null);
  assert.equal(root.querySelector("script"), null);
  assert.equal(root.querySelector("b"), null);
  assert.match(root.textContent, /<img src=x/);
});

test("nothing on the page names a group or opens further, but the (i) cards, which carry the app's words", () => {
  const { root, view } = page();
  view.setParts(parts(), true);
  click(root, "Show all graded runs");
  view.setRuns(0, FIRST_RUNS());
  const shown = root.cloneNode(true);
  for (const card of shown.querySelectorAll(".aboutCard")) card.remove();
  assert.doesNotMatch(shown.textContent, /model group/i);
  assert.equal(heads(root).includes("Group"), false);
  for (const banned of ["Details", "Queued", "Group"]) assert.equal(heads(root).includes(banned), false);
  assert.deepEqual([...root.querySelectorAll("a")].map(link => link.getAttribute("href")), ["/benchmarks/"]);
  assert.equal(root.querySelectorAll("details").length, 0);
});

/** A stand-in for the Zero client, with every client the page made. */
function fakeZero() {
  const made = [];
  /** Stands in for the Zero client, holding its options and views. */
  class FakeZero {
    connection = { state: { subscribe: listener => { this.onState = listener; } } };
    views = [];
    /** Hold the options the page passed. */
    constructor(options) { this.options = options; made.push(this); }
    /** A view whose listener the test fires by hand. */
    materialize(query) {
      const view = { query, destroyed: false, addListener: listener => { view.fire = listener; }, destroy: () => { view.destroyed = true; } };
      this.views.push(view);
      return view;
    }
  }
  return { FakeZero, made };
}

test("with no listing named the page opens the list, reading only the cards", () => {
  const { document } = parseHTML("<!doctype html><html><body><main></main></body></html>");
  const root = document.querySelector("main");
  const { FakeZero, made } = fakeZero();
  startPublicBenchmark(root, "https://zero.example", null, { Client: FakeZero });
  const [zero] = made;
  assert.equal(zero.views.length, 1);
  zero.onState({ name: "connected" });
  zero.views[0].fire([card()], "complete");
  assert.equal(root.querySelector("a").getAttribute("href"), `/benchmarks/?listing=${LISTING}`);
  assert.equal(root.querySelector("table"), null);
  zero.onState({ name: "connecting" });
  assert.equal(root.querySelector('[role="status"]').textContent, "Results are unavailable right now.");
});

test("the socket carries no credentials, keeps the public rows in IndexedDB, and a drop never falls back to HTTP", t => {
  const { document } = parseHTML("<!doctype html><html><body><main></main></body></html>");
  const root = document.querySelector("main");
  const { FakeZero, made } = fakeZero();
  const fetched = t.mock.method(globalThis, "fetch", async () => assert.fail("results never travel over fetch"));
  startPublicBenchmark(root, "https://zero.example", LISTING, { Client: FakeZero });
  const [zero] = made;
  /** Click the button with this label. */
  const press = label => [...root.querySelectorAll("button")].find(node => node.textContent === label).click();
  assert.deepEqual(Object.keys(zero.options).sort(), ["disconnectTimeoutMs", "kvStore", "schema", "server"]);
  assert.equal(zero.options.kvStore, "idb");
  assert.equal(zero.options.disconnectTimeoutMs, 10_000);
  const [documents] = zero.views;
  assert.equal(documents.query.args.listing, LISTING);
  zero.onState({ name: "connected" });
  documents.fire(parts(), "complete");
  zero.onState({ name: "connecting", attempt: 1 });
  assert.equal(root.querySelector('[role="status"]').textContent, "Results are unavailable right now.");
  assert.equal(fetched.mock.callCount(), 0);
  zero.onState({ name: "connected" });
  assert.equal(root.querySelector('[role="status"]').hidden, true);
  press("Show all graded runs");
  const runs = zero.views[1];
  assert.deepEqual([runs.query.args.listing, runs.query.args.chunk], [LISTING, 0]);
  runs.fire([], "complete");
  assert.doesNotMatch(root.textContent, /Loading graded runs/);
  press("Hide all graded runs");
  assert.equal(runs.destroyed, true);
});

test("a return visit draws cached leaderboard rows before the socket completes, then replaces them on complete", /** Fails if non-complete cached rows are ignored or the complete answer does not replace them. */ () => {
  const { document } = parseHTML("<!doctype html><html><body><main></main></body></html>");
  const root = document.querySelector("main");
  const { FakeZero, made } = fakeZero();
  startPublicBenchmark(root, "https://zero.example", LISTING, { Client: FakeZero });
  const [zero] = made;
  const [documents] = zero.views;
  zero.onState({ name: "connecting" });
  documents.fire(parts(), "cached");
  assert.equal(root.querySelector(".benchmarkResults").hidden, false);
  assert.deepEqual(cells(table(root, "Leaderboard")), [["1", "model-acodex / 1.0.0 · high", "0.7500", "1", "2/2", "2.4K2,400", "2:00", "$0.50", "50.00%"]]);
  const updated = parts();
  part(updated, "leaderboard").content.rows[0].mean_score = 0.875;
  zero.onState({ name: "connected" });
  documents.fire(updated, "complete");
  assert.deepEqual(cells(table(root, "Leaderboard")), [["1", "model-acodex / 1.0.0 · high", "0.8750", "1", "2/2", "2.4K2,400", "2:00", "$0.50", "50.00%"]]);
  assert.equal(root.querySelector('[role="status"]').hidden, true);
});

test("a cached listing the server then answers empty stops showing and reports it is not listed", /** Fails if cached rows stay on screen after the server confirms the listing is gone. */ () => {
  const { document } = parseHTML("<!doctype html><html><body><main></main></body></html>");
  const root = document.querySelector("main");
  const { FakeZero, made } = fakeZero();
  startPublicBenchmark(root, "https://zero.example", LISTING, { Client: FakeZero });
  const [zero] = made;
  const [documents] = zero.views;
  zero.onState({ name: "connecting" });
  documents.fire(parts(), "cached");
  assert.equal(root.querySelector(".benchmarkResults").hidden, false);
  assert.equal(table(root, "Leaderboard").querySelectorAll("tbody tr").length, 1);
  zero.onState({ name: "connected" });
  documents.fire([], "complete");
  assert.equal(root.querySelector(".benchmarkResults").hidden, true);
  assert.equal(root.querySelector('[role="status"]').textContent, "This benchmark is not listed right now.");
});

test("See more's measures are each read through one bytask view, asked once per measure and kept, their chunks handed as one part once complete", /** Fails if a switch drops a view still read, a measure is asked twice, a partial result is handed, or the chunks are not joined. */ async () => {
  const { document } = parseHTML("<!doctype html><html><body><main></main></body></html>");
  const root = document.querySelector("main");
  const { FakeZero, made } = fakeZero();
  const held = { ask: null, sets: [] };
  /** A chart that draws nothing. */
  const chart = { setOption() {}, resize() {}, dispatchAction() {}, dispose() {} };
  /** A chart module whose every chart is the quiet one. */
  const loadCharts = async () => ({ init: /** The quiet chart. */ () => chart });
  /** A See more module that keeps the ask it is given and every `bytask` part handed to it. */
  const loadMore = async () => ({
    mountMore: /** Keep *ask*. */ (doc, host, charts, ask) => {
      held.ask = ask;
      return { set: /** Keep *byTasks*. */ (rows, tile, measured, byTasks) => held.sets.push(byTasks), redraw() {} };
    },
  });
  startPublicBenchmark(root, "https://zero.example", LISTING, { Client: FakeZero, loadCharts, loadMore });
  const [zero] = made;
  const analysis = JSON.parse(readFileSync(new URL("./fixtures/public-analysis-part.json", import.meta.url), "utf8"));
  zero.views[0].fire([...parts(), { listingId: LISTING, part: "analysis", digest: "d", content: analysis }, MEASURES], "complete");
  await new Promise(resolve => setTimeout(resolve, 0));
  root.querySelector(".moreButton").click();
  await new Promise(resolve => setTimeout(resolve, 0));
  held.ask("input_tokens");
  const first = zero.views.at(-1);
  assert.deepEqual(first.query.args, { listing: LISTING, measure: "input_tokens" });
  held.ask("input_tokens");
  assert.equal(zero.views.at(-1), first, "the same measure is not asked again");
  const chunks = [byTaskRow("input_tokens", 1, [task("acme", "late")]), byTaskRow("input_tokens", 0, [task("zeta", "a"), task("acme", "early")])];
  first.fire(chunks.slice(0, 1), "unknown");
  assert.equal(held.sets.some(isInputTokens), false, "a partial result decides nothing");
  first.fire(chunks, "complete");
  assert.deepEqual(held.sets.at(-1).input_tokens, { groups: ["g0"], tasks: [task("acme", "early"), task("acme", "late"), task("zeta", "a")] },
    "every chunk's tasks, in the writer's org-then-name order");
  held.ask("output_tokens");
  assert.equal(first.destroyed, false, "a measure's view stays, since a picked term reads several measures at once");
  const second = zero.views.at(-1);
  assert.deepEqual(second.query.args, { listing: LISTING, measure: "output_tokens" });
  second.fire([], "complete");
  assert.equal(held.sets.at(-1).output_tokens, null, "a listing with no part for the measure hands over none");
  assert.notEqual(held.sets.at(-1).input_tokens, undefined, "the first measure's part is still held");
});

/** A `measures` part with no rows, as a writer that knows measures stores it. */
const MEASURES = { listingId: LISTING, part: "measures", digest: "m", content: { rows: [] } };
/** A `bytask` task of *org* named *name*, with one group's mean. */
const task = (org, name) => ({ org, name, means: [1], n: [1] });
/** Chunk *chunk* of *measure*'s `bytask` part, holding *tasks*. */
const byTaskRow = (measure, chunk = 0, tasks = [task("acme", "wide")]) => ({ listingId: LISTING, part: `bytask:${measure}:${chunk}`, digest: "b", content: { groups: ["g0"], tasks } });
/** Whether *set* is Input tokens. */
const isInputTokens = set => set !== undefined && "input_tokens" in set;

/** A results page whose page query first returns *rows* as *result*, with See more open; it keeps every `bytask` part
 *  the page hands By task and the ask See more was given. */
async function byTaskPage(rows, result = "complete") {
  const { document } = parseHTML("<!doctype html><html><body><main></main></body></html>");
  const root = document.querySelector("main");
  const { FakeZero, made } = fakeZero();
  const held = { ask: null, sets: [] };
  /** A chart that draws nothing. */
  const chart = { setOption() {}, resize() {}, dispatchAction() {}, dispose() {} };
  /** A See more module that keeps its ask and every `bytask` part handed to it. */
  const loadMore = async () => ({
    mountMore: /** Keep *ask*. */ (doc, host, charts, ask) => {
      held.ask = ask;
      return { set: /** Keep *byTasks*. */ (rows, tile, measured, byTasks) => held.sets.push(byTasks), redraw() {} };
    },
  });
  startPublicBenchmark(root, "https://zero.example", LISTING, { Client: FakeZero, loadCharts: async () => ({ init: () => chart }), loadMore });
  const [zero] = made;
  const analysis = JSON.parse(readFileSync(new URL("./fixtures/public-analysis-part.json", import.meta.url), "utf8"));
  const page = [...parts(), { listingId: LISTING, part: "analysis", digest: "d", content: analysis }];
  zero.views[0].fire([...page, ...rows], result);
  await new Promise(resolve => setTimeout(resolve, 0));
  root.querySelector(".moreButton").click();
  await new Promise(resolve => setTimeout(resolve, 0));
  /** The `bytask` views the page made. */
  const asked = () => zero.views.filter(view => view.query.args.measure !== undefined);
  return { zero, held, page, asked };
}

test("an old Zero, whose page query returns the bytask parts, feeds By task from the measure's own chunks or its unchunked row and is never sent the bytask query", /** Fails if the client asks a server that does not know the query, or joins another measure's rows or misses the unchunked name. */ async () => {
  const unchunked = { ...byTaskRow("reasoning_tokens"), part: "bytask:reasoning_tokens" };
  const { held, asked } = await byTaskPage([MEASURES, byTaskRow("input_tokens", 0, [task("acme", "a")]), byTaskRow("input_tokens", 1, [task("acme", "b")]),
    byTaskRow("input_tokens_x", 0, [task("acme", "other")]), byTaskRow("output_tokens"), unchunked]);
  held.ask("input_tokens");
  assert.deepEqual(held.sets.at(-1).input_tokens, { groups: ["g0"], tasks: [task("acme", "a"), task("acme", "b")] });
  held.ask("output_tokens");
  assert.deepEqual(held.sets.at(-1).output_tokens, byTaskRow("output_tokens").content);
  held.ask("reasoning_tokens");
  assert.deepEqual(held.sets.at(-1).reasoning_tokens, unchunked.content, "the unchunked name is read");
  assert.equal(asked().length, 0);
});

test("when a page holds a measure's unchunked row and its chunks, the chunks win and no task is read twice", /** Fails if both forms merge into duplicate tasks. */ async () => {
  const unchunked = { ...byTaskRow("input_tokens", 0, [task("acme", "stale")]), part: "bytask:input_tokens" };
  const { held, asked } = await byTaskPage([MEASURES, unchunked, byTaskRow("input_tokens", 0, [task("acme", "a")]), byTaskRow("input_tokens", 1, [task("acme", "b")])]);
  held.ask("input_tokens");
  assert.deepEqual(held.sets.at(-1).input_tokens, { groups: ["g0"], tasks: [task("acme", "a"), task("acme", "b")] },
    "the chunks, not the stale unchunked row");
  assert.equal(asked().length, 0);
});

test("a measure's chunks sort their tasks by code point, so a private-use name precedes a supplementary one as the writer sorts", /** Fails if the page's UTF-16 order puts the supplementary name first. */ async () => {
  const supplementary = task("acme", "😀");
  const privateUse = task("acme", "\uE000");
  const { held, asked } = await byTaskPage([MEASURES, byTaskRow("input_tokens", 0, [supplementary]), byTaskRow("input_tokens", 1, [privateUse])]);
  held.ask("input_tokens");
  assert.deepEqual(held.sets.at(-1).input_tokens, { groups: ["g0"], tasks: [privateUse, supplementary] },
    "code point order, not UTF-16 code units");
  assert.equal(asked().length, 0);
});

test("a new Zero, whose complete page holds measures and no bytask part, is sent the bytask query once per picked measure", /** Fails if the query is not sent, or sent twice for one measure. */ async () => {
  const { held, asked } = await byTaskPage([MEASURES]);
  held.ask("input_tokens");
  held.ask("input_tokens");
  assert.deepEqual(asked().map(view => view.query.args.measure), ["input_tokens"]);
  held.ask("output_tokens");
  assert.deepEqual(asked().map(view => view.query.args.measure), ["input_tokens", "output_tokens"]);
});

test("a page with no measures part, an old API, asks nothing for By task", /** Fails if the client asks for a part no writer stores. */ async () => {
  const { held, asked } = await byTaskPage([]);
  held.ask("input_tokens");
  assert.equal(asked().length, 0);
  assert.equal(held.sets.filter(set => Object.keys(set).length).length, 0);
});

test("a partial page decides nothing: the query waits for the complete result, and goes if that result still has no bytask part", /** Fails if a partial first paint sends the query. */ async () => {
  const { zero, held, page, asked } = await byTaskPage([MEASURES], "unknown");
  held.ask("input_tokens");
  assert.equal(asked().length, 0);
  zero.views[0].fire([...page, MEASURES], "complete");
  assert.deepEqual(asked().map(view => view.query.args.measure), ["input_tokens"]);
});

test("a partial old-Zero page waits even when it holds the measure's chunks, then hands them or none once complete, and never sends the query", /** Fails if partial rows are read as the measure's part or its absence, or the client asks a server that does not know the query. */ async () => {
  const { zero, held, page, asked } = await byTaskPage([MEASURES, byTaskRow("output_tokens")], "unknown");
  held.ask("input_tokens");
  assert.equal(held.sets.some(isInputTokens), false, "a partial page decides nothing");
  zero.views[0].fire([...page, MEASURES, byTaskRow("output_tokens"), byTaskRow("input_tokens")], "unknown");
  assert.equal(held.sets.some(isInputTokens), false, "a partial page may lack a chunk");
  zero.views[0].fire([...page, MEASURES, byTaskRow("output_tokens"), byTaskRow("input_tokens")], "complete");
  assert.deepEqual(held.sets.at(-1).input_tokens, byTaskRow("input_tokens").content, "the chunks, once the page is complete");
  zero.views[0].fire([...page, MEASURES, byTaskRow("output_tokens")], "complete");
  assert.equal(held.sets.at(-1).input_tokens, null, "none once the complete page lacks them");
  assert.equal(asked().length, 0);
});
