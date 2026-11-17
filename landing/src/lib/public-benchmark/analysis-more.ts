// The charts See more opens under the Analysis tile, loaded on its first opening: four tiles of the tile's bars, one bar per
// model group, each tile with a switch when it has more than one measure. Every value goes in as text or escaped markup.
import { watchFrame } from "../data-table.ts";
import {
  analysisLayout, barOption, fadeFrame, longestName, markFrame, modelTable, NAME_CHAR, namePen, ROW_UNMEASURED, slotsBeside, stillMotion, tokens,
  type BarRow, type ByTask, type ChartModule, type MoreView, type PublicAnalysis, type Tokens,
} from "./analysis.ts";
import { aboutInfo } from "./about.ts";
import { button, el, redraw } from "./dom.ts";
import { costText, formatDuration, sharedNames, taskLabel, wholeTokens, type LeaderboardRow, type PublicMeasureRow } from "./leaderboard.ts";

// Measured at 390px on 2026-11-15: "$229.25" (47px at 600 12px) outran the tile's 40px least slot into its neighbour's value.
/** Compact costs, counts and shares in three, two and one figures, most first; a bar prints the first that fits its slot. */
const FIGURES = [3, 2, 1].map(/** The formats with *figures* significant figures. */ figures => ({
  cost: new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", notation: "compact", maximumSignificantDigits: figures }),
  count: new Intl.NumberFormat("en-US", { notation: "compact", maximumSignificantDigits: figures }),
  share: new Intl.NumberFormat("en-US", { style: "percent", maximumSignificantDigits: figures }),
}));

/** The first of *labels* no wider than *room* px in the bars' value text (600 12px *font*), measured by *pen* or estimated
 *  at `NAME_CHAR` a character; the last when none fits. */
function fitted(labels: string[], room: number, pen: CanvasRenderingContext2D | null, font: string): string {
  if (pen) pen.font = `600 12px ${font}`;
  return labels.find(/** Whether *label* fits. */ label => (pen ? pen.measureText(label).width : label.length * NAME_CHAR) <= room) ?? labels.at(-1)!;
}

/** How each kind of figure prints: the labels a bar may print, most figures first, and its exact text for the hover card and table. */
const UNITS = {
  cost: {
    labels: /** *value* in three, two and one figures, then "<1¢" under a cent, which one figure still prints too wide. */ (value: number) =>
      [...FIGURES.map(/** *value* in *each*'s figures. */ each => each.cost.format(value)), ...(value > 0 && value < 0.01 ? ["<1¢"] : [])],
    exact: costText,
  },
  tokens: {
    labels: /** *value* in three, two and one figures. */ (value: number) => FIGURES.map(/** *value* in *each*'s figures. */ each => each.count.format(value)),
    exact: /** *value* as the leaderboard's exact token count. */ (value: number) => `${wholeTokens(value)} tokens`,
  },
  share: {
    labels: /** *value* as a percentage in three, two and one figures. */ (value: number) => FIGURES.map(/** *value* in *each*'s figures. */ each => each.share.format(value)),
    exact: /** *value* as a percentage to one place. */ (value: number) => `${(value * 100).toFixed(1)}%`,
  },
  time: {
    labels: /** *value* seconds as the app prints a duration. */ (value: number) => [formatDuration(value * 1000)],
    exact: /** *value* seconds as the app prints a duration. */ (value: number) => formatDuration(value * 1000),
  },
  score: {
    labels: /** *value* in three, two and one figures. */ (value: number) => FIGURES.map(/** *value* in *each*'s figures. */ each => each.count.format(value)),
    exact: /** *value* in three figures. */ (value: number) => FIGURES[0].count.format(value),
  },
} as const;

/** The rows See more reads: the leaderboard part's, the measures part's, and the last `bytask` part received. */
interface Sources { board: LeaderboardRow[]; measured: PublicMeasureRow[]; byTask: ByTask }
/** A model group as the tile colours it, with its figure for one measure, absent when none was recorded. */
type Figure = readonly [{ model: string; harness: string; reasoning: string }, number | null | undefined];

/** Each leaderboard row's figure in *field*. */
const board = (field: "cost_per_round" | "tokens_per_round" | "input_tokens_per_round" | "cached_tokens_per_round" | "output_tokens_per_round") =>
  /** The leaderboard rows' figures. */ (sources: Sources): Figure[] => sources.board.map(/** *row* with its figure. */ row => [row, row[field]]);
