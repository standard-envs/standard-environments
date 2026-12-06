import { type CountedLine } from "@/lib/leaderboard-format";

/** A cell's lines, one per list item, each with its count beside it as a muted figure; a dash when none. */
export function CountedLines({ lines }: { lines: readonly CountedLine[] }) {
  if (!lines.length) return "—";
  return (
    <ul className="grid gap-0.5">
      {lines.map(/** One list item per line. */ (line, index) => (
        <li key={`${index}-${line.text}`} className="flex items-baseline gap-1.5 whitespace-nowrap">
          <span>{line.text}</span>
          {line.count === null ? null : <span className="tabular-nums text-faint">{line.count}</span>}
        </li>
      ))}
    </ul>
  );
}
