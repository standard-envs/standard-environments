"use client";

import { useState, type ReactNode } from "react";
import { fiveNumber, type ExecutionMetrics } from "@/data/observability";

export const COLORS = ["var(--accent)", "var(--warn)", "#b69cef", "#62c5a0", "#ed8cac"];

/** Compact labels retain the exact measurement in chart tooltips and tables. */
export function format(n: number | null, money = false): string {
  if (n == null) return "—";
  return money ? `$${n !== 0 && Math.abs(n) < .01 ? n.toPrecision(3) : n.toFixed(Math.abs(n) < 1 && n !== 0 ? 4 : 2)}` : Intl.NumberFormat(undefined, { notation: Math.abs(n) >= 10000 ? "compact" : "standard", maximumFractionDigits: 2 }).format(n);
}

/** Explain a calculation on pointer hover and keyboard focus. */
export function Method({ text }: { text: string }) {
  return <span className="group relative ml-2 inline-flex"><button type="button" aria-label={`Calculation: ${text}`} className="rounded-full border border-border-soft px-1.5 text-xs font-normal text-muted">i</button><span role="tooltip" className="pointer-events-none absolute left-0 top-6 z-30 hidden w-72 rounded-lg border border-border-soft bg-panel p-3 text-left text-xs font-normal leading-relaxed shadow-xl group-hover:block group-focus-within:block">{text}</span></span>;
}

/** One dashboard panel with consistent chart headings and denominators. */
export function Panel({ title, detail, method, children }: { title: string; detail: string; method?: string; children: ReactNode }) {
  return <section className="min-w-0 rounded-xl border border-border-soft bg-panel p-5"><h3 className="text-sm font-semibold">{title}<Method text={method ?? detail} /></h3><p className="mb-5 mt-1 text-xs text-muted">{detail}</p>{children}</section>;
}

export interface BarRow { label: string; value: number; color?: string; detail?: string; display?: string }

/** Selectable horizontal bars retain labels, numbers and keyboard access. */
export function Bars({ rows, maximum, onSelect, money = false, signed = false }: { money?: boolean; signed?: boolean; rows: BarRow[]; maximum?: number; onSelect?: (label: string) => void }) {
  const max = signed ? Math.max(maximum ?? 0, ...rows.map((r) => r.value)) : maximum ?? Math.max(.000001, ...rows.map((r) => r.value));
  const min = signed ? Math.min(0, ...rows.map((r) => r.value)) : 0;
  const span = max - min || 1;
  const zero = -min / span * 100;
  if (!rows.length) return <p className="flex min-h-40 items-center justify-center text-sm text-muted">No recorded observations for this chart.</p>;
  return <div className="space-y-3">{rows.map((r) => <button key={r.label} type="button" aria-label={`${r.label} ${r.display ?? format(r.value, money)}`} disabled={!onSelect} onClick={() => onSelect?.(r.label)} className="block w-full text-left disabled:cursor-default" title={r.detail ?? `${r.label}: ${r.value}`}>
    <span className="mb-1 flex justify-between gap-3 text-xs"><span className="truncate">{r.label}</span><span className="shrink-0 font-mono tabular-nums">{r.display ?? format(r.value, money)}</span></span>
    <span className="relative block h-2.5 overflow-hidden rounded-sm bg-background">{signed ? <span aria-hidden="true" className="absolute inset-y-0 w-px bg-border" style={{ left: `${zero}%` }} /> : null}<span className="block h-full rounded-sm transition-all" style={{ ...(signed ? { position: "absolute", left: `${Math.min(zero, (r.value - min) / span * 100)}%`, width: `${Math.abs(r.value) / span * 100}%` } : { width: `${max ? Math.max(0, r.value / max * 100) : 0}%` }), background: r.color ?? COLORS[0] }} /></span>
  </button>)}</div>;
}

