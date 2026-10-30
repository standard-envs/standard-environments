"use client";

import { GripHorizontal } from "lucide-react";
import { useEffect, useId, useRef, useState, useSyncExternalStore, type ReactNode, type RefObject } from "react";
import { Button } from "./ui/button";
import { cn } from "@/lib/utils";

const MAX_HEIGHT = 480;

/** Restore browser preferences after hydration, with no server-side storage access. */
function subscribeStorage(onChange: () => void) {
  window.addEventListener("storage", onChange);
  return () => window.removeEventListener("storage", onChange);
}

/** A saved band height in pixels, "auto" for natural height, or null for the view's default. */
type BandHeight = number | "auto" | null;

/** Keep benchmark setup reachable while giving the active workspace more room. */
export function BenchmarkDetails({ storageKey, defaultCollapsed = false, holdOpen = false, workspaceRef, children }: {
  storageKey: string;
  /** Start collapsed until the user opens or resizes the band in this view. */
  defaultCollapsed?: boolean;
  /** Show the content at its natural height while it needs the reader; saves nothing. */
  holdOpen?: boolean;
  workspaceRef?: RefObject<HTMLDivElement | null>;
  children: ReactNode;
}) {
  const detailsId = useId();
  const panel = useRef<HTMLDivElement>(null);
  const drag = useRef<{ pointerId: number; startY: number; height: number } | null>(null);
  const savedHeight = useSyncExternalStore(subscribeStorage, (): BandHeight => {
    try {
      const saved = localStorage.getItem(storageKey);
      if (saved === "auto") return "auto";
      const value = saved === null ? null : Number(saved);
      return value !== null && Number.isFinite(value) ? Math.max(0, Math.min(MAX_HEIGHT, value)) : null;
    } catch {
      return null;
    }
  }, () => null);
  const [draftHeight, setHeight] = useState<BandHeight | undefined>(undefined);
  // Each view keeps its own preference, so an unsaved draft does not follow a view switch.
  const [draftKey, setDraftKey] = useState(storageKey);
  if (draftKey !== storageKey) {
    setDraftKey(storageKey);
    setHeight(undefined);
  }
  const chosen = draftHeight === undefined ? savedHeight : draftHeight;
  const height = holdOpen ? "auto" : chosen ?? (defaultCollapsed ? 0 : "auto");
  const [measured, setMeasured] = useState(0);
  const [maximum, setMaximum] = useState(MAX_HEIGHT);
  const collapsed = height === 0;

  /** Bound the setup panel so short windows retain space for the active view. */
  useEffect(() => {
    /** Recompute the available details height after a viewport change. */
    function measureWindow() {
      const workspace = workspaceRef?.current;
      const available = workspace && panel.current
        ? workspace.getBoundingClientRect().height + panel.current.getBoundingClientRect().height - 400
        : window.innerHeight - 320;
      setMaximum(Math.max(0, Math.min(MAX_HEIGHT, available)));
    }
    measureWindow();
    window.addEventListener("resize", measureWindow);
    const observer = new ResizeObserver(measureWindow);
    const parent = panel.current?.parentElement;
    if (parent) observer.observe(parent);
    return () => {
      window.removeEventListener("resize", measureWindow);
      observer.disconnect();
    };
  }, [workspaceRef]);

  /** Report the rendered height for keyboard resizing, including naturally sized content. */
  useEffect(() => {
    const element = panel.current;
    if (!element) return;
    const observer = new ResizeObserver(() => setMeasured(Math.round(element.getBoundingClientRect().height)));
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  /** Store only a layout preference; blocked storage does not disable resizing. */
  function resize(next: BandHeight) {
    const value = typeof next === "number" ? Math.max(0, Math.min(maximum, next)) : next;
    setHeight(value);
    try {
      if (value === null) localStorage.removeItem(storageKey);
      else localStorage.setItem(storageKey, String(value));
    } catch {
      // The current layout remains usable without a saved preference.
    }
  }

  return (
    <>
      <div
        ref={panel}
        id={detailsId}
        className="shrink-0 overflow-y-auto"
        style={{ height: height === "auto" ? undefined : Math.min(height, maximum), maxHeight: maximum }}
        inert={collapsed}
        aria-hidden={collapsed || undefined}
      >
        {children}
      </div>
      {/* A band collapsed by its view's default shares the tab strip's free right end on wide screens. */}
      <div className={cn(
        "flex shrink-0 items-center gap-2 border-y border-border-soft bg-panel px-4",
        defaultCollapsed && collapsed && "lg:relative lg:z-10 lg:-mb-[42px] lg:ml-auto lg:h-[42px] lg:w-fit lg:border-0 lg:bg-transparent",
      )}>
        <div
          role="separator"
          tabIndex={0}
          aria-label="Benchmark details height"
          aria-orientation="horizontal"
          aria-controls={detailsId}
          aria-valuemin={0}
          aria-valuemax={maximum}
          aria-valuenow={measured}
          aria-valuetext={collapsed ? "Details hidden" : `${measured} pixels`}
          title="Drag up for more workspace. Arrow keys resize; Home hides details; End expands them."
          className="flex min-h-7 min-w-6 flex-1 touch-none cursor-row-resize items-center justify-center text-faint hover:text-accent focus-visible:outline-2 focus-visible:outline-accent"
          onPointerDown={(event) => {
            if (event.button !== 0) return;
            event.preventDefault();
            event.currentTarget.focus();
            event.currentTarget.setPointerCapture(event.pointerId);
            drag.current = { pointerId: event.pointerId, startY: event.clientY, height: panel.current?.getBoundingClientRect().height ?? 0 };
          }}
          onPointerMove={(event) => {
            const current = drag.current;
            if (current && current.pointerId === event.pointerId) resize(current.height + event.clientY - current.startY);
          }}
          onPointerUp={(event) => {
            if (drag.current?.pointerId !== event.pointerId) return;
            drag.current = null;
            event.currentTarget.releasePointerCapture(event.pointerId);
          }}
          onLostPointerCapture={() => { drag.current = null; }}
          onKeyDown={(event) => {
            const next = event.key === "Home" ? 0
              : event.key === "End" ? maximum
                : event.key === "ArrowUp" ? measured - 24
                  : event.key === "ArrowDown" ? measured + 24 : undefined;
            if (next === undefined) return;
            event.preventDefault();
            resize(next);
          }}
        >
          <GripHorizontal size={16} aria-hidden="true" />
        </div>
        <Button type="button" variant="ghost" size="sm" onClick={() => resize(collapsed ? (defaultCollapsed ? "auto" : null) : 0)}>
          {collapsed ? "Show details" : "Expand workspace"}
        </Button>
        <Button type="button" variant="ghost" size="sm" disabled={chosen === null} onClick={() => resize(null)}>
          Reset layout
        </Button>
      </div>
    </>
  );
}
