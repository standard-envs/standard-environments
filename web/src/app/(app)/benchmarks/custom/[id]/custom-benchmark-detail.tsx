"use client";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";

import { CustomBenchmarkRounds } from "@/components/custom-benchmark-rounds";
import { useTaxonomyLabels } from "@/components/custom-benchmark-cards";
import { CustomBenchmarkForm } from "@/components/custom-benchmark-form";
import { PromptsWorkspace } from "@/components/prompts-workspace";
import { RepoBenchmarkPanel, repoImportKeys, useRepoSources } from "@/components/repo-imports";
import { capabilityColumn, domainColumn, isSelectable, TaskSetTable } from "@/components/task-set-table";
import { GradedRunsToggle, useGradedRunExpansion } from "@/components/task-graded-runs";
import { Button } from "@/components/ui/button";
import { RowMenu } from "@/components/ui/row-menu";
import { Chip } from "@/components/ui/chip";
import { WorkspaceHeader } from "@/components/workspace-header";
import {
  archiveCustomBenchmark,
  deleteCustomBenchmark,
  previewBenchmarkDeletion,
  type BenchmarkDeletionPreview,
  CustomBenchmarkRequestError,
  deleteTask,
  previewTaskDeletion,
  setCustomBenchmarkOrder,
  updateCustomBenchmark,
  type CustomBenchmark,
  type CustomBenchmarkFields,
  type CustomBenchmarkMember,
  type TaskDeletionPreview,
} from "@/data/custom-benchmarks-client";
import {
  customBenchmarkKeys,
  useCustomBenchmark,
  useCustomBenchmarkMembers,
  useMembersRefreshOnSettle,
} from "@/data/custom-benchmarks-hooks";
import { customBenchmarkSource } from "@/data/run-groups-client";
import { useIdentity } from "@/lib/identity";
import { type BenchmarkView as View, useUrlView } from "@/lib/url-view";
import { heldLaunch, type HeldLaunch } from "@/lib/held-launch";
import { cn } from "@/lib/utils";

