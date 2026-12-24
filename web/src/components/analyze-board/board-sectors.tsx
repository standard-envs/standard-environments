import { Fragment, useCallback, useContext, useId, useMemo, useState, type KeyboardEvent, type ReactNode } from "react";
import { useTaxonomyRegistry } from "@/data/custom-benchmarks-hooks";
import { BarsRow, barsWrapper, useRowWidth } from "./board-bars";
import { typicalLabel } from "./board-charts";
import { cellCovers, foldedAxis, overallScores, termScores, type SectorTerm } from "./board-sector-charts";
import { bad, fmt, say, signed } from "./board-model";
import { chip, Table } from "./board-ui";
import { RING_NAMES, ROW_GAP, rowFit, scopedChart, sectorPie, sectorSlices, type Built, type Fit, type SectorAxis, type View } from "./chart-primitives";
import { type ChartHub, EChart } from "./echart";
import { LaterLine, LaterValues } from "./later-values";

type Axis = NonNullable<View["m"]["d"]["sectors"]>["axes"][number];
type Definitions = ReadonlyMap<string, string>;

/** Each registry term's *field* (its one-line definition, or its label) keyed `axis|key`, from the taxonomy endpoint; empty
    while it loads or if it fails. */
function useDefinitions(field: "definition" | "label" = "definition"): Definitions {
  const registry = useTaxonomyRegistry();
  return useMemo(() => new Map((registry.data?.axes ?? []).flatMap((a) => a.terms.map((t) => [`${a.axis}|${t.key}`, t[field]] as const))),
    [registry.data, field]);
}

/** A sector's name, with its registry definition on hover; every card that names a sector uses it. */
function SectorName({ defs, axis, term, label }: { defs: Definitions; axis: string; term: string; label: string }) {
  return <span title={defs.get(`${axis}|${term}`)}>{label}</span>;
}


/** The board's sector axes, or the *axes* a card narrows them to, and the one picked, with a switch when there are two or more;
    *onSwitch* runs when the switch picks another axis. */
function useAxis(v: View, axes: Axis[] = v.m.d.sectors?.axes ?? [], onSwitch?: () => void): [Axis | undefined, ReactNode] {
  const [picked, setPicked] = useState(axes[0]?.axis);
  const axis = axes.find((a) => a.axis === picked) ?? axes[0];
  const name = (a: string) => a.charAt(0).toUpperCase() + a.slice(1);
  /** Show axis *a*, telling the card when it is another one. */
  const pick = (a: string) => {
    if (a !== axis?.axis) onSwitch?.();
    setPicked(a);
  };
  const control = axes.length > 1 ? <div role="group" aria-label="Axis" className="flex gap-1">{axes.map((a) =>
    <button key={a.axis} type="button" aria-pressed={axis?.axis === a.axis} className={chip(axis?.axis === a.axis)} onClick={() => pick(a.axis)}>{name(a.axis)}</button>)}</div> : null;
  return [axis, control];
}

/** Why a board shows no sectors: too few of its tasks carry a domain, with the counts. */
export function SectorGate({ v }: { v: View }) {
  const g = v.m.d.sectors?.gate;
  if (!g) return <p className="text-sm text-muted">This board was stored before sectors; it is rebuilt with them.</p>;
  return <p className="text-sm">{say(v.m, `Sector figures need ${g.min_tasks} tasks with a domain and ${g.min_sectors} domains of ${g.thin} or more tasks; this board has ${g.labelled} of ${g.tasks} tasks labelled, in ${g.sectors} such domains.`)}</p>;
}

/** The ring of one axis, *size* px tall in a *width* px box, its task total in its hole and slice *lit* held highlighted;
    the built ring is kept while the board re-renders with the same data and sizes. */
