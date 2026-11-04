import { useState, type ReactNode } from "react";
import type { View } from "./board-charts";
import { bad, fmt, meta, say, signed } from "./board-model";
import { chip, Swatch, Table } from "./board-ui";

type Axis = NonNullable<View["m"]["d"]["sectors"]>["axes"][number];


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

/** What the benchmark is made of on one axis: tasks per sector, how sure the labels are, and the drill into
    capability inside each domain. */
export function SectorMix({ v }: { v: View }) {
  const [axis, control] = useAxis(v);
  const [drill, setDrill] = useState(false);
  if (!axis) return <SectorGate v={v} />;
  // Review finding (#1458, an axis mixing tasks with and without a primary) does not hold: of 183,092 catalog
  // tasks every domain and capability label has one primary and no environment label has one (2026-11-04).
  const total = axis.terms.reduce((s, t) => s + t.tasks, 0) + axis.unlabelled;
  // Bars scale to the largest sector, so a 3% sector still reads as a bar beside a 38% one.
  const widest = Math.max(1, ...axis.terms.map((t) => t.tasks));
  const labels = new Map(v.m.d.sectors!.axes.flatMap((a) => a.terms.map((t) => [`${a.axis}|${t.key}`, t.label] as const)));
  const cross = v.m.d.sectors!.cross;
  return <div className="space-y-2">
    <div className="flex flex-wrap items-center gap-2">{control}
      {cross.length && axis.axis === "domain" ? <button type="button" aria-pressed={drill} className={chip(drill)} onClick={() => setDrill(!drill)}>Capability inside each domain</button> : null}</div>
    <p className="text-sm text-muted">{axis.primaries ? "Each task counts once, in its primary sector, so the shares sum to the board's tasks." : "No task has a primary on this axis, so a task counts in each sector it carries."}
      {axis.unlabelled ? ` ${axis.unlabelled} tasks carry no label and are left out of every sector figure.` : ""}</p>
    {drill && axis.axis === "domain"
      ? <Table head={["Domain · capability", "Tasks", ...v.m.order.map((id) => v.m.label[id])]} rows={cross.map((c) => ({ key: `${c.domain}|${c.capability}`,
          cells: [`${labels.get(`domain|${c.domain}`) ?? c.domain} · ${labels.get(`capability|${c.capability}`) ?? c.capability}`, c.tasks,
            ...v.m.order.map((id) => fmt("fraction", c.cells.find((x) => x.config === id)?.mean))] }))} />
      : <Table head={["Sector", "Tasks", "Share", "Low-confidence labels", "Also touches"]} rows={axis.terms.map((t) => ({ key: t.key, muted: t.thin,
          cells: [<span key="n">{t.label}{t.thin ? <span className="ml-1 text-xs text-muted">thin</span> : null}</span>, t.tasks,
            <span key="s" className="inline-flex items-center gap-2"><i className="inline-block h-2 rounded-sm bg-accent" style={{ width: `${Math.max(2, Math.round((t.tasks / widest) * 120))}px` }} />{fmt("percent", t.tasks / total)}</span>,
            t.low_confidence || "–", t.also || "–"] }))} />}
    {drill ? <p className="text-xs text-muted">{say(v.m, `Mean reward per run group; only pairs of five or more tasks are drawn.`)}</p> : null}
  </div>;
}

/** Each run group in each sector of one axis on one measure, with its task count, interval and strong or weak mark. */
export function SectorGrid({ v, metric }: { v: View; metric: string }) {
  const [axis, control] = useAxis(v);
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
        return { key: t.key, muted: t.thin, cells: [<span key="t">{t.label}<span className="ml-1 text-xs text-muted">{t.tasks}{t.thin ? " · thin" : ""}</span></span>,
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
  if (!axis) return <SectorGate v={v} />;
  const label = new Map(axis.terms.map((t) => [t.key, t.label]));
  const rows = v.m.order.flatMap((id) => {
    const mine = axis.marks.filter((m) => m.config === id);
    if (!mine.length) return [];
    const marked = mine.filter((m) => m.mark).sort((a, b) => b.diff - a.diff);
    return [{ key: id, cells: [v.m.label[id],
      marked.filter((m) => m.mark === "strong").map((m) => `${label.get(m.term)} ${signed(m.diff)}`).join(", ") || "–",
      marked.filter((m) => m.mark === "weak").map((m) => `${label.get(m.term)} ${signed(m.diff)}`).join(", ") || "–", mine[0].contrasts] }];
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
  if (!axis) return <SectorGate v={v} />;
  const label = new Map(axis.terms.map((t) => [t.key, t.label]));
  const name = (id: string) => v.m.label[id] ?? id;
  return <div className="space-y-2">{control}
    <p className="text-sm">{say(v.m, `Overall: ${axis.overall_order.map(name).join(" > ")}.`)}</p>
    {axis.ranks.length ? <Table head={["Sector", "Shared tasks", "Order", "Kendall τ with overall", "Leader differs"]} rows={[...axis.ranks].sort((a, b) => (a.tau ?? 1) - (b.tau ?? 1)).map((r) => ({ key: r.term,
      cells: [label.get(r.term) ?? r.term, r.shared, r.order.map(name).join(" > "), bad(r.tau) ? "–" : r.tau.toFixed(2), r.reversal ? "yes" : ""] }))} />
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
