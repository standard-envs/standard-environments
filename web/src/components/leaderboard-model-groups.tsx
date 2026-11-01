"use client";

import { useCallback, useEffect, useState, useSyncExternalStore, type ReactNode } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { accessFailure, useBenchmarkQuery } from "@/lib/benchmark-cache/provider";
import { useModelGroupFreshness } from "@/lib/leaderboard-model-group-freshness";
import { useLeaderboardGrouping } from "@/lib/leaderboard-grouping";
import { useLeaderboardSort } from "@/lib/leaderboard-sort";
import { type GroupOwnerKind } from "@/data/leaderboard-group-owners";
import { duplicateGroupName, fetchModelGroupDefault, fetchModelGroupPage, fetchModelGroupSettings, modelGroupKey, type ModelGroup, type ModelGroupAudience } from "@/data/leaderboard-model-groups";
import { BenchmarkFreshness } from "./benchmark-freshness";
import { ScoresStatus } from "./scores-status";
import { LeaderboardTable } from "./leaderboard-table";
import { isNewModelGroupSettings, ModelGroupEditor, newModelGroup } from "./leaderboard-model-group-editor";

const AUDIENCE_EVENT = "ge-leaderboard-model-audience";

/** Follow only this mode's audience URL and history entries. */
function subscribeAudience(listener: () => void) {
  window.addEventListener("popstate", listener); window.addEventListener(AUDIENCE_EVENT, listener);
  return /** Detach the audience listeners. */ () => { window.removeEventListener("popstate", listener); window.removeEventListener(AUDIENCE_EVENT, listener); };
}

/** Read the audience the URL names, or null when the opening view chooses it. */
function readAudience(): ModelGroupAudience | null {
  const value = new URLSearchParams(window.location.search).get("leaderboard_models_audience");
  return value === "public" || value === "custom" ? value : null;
}

/** Leave the audience to the opening view before client navigation is available. */
function serverAudience(): ModelGroupAudience | null { return null; }

/** Treat unavailable saved tasks as an access boundary only inside Model groups. */
function modelGroupAccessFailure(error: unknown): boolean {
  return accessFailure(error) || (!!error && typeof error === "object" && "status" in error && Number(error.status) === 409);
}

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

