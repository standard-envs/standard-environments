// The public Benchmarks page's Analysis tile: the All chip, the Domain / Capability switch and every term's chip.
import assert from "node:assert/strict";
import { test } from "node:test";
import { ROW, analysisPart, axisButton, chartOf, chip, chips, fixture, outlinedSlices, page, parts, pressedChip, rows, section, sectorAt, settle, termChips } from "./analysis-page.mjs";

/** The page's parts with a leaderboard of 330 tasks holding a row per analysis model, the stored row with *figures*(index)
 *  over it, and the analysis part *content*. */
function withBoard(figures = () => ({}), content = fixture("public-analysis-part.json")) {
  const stored = parts();
  const board = stored.find(/** Whether *part* is the leaderboard. */ part => part.part === "leaderboard").content;
  const [row] = board.rows;
  board.task_count = 330;
  board.rows = content.models.map(/** The stored row as *model*'s, ranked *index* + 1. */ (model, index) => ({
    ...row, rank: index + 1, model: model.model, harness: model.harness, reasoning: model.reasoning,
    mean_score: (50 + index) / 100, covered_tasks: 330 - index, task_count: 330, ...figures(index),
  }));
  return [...stored, analysisPart(content)];
}

test("All is the first chip and picked on load: it counts the benchmark's tasks and outlines no slice", async () => {
  const { root, view, charts } = page();
  view.setParts(withBoard(), true);
  await settle();
  assert.equal(chips(root)[0], "All 330");
  assert.equal(pressedChip(root), "All 330");
  assert.equal(termChips(root)[0].getAttribute("aria-label"), "All, 330 tasks");
  assert.deepEqual(outlinedSlices(charts), []);
});

test("All reads no count while the leaderboard has not arrived, and its count once it does", /** Fails if All counts 0 tasks before the rows land. */ async () => {
  const { root, view } = page();
  view.setParts([analysisPart()], false);
  await settle();
  assert.equal(chips(root)[0], "All");
  assert.equal(termChips(root)[0].getAttribute("aria-label"), "All");
  view.setParts(withBoard(), true);
  await settle();
  assert.equal(chips(root)[0], "All 330");
});

test("a leaderboard update the tile cannot draw hides the section and reports, as a part update does", /** Fails if the rows-only redraw throws out of setParts. */ async () => {
  const { root, view, charts } = page();
  const errors = [];
  const kept = console.error;
  console.error = (...args) => errors.push(args[0]);
  try {
    view.setParts(withBoard(), true);
    await settle();
    chartOf(charts, "bar").setOption = () => { throw new Error("draw failed"); };
    view.setParts(withBoard(/** A new score. */ () => ({ mean_score: 0.9 })), true);
  } finally {
    console.error = kept;
  }
  assert.deepEqual(errors, ["The Analysis section cannot draw this part"]);
  assert.equal(section(root).hidden, true);
});

test("All draws a bar per leaderboard group from the mean score the leaderboard prints, best first, in its tile colour, its covered tasks on hover", async () => {
  const content = fixture("public-analysis-part.json");
  const { root, view, charts } = page();
  view.setParts(withBoard(/** Row 3 has no mean score yet. */ index => (index === 3 ? { mean_score: null } : {}), content), true);
  await settle();
  const bar = chartOf(charts, "bar").last;
  const expected = content.models.map(/** *model* with its mean score. */ (model, index) => [model.model, (50 + index) / 100])
    .filter(/** Whether the row has a mean score. */ (_, index) => index !== 3).reverse();
  assert.deepEqual(bar.series[0].data.map(/** A bar's model and value. */ point => [point.model, point.value]), expected);
  assert.match(bar.tooltip.formatter({ data: bar.series[0].data[0] }), /Mean score 0\.59 · 321 of 330 tasks scored/);
  assert.deepEqual(rows(root, "Mean score by model")[0], ["claude-sonnet-5-5claude-code / 2.1.323 · high", "0.59", "321 of 330"]);
  const fills = new Map(bar.series[0].data.map(/** A bar's model and fill. */ point => [point.model, point.itemStyle.color]));
  chip(root, "Mathematics").click();
  // gemini-4-hydrogen, row 3, has no bar under All.
  const onTerm = chartOf(charts, "bar").last.series[0].data.filter(/** Whether *point* has a bar under All. */ point => point.model !== "gemini-4-hydrogen");
  assert.equal(onTerm.length, 9);
  for (const point of onTerm) assert.equal(fills.get(point.model), point.itemStyle.color, point.model);
});

