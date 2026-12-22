// See more's Ranked, Median wall time per trial and Score per $100 tiles, and Per round's measures that read the measures part.
import assert from "node:assert/strict";
import { test } from "node:test";
import { tokens } from "../src/lib/public-benchmark/analysis.ts";
import { costText, formatDuration, wholeTokens } from "../src/lib/public-benchmark/leaderboard.ts";
import { RANKED_KEYS, TITLES, analysisContent, barsOf, fixture, listing, measure, opened, perRound, scoreBars, storedMedian, tile, tileBars, values } from "./see-more-page.mjs";

test("Ranked's five buttons each draw the measures part's stored median per trial, fewest first, its exact figure in the hover card and table", /** Fails if a button reads another key, the median is recomputed, or the order or exact text drifts. */ async () => {
  const { root, charts } = await opened();
  const chart = barsOf(root, charts, "Ranked");
  for (const [name, key] of RANKED_KEYS) {
    measure(root, name, "Ranked").click();
    const data = chart.last.series[0].data;
    assert.deepEqual(values(data), Array.from({ length: 10 }, /** Group *index*'s scaled median. */ (_, index) => storedMedian(key) * (index + 1)), name);
    assert.ok(tile(root, "Ranked").querySelector(`table[aria-label='${name} per trial by model']`), name);
  }
  measure(root, "Input tokens", "Ranked").click();
  assert.equal(chart.last.series[0].data[0].figures, `${wholeTokens(storedMedian("input_tokens"))} tokens per trial`);
  measure(root, "Cost", "Ranked").click();
  assert.equal(chart.last.series[0].data[0].figures, `${costText(storedMedian("cost_usd"))} per trial`);
});

test("Ranked matches the measures rows to the tile's groups by model group, not by their position", /** Fails if a measures row is joined to a group by its index, so a reordered part paints one group's figure in another's colour. */ async () => {
  const parts = listing();
  parts.find(/** Whether *part* is the measures part. */ part => part.part === "measures").content.rows.reverse();
  const { root, charts } = await opened(parts);
  const own = new Map(tileBars(root, charts).last.series[0].data.map(/** *bar*'s model and colour. */ bar => [bar.model, bar.itemStyle.color]));
  const first = analysisContent().models[0].model;
  const bar = barsOf(root, charts, "Ranked").last.series[0].data.find(/** Whether *each* is the first group's. */ each => each.model === first);
  assert.equal(bar.value, storedMedian("input_tokens"), "the first group keeps its own median");
  assert.equal(bar.itemStyle.color, own.get(first), "and its tile colour");
});

test("Reasoning tokens per round reads the measures part's round total, and a group that recorded none has no bar there or in Ranked", /** Fails if a group with no reasoning round draws a zero bar, or Per round reads a median instead of the round total. */ async () => {
  const kept = fixture("public-measures-row.json");
  /** The first group as a model with no reasoning: no reasoning round or median. */
  const none = index => (index === 0 ? {
    rounds: kept.rounds.filter(/** Whether *each* is not the reasoning round. */ each => each.key !== "reasoning_tokens"),
    measures: kept.measures.map(/** *each*, emptied for reasoning. */ each => (each.key === "reasoning_tokens" ? { ...each, value: null, tasks: 0, median: null } : each)),
  } : {});
  const { root, charts } = await opened(listing(undefined, analysisContent(), none));
  const first = analysisContent().models[0].model;
  measure(root, "Reasoning tokens").click();
  const data = perRound(root, charts).last.series[0].data;
  const total = kept.rounds.find(/** Whether *each* is the reasoning round. */ each => each.key === "reasoning_tokens").total;
  assert.ok(!data.some(/** Whether *bar* is the first group's. */ bar => bar.model === first), "no bar for a group with no reasoning round");
  assert.equal(data[0].value, total * 2, "the next group's bar is its round total");
  assert.equal(data[0].figures, `${wholeTokens(total * 2)} tokens per round`);
  measure(root, "Reasoning tokens", "Ranked").click();
  assert.ok(!barsOf(root, charts, "Ranked").last.series[0].data.some(/** Whether *bar* is the first group's. */ bar => bar.model === first), "nor in Ranked");
});

