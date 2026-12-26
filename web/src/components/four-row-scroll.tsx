"use client";

import { useLayoutEffect, useRef, useState, type ReactNode, type RefObject, type UIEventHandler } from "react";

/** The gap a row's list puts before it; the first row and table rows have none. */
export function rowGapBefore(row: HTMLElement, index: number): number {
  return index > 0 && row.parentElement ? Number.parseFloat(getComputedStyle(row.parentElement).rowGap) || 0 : 0;
}

/** A row's height plus the gap before it, the default a list's viewport measures. */
export function listedHeight(row: HTMLElement, index: number): number {
  return row.getBoundingClientRect().height + rowGapBefore(row, index);
}

/** A row's height plus every row after it up to the next one carrying the *leader* attribute. */
export function heightWithDetailRows(row: HTMLElement, leader: string): number {
  let height = row.getBoundingClientRect().height;
  for (let next = row.nextElementSibling; next instanceof HTMLElement && !next.hasAttribute(leader); next = next.nextElementSibling) {
    height += next.getBoundingClientRect().height;
  }
  return height;
}

/** Group responsive grid cards into visual rows and measure the first *shown* rows plus list padding. */
function gridHeight(container: HTMLElement | null, rows: readonly HTMLElement[], shown: number): number {
  const tracks: { height: number; top: number; prevLeft: number }[] = [];
  for (const row of rows) {
    const rect = row.getBoundingClientRect();
    const last = tracks.at(-1);
    if (last && Math.abs(rect.top - last.top) <= 1 && rect.left > last.prevLeft) {
      last.height = Math.max(last.height, rect.height);
      last.prevLeft = rect.left;
    } else {
      tracks.push({ height: rect.height, top: rect.top, prevLeft: rect.left });
    }
  }
  const style = container ? getComputedStyle(container) : null;
  const gap = style ? Number.parseFloat(style.rowGap) || 0 : 0;
  const padTop = style ? Number.parseFloat(style.paddingTop) || 0 : 0;
  const padBottom = style ? Number.parseFloat(style.paddingBottom) || 0 : 0;
  const visible = tracks.slice(0, shown);
  // Keep bottom padding only when all rows fit so an overflowing grid does not peek row N+1.
  return (
    padTop +
    visible.reduce((sum, track) => sum + track.height, 0) +
    Math.max(0, visible.length - 1) * gap +
    (tracks.length <= shown ? padBottom : 0)
  );
}

/** Default visible row count shared with callers that prioritize rows for reading. */
export const FOUR_ROW_SCROLL_DEFAULT_ROWS = 4;

/** Bound a table or list viewport to its header and first *rows* rows (four unless named),
 * including wrapped content. */
export function FourRowScroll({ children, label, viewportRef, onScroll, rowSelector, rowHeight, grid = false, rows: shown = FOUR_ROW_SCROLL_DEFAULT_ROWS }: {
  children: ReactNode;
  label: string;
  viewportRef?: RefObject<HTMLDivElement | null>;
  onScroll?: UIEventHandler<HTMLDivElement>;
  rowSelector?: string;
  rowHeight?: (row: HTMLElement, index: number) => number;
  grid?: boolean;
  rows?: number;
}) {
  const ownRef = useRef<HTMLDivElement>(null);
  const ref = viewportRef ?? ownRef;
  const [height, setHeight] = useState<number>();
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) return;
    /** Measure the shared header and direct summary or trial rows in the viewport. */
    const measure = () => {
      const table = element.querySelector("table");
      const rows = rowSelector
        ? Array.from(element.querySelectorAll<HTMLElement>(rowSelector))
        : Array.from(table?.tBodies[0]?.rows ?? []);
      if ((!table && !rowSelector) || !rows.length) return;
      // A visible caption scrolls with the table, so it counts as part of the header.
      const header = (table?.caption?.getBoundingClientRect().height ?? 0) + (table?.tHead?.getBoundingClientRect().height ?? 0);
      const scrollbar = element.offsetHeight - element.clientHeight;
      const bodyHeight = grid && !table
        ? gridHeight(rows[0].parentElement, rows, shown)
        : rows.slice(0, shown).reduce((sum, row, index) => sum + (rowHeight?.(row, index) ?? listedHeight(row, index)), 0);
      setHeight(header + bodyHeight + scrollbar);
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    const table = element.querySelector("table");
    const rowsContainer = rowSelector ? element.querySelector<HTMLElement>(rowSelector)?.parentElement : null;
    const content = table ?? rowsContainer;
    if (content) observer.observe(content);
    observer.observe(element);
    return () => observer.disconnect();
  }, [children, grid, ref, rowHeight, rowSelector, shown]);
  return <div ref={ref} role="region" aria-label={label} tabIndex={0}
    onScroll={onScroll} className="min-w-0 overflow-auto" style={{ maxHeight: height }}>{children}</div>;
}
