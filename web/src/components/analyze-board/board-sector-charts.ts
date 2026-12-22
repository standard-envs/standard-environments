import { held, ranked, scopeIds, thinRow } from "./board-charts";
import { bad, coversHalf, fmt, meta } from "./board-model";
import type { Built, Fit, SectorAxis, View } from "./chart-primitives";

/** One term of a sector axis: its key, label, tasks and whether it is thin. */
export type SectorTerm = SectorAxis["terms"][number];

/** The hover line naming how many of *of* tasks a run group's figure of *metric* covers. */
const counted = (metric: string, n: number, of: number | undefined): [string, string] => [metric === "reward" ? "Scored tasks" : "Tasks measured", `${n} of ${of}`];

/** How many of *term*'s tasks run group *config* was scored on, its reward cell's count, which its other cells there are judged against. */
const scoredOn = (axis: SectorAxis, config: string, term: string) => axis.cells.find((c) => c.config === config && c.term === term && c.key === "reward")?.n_tasks ?? 0;
/** Whether *cell* covers at least half of the tasks its run group was scored on in that term, so its bar is drawn. */
export const cellCovers = (axis: SectorAxis, cell: SectorAxis["cells"][number]) => coversHalf(cell.n_tasks, scoredOn(axis, cell.config, cell.term));

/** *term*'s *metric* per run group in *scope* (the lineup or all) as upright bars sized by *fit*, from *axis*'s cells of that
    measure, leaving out a run group with no cell; a cell covers the term's tasks its group has a value on, given on hover. */
export function termScores(v: View, axis: SectorAxis, term: SectorTerm, metric: string, scope: string, fit: Fit): Built {
  const unit = meta(v.m, metric).unit;
  const rows = scopeIds(v, scope).flatMap((id) => {
    const cell = axis.cells.find((c) => c.config === id && c.term === term.key && c.key === metric);
    if (cell && !cellCovers(axis, cell)) return thinRow(id, cell.n_tasks, scoredOn(axis, id, term.key));
    // Like every `scopeIds` card, All names a run group with no value only when it is in the lineup (`ranked`'s `missing`).
    // Review finding (PR 4307, count hover tasks against the group's scored ones) does not hold: a reward bar's cell is that
    // count, so it would always read "4 of 4" and hide the sector tasks the bar leaves out; `cellCovers` applies the half rule.
    return cell ? [{ config: id, value: cell.value ?? cell.mean, extra: [counted(metric, cell.n_tasks, term.tasks),
      ...(bad(cell.lo) ? [] : [["95% interval", `${fmt(unit, held(cell.lo))} to ${fmt(unit, held(cell.hi))}`]])] as [string, string][] }] : [];
  });
  const built = ranked(v, rows, metric, { upright: fit });
  // A thin term's values print muted, as its chip does.
  const [bars] = (built.opt.series ?? []) as { label?: { color?: string } }[];
  if (term.thin && bars?.label) bars.label.color = v.T.muted;
  return built;
}

/** The All chip's bars: each run group's *metric* over the board in *scope*, by the registry's aggregate as a sector cell is,
    drawn as a term's bars are, with its tasks of the board's on hover. */
export function overallScores(v: View, metric: string, scope: string, fit: Fit): Built {
  // `gate` comes with every `sectors`, so `of` is a number; with no rows, `ranked` gives the "No values recorded"
  // notice a term with no scores shows.
  const of = v.m.d.sectors?.gate.tasks;
  // A board whose cells hold no `value` draws means on its terms, so All does too until the rebuild (STA-1224).
  const rebuilt = v.m.d.sectors?.axes.some((axis) => axis.cells.some((cell) => cell.value !== undefined));
  const rows = scopeIds(v, scope).flatMap((id) => {
    const r = v.m.row(metric, id);
    return r ? [{ config: id, value: rebuilt ? r.value : r.mean, extra: [counted(metric, r.n, of)] }] : thinRow(id, v.m.stored(metric, id)?.n, v.m.cfg[id].tasks);
  });
  return ranked(v, rows, metric, { upright: fit });
}
