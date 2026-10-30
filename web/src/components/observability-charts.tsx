"use client";

import { isTaskScore } from "@/lib/machine-measure";
import { ObservabilityLabel } from "./observability-label";

import { useState, type ReactNode } from "react";
import { fiveNumber, type ExecutionMetrics } from "@/data/observability";
import { CHART_COLORS } from "@/data/observability-labels";

const COLORS = CHART_COLORS;
/** A series with no color of its own takes the first chart color (DESIGN.md: one-series charts use Aqua). */
const BAR_NEUTRAL = "var(--chart-1)";

/** Compact labels retain the exact measurement in chart tooltips and tables. */
export function format(n: number | null, money = false): string {
  if (n == null) return "—";
  return money ? `$${n !== 0 && Math.abs(n) < .01 ? n.toPrecision(3) : n.toFixed(Math.abs(n) < 1 && n !== 0 ? 4 : 2)}` : Intl.NumberFormat(undefined, { notation: Math.abs(n) >= 10000 ? "compact" : "standard", maximumFractionDigits: 2 }).format(n);
}

/** Explain a calculation on pointer hover and keyboard focus. */
export function Method({ text }: { text: string }) {
  return <span className="group relative ml-2 inline-flex"><button type="button" aria-label={`Calculation: ${text}`} className="rounded-full border border-border-soft px-1.5 text-xs font-normal text-muted">i</button><span role="tooltip" className="pointer-events-none absolute left-0 top-6 z-30 hidden w-72 rounded-lg border border-border-soft bg-panel p-3 text-left text-xs font-normal leading-relaxed shadow-xl group-hover:block group-focus-within:block">{text}</span></span>;
}

/** The reward at or above which an attempt passes; kept as text so the field can be cleared and retyped. */
export function PassLineField({ value, onChange, className = "" }: { value: string; onChange: (text: string) => void; className?: string }) {
  return <label className={`flex items-center gap-2 ${className}`} title="An attempt passes at or above this reward, for pass rates, pass@k and pass^k">Pass line
    <input aria-label="Pass line" type="number" min={0} max={1} step={0.05} className="w-20 rounded border border-border-soft bg-panel p-1" value={value} onChange={(e) => onChange(e.target.value)} /></label>;
}

/** One dashboard panel with consistent chart headings and denominators; a *scroll*
    panel caps its body's height like the run tables and scrolls the rest. */
export function Panel({ title, detail, method, scroll = false, children }: { title: string; detail: string; method?: string; scroll?: boolean; children: ReactNode }) {
  return <section className="paper min-w-0 rounded-xl border border-border-soft p-5"><h3 className="text-sm font-semibold">{title}<Method text={method ?? detail} /></h3><p className="mb-5 mt-1 text-xs text-muted">{detail}</p>{scroll ? <div data-testid="panel-scroll" className="-mr-2 max-h-[min(26rem,55vh)] overflow-y-auto overflow-x-hidden pr-2">{children}</div> : children}</section>;
}

export interface BarRow { id?: string; label: string; value: number; color?: string; detail?: string; display?: string }

