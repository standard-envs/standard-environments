import { Fragment, useId, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { useTaxonomyRegistry } from "@/data/custom-benchmarks-hooks";
import { overallScores, pairScores, ROW_GAP, rowFit, sectorPie, sectorSlices, type Built, type SectorAxis, type SectorPair, type View } from "./board-charts";
import { bad, fmt, meta, say, signed } from "./board-model";
import { chip, Swatch, Table } from "./board-ui";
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


/** The board's sector axes, or the *axes* a card narrows them to, and the one picked, with a switch when there are two or more. */
function useAxis(v: View, axes: Axis[] = v.m.d.sectors?.axes ?? []): [Axis | undefined, ReactNode] {
  const [picked, setPicked] = useState(axes[0]?.axis);
  const axis = axes.find((a) => a.axis === picked) ?? axes[0];
  const name = (a: string) => a.charAt(0).toUpperCase() + a.slice(1);
  const control = axes.length > 1 ? <div role="group" aria-label="Axis" className="flex gap-1">{axes.map((a) =>
    <button key={a.axis} type="button" aria-pressed={axis?.axis === a.axis} className={chip(axis?.axis === a.axis)} onClick={() => setPicked(a.axis)}>{name(a.axis)}</button>)}</div> : null;
  return [axis, control];
}

/** Why a board shows no sectors: too few of its tasks carry a domain, with the counts. */
export function SectorGate({ v }: { v: View }) {
  const g = v.m.d.sectors?.gate;
  if (!g) return <p className="text-sm text-muted">This board was stored before sectors; it is rebuilt with them.</p>;
  return <p className="text-sm">{say(v.m, `Sector figures need ${g.min_tasks} tasks with a domain and ${g.min_sectors} domains of ${g.thin} or more tasks; this board has ${g.labelled} of ${g.tasks} tasks labelled, in ${g.sectors} such domains.`)}</p>;
}

/** The ring of one axis, *size* px square, with its task total and the axis *control* in its hole and slice *lit* held
    highlighted; the built ring is kept while the board re-renders with the same data and size. */
function SectorRing({ v, axis, defs, lit, size, control }: { v: View; axis: SectorAxis; defs: Definitions; lit: number | null; size: number; control: ReactNode }) {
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
    {/* The hole passes hovers through to the ring; only the switch in it takes clicks. */}
    <div className="pointer-events-none absolute inset-0 flex flex-col items-center justify-center">
      <strong aria-hidden className="text-3xl font-semibold tabular-nums sm:text-4xl">{total}</strong><span aria-hidden className="text-sm text-muted">tasks</span>
      {control ? <div className="pointer-events-auto mt-3">{control}</div> : null}</div>
  </div>;
}

/** A pair's identity in the chips and the pick: its domain and capability terms. */
const pairKey = (p: { domain: string; capability: string }) => `${p.domain}|${p.capability}`;

/** The slice *pair* lights on *axis*: its domain's on Domain, its capability's on Capability, else none. */
function pairSlice(axis: Axis, pair: SectorPair | undefined): number | null {
  const term = axis.axis === "domain" || axis.axis === "capability" ? pair?.[axis.axis] : undefined;
  const at = axis.terms.findIndex((t) => t.key === term);
  return at >= 0 ? at : null;
}

/** The bars wrapper's class: fitted bars keep their width; a chart with no bars takes the free share beside the ring, or the
    stacked row's whole width. */
function barsWrapper(built: Built, beside: boolean): string {
  if (built.fit) return "max-w-full shrink-0";
  return beside ? "min-w-0 flex-1" : "w-full";
}

/** What the benchmark is made of: an All chip and a chip per domain and capability pair, then the chosen axis's ring, the picked
    pair's slice lit, beside each run group's mean reward overall or on that pair. *scope* is the card's All / Lineup switch. */
export function SectorMix({ v, scope, draw }: { v: View; scope: string; draw: (built: Built) => ReactNode }) {
  // Only on an axis with primaries do the slices sum to the board's tasks, so only those axes get a ring.
  const rings = (v.m.d.sectors?.axes ?? []).filter((a) => a.primaries && a.terms.length > 0);
  const [axis, control] = useAxis(v, rings);
  const defs = useDefinitions();
  const names = useDefinitions("label");
  const described = useId();
  const [picked, setPicked] = useState<string>();
  const cross = v.m.d.sectors?.cross ?? [];
  // Review finding (the pick carries to another board) is the board's rule, not this card's: a switch to a board whose
  // read is cached keeps every card mounted, so every card's metric, axis and All / Lineup pick carries the same way.
  // No pick, or a pick a rebuild dropped, is All. Review note (the fallback is silent): a dropped pick fell back to the
  // first pair before, just as silently; All is the owner's default view, and its chip's aria-pressed moves as any pick's.
  const pair = cross.find((p) => pairKey(p) === picked);
  const tasks = v.m.d.sectors?.gate.tasks;
  const row = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(0);
  // Measured before paint, so the row is laid out once at its real width.
  useLayoutEffect(() => {
    const el = row.current;
    if (!el) return;
    /** Take the row's width, which the card sets. */
    const measure = () => setWidth(el.clientWidth);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);
  const ringed = axis !== undefined;
  // Keyed on the view, whose lineup and colours the bars read, the pair and scope, and the row they are sized to.
  const built = useMemo(() => {
    if (!cross.length) return null;
    /** The bars' row fit at the measured width. */
    const fit = (n: number, chars: number[]) => rowFit(n, width, ringed, chars);
    return pair ? pairScores(v, pair, scope, fit) : overallScores(v, scope, fit);
  }, [v, cross.length, pair, scope, width, ringed]);
  const fit = built?.fit ?? rowFit(0, width, ringed);
  const labels = new Map((v.m.d.sectors?.axes ?? []).flatMap((a) => a.terms.map((t) => [`${a.axis}|${t.key}`, t.label] as const)));
  /** A term's label on *axis*: the board's, else the registry's (a pair outlives an axis under half the tasks carry), else its key. */
  const labelOf = (axis: string, term: string) => labels.get(`${axis}|${term}`) ?? names.get(`${axis}|${term}`) ?? term;
  /** Both terms' registry definitions, the chip's description: a button's children are presentational, so their titles are not. */
  const meaning = (p: SectorPair) => [defs.get(`domain|${p.domain}`), defs.get(`capability|${p.capability}`)].filter(Boolean).join(" ");
  return <div className="space-y-3">
    {/* Review finding (the chip row has no cap) does not hold: Code rule 12 allows no cap without a
        measured incident, none is recorded for pairs, and the row wraps rather than overflows. */}
    {cross.length ? <div role="group" aria-label="Domain and capability" className="flex flex-wrap gap-1">
      <button type="button" aria-pressed={!pair} aria-label={`All, ${tasks} tasks`} className={chip(!pair, true)} onClick={() => setPicked(undefined)}>
        All<span className="ml-1 text-muted">{tasks}</span></button>
      {cross.map((p, i) => <Fragment key={pairKey(p)}>
      <button type="button" aria-pressed={p === pair} aria-label={`${labelOf("domain", p.domain)} · ${labelOf("capability", p.capability)}, ${p.tasks} tasks`}
        aria-describedby={meaning(p) ? `${described}-${i}` : undefined} className={chip(p === pair, true)} onClick={() => setPicked(pairKey(p))}>
        <SectorName defs={defs} axis="domain" term={p.domain} label={labelOf("domain", p.domain)} /> · <SectorName
          defs={defs} axis="capability" term={p.capability} label={labelOf("capability", p.capability)} /><span className="ml-1 text-muted">{p.tasks}</span></button>
      {meaning(p) ? <span id={`${described}-${i}`} hidden>{meaning(p)}</span> : null}</Fragment>)}</div>
      : <p className="text-sm text-muted">No pair of a domain and a capability has five or more tasks on this board.</p>}
    {/* `rowFit` sizes the row: the bars last and as wide as they need, the ring centred in the space left of them. */}
    <div ref={row} data-sector-row className={`flex items-center ${fit.beside ? "flex-row" : "flex-col gap-4"}`} style={fit.beside ? { columnGap: ROW_GAP } : undefined}>
      {/* Beside a chart with no bars, which shares the row evenly, the ring's column still holds the whole ring. */}
      {axis ? <div className={`flex justify-center ${fit.beside ? "min-w-0 flex-1" : "w-full"}`} style={fit.beside ? { minWidth: fit.ring } : undefined}>
        <SectorRing v={v} axis={axis} defs={defs} lit={pairSlice(axis, pair)} size={fit.ring} control={control} /></div> : null}
      {built ? <div className={barsWrapper(built, fit.beside)} style={built.fit ? { width: fit.bars } : undefined}>{draw(built)}</div> : null}
    </div>
  </div>;
}

/** Each run group in each sector of one axis on one measure, with its task count, interval and strong or weak mark. */
export function SectorGrid({ v, metric }: { v: View; metric: string }) {
  const [axis, control] = useAxis(v);
  const defs = useDefinitions();
  if (!axis) return <SectorGate v={v} />;
  const { unit, direction } = meta(v.m, metric);
  const at = (id: string, term: string) => axis.cells.find((c) => c.config === id && c.term === term && c.key === metric);
  const mark = (id: string, term: string) => (metric === "reward" ? axis.marks.find((m) => m.config === id && m.term === term && m.mark) : undefined);
  const ids = v.m.order.filter((id) => axis.cells.some((c) => c.config === id && c.key === metric));
  return <div className="space-y-2">
    {control}
    <Table head={["Sector", ...ids.map((id) => <Swatch key={id} v={v} id={id} />)]}
      rows={axis.terms.map((t) => {
        const values = ids.map((id) => at(id, t.key)?.mean).filter((x): x is number => !bad(x));
        const best = direction === "higher" ? Math.max(...values) : direction === "lower" ? Math.min(...values) : null;
        return { key: t.key, muted: t.thin, cells: [<span key="t"><SectorName defs={defs} axis={axis.axis} term={t.key} label={t.label} /><span className="ml-1 text-xs text-muted">{t.tasks}{t.thin ? " · thin" : ""}</span></span>,
          ...ids.map((id) => { const c = at(id, t.key), m = mark(id, t.key);
            if (!c) return <span key={id}>–</span>;
            const title = `${c.n_tasks} task${c.n_tasks === 1 ? "" : "s"}${!bad(c.lo) ? `, 95% interval ${fmt(unit, c.lo)} to ${fmt(unit, c.hi)}` : ""}${m ? `; ${m.mark} against its other tasks, ${signed(m.diff)}, q = ${m.q.toFixed(3)}` : ""}`;
            return <span key={id} title={title} className={`${c.mean === best && values.length > 1 && !t.thin ? "font-semibold text-text" : ""}`}>
              {m ? <span className={m.mark === "strong" ? "text-ok" : "text-err"} aria-label={m.mark ?? undefined}>{m.mark === "strong" ? "▲ " : "▼ "}</span> : null}{fmt(unit, c.mean)}</span>; })] };
      })} />
    <p className="text-xs text-muted">{say(v.m, `Each value is the mean of a run group's task means over the sector's tasks it ran. ▲ and ▼ mark a sector where its reward differs from its own other tasks after a Benjamini-Hochberg correction (q < 0.10) over its sectors; thin sectors (under ${v.m.d.sectors!.gate.thin} tasks) are shown but never marked. Hover a value for its tasks and interval.`)}</p>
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
