// The public Benchmarks page's task list lights the tasks of the term picked in the Analysis tile, on every page.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { analysisPart, axisButton, chartOf, chip, contrast, fixture, page, parts, pressedChip, section, settle } from "./analysis-page.mjs";

const content = fixture("public-analysis-part.json");
/** The key of the term in *sectors* whose `task_keys` name the task at *ordinal*. */
const termOf = (sectors, ordinal) => sectors.find(/** Whether *sector* names it. */ sector => sector.task_keys.includes(`dev-contributor/t-${ordinal}`)).key;
/** A term's label, as the writer copies it onto the task row. */
const label = (axis, key) => content.terms[axis][key].label;
/** How many tasks the listing holds, each counted once on the domain axis. */
const count = content.domains.reduce(/** The total so far, with *sector*'s. */ (sum, sector) => sum + sector.tasks, 0);
/** Each task's keys, as the fixture's terms name them; the fixture spreads a term's tasks across every page. */
const terms = Array.from({ length: count }, /** The keys of the task at *ordinal*. */ (_, ordinal) => ({
  domain: termOf(content.domains, ordinal), capability: termOf(content.capabilities, ordinal),
}));
/** The task rows in the writer's shape, each labelled with its terms. */
const tasks = () => terms.map(/** The row of the task at *ordinal*. */ ({ domain, capability }, ordinal) => ({
  org: "dev-contributor", name: `t-${ordinal}`, title: `Task ${ordinal}`, domain: label("domain", domain), ordinal,
  version: 1, benchmark: "randombench", capability: label("capability", capability), graded_trials: 0,
}));
/** The stored parts of a 330-task listing: its *rows* in `tasks` parts of 50 as the writer splits them, and *analysis*. */
function listing(rows = tasks(), analysis = structuredClone(content)) {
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
  const rebuilt = structuredClone(content);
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
  const rebuilt = structuredClone(content);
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
    const rebuilt = structuredClone(content);
    rebuilt.domains[0].tasks += 1;
    view.setParts(listing(tasks(), rebuilt), true);
  } finally {
    console.error = kept;
  }
  assert.deepEqual(errors, ["The Analysis section cannot draw this part"]);
  assert.equal(section(root).hidden, true);
  assert.deepEqual(lit(root), []);
});

test("the stylesheet's lit-row rules match the lit rows' cells, tint them, and edge them in pink on all four sides", /** Fails if a rule stops matching the rows the page lights, or loses its tint or an edge. */ async () => {
  const { root } = await loaded();
  perPage(root, 500);
  chip(root, "Finance & Accounting").click();
  const css = readFileSync(new URL("../src/styles/benchmarks.css", import.meta.url), "utf8");
  const [, selector, body] = css.match(/([^{}\n]*tr\.picked > td) \{([^}]*)\}/);
  const rows = [...new Set([...root.querySelectorAll(selector)].map(/** *cell*'s row. */ cell => cell.parentElement))];
  assert.deepEqual(rows.map(/** *row*'s name. */ row => row.querySelector(".taskName").textContent), lit(root));
  assert.ok(rows.every(/** Whether every cell of *row* matches. */ row => [...row.children].every(/** Whether *cell* matches. */ cell => cell.matches(selector))));
  assert.match(body, /background:[^;]*var\(--pink\)/);
  assert.match(body, /box-shadow: inset 0 1px var\(--pink\), inset 0 -1px var\(--pink\), inset var\(--edge\) var\(--pink\);/);
  assert.match(body, /--edge: 0 0;/);
  for (const [end, edge, cellOf] of [["first-child", "1px 0", /** *row*'s first cell. */ row => row.firstElementChild], ["last-child", "-1px 0", /** *row*'s last cell. */ row => row.lastElementChild]]) {
    const [, side, sideBody] = css.match(new RegExp(`([^{}\\n]*tr\\.picked > td:${end}) \\{([^}]*)\\}`));
    assert.deepEqual([...root.querySelectorAll(side)], rows.map(cellOf), `${end} matches each lit row's ${end} cell and no other`);
    assert.match(sideBody, new RegExp(`--edge: ${edge};`));
  }
});

