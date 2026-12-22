// The charts See more opens under the Analysis tile, loaded on its first opening: four tiles of the tile's bars, one bar per
// model group, each tile with a switch when it has more than one measure. Every value goes in as text or escaped markup.
import { watchFrame } from "../data-table.ts";
import {
  analysisLayout, barOption, fadeFrame, longestName, markFrame, modelTable, NAME_CHAR, namePen, oneFigure, ROW_UNMEASURED, rowKey, slotsBeside, stillMotion, tokens,
  type BarRow, type ByTasks, type ChartModule, type MoreTerm, type MoreView, type PublicAnalysis, type Tokens,
} from "./analysis.ts";
import { aboutInfo } from "./about.ts";
import { button, el, redraw } from "./dom.ts";
import { costText, formatDuration, sharedNames, taskLabel, wholeTokens, type LeaderboardRow, type PublicByTaskPart, type PublicMeasureRow } from "./leaderboard.ts";

// Measured at 390px on 2026-11-15: "$229.25" (47px at 600 12px) outran the tile's least slot, then 40px, into its neighbour's value.
/** Compact costs and counts in three, two and one figures, most first; a bar prints the first that fits its slot. */
const FIGURES = [3, 2, 1].map(/** The formats with *figures* significant figures. */ figures => ({
  cost: new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", notation: "compact", maximumSignificantDigits: figures }),
  count: new Intl.NumberFormat("en-US", { notation: "compact", maximumSignificantDigits: figures }),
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
  time: {
    labels: /** *value* seconds as the app prints a duration. */ (value: number) => [formatDuration(value * 1000)],
    exact: /** *value* seconds as the app prints a duration. */ (value: number) => formatDuration(value * 1000),
  },
  score: {
    labels: /** *value* in three, two and one figures. */ (value: number) => FIGURES.map(/** *value* in *each*'s figures. */ each => each.count.format(value)),
    exact: /** *value* in three figures. */ (value: number) => FIGURES[0].count.format(value),
  },
} as const;

/** The rows See more reads: the leaderboard part's, the measures part's, the `bytask` parts received, the tile's groups, and
 *  the term picked in the tile (null for All, which reads the stored figures). */
interface Sources { board: LeaderboardRow[]; measured: PublicMeasureRow[]; byTasks: ByTasks; groups: PublicAnalysis["models"]; term: MoreTerm | null }
/** A model group as the tile colours it, with its figure for one measure, absent when none was recorded. */
type Figure = readonly [{ model: string; harness: string; reasoning: string }, number | null | undefined];

/** For each of *rows*, the one of *others* with its identity, undefined for none; rows of one identity take theirs in order. */
function beside<Other extends Figure[0]>(rows: Figure[0][], others: Other[]): (Other | undefined)[] {
  // Only `measures` carries a group key, so groups of one identity, as two providers of one model have, pair in order, as `slotsBeside` colours them.
  const left = new Map<string, Other[]>();
  for (const other of others) left.set(rowKey(other), [...(left.get(rowKey(other)) ?? []), other]);
  return rows.map(/** *row*'s match. */ row => left.get(rowKey(row))?.shift());
}
/** `beside` for a count, undefined too where either list repeats the identity: a run holds the `measures` and `analysis` parts while the
 *  leaderboard is rebuilt (`held` in public_benchmarks.py), so two such groups can swap places and take each other's count. */
function countsBeside<Other extends Figure[0]>(rows: Figure[0][], others: Other[]): (Other | undefined)[] {
  const repeated = new Set([rows, others].flatMap(/** The identities *list* repeats. */ list =>
    list.map(rowKey).filter(/** Whether *key* came earlier. */ (key, index, keys) => keys.indexOf(key) < index)));
  return beside(rows, others).map(/** *match*, unless its identity repeats. */ (match, index) => (repeated.has(rowKey(rows[index])) ? undefined : match));
}
/** Whether *n* is at least half of the *of* tasks a group was scored on, none of 0, as the app's `coversHalf` asks; any *n* does while *of* is
 *  unknown. On 2026-12-22 (STA-1218) RandomBench drew five groups' reasoning tokens from 57 to 62 of their 362 tasks. */
const coversHalf = (n: number, of: number | undefined): boolean => (of === undefined ? n > 0 : of > 0 && 2 * n >= of);
/** Each leaderboard row's figure in *field*, none where its measures row counts usage key *key* on too few of the group's scored tasks; a row
 *  with no sure count keeps its figure. */
const board = (field: "cost_per_round" | "tokens_per_round" | "input_tokens_per_round" | "cached_tokens_per_round" | "output_tokens_per_round", key: string) =>
  /** The leaderboard rows' figures. */ (sources: Sources): Figure[] => {
    const counted = countsBeside(sources.board, sources.measured);
    return sources.board.map(/** *row* with its figure. */ (row, index) => {
      const stored = counted[index]?.rounds.find(/** Whether *each* is *key*. */ each => each.key === key);
      return [row, !stored || coversHalf(stored.tasks, counted[index]!.scored) ? row[field] : null];
    });
  };
/** Each measures row's one-round total of usage key *key*, none where it sums too few of the group's scored tasks. */
const round = (key: string) => /** The measures rows' round totals. */ (sources: Sources): Figure[] =>
  sources.measured.map(/** *row* with its round total. */ row => {
    const stored = row.rounds.find(/** Whether *each* is *key*. */ each => each.key === key);
    return [row, stored && coversHalf(stored.tasks, row.scored) ? stored.total : null];
  });
/** Each measures row's median over its task means of measure *key*, none where too few of the group's scored tasks recorded it. */
const median = (key: string) => /** The measures rows' medians. */ (sources: Sources): Figure[] =>
  sources.measured.map(/** *row* with its median. */ row => {
    const stored = row.measures.find(/** Whether *each* is *key*. */ each => each.key === key);
    return [row, stored && coversHalf(stored.tasks, row.scored) ? stored.median : null];
  });

/** One button of a tile's switch: its key, button, words, how it prints, its hover card's addition, how each group's figure
 *  is read (null while a part is pending), the `bytask` measures a term reads, and whether the most comes first. */
interface Measure {
  key: string; button: string; words: string; unit: (typeof UNITS)[keyof typeof UNITS]; per: string;
  read: (sources: Sources) => Figure[] | null; parts: string[]; most?: boolean;
}

/** A task's identity in a `bytask` part: its org and name. */
const taskKey = (task: { org: string; name: string }) => `${task.org}/${task.name}`;

/** Each measures row's task means of the `bytask` measure *key* on the picked term, by group key and then task; null while
 *  *key*'s part has not arrived. A task counts for a group only with a trial on it, as the stored figures count it. */
function termMeans(sources: Sources, key: string): Map<string, Map<string, number>> | null {
  const part = sources.byTasks[key];
  if (part === undefined) return null;
  const wanted = new Set(sources.term!.tasks);
  const means = new Map<string, Map<string, number>>();
  for (const group of part?.groups ?? []) means.set(group, new Map());
  for (const task of part?.tasks ?? []) {
    if (!wanted.has(taskKey(task))) continue;
    // Review finding (a mean with `n` 0) does not hold: a cell is a `GROUP BY` row, so `n` is at least 1, and `_by_task`
    // writes a null mean exactly where it writes `n` 0, so a non-null mean always has a trial behind it.
    // Review finding (a `means` longer than `groups`) does not hold: `_by_task` sets both from one list, `zip(keys,
    // published, strict=True)`, so a chunk's `means` and `groups` have one length, and every chunk of a pass shares its groups.
    task.means.forEach(/** Keep group *index*'s mean on *task*, null where it has no trial. */ (mean, index) => {
      if (mean !== null) means.get(part!.groups[index])!.set(taskKey(task), mean);
    });
  }
  return means;
}

/** Each measures row's mean on the picked term and the tasks it was scored on there, from the tile: no mean for a group with none, and
 *  an undefined count for one the tile does not hold or lists twice. */
function termScores(sources: Sources): { mean: number | undefined; scored: number | undefined }[] {
  const tile = sources.groups.map(/** *group* with its mean and count. */ (group, index) => ({ ...group, score: sources.term!.means[index] }));
  const counts = countsBeside(sources.measured, tile);
  return beside(sources.measured, tile).map(/** *match*'s mean beside its count. */ (match, index) => {
    const counted = counts[index];
    return { mean: match?.score?.mean, scored: counted && (counted.score?.scored ?? 0) };
  });
}

/** The middle of *numbers*, or its two middle ones averaged; NaN for none. */
function middle(numbers: Iterable<number>): number {
  const sorted = [...numbers].sort(/** Least first. */ (a, b) => a - b);
  const half = sorted.length >> 1;
  return sorted.length % 2 ? sorted[half] : (sorted[half - 1] + sorted[half]) / 2;
}

/** How a term folds one group's task means, one map per measure read, into a figure; null when they cover too few of its *scored* tasks there. */
type Fold = (means: Map<string, number>[], scored: number | undefined) => number | null;
/** The three folds the worker's All figures take over every task: a round's usage sums its task means, a per-trial figure is
 *  their median (`percentile_cont(0.5)`), and total tokens add input and output on each task that has both. */
const FOLDS: Record<"sum" | "median" | "total", Fold> = {
  sum: /** The task means added. */ ([means], scored) => (coversHalf(means.size, scored) ? [...means.values()].reduce(/** Add *mean*. */ (sum, mean) => sum + mean, 0) : null),
  median: /** The middle task mean, or the two middle ones averaged. */ ([means], scored) => (coversHalf(means.size, scored) ? middle(means.values()) : null),
  // Review finding (PR 3412, a task with one of input and output understates the total) does not hold: All's `usage_totals` adds only
  // the tasks with both, as this does, and no production trial records one without the other (analyze_stats.py, 2026-11-02).
  total: /** Input plus output on the tasks with both. */ ([given, made], scored) => {
    const both = [...given].filter(/** Whether *task* has an output mean too. */ ([task]) => made.has(task));
    return coversHalf(both.length, scored) ? both.reduce(/** Add *task*'s input and output. */ (sum, [task, mean]) => sum + mean + made.get(task)!, 0) : null;
  },
};

/** A measure's reading: *stored* while All is pressed, else *fold* over each measures row's task means on the picked term
 *  of the `bytask` measures *parts*, null until every part has arrived. */
const reading = (stored: (sources: Sources) => Figure[], parts: string[], fold: Fold) => ({
  parts,
  read: /** The figures *sources* hold: the stored ones, or the picked term's. */ (sources: Sources): Figure[] | null => {
    if (!sources.term) return stored(sources);
    const means = parts.map(/** *part*'s task means on the term. */ part => termMeans(sources, part));
    if (means.some(/** Whether *each* has not arrived. */ each => each === null)) return null;
    const scores = termScores(sources);
    return sources.measured.map(/** *row* with its folded figure. */ (row, index): Figure =>
      [row, fold(means.map(/** *each*'s task means for *row*. */ each => each!.get(row.group) ?? new Map()), scores[index].scored)]);
  },
});

/** Per round's measures, Cost first: the leaderboard's cost and token splits, then the measures part's reasoning tokens. */
const PER_ROUND: Measure[] = [
  { key: "cost_per_round", button: "Cost", words: "Cost per round", unit: UNITS.cost, per: " per round", ...reading(board("cost_per_round", "cost_usd"), ["cost_usd"], FOLDS.sum) },
  ...([
    ["tokens_per_round", "Total tokens", "total_tokens", ["input_tokens", "output_tokens"], FOLDS.total], ["input_tokens_per_round", "Input tokens", "input_tokens", ["input_tokens"], FOLDS.sum],
    ["cached_tokens_per_round", "Cached tokens", "cached_tokens", ["cached_tokens"], FOLDS.sum], ["output_tokens_per_round", "Output tokens", "output_tokens", ["output_tokens"], FOLDS.sum],
  ] as const).map(/** The token measure read from *field* and counted under *counted*, its button reading *name*, its term figure *fold*ing *parts*. */ ([field, name, counted, parts, fold]): Measure => ({
    key: field, button: name, words: `${name} per round`, unit: UNITS.tokens, per: " per round", ...reading(board(field, counted), [...parts], fold),
  })),
  { key: "reasoning_tokens", button: "Reasoning tokens", words: "Reasoning tokens per round", unit: UNITS.tokens, per: " per round",
    ...reading(round("reasoning_tokens"), ["reasoning_tokens"], FOLDS.sum) },
];

/** Ranked's measures in the app card's order, each the median of a group's task means per trial. */
const RANKED: Measure[] = [
  ...([
    ["input_tokens", "Input tokens"], ["output_tokens", "Output tokens"], ["cached_tokens", "Cached tokens"], ["reasoning_tokens", "Reasoning tokens"],
  ] as const).map(/** The token median of *key*, its button reading *name*. */ ([key, name]): Measure => ({
    key, button: name, words: `${name} per trial`, unit: UNITS.tokens, per: " per trial", ...reading(median(key), [key], FOLDS.median),
  })),
  { key: "cost_usd", button: "Cost", words: "Cost per trial", unit: UNITS.cost, per: " per trial", ...reading(median("cost_usd"), ["cost_usd"], FOLDS.median) },
];

/** Median wall time per trial: the median of a group's task means in seconds. */
const WALL: Measure[] = [{
  key: "wall_seconds", button: "Wall time", words: "Median wall time per trial", unit: UNITS.time, per: " per trial", ...reading(median("wall_seconds"), ["wall_seconds"], FOLDS.median),
}];

/** Score per $100: a group's mean score over its cost per round, per $100 so RandomBench's groups read 0.085 to 4.3, not
 *  0.00085 to 0.043; a group with no score, no cost or a $0 cost has none. A picked term takes its mean from the Analysis bars. */
const SCORE: Measure[] = [{
  key: "score_per_100", button: "Score per $100", words: "Score per $100", unit: UNITS.score, per: " per $100", most: true, parts: ["cost_usd"],
  read: /** Each row's mean score per $100 of a round: the stored figures, or the picked term's mean over its cost. */ sources => {
    if (!sources.term) {
      const spent = board("cost_per_round", "cost_usd")(sources);
      return sources.board.map(/** *row* with its score per $100. */ (row, index): Figure => {
        const cost = spent[index][1];
        return [row, row.mean_score !== null && cost ? (row.mean_score / cost) * 100 : null];
      });
    }
    const costs = termMeans(sources, "cost_usd");
    if (!costs) return null;
    const scores = termScores(sources);
    return sources.measured.map(/** *row* with the term's mean score per $100 of its cost. */ (row, index): Figure => {
      const { mean, scored } = scores[index];
      // Review finding (a score and a cost over different tasks) does not hold: All divides `mean_score` by `cost_per_round` the same way,
      // so a term that scored or costed a different set of tasks would stop matching All when it covers every task.
      const spent = FOLDS.sum([costs.get(row.group) ?? new Map()], scored);
      return [row, mean !== undefined && spent ? (mean / spent) * 100 : null];
    });
  },
}];

// Review finding (groups with no measures row still count here) does not hold: `public_benchmarks.py` writes a `bytask` part's groups
// from the same list as the `measures` rows, and a public page has no lineup to narrow them.
/** How far *mean* is from its group's own median *own*, as a share of their sizes: 0 when equal, 1 when one of them is 0. */
const apart = (mean: number, own: number) => (mean === own ? 0 : Math.abs(mean - own) / (Math.abs(mean) + Math.abs(own)));

/** The key of the task By task opens on, as the app's: of *tasks* the most groups have a mean on, the one where those means lie
 *  closest to each group's own median over *tasks*, relative to size (`apart`). */
function typicalTask(tasks: PublicByTaskPart["tasks"]): string | undefined {
  /** Group *index*'s mean on *task*, null with no trial there. */
  const at = (task: PublicByTaskPart["tasks"][number], index: number) => (task.n[index] > 0 ? task.means[index] : null);
  const middles = (tasks[0]?.means ?? []).map(/** Group *index*'s median. */ (_, index) =>
    middle(tasks.map(/** Its mean on *task*. */ task => at(task, index)).filter(/** Whether it has one. */ (mean): mean is number => mean !== null)));
  const near = tasks.map(/** *task* with its groups and their distance from their medians. */ task => {
    const gaps = middles.flatMap(/** Group *index*'s distance, or none with no mean. */ (own, index) => { const mean = at(task, index); return mean === null ? [] : [apart(mean, own)]; });
    return { key: taskKey(task), groups: gaps.length, off: gaps.reduce(/** Add *gap*. */ (sum, gap) => sum + gap, 0) };
  });
  return near.sort(/** Most groups first, then the nearest, then the part's order. */ (a, b) => b.groups - a.groups || a.off - b.off)[0]?.key;
}

/** By task's picker: a search box narrowing a select of the shown measure's tasks, the widest spread between groups first, opening
 *  on the typical one or a search's first match; `sync` asks for that measure's part through *ask* until it arrives. */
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
     *  it is listed, else take a search's first match or the typical task; *redraw* runs when the visitor picks or searches. */
    sync(measure: string, sources: Sources, redraw: () => void): void {
      again = redraw;
      const part = sources.byTasks[measure];
      if (part === undefined) return ask(measure);
      if (part) arrived = true;
      const every = part?.tasks ?? [];
      const shared = sharedNames(every);
      // A picked term narrows the list to its tasks; names keep their org by the whole part, so a pick moves no label.
      const wanted = sources.term && new Set(sources.term.tasks);
      const tasks = wanted ? every.filter(/** Whether the term counts *task*. */ task => wanted.has(taskKey(task))) : every;
      const query = search.value.trim().toLowerCase();
      const listed = tasks.flatMap(/** *task* with its spread, or none when no group has a mean on it. */ task => {
        const means = task.means.filter(/** Whether group *index* has a mean. */ (mean, index): mean is number => mean !== null && task.n[index] > 0);
        const label = taskLabel(task, shared);
        return means.length && label.toLowerCase().includes(query) ? [{ key: taskKey(task), label, spread: Math.max(...means) - Math.min(...means) }] : [];
      }).sort(/** The widest spread first, then the part's org-and-name order. */ (a, b) => b.spread - a.spread);
      // A search that lists nothing picks nothing, so no bars stay from a task it hides.
      if (!listed.some(/** Whether *task* is the pick. */ task => task.key === picked)) picked = (listed.length && !query ? typicalTask(tasks) : listed[0]?.key) ?? null;
      select.replaceChildren(...listed.map(/** *task* as an option. */ task => {
        const option = el(doc, "option", "", task.label);
        option.value = task.key;
        option.selected = task.key === picked;
        return option;
      }));
    },
    /** Each group's mean on the picked task in the `bytask` part of *measure*, joined to its measures row by group key. */
    read: (measure: string) => /** The groups' means on the picked task. */ (sources: Sources): Figure[] | null => {
      const part = sources.byTasks[measure];
      if (part === undefined) return null;
      const task = part?.tasks.find(/** Whether *each* is the pick. */ each => taskKey(each) === picked);
      if (!task) return [];
      const rows = new Map(sources.measured.map(/** *row* by its group key. */ row => [row.group, row]));
      return part!.groups.flatMap(/** Group *key*'s mean, or none when it has no measures row. */ (key, index) => {
        const row = rows.get(key);
        return row ? [[row, task.n[index] > 0 ? task.means[index] : null] as const] : [];
      });
    },
  };
}

