"use client";

import { createContext, useContext, useEffect, useRef, useState, type RefObject } from "react";

/** The box *el* scrolls up and down in, none when the window does; a frame that only scrolls sideways holds nothing taller than itself. */
function scrollingBox(el: HTMLElement): HTMLElement | null {
  for (let box = el.parentElement; box; box = box.parentElement) {
    if (box.scrollHeight > box.clientHeight && /auto|scroll/.test(getComputedStyle(box).overflowY)) return box;
  }
  return null;
}

/** Whether *box* has come within 400 px of the screen, or within one screen height of it with *screenAhead*; at once
    without IntersectionObserver (tests, old browsers). */
export function useNearScreen(box: RefObject<HTMLElement | null>, screenAhead = false): boolean {
  const [near, setNear] = useState(() => typeof IntersectionObserver === "undefined");
  useEffect(() => {
    const el = box.current;
    if (!el || near) return;
    const root = scrollingBox(el);
    // Pixels, since browsers need not agree on which side of the root a percentage is taken from.
    const ahead = screenAhead ? (root ?? document.documentElement).clientHeight : 400;
    // The margin widens the observer's own root only, so it has to be the box the page scrolls in.
    // Review finding (a box not yet taller than its frame leaves the window as root), shown invalid: a board's cards mount
    // together, so the box overflows by then; all 152 observers of six local loads had it (2026-12-23).
    const io = new IntersectionObserver((entries) => { if (entries.some((e) => e.isIntersecting)) setNear(true); }, { root, rootMargin: `${ahead}px 0px` });
    io.observe(el);
    return () => io.disconnect();
  }, [box, near, screenAhead]);
  return near;
}

/** How a card asks the drawn board for the parts loaded after its first view, and why they could not be read. */
export const LaterValues = createContext<{ ask: () => void; error?: string }>({ ask: () => {} });

/** The line in place of what *name* will draw; coming near the screen, or out of a fold opened there, it asks for the values. */
export function LaterLine({ name }: { name: string }) {
  const { ask, error } = useContext(LaterValues);
  const line = useRef<HTMLParagraphElement>(null);
  // One screen height: at 400 px the line stood on screen for about half a second at 50 Mbps (measured 2026-12-23).
  const near = useNearScreen(line, true);
  useEffect(() => { if (near) ask(); }, [near, ask]);
  return error ? <p ref={line} role="alert" className="text-sm text-warn">{`Could not load the ${name}: ${error}`}</p>
    : <p ref={line} role="status" className="text-sm text-text">{`Loading ${name}…`}</p>;
}
