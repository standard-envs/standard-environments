// "See more" under a picked Analysis term: each tile's figures follow the term's tasks, from the `bytask` parts and the term's means.
import assert from "node:assert/strict";
import { test } from "node:test";
import { BY_TASK, analysisContent, barsOf, byTaskPart, fixture, listing, measure, opened, section, settle, tile, values } from "./see-more-page.mjs";

/** The term chip beginning with *text* under the tile. */
const chip = (root, text) => [...section(root).querySelectorAll(".pairChips:not(.axisSwitch) .pairChip")].find(/** Whether *node* begins with *text*. */ node => node.textContent.startsWith(text));
/** *numbers* least first. */
const ascending = numbers => [...numbers].sort(/** Least first. */ (a, b) => a - b);
/** Assert *actual* holds *expected*'s figures, least first, each within a rounding error. */
function close(actual, expected, message) {
  assert.equal(actual.length, expected.length, `${message}: ${JSON.stringify(actual)} against ${JSON.stringify(expected)}`);
  ascending(actual).forEach(/** Check figure *index*. */ (each, index) => {
    const want = ascending(expected)[index];
    assert.ok(Math.abs(each - want) <= 1e-9 * Math.max(1, Math.abs(want)), `${message}: ${each} is not ${want}`);
  });
}
/** The figures *title*'s chart draws now, bars of the pressed button. */
const drawn = (root, charts, title) => values(barsOf(root, charts, title).last.series[0].data);
/** Press *button* in *title*'s switch, then read the figures its chart draws. */
function read(root, charts, title, button) {
  measure(root, button, title).click();
  return drawn(root, charts, title);
}
/** The figures *title*'s chart draws now, by the model, harness and reasoning of the bar each sits on. */
const named = (root, charts, title) => Object.fromEntries(barsOf(root, charts, title).last.series[0].data.map(/** *bar*'s model and figure. */ bar => [`${bar.model}|${bar.harness}|${bar.reasoning}`, bar.value]));
/** Model row *row* of *content*, as `named` keys it. */
const who = (content, row) => `${content.models[row].model}|${content.models[row].harness}|${content.models[row].reasoning}`;
/** Assert *actual*, figures by model, holds *expected*'s models and figures, each within a rounding error. */
function closeBy(actual, expected, message) {
  assert.deepEqual(Object.keys(actual).sort(), Object.keys(expected).sort(), `${message}: the models drawn`);
  for (const [model, want] of Object.entries(expected)) assert.ok(Math.abs(actual[model] - want) <= 1e-9 * Math.max(1, Math.abs(want)), `${message}: ${model} draws ${actual[model]}, not ${want}`);
}

/** The tasks a term counts, one of them (d) not the term's. */
const FACTOR = { a: 1, b: 2, c: 4, d: 8 };
/** Each `bytask` measure's base mean, scaled by a row's number plus one and a task's factor. */
const BASE = { cost_usd: 0.5, input_tokens: 1000, output_tokens: 100, cached_tokens: 400, reasoning_tokens: 10, wall_seconds: 20 };
/** Whether the part of *measure* holds a mean for *task* on row *row*: only rows 0, 1, 3 and 5 ran; row 3 skipped b, row 1 skipped
 *  c for output tokens alone, and row 5 ran only d, the task outside the term. */
