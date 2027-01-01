import { useMemo, type ReactNode } from "react";
import { displayModelName } from "@/lib/self-hosted";
import { clarity, hasTask, taskGaps } from "./board-charts";
import { bad, coversHalf, fmt, meta, say, setName, signed } from "./board-model";
import { cellClass, chip, headClass, headText, NoValue, OutsideLineup, Swatch, Table, type Head } from "./board-ui";
import type { View } from "./chart-primitives";
import { taskNames, useCardChoice, useCardInput } from "./card-choices";

/** Rows a task table shows before "Show all": RandomBench's 254 tasks drew charts nobody could read (2026-11-03). */
const FIRST = 15;

/** One row of a task table: its search text, its sort values, and its cells in column order. */
interface TaskRow { key: string; search: string; sort: Record<string, number | null>; cells: ReactNode[] }

/** A table of tasks that opens on its first rows, with a search over task names and a way to show every row. */
function PagedTable({ v, noun, headers, rows, names, sorts, empty, matchesAll }: {
  v: View; noun: string; headers: Head[]; rows: TaskRow[];
  /** What the search can name, the board's tasks unless given; the search clears once one of them is gone. */
  names?: ReadonlySet<string>;
  /** The orders the reader may pick, the first being the opening one; each sorts descending, nulls last. */
  sorts: [key: string, label: string][]; empty: string; matchesAll?: (query: string) => boolean;
}) {
  const tasks = useMemo(() => taskNames(v.m), [v.m]);
  // Review finding (PR 4034, clear the search when this table loses a searched row) does not hold: `useCardInput` over `taskNames`
  // clears a task search when a task's key, full or short name changes or its stored row disappears, and keeps it through value-only changes such as a lost cell.
  const [query, setQuery] = useCardInput("", names ?? tasks);
  const [all, setAll] = useCardChoice(`${noun}:all`, false);
  const [picked, setOrder] = useCardChoice(`${noun}:order`, sorts[0]?.[0] ?? "");
  // A new measure may not offer the picked order ("Lowest first" on a neutral one): open on the first.
  // Review finding (PR 4034, clear the kept order then) does not hold: ADR-0052 keeps it, so it shows again once offered.
  const order = sorts.some(([key]) => key === picked) ? picked : sorts[0]?.[0] ?? "";
  const q = query.trim().toLowerCase();
  const found = useMemo(() => {
    const kept = q ? rows.filter((r) => r.search.toLowerCase().includes(q)) : rows;
    return [...kept].sort((a, b) => (b.sort[order] ?? -Infinity) - (a.sort[order] ?? -Infinity));
  }, [rows, q, order]);
  const outside = !found.length && v.showAll && matchesAll?.(q);
  let notice: ReactNode = null;
  if (outside) notice = <OutsideLineup v={v} />;
  else if (!rows.length && (!v.lineup.length || !q)) notice = <p className="text-sm text-muted">{say(v.m, empty)}</p>;
  if (!rows.length && !query) return notice;
  const shown = all || query ? found : found.slice(0, FIRST);
  return <div className="space-y-2">
    <div className="flex flex-wrap items-center gap-2 text-xs">
      <input aria-label={`Search ${noun}`} placeholder={`Search ${noun}…`} value={query} onChange={(e) => setQuery(e.target.value)}
        className="rounded border border-field-border bg-panel px-2 py-1 text-sm" />
      {sorts.length > 1 ? <div role="group" aria-label="Order" className="flex gap-1">{sorts.map(([key, label]) =>
        <button key={key} type="button" aria-pressed={order === key} onClick={() => setOrder(key)}
          className={chip(order === key)}>{label}</button>)}</div> : null}
      <span className="text-muted">{query ? `${found.length} of ${rows.length} ${noun} match` : `${shown.length} of ${rows.length} ${noun}`}</span>
      {!query && rows.length > FIRST ? <button type="button" className="text-accent underline" onClick={() => setAll(!all)}>{all ? `Show the first ${FIRST}` : `Show all ${rows.length}`}</button> : null}
    </div>
    {notice}
    {rows.length ? <div className={`table-scroll overflow-auto ${all ? "max-h-[36rem]" : ""}`}><table className="w-full text-sm">
      <thead className="sticky top-0 bg-panel"><tr className="border-b border-border-soft">{headers.map((h, i) => <th key={i} className={headClass(h, i)}>{headText(h)}</th>)}</tr></thead>
      <tbody>{shown.map((r) => <tr key={r.key} className="border-b border-border-soft">{r.cells.map((c, i) => i ? <td key={i} className={cellClass(headers[i], i)}>{c}</td>
        : <td key={i} className="max-w-[22rem] truncate px-2 py-1.5 font-mono text-xs" title={r.search}>{c}</td>)}</tr>)}</tbody>
    </table></div> : null}
  </div>;
}

