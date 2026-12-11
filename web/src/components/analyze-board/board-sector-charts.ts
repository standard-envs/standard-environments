import { ranked, scopeIds } from "./board-charts";
import { bad, fmt, meta } from "./board-model";
import type { Built, Fit, SectorAxis, View } from "./chart-primitives";

/** One term of a sector axis: its key, label, tasks and whether it is thin. */
export type SectorTerm = SectorAxis["terms"][number];

/** The hover line naming how many of *of* tasks a run group's figure of *metric* averages. */
const counted = (metric: string, n: number, of: number | undefined): [string, string] => [metric === "reward" ? "Scored tasks" : "Tasks measured", `${n} of ${of}`];

/** *term*'s *metric* per run group in *scope* (the lineup or all) as upright bars sized by *fit*, from *axis*'s cells of that
    measure, leaving out a run group with no cell; a cell averages the term's tasks its group has a value on, given on hover. */
export function termScores(v: View, axis: SectorAxis, term: SectorTerm, metric: string, scope: string, fit: Fit): Built {
  const unit = meta(v.m, metric).unit;
  const rows = scopeIds(v, scope).flatMap((id) => {
    const cell = axis.cells.find((c) => c.config === id && c.term === term.key && c.key === metric);
    // Like every `scopeIds` card, All names a run group with no value only when it is in the lineup (`ranked`'s `missing`).
    return cell ? [{ config: id, value: cell.mean, extra: [counted(metric, cell.n_tasks, term.tasks),
      ...(bad(cell.lo) ? [] : [["95% interval", `${fmt(unit, cell.lo)} to ${fmt(unit, cell.hi)}`]])] as [string, string][] }] : [];
  });
  const built = ranked(v, rows, metric, { upright: fit });
  // A thin term's values print muted, as its chip does.
  const [bars] = (built.opt.series ?? []) as { label?: { color?: string } }[];
  if (term.thin && bars?.label) bars.label.color = v.T.muted;
  return built;
}

/** The All chip's bars: each run group's *metric* over the board in *scope* as the mean of its task means, as a sector cell
    is, drawn as a term's bars are, with its tasks of the board's on hover. */
export function overallScores(v: View, metric: string, scope: string, fit: Fit): Built {
  // `gate` comes with every `sectors`, so `of` is a number; with no rows, `ranked` gives the "No values recorded"
  // notice a term with no scores shows.
  const of = v.m.d.sectors?.gate.tasks;
  // Review (local, STA-109), shown invalid: for every measure, All reads `mean`, not a median `value`, so its bars match
  // the term bars beside it (`analyze_sectors` averages task means); the guide says so, and a caption breaks UI rule 2.
  const rows = scopeIds(v, scope).flatMap((id) => {
    const r = v.m.row(metric, id);
    return r ? [{ config: id, value: r.mean, extra: [counted(metric, r.n, of)] }] : [];
  });
  return ranked(v, rows, metric, { upright: fit });
}