const ran = (measure, task, row) => [0, 1, 3, 5].includes(row) && !(row === 3 && task === "b") && !(row === 1 && task === "c" && measure === "output_tokens") && !(row === 5 && task !== "d");
/** The `bytask` part of *measure* as the build writes it, over the four tasks. */
const partOf = measureKey => byTaskPart(Object.keys(FACTOR).map(/** Task *name* with each row's mean and count. */ name => ({
  org: "acme", name, mean: /** Row *row*'s mean. */ row => (ran(measureKey, name, row) ? BASE[measureKey] * (row + 1) * FACTOR[name] : null),
  n: /** Row *row*'s trial count. */ row => (ran(measureKey, name, row) ? 3 : 0),
})));
/** The analysis content with its first domain, Software & Computing, counting tasks a, b and c, and scoring 0.9 less 0.1 per model. */
function termContent() {
  const content = analysisContent();
  Object.assign(content.domains[0], { tasks: 3, task_keys: ["acme/a", "acme/b", "acme/c"], means: content.models.map(/** Model *index*'s mean. */ (_, index) => ({ mean: 0.9 - 0.1 * index, scored: 3 })) });
  return content;
}
/** An opened page on *content*, the Software & Computing term picked and every `bytask` part in. */
async function picked(content = termContent()) {
  const page = await opened(listing(undefined, content));
  chip(page.root, "Software").click();
  for (const key of Object.keys(BASE)) page.view.setByTask(key, partOf(key));
  return page;
}

test("a picked term sends every See more figure to its tasks: sums for a round, medians for a trial, total tokens on tasks with both, and Score per $100 over the term's cost", /** Fails if a tile keeps the whole benchmark, swaps a sum and a median, sums a task a group skipped, or divides wrongly. */ async () => {
  const { root, charts } = await picked();
  /** Per round: sum of a, b and c; row 3 skipped b, row 1 skipped c for output, row 5 ran none of them. */
  const perRound = [
    ["Cost", [3.5, 7, 10]], ["Input tokens", [7000, 14000, 20000]], ["Cached tokens", [2800, 5600, 8000]], ["Output tokens", [700, 600, 2000]],
    ["Reasoning tokens", [70, 140, 200]], ["Total tokens", [7700, 6600, 22000]],
  ];
  for (const [button, expected] of perRound) close(read(root, charts, "Per round", button), expected, `Per round ${button}`);
  /** Ranked: median of the tasks run, so row 1's output is the mean of its two. */
  const ranked = [["Input tokens", [2000, 4000, 10000]], ["Output tokens", [200, 300, 1000]], ["Cached tokens", [800, 1600, 4000]], ["Reasoning tokens", [20, 40, 100]], ["Cost", [1, 2, 5]]];
  for (const [button, expected] of ranked) close(read(root, charts, "Ranked", button), expected, `Ranked ${button}`);
  close(drawn(root, charts, "Median wall time per trial"), [40, 80, 200], "Median wall time per trial");
  /** Score per $100: the term's mean, 0.9, 0.8 and 0.6, over the sum of its cost, 3.5, 7 and 10, times 100. */
  close(drawn(root, charts, "Score per $100"), [(0.9 / 3.5) * 100, (0.8 / 7) * 100, 6], "Score per $100");
});

test("each term figure sits on its own model", /** Fails if a figure is attached to another model than the one whose tasks it sums, takes the median of or divides. */ async () => {
  const content = termContent();
  const { root, charts } = await picked(content);
  /** *figures* keyed by row number, as the same figures keyed by the row's model. */
  const byRow = figures => Object.fromEntries(Object.entries(figures).map(/** Row *row*'s model and figure. */ ([row, figure]) => [who(content, Number(row)), figure]));
  closeBy(named(root, charts, "Per round"), byRow({ 0: 3.5, 1: 7, 3: 10 }), "Per round Cost");
  closeBy(named(root, charts, "Ranked"), byRow({ 0: 2000, 1: 4000, 3: 10000 }), "Ranked Input tokens");
  closeBy(named(root, charts, "Median wall time per trial"), byRow({ 0: 40, 1: 80, 3: 200 }), "Median wall time per trial");
  closeBy(named(root, charts, "Score per $100"), byRow({ 0: (0.9 / 3.5) * 100, 1: (0.8 / 7) * 100, 3: 6 }), "Score per $100");
});