/** Each measures row's one-round total of usage key *key*. */
const round = (key: string) => /** The measures rows' round totals. */ (sources: Sources): Figure[] =>
  sources.measured.map(/** *row* with its round total. */ row => [row, row.rounds.find(/** Whether *each* is *key*. */ each => each.key === key)?.total]);
/** Each measures row's median over its task means of measure *key*. */
const median = (key: string) => /** The measures rows' medians. */ (sources: Sources): Figure[] =>
  sources.measured.map(/** *row* with its median. */ row => [row, row.measures.find(/** Whether *each* is *key*. */ each => each.key === key)?.median]);

/** One button of a tile's switch: its key, button, words, how it prints, what its hover card adds after the figure, how each
 *  group's figure is read (null while its part has not arrived), and whether the most comes first. */
interface Measure {
  key: string; button: string; words: string; unit: (typeof UNITS)[keyof typeof UNITS]; per: string;
  read: (sources: Sources) => Figure[] | null; most?: boolean;
}

/** Per round's measures, Cost first: the leaderboard's cost and token splits, then the measures part's reasoning tokens. */
const PER_ROUND: Measure[] = [
  { key: "cost_per_round", button: "Cost", words: "Cost per round", unit: UNITS.cost, per: " per round", read: board("cost_per_round") },
  ...([
    ["tokens_per_round", "Total tokens"], ["input_tokens_per_round", "Input tokens"],
    ["cached_tokens_per_round", "Cached tokens"], ["output_tokens_per_round", "Output tokens"],
  ] as const).map(/** The token measure read from *field*, its button reading *name*. */ ([field, name]): Measure => ({
    key: field, button: name, words: `${name} per round`, unit: UNITS.tokens, per: " per round", read: board(field),
  })),
  { key: "reasoning_tokens", button: "Reasoning tokens", words: "Reasoning tokens per round", unit: UNITS.tokens, per: " per round", read: round("reasoning_tokens") },
];

/** Ranked's measures in the app card's order, each the median of a group's task means per trial. */
const RANKED: Measure[] = [
  ...([
    ["input_tokens", "Input tokens"], ["output_tokens", "Output tokens"], ["cached_tokens", "Cached tokens"], ["reasoning_tokens", "Reasoning tokens"],
    ["cache_write_tokens", "Cache write tokens"], ["uncached_input_tokens", "Uncached input tokens"],
  ] as const).map(/** The token median of *key*, its button reading *name*. */ ([key, name]): Measure => ({
    key, button: name, words: `${name} per trial`, unit: UNITS.tokens, per: " per trial", read: median(key),
  })),
  ...([["thinking_share", "Thinking share"], ["cache_hit_rate", "Cache hit rate"]] as const).map(
    /** The share median of *key*, its button reading *name*. */ ([key, name]): Measure => ({ key, button: name, words: name, unit: UNITS.share, per: "", read: median(key) })),
  { key: "cost_usd", button: "Cost", words: "Cost per trial", unit: UNITS.cost, per: " per trial", read: median("cost_usd") },
];

/** Wall time per trial: the median of a group's task means in seconds. */
const WALL: Measure[] = [{ key: "wall_seconds", button: "Wall time", words: "Wall time per trial", unit: UNITS.time, per: " per trial", read: median("wall_seconds") }];

/** Score per $100: a group's mean score over its cost per round, per $100 so RandomBench's groups read 0.085 to 4.3, not
 *  0.00085 to 0.043; a group with no score, no cost or a $0 cost has none. */
const SCORE: Measure[] = [{
  key: "score_per_100", button: "Score per $100", words: "Score per $100", unit: UNITS.score, per: " per $100", most: true,
  read: /** Each row's mean score per $100 of a round. */ sources => sources.board.map(/** *row* with its score per $100. */ row =>
    [row, row.mean_score !== null && row.cost_per_round ? (row.mean_score / row.cost_per_round) * 100 : null]),
}];

/** A task's identity in a `bytask` part: its org and name. */
const taskKey = (task: { org: string; name: string }) => `${task.org}/${task.name}`;

/** By task's picker: a search box narrowing a select of the shown measure's tasks, the widest spread between groups first,
 *  opening on the first; `sync` asks for that measure's part through *ask* until it arrives. */