/** One measure task by task for run groups *ids*: each group's value, the field median, and how far the groups
    differ there, opening on the tasks where they differ most. */
export function TaskTable({ v, metric, ids }: { v: View; metric: string; ids: readonly string[] }) {
  const { unit, direction } = meta(v.m, metric);
  // `taskGaps` is the order of By task's chart picker too, which opens on the typical task instead of the first.
  const { ratio, gaps } = taskGaps(v, metric, ids);
  const rows = gaps.map(({ task: t, values, gap }): TaskRow => {
    const got = values.filter((x): x is number => !bad(x));
    const hi = Math.max(...got), lo = Math.min(...got);
    const best = direction === "higher" ? hi : direction === "lower" ? lo : null;
    const median = v.m.taskField(metric, t)?.median;
    return { key: t, search: v.m.taskName(t), sort: { gap, median: bad(median) ? null : median, worst: direction === "higher" ? -lo : direction === "lower" ? hi : null },
      cells: [v.m.taskShort(t), ...values.map((x, i) => <span key={ids[i]} className={!bad(x) && x === best && got.length > 1 ? "font-semibold text-text" : ""}>{fmt(unit, x)}</span>),
        fmt(unit, median), gap === null ? "–" : ratio ? `${gap.toFixed(1)}×` : fmt(unit, gap)] };
  });
  const headers: ReactNode[] = ["Task", ...ids.map((id) => <Swatch key={id} v={v} id={id} />),
    "Field median", ratio ? "Highest ÷ lowest" : "Highest − lowest"];
  const worst = direction === "higher" ? "Lowest first" : "Highest first";
  return <PagedTable v={v} noun="tasks" headers={headers} rows={rows} matchesAll={(q) => hasTask(v, metric, q)}
    empty={ids.length ? "No values recorded for this measure." : "Add a run group to see it task by task."}
    sorts={[["gap", "Where they differ most"], ...(direction === "neutral" ? [] : [["worst", worst] as [string, string]]), ["median", "Field median"]]} />;
}

/** The tasks by how well each agrees with the rest at ranking run groups, the clearest separating first. */
export function WeakTasks({ v }: { v: View }) {
  const stats = v.m.d.stats.tasks;
  const scored = stats.filter((t) => !bad(t.discrimination));
  const groups = v.m.d.stats.omnibus?.configs ?? v.m.compared.length;
  const signif = scored.filter((t) => t.discrimination_significant !== false).length;
  const low = scored.filter((t) => t.discrimination! < 0.2).length, none = stats.length - scored.length;
  // A saturated task has no discrimination, so it is counted among those with none, not beside them.
  const flat = stats.filter((t) => bad(t.discrimination) && t.saturated).length;
  const without = none ? `; ${none} ${none === 1 ? "has" : "have"} none${!flat ? "" : flat < none ? `, ${flat} of them saturated` : none === 1 ? ", saturated" : ", every one saturated"}` : "";
  const rows = scored.map((t): TaskRow => ({ key: t.task, search: v.m.taskName(t.task), sort: { clear: clarity(t), weak: -t.discrimination!, mean: t.field_mean ?? null },
    cells: [v.m.taskShort(t.task), fmt("fraction", t.discrimination), fmt("fraction", t.field_mean), t.saturated ? "saturated" : t.discrimination! < 0.2 ? "below 0.2" : "",
      t.discrimination_significant === false ? "no" : "yes"] }));
  return <div className="space-y-2">
    <p className="text-sm">{say(v.m, `${scored.length} of ${stats.length} tasks discriminate, ${low} of them below 0.2${without}.`)}{" "}
      {signif === 0 && scored.length ? <span className="text-muted">{say(v.m, `None is significant: with ${groups} ${setName(v.m, "run groups")} a task's correlation with the rest needs to be very high to clear chance.`)}</span> : null}</p>
    <PagedTable v={v} noun="tasks" headers={["Task", "Discrimination", "Field mean", { words: "Flag" }, { words: "Significant" }]} rows={rows} empty="No task discriminates."
      sorts={[["clear", "Clearest first"], ["weak", "Weakest first"], ["mean", "Easiest first"]]} />
  </div>;
}

