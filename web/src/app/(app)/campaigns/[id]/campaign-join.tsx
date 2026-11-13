"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState } from "react";

import { BenchmarkRunLauncher } from "@/app/(app)/runs/benchmark-run-launcher";
import { CampaignRangeFields } from "@/components/campaign-board/range-fields";
import { Button } from "@/components/ui/button";
import { launchCampaignRange, type Campaign, type CampaignTask } from "@/data/campaigns-client";
import { campaignKeys } from "@/data/campaigns-hooks";
import { cancelRunGroup, fetchRunGroupRetryState, rerunRunGroup } from "@/data/run-groups-client";
import { runGroupRetryStateKey, useRunGroupRetryState } from "@/data/run-groups-hooks";
import { OWN_ROUTE_NOTE, PLEDGE_NOTE, PUBLIC_NAME_NOTE } from "@/lib/campaign-copy";
import { openInRange, type CampaignRange } from "@/lib/campaign-range";
import { campaignSource } from "@/lib/campaign-target";

/** Reads one of the viewer's groups' retry state and reports which of its failed tasks
 *  have a newer version, by newer task id; renders nothing. */
function NewerVersionTasks({
  devUserId,
  groupId,
  onTasks,
}: {
  devUserId: string;
  groupId: string;
  onTasks: (groupId: string, taskIds: readonly string[]) => void;
}) {
  const state = useRunGroupRetryState(devUserId, groupId, true);
  const taskIds = state.data?.newerVersionTaskIds;
  useEffect(() => onTasks(groupId, taskIds ?? []), [groupId, taskIds, onTasks]);
  return null;
}

/** Whether *left* and *right* name the same task ids in the same order. */
function sameIds(left: readonly string[] | undefined, right: readonly string[]) {
  return left !== undefined && left.length === right.length && left.every((id, i) => id === right[i]);
}

