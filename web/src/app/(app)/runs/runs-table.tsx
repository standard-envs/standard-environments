"use client";

import { retainedCostLabel } from "@/lib/retained-metrics";

import { RowLink } from "@/components/ui/row-link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import { FourRowScroll, heightWithDetailRows } from "@/components/four-row-scroll";
import { OrgSlot, rawTitle } from "@/components/task-label";
import { UnavailablePanel } from "@/components/unavailable-panel";
import { Button } from "@/components/ui/button";
import { Chip, type ChipProps } from "@/components/ui/chip";
import { STATUS_TONE, stageTone } from "./stage-tone";
import type { PersonName } from "@/data/person-names-client";
import { usePersonNames } from "@/data/person-names-hooks";
import { useCancelRun, useRetryAgentRun, useRuns } from "@/data/runs-hooks";
import {
  displayRunModels,
  passes,
  RUN_PAGE_SIZE,
  RUN_STATUSES,
  runListZeroArgs,
  type Run,
  type RunQuery,
  type RunSort,
  type RunSortOrder,
  type RunStatus,
} from "@/data/runs-client";
import { useZeroReplica } from "@/lib/zero-reads";
import type { ZeroRunCursor } from "@/lib/zero-run-types";
import { cn, formatViewerTimestamp } from "@/lib/utils";

import { isOwnRun, runHref, runLogsHref } from "./run-link";
import { LeaderboardUnrecordedNotice } from "@/components/leaderboard-unrecorded-notice";
import { PreferenceOrReward } from "@/components/preference-or-reward";
import { PreferenceVotesRow } from "@/components/preference-votes";
import { soleTrialId } from "@/lib/human-preference";
import { RunDeleteMenu } from "@/components/run-delete";

/**
 * Every run in one table — searchable, filterable, sortable (principal item
 * 6, 2026-08-27).
 *
 * Every control is a *server* parameter. The client owns the widgets and
 * nothing else, because a client-side filter over one page would leave the
 * pages around it unfiltered, and a sort that only reordered the current
 * page would silently claim to have ranked the whole set.
 *
 * `scope` is the caller's fixed narrowing — the benchmark tab passes its own
 * dataset — and the controls can never widen past it: it is merged last.
 */

const PAGE_SIZE = RUN_PAGE_SIZE;

/** The row a page after the first starts after; null when the page before came from REST, which has no cursor. */
type RunPageStart = ZeroRunCursor | null;
/** The stack of a table that has not paged: the first page starts after no row. */
const FIRST_PAGE: readonly RunPageStart[] = [];

const SINCE_CHOICES = [
  { label: "any time", hours: null },
  { label: "24h", hours: 24 },
  { label: "7d", hours: 24 * 7 },
  { label: "30d", hours: 24 * 30 },
] as const;

/** A live job shows its sandbox stage tier; terminal jobs keep the status tone. */
function runStageTone(run: Run): ChipProps["tone"] {
  return stageTone(run.stage, STATUS_TONE[run.status]);
}

const FAILURE_REASON_LABEL: Readonly<Record<string, string>> = {
  agent_execution: "The agent stopped before grading completed.",
  batch_job_failed: "The phase's Batch VM exited with an error before finishing.",
  bundle_unavailable: "The task bundle could not be prepared.",
  credential_configuration: "The run credential configuration is invalid.",
  credential_unusable: "A required run credential is unavailable.",
  environment_configuration: "The selected execution environment is unavailable.",
  grader_exception: "The grader raised an error; its text is shown above.",
  grader_transport: "The grader could not complete because its connection failed.",
  prelaunch_cleanup: "Prior run cleanup could not be completed.",
  provider_unavailable:
    "The model provider failed or dropped the connection during the run.",
  rate_limit: "The model provider rate-limited the run.",
  run_result_missing: "The run ended without a readable result.",
  runner_transport: "The run could not be started or monitored reliably.",
  task_secret_missing:
    "A secret this task declares is not saved; add it in Settings > Credentials.",
  source_evidence_invalid: "The retained grading evidence is unavailable or invalid.",
  verifier_not_scored: "The verifier did not score the run.",
};

interface SortableColumn {
  readonly key: RunSort;
  readonly label: string;
  /** What the order follows, when the column can show something else. */
  readonly title?: string;
}

const SORTABLE: readonly SortableColumn[] = [
  { key: "status", label: "Status" },
  { key: "reward", label: "Reward", title: "Sorts by the grader's reward; a reviewed run shows people's preference instead" },
  { key: "submitted_at", label: "Submitted" },
];