function SectorRing({ v, axis, defs, lit, size, width }: { v: View; axis: SectorAxis; defs: Definitions; lit: number | null; size: number; width: number }) {
  // Keyed on what the ring reads: a lineup, pass-line or pair change makes a new view but leaves the ring as it was.
  const built = useMemo(() => sectorPie(v, axis, size, defs, width), [v.m, v.T, axis, size, defs, width]); // eslint-disable-line react-hooks/exhaustive-deps
  // The ring gets its own hub because its slices are sectors, not run groups; hovering one highlights nothing elsewhere.
  const hub = useMemo<ChartHub>(() => new Set(), []);
  const said = useId();
  // The slice whose hover card the arrow keys show, or null; a keyboard reads each slice as a pointer would.
  const [tip, setTip] = useState<number | null>(null);
  // Review finding (#1458, an axis mixing tasks with and without a primary) does not hold: of 183,092 catalog
  // tasks every domain and capability label has one primary and no environment label has one (2026-11-04).
  const total = axis.terms.reduce((s, t) => s + t.tasks, 0) + axis.unlabelled;
  const slices = sectorSlices(v, axis, defs);
  /** A slice in words for a screen reader: its name, tasks and share of the board's tasks. */
  const slice = (s: { name: string; tasks: number }) => `${s.name}: ${s.tasks} task${s.tasks === 1 ? "" : "s"}, ${fmt("percent", s.tasks / total)}.`;
  /** Step the hover card one slice on with ArrowRight or back with ArrowLeft, round from either end; only the ring's own keys. */
  const step = (e: KeyboardEvent<HTMLDivElement>) => {
    const by = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
    if (!by || e.target !== e.currentTarget || !slices.length) return;
    e.preventDefault();
    setTip((t) => ((t ?? (by > 0 ? -1 : 0)) + by + slices.length) % slices.length);
  };
  return <div role="group" aria-label={`Sectors by ${axis.axis}`} aria-describedby={said} tabIndex={0} onKeyDown={step}
    onBlur={(e) => { if (e.target === e.currentTarget) setTip(null); }}
    className="relative max-w-full shrink-0 rounded focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent" style={{ width }}>
    <EChart built={built} hub={hub} label={`What the benchmark is made of, by ${axis.axis}`} onPick={() => undefined}
      highlight={lit} tip={tip} labelOf={(key) => key} configOf={() => null} />
    {/* Every slice in words, the ring's description for a screen reader; hidden, so it widens nothing. */}
    <ul id={said} hidden>{slices.map((s) => <li key={s.key || "none"}>{`${slice(s)}${s.definition ? ` ${s.definition}` : ""}`}</li>)}</ul>
    {/* The slice the arrow keys reached, for a screen reader to announce once idle; visually hidden, so nothing on the page changes. */}
    <span aria-live="polite" className="sr-only">{tip === null || !slices[tip] ? "" : slice(slices[tip])}</span>
    {/* The hole passes hovers through to the ring; a total of four digits or more stays at the smaller size, to fit inside it. */}
    <div className="pointer-events-none absolute inset-0 flex flex-col items-center justify-center">
      <strong aria-hidden className={`text-3xl font-semibold tabular-nums ${total < 1000 ? "sm:text-4xl" : ""}`}>{total}</strong><span aria-hidden className="text-sm text-muted">tasks</span></div>
  </div>;
}

/** The axes the composition card offers: each with terms, a ring drawn only on one with primaries, whose slices sum to the
    board's tasks. */
export const mixAxes = (v: View) => (v.m.d.sectors?.axes ?? []).filter((a) => a.terms.length > 0);

/** The axis of *axes* shown and the term picked on it, none for All, with the switch and chips that pick them: an axis switch over
    an All chip and a chip per term scored on *metric*, whose terms come back too. */
