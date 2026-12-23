"use client";

import { createContext, useContext, useEffect, useRef, useState, type RefObject } from "react";
import type { Model } from "./board-model";

/** The box *el* scrolls up and down in, none when the window does; a frame that only scrolls sideways holds nothing taller than itself. */
function scrollingBox(el: HTMLElement): HTMLElement | null {
  for (let box = el.parentElement; box; box = box.parentElement) {
    if (box.scrollHeight > box.clientHeight && /auto|scroll/.test(getComputedStyle(box).overflowY)) return box;
  }
  return null;
}

/** Whether *box* has come within *ahead* px of the screen; at once without IntersectionObserver (tests, old browsers). */
export function useNearScreen(box: RefObject<HTMLElement | null>, ahead = 400): boolean {
  const [near, setNear] = useState(() => typeof IntersectionObserver === "undefined");
  useEffect(() => {
    const el = box.current;
    if (!el || near) return;
    const root = scrollingBox(el);
    // The margin widens the observer's own root only, so it has to be the box the page scrolls in.
    // Review finding (a box not yet taller than its frame leaves the window as root), shown invalid: a board's cards mount
    // together, so the box overflows by then; all 152 observers of six local loads had it (2026-12-23).
    const io = new IntersectionObserver((entries) => { if (entries.some((e) => e.isIntersecting)) setNear(true); }, { root, rootMargin: `${ahead}px 0px` });
    io.observe(el);
    return () => io.disconnect();
  }, [box, near, ahead]);
  return near;
}

/** How a card asks the drawn board for the parts loaded after its first view, why they could not be read, and the board
    with its task *values* once they are here, for a card that drew its chart before them. */
export const LaterValues = createContext<{ ask: () => void; error?: string; values?: Model }>({ ask: () => {} });

/** How far ahead of the screen the values are asked for: at 1,000 px/s on the live page the line stood on screen for a median
    of 768 ms from 658 px ahead and not at all from 1,316 px (2026-12-23). In pixels, so a taller window asks no further ahead. */
const VALUES_AHEAD = 1300;
/** The line in place of what *name* will draw; coming near the screen, or out of a fold opened there, it asks for the values. */
export function LaterLine({ name }: { name: string }) {
  const { ask, error } = useContext(LaterValues);
  const line = useRef<HTMLParagraphElement>(null);
  const near = useNearScreen(line, VALUES_AHEAD);
  useEffect(() => { if (near) ask(); }, [near, ask]);
  return error ? <p ref={line} role="alert" className="text-sm text-warn">{`Could not load the ${name}: ${error}`}</p>
    : <p ref={line} role="status" className="text-sm text-text">{`Loading ${name}…`}</p>;
}
