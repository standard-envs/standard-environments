"use client";

import { useQuery } from "@tanstack/react-query";
import { useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";

import {
  RESULT_PAGE,
  analyzeLayout,
  extractEvidenceCoverageNotice,
  formatMetricCell,
  matchUnitCsvRows,
  readablePaths,
  reportFile,
  summaryHasUnanalyzed,
  unitOwnsPath,
  withoutComments,
  type NavFile,
  type OpenedFile,
} from "@/components/analysis-report-layout";
import { CombinedTaskReport, ReportMarkdown, useCitations } from "@/components/analysis-task-report";
import { Button, buttonVariants } from "@/components/ui/button";
import { fetchAnalysisFile, type AnalysisDetail } from "@/data/analyses-client";
import { csvRecords } from "@/lib/csv";
import { useIdentity } from "@/lib/identity";
import { cn } from "@/lib/utils";

export { readablePaths, reportFile, useCitations, withoutComments, type OpenedFile };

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
/** A filter is offered only for a column this categorical: the CSV is untrusted. */
const FILTER_CHOICES = 100;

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
                {layout.columns.map((name) => <td key={name} className="px-2 py-1.5 align-top">{formatMetricCell(name, record[name])}</td>)}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {shown.length > mounted.length ? (
        <div className="mt-2">
          <Button type="button" variant="default" size="sm" onClick={() => setLimit(limit + RESULT_PAGE)}>
            {`Show ${Math.min(RESULT_PAGE, shown.length - mounted.length)} more of ${shown.length}`}
          </Button>
        </div>
      ) : null}
    </div>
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
  const { fullGroups, collapsedGroups, units, singleUnit } = useMemo(
    () => analyzeLayout(detail.files, detail.entryFile),
    [detail.files, detail.entryFile],
  );
  const hasResultsCsv = useMemo(
    () => detail.files.some((entry) => !entry.directory && entry.path === "results.csv"),
    [detail.files],
  );
  const fileSizes = useMemo(
    () => new Map(detail.files.filter((entry) => !entry.directory).map((entry) => [entry.path, entry.sizeBytes])),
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

  const singleUnitCsvMatch = useMemo(() => {
    if (!singleUnit || !hasResultsCsv || !entryCsvQuery.data) return null;
    return matchUnitCsvRows(entryCsvQuery.data.content, singleUnit);
  }, [singleUnit, hasResultsCsv, entryCsvQuery.data]);

  const canCollapseSingle = useMemo(() => {
    if (!singleUnit) return false;
    if (!entrySummaryQuery.data || summaryHasUnanalyzed(entrySummaryQuery.data.content)) return false;
    if (!hasResultsCsv) return true;
    if (!singleUnitCsvMatch) return false;
    return singleUnitCsvMatch.total > 0 && singleUnitCsvMatch.matched.length === singleUnitCsvMatch.total;
  }, [singleUnit, entrySummaryQuery.data, hasResultsCsv, singleUnitCsvMatch]);

  const evidenceNotice = useMemo(
    () => (canCollapseSingle ? extractEvidenceCoverageNotice(entrySummaryQuery.data?.content) : null),
    [canCollapseSingle, entrySummaryQuery.data?.content],
  );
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
          /** Render one file or task entry in the analysis sidebar with visible button styling. */
          const item = (entry: NavFile, active = entry.path === path) => (
            <li key={entry.path} className="mb-1">
              <button
                type="button"
                aria-current={active ? "page" : undefined}
                className={cn(
                  buttonVariants({ variant: "default", size: "sm" }),
                  "h-auto w-full justify-start whitespace-normal py-1 text-left font-mono text-[12px] font-normal",
                  active ? "border-accent text-text" : "text-muted hover:text-text",
                )}
                onClick={() => setSelected(entry.path)}
              >
                {entry.label}
              </button>
            </li>
          );
          const tasks = group.tasks.length > 0 ? (
            <details open={group.tasks.some((unit) => unitOwnsPath(unit, path))}>
              <summary className="mb-1 cursor-pointer text-faint hover:text-text">{group.tasks.length} task reports</summary>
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
              <summary className="mb-1 cursor-pointer text-muted hover:text-text">{group.label}</summary>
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
            key={`${analysisId}:${combinedUnit.path}`}
            analysisId={analysisId}
            entryFile={detail.entryFile}
            unit={combinedUnit}
            hasResultsCsv={hasResultsCsv}
            preparsedRows={canCollapseSingle && combinedUnit === singleUnit && singleUnitCsvMatch ? singleUnitCsvMatch.matched : undefined}
            fileSizes={fileSizes}
            evidenceNotice={evidenceNotice}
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
                <div data-theme="light" className="paper paper-report report rounded-xl border px-6 py-6">
                  <ResultsTable key={analysisId} text={file.data.content} comparison={detail.targetKind === "comparison"} />
                </div>
              ) : (
                // Review (Codex, PR 783), shown edge-case: only contributors publish, a file
                // is capped at 2 MiB, and the transcript viewer renders agent-written
                // Markdown the same way; truncating would hide part of the report.
                <div data-theme="light" className="paper paper-report report rounded-xl border px-6 py-6">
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
