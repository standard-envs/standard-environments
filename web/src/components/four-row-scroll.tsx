"use client";

import { useLayoutEffect, useRef, useState, type ReactNode, type RefObject, type UIEventHandler } from "react";

/** Bound a table viewport to its header and first four rows, including wrapped content. */
export function FourRowScroll({ children, label, viewportRef, onScroll }: { children: ReactNode; label: string; viewportRef?: RefObject<HTMLDivElement | null>; onScroll?: UIEventHandler<HTMLDivElement> }) {
  const ownRef = useRef<HTMLDivElement>(null);
  const ref = viewportRef ?? ownRef;
  const [height, setHeight] = useState<number>();
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) return;
    /** Measure direct table rows so nested round tables do not count as outer rows. */
    const measure = () => {
      const table = element.querySelector("table");
      const rows = table ? Array.from(table.tBodies[0]?.rows ?? []) : [];
      if (!table || !rows?.length) return;
      const header = table.tHead?.getBoundingClientRect().height ?? 0;
      const scrollbar = element.offsetHeight - element.clientHeight;
      setHeight(header + rows.slice(0, 4).reduce((sum, row) => sum + row.getBoundingClientRect().height, 0) + scrollbar);
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    const table = element.querySelector("table");
    if (table) observer.observe(table);
    observer.observe(element);
    return () => observer.disconnect();
  }, [children, ref]);
  return <div ref={ref} role="region" aria-label={label} tabIndex={0}
    onScroll={onScroll} className="overflow-auto" style={{ maxHeight: height }}>{children}</div>;
}
