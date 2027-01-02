"use client";

import { hashKey, partialMatchKey, useQueryClient } from "@tanstack/react-query";
import { useContext, useEffect, useLayoutEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";

import { accessFailure, useBenchmarkQuery } from "@/lib/benchmark-query";
import { isQueryAccessRefused, isQueryScopeAccessRefused, maskRefusedQueryResult, useQueryScopeAccessRefused } from "@/lib/zero-revocation-gate";
import { CustomBenchmarkEditReset } from "@/lib/custom-benchmark-edit-reset";
import { liveSubject, useLiveEvents, useLiveSubjects } from "@/lib/live-events";
import { leaderboardPageKey } from "@/lib/comparison-query-keys";
import type { FacetFilters } from "@/lib/leaderboard-facets";
import { useZeroLeaderboardEvidence, type EvidenceDemand } from "@/lib/zero-leaderboard-evidence";
import { groupChangedAt, hiddenResult, pageReadResult, useLeaderboardRestEnabled, useReadRefusedAgain, useRefreshComparisonMetadata, useRestFollowsStoredRow, useZeroLeaderboardPage } from "@/lib/zero-leaderboard-page";
import { useLeaderboardStepFilters, useRememberLeaderboardSteps } from "@/lib/workflow-scope-url";
import { useLeaderboardGroupSelection } from "@/lib/leaderboard-group-selection";
import { LeaderboardGroupEditor, newComparisonGroup } from "@/components/leaderboard-groups";
import { DANGER, DANGER_SOFT, GHOST, SECONDARY } from "@/components/leaderboard-model-group-editor";
import { LeaderboardSettingsPanel } from "@/components/leaderboard-settings";
import { qaEvidenceChoicesKey } from "@/data/task-qa-client";
import { analyzeBoardKey } from "@/data/analyze-board";
import { GROUP_OWNERS, groupScopes, type GroupOwnerKind } from "@/data/leaderboard-group-owners";
import { pageGroupId, type BenchmarkLeaderboardPage, type ComparisonGroup, type LeaderboardGroups } from "@/data/custom-benchmark-leaderboard";

/** Saved comparison group, its scores and the shared editor, read by the Leaderboard and Analyze tabs alike. */
// Review: only Analyze requests evidence here; that read shares the selection,
// viewer and reconnect lifecycle with Standard, so extracting it splits those invariants.
export function useLeaderboardComparison({ benchmarkId, ownerKind = "custom", isAdmin = false, devUserId, canEdit = true, showEditing = true, enabled = true, sort = [], filters: requestedFilters, evidence, keepComparisonFocus = false, openOnResults = false, onCreateModelGroup }: {
  /** The owner's id: a custom benchmark's, or a public dataset's when `ownerKind` is "dataset". */
  benchmarkId: string;
  ownerKind?: GroupOwnerKind;
  /** Whether the viewer may save a dataset's public groups. */
  isAdmin?: boolean;
  devUserId: string;
  canEdit?: boolean;
  /** Standard results can be shown as a fallback under the Model groups editor. */
  showEditing?: boolean;
  /** False skips every read, for a view whose benchmark has no saved groups. */
  enabled?: boolean;
  /** `column:asc|desc` items, first key first; empty keeps rank order. */
  sort?: readonly string[];
  filters?: FacetFilters;
  /** Metrics names its picks, SE Analyze needs the full cut. */
  evidence?: EvidenceDemand;
  keepComparisonFocus?: boolean;
  /** With no group in the link or remembered, open the first with a ranked row rather than the first saved. */
  openOnResults?: boolean;
  /** Opens a new model group; absent where the viewer is offered none. */
  onCreateModelGroup?: () => void;
}) {
  const queryClient = useQueryClient();
  const owner = GROUP_OWNERS[ownerKind];
  const ownerKey = owner.key(devUserId, benchmarkId);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const navigation = useLeaderboardGroupSelection(devUserId, benchmarkId, enabled);
  const { partitionId } = navigation;
  const ownerScope = JSON.stringify(ownerKey);
  // The group this visit opened when none is named; the link and the saved choice never hold it. The first group is
  // asked for without its id, so only another one is `named`.
  // Review finding (a cleared choice brings the opening back) shown invalid: a choice only covers it, so Back
  // shows the group the reader left, and Task QA needs that handoff marked, since no group is named.
  const [opening, setOpening] = useState<{ owner: string; id: string; named: boolean }>();
  const openedLater = opening?.owner === ownerScope && opening.named ? opening.id : null;
  const openedGroupId = navigation.groupId === null ? openedLater : null;
  const groupId = navigation.groupId ?? openedGroupId;
  const selectionKey = JSON.stringify([groupId, partitionId]);
  const sortKey = sort.join(",");
  const [position, setPosition] = useState<{ key: string; order: string; revision: string | null; offset: number }>({
    key: selectionKey, order: JSON.stringify([sortKey, requestedFilters]), revision: null, offset: 0,
  });
  const revision = position.key === selectionKey ? position.revision : null;
  const [filters, rememberSteps] = useLeaderboardStepFilters(requestedFilters, JSON.stringify([ownerScope, selectionKey, revision]));
  const orderKey = JSON.stringify([sortKey, filters]);
  if (position.key !== selectionKey) setPosition({ key: selectionKey, order: orderKey, revision: null, offset: 0 });
  else if (position.order !== orderKey) setPosition({ ...position, order: orderKey, offset: 0 });
  const offset = position.key === selectionKey && position.order === orderKey ? position.offset : 0;
  /** Keep historical revision and pagination inside their active comparison. */
  function setRevision(value: string | null) {
    setPosition((current) => ({ key: selectionKey, order: orderKey, revision: value, offset: current.key === selectionKey && current.order === orderKey ? current.offset : 0 }));
  }
  /** A changed group, sort, or applied filter starts at its first page. */
  function setOffset(value: number) {
    setPosition((current) => ({ key: selectionKey, order: orderKey, revision: current.key === selectionKey ? current.revision : null, offset: value }));
  }
  const [navigationRestored, setNavigationRestored] = useState(false);
  const [editing, setEditing] = useState<ComparisonGroup>();
  const [editorRevision, setEditorRevision] = useState(0);
  const editorSession = useRef(0);
  const [editorSettings, setEditorSettings] = useState<LeaderboardGroups>();
  const [editorLoading, setEditorLoading] = useState(false);
  const [editorError, setEditorError] = useState<string>();
  const [confirmDelete, setConfirmDelete] = useState<string>();
  const [deleteBusy, setDeleteBusy] = useState(false);
  const editReset = useContext(CustomBenchmarkEditReset);
  const [seenEditReset, setSeenEditReset] = useState(editReset);
  if (seenEditReset !== editReset) {
    setSeenEditReset(editReset);
    setSettingsOpen(false);
    setEditing(undefined);
    setEditorSettings(undefined);
    setEditorLoading(false);
    setEditorError(undefined);
    setConfirmDelete(undefined);
  }
  const zeroPage = owner.zeroPage(benchmarkId, groupId, partitionId);
  const live = useZeroLeaderboardPage({ ...(zeroPage ?? { benchmarkId, groupId, partitionId }), revision, offset, sort, filters }, enabled && zeroPage !== null);
  const splitRead = evidence !== undefined && !!live.page?.evidence_board_id;
  // When the REST page last answered again, mirrored here as the summary below is declared before that page.
  const [rest, setRest] = useState({ seen: 0, changedAt: 0 });
  const changedAt = groupChangedAt(live.updatedAt, rest.changedAt);
  // Read beside the Zero page, not before it: the selector fills a moment after the table appears.
  const summaryScope = groupScopes.summary(ownerKey);
  const summaryKey = [...summaryScope, ...(live.freshAfter > 0 ? ["sync-fallback", live.freshAfter] : [])];
  // First and last groups cannot rely on a stored page to refresh the list.
  const summaryWake = enabled && navigationRestored && revision === null;
  const groupsSubject = ownerKind === "dataset" ? liveSubject.comparisonDefinition(benchmarkId) : liveSubject.benchmarkGroups(benchmarkId);
  // The first read waits for a stream that hears the definition, so its ready asks for no second read (ADR-0049).
  // Review finding (a warm board's selector waits for the ready) shown invalid: the definition re-read
  // runs with or without a Zero row, while the table continues to paint from Zero.
  const readSummary = useLeaderboardRestEnabled({ key: hashKey(summaryKey), subject: groupsSubject,
    scope: hashKey(summaryScope), enabled: enabled && navigationRestored, eligible: summaryWake && live.freshAfter === 0, hasRow: false });
  const summaryRead = useBenchmarkQuery<Awaited<ReturnType<typeof owner.summary>>>({
    queryKey: summaryKey,
    placeholderData: /** Retain the prior summary only for this owner when not access-refused. */ (previous, previousQuery) =>
      partialMatchKey(previousQuery?.queryKey ?? [], summaryScope) &&
      !isQueryAccessRefused(previousQuery) &&
      !isQueryScopeAccessRefused(queryClient, { queryKey: summaryScope })
        ? previous
        : undefined,
    queryFn: /** Load visible comparison metadata. */ ({ signal }) => owner.summary(benchmarkId, signal),
    refetchOnWindowFocus: false,
    enabled: readSummary,
  });
  // The viewer's own subject also names a personal dataset group, and a share that was withdrawn or reduced.
  useLiveSubjects([
    summaryWake && groupsSubject,
    summaryWake && liveSubject.comparisonDefinition(benchmarkId, devUserId),
  ], summaryKey);
  const summaryRefused = useQueryScopeAccessRefused(summaryScope);
  const groupsQuery = summaryRefused ? hiddenResult<Awaited<ReturnType<typeof owner.summary>>>(summaryRead) : summaryRead;
  useReadRefusedAgain(enabled && summaryRefused, summaryRead, live.row);
  // Same key, read again: a new key starts pending, and the page read gated on it refetches each time it settles.
  // With no group named, the first group can change at an equal stamp, so its id joins the signal (STA-970).
  // Review finding (naming the first group adds a summary read) shown invalid: naming a group also changes
  // the page key, so the old signal moved at that step too, and the STA-970 replay counted equal reads.
  const rowGroup = groupId === null && live.row && "groupId" in live.row ? live.row.groupId : undefined;
  // A row that arrives after the summary was read is the page already read, so it asks nothing.
  // A rebuild committed before that delivery waits for the next change: the summary carries no stamp.
  const [firstRow, setFirstRow] = useState<{ owner: string; at: number; group: string | undefined }>();
  const rowOwner = JSON.stringify([ownerKey, openedGroupId]);
  const summaryStarted = summaryRead.isFetched || summaryRead.fetchStatus !== "idle";
  if (live.updatedAt !== undefined && firstRow?.owner !== rowOwner && summaryStarted) setFirstRow({ owner: rowOwner, at: live.updatedAt, group: rowGroup });
  const opened = firstRow?.owner === rowOwner && changedAt === firstRow.at && rowGroup === firstRow.group;
  useRefreshComparisonMetadata(enabled && changedAt && !opened ? (rowGroup ? `${rowGroup}@${changedAt}` : changedAt) : 0, summaryKey);
  useLayoutEffect(/** Retire pending editor loads when the grant changes or this view closes. */ () => {
    return /** Invalidate this editor session. */ () => { editorSession.current += 1; };
  }, [editReset]);
  useEffect(/** Follow shared comparison links and browser history. */ () => {
    /** Restore comparison navigation from a shared link or browser history. */
    function restore() {
      openEditor();
      setPosition({ key: "", order: "", revision: null, offset: 0 }); setNavigationRestored(true);
    }
    restore(); window.addEventListener("popstate", restore);
    return /** Detach comparison navigation when the view closes. */ () => window.removeEventListener("popstate", restore);
  }, []);
  /** Keep comparison identities in the URL and reset pagination together. */
  function chooseComparison(id: string | null, partition: string | null = null) {
    openEditor();
    navigation.chooseComparison(id, partition);
    setRevision(null); setOffset(0);
  }

  /** After a group is saved or deleted, read its list, save token, QA choices and stored boards again. */
  async function afterGroupWrite() {
    await queryClient.cancelQueries({ queryKey: ownerKey });
    // Groups extend this prefix, so this refreshes their list and save token too.
    await queryClient.invalidateQueries({ queryKey: ownerKey });
    await queryClient.invalidateQueries({ queryKey: qaEvidenceChoicesKey(devUserId, benchmarkId) });
    // The write stored or dropped the group's board; without Zero no source version moves to read it.
    await queryClient.invalidateQueries({ queryKey: analyzeBoardKey(devUserId, benchmarkId) });
  }

  /** Remove a confirmed group, then fall back to the owner's first group. */
  async function removeGroup(group: ComparisonGroup) {
    setDeleteBusy(true); setEditorError(undefined);
    try {
      await owner.remove?.(benchmarkId, group.group_id);
      setConfirmDelete(undefined);
      // Leave the removed group first, so the refresh reads no page of it.
      // Review finding (this holds a group on the Leaderboard tab too) shown invalid: only a dataset's owner has
      // `remove`, and the Leaderboard tab on this hook shows custom benchmarks alone.
      const left = groupsQuery.data?.groups.find((g) => g.group_id !== group.group_id)?.group_id;
      flushSync(/** Open the first group left. */ () => setOpening(left ? { owner: ownerScope, id: left, named: left !== listedFirst } : undefined));
      chooseComparison(null);
      await afterGroupWrite();
    } catch (error) {
      setEditorError(error instanceof Error ? error.message : "Could not delete the group.");
    } finally {
      setDeleteBusy(false);
    }
  }

  /** Replace or close the editor and invalidate reloads from the preceding session. */
  function openEditor(group?: ComparisonGroup) {
    editorSession.current += 1;
    setEditing(group);
    setEditorError(undefined);
    setEditorLoading(false);
    setEditorRevision(/** Advance the editor key for a new settings snapshot. */ (value) => value + 1);
  }
  /** Load current editor choices only when an editing action needs them. */
  async function prepareEditor(mode: "create" | "edit" | "duplicate" | "reload", group?: ComparisonGroup) {
    const session = ++editorSession.current;
    setEditorLoading(true); setEditorError(undefined);
    try {
      const settings = await queryClient.fetchQuery({
        queryKey: [...ownerKey, "groups"],
        queryFn: /** Read choices with a current optimistic save token. */ ({ signal }) => owner.groups(benchmarkId, signal),
        staleTime: 0,
      });
      if (editorSession.current !== session) return;
      const current = settings.groups.find(/** Resolve the selected group in the fresh snapshot. */ (g) => g.group_id === group?.group_id);
      let nextGroup: ComparisonGroup;
      switch (mode) {
        case "create":
          nextGroup = newComparisonGroup(settings, `Group ${settings.groups.length + 1}`);
          break;
        case "reload":
          nextGroup = current ?? newComparisonGroup(settings, group?.name ?? "New group");
          break;
        case "edit":
        case "duplicate":
          if (!current) {
            void groupsQuery.refetch();
            throw new Error("This group was removed. Choose another group from the refreshed list.");
          }
          nextGroup = current;
          if (mode === "duplicate") {
            nextGroup = current.legacy ? newComparisonGroup(settings, `${current.name} copy`)
              : { ...current, group_id: crypto.randomUUID(), name: `${current.name} copy`, kind: undefined, version: undefined, editable: undefined };
          }
          break;
      }
      setEditorSettings(settings);
      openEditor(nextGroup);
    } catch (error) {
      if (editorSession.current === session) setEditorError(error instanceof Error ? error.message : "Could not load editor choices.");
    } finally {
      if (editorSession.current === session) setEditorLoading(false);
    }
  }

  const listedFirst = groupsQuery.data && (groupsQuery.data.groups[0]?.group_id ?? null);
  const [first, setFirst] = useState<{ owner: string; id: string | null }>();
  if (listedFirst !== undefined && (first?.owner !== ownerScope || first.id !== listedFirst)) setFirst({ owner: ownerScope, id: listedFirst });
  // The visit's first answer decides which group opens, the first one if it names none. That group stays until it
  // leaves the list, whatever gets results or is listed before it; then the list decides again.
  const listing = openOnResults && navigation.groupId === null ? groupsQuery.data : undefined;
  /** Whether the list still holds this group. */
  const isListed = (id: string | null | undefined) => !!listing?.groups.some((g) => g.group_id === id);
  // An earlier visit's list may name none only because it is old, so while it is re-read it does not decide.
  // Review finding (the group a stale list names should wait too) shown invalid: until the re-read answers, the
  // page would show the first group and then move, on every revisit where nothing changed.
  const listStands = readSummary && !summaryRead.isFetching;
  const held = opening?.owner === ownerScope && isListed(opening.id) ? opening : undefined;
  if (listing && !(held && (held.named || held.id === listedFirst))) {
    const id = held?.id ?? (isListed(listing.opens_group_id) ? listing.opens_group_id : listStands ? listedFirst : undefined);
    if (id) setOpening({ owner: ownerScope, id, named: id !== listedFirst });
    else if (opening) setOpening(undefined);
  }
  // Review finding (a deleted first group stays selected) shown invalid: the kept id is used only
  // while the list is hidden, and the list's next answer replaces it.
  // The first group's id is kept while a purge hides the list, so the list's return starts no new read of a refused page.
  const effectiveGroupId = groupId ?? (listedFirst !== undefined ? listedFirst : first?.owner === ownerScope ? first.id : null);
  const groupSettings = groupsQuery.data;
  const selectedGroup = groupSettings?.groups.find(/** Find the selected saved group. */ (g) => g.group_id === groupId) ?? (groupId ? undefined : groupSettings?.groups[0]);
  const drawnId = opening?.owner === ownerScope ? opening.id : undefined;
  // The checked first-position row can name the board before the catalog names the evidence GET. One that ranks
  // nothing waits for the catalog, which may open another group.
  const split = enabled && ownerKind === "custom" && splitRead && navigationRestored && navigation.hydrated
    && live.row?.pageId && "benchmarkId" in live.row && live.page && pageGroupId(live.page, live.row.groupId) === live.row.groupId
    && (live.page.partition_id ?? "") === live.row.partitionId && live.page.revision && !live.page.building && !live.page.source_unavailable
    && !groupsQuery.isError && !selectedGroup?.unavailable && (groupSettings ? selectedGroup?.group_id === live.row.groupId
      : effectiveGroupId === null ? live.page.items.length > 0 || drawnId === live.row.groupId : effectiveGroupId === live.row.groupId) ? live.page : undefined;
  const splitGroupId = split && live.row && "benchmarkId" in live.row ? live.row.groupId : null;
  if (splitGroupId && effectiveGroupId === null && drawnId !== splitGroupId) setOpening({ owner: ownerScope, id: splitGroupId, named: false });
  const pageScope = groupScopes.page(ownerKey, effectiveGroupId ?? splitGroupId, partitionId);
  const pageRefused = useQueryScopeAccessRefused(pageScope);
  const parts = useZeroLeaderboardEvidence(!summaryRefused && !pageRefused ? split : undefined, evidence, live.row);
  const serving = Boolean(parts.pending || parts.complete || parts.selected);
  // Keep the last loss in the REST and report keys even after the evidence returns.
  const [lostAt, setLostAt] = useState(0);
  if (parts.lostAt && parts.lostAt > lostAt) setLostAt(parts.lostAt);
  const withdrawn = Math.max(live.freshAfter, lostAt);
  /** A page's key under the owner's prefix, which a save invalidates; a custom one is `leaderboardPageKey`'s. */
  const pageKey = (dimensions: Parameters<typeof leaderboardPageKey>[2]) => [...ownerKey, dimensions];
  const fullScope = JSON.stringify([devUserId, benchmarkId, ownerKind, effectiveGroupId, partitionId, revision, offset, orderKey, live.row?.pageId]);
  const [boundary, setBoundary] = useState({scope: "", freshAfter: 0});
  if (splitRead && Number.isFinite(withdrawn) && (boundary.scope !== fullScope || boundary.freshAfter !== withdrawn)) {
    setBoundary({scope: fullScope, freshAfter: withdrawn});
  }
  const unsettledFullPage = splitRead && !Number.isFinite(live.freshAfter);
  let freshAfter = withdrawn;
  if (unsettledFullPage) freshAfter = boundary.scope === fullScope ? boundary.freshAfter : 0;
  const scoreScope = { groupId: effectiveGroupId, partitionId, revision, freshAfter, filters };
  const dimensions = { ...scoreScope, offset, sort: sortKey };
  const restKey = splitRead ? [...pageKey(dimensions), {evidencePage: live.row?.pageId}] : pageKey(dimensions);
  const [unsettledAsked, setUnsettledAsked] = useState("");
  // Only a REST read shows a refused page again, so it runs whatever Zero holds and, once its group is known, whatever the list answers.
  const restEnabled = enabled && !serving && (!summaryRefused || (pageRefused && effectiveGroupId !== null)) && navigationRestored && (effectiveGroupId !== null || !groupsQuery.isPending)
    && (splitRead ? !unsettledFullPage || unsettledAsked !== fullScope : pageRefused ? Number.isFinite(live.freshAfter) : !live.page && live.fallbackReady)
    && (!(owner.groupRequired || splitRead) || effectiveGroupId !== null);
  const leaderboardSubject = liveSubject.leaderboard(benchmarkId);
  // A manual pick can arrive before Zero answers for the group Analyze opened, while its wait is still unused.
  const pickedOverOpening = navigation.groupId !== null && drawnId !== undefined;
  const readRest = useLeaderboardRestEnabled({
    key: hashKey(restKey), subject: leaderboardSubject, scope: JSON.stringify([ownerKey, openedLater]), enabled: restEnabled, hasRow: !!live.row,
    eligible: !pickedOverOpening && live.coldNoRow && !splitRead && !pageRefused && !summaryRefused && revision === null && offset === 0 && sort.length <= 1,
  });
  const restQuery = useBenchmarkQuery({
    // A group named by the link needs no summary first; without one the first group is the summary's.
    // An owner with no legacy group has no page to read until a group is saved.
    enabled: readRest,
    queryKey: restKey,
    queryFn: /** Read scores for the named comparison, order and page. */ ({ signal }) => owner.page(benchmarkId, { revision, offset, signal, groupId: effectiveGroupId, partitionId, sort, ...(filters && { filters }) }),
    ...(splitRead ? {retry: false, refetchOnMount: false, refetchOnReconnect: false, refetchOnWindowFocus: false} : {}),
    // Review finding (public selector lost focus refresh) shown invalid: the summary already
    // opted out. Changed pages still refresh it; this branch keeps the public REST focus read.
    ...(revision === null && !keepComparisonFocus ? { refetchOnWindowFocus: false } : {}),
    // No timer: REST answers while Zero shows no page, and re-reads when Zero's stored row changes.
    // A sort change keeps the prior page dimmed and aria-busy, as paging does; dropping it
    // would swap the table for "Loading leaderboard…" and unmount the header just clicked.
    placeholderData: /** Retain prior authorized scores across a change of sort or page. */ (previous, previousQuery) => {
      const previousKey = previousQuery?.queryKey ?? [];
      const previousDimensions = previousKey[ownerKey.length] as typeof dimensions | undefined;
      const previousScope = { ...previousDimensions, offset: undefined, sort: undefined };
      return !splitRead &&
        previousKey.length === restKey.length &&
        partialMatchKey(previousKey, ownerKey) &&
        hashKey([previousScope]) === hashKey([scoreScope]) &&
        !isQueryAccessRefused(previousQuery) &&
        !isQueryScopeAccessRefused(queryClient, { queryKey: pageScope })
        ? previous
        : undefined;
    },
  });
  useEffect(/** Remember the one offline read, including one already in flight. */ () => {
    let active = true;
    queueMicrotask(/** Apply the latch only while this view still owns it. */ () => {
      if (!active) return;
      if (unsettledFullPage && (restQuery.isFetching || restQuery.data !== undefined || restQuery.error)) setUnsettledAsked(fullScope);
      else if (!unsettledFullPage) setUnsettledAsked("");
    });
    return /** Discard a queued latch for the old view. */ () => {active = false;};
  }, [unsettledFullPage, restQuery.isFetching, restQuery.data, restQuery.error, fullScope]);
  useReadRefusedAgain(pageRefused && restEnabled, restQuery, live.row);
  useRestFollowsStoredRow(restKey, splitRead ? {...live, page: undefined} : live, revision, !serving && !unsettledFullPage && !pageRefused);
  const followPage = restEnabled && (revision === null ? !live.row : !!restQuery.data?.building);
  useLiveSubjects([followPage && leaderboardSubject], restKey);
  const events = useLiveEvents();
  const keepSubject = openOnResults && summaryWake && !summaryRefused && !pageRefused && !followPage && leaderboardSubject;
  useEffect(/** Keep the owner covered for the next Analyze pick while Zero checks or supplies the current page. */ () => {
    if (keepSubject) return events?.add([keepSubject], /** Stored evidence follows the row itself. */ () => undefined);
  }, [events, keepSubject]);
  // Review finding (Zero's page shows over a refused key) shown invalid: a REST answer for any page
  // of the scope lifts its refusal, and REST does not re-read a key while Zero has its page.
  // A selected subset can finish the Metrics handoff but cannot supply SE Analyze targets.
  const unnamedSplit = splitRead && effectiveGroupId === null;
  const query = summaryRefused || (unnamedSplit && !parts.complete) || parts.pending || parts.selected
    ? hiddenResult<BenchmarkLeaderboardPage>(summaryRead)
    : pageReadResult(maskRefusedQueryResult(queryClient, restKey, restQuery), splitRead ? parts.complete : live.page, freshAfter, live.updatedAt, pageRefused);
  const zeroComparison = live.row && "groupId" in live.row ? JSON.stringify([live.row.groupId, live.row.partitionId]) : undefined;
  useRememberLeaderboardSteps(rememberSteps, query, summaryRefused || pageRefused || accessFailure(query.error) || (!query.data && live.withdrawnAt > 0), zeroComparison);
  const metricsPage = query.isPending && !summaryRefused && !pageRefused ? split : undefined;
  // A stored Analyze page takes over the change signal, even when REST supplies its evidence.
  // The next fallback's first answer then brings the page itself. Later answers refresh the list.
  if (openOnResults && live.page && !summaryRefused && !pageRefused) {
    if (rest.seen) setRest({ seen: 0, changedAt: 0 });
  } else if (restQuery.dataUpdatedAt && restQuery.dataUpdatedAt !== rest.seen) {
    setRest({ seen: restQuery.dataUpdatedAt, changedAt: rest.seen ? restQuery.dataUpdatedAt : 0 });
  }
  /** Read the list again and, once it answers, the page refused beside it. */
  const retryList = async () => {
    const list = await summaryRead.refetch();
    if (list.isSuccess && pageRefused && restEnabled) await restQuery.refetch({ cancelRefetch: false });
  };
  /** Read the group list for a Refresh whose page read will not: a stored row keeps its stamp, a dataset's Refresh reads no page, and a first or failed page answer marks no change. */
  const refreshList = async () => {
    if (live.updatedAt === undefined && ownerKind !== "dataset" && rest.seen && (await restQuery.refetch({ cancelRefetch: false })).isSuccess) return;
    await summaryRead.refetch();
  };
  const settings = <div className="space-y-3">
    {groupsQuery.isPending && <p role="status">Loading comparison groups…</p>}
    {groupsQuery.isError && <p role="status">Could not load comparison groups: {groupsQuery.error.message} <button onClick={/** Retry loading the saved comparison settings. */ () => void retryList()}>Retry groups</button></p>}
    {groupSettings && <>
      {groupId !== null && !selectedGroup && <p role="status">The linked group is not available. <button onClick={/** Recover a removed or unseen group by clearing both selectors. */ () => chooseComparison(null)}>Show available groups</button></p>}
      {groupSettings.groups.length === 0 && <p role="status">No run group yet.{showEditing && " Create one from runs that have already finished to see this benchmark's statistics."}</p>}
      <div className="flex flex-wrap items-center gap-4">{groupSettings.groups.length > 0 && <label>Leaderboard group <select aria-label="Leaderboard group" value={groupId ?? groupSettings.groups[0]?.group_id} onChange={/** Select a group and reset its partition and page. */ (e) => chooseComparison(e.target.value)}>{groupSettings.groups.map(/** Render each saved group as a selector option, naming a dataset group's audience. */ (group) => <option key={group.group_id} value={group.group_id}>{group.name}{group.kind ? ` · ${group.kind === "public" ? "public" : "yours"}` : ""}</option>)}</select></label>}
        {showEditing && <>
          <button className={SECONDARY} disabled={!canEdit || groupSettings.archived || editorLoading} onClick={/** Load choices for a new group. */ () => void prepareEditor("create")}>Create group</button>
          {/* Review finding (guides should also bar archived datasets) shown invalid: only a custom
              benchmark has `archived_at`, and a dataset's group read answers `archived: false`. */}
          {onCreateModelGroup && canEdit && !groupSettings.archived && <button className={SECONDARY} disabled={editorLoading} onClick={onCreateModelGroup}>Create model group</button>}
          <button className={SECONDARY} disabled={!canEdit || !selectedGroup || selectedGroup.editable === false || editorLoading} onClick={/** Load choices for the selected group. */ () => void prepareEditor("edit", selectedGroup)}>Edit group</button>
          <button className={SECONDARY} disabled={!canEdit || groupSettings.archived || !selectedGroup || editorLoading} onClick={/** Load choices for a copy of the selected group. */ () => void prepareEditor("duplicate", selectedGroup)}>Duplicate group</button>
          {owner.remove && <button className={DANGER_SOFT} disabled={!canEdit || !selectedGroup || selectedGroup.editable === false || editorLoading || deleteBusy} onClick={/** Ask to confirm removing the selected group. */ () => setConfirmDelete(selectedGroup?.group_id)}>Delete group</button>}
        </>}
      </div>
      {showEditing && <>
        {selectedGroup && confirmDelete === selectedGroup.group_id && <p role="status">Delete this group and its stored board? <button className={DANGER} disabled={deleteBusy} onClick={/** Remove the confirmed group. */ () => void removeGroup(selectedGroup)}>Delete “{selectedGroup.name}”</button> <button className={GHOST} onClick={/** Keep the group. */ () => setConfirmDelete(undefined)}>Cancel</button></p>}
        {/* The removed watch toggle was never in an in-app guide (analyze.json's only "watch" is "swatch"), so its removal changes no guide. */}
        {editorLoading && <p role="status">Loading editor choices…</p>}
        {editorError && <p role="alert">{editorError}</p>}
        {editing && editorSettings && <LeaderboardGroupEditor key={`${editing.group_id}:${editorRevision}`} benchmarkId={benchmarkId} ownerKind={ownerKind} isAdmin={isAdmin} canEdit={canEdit} settings={editorSettings} initial={editing} onReload={/** Reload settings for the current editor session. */ () => void prepareEditor("reload", editing)} onClose={/** Close the editor and invalidate pending reloads. */ () => openEditor()} onSaved={/** Select the saved group and refresh its settings and scores. */ async (id) => {
          openEditor();
          await afterGroupWrite();
          chooseComparison(id);
        }} />}
      </>}
    </>}
    {showEditing && !owner.groupRequired && (!selectedGroup || selectedGroup.legacy) && <>

    <button className={SECONDARY} disabled={!canEdit} onClick={/** Toggle the task settings editor. */ () => setSettingsOpen(!settingsOpen)} aria-expanded={settingsOpen}>Leaderboard settings</button>
    {settingsOpen && <LeaderboardSettingsPanel benchmarkId={benchmarkId} devUserId={devUserId} canEdit={canEdit} onClose={/** Dismiss the editor without saving. */ () => setSettingsOpen(false)} onSaved={/** Discard stale reads and refresh the current leaderboard after saving. */ async () => {
      await queryClient.cancelQueries({ queryKey: ownerKey });
      setRevision(null); setOffset(0); setSettingsOpen(false);
      await queryClient.invalidateQueries({ queryKey: ownerKey });
      await queryClient.invalidateQueries({ queryKey: qaEvidenceChoicesKey(devUserId, benchmarkId) });
      await queryClient.invalidateQueries({ queryKey: analyzeBoardKey(devUserId, benchmarkId) });
    }} />}
    </>}
  </div>;
  return { settings, query, filters, metricsPage, readRest, selectedRows: parts.selected, covered: parts.covered, metricsGroupId: metricsPage ? splitGroupId : null, groupsQuery, groupNamed: navigation.groupId !== null, retry: summaryRefused ? retryList : query.refetch, refreshList, summaryRefused, pageRefused, live: {...live, freshAfter: withdrawn}, changedAt, selectedGroup, groupId, partitionId, effectiveGroupId, chooseComparison, revision, setRevision, offset, setOffset, navigationRestored };
}

/** Partition choice, coverage and exclusion counts for the selected comparison. */
export function ComparisonScope({ data, partitionId, effectiveGroupId, chooseComparison }: {
  data: BenchmarkLeaderboardPage;
  partitionId: string | null;
  effectiveGroupId: string | null;
  chooseComparison: (id: string | null, partition?: string | null) => void;
}) {
  return <>
      {data.partitions.length > 1 && <label>Comparison partition <select aria-label="Comparison partition" value={partitionId ?? data.partition_id ?? ""} onChange={/** Select a partition and reset its page. */ (e) => chooseComparison(effectiveGroupId, e.target.value)}>{data.partitions.map(/** Render each independent comparison partition. */ (part) => <option key={part.partition_id} value={part.partition_id}>{part.label} · {part.covered_tasks}/{part.task_count} tasks · {part.run_group_ids.length} runs</option>)}</select></label>}
      {data.partitions.length === 1 && <p className="text-sm text-muted">Tasks: {data.partitions[0].covered_tasks}/{data.partitions[0].task_count}{data.partitions[0].run_group_ids.length > 0 && ` · Contributing runs: ${data.partitions[0].run_group_ids.length}`}</p>}
      {Object.entries(data.exclusions).some(/** Show exclusions only when some evidence was excluded. */ ([, count]) => count > 0) && <details><summary>Evidence exclusions</summary>{Object.entries(data.exclusions).map(/** Render each evidence exclusion count. */ ([reason, count]) => <p key={reason}>{reason}: {count}</p>)}</details>}
  </>;
}