test("a round total or median recorded on under half of a group's scored tasks draws no bar, and exactly half does", /** Fails if a total summed on 57 of 362 tasks stands beside totals summed on all of them, as on RandomBench on 2026-12-22. */ async () => {
  const kept = fixture("public-measures-row.json");
  const keys = ["reasoning_tokens", "wall_seconds"];
  /** Every group scored on 362 tasks: the first group's reasoning tokens and wall time recorded on 57 of them, the second's on 181. */
  const counted = index => {
    const tasks = [57, 181][index] ?? 362;
    /** *each* recorded on *tasks* tasks when it is one of *keys*, else on all of them. */
    const on = each => ({ ...each, tasks: keys.includes(each.key) ? tasks : 362 });
    return { scored: 362, rounds: kept.rounds.map(on), measures: kept.measures.map(on) };
  };
  const { root, charts } = await opened(listing(undefined, analysisContent(), counted));
  const models = analysisContent().models.map(/** *each*'s name. */ each => each.model);
  /** The models with a bar in *title*'s chart now. */
  const barred = title => barsOf(root, charts, title).last.series[0].data.map(/** *bar*'s model. */ bar => bar.model);
  measure(root, "Reasoning tokens").click();
  measure(root, "Reasoning tokens", "Ranked").click();
  for (const title of ["Per round", "Ranked", "Median wall time per trial"]) {
    assert.equal(barred(title).length, 9, title);
    assert.ok(!barred(title).includes(models[0]) && barred(title).includes(models[1]), `${title} leaves out the group on 57 tasks and keeps the one on 181`);
  }
  measure(root, "Input tokens", "Ranked").click();
  assert.equal(barred("Ranked").length, 10, "a measure recorded on every task keeps every bar");
});

test("under All, a leaderboard total recorded on under half of a group's scored tasks draws no bar once its count arrives, and exactly half does", /** Fails if Cost, a token total or Score per $100 stands on 57 of 362 tasks, waits for a count to draw, or takes another group's count. */ async () => {
  const kept = fixture("public-measures-row.json");
  /** Every group scored on 362 tasks: the first group's usage recorded on 57 of them, the second's on 181. */
  const counted = index => ({ scored: 362, rounds: kept.rounds.map(/** *each* on the group's tasks. */ each => ({ ...each, tasks: [57, 181][index] ?? 362 })) });
  const parts = listing(/** A figure for every token split. */ index => ({ input_tokens_per_round: 900 + index, cached_tokens_per_round: 500 + index, output_tokens_per_round: 100 + index }), analysisContent(), counted);
  const measures = parts.find(/** Whether *part* is the measures part. */ part => part.part === "measures");
  measures.content.rows.reverse();
  const { root, charts, view } = await opened(parts.filter(/** Whether *part* is not the measures part. */ part => part !== measures));
  const [thin, half] = analysisContent().models.map(/** *each*'s name. */ each => each.model);
  /** The models with a bar for *name* in *title*'s chart, pressing its button where the tile has a switch. */
  const barred = (title, name) => {
    if (name) measure(root, name, title).click();
    return barsOf(root, charts, title).last.series[0].data.map(/** *bar*'s model. */ bar => bar.model);
  };
  const shown = [...["Cost", "Total tokens", "Input tokens", "Cached tokens", "Output tokens"].map(/** Per round's *name*. */ name => ["Per round", name]), ["Score per $100", null]];
  for (const [title, name] of shown) assert.equal(barred(title, name).length, 10, `${title} ${name} draws every group before a count arrives`);
  view.setParts(parts, true);
  for (const [title, name] of shown) {
    const models = barred(title, name);
    assert.equal(models.length, 9, `${title} ${name}`);
    assert.ok(!models.includes(thin) && models.includes(half), `${title} ${name} leaves out the group on 57 tasks and keeps the one on 181`);
  }
});

