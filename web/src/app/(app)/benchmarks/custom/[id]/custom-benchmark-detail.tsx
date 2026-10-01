"use client";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useMemo, useRef, useState } from "react";

import { useTaxonomyLabels } from "@/components/custom-benchmark-cards";
import { CustomBenchmarkForm } from "@/components/custom-benchmark-form";
import { StateChip } from "@/components/state-chip";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { WorkspaceHeader } from "@/components/workspace-header";
import {
  archiveCustomBenchmark,
  CustomBenchmarkRequestError,
  setCustomBenchmarkOrder,
  updateCustomBenchmark,
  type CustomBenchmark,
  type CustomBenchmarkFields,
  type CustomBenchmarkMember,
} from "@/data/custom-benchmarks-client";
import {
  customBenchmarkKeys,
  useCustomBenchmark,
  useCustomBenchmarkMembers,
} from "@/data/custom-benchmarks-hooks";
import { customBenchmarkSource } from "@/data/run-groups-client";
import { useRunGroups } from "@/data/run-groups-hooks";
import { useIdentity } from "@/lib/identity";
import { type BenchmarkView as View, useUrlView } from "@/lib/url-view";
import { cn } from "@/lib/utils";

import { BenchmarkRunLauncher, MAX_SUBSET_TASKS } from "../../../runs/benchmark-run-launcher";
import { BenchmarkRuns } from "../../../runs/benchmark-runs";
import { useMountedRef } from "@/lib/use-mounted";


/** Member rows rendered at once; a benchmark forked from a publication can hold thousands. */
const MEMBER_PAGE_SIZE = 100;

/** An error's message, or the fallback when it is not an Error. */
function errorText(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback;
}

/** One private benchmark: its fields, its ordered forks, and runs over them.
 * Keyed by benchmark only: a `?view=` change switches tabs in place (useUrlView). */
export function CustomBenchmarkDetail({
  benchmarkId,
  initialView = "tasks",
  initialGroupId,
}: {
  benchmarkId: string;
  initialView?: View;
  initialGroupId?: string;
}) {
  return (
    <CustomBenchmarkDetailView
      key={benchmarkId}
      benchmarkId={benchmarkId}
      initialView={initialView}
      initialGroupId={initialGroupId}
    />
  );
}

