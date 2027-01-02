"use client";

import { TrainingExport } from "@/components/training-export/drawer";
import type { Scope } from "@/components/training-export/source";


import { BenchmarkDetails } from "@/components/benchmark-details";
import { BenchmarkSharing, canShareBenchmark } from "@/components/benchmark-sharing";
import { BenchmarkAnalyze, TaskQa, useTabCode } from "@/components/lazy-tabs";
import { TASK_QA_PLUGIN } from "@/components/task-qa/types";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useContext, useEffect, useImperativeHandle, useMemo, useRef, useState } from "react";

import {
  BenchmarkDeleteConfirm,
  canDeleteBenchmark,
  useBenchmarkDeletion,
} from "@/components/benchmark-delete";
import { isDeletable, TaskDeleteConfirm, useTaskDeletion } from "@/components/task-delete";
import { CustomBenchmarkLeaderboard } from "@/components/custom-benchmark-leaderboard";
import { CustomBenchmarkRounds } from "@/components/custom-benchmark-rounds";
import { useTaxonomyLabels } from "@/components/custom-benchmark-cards";
import { CustomBenchmarkForm } from "@/components/custom-benchmark-form";
import { PromptsWorkspace } from "@/components/prompts-workspace";
import { RepoBenchmarkPanel, repoImportKeys } from "@/components/repo-imports";
import { ForkDialog } from "@/components/fork-dialog";
import { ForkUpdateDialog, UpdateAllLoader } from "@/components/fork-update";
import { benchmarkColumn, capabilityColumn, domainColumn, isSelectable, TaskRowActions, TaskSetTable } from "@/components/task-set-table";
import { GradedRunsToggle, opensGradedRuns, useGradedRunExpansion } from "@/components/task-graded-runs";
import { useRowDrag } from "@/components/use-row-drag";
import { PageSizeSelect } from "@/components/page-size-select";
import { Button } from "@/components/ui/button";
import { RowMenu } from "@/components/ui/row-menu";
import { Chip } from "@/components/ui/chip";
import { WorkspaceHeader } from "@/components/workspace-header";
import {
  archiveCustomBenchmark,
  CustomBenchmarkRequestError,
  setBenchmarkListed,
  setBenchmarkPublished,
  setCustomBenchmarkOrder,
  updateCustomBenchmark,
  type CustomBenchmark,
  type CustomBenchmarkFields,
  type CustomBenchmarkMember,
} from "@/data/custom-benchmarks-client";
import { useMemberTableCounts } from "@/data/custom-benchmark-member-counts";
import {
  customBenchmarkKeys,
  useBehindForksSummary,
  useCustomBenchmarkDetail,
  useCustomBenchmarkHeader,
  useCustomBenchmarkMembers,
  useMembersRefreshOnSettle,
} from "@/data/custom-benchmarks-hooks";
import { rereadAfterDelete } from "@/data/delete-reread";
import type { CorpusTask } from "@/data/dataset-client";
import { usePersonNames } from "@/data/person-names-hooks";
import { customBenchmarkSource } from "@/data/run-groups-client";
import { useChatAccess } from "@/data/chat-access";
import { accessFailure } from "@/lib/benchmark-query";
import { CustomBenchmarkEditReset } from "@/lib/custom-benchmark-edit-reset";
import { useIdentity } from "@/lib/identity";
import { useDocumentTitle } from "@/lib/page-title";
import { canForkTask } from "@/lib/task-forks";
import { useClearWorkflowScope } from "@/lib/workflow-scope-url";
import { afterCurrentQueryReads, liveSubject, oneAtATime, useLiveEvents, useLiveSubjects } from "@/lib/live-events";
import { useMarkContent, ViewShown } from "@/lib/page-reads";
import { CUSTOM_BENCHMARK_VIEWS } from "@/lib/benchmark-views";
import { type BenchmarkView as View, replaceUrl, useUrlParam, useUrlView } from "@/lib/url-view";
import { ViewTab } from "@/components/view-tab";
import { tabListKeyDown } from "@/lib/tabs";
import { heldLaunch, type HeldLaunch } from "@/lib/held-launch";
import { moveTo } from "@/lib/reorder";
import { cn, formatViewerTimestamp } from "@/lib/utils";

import { BenchmarkRunLauncher, MAX_SUBSET_TASKS } from "../../../runs/benchmark-run-launcher";
import { ZeroLeaderboardPageProvider, useZeroLeaderboardPage } from "@/lib/zero-leaderboard-page";
import { useLeaderboardSort } from "@/lib/leaderboard-sort";
import { useLeaderboardGroupSelection } from "@/lib/leaderboard-group-selection";
import { BenchmarkRuns } from "../../../runs/benchmark-runs";
import { useMountedRef } from "@/lib/use-mounted";
import { DEFAULT_MEMBER_PAGE_SIZE } from "@/lib/zero-custom-members";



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
  issueId,
}: {
  benchmarkId: string;
  initialView?: View;
  initialGroupId?: string;
  issueId?: string;
}) {
  return (
    <CustomBenchmarkDetailView
      key={benchmarkId}
      benchmarkId={benchmarkId}
      initialView={initialView}
      initialGroupId={initialGroupId}
      issueId={issueId}
    />
  );
}