test("two groups of one identity draw their leaderboard totals without a count, since the parts can list them in another order", /** Fails if one group's count hides the other's bar, as when a run holds the measures part while the leaderboard is rebuilt. */ async () => {
  const kept = fixture("public-measures-row.json");
  /** Every group scored on 362 tasks: the first and third groups' usage recorded on 57 of them. */
  const counted = index => ({ scored: 362, rounds: kept.rounds.map(/** *each* on the group's tasks. */ each => ({ ...each, tasks: [57, 362, 57][index] ?? 362 })) });
  const parts = listing(undefined, analysisContent(), counted);
  /** The rows of the part named *name*. */
  const rowsOf = name => parts.find(/** Whether *each* is *name*. */ each => each.part === name).content.rows;
  for (const rows of [rowsOf("leaderboard"), rowsOf("measures")]) Object.assign(rows[1], { model: rows[0].model, harness: rows[0].harness, reasoning: rows[0].reasoning });
  const measures = rowsOf("measures");
  [measures[0], measures[1]] = [measures[1], measures[0]];
  const { root, charts } = await opened(parts);
  const [twin, , thin] = analysisContent().models.map(/** *each*'s name. */ each => each.model);
  /** The models with a bar in *title*'s chart now. */
  const barred = title => barsOf(root, charts, title).last.series[0].data.map(/** *bar*'s model. */ bar => bar.model);
  for (const title of ["Per round", "Score per $100"]) {
    assert.equal(barred(title).filter(/** Whether *model* is the shared one. */ model => model === twin).length, 2, `${title} draws both groups`);
    assert.ok(!barred(title).includes(thin), `${title} still leaves out a group of its own identity on 57 tasks`);
  }
  measure(root, "Reasoning tokens").click();
  assert.equal(barred("Per round").filter(/** Whether *model* is the shared one. */ model => model === twin).length, 1, "a total beside its own count follows it");
});

test("Median wall time per trial draws each group's stored median as the app prints a duration, on a tile with no switch", /** Fails if wall time prints as a bare number, is read from another key, or the tile grows a one-button switch. */ async () => {
  const { root, charts } = await opened();
  const wallTile = tile(root, "Median wall time per trial");
  assert.equal(wallTile.querySelector(".pairChips"), null, "one measure, no switch");
  const series = barsOf(root, charts, "Median wall time per trial").last.series[0];
  const seconds = storedMedian("wall_seconds");
  assert.deepEqual(values(series.data).slice(0, 2), [seconds, seconds * 2]);
  assert.equal(series.data[0].figures, `${formatDuration(seconds * 1000)} per trial`);
  assert.equal(series.label.formatter({ value: seconds }), formatDuration(seconds * 1000), "the bar prints the duration");
});

test("Score per $100 draws each group's mean score over its cost per round, best first, in three figures", /** Fails if the ratio, its unit, or the best-first order changes. */ async () => {
  const { root, charts } = await opened();
  const series = scoreBars(root, charts).last.series[0];
  /** Group *index*'s mean score per $100, from `listing`'s scores and costs. */
  const ratio = index => ((0.5 + index / 40) / (10 + 7 * index)) * 100;
  assert.deepEqual(values(series.data), Array.from({ length: 10 }, /** Group *index*'s ratio. */ (_, index) => ratio(index)), "the cheapest group scores most per $100 here");
  assert.equal(series.data[0].figures, "5 per $100");
  const cells = [...tile(root, "Score per $100").querySelectorAll("tbody td")].map(/** *cell*'s text. */ cell => cell.textContent);
  assert.ok(cells.includes("5") && cells.includes("0.993"), "the table gives three figures");
});

test("a listing with no measures part yet hides Ranked and Wall time, and Per round's Reasoning tokens says so in one line", /** Fails if a listing stored before the measures part draws empty tiles or breaks Per round. */ async () => {
  const { root, charts } = await opened(listing().filter(/** Whether *part* is not the measures part. */ part => part.part !== "measures"));
  assert.deepEqual(TITLES.map(/** Whether *title*'s tile shows. */ title => !tile(root, title).hidden), [true, false, false, true]);
  assert.equal(perRound(root, charts).last.series[0].data.length, 10, "Per round still draws the leaderboard's cost");
  measure(root, "Reasoning tokens").click();
  assert.equal(tile(root, "Per round").querySelector(".noPairs").textContent, "No model has a reasoning tokens per round yet.");
});

test("a measure no group has yet says so in one line in place of the bars", /** Fails if an empty measure draws an empty chart or loses its notice. */ async () => {
  const { root } = await opened(listing(/** No cost on any group. */ () => ({ cost_per_round: null })));
  const perRoundTile = tile(root, "Per round");
  assert.equal(perRoundTile.querySelector(".noPairs").textContent, "No model has a cost per round yet.");
  assert.equal(perRoundTile.querySelector(".barFrame").hidden, true);
  measure(root, "Total tokens").click();
  assert.equal(perRoundTile.querySelector(".noPairs"), null, "the tokens measure has values, so its bars return");
  assert.equal(perRoundTile.querySelector(".barFrame").hidden, false);
});
