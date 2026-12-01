import { Fragment, useId, useMemo, useState, type KeyboardEvent, type ReactNode } from "react";
import { useTaxonomyRegistry } from "@/data/custom-benchmarks-hooks";
import { ROW_GAP, rowFit, type Built, type View } from "./board-charts";
import { barsWrapper, useRowWidth } from "./board-bars";
import { overallScores, sectorPie, sectorSlices, termScores, type SectorAxis } from "./board-sector-charts";
import { bad, fmt, say, signed } from "./board-model";
import { chip, Table } from "./board-ui";
import { type ChartHub, EChart } from "./echart";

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

/** The ring of one axis, *size* px square, with its task total in its hole and slice *lit* held highlighted; the built ring
    is kept while the board re-renders with the same data and size. */
function SectorRing({ v, axis, defs, lit, size }: { v: View; axis: SectorAxis; defs: Definitions; lit: number | null; size: number }) {
  // Keyed on what the ring reads: a lineup, pass-line or pair change makes a new view but leaves the ring as it was.
  const built = useMemo(() => sectorPie(v, axis, size, defs), [v.m, v.T, axis, size, defs]); // eslint-disable-line react-hooks/exhaustive-deps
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
    className="relative shrink-0 rounded focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent" style={{ width: size }}>
    <EChart built={built} hub={hub} label={`What the benchmark is made of, by ${axis.axis}`} onPick={() => undefined}
      highlight={lit} tip={tip} labelOf={(key) => key} configOf={() => null} />
    {/* Every slice in words, the ring's description for a screen reader; hidden, so it widens nothing. */}
    <ul id={said} hidden>{slices.map((s) => <li key={s.key || "none"}>{`${slice(s)}${s.definition ? ` ${s.definition}` : ""}`}</li>)}</ul>
    {/* The slice the arrow keys reached, for a screen reader to announce once idle; visually hidden, so nothing on the page changes. */}
    <span aria-live="polite" className="sr-only">{tip === null || !slices[tip] ? "" : slice(slices[tip])}</span>
    {/* The hole passes hovers through to the ring. */}
    <div className="pointer-events-none absolute inset-0 flex flex-col items-center justify-center">
      <strong aria-hidden className="text-3xl font-semibold tabular-nums sm:text-4xl">{total}</strong><span aria-hidden className="text-sm text-muted">tasks</span></div>
  </div>;
}

/** The axes the composition card offers: each with terms, a ring drawn only on one with primaries, whose slices sum to the
    board's tasks. */
export const mixAxes = (v: View) => (v.m.d.sectors?.axes ?? []).filter((a) => a.terms.length > 0);

/** What the benchmark is made of: an axis switch over an All chip and a chip per term of that axis scored on *metric*, then
    its ring, the picked term's slice lit, beside each run group's *metric* overall or on that term. *scope* is the card's
    All / Lineup switch. */
