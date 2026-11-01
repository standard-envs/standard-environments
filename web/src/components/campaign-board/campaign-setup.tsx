import { Chip } from "@/components/ui/chip";
import type { Campaign } from "@/data/campaigns-client";
import { prettyBenchmarkName } from "@/lib/benchmark-name";
import { CAMPAIGN_STATUS, reasoningLabel } from "@/lib/campaign-copy";
import { contributorColor, contributorInitials } from "@/lib/campaign-contributor";
import { cn } from "@/lib/utils";

type SetupCampaign = Pick<
  Campaign,
  "benchmark" | "benchmarkOrg" | "harness" | "harnessVersion" | "provider" | "model" | "reasoningEffort"
>;

/** A campaign's status as a chip; a status this page does not know shows as itself. */
export function CampaignStatusChip({ status }: { status: string }) {
  const known = CAMPAIGN_STATUS[status] ?? { label: status, tone: "neutral" as const };
  return <Chip tone={known.tone}>{known.label}</Chip>;
}

/** What a campaign tests, as labelled fields; a tile leaves out the benchmark its title names. */
export function CampaignSetupFields({
  campaign,
  compact = false,
}: {
  campaign: SetupCampaign;
  compact?: boolean;
}) {
  const fields: [string, string][] = [
    ...(compact ? [] : [["Benchmark", prettyBenchmarkName({ name: campaign.benchmark, org: campaign.benchmarkOrg })] as [string, string]]),
    ["Model", `${campaign.provider}/${campaign.model}`],
    ["Harness", `${campaign.harness} ${campaign.harnessVersion}`],
    ["Reasoning", reasoningLabel(campaign.reasoningEffort)],
  ];
  return (
    <dl
      aria-label="What this campaign tests"
      className={cn("grid min-w-0 gap-x-6 gap-y-2", compact ? "grid-cols-1" : "grid-cols-2 lg:grid-cols-4")}
    >
      {fields.map(([label, value]) => (
        <div key={label} className={cn("min-w-0", compact && "flex items-baseline gap-2")}>
          <dt className="shrink-0 font-mono text-[10px] uppercase tracking-[0.06em] text-faint">{label}</dt>
          <dd title={value} className={cn("truncate font-mono text-text", compact ? "text-[11.5px]" : "mt-0.5 text-[14px]")}>
            {value}
          </dd>
        </div>
      ))}
    </dl>
  );
}

/** A contributor's round mark: their colour and initials, the same on every tile and list. */
export function ContributorMark({ contributorRef, label }: { contributorRef: string; label: string | null }) {
  return (
    <span
      aria-hidden
      className="grid size-5 shrink-0 place-items-center rounded-full font-mono text-[9px] font-semibold text-black/80"
      style={{ backgroundColor: contributorColor(contributorRef) }}
    >
      {contributorInitials(label)}
    </span>
  );
}
