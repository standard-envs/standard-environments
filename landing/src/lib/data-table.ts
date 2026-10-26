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
