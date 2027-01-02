"use client";

import { RowLink } from "@/components/ui/row-link";
import { Fragment, type HTMLAttributes, type ReactNode } from "react";

import { ForkOriginChip } from "@/components/fork-origin-chip";
import { ForkUpdateButton } from "@/components/fork-update";
import { StateChip } from "@/components/state-chip";
import { TaskLabel } from "@/components/task-label";
import { Button, buttonVariants } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import type { CorpusTask } from "@/data/dataset-client";
import type { PersonName } from "@/data/person-names-client";
import { taskPageHref } from "@/lib/task-links";
import { cn, formatRelative } from "@/lib/utils";

/** One extra column: its heading and how a row fills it. */
export interface TaskSetColumn<Row> {
  readonly heading: string;
  readonly cell: (row: Row) => ReactNode;
  readonly cellClassName?: string;
  /** Hover text for the cell. */
  readonly cellTitle?: (row: Row) => string | undefined;
}

/** The checkbox state a page owns; the table renders it and never decides the cap. */
export interface TaskSetSelection {
  readonly isSelected: (taskId: string) => boolean;
  /** True when the page refuses this row (cap reached, whole source selected). */
  readonly isDisabled: (taskId: string) => boolean;
  readonly onToggle: (taskId: string) => void;
  readonly header: {
    readonly label: string;
    readonly checked: boolean;
    readonly indeterminate?: boolean;
    readonly disabled?: boolean;
    readonly title?: string;
    readonly onToggle: () => void;
  };
}

const CELL = "px-3.5 py-2.5 font-mono text-[11.5px] text-muted";
const DASH = <span className="text-faint">—</span>;

/** Domain column, shared so every page states it once. */
export function domainColumn<Row extends { task: CorpusTask }>(): TaskSetColumn<Row> {
  return { heading: "Domain", cell: (row) => row.task.domain ?? DASH, cellClassName: CELL };
}

/** Capability column, shared so every page states it once. */
export function capabilityColumn<Row extends { task: CorpusTask }>(): TaskSetColumn<Row> {
  return { heading: "Capability", cell: (row) => row.task.category ?? DASH, cellClassName: CELL };
}

/**
 * Benchmark column: the benchmark a fork came from, for a custom benchmark's members and the Forks table.
 * It shows the part of `org/name` after the slash, since one org can publish many benchmarks.
 */
export function benchmarkColumn<Row extends { task: CorpusTask; forkFactsPending?: boolean }>(): TaskSetColumn<Row> {
  return {
    heading: "Benchmark",
    cell: (row) => (row.forkFactsPending
      ? <span className="text-faint" aria-label="Loading benchmark">…</span>
      : row.task.sourceBenchmark?.split("/").pop() ?? DASH),
    cellClassName: CELL,
  };
}

/** When a version was made, shared so every page states it once. */
export function updatedColumn<Row extends { task: CorpusTask }>(): TaskSetColumn<Row> {
  return {
    heading: "Updated",
    cell: (row) => formatRelative(row.task.createdAt),
    cellClassName: "px-3.5 py-2.5 font-mono text-[11px] text-faint",
  };
}

/** Whether a page may select this task: the API has not reported it as unable to run. */
export function isSelectable(task: CorpusTask): boolean {
  return blockedReason(task) === null;
}

/** Whether the API reported this version as unable to run. */
function blockedReason(task: CorpusTask): string | null {
  const readiness = task.runReadiness;
  if (!readiness || readiness.runnable) return null;
  return readiness.reason ?? readiness.admission;
}

/** Open and Fork for one task; Fork shows only where the page says it may be forked. */
export function TaskRowActions({
  task,
  canFork,
  onFork,
}: {
  task: CorpusTask;
  canFork: boolean;
  onFork: (task: CorpusTask) => void;
}) {
  return (
    <span className="flex gap-1.5">
      <RowLink href={taskPageHref(task.id)} className={buttonVariants({ variant: "secondary", size: "sm" })}>
        Open
      </RowLink>
      {canFork ? (
        <Button
          size="sm"
          variant="secondary"
          aria-label={`Fork ${task.org}/${task.name}`}
          onClick={() => onFork(task)}
        >
          Fork
        </Button>
      ) : null}
    </span>
  );
}

/** Task rows with optional selection, extra columns, actions and an expansion row.
 * Pages own the data, the selection state and the launcher; this only renders them. */