test("a leaderboard update alone redraws All's bars", async () => {
  const { view, charts } = page();
  view.setParts(withBoard(), true);
  await settle();
  view.setParts(withBoard(/** Every row's mean score moved. */ index => ({ mean_score: (90 - index) / 100 })), true);
  assert.equal(chartOf(charts, "bar").last.series[0].data[0].value, 0.9);
});

test("All with no group scored yet says so in place of empty bars", async () => {
  const { root, view } = page();
  view.setParts(withBoard(/** No row has a mean score. */ () => ({ mean_score: null })), true);
  await settle();
  assert.equal(pressedChip(root), "All 330");
  assert.equal(section(root).querySelector(".barChart").hidden, true);
  assert.equal(section(root).querySelector(".noPairs").textContent, "No model has a score yet.");
});

/** Whether each switch button is pressed, by its name. */
const switchState = root => [...section(root).querySelectorAll(".axisSwitch .pairChip")].map(node => [node.textContent, node.getAttribute("aria-pressed")]);

test("the switch reads Domain then Capability and opens on Domain; Capability draws every term's chip, its ring and its table at All", async () => {
  const { root, view, charts } = page();
  view.setParts(withBoard(), true);
  await settle();
  assert.deepEqual(switchState(root), [["Domain", "true"], ["Capability", "false"]]);
  assert.ok([...section(root).querySelectorAll(".axisSwitch .pairChip")].every(node => node.type === "button"));
  assert.equal(section(root).querySelector(".axisSwitch").getAttribute("role"), "group");
  axisButton(root, "Capability").click();
  assert.deepEqual(switchState(root), [["Domain", "false"], ["Capability", "true"]]);
  const names = chips(root);
  assert.equal(names.length, 17, "All and the sixteen capabilities");
  assert.deepEqual(names.slice(0, 3), ["All 330", "Coding & Software Maintenance 85", "Analysis & Reasoning 67"]);
  assert.ok(names.includes("Memory & Context Management 4"), "a capability under five tasks keeps its chip");
  assert.equal(pressedChip(root), "All 330");
  assert.equal(section(root).querySelector(".pairChips:not(.axisSwitch)").getAttribute("aria-label"), "Capability");
  const ring = chartOf(charts, "pie").last.series[0].data;
  assert.deepEqual(ring.map(slice => slice.key), fixture("public-analysis-part.json").capabilities.map(sector => sector.key));
  assert.deepEqual(outlinedSlices(charts), []);
  const table = rows(root, "Tasks by capability");
  assert.equal(table.length, 16);
  assert.deepEqual(table[1], ["Analysis & ReasoningInfer, compare, diagnose, or solve through multi-step reasoning.", "67", "20%"]);
  assert.equal(section(root).querySelector("table[aria-label='Tasks by capability'] thead th").textContent, "Capability");
  assert.equal(section(root).querySelector(".pieTotal").textContent, "330labelled tasks");
});

