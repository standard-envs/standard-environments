"use client";

import { useQueries, useQuery } from "@tanstack/react-query";
import { useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { Markdown, MarkdownLink } from "@/components/ui/markdown";
import type { Components } from "react-markdown";
import type { ManifestEntry } from "@/data/dataset-client";
import { fetchAnalysisFile, type AnalysisDetail } from "@/data/analyses-client";
import { csvRecords } from "@/lib/csv";
import { useIdentity } from "@/lib/identity";

/** Published result columns and filters for ordinary reports and saved comparisons. */
const RESULT_LAYOUTS = {
  executions: {
    columns: ["task_name", "capability_label", "outcome", "reward", "error_type", "failure_mode"],
    filters: ["outcome", "error_type", "capability_label"],
    countLabel: "executions",
  },
  comparison: {
    columns: ["baseline_analysis_id", "candidate_analysis_id", "baseline_configuration", "candidate_configuration", "task_id", "baseline", "candidate", "delta"],
    filters: ["baseline_analysis_id", "candidate_analysis_id"],
    countLabel: "matched task pairs",
  },
} as const;
/** Rows mounted at a time: a published CSV is untrusted and may hold huge row counts. */
const RESULT_PAGE = 500;
/** A filter is offered only for a column this categorical: the CSV is untrusted. */
const FILTER_CHOICES = 100;
/** Attempts fetched per page (security review 2026-12-01, PR #3085): a published
 *  manifest may hold up to 100,000 entries and must not fan out unbounded fetches. */
const ATTEMPT_PAGE = 5;

interface NavFile {
  readonly path: string;
  readonly label: string;
}

interface TaskAttemptFile {
  readonly number: number;
  readonly path: string;
}

interface TaskUnit {
  readonly label: string;
  readonly path: string;
  readonly summaryPath: string | null;
  readonly attempts: readonly TaskAttemptFile[];
}

interface NavGroup {
  readonly label: string;
  /** The group's own reports: its summary and analysis, or the report's top files. */
  readonly files: readonly NavFile[];
  /** One report entry per task unit, folded so a large group does not bury the next. */
  readonly tasks: readonly TaskUnit[];
}

/** Show scores and deltas to three places and missing cells as a dash. */
function cell(name: string, value: string | undefined): string {
  if (!value) return "—";
  const number = Number(value);
  return ["reward", "own_score", "grader_gap", "baseline", "candidate", "delta"].includes(name) && Number.isFinite(number)
    ? number.toFixed(3)
    : value;
}

/** Render a results.csv boolean pass field with distinct ok/err status styling. */
function renderPassed(value: string | undefined): ReactNode {
  const normalized = value?.trim().toLowerCase();
  if (normalized === "true") return <Chip tone="ok">Pass</Chip>;
  if (normalized === "false") return <Chip tone="err">Fail</Chip>;
  return "—";
}

/** Format the grader rating and optional numeric gap without nested conditionals. */
function formatGraderCell(row: Record<string, string>): string {
  const rating = row.grader_rating?.trim();
  if (!rating) return "—";
  const gap = row.grader_gap?.trim();
  if (gap && Number.isFinite(Number(gap))) {
    return `${rating} (gap ${Number(gap).toFixed(2)})`;
  }
  return rating;
}

/** Extract the report-local attempt number from an attempt_path, or fall back to 1-based position. */
function rowAttemptNumber(row: Record<string, string>, fallbackIndex: number): number {
  const match = /(?:^|\/)attempt-(\d+)\.md$/.exec(row.attempt_path?.trim() ?? "");
  if (match) return Number(match[1]);
  return fallbackIndex + 1;
}

/** Whether a SUMMARY.md body records unanalyzed or rejected tasks. */
function summaryHasUnanalyzed(markdown: string | undefined): boolean {
  return Boolean(markdown && /^##\s+Tasks not analyzed\b/m.test(markdown));
}

/** Match results.csv rows that belong to *unit* via its recorded analysis or attempt paths. */
function matchUnitCsvRows(csvText: string | undefined, unit: TaskUnit): { matched: Record<string, string>[]; total: number } {
  if (!csvText) return { matched: [], total: 0 };
  const all = csvRecords(csvText);
  const attemptSet = new Set(unit.attempts.map((a) => a.path));
  const matched = all.filter(
    (row) =>
      (unit.summaryPath !== null && row.analysis_path?.trim() === unit.summaryPath) ||
      (Boolean(row.attempt_path?.trim()) && attemptSet.has(row.attempt_path.trim())),
  );
  return { matched, total: all.length };
}

/** Markdown with HTML comments removed: the shared renderer shows raw HTML as text. */
export function withoutComments(text: string): string {
  return text.replace(/<!--[\s\S]*?-->\s*/g, "");
}

/** Split a trailing typed-fields JSON code fence from report prose so it can collapse. */
function splitTypedJson(text: string): { prose: string; typedJson: string | null } {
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
  if (/^(?:[a-z][a-z\d+.-]*:|\/\/)/i.test(href)) return null;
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
function unitOwnsPath(unit: TaskUnit, path: string): boolean {
  return unit.path === path || unit.summaryPath === path || unit.attempts.some((a) => a.path === path);
}

/** Group a report's manifest into the top summary/CSV, capability sections, and combined task units. */
function analyzeLayout(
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
          return {
            label,
            path: canonical,
            summaryPath: bucket.summaryPath,
            attempts,
          };
        })
        .sort((left, right) => left.label.localeCompare(right.label));
      allUnits.push(...tasks);
      return { label: group.replaceAll("_", " "), files: ownFiles, tasks };
    });

  const hasGroupSummaries = sectionGroups.some((section) => section.files.length > 0);
  const singleUnit = entryFile === "SUMMARY.md" && !hasGroupSummaries && allUnits.length === 1 ? allUnits[0] : null;
  return {
    fullGroups: [top, ...sectionGroups],
    collapsedGroups: [top],
    units: allUnits,
    singleUnit,
  };
}

