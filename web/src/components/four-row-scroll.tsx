"use client";

import { useLayoutEffect, useRef, useState, type ReactNode, type RefObject, type UIEventHandler } from "react";

/** A row's height plus the gap its list puts before it; table rows have no gap. */
function listedHeight(row: HTMLElement, index: number): number {
  const gap = index > 0 && row.parentElement ? Number.parseFloat(getComputedStyle(row.parentElement).rowGap) || 0 : 0;
  return row.getBoundingClientRect().height + gap;
}

/** Bound a table or list viewport to its header and first four rows, including wrapped content. */
export function FourRowScroll({ children, label, viewportRef, onScroll, rowSelector, rowHeight }: {
  children: ReactNode;
  label: string;
  viewportRef?: RefObject<HTMLDivElement | null>;
  onScroll?: UIEventHandler<HTMLDivElement>;
  rowSelector?: string;
  rowHeight?: (row: HTMLElement, index: number) => number;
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
      const header = table?.tHead?.getBoundingClientRect().height ?? 0;
      const scrollbar = element.offsetHeight - element.clientHeight;
      setHeight(header + rows.slice(0, 4).reduce((sum, row, index) => sum + (rowHeight?.(row, index) ?? listedHeight(row, index)), 0) + scrollbar);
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
  }, [children, ref, rowHeight, rowSelector]);
  return <div ref={ref} role="region" aria-label={label} tabIndex={0}
    onScroll={onScroll} className="min-w-0 overflow-auto" style={{ maxHeight: height }}>{children}</div>;
}
