"use client";

import { GripVertical } from "lucide-react";
import { useEffect, useRef, useState, type RefObject } from "react";
import styles from "./conversation.module.css";

const MIN_WIDTH = 240;
const MAX_WIDTH = 512;
const CHAT_MIN_WIDTH = 360;
const DIVIDER_WIDTH = 12;

/** Share the container breakpoint and reserve usable chat width when resizing selection.
    The preferred width is owned by the caller so it outlives one conversation. */
export function useSelectorLayout(layout: RefObject<HTMLDivElement | null>, preferredWidth: number, setPreferredWidth: (width: number) => void) {
  const [containerWidth, setContainerWidth] = useState<number | null>(null);
  const maximum = Math.max(MIN_WIDTH, Math.min(MAX_WIDTH, (containerWidth ?? 1000) - CHAT_MIN_WIDTH - DIVIDER_WIDTH));
  const width = Math.min(preferredWidth, maximum);

  /** Measure the actual workspace, including the floating panel's width changes. */
  useEffect(() => {
    if (!layout.current || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(([entry]) => setContainerWidth(entry.contentRect.width));
    observer.observe(layout.current);
    return () => observer.disconnect();
  }, [layout]);

  /** Clamp pointer and keyboard requests to the current available workspace. */
  function resize(next: number) {
    setPreferredWidth(Math.max(MIN_WIDTH, Math.min(maximum, next)));
  }

  return { compact: containerWidth !== null && containerWidth < 760, width, maximum, resize };
}

/** Resize the selection rail using a captured pointer or the keyboard. */
export function SelectorDivider({ ref, controlsId, hidden, width, maximum, resize }: {
  ref: RefObject<HTMLDivElement | null>;
  controlsId: string;
  hidden: boolean;
  width: number;
  maximum: number;
  resize: (next: number) => void;
}) {
  const drag = useRef<{ pointerId: number; startX: number; width: number } | null>(null);
  return (
    <div
      ref={ref}
      role="separator"
      tabIndex={0}
      hidden={hidden}
      aria-label="Selection panel width"
      aria-orientation="vertical"
      aria-controls={controlsId}
      aria-valuemin={MIN_WIDTH}
      aria-valuemax={maximum}
      aria-valuenow={width}
      aria-valuetext={`${Math.round(width)} pixels`}
      title="Drag to resize selection. Left and right arrows resize; Home narrows; End widens."
      className={styles.selectorDivider}
      onPointerDown={(event) => {
        if (event.button !== 0) return;
        event.preventDefault();
        event.currentTarget.focus();
        event.currentTarget.setPointerCapture(event.pointerId);
        drag.current = { pointerId: event.pointerId, startX: event.clientX, width };
      }}
      onPointerMove={(event) => {
        const current = drag.current;
        if (current?.pointerId === event.pointerId) resize(current.width + event.clientX - current.startX);
      }}
      onPointerUp={(event) => {
        if (drag.current?.pointerId !== event.pointerId) return;
        drag.current = null;
        event.currentTarget.releasePointerCapture(event.pointerId);
      }}
      onPointerCancel={() => { drag.current = null; }}
      onLostPointerCapture={() => { drag.current = null; }}
      onKeyDown={(event) => {
        let next: number;
        switch (event.key) {
          case "Home":
            next = MIN_WIDTH;
            break;
          case "End":
            next = maximum;
            break;
          case "ArrowLeft":
            next = width - 24;
            break;
          case "ArrowRight":
            next = width + 24;
            break;
          default:
            return;
        }
        event.preventDefault();
        resize(next);
      }}
    >
      <GripVertical size={16} aria-hidden="true" />
    </div>
  );
}