function useSectorPick(v: View, axes: Axis[], metric: string, defs: Definitions): { axis?: Axis; term?: SectorTerm; scored: SectorTerm[]; picker: ReactNode } {
  // The pick is `axis|term`, or none for All; switching axis returns to All.
  const [picked, setPicked] = useState<string>();
  const [axis, control] = useAxis(v, axes, () => setPicked(undefined));
  const described = useId();
  // A term earns a chip once some run group has a bar of the measure to draw on it, most tasks first as `analyze_sectors` writes them.
  const scored = axis ? axis.terms.filter((t) => axis.cells.some((c) => c.term === t.key && c.key === metric && cellCovers(axis, c))) : [];
  // No pick, or one a rebuild dropped, is All, its chip pressed; a pick carries to a board whose read is cached, since
  // that switch keeps every card mounted, as every card's metric and All / Lineup pick do.
  const term = scored.find((t) => `${axis!.axis}|${t.key}` === picked);
  const tasks = v.m.d.sectors?.gate.tasks;
  return { axis, term, scored, picker: <>
    {control}
    {/* Review finding (the chip row has no cap) does not hold: Code rule 12 allows no cap without a
        measured incident, none is recorded for terms, and the row wraps rather than overflows. */}
    {axis && scored.length ? <div role="group" aria-label={axis.axis.charAt(0).toUpperCase() + axis.axis.slice(1)} className="flex flex-wrap gap-1">
      <button type="button" aria-pressed={!term} aria-label={`All, ${tasks} tasks`} className={chip(!term, { tight: true })} onClick={() => setPicked(undefined)}>
        All<span className="ml-1 text-muted">{tasks}</span></button>
      {scored.map((t, i) => {
        // The definition is the chip's description: a button's children are presentational, so their titles are not.
        const meaning = defs.get(`${axis.axis}|${t.key}`);
        return <Fragment key={t.key}>
          <button type="button" aria-pressed={t === term} aria-label={`${t.label}, ${t.tasks} tasks`} aria-describedby={meaning ? `${described}-${i}` : undefined}
            className={chip(t === term, { tight: true, muted: t.thin })} onClick={() => setPicked(`${axis.axis}|${t.key}`)}>
            <SectorName defs={defs} axis={axis.axis} term={t.key} label={t.label} /><span className="ml-1 text-muted">{t.tasks}</span></button>
          {meaning ? <span id={`${described}-${i}`} hidden>{meaning}</span> : null}</Fragment>;
      })}</div> : null}
  </> };
}

/** What the benchmark is made of: the sector chips over its ring, the picked term's slice lit, beside each run group's *metric*
    overall or on that term, in the card's All / Lineup *scope*. */
export function SectorMix({ v, scope, metric, draw }: { v: View; scope: string; metric: string; draw: (built: Built) => ReactNode }) {
  const defs = useDefinitions();
  const { axis, term, scored, picker } = useSectorPick(v, mixAxes(v), metric, defs);
  const [row, width] = useRowWidth();
  const ringed = !!axis?.primaries;
  // Keyed on the view, whose lineup and colours the bars read, the axis, measure, term and scope, and the row they are sized to.
  const built = useMemo(() => {
    // With no term scored, a ring stands alone; an axis with no ring still draws All.
    if (!axis || (ringed && !scored.length)) return null;
    /** The bars' row fit at the measured width. */
    const fit = (n: number, chars: number[]) => rowFit(n, width, { ringed, chars, spare: RING_NAMES });
    /** Keep the same axis and term when checking the other groups. */
    const scores = (rows: string) => term ? termScores(v, axis, term, metric, rows, fit) : overallScores(v, metric, rows, fit);
    return scopedChart(v, scores(scope), () => scores("all"));
  }, [v, axis, scored.length, term, metric, scope, width, ringed]);
  // A built chart with no fit is `ranked`'s notice in the bars' place; with nothing built the ring stands alone.
  const fit = built?.fit ?? rowFit(0, width, { ringed, notice: built !== null });
  // The ring's box: the row when stacked, else what the bars leave, or half beside a notice.
  const box = !fit.beside ? width : built && !built.fit ? Math.floor((width - ROW_GAP) / 2) : width - fit.bars - ROW_GAP;
  return <div className="space-y-3">
    {picker}
    {/* `rowFit` sizes the row: the bars last and as wide as they need, the ring centred in the space left of them. */}
    <div ref={row} data-sector-row className={`flex items-center ${fit.beside ? "flex-row" : "flex-col gap-4"}`} style={fit.beside ? { columnGap: ROW_GAP } : undefined}>
      {/* Beside a chart with no bars, which shares the row evenly, the ring's column still holds the whole ring. */}
      {axis && ringed ? <div className={`flex justify-center ${fit.beside ? "min-w-0 flex-1" : "w-full"}`} style={fit.beside ? { minWidth: fit.ring } : undefined}>
        <SectorRing v={v} axis={axis} defs={defs} lit={term ? axis.terms.indexOf(term) : null} size={fit.ring} width={box} /></div> : null}
      {built ? <div className={barsWrapper(built, fit.beside)} style={built.fit ? { width: fit.bars } : undefined}>{draw(built)}</div> : null}
    </div>
  </div>;
}

