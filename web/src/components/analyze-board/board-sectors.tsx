import { Fragment, useId, useMemo, useState, type ReactNode } from "react";
import { useTaxonomyRegistry } from "@/data/custom-benchmarks-hooks";
import { pairScores, sectorPie, sectorSlices, type Built, type SectorAxis, type SectorPair, type SectorSlice, type View } from "./board-charts";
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

/** A slice's swatch: its hue, striped from the ninth slice on as the ring draws it. */
function SliceSwatch({ s }: { s: SectorSlice }) {
  return <i aria-hidden className="inline-block size-2.5 shrink-0 rounded-sm" style={{ backgroundColor: s.color,
    backgroundImage: s.stripe ? `repeating-linear-gradient(45deg, transparent 0 3px, ${s.stripe} 3px 5px)` : undefined }} />;
}

/** The ring for one axis with its task total in the middle and the *shown* sector's card under it, as the public page draws
    them; the built ring is kept while the board re-renders with the same data and pick. */
function SectorRing({ v, axis, slices, pick, shown, lit, onPick, onHover }: { v: View; axis: SectorAxis; slices: SectorSlice[]; pick: string;
  shown: string; lit: string | null; onPick: (key: string) => void; onHover: (key: string | null) => void }) {
  // Keyed on what the ring reads: a lineup or pass-line change makes a new view but leaves the ring as it was.
  const built = useMemo(() => sectorPie(v, axis, pick), [v.m, v.T, axis, pick]); // eslint-disable-line react-hooks/exhaustive-deps
  // The ring gets its own hub because its slices are sectors, not run groups; hovering one highlights nothing elsewhere.
  const hub = useMemo<ChartHub>(() => new Set(), []);
  // A table row hovered or focused highlights its slice, as hovering the slice itself does.
  const at = slices.findIndex((s) => s.key === lit);
  const total = slices.reduce((sum, s) => sum + s.tasks, 0);
  const s = slices.find((x) => x.key === shown)!;
  return <div className="grid content-start justify-items-center gap-3 sm:justify-items-stretch">
    <div className="relative w-[200px]">
      <EChart built={built} hub={hub} label={`What the benchmark is made of, by ${axis.axis}`} onPick={onPick} onHover={onHover}
        highlight={at >= 0 ? at : null} labelOf={(key) => key} configOf={(_name, _series, cfg) => cfg || null} />
      <div aria-hidden className="pointer-events-none absolute inset-0 flex flex-col items-center justify-center">
        <strong className="text-2xl font-semibold tabular-nums">{total}</strong><span className="text-xs text-muted">tasks</span></div>
    </div>
    <div role="group" aria-label="Sector shown" className="grid w-full gap-0.5 rounded-md border border-border-soft bg-bg px-3 py-2.5">
      <strong className="text-sm font-semibold">{s.name}</strong>
      {s.definition ? <span className="text-xs leading-snug text-muted">{s.definition}</span> : null}
      <span className="mt-1 text-sm font-semibold tabular-nums">{`${s.tasks} ${s.tasks === 1 ? "task" : "tasks"} · ${fmt("percent", s.tasks / total)}`}</span>
    </div>
  </div>;
}

/** What the benchmark is made of on one axis: tasks per sector in a table, beside a ring of them on an axis with primaries. */
export function SectorMix({ v }: { v: View }) {
  const [axis, control] = useAxis(v);
  const defs = useDefinitions();
  const [picked, setPicked] = useState<string>();
  // The slice under the pointer, and the row button under the pointer or holding focus, each by sector key; a touch on a
  // slice sends no mouseout, so a row or a pick clears the slice.
  const [hovered, setHovered] = useState<string | null>(null);
  const [pointed, setPointed] = useState<string | null>(null);
  const [focused, setFocused] = useState<string | null>(null);
  if (!axis) return <SectorGate v={v} />;
  // Review finding (#1458, an axis mixing tasks with and without a primary) does not hold: of 183,092 catalog
  // tasks every domain and capability label has one primary and no environment label has one (2026-11-04).
  const total = axis.terms.reduce((s, t) => s + t.tasks, 0) + axis.unlabelled;
  // Only on an axis with primaries do the slices sum to the board's tasks; elsewhere a task counts in several sectors.
  const ring = axis.primaries && axis.terms.length > 0;
  // Review finding (`sectorPie` computes these slices again) does not hold as a defect: a dozen entries per render,
  // with no measured cost, and `sectorPie` keeps its own memo.
  const slices = sectorSlices(v, axis, defs);
  /** Whether *key* names a sector on this axis. */
  const has = (key: string | null) => !!key && axis.terms.some((t) => t.key === key);
  // The pick is the reader's, else the largest sector; an axis switch or rebuild that drops it falls back to that.
  const pick = has(picked ?? null) ? picked! : axis.terms[0]?.key;
  const lit = [pointed, focused].find(has) ?? null;
  const shown = [hovered, lit].find(has) ?? pick;
  /** A sector's name in the table: a button that picks it, with its slice's colour swatch, where the ring is drawn. */
  const nameOf = (t: SectorAxis["terms"][number], i: number) => {
    const name = <SectorName defs={defs} axis={axis.axis} term={t.key} label={t.label} />;
    if (!ring) return name;
    return <button type="button" aria-pressed={t.key === pick} className={`${chip(t.key === pick)} inline-flex items-center gap-1.5 text-left`}
      onClick={() => { setPicked(t.key); setHovered(null); }} onMouseEnter={() => { setPointed(t.key); setHovered(null); }}
      onMouseLeave={() => setPointed((k) => (k === t.key ? null : k))}
      onFocus={() => { setFocused(t.key); setHovered(null); }} onBlur={() => setFocused((k) => (k === t.key ? null : k))}><SliceSwatch s={slices[i]} />{name}</button>;
  };
  const table = <Table head={["Sector", "Tasks", "Share"]}
    rows={axis.terms.map((t, i) => ({ key: t.key, muted: t.thin,
      cells: [<span key="n">{nameOf(t, i)}{t.thin ? <span className="ml-1 text-xs text-muted">thin</span> : null}</span>, t.tasks, fmt("percent", t.tasks / total)] }))} />;
  return <div className="space-y-2">
    {control}
    <p className="text-sm text-muted">{axis.primaries ? "Each task counts once, in its primary sector, so the shares sum to the board's tasks." : "No task has a primary on this axis, so a task counts in each sector it carries."}
      {axis.unlabelled ? ` ${axis.unlabelled} tasks carry no label and ${ring ? "form the grey \"No label\" slice" : "are left out of every sector figure"}.` : ""}</p>
    {ring
      ? <div className="grid items-start gap-5 sm:grid-cols-[200px_minmax(0,1fr)]">
        <SectorRing v={v} axis={axis} slices={slices} pick={pick!} shown={shown!} lit={lit} onPick={(key) => setPicked(key)} onHover={setHovered} />
        {table}</div>
      : table}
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
