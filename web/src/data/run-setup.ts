import type {
  AgentRosterEntry,
  Credential,
  LaunchOptions,
  RunTargetSelection,
} from "@/contracts";
import type {
  JudgeSourceCatalog,
  PlatformJob,
  ProvisioningModel,
  SandboxProvider,
} from "@/data/client";
import {
  agentForCredential,
  agentOffersGatewayModel,
  agentOffersByokModel,
  agentOffersSelfHostedModel,
  agentUsesGatewayRoute,
  gatewayModelId,
} from "@/lib/harness-routing";
import { offersCompaction } from "@/lib/launch-options";
import type { StartEnv } from "./start-env-client";
import type { Choices } from "./team-plans-client";

export function selectPreferredCredential(
  candidates: readonly Credential[],
): Credential | undefined {
  const defaults = candidates.filter((credential) => credential.isDefault);
  if (defaults.length === 1) return defaults[0];
  if (defaults.length === 0 && candidates.length === 1) return candidates[0];
  return undefined;
}

/** The levels a judge model may run at: its own list, else its judge's whole set. */
export function judgeLevels(
  source: JudgeSourceCatalog | undefined,
  model: string,
): readonly string[] {
  if (!source?.effortSelector || !model) return [];
  const listed = source.models.find((candidate) => candidate.slug === model)?.efforts ?? [];
  return listed.length ? listed : (source.effortValues ?? []);
}

/** The level a judge starts at: the catalog's default (medium, 2026-11-10), else the
 *  model's default, else the model's first level. */
export function defaultJudgeLevel(
  source: JudgeSourceCatalog | undefined,
  model: string,
): string {
  const levels = judgeLevels(source, model);
  const modelDefault = source?.models.find((candidate) => candidate.slug === model)
    ?.defaultEffort;
  for (const level of [source?.defaultEffort, modelDefault]) {
    if (level && levels.includes(level)) return level;
  }
  return levels[0] ?? "";
}

/** The level a judge runs at: the one picked, kept even when a refresh removes it so
 *  launch refuses it, else the judge's starting level. */
export function judgeLevel(
  source: JudgeSourceCatalog | undefined,
  model: string,
  picked: string,
): string {
  return picked || defaultJudgeLevel(source, model);
}

export function judgeEnvironment(
  backend: string,
  model: string,
  routePrefix?: string,
  level?: { readonly selector: string; readonly value: string },
): Record<string, string> | undefined {
  if (!backend) return undefined;
  const levelEnv = model && level?.value ? { [level.selector]: level.value } : {};
  // Provider-route judges name the model as `<prefix>/<slug>`; the prefix is
  // the provider row's, with the pre-144 OpenRouter shape as the fallback.
  const prefix = routePrefix ?? (backend === "openrouter" ? "openrouter" : undefined);
  if (prefix) {
    return model ? { REWARDKIT_JUDGE: `${prefix}/${model}`, ...levelEnv } : undefined;
  }
  return {
    REWARDKIT_JUDGE: backend,
    ...(model ? { REWARDKIT_MODEL: model } : {}),
    ...levelEnv,
  };
}

/** The reviewed selectors one judge pick means; a launch and a regrade
 *  build them the same way, the level from the judge row's own selector. */
export function judgeSelectionEnvironment(
  judgeSources: readonly JudgeSourceCatalog[],
  judgeBackend: string,
  judgeModel: string,
  judgeEffort: string,
  judgeCredentialId = "",
): Record<string, string> | undefined {
  const source = judgeSources.find((candidate) => candidate.id === judgeBackend);
  const levels = judgeLevels(source, judgeModel);
  const level =
    judgeEffort && levels.includes(judgeEffort)
      ? judgeEffort
      : defaultJudgeLevel(source, judgeModel);
  return judgeEnvironment(
    judgeBackend,
    judgeModel,
    (judgeCredentialId ? source?.ownKeyRoutePrefix : undefined) ?? source?.judgeRoutePrefix,
    source?.effortSelector && level
      ? { selector: source.effortSelector, value: level }
      : undefined,
  );
}

/** The saved credentials a judge row can run on: its provider, in a kind it takes. */
export function credentialsForJudge(
  credentials: readonly Credential[],
  source: JudgeSourceCatalog | undefined,
): readonly Credential[] {
  const kinds = source?.credentialKinds ?? [];
  return credentials.filter(
    (credential) =>
      credential.provider === source?.credentialProvider &&
      kinds.includes(credential.kind),
  );
}

