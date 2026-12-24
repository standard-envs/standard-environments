import { held, ranked, scopeIds, thinRow } from "./board-charts";
import { bad, barUnit, coversHalf, fmt, type Model } from "./board-model";
import { empty, type Built, type Fit, type SectorAxis, type View } from "./chart-primitives";

/** One term of a sector axis: its key, label, tasks and whether it is thin. */
export type SectorTerm = SectorAxis["terms"][number];

/** The hover line naming how many of *of* tasks a run group's figure of *metric* covers. */
const counted = (metric: string, n: number, of: number | undefined): [string, string] => [metric === "reward" ? "Scored tasks" : "Tasks measured", `${n} of ${of}`];

/** How many of *term*'s tasks run group *config* was scored on, its reward cell's count, which its other cells there are judged against. */
const scoredOn = (axis: SectorAxis, config: string, term: string) => axis.cells.find((c) => c.config === config && c.term === term && c.key === "reward")?.n_tasks ?? 0;
/** Whether *cell* covers at least half of the tasks its run group was scored on in that term, so its bar is drawn. */
export const cellCovers = (axis: SectorAxis, cell: SectorAxis["cells"][number]) => coversHalf(cell.n_tasks, scoredOn(axis, cell.config, cell.term));

/** The middle of *xs*, or the mean of the two middle ones, as the build's median is. */
function median(xs: number[]): number {
  const sorted = [...xs].sort((a, b) => a - b), half = sorted.length >> 1;
  return sorted.length % 2 ? sorted[half] : (sorted[half - 1] + sorted[half]) / 2;
}

/** *axis* with its cells of *metric* worked out from the task values of *full* as the build works out the ones it stores.
    A term gets none when a value its stored figures count is missing, as one hidden from the reader is. */
export function foldedAxis(full: Model, axis: SectorAxis, metric: string): SectorAxis {
  const cells = axis.cells.filter((c) => c.key !== metric);
  /** Run group *id*'s task means of *key* over *term*'s tasks. */
  const means = (key: string, id: string, term: SectorTerm) => term.task_keys.flatMap((task) => full.cell(key, id, task)?.mean ?? []);
  /** How many of the tasks run group *id*'s stored figure of *key* covers have no value here. */
  const lost = (key: string, id: string) => (full.stored(key, id)?.n ?? 0) - full.cells(key, id).length;
  // More of the measure gone than of reward is a loss no term's reward count would show.
  if (full.ids.some((id) => lost(metric, id) > lost("reward", id))) return { ...axis, cells };
  const middle = full.reg[metric]?.config_aggregate === "median";
  // Review finding (these cells lack the 95% interval a stored one shows) does not hold: the build writes `lo` and `hi` for
  // reward alone (`analyze_sectors.py`), which no ranking offers.
  // Review finding (this shows a two-task sector the API trimmed, when none of its tasks is graded) does not hold: with no graded
  // task `cellCovers` gives it no chip, and under five tasks `termScores` returns its notice before it reads a cell.
  return { ...axis, cells: [...cells, ...axis.terms.filter((term) => full.ids.every((id) => means("reward", id, term).length === scoredOn(axis, id, term.key)))
    .flatMap((term) => full.ids.flatMap((id) => {
      const xs = means(metric, id, term), mean = xs.reduce((sum, x) => sum + x, 0) / xs.length;
      return xs.length ? [{ config: id, term: term.key, key: metric, value: middle ? median(xs) : mean, mean, n_tasks: xs.length, sd: null }] : [];
    }))] };
}

/** *term*'s *metric* per run group in *scope* (the lineup or all) as upright bars sized by *fit*, from *axis*'s cells of that
    measure, leaving out a run group with no cell, or the reason a thin term has none; hover gives a cell's tasks and *label*. */
export function termScores(v: View, axis: SectorAxis, term: SectorTerm, metric: string, scope: string, fit: Fit, label?: string): Built {
  if (term.thin) return empty(v, `Only ${term.tasks} task${term.tasks === 1 ? "" : "s"}; a sector's scores need ${v.m.d.sectors!.gate.thin}`);
  const unit = barUnit(v.m, metric);
  const rows = scopeIds(v, scope).flatMap((id) => {
    const cell = axis.cells.find((c) => c.config === id && c.term === term.key && c.key === metric);
    if (cell && !cellCovers(axis, cell)) return thinRow(id, cell.n_tasks, scoredOn(axis, id, term.key));
    // Like every `scopeIds` card, All names a run group with no value only when it is in the lineup (`ranked`'s `missing`).
    // Review finding (PR 4307, count hover tasks against the group's scored ones) does not hold: a reward bar's cell is that
    // count, so it would always read "4 of 4" and hide the sector tasks the bar leaves out; `cellCovers` applies the half rule.
    return cell ? [{ config: id, value: cell.value ?? cell.mean, extra: [counted(metric, cell.n_tasks, term.tasks),
      ...(bad(cell.lo) ? [] : [["95% interval", `${fmt(unit, held(cell.lo))} to ${fmt(unit, held(cell.hi))}`]])] as [string, string][] }] : [];
  });
  return ranked(v, rows, metric, { unit, upright: fit, label });
}

/** Whether the board's sector cells hold the registry's aggregate; a board stored before they did draws means there until its
    rebuild (STA-1224). */
export const storesAggregates = (v: View) => !!v.m.d.sectors?.axes.some((axis) => axis.cells.some((cell) => cell.value !== undefined));

/** The All chip's bars: each run group's *metric* over the board in *scope*, by the registry's aggregate as a sector cell is,
    drawn as a term's bars are, with its tasks of the board's on hover. */
export function overallScores(v: View, metric: string, scope: string, fit: Fit): Built {
  // `gate` comes with every `sectors`, so `of` is a number; with no rows, `ranked` gives the "No values recorded"
  // notice a term with no scores shows.
  const of = v.m.d.sectors?.gate.tasks;
  // All draws means wherever the board's terms do.
  const rebuilt = storesAggregates(v);
  const rows = scopeIds(v, scope).flatMap((id) => {
    const r = v.m.row(metric, id);
    return r ? [{ config: id, value: rebuilt ? r.value : r.mean, extra: [counted(metric, r.n, of)] }] : thinRow(id, v.m.stored(metric, id)?.n, v.m.cfg[id].tasks);
  });
  return ranked(v, rows, metric, { unit: barUnit(v.m, metric), upright: fit });
}
