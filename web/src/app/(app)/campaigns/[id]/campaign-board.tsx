"use client";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useId, useMemo, useRef, useState } from "react";

import { CampaignSetupFields, CampaignStatusChip } from "@/components/campaign-board/campaign-setup";
import { CampaignLiveFeed } from "@/components/campaign-board/live-feed";
import { LivePaused } from "@/components/campaign-board/live-paused";
import { CampaignRunningNow } from "@/components/campaign-board/running-now";
import { CampaignPledgeProgress, CampaignScoreboard } from "@/components/campaign-board/scoreboard";
import { CampaignStandings, placeLabel } from "@/components/campaign-board/standings";
import { CampaignTaskGrid, notOnLeaderboard } from "@/components/campaign-board/task-grid";
import { CampaignTeamPanel } from "@/components/campaign-board/team-panel";
import { Button } from "@/components/ui/button";
import { WorkspaceHeader } from "@/components/workspace-header";
import { campaignComparisonFromWire, endCampaign, type Campaign } from "@/data/campaigns-client";
import { campaignFromZeroDetail } from "@/data/campaigns-hooks";
import { campaignKeys, useCampaign, useCampaignComparison, useCampaignTasks } from "@/data/campaigns-hooks";
import { sourceHref } from "@/data/run-groups-client";
import { FIRST_RANGE, nextOpenRange, type CampaignRange } from "@/lib/campaign-range";
import { campaignStanding, type CampaignStanding } from "@/lib/campaign-standing";
import { campaignBenchmarkName, campaignSource } from "@/lib/campaign-target";
import { capabilitiesFor, useIdentity } from "@/lib/identity";
import { useMarkContent } from "@/lib/page-reads";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { useZeroCampaign, useZeroCampaignComparison, useZeroCampaignTasks, useZeroConnected, useZeroReadClient, type ZeroCampaignDetail } from "@/lib/zero-reads";

import { CampaignJoin } from "./campaign-join";

/** The server's name for a locked field, as a reader would say it. */
const LOCKED_FIELD: Readonly<Record<string, string>> = {
  reasoning_effort: "reasoning effort",
  options: "harness options",
  n_attempts: "attempts",
  lane: "lane",
};

/** A live campaign's published fields without the list/detail relations the board builds itself. */
function withoutRelations(row: ZeroCampaignDetail): Partial<Campaign> {
  const fields = { ...row } as Record<string, unknown>;
  for (const relation of ["dataset", "benchmark", "viewers", "setup", "configDigest"]) delete fields[relation];
  return fields as Partial<Campaign>;
}

/** When a replica read was taken away, if it was: its viewer may have lost access. */
function revokedAt(read: unknown): number | undefined {
  const marker = read && typeof read === "object" && "zeroReadRevokedAt" in read ? read.zeroReadRevokedAt : undefined;
  return typeof marker === "number" && Number.isFinite(marker) ? marker : undefined;
}

/** Whether the replica has no comparison payload yet. */
function isPendingComparisonPayload(payload: unknown): boolean {
  return payload === null || payload === undefined;
}