export function TaskSetTable<Row extends { task: CorpusTask }>({
  rows,
  selection,
  leadingColumns = [],
  columns,
  actions,
  expansion,
  ariaLabel = "Benchmark tasks",
  scrollContained = false,
  rowProps,
  people,
  updateInRowMenu = false,
}: {
  rows: readonly Row[];
  selection?: TaskSetSelection;
  leadingColumns?: readonly TaskSetColumn<Row>[];
  columns: readonly TaskSetColumn<Row>[];
  actions: (row: Row) => ReactNode;
  /** An extra row under this one, or null for none. */
  expansion?: (row: Row) => ReactNode;
  ariaLabel?: string;
  /** Keep the header visible inside a scrolling viewport. */
  scrollContained?: boolean;
  /** Attributes a page adds to a row and to its expansion row; `expanded` says one follows the row. */
  rowProps?: (row: Row, part: "row" | "expansion", expanded: boolean) => HTMLAttributes<HTMLTableRowElement>;
  /** Names for the orgs the rows show, so a personal org reads as its person; absent until known. */
  people?: ReadonlyMap<string, PersonName>;
  /** True when each row's "…" menu holds Update to latest version, so no row shows the inline Update. */
  updateInRowMenu?: boolean;
}) {
  const header = selection?.header;
  const span = leadingColumns.length + columns.length + 2;
  return (
    <table aria-label={ariaLabel} className="w-full border-collapse bg-panel text-[12.5px]">
      <thead className={cn("bg-elev", scrollContained && "sticky top-0 z-10")}>
        <tr className="border-b border-border-soft text-left">
          {leadingColumns.map((column) => (
            <th key={column.heading} className="section-label px-3.5 py-2 font-semibold">
              {column.heading}
            </th>
          ))}
          <th className="section-label px-3.5 py-2 font-semibold">
            {header ? (
              <label className="flex items-center gap-2">
                <input
                  ref={(input) => {
                    if (input) input.indeterminate = header.indeterminate ?? false;
                  }}
                  type="checkbox"
                  aria-label={header.label}
                  checked={header.checked}
                  disabled={header.disabled}
                  aria-disabled={header.disabled}
                  title={header.title}
                  onChange={header.onToggle}
                />
                Task
              </label>
            ) : (
              "Task"
            )}
          </th>
          {columns.map((column) => (
            <th key={column.heading} className="section-label px-3.5 py-2 font-semibold">
              {column.heading}
            </th>
          ))}
          <th className="section-label px-3.5 py-2 font-semibold" />
        </tr>
      </thead>
      <tbody>
        {rows.map((row) => {
          const { task } = row;
          const blocked = blockedReason(task);
          const picked = selection?.isSelected(task.id) ?? false;
          const extra = expansion?.(row);
          const main = rowProps?.(row, "row", !!extra);
          const under = extra ? rowProps?.(row, "expansion", true) : undefined;
          return (
            <Fragment key={task.id}>
              <tr {...main} className={cn("border-b border-border-soft hover:bg-elev", main?.className)}>
                {leadingColumns.map((column) => (
                  <td
                    key={column.heading}
                    className={column.cellClassName ?? CELL}
                    title={column.cellTitle?.(row)}
                  >
                    {column.cell(row)}
                  </td>
                ))}
                <td className="px-3.5 py-2.5">
                  <div className="flex items-start gap-2">
                    {selection ? (
                      <input
                        type="checkbox"
                        className="mt-0.5"
                        aria-label={`Select ${task.title}`}
                        checked={picked}
                        disabled={selection.isDisabled(task.id) || (blocked !== null && !picked)}
                        title={blocked ?? undefined}
                        onChange={() => selection.onToggle(task.id)}
                      />
                    ) : null}
                    <RowLink href={taskPageHref(task.id)} className="block">
                      <TaskLabel org={task.org} name={task.name} people={people} />
                      <span className="ml-2 font-mono text-[10.5px] text-faint">v{task.version}</span>
                      <div className="mt-0.5 flex items-center gap-2 text-[12px] text-muted">
                        {task.title}
                        <StateChip state={task.state} provenance={task.provenance} />
                        <ForkOriginChip origin={task.forkOrigin} />
                        {blocked !== null ? (
                          <Chip tone="warn" title={blocked}>
                            not runnable: {blocked}
                          </Chip>
                        ) : null}
                      </div>
                    </RowLink>
                    {updateInRowMenu ? null : <ForkUpdateButton task={task} />}
                  </div>
                </td>
                {columns.map((column) => (
                  <td
                    key={column.heading}
                    className={column.cellClassName ?? CELL}
                    title={column.cellTitle?.(row)}
                  >
                    {column.cell(row)}
                  </td>
                ))}
                <td className="px-3.5 py-2.5">{actions(row)}</td>
              </tr>
              {extra ? (
                <tr {...under} className={cn("border-b border-border-soft bg-elev", under?.className)}>
                  <td colSpan={span} className="px-3.5 py-2">
                    {extra}
                  </td>
                </tr>
              ) : null}
            </Fragment>
          );
        })}
      </tbody>
    </table>
  );
}
