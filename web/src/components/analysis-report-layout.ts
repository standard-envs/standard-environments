import type { ManifestEntry } from "@/data/dataset-client";
import { parseCsv } from "@/lib/csv";

/** Rows mounted at a time (security review 2026-12-01, PR #3085; pre-existing CSV table bound):
 *  a published CSV is untrusted and may hold huge row counts that freeze the browser DOM. */
export const RESULT_PAGE = 500;
/** Max CSV header columns parsed in combined views (security review 2026-12-01, PR #3085):
 *  rejects wide untrusted headers before allocating per-row column maps. */
export const CSV_COLUMN_LIMIT = 128;

const COMPACT_CSV_COLUMNS: ReadonlySet<string> = new Set([
  "trial_id",
  "task_name",
  "configuration",
  "attempt_number",
  "outcome",
  "reward",
  "passed",
  "pass_rule",
  "own_score",
  "grader_gap",
  "grader_rating",
  "worst_tier",
  "error_type",
  "failure_mode",
  "analysis_path",
  "attempt_path",
]);

export interface NavFile {
  readonly path: string;
  readonly label: string;
}

export interface TaskAttemptFile {
  readonly number: number;
  readonly path: string;
}

export interface TaskUnit {
  readonly label: string;
  readonly path: string;
  readonly summaryPath: string | null;
  readonly attempts: readonly TaskAttemptFile[];
}

export interface NavGroup {
  readonly label: string;
  /** The group's own reports: its summary and analysis, or the report's top files. */
  readonly files: readonly NavFile[];
  /** One report entry per task unit, folded so a large group does not bury the next. */
  readonly tasks: readonly TaskUnit[];
}

/** A file of the report to show, and the heading in it to scroll to. */
export interface OpenedFile {
  readonly path: string;
  readonly fragment?: string;
}

/** Show scores and deltas to three places and missing cells as a dash. */
export function formatMetricCell(name: string, value: string | undefined): string {
  if (!value) return "—";
  const number = Number(value);
  return ["reward", "own_score", "grader_gap", "baseline", "candidate", "delta"].includes(name) && Number.isFinite(number)
    ? number.toFixed(3)
    : value;
}

/** Format a grader rating with its optional numeric gap. */
export function formatGraderCell(row: Record<string, string>): string {
  const rating = row.grader_rating?.trim();
  if (!rating) return "—";
  const gap = row.grader_gap?.trim();
  if (gap && Number.isFinite(Number(gap))) {
    return `${rating} (gap ${Number(gap).toFixed(2)})`;
  }
  return rating;
}

/** Extract the report-local attempt number from an attempt_path, or fall back to 1-based position. */
export function rowAttemptNumber(row: Record<string, string>, fallbackIndex: number): number {
  const match = /(?:^|\/)attempt-(\d+)\.md$/.exec(row.attempt_path?.trim() ?? "");
  if (match) return Number(match[1]);
  return fallbackIndex + 1;
}