/** Horizontal bars expose actions only when selectable and keep full labels keyboard-accessible. */
export function Bars({ rows, maximum, onSelect, money = false, signed = false }: { money?: boolean; signed?: boolean; rows: BarRow[]; maximum?: number; onSelect?: (label: string) => void }) {
  const max = signed ? Math.max(maximum ?? 0, ...rows.map((r) => r.value)) : maximum ?? Math.max(.000001, ...rows.map((r) => r.value));
  const min = signed ? Math.min(0, ...rows.map((r) => r.value)) : 0;
  const span = max - min || 1;
  const zero = -min / span * 100;
  if (!rows.length) return <p className="flex min-h-40 items-center justify-center text-sm text-muted">No recorded observations for this chart.</p>;
  return <div className="space-y-3">{rows.map((r) => {
    const Row = onSelect ? "button" : "div";
    return <Row key={r.id ?? r.label} type={onSelect ? "button" : undefined} role={onSelect ? undefined : "group"} aria-label={`${r.label} ${r.display ?? format(r.value, money)}`} onClick={onSelect ? () => onSelect(r.label) : undefined} className="group block w-full text-left" title={r.detail ?? `${r.label}: ${r.value}`}>
    <span className="mb-1 flex justify-between gap-3 text-xs"><ObservabilityLabel label={r.label} focusable={!onSelect} /><span className="shrink-0 font-mono tabular-nums">{r.display ?? format(r.value, money)}</span></span>
    <span className="relative block h-2.5 overflow-hidden rounded-sm bg-background">{signed ? <span aria-hidden="true" className="absolute inset-y-0 w-px bg-border" style={{ left: `${zero}%` }} /> : null}<span className="block h-full rounded-sm transition-all" style={{ ...(signed ? { position: "absolute", left: `${Math.min(zero, (r.value - min) / span * 100)}%`, width: `${Math.abs(r.value) / span * 100}%` } : { width: `${max ? Math.max(0, r.value / max * 100) : 0}%` }), background: r.color ?? BAR_NEUTRAL }} /></span>
  </Row>; })}</div>;
}

/** Anchor a bottom-axis tick so the right-most label ends at the plot edge instead of overflowing it. */
const tickAnchor = (v: number) => (v === 1 ? "end" : "middle");
/** Scatter plot frame: 24 units left of the axis keep 15px y labels such as "-0.25" inside the view. */
const PLOT_VIEWBOX = "-24 0 584 240";

/** Plot each scored trial against a measured resource, with direct evidence links. */
export function Scatter({ rows, x, label, money = false }: { rows: ExecutionMetrics[]; x: (e: ExecutionMetrics) => number | null; label: string; money?: boolean }) {
  const points = rows.flatMap((e) => { const value = x(e); return isTaskScore(e) && e.outcome === "scored" && e.reward != null && value != null ? [{ e, value }] : []; });
  if (!points.length) return <p className="flex min-h-52 items-center justify-center text-sm text-muted">Score and {label.toLowerCase()} must both be recorded.</p>;
  const maxX = Math.max(1e-6, ...points.map((p) => p.value));
  const minY = Math.min(0, ...points.map((p) => p.e.reward!));
  const maxY = Math.max(0, ...points.map((p) => p.e.reward!));
  const spanY = maxY - minY || 1;
  return <svg viewBox={PLOT_VIEWBOX} role="img" aria-label={`Score versus ${label}`} className="w-full text-muted">
    {[0, .25, .5, .75, 1].map((v) => <g key={v}><line x1="42" x2="538" y1={200 - v * 175} y2={200 - v * 175} stroke="var(--border-soft)" /><text x="32" y={204 - v * 175} textAnchor="end" fill="currentColor" fontSize="15">{format(minY + v * spanY)}</text></g>)}
    {[0, .25, .5, .75, 1].map((v) => <text key={v} x={42 + v * 496} y="219" textAnchor={tickAnchor(v)} fill="currentColor" fontSize="15">{format(v * maxX, money)}</text>)}
    <text x="290" y="239" textAnchor="middle" fill="currentColor" fontSize="16">{label}</text>
    {points.map(({ e, value }) => <a key={e.execution_id} href={e.trial_id ? `/trials/${e.trial_id}` : undefined} aria-label={`${e.task_name ?? "Task name unavailable"}: score ${e.reward}, ${label} ${value}`}><circle cx={42 + value / maxX * 496} cy={200 - (e.reward! - minY) / spanY * 175} r="5.5" fill={COLORS[0]} fillOpacity=".7" stroke="var(--panel)"><title>{`${e.task_name ?? "Task name unavailable"}\nScore: ${e.reward}\n${label}: ${value}`}</title></circle></a>)}
  </svg>;
}

export interface Group { id?: string; label: string; executions: ExecutionMetrics[]; color?: string }