/** Plot each scored trial against a measured resource, with direct evidence links. */
export function Scatter({ rows, x, label, money = false }: { rows: ExecutionMetrics[]; x: (e: ExecutionMetrics) => number | null; label: string; money?: boolean }) {
  const points = rows.flatMap((e) => { const value = x(e); return e.outcome === "scored" && e.reward != null && value != null ? [{ e, value }] : []; });
  if (!points.length) return <p className="flex min-h-52 items-center justify-center text-sm text-muted">Score and {label.toLowerCase()} must both be recorded.</p>;
  const maxX = Math.max(1e-6, ...points.map((p) => p.value));
  const minY = Math.min(0, ...points.map((p) => p.e.reward!));
  const maxY = Math.max(0, ...points.map((p) => p.e.reward!));
  const spanY = maxY - minY || 1;
  return <svg viewBox="0 0 560 240" role="img" aria-label={`Score versus ${label}`} className="w-full text-muted">
    {[0, .25, .5, .75, 1].map((v) => <g key={v}><line x1="42" x2="538" y1={200 - v * 175} y2={200 - v * 175} stroke="var(--border-soft)" /><text x="32" y={204 - v * 175} textAnchor="end" fill="currentColor" fontSize="10">{format(minY + v * spanY)}</text></g>)}
    {[0, .25, .5, .75, 1].map((v) => <text key={v} x={42 + v * 496} y="219" textAnchor="middle" fill="currentColor" fontSize="10">{format(v * maxX, money)}</text>)}
    <text x="290" y="239" textAnchor="middle" fill="currentColor" fontSize="11">{label}</text>
    {points.map(({ e, value }) => <a key={e.execution_id} href={e.trial_id ? `/trials/${e.trial_id}` : undefined} aria-label={`${e.task_name ?? e.task_id}: score ${e.reward}, ${label} ${value}`}><circle cx={42 + value / maxX * 496} cy={200 - (e.reward! - minY) / spanY * 175} r="5.5" fill={COLORS[0]} fillOpacity=".7" stroke="var(--panel)"><title>{`${e.task_name ?? e.task_id}\nScore: ${e.reward}\n${label}: ${value}`}</title></circle></a>)}
  </svg>;
}

export interface Group { label: string; executions: ExecutionMetrics[]; color?: string }

/** Five-number summary per group as a box, with every execution drawn as a linked dot. */
export function Distribution({ groups, value, label, money = false }: { groups: Group[]; value: (e: ExecutionMetrics) => number | null; label: string; money?: boolean }) {
  const rows = groups.map((g) => ({ ...g, points: g.executions.flatMap((e) => { const v = value(e); return v == null ? [] : [{ e, v }]; }) })).filter((g) => g.points.length);
  if (!rows.length) return <p className="flex min-h-40 items-center justify-center text-sm text-muted">No recorded observations for this chart.</p>;
  const max = Math.max(1e-6, ...rows.flatMap((g) => g.points.map((p) => p.v)));
  /** Map a measurement onto the plot width. */
  const x = (v: number) => 210 + v / max * 330;
  return <svg viewBox={`0 0 560 ${rows.length * 34 + 30}`} role="img" aria-label={`${label} distribution`} className="w-full text-muted">
    {[0, .5, 1].map((v) => <g key={v}><line x1={x(v * max)} x2={x(v * max)} y1="0" y2={rows.length * 34} stroke="var(--border-soft)" /><text x={x(v * max)} y={rows.length * 34 + 16} textAnchor="middle" fill="currentColor" fontSize="10">{format(v * max, money)}</text></g>)}
    {rows.map((g, i) => {
      const [lo, q1, med, q3, hi] = fiveNumber(g.points.map((p) => p.v))!;
      const y = i * 34 + 17;
      return <g key={g.label}><text x="200" y={y + 4} textAnchor="end" fill="currentColor" fontSize="11">{g.label.length > 32 ? `${g.label.slice(0, 31)}…` : g.label}<title>{g.label}</title></text>
        <line x1={x(lo)} x2={x(hi)} y1={y} y2={y} stroke="currentColor" />
        <rect x={x(q1)} y={y - 8} width={Math.max(1, x(q3) - x(q1))} height="16" fill={g.color ?? COLORS[0]} fillOpacity=".25" stroke={g.color ?? COLORS[0]}><title>{`${g.label}\nmin ${format(lo, money)} · p25 ${format(q1, money)} · median ${format(med, money)} · p75 ${format(q3, money)} · max ${format(hi, money)} · ${g.points.length} executions`}</title></rect>
        <line x1={x(med)} x2={x(med)} y1={y - 8} y2={y + 8} stroke={g.color ?? COLORS[0]} strokeWidth="2" />
        {g.points.map(({ e, v }) => <a key={e.execution_id} href={e.trial_id ? `/trials/${e.trial_id}` : undefined}><circle cx={x(v)} cy={y} r="3" fill={g.color ?? COLORS[0]}><title>{`${e.task_name ?? e.task_id}: ${format(v, money)}`}</title></circle></a>)}</g>;
    })}
  </svg>;
}

export interface Segment { label: string; color: string }