/** Each tool name or MCP server the run groups *lineup* called, as mean calls per read trace, busiest first; a run group with
    under half of its scored attempts' traces read has no column and is named under the table. */
export function ToolTable({ v, ids: lineup }: { v: View; ids: readonly string[] }) {
  const [picked, setKind] = useCardChoice<"tool" | "server" | null>("kind", null);
  // Review finding (PR 4292, name a lineup group with no row as 0 traces read) does not hold: `TOOL_NAMES` rows are per tool called, so
  // a group whose traces were read but called no tool has none either, and its column of dashes is true of both.
  const thin = useMemo(() => Object.fromEntries((v.m.d.tool_names ?? []).flatMap((r) => {
    const of = v.m.stored("reward", r.config)?.attempts ?? 0;
    return coversHalf(r.traced, of) ? [] : [[r.config, `${r.traced} of ${of} traces read`]];
  })), [v.m]);
  const all = useMemo(() => (v.m.d.tool_names ?? []).filter((r) => !thin[r.config]), [v.m, thin]);
  const ids = useMemo(() => lineup.filter((id) => !thin[id]), [lineup, thin]);
  // Until a press, MCP servers where a run group drawn called one, else Tools.
  const kind = picked ?? (all.some((r) => r.kind === "server" && ids.includes(r.config)) ? "server" : "tool");
  const rows = useMemo(() => {
    const by = new Map<string, Map<string, (typeof all)[number]>>();
    for (const r of all) if (r.kind === kind && ids.includes(r.config)) by.set(r.name, (by.get(r.name) ?? new Map()).set(r.config, r));
    return [...by].map(([name, per]): TaskRow => {
      const peak = Math.max(...[...per.values()].map((r) => r.per_trial));
      const cls = [...per.values()].find((r) => r.class)?.class;
      return { key: name, search: name, sort: { peak, groups: per.size },
        cells: [name, ...(kind === "tool" ? [cls ?? ""] : []), ...ids.map((id) => { const r = per.get(id);
          return r ? <span key={id} title={`${r.trials} of ${r.traced} read traces called it, ${fmt("count", r.calls)} calls`}>{fmt("count", r.per_trial)}</span> : <span key={id}>–</span>; })] };
    });
  }, [all, kind, ids]);
  const names = useMemo(() => new Set(all.filter((r) => r.kind === kind).map((r) => r.name)), [all, kind]);
  if (!v.m.d.tool_names?.length) return <p className="text-sm text-muted">{say(v.m, "No trace was read for these run groups, or this board was built before tool names were stored.")}</p>;
  const noCalls = kind === "tool" ? "No tool calls recorded." : "No MCP server calls recorded.";
  const traced = ids.map((id) => all.find((r) => r.config === id)?.traced ?? 0);
  const headers: Head[] = [kind === "tool" ? "Tool" : "MCP server", ...(kind === "tool" ? [{ words: "Class" }] : []),
    ...ids.map((id, i) => <Swatch key={id} v={v} id={id} title={`${traced[i]} read traces`} />)];
  return <div className="space-y-2">
    <div role="group" aria-label="Kind" className="flex gap-1 text-xs">{(["tool", "server"] as const).map((k) =>
      <button key={k} type="button" aria-pressed={kind === k} onClick={() => setKind(k)}
        className={chip(kind === k)}>{k === "tool" ? "Tools" : "MCP servers"}</button>)}</div>
    <PagedTable key={kind} v={v} noun={kind === "tool" ? "tools" : "servers"} headers={headers} rows={rows} names={names}
      matchesAll={(q) => all.some((r) => r.kind === kind && v.m.order.includes(r.config) && r.name.toLowerCase().includes(q))}
      empty={ids.length ? noCalls : lineup.length ? "Traces were read for under half of these run groups' scored attempts." : "Add a run group to see its calls."}
      sorts={[["peak", "Most calls per trial"], ["groups", say(v.m, "Most run groups")]]} />
    <NoValue v={v} ids={lineup.filter((id) => thin[id])} thin={thin} />
  </div>;
}