/** The finish line: where the team landed, and whether it has reached the leaderboard. */
function FinishBanner({
  campaign,
  standing,
  outside,
  waiting,
}: {
  campaign: Campaign;
  standing: CampaignStanding;
  /** Other public trials of this setup, which pool with this campaign on the leaderboard. */
  outside: number;
  /** Finished tasks whose score the leaderboard cannot count yet, which hold the publish. */
  waiting: number;
}) {
  const { status, firedAt, publishedAt, publishError } = campaign;
  const label = outside > 0 ? "On its own trials" : "Final standing";
  if (status === "open" || status === "filling") return null;
  if (status === "ended") {
    return (
      <p role="status" className="rounded-lg border border-border-soft bg-panel p-4 font-mono text-[12px] text-muted">
        {firedAt === null
          ? "This campaign was cancelled before it filled, so nothing ran."
          : "This campaign was ended. It does not publish, and its scored trials stay public."}
      </p>
    );
  }
  return (
    <section aria-label={label} className="rounded-lg border border-ok/40 bg-ok-dim p-4 font-mono text-[12px] text-text">
      <p>
        Campaign complete.
        {standing.position !== null ? ` ${label}: ${placeLabel(standing.position)} of ${standing.outOf}.` : ""}
      </p>
      {waiting > 0 ? (
        <p role="status" className="mt-2 text-warn">
          Waiting to publish: {waiting} finished {waiting === 1 ? "task is" : "tasks are"} not on the leaderboard yet.
        </p>
      ) : publishError ? (
        <p role="alert" className="mt-2 text-err">Publishing failed: {publishError}</p>
      ) : publishedAt === null ? (
        <p className="mt-2 text-muted">Publishing to the leaderboard and the Analyze board.</p>
      ) : (
        <p className="mt-2">
          <Link href={`${sourceHref(campaignSource(campaign))}?view=analyze`} className="text-accent hover:underline">Leaderboard and Analyze</Link>
        </p>
      )}
    </section>
  );
}

/** Ends a campaign after one confirming click; a filling one is cancelled, since nothing ran. */
function EndCampaignAction({
  campaignId,
  filling,
  onEnded,
}: {
  campaignId: string;
  filling: boolean;
  onEnded: () => Promise<unknown>;
}) {
  const [confirming, setConfirming] = useState(false);
  const [ending, setEnding] = useState(false);
  const [error, setError] = useState<string | null>(null);
  /** End it, and say why if the server refuses. */
  async function end() {
    setEnding(true);
    setError(null);
    try {
      await endCampaign(campaignId);
      setEnding(false);
      setConfirming(false);
      await onEnded();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "This campaign could not be ended.");
      setEnding(false);
    }
  }
  return (
    <span className="flex items-center gap-2">
      {error ? <span role="alert" className="font-mono text-[11px] text-err">{error}</span> : null}
      {confirming ? (
        <Button type="button" variant="danger" size="sm" disabled={ending} onClick={() => void end()}>
          {filling ? "Cancel for everyone" : "End for good"}
        </Button>
      ) : (
        <Button type="button" variant="ghost" size="sm" onClick={() => setConfirming(true)}>
          {filling ? "Cancel campaign" : "End campaign"}
        </Button>
      )}
    </span>
  );
}