import { BenchmarkRunLauncher, MAX_SUBSET_TASKS } from "../../../runs/benchmark-run-launcher";
import { BenchmarkAnalyze } from "@/components/benchmark-analyze";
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
  // Set during render, React's pattern for state that follows a prop, so no effect pass.
  const [promptsOpened, setPromptsOpened] = useState(view === "prompts");
  if (view === "prompts" && !promptsOpened) setPromptsOpened(true);
  // Shares the repository panel's query: a benchmark a repository keeps has prompts.
  const keptByRepository = (useRepoSources().data ?? []).some(
    (item) => item.benchmark_id === benchmarkId,
  );
  // The Runs view never shows members, so they are read only once Tasks opens.
  const members = useCustomBenchmarkMembers(identity.userId, benchmarkId, view === "tasks");
  // Run counts move only when a run group over this benchmark settles; members are reread
  // then, never on a timer, since a reread walks every member page.
  const working = useMembersRefreshOnSettle(identity.userId, source, benchmarkId);
  const [editing, setEditing] = useState<CustomBenchmarkFields | null>(null);
  const [confirmArchive, setConfirmArchive] = useState(false);
  const [deletion, setDeletion] = useState<BenchmarkDeletionPreview | null>(null);
  const [deleteNote, setDeleteNote] = useState<string>();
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

  /** After a task delete: the benchmark, the task and import lists, and every run and group read. */
  async function refreshAfterDelete() {
    await Promise.all([
      refresh(),
      ...["runs", "run-groups", "run-group", "tasks", "repo-sources"].map((key) =>
        queryClient.invalidateQueries({ queryKey: [key] }),
      ),
    ]);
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
      // An archive frees its repository; the create form lists it again.
      await Promise.all([
        refreshFields(),
        queryClient.invalidateQueries({ queryKey: repoImportKeys.sources(identity.userId) }),
      ]);
      if (mounted.current) router.push("/tasks");
    } catch (error) {
      setActionError(errorText(error, "Archive failed"));
      setBusy(false);
    }
  }

  /** Previews the delete so the confirm can name how many runs go and how many wait. */
  async function previewDelete() {
    setBusy(true);
    setActionError(undefined);
    setDeleteNote(undefined);
    try {
      setDeletion(await previewBenchmarkDeletion(benchmarkId));
    } catch (error) {
      setActionError(errorText(error, "Delete preview failed"));
    } finally {
      setBusy(false);
    }
  }

  /** Deletes the previewed runs, then the benchmark once none is left; runs still
      finishing keep it archived until a later delete. */
  async function confirmDelete() {
    if (!deletion) return;
    setBusy(true);
    setActionError(undefined);
    try {
      const asked = deletion;
      const result = await deleteCustomBenchmark(benchmarkId, asked.preview_token);
      /** Rereads the benchmark lists and repository sources a delete changes. */
      const reread = () =>
        Promise.all([
          refreshAfterDelete(),
          queryClient.invalidateQueries({ queryKey: repoImportKeys.sources(identity.userId) }),
        ]);
      setDeletion(null);
      if (result.outcome === "deleted") {
        // A deleted benchmark no longer reads, so the page leaves before the lists reread.
        queryClient.removeQueries({ queryKey: customBenchmarkKeys.detail(identity.userId, benchmarkId) });
        if (mounted.current) router.push("/tasks");
        void reread();
        return;
      }
      await reread();
      setDeleteNote(
        result.outcome === "kept"
          ? "Its runs were deleted, but the benchmark changed meanwhile and was kept."
          : `${result.remaining} run${result.remaining === 1 ? "" : "s"} still to remove; ` +
              "the benchmark is archived until then. " +
              (result.failed_job_ids.length > 0
                ? `${result.failed_job_ids.length} run${result.failed_job_ids.length === 1 ? "" : "s"} failed to delete; Delete again to retry.`
                : asked.later > 0
                ? "Delete again now for the next batch."
                : asked.still_running > 0
                  ? "Delete again once they finish."
                  : "Some are held back by another user's run, a share, an analysis or a public score."),
      );
    } catch (error) {
      // The confirm spends its preview token, so a refused one needs a fresh preview.
      setDeletion(null);
      setActionError(errorText(error, "Delete failed"));
    } finally {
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
          capabilities.canWrite && data && !editing ? (
            <>
              {editable ? (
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
              ) : null}
              {deletion ? (
                <>
                  <span className="font-mono text-[11px] text-muted">
                    Delete it and {deletion.deletable} run{deletion.deletable === 1 ? "" : "s"}
                    {deletion.later > 0 ? `; ${deletion.later} more in a later delete` : ""}
                    {deletion.still_running > 0 ? `; ${deletion.still_running} still running` : ""}
                    {deletion.held_back > 0 ? `; ${deletion.held_back} held back` : ""}?
                  </span>
                  <Button size="sm" variant="danger" disabled={held} onClick={() => void confirmDelete()}>
                    Delete
                  </Button>
                  <Button size="sm" variant="ghost" disabled={busy} onClick={() => setDeletion(null)}>
                    Keep
                  </Button>
                </>
              ) : (
                <Button size="sm" variant="ghost" disabled={held} onClick={() => void previewDelete()}>
                  Delete…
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
          {deleteNote ? (
            <p role="status" className="border-b border-border-soft px-4 py-2 font-mono text-[11.5px] text-muted">
              {deleteNote}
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

          {/* Review note (PR 804): a repository benchmark's members stay editable on purpose;
              the next import, or Make current on another import, replaces them again. */}
          <div className={view === "analyze" ? "hidden" : undefined}>
          <RepoBenchmarkPanel
            benchmarkId={benchmarkId}
            canWrite={editable}
            onMembersMoved={() => void refresh()}
          />
          </div>

          <div
            role="tablist"
            aria-label="Benchmark views"
            className="flex items-center gap-1 border-b border-border-soft bg-panel/55 px-4 py-2 backdrop-blur"
          >
            {(
              [
                ["tasks", `Tasks · ${data.taskCount}`],
                ["runs", "Runs"],
            ["analyze", "Analyze"],
                ["scores", "Run scores"],
                ...(keptByRepository ? ([["prompts", "Prompts"]] as const) : []),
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

          {/* Prompts stays mounted once opened: its editors hold the only copy of unsaved text. */}
          {promptsOpened && keptByRepository ? (
            <div hidden={view !== "prompts"} data-view="prompts">
              <PromptsWorkspace
                benchmarkId={benchmarkId}
                devUserId={identity.userId}
                onLaunched={(groups) => {
                  const url = new URL(window.location.href);
                  url.searchParams.delete("compare");
                  groups.forEach((group) => url.searchParams.append("compare", group.groupId));
                  if (groups[0]) url.searchParams.set("baseline", groups[0].groupId);
                  window.history.replaceState(null, "", `${url.pathname}${url.search}`);
                  selectView("analyze");
                }}
                readOnly={!editable}
              />
            </div>
          ) : null}
          {view === "scores" ? (
            <CustomBenchmarkRounds benchmarkId={benchmarkId} devUserId={identity.userId} working={working} />
          ) : null}
          {view === "analyze" ? <BenchmarkAnalyze source={source} hasPrompts={keptByRepository} /> : null}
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
                    onDeleted={refreshAfterDelete}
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

/** A row's delete confirm: what the version takes with it, then Delete task or Keep. */
function TaskDeleteConfirm({
  preview,
  error,
  busy,
  onDelete,
  onKeep,
}: {
  preview?: TaskDeletionPreview;
  error?: string;
  busy: boolean;
  onDelete: (preview: TaskDeletionPreview) => void;
  onKeep: () => void;
}) {
  return (
    <span className="flex max-w-md flex-wrap items-center gap-1.5 font-mono text-[11px] text-muted">
      {preview ? (
        <span>
          Delete {preview.name} v{preview.version} with {preview.runCount}{" "}
          {preview.runCount === 1 ? "run" : "runs"} and {preview.trialCount}{" "}
          {preview.trialCount === 1 ? "trial" : "trials"} (scores included)? It comes out of{" "}
          {preview.benchmarkCount} {preview.benchmarkCount === 1 ? "benchmark" : "benchmarks"} and{" "}
          {preview.runGroupCount} run {preview.runGroupCount === 1 ? "group" : "groups"} (a group
          with only this task is deleted); a repository import brings it back while the folder is
          there.
        </span>
      ) : busy ? (
        <span>Counting what goes…</span>
      ) : null}
      {error ? (
        <span role="alert" className="text-err">
          {error}
        </span>
      ) : null}
      {preview ? (
        <Button size="sm" variant="danger" disabled={busy} onClick={() => onDelete(preview)}>
          {busy ? "Deleting…" : "Delete task"}
        </Button>
      ) : null}
      {/* Focus lands on the safe choice when a menu choice turns the row into this confirm. */}
      <Button
        size="sm"
        variant="ghost"
        autoFocus
        disabled={busy && preview !== undefined}
        onClick={onKeep}
      >
        Keep
      </Button>
    </span>
  );
}

/** The ordered members; reorders and removals stay local until Save order. */
function MemberTable({
  benchmark,
  members,
  editable,
  devUserId,
  onSaved,
  onDeleted,
  onPendingChange,
  onDirtyChange,
}: {
  benchmark: CustomBenchmark;
  members: readonly CustomBenchmarkMember[];
  editable: boolean;
  devUserId: string;
  onSaved: () => Promise<void>;
  /** After a task delete, which also purged runs and changed run groups. */
  onDeleted: () => Promise<void>;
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
  // One row at a time previews deleting its task version; the preview counts what goes.
  const [deleting, setDeleting] = useState<{
    readonly taskId: string;
    readonly preview?: TaskDeletionPreview;
    readonly error?: string;
    readonly busy: boolean;
  } | null>(null);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string>();
  const [launcherShown, setLauncherShown] = useState(false);
  const [launching, setLaunching] = useState(false);
  const [held, setHeld] = useState<HeldLaunch | null>(null);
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
  const gradedTaskIds = order
    .slice(pageStart, pageStart + MEMBER_PAGE_SIZE)
    .filter((id) => (byId.get(id)?.runCount ?? 0) > 0);
  const graded = useGradedRunExpansion(devUserId, gradedTaskIds);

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

  /** Counts what deleting *taskId*'s version removes, for the row's confirm. */
  async function previewDelete(taskId: string) {
    setConfirmRemove(null);
    const pending = { taskId, busy: true };
    setDeleting(pending);
    /** Applies this preview's outcome only while it is still the open one: Keep or another row wins. */
    const settle = (next: typeof deleting) =>
      setDeleting((current) => (current === pending ? next : current));
    try {
      settle({ taskId, preview: await previewTaskDeletion(taskId), busy: false });
    } catch (error) {
      settle({ taskId, error: errorText(error, "Delete preview failed"), busy: false });
    }
  }

  /** Takes a deleted version out of the order and the selection, then reads again. */
  async function dropDeleted(taskId: string) {
    setOrder((ids) => ids.filter((id) => id !== taskId));
    setBase((ids) => ids.filter((id) => id !== taskId));
    setSelected((ids) => new Set([...ids].filter((id) => id !== taskId)));
    await onDeleted();
  }

  /** Deletes the previewed version and its runs, then reads the members again. */
  async function confirmDelete(taskId: string, preview: TaskDeletionPreview) {
    setDeleting({ taskId, preview, busy: true });
    try {
      await deleteTask(taskId, preview.previewToken);
    } catch (error) {
      const message = errorText(error, "Delete failed");
      // Any attempt spends the preview's token, so a retry needs a fresh preview; the
      // spent one is dropped first, so Keep can close the dialog while it counts.
      const pending = { taskId, error: message, busy: true };
      setDeleting(pending);
      /** Applies the fresh preview only while this dialog is still the open one. */
      const settle = (next: typeof deleting) =>
        setDeleting((current) => (current === pending ? next : current));
      try {
        settle({ taskId, preview: await previewTaskDeletion(taskId), error: message, busy: false });
      } catch (previewError) {
        // A 404 means the version is gone: the delete committed and its answer was lost.
        if (previewError instanceof CustomBenchmarkRequestError && previewError.status === 404) {
          settle(null);
          await dropDeleted(taskId);
        } else {
          settle({ taskId, error: message, busy: false });
        }
      }
      return;
    }
    setDeleting(null);
    await dropDeleted(taskId);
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

  const pageRows = order.slice(pageStart, pageStart + MEMBER_PAGE_SIZE).flatMap((id, offset) => {
    const member = byId.get(id);
    return member ? [{ task: member.task, runCount: member.runCount, index: pageStart + offset }] : [];
  });
  // A blocked member cannot run, so selecting every runnable task is a subset launch (capped) and the header toggles over the runnable ids only.
  const runnableIds = order.filter((id) => {
    const row = byId.get(id);
    return !row || isSelectable(row.task);
  });
  const runnableSet = new Set(runnableIds);
  // A picked member that became unrunnable stays ticked so it can be unticked, but never reaches the launch.
  const launchIds = order.filter((id) => selected.has(id) && runnableSet.has(id));
  const allSelected = launchIds.length === order.length;
  const allRunnableSelected = runnableIds.length > 0 && runnableIds.every((id) => selected.has(id));
  const runnableSetOverCap = runnableIds.length < order.length && runnableIds.length > MAX_SUBSET_TASKS;
  // Over the cap the header cannot select, but once any row is picked, blocked ones too, it clears them.
  const headerCannotFit = runnableSetOverCap && selected.size === 0;
  const overLimit = !allSelected && launchIds.length > MAX_SUBSET_TASKS;
  const liveSelection = allSelected
    ? ({ mode: "all" } as const)
    : ({ mode: "subset", taskIds: launchIds } as const);
  const liveKey = JSON.stringify(liveSelection);
  const picksKey = JSON.stringify([...selected]);
  const nextHeld = heldLaunch(held, liveKey, picksKey, launching);
  if (nextHeld !== held) setHeld(nextHeld);
  // A held result stays shown over the cap; the launcher itself refuses an over-cap launch.
  const launchable = !dirty && (nextHeld !== null || (launchIds.length > 0 && !overLimit));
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
      {editable && !allSelected && launchIds.length >= MAX_SUBSET_TASKS ? (
        <p className="border-b border-border-soft px-3.5 py-2 font-mono text-[11px] text-warn">
          {overLimit
            ? `Over the ${MAX_SUBSET_TASKS}-task subset limit: select every task or remove ${
                launchIds.length - MAX_SUBSET_TASKS
              }.`
            : `The ${MAX_SUBSET_TASKS}-task subset limit is reached. Remove one to choose another.`}
        </p>
      ) : null}
      {editable && launcherShown ? (
        <div hidden={!launchable}>
          <BenchmarkRunLauncher
            source={customBenchmarkSource(benchmark.benchmarkId)}
            devUserId={devUserId}
            taskSelection={liveSelection}
            selectedTaskCount={launchIds.length}
            resultKey={nextHeld?.key ?? liveKey}
            totalTaskCount={order.length}
            onLaunchingChange={setLaunching}
          />
        </div>
      ) : null}

      {/* A launch captured this selection; nothing in the table moves until it lands. */}
      <fieldset disabled={launching} className="contents">
        {gradedTaskIds.length > 0 ? (
          <div className="flex justify-end px-3.5 py-2">
            <Button size="sm" variant="ghost" onClick={graded.toggleAll}>
              {graded.allExpanded ? "Hide all graded runs" : "Show all graded runs"}
            </Button>
          </div>
        ) : null}
        <TaskSetTable
          rows={pageRows}
          taskHref={(task) => `/tasks/${task.id}`}
          expansion={({ task }) => graded.renderExpansion(task.id)}
          selection={
            editable
              ? {
                  isSelected: (id) => selected.has(id),
                  // At the cap an unpicked row is disabled unless it would complete the whole set, which a blocked member rules out.
                  isDisabled: (id) =>
                    !selected.has(id) &&
                    launchIds.length >= MAX_SUBSET_TASKS &&
                    launchIds.length + 1 < order.length,
                  onToggle: toggle,
                  header: {
                    label: "Select every task",
                    checked: allRunnableSelected,
                    indeterminate: selected.size > 0 && !allRunnableSelected,
                    disabled: (runnableIds.length === 0 && selected.size === 0) || headerCannotFit,
                    title: headerCannotFit
                      ? `Selecting every runnable task would exceed the ${MAX_SUBSET_TASKS}-task subset limit.`
                      : undefined,
                    onToggle: () =>
                      setSelected(allRunnableSelected || runnableSetOverCap ? new Set() : new Set(runnableIds)),
                  },
                }
              : undefined
          }
          leadingColumns={[
            {
              heading: "#",
              cell: ({ index }) => index + 1,
              cellClassName: "px-3.5 py-2.5 font-mono text-[11px] text-faint",
            },
          ]}
          columns={[
            domainColumn(),
            capabilityColumn(),
            {
              heading: "Runs",
              cell: ({ task, runCount }) => (
                <GradedRunsToggle
                  count={runCount}
                  expanded={graded.isExpanded(task.id)}
                  onToggle={() => graded.toggleTask(task.id)}
                />
              ),
              cellClassName: "px-3.5 py-2.5 font-mono text-[11.5px]",
            },
          ]}
          actions={({ task, index }) =>
            editable ? (
              deleting?.taskId === task.id ? (
                <TaskDeleteConfirm
                  {...deleting}
                  onDelete={(preview) => void confirmDelete(task.id, preview)}
                  onKeep={() => setDeleting(null)}
                />
              ) : confirmRemove === task.id ? (
                <span className="flex items-center gap-1.5">
                  <span className="font-mono text-[11px] text-muted">Remove?</span>
                  <Button size="sm" variant="danger" disabled={saving} onClick={() => remove(task.id)}>
                    Remove {task.name}
                  </Button>
                  <Button size="sm" variant="ghost" autoFocus onClick={() => setConfirmRemove(null)}>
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
                  <RowMenu
                    label={`Actions for ${task.name}`}
                    disabled={saving}
                    items={[
                      { label: "Remove from benchmark", onSelect: () => setConfirmRemove(task.id) },
                      {
                        label: "Delete task…",
                        tone: "danger",
                        disabled: deleting !== null,
                        onSelect: () => void previewDelete(task.id),
                      },
                    ]}
                  />
                </span>
              )
            ) : null
          }
        />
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
