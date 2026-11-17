// The public Benchmarks page's task list lights the tasks of the term picked in the Analysis tile, on every page.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { analysisPart, axisButton, chartOf, chip, fixture, page, parts, pressedChip, section, settle } from "./analysis-page.mjs";

const content = fixture("public-analysis-part.json");
/** Each term's key once per task it counts, most tasks first, as the part lists them. */
const spread = sectors => sectors.flatMap(/** *sector*'s key, once per task. */ sector => Array(sector.tasks).fill(sector.key));
const domains = spread(content.domains);
const capabilities = spread(content.capabilities);
/** A term's label, as the writer copies it onto the task row. */
const label = (axis, key) => content.terms[axis][key].label;
/** Each task's keys, one task per term count; strides 7 and 13 share no factor with 330, so every key keeps its count
 *  and a term's tasks fall on every page. */
const terms = domains.map(/** The keys of the task at *ordinal*. */ (_, ordinal) => ({
  domain: domains[(ordinal * 7) % domains.length], capability: capabilities[(ordinal * 13) % capabilities.length],
}));
/** The task rows in the writer's shape, each labelled with its terms. */
const tasks = () => terms.map(/** The row of the task at *ordinal*. */ ({ domain, capability }, ordinal) => ({
  org: "dev-contributor", name: `t-${ordinal}`, title: `Task ${ordinal}`, domain: label("domain", domain), ordinal,
  version: 1, benchmark: "randombench", capability: label("capability", capability), graded_trials: 0,
}));
/** *analysis* as the writer stores it, each term naming by `org/name` the tasks it counts. */
function counted(analysis = content) {
  const named = structuredClone(analysis);
  for (const [sectors, field] of [[named.domains, "domain"], [named.capabilities, "capability"]]) {
    for (const sector of sectors) sector.task_keys = terms.flatMap(/** The task at *ordinal*'s key when its *field* term is *sector*. */ (each, ordinal) => each[field] === sector.key ? [`dev-contributor/t-${ordinal}`] : []);
  }
  return named;
}

/** The stored parts of a 330-task listing: its *rows* in `tasks` parts of 50 as the writer splits them, and *analysis*. */
function listing(rows = tasks(), analysis = counted()) {
  const stored = parts().filter(/** Every part but the fixture's two-task list and its runs. */ part => !/^(tasks|runs):/.test(part.part));
  stored.find(/** Whether *part* is the leaderboard. */ part => part.part === "leaderboard").content.task_count = rows.length;
  const chunks = Map.groupBy(rows, /** The `tasks` part *row* falls in. */ row =>Math.floor(row.ordinal / 50));
  return [...stored, ...[...chunks].map(/** Part *chunk*, holding *held*. */ ([chunk, held]) =>({ listingId: "l", part: `tasks:${chunk}`, digest: "d", content: { tasks: held } })), analysisPart(analysis)];
}

/** The names of the lit rows on the page on screen. */
const lit = root => [...root.querySelectorAll('table[aria-label="Benchmark tasks"] tbody tr.picked .taskName')].map(/** *cell*'s name. */ cell =>cell.textContent);
/** The names of the rows on the page on screen. */
const shown = root => [...root.querySelectorAll('table[aria-label="Benchmark tasks"] tbody .taskName')].map(/** *cell*'s name. */ cell =>cell.textContent);
/** The names of the tasks whose *field* term is *key*. */
const named = (field, key) => terms.flatMap(/** The task at *ordinal*'s name when its *field* term is *key*. */ (each, ordinal) => each[field] === key ? [`t-${ordinal}`] : []);
/** Click the page's button reading *text*. */
const press = (root, text) => [...root.querySelectorAll("button")].find(/** Whether *node* reads *text*. */ node => node.textContent === text).click();
/** Show *size* tasks a page, as the page-size menu does. */
function perPage(root, size) {
  const sizes = root.querySelector('select[aria-label="Tasks per page"]');
  for (const option of sizes.options) option.selected = option.value === String(size);
  sizes.dispatchEvent(new root.ownerDocument.defaultView.Event("change"));
}

/** A page drawn from the 330-task listing, its charts loaded. */
async function loaded(stored = listing()) {
  const drawn = page();
  drawn.view.setParts(stored, true);
  await settle();
  return drawn;
}

test("All, picked on load, lights no task", /** Fails if a row lights before any pick. */ async () => {
  const { root } = await loaded();
  assert.match(pressedChip(root), /^All/);
  assert.equal(shown(root).length, 100);
  assert.deepEqual(lit(root), []);
});

test("a domain chip lights exactly that domain's tasks on every page", /** Fails if only the first page lights, or a row lights by another term. */ async () => {
  const { root } = await loaded();
  chip(root, "Finance & Accounting").click();
  const finance = new Set(named("domain", "finance_accounting"));
  assert.equal(finance.size, 26);
  const seen = [];
  for (let n = 0; n < 4; n += 1) {
    if (n) press(root, "Next page");
    const onPage = shown(root).filter(/** Whether *name* is a Finance task. */ name => finance.has(name));
    assert.ok(onPage.length > 0, `page ${n + 1} holds some Finance tasks`);
    assert.deepEqual(lit(root), onPage, `page ${n + 1} lights its Finance tasks and nothing else`);
    seen.push(...lit(root));
  }
  assert.deepEqual(new Set(seen), finance);
});

test("a bigger page lights every task of the pick at once", /** Fails if a 500-row page lights fewer than all 26. */ async () => {
  const { root } = await loaded();
  chip(root, "Finance & Accounting").click();
  perPage(root, 500);
  assert.equal(shown(root).length, 330);
  assert.deepEqual(lit(root), named("domain", "finance_accounting"));
});