test("picking a capability draws each group's mean on it, best first, and outlines its slice, whose card gives its definition", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  axisButton(root, "Capability").click();
  chip(root, "Analysis & Reasoning").click();
  assert.equal(pressedChip(root), "Analysis & Reasoning 67");
  const bar = chartOf(charts, "bar").last;
  assert.deepEqual(bar.series[0].data.slice(0, 2).map(point => [point.model, point.value]), [["gemini-4-argon", 0.7709], ["claude-opus-5-5", 0.7378]]);
  assert.match(bar.tooltip.formatter({ data: bar.series[0].data[0] }), /67 of 67 tasks scored/);
  assert.deepEqual(rows(root, "Mean score by model on Analysis & Reasoning")[0], ["gemini-4-argonantigravity-cli / 1.4.10 · high", "0.77", "67 of 67"]);
  assert.deepEqual(outlinedSlices(charts), ["analysis_reasoning"]);
  const pie = chartOf(charts, "pie").last;
  assert.equal(pie.tooltip.formatter({ data: pie.series[0].data[1] }),
    '<strong class="tipTitle">Analysis &amp; Reasoning</strong><span class="tipText">Infer, compare, diagnose, or solve through multi-step reasoning.</span><span class="tipFigures">67 tasks · 20%</span>');
  assert.equal(charts.made.length, 2);
});

test("switching axis returns the chips to All, and switching back does not bring the old pick", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  chip(root, "Mathematics").click();
  axisButton(root, "Capability").click();
  assert.equal(pressedChip(root), "All 2");
  assert.deepEqual(outlinedSlices(charts), []);
  chip(root, "Tool & API Use").click();
  axisButton(root, "Domain").click();
  assert.equal(pressedChip(root), "All 2");
  assert.deepEqual(outlinedSlices(charts), []);
  assert.equal(chartOf(charts, "pie").last.series[0].data.length, 12);
});

test("switching axis drops the pick even when the other axis has a term of the same key", async () => {
  const content = fixture("public-analysis-part.json");
  sectorAt(content, "capabilities", "analysis_reasoning").key = "mathematics";
  content.terms.capability.mathematics = content.terms.capability.analysis_reasoning;
  const { root, view } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  chip(root, "Mathematics").click();
  axisButton(root, "Capability").click();
  assert.equal(pressedChip(root), "All 2");
});

test("a part written before capabilities shows no switch and its domains alone", async () => {
  const content = fixture("public-analysis-part.json");
  delete content.capabilities;
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  assert.equal(section(root).querySelector(".axisSwitch").hidden, true);
  assert.equal(section(root).querySelectorAll(".axisSwitch button").length, 0);
  assert.equal(chips(root).length, 13);
  assert.equal(chartOf(charts, "pie").last.series[0].data.length, 12);
});

test("a reader on Capability whose part loses its capabilities is moved back to Domain", async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart()], true);
  await settle();
  axisButton(root, "Capability").click();
  const content = fixture("public-analysis-part.json");
  delete content.capabilities;
  view.setParts([...parts(), analysisPart(content)], true);
  assert.equal(chips(root)[1], "Software & Computing 57");
  assert.ok(rows(root, "Tasks by domain"));
  assert.equal(chartOf(charts, "pie").last.series[0].data.length, 12);
});

test("the tile gives All's no-score notice the bars' room", async () => {
  const unscored = withBoard(/** No row has a mean score. */ () => ({ mean_score: null }));
  // The ring keeps 28% of the 1254px row (351px) tall beside the notice, its box 120px wider for its names; the notice takes the rest.
  for (const [stored, columns, box] of [[unscored, "minmax(0, 1fr) 743px", "471px"]]) {
    const { root, view } = page();
    const row = () => section(root).querySelector(".analysisRow");
    view.setParts(stored, true);
    await settle();
    Object.defineProperty(row(), "clientWidth", { value: ROW[1440], configurable: true });
    view.setParts(structuredClone(stored), true);
    await settle();
    assert.equal(row().style.gridTemplateColumns, columns);
    assert.equal(section(root).querySelector(".pieFrame").style.width, box);
    assert.equal(section(root).querySelector(".pieFrame").style.height, "351px");
  }
});

