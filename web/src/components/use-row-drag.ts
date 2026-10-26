"use client";

import { useState, type DragEvent, type HTMLAttributes } from "react";

import { dropIndex } from "@/lib/reorder";
import { cn } from "@/lib/utils";

/** Where the dragged row would land: before or after the row with this id. */
type DropTarget = { readonly id: string; readonly after: boolean };

/** Native drag and drop over table rows: a grip starts the drag, a row takes the drop
 * before or after itself by its midpoint, and `onMove` gets the id and its new index. */
export function useRowDrag({
  order,
  onMove,
  disabled = false,
}: {
  order: readonly string[];
  onMove: (id: string, toIndex: number) => void;
  disabled?: boolean;
}) {
  // Set only by a grip's dragstart, so a dragged file or another page's drag is never accepted.
  const [dragging, setDragging] = useState<string | null>(null);
  const [target, setTarget] = useState<DropTarget | null>(null);

  /** Clears the drag and its drop line. */
  function reset() {
    setDragging(null);
    setTarget(null);
  }

  /** Attributes for the grip of row `id`; a held table (or a disabled fieldset) refuses the drag. */
  function gripProps(id: string): HTMLAttributes<HTMLElement> & { draggable: boolean } {
    return {
      draggable: !disabled,
      onDragStart: (event) => {
        if (disabled || event.currentTarget.closest("fieldset:disabled")) {
          event.preventDefault();
          return;
        }
        // Firefox starts a drag only with data set; the whole row is shown as the drag image.
        event.dataTransfer?.setData("text/plain", id);
        if (event.dataTransfer) event.dataTransfer.effectAllowed = "move";
        const row = event.currentTarget.closest("tr");
        if (row) event.dataTransfer?.setDragImage?.(row, 16, 16);
        setDragging(id);
      },
      onDragEnd: reset,
    };
  }

  /** Attributes for a row of `id`: its main row, or the expansion row under it, which counts
   * as after it. `expanded` says the main row has an expansion, which then draws the after line. */
  function rowProps(
    id: string,
    part: "row" | "expansion",
    expanded: boolean,
  ): HTMLAttributes<HTMLTableRowElement> & Record<`data-${string}`, string | undefined> {
    if (dragging === null) return {};
    /** Where a drop on this row lands, from the pointer's height over it. */
    const landing = (event: DragEvent<HTMLTableRowElement>): DropTarget => {
      if (part === "expansion") return { id, after: true };
      const box = event.currentTarget.getBoundingClientRect();
      return { id, after: event.clientY > box.top + box.height / 2 };
    };
    const shown = target?.id === id ? target : null;
    // A before line sits on the main row; an after line on the last row drawn for this id.
    const lastPart = expanded ? "expansion" : "row";
    let edge: "before" | "after" | undefined;
    if (shown && !shown.after && part === "row") edge = "before";
    else if (shown?.after && part === lastPart) edge = "after";
    const source = dragging === id;
    return {
      "data-dragging": source ? "" : undefined,
      "data-drop-edge": edge,
      className: cn(
        source && "opacity-40",
        edge === "before" && "shadow-[inset_0_2px_0_0_var(--accent)]",
        edge === "after" && "shadow-[inset_0_-2px_0_0_var(--accent)]",
      ),
      onDragOver: (event) => {
        event.preventDefault();
        if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
        const next = landing(event);
        if (next.id !== target?.id || next.after !== target.after) setTarget(next);
      },
      onDragLeave: (event) => {
        // A move onto another row redraws the line on its dragover; leaving the table body clears it.
        if (!event.currentTarget.parentElement?.contains(event.relatedTarget as Node | null)) setTarget(null);
      },
      onDrop: (event) => {
        event.preventDefault();
        const { after } = landing(event);
        onMove(dragging, dropIndex(order, dragging, id, after));
        reset();
      },
    };
  }

  return { gripProps, rowProps };
}