/** A ranking's bars: *build*'s over the whole board, or each run group's *metric* on the sector picked. A measure with no stored
    sector figures shows a loading line in the chips' place until the task values are in; a board with no sectors has neither. */
export function RankedBars({ v, scope, metric, build, draw }: { v: View; scope: string; metric: string; build: (fit: Fit) => Built; draw: (built: Built) => ReactNode }) {
  const { values } = useContext(LaterValues);
  // The build writes the same measures on every axis, so one cell of this measure means it is stored, and an axis without one has
  // no figure. A cell with no `value` was stored before cells held their aggregate (STA-1224), so its measure is worked out too.
  // Review finding (a measure on 2 of 36 tasks waits for values that give it no chips) does not hold: a card offers a measure
  // from half of some run group's tasks up, so at 2 or 17 of 36 it is listed as not offered and nothing here is drawn.
  const { axes, waits } = useMemo(() => {
    const own = mixAxes(v), stored = !own.length || own.some((axis) => axis.cells.some((c) => c.key === metric && c.value !== undefined));
    return { axes: stored || !values ? own : own.map((axis) => foldedAxis(values, axis, metric)), waits: !stored && !values };
  }, [v, values, metric]);
  const { axis, term, picker } = useSectorPick(v, axes, metric, useDefinitions());
  /** The picked term's bars, checking the same term under All when the lineup has none. */
  const onTerm = useCallback((fit: Fit) => {
    /** The term's bars for the *rows* scope. */
    const scores = (rows: string) => termScores(v, axis!, term!, metric, rows, fit, typicalLabel(v, metric));
    return scopedChart(v, scores(scope), () => scores("all"));
  }, [v, axis, term, metric, scope]);
  return <div className="space-y-3">
    {waits ? <LaterLine name="sector figures" /> : picker}
    <BarsRow build={term ? onTerm : build} draw={draw} />
  </div>;
}

/** The axes the marks card offers: each with a strong or weak mark. Marks stored before the shuffle test come from a bootstrap
    that marked chance too, so a board without `shuffled_marks` has none until it is rebuilt. */
// Review finding (a mark for a run group outside `order` would draw an empty table) does not hold: `analyze_stats` builds
// the marks from the same keys it writes as `configurations`, and `m.order` is all of them.
export const markedAxes = (v: View) => (v.m.d.shuffled_marks ? (v.m.d.sectors?.axes ?? []).filter((a) => a.marks.some((m) => m.mark)) : []);

/** Per run group, the sectors where its reward is above or below its own other tasks, past the correction. */
export function SectorMarks({ v }: { v: View }) {
  const [axis, control] = useAxis(v, markedAxes(v));
  const defs = useDefinitions();
  // The board offers this card only where some axis has a mark.
  if (!axis) return null;
  const label = new Map(axis.terms.map((t) => [t.key, t.label]));
  /** The listed sectors as names with their difference, comma-joined, or a dash when there are none. */
  const named = (marks: Axis["marks"]) => marks.length ? marks.map((m, i) => <Fragment key={m.term}>{i ? ", " : ""}<SectorName defs={defs}
    axis={axis.axis} term={m.term} label={label.get(m.term) ?? m.term} /> {signed(m.diff)}</Fragment>) : "–";
  const rows = v.m.order.flatMap((id) => {
    const mine = axis.marks.filter((m) => m.config === id);
    if (!mine.length) return [];
    const marked = mine.filter((m) => m.mark).sort((a, b) => b.diff - a.diff);
    return [{ key: id, cells: [v.m.label[id],
      named(marked.filter((m) => m.mark === "strong")), named(marked.filter((m) => m.mark === "weak")), mine[0].contrasts] }];
  });
  return <div className="space-y-2">{control}
    <Table head={[say(v.m, "Run group"), { words: "Strong" }, { words: "Weak" }, "Sectors tested"]} rows={rows} />
  </div>;
}