/** The fixture with its five capabilities under five tasks thin, as the writer marks them, each model scoring 0.5 on them. */
const withThin = () => {
  const content = fixture("public-analysis-part.json");
  for (const sector of content.capabilities.filter(each => each.tasks < 5)) {
    sector.thin = true;
    sector.means = content.models.map(() => ({ mean: 0.5, scored: sector.tasks }));
  }
  return content;
};

test("every term of the axis is a chip, biggest first, all sixteen capabilities with the five thin ones muted", async () => {
  const { root, view } = page();
  view.setParts([...parts(), analysisPart(withThin())], true);
  await settle();
  axisButton(root, "Capability").click();
  const names = chips(root);
  assert.equal(names.length, 17);
  assert.deepEqual(names.slice(-5).map(name => name.replace(/ \d+$/, "")),
    ["Memory & Context Management", "Games & Simulation", "Safety & Robustness", "Scientific Experimentation", "Computer & GUI Use"]);
  assert.deepEqual(termChips(root).filter(node => node.classList.contains("thin")).map(node => node.textContent), names.slice(-5));
});

test("picking a thin term says how few tasks it has in place of its bars and their table, and the next term draws again", /** Fails if a sector of under five tasks draws scores. */ async () => {
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(withThin())], true);
  await settle();
  axisButton(root, "Capability").click();
  chip(root, "Games & Simulation").click();
  const drawn = chartOf(charts, "bar").options.length, frame = section(root).querySelector(".barFrame");
  assert.equal(section(root).querySelector(".noPairs").textContent, "Games & Simulation has 4 tasks, too few to compare models on.");
  assert.deepEqual([frame.hidden, section(root).querySelector("table[aria-label^='Mean score']")], [true, null]);
  chip(root, "Analysis & Reasoning").click();
  assert.deepEqual([frame.hidden, chartOf(charts, "bar").options.length > drawn, section(root).querySelector(".noPairs")], [false, true, null]);
});

test("a term only one model has a mean on shows its score as a figure with its scored tasks, its table kept for a screen reader", /** Fails if one bar still stands beside the ring, or the figure loses the group, score or count. */ async () => {
  const { root, view, charts } = page();
  const content = fixture("public-analysis-part.json"), [first] = content.capabilities;
  first.means = content.models.map(/** The third model's score alone. */ (_, index) => (index === 2 ? { mean: 0.5, scored: 3 } : null));
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  axisButton(root, "Capability").click();
  const drawn = chartOf(charts, "bar").options.length, name = content.terms.capability[first.key].label;
  chip(root, name).click();
  const figure = section(root).querySelector(".oneFigure"), { model, harness, reasoning } = content.models[2];
  assert.deepEqual([...figure.children].map(/** *line*'s text. */ line => line.textContent), ["0.50", model, `${harness} · ${reasoning}`, `Mean score · 3 of ${first.tasks} tasks scored`]);
  assert.deepEqual(rows(root, `Mean score by model on ${name}`), [[`${model}${harness} · ${reasoning}`, "0.50", `3 of ${first.tasks}`]]);
  assert.deepEqual([section(root).querySelector(".barFrame").hidden, chartOf(charts, "bar").options.length], [true, drawn]);
});

test("a term no model has a mean on still gets a chip, and picking it shows the tile's empty state", async () => {
  const content = fixture("public-analysis-part.json");
  // The build writes a mean per model on every term, thin ones too, and null where a model scored none of its tasks.
  // Its four tasks alone would give the thin term's reason, so it is not marked thin here.
  Object.assign(sectorAt(content, "capabilities", "games_simulation"), { thin: false, means: content.models.map(() => null) });
  const { root, view, charts } = page();
  view.setParts([...parts(), analysisPart(content)], true);
  await settle();
  axisButton(root, "Capability").click();
  assert.equal(chips(root).length, 17);
  chip(root, "Games & Simulation").click();
  assert.equal(pressedChip(root), "Games & Simulation 4");
  assert.match(section(root).textContent, /No model has a score yet\./);
});