/** The range form, the locked launcher, and handing back tasks that have not started. */
export function CampaignJoin({
  campaign,
  tiles,
  range,
  onRange,
  devUserId,
  inFlight,
  onInFlightChange,
}: {
  campaign: Campaign;
  tiles: readonly CampaignTask[];
  range: CampaignRange;
  onRange: (range: CampaignRange) => void;
  devUserId: string;
  /** A launch is running: the board holds it, because its grid can move the range too. */
  inFlight: boolean;
  onInFlightChange: (inFlight: boolean) => void;
}) {
  const queryClient = useQueryClient();
  const [launching, setLaunching] = useState(false);
  const [claimed, setClaimed] = useState<number | null>(null);
  const [giveBackError, setGiveBackError] = useState<string | null>(null);
  const [givingBack, setGivingBack] = useState(false);
  const { campaignId, setup, taskTotal, viewerRef, viewerGroupIds } = campaign;
  const filling = campaign.status === "filling";
  const notice = filling
    ? `${PLEDGE_NOTE} ${OWN_ROUTE_NOTE} ${PUBLIC_NAME_NOTE}`
    : `${OWN_ROUTE_NOTE} ${PUBLIC_NAME_NOTE}`;
  const waiting = tiles.filter((tile) => tile.contributorRef === viewerRef && tile.state === "claimed").length;
  const open = openInRange(tiles, range);
  // A retry replays its claimed pieces under their keys, so it keeps the count first shown.
  const approved = useRef({ key: "", tasks: 0 });
  const [newer, setNewer] = useState<Readonly<Record<string, readonly string[]>>>({});
  const [movingToLatest, setMovingToLatest] = useState(false);
  const [latestError, setLatestError] = useState<string | null>(null);
  // Each group's key is kept until its rerun lands, so a resend is deduped by the server.
  // Review finding shown invalid: a refused rerun stores nothing, so its kept key starts
  // afresh on the next press; a key is kept only so a lost response replays the run it made.
  const latestKeys = useRef(new Map<string, string>());
  const noteNewer = useCallback((groupId: string, taskIds: readonly string[]) => {
    setNewer((tasks) => (sameIds(tasks[groupId], taskIds) ? tasks : { ...tasks, [groupId]: taskIds }));
  }, []);
  // Two of the viewer's runs can have failed one task, which still has one open tile.
  const newerTotal = new Set(viewerGroupIds.flatMap((groupId) => newer[groupId] ?? [])).size;
  // Use latest version needs an open tile, so with none open no retry state is read.
  const anyOpen = tiles.some((tile) => tile.state === "open");
  // A task fix moves open tiles and a claim takes one; both change what a retry state says.
  const openTaskIds = tiles.filter((tile) => tile.state === "open").map((tile) => tile.taskId).sort().join(" ");
  const seenOpenTaskIds = useRef(openTaskIds);
  useEffect(() => {
    if (seenOpenTaskIds.current === openTaskIds) return;
    seenOpenTaskIds.current = openTaskIds;
    for (const groupId of viewerGroupIds) {
      void queryClient.invalidateQueries({ queryKey: runGroupRetryStateKey(devUserId, groupId) });
    }
  }, [openTaskIds, viewerGroupIds, devUserId, queryClient]);

  /** Bring this viewer's own fields and the stored tiles up to date. */
  function refresh() {
    return queryClient.invalidateQueries({ queryKey: campaignKeys.detail(devUserId, campaignId) });
  }

  /** Cancel the viewer's groups: started tasks finish, the rest go back to open. */
  async function giveBack() {
    setGivingBack(true);
    setGiveBackError(null);
    const results = await Promise.allSettled(viewerGroupIds.map((groupId) => cancelRunGroup(groupId)));
    const refused = results.find((result) => result.status === "rejected");
    if (refused) {
      setGiveBackError(refused.reason instanceof Error ? refused.reason.message : "Those tasks could not be given back.");
    }
    await refresh();
    setGivingBack(false);
  }

  /** Rerun the viewer's groups with a moved failed task one at a time, each after reading
   *  its retry state again, since an earlier group's rerun may have taken the shared tile. */
  async function runLatest() {
    setMovingToLatest(true);
    setLatestError(null);
    const moving = viewerGroupIds.filter((groupId) => (newer[groupId] ?? []).length > 0);
    let refused: unknown = null;
    for (const groupId of moving) {
      try {
        const state = await queryClient.fetchQuery({
          queryKey: runGroupRetryStateKey(devUserId, groupId),
          queryFn: ({ signal }) => fetchRunGroupRetryState(groupId, signal),
          staleTime: 0,
        });
        if (state.newerVersionTaskIds.length === 0) continue;
        const key = latestKeys.current.get(groupId) ?? crypto.randomUUID();
        latestKeys.current.set(groupId, key);
        await rerunRunGroup(groupId, key, "newer_versions");
        latestKeys.current.delete(groupId);
      } catch (error) {
        refused ??= error;
      }
    }
    if (refused !== null) {
      setLatestError(refused instanceof Error ? refused.message : "The latest versions could not be started.");
    }
    await Promise.all([
      refresh(),
      ...moving.map((groupId) => queryClient.invalidateQueries({ queryKey: runGroupRetryStateKey(devUserId, groupId) })),
    ]);
    setMovingToLatest(false);
  }

  return (
    <section aria-label="Join this campaign" className="rounded-lg border border-border-soft bg-panel p-4">
      <div className="mb-3 flex items-baseline justify-between gap-3">
        <h2 className="section-label">Join this campaign</h2>
        {launching ? (
          <Button type="button" variant="ghost" size="sm" disabled={inFlight} onClick={() => setLaunching(false)}>Close</Button>
        ) : null}
      </div>
      <fieldset disabled={inFlight} className="contents">
        <CampaignRangeFields range={range} taskTotal={taskTotal} tiles={tiles} onChange={onRange} />
      </fieldset>
      {claimed !== null ? (
        <p role="status" className="mt-3 font-mono text-[11px] text-ok">
          {claimed} {claimed === 1 ? "task" : "tasks"} {filling ? "pledged" : "claimed"}.
        </p>
      ) : null}
      {waiting > 0 ? (
        <p className="mt-3 flex flex-wrap items-center gap-3 font-mono text-[11px] text-muted">
          You have {waiting} {waiting === 1 ? "task" : "tasks"} that {waiting === 1 ? "has" : "have"} not started.
          <Button type="button" variant="ghost" size="sm" disabled={givingBack} onClick={() => void giveBack()}>
            Give them back
          </Button>
        </p>
      ) : null}
      {giveBackError ? <p role="alert" className="mt-2 font-mono text-[11px] text-err">{giveBackError}</p> : null}
      {anyOpen
        ? viewerGroupIds.map((groupId) => (
            <NewerVersionTasks key={groupId} devUserId={devUserId} groupId={groupId} onTasks={noteNewer} />
          ))
        : null}
      {anyOpen && newerTotal > 0 ? (
        <p className="mt-3 flex flex-wrap items-center gap-3 font-mono text-[11px]">
          <span className="text-warn">
            {newerTotal} of your failed tasks {newerTotal === 1 ? "has" : "have"} a newer version.
          </span>
          <Button type="button" size="sm" disabled={movingToLatest} onClick={() => void runLatest()}>
            {movingToLatest ? "Starting…" : "Use latest version"}
          </Button>
        </p>
      ) : null}
      {latestError ? <p role="alert" className="mt-2 font-mono text-[11px] text-err">{latestError}</p> : null}
      {setup === null ? null : launching ? (
        <div className="mt-4">
          <BenchmarkRunLauncher
            source={campaignSource(campaign)}
            devUserId={devUserId}
            taskSelection={{ mode: "all" }}
            selectedTaskCount={open}
            totalTaskCount={taskTotal}
            resultKey={`${range.first}-${range.last}`}
            onLaunchingChange={onInFlightChange}
            campaign={{
              setup,
              action: filling ? "Pledge tasks" : "Join campaign",
              intent: `join:${campaignId}:${range.first}-${range.last}`,
              notice,
              submit: async (run, key) => {
                if (approved.current.key !== key) approved.current = { key, tasks: open };
                try {
                  const result = await launchCampaignRange({
                    target: { campaignId },
                    fromOrdinal: range.first - 1,
                    toOrdinal: range.last - 1,
                    maxTasks: approved.current.tasks,
                    idempotencyKey: key,
                    run,
                  });
                  setClaimed(result.claimed);
                  setLaunching(false);
                } finally {
                  // Review finding shown invalid: a refused later piece leaves this form open.
                  // The launcher shows "N tasks claimed, then: <reason>", which closing would
                  // hide, and a retry replays the claimed pieces under their keys.
                  await refresh();
                }
              },
            }}
          />
        </div>
      ) : (
        <div className="mt-4">
          <Button type="button" variant="primary" disabled={open === 0} onClick={() => setLaunching(true)}>
            {filling ? "Pledge tasks" : "Set up my run"}
          </Button>
          <p className="mt-2 max-w-xl font-mono text-[11px] text-muted">{notice}</p>
        </div>
      )}
    </section>
  );
}
