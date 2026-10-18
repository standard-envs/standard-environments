"use client";

import { useQuery } from "@tanstack/react-query";
import { useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";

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

interface NavFile {
  readonly path: string;
  readonly label: string;
}

interface NavGroup {
  readonly label: string;
  /** The group's own reports: its summary and analysis, or the report's top files. */
  readonly files: readonly NavFile[];
  /** One report per task, folded so a large group does not bury the next. */
  readonly tasks: readonly NavFile[];
}

/** Show scores and deltas to three places and missing cells as a dash. */
function cell(name: string, value: string | undefined): string {
  if (!value) return "—";
  const number = Number(value);
  return ["reward", "baseline", "candidate", "delta"].includes(name) && Number.isFinite(number) ? number.toFixed(3) : value;
}

/** Markdown with HTML comments removed: the shared renderer shows raw HTML as text. */
export function withoutComments(text: string): string {
  return text.replace(/<!--[\s\S]*?-->\s*/g, "");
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
  try {
    const base = current.split("/").map(encodeURIComponent).join("/");
    const url = new URL(href, `https://report.invalid/${base}`);
    const path = decodeURIComponent(url.pathname.slice(1));
    const fragment = decodeURIComponent(url.hash.slice(1));
    return paths.has(path) ? { path, fragment } : null;
  } catch {
    return null;
  }
}

/** The report's readable files, grouped as the side list shows them. */
function navGroups(files: readonly ManifestEntry[], entryFile: string): NavGroup[] {
  const paths = files.filter((file) => !file.directory).map((file) => file.path);
  const top: NavGroup = {
    label: "Report",
    files: [
      { path: entryFile, label: "Summary" },
      ...(paths.includes("results.csv") ? [{ path: "results.csv", label: "Results table" }] : []),
    ],
    tasks: [],
  };
  const sections = new Map<string, NavFile[]>();
  for (const path of paths) {
    const match = /^sections\/([^/]+)\/(.+\.md)$/.exec(path);
    if (!match) continue;
    const [, group, rest] = match;
    const label = rest === "summary.md" ? "Summary" : rest === "analysis.md" ? "Analysis" : rest.replace(/^tasks\//, "").replace(/\.md$/, "");
    sections.set(group, [...(sections.get(group) ?? []), { path, label }]);
  }
  const own = (entry: NavFile) => !entry.path.includes("/tasks/");
  return [
    top,
    ...[...sections.entries()]
      .sort(([left], [right]) => left.localeCompare(right))
      .map(([group, entries]) => ({
        label: group.replaceAll("_", " "),
        files: entries.filter(own).sort((left, right) => (left.label === "Summary" ? -1 : right.label === "Summary" ? 1 : 0)),
        tasks: entries.filter((entry) => !own(entry)).sort((left, right) => left.label.localeCompare(right.label)),
      })),
  ];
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
  const file = useQuery({
    queryKey: ["analyses", identity.userId, analysisId, "file", path],
    queryFn: ({ signal }) => fetchAnalysisFile(analysisId, path, signal),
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
  const groups = navGroups(detail.files, detail.entryFile);
  /** Open *next* in this analysis. */
  const setSelected = (next: string) => onOpen({ path: next });
  return (
    <div className="flex flex-col gap-4 md:flex-row">
      <nav aria-label="Analysis files" className="shrink-0 font-mono text-[12px] md:w-60">
        {groups.map((group) => {
          const item = (entry: NavFile) => (
            <li key={entry.path}>
              <button
                type="button"
                aria-current={entry.path === path ? "page" : undefined}
                className={entry.path === path ? "text-text" : "text-muted hover:text-text"}
                onClick={() => setSelected(entry.path)}
              >
                {entry.label}
              </button>
            </li>
          );
          const tasks = group.tasks.length > 0 ? (
            <details open={group.tasks.some((entry) => entry.path === path)}>
              <summary className="cursor-pointer text-faint hover:text-text">{group.tasks.length} task reports</summary>
              <ul className="pl-2">{group.tasks.map(item)}</ul>
            </details>
          ) : null;
          // The top group stays open; each section folds to its one name line.
          return group === groups[0] ? (
            <div key={group.label} className="mb-3">
              <div className="mb-1 text-faint">{group.label}</div>
              <ul>{group.files.map(item)}</ul>
            </div>
          ) : (
            <details key={group.label} className="mb-1" open={[...group.files, ...group.tasks].some((entry) => entry.path === path)}>
              <summary className="cursor-pointer text-muted hover:text-text">{group.label}</summary>
              <ul className="pl-2">{group.files.map(item)}</ul>
              <div className="pl-2">{tasks}</div>
            </details>
          );
        })}
      </nav>
      <section ref={report} aria-label="Analysis file" className="min-w-0 flex-1">
        {lead}
        {file.isError ? <p role="alert" className="text-sm text-err">{path} could not be read.</p> : null}
        {file.data ? (
          file.data.path.endsWith(".csv") ? (
            <div className="paper paper-report report rounded-xl border px-6 py-6"><ResultsTable key={analysisId} text={file.data.content} comparison={detail.targetKind === "comparison"} /></div>
          ) : (
            // Review (Codex, PR 783), shown edge-case: only contributors publish, a file
            // is capped at 2 MiB, and the transcript viewer renders agent-written
            // Markdown the same way; truncating would hide part of the report.
            <div className="paper paper-report report rounded-xl border px-6 py-6"><div className="report-prose max-w-[85ch]">
            <Markdown images={false} headingPrefix={headingPrefix} components={citations}>{withoutComments(file.data.content)}</Markdown>
            </div></div>
          )
        ) : null}
      </section>
    </div>
  );
}
