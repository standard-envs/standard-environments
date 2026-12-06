import { type CountedLine } from "@/lib/leaderboard-format";

/** A cell's lines, one per list item, each with its count beside it as a muted figure; a dash when none.
 *  A *label* sets them beside it, as a card's "Judge:" line. */
export function CountedLines({ lines, label }: { lines: readonly CountedLine[]; label?: string }) {
  const list = lines.length ? (
    <ul className="grid gap-0.5">
      {lines.map(/** One list item per line. */ (line, index) => (
        <li key={`${index}-${line.text}`} className="flex items-baseline gap-1.5 whitespace-nowrap">
          <span>{line.text}</span>
          {line.count === null ? null : <span className="tabular-nums text-faint">{line.count}</span>}
        </li>
      ))}
    </ul>
  ) : (
    "—"
  );
  if (label === undefined) return list;
  return (
    <div className="flex items-baseline gap-1.5">
      <span>{label}</span>
      {list}
    </div>
  );
}
