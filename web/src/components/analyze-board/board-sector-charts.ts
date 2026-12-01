import { base, empty, esc, ranked, scopeIds, tooltip, type Built, type Params, type RowFit, type View } from "./board-charts";
import { bad, fmt, meta } from "./board-model";
import { darkest, inkOn, isDark, SECTOR_HUES, SECTOR_SECOND_STEPS, SECTOR_STEP_ORDER } from "./board-theme";

/** One taxonomy axis of a board's sector section. */
export type SectorAxis = NonNullable<View["m"]["d"]["sectors"]>["axes"][number];
/** About the width in pixels of a share label such as "26%" at the ring's 11 px type; a slice's arc shorter than it hides its label. */
const RING_LABEL_PX = 28;
/** The ring's hole and outer edge as percentages of half its box; the labels sit midway between them. */
const RING_RADIUS = [56, 88] as const;

/** One slice of a sector ring: the sector, its primary tasks, its solid colour, and its registry definition. */
export interface SectorSlice { key: string; name: string; tasks: number; color: string; definition?: string }

/** Every sector of one axis as a ring slice in `axis.terms`' stored order (`analyze_sectors` writes most tasks first), then the
    unlabelled tasks in grey; each takes its registry definition from *definitions*, keyed `axis|key`, for the hover card. */
// The ring reads `axis.terms` unfiltered by the lineup, so its slices keep the stored most-tasks-first order.
export function sectorSlices(v: View, axis: SectorAxis, definitions?: ReadonlyMap<string, string>): SectorSlice[] {
  const theme = isDark(v.T) ? "dark" : "light";
  // Colour by place, not by sector: the hues pass only as neighbours in this order (palette checker, 2026-11-06), and the
  // second steps cover the 16 capabilities, the taxonomy's largest ring axis; a longer axis would repeat them by place.
  const colours = [...SECTOR_HUES[theme], ...SECTOR_STEP_ORDER.map((step) => SECTOR_SECOND_STEPS[theme][step])];
  return [
    ...axis.terms.map((t, i) => ({ key: t.key, name: t.label, tasks: t.tasks,
      color: colours[i % colours.length], definition: definitions?.get(`${axis.axis}|${t.key}`) })),
    ...(axis.unlabelled ? [{ key: "", name: "No label", tasks: axis.unlabelled, color: v.T.grey }] : []),
  ];
}

/** A ring of what one axis is made of, *size* pixels square: each sector a slice sized by its primary tasks, coloured by
    `sectorSlices` with its share on it, and a hover card naming the sector with its definition, tasks and share. */
export function sectorPie(v: View, axis: SectorAxis, size: number, definitions?: ReadonlyMap<string, string>): Built {
  const slices = sectorSlices(v, axis, definitions);
  const total = slices.reduce((sum, s) => sum + s.tasks, 0);
  if (!total) return empty(v, "No task on this axis carries a label.", size);
  /** *n* tasks as a percentage of the axis's tasks. */
  const share = (n: number) => fmt("percent", n / total);
  // Each share takes whichever of the text colour and the darker of the page and panel reads better on its slice, as
  // the landing ring does; the dark page is darker than its panel, the light page lighter.
  const data = slices.map((s) => ({ name: s.name, value: s.tasks, definition: s.definition, itemStyle: { color: s.color },
    label: { color: inkOn(s.color, [darkest([v.T.panel, v.T.bg]), v.T.ink], v.T.panel) } }));
  /** A slice's hover card: the sector, what it means, then its tasks and share. */
  const card = (p: Params) => {
    const d = p.data as (typeof data)[number];
    const meaning = d.definition ? `<div style="color:${v.T.muted};margin:-2px 0 6px">${esc(d.definition)}</div>` : "";
    return `<div style="font-weight:600;margin-bottom:6px">${esc(d.name)}</div>${meaning}` + ([["Tasks", String(d.value)], ["Share", share(d.value)]] as const).map(([k, x]) =>
      `<div style="display:flex;justify-content:space-between;gap:18px"><span style="color:${v.T.muted}">${esc(k)}</span><span style="font-family:${v.T.mono}">${esc(x)}</span></div>`).join("");
  };
  // The angle a label's width spans on the ring's middle circle; ECharts hides the label of any slice narrower than it.
  const middle = (size / 2) * (RING_RADIUS[0] + RING_RADIUS[1]) / 200;
  return { h: size, opt: { ...base(v), tooltip: tooltip(v, { formatter: card }),
    series: [{ type: "pie", radius: RING_RADIUS.map((r) => `${r}%`), center: ["50%", "50%"], startAngle: 90,
      minShowLabelAngle: (RING_LABEL_PX / middle) * (180 / Math.PI), labelLayout: { hideOverlap: true },
      label: { show: true, position: "inside", formatter: (p: { value: number }) => share(p.value), fontSize: 11, fontWeight: 600 },
      labelLine: { show: false }, itemStyle: { borderColor: v.T.panel, borderWidth: 2 }, emphasis: { scale: true, scaleSize: 6 }, data }] } };
}

/** One term of a sector axis: its key, label, tasks and whether it is thin. */
export type SectorTerm = SectorAxis["terms"][number];

/** The hover line naming how many of *of* tasks a run group's figure of *metric* averages. */
const counted = (metric: string, n: number, of: number | undefined): [string, string] => [metric === "reward" ? "Scored tasks" : "Tasks measured", `${n} of ${of}`];

/** *term*'s *metric* per run group in *scope* (the lineup or all) as upright bars sized by *fit*, from *axis*'s cells of that
    measure, leaving out a run group with no cell; a cell averages the term's tasks its group has a value on, given on hover. */
export function termScores(v: View, axis: SectorAxis, term: SectorTerm, metric: string, scope: string, fit: (n: number, chars: number[]) => RowFit): Built {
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
export function overallScores(v: View, metric: string, scope: string, fit: (n: number, chars: number[]) => RowFit): Built {
  // `gate` comes with every `sectors`, so `of` is a number; with no rows, `ranked` gives the "No values recorded"
  // notice a term with no scores shows.
  const of = v.m.d.sectors?.gate.tasks;
  // Review (local, STA-109), shown invalid: for every measure, All reads `mean`, not a median `value`, so its bars match
  // the term bars beside it (`analyze_sectors` averages task means); the guide says so, and a caption breaks UI rule 3.
  const rows = scopeIds(v, scope).flatMap((id) => {
    const r = v.m.row(metric, id);
    return r ? [{ config: id, value: r.mean, extra: [counted(metric, r.n, of)] }] : [];
  });
  return ranked(v, rows, metric, { upright: fit });
}
