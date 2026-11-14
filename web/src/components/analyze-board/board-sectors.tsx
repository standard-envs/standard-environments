import { Fragment, useId, useMemo, useState, type ReactNode } from "react";
import { useTaxonomyRegistry } from "@/data/custom-benchmarks-hooks";
import { pairScores, sectorPie, sectorSlices, type Built, type SectorAxis, type SectorPair, type View } from "./board-charts";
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


/** The board's sector axes, and the one picked, with a switch between them when there are two or more. */
function useAxis(v: View): [Axis | undefined, ReactNode] {
  const axes = v.m.d.sectors?.axes ?? [];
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

/** The pie's legend: every slice's swatch, name and share, wrapping under the chart at any card width. */
function PieLegend({ v, axis, definitions }: { v: View; axis: SectorAxis; definitions: Definitions }) {
  const slices = sectorSlices(v, axis, definitions);
  const total = slices.reduce((sum, s) => sum + s.tasks, 0);
  return <ul aria-label="Sectors in the pie" className="flex flex-wrap justify-center gap-x-4 gap-y-1 text-xs">{slices.map((s) =>
    <li key={s.key || s.name} title={s.definition} className="inline-flex items-center gap-1.5">
      <i aria-hidden className="inline-block size-2.5 rounded-sm" style={{ backgroundColor: s.color,
        backgroundImage: s.stripe ? `repeating-linear-gradient(45deg, transparent 0 3px, ${s.stripe} 3px 5px)` : undefined }} />
      {s.name}<span className="font-mono text-muted">{fmt("percent", s.tasks / total)}</span></li>)}</ul>;
}

/** The pie and its legend for one axis; the built chart is kept while the board re-renders with the same data. */
function SectorPie({ v, axis, definitions }: { v: View; axis: SectorAxis; definitions: Definitions }) {
  // Keyed on what the pie reads: a lineup or pass-line change makes a new view but leaves the pie as it was.
  const built = useMemo(() => sectorPie(v, axis, definitions), [v.m, v.T, axis, definitions]); // eslint-disable-line react-hooks/exhaustive-deps
  // The pie gets its own hub because its slices are sectors, not run groups; hovering one highlights nothing elsewhere.
  const hub = useMemo<ChartHub>(() => new Set(), []);
  return <><EChart built={built} hub={hub} label={`What the benchmark is made of, by ${axis.axis}`} onPick={() => undefined} labelOf={(key) => key} configOf={() => null} />
    <PieLegend v={v} axis={axis} definitions={definitions} /></>;
}

/** What the benchmark is made of on one axis: tasks per sector, as a table or a pie. */
export function SectorMix({ v }: { v: View }) {
  const [axis, control] = useAxis(v);
  const [pie, setPie] = useState(false);
  const defs = useDefinitions();
  if (!axis) return <SectorGate v={v} />;
  // Review finding (#1458, an axis mixing tasks with and without a primary) does not hold: of 183,092 catalog
  // tasks every domain and capability label has one primary and no environment label has one (2026-11-04).
  const total = axis.terms.reduce((s, t) => s + t.tasks, 0) + axis.unlabelled;
  // Bars scale to the largest sector, so a 3% sector still reads as a bar beside a 38% one.
  const widest = Math.max(1, ...axis.terms.map((t) => t.tasks));
  // Only on an axis with primaries do the slices sum to the board's tasks; elsewhere a task counts in several sectors.
  const showPie = pie && axis.primaries;
  return <div className="space-y-2">
    <div className="flex flex-wrap items-center gap-2">{control}
      {axis.primaries ? <button type="button" aria-pressed={pie} className={chip(pie)} onClick={() => setPie(!pie)}>Pie chart</button> : null}</div>
    <p className="text-sm text-muted">{axis.primaries ? "Each task counts once, in its primary sector, so the shares sum to the board's tasks." : "No task has a primary on this axis, so a task counts in each sector it carries."}
      {axis.unlabelled ? ` ${axis.unlabelled} tasks carry no label and ${showPie ? "form the grey \"No label\" slice" : "are left out of every sector figure"}.` : ""}</p>
    {showPie
      ? <SectorPie v={v} axis={axis} definitions={defs} />
      : <Table head={["Sector", "Tasks", "Share"]}
        rows={axis.terms.map((t) => ({ key: t.key, muted: t.thin,
          cells: [<span key="n"><SectorName defs={defs} axis={axis.axis} term={t.key} label={t.label} />{t.thin ? <span className="ml-1 text-xs text-muted">thin</span> : null}</span>, t.tasks,
            <span key="s" className="inline-flex items-center gap-2"><i className="inline-block h-2 rounded-sm bg-accent" style={{ width: `${Math.max(2, Math.round((t.tasks / widest) * 120))}px` }} />{fmt("percent", t.tasks / total)}</span>] }))} />}
  </div>;
}

/** A pair's identity in the chips and the pick: its domain and capability terms. */
const pairKey = (p: { domain: string; capability: string }) => `${p.domain}|${p.capability}`;

/** Each run group's mean reward on one domain and capability pair as bars, a chip per pair picking it; the pick survives
    a lineup or pass-line change and falls to the first pair when a rebuild drops it. *scope* is the card's All / Lineup switch. */
export function SectorScores({ v, scope, draw }: { v: View; scope: string; draw: (built: Built) => ReactNode }) {
  const defs = useDefinitions();
  const names = useDefinitions("label");
  const described = useId();
  const [picked, setPicked] = useState<string>();
  const cross = v.m.d.sectors?.cross ?? [];
  // Review finding (the pick carries to another board) is the board's rule, not this card's: a switch to a board whose
  // read is cached keeps every card mounted, so every card's metric, axis and All / Lineup pick carries the same way.
  const pair = cross.find((p) => pairKey(p) === picked) ?? cross[0];
  // Keyed on the view, whose lineup and colours the bars read, and the pair and scope.
  const built = useMemo(() => (pair ? pairScores(v, pair, scope) : null), [v, pair, scope]);
  if (!built) return <p className="text-sm text-muted">No pair of a domain and a capability has five or more tasks on this board.</p>;
  const labels = new Map(v.m.d.sectors!.axes.flatMap((a) => a.terms.map((t) => [`${a.axis}|${t.key}`, t.label] as const)));
  /** A term's label on *axis*: the board's, else the registry's (a pair outlives an axis under half the tasks carry), else its key. */
  const labelOf = (axis: string, term: string) => labels.get(`${axis}|${term}`) ?? names.get(`${axis}|${term}`) ?? term;
  /** Both terms' registry definitions, the chip's description: a button's children are presentational, so their titles are not. */
  const meaning = (p: SectorPair) => [defs.get(`domain|${p.domain}`), defs.get(`capability|${p.capability}`)].filter(Boolean).join(" ");
  return <div className="space-y-2">
    {/* Review finding (the chip row has no cap) does not hold: Code rule 12 allows no cap without a
        measured incident, none is recorded for pairs, and the row wraps rather than overflows. */}
    <div role="group" aria-label="Domain and capability" className="flex flex-wrap gap-1.5">{cross.map((p, i) => <Fragment key={pairKey(p)}>
      <button type="button" aria-pressed={p === pair} aria-label={`${labelOf("domain", p.domain)} · ${labelOf("capability", p.capability)}, ${p.tasks} tasks`}
        aria-describedby={meaning(p) ? `${described}-${i}` : undefined} className={chip(p === pair)} onClick={() => setPicked(pairKey(p))}>
        <SectorName defs={defs} axis="domain" term={p.domain} label={labelOf("domain", p.domain)} /> · <SectorName
          defs={defs} axis="capability" term={p.capability} label={labelOf("capability", p.capability)} /><span className="ml-1 text-muted">{p.tasks}</span></button>
      {meaning(p) ? <span id={`${described}-${i}`} hidden>{meaning(p)}</span> : null}</Fragment>)}</div>
    {draw(built)}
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
