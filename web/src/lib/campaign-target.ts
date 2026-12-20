import type { AgentRosterEntry, LaunchOption, LaunchOptionValue, RunTargetSelection } from "@/contracts";
import type { Campaign, CampaignSetup } from "@/data/campaigns-client";
import type { CustomBenchmark } from "@/data/custom-benchmarks-client";
import { customBenchmarkSource, datasetSource, sourceHref, type BenchmarkSource } from "@/data/run-groups-client";
import { prettyBenchmarkName } from "@/lib/benchmark-name";

import { agentForCredential } from "./harness-routing";
import { EFFORT_OPTION, withCompaction } from "./launch-options";

/** A stored option as a launch sends it: a snapshot keeps each value as `str(value)`,
 *  and the option's declared kind says what it was. */
function typedOption(value: string, option: LaunchOption | undefined): LaunchOptionValue {
  if (option?.kind === "int") return Number(value);
  return option?.kind === "bool" ? value === "True" : value;
}

/** A setup's stored options and effort, in the shape a card's options take. */
function lockedOptions(setup: CampaignSetup, row: AgentRosterEntry | undefined) {
  const declared = new Map(row?.launchOptions?.map((option) => [option.name, option]));
  return {
    ...Object.fromEntries(
      Object.entries(setup.options).map(([name, value]) => [name, typedOption(value, declared.get(name))]),
    ),
    ...(setup.reasoningEffort ? { [EFFORT_OPTION]: setup.reasoningEffort } : {}),
  };
}

/** The catalog's own spelling of the model, which on some routes drops the provider. */
function lockedModelId(setup: CampaignSetup, row: AgentRosterEntry | undefined): string {
  const named = `${setup.provider}/${setup.model}`;
  const models = row?.modelCatalog.models;
  const model = models?.find((candidate) => candidate.harborModelName === named || candidate.providerModelId === named)
    ?? models?.find((candidate) => candidate.providerModelId === setup.model);
  if (model) return model.providerModelId;
  /** Whether this route's catalog names the model as *id*. */
  const listed = (id: string) => Boolean(row?.modelCatalog.choices.includes(id));
  return listed(setup.model) && !listed(named) ? setup.model : named;
}

/** The fields no route choice may move on a join. */
function lockedFields(setup: CampaignSetup, row: AgentRosterEntry | undefined) {
  const options = lockedOptions(setup, row);
  return {
    providerModelId: lockedModelId(setup, row),
    ...(setup.harnessVersion ? { harnessVersion: setup.harnessVersion } : {}),
    ...(Object.keys(options).length > 0 ? { options } : {}),
    // Review finding shown invalid: a setup's options never hold a level (`resolved_setup`
    // moves it to `reasoning_effort`), and a CLI with no level option has nothing skipped.
    ...(setup.reasoningEffort ? {} : { keepsDefaultEffort: true }),
  };
}

/** What a join's card starts as, before its roster row has loaded. */
export function seedTarget(setup: CampaignSetup): RunTargetSelection {
  return withCompaction({ harness: setup.harness, ...lockedFields(setup, undefined) }, setup.compacts);
}

/** *target* with its route as picked and everything else as the campaign locked it. */
export function lockedTarget(
  target: RunTargetSelection,
  setup: CampaignSetup,
  row: AgentRosterEntry | undefined,
): RunTargetSelection {
  const seen = row && agentForCredential(row, target.credentialId);
  // Review finding shown invalid (PR 1762): a join's card never holds a level of its own:
  // it starts from `seedTarget`, its option fields are disabled (`onLockedOption`), and
  // a route switch carries only options it already had (`carryLaunchOptions`).
  // The server runs a join at the lock's compaction, so the card shows that switch.
  return withCompaction({ ...target, harness: setup.harness, ...lockedFields(setup, seen) }, setup.compacts);
}

/** Whether a Community benchmark can open a campaign: the viewer may run it, and it
    holds a task to claim, since a start on an empty one is refused. */
export function opensCampaign(benchmark: Pick<CustomBenchmark, "canLaunch" | "taskCount">): boolean {
  return benchmark.canLaunch === true && benchmark.taskCount > 0;
}

/** The benchmark a campaign runs on, for its links and its joins' launches. */
export function campaignSource(campaign: Pick<Campaign, "datasetId" | "customBenchmarkId">): BenchmarkSource {
  return campaign.customBenchmarkId
    ? customBenchmarkSource(campaign.customBenchmarkId)
    : datasetSource(campaign.datasetId ?? "");
}

/** A finished campaign's results: a Library benchmark opens on its leaderboard, a Community one on its
    Tasks tab, so its Leaderboard tab is named. */
export function campaignLeaderboardHref(campaign: Pick<Campaign, "datasetId" | "customBenchmarkId">): string {
  const href = sourceHref(campaignSource(campaign));
  return campaign.customBenchmarkId ? `${href}?view=leaderboard` : href;
}

/** A campaign's benchmark as a reader sees it: a Library name prettified, a Community one as its owner wrote it. */
export function campaignBenchmarkName(campaign: Pick<Campaign, "benchmark" | "benchmarkOrg">): string {
  return campaign.benchmarkOrg === null
    ? campaign.benchmark
    : prettyBenchmarkName({ name: campaign.benchmark, org: campaign.benchmarkOrg });
}
