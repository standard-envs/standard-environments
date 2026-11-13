// Cell reading and the cost colour scale for tables an author wraps in DataTable.

/** Reads a table cell as a number: "$1,433.78", "0.45 (0.27–0.64)", "+0.06", "−0.05", "22:02", "20.5M", "96%"; "-" or other text is null. */
export function cellValue(text: string): number | null {
  const t = text.trim().replace(/\u2212/g, "-").replace(/[$,%]/g, "");
  const clock = t.match(/^(\d+):(\d{2})$/);
  if (clock) return Number(clock[1]) * 60 + Number(clock[2]);
  const num = t.match(/^([+-]?\d+(?:\.\d+)?)\s*([KMB])?\s*(?:\([^)]*\))?$/);
  if (!num) return null;
  const units: Record<string, number> = { K: 1e3, M: 1e6, B: 1e9 };
  return Number(num[1]) * (units[num[2] ?? ""] ?? 1);
}

/** True when every cell is a dollar amount or "-", and at least one is a dollar amount. */
export function isDollarColumn(texts: string[]): boolean {
  return texts.some((t) => t.startsWith("$")) && texts.every((t) => t === "-" || /^\$[\d,]+(\.\d+)?$/.test(t));
}

/** Where an amount sits against its column: "good" below the median, "bad" above, "even" at it; null for no amount. */
export type CostMark = { side: "good" | "bad" | "even"; strength: number } | null;

/**
 * Marks each amount against the column's median by rank, measured as a ratio (log scale).
 * Strength runs from 0 next to the median to 1 at the cheapest (good) or the most expensive (bad); $0 is the cheapest.
 */
export function costScale(values: (number | null)[]): CostMark[] {
  const amounts = values.filter((v): v is number => v !== null).sort((a, b) => a - b);
  const positive = amounts.filter((v) => v > 0);
  if (positive.length < 2) return values.map(() => null);
  const floor = Math.log10(positive[0]);
  const log = (v: number) => (v > 0 ? Math.log10(v) : floor);
  const half = amounts.length / 2;
  const mid = amounts.length % 2 ? log(amounts[Math.floor(half)]) : (log(amounts[half - 1]) + log(amounts[half])) / 2;
  const lo = log(amounts[0]), hi = log(amounts[amounts.length - 1]);
  return values.map((v) => {
    if (v === null) return null;
    const x = log(v);
    if (x === mid) return { side: "even", strength: 0 };
    return x < mid ? { side: "good", strength: (mid - x) / (mid - lo) } : { side: "bad", strength: (x - mid) / (hi - mid) };
  });
}

/** The height that shows the header and the first *rows* rows plus a horizontal scrollbar's *bar* pixels, or null when every row already fits. */
export function visibleHeight(headerHeight: number, rowHeights: number[], rows: number, bar = 0): number | null {
  if (rowHeights.length <= rows) return null;
  return rowHeights.slice(0, rows).reduce((sum, h) => sum + h, headerHeight + bar);
}

/** Sets `atEnd` once *frame*'s last row is in view, `scrollsX` while its columns overflow, and `atRight` once its last column is in view. */
export function markEdges(frame: HTMLElement): void {
  const scrollsX = frame.scrollWidth > frame.clientWidth + 1;
  frame.classList.toggle("atEnd", frame.scrollTop + frame.clientHeight >= frame.scrollHeight - 1);
  frame.classList.toggle("scrollsX", scrollsX);
  frame.classList.toggle("atRight", frame.scrollLeft + frame.clientWidth >= frame.scrollWidth - 1);
  // Only a frame with something to scroll needs a keyboard stop; a page of runs frames would otherwise add hundreds.
  if (scrollsX || frame.scrollHeight > frame.clientHeight + 1) frame.setAttribute("tabindex", "0");
  else frame.removeAttribute("tabindex");
}

/** Runs *fit* once on the next frame after any of *targets* resizes, so refitting never resizes a target inside its own callback. */
export function watchFrame(fit: () => void, ...targets: Element[]): void {
  let pending = false;
  const resized = new ResizeObserver(() => {
    if (pending) return;
    pending = true;
    requestAnimationFrame(() => {
      pending = false;
      fit();
    });
  });
  for (const target of targets) resized.observe(target);
}

/** Caps *frame* at its table's header and first *rows* rows in their current order, so the rest scroll inside it; no row is dropped. */
export function fitFrame(frame: HTMLElement, rows: number): void {
  const table = frame.querySelector("table");
  // A second pass, because the cap can itself create the horizontal scrollbar it must then make room for; an uncapped frame needs one.
  for (let pass = 0; pass < (rows > 0 ? 2 : 1); pass++) {
    const bar = Math.max(0, frame.offsetHeight - frame.clientHeight - 2); // A classic horizontal scrollbar; the frame's borders are the 2px.
    /** The header's laid-out height, read only for a frame that is capped. */
    const header = () => table?.querySelector<HTMLElement>(":scope > thead")?.offsetHeight ?? 0;
    /** Each body row's laid-out height, read only for a frame that is capped. */
    const body = () => [...(table?.querySelectorAll<HTMLElement>(":scope > tbody > tr") ?? [])].map((row) => row.offsetHeight);
    const height = rows > 0 ? visibleHeight(header(), body(), rows, bar) : null;
    frame.classList.toggle("scrolls", height !== null);
    // Plus 1, not the borders' 2px: the summed offsetHeights already overshoot by about 1px under border-collapse.
    // Measured in Chrome, the tenth row of all three article tables sits inside the frame, with 0 to 2px to spare.
    frame.style.maxHeight = height === null ? "" : `${height + 1}px`;
    frame.parentElement?.style.setProperty("--bar", `${bar}px`);
  }
  markEdges(frame);
}
