"use client";

import Link from "next/link";
import { useMemo, useState } from "react";

import { LivePaused } from "@/components/campaign-board/live-paused";
import { Button, buttonVariants } from "@/components/ui/button";
import { WorkspaceHeader } from "@/components/workspace-header";
import { CAMPAIGN_PAGE_SIZE, type Campaign } from "@/data/campaigns-client";
import { useCampaigns } from "@/data/campaigns-hooks";
import { prettyBenchmarkName } from "@/lib/benchmark-name";
import { useIdentity } from "@/lib/identity";
import { useZeroCampaignCards, useZeroReadClient } from "@/lib/zero-reads";

const START_HREF = "/benchmarks?campaign=start";

/** The setup a campaign runs, as one line. */
export function campaignSetupLine(campaign: Pick<Campaign, "harness" | "harnessVersion" | "provider" | "model" | "reasoningEffort">): string {
  const effort = campaign.reasoningEffort ? ` · ${campaign.reasoningEffort}` : "";
  return `${campaign.provider}/${campaign.model} · ${campaign.harness} ${campaign.harnessVersion}${effort}`;
}

/** One segment of the card's bar, as a share of the benchmark. */
function Segment({ count, total, className }: { count: number; total: number; className: string }) {
  return count > 0 ? <span className={className} style={{ width: `${(count / total) * 100}%` }} /> : null;
}

/** A campaign's card: live ones show how far along it is, finished ones the result. */
function CampaignCard({ campaign }: { campaign: Campaign }) {
  const { campaignId, datasetId, taskTotal, finishedCount, runningCount, claimedCount, scoreSoFar } = campaign;
  const name = prettyBenchmarkName({ name: campaign.benchmark, org: campaign.benchmarkOrg });
  const open = Math.max(0, taskTotal - finishedCount - runningCount - claimedCount);
  const live = campaign.status === "open";
  return (
    <article className="rounded-lg border border-border-soft bg-panel p-4" aria-label={name}>
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <Link href={`/campaigns/${campaignId}`} className="text-[14px] font-semibold text-text hover:underline">
          {name}
        </Link>
        <span className="font-mono text-[11px] text-muted">{campaignSetupLine(campaign)}</span>
      </div>
      <div
        role="img"
        aria-label={`${finishedCount} finished, ${runningCount} running, ${claimedCount} claimed, ${open} open`}
        className="mt-3 flex h-2 overflow-hidden rounded-full bg-elev"
      >
        <Segment count={finishedCount} total={taskTotal} className="bg-ok" />
        <Segment count={runningCount} total={taskTotal} className="bg-accent" />
        <Segment count={claimedCount} total={taskTotal} className="bg-border" />
      </div>
      <dl className="mt-3 flex flex-wrap gap-x-6 gap-y-1 font-mono text-[11px] text-muted">
        <div className="flex gap-1.5">
          <dt>Finished</dt>
          <dd className="text-text">{finishedCount} of {taskTotal}</dd>
        </div>
        <div className="flex gap-1.5">
          <dt>Team</dt>
          <dd className="text-text">{campaign.contributorCount}</dd>
        </div>
        <div className="flex gap-1.5">
          <dt>{live ? "Score so far" : campaign.status === "ended" ? "Score when ended" : "Final score"}</dt>
          <dd className="text-text">{scoreSoFar === null ? "—" : scoreSoFar.toFixed(2)}</dd>
        </div>
      </dl>
      {campaign.publishedAt === null ? null : (
        <p className="mt-3 flex flex-wrap gap-4 font-mono text-[11px]">
          <Link href={`/benchmarks/${datasetId}`} className="text-accent hover:underline">Leaderboard</Link>
          <Link href={`/benchmarks/${datasetId}?view=analyze`} className="text-accent hover:underline">Analyze</Link>
        </p>
      )}
    </article>
  );
}

/** One labelled group of cards, left out when empty. */
function CampaignSection({ title, campaigns }: { title: string; campaigns: readonly Campaign[] }) {
  if (campaigns.length === 0) return null;
  return (
    <section aria-label={title} className="mt-6">
      <h2 className="section-label mb-3">{title}</h2>
      <div className="flex flex-col gap-3">
        {campaigns.map((campaign) => <CampaignCard key={campaign.campaignId} campaign={campaign} />)}
      </div>
    </section>
  );
}

/** The Campaigns tab: REST finds the campaigns, and the replica keeps those on screen moving. */
export function CampaignsIndex() {
  const { identity } = useIdentity();
  const [offset, setOffset] = useState(0);
  const campaigns = useCampaigns(identity.userId, offset);
  const rows = campaigns.data?.items;
  const ids = useMemo(() => rows?.map((row) => row.campaignId) ?? [], [rows]);
  const replica = useZeroReadClient();
  const liveRows = useZeroCampaignCards(ids, ids.length > 0);
  // Review finding shown invalid: a card whose benchmark goes private while this tab is open
  // keeps its last row until the next read. Nothing new reaches it, and the board refuses it.
  const shown = useMemo(() => {
    const live = new Map(Array.isArray(liveRows) ? liveRows.map((row) => [row.campaignId, row]) : []);
    return rows?.map((row) => ({ ...row, ...live.get(row.campaignId) }));
  }, [rows, liveRows]);
  const total = campaigns.data?.total ?? 0;
  const paused = ids.length > 0 && (!replica || (liveRows !== undefined && !Array.isArray(liveRows)));

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        title="Campaigns"
        description="Public benchmarks people are running together, each on their own credential."
        actions={<Link href={START_HREF} className={buttonVariants({ variant: "primary" })}>Start A Campaign</Link>}
      />
      <div className="mx-auto max-w-5xl p-5">
        {paused ? <LivePaused onRefresh={() => void campaigns.refetch()} refreshing={campaigns.isFetching} /> : null}
        {campaigns.error ? (
          <p role="alert" className="mt-5 font-mono text-[11.5px] text-err">{campaigns.error.message}</p>
        ) : !shown ? (
          <p className="mt-5 font-mono text-[11.5px] text-faint">loading…</p>
        ) : shown.length === 0 ? (
          <p className="mt-5 font-mono text-[11.5px] text-faint">
            No campaigns yet. <Link href={START_HREF} className="text-accent hover:underline">Start A Campaign</Link> on a public benchmark.
          </p>
        ) : (
          <>
            <CampaignSection title="Live" campaigns={shown.filter((row) => row.status === "open")} />
            <CampaignSection title="Finished" campaigns={shown.filter((row) => row.status !== "open")} />
          </>
        )}
        {total > CAMPAIGN_PAGE_SIZE ? (
          <div className="mt-5 flex items-center gap-2 font-mono text-[11px] text-faint">
            <span>{offset + 1}–{Math.min(offset + CAMPAIGN_PAGE_SIZE, total)} of {total}</span>
            <Button type="button" variant="ghost" size="sm" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - CAMPAIGN_PAGE_SIZE))}>
              Previous
            </Button>
            <Button type="button" variant="ghost" size="sm" disabled={offset + CAMPAIGN_PAGE_SIZE >= total} onClick={() => setOffset(offset + CAMPAIGN_PAGE_SIZE)}>
              Next
            </Button>
          </div>
        ) : null}
      </div>
    </div>
  );
}
