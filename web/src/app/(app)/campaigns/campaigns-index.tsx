"use client";

import Link from "next/link";
import { useMemo, useState } from "react";

import { CampaignSetupFields, CampaignStatusChip } from "@/components/campaign-board/campaign-setup";
import { LivePaused } from "@/components/campaign-board/live-paused";
import { Button, buttonVariants } from "@/components/ui/button";
import { WorkspaceHeader } from "@/components/workspace-header";
import { CAMPAIGN_PAGE_SIZE, type Campaign } from "@/data/campaigns-client";
import { campaignFromZero, orderCampaigns, useCampaigns } from "@/data/campaigns-hooks";
import { sourceHref } from "@/data/run-groups-client";
import { campaignBenchmarkName, campaignLeaderboardHref, campaignSource } from "@/lib/campaign-target";
import { useIdentity } from "@/lib/identity";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { formatViewerTimestamp } from "@/lib/utils";
import { useZeroCampaignCards, useZeroCampaignList, useZeroReadClient } from "@/lib/zero-reads";

const START_HREF = "/benchmarks?campaign=start";

/** One segment of the tile's bar, as a share of the benchmark. */
function Segment({ count, total, className }: { count: number; total: number; className: string }) {
  return count > 0 ? <span className={className} style={{ width: `${(count / total) * 100}%` }} /> : null;
}

/** One figure on a tile: a label and its value. */
function Figure({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex gap-1.5">
      <dt>{label}</dt>
      <dd className="text-text">{value}</dd>
    </div>
  );
}

/** When a campaign was added, in the viewer's own time zone. */
function AddedAt({ createdAt }: { createdAt: number }) {
  const iso = new Date(createdAt).toISOString();
  return (
    <p className="mt-2 flex items-baseline gap-2 font-mono">
      <span className="shrink-0 text-[10px] uppercase tracking-[0.06em] text-faint">Added</span>
      <time dateTime={iso} className="truncate text-[11.5px] text-text">{formatViewerTimestamp(iso)}</time>
    </p>
  );
}

/** What a finished campaign's tile says beneath its figures. */
function HistoryLine({ campaign }: { campaign: Campaign }) {
  const { status, firedAt, publishedAt } = campaign;
  const href = sourceHref(campaignSource(campaign));
  if (status === "ended") {
    return <p className="mt-3 font-mono text-[11px] text-muted">{firedAt === null ? "Cancelled before it filled; nothing ran." : "Ended without publishing."}</p>;
  }
  if (publishedAt === null) return null;
  return (
    <p className="relative z-10 mt-3 flex flex-wrap gap-4 font-mono text-[11px]">
      <Link href={campaignLeaderboardHref(campaign)} className="text-accent hover:underline">Leaderboard</Link>
      <Link href={`${href}?view=analyze`} className="text-accent hover:underline">Analyze</Link>
    </p>
  );
}

/** A campaign's tile: a filling one shows what is left to pledge, a running one how far it has come. */
function CampaignTile({ campaign }: { campaign: Campaign }) {
  const { campaignId, status, taskTotal, finishedCount, runningCount, claimedCount, scoreSoFar } = campaign;
  const name = campaignBenchmarkName(campaign);
  const pledged = finishedCount + runningCount + claimedCount;
  const filling = status === "filling";
  // One cancelled while it filled ran nothing, so it has no progress or score to show.
  const neverRan = status === "ended" && campaign.firedAt === null;
  const open = Math.max(0, taskTotal - pledged);
  const score = scoreSoFar === null ? "—" : scoreSoFar.toFixed(2);
  return (
    <article className="relative flex flex-col rounded-lg border border-border-soft bg-panel p-4 hover:border-border" aria-label={name}>
      <div className="flex items-start justify-between gap-3">
        <Link href={`/campaigns/${campaignId}`} className="min-w-0 text-[14px] font-semibold text-text after:absolute after:inset-0 hover:underline">
          {name}
        </Link>
        <CampaignStatusChip status={status} />
      </div>
      <div className="mt-3">
        <CampaignSetupFields campaign={campaign} compact />
        <AddedAt createdAt={campaign.createdAt} />
      </div>
      {neverRan ? null : (
        <>
          <div
            role="img"
            aria-label={filling ? `${pledged} of ${taskTotal} pledged` : `${finishedCount} finished, ${runningCount} running, ${claimedCount} waiting, ${open} open`}
            className="mt-4 flex h-2 overflow-hidden rounded-full bg-elev"
          >
            {filling ? (
              <Segment count={pledged} total={taskTotal} className="bg-warn" />
            ) : (
              <>
                <Segment count={finishedCount} total={taskTotal} className="bg-ok" />
                <Segment count={runningCount} total={taskTotal} className="bg-accent" />
                <Segment count={claimedCount} total={taskTotal} className="bg-border" />
              </>
            )}
          </div>
          <dl className="mt-3 flex flex-wrap gap-x-5 gap-y-1 font-mono text-[11px] text-muted">
            {filling ? (
              <>
                <Figure label="Pledged" value={`${pledged} of ${taskTotal}`} />
                <Figure label="Remaining" value={String(open)} />
              </>
            ) : (
              <>
                <Figure label="Finished" value={`${finishedCount} of ${taskTotal}`} />
                <Figure
                  label={
                    status === "open" || runningCount > 0
                      ? "Benchmark score so far"
                      : status === "ended"
                        ? "Benchmark score when ended"
                        : "Benchmark score"
                  }
                  value={score}
                />
              </>
            )}
            <Figure label="Contributors" value={String(campaign.contributorCount)} />
          </dl>
        </>
      )}
      {filling ? <p className="mt-3 font-mono text-[11px] text-muted">Fires when every task is pledged.</p> : <HistoryLine campaign={campaign} />}
    </article>
  );
}