/** Whether a SUMMARY.md body records unanalyzed or rejected tasks. */
export function summaryHasUnanalyzed(markdown: string | undefined): boolean {
  return Boolean(markdown && /^##\s+Tasks not analyzed\b/m.test(markdown));
}

/** Extract a SUMMARY.md Scope line when it warns about omitted, unstaged, unreadable or left-out evidence. */
export function extractEvidenceCoverageNotice(markdown: string | undefined): string | null {
  if (!markdown) return null;
  const match = /^Scope:\s*(.+)$/m.exec(markdown);
  if (!match) return null;
  const line = match[1].trim();
  const hasCaveat =
    /\bleft out\b/i.test(line) ||
    /\b[1-9]\d*\s+files?\s+left on the platform\b/i.test(line) ||
    /\bwere not staged\b/i.test(line) ||
    /\bwere not readable\b/i.test(line);
  return hasCaveat ? line : null;
}

/** Return whether the first CSV header record exceeds *CSV_COLUMN_LIMIT* columns. */
function hasExcessiveCsvColumns(text: string): boolean {
  let columns = 1;
  let quoted = false;
  for (let i = 0; i < text.length; i += 1) {
    const char = text[i];
    if (quoted) {
      if (char === '"' && text[i + 1] === '"') i += 1;
      else if (char === '"') quoted = false;
    } else if (char === '"') {
      quoted = true;
    } else if (char === ",") {
      columns += 1;
      if (columns > CSV_COLUMN_LIMIT) return true;
    } else if (char === "\n" || char === "\r") {
      break;
    }
  }
  return false;
}

/** Match results.csv rows belonging to *unit*, keeping only compact summary columns. */
export function matchUnitCsvRows(csvText: string | undefined, unit: TaskUnit): { matched: Record<string, string>[]; total: number } {
  if (!csvText) return { matched: [], total: 0 };
  const stripped = csvText.replace(/^\uFEFF/, "");
  if (hasExcessiveCsvColumns(stripped)) return { matched: [], total: 0 };
  const [header, ...rows] = parseCsv(stripped).filter((row) => !(row.length === 1 && row[0] === ""));
  if (!header || header.length > CSV_COLUMN_LIMIT) return { matched: [], total: 0 };
  const projected = header
    .map((name, at) => ({ name, at }))
    .filter(({ name }) => COMPACT_CSV_COLUMNS.has(name));
  const analysisAt = header.indexOf("analysis_path");
  const attemptAt = header.indexOf("attempt_path");
  const attemptSet = new Set(unit.attempts.map((a) => a.path));
  const matched: Record<string, string>[] = [];
  for (const cells of rows) {
    const analysisVal = analysisAt >= 0 ? (cells[analysisAt] ?? "").trim() : "";
    const attemptVal = attemptAt >= 0 ? (cells[attemptAt] ?? "").trim() : "";
    const belongs =
      (unit.summaryPath !== null && analysisVal === unit.summaryPath) ||
      (Boolean(attemptVal) && attemptSet.has(attemptVal));
    if (!belongs) continue;
    const record: Record<string, string> = {};
    for (const { name, at } of projected) record[name] = cells[at] ?? "";
    matched.push(record);
  }
  return { matched, total: rows.length };
}

/** Markdown with HTML comments removed: the shared renderer shows raw HTML as text.
 * One pass over the kept text, as removing a comment can join the two halves of another. */
export function withoutComments(text: string): string {
  if (!text.includes("<!--")) return text;
  const kept: string[] = [];
  let at = 0;
  while (at < text.length) {
    const next = text.charAt(at);
    at += 1;
    kept.push(next);
    if (next !== "-" || kept.slice(-4).join("") !== "<!--") continue;
    const close = text.indexOf("-->", at);
    if (close < 0) return kept.join("") + text.slice(at);
    kept.length -= 4;
    at = close + 3;
    while (/\s/.test(text.charAt(at))) at += 1;
  }
  return kept.join("");
}

/** Split a trailing typed-fields JSON code fence from report prose so it can collapse. */
export function splitTypedJson(text: string): { prose: string; typedJson: string | null } {
  const cleaned = withoutComments(text);
  const trimmedEnd = cleaned.trimEnd();
  const lines = trimmedEnd.split("\n");
  if (lines.length < 3 || lines[lines.length - 1]?.trim() !== "```") {
    return { prose: cleaned, typedJson: null };
  }
  let openLine = -1;
  for (let i = lines.length - 2; i >= 0; i -= 1) {
    const line = lines[i]?.trim() ?? "";
    if (line === "```") return { prose: cleaned, typedJson: null };
    if (/^```json$/i.test(line)) {
      openLine = i;
      break;
    }
  }
  if (openLine === -1) return { prose: cleaned, typedJson: null };
  const rawJson = lines.slice(openLine + 1, lines.length - 1).join("\n").trim();
  try {
    const parsed: unknown = JSON.parse(rawJson);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return { prose: cleaned, typedJson: null };
    }
  } catch {
    return { prose: cleaned, typedJson: null };
  }
  let proseEnd = openLine;
  while (proseEnd > 0 && lines[proseEnd - 1]?.trim() === "") proseEnd -= 1;
  if (proseEnd > 0 && /^##\s+Typed fields$/i.test(lines[proseEnd - 1]?.trim() ?? "")) {
    proseEnd -= 1;
  }
  return { prose: lines.slice(0, proseEnd).join("\n").trimEnd(), typedJson: rawJson };
}

/** Index retained Markdown and the one CSV schema supported by the results table. */
export function readablePaths(files: readonly ManifestEntry[]): ReadonlySet<string> {
  const paths = new Set<string>();
  for (const entry of files) {
    const path = entry.path;
    if (!entry.directory && (/\.md$/i.test(path) || path === "results.csv")) paths.add(path);
  }
  return paths;
}

/** Resolve file-relative citations against an encoded manifest path and retained index. */
export function reportFile(href: string, current: string, paths: ReadonlySet<string>): { path: string; fragment: string } | null {
  if (/^(?:[a-z][a-z\d+.-]*:|[/\\])/i.test(href)) return null;
  let url: URL;
  try {
    const encoded = current.split("/").map(encodeURIComponent).join("/");
    url = new URL(href, `https://report.invalid/${encoded}`);
  } catch {
    return null;
  }
  if (url.origin !== "https://report.invalid") return null;
  let path: string;
  try {
    path = decodeURIComponent(url.pathname.slice(1));
  } catch {
    return null;
  }
  if (!paths.has(path)) return null;
  let fragment = "";
  try {
    fragment = decodeURIComponent(url.hash.slice(1));
  } catch {
    fragment = url.hash.slice(1);
  }
  return { path, fragment };
}

/** Whether *path* is the task summary or any attempt file belonging to *unit*. */
export function unitOwnsPath(unit: TaskUnit, path: string): boolean {
  return unit.path === path || unit.summaryPath === path || unit.attempts.some((a) => a.path === path);
}

/** Group a report's manifest into top files, capability sections, and combined task units. */
export function analyzeLayout(
  files: readonly ManifestEntry[],
  entryFile: string,
): {
  fullGroups: NavGroup[];
  collapsedGroups: NavGroup[];
  units: TaskUnit[];
  singleUnit: TaskUnit | null;
} {
  const paths = files.filter((entry) => !entry.directory).map((entry) => entry.path);
  const top: NavGroup = {
    label: "Report",
    files: [
      { path: entryFile, label: "Summary" },
      ...(paths.includes("results.csv") ? [{ path: "results.csv", label: "Results table" }] : []),
    ],
    tasks: [],
  };
  const groupOwn = new Map<string, NavFile[]>();
  type UnitBucket = { group: string; unitKey: string; summaryPath: string | null; attempts: TaskAttemptFile[] };
  const unitBuckets = new Map<string, UnitBucket>();
  const bucketsByGroup = new Map<string, UnitBucket[]>();

  /** Return the bucket for a group and unit key, indexing it under its group in O(1). */
  const bucketFor = (group: string, unitKey: string): UnitBucket => {
    const id = `${group}/${unitKey}`;
    const existing = unitBuckets.get(id);
    if (existing) return existing;
    const created: UnitBucket = { group, unitKey, summaryPath: null, attempts: [] };
    unitBuckets.set(id, created);
    const list = bucketsByGroup.get(group);
    if (list) list.push(created);
    else bucketsByGroup.set(group, [created]);
    return created;
  };

  for (const path of paths) {
    const match = /^sections\/([^/]+)\/(.+\.md)$/.exec(path);
    if (!match) continue;
    const [, group, rest] = match;
    if (!rest.startsWith("tasks/")) {
      const label = rest === "summary.md" ? "Summary" : rest === "analysis.md" ? "Analysis" : rest.replace(/\.md$/, "");
      const own = groupOwn.get(group);
      if (own) own.push({ path, label });
      else groupOwn.set(group, [{ path, label }]);
      continue;
    }
    const multi = /^tasks\/(.+)\/(summary|attempt-(\d+))\.md$/.exec(rest);
    if (multi) {
      const [, unitKey, kind, num] = multi;
      const bucket = bucketFor(group, unitKey);
      if (kind === "summary") bucket.summaryPath = path;
      else bucket.attempts.push({ number: Number(num), path });
    } else {
      const unitKey = rest.replace(/^tasks\//, "").replace(/\.md$/, "");
      const bucket = bucketFor(group, unitKey);
      bucket.summaryPath = path;
    }
  }

  const sectionNames = new Set([...groupOwn.keys(), ...bucketsByGroup.keys()]);
  const allUnits: TaskUnit[] = [];
  const sectionGroups: NavGroup[] = [...sectionNames]
    .sort((left, right) => left.localeCompare(right))
    .map((group) => {
      const ownFiles = (groupOwn.get(group) ?? []).sort((left, right) =>
        left.label === "Summary" ? -1 : right.label === "Summary" ? 1 : 0,
      );
      const tasks: TaskUnit[] = (bucketsByGroup.get(group) ?? [])
        .map((bucket) => {
          const attempts = [...bucket.attempts].sort((a, b) => a.number - b.number);
          const canonical = bucket.summaryPath ?? attempts[0].path;
          const label = bucket.unitKey.replaceAll("/", " · ");
          return { label, path: canonical, summaryPath: bucket.summaryPath, attempts };
        })
        .sort((left, right) => left.label.localeCompare(right.label));
      allUnits.push(...tasks);
      return { label: group.replaceAll("_", " "), files: ownFiles, tasks };
    });

  const hasGroupSummaries = sectionGroups.some((section) => section.files.length > 0);
  const singleUnit = entryFile === "SUMMARY.md" && !hasGroupSummaries && allUnits.length === 1 ? allUnits[0] : null;
  return { fullGroups: [top, ...sectionGroups], collapsedGroups: [top], units: allUnits, singleUnit };
}
