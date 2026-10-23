"use client";

import { useEffect, useState, useSyncExternalStore, type CSSProperties, type RefObject } from "react";

/** The narrowest each side may get by default; a row passes its own `minmax` column floors. */
const DEFAULT_FLOORS = { left: 360, right: 400 };
const KEY_STEP = 2;

/** Restore browser preferences after hydration, with no server-side storage access. */
function subscribeStorage(onChange: () => void) {
  window.addEventListener("storage", onChange);
  return () => window.removeEventListener("storage", onChange);
}

/** The left pane's saved share of a two-pane row, in percent; null keeps the page's default split. */
export function usePaneShare(storageKey: string, floors = DEFAULT_FLOORS) {
  const saved = useSyncExternalStore(subscribeStorage, () => {
    try {
      const stored = localStorage.getItem(storageKey);
      const value = stored === null ? NaN : Number(stored);
      return Number.isFinite(value) ? value : null;
    } catch {
      return null;
    }
  }, () => null);
  const [draft, setDraft] = useState<number | null | undefined>(undefined);
  const share = draft === undefined ? saved : draft;

  /** Store only a numeric layout preference; blocked storage does not disable resizing. */
  function setShare(next: number | null) {
    setDraft(next);
    try {
      if (next === null) localStorage.removeItem(storageKey);
      else localStorage.setItem(storageKey, String(next));
    } catch {
      // The current split stays usable without a saved preference.
    }
  }

  /** The row's style: the column floors its grid reads, and the saved `--pane-left` width,
      capped so the right pane keeps its floor and the 1px divider at any row width. */
  const style = {
    "--pane-floor-left": `${floors.left}px`,
    "--pane-floor-right": `${floors.right}px`,
    ...(share === null ? {} : { "--pane-left": `min(${share}%, calc(100% - ${floors.right + 1}px))` }),
  } as CSSProperties;
  return { share, setShare, style };
}

/** Keep *percent* inside the row so neither pane drops under its column floor. */
function clampShare(percent: number, rowWidth: number, floors: { left: number; right: number }): number {
  if (rowWidth <= 0) return percent;
  const low = (floors.left / rowWidth) * 100;
  const high = 100 - (floors.right / rowWidth) * 100;
  return Math.round(Math.max(low, Math.min(high, percent)) * 10) / 10;
}

/** The draggable line between two side-by-side panes; double-click restores the default split. */
export function PaneResizer({ rowRef, share, onShare, label, floors = DEFAULT_FLOORS }: {
  rowRef: RefObject<HTMLElement | null>;
  share: number | null;
  onShare: (next: number | null) => void;
  label: string;
  /** Each pane's minimum width in pixels, the floors of the row's grid columns. */
  floors?: { left: number; right: number };
}) {
  const [rowWidth, setRowWidth] = useState(0);
  // Track the row's width so the announced range is the one the floors allow; passive, since the
  // parent attaches the row ref after its children's layout effects run.
  useEffect(() => {
    const row = rowRef.current;
    if (!row) return;
    setRowWidth(row.getBoundingClientRect().width);
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => setRowWidth(row.getBoundingClientRect().width));
    observer.observe(row);
    return () => observer.disconnect();
  }, [rowRef]);

  /** The share under *clientX*, measured against the row's current box. */
  function shareAt(clientX: number): number | null {
    const row = rowRef.current?.getBoundingClientRect();
    if (!row || row.width <= 0) return null;
    return clampShare(((clientX - row.left) / row.width) * 100, row.width, floors);
  }

  /** The share the left pane has now, saved or as laid out. */
  function currentShare(): number {
    if (share !== null) return share;
    const row = rowRef.current?.getBoundingClientRect();
    const left = rowRef.current?.firstElementChild?.getBoundingClientRect();
    return row && left && row.width > 0 ? (left.width / row.width) * 100 : 50;
  }

  return (
    <div
      role="separator"
      tabIndex={0}
      aria-label={label}
      aria-orientation="vertical"
      aria-valuemin={Math.round(clampShare(0, rowWidth, floors))}
      aria-valuemax={Math.round(clampShare(100, rowWidth, floors))}
      aria-valuenow={share === null ? undefined : Math.round(share)}
      aria-valuetext={share === null ? "default split" : undefined}
      title="Drag to resize the panes. Arrow keys resize; double-click or Enter resets."
      className="relative z-10 hidden touch-none cursor-col-resize bg-border hover:bg-accent focus-visible:bg-accent focus-visible:outline-none lg:block"
      onPointerDown={(event) => {
        if (event.button !== 0) return;
        event.preventDefault();
        event.currentTarget.focus();
        event.currentTarget.setPointerCapture(event.pointerId);
      }}
      onPointerMove={(event) => {
        if (!event.currentTarget.hasPointerCapture(event.pointerId)) return;
        const next = shareAt(event.clientX);
        if (next !== null) onShare(next);
      }}
      onPointerUp={(event) => {
        if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId);
      }}
      onDoubleClick={() => onShare(null)}
      onKeyDown={(event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          onShare(null);
          return;
        }
        const step = event.key === "ArrowLeft" ? -KEY_STEP : event.key === "ArrowRight" ? KEY_STEP : 0;
        if (!step) return;
        event.preventDefault();
        const width = rowRef.current?.getBoundingClientRect().width ?? 0;
        onShare(clampShare(currentShare() + step, width, floors));
      }}
    >
      {/* A wider grab area than the 1px line itself. */}
      <span aria-hidden="true" className="absolute inset-y-0 -left-1.5 -right-1.5" />
    </div>
  );
}