test("a picked term asks for the parts its shown measures read, and All asks for By task's alone", /** Fails if opening asks for the term's parts, or a pick leaves one of the shown measures' parts unasked. */ async () => {
  const { root, more, view } = await opened(listing(undefined, termContent()));
  assert.deepEqual(new Set(more.asks), new Set(["input_tokens"]));
  more.asks.length = 0;
  chip(root, "Software").click();
  assert.deepEqual(new Set(more.asks), new Set(["cost_usd", "input_tokens", "wall_seconds"]));
  more.asks.length = 0;
  view.setByTask("cost_usd", partOf("cost_usd"));
  measure(root, "Output tokens", "Per round").click();
  assert.ok(more.asks.includes("output_tokens"), "a switched button asks for its own part");
});

test("a tile whose parts have not arrived keeps the bars it drew, and takes the term's figures once they do", /** Fails if a pick empties a tile while its parts load, or the bars never change after they arrive. */ async () => {
  const { root, charts, view } = await opened(listing(undefined, termContent()));
  const all = drawn(root, charts, "Per round");
  assert.equal(all.length, 10);
  chip(root, "Software").click();
  assert.deepEqual(drawn(root, charts, "Per round"), all, "the whole benchmark's bars stay while the part loads");
  const per = tile(root, "Per round");
  assert.equal(per.hidden, false);
  assert.equal(per.querySelector(".barFrame").hidden, false, "the chart is still shown, not emptied");
  assert.equal(per.querySelectorAll(".srOnly tbody tr").length, 10, "and so is its table");
  view.setByTask("cost_usd", partOf("cost_usd"));
  close(drawn(root, charts, "Per round"), [3.5, 7, 10], "the term's cost");
  assert.equal(per.querySelectorAll(".srOnly tbody tr").length, 3);
});

test("a switch to a measure whose part is pending empties the tile, so no bar shows under the wrong button", /** Fails if the old measure's bars stay under the new button, or the new measure's figures never come. */ async () => {
  const { root, charts, view } = await opened(listing(undefined, termContent()));
  chip(root, "Software").click();
  view.setByTask("cost_usd", partOf("cost_usd"));
  close(drawn(root, charts, "Per round"), [3.5, 7, 10], "the term's cost");
  const per = tile(root, "Per round");
  measure(root, "Input tokens", "Per round").click();
  assert.equal(per.querySelector(".barFrame").hidden, true, "Cost's bars do not stay under Input tokens");
  assert.equal(per.querySelectorAll(".srOnly tbody tr").length, 0, "nor does Cost's table");
  view.setByTask("input_tokens", partOf("input_tokens"));
  close(drawn(root, charts, "Per round"), [7000, 14000, 20000], "the term's input tokens");
  assert.equal(per.querySelector(".barFrame").hidden, false);
});

test("a chart that cannot draw leaves its table under its own button, so a switch back keeps no other measure's table", /** Fails if a failed paint leaves the tile on the older measure, and Input tokens' table stays under Cost while Cost's part loads. */ async () => {
  const { root, charts, view } = await opened(listing(undefined, termContent()));
  chip(root, "Software").click();
  view.setByTask("input_tokens", partOf("input_tokens"));
  const per = tile(root, "Per round");
  const error = console.error;
  console.error = /** Keep the expected report quiet. */ () => {};
  try {
    charts.state.broken = true;
    measure(root, "Input tokens", "Per round").click();
    assert.equal(per.querySelectorAll("tbody tr").length, 3, "the table shows Input tokens' figures in place of the chart");
    measure(root, "Cost", "Per round").click();
  } finally {
    console.error = error;
  }
  assert.equal(per.querySelectorAll("tbody tr").length, 0, "Input tokens' table does not stay under Cost");
});

