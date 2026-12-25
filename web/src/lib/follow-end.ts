// A view that follows its newest line: the Live log, the launcher log and the Transcript tab share these rules.

/** Where a view's box was at its last scroll, ours or the reader's; start it at Infinity. */
export type LastTop = { current: number };

/** Put the box on its end. */
export function toEnd(box: HTMLElement, lastTop: LastTop): void {
  box.scrollTop = box.scrollHeight;
  lastTop.current = box.scrollTop;
}

/** Whether a view still follows after a scroll. New lines can land before our own write's scroll is read,
 * so only a scroll that leaves the end by moving up stops it. */
export function followsAfterScroll(box: HTMLElement, following: boolean, lastTop: LastTop): boolean {
  // Review note: a view that moved down keeps following even far from the end, on purpose: lines landed
  // under a reader who never scrolled up. Under 40 px from the end always follows, as before this rule.
  const atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  const follows = atEnd || (following && box.scrollTop >= lastTop.current);
  lastTop.current = box.scrollTop;
  return follows;
}

/** Put a following view back on its end when its box changes size; returns a function that stops watching. */
// Review note: a reader under 40 px from the end is following, so a resize moves them, as a new line does.
export function stayAtEnd(box: HTMLElement | null, following: () => boolean, lastTop: LastTop): (() => void) | undefined {
  if (!box || typeof ResizeObserver === "undefined") return;
  const observer = new ResizeObserver(/** Move a reader who still follows. */ () => { if (following()) toEnd(box, lastTop); });
  observer.observe(box);
  return /** Stop watching. */ () => observer.disconnect();
}