function taskPicker(doc: Document, ask: (measure: string) => void) {
  let picked: string | null = null;
  // Once a measure's part has arrived the tile stays, so a switch to a measure no group has cannot strand its buttons.
  let arrived = false;
  let again = () => {};
  const search = el(doc, "input", "taskSearch");
  search.type = "search";
  search.placeholder = "Find a task";
  search.setAttribute("aria-label", "Find a task");
  const select = el(doc, "select", "taskSelect");
  select.setAttribute("aria-label", "Task");
  select.addEventListener("change", /** Show the task picked. */ () => { picked = select.value; again(); });
  search.addEventListener("input", /** Narrow the tasks to the search. */ () => again());

  return {
    node: el(doc, "div", "taskPick", search, select),
    /** Whether any measure's part has arrived, after which the tile shows even for a measure no group has. */
    arrived: () => arrived,
    /** The picked task and the search, which a redraw compares. */
    scene: () => `${picked}|${search.value}`,
    /** List the tasks of *measure*'s part in *sources*, asking for the part while it has not arrived, and keep the pick when
     *  it is listed, else take the first; *redraw* runs when the visitor picks or searches. */
    sync(measure: string, sources: Sources, redraw: () => void): void {
      again = redraw;
      if (sources.byTask?.measure !== measure) return ask(measure);
      if (sources.byTask.part) arrived = true;
      const tasks = sources.byTask.part?.tasks ?? [];
      const shared = sharedNames(tasks);
      const query = search.value.trim().toLowerCase();
      const listed = tasks.flatMap(/** *task* with its spread, or none when no group has a mean on it. */ task => {
        const means = task.means.filter(/** Whether group *index* has a mean. */ (mean, index): mean is number => mean !== null && task.n[index] > 0);
        const label = taskLabel(task, shared);
        return means.length && label.toLowerCase().includes(query) ? [{ key: taskKey(task), label, spread: Math.max(...means) - Math.min(...means) }] : [];
      }).sort(/** The widest spread first, then the part's org-and-name order. */ (a, b) => b.spread - a.spread);
      // A search that lists nothing picks nothing, so no bars stay from a task it hides.
      if (!listed.some(/** Whether *task* is the pick. */ task => task.key === picked)) picked = listed[0]?.key ?? null;
      select.replaceChildren(...listed.map(/** *task* as an option. */ task => {
        const option = el(doc, "option", "", task.label);
        option.value = task.key;
        option.selected = task.key === picked;
        return option;
      }));
    },
    /** Each group's mean on the picked task in the `bytask` part of *measure*, joined to its measures row by group key. */
    read: (measure: string) => /** The groups' means on the picked task. */ (sources: Sources): Figure[] | null => {
      if (sources.byTask?.measure !== measure) return null;
      const task = sources.byTask.part?.tasks.find(/** Whether *each* is the pick. */ each => taskKey(each) === picked);
      if (!task) return [];
      const rows = new Map(sources.measured.map(/** *row* by its group key. */ row => [row.group, row]));
      return sources.byTask.part!.groups.flatMap(/** Group *key*'s mean, or none when it has no measures row. */ (key, index) => {
        const row = rows.get(key);
        return row ? [[row, task.n[index] > 0 ? task.means[index] : null] as const] : [];
      });
    },
  };
}

/** One tile of See more: its title and (i), for *about* or else the picked measure, a switch over *measures* when there
 *  is more than one, By task's *picker*, the bars and their table, drawn into the chart `start` makes. */