export function SectorMix({ v, scope, metric, draw }: { v: View; scope: string; metric: string; draw: (built: Built) => ReactNode }) {
  // The pick is `axis|term`, or none for All; switching axis returns to All.
  const [picked, setPicked] = useState<string>();
  const [axis, control] = useAxis(v, mixAxes(v), () => setPicked(undefined));
  const defs = useDefinitions();
  const described = useId();
  // A term earns a chip once some run group has a cell of the measure on it, most tasks first as `analyze_sectors` writes them.
  const scored = axis ? axis.terms.filter((t) => axis.cells.some((c) => c.term === t.key && c.key === metric)) : [];
  // No pick, or one a rebuild dropped, is All, its chip pressed; a pick carries to a board whose read is cached, since
  // that switch keeps every card mounted, as every card's metric and All / Lineup pick do.
  const term = scored.find((t) => `${axis!.axis}|${t.key}` === picked);
  const tasks = v.m.d.sectors?.gate.tasks;
  const [row, width] = useRowWidth();
  const ringed = !!axis?.primaries;
  // Keyed on the view, whose lineup and colours the bars read, the axis, measure, term and scope, and the row they are sized to.
  const built = useMemo(() => {
    // With no term scored, a ring stands alone; an axis with no ring still draws All.
    if (!axis || (ringed && !scored.length)) return null;
    /** The bars' row fit at the measured width. */
    const fit = (n: number, chars: number[]) => rowFit(n, width, { ringed, chars });
    return term ? termScores(v, axis, term, metric, scope, fit) : overallScores(v, metric, scope, fit);
  }, [v, axis, scored.length, term, metric, scope, width, ringed]);
  // A built chart with no fit is `ranked`'s notice in the bars' place; with nothing built the ring stands alone.
  const fit = built?.fit ?? rowFit(0, width, { ringed, notice: built !== null });
  return <div className="space-y-3">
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
    {/* `rowFit` sizes the row: the bars last and as wide as they need, the ring centred in the space left of them. */}
    <div ref={row} data-sector-row className={`flex items-center ${fit.beside ? "flex-row" : "flex-col gap-4"}`} style={fit.beside ? { columnGap: ROW_GAP } : undefined}>
      {/* Beside a chart with no bars, which shares the row evenly, the ring's column still holds the whole ring. */}
      {axis && ringed ? <div className={`flex justify-center ${fit.beside ? "min-w-0 flex-1" : "w-full"}`} style={fit.beside ? { minWidth: fit.ring } : undefined}>
        <SectorRing v={v} axis={axis} defs={defs} lit={term ? axis.terms.indexOf(term) : null} size={fit.ring} /></div> : null}
      {built ? <div className={barsWrapper(built, fit.beside)} style={built.fit ? { width: fit.bars } : undefined}>{draw(built)}</div> : null}
    </div>
  </div>;
}

/** Per run group, the sectors where its reward is above or below its own other tasks, past the correction. */
export function SectorMarks({ v }: { v: View }) {
  const [axis, control] = useAxis(v);
  const defs = useDefinitions();
  if (!axis) return <SectorGate v={v} />;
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
    {rows.length ? <Table head={[say(v.m, "Run group"), "Strong", "Weak", "Sectors tested"]} rows={rows} />
      : <p className="text-sm text-muted">{say(v.m, "No run group has a sector of five or more tasks with enough other tasks to compare.")}</p>}
    <p className="text-xs text-muted">{say(v.m, "The difference is the sector's mean reward less the run group's mean over its other tasks; a sector is listed only when that survives the correction over the sectors tested.")}</p>
  </div>;
}

/** Where the order of the compared run groups in a sector differs from their order overall. */
export function SectorRanks({ v }: { v: View }) {
  const [axis, control] = useAxis(v);
  const defs = useDefinitions();
  if (!axis) return <SectorGate v={v} />;
  const label = new Map(axis.terms.map((t) => [t.key, t.label]));
  const name = (id: string) => v.m.label[id] ?? id;
  return <div className="space-y-2">{control}
    <p className="text-sm">{say(v.m, `Overall: ${axis.overall_order.map(name).join(" > ")}.`)}</p>
    {axis.ranks.length ? <Table head={["Sector", "Shared tasks", "Order", "Kendall τ with overall", "Leader differs"]} rows={[...axis.ranks].sort((a, b) => (a.tau ?? 1) - (b.tau ?? 1)).map((r) => ({ key: r.term,
      cells: [<SectorName key="n" defs={defs} axis={axis.axis} term={r.term} label={label.get(r.term) ?? r.term} />, r.shared, r.order.map(name).join(" > "), bad(r.tau) ? "–" : r.tau.toFixed(2), r.reversal ? "yes" : ""] }))} />
      : <p className="text-sm text-muted">{say(v.m, "No sector has five or more tasks every compared run group ran.")}</p>}
    <p className="text-xs text-muted">{say(v.m, "Ordered on the tasks of the sector every compared run group ran, lowest agreement with the overall order first. The overall order is on the tasks every compared run group ran.")}</p>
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
    <p className="text-xs text-muted">{say(v.m, "The task-weighted score is the mean reward over the tasks every compared run group ran. The sector-balanced score is the mean over sectors (not thin, run by every compared run group) of each sector's mean reward, so a large sector counts once, as a small one does.")}</p>
  </div>;
}
