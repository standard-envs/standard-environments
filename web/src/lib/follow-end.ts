// A view that follows its newest line: the Live log, the launcher log and the Transcript tab share these rules.

/** Where a view's box was at its last scroll, ours or the reader's; start it at Infinity. */
export type LastTop = { current: number };

/** How far under the box's shown bottom the followed end sits: *end*'s bottom, or else the box's content end. */
function under(box: HTMLElement, end?: Element | null): number {
  if (!end) return box.scrollHeight - box.scrollTop - box.clientHeight;
  // The document's box is the window, whose top is 0 however far it has scrolled.
  const top = box === document.scrollingElement ? 0 : box.getBoundingClientRect().top + box.clientTop;
  return end.getBoundingClientRect().bottom - top - box.clientHeight;
}

/** Put the box on its end, or on *end*'s when the box holds more under it. */
export function toEnd(box: HTMLElement, lastTop: LastTop, end?: Element | null): void {
  const gap = under(box, end);
  // With nothing under *end*, the box's own end is written as before, and the browser clamps it.
  const more = box.scrollHeight - box.scrollTop - box.clientHeight - gap >= 1;
  box.scrollTop = more ? box.scrollTop + gap : box.scrollHeight;
  lastTop.current = box.scrollTop;
}

/** Whether a view still follows after a scroll. New lines can land before our own write's scroll is read, so
 * a scroll stops it only by leaving the end upwards, or by going 40 px or more past *end*. */
export function followsAfterScroll(box: HTMLElement, following: boolean, lastTop: LastTop, end?: Element | null): boolean {
  // Review note: a view that moved down keeps following even far from the end, on purpose: lines landed
  // under a reader who never scrolled up. Under 40 px from the end always follows, as before this rule.
  const gap = under(box, end);
  // A reader who scrolled 40 px past *end* is reading what the box holds under it.
  const past = Boolean(end) && gap <= -40 && box.scrollTop > 0;
  const follows = !past && (gap < 40 || (following && box.scrollTop >= lastTop.current));
  lastTop.current = box.scrollTop;
  return follows;
}

/** Put a following view back on its end when its box changes size; returns a function that stops watching. */
// Review note: a reader under 40 px from the end is following, so a resize moves them, as a new line does.
export function stayAtEnd(box: HTMLElement | null, following: () => boolean, lastTop: LastTop, end?: Element | null): (() => void) | undefined {
  if (!box || typeof ResizeObserver === "undefined") return;
  const observer = new ResizeObserver(/** Move a reader who still follows. */ () => { if (following()) toEnd(box, lastTop, end); });
  observer.observe(box);
  return /** Stop watching. */ () => observer.disconnect();
}