/** The pick a stored judge environment means, the inverse of `judgeEnvironment`. */
export function judgePickFromEnvironment(
  env: Readonly<Record<string, string>>,
  judgeSources: readonly JudgeSourceCatalog[],
): { backend: string; model: string; effort: string } | null {
  const judge = env.REWARDKIT_JUDGE;
  if (!judge) return null;
  // One prefix can start another, as `openai` does `openai/cheaperinference`.
  const routed = judgeSources
    .flatMap((source) =>
      [source.judgeRoutePrefix, source.ownKeyRoutePrefix].flatMap((prefix) =>
        prefix && judge.startsWith(`${prefix}/`) ? [{ id: source.id, prefix }] : [],
      ),
    )
    .sort((a, b) => b.prefix.length - a.prefix.length)[0];
  const backend = routed?.id ?? judge;
  const selector = judgeSources.find((source) => source.id === backend)?.effortSelector;
  const effort = (selector && env[selector]) || "";
  if (routed) {
    return { backend, model: judge.slice(routed.prefix.length + 1), effort };
  }
  return { backend, model: env.REWARDKIT_MODEL ?? "", effort };
}

export function judgeConfigurationRefusal(
  judgeSources: readonly JudgeSourceCatalog[],
  backend: string,
  model: string,
  effort: string,
  credentialId: string,
): string | null {
  if (!backend) return null;
  const source = judgeSources.find((candidate) => candidate.id === backend);
  if (!source) return "The selected judge is no longer available.";
  if (source.reason === "listing") {
    return source.listingWait?.stalled
      ? "Retry the judge catalog: the main VM has not listed these models yet."
      : "Wait for the judge models to be listed.";
  }
  if (source.state === "unavailable") return "The judge catalog is unavailable.";
  if (!model) return "Choose a judge model.";
  const selectedModel = source.models.find((candidate) => candidate.slug === model);
  if (!selectedModel) return "The selected judge model is no longer available.";
  if (effort && !judgeLevels(source, model).includes(effort)) {
    return "The selected judge effort is no longer available.";
  }
  if (credentialId || !source.credentialRequired) return null;
  return "Choose a judge credential.";
}

/** Every target rides the platform gateway (OpenRouter proof or self-hosted alias). */
export function targetsUseGateway(
  roster: readonly AgentRosterEntry[],
  targets: readonly RunTargetSelection[],
): boolean {
  return (
    targets.length > 0 &&
    targets.every((target) => {
      const entry = roster.find((candidate) => candidate.name === target.harness);
      // The picked native credential decides the view (Devin, PR 379 r8).
      const candidate = entry
        ? agentForCredential(entry, target.gateway ? undefined : target.credentialId)
        : undefined;
      return (
        agentUsesGatewayRoute(
          candidate,
          target.providerModelId,
          target.gateway,
          target.credentialId,
        ) &&
        (agentOffersSelfHostedModel(candidate, target.providerModelId) ||
          agentOffersByokModel(
            candidate,
            target.providerModelId,
            target.credentialId,
          ) ||
          // 193: every live gateway model is proven, not only the smoke pin.
          agentOffersGatewayModel(candidate, target.providerModelId, target.gateway) ||
          (candidate?.routing.gatewaySmokeProven === true &&
            gatewayModelId(candidate) === target.providerModelId))
      );
    })
  );
}

/**
 * A self-hosted judge needs a gateway run: a BYO-credential run mints no
 * gateway key for the verifier. The server refuses the same combination.
 */
export function judgeRouteRefusal(
  judgeSources: readonly JudgeSourceCatalog[],
  backend: string,
  roster: readonly AgentRosterEntry[],
  targets: readonly RunTargetSelection[],
  credentialId = "",
): string | null {
  if (!backend) return null;
  const source = judgeSources.find((candidate) => candidate.id === backend);
  if (!source || source.credentialRequired) return null;
  // A picked saved key gets the grader its own gateway key, whatever the agent runs on.
  if (credentialId && source.ownKeyRoutePrefix) return null;
  if (targets.length === 0 || targetsUseGateway(roster, targets)) return null;
  return "A self-hosted judge needs a platform-gateway target: pick a self-hosted or gateway model.";
}

export interface RunLaunchRequest {
  selection: string | readonly RunTargetSelection[];
  model?: string;
  /** Launch options for the single native agent (launch-options layer 3). */
  agentOptions?: LaunchOptions;
  credentialId?: string;
  judgeCredentialId?: string;
  env?: Record<string, string>;
  sandbox?: SandboxProvider;
  sandboxDiskGb?: number;
  sandboxProvisioningModel?: ProvisioningModel;
  gateway?: "litellm";
  /** Harness -> true for each card that offers the compaction switch and has
   *  it on; a card left out is off. */
  compaction?: Readonly<Record<string, true>>;
  /** Runs the version's own start.sh with these `.env` names in place of an agent. */
  startEnv?: StartEnv;
  /** Exact arguments for `start.sh`; omitted for default Harbor flags. */
  startArgs?: readonly string[];
  /** Named overrides for the team's roster. A standalone lineup has no individual targets. */
  teamSeats?: Choices["seats"];
}

type RunStarter = (request: RunLaunchRequest) => Promise<PlatformJob>;

