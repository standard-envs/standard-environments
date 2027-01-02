import type { ReactNode } from "react";
import type { FigureOf, KeyItem, View } from "./chart-primitives";

/** Widen just this card when the current lineup has nothing to display. */
export function OutsideLineup({ v }: { v: View }) {
  return <p className="flex flex-wrap items-baseline gap-x-2 text-sm text-muted">
    {v.lineup.length ? "Values are available outside your lineup." : "Your lineup is empty. Other groups have values."}
    <button type="button" className="text-accent underline" onClick={v.showAll}>Show all</button>
  </p>;
}

/** Lineup run groups a card draws nothing for, each with its count when it was recorded on too little to draw. */
export function NoValue({ v, ids, thin = {} }: { v: View; ids: readonly string[]; thin?: Record<string, string> }) {
  return ids.length ? <p className="text-xs text-muted">No value here for: {ids.map((id) => (thin[id] ? `${v.m.label[id]} (${thin[id]})` : v.m.label[id])).join(", ")}.</p> : null;
}

/** A table header cell's classes; a numeric column adds `text-right`. */
export const TH = "px-2 py-1.5 text-left font-medium text-muted";
/** A numeric table cell's classes; a figure never breaks over lines. */
export const TD = "px-2 py-1.5 text-right font-mono tabular-nums whitespace-nowrap";
/** A column's heading: plain over figures, `{ words }` over a column of words. */
export type Head = ReactNode | { words: string };
/** Whether *head* marks its column as words. */
const isWords = (head: Head): head is { words: string } => typeof head === "object" && head !== null && "words" in head;
/** What *head* prints. */
export const headText = (head: Head): ReactNode => (isWords(head) ? head.words : head);
/** Whether column *i*, headed *head*, holds figures, which read from the right; the first column and words read from the left. */
const figures = (head: Head, i: number) => i > 0 && !isWords(head);
/** A header cell's classes for column *i*, headed *head*. */
export const headClass = (head: Head, i: number) => (figures(head, i) ? `${TH} text-right` : TH);
/** A body cell's classes for column *i*, headed *head*. */
export const cellClass = (head: Head, i: number) => (!i ? "px-2 py-1.5" : figures(head, i) ? TD : "px-2 py-1.5 text-left font-mono tabular-nums");

/** A toggle chip's classes, pressed or not; *tight* pads it less, for a long row of chips, and *muted* keeps it grey when pressed. */
export const chip = (on: boolean, { tight = false, muted = false }: { tight?: boolean; muted?: boolean } = {}) =>
  `rounded-full font-medium text-xs ${tight ? "px-1.5 py-px" : "px-2 py-0.5"} ${on ? `inset-ring-1 inset-ring-accent bg-accent-dim ${muted ? "text-muted" : "text-accent"}` : "bg-elev2 text-muted"}`;

/** A run group's colour swatch and label, as a table column heads it. */
export function Swatch({ v, id, title }: { v: View; id: string; title?: string }) {
  return <span className="inline-flex items-center gap-1.5" title={title}><i className="inline-block h-2.5 w-2.5 rounded-sm" style={{ background: v.colorOf(id) ?? "transparent" }} />{v.m.label[id]}</span>;
}

/** The one value a chart would have drawn, named *label*: its values in large type, whose they are, and the hover card's other
    lines. A click on the run group's name calls *onPick*, as one on its bar does. */
export function Figure({ v, of, label, onPick }: { v: View; of: FigureOf; label: string; onPick: (key: string) => void }) {
  const { config } = of;
  const name = <><i className="inline-block h-2.5 w-2.5 shrink-0 rounded-sm" style={{ background: of.color ?? v.T.grey }} />{of.name}</>;
  return <div role="group" aria-label={label} className="space-y-2 pb-2">
    <dl className="flex flex-wrap gap-x-8 gap-y-2">{of.values.map(([k, x]) =>
      <div key={k}><dt className="text-xs text-muted">{k}</dt><dd className="text-3xl font-semibold">{x}</dd></div>)}</dl>
    <p className="text-sm">{config ? <button type="button" aria-pressed={v.lineup.includes(config)} className="inline-flex items-center gap-1.5 hover:underline" onClick={() => onPick(config)}>{name}</button>
      : <span className="inline-flex items-center gap-1.5">{name}</span>}{of.under ? <span className="ml-2 text-xs text-muted">{of.under}</span> : null}</p>
    {of.lines.length ? <dl className="grid w-fit grid-cols-[auto_auto] gap-x-4 gap-y-0.5 text-xs">{of.lines.map(([k, x]) =>
      <div key={k} className="contents"><dt className="text-muted">{k}</dt><dd className="font-mono">{x}</dd></div>)}</dl> : null}
  </div>;
}

/** A table: a header row and rows of cells, the first and word columns left-aligned, a muted row greyed. */
export function Table({ head, rows }: { head: Head[]; rows: { key: string; cells: ReactNode[]; muted?: boolean }[] }) {
  return <div className="table-scroll overflow-x-auto"><table className="w-full text-sm">
    <thead><tr className="border-b border-border-soft">{head.map((h, i) => <th key={i} className={headClass(h, i)}>{headText(h)}</th>)}</tr></thead>
    <tbody>{rows.map((r) => <tr key={r.key} className={`border-b border-border-soft ${r.muted ? "text-muted" : ""}`}>
      {r.cells.map((c, i) => <td key={i} className={cellClass(head[i], i)}>{c}</td>)}</tr>)}</tbody>
  </table></div>;
}

/** The key under a chart, for marks its legend does not name: a dashed line or a hollow dot, each with what it means. */
export function ChartKey({ items }: { items: KeyItem[] }) {
  return <ul aria-label="Chart key" className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted">
    {items.map((k) => <li key={k.mark} className="inline-flex items-center gap-1.5">
      {k.mark === "dashed"
        ? <svg aria-hidden="true" width="22" height="6" className="shrink-0 text-text"><line x1="0" y1="3" x2="22" y2="3" stroke="currentColor" strokeWidth="1.6" strokeDasharray="6 4" /></svg>
        : <span aria-hidden="true" className="inline-block h-2.5 w-2.5 shrink-0 rounded-full border-[1.5px] border-current" />}
      {k.text}</li>)}
  </ul>;
}