function barTile(doc: Document, title: string, measures: Measure[], pen: CanvasRenderingContext2D | null,
  { picker, about }: { picker?: ReturnType<typeof taskPicker>; about?: string } = {}) {
  let measure = measures[0];
  const info = aboutInfo(doc);
  const switches = el(doc, "div", "pairChips");
  switches.setAttribute("role", "group");
  switches.setAttribute("aria-label", `${title} measure`);
  const noBars = el(doc, "div", "");
  const barBox = el(doc, "div", "barChart");
  barBox.setAttribute("aria-hidden", "true");
  // The frame scrolls the bars sideways when the tile is narrower than their slots, so the page never does.
  const barFrame = el(doc, "div", "barFrame", barBox);
  const barTable = el(doc, "div", "srOnly");
  const column = el(doc, "div", "barColumn", noBars, fadeFrame(doc, barFrame), barTable);
  const node = el(doc, "div", "moreTile", el(doc, "h3", "", title, info.node), ...(measures.length > 1 ? [switches] : []), ...(picker ? [picker.node] : []), column);
  // The box gets a size before its chart starts, so ECharts never starts on a zero-height box.
  barBox.style.height = `${analysisLayout(ROW_UNMEASURED, 0, { alone: true }).height}px`;
  let chart: ReturnType<ChartModule["init"]> | null = null;

  /** *pick*'s groups with a figure, in its order, each as a bar in its tile colour; none while its part has not arrived. */
  function barRows(pick: Measure, sources: Sources, groups: PublicAnalysis["models"]): BarRow[] {
    const figures = pick.read(sources) ?? [];
    const slots = slotsBeside(groups, figures.map(/** *figure*'s group. */ ([group]) => group));
    return figures.flatMap(/** Group *index* as a bar, or none when it has no figure. */ ([group, value], index) =>
      value == null ? [] : [{ ...group, value, slot: slots.get(index)!, figures: `${pick.unit.exact(value)}${pick.per}` }])
      .sort(/** Fewest first, or the most for a measure where more is better. */ (a, b) => (pick.most ? b.value - a.value : a.value - b.value));
  }

  /** Draw the bars *bars* in tokens *t*, laid out as the tile lays out its own. */
  function paint(t: Tokens, bars: BarRow[]): void {
    const layout = analysisLayout(column.clientWidth || ROW_UNMEASURED, bars.length, { longest: longestName(bars, t.font, pen), alone: true });
    barBox.style.width = `${layout.barsWidth}px`;
    barBox.style.height = `${layout.height}px`;
    markFrame(barFrame);
    // A frame that scrolls takes keyboard focus so its arrows scroll it, and a focus stop needs a name.
    if (layout.scrolls) {
      barFrame.tabIndex = 0;
      barFrame.setAttribute("role", "group");
      barFrame.setAttribute("aria-label", `${measure.words} by model`);
    } else {
      for (const name of ["tabindex", "role", "aria-label"]) barFrame.removeAttribute(name);
    }
    chart!.resize();
    /** Bar *value* in as many figures as fit its slot. */
    const print = (value: number) => fitted([...measure.unit.labels(value)], layout.slot, pen, t.font);
    // As on the tile, a negative bar (a Score per $100 under a negative mean) leaves the axis to the chart, which holds 0.
    const axis = bars.every(/** Whether *bar* is 0 or more. */ bar => bar.value >= 0) ? { min: 0 } : {};
    chart!.setOption(barOption(bars, t, layout, { animate: !stillMotion(doc), print, axis }), true);
  }

  return {
    node,
    /** Start the tile's chart from *charts*. */
    start(charts: ChartModule) { chart = charts.init(barBox); },
    /** Stop the tile's chart, if it started. */
    stop() { chart?.dispose(); },
    /** The picked measure's key and By task's pick, which a redraw compares. */
    scene: () => `${measure.key}|${picker?.scene() ?? ""}`,
    /** Draw the switch, table and bars from *sources* in tokens *t*, calling *redraw* when a button picks; a tile none of
     *  whose measures has a figure hides, and one whose chart cannot draw shows its table instead. Returns whether it drew. */
    draw(t: Tokens, sources: Sources, groups: PublicAnalysis["models"], again: () => void): boolean {
      picker?.sync(measure.key, sources, again);
      node.hidden = picker ? !picker.arrived() : measures.every(/** Whether *each* has no figure at all. */ each => !barRows(each, sources, groups).length);
      if (node.hidden) return true;
      // The (i) is the app card's: a fixed key, or else the picked measure's.
      info.show(about ?? measure.key, about ? title : measure.button);
      redraw(switches, ...measures.map(/** The switch's chip for *each* measure, pressed when it is shown. */ each => {
        const chip = button(doc, "pairChip", each.button, /** Show *each* and redraw. */ () => { measure = each; again(); });
        chip.setAttribute("aria-pressed", String(each === measure));
        chip.dataset.focus = `${title}:${each.key}`;
        return chip;
      }));
      const bars = barRows(measure, sources, groups);
      // A measure no group has yet says so in one line, as the tile does for a pair no model has a score on.
      const arrived = measure.read(sources) !== null;
      noBars.replaceChildren(...(bars.length || !arrived ? [] : [el(doc, "p", "noPairs", `No model has a ${measure.words.toLowerCase()} yet.`)]));
      barTable.replaceChildren(modelTable(doc, `${measure.words} by model`, ["Model", measure.words],
        bars.map(/** *bar* with its exact value as its cell. */ bar => ({ ...bar, cells: [measure.unit.exact(bar.value)] }))));
      // The chart shows before `paint` measures it, since a hidden box has no size to take.
      barFrame.hidden = !bars.length;
      let failed = false;
      try {
        if (bars.length) paint(t, bars);
      } catch (error) {
        console.error("The Analysis section cannot draw its further charts", error);
        failed = true;
      }
      // As on the tile, a chart that cannot draw is hidden and the screen-reader table shows in its place.
      if (failed) barFrame.hidden = true;
      barTable.className = failed ? "scoreTable" : "srOnly";
      return !failed;
    },
  };
}