test("both rows of a doubled family light, as the term counts the family once", /** Fails if only one version's row lights. */ async () => {
  const finance = named("domain", "finance_accounting");
  const first = tasks().find(/** Whether *task* is Finance's first. */ task => task.name === finance[0]);
  const { root } = await loaded(listing([...tasks(), { ...first, version: 2, ordinal: terms.length }]));
  chip(root, "Finance & Accounting").click();
  perPage(root, 500);
  assert.equal(shown(root).length, terms.length + 1);
  assert.deepEqual(lit(root), [...finance, finance[0]]);
});

test("switching to Capability unlights the domain's tasks, and a capability chip lights its own", /** Fails if a switch keeps the domain's rows lit. */ async () => {
  const { root } = await loaded();
  perPage(root, 500);
  chip(root, "Finance & Accounting").click();
  assert.equal(lit(root).length, 26);
  axisButton(root, "Capability").click();
  assert.match(pressedChip(root), /^All/);
  assert.deepEqual(lit(root), []);
  chip(root, "Data Analysis & Modeling").click();
  assert.deepEqual(lit(root), named("capability", "data_analysis_modeling"));
  assert.equal(lit(root).length, 46);
});

test("picking All again unlights every task", /** Fails if All leaves a row lit. */ async () => {
  const { root } = await loaded();
  perPage(root, 500);
  chip(root, "Finance & Accounting").click();
  assert.equal(lit(root).length, 26);
  chip(root, "All").click();
  assert.deepEqual(lit(root), []);
});

test("a rebuild that drops the picked term returns to All and unlights its tasks", /** Fails if rows stay lit for a term the tile no longer shows. */ async () => {
  const { root, view } = await loaded();
  perPage(root, 500);
  chip(root, "Finance & Accounting").click();
  assert.equal(lit(root).length, 26);
  const rebuilt = counted();
  rebuilt.domains = rebuilt.domains.filter(/** Whether *sector* stays. */ sector => sector.key !== "finance_accounting");
  view.setParts(listing(tasks(), rebuilt), true);
  await settle();
  assert.match(pressedChip(root), /^All/);
  assert.deepEqual(lit(root), []);
});

test("a rebuild that moves a task out of the picked term unlights it and keeps the rest", /** Fails if the list keeps the old pick's rows. */ async () => {
  const { root, view } = await loaded();
  perPage(root, 500);
  chip(root, "Finance & Accounting").click();
  const [moved, ...kept] = named("domain", "finance_accounting");
  const rebuilt = counted();
  const finance = rebuilt.domains.find(/** Whether *sector* is Finance. */ sector => sector.key === "finance_accounting");
  finance.task_keys = finance.task_keys.filter(/** Whether *name* stays. */ name => name !== `dev-contributor/${moved}`);
  view.setParts(listing(tasks(), rebuilt), true);
  await settle();
  assert.match(pressedChip(root), /^Finance/);
  assert.deepEqual(lit(root), kept);
});

test("a part the tile cannot draw after a pick hides the section and unlights its tasks", /** Fails if the catch path leaves the old pick's rows lit. */ async () => {
  const { root, view, charts } = await loaded();
  perPage(root, 500);
  chip(root, "Finance & Accounting").click();
  assert.equal(lit(root).length, 26);
  const errors = [];
  const kept = console.error;
  console.error = /** Keep each report's first argument. */ (...args) => errors.push(args[0]);
  try {
    chartOf(charts, "bar").setOption = /** Fail to draw. */ () => { throw new Error("draw failed"); };
    const rebuilt = counted();
    rebuilt.domains[0].tasks += 1;
    view.setParts(listing(tasks(), rebuilt), true);
  } finally {
    console.error = kept;
  }
  assert.deepEqual(errors, ["The Analysis section cannot draw this part"]);
  assert.equal(section(root).hidden, true);
  assert.deepEqual(lit(root), []);
});

test("the stylesheet's lit-row rule matches every cell of the lit rows and tints and edges them in lime", /** Fails if the rule stops matching the rows the page lights, or loses its tint or edge. */ async () => {
  const { root } = await loaded();
  perPage(root, 500);
  chip(root, "Finance & Accounting").click();
  const css = readFileSync(new URL("../src/styles/benchmarks.css", import.meta.url), "utf8");
  const [, selector, body] = css.match(/([^{}\n]*tr\.picked > td) \{([^}]*)\}/);
  const rows = [...new Set([...root.querySelectorAll(selector)].map(/** *cell*'s row. */ cell => cell.parentElement))];
  assert.deepEqual(rows.map(/** *row*'s name. */ row => row.querySelector(".taskName").textContent), lit(root));
  assert.ok(rows.every(/** Whether every cell of *row* matches. */ row => [...row.children].every(/** Whether *cell* matches. */ cell => cell.matches(selector))));
  assert.match(body, /background:[^;]*var\(--lime\)/);
  assert.match(body, /box-shadow:[^;]*inset[^;]*var\(--lime\)/);
});

test("a listing whose analysis part goes away unlights its tasks",/** Fails if rows stay lit with no part. */ async () => {
  const { root, view } = await loaded();
  perPage(root, 500);
  chip(root, "Finance & Accounting").click();
  assert.equal(lit(root).length, 26);
  view.setParts(listing().filter(/** Whether *part* stays. */ part => part.part !== "analysis"), true);
  assert.deepEqual(lit(root), []);
});

test("a part stored before its terms named their tasks lights nothing and the page still draws", /** Fails if a term with no names lights a row or throws. */ async () => {
  const { root } = await loaded(listing(tasks(), content));
  perPage(root, 500);
  chip(root, "Finance & Accounting").click();
  assert.equal(shown(root).length, 330);
  assert.deepEqual(lit(root), []);
});