/** The benchmark's header, its Tasks and Runs tabs, and the actions its owner has. */
function CustomBenchmarkDetailView({
  benchmarkId,
  initialView = "tasks",
  initialGroupId,
}: {
  benchmarkId: string;
  initialView?: View;
  initialGroupId?: string;
}) {
  const { identity, capabilities } = useIdentity();
  const router = useRouter();
  const queryClient = useQueryClient();
  const label = useTaxonomyLabels();
  const benchmark = useCustomBenchmark(identity.userId, benchmarkId);
  const source = customBenchmarkSource(benchmarkId);
  const [view, selectView] = useUrlView(initialView);
  // The Runs view never shows members, so they are read only once Tasks opens.
  const members = useCustomBenchmarkMembers(identity.userId, benchmarkId, view === "tasks");
  // Run counts move only when a run group over this benchmark settles, so members are
  // reread then, never on a timer: a full reread walks every member page.
  const groups = useRunGroups(identity.userId, source, { limit: 50, offset: 0 });
  const activeGroupIds = useMemo(
    () =>
      (groups.data?.items ?? [])
        .filter((group) => group.progress.queuedCount > 0 || group.progress.runningCount > 0)
        .map((group) => group.groupId),
    [groups.data],
  );
  const lastActive = useRef<readonly string[]>([]);
  useEffect(() => {
    const settled = lastActive.current.some((id) => !activeGroupIds.includes(id));
    lastActive.current = activeGroupIds;
    if (settled) {
      void queryClient.invalidateQueries({
        queryKey: customBenchmarkKeys.members(identity.userId, benchmarkId),
        exact: true,
      });
    }
  }, [activeGroupIds, benchmarkId, identity.userId, queryClient]);
  const [editing, setEditing] = useState<CustomBenchmarkFields | null>(null);
  const [confirmArchive, setConfirmArchive] = useState(false);
  const [busy, setBusy] = useState(false);
  // An order save or a launch pending in the table holds the header's actions too.
  const [tablePending, setTablePending] = useState(false);
  const held = busy || tablePending;
  // Archiving freezes the membership, so an unsaved order must be saved or discarded first.
  const [orderDirty, setOrderDirty] = useState(false);
  const [actionError, setActionError] = useState<string>();

  /** Refetches every custom benchmark query for this user. */
  async function refresh() {
    await queryClient.invalidateQueries({
      queryKey: customBenchmarkKeys.all(identity.userId),
    });
  }

  /** Refetches the benchmark and the list only; members, which can run to 100,000, stay. */
  async function refreshFields() {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: customBenchmarkKeys.list(identity.userId), exact: true }),
      queryClient.invalidateQueries({
        queryKey: customBenchmarkKeys.detail(identity.userId, benchmarkId),
        exact: true,
      }),
    ]);
  }

  /** Saves edited fields, then refetches and closes the editor; a refusal shows inline. */
  async function saveFields(fields: CustomBenchmarkFields) {
    setBusy(true);
    setActionError(undefined);
    try {
      await updateCustomBenchmark(benchmarkId, fields);
      await refreshFields();
      setEditing(null);
    } catch (error) {
      setActionError(errorText(error, "Save failed"));
    } finally {
      setBusy(false);
    }
  }

  // An archive that finishes after the reader left must not navigate them back.
  const mounted = useMountedRef();

  /** Archives the benchmark and returns to My tasks; a refusal shows inline. */
  async function archive() {
    setBusy(true);
    setActionError(undefined);
    try {
      await archiveCustomBenchmark(benchmarkId);
      await refreshFields();
      if (mounted.current) router.push("/tasks");
    } catch (error) {
      setActionError(errorText(error, "Archive failed"));
      setBusy(false);
    }
  }

  const data = benchmark.data;
  const archived = data?.archivedAt != null;
  const editable = capabilities.canWrite && !archived;

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        eyebrow={
          <Link href="/tasks" className="hover:text-text">
            my benchmark / detail
          </Link>
        }
        title={data?.name ?? "Custom benchmark"}
        description={data?.description || "A private benchmark of your forks."}
        meta={
          <>
            <Chip>private</Chip>
            {archived ? <Chip tone="warn">archived</Chip> : null}
          </>
        }
        actions={
          editable && data && !editing ? (
            <>
              <Button size="sm" disabled={held} onClick={() => setEditing(fieldsOf(data))}>
                Edit
              </Button>
              {confirmArchive ? (
                <>
                  <span className="font-mono text-[11px] text-muted">Archive it?</span>
                  <Button size="sm" variant="danger" disabled={held || orderDirty} onClick={() => void archive()}>
                    Archive
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={busy}
                    onClick={() => setConfirmArchive(false)}
                  >
                    Keep
                  </Button>
                </>
              ) : (
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={held || orderDirty}
                  title={orderDirty ? "Save or discard the order first" : undefined}
                  onClick={() => setConfirmArchive(true)}
                >
                  Archive…
                </Button>
              )}
            </>
          ) : undefined
        }
      />

      {!data ? (
        benchmark.error ? (
          <LoadError error={benchmark.error} onRetry={() => void benchmark.refetch()} />
        ) : (
          <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>
        )
      ) : (
        <>
          {/* A failed refetch keeps the cached detail, so the table and launcher stay. */}
          {benchmark.error ? (
            <LoadError error={benchmark.error} onRetry={() => void benchmark.refetch()} />
          ) : null}
          {archived ? (
            <p
              role="status"
              className="border-b border-border-soft bg-warn-dim px-4 py-2 font-mono text-[11.5px] text-warn"
            >
              Archived. Its tasks and runs stay readable; it can no longer be edited or run.
            </p>
          ) : null}
          {actionError ? (
            <p role="alert" className="px-4 py-2 font-mono text-[11.5px] text-err">
              {actionError}
            </p>
          ) : null}

          {editing ? (
            <section aria-label="Edit benchmark" className="surface-card m-4 max-w-xl p-4">
              <CustomBenchmarkForm
                value={editing}
                onChange={setEditing}
                onSubmit={(fields) => void saveFields(fields)}
                onCancel={() => setEditing(null)}
                submitLabel={busy ? "Saving…" : "Save"}
                busy={busy}
              />
            </section>
          ) : (
            <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 border-b border-border-soft px-4 py-3 font-mono text-[11.5px]">
              <dt className="text-faint">domain</dt>
              <dd>{data.domainKeys.map(label).join(", ")}</dd>
              <dt className="text-faint">capability</dt>
              <dd>{data.capabilityKeys.map(label).join(", ")}</dd>
              {data.environmentKeys.length > 0 ? (
                <>
                  <dt className="text-faint">environment</dt>
                  <dd>{data.environmentKeys.map(label).join(", ")}</dd>
                </>
              ) : null}
              {data.tags.length > 0 ? (
                <>
                  <dt className="text-faint">tags</dt>
                  <dd className="flex flex-wrap gap-1">
                    {data.tags.map((tag) => (
                      <Chip key={tag}>{tag}</Chip>
                    ))}
                  </dd>
                </>
              ) : null}
            </dl>
          )}

          <div
            role="tablist"
            aria-label="Benchmark views"
            className="flex items-center gap-1 border-b border-border-soft bg-panel/55 px-4 py-2 backdrop-blur"
          >
            {(
              [
                ["tasks", `Tasks · ${data.taskCount}`],
                ["runs", "Runs"],
              ] as const
            ).map(([id, text]) => (
              <button
                key={id}
                type="button"
                role="tab"
                aria-selected={view === id}
                onClick={() => selectView(id)}
                className={cn(
                  "rounded px-2 py-1 font-mono text-[11.5px]",
                  view === id
                    ? "bg-accent-dim text-accent"
                    : "text-faint hover:bg-elev hover:text-muted",
                )}
              >
                {text}
              </button>
            ))}
          </div>

          {view === "runs" ? (
            <BenchmarkRuns key={initialGroupId ?? ""} source={source} initialGroupId={initialGroupId} />
          ) : null}
          {/* Tasks stays mounted once read: its table holds the only copy of an unsaved order. */}
          <div hidden={view !== "tasks"}>
            {/* An archive or field save in flight holds the table and the launcher too. */}
            <fieldset disabled={busy} className="contents">
              {!members.data ? (
                members.error ? (
                  <LoadError error={members.error} onRetry={() => void members.refetch()} />
                ) : view === "tasks" ? (
                  <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>
                ) : null
              ) : (
                <>
                  {/* A failed refetch keeps the cached rows, so the launcher and selection stay. */}
                  {members.error ? (
                    <LoadError error={members.error} onRetry={() => void members.refetch()} />
                  ) : null}
                  <MemberTable
                    benchmark={data}
                    members={members.data}
                    editable={editable}
                    devUserId={identity.userId}
                    onSaved={refresh}
                    onPendingChange={setTablePending}
                    onDirtyChange={setOrderDirty}
                  />
                </>
              )}
            </fieldset>
          </div>
        </>
      )}
    </div>
  );
}

