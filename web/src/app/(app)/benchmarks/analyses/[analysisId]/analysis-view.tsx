"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useId, useMemo, useRef, useState } from "react";

import { AnalysisDeleteMenu } from "@/components/analysis-delete";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { Markdown, MarkdownLink } from "@/components/ui/markdown";
import { WorkspaceHeader } from "@/components/workspace-header";
import type { ManifestEntry } from "@/data/dataset-client";
import {
  analysesKey,
  cancelAnalysis,
  fetchAnalyses,
  fetchAnalysis,
  fetchAnalysisFile,
  analyzedTarget,
  type AnalysisDetail,
  type AnalysisTarget,
} from "@/data/analyses-client";
import { csvRecords } from "@/lib/csv";
import { useIdentity } from "@/lib/identity";
import { formatViewerDate } from "@/lib/utils";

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
function withoutComments(text: string): string {
  return text.replace(/<!--[\s\S]*?-->\s*/g, "");
}

/** Index retained Markdown and the one CSV schema supported by the results table. */
function readablePaths(files: readonly ManifestEntry[]): ReadonlySet<string> {
  const paths = new Set<string>();
  for (const entry of files) {
    const path = entry.path;
    if (!entry.directory && (/\.md$/i.test(path) || path === "results.csv")) paths.add(path);
  }
  return paths;
}