/** Five-number summary per group as a box, with every execution drawn as a linked dot. */
export function Distribution({ groups, value, label, money = false }: { groups: Group[]; value: (e: ExecutionMetrics) => number | null; label: string; money?: boolean }) {
  const rows = groups.map((g) => ({ ...g, points: g.executions.flatMap((e) => { const v = value(e); return v == null ? [] : [{ e, v }]; }) })).filter((g) => g.points.length);
  if (!rows.length) return <p className="flex min-h-40 items-center justify-center text-sm text-muted">No recorded observations for this chart.</p>;
  const max = Math.max(1e-6, ...rows.flatMap((g) => g.points.map((p) => p.v)));
  /** Map measurements to the shared plot scale. */
  const x = (v: number) => 8 + v / max * 314;
  return <div role="group" aria-label={`${label} distribution`} className="space-y-4 text-muted">
    {rows.map((g) => {
      const [lo, q1, med, q3, hi] = fiveNumber(g.points.map((p) => p.v))!;
      return <div key={g.id ?? g.label} className="grid min-w-0 grid-cols-1 gap-2 sm:grid-cols-[minmax(0,2fr)_minmax(0,3fr)] sm:items-center">
        <div className="min-w-0 text-xs"><ObservabilityLabel label={g.label} /></div>
        <svg viewBox="0 0 330 28" className="w-full overflow-visible">
          <line x1={x(lo)} x2={x(hi)} y1="14" y2="14" stroke="currentColor" />
          <rect x={x(q1)} y="6" width={Math.max(1, x(q3) - x(q1))} height="16" fill={g.color ?? BAR_NEUTRAL} fillOpacity=".25" stroke={g.color ?? BAR_NEUTRAL}><title>{`${g.label}\nmin ${format(lo, money)} · p25 ${format(q1, money)} · median ${format(med, money)} · p75 ${format(q3, money)} · max ${format(hi, money)} · ${g.points.length} executions`}</title></rect>
          <line x1={x(med)} x2={x(med)} y1="6" y2="22" stroke={g.color ?? BAR_NEUTRAL} strokeWidth="2" />
          {g.points.map(({ e, v }) => <a key={e.execution_id} href={e.trial_id ? `/trials/${e.trial_id}` : undefined} aria-label={`${e.task_name ?? "Task name unavailable"}: ${format(v, money)}`}><circle cx={x(v)} cy="14" r="3" fill={g.color ?? BAR_NEUTRAL}><title>{`${e.task_name ?? "Task name unavailable"}: ${format(v, money)}`}</title></circle></a>)}
        </svg>
      </div>;
    })}
    <div className="grid sm:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]"><div className="hidden sm:block" /><div className="flex justify-between text-xs tabular-nums"><span>{format(0, money)}</span><span>{format(max / 2, money)}</span><span>{format(max, money)}</span></div></div>
  </div>;
}

export interface Segment { label: string; color: string }

/** Stacked horizontal bars of mean composition, with the total printed beside each bar. */
export function Stacked({ rows, segments }: { segments: Segment[]; rows: { id?: string; label: string; values: (number | null)[]; detail: string }[] }) {
  const shown = rows.filter((r) => r.values.some((v) => v != null));
  if (!shown.length) return <p className="flex min-h-40 items-center justify-center text-sm text-muted">No recorded observations for this chart.</p>;
  const max = Math.max(1e-6, ...shown.map((r) => r.values.reduce<number>((a, b) => a + (b ?? 0), 0)));
  return <div className="space-y-3">
    <div className="flex flex-wrap gap-4 text-xs">{segments.filter((_, i) => shown.some((r) => r.values[i] != null)).map((s) => <span key={s.label} className="flex items-center gap-2"><span className="h-2 w-4 rounded" style={{ background: s.color }} />{s.label}</span>)}</div>
    {shown.map((r) => { const total = r.values.reduce<number>((a, b) => a + (b ?? 0), 0); return <div key={r.id ?? r.label} title={r.detail}>
      <span className="mb-1 flex justify-between gap-3 text-xs"><ObservabilityLabel label={r.label} /><span className="shrink-0 font-mono tabular-nums">{format(total)}</span></span>
      <span className="flex h-3 overflow-hidden rounded-sm bg-background">{r.values.map((v, i) => v ? <span key={segments[i].label} aria-label={`${r.label} ${segments[i].label} ${format(v)}`} className="block h-full" style={{ width: `${v / max * 100}%`, background: segments[i].color }} /> : null)}</span>
    </div>; })}
  </div>;
}