test("a picked term's chip wears its lit rows' pink over the pressed lime, and All and the axis switch keep the lime", /** Fails if the chip's and rows' tints differ, the pink can lose the cascade, or it reaches All or the switch. */ async () => {
  const { root } = await loaded();
  const css = readFileSync(new URL("../src/styles/benchmarks.css", import.meta.url), "utf8");
  const pressed = [...css.matchAll(/([^{}\n]*\.pairChip[^{}\n]*\[aria-pressed="true"\]) \{([^}]*)\}/g)].map(/** *rule*'s selector and body. */ rule => ({ selector: rule[1], body: rule[2] }));
  const pink = pressed.find(/** Whether *rule* draws in pink. */ rule => /var\(--pink\)/.test(rule.body));
  const lime = pressed.find(/** Whether *rule* is the plain pressed chip's. */ rule => rule.selector === '.pairChip[aria-pressed="true"]');
  /** How many classes and attributes *selector* names, its specificity while it names no id or element. */
  const weight = selector => selector.match(/\.[\w-]+|\[[^\]]+\]/g).length;
  assert.ok(weight(pink.selector) > weight(lime.selector), `${pink.selector} outranks ${lime.selector} wherever it sits`);
  assert.deepEqual([...root.querySelectorAll(pink.selector)], [], "All, pressed on load, keeps the lime");
  chip(root, "Finance & Accounting").click();
  assert.deepEqual([...root.querySelectorAll(pink.selector)], [chip(root, "Finance & Accounting")]);
  assert.ok(axisButton(root, "Domain").matches(lime.selector));
  chip(root, "All").click();
  assert.deepEqual([...root.querySelectorAll(pink.selector)], [], "All, pressed again, keeps the lime");
  assert.ok(chip(root, "All").matches(lime.selector));
  assert.match(pink.body, /border-color: var\(--pink\);/);
  assert.match(pink.body, /box-shadow: inset 0 0 0 1px var\(--pink\);/);
  const tint = /** The `background` declaration in *text*. */ text => text.match(/background: [^;]*;/)[0];
  assert.equal(tint(pink.body), tint(css.match(/tr\.picked > td \{([^}]*)\}/)[1]));
});

test("the pink edge holds 3:1 on the tile and on its own 14% tint in both themes", /** Fails if a palette change leaves the chip's and rows' pink edge too faint to see. */ () => {
  const tokens = readFileSync(new URL("../src/styles/tokens.css", import.meta.url), "utf8");
  /** Token *name*'s hex in *mode*, the light block coming first in tokens.css. */
  const token = (name, mode) => [...tokens.matchAll(new RegExp(`--${name}:\\s*(#[0-9a-f]{6})`, "gi"))][mode === "dark" ? 1 : 0][1];
  /** *share* of hex *a* over hex *b*, as `color-mix(in srgb, a share, b)` blends them. */
  const mix = (a, b, share) => `#${[1, 3, 5].map(/** Channel *at*, blended. */ at =>
    Math.round(parseInt(a.slice(at, at + 2), 16) * share + parseInt(b.slice(at, at + 2), 16) * (1 - share)).toString(16).padStart(2, "0")).join("")}`;
  for (const mode of ["light", "dark"]) {
    const [pink, raised] = [token("pink", mode), token("raised", mode)];
    assert.ok(contrast(pink, raised) >= 3, `${mode}: ${pink} on ${raised} is ${contrast(pink, raised).toFixed(2)}:1`);
    assert.ok(contrast(pink, mix(pink, raised, 0.14)) >= 3, `${mode}: ${pink} on its tint is ${contrast(pink, mix(pink, raised, 0.14)).toFixed(2)}:1`);
  }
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
  const stored = structuredClone(content);
  for (const sector of [...stored.domains, ...stored.capabilities]) delete sector.task_keys;
  const { root } = await loaded(listing(tasks(), stored));
  perPage(root, 500);
  chip(root, "Finance & Accounting").click();
  assert.equal(shown(root).length, 330);
  assert.deepEqual(lit(root), []);
});