/** Resolve file-relative citations against an encoded manifest path and retained index. */
function reportFile(href: string, current: string, paths: ReadonlySet<string>): { path: string; fragment: string } | null {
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

/** The target an analysis read, as the list routes name it. */
// Review (CI, PR 819), shown invalid: the table's checks `round_target` and
// `run_group_target` make each kind carry its id, so these assertions cannot fail on a
// row the API returns; a union type would restate that constraint, not enforce it.
function targetOf(detail: AnalysisDetail): AnalysisTarget | null {
  if (detail.targetKind === "comparison" || detail.targetKind === "refinement") return null;
  if (detail.targetKind === "round") return { kind: "round", roundId: detail.roundId! };
  if (detail.targetKind === "run_group") return { kind: "run_group", groupId: detail.groupId! };
  return { kind: "jobs", jobIds: detail.jobIds };
}

/** The header's link back, title and what the analysis read, per target kind. */
function heading(detail: AnalysisDetail): { href: string; eyebrow: string; title: string } {
  if (detail.targetKind === "refinement") return {
    href: "/settings?section=plugins", eyebrow: "plugins / skill refinement", title: "Skill refinement",
  };
  if (detail.targetKind === "comparison") return {
    href: detail.customBenchmarkId ? `/benchmarks/custom/${detail.customBenchmarkId}?view=analyze&comparison=${detail.analysisId}` : detail.datasetId ? `/benchmarks/${detail.datasetId}?view=analyze&comparison=${detail.analysisId}` : "/tasks",
    eyebrow: "benchmark / comparison", title: "Comparison analysis",
  };
  if (detail.targetKind === "round") {
    return {
      href: `/benchmarks/${detail.datasetId}`,
      eyebrow: "benchmark / round analysis",
      title: `Round #${detail.roundNumber} analysis`,
    };
  }
  if (detail.targetKind === "run_group") {
    return {
      href: detail.customBenchmarkId
        ? `/benchmarks/custom/${detail.customBenchmarkId}`
        : `/benchmarks/${detail.datasetId}`,
      eyebrow: "benchmark / run analysis",
      title: "Run group analysis",
    };
  }
  const count = detail.jobIds.length;
  return { href: "/tasks", eyebrow: "my tasks / analysis", title: `Analysis of ${count} task run${count === 1 ? "" : "s"}` };
}

/** One analysis of a round, run group or chosen jobs: its summary, sections and results. */
export function AnalysisView({ analysisId }: { analysisId: string }) {
  const { identity } = useIdentity();
  const analysis = useQuery({
    queryKey: ["analyses", identity.userId, analysisId],
    queryFn: ({ signal }) => fetchAnalysis(analysisId, signal),
    // A launched analysis fills when its run is filed; until then, check back.
    refetchInterval: (query) => (query.state.data?.status === "queued" ? 5000 : false),
  });
  const queryClient = useQueryClient();
  const cancel = useMutation({
    mutationFn: () => cancelAnalysis(analysisId),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: ["analyses", identity.userId, analysisId] }),
  });
  // The open file belongs to one analysis; navigating to another opens its entry file.
  const [opened, setOpened] = useState<{ analysisId: string; path: string; fragment?: string } | null>(null);
  const report = useRef<HTMLElement>(null);
  const headingPrefix = `${useId()}-report-`;
  const selected = opened?.analysisId === analysisId ? opened.path : null;
  /** Open *next* in this analysis. */
  const setSelected = (next: string) => setOpened({ analysisId, path: next });
  const path = selected ?? analysis.data?.entryFile ?? null;
  const ready = analysis.data?.status === "ready";
  const file = useQuery({
    queryKey: ["analyses", identity.userId, analysisId, "file", path],
    queryFn: ({ signal }) => fetchAnalysisFile(analysisId, path!, signal),
    enabled: path !== null && ready,
  });
  useEffect(
    /** Scroll only after the cited report has rendered, including repeat fragment clicks. */
    () => {
      if (opened?.analysisId !== analysisId || !opened.fragment || file.data?.path !== opened.path) return;
      const id = headingPrefix + opened.fragment;
      const heading = Array.from(report.current?.querySelectorAll("[id]") ?? []).find(
        /** Compare IDs directly so report fragments never become CSS selectors. */
        (node) => node.id === id,
      );
      heading?.scrollIntoView({ block: "start" });
    },
    [opened, analysisId, file.data, headingPrefix],
  );
  const detail = analysis.data;
  const citationPaths = useMemo(
    /** Build one membership index per report manifest, rather than scanning per link. */
    () => readablePaths(detail?.files ?? []),
    [detail?.files],
  );
  const groups = detail && ready ? navGroups(detail.files, detail.entryFile) : [];
  const target = detail ? targetOf(detail) : null;
  const others = useQuery({
    queryKey: analysesKey(identity.userId, target!),
    queryFn: ({ signal }) => fetchAnalyses(target!, signal),
    enabled: target !== null,
  });
  // A jobs list holds every analysis naming any of these jobs; only the same set is this target's.
  const earlier = (others.data ?? []).filter(
    (entry) =>
      entry.analysisId !== analysisId && target !== null && analyzedTarget(entry, target),
  );
  const head = detail ? heading(detail) : null;
  const router = useRouter();

  /** Return to the source without selecting the comparison that was just deleted. */
  function leaveDeletedAnalysis() {
    const url = new URL(head?.href ?? "/benchmarks", window.location.origin);
    url.searchParams.delete("comparison");
    router.replace(`${url.pathname}${url.search}${url.hash}`);
  }
  // Reachable whatever this analysis's status, so a queued or failed one still links its others.
  const othersNav =
    earlier.length > 0 ? (
      <nav aria-label="Other analyses of this target" className="mb-3 flex flex-wrap gap-x-3 font-mono text-[11px] text-faint">
        <span>Other analyses:</span>
        {earlier.map((entry) => (
          <Link key={entry.analysisId} href={`/benchmarks/analyses/${entry.analysisId}`} className="text-muted hover:text-text">
            {formatViewerDate(entry.createdAt)} · {entry.producer}
            {entry.roundRevision ? ` · revision ${entry.roundRevision}` : ""}
            {entry.status !== "ready" ? ` · ${entry.status}` : ""}
          </Link>
        ))}
      </nav>
    ) : null;

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        eyebrow={
          head ? (
            <Link href={head.href} className="hover:text-text">
              {head.eyebrow}
            </Link>
          ) : "analysis"
        }
        title={head ? head.title : "Analysis"}
        actions={detail ? <AnalysisDeleteMenu analysis={detail} onDeleted={leaveDeletedAnalysis} /> : null}
        description={
          detail
            ? `${detail.producer}${detail.model ? ` · ${detail.model}` : ""} · by ${detail.author} · ${formatViewerDate(detail.createdAt)}`
            : "An analysis of a round, a run group or chosen task runs."
        }
        meta={
          detail ? (
            <>
              {detail.sourceAnalysisIds?.map((id) => <Link key={id} href={`/benchmarks/analyses/${id}`} className="text-accent underline">{id === detail.baselineAnalysisId ? "Baseline" : "Source"} {id.slice(0, 8)}</Link>)}
              {detail.targetKind === "round" ? (
                <Chip title={detail.configDigest ?? undefined}>revision {detail.roundRevision}</Chip>
              ) : null}
              {detail.tokens ? (
                <Chip title={`Analysis usage: ${detail.tokens.cachedInput.toLocaleString()} input tokens were cached`}>
                  Analysis: {detail.tokens.input.toLocaleString()} in · {detail.tokens.output.toLocaleString()} out tokens
                </Chip>
              ) : null}
              {detail.stale ? (
                <Chip tone="warn" title="A source round changed after this analysis read it">
                  {detail.currentRevision ? `round now at revision ${detail.currentRevision}` : "source report is stale"}
                </Chip>
              ) : null}
              {detail.status === "queued" ? <Chip tone="accent">running on {detail.agent}</Chip> : null}
              {detail.status === "failed" ? <Chip tone="err">failed</Chip> : null}
              {detail.status === "cancelled" ? <Chip tone="warn">cancelled</Chip> : null}
            </>
          ) : null
        }
      />
      {analysis.isError ? (
        <p role="alert" className="px-4 py-3 text-sm text-err">This analysis could not be loaded.</p>
      ) : null}
      {detail?.status === "queued" ? (
        <div className="flex items-center gap-3 px-4 py-3">
          <p role="status" className="font-mono text-[12px] text-muted">
            The analysis is running on {detail.agent}; this page fills in when its report is filed.
          </p>
          {detail.canCancel ? (
            <Button variant="ghost" disabled={cancel.isPending || cancel.isSuccess} onClick={() => cancel.mutate()}>
              {cancel.isSuccess ? "Cancelling…" : "Cancel"}
            </Button>
          ) : null}
          {cancel.error ? <span role="alert" className="font-mono text-[11px] text-err">{cancel.error.message}</span> : null}
        </div>
      ) : null}
      {detail?.status === "cancelled" ? (
        <p role="status" className="px-4 py-3 font-mono text-[12px] text-muted">
          This analysis was cancelled before its report was filed.
        </p>
      ) : null}
      {detail?.status === "failed" ? (
        <p role="alert" className="px-4 py-3 text-sm text-err">
          The analysis ended without a report: {detail.error ?? "no reason was recorded"}.
        </p>
      ) : null}
      {detail && !ready && othersNav ? <div className="px-4">{othersNav}</div> : null}
      {detail && ready ? (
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
          <section ref={report} aria-label="Analysis file" className="min-w-0 flex-1">
            {othersNav}
            {file.isError ? <p role="alert" className="text-sm text-err">{path} could not be read.</p> : null}
            {file.data ? (
              file.data.path.endsWith(".csv") ? (
                <div className="paper paper-report report rounded-xl border px-6 py-6"><ResultsTable key={analysisId} text={file.data.content} comparison={detail.targetKind === "comparison"} /></div>
              ) : (
                // Review (Codex, PR 783), shown edge-case: only contributors publish, a file
                // is capped at 2 MiB, and the transcript viewer renders agent-written
                // Markdown the same way; truncating would hide part of the report.
                <div className="paper paper-report report rounded-xl border px-6 py-6"><div className="report-prose max-w-[85ch]">
                <Markdown images={false} headingPrefix={headingPrefix} components={{
                  /** Open retained citations here and preserve ordinary links elsewhere. */
                  a: ({ children, href }) => {
                    const destination = href ? reportFile(href, file.data.path, citationPaths) : null;
                    if (!destination) return <MarkdownLink href={href}>{children}</MarkdownLink>;
                    /** Select the decoded manifest path rather than the citation URL. */
                    const openReport = () => setOpened({ analysisId, ...destination });
                    return (
                      <button type="button" className="text-accent underline underline-offset-2" onClick={openReport}>
                        {children}
                      </button>
                    );
                  },
                }}>{withoutComments(file.data.content)}</Markdown>
                </div></div>
              )
            ) : null}
          </section>
        </div>
      ) : null}
    </div>
  );
}