test("a listing with no bytask parts hides the tiles a picked term would read, and All shows them again", /** Fails if a tile keeps the whole benchmark's figures under a term it cannot read, or All does not bring it back. */ async () => {
  const { root, charts, more, view } = await opened(listing(undefined, termContent()));
  const titles = ["Per round", "Ranked", "Median wall time per trial", "Score per $100"];
  more.asks.length = 0;
  chip(root, "Software").click();
  // Every part the page asks for answers empty, as on such a listing, including the other measures a tile asks for once its shown one is empty.
  const answered = new Set();
  const owed = /** The first part asked for and not yet answered. */ () => more.asks.find(/** Whether *key* is still owed. */ key => !answered.has(key));
  for (let key = owed(); key; key = owed()) {
    answered.add(key);
    view.setByTask(key, null);
  }
  for (const title of titles) assert.equal(tile(root, title).hidden, true, `${title} has no term figure to draw`);
  chip(root, "All").click();
  for (const title of titles) assert.equal(tile(root, title).hidden, false, `${title} is back under All`);
  assert.equal(drawn(root, charts, "Per round").length, 10);
});

test("a part the listing lacks hides only the tiles it feeds, and the others keep the term's figures", /** Fails if one empty part hides tiles whose own parts arrived, as on a listing built before a registry key was added. */ async () => {
  const { root, charts, view } = await opened(listing(undefined, termContent()));
  chip(root, "Software").click();
  view.setByTask("reasoning_tokens", null);
  for (const key of ["cost_usd", "wall_seconds"]) view.setByTask(key, partOf(key));
  for (const title of ["Per round", "Median wall time per trial", "Score per $100"]) assert.equal(tile(root, title).hidden, false, `${title} has its own part`);
  close(drawn(root, charts, "Per round"), [3.5, 7, 10], "the term's cost");
  close(drawn(root, charts, "Median wall time per trial"), [40, 80, 200], "the term's wall time");
});

test("a tile whose shown measure has no figure asks for its other measures, and stays while one of them has", /** Fails if an empty Cost leaves one of the tile's other parts unasked, or hides a tile that still has a measure to show. */ async () => {
  const { root, charts, more, view } = await opened(listing(undefined, termContent()));
  chip(root, "Software").click();
  more.asks.length = 0;
  view.setByTask("cost_usd", null);
  for (const key of ["input_tokens", "output_tokens", "cached_tokens", "reasoning_tokens"]) assert.ok(more.asks.includes(key), `${key} is asked once Cost has none`);
  view.setByTask("input_tokens", partOf("input_tokens"));
  assert.equal(tile(root, "Per round").hidden, false, "Input tokens has figures to show");
  close(read(root, charts, "Per round", "Input tokens"), [7000, 14000, 20000], "the term's input tokens");
  view.setByTask("output_tokens", partOf("output_tokens"));
  close(read(root, charts, "Per round", "Output tokens"), [700, 600, 2000], "the term's output tokens");
  close(read(root, charts, "Per round", "Total tokens"), [7700, 6600, 22000], "the term's total tokens");
});

test("a refresh that changes only the term's scores redraws Score per $100", /** Fails if See more is told only when the term's tasks change, so a same-task refresh leaves the older scores drawn. */ async () => {
  const { root, charts, view } = await picked();
  close(drawn(root, charts, "Score per $100"), [(0.9 / 3.5) * 100, (0.8 / 7) * 100, 6], "before the refresh");
  const next = termContent();
  Object.assign(next.domains[0], { means: next.models.map(/** Model *index*'s lower mean. */ (_, index) => ({ mean: 0.5 - 0.1 * index, scored: 3 })) });
  view.setParts(listing(undefined, next), true);
  await settle();
  close(drawn(root, charts, "Score per $100"), [(0.5 / 3.5) * 100, (0.4 / 7) * 100, (0.2 / 10) * 100], "after the refresh");
});

test("a page that already holds every part draws the term's figures from one pick",/** Fails if a part handed over while its tile asks for it leaves a tile on the older figures. */ async () => {
  const { root, charts, more, view } = await opened(listing(undefined, termContent()));
  more.asks.push = /** Hand the part over at once, as a page that holds it does. */ key => { view.setByTask(key, partOf(key)); return 0; };
  chip(root, "Software").click();
  close(drawn(root, charts, "Per round"), [3.5, 7, 10], "Per round");
  close(drawn(root, charts, "Ranked"), [2000, 4000, 10000], "Ranked");
  close(drawn(root, charts, "Median wall time per trial"), [40, 80, 200], "Median wall time per trial");
  close(drawn(root, charts, "Score per $100"), [(0.9 / 3.5) * 100, (0.8 / 7) * 100, 6], "Score per $100");
});

