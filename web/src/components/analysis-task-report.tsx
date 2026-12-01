"use client";

import { useQueries } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { Components } from "react-markdown";

import {
  RESULT_PAGE,
  formatGraderCell,
  formatMetricCell,
  matchUnitCsvRows,
  reportFile,
  rowAttemptNumber,
  splitTypedJson,
  type OpenedFile,
  type TaskUnit,
} from "@/components/analysis-report-layout";
import { Button, buttonVariants } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { Markdown, MarkdownLink } from "@/components/ui/markdown";
import { fetchAnalysisFile } from "@/data/analyses-client";
import { useIdentity } from "@/lib/identity";
import { cn } from "@/lib/utils";

/** Attempts fetched per page (security review 2026-12-01, PR #3085): a published
 *  manifest may hold up to 100,000 entries and must not fan out unbounded fetches. */
const ATTEMPT_PAGE = 5;
/** Cumulative initial Markdown byte budget (security review 2026-12-01, PR #3085,
 *  matching the 2 MiB single-file limit from PR #783): keeps combined initial fetch
 *  and DOM size no larger than the single-file view while normal reports load whole. */
export const COMBINED_RENDER_BUDGET_BYTES = 2 * 1024 * 1024;
const UTF8 = new TextEncoder();

/** Return the UTF-8 byte length of *text*, not its UTF-16 code unit length. */
function utf8ByteLength(text: string): number {
  return UTF8.encode(text).byteLength;
}

/** Human label for a deferred attempt button in the combined task sheet. */
function deferredSectionLabel(path: string, unit: TaskUnit): string {
  const attempt = unit.attempts.find((entry) => entry.path === path);
  return attempt ? `Load attempt ${attempt.number}` : "Load section";
}

/** Render a results.csv boolean pass field with distinct ok/err status styling. */
function renderPassed(value: string | undefined): ReactNode {
  const normalized = value?.trim().toLowerCase();
  if (normalized === "true") return <Chip tone="ok">Pass</Chip>;
  if (normalized === "false") return <Chip tone="err">Fail</Chip>;
  return "—";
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
                  <td className="px-3 py-1.5 tabular-nums">{formatMetricCell("reward", row.reward)}</td>
                  <td className="px-3 py-1.5">{renderPassed(row.passed)}</td>
                  {hasPassRule ? <td className="px-3 py-1.5">{row.pass_rule?.trim() || "—"}</td> : null}
                  <td className="px-3 py-1.5 tabular-nums">{formatMetricCell("own_score", row.own_score)}</td>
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
          <Button type="button" variant="default" size="sm" onClick={() => setLimit((n) => n + RESULT_PAGE)}>
            {`Show ${Math.min(RESULT_PAGE, ordered.length - mounted.length)} more of ${ordered.length}`}
          </Button>
        </div>
      ) : null}
    </div>
  );
}

/** Markdown prose with trailing typed-fields JSON collapsed behind a button-styled toggle. */
export function ReportMarkdown({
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
          <button
            type="button"
            className={cn(
              buttonVariants({ variant: "default", size: "sm" }),
              "h-auto px-1.5 py-0 align-baseline text-accent",
            )}
            onClick={() => openRef.current(destination)}
          >
            {children}
          </button>
        );
      },
    }),
    [current, paths],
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