/** One labelled group of tiles, left out when empty. */
function CampaignSection({ title, campaigns }: { title: string; campaigns: readonly Campaign[] }) {
  if (campaigns.length === 0) return null;
  return (
    <section aria-label={title} className="mt-6">
      <h2 className="section-label mb-3">{title}</h2>
      <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
        {campaigns.map((campaign) => <CampaignTile key={campaign.campaignId} campaign={campaign} />)}
      </div>
    </section>
  );
}

/** The Campaigns tab: the keyed replica list comes first, and REST answers when it cannot. */
export function CampaignsIndex() {
  const { identity } = useIdentity();
  const [offset, setOffset] = useState(0);
  // The keyed replica list answers first; REST remains the logged fallback.
  const zero = useZeroCampaignList(!!identity.userId);
  const fromZero = Array.isArray(zero);
  const zeroPending = zero === ZERO_PENDING;
  const campaigns = useCampaigns(identity.userId, offset, !fromZero && !zeroPending);
  const rows = campaigns.data?.items;
  useMarkContent(fromZero || queryView(campaigns) === "content");
  const ids = useMemo(/** The REST ids the viewport overlay asks for. */ () => (fromZero ? [] : rows?.map((row) => row.campaignId) ?? []), [fromZero, rows]);
  const replica = useZeroReadClient();
  const liveRows = useZeroCampaignCards(ids, !fromZero && ids.length > 0);
  const zeroRows = useMemo(/** The replica rows in REST's section and tie order. */ () => (fromZero ? orderCampaigns(zero.map(campaignFromZero)) : undefined), [fromZero, zero]);
  const total = zeroRows?.length ?? campaigns.data?.total ?? 0;
  const knownTotal = zeroRows?.length ?? campaigns.data?.total;
  // A page that shrank under the cursor returns to its last full page, never an empty page with a range.
  const pageOffset = knownTotal === undefined
    ? offset
    : Math.min(offset, Math.max(0, Math.floor((knownTotal - 1) / CAMPAIGN_PAGE_SIZE) * CAMPAIGN_PAGE_SIZE));
  // Keep the cursor on the clamped page, so a later REST fallback reads it; the guard stops a render loop.
  if (pageOffset !== offset) setOffset(pageOffset);
  // A campaign leaves when its key is removed, and a finished one moves section in place.
  const shown = useMemo(/** The current page: the replica slice, or the REST page with its overlay. */ () => {
    if (zeroRows) return zeroRows.slice(pageOffset, pageOffset + CAMPAIGN_PAGE_SIZE);
    const live = new Map(Array.isArray(liveRows) ? liveRows.map(/** One live overlay row, by id. */ (row) => [row.campaignId, row]) : []);
    const fallback = rows?.map(/** The REST row with its live overlay. */ (row) => ({ ...row, ...live.get(row.campaignId) }));
    // REST already broke sub-millisecond ties; only section and time are re-applied here.
    return fallback ? orderCampaigns(fallback, { tieById: false }) : undefined;
  }, [zeroRows, pageOffset, rows, liveRows]);
  const restError = fromZero ? null : campaigns.error;
  const paused = !fromZero && ids.length > 0 && (!replica || (liveRows !== undefined && !Array.isArray(liveRows)));

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        title="Campaigns"
        description="Public benchmarks people run together, each on their own credential. A campaign fills first, then every pledge launches at once."
        actions={<Link href={START_HREF} className={buttonVariants({ variant: "primary" })}>Start A Campaign</Link>}
      />
      <div className="mx-auto max-w-6xl p-5">
        {paused ? <LivePaused onRefresh={() => void campaigns.refetch()} refreshing={campaigns.isFetching} /> : null}
        {restError ? (
          <p role="alert" className="mt-5 font-mono text-[11.5px] text-err">{restError.message}</p>
        ) : !shown ? (
          <p className="mt-5 font-mono text-[11.5px] text-faint">loading…</p>
        ) : shown.length === 0 ? (
          <p className="mt-5 font-mono text-[11.5px] text-faint">
            No campaigns yet. <Link href={START_HREF} className="text-accent hover:underline">Start A Campaign</Link> on a public benchmark.
          </p>
        ) : (
          <>
            <CampaignSection title="Filling" campaigns={shown.filter((row) => row.status === "filling")} />
            <CampaignSection title="Running" campaigns={shown.filter((row) => row.status === "open")} />
            <CampaignSection title="History" campaigns={shown.filter((row) => row.status !== "filling" && row.status !== "open")} />
          </>
        )}
        {pageOffset > 0 || total > CAMPAIGN_PAGE_SIZE ? (
          <div className="mt-5 flex items-center gap-2 font-mono text-[11px] text-faint">
            {total > 0 ? <span>{pageOffset + 1}–{Math.min(pageOffset + CAMPAIGN_PAGE_SIZE, total)} of {total}</span> : null}
            <Button type="button" variant="ghost" size="sm" disabled={pageOffset === 0} onClick={/** Step back one page from the clamped cursor. */ () => setOffset(Math.max(0, pageOffset - CAMPAIGN_PAGE_SIZE))}>
              Previous
            </Button>
            <Button type="button" variant="ghost" size="sm" disabled={pageOffset + CAMPAIGN_PAGE_SIZE >= total} onClick={/** Step forward one page from the clamped cursor. */ () => setOffset(pageOffset + CAMPAIGN_PAGE_SIZE)}>
              Next
            </Button>
          </div>
        ) : null}
      </div>
    </div>
  );
}