test("All brings the whole benchmark's figures back, and a term with no task list leaves them as they were", /** Fails if pressing All keeps the term's figures, or an older analysis part makes a pick change the tiles. */ async () => {
  const { root, charts } = await picked();
  close(drawn(root, charts, "Per round"), [3.5, 7, 10], "term");
  chip(root, "All").click();
  assert.equal(drawn(root, charts, "Per round").length, 10, "ten groups again");
  const older = termContent();
  delete older.domains[0].task_keys;
  const { root: oldRoot, charts: oldCharts, more } = await opened(listing(undefined, older));
  const before = drawn(oldRoot, oldCharts, "Per round");
  more.asks.length = 0;
  chip(oldRoot, "Software").click();
  assert.deepEqual(drawn(oldRoot, oldCharts, "Per round"), before, "no tasks to sum, so the whole benchmark's figures stay");
  assert.deepEqual(more.asks, [], "and no part is asked for");
});

test("By task lists only the picked term's tasks, with the names it showed before", /** Fails if the task list keeps tasks outside the term or relabels a task a term leaves one of. */ async () => {
  const { root, view } = await opened(listing(undefined, termContent()));
  view.setByTask("input_tokens", partOf("input_tokens"));
  /** The labels of By task's task select. */
  const options = () => [...tile(root, BY_TASK).querySelectorAll(".taskSelect option")].map(/** *option*'s label. */ option => option.textContent);
  assert.equal(options().length, 4);
  chip(root, "Software").click();
  assert.equal(options().length, 3, "task d is not the term's");
  assert.ok(!options().includes("d"));
  chip(root, "All").click();
  assert.equal(options().length, 4);
});

test("a term holding every task draws the figures All draws, in every tile and button", /** Fails if a term's sum, median, total or score does not reproduce the stored whole-benchmark figure, as when a sum and a median are swapped. */ async () => {
  const stored = fixture("public-measures-row.json");
  /** The stored total of round measure *key* on row *row*, the fixture's scaled by the row's number plus one. */
  const total = (key, row) => stored.rounds.find(/** Whether *each* is *key*. */ each => each.key === key).total * (row + 1);
  /** The stored median of *key* on row *row*. */
  const median = (key, row) => stored.measures.find(/** Whether *each* is *key*. */ each => each.key === key).median * (row + 1);
  /** The leaderboard figures of row *row*: its stored round totals. */
  const board = row => ({
    cost_per_round: total("cost_usd", row), input_tokens_per_round: total("input_tokens", row), cached_tokens_per_round: total("cached_tokens", row),
    output_tokens_per_round: total("output_tokens", row), tokens_per_round: total("input_tokens", row) + total("output_tokens", row),
  });
  const content = analysisContent();
  const keys = ["acme/x", "acme/y", "acme/z"];
  /** Row *row*'s fixture score. */
  const scored = row => 0.5 + row / 40;
  Object.assign(content.domains[0], { tasks: 3, task_keys: keys, means: content.models.map(/** Model *row*'s mean, the board's. */ (_, row) => ({ mean: scored(row), scored: 3 })) });
  const { root, charts, view } = await opened(listing(/** Row *row*'s leaderboard figures. */ row => board(row), content));
  const buttons = [["Per round", ["Cost", "Input tokens", "Cached tokens", "Output tokens", "Reasoning tokens", "Total tokens"]],
    ["Ranked", ["Input tokens", "Output tokens", "Cached tokens", "Reasoning tokens", "Cost"]], ["Median wall time per trial", []], ["Score per $100", []]];
  /** Every figure each tile and button draws now. */
  const all = () => buttons.flatMap(/** *title*'s figures, one set per button. */ ([title, names]) => (names.length ? names.map(/** *name*'s figures. */ name => read(root, charts, title, name)) : [drawn(root, charts, title)]));
  const whole = all();
  chip(root, "Software").click();
  for (const key of Object.keys(BASE)) {
    // Half the median, the median, and what is left of the round, so the sum is the stored total and the median is the stored median.
    const roundTotal = row => (key === "wall_seconds" ? 4 * median(key, row) : total(key, row));
    const part = byTaskPart(keys.map(/** Task *task* of the term. */ (task, index) => ({
      org: "acme", name: task.slice(5), mean: /** Row *row*'s mean on task *index*. */ row => [median(key, row) / 2, median(key, row), roundTotal(row) - 1.5 * median(key, row)][index],
    })));
    view.setByTask(key, part);
  }
  all().forEach(/** Compare set *index* with All's. */ (figures, index) => close(figures, whole[index], `set ${index}`));
});