/** A campaign's live page: Zero moves the tiles, REST answers when it cannot. */
export function CampaignBoard({
  campaignId,
  duplicateOf,
}: {
  campaignId: string;
  duplicateOf: readonly string[] | null;
}) {
  const { identity } = useIdentity();
  const queryClient = useQueryClient();
  const replica = useZeroReadClient();
  const liveCampaign = useZeroCampaign(campaignId, true);
  const liveTiles = useZeroCampaignTasks(campaignId, true);
  const liveComparison = useZeroCampaignComparison(campaignId, true);
  const live = Array.isArray(liveTiles);
  // The client assigns a distinct useId to each mount at the same position.
  const boardInstance = useId();
  const markers = [revokedAt(liveCampaign), revokedAt(liveTiles), revokedAt(liveComparison)];
  const observedRevocation = markers.some(marker => marker !== undefined);
  const [authorization, setAuthorization] = useState({
    userId: identity.userId, campaignId, markers: [undefined, undefined, undefined] as typeof markers,
    sequence: 0, withdrawn: false,
  });
  const sameBoard = authorization.userId === identity.userId && authorization.campaignId === campaignId;
  // Each read reports its own withdrawal. Another read can withdraw after REST authorized the first.
  const newWithdrawal = markers.some((marker, index) => marker !== undefined && (!sameBoard || marker !== authorization.markers[index]));
  const sequence = authorization.sequence + Number(newWithdrawal);
  const withdrawn = newWithdrawal || (sameBoard && authorization.withdrawn);
  const revoked = withdrawn ? `${boardInstance}:${sequence}` : undefined;
  if (!sameBoard || markers.some((marker, index) => marker !== authorization.markers[index])) {
    setAuthorization({ userId: identity.userId, campaignId, markers, sequence, withdrawn });
  }
  // A withdrawal must use REST, so the replica detail cannot hide the access error.
  // Pending is a string, and `in` throws on one; a replica still answering is not a missing row.
  const detailPending = liveCampaign === ZERO_PENDING;
  const zeroDetail = !detailPending && revoked === undefined && liveCampaign && "campaignId" in liveCampaign && Array.isArray(liveCampaign.viewers) && liveCampaign.setup != null && typeof liveCampaign.starterMayEnd === "boolean" ? liveCampaign : undefined;
  // A viewer row absent (a non-contributor, or a campaign an old API wrote) needs REST
  // for the viewer's own facts, but the campaign and tile facts still come from Zero.
  const needsViewerFacts = zeroDetail !== undefined && zeroDetail.viewers?.length === 0;
  // A new key starts a fresh authorized read even when the old key has a request in flight.
  const stored = useCampaign(identity.userId, campaignId, revoked, revoked !== undefined || (!detailPending && (zeroDetail === undefined || needsViewerFacts)));
  const { refetch: reread } = stored;
  const reauthorizing = revoked !== undefined && stored.data === undefined;
  const retriedAuthorization = useRef<string>(undefined);
  useEffect(() => {
    if (revoked === undefined || observedRevocation || !stored.isError || retriedAuthorization.current === revoked) return;
    // Returning replica reads get one fresh attempt after a refusal.
    retriedAuthorization.current = revoked;
    void reread({ cancelRefetch: false });
  }, [observedRevocation, reread, revoked, stored.isError]);
  useEffect(() => {
    if (revoked === undefined) return;
    // Drop pre-revocation entries so reopening the board cannot reuse them.
    queryClient.removeQueries({ queryKey: campaignKeys.detail(identity.userId, campaignId), exact: true });
    for (const queryKey of [campaignKeys.authorization(identity.userId, campaignId), campaignKeys.comparison(identity.userId, campaignId)]) {
      queryClient.removeQueries({
        queryKey,
        predicate: /** Keep data fetched for the current withdrawal. */ query => query.queryKey.at(-1) !== revoked,
      });
    }
  }, [queryClient, identity.userId, campaignId, revoked]);
  // Review finding shown invalid: stored tiles carry no notice while a connected replica warms
  // up, since that view is moments old and the notice would flash on every load. A join claims
  // at most the count the form showed, and a claim skips taken tasks.
  const connected = useZeroConnected();
  const storedTiles = useCampaignTasks(identity.userId, campaignId, !live && liveTiles !== ZERO_PENDING);
  const liveFields = !detailPending && liveCampaign && "status" in liveCampaign ? liveCampaign : undefined;
  const zeroBase = zeroDetail ? campaignFromZeroDetail(zeroDetail, identity) : undefined;
  let base = stored.data;
  if (zeroBase) {
    // The replica's viewer row is live; a cached REST row only fills a missing row.
    if (needsViewerFacts && stored.data) {
      let canEnd = stored.data.viewerCanEnd;
      if (capabilitiesFor(identity).isAdmin) canEnd = true;
      else if (zeroDetail?.starterMayEnd === false) canEnd = false;
      base = {
        ...zeroBase,
        viewerRef: stored.data.viewerRef,
        viewerGroupIds: stored.data.viewerGroupIds,
        viewerCanEnd: canEnd,
      };
    } else {
      base = zeroBase;
    }
  } else if (stored.data && liveFields) {
    base = { ...stored.data, ...withoutRelations(liveFields) };
  }
  const liveStatus = liveFields?.status;
  const storedStatus = stored.data?.status;
  // Who may end it differs once it fires; the REST viewer facts need the stored read
  // refreshed whenever they are the ones deciding.
  useEffect(() => {
    if (zeroDetail !== undefined && !needsViewerFacts) return;
    if (storedStatus === "filling" && liveStatus === "open") void reread({ cancelRefetch: false });
  }, [liveStatus, storedStatus, reread, zeroDetail, needsViewerFacts]);
  const pendingWhileOffline = Array.isArray(liveComparison) && isPendingComparisonPayload(liveComparison[0]?.payload) && !connected;
  const paused = !replica || pendingWhileOffline || (liveTiles !== undefined && liveTiles !== ZERO_PENDING && !live);
  const comparisonFallback = observedRevocation || liveComparison === undefined || pendingWhileOffline;
  const { comparison, refusal, usesRest: comparisonUsesRest } = useCampaignComparison(
    identity.userId, campaignId, base?.status ?? liveStatus ?? storedStatus,
    { canRead: !reauthorizing && (zeroDetail !== undefined || !stored.error), fallbackNeeded: comparisonFallback, revocation: revoked },
  );
  const comparisonError = comparisonUsesRest ? refusal ?? comparison.error : null;
  const comparisonData = useMemo(() => {
    if (refusal || (comparisonUsesRest && revoked !== undefined && comparison.isError)) return undefined;
    if (pendingWhileOffline && (comparison.isFetching || comparison.isError)) return null;
    if (comparisonUsesRest) return comparison.data;
    if (!Array.isArray(liveComparison)) return undefined;
    const payload = liveComparison[0]?.payload;
    return isPendingComparisonPayload(payload) ? null : campaignComparisonFromWire(payload);
  }, [liveComparison, comparison.data, comparison.isFetching, comparison.isError, refusal, pendingWhileOffline, comparisonUsesRest, revoked]);
  const tiles = useMemo(() => (live ? liveTiles : (storedTiles.data ?? [])), [live, liveTiles, storedTiles.data]);
  const tilesLoaded = live || storedTiles.data !== undefined;
  const rows = comparisonData?.rows;
  const standing = useMemo(() => campaignStanding(tiles, rows ?? []), [tiles, rows]);
  const [picked, setPicked] = useState<CampaignRange | null>(null);
  const [moving, setMoving] = useState(false);
  const [started, setStarted] = useState<CampaignRange | null>(null);
  const joining = moving || started !== null;

  // A board with no tiles has nothing true to say, so a failed read replaces it whole.
  // Missing viewer facts are optional once the replica delivered the campaign; a
  // withdrawal (no replica detail) still surfaces the REST refusal.
  const failure = (zeroDetail === undefined ? stored.error : null) ?? (tilesLoaded ? null : storedTiles.error);
  useMarkContent(!failure && !!base && !reauthorizing && tilesLoaded);
  if (failure) {
    return <p role="alert" className="p-5 font-mono text-[11.5px] text-err">{failure.message}</p>;
  }
  if (!base || reauthorizing || !tilesLoaded) {
    return <p className="p-5 font-mono text-[11.5px] text-faint">loading…</p>;
  }

  const campaign: Campaign = base;
  const { status, taskTotal, viewerCanEnd, viewerRef } = campaign;
  const filling = status === "filling";
  const isLive = filling || status === "open";
  const showPauseNotice = (paused && isLive) || (comparisonUsesRest && comparisonData === null && !comparison.isError);
  const comparisonCanRefresh = comparisonUsesRest &&
    (!!comparisonError || (status === "complete" && comparisonData !== undefined));
  // A join's own claims move the automatic range, so a running join keeps the one it started on.
  // Review finding shown invalid: a rerun alone launches nothing that captured a selection, so the
  // automatic range may follow its claims; a join clicked during it holds the range from its start.
  const range = picked ?? started ?? nextOpenRange(tiles, taskTotal, FIRST_RANGE) ?? { first: 1, last: 1 };
  const running = tiles.filter((tile) => tile.state === "running").length;
  const pledged = tiles.filter((tile) => tile.state !== "open").length;
  // Ending a campaign lets its started tasks finish, so its score can still move.
  const provisional = isLive || running > 0;
  const outside = comparisonData?.outsideTrials ?? 0;

  /** Reread everything this viewer sees from the stored rows. */
  const refresh = async () => {
    const rereadBoard = queryClient.invalidateQueries({ queryKey: campaignKeys.detail(identity.userId, campaignId) });
    // Invalidation only refetches active reads. A refusal leaves the comparison on manual Refresh.
    if (refusal) await comparison.refetch({ cancelRefetch: false });
    await rereadBoard;
  };

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        title={campaignBenchmarkName(campaign)}
        meta={<CampaignStatusChip status={status} />}
        actions={
          viewerCanEnd && isLive && ((zeroDetail !== undefined && !needsViewerFacts) || stored.data?.status === status) ? (
            <EndCampaignAction campaignId={campaignId} filling={filling} onEnded={refresh} />
          ) : undefined
        }
      />
      <div className="mx-auto flex max-w-6xl flex-col gap-4 p-5">
        <section aria-label="Setup" className="rounded-lg border border-border-soft bg-panel px-4 py-3">
          <CampaignSetupFields campaign={campaign} />
        </section>
        {showPauseNotice || comparisonCanRefresh ? (
          <LivePaused
            showNotice={showPauseNotice}
            onRefresh={() => void refresh()}
            refreshing={stored.isFetching || storedTiles.isFetching || comparison.isFetching}
          />
        ) : null}
        {duplicateOf ? (
          <p role="status" className="rounded-lg border border-warn/40 bg-panel p-3 font-mono text-[11.5px] text-text">
            This campaign already holds this setup, so no second one was made.
            {duplicateOf.length > 0
              ? ` It differs from what you picked on ${duplicateOf.map((name) => LOCKED_FIELD[name] ?? name).join(", ")}.`
              : " Its setup matches what you picked."}
          </p>
        ) : null}
        <FinishBanner campaign={campaign} standing={standing} outside={outside} waiting={tiles.filter(notOnLeaderboard).length} />
        {filling ? (
          <CampaignPledgeProgress pledged={pledged} taskTotal={taskTotal} />
        ) : (
          <>
            <CampaignScoreboard
              score={standing.score}
              finished={standing.finished}
              running={running}
              taskTotal={taskTotal}
              provisional={provisional}
            />
            <CampaignRunningNow tiles={tiles} viewerRef={viewerRef} />
          </>
        )}
        <div className="grid grid-cols-1 items-start gap-4 lg:grid-cols-[minmax(0,1.6fr)_minmax(0,1fr)]">
          <section aria-label="Task grid" className="rounded-lg border border-border-soft bg-panel p-4 lg:col-span-2">
            <CampaignTaskGrid
              taskTotal={taskTotal}
              tiles={tiles}
              range={isLive ? range : null}
              onRange={isLive && !joining ? setPicked : undefined}
              filling={filling}
            />
          </section>
          <div className="flex min-w-0 flex-col gap-2 lg:col-span-2">
            {comparisonError && !rows ? null : (
              <CampaignStandings
                standing={standing}
                provisional={provisional}
                loading={comparisonData === undefined}
                building={comparisonData === null}
              >
                {/* Review finding shown invalid: this note cannot vanish with a hidden panel, since
                    `outside` reads the comparison data and is 0 whenever a failed read hides it. */}
                {outside > 0 ? (
                  <p className="font-mono text-[11px] text-muted">
                    {outside} other trials of this setup are already public. They join this row on the
                    leaderboard and fill no tile here.
                  </p>
                ) : null}
              </CampaignStandings>
            )}
            {comparisonError ? (
              <p role="alert" className="font-mono text-[11px] text-err">{comparisonError.message}</p>
            ) : null}
          </div>
          {isLive ? (
            <div className="min-w-0 lg:col-span-2">
              <CampaignJoin
                campaign={campaign}
                tiles={tiles}
                range={range}
                onRange={setPicked}
                devUserId={identity.userId}
                inFlight={joining}
                onMovingChange={setMoving}
                onLaunchRange={setStarted}
              />
            </div>
          ) : null}
          <CampaignLiveFeed tiles={tiles} />
          <CampaignTeamPanel tiles={tiles} viewerRef={viewerRef} />
        </div>
      </div>
    </div>
  );
}
