"use client";

import { useCallback, useContext, useEffect, useMemo, useState, useSyncExternalStore, type ReactNode } from "react";
import { CustomBenchmarkEditReset } from "@/lib/custom-benchmark-edit-reset";
import { hashKey, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { accessFailure, useBenchmarkQuery } from "@/lib/benchmark-query";
import { TeamFacetBar, mergeWorkflows, workflowGrouping } from "@/components/team-analytics/team-facet-bar";
import { comparisonCompetitor } from "@/components/team-analytics/workflow-table";
import { useClearWorkflowScope, useLeaderboardStepFilters, useRememberLeaderboardSteps, useWorkflowScope } from "@/lib/workflow-scope-url";
import { useLeaderboardGrouping, type LeaderboardGroupingMode } from "@/lib/leaderboard-grouping";
import { useLeaderboardSort } from "@/lib/leaderboard-sort";
import { groupChangedAt, pageReadResult, shareLeaderboardPage, useLeaderboardRestEnabled, useReadRefusedAgain, useRefreshComparisonMetadata, useRestFollowsStoredRow, useZeroLeaderboardPage } from "@/lib/zero-leaderboard-page";
import { type GroupOwnerKind } from "@/data/leaderboard-group-owners";
import { effortLabel } from "@/lib/effort-label";
import { analyzeBoardKey, boardSourceKey } from "@/data/analyze-board";
import { BUILDING_PAGE, type BenchmarkLeaderboardPage } from "@/data/custom-benchmark-leaderboard";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { useMarkContent } from "@/lib/page-reads";
import { useQueryScopeAccessRefused } from "@/lib/zero-revocation-gate";
import { duplicateGroupName, fetchModelGroupDefault, fetchModelGroupPage, fetchModelGroupSettings, fetchModelGroupSummary, modelGroupAudienceSchema, modelGroupKey, modelGroupScopes, type ModelGroupAudience, type ModelGroupSummary } from "@/data/leaderboard-model-groups";
import { qaEvidenceChoicesKey } from "@/data/task-qa-client";
import { BenchmarkFreshness } from "./benchmark-freshness";
import { ScoresStatus } from "./scores-status";
import { LeaderboardTable } from "./leaderboard-table";
import { ModelGroupEditor, newModelGroup } from "./leaderboard-model-group-editor";
import { ModelGroupManager } from "./leaderboard-model-group-manager";
import { RowRoundProgress, incompleteRowRounds } from "./round-completion";

const AUDIENCE_EVENT = "ge-leaderboard-model-audience";

/** Follow only this mode's audience URL and history entries. */
function subscribeAudience(listener: () => void) {
  window.addEventListener("popstate", listener); window.addEventListener(AUDIENCE_EVENT, listener);
  return /** Detach the audience listeners. */ () => { window.removeEventListener("popstate", listener); window.removeEventListener(AUDIENCE_EVENT, listener); };
}

/** Read the audience the URL names, or null when the opening view chooses it. */
function readAudience(): ModelGroupAudience | null {
  const value = new URLSearchParams(window.location.search).get("leaderboard_models_audience");
  return modelGroupAudienceSchema.safeParse(value).data ?? null;
}

/** Leave the audience to the opening view before client navigation is available. */
function serverAudience(): ModelGroupAudience | null { return null; }

/** Treat unavailable saved tasks as an access boundary only inside Model groups. */
function modelGroupAccessFailure(error: unknown): boolean {
  return accessFailure(error) || (!!error && typeof error === "object" && "status" in error && Number(error.status) === 409);
}

/** Segmented-control button; the pressed state reads from aria-pressed. */
const SEGMENT = "rounded-[calc(var(--radius)-3px)] px-3 py-1 text-xs font-semibold text-muted transition-colors hover:text-text focus-visible:outline-2 focus-visible:outline-accent aria-pressed:bg-accent aria-pressed:text-accent-fg";

/** `canConvert` is true on a published benchmark, whose model-group rounds may become campaigns. */
type Props = { benchmarkId: string; devUserId: string; ownerKind?: GroupOwnerKind; canEdit?: boolean; canLaunch?: boolean; canConvert?: boolean; isAdmin?: boolean; keepComparisonFocus?: boolean };

/** Read a setup even before its first saved group has a page for Zero to deliver. */
export function useModelGroupSummary(ownerKind: GroupOwnerKind, benchmarkId: string, devUserId: string, audience: ModelGroupAudience, enabled: boolean, keepComparisonFocus: boolean) {
  const queryKey = modelGroupScopes.summary(modelGroupKey(ownerKind, devUserId, benchmarkId, audience));
  const subjects = modelGroupSubjects(ownerKind, benchmarkId, devUserId, audience);
  useLiveSubjects(enabled ? subjects : [], queryKey);
  // The first read waits for a stream that hears the subject, so its ready asks for no second read (ADR-0049).
  const readNow = useLeaderboardRestEnabled({ key: hashKey(queryKey), subject: subjects[0], scope: hashKey(queryKey), enabled, eligible: true, hasRow: false });
  return useBenchmarkQuery({
    queryKey, enabled: readNow,
    queryFn: /** Read the saved groups and their current optimistic token. */ ({ signal }) => fetchModelGroupSummary(ownerKind, benchmarkId, audience, signal),
    // Review finding (public Model readers lost refresh) shown invalid: the public and
    // operator fallback preserves their focus read without broadening the private audience.
    ...(keepComparisonFocus ? {} : { refetchOnWindowFocus: false }),
  });
}

// Review finding (missing subject docstring) shown invalid:
// the docstring below explains which identifier each audience uses.
/** Public dataset definitions use the owner alone; other scopes name this viewer. */
export function modelDefinitionSubject(ownerKind: GroupOwnerKind, benchmarkId: string, devUserId: string, audience: ModelGroupAudience) {
  return liveSubject.comparisonDefinition(benchmarkId, ownerKind === "dataset" && audience === "public" ? undefined : devUserId);
}

/** What a setup's group list waits on; a custom benchmark's first names it for every reader, not only its owner and shares. */
function modelGroupSubjects(ownerKind: GroupOwnerKind, benchmarkId: string, devUserId: string, audience: ModelGroupAudience) {
  const definition = modelDefinitionSubject(ownerKind, benchmarkId, devUserId, audience);
  return ownerKind === "dataset" ? [definition] : [liveSubject.benchmarkGroups(benchmarkId), definition];
}

/** The read naming a leaderboard's opening audience and each audience's saved setup. */
function openingQuery(ownerKind: GroupOwnerKind, benchmarkId: string, devUserId: string) {
  return {
    queryKey: ["leaderboard-model-groups-opening", ownerKind, benchmarkId, devUserId],
    queryFn: /** Ask which audience holds a saved group. */ ({ signal }: { signal: AbortSignal }) => fetchModelGroupDefault(ownerKind, benchmarkId, signal),
    retry: false,
  };
}

/** Decide once per owner and viewer which audience's saved groups the leaderboard opens on; a later save never moves an open view. */
function useOpeningAudience({ benchmarkId, devUserId, ownerKind = "custom" }: Props, needed: boolean) {
  const scope = JSON.stringify([ownerKind, benchmarkId, devUserId]);
  const [opening, setOpening] = useState<{ scope: string; audience: ModelGroupAudience | null; identity: string | null }>();
  const decided = opening?.scope === scope;
  const query = useQuery({ ...openingQuery(ownerKind, benchmarkId, devUserId), enabled: needed && !decided, refetchOnMount: "always" });
  if (!decided && query.isFetchedAfterMount && !query.isFetching) {
    const audience = query.isSuccess ? query.data.audience : null;
    setOpening({ scope, audience, identity: query.isSuccess ? JSON.stringify([audience, audience ? query.data.settings_ids[audience] ?? null : null]) : null });
  }
  return decided ? opening : undefined;
}

/** Only an admin changes a dataset's public setup; every other setup follows its owner's access. */
function mayChangeAudience(ownerKind: GroupOwnerKind, audience: ModelGroupAudience, isAdmin = false) {
  return ownerKind !== "dataset" || audience !== "public" || isAdmin;
}

/** Reset a setup's saved choices, cancelling a read in flight, so the next draft takes a later one. */
function forgetChoices(queryClient: QueryClient, ownerKey: readonly unknown[]) {
  void queryClient.resetQueries({ queryKey: modelGroupScopes.settings(ownerKey), exact: true });
}

/** Use a remembered choice for the same opening setup, otherwise follow the setup's opening view. */
export function useGroupingChoice(props: Props) {
  const queryClient = useQueryClient();
  const urlAudience = useSyncExternalStore(subscribeAudience, readAudience, serverAudience);
  // With no owner there is no setup to ask about (Task QA outside a benchmark).
  const opening = useOpeningAudience(props, Boolean(props.benchmarkId));
  const { grouping, chooseGrouping: storeChoice } = useLeaderboardGrouping(props.devUserId, props.ownerKind ?? "custom", props.benchmarkId, opening?.identity);
  // When a Standard bar asked for a new model group, until the model panel takes the request.
  const [createRequest, setCreateRequest] = useState<number>();
  const chooseGrouping = useCallback(/** Keep a switch made during the opening read and bind it when the answer arrives. */ (value: LeaderboardGroupingMode) => {
    setCreateRequest(undefined);
    storeChoice(value, opening ? opening.identity ?? undefined : null);
  }, [storeChoice, opening]);
  const choice = grouping && (grouping.opening === null || !props.benchmarkId || (opening && (opening.identity === null || grouping.opening === opening.identity))) ? grouping.mode : null;
  const models = choice ? choice === "models" : opening === undefined ? (props.benchmarkId ? undefined : false) : opening.audience !== null;
  const waiting = models === undefined || (models && props.ownerKind === "dataset" && !urlAudience && opening === undefined);
  const audience = urlAudience ?? opening?.audience ?? "custom";
  const takeCreateRequest = useCallback(/** Drop a request the model panel now holds. */ () => setCreateRequest(undefined), []);
  /** Switch to Model groups and ask its panel for a new group, decided only by reads asked for after this click. */
  const startModelGroup = () => {
    for (const each of modelGroupAudienceSchema.options) {
      const ownerKey = modelGroupKey(props.ownerKind ?? "custom", props.devUserId, props.benchmarkId, each);
      void queryClient.resetQueries({ queryKey: modelGroupScopes.summary(ownerKey), exact: true });
      forgetChoices(queryClient, ownerKey);
    }
    chooseGrouping("models"); setCreateRequest(Date.now());
  };
  // An audience still being read counts as Public for the offer, so only a dataset's non-admin waits for it.
  const asked = urlAudience ?? (opening ? audience : "public");
  // Offered without reading the setup summary: the panel opens no draft if the setup turns out not writable.
  const createModelGroup = mayChangeAudience(props.ownerKind ?? "custom", asked, props.isAdmin) ? startModelGroup : undefined;
  return { models, waiting, opening: opening?.audience ?? "custom", audience, chooseGrouping, createModelGroup, createRequest, takeCreateRequest };
}

/** The Standard and Model groups switch, shared by Leaderboard and Analyze through the viewer's remembered choice. */
export function GroupingControl({ models, chooseGrouping }: Pick<ReturnType<typeof useGroupingChoice>, "models" | "chooseGrouping">) {
  return <div role="group" aria-label="Leaderboard grouping" className="flex items-center gap-3 px-4 pt-3 text-sm text-muted">
    <span>Grouping:</span>
    <div className="inline-flex rounded-[var(--radius)] border border-border bg-panel p-0.5">
      <button type="button" aria-pressed={models === false} className={SEGMENT} onClick={/** Return to the unchanged Standard leaderboard. */ () => chooseGrouping("standard")}>Standard</button>
      <button type="button" aria-pressed={models === true} className={SEGMENT} onClick={/** Open the separately saved model leaderboard. */ () => chooseGrouping("models")}>Model groups</button>
    </div>
  </div>;
}

const NO_GROUPS = <p>No model groups yet. Create a group to compare its completed rounds and task coverage.</p>;

/** Keep the original leaderboard mounted only in Standard mode, with independent model settings and sort. */
export function LeaderboardGrouping({ standard, ...props }: Props & { standard: ReactNode | ((onCreateModelGroup?: () => void) => ReactNode) }) {
  useClearWorkflowScope(props.devUserId);
  const choice = useGroupingChoice(props);
  return <div className="space-y-3">
    <GroupingControl models={choice.models} chooseGrouping={choice.chooseGrouping} />
    {choice.waiting ? <p role="status" className="px-4 text-sm text-muted">Loading leaderboard…</p> : choice.models ? <ModelGroupsLeaderboard {...props} openingAudience={choice.opening} createRequest={choice.createRequest} onCreateTaken={choice.takeCreateRequest} /> : typeof standard === "function" ? standard(choice.createModelGroup) : standard}
  </div>;
}

/** Read and edit all dedicated model groups against one shared task selection. */
export function ModelGroupsLeaderboard({ benchmarkId, devUserId, ownerKind = "custom", canEdit = true, canLaunch = canEdit, canConvert = false, isAdmin = false, openingAudience = "custom", keepComparisonFocus = false, createRequest, onCreateTaken }: Props & { openingAudience?: ModelGroupAudience } & CreateRequest) {
  const queryClient = useQueryClient();
  const audience = useSyncExternalStore(subscribeAudience, readAudience, serverAudience) ?? openingAudience;
  const { sort, setSort } = useLeaderboardSort("leaderboard_models_sort");
  const scope = useWorkflowScope();
  const { groupBy } = scope;
  // Memoized, so the React compiler can keep the snapshot callback below memoized.
  const ownerKey = useMemo(/** The owner's key prefix. */ () => modelGroupKey(ownerKind, devUserId, benchmarkId, audience), [ownerKind, devUserId, benchmarkId, audience]);
  const openingSetups = useQuery({ ...openingQuery(ownerKind, benchmarkId, devUserId), refetchOnMount: false, refetchOnWindowFocus: false });
  const summaryQuery = useModelGroupSummary(ownerKind, benchmarkId, devUserId, audience, true, keepComparisonFocus);
  // The setup's stored page through Zero, as Standard's group pages are read; REST answers until it is shown.
  // The summary names a first save the opening read predates; undefined is not known yet, null is no setup.
  const settingsId = summaryQuery.data ? summaryQuery.data.settings_id ?? null
    : openingSetups.data ? openingSetups.data.settings_ids[audience] ?? null : undefined;
  // A setup holding no groups has no page to read, and keeps no stored row until another editor adds one.
  const noPage = settingsId === null || summaryQuery.data?.groups.length === 0;
  const [filters, rememberSteps] = useLeaderboardStepFilters(scope.filters, JSON.stringify([ownerKey, settingsId]));
  const [position, setPosition] = useState({ key: "", offset: 0 });
  const selection = JSON.stringify([ownerKey, settingsId, sort, filters]);
  if (position.offset !== 0 && position.key !== selection) setPosition({ key: selection, offset: 0 });
  const offset = position.key === selection ? position.offset : 0;
  const live = useZeroLeaderboardPage({ settingsId: settingsId ?? "", owner: ownerKind === "dataset" ? "dataset" : "benchmark", offset, sort, filters }, !!settingsId);
  const sortKey = sort.join(","), freshAfter = live.freshAfter;
  const summaryScope = modelGroupScopes.summary(ownerKey);
  const pagesScope = useMemo(/** Keep the dedicated page scope stable for its cache reads. */ () => modelGroupScopes.page(ownerKey), [ownerKey]);
  const summaryRefused = useQueryScopeAccessRefused(summaryScope), pageRefused = useQueryScopeAccessRefused(pagesScope);
  const restKey = useMemo(/** Keep the page's key stable while its first read waits. */ () =>
    [...pagesScope, { offset, sort: sortKey, freshAfter, ...(filters && { filters }) }], [pagesScope, offset, sortKey, freshAfter, filters]);
  // Only a REST read shows a refused page again, so it runs whatever Zero holds and whatever the setup answers.
  const restEnabled = !!settingsId && !noPage && (pageRefused ? Number.isFinite(freshAfter) : !summaryRefused && !live.page && live.fallbackReady);
  const ownerScope = JSON.stringify(ownerKey), leaderboardSubject = liveSubject.leaderboard(benchmarkId);
  const pageScope = useMemo(/** Identify the page while its evidence query subscribes. */ () => hashKey(restKey), [restKey]);
  const readRest = useLeaderboardRestEnabled({
    key: pageScope, subject: leaderboardSubject, scope: ownerScope, selection: settingsId ?? null, enabled: restEnabled, hasRow: !!live.row,
    eligible: live.coldNoRow && !pageRefused && !summaryRefused && !summaryQuery.data?.unavailable
      && !modelGroupAccessFailure(summaryQuery.error ?? summaryQuery.failureReason) && offset === 0 && sort.length <= 1,
  });
  const restQuery = useBenchmarkQuery({
    queryKey: restKey,
    // Review (#1382, a pre-save Zero row kept after a save): the save's definition mark deletes the page's
    // stored keys in its own commit (`mark_boards`). Zero drops the row once that delete replicates, and then
    // this REST read answers live, as Standard's does.
    // A disabled Zero read reports `fallbackReady`, so the setup is checked first: with none there is no page to read.
    enabled: readRest,
    ...(keepComparisonFocus ? {} : { refetchOnWindowFocus: false }),
    // No timer: REST answers while Zero shows no page, and re-reads when Zero's stored row changes.
    queryFn: /** Aggregate matching runs for every configured model group. */ ({ signal }) => fetchModelGroupPage(ownerKind, benchmarkId, audience, offset, sort, signal, undefined, filters),
    structuralSharing: shareLeaderboardPage,
  });
  useRestFollowsStoredRow(restKey, live, null, !pageRefused);
  useLiveSubjects([restEnabled && !live.row && leaderboardSubject], restKey);
  const query = pageReadResult(restQuery, live.page, live.freshAfter, live.updatedAt, pageRefused);
  // Another editor's save reaches the panel as Standard's group bar re-reads its summary: on each change of the shown page.
  // A first answer for this owner is the page itself arriving, not a change to it (leaderboard-group-bar.tsx);
  // a refused answer counts, since a hidden saved task reaches the panel as a 409 once Zero drops the row.
  const shownAt = groupChangedAt(live.updatedAt, Math.max(restQuery.dataUpdatedAt, restQuery.errorUpdatedAt)), shownOwner = JSON.stringify(ownerKey);
  // The stored row taking over from REST's answer shows the same page, unless it was computed after the setup was read.
  const stored = live.updatedAt !== undefined;
  const [shown, setShown] = useState({ owner: "", seen: 0, changedAt: 0, stored: false });
  if (shownAt && (shown.owner !== shownOwner || shownAt !== shown.seen)) {
    const sameOwner = shown.owner === shownOwner, takenOver = stored && !shown.stored && live.updatedAt! <= (summaryQuery.dataUpdatedAt || Infinity);
    const firstRow = (!sameOwner || !shown.seen) && noPage && stored;
    const changed = firstRow || !!(sameOwner && shown.seen && !takenOver);
    setShown({ owner: shownOwner, seen: shownAt, stored, changedAt: changed ? shownAt : 0 });
  }
  const changedAt = shown.owner === shownOwner ? shown.changedAt : 0;
  useRefreshComparisonMetadata(changedAt, summaryScope, modelGroupScopes.settings(ownerKey));
  const summary = summaryRefused ? undefined : summaryQuery.data;
  const scopeUnavailable = summaryRefused || pageRefused || !!summary?.unavailable || modelGroupAccessFailure(summaryQuery.error ?? summaryQuery.failureReason) || modelGroupAccessFailure(query.error ?? query.failureReason);
  useClearWorkflowScope(devUserId, { refused: scopeUnavailable, removedAt: live.withdrawnAt, hasReplacement: !!query.data });
  useRememberLeaderboardSteps(rememberSteps, query, scopeUnavailable || (!query.data && live.withdrawnAt > 0));
  const page = query.data;
  const workflows = mergeWorkflows(page?.workflows, summary?.workflows);
  const groupingField = workflowGrouping(workflows, groupBy).value;
  const emptyGroups = filters ? <p>No rows match these filters.</p> : NO_GROUPS;
  const step = filters?.step && workflows?.steps.includes(filters.step) ? filters.step : undefined;
  // An empty setup is on screen once the summary confirms it (the opening answer may predate a first save), whatever the scope:
  // `noPage` is the first branch of the render below. An unavailable scope hides the table, so a cached or stored page marks
  // nothing until the scope is available again.
  useMarkContent((!scopeUnavailable && query.data !== undefined && !query.data.building) || (noPage && summaryQuery.data !== undefined));
  useEffect(/** Cancel and clear every dedicated page once when this owner's task scope becomes unavailable. */ () => {
    if (!scopeUnavailable) return;
    const pages = { queryKey: modelGroupScopes.page(JSON.parse(ownerScope)) };
    const snapshots = queryClient.getQueryCache().findAll(pages).map(/** Retain a denied response while cancellation restores the previous fetch state. */ (cached) => ({ cached, error: cached.state.error ?? cached.state.fetchFailureReason }));
    void queryClient.cancelQueries(pages);
    for (const { cached, error } of snapshots) cached.setState({ data: undefined, dataUpdatedAt: 0, ...(modelGroupAccessFailure(error) ? { error, status: "error" as const } : {}) });
  }, [queryClient, ownerScope, scopeUnavailable]);
  // After the effect above, which cancels the page reads already running.
  // Review finding (a disabled summary is read) shown invalid: this summary is always enabled;
  // Analyze, which disables its own, never calls this hook.
  useReadRefusedAgain(summaryRefused, summaryQuery, live.row);
  useReadRefusedAgain(pageRefused && restEnabled, restQuery, live.row);
  /** Read the setup again and, once it answers, the page refused beside it. */
  const retrySummary = async () => {
    const setup = await summaryQuery.refetch();
    if (setup.isSuccess && pageRefused && restEnabled) await restQuery.refetch({ cancelRefetch: false });
  };
  return <section aria-label="Model group leaderboard" className="space-y-4 p-4">
    {summaryQuery.isPending && <p role="status" className="text-sm text-muted">Loading model group settings…</p>}
    {summaryQuery.isError && <p role="alert" className="flex flex-wrap items-center gap-3 rounded-lg border border-err/40 bg-err-dim px-3 py-2 text-sm text-text">Could not load model group settings: {summaryQuery.error.message} <button type="button" className="rounded-[var(--radius)] border border-border bg-elev px-3 py-1 text-xs font-semibold hover:border-accent focus-visible:outline-2 focus-visible:outline-accent" onClick={/** Retry reading the setup. */ () => void retrySummary()}>Retry model group settings</button></p>}
    <ModelGroupControls benchmarkId={benchmarkId} devUserId={devUserId} ownerKind={ownerKind} audience={audience} canEdit={canEdit} isAdmin={isAdmin}
      keepComparisonFocus={keepComparisonFocus} summary={summary} scopeUnavailable={scopeUnavailable} refetchSummary={summaryQuery.refetch}
      pageScope={pageScope} page={query.data} storedAt={live.updatedAt} createRequest={createRequest} onCreateTaken={onCreateTaken} />
    {!scopeUnavailable && <TeamFacetBar scope={{ ...scope, filters }} workflows={workflows} rows={page ? [...page.items, ...page.incomplete].map(comparisonCompetitor) : []} />}
    {noPage ? NO_GROUPS : settingsId === undefined && summaryQuery.isError ? null : query.isPending ? <p role="status">Loading model group leaderboard…</p> : query.isError && (!query.data || accessFailure(query.error) || scopeUnavailable) ? <p role="alert">Could not load model group leaderboard: {query.error.message} <button onClick={/** Retry the aggregate read. */ () => void (summaryRefused ? retrySummary() : query.refetch())}>Retry model group leaderboard</button></p> : !scopeUnavailable && query.data?.building ? <p role="status">{BUILDING_PAGE}</p> : !scopeUnavailable && query.data && <>
      <BenchmarkFreshness query={query} alsoRefresh={/** A stored row keeps its stamp, so the page read asks for no setup. */ () => { if (live.updatedAt !== undefined) void summaryQuery.refetch(); }} />
      <ScoresStatus updating={query.data.scores_updating ?? false} stale={query.data.scores_stale ?? false} />
      {query.data.items.length ? <LeaderboardTable key={`${devUserId}:${audience}`} rows={query.data.items} benchmarkId={benchmarkId} ownerKind={ownerKind} modelGroups audience={audience} offset={offset} sort={sort} setSort={setSort}
        filters={filters} groupBy={groupingField} step={step} /> : emptyGroups}
      {/* Review 1444: `items` holds every group, zero-round ones included, because
          `model_group_page` pages `ranked + incomplete`; so the panel reads `items` alone. */}
      {/* Keyed by audience, so a held round never carries over to the other one. */}
      <RowRoundProgress
        key={audience}
        rounds={incompleteRowRounds(query.data.items, /** Name the group's next round for completion. */ (row, roundNumber) => ({ kind: "modelGroup", ownerKind, ownerId: benchmarkId, audience, modelGroupId: row.model_group_id, roundNumber }), /** Head the panel with the group's name. */ (row) => row.model_group_name)}
        runsHref={/** Link a launched completion to its run group. */ (groupId) => ownerKind === "dataset" ? `/benchmarks/${benchmarkId}?view=runs&group=${groupId}` : `/benchmarks/custom/${benchmarkId}?view=runs&group=${groupId}`}
        canLaunch={ownerKind === "dataset" || canLaunch}
        convertible={canConvert}
      />
      {(query.data.total > query.data.limit || offset > 0) && <nav aria-label="Model group leaderboard pages"><button disabled={!offset} onClick={/** Load the preceding dedicated page. */ () => setPosition({ key: selection, offset: Math.max(0, offset - query.data!.limit) })}>Previous</button>{" "}{offset + 1}–{Math.min(offset + query.data.limit, query.data.total)} of {query.data.total}{" "}<button disabled={offset + query.data.limit >= query.data.total} onClick={/** Load the following dedicated page. */ () => setPosition({ key: selection, offset: offset + query.data!.limit })}>Next</button></nav>}
    </>}
  </section>;
}

/** A Standard bar's pending request for a new model group: when it was clicked, and how to take it. */
type CreateRequest = { createRequest?: number; onCreateTaken?: () => void };

type ControlProps = Pick<Props, "benchmarkId" | "devUserId" | "canEdit" | "isAdmin" | "keepComparisonFocus"> & CreateRequest & {
  ownerKind: GroupOwnerKind; audience: ModelGroupAudience; summary?: ModelGroupSummary;
  scopeUnavailable: boolean; refetchSummary: () => Promise<unknown>;
  pageScope: string; page?: BenchmarkLeaderboardPage; storedAt?: number;
};

/** Manage the selected setup independently of the scores each tab can currently show. */
export function ModelGroupControls({ benchmarkId, devUserId, ownerKind, audience, canEdit = true, isAdmin, keepComparisonFocus,
  summary, scopeUnavailable, refetchSummary, pageScope, page, storedAt, createRequest, onCreateTaken }: ControlProps) {
  const queryClient = useQueryClient();
  const ownerKey = modelGroupKey(ownerKind, devUserId, benchmarkId, audience);
  const ownerScope = JSON.stringify(ownerKey);
  const settingsKey = modelGroupScopes.settings(ownerKey);
  const [editing, setEditing] = useState<{ groupId?: string; copyId?: string; create?: boolean; key: number; since: number; scope: string }>();
  const editReset = useContext(CustomBenchmarkEditReset);
  const editorScope = JSON.stringify([ownerScope, editReset]);
  if (editing && editing.scope !== editorScope) setEditing(undefined);
  // The request this panel mounted with, held until there is a summary. The click reset it (STA-1233), so
  // the one seen says whether the setup may change now.
  // Review findings (a failed read holds it; a mounted panel misses a later one) shown invalid: Retry here
  // opens what was asked, leaving Model groups drops it, and the bar that asks shows only without this panel.
  const [requested, setRequested] = useState(createRequest);
  useEffect(/** Take the request once, so a later mount opens no draft. */ () => { if (createRequest !== undefined) onCreateTaken?.(); }, [createRequest, onCreateTaken]);
  // Only the editor pays for its choices, and it opens on an answer newer than the click;
  // swapping one open draft for another keeps `since`, as no new read follows that click.
  const settingsQuery = useBenchmarkQuery({
    queryKey: settingsKey,
    queryFn: /** Read saved exact choices and the current optimistic token. */ ({ signal }) => fetchModelGroupSettings(ownerKind, benchmarkId, audience, signal),
    enabled: !!editing, staleTime: 0,
    ...(keepComparisonFocus ? {} : { refetchOnWindowFocus: false }),
  });
  // Review finding (editor should adopt the latest save token) shown invalid: this
  // refreshes choices; advancing the draft's token would let it overwrite newer work.
  useLiveSubjects(editing ? modelGroupSubjects(ownerKind, benchmarkId, devUserId, audience) : [], settingsKey);
  const choices = editing && settingsQuery.dataUpdatedAt >= editing.since ? settingsQuery.data : undefined;
  // As Standard's editor does, a draft takes a saved group from the read carrying the save token, so saving cannot undo a newer save.
  const savedGroup = editing?.groupId ? choices?.groups.find(/** Resolve the selected group in the fresh read. */ (group) => group.group_id === editing.groupId) : undefined;
  const missingGroup = !!editing?.groupId && !!choices && !savedGroup;
  const draftGroup = savedGroup && editing?.copyId ? { ...savedGroup, group_id: editing.copyId, name: duplicateGroupName(savedGroup.name, choices!.groups) } : savedGroup;
  useEffect(/** A group the fresh read lacks is gone from the panel's list too. */ () => { if (missingGroup) void refetchSummary(); }, [missingGroup, refetchSummary]);
  const evidenceSnapshot = useCallback(/** Include successful reads even when only an unsaved preview's trial visibility changed. */ () => JSON.stringify([pageScope, queryClient.getQueryCache().get(pageScope)?.state.dataUpdateCount ?? 0]), [pageScope, queryClient]);
  const evidenceGeneration = useSyncExternalStore(
    useCallback(/** Observe successful page writes without adding a refresh or polling loop. */ (listener: () => void) => queryClient.getQueryCache().subscribe(listener), [queryClient]),
    evidenceSnapshot, evidenceSnapshot,
  );
  // The rules list names each group's effort as its row does, the level its runs ran at rather than the request.
  const shownEfforts = useMemo(() => new Map((page?.items ?? []).flatMap((row) => ("model_group_id" in row ? [[String(row.model_group_id), effortLabel(row.configuration)] as const] : []))), [page]);
  const accessScope = JSON.stringify([ownerScope, canEdit, summary?.editable, summary?.archived, summary?.task_count, settingsQuery.data?.tasks.map(/** Track access to each visible task family and version. */ (task) => [task.task_id, ...task.versions]).sort()]);
  const [access, setAccess] = useState({ scope: accessScope, unavailable: scopeUnavailable, generation: 0 });
  if (access.scope !== accessScope || access.unavailable !== scopeUnavailable) setAccess({ scope: accessScope, unavailable: scopeUnavailable, generation: access.generation + 1 });
  const writable = canEdit && summary?.editable && !summary.archived && summary.task_count > 0 && mayChangeAudience(ownerKind, audience, isAdmin);
  if (requested !== undefined && summary) {
    setRequested(undefined);
    // Dated at the click, so the draft waits for choices read since then.
    if (writable) setEditing({ create: true, key: requested, since: requested, scope: editorScope });
  }

  /** Open a draft, or replace the open one, which keeps the choices already read. */
  function openDraft(draft: { groupId?: string; copyId?: string; create?: boolean }) {
    // A closed draft's read may still be running, and would answer this one.
    if (!editing) forgetChoices(queryClient, ownerKey);
    const now = Date.now();
    setEditing({ ...draft, key: now, since: editing?.since ?? now, scope: editorScope });
  }

  /** Refresh the saved groups, their existing board and the Task QA choices that use them. */
  async function refresh() {
    await queryClient.invalidateQueries({ queryKey: ownerKey });
    if (summary?.settings_id) {
      const board = boardSourceKey({ kind: ownerKind, id: benchmarkId, settingsId: summary.settings_id });
      await queryClient.invalidateQueries({ queryKey: [...analyzeBoardKey(devUserId, benchmarkId), ...board] });
    }
    if (ownerKind === "custom") await queryClient.invalidateQueries({ queryKey: qaEvidenceChoicesKey(devUserId, benchmarkId) });
  }

  /** Discard the open draft; the panel toggle stays disabled until this runs. */
  function closeEditor() {
    setEditing(undefined);
  }

  /** Replace a draft only after reloading the current token and allowed-value choices. */
  async function reloadEditor() {
    const response = await settingsQuery.refetch();
    if (response.data) setEditing(/** Apply the choices only to the draft that requested them. */ (current) =>
      current && current === editing ? { ...current, key: Date.now(), since: response.dataUpdatedAt } : current);
  }

  /** Change audience without modifying Standard navigation or model-group sort. */
  function chooseAudience(value: ModelGroupAudience) {
    const url = new URL(window.location.href);
    url.searchParams.set("leaderboard_models_audience", value);
    window.history.pushState(window.history.state, "", url); window.dispatchEvent(new Event(AUDIENCE_EVENT)); setEditing(undefined); setRequested(undefined);
  }

  return <>
    {ownerKind === "dataset" && <label className="flex items-center gap-2 text-sm text-muted">Model group audience <select aria-label="Model group audience" className="input text-text" value={audience} onChange={/** Select public or personal dedicated settings. */ (event) => chooseAudience(event.target.value as ModelGroupAudience)}><option value="custom">Yours</option><option value="public">Public</option></select></label>}
    {summary && <>
      {summary.unavailable && <p role="alert" className="rounded-lg border border-warn/40 bg-warn-dim px-3 py-2 text-sm text-text">The saved task selection includes unavailable tasks. Edit shared tasks to choose visible replacements.</p>}
      {summary.task_count === 0 && <p role="status" className="rounded-lg border border-warn/40 bg-warn-dim px-3 py-2 text-sm text-text">No visible task families are available. Restore task source access before saving this setup.</p>}
      <ModelGroupManager key={audience} settings={summary} writable={!!writable} editorOpen={!!editing} shown={shownEfforts}
        onCreate={/** Open a new exact model tuple draft once its choices arrive. */ () => openDraft({ create: true })}
        onEditTasks={/** Edit membership shared by every model group. */ () => openDraft({})}
        onEditGroup={/** Edit this saved group using the current setup token. */ (group) => openDraft({ groupId: group.group_id })}
        onDuplicate={/** Copy the exact saved rules with a new independent identity. */ (group) => openDraft({ groupId: group.group_id, copyId: crypto.randomUUID() })}>
        {editing && settingsQuery.isError && <p role="alert">Could not load model group choices: {settingsQuery.error.message} <button type="button" onClick={/** Retry the editor's choices. */ () => void settingsQuery.refetch()}>Retry model group choices</button> {!choices && <button type="button" onClick={closeEditor}>Close editor</button>}</p>}
        {editing && !choices && !settingsQuery.isError && <p role="status" className="text-sm text-muted">Loading model group choices… <button type="button" onClick={closeEditor}>Close editor</button></p>}
        {editing && choices && <ModelGroupEditor key={`${audience}:${editing.key}`} settings={choices} accessGeneration={access.generation} evidenceGeneration={JSON.stringify([evidenceGeneration, storedAt ?? 0])} canEdit={!!writable && choices.editable} initialGroup={draftGroup ?? (editing.create ? newModelGroup(choices) : undefined)} missingGroup={missingGroup} benchmarkId={benchmarkId} ownerKind={ownerKind} audience={audience} onSaved={refresh} onClose={closeEditor} onReload={reloadEditor} />}
      </ModelGroupManager>
    </>}
  </>;
}