/** Keep the original leaderboard mounted only in Standard mode, with independent model settings and sort. */
export function LeaderboardGrouping({ standard, ...props }: Props & { standard: ReactNode }) {
  const { grouping, chooseGrouping } = useLeaderboardGrouping();
  const audience = useSyncExternalStore(subscribeAudience, readAudience, serverAudience);
  const opening = useOpeningAudience(props, !grouping || (grouping === "models" && props.ownerKind === "dataset" && !audience));
  const models = grouping ? grouping === "models" : opening === undefined ? undefined : opening !== null;
  const waiting = models === undefined || (models && props.ownerKind === "dataset" && !audience && opening === undefined);
  return <div className="space-y-3">
    <div role="group" aria-label="Leaderboard grouping" className="flex items-center gap-3 px-4 pt-3 text-sm">
      <span>Grouping:</span>
      <button type="button" aria-pressed={models === false} onClick={/** Return to the unchanged Standard leaderboard. */ () => chooseGrouping("standard")}>Standard</button>
      <button type="button" aria-pressed={models === true} onClick={/** Open the separately saved model leaderboard. */ () => chooseGrouping("models")}>Model groups</button>
    </div>
    {waiting ? <p role="status" className="px-4 text-sm text-muted">Loading leaderboard…</p> : models ? <ModelGroupsLeaderboard {...props} openingAudience={opening ?? "custom"} /> : standard}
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
  const ownerKey = modelGroupKey(ownerKind, devUserId, benchmarkId, audience);
  const settingsQuery = useBenchmarkQuery({
    queryKey: [...ownerKey, "settings"],
    queryFn: /** Read saved exact choices and the current optimistic token. */ ({ signal }) => fetchModelGroupSettings(ownerKind, benchmarkId, audience, signal),
  });
  const query = useBenchmarkQuery({
    queryKey: [...ownerKey, "page", { offset, sort: sort.join(",") }],
    queryFn: /** Aggregate matching runs for every configured model group. */ ({ signal }) => fetchModelGroupPage(ownerKind, benchmarkId, audience, offset, sort, signal),
  });
  const pageScope = JSON.stringify([...ownerKey, "page", { offset, sort: sort.join(",") }]);
  const evidenceSnapshot = useCallback(/** Include successful reads even when only an unsaved preview's trial visibility changed. */ () => JSON.stringify([pageScope, queryClient.getQueryState(JSON.parse(pageScope))?.dataUpdateCount ?? 0]), [pageScope, queryClient]);
  const evidenceGeneration = useSyncExternalStore(
    useCallback(/** Observe successful page writes without adding a refresh or polling loop. */ (listener: () => void) => queryClient.getQueryCache().subscribe(listener), [queryClient]),
    evidenceSnapshot, evidenceSnapshot,
  );
  useModelGroupFreshness(settingsQuery.data?.settings_id, ownerKey);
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

  /** Save and preview invalidation stays inside the dedicated mode's owner prefix. */
  async function refresh() { await queryClient.invalidateQueries({ queryKey: ownerKey }); }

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
    {ownerKind === "dataset" && <label>Model group audience <select aria-label="Model group audience" value={audience} onChange={/** Select public or personal dedicated settings. */ (event) => chooseAudience(event.target.value as ModelGroupAudience)}><option value="custom">Yours</option><option value="public">Public</option></select></label>}
    <p className="text-sm text-muted">All groups share one task selection. Ranked groups completed every selected task; partial groups and groups with no attempts stay unranked. Matching runs contribute across days within the saved inclusive task version range and allowed harness versions.</p>
    {settingsQuery.isPending && <p role="status">Loading model group settings…</p>}
    {settingsQuery.isError && <p role="alert">Could not load model group settings: {settingsQuery.error.message} <button onClick={/** Retry reading the setup. */ () => void settingsQuery.refetch()}>Retry model group settings</button></p>}
    {settings && <>
      {settings.unavailable && <p role="alert">The saved task selection includes unavailable tasks. Edit shared tasks to choose visible replacements.</p>}
      {settings.tasks.length === 0 && <p role="status">No visible task families are available. Restore task source access before saving this setup.</p>}
      <p>Shared tasks: {isNewModelGroupSettings(settings) ? settings.tasks.length : settings.task_ids.length}{isNewModelGroupSettings(settings) ? " current tasks selected when setup is first saved" : " selected"}</p>
      <div className="flex flex-wrap gap-3">
        <button disabled={!writable} onClick={/** Open a new exact model tuple draft. */ () => setEditing({ group: newModelGroup(settings), key: Date.now(), scope: editorScope })}>Create model group</button>
        <button disabled={!writable} onClick={/** Edit membership shared by every model group. */ () => setEditing({ key: Date.now(), scope: editorScope })}>Edit shared tasks</button>
      </div>
      <details><summary>Model group rules ({settings.groups.length})</summary>{settings.groups.map(/** Show every group's saved identity and closed allowed-value choices. */ (group) => <div key={group.group_id} className="my-3 space-y-1">
        <p><strong>{group.name}</strong> · {group.model_provider} / {group.model_name} · {group.reasoning_effort ?? "No reasoning setting"}</p>
        <p>Task versions v{group.task_version_from}–v{group.task_version_to} inclusive · {Object.entries(group.harness_versions).map(/** Summarize the saved allowed versions for this harness. */ ([name, versions]) => `${name}: ${versions.join(", ")}`).join(" · ")}</p>
        <button disabled={!writable} aria-label={`Edit ${group.name}`} onClick={/** Edit this saved group using the current setup token. */ () => setEditing({ group, key: Date.now(), scope: editorScope })}>Edit group</button>{" "}
        <button disabled={!writable} aria-label={`Duplicate ${group.name}`} onClick={/** Copy the exact saved rules with a new independent identity. */ () => setEditing({ group: { ...group, group_id: crypto.randomUUID(), name: duplicateGroupName(group.name, settings.groups) }, key: Date.now(), scope: editorScope })}>Duplicate group</button>
      </div>)}</details>
      {editing && <ModelGroupEditor key={`${audience}:${editing.key}`} settings={settings} accessGeneration={access.generation} evidenceGeneration={evidenceGeneration} canEdit={canEdit} initialGroup={editing.group} benchmarkId={benchmarkId} ownerKind={ownerKind} audience={audience} onSaved={refresh} onClose={/** Discard the open draft. */ () => setEditing(undefined)} onReload={reloadEditor} />}
    </>}
    {query.isPending ? <p role="status">Loading model group leaderboard…</p> : query.isError && (!query.data || accessFailure(query.error) || scopeUnavailable) ? <p role="alert">Could not load model group leaderboard: {query.error.message} <button onClick={/** Retry the aggregate read. */ () => void query.refetch()}>Retry model group leaderboard</button></p> : !scopeUnavailable && query.data && <>
      <BenchmarkFreshness query={query} />
      <ScoresStatus updating={query.data.scores_updating ?? false} stale={query.data.scores_stale ?? false} />
      {query.data.items.length ? <LeaderboardTable rows={query.data.items} benchmarkId={benchmarkId} ownerKind={ownerKind} modelGroups sort={sort} setSort={setSort} /> : <p>No model groups yet. Create a group to compare its completed rounds and task coverage.</p>}
      {(query.data.total > query.data.limit || offset > 0) && <nav aria-label="Model group leaderboard pages"><button disabled={!offset} onClick={/** Load the preceding dedicated page. */ () => setPosition({ key: selection, offset: Math.max(0, offset - query.data!.limit) })}>Previous</button>{" "}{offset + 1}–{Math.min(offset + query.data.limit, query.data.total)} of {query.data.total}{" "}<button disabled={offset + query.data.limit >= query.data.total} onClick={/** Load the following dedicated page. */ () => setPosition({ key: selection, offset: offset + query.data!.limit })}>Next</button></nav>}
    </>}
  </section>;
}