/** The editable fields of a benchmark, to seed its edit form. */
function fieldsOf(benchmark: CustomBenchmark): CustomBenchmarkFields {
  return {
    name: benchmark.name,
    description: benchmark.description,
    domainKeys: benchmark.domainKeys,
    capabilityKeys: benchmark.capabilityKeys,
    environmentKeys: benchmark.environmentKeys,
    tags: benchmark.tags,
  };
}

/** A failed read's message with a Retry; shown with or without cached data. */
function LoadError({ error, onRetry }: { error: Error; onRetry: () => void }) {
  return (
    <p role="alert" className="px-4 py-3 font-mono text-[11.5px] text-err">
      {error.message}{" "}
      <button type="button" className="underline" onClick={onRetry}>
        Retry
      </button>
    </p>
  );
}

/** The ordered members; reorders and removals stay local until Save order. */
function MemberTable({
  benchmark,
  members,
  editable,
  devUserId,
  onSaved,
  onPendingChange,
  onDirtyChange,
}: {
  benchmark: CustomBenchmark;
  members: readonly CustomBenchmarkMember[];
  editable: boolean;
  devUserId: string;
  onSaved: () => Promise<void>;
  /** Told while an order save or a launch is pending, so the page holds its header. */
  onPendingChange?: (pending: boolean) => void;
  /** Told while the local order differs from the saved one. */
  onDirtyChange?: (dirty: boolean) => void;
}) {
  const saved = members.map((member) => member.task.id);
  const byId = new Map(members.map((member) => [member.task.id, member]));
  const [order, setOrder] = useState<readonly string[]>(saved);
  // The server order the local edits started from; Save is checked against it.
  const [base, setBase] = useState<readonly string[]>(saved);
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [confirmRemove, setConfirmRemove] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string>();
  const [launcherShown, setLauncherShown] = useState(false);
  const [launching, setLaunching] = useState(false);
  useEffect(() => {
    onPendingChange?.(saving || launching);
  }, [saving, launching, onPendingChange]);
  // A table that goes away leaves nothing pending behind it.
  useEffect(() => () => onPendingChange?.(false), [onPendingChange]);
  useEffect(() => () => onDirtyChange?.(false), [onDirtyChange]);
  // Rows render a page at a time; order, selection and moves stay over the whole list.
  const [page, setPage] = useState(0);
  const pageStart = Math.min(page, Math.max(0, Math.ceil(order.length / MEMBER_PAGE_SIZE) - 1)) * MEMBER_PAGE_SIZE;
  const dirty = order.length !== base.length || order.some((id, index) => id !== base[index]);
  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty, onDirtyChange]);
  // A new saved order re-seeds a clean local one in place; unsaved edits are kept,
  // unless they hold members and none is left. An order emptied on purpose is kept.
  const savedKey = saved.join();
  const [seenKey, setSeenKey] = useState(savedKey);
  // A launch captured this order and selection, so new members wait until it settles.
  if (seenKey !== savedKey && !launching) {
    setSeenKey(savedKey);
    if (!dirty || (order.length > 0 && !order.some((id) => byId.has(id)))) {
      setOrder(saved);
      setBase(saved);
    }
    setSelected(new Set([...selected].filter((id) => byId.has(id))));
  }
  const membersMoved = dirty && base.join() !== savedKey;

  /** Moves one member up or down in the local order. */
  function move(index: number, delta: -1 | 1) {
    const next = [...order];
    const [id] = next.splice(index, 1);
    if (id === undefined) return;
    next.splice(index + delta, 0, id);
    setOrder(next);
  }

  /** Drops a member from the local order and the selection; Save order persists it. */
  function remove(id: string) {
    setOrder(order.filter((other) => other !== id));
    setSelected(new Set([...selected].filter((other) => other !== id)));
    setConfirmRemove(null);
  }

  /** Adds a member to the run selection or takes it out. */
  function toggle(id: string) {
    const next = new Set(selected);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setSelected(next);
  }

  /** Saves the local order against the order it started from, so a member added since is never dropped. */
  async function saveOrder() {
    setSaving(true);
    setSaveError(undefined);
    try {
      await setCustomBenchmarkOrder(benchmark.benchmarkId, order, base);
      setBase(order);
      await onSaved();
      setSaving(false);
    } catch (error) {
      setSaveError(errorText(error, "Save failed"));
      setSaving(false);
      // A stale-order refusal reads the members again; the local order is kept, so
      // the conflict notice shows and Discard adopts the members as they now are.
      if (error instanceof CustomBenchmarkRequestError && error.status === 409) {
        await onSaved();
      }
    }
  }

  if (members.length === 0 && !launching) {
    // Forks cannot reach a benchmark this reader cannot edit (archived, or read-only).
    if (!editable) {
      return <p className="p-4 font-mono text-[11.5px] text-faint">No tasks.</p>;
    }
    return (
      <p className="p-4 font-mono text-[11.5px] text-faint">
        No tasks yet. Fork tasks from a{" "}
        <Link href="/benchmarks" className="underline">
          benchmark
        </Link>{" "}
        and add them to this one.
      </p>
    );
  }

  const allSelected = selected.size === order.length;
  const overLimit = !allSelected && selected.size > MAX_SUBSET_TASKS;
  const launchable = selected.size > 0 && !dirty && !overLimit;
  // Mounted on first use and hidden after, so run settings survive order edits.
  if (launchable && !launcherShown) setLauncherShown(true);
  return (
    <>
      {editable && dirty ? (
        <div className="flex items-center gap-2 border-b border-border-soft px-3.5 py-2">
          <span className="font-mono text-[11px] text-warn">
            {membersMoved
              ? "Unsaved order. The members changed since you began; Discard to reload them."
              : "Unsaved order."}
          </span>
          <Button size="sm" variant="primary" disabled={saving} onClick={() => void saveOrder()}>
            {saving ? "Saving…" : "Save order"}
          </Button>
          <Button
            size="sm"
            variant="ghost"
            disabled={saving}
            onClick={() => {
              setOrder(saved);
              setBase(saved);
            }}
          >
            Discard
          </Button>
          {saveError ? (
            <span role="alert" className="font-mono text-[11px] text-err">
              {saveError}
            </span>
          ) : null}
        </div>
      ) : null}

      {editable && selected.size > 0 && dirty ? (
        <p className="border-b border-border-soft px-3.5 py-2 font-mono text-[11px] text-faint">
          Save or discard the order before launching.
        </p>
      ) : null}
      {editable && !allSelected && selected.size >= MAX_SUBSET_TASKS ? (
        <p className="border-b border-border-soft px-3.5 py-2 font-mono text-[11px] text-warn">
          {overLimit
            ? `Over the ${MAX_SUBSET_TASKS}-task subset limit: select every task or remove ${
                selected.size - MAX_SUBSET_TASKS
              }.`
            : `The ${MAX_SUBSET_TASKS}-task subset limit is reached. Remove one to choose another.`}
        </p>
      ) : null}
      {editable && launcherShown ? (
        <div hidden={!launchable}>
          <BenchmarkRunLauncher
            source={customBenchmarkSource(benchmark.benchmarkId)}
            devUserId={devUserId}
            taskSelection={
              allSelected
                ? { mode: "all" }
                : { mode: "subset", taskIds: order.filter((id) => selected.has(id)) }
            }
            selectedTaskCount={selected.size}
            totalTaskCount={order.length}
            onLaunchingChange={setLaunching}
          />
        </div>
      ) : null}

      {/* A launch captured this selection; nothing in the table moves until it lands. */}
      <fieldset disabled={launching} className="contents">
        <table aria-label="Benchmark tasks" className="w-full border-collapse text-[12.5px]">
          <thead>
            <tr className="border-b border-border-soft text-left">
              <th className="section-label px-3.5 py-2 font-semibold">
                {editable ? (
                  <input
                    type="checkbox"
                    aria-label="Select every task"
                    checked={allSelected}
                    onChange={() => setSelected(allSelected ? new Set() : new Set(order))}
                  />
                ) : null}
              </th>
              {["#", "Task", "Domain", "Capability", "Runs", ""].map((heading, index) => (
                <th key={heading || `actions-${index}`} className="section-label px-3.5 py-2 font-semibold">
                  {heading}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {order.slice(pageStart, pageStart + MEMBER_PAGE_SIZE).map((id, offset) => {
              const index = pageStart + offset;
              const member = byId.get(id);
              if (!member) return null;
              const { task } = member;
              return (
                <tr key={id} className="border-b border-border-soft hover:bg-elev">
                  <td className="px-3.5 py-2.5">
                    {editable ? (
                      <input
                        type="checkbox"
                        aria-label={`Select ${task.title}`}
                        checked={selected.has(id)}
                        disabled={
                          !selected.has(id) &&
                          selected.size >= MAX_SUBSET_TASKS &&
                          selected.size + 1 < order.length
                        }
                        onChange={() => toggle(id)}
                      />
                    ) : null}
                  </td>
                  <td className="px-3.5 py-2.5 font-mono text-[11px] text-faint">{index + 1}</td>
                  <td className="px-3.5 py-2.5">
                    <Link href={`/tasks/${task.id}`} className="block">
                      <span className="font-mono text-[12px] text-faint">{task.org}/</span>
                      <span className="font-mono text-[12.5px] font-medium">{task.name}</span>
                      <span className="ml-2 font-mono text-[10.5px] text-faint">v{task.version}</span>
                      <div className="mt-0.5 flex items-center gap-2 text-[12px] text-muted">
                        {task.title}
                        <StateChip state={task.state} provenance={task.provenance} />
                      </div>
                    </Link>
                  </td>
                  <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
                    {task.domain ?? <span className="text-faint">—</span>}
                  </td>
                  <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
                    {task.category ?? <span className="text-faint">—</span>}
                  </td>
                  <td className="px-3.5 py-2.5 font-mono text-[11.5px]">{member.runCount}</td>
                  <td className="px-3.5 py-2.5">
                    {editable ? (
                      confirmRemove === id ? (
                        <span className="flex items-center gap-1.5">
                          <span className="font-mono text-[11px] text-muted">Remove?</span>
                          <Button size="sm" variant="danger" disabled={saving} onClick={() => remove(id)}>
                            Remove {task.name}
                          </Button>
                          <Button size="sm" variant="ghost" onClick={() => setConfirmRemove(null)}>
                            Keep
                          </Button>
                        </span>
                      ) : (
                        <span className="flex gap-1">
                          <Button
                            size="sm"
                            variant="ghost"
                            aria-label={`Move ${task.name} up`}
                            disabled={saving || index === 0}
                            onClick={() => move(index, -1)}
                          >
                            ↑
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            aria-label={`Move ${task.name} down`}
                            disabled={saving || index === order.length - 1}
                            onClick={() => move(index, 1)}
                          >
                            ↓
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            aria-label={`Remove ${task.name}`}
                            disabled={saving}
                            onClick={() => setConfirmRemove(id)}
                          >
                            ×
                          </Button>
                        </span>
                      )
                    ) : null}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
        {order.length > MEMBER_PAGE_SIZE ? (
          <nav
            aria-label="Benchmark task pages"
            className="flex items-center justify-end gap-2 px-3.5 py-2 font-mono text-[11px] text-faint"
          >
            <span>
              {pageStart + 1}–{Math.min(pageStart + MEMBER_PAGE_SIZE, order.length)} of {order.length}
            </span>
            <Button size="sm" disabled={pageStart === 0} onClick={() => setPage(pageStart / MEMBER_PAGE_SIZE - 1)}>
              Previous page
            </Button>
            <Button
              size="sm"
              disabled={pageStart + MEMBER_PAGE_SIZE >= order.length}
              onClick={() => setPage(pageStart / MEMBER_PAGE_SIZE + 1)}
            >
              Next page
            </Button>
          </nav>
        ) : null}
      </fieldset>
    </>
  );
}