/** Render the target kind's published results with categorical filters and bounded rows. */
function ResultsTable({ text, comparison }: { text: string; comparison: boolean }) {
  const layout = RESULT_LAYOUTS[comparison ? "comparison" : "executions"];
  const records = useMemo(() => csvRecords(text), [text]);
  const [filters, setFilters] = useState<Record<string, string>>({});
  const [limit, setLimit] = useState(RESULT_PAGE);
  const shown = records.filter((record) => layout.filters.every((name) => !filters[name] || record[name] === filters[name]));
  const mounted = shown.slice(0, limit);
  return (
    <div>
      <div className="mb-2 flex flex-wrap gap-3 font-mono text-[11px] text-faint">
        {layout.filters.map((name) => {
          const values = [...new Set(records.map((record) => record[name]).filter(Boolean))].sort();
          if (values.length > FILTER_CHOICES) return null;
          return (
            <label key={name} className="flex items-center gap-1.5">
              {name.replaceAll("_", " ")}
              <select
                className="input"
                value={filters[name] ?? ""}
                onChange={(event) => {
                  setFilters({ ...filters, [name]: event.target.value });
                  setLimit(RESULT_PAGE);
                }}
              >
                <option value="">all</option>
                {values.map((value) => <option key={value} value={value}>{value}</option>)}
              </select>
            </label>
          );
        })}
        <span>{shown.length} of {records.length} {layout.countLabel}</span>
      </div>
      <div className="overflow-x-auto">
        <table aria-label="Analysis results" className="w-full text-left text-sm">
          <thead className="text-faint">
            <tr>{layout.columns.map((name) => <th key={name} className="px-2 py-1 font-normal">{name.replaceAll("_", " ")}</th>)}</tr>
          </thead>
          <tbody>
            {mounted.map((record, index) => (
              <tr key={`${record.trial_id ?? ""}-${record.job_id ?? ""}-${index}`} className="border-t border-border-soft">
                {layout.columns.map((name) => <td key={name} className="px-2 py-1.5 align-top">{cell(name, record[name])}</td>)}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {shown.length > mounted.length ? (
        <button
          type="button"
          className="mt-2 font-mono text-[11px] text-muted hover:text-text"
          onClick={() => setLimit(limit + RESULT_PAGE)}
        >
          {`Show ${Math.min(RESULT_PAGE, shown.length - mounted.length)} more of ${shown.length}`}
        </button>
      ) : null}
    </div>
  );
}

/** Tight summary table for one task unit built from its matched results.csv rows. */
function CompactTaskSummaryTable({ rows }: { rows: readonly Record<string, string>[] }) {
  const [limit, setLimit] = useState(RESULT_PAGE);
  const ordered = useMemo(
    () =>
      rows
        .map((row, index) => ({ row, attemptNumber: rowAttemptNumber(row, index), index }))
        .sort((left, right) => left.attemptNumber - right.attemptNumber || left.index - right.index),
    [rows],
  );
  if (ordered.length === 0) return null;
  const mounted = ordered.slice(0, limit);
  const multi = ordered.length > 1;
  const hasPassRule = ordered.some(({ row }) => Boolean(row.pass_rule?.trim()));
  const hasErrors = ordered.some(({ row }) => Boolean(row.error_type?.trim() || row.failure_mode?.trim()));
  return (
    <div className="mb-6">
      <div className="overflow-x-auto rounded-lg border border-border">
        <table aria-label="Run summary" className="w-full text-left text-sm">
          <thead className="text-faint">
            <tr>
              {multi ? <th className="px-3 py-1.5 font-normal">Attempt</th> : null}
              <th className="px-3 py-1.5 font-normal">Task</th>
              <th className="px-3 py-1.5 font-normal">Configuration</th>
              <th className="px-3 py-1.5 font-normal">Outcome</th>
              <th className="px-3 py-1.5 font-normal">Reward</th>
              <th className="px-3 py-1.5 font-normal">Passed</th>
              {hasPassRule ? <th className="px-3 py-1.5 font-normal">Pass rule</th> : null}
              <th className="px-3 py-1.5 font-normal">Analyst score</th>
              <th className="px-3 py-1.5 font-normal">Grader</th>
              <th className="px-3 py-1.5 font-normal">Worst failure</th>
              {hasErrors ? <th className="px-3 py-1.5 font-normal">Error</th> : null}
            </tr>
          </thead>
          <tbody>
            {mounted.map(({ row, attemptNumber, index }) => {
              const tier = row.worst_tier?.trim();
              const errorText = [row.error_type?.trim(), row.failure_mode?.trim()].filter(Boolean).join(" · ");
              return (
                <tr key={`${row.trial_id || ""}-${attemptNumber}-${index}`} className="border-t border-border-soft">
                  {multi ? <td className="px-3 py-1.5 tabular-nums">{attemptNumber}</td> : null}
                  <td className="px-3 py-1.5 font-medium">{row.task_name || "—"}</td>
                  <td className="px-3 py-1.5">{row.configuration || "—"}</td>
                  <td className="px-3 py-1.5">{row.outcome || "—"}</td>
                  <td className="px-3 py-1.5 tabular-nums">{cell("reward", row.reward)}</td>
                  <td className="px-3 py-1.5">{renderPassed(row.passed)}</td>
                  {hasPassRule ? <td className="px-3 py-1.5">{row.pass_rule?.trim() || "—"}</td> : null}
                  <td className="px-3 py-1.5 tabular-nums">{cell("own_score", row.own_score)}</td>
                  <td className="px-3 py-1.5">{formatGraderCell(row)}</td>
                  <td className="px-3 py-1.5">{tier ? `Tier ${tier}` : "—"}</td>
                  {hasErrors ? <td className="px-3 py-1.5">{errorText || "—"}</td> : null}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {ordered.length > mounted.length ? (
        <div className="mt-2">
          <Button
            type="button"
            variant="default"
            size="sm"
            onClick={() => setLimit((n) => n + RESULT_PAGE)}
          >
            {`Show ${Math.min(RESULT_PAGE, ordered.length - mounted.length)} more of ${ordered.length}`}
          </Button>
        </div>
      ) : null}
    </div>
  );
}

/** Markdown prose with trailing typed-fields JSON collapsed behind a button-styled toggle. */
function ReportMarkdown({
  content,
  headingPrefix,
  components,
}: {
  content: string;
  headingPrefix: string;
  components: Components;
}) {
  const { prose, typedJson } = useMemo(() => splitTypedJson(content), [content]);
  const [jsonOpen, setJsonOpen] = useState(false);
  return (
    <>
      <Markdown images={false} headingPrefix={headingPrefix} components={components}>{prose}</Markdown>
      {typedJson ? (
        <div className="mt-4">
          <Button
            type="button"
            variant="default"
            size="sm"
            aria-expanded={jsonOpen}
            onClick={() => setJsonOpen((open) => !open)}
          >
            Typed fields (JSON)
          </Button>
          {jsonOpen ? (
            <pre className="mt-2 overflow-x-auto rounded-lg border border-border bg-panel p-3 font-mono text-xs text-text">
              <code>{typedJson}</code>
            </pre>
          ) : null}
        </div>
      ) : null}
    </>
  );
}

/** A file of the report to show, and the heading in it to scroll to. */
export interface OpenedFile {
  readonly path: string;
  readonly fragment?: string;
}

/** Markdown links for a report file at *current*: a citation of a retained file is a button
 *  that calls *onOpen*, an unretained relative path is text, and stable per file, so a click never misses. */
export function useCitations(current: string | undefined, paths: ReadonlySet<string>, onOpen: (next: OpenedFile) => void): Components {
  const openRef = useRef(onOpen);
  useEffect(() => {
    openRef.current = onOpen;
  });
  return useMemo<Components>(
    () => ({
      /** Open retained citations here and preserve ordinary links elsewhere. */
      a: ({ children, href }) => {
        const destination = href && current ? reportFile(href, current, paths) : null;
        // A relative path the report did not keep opens nowhere: show it as text.
        if (!destination && href && !/^(?:[a-z][a-z\d+.-]*:|[/\\#])/i.test(href)) return <span>{children}</span>;
        if (!destination) return <MarkdownLink href={href}>{children}</MarkdownLink>;
        return (
          <button type="button" className="text-accent underline underline-offset-2" onClick={() => openRef.current(destination)}>
            {children}
          </button>
        );
      },
    }),
    [current, paths],
  );
}

/** Render one unit's summary and paginated attempts stacked below a compact summary table. */
function CombinedTaskReport({
  analysisId,
  unit,
  hasResultsCsv,
  citationPaths,
  headingPrefix,
  opened,
  onOpen,
}: {
  analysisId: string;
  unit: TaskUnit;
  hasResultsCsv: boolean;
  citationPaths: ReadonlySet<string>;
  headingPrefix: string;
  opened: OpenedFile | null;
  onOpen: (next: OpenedFile) => void;
}) {
  const { identity } = useIdentity();
  const [attemptLimit, setAttemptLimit] = useState(ATTEMPT_PAGE);
  const citedAttemptIndex = opened?.path ? unit.attempts.findIndex((attempt) => attempt.path === opened.path) : -1;
  const visibleAttempts = useMemo(() => {
    const paged = unit.attempts.slice(0, attemptLimit);
    if (citedAttemptIndex >= attemptLimit) {
      return [...paged, unit.attempts[citedAttemptIndex]];
    }
    return paged;
  }, [unit.attempts, attemptLimit, citedAttemptIndex]);
  const sectionPaths = useMemo(
    () => [...(unit.summaryPath ? [unit.summaryPath] : []), ...visibleAttempts.map((a) => a.path)],
    [unit.summaryPath, visibleAttempts],
  );
  const queryPaths = useMemo(
    () => (hasResultsCsv ? ["results.csv", ...sectionPaths] : sectionPaths),
    [hasResultsCsv, sectionPaths],
  );
  const queries = useQueries({
    queries: queryPaths.map((filePath) => ({
      queryKey: ["analyses", identity.userId, analysisId, "file", filePath],
      queryFn: ({ signal }: { signal: AbortSignal }) => fetchAnalysisFile(analysisId, filePath, signal),
    })),
  });
  const byPath = useMemo(() => {
    const map = new Map<string, { content?: string; isError: boolean }>();
    queryPaths.forEach((filePath, index) => {
      map.set(filePath, { content: queries[index]?.data?.content, isError: Boolean(queries[index]?.isError) });
    });
    return map;
  }, [queryPaths, queries]);

  const csvEntry = byPath.get("results.csv");
  const unitRows = useMemo(
    () => matchUnitCsvRows(csvEntry?.content, unit).matched,
    [csvEntry?.content, unit],
  );

  const summaryCitations = useCitations(unit.summaryPath ?? unit.path, citationPaths, onOpen);
  const containerRef = useRef<HTMLDivElement>(null);
  const lastScrolledRef = useRef<OpenedFile | null>(null);

  const openedContent = opened?.path ? byPath.get(opened.path)?.content : undefined;
  useEffect(() => {
    if (!opened?.path || !openedContent || lastScrolledRef.current === opened) return;
    const sectionIndex = sectionPaths.indexOf(opened.path);
    if (sectionIndex === -1) return;
    if (opened.fragment) {
      const targetId = `${headingPrefix}s${sectionIndex}-${opened.fragment}`;
      const heading = Array.from(containerRef.current?.querySelectorAll("[id]") ?? []).find(
        (node) => node.id === targetId,
      );
      if (heading) {
        lastScrolledRef.current = opened;
        heading.scrollIntoView?.({ block: "start" });
        return;
      }
    }
    const anchor = Array.from(containerRef.current?.querySelectorAll("[data-attempt-path]") ?? []).find(
      (node) => node.getAttribute("data-attempt-path") === opened.path,
    );
    if (anchor) {
      lastScrolledRef.current = opened;
      anchor.scrollIntoView?.({ block: "start" });
    }
  }, [opened, openedContent, sectionPaths, headingPrefix]);

  const remainingAttempts = unit.attempts.length - visibleAttempts.length;
  return (
    <div ref={containerRef} className="paper paper-report report rounded-xl border px-6 py-6">
      {hasResultsCsv && csvEntry?.isError ? (
        <p role="alert" className="mb-4 text-sm text-err">results.csv could not be read.</p>
      ) : null}
      <CompactTaskSummaryTable rows={unitRows} />
      <div className="report-prose max-w-[85ch] space-y-8">
        {sectionPaths.map((sectionPath, index) => {
          const entry = byPath.get(sectionPath);
          const citations = sectionPath === unit.summaryPath ? summaryCitations : undefined;
          return (
            <div
              key={sectionPath}
              data-attempt-path={sectionPath}
              className={index > 0 ? "border-t border-border pt-6" : undefined}
            >
              {entry?.isError ? <p role="alert" className="text-sm text-err">{sectionPath} could not be read.</p> : null}
              {entry?.content ? (
                <SectionMarkdown
                  path={sectionPath}
                  content={entry.content}
                  headingPrefix={`${headingPrefix}s${index}-`}
                  citationPaths={citationPaths}
                  overrideCitations={citations}
                  onOpen={onOpen}
                />
              ) : null}
            </div>
          );
        })}
      </div>
      {remainingAttempts > 0 ? (
        <div className="mt-6">
          <Button
            type="button"
            variant="default"
            size="sm"
            onClick={() => setAttemptLimit((limit) => limit + ATTEMPT_PAGE)}
          >
            {`Show ${Math.min(ATTEMPT_PAGE, remainingAttempts)} more ${Math.min(ATTEMPT_PAGE, remainingAttempts) === 1 ? "attempt" : "attempts"} (${remainingAttempts} remaining)`}
          </Button>
        </div>
      ) : null}
    </div>
  );
}

/** One markdown section inside a combined task view, resolving citations against its own path. */
function SectionMarkdown({
  path,
  content,
  headingPrefix,
  citationPaths,
  overrideCitations,
  onOpen,
}: {
  path: string;
  content: string;
  headingPrefix: string;
  citationPaths: ReadonlySet<string>;
  overrideCitations?: Components;
  onOpen: (next: OpenedFile) => void;
}) {
  const ownCitations = useCitations(path, citationPaths, onOpen);
  return <ReportMarkdown content={content} headingPrefix={headingPrefix} components={overrideCitations ?? ownCitations} />;
}

/** A ready analysis's file tree beside the open file: results.csv as a table, Markdown as
 *  the report paper; a citation of another retained file opens it here through *onOpen*. */
export function AnalysisReport({ analysisId, detail, opened, onOpen, lead }: {
  analysisId: string;
  detail: AnalysisDetail;
  /** The file to show, or null for the report's entry file. */
  opened: OpenedFile | null;
  onOpen: (next: OpenedFile) => void;
  /** Shown above the open file, such as the list of other analyses. */
  lead?: ReactNode;
}) {
  const { identity } = useIdentity();
  const report = useRef<HTMLElement>(null);
  const headingPrefix = `${useId()}-report-`;
  const path = opened?.path ?? detail.entryFile;
  const { fullGroups, collapsedGroups, units, singleUnit } = useMemo(
    () => analyzeLayout(detail.files, detail.entryFile),
    [detail.files, detail.entryFile],
  );
  const hasResultsCsv = useMemo(
    () => detail.files.some((entry) => !entry.directory && entry.path === "results.csv"),
    [detail.files],
  );

  // For single-unit candidates, inspect SUMMARY.md and results.csv before collapsing so
  // partial/rejected reports or multi-task partials never hide `## Tasks not analyzed`.
  const entrySummaryQuery = useQuery({
    queryKey: ["analyses", identity.userId, analysisId, "file", detail.entryFile],
    queryFn: ({ signal }) => fetchAnalysisFile(analysisId, detail.entryFile, signal),
    enabled: singleUnit !== null,
  });
  const entryCsvQuery = useQuery({
    queryKey: ["analyses", identity.userId, analysisId, "file", "results.csv"],
    queryFn: ({ signal }) => fetchAnalysisFile(analysisId, "results.csv", signal),
    enabled: singleUnit !== null && hasResultsCsv,
  });

  const canCollapseSingle = useMemo(() => {
    if (!singleUnit) return false;
    if (!entrySummaryQuery.data || summaryHasUnanalyzed(entrySummaryQuery.data.content)) return false;
    if (!hasResultsCsv) return true;
    if (!entryCsvQuery.data) return false;
    const { matched, total } = matchUnitCsvRows(entryCsvQuery.data.content, singleUnit);
    return total > 0 && matched.length === total;
  }, [singleUnit, entrySummaryQuery.data, hasResultsCsv, entryCsvQuery.data]);

  const singleCollapsePending =
    singleUnit !== null &&
    (entrySummaryQuery.isPending || (hasResultsCsv && entryCsvQuery.isPending));

  const groups = canCollapseSingle || singleCollapsePending ? collapsedGroups : fullGroups;
  const combinedUnit = useMemo(() => {
    if (path === "results.csv") return null;
    if (canCollapseSingle && singleUnit && (path === detail.entryFile || unitOwnsPath(singleUnit, path))) {
      return singleUnit;
    }
    const matched = units.find((unit) => unitOwnsPath(unit, path));
    return matched && matched.attempts.length > 0 ? matched : null;
  }, [path, canCollapseSingle, singleUnit, detail.entryFile, units]);

  const file = useQuery({
    queryKey: ["analyses", identity.userId, analysisId, "file", path],
    queryFn: ({ signal }) => fetchAnalysisFile(analysisId, path, signal),
    enabled: combinedUnit === null && !(path === detail.entryFile && singleCollapsePending),
  });
  useEffect(
    /** Scroll only after the cited report has rendered, including repeat fragment clicks. */
    () => {
      if (!opened?.fragment || file.data?.path !== opened.path) return;
      const id = headingPrefix + opened.fragment;
      const heading = Array.from(report.current?.querySelectorAll("[id]") ?? []).find(
        /** Compare IDs directly so report fragments never become CSS selectors. */
        (node) => node.id === id,
      );
      heading?.scrollIntoView({ block: "start" });
    },
    [opened, file.data, headingPrefix],
  );
  const citationPaths = useMemo(
    /** Build one membership index per report manifest, rather than scanning per link. */
    () => readablePaths(detail.files),
    [detail.files],
  );
  const citations = useCitations(file.data?.path, citationPaths, onOpen);
  /** Open *next* in this analysis. */
  const setSelected = (next: string) => onOpen({ path: next });
  return (
    <div className="flex flex-col gap-4 md:flex-row">
      <nav aria-label="Analysis files" className="shrink-0 font-mono text-[12px] md:w-60">
        {groups.map((group) => {
          /** Render one file or task entry in the analysis sidebar. */
          const item = (entry: NavFile, active = entry.path === path) => (
            <li key={entry.path}>
              <button
                type="button"
                aria-current={active ? "page" : undefined}
                className={active ? "text-left text-text" : "text-left text-muted hover:text-text"}
                onClick={() => setSelected(entry.path)}
              >
                {entry.label}
              </button>
            </li>
          );
          const tasks = group.tasks.length > 0 ? (
            <details open={group.tasks.some((unit) => unitOwnsPath(unit, path))}>
              <summary className="cursor-pointer text-faint hover:text-text">{group.tasks.length} task reports</summary>
              <ul className="pl-2">{group.tasks.map((unit) => item({ path: unit.path, label: unit.label }, unitOwnsPath(unit, path)))}</ul>
            </details>
          ) : null;
          // The top group stays open; each section folds to its one name line.
          return group === groups[0] ? (
            <div key={group.label} className="mb-3">
              <div className="mb-1 text-faint">{group.label}</div>
              <ul>
                {group.files.map((entry) =>
                  item(
                    entry,
                    entry.path === path ||
                      (canCollapseSingle &&
                        singleUnit !== null &&
                        entry.path === detail.entryFile &&
                        unitOwnsPath(singleUnit, path)),
                  ),
                )}
              </ul>
            </div>
          ) : (
            <details
              key={group.label}
              className="mb-1"
              open={group.files.some((entry) => entry.path === path) || group.tasks.some((unit) => unitOwnsPath(unit, path))}
            >
              <summary className="cursor-pointer text-muted hover:text-text">{group.label}</summary>
              <ul className="pl-2">{group.files.map((entry) => item(entry))}</ul>
              <div className="pl-2">{tasks}</div>
            </details>
          );
        })}
      </nav>
      <section ref={report} aria-label="Analysis file" className="min-w-0 flex-1">
        {lead}
        {combinedUnit ? (
          <CombinedTaskReport
            key={combinedUnit.path}
            analysisId={analysisId}
            unit={combinedUnit}
            hasResultsCsv={hasResultsCsv}
            citationPaths={citationPaths}
            headingPrefix={headingPrefix}
            opened={opened}
            onOpen={onOpen}
          />
        ) : (
          <>
            {file.isError ? <p role="alert" className="text-sm text-err">{path} could not be read.</p> : null}
            {file.data ? (
              file.data.path.endsWith(".csv") ? (
                <div className="paper paper-report report rounded-xl border px-6 py-6">
                  <ResultsTable key={analysisId} text={file.data.content} comparison={detail.targetKind === "comparison"} />
                </div>
              ) : (
                // Review (Codex, PR 783), shown edge-case: only contributors publish, a file
                // is capped at 2 MiB, and the transcript viewer renders agent-written
                // Markdown the same way; truncating would hide part of the report.
                <div className="paper paper-report report rounded-xl border px-6 py-6">
                  <div className="report-prose max-w-[85ch]">
                    <ReportMarkdown key={file.data.path} content={file.data.content} headingPrefix={headingPrefix} components={citations} />
                  </div>
                </div>
              )
            ) : null}
          </>
        )}
      </section>
    </div>
  );
}
