"use client";

import { RowLink } from "@/components/ui/row-link";
import { useEffect, useRef, useState } from "react";

import { FourRowScroll, heightWithDetailRows } from "@/components/four-row-scroll";
import { CancelRequested } from "@/components/cancel-requested";
import { CreditRefusalText } from "@/components/credit-refusal-text";
import { FailureTrace } from "@/components/failure-trace";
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
import { queryView, useMarkContent } from "@/lib/page-reads";
import { useZeroReplica } from "@/lib/zero-reads";
import type { ZeroRunCursor } from "@/lib/zero-run-types";
import { cn, formatViewerTimestamp } from "@/lib/utils";

import { isOwnRun, runDestination, runLogsDestination, type RunDestination } from "./run-link";
import { RunDestinationControl, useRunNavigation } from "./run-navigation";
import { useIdentity } from "@/lib/identity";
import { ImportedLabel, importedPoints, runCostLabel } from "@/components/imported-run";
import { PreferenceOrReward } from "@/components/preference-or-reward";
import { PreferenceVotesRow } from "@/components/preference-votes";
import { soleTrialId } from "@/lib/human-preference";
import { RunDeleteMenu } from "@/components/run-delete";
import { modelOrFallback } from "@/lib/team-run";

/** Every run in one table, searchable, filterable and sortable (principal item 6, 2026-08-27), each control a server parameter since a filter
 *  or sort over one page would misstate the others; `scope` is the caller's fixed narrowing, merged last so no control widens past it. */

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
  scope,
  title = "runs",
  mineOnly,
  onMineOnlyChange,
}: {
  devUserId: string;
  scope: RunQuery;
  title?: string;
  mineOnly: boolean;
  onMineOnlyChange: (mineOnly: boolean) => void;
}) {
  const [search, setSearch] = useState("");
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
  useMarkContent(page !== null && queryView(runs) === "content");
  const people = usePersonNames((page?.items ?? []).flatMap((run) => (run.org ? [run.org] : [])));
  const viewportKey = JSON.stringify([scope, search, status, since, mineOnly, sort, order, offset, page?.offset]);
  const navigation = useRunNavigation(devUserId, JSON.stringify([viewportKey, starts.at(-1), replica]), runs.error ? undefined : page?.items);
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
    <section onClickCapture={navigation.followTrial} className="surface-card m-4 overflow-hidden sm:m-5">
      <div className="flex flex-wrap items-end gap-2.5 px-3.5 py-2">
        <span className="section-label self-center">{title}</span>

        <label className="grid gap-1 font-mono text-[11px] text-faint">
          Search
          <input
            className="rounded border border-field-border bg-elev px-2 py-1 text-[12px] text-text"
            value={search}
            placeholder="task, agent, model"
            onChange={(event) => narrow(() => setSearch(event.target.value))}
          />
        </label>

        <label className="grid gap-1 font-mono text-[11px] text-faint">
          Status
          <select
            className="input rounded border border-field-border bg-elev px-2 py-1 text-[12px] text-text"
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
            className="input rounded border border-field-border bg-elev px-2 py-1 text-[12px] text-text"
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
                  onOpen={(destination) => void navigation.open(run.jobId, destination)}
                  notice={navigation.notice?.intent.runId === run.jobId ? navigation.notice.text : undefined}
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
  notice,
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
  onOpen: (destination: RunDestination | null) => void;
  notice?: string;
  onCancel: () => void;
  cancelling: boolean;
  cancelError: string | null;
  onRetryAgent: () => void;
  retryingAgent: boolean;
  retryError: string | null;
  people: ReadonlyMap<string, PersonName> | undefined;
}) {
  const destination = runDestination(run, devUserId);
  const logs = runLogsDestination(run, devUserId);
  const replacement = run.replacedByJobId && run.taskId ? { jobId: run.replacedByJobId } : null;
  const [votesShown, setVotesShown] = useState(false);
  // Review note: a run with votes holds one trial; `prepare_run_group` refuses a reviewed
  // launch with more than one attempt per model, and production held none on 2026-11-03.
  const voteTrialId = soleTrialId(run.trialIds);
  const missingReward = run.status === "succeeded" && run.hasDimensionScores
    ? <span className="text-accent">Dimension scores available</span>
    : "not graded";
  const own = isOwnRun(run, devUserId);
  const { capabilities } = useIdentity();
  // Agent retries copy the submitter, task and private-evidence config; public list access alone cannot open a job.
  const exactRetry = own || capabilities.isAdmin;
  const retry = run.retryOfJobId && run.taskId
    ? exactRetry ? { jobId: run.retryOfJobId } : { taskId: run.taskId }
    : null;
  const active = run.status === "pending" || run.status === "running";
  const hasRowError = Boolean(
    cancelError ||
      retryError ||
      run.lastError ||
      run.failureReason ||
      run.failureStage,
  );

  return (
    <>
      <tr
        data-run-row
        className={cn(
          "border-b border-border-soft",
          destination ? "cursor-pointer hover:bg-elev" : null,
          hasRowError ? "border-b-0" : null,
        )}
        onClick={destination ? () => onOpen(destination) : undefined}
      >
        <td className="px-3.5 py-2.5">
          <span className="flex items-center gap-1.5">
            <Chip tone={runStageTone(run)}>{run.stage ?? run.status}</Chip>
            {own ? null : (
              <Chip title={destination
                ? "Submitted by another user. Open the trial to inspect its results."
                : "Submitted by another user. No trial is available to open from this row."}>
                {destination ? "shared" : "activity"}
              </Chip>
            )}
            {retry ? (
              <>
                <RunDestinationControl destination={retry} onOpen={onOpen}>
                  <Chip tone="accent">agent retry</Chip>
                </RunDestinationControl>
                {exactRetry ? null : <span className="font-mono text-[10.5px] text-muted">{run.retryOfJobId}</span>}
              </>
            ) : run.retryOfJobId ? (
              <Chip tone="accent">agent retry · {run.retryOfJobId}</Chip>
            ) : null}
            {run.retryOfTrialId && !run.imported ? (
              <RowLink
                href={`/trials/${run.retryOfTrialId}`}
                onClick={(event) => event.stopPropagation()}
              >
                <Chip tone="accent">grading retry</Chip>
              </RowLink>
            ) : null}
          </span>
        </td>
        <td className="px-3.5 py-2.5 font-mono text-[12px]">
          {destination ? (
            <RunDestinationControl destination={destination} onOpen={onOpen} className="text-left hover:underline"
              title={run.org && run.taskName ? rawTitle(run.org, run.taskName, people) : undefined}>
              <RunTask run={run} people={people} />
            </RunDestinationControl>
          ) : (
            <span title={run.org && run.taskName ? rawTitle(run.org, run.taskName, people) : undefined}>
              <RunTask run={run} people={people} />
            </span>
          )}
          {logs && <RunDestinationControl destination={logs} onOpen={onOpen} className="block text-xs text-muted hover:underline">
            Execution logs
          </RunDestinationControl>}
          {notice && <p role="status" className="text-xs text-warn">{notice}</p>}
        </td>
        <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
          {run.dataset ?? <span className="text-faint">—</span>}
        </td>
        <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
          {run.agent ?? "—"}
          <span className="block text-[10.5px] text-faint">
            {modelOrFallback(run.agent, displayRunModels(run.model), "runtime default")}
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
                {run.imported ? importedPoints(run.imported) : run.reward === null ? missingReward : run.reward.toFixed(2)}
              </PreferenceOrReward>
            )}
          <ImportedLabel imported={run.imported} />
        </td>
        <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
          <span title={run.retainedMetrics?.pricing_basis ?? undefined}>{runCostLabel(run, "—")}</span>
        </td>
        <td className="px-3.5 py-2.5 font-mono text-[11px] text-faint">
          <time dateTime={run.submittedAt} suppressHydrationWarning>
            {formatViewerTimestamp(run.submittedAt)}
          </time>
        </td>
        <td className="px-3.5 py-2.5 text-right">
          {active && run.cancelRequestedAt !== null ? (
            <CancelRequested at={run.cancelRequestedAt} />
          ) : own && active ? (
            <Button
              variant="danger"
              size="sm"
              disabled={cancelling}
              aria-label={`Cancel ${runTaskLabel(run)}`}
              onClick={(event) => {
                event.stopPropagation();
                onOpen(null);
                onCancel();
              }}
            >
              {cancelling ? "Cancelling…" : "Cancel"}
            </Button>
          ) : own && replacement ? (
            <RunDestinationControl destination={replacement} onOpen={onOpen} className="font-mono text-[10.5px] text-muted underline">
              replacement {run.replacedByJobStatus ?? "unknown"}
            </RunDestinationControl>
          ) : own && run.replacedByJobId ? (
            <span className="font-mono text-[10.5px] text-muted">
              replacement {run.replacedByJobStatus ?? "unknown"} · {run.replacedByJobId}
            </span>
          ) : own &&
            run.status === "failed" &&
            run.failureStage === "agent" &&
            run.failureRetryable &&
            run.retryOfTrialId === null ? (
            <Button
              size="sm"
              disabled={retryingAgent || run.canRetryAgent === false}
              title={run.canRetryAgent === false ? "Current execution permission is required to retry the agent." : undefined}
              onClick={(event) => {
                event.stopPropagation();
                onOpen(null);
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
              <RunFailure
                run={run}
                devUserId={devUserId}
                canReadRunFolder={own || capabilities.isAdmin}
              />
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

/** A run's own failure as a trace: its stage and reason, and the stored text when there is one. */
function RunFailure({
  run,
  devUserId,
  canReadRunFolder,
}: {
  run: Run;
  devUserId: string;
  canReadRunFolder: boolean;
}) {
  if (!run.lastError && run.failureStage === null && run.failureReason === null) {
    return null;
  }
  return (
    <FailureTrace
      stage={run.failureStage}
      reason={run.failureReason}
      message={run.lastError}
      /* Review note: explicit null means unresolved or hidden; Zero omits
         run_list_parts.body for all derived fields including trial_ids
         (run_list_rows.py), so soleTrialId was already null on mixed runs. */
      trialId={
        run.failureTrialId === undefined
          ? soleTrialId(run.trialIds)
          : run.failureTrialId
      }
      devUserId={devUserId}
      canReadRunFolder={canReadRunFolder}
    />
  );
}

function RunError({ label, message }: { label: string; message: string }) {
  return (
    <div>
      <span className="section-label mb-1 block">{label}</span>
      <pre className="max-h-40 overflow-auto whitespace-pre-wrap rounded border border-err bg-err-dim px-2 py-1.5 font-mono text-[11px] text-err">
        <CreditRefusalText text={message} />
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
