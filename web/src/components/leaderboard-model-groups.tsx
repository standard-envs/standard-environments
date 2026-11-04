"use client";

import { useCallback, useEffect, useMemo, useState, useSyncExternalStore, type ReactNode } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { accessFailure, useBenchmarkQuery } from "@/lib/benchmark-cache/provider";
import { useLeaderboardGrouping } from "@/lib/leaderboard-grouping";
import { useLeaderboardSort } from "@/lib/leaderboard-sort";
import { groupChangedAt, pageReadResult, useZeroLeaderboardPage } from "@/lib/zero-leaderboard-page";
import { type GroupOwnerKind } from "@/data/leaderboard-group-owners";
import { duplicateGroupName, fetchModelGroupDefault, fetchModelGroupPage, fetchModelGroupSettings, modelGroupAudienceSchema, modelGroupKey, type ModelGroup, type ModelGroupAudience } from "@/data/leaderboard-model-groups";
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

type Props = { benchmarkId: string; devUserId: string; ownerKind?: GroupOwnerKind; canEdit?: boolean; isAdmin?: boolean };

/** Decide once per owner and viewer which audience's saved groups the leaderboard opens on; a later save never moves an open view. */
function useOpeningAudience({ benchmarkId, devUserId, ownerKind = "custom" }: Props, needed: boolean) {
  const scope = JSON.stringify([ownerKind, benchmarkId, devUserId]);
  const [opening, setOpening] = useState<{ scope: string; audience: ModelGroupAudience | null }>();
  const decided = opening?.scope === scope;
  const query = useQuery({
    queryKey: ["leaderboard-model-groups-opening", ownerKind, benchmarkId, devUserId],
    queryFn: /** Ask which audience holds a saved group. */ ({ signal }) => fetchModelGroupDefault(ownerKind, benchmarkId, signal),
    enabled: needed && !decided, retry: false, refetchOnMount: "always",
  });
  if (!decided && query.isFetchedAfterMount && !query.isFetching) setOpening({ scope, audience: query.isSuccess ? query.data : null });
  return decided ? opening.audience : undefined;
}