/** One tile of See more: its title and (i), for *about* or else the picked measure, a switch over *measures*, By task's
 *  *picker*, the bars and their table in the chart `start` makes; a picked term has it ask through *ask* for its parts. */
function barTile(doc: Document, title: string, measures: Measure[], pen: CanvasRenderingContext2D | null,
  { picker, about, ask = () => {} }: { picker?: ReturnType<typeof taskPicker>; about?: string; ask?: (measure: string) => void } = {}) {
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
  // The measure whose bars are on screen: a picked term's pending parts leave them in place, but a switch to another measure does not.
  let shown: Measure | null = null;

  /** *pick*'s groups with a figure, in its order, each as a bar in its tile colour; none while its part has not arrived. */
  function barRows(pick: Measure, sources: Sources): BarRow[] {
    const figures = pick.read(sources) ?? [];
    const slots = slotsBeside(sources.groups, figures.map(/** *figure*'s group. */ ([group]) => group));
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
    /** Draw the switch, table and bars, or one group's figure, from *held* in tokens *t*, calling *again* when a button picks; a tile none
     *  of whose measures has a figure hides, and one whose chart cannot draw shows its table instead. Returns whether it drew. */
    draw(t: Tokens, held: Sources, again: () => void): boolean {
      // A thin term has no figures of its own, so All's decide which tiles show, and each says why it draws none.
      const few = picker ? undefined : held.term?.few;
      const sources = few ? { ...held, term: null } : held;
      picker?.sync(measure.key, sources, again);
      /** Whether *each* has arrived with no figure. */
      const bare = (each: Measure): boolean => each.read(sources) !== null && !barRows(each, sources).length;
      // Under a picked term the shown measure's parts come one by one; the bars drawn for that measure stay until they arrive, so a pick never collapses the tile.
      // Once it arrives with no figure the tile's other measures are asked for too, so the tile hides only when each of its own has none.
      const pending = /** Whether *part* has not arrived. */ (part: string): boolean => sources.byTasks[part] === undefined;
      const waiting = sources.term && !picker ? measure.parts.filter(pending) : [];
      const others = sources.term && !picker && bare(measure) ? measures.flatMap(/** *each*'s parts. */ each => each.parts).filter(pending) : [];
      // Review findings (no part arrives on a listing with no `measures`; ask re-enters draw) do not hold: Analysis terms postdate the
      // `measures` part and one `if items` pass writes both, and a re-entered draw gives the same bars, no delay measured.
      new Set([...waiting, ...others]).forEach(ask);
      node.hidden = picker ? !picker.arrived() : measures.every(bare);
      if (node.hidden) return true;
      // The (i) is the app card's: a fixed key, or else the picked measure's.
      info.show(about ?? measure.key, about ? title : measure.button);
      redraw(switches, ...measures.map(/** The switch's chip for *each* measure, pressed when it is shown. */ each => {
        const chip = button(doc, "pairChip", each.button, /** Show *each* and redraw. */ () => { measure = each; again(); });
        chip.setAttribute("aria-pressed", String(each === measure));
        chip.dataset.focus = `${title}:${each.key}`;
        return chip;
      }));
      if (waiting.length && shown === measure) return true;
      const bars = few ? [] : barRows(measure, sources);
      // A measure no group has yet says so in one line, as the tile does for a pair no model has a score on.
      const arrived = measure.read(sources) !== null;
      noBars.replaceChildren(...(bars.length === 1 ? [oneFigure(doc, t, bars[0], measure.unit.exact(bars[0].value), measure.per.trim())]
        : bars.length || !(few || arrived) ? [] : [el(doc, "p", "noPairs", few ?? `No model has a ${measure.words.toLowerCase()} yet.`)]));
      barTable.replaceChildren(modelTable(doc, `${measure.words} by model`, ["Model", measure.words],
        bars.map(/** *bar* with its exact value as its cell. */ bar => ({ ...bar, cells: [measure.unit.exact(bar.value)] }))));
      // The chart shows before `paint` measures it, since a hidden box has no size to take.
      barFrame.hidden = bars.length < 2;
      // Set before `paint`, so a chart that fails leaves `shown` on the measure whose table now stands in its place.
      shown = bars.length ? measure : null;
      let failed = false;
      try {
        if (bars.length > 1) paint(t, bars);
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

/** Draw See more's tiles into *host* with charts from *charts*: Per round, Ranked, Median wall time per trial, Score per $100 and
 *  By task, each redrawn in place by `set` and `redraw`; By task asks for its measure's part through *ask*. */
export function mountMore(doc: Document, host: HTMLElement, charts: ChartModule, ask: (measure: string) => void = () => {}): MoreView {
  let sources: Sources = { board: [], measured: [], byTasks: {}, groups: [], term: null };
  let drawn: string | null = null;
  const pen = namePen(doc);
  const picker = taskPicker(doc, ask);
  // By task has Ranked's five measures, each read for the picked task from its own `bytask` part.
  const byTask = RANKED.map(/** *each*, read from its `bytask` part. */ each => ({ ...each, read: picker.read(each.key) }));
  const tiles = [
    barTile(doc, "Per round", PER_ROUND, pen, { about: "round_total", ask }), barTile(doc, "Ranked", RANKED, pen, { ask }),
    barTile(doc, "Median wall time per trial", WALL, pen, { ask }), barTile(doc, "Score per $100", SCORE, pen, { ask }),
    barTile(doc, "By task", byTask, pen, { picker }),
  ];
  host.replaceChildren(...tiles.map(/** *tile*'s node. */ tile => tile.node));

  /** Draw every tile from the held rows; a tile that fails to draw leaves its table showing, and the next draw tries again. */
  function draw(): void {
    // A host that is closed, or under a hidden section, has no size to draw into; showing it again fires a resize.
    if (host.closest("[hidden]")) return;
    const t = tokens(host);
    // Opening fires `redraw` and a resize, and drawing resizes the host again; an unchanged scene is drawn only once.
    // Review finding (the scene holds every `bytask` part) does not hold: measured on 2026-12-03, six parts of 635 KB, four
    // times RandomBench's, stringify in 1.36 ms a draw, and one part in 0.28 ms.
    const scene = JSON.stringify([host.clientWidth, tiles.map(/** *tile*'s pick. */ tile => tile.scene()), t, sources]);
    if (scene === drawn) return;
    const from = sources;
    const all = tiles.map(/** Whether *tile* drew. */ tile => tile.draw(t, sources, draw));
    drawn = all.every(Boolean) ? scene : null;
    // A part held already is handed over while a tile asks for it, which sets `sources`; the pass then drew from the old ones.
    // Review finding (#2007 follow-up, three passes and a flicker; STA-334, a repaint per tile) does not hold: the passes run
    // in one task, so nothing paints between them, and the redraw runs only on a synchronous hand-over of a shown measure's parts.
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
    /** Take the leaderboard's rows, the measures part's rows, the tile's groups, whose colours they keep, the `bytask` parts
     *  received and the term picked, and redraw. */
    set(next: LeaderboardRow[], tile: PublicAnalysis["models"], measured: PublicMeasureRow[] = [], byTasks: ByTasks = {}, term: MoreTerm | null = null): void {
      sources = { board: next, measured, byTasks, groups: tile, term };
      draw();
    },
    /** Redraw every chart, as after a theme switch. */
    redraw: draw,
  };
}
