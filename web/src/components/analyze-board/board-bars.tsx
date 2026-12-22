import { useCallback, useLayoutEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from "react";
import { displayModelName } from "@/lib/self-hosted";
import { coverBars, hasTask, passBars, referenceJudgeBars, taskBars, taskGaps, typicalTask, type ReferenceMetric } from "./board-charts";
import { bad, say } from "./board-model";
import { chip, OutsideLineup, Table } from "./board-ui";
import { rowFit, scopedChart, widened, type Built, type Fit, type View } from "./chart-primitives";
import { taskNames, useCardInput } from "./card-choices";

/** A select's classes, as the board's search box draws its frame. */
const PICKER = "rounded border border-border-soft bg-panel px-2 py-1 text-sm";

/** A row's width in pixels, measured before paint so the row is laid out once, and again whenever the card resizes it. */
export function useRowWidth(): [RefObject<HTMLDivElement | null>, number] {
  const row = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(0);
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
  return [row, width];
}

/** The bars wrapper's class: fitted bars keep their width; a chart with no bars takes the free share beside a ring, or the
    row's whole width. */
export function barsWrapper(built: Built, beside: boolean): string {
  if (built.fit) return "max-w-full shrink-0";
  return beside ? "min-w-0 flex-1" : "w-full";
}

/** Upright bars that *build* fits to the row's measured width, centred in the row, drawn with the card's key and notes. */
export function BarsRow({ build, draw }: { build: (fit: Fit) => Built; draw: (built: Built) => ReactNode }) {
  const [row, width] = useRowWidth();
  // Review (local, STA-109), shown invalid: the width-0 build is never painted, as the layout effect measures before paint
  // and the observer measures a hidden row again once shown; `SectorMix` sized its row this way before STA-109.
  const built = useMemo(() => build((n, chars) => rowFit(n, width, { ringed: false, chars })), [build, width]);
  return <div ref={row} data-bars-row className="w-full">{draw(built)}</div>;
}

/** By task's chart, as on the public page: a search box over a task select, the tasks where the run groups drawn differ most
    first, and each run group's mean on the task picked as upright bars, opening on the typical task. */
export function TaskBars({ v, metric, draw }: { v: View; metric: string; draw: (built: Built) => ReactNode }) {
  const names = useMemo(() => taskNames(v.m), [v.m]);
  const [query, setQuery] = useCardInput("", names);
  const [picked, setPicked] = useCardInput<string | undefined>(undefined, names);
  // The table's "Where they differ most" order.
  const order = useMemo(() => [...taskGaps(v, metric, v.lineup).gaps].sort((a, b) => (b.gap ?? -1) - (a.gap ?? -1)).map((g) => g.task), [v, metric]);
  const typical = useMemo(() => typicalTask(v, metric, v.lineup), [v, metric]);
  const needle = query.trim().toLowerCase();
  const listed = needle ? order.filter((t) => v.m.taskName(t).toLowerCase().includes(needle)) : order;
  const outside = !listed.length && v.showAll && hasTask(v, metric, needle);
  // The pick stays while listed; a search that lists nothing picks nothing, so no bars stay from a task it hides.
  const task = picked && listed.includes(picked) ? picked : needle ? listed[0] : typical;
  const build = useCallback((fit: Fit) => taskBars(v, metric, task!, fit), [v, metric, task]);
  let body: ReactNode;
  if (task) body = <BarsRow build={build} draw={draw} />;
  else if (outside) body = <OutsideLineup v={v} />;
  else {
    let notice = "No values recorded for this measure.";
    if (!v.lineup.length) notice = "Add a run group to see it task by task.";
    else if (order.length || needle) notice = "No task matches the search.";
    body = <p className="text-sm text-muted">{say(v.m, notice)}</p>;
  }
  return <div className="space-y-2">
    <div className="flex flex-wrap items-center gap-2">
      <input type="search" aria-label="Find a task" placeholder="Find a task" value={query} onChange={(e) => setQuery(e.target.value)} className={PICKER} />
      <select aria-label="Task" value={task ?? ""} disabled={!listed.length} onChange={(e) => setPicked(e.target.value)} className={`${PICKER} min-w-0 max-w-full`}>
        {listed.map((t) => <option key={t} value={t}>{v.m.taskShort(t)}</option>)}
      </select>
    </div>
    {body}
  </div>;
}

/** Coverage's chart: a select of the stored lines τ, opening at 0.5, over each run group's share of tasks reaching it. */
export function CoverBars({ v, draw }: { v: View; draw: (built: Built) => ReactNode }) {
  const taus = useMemo(() => [...new Set(v.m.ids.flatMap((id) => Object.keys(v.m.d.stats.config[id]?.cover ?? {})))]
    .sort((a, b) => Number(a) - Number(b)), [v.m]);
  const [picked, setPicked] = useState<string>();
  const tau = picked && taus.includes(picked) ? picked : taus.find((t) => Number(t) === 0.5) ?? taus[0] ?? "0.5";
  const build = useCallback((fit: Fit) => scopedChart(v, coverBars(v, tau, fit), () => coverBars(widened(v), tau, fit)), [v, tau]);
  return <div className="space-y-2">
    {taus.length ? <label className="flex items-center gap-2 text-xs text-muted">Line τ
      <select aria-label="Line τ" value={tau} onChange={(e) => setPicked(e.target.value)} className={PICKER}>
        {taus.map((t) => <option key={t} value={t}>{Number(t).toFixed(2)}</option>)}
      </select></label> : null}
    <BarsRow build={build} draw={draw} />
  </div>;
}

/** The stored k options and the default shared by the groups that reran. */
function attempts(v: View, tau: string, picked?: string) {
  /** The k values run group *id* stores at the line. */
  const ks = (id: string) => Object.keys(v.m.d.stats.config[id]?.pass[tau]?.pass_at_k ?? {});
  const all = [...new Set(v.lineup.flatMap(ks))].sort((a, b) => Number(a) - Number(b));
  const reran = v.lineup.filter((id) => ks(id).length);
  const shared = reran.length ? String(Math.min(...reran.map((id) => Math.max(...ks(id).map(Number))))) : undefined;
  return { all, k: picked && all.includes(picked) ? picked : shared ?? "1" };
}

/** pass@k's chart: a pass@k / pass^k switch and a chip per stored k over each run group's rate at the board's line *tau*. */
export function PassBars({ v, tau, draw }: { v: View; tau: string; draw: (built: Built) => ReactNode }) {
  const [picked, setPicked] = useState<string>();
  const [hat, setHat] = useState(false);
  const { all, k } = useMemo(() => attempts(v, tau, picked), [v, tau, picked]);
  const build = useCallback((fit: Fit) => scopedChart(v, passBars(v, tau, k, hat, fit), () => {
    const wide = widened(v);
    return passBars(wide, tau, attempts(wide, tau, picked).k, hat, fit);
  }), [v, tau, k, hat, picked]);
  return <div className="space-y-2">
    {all.length ? <div className="flex flex-wrap items-center gap-1.5">
      <div role="group" aria-label="Rate" className="flex gap-1">{[false, true].map((h) =>
        <button key={String(h)} type="button" aria-pressed={hat === h} className={chip(hat === h)} onClick={() => setHat(h)}>{h ? "pass^k" : "pass@k"}</button>)}</div>
      <div role="group" aria-label="Attempts k" className="flex items-center gap-1"><span className="text-xs text-muted">k</span>{all.map((x) =>
        <button key={x} type="button" aria-pressed={x === k} className={chip(x === k)} onClick={() => setPicked(x)}>{x}</button>)}</div>
    </div> : null}
    <BarsRow build={build} draw={draw} />
  </div>;
}

const AGREEMENT_METRICS: readonly [ReferenceMetric, string][] = [
  ["roc_auc", "ROC-AUC"],
  ["precision", "Precision"],
  ["recall", "Recall"],
];

/** Agreement with a selected named reference judge: upright bars over candidate judges plus pair counts. */
export function ReferenceJudgeBars({ v, draw }: { v: View; draw: (built: Built) => ReactNode }) {
  const entries = useMemo(() => v.m.d.stats.judging?.reference_agreement ?? [], [v.m]);
  const [pickedRef, setPickedRef] = useState<string>();
  const [metric, setMetric] = useState<ReferenceMetric>("roc_auc");
  const active = entries.find((e) => e.reference === pickedRef) ?? entries[0];
  /** Build the upright reference-judge bar chart for the measured row width. */
  const build = useCallback((fit: Fit) => referenceJudgeBars(v, active!, metric, fit), [v, active, metric]);
  if (!active) return null;
  /** Format a nullable agreement figure to two decimals, or a dash. */
  const r2 = (x: number | null) => (bad(x) ? "–" : x.toFixed(2));
  const line = active.threshold.toFixed(2);
  return <div className="space-y-3">
    <div className="flex flex-wrap items-center gap-2">
      <label className="flex items-center gap-2 text-xs text-muted">Reference judge
        <select aria-label="Reference judge" value={active.reference} onChange={(e) => setPickedRef(e.target.value)} className={`${PICKER} min-w-0 max-w-full`}>
          {entries.map((e) => <option key={e.reference} value={e.reference}>{displayModelName(e.reference)}</option>)}
        </select>
      </label>
      <div role="group" aria-label="Agreement measure" className="flex gap-1">{AGREEMENT_METRICS.map(([key, label]) =>
        <button key={key} type="button" aria-pressed={metric === key} className={chip(metric === key)} onClick={() => setMetric(key)}>{label}</button>)}
      </div>
    </div>
    <BarsRow build={build} draw={draw} />
    <Table
      head={["Candidate judge", "Pairs", `Ref ≥ ${line}`, `Ref < ${line}`, "ROC-AUC", "Precision", "Recall"]}
      rows={active.candidates.map((c) => ({
        key: c.judge,
        cells: [displayModelName(c.judge), c.runs, c.reference_positive, c.reference_negative, r2(c.roc_auc), r2(c.precision), r2(c.recall)],
      }))}
    />
  </div>;
}