/** One dot per execution on two measured axes, coloured by group, linked to its trial. */
export function XY({ groups, x, y, xLabel, yLabel }: { groups: Group[]; x: (e: ExecutionMetrics) => number | null; y: (e: ExecutionMetrics) => number | null; xLabel: string; yLabel: string }) {
  const points = groups.flatMap((g, i) => g.executions.flatMap((e) => { const a = x(e), b = y(e); return a != null && b != null ? [{ e, a, b, color: g.color ?? COLORS[i % COLORS.length], group: g.label }] : []; }));
  if (!points.length) return <p className="flex min-h-52 items-center justify-center text-sm text-muted">{xLabel} and {yLabel.toLowerCase()} must both be recorded.</p>;
  const maxX = Math.max(1e-6, ...points.map((p) => p.a)), maxY = Math.max(1e-6, ...points.map((p) => p.b));
  return <svg viewBox={PLOT_VIEWBOX} role="img" aria-label={`${yLabel} versus ${xLabel}`} className="w-full text-muted">
    {[0, .5, 1].map((v) => <g key={v}><line x1="52" x2="538" y1={200 - v * 175} y2={200 - v * 175} stroke="var(--border-soft)" /><text x="46" y={204 - v * 175} textAnchor="end" fill="currentColor" fontSize="15">{format(v * maxY)}</text><text x={52 + v * 486} y="219" textAnchor={tickAnchor(v)} fill="currentColor" fontSize="15">{format(v * maxX)}</text></g>)}
    <text x="295" y="237" textAnchor="middle" fill="currentColor" fontSize="16">{xLabel}</text>
    {points.map((p) => <a key={`${p.group}:${p.e.execution_id}`} href={p.e.trial_id ? `/trials/${p.e.trial_id}` : undefined}><circle cx={52 + p.a / maxX * 486} cy={200 - p.b / maxY * 175} r="4.5" fill={p.color} fillOpacity=".75"><title>{`${p.group}\n${p.e.task_name ?? "Task name unavailable"}\n${xLabel}: ${format(p.a)}\n${yLabel}: ${format(p.b)}`}</title></circle></a>)}
  </svg>;
}

/** A panel whose charts switch by tab, each tab carrying its own calculation note. */
export function Tabbed({ title, tabs }: { title: string; tabs: { key: string; label: string; detail: string; method?: string; render: () => ReactNode }[] }) {
  const [active, setActive] = useState(tabs[0].key);
  const tab = tabs.find((t) => t.key === active) ?? tabs[0];
  return <section className="paper min-w-0 rounded-xl border border-border-soft p-5">
    <div role="tablist" aria-label={title} className="mb-4 flex flex-wrap gap-1">{tabs.map((t) => <button key={t.key} type="button" role="tab" aria-selected={t.key === tab.key} onClick={() => setActive(t.key)} className={`rounded-lg px-3 py-1.5 text-xs ${t.key === tab.key ? "bg-accent-dim font-semibold text-accent" : "text-muted hover:text-text"}`}>{t.label}</button>)}</div>
    <h3 className="text-sm font-semibold">{tab.label}<Method text={tab.method ?? tab.detail} /></h3><p className="mb-5 mt-1 text-xs text-muted">{tab.detail}</p>{tab.render()}
  </section>;
}
