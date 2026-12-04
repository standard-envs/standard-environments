// "See more" under a picked Analysis term: each tile's figures follow the term's tasks, from the `bytask` parts and the term's means.
import assert from "node:assert/strict";
import { test } from "node:test";
import { BY_TASK, analysisContent, barsOf, byTaskPart, fixture, listing, measure, opened, section, settle, tile, values } from "./see-more-page.mjs";

/** The term chip beginning with *text* under the tile. */
const chip = (root, text) => [...section(root).querySelectorAll(".pairChips:not(.axisSwitch) .pairChip")].find(node => node.textContent.startsWith(text));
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
  close(drawn(root, charts, "Wall time per trial"), [40, 80, 200], "Wall time per trial");
  /** Score per $100: the term's mean, 0.9, 0.8 and 0.6, over the sum of its cost, 3.5, 7 and 10, times 100. */
  close(drawn(root, charts, "Score per $100"), [(0.9 / 3.5) * 100, (0.8 / 7) * 100, 6], "Score per $100");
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

test("a listing with no bytask parts hides the tiles a picked term would read, and All shows them again", /** Fails if a tile keeps the whole benchmark's figures under a term it cannot read, or All does not bring it back. */ async () => {
  const { root, charts, more, view } = await opened(listing(undefined, termContent()));
  const titles = ["Per round", "Ranked", "Wall time per trial", "Score per $100"];
  more.asks.length = 0;
  chip(root, "Software").click();
  // Only the parts the page asks for answer, empty as on such a listing; the tiles' other measures are never asked.
  for (const key of new Set(more.asks)) view.setByTask(key, null);
  for (const title of titles) assert.equal(tile(root, title).hidden, true, `${title} has no term figure to draw`);
  chip(root, "All").click();
  for (const title of titles) assert.equal(tile(root, title).hidden, false, `${title} is back under All`);
  assert.equal(drawn(root, charts, "Per round").length, 10);
});

test("a page that already holds every part draws the term's figures from one pick", /** Fails if a part handed over while its tile asks for it leaves a tile on the older figures. */ async () => {
  const { root, charts, more, view } = await opened(listing(undefined, termContent()));
  more.asks.push = /** Hand the part over at once, as a page that holds it does. */ key => { view.setByTask(key, partOf(key)); return 0; };
  chip(root, "Software").click();
  close(drawn(root, charts, "Per round"), [3.5, 7, 10], "Per round");
  close(drawn(root, charts, "Ranked"), [2000, 4000, 10000], "Ranked");
  close(drawn(root, charts, "Wall time per trial"), [40, 80, 200], "Wall time per trial");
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
  const board = row => ({
    cost_per_round: total("cost_usd", row), input_tokens_per_round: total("input_tokens", row), cached_tokens_per_round: total("cached_tokens", row),
    output_tokens_per_round: total("output_tokens", row), tokens_per_round: total("input_tokens", row) + total("output_tokens", row),
  });
  const content = analysisContent();
  const keys = ["acme/x", "acme/y", "acme/z"];
  const scored = row => 0.5 + row / 40;
  Object.assign(content.domains[0], { tasks: 3, task_keys: keys, means: content.models.map(/** Model *row*'s mean, the board's. */ (_, row) => ({ mean: scored(row), scored: 3 })) });
  const { root, charts, view } = await opened(listing(row => board(row), content));
  const buttons = [["Per round", ["Cost", "Input tokens", "Cached tokens", "Output tokens", "Reasoning tokens", "Total tokens"]],
    ["Ranked", ["Input tokens", "Output tokens", "Cached tokens", "Reasoning tokens", "Cost"]], ["Wall time per trial", []], ["Score per $100", []]];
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