/** Stacked horizontal bars of mean composition, with the total printed beside each bar. */
export function Stacked({ rows, segments }: { segments: Segment[]; rows: { label: string; values: (number | null)[]; detail: string }[] }) {
  const shown = rows.filter((r) => r.values.some((v) => v != null));
  if (!shown.length) return <p className="flex min-h-40 items-center justify-center text-sm text-muted">No recorded observations for this chart.</p>;
  const max = Math.max(1e-6, ...shown.map((r) => r.values.reduce<number>((a, b) => a + (b ?? 0), 0)));
  return <div className="space-y-3">
    <div className="flex flex-wrap gap-4 text-xs">{segments.filter((_, i) => shown.some((r) => r.values[i] != null)).map((s) => <span key={s.label} className="flex items-center gap-2"><span className="h-2 w-4 rounded" style={{ background: s.color }} />{s.label}</span>)}</div>
    {shown.map((r) => { const total = r.values.reduce<number>((a, b) => a + (b ?? 0), 0); return <div key={r.label} title={r.detail}>
      <span className="mb-1 flex justify-between gap-3 text-xs"><span className="truncate">{r.label}</span><span className="shrink-0 font-mono tabular-nums">{format(total)}</span></span>
      <span className="flex h-3 overflow-hidden rounded-sm bg-background">{r.values.map((v, i) => v ? <span key={segments[i].label} aria-label={`${r.label} ${segments[i].label} ${format(v)}`} className="block h-full" style={{ width: `${v / max * 100}%`, background: segments[i].color }} /> : null)}</span>
    </div>; })}
  </div>;
}

/** One dot per execution on two measured axes, coloured by group, linked to its trial. */
export function XY({ groups, x, y, xLabel, yLabel }: { groups: Group[]; x: (e: ExecutionMetrics) => number | null; y: (e: ExecutionMetrics) => number | null; xLabel: string; yLabel: string }) {
  const points = groups.flatMap((g, i) => g.executions.flatMap((e) => { const a = x(e), b = y(e); return a != null && b != null ? [{ e, a, b, color: g.color ?? COLORS[i % COLORS.length], group: g.label }] : []; }));
  if (!points.length) return <p className="flex min-h-52 items-center justify-center text-sm text-muted">{xLabel} and {yLabel.toLowerCase()} must both be recorded.</p>;
  const maxX = Math.max(1e-6, ...points.map((p) => p.a)), maxY = Math.max(1e-6, ...points.map((p) => p.b));
  return <svg viewBox="0 0 560 240" role="img" aria-label={`${yLabel} versus ${xLabel}`} className="w-full text-muted">
    {[0, .5, 1].map((v) => <g key={v}><line x1="52" x2="538" y1={200 - v * 175} y2={200 - v * 175} stroke="var(--border-soft)" /><text x="46" y={204 - v * 175} textAnchor="end" fill="currentColor" fontSize="10">{format(v * maxY)}</text><text x={52 + v * 486} y="219" textAnchor="middle" fill="currentColor" fontSize="10">{format(v * maxX)}</text></g>)}
    <text x="295" y="237" textAnchor="middle" fill="currentColor" fontSize="11">{xLabel}</text>
    {points.map((p) => <a key={`${p.group}:${p.e.execution_id}`} href={p.e.trial_id ? `/trials/${p.e.trial_id}` : undefined}><circle cx={52 + p.a / maxX * 486} cy={200 - p.b / maxY * 175} r="4.5" fill={p.color} fillOpacity=".75"><title>{`${p.group}\n${p.e.task_name ?? p.e.task_id}\n${xLabel}: ${format(p.a)}\n${yLabel}: ${format(p.b)}`}</title></circle></a>)}
  </svg>;
}

/** A panel whose charts switch by tab, each tab carrying its own calculation note. */
export function Tabbed({ title, tabs }: { title: string; tabs: { key: string; label: string; detail: string; method?: string; render: () => ReactNode }[] }) {
  const [active, setActive] = useState(tabs[0].key);
  const tab = tabs.find((t) => t.key === active) ?? tabs[0];
  return <section className="min-w-0 rounded-xl border border-border-soft bg-panel p-5">
    <div role="tablist" aria-label={title} className="mb-4 flex flex-wrap gap-1">{tabs.map((t) => <button key={t.key} type="button" role="tab" aria-selected={t.key === tab.key} onClick={() => setActive(t.key)} className={`rounded-lg px-3 py-1.5 text-xs ${t.key === tab.key ? "bg-background font-semibold text-foreground" : "text-muted"}`}>{t.label}</button>)}</div>
    <h3 className="text-sm font-semibold">{tab.label}<Method text={tab.method ?? tab.detail} /></h3><p className="mb-5 mt-1 text-xs text-muted">{tab.detail}</p>{tab.render()}
  </section>;
}
