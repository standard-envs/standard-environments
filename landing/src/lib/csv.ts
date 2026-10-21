// Reads the small CSV files posts carry beside their MDX; numeric cells become numbers.

export type Row = Record<string, string | number>;

/** Splits one CSV line, honouring double-quoted fields with doubled quotes inside. */
function splitLine(line: string): string[] {
  const cells: string[] = [];
  let cell = "";
  let quoted = false;
  for (let i = 0; i < line.length; i++) {
    const c = line[i];
    if (quoted) {
      if (c === '"' && line[i + 1] === '"') (cell += '"'), i++;
      else if (c === '"') quoted = false;
      else cell += c;
    } else if (c === '"') quoted = true;
    else if (c === ",") cells.push(cell), (cell = "");
    else cell += c;
  }
  cells.push(cell);
  return cells;
}

/** Parses CSV text with a header row into rows keyed by column name. */
export function parseCsv(text: string): { columns: string[]; rows: Row[] } {
  const lines = text.trim().split(/\r?\n/).filter((l) => l.trim() !== "");
  const columns = splitLine(lines[0]).map((c) => c.trim());
  const rows = lines.slice(1).map((line) => {
    const cells = splitLine(line);
    return Object.fromEntries(columns.map((c, i) => {
      const raw = (cells[i] ?? "").trim();
      return [c, raw !== "" && !Number.isNaN(Number(raw)) ? Number(raw) : raw];
    }));
  });
  return { columns, rows };
}

/** Rounds half up at `digits` places, so a stored 0.425 reads 0.43 as the article's tables do. */
export function fixed(value: number, digits = 2): string {
  const scale = 10 ** digits;
  return (Math.round((value + Number.EPSILON) * scale) / scale).toFixed(digits);
}

/** Formats a signed number with a true minus sign, e.g. +0.033 or −0.003. */
export function signed(value: number, digits = 3): string {
  const text = fixed(Math.abs(value), digits);
  return value > 0 ? `+${text}` : value < 0 ? `−${text}` : text;
}