/** Build the one canonical task/draft Harbor launch request from UI picks. */
export function startConfiguredRun({
  roster,
  selectedTargets,
  judgeSources,
  judgeBackend,
  judgeModel,
  judgeEffort,
  judgeCredentialId,
  judgeCatalogRefusal,
  sandboxProvider,
  sandboxDiskGb,
  start,
}: {
  roster: readonly AgentRosterEntry[];
  selectedTargets: readonly RunTargetSelection[];
  judgeSources: readonly JudgeSourceCatalog[];
  judgeBackend: string;
  judgeModel: string;
  judgeEffort: string;
  judgeCredentialId: string;
  judgeCatalogRefusal?: string | null;
  sandboxProvider: SandboxProvider;
  sandboxDiskGb?: number;
  start: RunStarter;
}): Promise<PlatformJob> | null {
  const request = configuredRunRequest({
    roster,
    selectedTargets,
    judgeSources,
    judgeBackend,
    judgeModel,
    judgeEffort,
    judgeCredentialId,
    judgeCatalogRefusal,
    sandboxProvider,
    sandboxDiskGb,
  });
  if (!request) return null;
  return start(request);
}

/** Resolve shared harness, model, credential, judge, and routing UI state. */
export function configuredRunRequest({
  roster,
  selectedTargets,
  judgeSources,
  judgeBackend,
  judgeModel,
  judgeEffort,
  judgeCredentialId,
  judgeCatalogRefusal,
  sandboxProvider,
  sandboxDiskGb,
}: {
  roster: readonly AgentRosterEntry[];
  selectedTargets: readonly RunTargetSelection[];
  judgeSources: readonly JudgeSourceCatalog[];
  judgeBackend: string;
  judgeModel: string;
  judgeEffort: string;
  judgeCredentialId: string;
  judgeCatalogRefusal?: string | null;
  sandboxProvider: SandboxProvider;
  sandboxDiskGb?: number;
}): RunLaunchRequest | null {
  const first = selectedTargets[0];
  if (!first) return null;
  if (judgeCatalogRefusal) return null;
  if (
    judgeConfigurationRefusal(
      judgeSources,
      judgeBackend,
      judgeModel,
      judgeEffort,
      judgeCredentialId,
    )
  ) {
    return null;
  }
  if (
    judgeRouteRefusal(
      judgeSources,
      judgeBackend,
      roster,
      selectedTargets,
      judgeCredentialId,
    )
  ) {
    return null;
  }
  // A picked credential choice owns the catalog the Harbor model name comes
  // from; the agent-level catalog is empty for a required choice (Devin, PR 379).
  const selectedAgents = selectedTargets.map((target) => {
    const entry = roster.find((candidate) => candidate.name === target.harness);
    return entry
      ? agentForCredential(entry, target.gateway ? undefined : target.credentialId)
      : undefined;
  });
  const agent = selectedAgents[0];
  const gatewayRouted = targetsUseGateway(roster, selectedTargets);
  const routed = selectedAgents.every(
    (candidate) =>
      candidate?.credentialProvider === "openrouter" &&
      candidate.modelCatalog.models,
  );
  const cliModel = agent?.modelCatalog.models?.find(
    (model) => model.providerModelId === first.providerModelId,
  )?.harborModelName;
  const judgeEnv = judgeSelectionEnvironment(
    judgeSources,
    judgeBackend,
    judgeModel,
    judgeEffort,
    judgeCredentialId,
  );
  // Each card's switch stands alone; only a card that offers it can be on.
  const compactionOn: Record<string, true> = Object.fromEntries(
    selectedTargets.flatMap((target, index) =>
      target.compaction === true && offersCompaction(selectedAgents[index], target)
        ? [[target.harness, true as const]]
        : [],
    ),
  );
  return gatewayRouted
    ? {
        selection: selectedTargets,
        ...(first.credentialId ? { credentialId: first.credentialId } : {}),
        judgeCredentialId: judgeCredentialId || undefined,
        env: judgeEnv,
        sandbox: sandboxProvider,
        ...(sandboxDiskGb !== undefined ? { sandboxDiskGb } : {}),
        gateway: "litellm",
        ...(selectedTargets.length === 1 && first.options ? { agentOptions: first.options } : {}),
        ...(Object.keys(compactionOn).length > 0
          ? { compaction: compactionOn }
          : {}),
      }
    : routed
      ? {
          selection: selectedTargets,
          // One exact target may carry options (PR 388 walkthrough); the
          // refusal above keeps a multi-target order option-free.
          ...(selectedTargets.length === 1 && first.options
            ? { agentOptions: first.options }
            : {}),
          credentialId: first.credentialId,
          judgeCredentialId: judgeCredentialId || undefined,
          env: judgeEnv,
          sandbox: sandboxProvider,
          ...(sandboxDiskGb !== undefined ? { sandboxDiskGb } : {}),
        }
      : {
          selection: first.harness,
          model: cliModel ?? first.providerModelId,
          ...(first.options ? { agentOptions: first.options } : {}),
          credentialId: first.credentialId,
          judgeCredentialId: judgeCredentialId || undefined,
          env: judgeEnv,
          sandbox: sandboxProvider,
          ...(sandboxDiskGb !== undefined ? { sandboxDiskGb } : {}),
        };
}