test("a picked term judges each figure against the tasks its own group was scored on there, and By task keeps every group", /** Fails if a term figure on under half of a group's scored tasks draws a bar, the term's own count stands in for a group's, or By task drops a group. */ async () => {
  const content = termContent();
  // On tasks a, b and d, row 3 skipped b (2 of 3), row 5 ran d alone (1 of 3), and row 7, scored on two tasks, has usage on d alone.
  content.domains[0].task_keys = ["acme/a", "acme/b", "acme/d"];
  content.domains[0].means[7] = { mean: 0.2, scored: 2 };
  const { root, charts, view } = await picked(content);
  for (const key of Object.keys(BASE)) {
    const part = partOf(key), row = part.groups.indexOf("g7"), task = part.tasks.find(/** Whether *each* is task d. */ each => each.name === "d");
    task.means[row] = BASE[key];
    task.n[row] = 3;
    view.setByTask(key, part);
  }
  close(read(root, charts, "Per round", "Reasoning tokens"), [110, 220, 360, 10], "a round's sum");
  close(read(root, charts, "Per round", "Total tokens"), [12100, 24200, 39600, 1100], "input plus output on the tasks with both");
  close(read(root, charts, "Ranked", "Cost"), [1, 2, 9, 0.5], "a trial's median");
  close(drawn(root, charts, "Score per $100"), [(0.9 / 5.5) * 100, (0.8 / 11) * 100, (0.6 / 18) * 100, 40], "a score over the term's cost");
  assert.equal(drawn(root, charts, BY_TASK).length, 5, "By task shows one task's own mean, so it keeps the group on 1 of 3");
});

test("a group with no scored task draws no usage figure, under All or a picked term", /** Fails if 0 scored tasks counts as covered, so a cost with no score behind it stands beside the others. */ async () => {
  const content = termContent();
  content.domains[0].means[3] = null;
  const kept = fixture("public-measures-row.json");
  /** The first group's measures row, its usage recorded on 5 tasks and none of them scored. */
  const unscored = index => (index === 0 ? { scored: 0, rounds: kept.rounds.map(/** *each* on 5 tasks. */ each => ({ ...each, tasks: 5 })), measures: kept.measures.map(/** *each* on 5 tasks. */ each => ({ ...each, tasks: 5 })) } : {});
  const { root, charts, view } = await opened(listing(undefined, content, unscored));
  const first = who(content, 0), third = who(content, 3);
  for (const button of ["Cost", "Reasoning tokens"]) {
    measure(root, button).click();
    assert.equal(Object.keys(named(root, charts, "Per round")).length, 9, `Per round ${button}`);
    assert.ok(!(first in named(root, charts, "Per round")), `Per round ${button} leaves out the unscored group`);
  }
  assert.ok(!(first in named(root, charts, "Median wall time per trial")), "a median too");
  chip(root, "Software").click();
  for (const key of Object.keys(BASE)) view.setByTask(key, partOf(key));
  measure(root, "Cost").click();
  assert.ok(!(third in named(root, charts, "Per round")) && first in named(root, charts, "Per round"), "a term with no score for a group draws none of its usage");
});