/** List server-filtered runs with paging controls outside the four-run viewport. */
export function RunsTable({
  devUserId,
  scope = {},
  title = "runs",
  initialSearch = "",
  mineOnly,
  onMineOnlyChange,
}: {
  devUserId: string;
  scope?: RunQuery;
  title?: string;
  initialSearch?: string;
  mineOnly: boolean;
  onMineOnlyChange: (mineOnly: boolean) => void;
}) {
  const router = useRouter();
  const [search, setSearch] = useState(initialSearch);
  const [status, setStatus] = useState<RunStatus | "">("");
  const [sinceHours, setSinceHours] = useState<number | null>(null);
  /**
   * The cutoff is resolved once, when the control changes, and not on every
   * render. A `Date.now()` read during render is both impure (the lint rule
   * that caught it) and wrong here: a moving cutoff changes the query key on
   * every render, refetches forever, and reshuffles rows out from under the
   * page the reader is on.
   */
  const [since, setSince] = useState<string | undefined>(undefined);
  const [sort, setSort] = useState<RunSort>("submitted_at");
  const [order, setOrder] = useState<RunSortOrder>("desc");
  const [starts, setStarts] = useState<readonly RunPageStart[]>(FIRST_PAGE);
  const replica = useZeroReplica();
  const offset = starts.length * PAGE_SIZE;
  const viewportRef = useRef<HTMLDivElement>(null);

  /** Every narrowing returns to the first page and drops the starts walked; see `BenchmarkDetail.filter`. */
  function narrow(apply: () => void) {
    apply();
    setStarts(FIRST_PAGE);
  }

  function toggleSort(key: RunSort) {
    narrow(() => {
      if (sort === key) {
        setOrder(order === "desc" ? "asc" : "desc");
        return;
      }
      setSort(key);
      setOrder("desc");
    });
  }

  const query: RunQuery = {
    ...(search ? { q: search } : {}),
    ...(status ? { status } : {}),
    ...(since ? { since } : {}),
    ...(mineOnly ? { submittedBy: devUserId } : {}),
    sort,
    order,
    offset,
    limit: PAGE_SIZE,
    ...scope,
  };
  // A replica cannot continue a page REST gave for a query it lists, which has no cursor row: one that mounts returns it to the first page.
  // Only the mount does, so pages REST gives while a mounted replica falls back (a row it cannot parse, a revoked window) still page on.
  const [replicaBefore, setReplicaBefore] = useState(replica);
  if (replica !== replicaBefore) {
    setReplicaBefore(replica);
    if (replica && starts.includes(null) && runListZeroArgs({ ...query, offset: 0 })) setStarts(FIRST_PAGE);
  }
  const runs = useRuns(devUserId, query, { start: starts.at(-1) });
  const cancellation = useCancelRun();
  const agentRetry = useRetryAgentRun();

  const page = runs.data;
  const people = usePersonNames((page?.items ?? []).flatMap((run) => (run.org ? [run.org] : [])));
  const viewportKey = JSON.stringify([scope, search, status, since, mineOnly, sort, order, offset, page?.offset]);
  useEffect(() => {
    if (viewportRef.current) viewportRef.current.scrollTop = 0;
  }, [viewportKey]);
  const shown = page ? page.items.length : 0;
  const window =
    page && shown > 0 ? `${page.offset + 1}–${page.offset + shown}` : "0";
  /** Previous and Next, shown under the rows and on an empty later page, which runs can leave while a cursor keeps it live. */
  const pager = page ? (
    <nav
      aria-label="Run pages"
      className="flex items-center justify-end gap-2 border-t border-border-soft px-3.5 py-2"
    >
      <Button
        disabled={starts.length === 0}
        onClick={() => setStarts(starts.slice(0, -1))}
      >
        Previous page
      </Button>
      <Button
        // Review (#2004), shown invalid: a run whose sort value passes the cursor lists on the later page at its
        // new place, as a live list must; offset paging would also skip unmoved runs, and freezing pages stops live rows.
        // The held window keeps its old cursor, which a second click would push again.
        disabled={page.offset !== offset || (!page.next && page.offset + shown >= page.total)}
        onClick={() => setStarts([...starts, page.next ?? null])}
      >
        Next page
      </Button>
    </nav>
  ) : null;

  return (
    <section className="surface-card m-4 overflow-hidden sm:m-5">
      <div className="flex flex-wrap items-end gap-2.5 px-3.5 py-2">
        <span className="section-label self-center">{title}</span>

        <label className="grid gap-1 font-mono text-[11px] text-faint">
          Search
          <input
            className="rounded border border-border bg-elev px-2 py-1 text-[12px] text-text"
            value={search}
            placeholder="task, agent, model"
            onChange={(event) => narrow(() => setSearch(event.target.value))}
          />
        </label>

        <label className="grid gap-1 font-mono text-[11px] text-faint">
          Status
          <select
            className="input rounded border border-border bg-elev px-2 py-1 text-[12px] text-text"
            value={status}
            onChange={(event) =>
              narrow(() => setStatus(event.target.value as RunStatus | ""))
            }
          >
            <option value="">any status</option>
            {RUN_STATUSES.map((value) => (
              <option key={value} value={value}>
                {value}
              </option>
            ))}
          </select>
        </label>

        <label className="grid gap-1 font-mono text-[11px] text-faint">
          Since
          <select
            className="input rounded border border-border bg-elev px-2 py-1 text-[12px] text-text"
            value={String(sinceHours ?? "")}
            onChange={(event) =>
              narrow(() => {
                const hours =
                  event.target.value === "" ? null : Number(event.target.value);
                setSinceHours(hours);
                setSince(
                  hours === null
                    ? undefined
                    : new Date(Date.now() - hours * 3_600_000).toISOString(),
                );
              })
            }
          >
            {SINCE_CHOICES.map((choice) => (
              <option key={choice.label} value={String(choice.hours ?? "")}>
                {choice.label}
              </option>
            ))}
          </select>
        </label>

        <label className="flex items-center gap-1.5 self-end py-1 font-mono text-[11px] text-faint">
          <input
            type="checkbox"
            checked={mineOnly}
            onChange={(event) => narrow(() => onMineOnlyChange(event.target.checked))}
          />
          Only mine
        </label>

        <div className="flex-1" />
        <span className="self-center font-mono text-[11px] text-faint">
          {page ? window : "—"}
        </span>
      </div>

      {runs.error ? (
        <p role="alert" className="p-4 font-mono text-[11.5px] text-err">
          {runs.error.message}
        </p>
      ) : page === undefined ? (
        <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>
      ) : page === null ? (
        <UnavailablePanel endpoint="GET /runs">
          Every run this identity can see — its own runs including errored
          ones, plus everyone&apos;s runs on public tasks — would be listed
          here, filtered and sorted by the server.
        </UnavailablePanel>
      ) : shown === 0 ? (
        <>
          <p className="p-4 font-mono text-[11.5px] text-faint">
            No runs match this filter.
          </p>
          {starts.length > 0 && pager}
        </>
      ) : (
        <>
          <FourRowScroll label={title} viewportRef={viewportRef} rowSelector="tr[data-run-row]" rowHeight={runRowHeight}>
          <table className="w-full border-collapse text-[12.5px]">
            <thead className="sticky top-0 z-10 bg-panel">
              <tr className="border-b border-border-soft text-left">
                <SortHeader
                  column={SORTABLE[0]!}
                  sort={sort}
                  order={order}
                  onSort={toggleSort}
                />
                <th className="section-label px-3.5 py-2 font-semibold">Task</th>
                <th className="section-label px-3.5 py-2 font-semibold">
                  Benchmark
                </th>
                <th className="section-label px-3.5 py-2 font-semibold">
                  Agent
                </th>
                <SortHeader
                  column={SORTABLE[1]!}
                  sort={sort}
                  order={order}
                  onSort={toggleSort}
                />
                <th className="section-label px-3.5 py-2 font-semibold">Cost</th>
                <SortHeader
                  column={SORTABLE[2]!}
                  sort={sort}
                  order={order}
                  onSort={toggleSort}
                />
                <th className="section-label px-3.5 py-2 font-semibold">
                  Action
                </th>
              </tr>
            </thead>
            <tbody>
              {page.items.map((run) => (
                <RunRow
                  key={run.jobId}
                  run={run}
                  devUserId={devUserId}
                  onOpen={(href) => router.push(href)}
                  onCancel={() => void cancellation.cancel(run.jobId)}
                  cancelling={cancellation.pendingIds.has(run.jobId)}
                  cancelError={cancellation.errors.get(run.jobId) ?? null}
                  onRetryAgent={() => void agentRetry.retry(run.jobId)}
                  retryingAgent={agentRetry.pendingIds.has(run.jobId)}
                  retryError={agentRetry.errors.get(run.jobId) ?? null}
                  people={people.data}
                />
              ))}
            </tbody>
          </table>
          </FourRowScroll>

          {pager}
        </>
      )}
    </section>
  );
}

