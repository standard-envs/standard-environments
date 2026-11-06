// The public Benchmarks page: the app's values, stored sort orders, paging, and nothing that opens further.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { parseHTML } from "linkedom";
import { startPublicBenchmark } from "../src/lib/public-benchmark/client.ts";
import {
  connectionKind, formatDuration, formatTimestamp, meanLabel, mountCards, mountPage, nextSort, runChunks, usageCells,
} from "../src/lib/public-benchmark/render.ts";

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
  // linkedom tracks no focus, so keep what a browser's `focus()` leaves.
  HTMLElement.prototype.focus = function () { this.ownerDocument.activeElement = this; };
  const root = document.querySelector("main");
  const asked = [];
  const view = mountPage(root, chunks => asked.push([...chunks]));
  return { root, document, asked, view };
}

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

test("the leaderboard shows every column with the app's values", () => {
  const { root, view } = page();
  view.setParts(parts(), true);
  const board = table(root, "Leaderboard");
  assert.deepEqual(heads(board), ["Rank", "Model", "Harness / version", "Reasoning", "Mean score", "Rounds", "Tasks",
    "Tokens / round", "Completion time / round", "Cost / round", "pass@1"]);
  assert.deepEqual(cells(board), [["1", "model-a", "codex / 1.0.0", "high", "0.7500", "1", "2/2", "2,400", "2:00", "$0.50", "50.00%"]]);
});

test("the task list shows the app's columns, with its running position", () => {
  const { root, view } = page();
  view.setParts(parts(), true);
  const tasks = table(root, "Benchmark tasks");
  assert.deepEqual(heads(tasks), ["#", "Task", "Benchmark", "Domain", "Capability", "Graded trials"]);
  const [first] = part(parts(), "tasks:0").content.tasks;
  assert.deepEqual(cells(tasks)[0], ["1", `${first.org}/${first.name}v${first.version}${first.title}`, "—", "—", "—", "1"]);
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
  assert.deepEqual(rows.map(line => line[1]), ["model-a", "model-b"]);
  assert.equal(rows[1][4], "");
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
  const models = () => cells(table(root, "Leaderboard")).map(line => line[1]);
  assert.deepEqual(models(), ["model-a", "model-b"]);
  click(root, "Cost / round");
  assert.deepEqual(models(), ["model-b", "model-a"]);
  assert.equal(root.querySelector('button[data-focus="sort:cost"]').parentElement.getAttribute("aria-sort"), "descending");
  click(root, "Cost / round");
  assert.deepEqual(models(), ["model-a", "model-b"]);
  click(root, "Cost / round");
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

test("a row with no complete round labels what it summed, and shows dashes with nothing recorded", () => {
  const row = { rounds: 0, covered_tasks: 1, task_count: 2, tokens_per_round: 1200, completion_seconds_per_round: null, cost_per_round: 0.005, cost_estimated: true };
  assert.deepEqual(usageCells(row), { tokens: "1,200 · over 1 of 2 tasks", duration: "Not recorded", cost: "$0.0050 estimated · over 1 of 2 tasks" });
  assert.deepEqual(usageCells({ ...row, tokens_per_round: null, cost_per_round: null }), { tokens: "—", duration: "—", cost: "—" });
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
  const runs = table(root, `Graded runs of ${first.name}`);
  assert.deepEqual(heads(runs), ["Date ran", "Version", "Run elapsed", "Model", "Harness", "Reasoning", "Best grade", "pass@1", "Trials", "Tokens", "Cost"]);
  const row = cells(runs)[0];
  assert.deepEqual(row.slice(1), ["v1", "—", "openai/model-a", "codex 1.0.0", "high", "1.00", "100.00%", "1", "1,200 total", "$0.25"]);
  click(root, "Hide all graded runs");
  assert.deepEqual(asked.at(-1), []);
  assert.equal(root.querySelector(".runsTable"), null);
});

test("a task with two pass@k levels shows both, and a grouped row counts rounds", () => {
  const [run] = FIRST_RUNS();
  const { root, view } = page();
  view.setParts(parts(), true);
  click(root, "Show all graded runs");
  view.setRuns(0, [{ ...run, grouped: true, trials: 3, pass_at_k: { 10: 0.5, 2: 1 } }]);
  const [first] = part(parts(), "tasks:0").content.tasks;
  const runs = table(root, `Graded runs of ${first.name}`);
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
  const passHeads = () => heads(table(root, `Graded runs of ${first.name}`)).filter(heading => heading.startsWith("pass@"));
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
  HTMLElement.prototype.focus = function () { this.ownerDocument.activeElement = this; };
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

test("nothing on the page names a group or opens further", () => {
  const { root, view } = page();
  view.setParts(parts(), true);
  click(root, "Show all graded runs");
  view.setRuns(0, FIRST_RUNS());
  assert.doesNotMatch(root.textContent, /model group/i);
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
  startPublicBenchmark(root, "https://zero.example", null, FakeZero);
  const [zero] = made;
  assert.equal(zero.views.length, 1);
  zero.onState({ name: "connected" });
  zero.views[0].fire([card()], "complete");
  assert.equal(root.querySelector("a").getAttribute("href"), `/benchmarks/?listing=${LISTING}`);
  assert.equal(root.querySelector("table"), null);
  zero.onState({ name: "connecting" });
  assert.equal(root.querySelector('[role="status"]').textContent, "Results are unavailable right now.");
});

test("the socket carries no credentials, keeps nothing, and a drop never falls back to HTTP", t => {
  const { document } = parseHTML("<!doctype html><html><body><main></main></body></html>");
  const root = document.querySelector("main");
  const { FakeZero, made } = fakeZero();
  const fetched = t.mock.method(globalThis, "fetch", async () => assert.fail("results never travel over fetch"));
  startPublicBenchmark(root, "https://zero.example", LISTING, FakeZero);
  const [zero] = made;
  /** Click the button with this label. */
  const press = label => [...root.querySelectorAll("button")].find(node => node.textContent === label).click();
  assert.deepEqual(Object.keys(zero.options).sort(), ["disconnectTimeoutMs", "kvStore", "schema", "server"]);
  assert.equal(zero.options.kvStore, "mem");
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