/** A small table whose rows are keyed by position. */
function Plain({ head, rows }: { head: string[]; rows: ReactNode[][] }) {
  return <Table head={head} rows={rows.map((cells, k) => ({ key: String(k), cells }))} />;
}

/** Every judge that graded the board's runs, how two agree on the runs both graded, a judge against
    itself where it graded a run more than once, and which run groups carry those runs. */
export function JudgesCompared({ v }: { v: View }) {
  const j = v.m.d.stats.judging;
  if (!j?.judges.length) return <p className="text-sm text-muted">No grade of these runs is readable here.</p>;
  const r2 = (x: number | null | undefined) => (bad(x) ? "–" : x.toFixed(2));
  const groups = j.groups.map((g) => `${v.m.label[g.config] ?? g.config} (${g.runs})`);
  return <div className="space-y-4 text-sm">
    <Plain head={["Judge", "Grades", "Runs graded"]}
      rows={j.judges.map((x) => [displayModelName(x.judge), x.grades, x.runs])} />
    {j.pairs.length ? <div className="space-y-1"><h4 className="font-medium">Two judges on the same runs</h4>
      <p className="text-muted">Each run&apos;s grades by one judge are averaged first. Difference is the second judge less the first.</p>
      <Plain head={["Judges", "Runs", "Mean difference", "Mean absolute difference", "Pearson r", "Spearman ρ"]}
        rows={j.pairs.map((p) => [
          `${displayModelName(p.a)} · ${displayModelName(p.b)}`,
          p.runs,
          signed(p.mean_diff),
          r2(p.mae),
          r2(p.r),
          r2(p.rho),
        ])} /></div>
      : <p className="text-muted">No run here was graded by two judges.</p>}
    {j.retest.length ? <div className="space-y-1"><h4 className="font-medium">A judge against itself</h4>
      <p className="text-muted">Runs one judge graded more than once: how far its repeat grades spread, how often they matched exactly, and its first grade against its second.</p>
      <Plain head={["Judge", "Runs", "Grades", "Within-run SD", "Exact repeats", "First vs second r"]}
        rows={j.retest.map((x) => [
          displayModelName(x.judge),
          x.runs,
          x.grades,
          r2(x.sd),
          `${Math.round(x.same * 100)}%`,
          r2(x.r),
        ])} /></div>
      : <p className="text-muted">No judge graded a run here twice.</p>}
    <p>{j.fleiss ? `Fleiss' κ over ${j.fleiss.runs} runs with ${j.fleiss.judges} judges each, a grade of ${j.fleiss.line} or more read as a pass: ${r2(j.fleiss.kappa)}.`
      : <span className="text-muted">Fleiss&apos; κ needs three or more judges on one run; no run here has three.</span>}</p>
    {groups.length ? <p className="text-muted">{say(v.m, `Run groups holding runs graded more than once: ${groups.join(", ")}. A lineup without them shows none of this.`)}</p> : null}
  </div>;
}