/** Include each diagnostic row with the logical run it follows. */
function runRowHeight(row: HTMLElement): number {
  return heightWithDetailRows(row, "data-run-row");
}

function SortHeader({
  column,
  sort,
  order,
  onSort,
}: {
  column: SortableColumn;
  sort: RunSort;
  order: RunSortOrder;
  onSort: (key: RunSort) => void;
}) {
  const active = sort === column.key;
  return (
    <th
      className="section-label px-3.5 py-2 font-semibold"
      aria-sort={active ? (order === "asc" ? "ascending" : "descending") : "none"}
    >
      <button
        type="button"
        className="section-label hover:text-text"
        title={column.title}
        onClick={() => onSort(column.key)}
      >
        {column.label}
        {active ? (order === "asc" ? " ↑" : " ↓") : ""}
      </button>
    </th>
  );
}

/**
 * One run.
 *
 * An errored run is a row with its error in it, never a gap: "in runs, we
 * should show some type of an error log, or something as opposed to this"
 * (principal item 5). `last_error` is the server's text, rendered verbatim
 * under the row it belongs to.
 */
function RunRow({
  run,
  devUserId,
  onOpen,
  onCancel,
  cancelling,
  cancelError,
  onRetryAgent,
  retryingAgent,
  retryError,
  people,
}: {
  run: Run;
  devUserId: string;
  onOpen: (href: string) => void;
  onCancel: () => void;
  cancelling: boolean;
  cancelError: string | null;
  onRetryAgent: () => void;
  retryingAgent: boolean;
  retryError: string | null;
  people: ReadonlyMap<string, PersonName> | undefined;
}) {
  const href = runHref(run, devUserId);
  const logsHref = runLogsHref(run, devUserId);
  const [votesShown, setVotesShown] = useState(false);
  // Review note: a run with votes holds one trial; `prepare_run_group` refuses a reviewed
  // launch with more than one attempt per model, and production held none on 2026-11-03.
  const voteTrialId = soleTrialId(run.trialIds);
  const own = isOwnRun(run, devUserId);
  const active = run.status === "pending" || run.status === "running";
  const hasRowError = Boolean(
    cancelError || retryError || run.lastError || run.failureReason,
  );

  return (
    <>
      <tr
        data-run-row
        className={cn(
          "border-b border-border-soft",
          href ? "cursor-pointer hover:bg-elev" : null,
          hasRowError ? "border-b-0" : null,
        )}
        onClick={href ? () => onOpen(href) : undefined}
      >
        <td className="px-3.5 py-2.5">
          <span className="flex items-center gap-1.5">
            <Chip tone={runStageTone(run)}>{run.stage ?? run.status}</Chip>
            {own ? null : (
              <Chip title={href
                ? "Submitted by another user. Open the trial to inspect its results."
                : "Submitted by another user. No trial is available to open from this row."}>
                {href ? "shared" : "activity"}
              </Chip>
            )}
            {run.retryOfJobId ? (
              <RowLink
                href={`/runs?q=${encodeURIComponent(run.retryOfJobId)}`}
                onClick={(event) => event.stopPropagation()}
              >
                <Chip tone="accent">agent retry</Chip>
              </RowLink>
            ) : null}
            {run.retryOfTrialId ? (
              <RowLink
                href={`/trials/${run.retryOfTrialId}`}
                onClick={(event) => event.stopPropagation()}
              >
                <Chip tone="accent">grading retry</Chip>
              </RowLink>
            ) : null}
          </span>
          <LeaderboardUnrecordedNotice
            reasons={run.evaluationConfigurationUnrecorded ?? []}
            className="mt-1 max-w-[28ch]"
          />
        </td>
        <td className="px-3.5 py-2.5 font-mono text-[12px]">
          {href ? (
            <RowLink
              href={href}
              className="hover:underline"
              title={run.org && run.taskName ? rawTitle(run.org, run.taskName, people) : undefined}
              onClick={(event) => event.stopPropagation()}
            >
              <RunTask run={run} people={people} />
            </RowLink>
          ) : (
            <span title={run.org && run.taskName ? rawTitle(run.org, run.taskName, people) : undefined}>
              <RunTask run={run} people={people} />
            </span>
          )}
          {logsHref ? (
            <RowLink href={logsHref} onClick={(event) => event.stopPropagation()} className="block text-xs text-muted hover:underline">
              Execution logs
            </RowLink>
          ) : null}
        </td>
        <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
          {run.dataset ?? <span className="text-faint">—</span>}
        </td>
        <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
          {run.agent ?? "—"}
          <span className="block text-[10.5px] text-faint">
            {displayRunModels(run.model) ?? "runtime default"}
          </span>
        </td>
        <td
          className={cn(
            "px-3.5 py-2.5 font-mono text-[12px]",
            run.status === "failed"
              ? "text-err"
              : run.reward === null
                ? "text-faint"
                : passes(run.reward, run.solved)
                  ? "text-ok"
                  : "text-warn",
          )}
        >
          {run.status === "failed"
            ? "error"
            : (
              <PreferenceOrReward preference={run.humanPreference} trialId={voteTrialId} reward={run.reward}
                votes={{ shown: votesShown, onToggle: () => setVotesShown((shown) => !shown) }}>
                {run.reward === null ? "not graded" : run.reward.toFixed(2)}
              </PreferenceOrReward>
            )}
        </td>
        <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
          <span title={run.retainedMetrics?.pricing_basis ?? undefined}>{retainedCostLabel(run.costUsd, run.retainedMetrics, "—")}</span>
        </td>
        <td className="px-3.5 py-2.5 font-mono text-[11px] text-faint">
          <time dateTime={run.submittedAt} suppressHydrationWarning>
            {formatViewerTimestamp(run.submittedAt)}
          </time>
        </td>
        <td className="px-3.5 py-2.5 text-right">
          {active && run.cancelRequestedAt !== null ? (
            <span className="font-mono text-[10.5px] text-warn">
              cancel requested
            </span>
          ) : own && active ? (
            <Button
              variant="danger"
              size="sm"
              disabled={cancelling}
              aria-label={`Cancel ${runTaskLabel(run)}`}
              onClick={(event) => {
                event.stopPropagation();
                onCancel();
              }}
            >
              {cancelling ? "Cancelling…" : "Cancel"}
            </Button>
          ) : own && run.replacedByJobId ? (
            <RowLink
              href={`/runs?q=${encodeURIComponent(run.replacedByJobId)}`}
              className="font-mono text-[10.5px] text-muted underline"
              onClick={(event) => event.stopPropagation()}
            >
              replacement {run.replacedByJobStatus ?? "unknown"}
            </RowLink>
          ) : own &&
            run.status === "failed" &&
            run.failureStage === "agent" &&
            run.failureRetryable ? (
            <Button
              size="sm"
              disabled={retryingAgent || run.canRetryAgent === false}
              title={run.canRetryAgent === false ? "Current execution permission is required to retry the agent." : undefined}
              onClick={(event) => {
                event.stopPropagation();
                if (run.canRetryAgent !== false) onRetryAgent();
              }}
            >
              {retryingAgent ? "Retrying…" : "Retry agent"}
            </Button>
          ) : (
            <span className="text-faint">—</span>
          )}
          <span className="ml-2 inline-block" onClick={(event) => event.stopPropagation()}>
            <RunDeleteMenu run={run} />
          </span>
        </td>
      </tr>
      {hasRowError ? (
        <tr className="border-b border-border-soft">
          <td colSpan={8} className="px-3.5 pb-2.5">
            <div className="grid gap-1.5">
              {run.lastError ? (
                <RunError label="run error" message={run.lastError} />
              ) : null}
              {run.failureReason ? (
                <RunError
                  label={`${run.failureStage ?? "run"} failed`}
                  message={
                    FAILURE_REASON_LABEL[run.failureReason] ??
                    "The run failed for an unrecognized reason."
                  }
                />
              ) : null}
              {cancelError ? (
                <RunError label="cancellation error" message={cancelError} />
              ) : null}
              {retryError ? (
                <RunError label="retry error" message={retryError} />
              ) : null}
            </div>
          </td>
        </tr>
      ) : null}
      {votesShown && voteTrialId ? <PreferenceVotesRow trialId={voteTrialId} colSpan={8} /> : null}
    </>
  );
}

function RunError({ label, message }: { label: string; message: string }) {
  return (
    <div>
      <span className="section-label mb-1 block">{label}</span>
      <pre className="max-h-40 overflow-auto whitespace-pre-wrap rounded border border-err bg-err-dim px-2 py-1.5 font-mono text-[11px] text-err">
        {message}
      </pre>
    </div>
  );
}

/** A run's task as the raw `org/name`, the identity for group keys, aria labels and region names. */
export function runTaskLabel(run: Run): string {
  if (run.taskName === null) return run.jobId.slice(0, 8);
  return run.org ? `${run.org}/${run.taskName}` : run.taskName;
}

/** A run's task as `runTaskLabel` names it, with a personal org drawn as its person; display only, never a key. */
export function RunTask({ run, people }: { run: Run; people: ReadonlyMap<string, PersonName> | undefined }) {
  if (run.taskName === null || !run.org) return <>{runTaskLabel(run)}</>;
  return <><OrgSlot org={run.org} people={people} />/{run.taskName}</>;
}
