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

/** The column props each chart kind plots; every one must name a CSV column of numbers. */
const PLOTTED = { bars: ["value"], intervals: ["estimate", "low", "high"], scatter: ["x", "y"] } as const;

type ColumnProp = "value" | "estimate" | "low" | "high" | "x" | "y" | "series" | "max";

/** The props `checkChart` reads from a chart. */
export interface ChartColumns extends Partial<Record<Exclude<ColumnProp, "max">, string>> {
  kind: keyof typeof PLOTTED;
  title: string;
  max?: number | string;
}

/** Throws, naming the chart, when a column prop names no CSV column or a plotted cell holds no number. */
export function checkChart(chart: ChartColumns, columns: string[], rows: Row[]): void {
  const plotted: ColumnProp[] = [...PLOTTED[chart.kind], ...(typeof chart.max === "string" ? (["max"] as const) : [])];
  const props: ColumnProp[] = [...plotted, ...(chart.series ? (["series"] as const) : [])];
  const missing = props.filter((prop) => !columns.includes(String(chart[prop] ?? "")));
  if (missing.length > 0) {
    const named = missing.map((prop) => `${prop}="${chart[prop] ?? ""}"`).join(", ");
    throw new Error(`Chart "${chart.title}" (${chart.kind}): ${named} names no column; the CSV has ${columns.join(", ")}.`);
  }
  rows.forEach((row, i) => {
    const empty = plotted.find((prop) => typeof row[String(chart[prop])] !== "number");
    if (empty) throw new Error(`Chart "${chart.title}" (${chart.kind}): row ${i + 2} has no number in ${empty}="${chart[empty]}".`);
  });
}

/** Rounds half away from zero at `digits` places by shifting the decimal text, not multiplying,
 * so 0.425 reads 0.43 and 10.075 reads 10.08 at any magnitude. */
export function fixed(value: number, digits = 2): string {
  const [mantissa, exponent = "0"] = String(Math.abs(value)).split("e");
  const scaled = Math.round(Number(`${mantissa}e${Number(exponent) + digits}`));
  return (Math.sign(value) * Number(`${scaled}e-${digits}`)).toFixed(digits);
}

/** Formats a signed number with a true minus sign, e.g. +0.033 or −0.003. */
export function signed(value: number, digits = 3): string {
  const text = fixed(Math.abs(value), digits);
  return value > 0 ? `+${text}` : value < 0 ? `−${text}` : text;
}
