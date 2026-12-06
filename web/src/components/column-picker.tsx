"use client";

import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";

/** A column the viewer can show or hide. */
export interface PickableColumn {
  readonly id: string;
  readonly heading: string;
}

/** A Columns button opening a checklist of *columns*, each ticked unless its id is in *hidden*. */
export function ColumnPicker({
  columns,
  hidden,
  onToggle,
}: {
  columns: readonly PickableColumn[];
  hidden: readonly string[];
  onToggle: (id: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const hiddenCount = columns.filter(/** Count a hidden id only while a column still carries it. */ ({ id }) => hidden.includes(id)).length;
  useEffect(() => {
    if (!open) return;
    /** Close on Escape or on a press outside the picker, wherever focus sits. */
    const close = (event: KeyboardEvent | MouseEvent) => {
      const outside = event instanceof MouseEvent && !root.current?.contains(event.target as Node);
      if (outside || (event instanceof KeyboardEvent && event.key === "Escape")) setOpen(false);
    };
    document.addEventListener("mousedown", close);
    document.addEventListener("keydown", close);
    return /** Remove the close observers. */ () => {
      document.removeEventListener("mousedown", close);
      document.removeEventListener("keydown", close);
    };
  }, [open]);
  return (
    <div ref={root} className="relative">
      <Button type="button" size="sm" aria-expanded={open} onClick={/** Open or close the checklist. */ () => setOpen(!open)}>
        {hiddenCount ? `Columns (${hiddenCount} hidden)` : "Columns"}
      </Button>
      {open ? (
        <div role="group" aria-label="Columns shown" className="absolute right-0 z-20 mt-1 grid min-w-44 gap-1.5 rounded-lg border border-border bg-panel p-3 shadow-lg">
          {columns.map(/** One tick box per column. */ ({ id, heading }) => (
            <label key={id} className="flex items-center gap-2 whitespace-nowrap">
              <input type="checkbox" checked={!hidden.includes(id)} onChange={/** Report this column's tick. */ () => onToggle(id)} />
              {heading}
            </label>
          ))}
        </div>
      ) : null}
    </div>
  );
}
