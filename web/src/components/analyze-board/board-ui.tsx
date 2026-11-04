import type { ReactNode } from "react";
import type { View } from "./board-charts";

/** A table header cell's classes; a numeric column adds `text-right`. */
export const TH = "px-2 py-1.5 text-left font-medium text-muted";
/** A numeric table cell's classes. */
export const TD = "px-2 py-1.5 text-right font-mono tabular-nums";

/** A toggle chip's classes, pressed or not. */
export const chip = (on: boolean) => `rounded border px-2 py-0.5 text-xs ${on ? "border-accent bg-accent-dim text-text" : "border-border-soft text-muted"}`;

/** A run group's colour swatch and label, as a table column heads it. */
export function Swatch({ v, id, title }: { v: View; id: string; title?: string }) {
  return <span className="inline-flex items-center gap-1.5" title={title}><i className="inline-block h-2.5 w-2.5 rounded-sm" style={{ background: v.colorOf(id) ?? "transparent" }} />{v.m.label[id]}</span>;
}

/** A table: a header row and rows of cells, the first column left-aligned, a muted row greyed. */
export function Table({ head, rows }: { head: ReactNode[]; rows: { key: string; cells: ReactNode[]; muted?: boolean }[] }) {
  return <div className="overflow-x-auto"><table className="w-full text-sm">
    <thead><tr className="border-b border-border-soft">{head.map((h, i) => <th key={i} className={i ? `${TH} text-right` : TH}>{h}</th>)}</tr></thead>
    <tbody>{rows.map((r) => <tr key={r.key} className={`border-b border-border-soft ${r.muted ? "text-muted" : ""}`}>
      {r.cells.map((c, i) => <td key={i} className={i ? TD : "px-2 py-1.5"}>{c}</td>)}</tr>)}</tbody>
  </table></div>;
}
