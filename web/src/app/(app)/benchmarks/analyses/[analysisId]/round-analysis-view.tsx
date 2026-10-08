"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useMemo, useState } from "react";

import { Chip } from "@/components/ui/chip";
import { Markdown } from "@/components/ui/markdown";
import { WorkspaceHeader } from "@/components/workspace-header";
import type { ManifestEntry } from "@/data/dataset-client";
import {
  fetchRoundAnalyses,
  fetchRoundAnalysis,
  fetchRoundAnalysisFile,
} from "@/data/round-analyses-client";
import { csvRecords } from "@/lib/csv";
import { useIdentity } from "@/lib/identity";
import { formatViewerDate } from "@/lib/utils";

/** The results.csv columns worth a glance; the rest stay in the file. */
const RESULT_COLUMNS = ["task_name", "capability_label", "outcome", "reward", "error_type", "failure_mode"] as const;
/** Rows mounted at a time: a published CSV is untrusted and may hold huge row counts. */
const RESULT_PAGE = 500;
/** Columns a reader narrows the results by. */
const RESULT_FILTERS = ["outcome", "error_type", "capability_label"] as const;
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

/** A results cell as shown: rewards to three places, an empty cell as a dash. */
function cell(name: string, value: string | undefined): string {
  if (!value) return "—";
  const number = Number(value);
  return name === "reward" && Number.isFinite(number) ? number.toFixed(3) : value;
}

/** Markdown with HTML comments removed: the shared renderer shows raw HTML as text. */
function withoutComments(text: string): string {
  return text.replace(/<!--[\s\S]*?-->\s*/g, "");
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

/** results.csv as a table a reader filters by outcome, error type and capability. */
function ResultsTable({ text }: { text: string }) {
  const records = useMemo(() => csvRecords(text), [text]);
  const [filters, setFilters] = useState<Record<string, string>>({});
  const [limit, setLimit] = useState(RESULT_PAGE);
  const shown = records.filter((record) => RESULT_FILTERS.every((name) => !filters[name] || record[name] === filters[name]));
  const mounted = shown.slice(0, limit);
  return (
    <div>
      <div className="mb-2 flex flex-wrap gap-3 font-mono text-[11px] text-faint">
        {RESULT_FILTERS.map((name) => {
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
        <span>{shown.length} of {records.length} executions</span>
      </div>
      <div className="overflow-x-auto">
        <table aria-label="Analysis results" className="w-full text-left text-sm">
          <thead className="text-faint">
            <tr>{RESULT_COLUMNS.map((name) => <th key={name} className="px-2 py-1 font-normal">{name.replaceAll("_", " ")}</th>)}</tr>
          </thead>
          <tbody>
            {mounted.map((record, index) => (
              <tr key={`${record.trial_id ?? ""}-${record.job_id ?? ""}-${index}`} className="border-t border-border-soft">
                {RESULT_COLUMNS.map((name) => <td key={name} className="px-2 py-1.5 align-top">{cell(name, record[name])}</td>)}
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

/** One published analysis of a round: its summary, sections and results table. */
export function RoundAnalysisView({ analysisId }: { analysisId: string }) {
  const { identity } = useIdentity();
  const analysis = useQuery({
    queryKey: ["round-analyses", identity.userId, analysisId],
    queryFn: ({ signal }) => fetchRoundAnalysis(analysisId, signal),
  });
  const [selected, setSelected] = useState<string | null>(null);
  const path = selected ?? analysis.data?.entryFile ?? null;
  const file = useQuery({
    queryKey: ["round-analyses", identity.userId, analysisId, "file", path],
    queryFn: ({ signal }) => fetchRoundAnalysisFile(analysisId, path!, signal),
    enabled: path !== null && analysis.isSuccess,
  });
  const detail = analysis.data;
  const groups = detail ? navGroups(detail.files, detail.entryFile) : [];
  const others = useQuery({
    queryKey: ["round-analyses", identity.userId, "round", detail?.roundId],
    queryFn: ({ signal }) => fetchRoundAnalyses(detail!.roundId, signal),
    enabled: detail !== undefined,
  });
  const earlier = (others.data ?? []).filter((entry) => entry.analysisId !== analysisId);

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        eyebrow={
          detail ? (
            <Link href={`/benchmarks/${detail.datasetId}`} className="hover:text-text">
              benchmark / round analysis
            </Link>
          ) : "benchmark / round analysis"
        }
        title={detail ? `Round #${detail.roundNumber} analysis` : "Round analysis"}
        description={
          detail
            ? `${detail.producer}${detail.model ? ` · ${detail.model}` : ""} · by ${detail.author} · ${formatViewerDate(detail.createdAt)}`
            : "A published analysis of one completed round."
        }
        meta={
          detail ? (
            <>
              <Chip title={detail.configDigest}>revision {detail.roundRevision}</Chip>
              {detail.stale ? (
                <Chip tone="warn" title="The round's members changed after this analysis read it">
                  round now at revision {detail.currentRevision}
                </Chip>
              ) : null}
            </>
          ) : null
        }
      />
      {analysis.isError ? (
        <p role="alert" className="px-4 py-3 text-sm text-err">This analysis could not be loaded.</p>
      ) : null}
      {detail ? (
        <div className="flex flex-col gap-4 px-4 py-3 md:flex-row">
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
          <section aria-label="Analysis file" className="min-w-0 flex-1">
            {earlier.length > 0 ? (
              <nav aria-label="Other analyses of this round" className="mb-3 flex flex-wrap gap-x-3 font-mono text-[11px] text-faint">
                <span>Other analyses of this round:</span>
                {earlier.map((entry) => (
                  <Link key={entry.analysisId} href={`/benchmarks/analyses/${entry.analysisId}`} className="text-muted hover:text-text">
                    {formatViewerDate(entry.createdAt)} · {entry.producer} · revision {entry.roundRevision}
                  </Link>
                ))}
              </nav>
            ) : null}
            {file.isError ? <p role="alert" className="text-sm text-err">{path} could not be read.</p> : null}
            {file.data ? (
              file.data.path.endsWith(".csv") ? (
                <ResultsTable text={file.data.content} />
              ) : (
                // Review (Codex, PR 783), shown edge-case: only contributors publish, a file
                // is capped at 2 MiB, and the transcript viewer renders agent-written
                // Markdown the same way; truncating would hide part of the report.
                <Markdown images={false}>{withoutComments(file.data.content)}</Markdown>
              )
            ) : null}
          </section>
        </div>
      ) : null}
    </div>
  );
}