/** The grouping a page opens on and its dataset audience: the viewer's remembered choice, else the saved setup's opening view. */
export function useGroupingChoice(props: Props) {
  const { grouping, chooseGrouping } = useLeaderboardGrouping(props.devUserId, props.ownerKind ?? "custom", props.benchmarkId);
  const urlAudience = useSyncExternalStore(subscribeAudience, readAudience, serverAudience);
  // With no owner there is no setup to ask about (Task QA outside a benchmark).
  const opening = useOpeningAudience(props, Boolean(props.benchmarkId) && (!grouping || (grouping === "models" && props.ownerKind === "dataset" && !urlAudience)));
  const models = grouping ? grouping === "models" : opening === undefined ? undefined : opening !== null;
  const waiting = models === undefined || (models && props.ownerKind === "dataset" && !urlAudience && opening === undefined);
  return { models, waiting, opening: opening ?? "custom", audience: urlAudience ?? opening ?? "custom", chooseGrouping };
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

/** Keep the original leaderboard mounted only in Standard mode, with independent model settings and sort. */
export function LeaderboardGrouping({ standard, ...props }: Props & { standard: ReactNode }) {
  const choice = useGroupingChoice(props);
  return <div className="space-y-3">
    <GroupingControl models={choice.models} chooseGrouping={choice.chooseGrouping} />
    {choice.waiting ? <p role="status" className="px-4 text-sm text-muted">Loading leaderboard…</p> : choice.models ? <ModelGroupsLeaderboard {...props} openingAudience={choice.opening} /> : standard}
  </div>;
}

/** Read and edit all dedicated model groups against one shared task selection. */
export function ModelGroupsLeaderboard({ benchmarkId, devUserId, ownerKind = "custom", canEdit = true, isAdmin = false, openingAudience = "custom" }: Props & { openingAudience?: ModelGroupAudience }) {
  const queryClient = useQueryClient();
  const audience = useSyncExternalStore(subscribeAudience, readAudience, serverAudience) ?? openingAudience;
  const { sort, setSort } = useLeaderboardSort("leaderboard_models_sort");
  const [position, setPosition] = useState({ key: "", offset: 0 });
  const selection = `${audience}:${sort.join(",")}`;
  const offset = position.key === selection ? position.offset : 0;
  const [editing, setEditing] = useState<{ group?: ModelGroup; key: number; scope: string }>();
  const editorScope = JSON.stringify([ownerKind, benchmarkId, audience]);
  if (editing && editing.scope !== editorScope) setEditing(undefined);
  // Memoized, so the React compiler can keep the snapshot callback below memoized.
  const ownerKey = useMemo(/** The owner's key prefix. */ () => modelGroupKey(ownerKind, devUserId, benchmarkId, audience), [ownerKind, devUserId, benchmarkId, audience]);
  const settingsQuery = useBenchmarkQuery({
    queryKey: [...ownerKey, "settings"],
    queryFn: /** Read saved exact choices and the current optimistic token. */ ({ signal }) => fetchModelGroupSettings(ownerKind, benchmarkId, audience, signal),
  });
  // The setup's stored page through Zero, as Standard's group pages are read; REST answers until it is shown.
  const settingsId = settingsQuery.data?.settings_id;
  const live = useZeroLeaderboardPage({ settingsId: settingsId ?? "", owner: ownerKind === "dataset" ? "dataset" : "benchmark", offset, sort }, !!settingsId);
  const sortKey = sort.join(","), freshAfter = live.freshAfter;
  const restQuery = useBenchmarkQuery({
    queryKey: [...ownerKey, "page", { offset, sort: sortKey, freshAfter }],
    // Review (#1382, a pre-save Zero row kept after a save): a definition mark empties
    // `allowed_setup_page_ids` (`serves_stored_page`), and Zero re-asks every 5 s, so the old row
    // leaves in about 4 s (zero-display-sync.md) and this REST read answers live, as Standard's does.
    enabled: !live.page && live.fallbackReady,
    // Review finding (PR 1382, restore one shared fallback timer): main's shared timer still
    // invalidated each waiting owner per tick, so N open pages made N reads then as now; this
    // refetches as Standard's group bar does (leaderboard-group-bar.tsx), and a Zero page stops it.
    refetchInterval: 30_000,
    queryFn: /** Aggregate matching runs for every configured model group. */ ({ signal }) => fetchModelGroupPage(ownerKind, benchmarkId, audience, offset, sort, signal),
  });
  const pageScope = JSON.stringify([...ownerKey, "page", { offset, sort: sortKey, freshAfter }]);
  const evidenceSnapshot = useCallback(/** Include successful reads even when only an unsaved preview's trial visibility changed. */ () => JSON.stringify([pageScope, queryClient.getQueryState(JSON.parse(pageScope))?.dataUpdateCount ?? 0]), [pageScope, queryClient]);
  const evidenceGeneration = useSyncExternalStore(
    useCallback(/** Observe successful page writes without adding a refresh or polling loop. */ (listener: () => void) => queryClient.getQueryCache().subscribe(listener), [queryClient]),
    evidenceSnapshot, evidenceSnapshot,
  );
  const query = pageReadResult(restQuery, live.page, live.freshAfter, live.updatedAt);
  // Another editor's save reaches the panel as Standard's group bar re-reads its summary: on each change of the shown page.
  // A first answer for this owner is the page itself arriving, not a change to it (leaderboard-group-bar.tsx);
  // a refused answer counts, since a hidden saved task reaches the panel as a 409 once Zero drops the row.
  const shownAt = groupChangedAt(live.updatedAt, Math.max(restQuery.dataUpdatedAt, restQuery.errorUpdatedAt)), shownOwner = JSON.stringify(ownerKey);
  const [shown, setShown] = useState({ owner: "", seen: 0, changedAt: 0 });
  if (shownAt && (shown.owner !== shownOwner || shownAt !== shown.seen)) setShown({ owner: shownOwner, seen: shownAt, changedAt: shown.owner === shownOwner && shown.seen ? shownAt : 0 });
  const changedAt = shown.owner === shownOwner ? shown.changedAt : 0, refetchSettings = settingsQuery.refetch;
  useEffect(/** Read the saved setup again when the shown page changes. */ () => { if (changedAt) void refetchSettings(); }, [changedAt, refetchSettings]);
  const settings = settingsQuery.isError && accessFailure(settingsQuery.error) ? undefined : settingsQuery.data;
  const scopeUnavailable = !!settings?.unavailable || modelGroupAccessFailure(settingsQuery.error ?? settingsQuery.failureReason) || modelGroupAccessFailure(query.error ?? query.failureReason);
  const ownerScope = JSON.stringify(ownerKey);
  const accessScope = JSON.stringify([ownerScope, canEdit, settings?.editable, settings?.archived, settings?.tasks.map(/** Track access to each visible task family and version. */ (task) => [task.task_id, ...task.versions]).sort()]);
  const [access, setAccess] = useState({ scope: accessScope, unavailable: scopeUnavailable, generation: 0 });
  if (access.scope !== accessScope || access.unavailable !== scopeUnavailable) setAccess({ scope: accessScope, unavailable: scopeUnavailable, generation: access.generation + 1 });
  useEffect(/** Cancel and clear every dedicated page once when this owner's task scope becomes unavailable. */ () => {
    if (!scopeUnavailable) return;
    const pages = { queryKey: [...JSON.parse(ownerScope), "page"] };
    const snapshots = queryClient.getQueryCache().findAll(pages).map(/** Retain a denied response while cancellation restores the previous fetch state. */ (cached) => ({ cached, error: cached.state.error ?? cached.state.fetchFailureReason }));
    void queryClient.cancelQueries(pages);
    for (const { cached, error } of snapshots) cached.setState({ data: undefined, dataUpdatedAt: 0, ...(modelGroupAccessFailure(error) ? { error, status: "error" as const } : {}) });
  }, [queryClient, ownerScope, scopeUnavailable]);
  const writable = canEdit && settings?.editable && !settings.archived && settings.tasks.length > 0 && (ownerKind !== "dataset" || audience !== "public" || isAdmin);

  /** After a save, read this setup again and, on a benchmark, the Task QA choices built from its groups. */
  async function refresh() {
    await queryClient.invalidateQueries({ queryKey: ownerKey });
    if (ownerKind === "custom") await queryClient.invalidateQueries({ queryKey: qaEvidenceChoicesKey(devUserId, benchmarkId) });
  }

  /** Replace a draft only after reloading the current token and allowed-value choices. */
  async function reloadEditor() {
    const response = await settingsQuery.refetch();
    if (response.data) setEditing({ group: editing?.group ? response.data.groups.find(/** Resolve the draft against the fresh saved list. */ (group) => group.group_id === editing.group?.group_id) ?? newModelGroup(response.data) : undefined, key: Date.now(), scope: editorScope });
  }

  /** Change audience without modifying Standard navigation or model-group sort. */
  function chooseAudience(value: ModelGroupAudience) {
    const url = new URL(window.location.href);
    url.searchParams.set("leaderboard_models_audience", value);
    window.history.pushState(window.history.state, "", url); window.dispatchEvent(new Event(AUDIENCE_EVENT)); setEditing(undefined);
  }

  return <section aria-label="Model group leaderboard" className="space-y-4 p-4">
    {ownerKind === "dataset" && <label className="flex items-center gap-2 text-sm text-muted">Model group audience <select aria-label="Model group audience" className="input text-text" value={audience} onChange={/** Select public or personal dedicated settings. */ (event) => chooseAudience(event.target.value as ModelGroupAudience)}><option value="custom">Yours</option><option value="public">Public</option></select></label>}
    {settingsQuery.isPending && <p role="status" className="text-sm text-muted">Loading model group settings…</p>}
    {settingsQuery.isError && <p role="alert" className="flex flex-wrap items-center gap-3 rounded-lg border border-err/40 bg-err-dim px-3 py-2 text-sm text-text">Could not load model group settings: {settingsQuery.error.message} <button type="button" className="rounded-[var(--radius)] border border-border bg-elev px-3 py-1 text-xs font-semibold hover:border-accent focus-visible:outline-2 focus-visible:outline-accent" onClick={/** Retry reading the setup. */ () => void settingsQuery.refetch()}>Retry model group settings</button></p>}
    {settings && <>
      {settings.unavailable && <p role="alert" className="rounded-lg border border-warn/40 bg-warn-dim px-3 py-2 text-sm text-text">The saved task selection includes unavailable tasks. Edit shared tasks to choose visible replacements.</p>}
      {settings.tasks.length === 0 && <p role="status" className="rounded-lg border border-warn/40 bg-warn-dim px-3 py-2 text-sm text-text">No visible task families are available. Restore task source access before saving this setup.</p>}
      <ModelGroupManager key={audience} settings={settings} writable={!!writable} editorOpen={!!editing}
        onCreate={/** Open a new exact model tuple draft. */ () => setEditing({ group: newModelGroup(settings), key: Date.now(), scope: editorScope })}
        onEditTasks={/** Edit membership shared by every model group. */ () => setEditing({ key: Date.now(), scope: editorScope })}
        onEditGroup={/** Edit this saved group using the current setup token. */ (group) => setEditing({ group, key: Date.now(), scope: editorScope })}
        onDuplicate={/** Copy the exact saved rules with a new independent identity. */ (group) => setEditing({ group: { ...group, group_id: crypto.randomUUID(), name: duplicateGroupName(group.name, settings.groups) }, key: Date.now(), scope: editorScope })}>
        {editing && <ModelGroupEditor key={`${audience}:${editing.key}`} settings={settings} accessGeneration={access.generation} evidenceGeneration={JSON.stringify([evidenceGeneration, live.updatedAt ?? 0])} canEdit={canEdit} initialGroup={editing.group} benchmarkId={benchmarkId} ownerKind={ownerKind} audience={audience} onSaved={refresh} onClose={/** Discard the open draft. */ () => setEditing(undefined)} onReload={reloadEditor} />}
      </ModelGroupManager>
    </>}
    {query.isPending ? <p role="status">Loading model group leaderboard…</p> : query.isError && (!query.data || accessFailure(query.error) || scopeUnavailable) ? <p role="alert">Could not load model group leaderboard: {query.error.message} <button onClick={/** Retry the aggregate read. */ () => void query.refetch()}>Retry model group leaderboard</button></p> : !scopeUnavailable && query.data && <>
      <BenchmarkFreshness query={query} />
      <ScoresStatus updating={query.data.scores_updating ?? false} stale={query.data.scores_stale ?? false} />
      {query.data.items.length ? <LeaderboardTable rows={query.data.items} benchmarkId={benchmarkId} ownerKind={ownerKind} modelGroups sort={sort} setSort={setSort} /> : <p>No model groups yet. Create a group to compare its completed rounds and task coverage.</p>}
      {/* Review 1444: `items` holds every group, zero-round ones included, because
          `model_group_page` pages `ranked + incomplete`; so the panel reads `items` alone. */}
      <RowRoundProgress
        rounds={incompleteRowRounds(query.data.items, /** Name the group's next round for completion. */ (row, roundNumber) => ({ kind: "modelGroup", ownerKind, ownerId: benchmarkId, audience, modelGroupId: row.model_group_id, roundNumber }), /** Head the panel with the group's name. */ (row) => row.model_group_name)}
        runsHref={/** Link a launched completion to its run group. */ (groupId) => ownerKind === "dataset" ? `/benchmarks/${benchmarkId}?view=runs&group=${groupId}` : `/benchmarks/custom/${benchmarkId}?view=runs&group=${groupId}`}
        canLaunch={ownerKind === "dataset" || canEdit}
      />
      {(query.data.total > query.data.limit || offset > 0) && <nav aria-label="Model group leaderboard pages"><button disabled={!offset} onClick={/** Load the preceding dedicated page. */ () => setPosition({ key: selection, offset: Math.max(0, offset - query.data!.limit) })}>Previous</button>{" "}{offset + 1}–{Math.min(offset + query.data.limit, query.data.total)} of {query.data.total}{" "}<button disabled={offset + query.data.limit >= query.data.total} onClick={/** Load the following dedicated page. */ () => setPosition({ key: selection, offset: offset + query.data!.limit })}>Next</button></nav>}
    </>}
  </section>;
}