/** Each sector's leader on the tasks the compared run groups share, and the places a tested change of leader moved. */
export function SectorRanks({ v }: { v: View }) {
  const [axis, control] = useAxis(v);
  const defs = useDefinitions();
  if (!axis) return <SectorGate v={v} />;
  const label = new Map(axis.terms.map((t) => [t.key, t.label]));
  const name = (id: string) => v.m.label[id] ?? id;
  const ranks = [...axis.ranks].sort((a, b) => (a.tau ?? 1) - (b.tau ?? 1));
  if (!ranks.length) return <div className="space-y-2">{control}<p className="text-sm text-muted">{say(v.m, v.m.compared.length < 2
    ? "Needs two or more compared run groups." : "No sector has five or more tasks every compared run group ran.")}</p></div>;
  // `reversal` is the one place the build tests; a row stored before that test has no `leaders`, and its `reversal` was never tested.
  const moved = ranks.some((r) => r.leaders && r.reversal), tested = ranks.every((r) => r.leaders);
  // Review finding (an empty overall order prints "undefined leads", or a place of 0) does not hold: `_axis` in analyze_sectors.py
  // sorts `overall_order` and each `order` from the same compared groups, and writes a rank only for two or more of them.
  // Every group at the top overall mean leads, within the build's own tolerance for a tie: `_leaders` calls `math.isclose`, whose
  // default is a billionth of the larger value. `micro` is the mean the order sorts by.
  const best = Math.max(...axis.balanced.map((b) => b.micro ?? -Infinity));
  const tops = axis.overall_order.filter((id) => axis.balanced.some((b) => b.config === id && !bad(b.micro) && best - b.micro <= Math.max(1e-12, 1e-9 * best)));
  /** The groups a sector's tested change of leader moved, each with its place overall and there; every leader is first where it leads. */
  const places = (r: (typeof ranks)[number]) => (r.leaders && r.reversal ? [...r.leaders, ...tops].map((id) =>
    `${name(id)} ${tops.includes(id) ? 1 : axis.overall_order.indexOf(id) + 1} to ${r.leaders!.includes(id) ? 1 : r.order.indexOf(id) + 1}`).join(", ") : "");
  return <div className="space-y-2">{control}
    <p className="text-sm">{`${new Intl.ListFormat("en-GB").format(tops.map(name))} ${tops.length > 1 ? "lead" : "leads"} overall.${tested && !moved ? ` No sector has a leader ahead of ${tops.length > 1 ? "them" : "it"} by more than chance.` : ""}`}</p>
    <Table head={["Sector", "Shared tasks", { words: "Leader" }, ...(moved ? [{ words: "Place changes" }] : []), "Kendall τ with overall"]} rows={ranks.map((r) => ({ key: r.term,
      cells: [<SectorName key="n" defs={defs} axis={axis.axis} term={r.term} label={label.get(r.term) ?? r.term} />, r.shared, (r.leaders ?? r.order.slice(0, 1)).map(name).join(", "),
        ...(moved ? [places(r)] : []), bad(r.tau) ? "–" : r.tau.toFixed(2)] }))} />
  </div>;
}

/** Each run group's task-weighted score beside its sector-balanced one, which weighs every sector once. */
export function SectorBalanced({ v }: { v: View }) {
  const [axis, control] = useAxis(v);
  if (!axis) return <SectorGate v={v} />;
  const rows = [...axis.balanced].sort((a, b) => b.macro - a.macro);
  return <div className="space-y-2">{control}
    {rows.length ? <Table head={[say(v.m, "Run group"), "Task-weighted", "Sector-balanced", "Difference", "Sectors"]} rows={rows.map((b) => ({ key: b.config,
      cells: [v.m.label[b.config] ?? b.config, fmt("fraction", b.micro), fmt("fraction", b.macro), bad(b.micro) ? "–" : signed(b.macro - b.micro), b.sectors] }))} />
      : <p className="text-sm text-muted">{say(v.m, "Needs two or more compared run groups and sectors of five or more tasks they all ran.")}</p>}
  </div>;
}