/** Render one unit's summary and paginated attempts stacked below a compact summary table. */
export function CombinedTaskReport({
  analysisId,
  entryFile,
  unit,
  hasResultsCsv,
  fileSizes,
  evidenceNotice,
  citationPaths,
  headingPrefix,
  opened,
  onOpen,
}: {
  analysisId: string;
  entryFile: string;
  unit: TaskUnit;
  hasResultsCsv: boolean;
  fileSizes: ReadonlyMap<string, number | null>;
  evidenceNotice?: string | null;
  citationPaths: ReadonlySet<string>;
  headingPrefix: string;
  opened: OpenedFile | null;
  onOpen: (next: OpenedFile) => void;
}) {
  const { identity } = useIdentity();
  const [attemptLimit, setAttemptLimit] = useState(ATTEMPT_PAGE);
  const [expandedPaths, setExpandedPaths] = useState<ReadonlySet<string>>(() => new Set());
  const normalizedOpenedPath = opened?.path === entryFile ? unit.path : opened?.path;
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
  // Enforce COMBINED_RENDER_BUDGET_BYTES before fetching using manifest sizes so oversized
  // attempts load only on demand, while keeping section 0 and any explicit target fetched.
  const fetchedSectionSet = useMemo(() => {
    const allowed = new Set<string>();
    let bytes = 0;
    sectionPaths.forEach((sectionPath, index) => {
      const explicit = index === 0 || sectionPath === normalizedOpenedPath || expandedPaths.has(sectionPath);
      const size = fileSizes.get(sectionPath) ?? 0;
      if (explicit || bytes + size <= COMBINED_RENDER_BUDGET_BYTES) {
        allowed.add(sectionPath);
        bytes += size;
      }
    });
    return allowed;
  }, [sectionPaths, normalizedOpenedPath, expandedPaths, fileSizes]);
  const queryPaths = useMemo(
    () => [
      ...(hasResultsCsv ? ["results.csv"] : []),
      ...sectionPaths.filter((sectionPath) => fetchedSectionSet.has(sectionPath)),
    ],
    [hasResultsCsv, sectionPaths, fetchedSectionSet],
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

  // Also enforce COMBINED_RENDER_BUDGET_BYTES against fetched UTF-8 byte lengths in case a
  // manifest omitted sizeBytes or understated the payload size.
  const renderedSectionSet = useMemo(() => {
    const allowed = new Set<string>();
    let bytes = 0;
    sectionPaths.forEach((sectionPath, index) => {
      if (!fetchedSectionSet.has(sectionPath)) return;
      const content = byPath.get(sectionPath)?.content;
      const explicit = index === 0 || sectionPath === normalizedOpenedPath || expandedPaths.has(sectionPath);
      const size = content ? utf8ByteLength(content) : 0;
      if (explicit || bytes + size <= COMBINED_RENDER_BUDGET_BYTES) {
        allowed.add(sectionPath);
        bytes += size;
      }
    });
    return allowed;
  }, [sectionPaths, fetchedSectionSet, byPath, normalizedOpenedPath, expandedPaths]);

  /** Expand one deferred section on demand. */
  const expandSection = (sectionPath: string) =>
    setExpandedPaths((prev) => {
      const next = new Set(prev);
      next.add(sectionPath);
      return next;
    });

  const csvEntry = byPath.get("results.csv");
  const unitRows = useMemo(() => matchUnitCsvRows(csvEntry?.content, unit).matched, [csvEntry?.content, unit]);

  const summaryCitations = useCitations(unit.summaryPath ?? unit.path, citationPaths, onOpen);
  const containerRef = useRef<HTMLDivElement>(null);
  const lastScrolledRef = useRef<OpenedFile | null>(null);

  const openedContent = normalizedOpenedPath ? byPath.get(normalizedOpenedPath)?.content : undefined;
  useEffect(() => {
    if (!opened?.path || !normalizedOpenedPath || !openedContent || lastScrolledRef.current === opened) return;
    const sectionIndex = sectionPaths.indexOf(normalizedOpenedPath);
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
    // Returning to the unit's canonical top or entry alias lands at the top of the sheet so
    // the Run summary table and any CSV alert stay in view; other attempt links jump directly.
    if (normalizedOpenedPath === unit.path || opened.path === entryFile) {
      lastScrolledRef.current = opened;
      containerRef.current?.scrollIntoView?.({ block: "start" });
      return;
    }
    const anchor = Array.from(containerRef.current?.querySelectorAll("[data-attempt-path]") ?? []).find(
      (node) => node.getAttribute("data-attempt-path") === normalizedOpenedPath,
    );
    if (anchor) {
      lastScrolledRef.current = opened;
      anchor.scrollIntoView?.({ block: "start" });
    }
  }, [opened, normalizedOpenedPath, openedContent, sectionPaths, headingPrefix, unit.path, entryFile]);

  const remainingAttempts = unit.attempts.length - visibleAttempts.length;
  const nextCount = Math.min(ATTEMPT_PAGE, remainingAttempts);
  return (
    <div ref={containerRef} className="paper paper-report report rounded-xl border px-6 py-6">
      {evidenceNotice ? (
        <p role="note" className="mb-4 rounded-lg border border-border bg-panel px-3 py-2 text-xs text-muted">
          {evidenceNotice}
        </p>
      ) : null}
      {hasResultsCsv && csvEntry?.isError ? (
        <p role="alert" className="mb-4 text-sm text-err">results.csv could not be read.</p>
      ) : null}
      <CompactTaskSummaryTable rows={unitRows} />
      <div className="report-prose max-w-[85ch] space-y-8">
        {sectionPaths.map((sectionPath, index) => {
          const entry = byPath.get(sectionPath);
          const citations = sectionPath === unit.summaryPath ? summaryCitations : undefined;
          const deferred = !fetchedSectionSet.has(sectionPath) || (Boolean(entry?.content) && !renderedSectionSet.has(sectionPath));
          return (
            <div
              key={sectionPath}
              data-attempt-path={sectionPath}
              className={index > 0 ? "border-t border-border pt-6" : undefined}
            >
              {deferred ? (
                <Button
                  type="button"
                  variant="default"
                  size="sm"
                  onClick={() => expandSection(sectionPath)}
                >
                  {deferredSectionLabel(sectionPath, unit)}
                </Button>
              ) : (
                <>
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
                </>
              )}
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
            {`Show ${nextCount} more ${nextCount === 1 ? "attempt" : "attempts"} (${remainingAttempts} remaining)`}
          </Button>
        </div>
      ) : null}
    </div>
  );
}