test("a picked term draws a group without a count when the tile lacks it or lists two of its identity", /** Fails if a group with no sure count is judged on 0 tasks or on another group's, as when a run holds the analysis part. */ async () => {
  const content = termContent();
  content.domains[0].task_keys = ["acme/a", "acme/b", "acme/d"];
  // Rows 1 and 5 share an identity, and the tile lists them the other way round: row 1 ran three tasks and row 5 one.
  content.models[5] = { ...content.models[1] };
  content.domains[0].means[1] = { mean: 0.8, scored: 1 };
  content.domains[0].means[5] = { mean: 0.4, scored: 3 };
  const parts = listing(undefined, content);
  for (const each of [...content.domains, ...content.capabilities, ...content.pairs]) each.means.splice(3, 1);
  content.models.splice(3, 1);
  const { root, charts, view } = await opened(parts);
  chip(root, "Software").click();
  for (const key of Object.keys(BASE)) view.setByTask(key, partOf(key));
  close(drawn(root, charts, "Per round"), [5.5, 11, 18, 24], "a round's cost");
  close(read(root, charts, "Ranked", "Cost"), [1, 2, 9, 24], "a trial's median");
});

test("two groups of one identity take their own means and costs under a picked term's Score per $100", /** Fails if the second group reuses the first one's mean, so the ratios of two same-identity groups swap or repeat. */ async () => {
  const content = termContent();
  content.models[3] = { ...content.models[1] };
  const { root, charts } = await picked(content);
  /** Row 0 scores 0.9 over 3.5; rows 1 and 3 share an identity, scoring 0.8 over 7 and 0.6 over 10. */
  close(drawn(root, charts, "Score per $100"), [(0.9 / 3.5) * 100, (0.8 / 7) * 100, 6], "Score per $100 of the two same-identity groups");
});

test("a group the term scores zero keeps its zero bar and table row under Score per $100", /** Fails if a zero term mean is read as no score, so the group's bar and row vanish. */ async () => {
  const content = termContent();
  content.domains[0].means[0] = { mean: 0, scored: 3 };
  const { root, charts } = await picked(content);
  closeBy(named(root, charts, "Score per $100"), { [who(content, 0)]: 0, [who(content, 1)]: (0.8 / 7) * 100, [who(content, 3)]: 6 }, "Score per $100 with a zero mean");
  const rows = [...tile(root, "Score per $100").querySelectorAll(".srOnly tbody tr")];
  assert.equal(rows.length, 3, "the zero group keeps its table row");
  assert.ok(rows.some(/** Whether *row* is the zero group's. */ row => row.textContent.includes(content.models[0].model)), "and the row is the zero group's");
});

test("a picked thin term says why in each See more tile and asks for no part, while By task still draws the term's tasks one at a time", /** Fails if a sector of under five tasks draws a sum or a median, or hides its tasks. */ async () => {
  const content = termContent();
  content.domains[0].thin = true;
  const { root, view, charts, more } = await opened(listing(undefined, content));
  view.setByTask("input_tokens", partOf("input_tokens"));
  const asked = more.asks.length, few = "Software & Computing has 3 tasks, too few to compare models on.";
  chip(root, "Software").click();
  for (const title of ["Per round", "Ranked", "Median wall time per trial", "Score per $100"]) {
    const node = tile(root, title);
    assert.deepEqual([node.hidden, node.querySelector(".noPairs")?.textContent, node.querySelector(".barFrame").hidden, node.querySelectorAll("tbody tr").length], [false, few, true, 0], title);
  }
  assert.deepEqual(more.asks.slice(asked), []);
  // Rows 0, 1 and 3 ran a and c. Both are a factor of 2 from rows 0 and 1's medians; from row 3's, a is 2.5 and c 1.6, so it opens on c.
  close(drawn(root, charts, BY_TASK), [4000, 8000, 16000], BY_TASK);
  chip(root, "All").click();
  assert.equal(tile(root, "Per round").querySelector(".noPairs"), null);
});