/** Draw See more's tiles into *host* with charts from *charts*: Per round, Ranked, Wall time per trial, Score per $100 and
 *  By task, each redrawn in place by `set` and `redraw`; By task asks for its measure's part through *ask*. */
export function mountMore(doc: Document, host: HTMLElement, charts: ChartModule, ask: (measure: string) => void = () => {}): MoreView {
  let sources: Sources = { board: [], measured: [], byTask: null };
  let groups: PublicAnalysis["models"] = [];
  let drawn: string | null = null;
  const pen = namePen(doc);
  const picker = taskPicker(doc, ask);
  // By task has Ranked's nine measures, each read for the picked task from its own `bytask` part.
  const byTask = RANKED.map(/** *each*, read from its `bytask` part. */ each => ({ ...each, read: picker.read(each.key) }));
  const tiles = [
    barTile(doc, "Per round", PER_ROUND, pen, { about: "round_total" }), barTile(doc, "Ranked", RANKED, pen),
    barTile(doc, "Wall time per trial", WALL, pen), barTile(doc, "Score per $100", SCORE, pen),
    barTile(doc, "By task", byTask, pen, { picker }),
  ];
  host.replaceChildren(...tiles.map(/** *tile*'s node. */ tile => tile.node));

  /** Draw every tile from the held rows; a tile that fails to draw leaves its table showing, and the next draw tries again. */
  function draw(): void {
    // A host that is closed, or under a hidden section, has no size to draw into; showing it again fires a resize.
    if (host.closest("[hidden]")) return;
    const t = tokens(host);
    // Opening fires `redraw` and a resize, and drawing resizes the host again; an unchanged scene is drawn only once.
    const scene = JSON.stringify([host.clientWidth, tiles.map(/** *tile*'s pick. */ tile => tile.scene()), t, sources, groups]);
    if (scene === drawn) return;
    const from = sources;
    const all = tiles.map(/** Whether *tile* drew. */ tile => tile.draw(t, sources, groups, draw));
    drawn = all.every(Boolean) ? scene : null;
    // A part held already is handed over while By task asks for it, which sets `sources`; the pass then drew from the old ones.
    // Review finding (#2007 follow-up, three passes and a flicker) does not hold: the passes run in one task, so nothing
    // paints between them; the redraw runs only on a synchronous hand-over, and `ask` only asks for the picked measure.
    if (sources !== from) draw();
  }

  const started: typeof tiles = [];
  try {
    for (const tile of tiles) {
      tile.start(charts);
      started.push(tile);
    }
  } catch (error) {
    for (const tile of started) tile.stop();
    throw error;
  }
  // A closed host reads 0 wide, but watchFrame observes it, so each opening lays the tiles out again at their width.
  watchFrame(draw, host);

  return {
    /** Take the leaderboard's rows, the measures part's rows, the tile's groups, whose colours they keep, and the last
     *  `bytask` part, and redraw. */
    set(next: LeaderboardRow[], tile: PublicAnalysis["models"], measured: PublicMeasureRow[] = [], byTask: ByTask = null): void {
      sources = { board: next, measured, byTask };
      groups = tile;
      draw();
    },
    /** Redraw every chart, as after a theme switch. */
    redraw: draw,
  };
}
