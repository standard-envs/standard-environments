"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";

import { BenchmarkRunLauncher } from "@/app/(app)/runs/benchmark-run-launcher";
import { CampaignRangeFields } from "@/components/campaign-board/range-fields";
import { Button } from "@/components/ui/button";
import { launchCampaignRange, type Campaign, type CampaignTask } from "@/data/campaigns-client";
import { campaignKeys } from "@/data/campaigns-hooks";
import { cancelRunGroup } from "@/data/run-groups-client";
import { OWN_ROUTE_NOTE, PLEDGE_NOTE, PUBLIC_NAME_NOTE } from "@/lib/campaign-copy";
import { openInRange, type CampaignRange } from "@/lib/campaign-range";
import { campaignSource } from "@/lib/campaign-target";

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