/** The benchmark's header, its Tasks and Runs tabs, and the actions its owner has. */
function CustomBenchmarkDetailView({
  benchmarkId,
  initialView = "tasks",
  initialGroupId,
  issueId,
}: {
  benchmarkId: string;
  initialView?: View;
  initialGroupId?: string;
  issueId?: string;
}) {
  const { identity, capabilities } = useIdentity();
  const [exportScope, setExportScope] = useState<Scope>();
  const exportPicks = useRef<Pick<Scope, "selected" | "page">>(null);
  const router = useRouter();
  const queryClient = useQueryClient();
  const label = useTaxonomyLabels();
  const source = customBenchmarkSource(benchmarkId);
  const [requestedView, selectView] = useUrlView(initialView, CUSTOM_BENCHMARK_VIEWS);
  const groupId = useUrlParam("group", initialGroupId);
  const issue = useUrlParam("issue", issueId);
  // Task QA's launch switch decides who gets its tab; a link to it waits for that answer.
  const qaAccess = useChatAccess(TASK_QA_PLUGIN, benchmarkId);
  const view = requestedView === "qa" && qaAccess.known && !qaAccess.shown ? "tasks" : requestedView;
  useTabCode(view, CUSTOM_BENCHMARK_VIEWS);
  const comparisonEnabled = view === "analyze" || view === "leaderboard";
  const comparisonNavigation = useLeaderboardGroupSelection(identity.userId, benchmarkId, comparisonEnabled);
  const { sort: leaderboardSort } = useLeaderboardSort();
  // The Leaderboard tab reads its sorted page, so sharing that read needs the same sort.
  const header = useCustomBenchmarkHeader(identity.userId, benchmarkId);
  const comparisonInput = { benchmarkId, ownerId: header.ownerId, groupId: comparisonNavigation.groupId, partitionId: comparisonNavigation.partitionId,
    sort: view === "leaderboard" && leaderboardSort.length ? [...leaderboardSort] : undefined };
  const liveComparison = useZeroLeaderboardPage(comparisonInput, comparisonEnabled);
  const [authorizationBoundary, setAuthorizationBoundary] = useState({ userId: identity.userId, after: 0 });
  const previousBoundary = authorizationBoundary.userId === identity.userId ? authorizationBoundary.after : 0;
  const readEpoch = Math.max(previousBoundary, liveComparison.freshAfter);
  if (authorizationBoundary.userId !== identity.userId || Number.isFinite(readEpoch) && readEpoch > previousBoundary) setAuthorizationBoundary({ userId: identity.userId, after: Number.isFinite(readEpoch) ? readEpoch : previousBoundary });
  const benchmark = useCustomBenchmarkDetail(identity.userId, benchmarkId, readEpoch, header.zeroRaw);
  // Set during render, React's pattern for state that follows a prop, so no effect pass.
  const [promptsOpened, setPromptsOpened] = useState(view === "prompts");
  if (view === "prompts" && !promptsOpened) setPromptsOpened(true);
  const qaWorkspace = useRef<HTMLDivElement>(null);
  const [qaOpened, setQaOpened] = useState(view === "qa");
  if (view === "qa" && !qaOpened) setQaOpened(true);
  const [visibleScope, setVisibleScope] = useState<{ readonly benchmarkId: string; readonly taskIds: readonly string[] }>();
  const visibleTaskIds = visibleScope?.benchmarkId === benchmarkId ? visibleScope.taskIds : undefined;
  const reportVisibleTaskIds = useCallback(
    /** Track the visible table page's task ids so fork facts subscribe for the shown page only. */
    (taskIds: readonly string[]) => setVisibleScope({ benchmarkId, taskIds }),
    [benchmarkId],
  );
  // Member pages are needed only when Tasks or the Task QA evidence picker opens.
  const members = useCustomBenchmarkMembers(
    identity.userId,
    benchmarkId,
    view === "tasks" || qaOpened,
    { visibleTaskIds, forkFactsEnabled: view === "tasks" },
  );
  // Ordinary reads and transient failures retain drafts; a confirmed refusal clears them.
  const refused = accessFailure(benchmark.error);
  useClearWorkflowScope(identity.userId, { refused });
  const data = refused ? undefined : benchmark.data;
  useDocumentTitle(data?.name, "Custom benchmark");
  // Run counts move only when a run group over this benchmark settles; members are reread then, never on a timer, since
  // a reread walks every member page. Groups wait for the header, which their summaries would hold back, and on Tasks for rows.
  useMembersRefreshOnSettle(identity.userId, source, benchmarkId, data !== undefined && (view !== "tasks" || !members.isPending));
  const [editing, setEditing] = useState<CustomBenchmarkFields | null>(null);
  const [confirmArchive, setConfirmArchive] = useState(false);
  const [busy, setBusy] = useState(false);
  // An archive or a delete that finishes after the reader left must not navigate them back.
  const mounted = useMountedRef();
  const removal = useBenchmarkDeletion(identity.userId, benchmarkId, () => {
    if (mounted.current) router.push("/tasks");
  });
  // An order save or a launch pending in the table holds the header's actions too.
  const [tablePending, setTablePending] = useState(false);
  const [sharing, setSharing] = useState(false);
  const [updatingAll, setUpdatingAll] = useState(false);
  const held = busy || tablePending || removal.busy;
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
    await rereadAfterDelete(queryClient);
  }

  /** Refetches the benchmark and the list only; the member list stays. */
  async function refreshFields() {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: customBenchmarkKeys.list(identity.userId), exact: true }),
      queryClient.invalidateQueries({ queryKey: customBenchmarkKeys.shared(identity.userId), exact: true }),
      queryClient.invalidateQueries({
        queryKey: customBenchmarkKeys.detail(identity.userId, benchmarkId),
        exact: true,
      }),
    ]);
    if (benchmark.fromZero) {
      await benchmark.refetch({ cancelRefetch: true });
    }
  }

  /** Saves edited fields, then refetches and closes the editor; a refusal shows inline. */
  async function saveFields(fields: CustomBenchmarkFields) {
    setBusy(true);
    setActionError(undefined);
    removal.clearError();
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

  /** Archives the benchmark and returns to My tasks; a refusal shows inline. */
  async function archive() {
    setBusy(true);
    setActionError(undefined);
    removal.clearError();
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

  /** Runs an admin's change to who can see the benchmark, then rereads it. */
  async function adminChange(change: () => Promise<unknown>, failure: string) {
    setBusy(true);
    setActionError(undefined);
    try {
      await change();
      await queryClient.invalidateQueries({ queryKey: customBenchmarkKeys.all(identity.userId) });
    } catch (error) {
      setActionError(errorText(error, failure));
    } finally {
      setBusy(false);
    }
  }

  /** Publishes the benchmark to Community or makes it private. */
  const publish = (published: boolean) =>
    adminChange(() => setBenchmarkPublished(benchmarkId, published), published ? "Publish failed" : "Unpublish failed");

  /** Puts a published benchmark on the public site or takes it off. */
  const list = (listed: boolean) =>
    adminChange(() => setBenchmarkListed(benchmarkId, listed), listed ? "Listing failed" : "Unlisting failed");

  // A failed members reread keeps the cached rows beside its notice (below), so the table is on screen and the page marks.
  useMarkContent(view === "tasks" && members.data !== undefined && data !== undefined);
  const hasPrompts = data?.hasPrompts === true;
  const listed = Boolean(data?.listedAt);
  const archived = data?.archivedAt != null;
  const published = data?.visibility === "public";
  const owned = data?.ownerId === identity.userId;
  const liveEvents = useLiveEvents();
  // Review finding shown invalid: the ready read covers changes before the stream listens.
  // A viewer may receive a grant after the detail opens, so the page follows its own subject.
  const followsGrant = !!data && !owned && !capabilities.isAdmin;
  // Membership can change without a grant change; reread it independently of access.
  useLiveSubjects([followsGrant && liveSubject.comparisonDefinition(benchmarkId, identity.userId)],
    customBenchmarkKeys.members(identity.userId, benchmarkId), !members.fromZero || members.restFallbackPending);
  // Review finding shown invalid: the benchmark API makes archive permanent,
  // so a masked grant cannot return its mounted draft to active editing.
  // Archived detail masks Edit even when the underlying share did not change.
  const canEditShare = followsGrant && !archived ? data.canEdit : undefined;
  const [grant, setGrant] = useState<{userId: string; canEdit?: boolean; reset: number; downgraded: boolean; refused: boolean}>({
    userId: identity.userId, reset: 0, downgraded: false, refused: false,
  });
  // Review finding shown invalid: AppShell unmounts the route during account
  // scope changes; AccountScopedShell removes it on a cross-tab account change.
  const sameViewer = grant.userId === identity.userId;
  if (!sameViewer || refused !== grant.refused || (data && !benchmark.error && grant.canEdit !== canEditShare)) {
    const downgraded = sameViewer && grant.canEdit === true && canEditShare === false;
    setGrant({
      userId: identity.userId, canEdit: canEditShare, reset: grant.reset + Number(downgraded), downgraded, refused,
    });
    if (downgraded || refused) {
      setEditing(null);
      setConfirmArchive(false);
      setOrderDirty(false);
    }
  }
  const refetchBenchmark = benchmark.refetch;
  useEffect(/** Refresh the shared permission-bearing detail on the recipient's own notice. */ () => {
    const subject = liveSubject.comparisonDefinition(benchmarkId, identity.userId);
    if (!liveEvents || !subject || !followsGrant) return;
    const detail = { queryKey: customBenchmarkKeys.detail(identity.userId, benchmarkId), exact: true } as const;
    const activeDetail = { ...detail, type: "active" } as const;
    return liveEvents.add([subject], oneAtATime(/** Keep an earlier detail response from masking the grant change. */ (covered) =>
      afterCurrentQueryReads(queryClient, detail, /** Read the exact detail used by every tab's permission checks. */ async () => {
        covered();
        await (benchmark.fromZero ? refetchBenchmark({ cancelRefetch: true }) : queryClient.refetchQueries(activeDetail, { cancelRefetch: false }));
      })), undefined, !benchmark.fromZero);
  }, [benchmark.fromZero, benchmarkId, followsGrant, identity.userId, liveEvents, queryClient, refetchBenchmark]);
  // The detail cannot distinguish an explicit View grant from public or operator access.
  const keepComparisonFocus = !owned && (capabilities.isAdmin || (published && !data?.canEdit));
  const mayManage = !!data && (data.canShare ?? (capabilities.isAdmin || data.ownerId === identity.userId));
  // A chat reads a benchmark as its owner does, so a person it is only shared with gets no tab.
  // Review note: Refine reads `qaMine`, which already requires `qaAccess.shown`, so it is
  // never offered to a caller the Task QA tab is hidden from.
  const qaMine = qaAccess.shown && !!data && (capabilities.isAdmin || data.ownerId === identity.userId);
  // The strip's views. Tab lands on the open one, or on Tasks when that view has no tab.
  const viewTabs: readonly (readonly [View, string])[] = [
    ["tasks", "Tasks"],
    ["leaderboard", "Leaderboard"],
    ["runs", "Runs"],
    ["analyze", "Analyze"],
    ["scores", "Run scores"],
    ...(hasPrompts ? ([["prompts", "Prompts"]] as const) : []),
    ...(qaMine ? ([["qa", "Task QA"]] as const) : []),
  ];
  const stopView = viewTabs.some(/** Find the open view's tab. */ ([id]) => id === view) ? view : "tasks";
  const mayShare = !!data && canShareBenchmark(data, identity.userId, capabilities.isAdmin);
  const mayPublish = data?.canPublish === true;
  // Leaderboard, Analyze and Prompts settings follow Edit access; publishing does not freeze them.
  const settingsEditable = !!data && capabilities.canWrite && (data.canEdit ?? (capabilities.isAdmin || data.ownerId === identity.userId)) && !archived;
  // Only an admin changes a published benchmark's fields and members.
  const editable = settingsEditable && data?.locked !== true;
  // Update all moves members only where `repoint_members` does: the owner's editable benchmark.
  const behind = useBehindForksSummary(identity.userId, benchmarkId, editable && owned);
  const hasBehindForks = editable && owned && behind.data === true;
  const canExport = owned && editable;
  /** The menu and selection toolbar share one export snapshot. */
  function openExport() {
    if (data) setExportScope({
      id: benchmarkId, viewer: identity.userId, custom: true, name: data.name,
      total: data.taskCount, ...exportPicks.current,
    });
  }
  const launchable = !!data && (data.canLaunch ?? settingsEditable) && !archived;

  return (
    <ZeroLeaderboardPageProvider input={comparisonInput} value={liveComparison} enabled={comparisonEnabled}>
    <CustomBenchmarkEditReset.Provider value={grant.reset}>
    <div className={view === "qa" ? "flex h-full min-h-0 flex-col min-w-0 overflow-clip [&>.workspace-header]:shrink-0" : "h-full overflow-y-auto"}>
      {exportScope && exportScope.viewer === identity.userId && exportScope.id === benchmarkId && canExport && (
        <TrainingExport scope={exportScope} close={() => setExportScope(undefined)} />
      )}
      <WorkspaceHeader
        back={published && !owned
          ? { href: "/benchmarks/custom", breadcrumb: "community benchmark / detail" }
          : { href: "/tasks", breadcrumb: "my benchmark / detail" }}
        title={data?.name ?? "Custom benchmark"}
        meta={
          <>
            <Chip>{published ? "community" : "private"}</Chip>
            {published && data?.ownerName ? <span className="font-mono text-[11px] text-faint">by {data.ownerName}</span> : null}
            {archived ? <Chip tone="warn">archived</Chip> : null}
          </>
        }
        actions={
          (editable || mayManage || mayPublish) && data && !editing ? (
            confirmArchive ? (
              <>
                <span className="font-mono text-[11px] text-muted">Archive it?</span>
                <Button size="sm" variant="danger" disabled={held || orderDirty} onClick={() => void archive()}>
                  Archive
                </Button>
                <Button size="sm" variant="ghost" autoFocus disabled={busy} onClick={() => setConfirmArchive(false)}>
                  Keep
                </Button>
              </>
            ) : removal.preview ? (
              <BenchmarkDeleteConfirm
                preview={removal.preview}
                busy={held}
                onDelete={() => void removal.confirm()}
                onKeep={removal.keep}
              />
            ) : (
              <RowMenu
                label="Benchmark actions"
                disabled={held}
                items={[
                  ...(mayPublish
                    ? [published
                        ? { label: "Unpublish from Community", onSelect: () => void publish(false) }
                        : { label: "Publish to Community", disabled: archived, onSelect: () => void publish(true) }]
                    : []),
                  ...(mayPublish && published
                    ? listed
                      ? [
                          // Listing again asks for another refresh: the retry for one that never ran.
                          { label: "Refresh public page", onSelect: () => void list(true) },
                          { label: "Remove from public site", onSelect: () => void list(false) },
                        ]
                      : [{ label: "List on public site", disabled: archived, onSelect: () => void list(true) }]
                    : []),
                  ...(mayShare ? [{ label: "Share…", onSelect: () => setSharing(true) }] : []),
                  ...(canExport
                    ? [{ label: "Export training data…", onSelect: openExport, disabled: orderDirty }]
                    : []),
                  ...(hasBehindForks
                    ? [
                        {
                          label: orderDirty
                            ? "Update all to latest version (save or discard the order first)"
                            : "Update all to latest version",
                          disabled: orderDirty,
                          onSelect: () => setUpdatingAll(true),
                        },
                      ]
                    : []),
                  ...(editable
                    ? [
                        { label: "Edit", onSelect: () => setEditing(fieldsOf(data)) },
                        {
                          // Archiving freezes the membership, so an unsaved order goes first.
                          label: orderDirty ? "Archive… (save or discard the order first)" : "Archive…",
                          disabled: orderDirty,
                          onSelect: () => setConfirmArchive(true),
                        },
                      ]
                    : []),
                  ...(mayManage && capabilities.canWrite && canDeleteBenchmark(data, capabilities.isAdmin)
                    ? [
                        {
                          label: "Delete…",
                          tone: "danger" as const,
                          onSelect: () => {
                            setActionError(undefined);
                            void removal.start();
                          },
                        },
                      ]
                    : []),
                ]}
              />
            )
          ) : undefined
        }
      />

      {sharing && mayShare ? <BenchmarkSharing benchmarkId={benchmarkId} userId={identity.userId} onClose={() => setSharing(false)} /> : null}
      {updatingAll ? <UpdateAllLoader benchmarkId={benchmarkId} onClose={() => setUpdatingAll(false)} /> : null}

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
          {sameViewer && grant.downgraded ? (
            <p role="status" className="border-b border-border-soft bg-warn-dim px-4 py-2 font-mono text-[11.5px] text-warn">
              Your access changed to View. Any unsaved benchmark edits were discarded.
            </p>
          ) : null}
          {editable && owned && behind.error ? (
            <LoadError error={behind.error} onRetry={() => void behind.refetch()} />
          ) : null}
          {archived ? (
            <p
              role="status"
              className="border-b border-border-soft bg-warn-dim px-4 py-2 font-mono text-[11.5px] text-warn"
            >
              Archived. Its tasks and runs stay readable; it can no longer be edited or run.
            </p>
          ) : null}
          {data.locked && owned ? (
            <p role="status" className="border-b border-border-soft bg-accent-dim px-4 py-2 font-mono text-[11.5px] text-accent">
              Only an admin changes its fields or tasks now.
            </p>
          ) : null}
          {listed ? (
            <p role="status" className="border-b border-border-soft px-4 py-2 font-mono text-[11.5px] text-muted">
              On the public site · {data.listingRefreshedAt ? `refreshed ${formatViewerTimestamp(data.listingRefreshedAt)}` : "first refresh pending"}
            </p>
          ) : null}
          {removal.note ? (
            <p role="status" className="border-b border-border-soft px-4 py-2 font-mono text-[11.5px] text-muted">
              {removal.note}
            </p>
          ) : null}
          {actionError ?? removal.error ? (
            <p role="alert" className="px-4 py-2 font-mono text-[11.5px] text-err">
              {actionError ?? removal.error}
            </p>
          ) : null}

          {/* Task QA keeps its own band preference, collapsed until the user opens it. */}
          <BenchmarkDetails key={`${identity.userId}:${benchmarkId}`} storageKey={`ge.benchmark-details:${identity.userId}:${benchmarkId}${view === "qa" ? ":qa" : ""}`}
            defaultCollapsed={view === "qa"} holdOpen={Boolean(editing)} workspaceRef={view === "qa" ? qaWorkspace : undefined}>
          {editing ? (
            <section aria-label="Edit benchmark" className="surface-card m-4 max-w-xl p-4">
              <CustomBenchmarkForm
                value={editing}
                onChange={setEditing}
                onSubmit={(fields) => void saveFields(fields)}
                onCancel={() => setEditing(null)}
                submitLabel={busy ? "Saving…" : "Save"}
                busy={busy}
                readOnly={!editable}
              />
            </section>
          ) : (
            <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 border-b border-border-soft px-4 py-3 font-mono text-[11.5px] [overflow-wrap:anywhere]">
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
                      <Chip key={tag} className="whitespace-normal">{tag}</Chip>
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

          </BenchmarkDetails>

          <div
            role="tablist"
            aria-label="Benchmark views"
            data-docs-target="custom-benchmark-tabs"
            tabIndex={-1}
            onKeyDown={tabListKeyDown}
            className="flex shrink-0 flex-wrap items-center gap-1 border-b border-border-soft bg-panel px-4 py-2"
          >
            {viewTabs.map(([id, text]) => (
              <ViewTab
                key={id}
                view={id}
                docsFollowTarget={id === "qa" ? "task-qa" : undefined}
                selected={view === id}
                tabStop={id === stopView}
                onSelect={selectView}
              >
                {text}
                {id === "tasks" ? <>{" · "}<span className="font-mono font-medium tabular-nums">{data.taskCount}</span></> : null}
              </ViewTab>
            ))}
          </div>
          {view === "qa" && data && qaAccess.known && !qaMine ? (
            <p role="status" className="px-4 py-3 text-[12.5px] text-muted">Task QA opens for the owner of this benchmark.</p>
          ) : null}
          {qaOpened && (qaMine || qaAccess.failed) ? (
            <div ref={qaWorkspace} hidden={view !== "qa"} data-view="qa" className={view === "qa" ? "min-h-0 flex-1" : undefined}>
              <ViewShown.Provider value={view === "qa"}>
                <TaskQa
                  inline
                  benchmarkId={benchmarkId}
                  // A first page or a kept list not yet confirmed is not the benchmark's task set, so a new chat
                  // waits whenever the table's selection does.
                  availableTasks={(members.restFallbackPending ? [] : members.data ?? []).map(({ task }) => ({ id: task.id, title: task.title }))}
                  availableTasksPending={(!members.data && members.isPending) || members.restFallbackPending}
                  availableTasksError={!members.data || members.restFallbackPending ? members.error?.message : undefined}
                  onRetryAvailableTasks={() => void members.refetch()}
                  issueId={issue}
                  onIssueLeft={() => {
                    const url = new URL(window.location.href);
                    url.searchParams.delete("issue");
                    replaceUrl(`${url.pathname}${url.search}`);
                  }}
                />
              </ViewShown.Provider>
            </div>
          ) : null}

          {/* Prompts stays mounted once opened: its editors hold the only copy of unsaved text. */}
          {promptsOpened && hasPrompts ? (
            <div hidden={view !== "prompts"} data-view="prompts">
              <ViewShown.Provider value={view === "prompts"}>
                <PromptsWorkspace
                  benchmarkId={benchmarkId}
                  devUserId={identity.userId}
                  onLaunched={(groups) => {
                    const url = new URL(window.location.href);
                    // New launches are unfinished; keep completed comparisons while showing progress.
                    if (groups[0]) url.searchParams.set("group", groups[0].groupId);
                    window.history.replaceState(null, "", `${url.pathname}${url.search}`);
                    selectView("runs");
                  }}
                  readOnly={!settingsEditable}
                  canPick={data.canShare === true}
                />
              </ViewShown.Provider>
            </div>
          ) : null}
          {view === "leaderboard" ? <CustomBenchmarkLeaderboard benchmarkId={benchmarkId} devUserId={identity.userId} canEdit={settingsEditable} canLaunch={launchable} canConvert={published && launchable} keepComparisonFocus={keepComparisonFocus} /> : null}
          {view === "scores" ? (
            <CustomBenchmarkRounds benchmarkId={benchmarkId} devUserId={identity.userId} />
          ) : null}
          {view === "analyze" ? <BenchmarkAnalyze source={source} hasPrompts={hasPrompts} canEdit={settingsEditable} canRefine={qaMine && !qaAccess.closed} keepComparisonFocus={keepComparisonFocus} shared={published && !archived} /> : null}
          {/* Tasks stays mounted once read: its table holds the only copy of an unsaved order. */}
          <div hidden={view !== "tasks"}>
            {/* An archive or field save in flight holds the table and the launcher too. */}
            <fieldset disabled={busy || removal.busy} className="contents">
              {!members.data ? (
                members.error ? (
                  <LoadError error={members.error} onRetry={() => void members.refetch()} />
                ) : view === "tasks" ? (
                  <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>
                ) : null
              ) : (
                <>
                  {/* A failed refetch keeps cached rows; selection and launch stay unless readiness is pending. */}
                  {members.error ? (
                    <LoadError error={members.error} onRetry={() => void members.refetch()} />
                  ) : null}
                  <MemberTable
                    benchmark={data}
                    members={members.data}
                    exportPicks={exportPicks}
                    openExport={canExport ? openExport : undefined}
                    fromZero={members.fromZero}
                    readinessPending={members.restFallbackPending}
                    partial={members.partial}
                    active={view === "tasks"}
                    // Review finding (editing stays on while a kept whole list awaits a fresh read), shown invalid: a kept list
                    // has every member, and Save order sends the order it started from as `expected_task_ids`, which the server
                    // refuses with 409 if the members changed since; only a first page, which lacks members, turns editing off.
                    editable={editable && !members.partial}
                    canLaunch={launchable}
                    devUserId={identity.userId}
                    onSaved={refresh}
                    onDeleted={refreshAfterDelete}
                    onPendingChange={setTablePending}
                    onDirtyChange={setOrderDirty}
                    onVisibleTaskIdsChange={reportVisibleTaskIds}
                  />
                </>
              )}
            </fieldset>
          </div>
        </>
      )}
      {/* Runs needs nothing from the detail, so it starts with the view and stays up unless the load error shows.
          The tab strip appears above it once the detail answers; that shift is the cost of the earlier start. */}
      {view === "runs" && (data || !benchmark.error) ? (
        <BenchmarkRuns key={groupId ?? ""} source={source} initialGroupId={groupId} />
      ) : null}
    </div>
    </CustomBenchmarkEditReset.Provider>
    </ZeroLeaderboardPageProvider>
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
      <Button type="button" size="sm" onClick={onRetry}>
        Retry
      </Button>
    </p>
  );
}

/** The ordered members; reorders and removals stay local until Save order. */
function MemberTable({
  exportPicks,
  openExport,
  active,
  benchmark,
  members,
  fromZero = false,
  readinessPending = false,
  partial = false,
  editable,
  canLaunch,
  devUserId,
  onSaved,
  onDeleted,
  onPendingChange,
  onDirtyChange,
  onVisibleTaskIdsChange,
}: {
  active: boolean;
  benchmark: CustomBenchmark;
  members: readonly CustomBenchmarkMember[];
  exportPicks: React.Ref<Pick<Scope, "selected" | "page">>;
  openExport?: () => void;
  /** True when *members* came from Zero and visible-page viewer facts come from batched counts. */
  fromZero?: boolean;
  /** True while kept rows wait for a fresh whole answer before selection and launch unlock. */
  readinessPending?: boolean;
  /** True while *members* is only the first page, so the pager names no total. */
  partial?: boolean;
  editable: boolean;
  /** Whether the reader may select members and launch runs over them. */
  canLaunch: boolean;
  devUserId: string;
  onSaved: () => Promise<void>;
  /** After a task delete, which also purged runs and changed run groups. */
  onDeleted: () => Promise<void>;
  /** Told while an order save or a launch is pending, so the page holds its header. */
  onPendingChange?: (pending: boolean) => void;
  /** Told while the local order differs from the saved one. */
  onDirtyChange?: (dirty: boolean) => void;
  /** Told whenever the visible page's task ids change. */
  onVisibleTaskIdsChange?: (taskIds: readonly string[]) => void;
}) {
  const { capabilities } = useIdentity();
  // As Update all: `repoint_members` moves members only on the owner's benchmark, so a behind
  // row there updates from its menu, and everywhere else from the fork's inline Update.
  const updateInMenu = editable && capabilities.canWrite && benchmark.ownerId === devUserId;
  const saved = members.map((member) => member.task.id);
  const byId = new Map(members.map((member) => [member.task.id, member]));
  // The member whose Fork opened the dialog; the dialog offers an existing or new benchmark.
  const [forking, setForking] = useState<CorpusTask | null>(null);
  const [order, setOrder] = useState<readonly string[]>(saved);
  // The server order the local edits started from; Save is checked against it.
  const [base, setBase] = useState<readonly string[]>(saved);
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [confirmRemove, setConfirmRemove] = useState<string | null>(null);
  // The member whose Update fork opened the dialog.
  const [updating, setUpdating] = useState<string | null>(null);
  // One row at a time previews deleting its task version; the preview counts what goes.
  const removal = useTaskDeletion(dropDeleted);
  const deleting = removal.deleting;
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
  const [pageSize, setPageSize] = useState(DEFAULT_MEMBER_PAGE_SIZE);
  const pageStart = Math.min(page, Math.max(0, Math.ceil(order.length / pageSize) - 1)) * pageSize;
  const dirty = order.length !== base.length || order.some((id, index) => id !== base[index]);
  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty, onDirtyChange]);
  // A new saved order re-seeds a clean local one in place; unsaved edits are kept,
  // unless they hold members and none is left. An order emptied on purpose is kept.
  const savedKey = saved.join();
  const [seenKey, setSeenKey] = useState(savedKey);
  const [announcement, setAnnouncement] = useState("");
  const editReset = useContext(CustomBenchmarkEditReset);
  const [seenEditReset, setSeenEditReset] = useState(editReset);
  if (seenEditReset !== editReset) {
    setSeenEditReset(editReset);
    setSeenKey(savedKey);
    setOrder(saved);
    setBase(saved);
    setSelected(new Set([...selected].filter((id) => byId.has(id))));
    setConfirmRemove(null);
    setSaveError(undefined);
    setAnnouncement("");
  } else if (seenKey !== savedKey && !launching) {
    // A launch captured this order and selection, so new members wait until it settles.
    setSeenKey(savedKey);
    if (!dirty || (order.length > 0 && !order.some((id) => byId.has(id)))) {
      setOrder(saved);
      setBase(saved);
    }
    setSelected(new Set([...selected].filter((id) => byId.has(id))));
  }
  const membersMoved = dirty && base.join() !== savedKey;
  const visibleTaskIds = order.slice(pageStart, pageStart + pageSize);
  const visibleTaskKey = visibleTaskIds.join();
  const stableVisibleTaskIds = useMemo(
    /** Keep the visible task id slice stable when the rendered page has not changed. */
    () => (visibleTaskKey ? visibleTaskKey.split(",") : []),
    [visibleTaskKey],
  );
  useEffect(
    /** Report visible task ids to the parent so fork facts subscribe for the shown page only. */
    () => { onVisibleTaskIdsChange?.(stableVisibleTaskIds); },
    [stableVisibleTaskIds, onVisibleTaskIdsChange],
  );
  useImperativeHandle(exportPicks, () => ({ page: visibleTaskIds, selected: [...selected] }));
  const {
    countsReady,
    pageRows,
    isMemberReadinessKnown,
    isRowSelectionBlocked,
  } = useMemberTableCounts({
    fromZero,
    readinessPending,
    visibleTaskIds,
    pageStart,
    byId,
  });
  const gradedTaskIds = pageRows
    .filter(/** Keep visible rows with graded runs to open. */ (row) => opensGradedRuns(row.gradedTrialCount, row.runCount))
    .map(/** Extract task id for graded-run expansion tracking. */ (row) => row.task.id);
  const graded = useGradedRunExpansion(devUserId, gradedTaskIds, visibleTaskIds, active);
  const people = usePersonNames(visibleTaskIds.flatMap((id) => byId.get(id)?.task.org ?? []));

  // Every move (arrow, drag or menu) lands here: the page follows the row and the move is announced.
  /** Moves one member to `toIndex` in the local order; rows are keyed by task id, so focus stays. */
  function moveRow(id: string, toIndex: number) {
    const next = moveTo(order, id, toIndex);
    if (next === order) return;
    const at = next.indexOf(id);
    setOrder(next);
    setPage(Math.floor(at / pageSize));
    setAnnouncement(`Moved ${byId.get(id)?.task.name ?? id} to position ${at + 1} of ${next.length}.`);
  }
  const drag = useRowDrag({ order, onMove: moveRow, disabled: saving || launching });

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

  /** Takes a deleted version out of the order and the selection, then reads again. */
  async function dropDeleted(taskId: string) {
    setOrder((ids) => ids.filter((id) => id !== taskId));
    setBase((ids) => ids.filter((id) => id !== taskId));
    setSelected((ids) => new Set([...ids].filter((id) => id !== taskId)));
    await onDeleted();
  }

  /** Saves the local order against the order it started from, so a member added since is never dropped. */
  async function saveOrder() {
    setSaving(true);
    setSaveError(undefined);
    try {
      await setCustomBenchmarkOrder(benchmark.benchmarkId, order, base);
      setBase(/** Apply this save only while it still owns the local baseline. */ (current) =>
        current === base ? order : current);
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

  // A blocked or not-yet-counted Zero member cannot run, so header select-all and launches exclude them.
  const runnableIds = order.filter((id) => {
    if (!isMemberReadinessKnown(id)) return false;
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
  // A held result stays shown over the cap; new Zero launches wait until visible/benchmark counts settle.
  const launchable = !dirty && (nextHeld !== null || (countsReady && launchIds.length > 0 && !overLimit));
  // Mounted on first use and hidden after, so run settings survive order edits.
  if (launchable && !launcherShown) setLauncherShown(true);
  return (
    <>
      {editable ? (
        <p role="status" className="sr-only">
          {announcement}
        </p>
      ) : null}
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
      {canLaunch && !allSelected && launchIds.length >= MAX_SUBSET_TASKS ? (
        <p className="border-b border-border-soft px-3.5 py-2 font-mono text-[11px] text-warn">
          {overLimit
            ? `Over the ${MAX_SUBSET_TASKS}-task subset limit: select every task or remove ${
                launchIds.length - MAX_SUBSET_TASKS
              }.`
            : `The ${MAX_SUBSET_TASKS}-task subset limit is reached. Remove one to choose another.`}
        </p>
      ) : null}
      {canLaunch && launcherShown ? (
        <div hidden={!launchable}>
          <BenchmarkRunLauncher
            source={customBenchmarkSource(benchmark.benchmarkId)}
            devUserId={devUserId}
            taskSelection={liveSelection}
            tasks={launchIds.flatMap((id) => byId.get(id)?.task ?? [])}
            selectedTaskCount={launchIds.length}
            resultKey={nextHeld?.key ?? liveKey}
            totalTaskCount={order.length}
            onLaunchingChange={setLaunching}
          />
        </div>
      ) : null}

      {/* A launch captured this selection; nothing in the table moves until it lands. */}
      <fieldset disabled={launching} className="contents">
        <div className="flex flex-wrap items-center gap-2 px-3.5 py-2">
          {openExport && selected.size > 0 && (
            <Button size="sm" disabled={dirty} onClick={openExport}>Export training data…</Button>
          )}
          {gradedTaskIds.length > 0 ? (
            <Button size="sm" variant="ghost" onClick={graded.toggleAll}>
              {graded.allExpanded ? "Hide all graded runs" : "Show all graded runs"}
            </Button>
          ) : null}
          <nav
            aria-label="Benchmark task pages"
            className="ml-auto flex flex-wrap items-center justify-end gap-2 font-mono text-[11px] text-faint"
          >
            <span>
              {order.length > 0
                ? `${pageStart + 1}–${Math.min(pageStart + pageSize, order.length)}${partial ? "" : ` of ${order.length}`}`
                : "0 of 0"}
            </span>
            <PageSizeSelect
              value={pageSize}
              disabled={saving || launching}
              onChange={(size) => {
                setPageSize(size);
                setPage(0);
              }}
            />
            <Button size="sm" disabled={pageStart === 0} onClick={() => setPage(pageStart / pageSize - 1)}>
              Previous page
            </Button>
            <Button
              size="sm"
              disabled={pageStart + pageSize >= order.length}
              onClick={() => setPage(pageStart / pageSize + 1)}
            >
              Next page
            </Button>
          </nav>
        </div>
        {/* A wide table scrolls inside this frame instead of widening the page. */}
        <div role="region" aria-label="Benchmark task table" tabIndex={0} className="overflow-x-auto">
          <TaskSetTable
            rows={pageRows}
            people={people.data}
            expansion={({ task }) => graded.renderExpansion(task.id, `${task.org}/${task.name}`)}
            selection={
              canLaunch
                ? {
                    isSelected: (id) => selected.has(id),
                    // Uncounted Zero rows and over-cap unpicked rows stay disabled until readiness settles.
                    isDisabled: (id) =>
                      !selected.has(id) &&
                      (isRowSelectionBlocked(id) ||
                        (launchIds.length >= MAX_SUBSET_TASKS &&
                          launchIds.length + 1 < order.length)),
                    onToggle: toggle,
                    header: {
                      label: "Select every task",
                      checked: allRunnableSelected,
                      indeterminate: selected.size > 0 && !allRunnableSelected,
                      disabled: !countsReady || (runnableIds.length === 0 && selected.size === 0) || headerCannotFit,
                      title: headerCannotFit
                        ? `Selecting every runnable task would exceed the ${MAX_SUBSET_TASKS}-task subset limit.`
                        : undefined,
                      onToggle: () =>
                        setSelected(allRunnableSelected || runnableSetOverCap ? new Set() : new Set(runnableIds)),
                    },
                  }
                : undefined
            }
            rowProps={editable ? (row, part, expanded) => drag.rowProps(row.task.id, part, expanded) : undefined}
            updateInRowMenu={updateInMenu}
            leadingColumns={[
              {
                heading: "#",
                cell: ({ task, index }) =>
                  // The grip shows where the arrows do; keyboard users move with the arrows and the menu.
                  editable && deleting?.taskId !== task.id && confirmRemove !== task.id ? (
                    <span className="flex items-center gap-1.5">
                      <span
                        {...drag.gripProps(task.id)}
                        aria-hidden="true"
                        title={`Drag ${task.name} to reorder`}
                        className={cn(
                          "select-none text-[13px] leading-none",
                          saving || launching ? "cursor-not-allowed opacity-40" : "cursor-grab active:cursor-grabbing",
                        )}
                      >
                        ⠿
                      </span>
                      {index + 1}
                    </span>
                  ) : (
                    index + 1
                  ),
                cellClassName: "px-3.5 py-2.5 font-mono text-[11px] text-faint",
              },
            ]}
            columns={[
              benchmarkColumn(),
              domainColumn(),
              capabilityColumn(),
              {
                heading: "Graded trials",
                cell: ({ task, gradedTrialCount, runCount }) => (
                  <GradedRunsToggle
                    count={gradedTrialCount}
                    runCount={runCount}
                    expanded={graded.isExpanded(task.id)}
                    onToggle={() => graded.toggleTask(task.id)}
                  />
                ),
                cellClassName: "px-3.5 py-2.5 font-mono text-[11.5px]",
              },
            ]}
            actions={({ task, index, canRun }) => (
              <span className="flex items-center gap-1.5">
                <TaskRowActions task={task} canFork={canForkTask(capabilities.canWrite, task.visibility, canRun)} onFork={setForking} />
                {editable ? (
                    deleting?.taskId === task.id ? (
                      <TaskDeleteConfirm
                        {...deleting}
                        onDelete={(preview) => void removal.confirm(task.id, preview)}
                        onKeep={removal.keep}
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
                          onClick={() => moveRow(task.id, index - 1)}
                        >
                          ↑
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          aria-label={`Move ${task.name} down`}
                          disabled={saving || index === order.length - 1}
                          onClick={() => moveRow(task.id, index + 1)}
                        >
                          ↓
                        </Button>
                        <RowMenu
                          label={`Actions for ${task.name}`}
                          disabled={saving}
                          items={[
                            { label: "Move to top", disabled: index === 0, onSelect: () => moveRow(task.id, 0) },
                            {
                              label: "Move to bottom",
                              disabled: index === order.length - 1,
                              onSelect: () => moveRow(task.id, order.length - 1),
                            },
                            // A new version would leave an unsaved order holding the old id.
                            ...(task.isFork && updateInMenu
                              ? [
                                  {
                                    label: dirty
                                      ? "Update fork (save or discard the order first)"
                                      : "Update fork",
                                    disabled: dirty || task.contributorId !== devUserId,
                                    onSelect: () => setUpdating(task.id),
                                  },
                                ]
                              : []),
                            { label: "Remove from benchmark", onSelect: () => setConfirmRemove(task.id) },
                            // Task delete is the version's owner's alone, admin or not.
                            ...(isDeletable(task) && benchmark.ownerId === devUserId
                              ? [
                                  {
                                    label: "Delete task…",
                                    tone: "danger" as const,
                                    disabled: deleting !== null,
                                    onSelect: () => {
                                      setConfirmRemove(null);
                                      void removal.start(task.id);
                                    },
                                  },
                                ]
                              : []),
                          ]}
                        />
                      </span>
                    )
                ) : null}
              </span>
            )}
          />
        </div>
      </fieldset>
      {updating ? (
        <ForkUpdateDialog taskId={updating} onClose={() => setUpdating(null)} onSaved={() => setUpdating(null)} />
      ) : null}
      {forking ? (
        <ForkDialog
          devUserId={devUserId}
          count={1}
          resolveTasks={async () => [forking]}
          onClose={() => setForking(null)}
        />
      ) : null}
    </>
  );
}
